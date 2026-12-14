"""Structured clarification must continue exactly the selected files with their original policies."""

import io
import json
import tempfile
import time
import unittest
import uuid
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.agent.orchestrator import import_source, process_turn
from backend.agent.task_router import Decision
from backend.gateway.model_gateway import configured
from backend.documents.text_detection import RecognizedDocument, Span, check_value
from backend.documents.field_rules import DEFAULT
from backend.gateway.http_server import make_app


class Confirmation(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict("os.environ", {"OPENAI_API_KEY": "test-only"}))
        app = make_app(root)
        self.client = self.enterContext(TestClient(app))
        self.chats = app.state.chats
        self.store = app.state.store
        self.cid = uuid.uuid4().hex

    @staticmethod
    def worker(work, *a, **k):
        work.call("inspect_asset", work.inspect)
        work.call("lookup_policy", work.policy)
        if work.missing:
            work.call("request_input", work.ask)
        else:
            work.call("make_preview", work.generate)
            work.call("verify_preview", work.verify)
        return "核验通过"

    def prepare(self, bodies):
        tid, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, "请处理所有文件", "sdk")
        jobs = [
            import_source(self.chats, self.cid, tid, name, io.BytesIO(data.encode()))
            for name, data in bodies
        ]
        files = {f"F{i}": j for i, j in enumerate(jobs, 1)}
        decision = Decision(
            action="process",
            targets=list(files),
            task="按已有规则生成",
            reply="",
            policy_id=None,
            sample="none",
        )
        with (
            patch("backend.agent.orchestrator.decide", return_value=(decision, files)),
            patch("backend.agent.file_agent.run_model", side_effect=self.worker),
        ):
            process_turn(self.chats, self.cid, tid, "按已有规则生成", configured(self.store), jobs)
        turn = self.chats.get(self.cid)["turns"][-1]
        self.assertEqual(turn["state"], "needs_input")
        return turn, jobs

    def reply(self, turn, selections, key=None):
        with patch("backend.agent.file_agent.run_model", side_effect=self.worker):
            response = self.client.post(
                f"/api/chats/{self.cid}/turns",
                data={
                    "client_key": key or uuid.uuid4().hex,
                    "provider": "openai",
                    "text": "确认选择",
                    "field_reply": json.dumps(dict(turn=turn["id"], selections=selections)),
                },
            )
            self.assertEqual(response.status_code, 202, response.text)
            tid = response.json()["turn"]
            for _ in range(250):
                latest = next(t for t in self.chats.get(self.cid)["turns"] if t["id"] == tid)
                if latest["state"] != "running":
                    return latest
                time.sleep(0.02)
        self.fail("续做超时")

    def test_different_methods_and_retry_do_not_reprocess_completed_files(self):
        turn, jobs = self.prepare(
            [
                (
                    "甲.csv",
                    "备注,部门,手机\n无,技术部,13800000001\n回访 13900000002,测试部,13800000003",
                ),
                ("乙.json", '{"组织":{"部门":"测试部","员工姓名":"示例甲"}}'),
                ("丙.txt", "手机=13800000009"),
            ]
        )
        self.assertEqual(len(turn["artifacts"]), 1)
        self.assertEqual(
            [q["names"] for q in turn["work_items"][0]["questions"]], [["备注"], ["部门"]]
        )
        done_run = self.store.get(jobs[2])["run"]
        keys = {jobs[0]: ["keep", "redact"], jobs[1]: ["keep"]}
        client_key = uuid.uuid4().hex
        result = self.reply(turn, keys, client_key)
        self.assertEqual(result["state"], "done", result["answer"])
        self.assertEqual(result["scope"], jobs[:2])
        text = [
            self.chats.output(self.cid, item["id"])[1].read_text(encoding="utf-8")
            for item in result["artifacts"]
        ]
        self.assertIn("回访 139****0002,***,138****0003", text[0])
        self.assertEqual(json.loads(text[1]), {"组织": {"部门": "测试部", "员工姓名": "***"}})
        self.assertEqual(self.store.get(jobs[2])["run"], done_run)
        self.assertEqual(self.reply(turn, keys, client_key)["id"], result["id"])
        stale = self.reply(turn, keys)
        self.assertFalse(stale["artifacts"])
        self.assertIn("变化", stale["answer"])

    def test_unknown_field_and_invalid_choices_are_rejected_for_whole_set(self):
        turn, jobs = self.prepare([("a.txt", "部门=研发部"), ("b.txt", "审批组=测试组")])
        for values in (
            {jobs[0]: ["keep"], jobs[1]: ["phone_edges"]},
            {jobs[0]: []},
            {uuid.uuid4().hex: ["keep"]},
        ):
            invalid = self.reply(turn, values)
            self.assertFalse(invalid["artifacts"])
            self.assertEqual(invalid["state"], "needs_input")
        first = self.reply(turn, {jobs[0]: ["redact"]})
        second = self.reply(turn, {jobs[1]: ["keep"]})
        self.assertEqual(first["scope"], jobs[:1])
        self.assertEqual(second["scope"], jobs[1:])

    def test_preserved_notes_still_mask_embedded_personal_data(self):
        rules = DEFAULT | {"field:备注": "keep"}
        for raw, ext in [
            ('{"备注":"回电 13800000001，邮箱 qa@example.test"}', "json"),
            ("备注=回电 13800000001，邮箱 qa@example.test", "txt"),
            ("备注,姓名\n回电 13800000001，邮箱 qa@example.test,合成甲", "csv"),
        ]:
            doc = RecognizedDocument(raw.encode(), ext, rules)
            out = doc.make(rules)
            self.assertIn(b"138****0001", out)
            self.assertIn(b"***@example.test", out)
            self.assertTrue(doc.verify(out, rules)["passed"])

    def test_independent_rescan_catches_a_missed_identifier(self):
        value = "回访 13800000001"
        self.assertFalse(check_value(value, value, [], DEFAULT)[0])
        self.assertTrue(
            check_value("13900001111", "13900001111", [Span(0, 11, "工单号")], DEFAULT)[0]
        )
