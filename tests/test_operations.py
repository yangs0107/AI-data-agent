"""Operational receipts count only measured usage and currently released results."""

import csv
import io
import tempfile
import unittest
import uuid
from types import SimpleNamespace

from agents.usage import Usage
from fastapi.testclient import TestClient

from backend.agent.orchestrator import import_source
from backend.workspace.usage_metrics import activity_summary, record_result
from backend.gateway.model_gateway import configured
from backend.delivery.masking_service import claim, execute
from backend.gateway.http_server import make_app


def sdk_usage(num_requests, inputs, outputs, tools):
    usage = Usage(
        input_tokens=inputs,
        output_tokens=outputs,
        requests=num_requests,
        total_tokens=inputs + outputs,
    )
    items = [SimpleNamespace(type="tool_call_item") for _ in range(tools)]
    items.append(SimpleNamespace(type="message_output_item"))
    return SimpleNamespace(context_wrapper=SimpleNamespace(usage=usage), new_items=items)


class Activity(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        app = make_app(root)
        self.client = self.enterContext(TestClient(app))
        self.chats = app.state.chats
        self.store = app.state.store
        self.cid = uuid.uuid4().hex

    def reserve(self, request="仅查询合成要求"):
        tid, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, request, "sdk")
        self.chats.model(tid, configured(self.store, "openai"))
        return tid

    def test_multiple_sdk_runs_same_turn_and_summaries_exclude_current_query(self):
        first = self.reserve()
        self.chats.plan(first, "inspect")
        with self.chats.running(first):
            record_result(sdk_usage(2, 120, 30, 1))
            record_result(sdk_usage(3, 215, 90, 2))
        self.chats.finish(self.cid, first, "已检查", "answered")
        data = self.chats.get(self.cid)["turns"][0]["metrics"]
        self.assertEqual(data["total_tokens"], 455)
        self.assertEqual(data["tool_calls"], 3)
        self.assertEqual(data["requests"], 5)
        self.assertEqual(data["runs"], 2)
        second = self.reserve()
        with self.chats.running(second):
            snapshot = activity_summary(self.store, 1)
        self.assertEqual(snapshot["total"], 1)
        self.assertEqual(snapshot["usage"]["metered_turns"], 1)
        self.assertNotIn("items", snapshot)
        self.chats.finish(self.cid, second, "失败", "failed")
        result = self.client.get("/api/operations?days=1&state=failed").json()
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["matched"], 1)
        self.assertNotIn("requests", result["items"][0]["metrics"])
        self.assertEqual(result["usage"]["total_tokens"], 455)
        self.assertEqual(result["models"][0]["turns"], 1)

    def test_counts_track_current_review_and_do_not_duplicate_reissues(self):
        tid = self.reserve()
        job = import_source(
            self.chats, self.cid, tid, "原始文件名.txt", io.BytesIO(b"phone=13800000001")
        )
        claim(self.store, job, "执行", "local", {})
        execute(self.store, job, "执行", "local")
        self.chats.publish(self.cid, tid, self.store.get(job))
        self.chats.finish(self.cid, tid, "完成", "done")
        out = self.chats.get(self.cid)["turns"][0]["artifacts"][0]
        another = self.reserve()
        self.chats.reuse(self.cid, another, [out["id"]])
        self.chats.finish(self.cid, another, "重新提供", "done")
        stats = self.client.get("/api/operations").json()
        self.assertEqual(stats["outputs"]["available"], 1)
        self.assertEqual(stats["outputs"]["made"], 1)
        self.client.post(
            "/api/reviews/" + out["review_id"] + "/decision",
            json={"version": 1, "decision": "revoked", "reason": "收回"},
        ).raise_for_status()
        stats = self.client.get("/api/operations").json()
        self.assertEqual(stats["outputs"]["available"], 0)
        self.assertEqual(stats["outputs"]["held"], 1)
        raw = self.client.get("/api/operations/export").content.decode("utf-8-sig")
        self.assertNotIn("原始文件名", raw)
        self.assertNotIn("合成要求", raw)
        self.assertNotIn("13800000001", raw)
        self.assertEqual(len(list(csv.reader(io.StringIO(raw)))), 3)

    def test_empty_filter_paging_and_prior_data(self):
        self.assertEqual(self.client.get("/api/operations").json()["total"], 0)
        self.assertEqual(self.client.get("/api/operations?days=6").status_code, 422)
        for i in range(3):
            tid = self.reserve(str(i))
            self.chats.finish(self.cid, tid, "已回复", "answered")
        with self.store.connection(True) as db:
            db.execute("DELETE FROM turn_stats WHERE turn=?", (tid,))
        results = self.client.get("/api/operations?limit=1&offset=1").json()
        self.assertEqual(len(results["items"]), 1)
        self.assertEqual(results["items"][0]["question"], "1")
        self.assertEqual(results["total"], 3)
        self.assertEqual(results["timed_turns"], 2)
        self.assertEqual(self.chats.get(self.cid)["turns"][-1]["metrics"], {})
