"""Manual release controls across job downloads, chat revisions, reissues and archives."""

import csv
import io
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from fastapi.testclient import TestClient

from backend.gateway import cli
from backend.agent.orchestrator import import_source
from backend.delivery.version_tools import DeliveryTools
from backend.documents.field_rules import InputError
from backend.delivery.masking_service import claim, execute
from backend.gateway.http_server import make_app

SOURCE = b"phone=13800000001"
MASKED = b"phone=138****0001"


class ReleaseReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.server = self.enterContext(ExitStack())
        self.cid = uuid.uuid4().hex
        self.chat_url = f"/api/chats/{self.cid}"
        self.restart()

    def restart(self):
        self.server.close()
        app = make_app(self.root)
        self.client = self.server.enter_context(TestClient(app))
        self.store = app.state.store
        self.chats = app.state.chats

    def snapshot(self):
        response = self.client.get("/api/reviews")
        self.assertEqual(response.status_code, 200)
        return response.json()

    def item(self, run):
        items = [entry for entry in self.snapshot()["items"] if entry["id"] == run]
        self.assertEqual(len(items), 1)
        return items[0]

    def configure(self, enabled):
        version = self.snapshot()["settings"]["version"]
        settings = {"enabled": enabled, "version": version}
        response = self.client.put("/api/reviews/settings", json=settings)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.snapshot()["settings"]["enabled"], enabled)
        return settings

    def decide(self, item, decision, reason="", expected=200):
        response = self.client.post(
            f"/api/reviews/{item['id']}/decision",
            json={"decision": decision, "version": item["version"], "reason": reason},
        )
        self.assertEqual(response.status_code, expected, response.text)

    def publish(self, count=1, existing=None):
        tid, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, "合成清单脱敏", "local")
        for _ in range(count):
            jid = existing or import_source(
                self.chats, self.cid, tid, "清单.txt", io.BytesIO(SOURCE)
            )
            run = claim(self.store, jid, "生成", "local", {})
            self.chats.bind_run(tid, jid, run)
            execute(self.store, jid, "生成", "local")
            job = self.store.get(jid)
            self.assertEqual(job["state"], "verified", job["progress"])
            self.chats.publish(self.cid, tid, job)
        self.chats.finish(self.cid, tid, "完成", "done")
        turn = self.client.get(self.chat_url).json()["turns"][-1]
        self.assertEqual(len(turn["artifacts"]), count)
        return turn

    def bundle_url(self, tid):
        return f"{self.chat_url}/turns/{tid}/download"

    def check_access(self, artifact, allowed, *, current=True):
        urls = [f"{self.chat_url}/outputs/{artifact['id']}"]
        if current:
            urls.append(f"/api/jobs/{artifact['job']}")
        for base in urls:
            for operation in ("preview", "download"):
                with self.subTest(url=base, operation=operation, allowed=allowed):
                    response = self.client.get(f"{base}/{operation}")
                    self.assertEqual(response.status_code, 200 if allowed else 409)
                    if allowed:
                        self.assertEqual(response.content, MASKED)

    def test_pending_approved_and_revoked_apply_to_all_delivery_routes(self):
        self.configure(True)
        turn = self.publish()
        artifact = turn["artifacts"][0]
        self.assertEqual(artifact["review_state"], "pending")
        review = self.item(artifact["review_id"])
        self.assertEqual(review["state"], "pending")
        self.assertIsNone(review["download_url"])
        direct_url = f"/api/reviews/{review['id']}/download"
        self.assertEqual(self.client.get(direct_url).status_code, 409)
        self.assertEqual(self.client.get(review["preview_url"]).content, MASKED)
        self.check_access(artifact, False)
        self.assertFalse(self.client.get("/api/portal").json()["outputs"])
        bundle = self.bundle_url(turn["id"])
        self.assertEqual(self.client.get(bundle).status_code, 409)
        tools = DeliveryTools(self.store, self.chats.get(self.cid))
        self.assertFalse(tools.inspect("D1")["downloadable"])
        with self.assertRaises(InputError):
            tools.resolve("D1")
        resend, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, "重发", "local")
        with self.assertRaises(InputError):
            self.chats.reuse(self.cid, resend, [artifact["id"]])

        self.decide(review, "approved", "抽查通过")
        approved = self.item(review["id"])
        self.assertEqual(approved["state"], "approved")
        self.assertEqual(self.client.get(approved["download_url"]).content, MASKED)
        self.check_access(artifact, True)
        self.assertEqual(self.client.get("/api/portal").json()["outputs"][0]["id"], artifact["id"])
        self.assertEqual(tools.resolve("D1"), artifact["id"])
        self.chats.reuse(self.cid, resend, [artifact["id"]])
        self.chats.finish(self.cid, resend, "重发完成", "done")
        self.assertEqual(self.client.get(self.bundle_url(resend)).status_code, 200)

        self.decide(approved, "revoked", "  ", 422)
        self.decide(approved, "revoked", "外发范围变更")
        self.assertEqual(self.client.get(direct_url).status_code, 409)
        self.assertEqual(self.client.get(review["preview_url"]).status_code, 409)
        self.check_access(artifact, False)
        self.assertFalse(self.client.get("/api/portal").json()["outputs"])
        self.assertEqual(self.client.get(bundle).status_code, 409)
        self.assertEqual(self.client.get(self.bundle_url(resend)).status_code, 409)
        with self.assertRaises(InputError):
            tools.resolve("D1")
        for row in self.chats.get(self.cid)["turns"]:
            self.assertEqual(row["artifacts"][0]["review_state"], "revoked")

    def test_same_digest_different_revisions_and_settings_survive_restart(self):
        self.assertFalse(self.snapshot()["settings"]["enabled"])
        old = self.publish()["artifacts"][0]
        self.assertEqual(old["review_state"], "direct")
        before = self.configure(True)
        stale = self.client.put("/api/reviews/settings", json=before | {"enabled": False})
        self.assertEqual(stale.status_code, 409)
        new = self.publish(existing=old["job"])["artifacts"][0]
        self.assertEqual(new["revision"], 2)
        first, second = self.item(old["review_id"]), self.item(new["review_id"])
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(first["digest"], second["digest"])
        self.configure(False)
        self.restart()
        self.check_access(old, True, current=False)
        self.check_access(new, False)
        self.assertEqual(self.item(second["id"])["state"], "pending")
        self.decide(second, "rejected", "", 422)
        self.decide(second, "rejected", "请更换交付规则")
        self.assertEqual(self.client.get(second["preview_url"]).status_code, 409)
        self.assertEqual(self.client.get(first["download_url"]).content, MASKED)
        self.decide(self.item(second["id"]), "approved", expected=409)
        self.check_access(new, False)
        self.check_access(old, True, current=False)
        self.decide(first, "revoked", "停止旧版外发")
        self.check_access(old, False, current=False)

    def test_upgrade_preserves_old_chat_versions_without_review_tables(self):
        first = self.publish()["artifacts"][0]
        second = self.publish(existing=first["job"])["artifacts"][0]
        with tempfile.TemporaryDirectory() as old:
            # Reproduce the database that existed before per-run review was introduced.
            tables = ("jobs", "chats", "chat_turns", "chat_sources", "chat_runs", "chat_outputs")
            with closing(sqlite3.connect(Path(old) / "workbench.db")) as db:
                db.execute("ATTACH DATABASE ? AS source", (str(self.store.db),))
                for table in tables:
                    ddl = db.execute(
                        "SELECT sql FROM source.sqlite_master WHERE name=?", (table,)
                    ).fetchone()[0]
                    db.execute(ddl)
                    db.execute(f"INSERT INTO {table} SELECT * FROM source.{table}")
                db.commit()
            shutil.copytree(self.store.root / "jobs", Path(old) / "jobs")
            with TestClient(make_app(old)) as client:
                turns = client.get(self.chat_url).json()["turns"]
                for turn, original in zip(turns, (first, second), strict=True):
                    item = turn["artifacts"][0]
                    self.assertEqual(item["id"], original["id"])
                    self.assertEqual(item["review_state"], "direct")
                    url = f"{self.chat_url}/outputs/{item['id']}/download"
                    self.assertEqual(client.get(url).content, MASKED)

    def test_batch_checks_each_run_again_after_copying(self):
        self.configure(True)
        turn = self.publish(2)
        first, second = turn["artifacts"]
        bundle = self.bundle_url(turn["id"])
        self.decide(self.item(first["review_id"]), "approved")
        self.check_access(first, True)
        self.check_access(second, False)
        self.assertEqual(self.client.get(bundle).status_code, 409)
        self.decide(self.item(second["review_id"]), "approved")
        response = self.client.get(bundle)
        self.assertEqual(response.status_code, 200)
        with ZipFile(io.BytesIO(response.content)) as archive:
            self.assertEqual([archive.read(n) for n in archive.namelist()], [MASKED, MASKED])
        output = self.chats.output
        approved = self.item(first["review_id"])

        def revoke_during_copy(cid, oid):
            if oid == second["id"]:
                self.decide(approved, "revoked", "暂停外发")
            return output(cid, oid)

        with patch.object(self.chats, "output", side_effect=revoke_during_copy):
            self.assertEqual(self.client.get(bundle).status_code, 409)
        self.check_access(second, True)

    def test_concurrent_decisions_are_versioned_and_exported_once(self):
        self.configure(True)
        review = self.item(self.publish()["artifacts"][0]["review_id"])
        body = {
            "version": review["version"],
            "decision": "approved",
            "reason": "检查通过，允许外发",
        }
        url = f"/api/reviews/{review['id']}/decision"
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: self.client.post(url, json=body), range(2)))
        self.assertEqual(sorted(r.status_code for r in responses), [200, 409])
        self.decide(review, "rejected", "已是过期决策", 409)
        self.assertEqual(self.item(review["id"])["state"], "approved")
        events = [e for e in self.snapshot()["events"] if e["review"] == review["id"]]
        self.assertEqual([e["action"] for e in events].count("approved"), 1)
        response = self.client.get("/api/reviews/export")
        self.assertEqual(response.status_code, 200)
        payload = response.content.decode("utf-8-sig")
        rows = list(csv.reader(io.StringIO(payload)))
        self.assertEqual(sum(body["reason"] in row for row in rows), 1)
        self.assertNotIn("13800000001", payload)
        self.assertNotIn(self.root, payload)
        self.assertNotIn("已是过期决策", payload)

    def test_review_feedback_exposes_only_the_relevant_stricter_rule(self):
        self.configure(True)
        first = self.publish()["artifacts"][0]
        item = self.item(first["review_id"])
        self.assertEqual(item["methods"], {"phone": "保留前三后四"})
        self.decide(item, "rejected", "手机号全部遮挡。私有说明 13800000001。")
        tools = DeliveryTools(self.store, self.chats.get(self.cid))
        record = tools.inspect("D1")
        self.assertEqual(record["corrections"], {"phone": "redact"})
        self.assertNotIn("私有说明", str(record))
        self.assertNotIn("13800000001", str(record))
        self.assertEqual(
            tools.revision_request("D1"), (first["job"], item["id"], {"phone": "redact"})
        )
        self.publish(existing=first["job"])
        with self.assertRaisesRegex(InputError, "更新版本"):
            DeliveryTools(self.store, self.chats.get(self.cid)).revision_request("D1")

    def test_checked_occurrence_is_stricter_without_changing_neighbor_or_original(self):
        from backend.agent.orchestrator import process_turn
        from backend.agent.task_router import Decision
        from backend.gateway.model_gateway import configured

        self.configure(True)
        with patch(__name__ + ".SOURCE", b"Call 13800000001,13800000002\n"):
            first = self.publish()["artifacts"][0]
        rid = first["review_id"]
        hits = self.item(rid)["report"]["review_hits"]
        self.assertEqual(len(hits), 2)
        self.assertNotIn("13800000001", str(hits))
        url = "/api/reviews/" + rid + "/decision"
        data = dict(decision="rejected", version=1, marks=["not-a-hit"])
        self.assertNotEqual(self.client.post(url, json=data).status_code, 200)
        data["marks"] = [hits[0]["key"]]
        self.client.post(url, json=data).raise_for_status()
        self.assertEqual(self.client.post(url, json=data).status_code, 409)
        turn, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, "按意见重做", "sdk")
        plan = Decision(
            action="revise", targets=["D1"], task="", reply="", sample="none", policy_id=None
        )

        def generate(work, *args, **kwargs):
            work.call("prepare_delivery", work.prepare)
            return "已核验"

        with (
            patch.dict(os.environ, {"OPENAI_API_KEY": "offline-test"}),
            patch("backend.agent.orchestrator.decide", return_value=(plan, {})),
            patch("backend.agent.file_agent.run_model", side_effect=generate),
        ):
            process_turn(
                self.chats,
                self.cid,
                turn,
                "按意见重做",
                configured(self.store, "openai"),
                [],
                revision_target=first["id"],
            )
        result = self.chats.get(self.cid)["turns"][-1]
        self.assertEqual(result["state"], "done", result["answer"])
        self.assertEqual(result["plan"]["pending"], 1)
        self.assertEqual(result["plan"]["steps"][0]["ref"], "F1")
        new = result["artifacts"][0]
        self.assertEqual(new["revision"], 2)
        self.assertEqual(new["review_state"], "pending")
        self.assertEqual(self.item(rid)["state"], "rejected")
        self.decide(self.item(new["review_id"]), "approved")
        response = self.client.get(self.chat_url + "/outputs/" + new["id"] + "/download")
        self.assertEqual(response.content, b"Call ***,138****0002\n")
        self.assertEqual(self.chats.get(self.cid)["turns"][-1]["plan"]["completed"], 1)
        self.assertEqual(self.client.get("/api/operations").json()["reliability"]["assisted"], 1)

    def test_unclear_reason_does_not_authorize_a_new_copy(self):
        self.configure(True)
        artifact = self.publish()["artifacts"][0]
        self.decide(self.item(artifact["review_id"]), "rejected", "手机号不要全部遮挡，确认范围。")
        tools = DeliveryTools(self.store, self.chats.get(self.cid))
        self.assertEqual(tools.inspect("D1")["corrections"], {})
        with self.assertRaises(InputError):
            tools.revision_request("D1")

    def test_legacy_digest_rejection_takes_priority_over_approval(self):
        self.configure(True)
        artifact = self.publish()["artifacts"][0]
        self.decide(self.item(artifact["review_id"]), "approved")
        job = self.store.get(artifact["job"])
        with self.store.connection(True) as c:
            c.execute("INSERT INTO output_reviews VALUES(?,?,1)", (job["digest"], "历史复核未通过"))
        blocked = self.item(artifact["review_id"])
        self.assertEqual(blocked["state"], "blocked")
        self.assertIsNone(blocked["download_url"])
        self.check_access(artifact, False)
        self.assertFalse(
            DeliveryTools(self.store, self.chats.get(self.cid)).inspect("D1")["downloadable"]
        )

    def test_offline_cli_cannot_write_pending_file_to_requested_destination(self):
        source = Path(self.root) / "source.txt"
        source.write_bytes(SOURCE)
        dest = Path(self.root) / "export.txt"
        args = [
            "backend.gateway.cli",
            "--runtime",
            "local",
            "--file",
            str(source),
            "--output",
            str(dest),
        ]
        self.configure(True)
        with (
            patch.dict(os.environ, {"MASKING_DATA_DIR": self.root}),
            patch.object(sys, "argv", args),
            redirect_stdout(io.StringIO()),
        ):
            with self.assertRaisesRegex(SystemExit, "复核"):
                cli.main()
            self.assertFalse(dest.exists())
            pending = self.snapshot()["items"][0]
            self.assertEqual(pending["state"], "pending")
            self.configure(False)
            cli.main()
        self.assertEqual(dest.read_bytes(), MASKED)
        self.assertEqual(self.item(pending["id"])["state"], "pending")

    def test_offline_job_also_requires_intact_output_and_approval(self):
        self.configure(True)
        jid = self.client.post("/api/jobs", files={"file": ("独立任务.txt", SOURCE)}).json()["id"]
        run = claim(self.store, jid, "执行", "local", {})
        execute(self.store, jid, "执行", "local")
        item = self.item(run)
        job = self.store.get(jid)
        self.assertEqual(item["state"], "pending")
        self.assertEqual(self.client.get(f"/api/jobs/{jid}/download").status_code, 409)
        self.assertEqual(self.client.get(item["preview_url"]).content, MASKED)
        path = self.store.directory(jid) / job["output"]
        path.write_bytes(b"modified")
        self.assertEqual(self.client.get(item["preview_url"]).status_code, 409)
        self.decide(item, "approved", expected=409)
        self.assertEqual(self.client.get(f"/api/jobs/{jid}/download").status_code, 409)
