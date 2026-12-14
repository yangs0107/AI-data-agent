"""The model and portal share the same unambiguous, source-level project view."""

import io
import tempfile
import threading
import unittest
import uuid
from datetime import date, timedelta
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.agent.orchestrator import import_source, process_turn
from backend.agent.task_router import Decision
from backend.workspace.file_library import WorkspaceIndex
from backend.gateway.model_gateway import configured
from backend.delivery.masking_service import claim, execute
from backend.gateway.http_server import make_app


class Projects(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict("os.environ", {"OPENAI_API_KEY": "qa"}))
        app = make_app(self.root)
        self.client = self.enterContext(TestClient(app))
        self.store = app.state.store
        self.chats = app.state.chats
        self.cid = uuid.uuid4().hex

    def new(self, name="客户回访.txt"):
        r = self.client.post("/api/jobs", files={"file": (name, "手机=13800000001".encode())})
        return r.json()["id"]

    def project(self, ids, name="回访"):
        pid = self.client.post("/api/projects", json={"name": name}).json()["id"]
        self.client.post(
            "/api/projects/assign", json={"ids": ids, "project": pid}
        ).raise_for_status()
        return pid

    def test_usage_rolls_up_to_source_even_after_readonly_use(self):
        source = self.new()
        self.project([source])
        tid, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, "处理", "local")
        for i in range(2):
            jid = import_source(
                self.chats,
                self.cid,
                tid,
                "复用.txt",
                io.BytesIO((self.store.directory(source) / "source.txt").read_bytes()),
                origin=source,
            )
            if i == 0:
                claim(self.store, jid, "执行", "local", {})
                execute(self.store, jid, "执行", "local")
                self.chats.publish(self.cid, tid, self.store.get(jid))
        files = self.client.get("/api/portal").json()["files"]
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["state"], "verified")
        index = WorkspaceIndex(self.store)
        self.assertEqual(index.overview()["projects"][0]["status"], {"verified": 1})
        self.assertEqual(index.search(project="回访", state="ready")["matched"], 0)
        self.assertEqual(index.search(project="回访", state="verified")["matched"], 1)
        review = self.client.get("/api/reviews").json()["items"][0]
        self.client.post(
            f"/api/reviews/{review['id']}/decision",
            json={"decision": "revoked", "version": 1, "reason": "范围改变"},
        ).raise_for_status()
        self.assertEqual(
            WorkspaceIndex(self.store).search(project="P1", state="revoked")["matched"], 1
        )

    def test_query_filters_and_ambiguity(self):
        j1, j2, j3 = self.new("手机13800000001.txt"), self.new("name.log"), self.new()
        self.project([j1, j2], "回访 A")
        self.project([j3], "回访 B")
        index = WorkspaceIndex(self.store)
        all_files = index.overview()
        self.assertEqual(all_files["project_count"], 2)
        result = index.search(
            project="回访 A", since=date.today().isoformat(), filename="手机", ext="txt"
        )
        self.assertEqual(result["matched"], 1)
        self.assertNotIn("13800000001", str(result))
        self.assertEqual(index.refs[result["items"][0]["ref"]], j1)
        self.assertIn("error", index.search(project="回访"))
        self.assertNotIn("13800000001", str(all_files))
        self.assertEqual(
            index.search(until=(date.today() - timedelta(days=1)).isoformat())["matched"], 0
        )
        self.assertIn("error", index.search(since="not a date"))
        self.assertEqual(index.search(kind="video")["matched"], 0)

    def test_too_many_matches_cannot_silently_process_a_subset(self):
        self.project([self.new(str(i) + ".txt") for i in range(7)])
        index = WorkspaceIndex(self.store)
        hits = index.search(project="回访")
        self.assertEqual(hits["matched"], 7)
        self.assertIn("clarify", hits)
        self.assertFalse(index.refs)
        self.assertTrue(all(i["ref"] is None for i in hits["items"]))

    def test_attaching_existing_batch_deduplicates_and_preserves_project(self):
        originals = [self.new("a.txt"), self.new("b.txt")]
        pid = self.project(originals)
        routed = threading.Event()
        with patch(
            "backend.gateway.chat_routes.process_turn", side_effect=lambda *args: routed.set()
        ) as model:
            result = self.client.post(
                "/api/chats/" + self.cid + "/turns",
                data={
                    "text": "检查",
                    "client_key": uuid.uuid4().hex,
                    "existing": originals + [originals[0]],
                },
            )
            self.assertEqual(result.status_code, 202, result.text)
            self.assertTrue(routed.wait(2))
            self.assertEqual(len(model.call_args.args[-1]), 2)
        self.assertEqual(
            [s["filename"] for s in self.chats.get(self.cid)["sources"]], ["a.txt", "b.txt"]
        )
        self.assertEqual(len(self.store.library_files()), 2)
        self.assertTrue(all(f["project"] == pid for f in self.store.library_files()))

    def test_partial_library_failure_leaves_no_working_copies(self):
        first = self.new("first.txt")
        tid, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, "处理", "sdk")
        plan = Decision(
            action="process",
            reply="",
            targets=["L1", "L2"],
            task="处理",
            policy_id=None,
            sample="none",
        )
        with patch(
            "backend.agent.orchestrator.decide",
            return_value=(plan, {"L1": first, "L2": uuid.uuid4().hex}),
        ):
            process_turn(self.chats, self.cid, tid, "处理", configured(self.store), [])
        self.assertEqual(self.chats.get(self.cid)["turns"][-1]["state"], "needs_input")
        self.assertEqual(self.chats.get(self.cid)["sources"], [])
        self.assertEqual(len(self.store.list_jobs()), 1)
