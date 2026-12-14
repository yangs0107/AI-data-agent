"""Verify isolated acceptance, lifecycle and separation of release and local evidence."""

import csv
import io
import tempfile
import threading
import unittest
import uuid
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.agent.cancellation import checkpoint, stop_event, TurnCancelled
from backend.quality.quality_routes import requested_mode
from backend.gateway.http_server import make_app


class QualityTests(unittest.TestCase):
    def setUp(self):
        self.app = make_app(self.enterContext(tempfile.TemporaryDirectory()))
        self.c = self.enterContext(TestClient(self.app))
        self.qa = self.app.state.store.quality

    def test_release_does_not_count_as_local_record_and_csv_is_anonymized(self):
        status = self.c.get("/api/quality").json()
        self.assertFalse(status["items"])
        self.assertIn("release", status)
        self.assertTrue(status["release"]["total"] > 200)
        self.assertEqual(status["release"]["checked"], status["release"]["passed"])
        model = self.qa.for_model()
        self.assertIsNone(model["recent_local_run"])
        self.assertEqual(model["release_test"]["total"], status["release"]["total"])
        response = self.c.get("/api/quality/runs/release/export")
        rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
        self.assertEqual(len(rows), 1 + status["release"]["total"])
        self.assertNotIn("13800000001", response.text)
        self.assertNotIn("example.test", response.text)
        self.assertFalse(self.c.get("/api/jobs").json())

    def test_scope_requires_an_explicit_request(self):
        for query in [
            "我之前的自检有没有通过",
            "上次完整自检的结果如何",
            "不要做自检",
            "如何运行快速自检",
            "可以做哪些自检",
            "请查看自检记录",
            "普通文件脱敏",
        ]:
            self.assertIsNone(requested_mode(query), query)
        self.assertEqual(requested_mode("请立即执行完整自检"), "full")
        self.assertEqual(requested_mode("请用内置合成资料做一次快速自检"), "quick")

    def test_background_checks_exclude_duplicate_launches_and_support_stop(self):
        enter = threading.Event()
        stopped = threading.Event()

        def simulated(mode, progress):
            progress("text", 3, 166, 3)
            enter.set()
            stop_event.get().wait(5)
            checkpoint()
            self.fail("应响应停止要求")

        real = self.qa._finish

        def finish(*args, **kwargs):
            try:
                real(*args, **kwargs)
            finally:
                stopped.set()

        with (
            patch("backend.quality.quality_routes.suite.run", side_effect=simulated),
            patch.object(self.qa, "_finish", side_effect=finish),
        ):
            rid = self.c.post("/api/quality/runs", json={"mode": "quick"}).json()["id"]
            path = "/api/quality/runs/" + rid
            self.assertTrue(enter.wait(3))
            self.assertEqual(self.c.get(path).json()["checked"], 3)
            self.assertEqual(
                self.c.post("/api/quality/runs", json={"mode": "full"}).status_code, 409
            )
            self.assertEqual(self.c.post(path + "/cancel").status_code, 200)
            self.assertTrue(stopped.wait(3))
            self.assertEqual(self.c.get(path).json()["state"], "cancelled")
            self.assertEqual(self.c.get(path + "/export").status_code, 422)
        self.assertEqual(self.c.get("/api/jobs").json(), [])
        self.assertEqual(self.c.get("/api/chats").json(), [])

    def test_chat_stop_interrupts_its_own_self_check(self):
        chats = self.app.state.chats
        cid = uuid.uuid4().hex
        tid, _ = chats.reserve(cid, uuid.uuid4().hex, "运行快速自检", "sdk")

        def stop(mode, progress):
            progress("cards", 161, 166, 161)
            turn = chats.get(cid)["turns"][0]
            self.assertEqual(turn["self_check"]["stage"], "cards")
            chats.cancel(cid, tid)
            checkpoint()

        with (
            chats.running(tid),
            patch("backend.quality.quality_routes.suite.run", side_effect=stop),
            self.assertRaises(TurnCancelled),
        ):
            self.qa.in_conversation("quick", tid)
        self.assertIsNone(self.qa.active)
        self.assertEqual(self.qa.summary()["items"][0]["state"], "cancelled")

    def test_runner_errors_do_not_include_internal_messages_and_service_accepts_retry(self):
        with patch(
            "backend.quality.quality_routes.suite.run",
            side_effect=ValueError("raw path or private content"),
        ):
            result = self.qa.in_conversation("quick", uuid.uuid4().hex)
        self.assertEqual(result["state"], "failed")
        self.assertNotIn("private content", str(result))
        with patch("backend.quality.quality_routes.suite.engine_digest", return_value="modified"):
            second = self.qa.in_conversation("quick", uuid.uuid4().hex)
        self.assertIn("引擎版本", second["problem"])
        self.assertEqual(len(self.qa.summary()["items"]), 2)
        self.assertEqual(self.c.get("/api/reviews").json()["items"], [])
