import io
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from urllib.parse import unquote
from zipfile import ZipFile

from fastapi.testclient import TestClient

from backend.agent.orchestrator import import_source
from backend.delivery.masking_service import claim, create_job, execute
from backend.gateway.http_server import make_app


class BatchTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict("os.environ", {"OPENAI_API_KEY": "test-only"}))
        app = make_app(root)
        self.client = self.enterContext(TestClient(app))
        self.chats = app.state.chats
        self.store = app.state.store
        self.cid = uuid.uuid4().hex
        self.url = f"/api/chats/{self.cid}/turns"
        self.uploaded = self.enterContext(patch.object(app.state.automations, "uploaded"))
        self.routed = self.enterContext(patch("backend.gateway.chat_routes.process_turn"))

    def submit(self, key, files, **extra):
        response = self.client.post(
            self.url,
            data={"client_key": key, "provider": "openai", **extra},
            files=[("files", f) for f in files],
        )
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()["turn"]

    def test_invalid_batch_rolls_back_only_new_jobs_and_does_not_trigger(self):
        existing = self.client.post("/api/samples/document").json()["id"]
        before = self.store.get(existing)
        good = ("a.txt", b"phone=13800000001")
        for bad in (("b.pdf", b"%PDF-1.7"), ("broken.json", b'{"phone":[')):
            with self.subTest(filename=bad[0]):
                key = uuid.uuid4().hex
                tid = self.submit(key, [good, bad], existing=existing)
                self.assertEqual(self.submit(key, [good, bad], existing=existing), tid)
                turn = self.chats.get(self.cid)["turns"][-1]
                self.assertEqual(turn["state"], "failed")
                self.assertIn("第 2 个附件", turn["answer"])
                self.assertEqual(turn["attachments"], [])
                self.assertEqual(turn["scope"], [])
                self.assertEqual(self.store.get(existing), before)
                self.assertEqual([j["id"] for j in self.store.list_jobs()], [existing])
                self.assertEqual(
                    list((self.store.root / "jobs").iterdir()), [self.store.directory(existing)]
                )
        self.uploaded.assert_not_called()
        self.routed.assert_not_called()

    def test_commit_precedes_automation_and_retry_does_not_reimport(self):
        existing = self.client.post("/api/samples/document").json()["id"]
        seen = []
        routed = threading.Event()
        self.uploaded.side_effect = lambda jid: seen.append(
            len(self.chats.get(self.cid)["sources"])
        )

        def authorize_processing(chats, cid, tid, question, profile, sources, *, on_processing):
            self.uploaded.assert_not_called()
            self.assertEqual(len(chats.get(cid)["sources"]), 4)
            for jid in sources:
                on_processing(jid)
            routed.set()

        self.routed.side_effect = authorize_processing
        key = uuid.uuid4().hex
        files = [("a.txt", b"phone=13800000001"), ("b.txt", b"phone=13900001111")]
        tid = self.submit(key, files, existing=existing, sample="document")
        self.assertTrue(routed.wait(2))
        self.assertEqual(self.submit(key, files, existing=existing, sample="document"), tid)
        self.assertEqual(seen, [4, 4])
        self.routed.assert_called_once()
        sources = self.chats.get(self.cid)["sources"]
        self.assertEqual(
            [call.args[0] for call in self.uploaded.call_args_list], [s["id"] for s in sources[:2]]
        )
        self.assertEqual(sources[-1]["sample_kind"], "document")
        self.assertEqual(len(self.store.library_files()), 4)

    def test_analysis_releases_writer_and_rule_change_rolls_back_the_whole_batch(self):
        from backend.documents.text_detection import RecognizedDocument

        analyzing = threading.Event()
        resume = threading.Event()
        count = 0

        def expensive(*args, **kwargs):
            nonlocal count
            count += 1
            if count == 2:
                analyzing.set()
                resume.wait(8)
            return RecognizedDocument(*args, **kwargs)

        standard = next(p for p in self.store.policies() if p["id"] == "standard")
        with (
            patch("backend.delivery.masking_service.RecognizedDocument", side_effect=expensive),
            ThreadPoolExecutor(2) as pool,
        ):
            posted = pool.submit(
                self.submit,
                uuid.uuid4().hex,
                [("a.txt", b"phone=13800000001"), ("b.txt", b"phone=13900001111")],
            )
            try:
                self.assertTrue(analyzing.wait(3))
                changed = pool.submit(
                    self.store.save_policy,
                    "standard",
                    standard["name"],
                    standard["rules"] | {"phone": "redact"},
                    standard["version"],
                )
                self.assertEqual(changed.result(timeout=2), "standard")
            finally:
                resume.set()
            posted.result(timeout=4)
        turn = self.chats.get(self.cid)["turns"][-1]
        self.assertEqual(turn["state"], "failed")
        self.assertIn("规则或词库已更新", turn["answer"])
        self.assertEqual(self.store.list_jobs(), [])
        self.assertEqual(list((self.store.root / "jobs").iterdir()), [])
        self.uploaded.assert_not_called()
        self.routed.assert_not_called()

    def test_cancellation_before_commit_discards_the_staged_batch(self):
        def stop_after_upload(*args, **kwargs):
            jid = create_job(*args, **kwargs)
            self.chats.cancel(self.cid, self.chats.get(self.cid)["turns"][-1]["id"])
            return jid

        with patch("backend.intake.attachment_intake.create_job", side_effect=stop_after_upload):
            self.submit(uuid.uuid4().hex, [("a.txt", b"phone=13800000001")])
        self.assertEqual(self.chats.get(self.cid)["turns"][-1]["state"], "cancelled")
        self.assertFalse(self.store.list_jobs())
        self.assertFalse(list((self.store.root / "jobs").iterdir()))
        self.uploaded.assert_not_called()
        self.routed.assert_not_called()

    def publish_pair(self):
        tid, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, "批量脱敏", "sdk")
        for value in (b"13800000001", b"13900001111"):
            jid = import_source(
                self.chats, self.cid, tid, "同名?.txt", io.BytesIO(b"phone=" + value)
            )
            claim(self.store, jid, "执行", "local", {})
            execute(self.store, jid, "执行", "local")
            self.chats.publish(self.cid, tid, self.store.get(jid))
        self.chats.finish(self.cid, tid, "已交付", "done")
        return self.chats.get(self.cid)["turns"][-1]

    def test_download_handles_same_names_and_reissued_versions(self):
        turn = self.publish_pair()
        url = self.url + "/" + turn["id"] + "/download"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "application/zip")
        self.assertIn("本轮脱敏结果.zip", unquote(response.headers["content-disposition"]))
        with ZipFile(io.BytesIO(response.content)) as bundle:
            names = bundle.namelist()
            self.assertEqual(len(set(names)), 2)
            self.assertFalse(any("?" in name for name in names))
            self.assertEqual(
                [bundle.read(n) for n in names], [b"phone=138****0001", b"phone=139****1111"]
            )
        tid, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, "只重发第二份", "sdk")
        self.chats.reuse(self.cid, tid, [turn["artifacts"][1]["id"]])
        reissued = self.url + "/" + tid + "/download"
        self.assertEqual(self.client.get(reissued).status_code, 409)
        self.chats.finish(self.cid, tid, "重发", "done")
        with ZipFile(io.BytesIO(self.client.get(reissued).content)) as bundle:
            self.assertEqual(len(bundle.namelist()), 1)
            self.assertEqual(bundle.read(bundle.namelist()[0]), b"phone=139****1111")
        self.assertEqual(self.client.get(url.replace(self.cid, uuid.uuid4().hex)).status_code, 404)

    def test_no_partial_zip_when_one_result_is_unavailable(self):
        turn = self.publish_pair()
        url = self.url + "/" + turn["id"] + "/download"
        row, path = self.chats.output(self.cid, turn["artifacts"][1]["id"])
        with self.store.connection(True) as c:
            c.execute("INSERT INTO output_reviews VALUES(?, '不通过', 1)", (row["digest"],))
        self.assertEqual(self.client.get(url).status_code, 409)
        with self.store.connection(True) as c:
            c.execute("DELETE FROM output_reviews WHERE digest=?", (row["digest"],))
        path.write_bytes(b"changed")
        self.assertEqual(self.client.get(url).status_code, 409)
        self.assertEqual(self.client.delete("/api/jobs/" + row["job"]).status_code, 200)
        self.assertEqual(self.client.get(url).status_code, 409)
        self.assertEqual(list(self.store.root.glob("tmp*")), [])

    def test_revocation_while_copying_stops_the_download(self):
        turn = self.publish_pair()
        url = self.url + "/" + turn["id"] + "/download"
        output = self.chats.output
        first, second = turn["artifacts"]
        row, _ = output(self.cid, first["id"])

        def revoke_first_while_reading_second(cid, oid):
            if oid == second["id"]:
                with self.store.connection(True) as c:
                    c.execute("INSERT INTO output_reviews VALUES(?, '撤回', 1)", (row["digest"],))
            return output(cid, oid)

        with patch.object(self.chats, "output", side_effect=revoke_first_while_reading_second):
            self.assertEqual(self.client.get(url).status_code, 409)
        self.assertEqual(list(self.store.root.glob("tmp*")), [])
