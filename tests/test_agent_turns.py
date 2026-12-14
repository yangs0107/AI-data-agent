"""Exercise the persisted plan, provider interruption, and per-file decisions."""

import asyncio
import io
import os
import tempfile
import threading
import unittest
import uuid
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.agent.orchestrator import import_source, process_turn
from backend.workspace.conversation_store import Conversations, unfinished
from backend.agent.task_router import Decision, FileInstruction
from backend.gateway.model_gateway import configured
from backend.gateway.http_server import make_app


class TurnTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"OPENAI_API_KEY": "test-only"}))
        app = make_app(root)
        self.client = self.enterContext(TestClient(app))
        self.store = app.state.store
        self.chats = app.state.chats
        self.cid = uuid.uuid4().hex
        self.url = "/api/chats/" + self.cid
        self.profile = configured(self.store, "openai")

    def reserve(self, text="两份都处理。", files=()):
        tid, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, text, "sdk")
        ids = [
            import_source(self.chats, self.cid, tid, f"{i}.txt", io.BytesIO(body.encode()))
            for i, body in enumerate(files)
        ]
        self.chats.model(tid, self.profile)
        return tid, ids

    def last(self):
        return self.client.get(self.url).json()["turns"][-1]

    @staticmethod
    def worker(work, *args, **kwargs):
        work.call("inspect_asset", work.inspect)
        if work.read_only:
            return "已检查"
        work.call("lookup_policy", work.policy)
        if work.missing:
            work.call("request_input", work.ask)
        else:
            work.call("make_preview", work.generate)
            work.call("verify_preview", work.verify)
        return "完成"

    def perform(
        self,
        tid,
        new,
        action,
        targets,
        text="",
        instructions=(),
        rules=(),
        worker=None,
        revision_target=None,
    ):
        refs = {f"F{i}": s["id"] for i, s in enumerate(self.chats.get(self.cid)["sources"], 1)}
        plan = Decision(
            action=action,
            targets=targets,
            reply="",
            task=text,
            policy_id=None,
            sample="none",
            instructions=instructions,
            field_rules=rules,
        )
        with (
            patch("backend.agent.orchestrator.decide", return_value=(plan, refs)),
            patch("backend.agent.orchestrator.run_model", side_effect=self.worker),
            patch("backend.agent.file_agent.run_model", side_effect=worker or self.worker),
        ):
            process_turn(
                self.chats, self.cid, tid, text, self.profile, new, revision_target=revision_target
            )

    def test_rework_card_pins_version_even_when_router_selects_another_source(self):
        mode = self.client.get("/api/reviews").json()["settings"]
        self.client.put("/api/reviews/settings", json=mode | {"enabled": True}).raise_for_status()
        tid, ids = self.reserve(
            files=["手机=13800000001\n邮箱=test@example.test", "手机=13900001111"]
        )
        self.perform(tid, ids, "process", ["F1", "F2"], "按知识库生成")
        first = self.last()["artifacts"][0]
        other_run = self.store.get(ids[1])["run"]
        self.client.post(
            f"/api/reviews/{first['review_id']}/decision",
            json={"decision": "rejected", "version": 1, "reason": "手机号全部遮挡。"},
        ).raise_for_status()
        tid, _ = self.reserve("按意见重做")
        self.perform(tid, [], "process", ["F2"], "按意见重做", revision_target=first["id"])
        turn = self.last()
        self.assertEqual(turn["scope"], ids[:1])
        self.assertEqual(self.store.get(ids[1])["run"], other_run)
        new = turn["artifacts"][0]
        self.assertEqual((new["revision"], new["review_state"]), (2, "pending"))
        self.assertIn("apply_review", [e["name"] for e in turn["events"]])
        preview = self.client.get(f"/api/reviews/{new['review_id']}/preview")
        self.assertEqual(preview.text, "手机=***\n邮箱=***@example.test")
        tid, _ = self.reserve("再次重试旧版")
        self.perform(tid, [], "process", ["F1"], revision_target=first["id"])
        self.assertEqual(self.last()["state"], "needs_input")
        self.assertFalse(self.last()["artifacts"])

    def test_different_actions_and_rules_are_scoped_to_their_attachments(self):
        tid, ids = self.reserve(files=["手机=13800000001"] * 3)
        targets = ["F1", "F2", "F3"]
        instructions = [
            FileInstruction(
                target=ref,
                action="inspect" if ref == "F2" else "process",
                task="按本份规则处理",
                policy_id=None,
                field_rules=[{"field": "phone", "method": "redact"}] if ref == "F1" else [],
            )
            for ref in targets
        ]
        self.perform(
            tid,
            ids,
            "process",
            targets,
            "第一份手机全部遮挡，第二份只检查，第三份按默认处理",
            instructions,
        )
        result = self.last()
        self.assertEqual(
            [x["state"] for x in result["work_items"]], ["verified", "answered", "verified"]
        )
        self.assertFalse(self.store.get(ids[1])["run"])
        data = [
            self.chats.output(self.cid, a["id"])[1].read_text(encoding="utf-8")
            for a in result["artifacts"]
        ]
        self.assertEqual(data, ["手机=***", "手机=138****0001"])
        repeat, _ = self.reserve("取回原来的两份")
        self.perform(repeat, [], "deliver", ["D1", "D2"])
        self.assertEqual(
            [a["id"] for a in self.last()["artifacts"]], [a["id"] for a in result["artifacts"]]
        )
        self.assertTrue(all(a["reused"] for a in self.last()["artifacts"]))
        self.assertEqual(len(self.client.get("/api/portal").json()["outputs"]), 2)

    def test_wrong_multi_target_decisions_stop_before_processing_or_reuse(self):
        text = "只处理 F1 和 F2。"
        tid, ids = self.reserve(text, files=["手机=13800000001"] * 3)
        self.perform(tid, ids, "process", ["F3"], text)
        self.assertEqual(self.last()["state"], "needs_input")
        self.assertIn("target_mismatch", [e["name"] for e in self.last()["events"]])
        self.assertFalse(any(self.store.get(jid)["run"] for jid in ids))

        tid, _ = self.reserve("都生成")
        self.perform(tid, [], "process", ["F1", "F2", "F3"], "都生成")
        self.assertEqual(len(self.last()["artifacts"]), 3)
        for targets in (["D1"], ["D1", "D3"], ["D1", "D2", "D3"]):
            text = "取回 D1、D2。"
            tid, _ = self.reserve(text)
            self.perform(tid, [], "deliver", targets, text)
            self.assertEqual(self.last()["state"], "needs_input")
            self.assertIn("target_mismatch", [e["name"] for e in self.last()["events"]])
            self.assertFalse(self.last()["artifacts"])
        tid, _ = self.reserve(text)
        self.perform(tid, [], "deliver", ["D2", "D1"], text)
        self.assertEqual({a["ref"] for a in self.last()["artifacts"]}, {"D1", "D2"})

    def test_followup_after_restart_resumes_only_the_unfinished_file(self):
        tid, ids = self.reserve(files=["手机=13800000001", "部门=测试部"])
        self.perform(tid, ids, "process", ["F1", "F2"], "按知识库生成")
        first = self.last()
        self.assertEqual(first["state"], "needs_input")
        published = self.store.get(ids[0])["run"]
        self.chats = Conversations(self.store)
        self.chats.recover()
        for _ in range(9):
            q, _ = self.reserve("还有哪些规则")
            self.chats.finish(self.cid, q, "规则答疑", "answered")
        self.assertEqual(list(unfinished(self.chats.get(self.cid))), [ids[1]])
        text = first["suggestions"][0]
        tid, _ = self.reserve(text)
        self.perform(tid, [], "resume", ["F2"], text, rules=[{"field": "部门", "method": "redact"}])
        self.assertEqual(self.last()["state"], "done")
        self.assertEqual(self.last()["scope"], [ids[1]])
        self.assertEqual(self.store.get(ids[0])["run"], published)
        self.assertFalse(unfinished(self.chats.get(self.cid)))
        refused, _ = self.reserve("继续")
        self.perform(refused, [], "resume", ["F1"])
        self.assertFalse(self.last()["artifacts"])
        self.assertEqual(self.store.get(ids[0])["run"], published)

    def test_cancel_mid_batch_keeps_verified_version_and_skips_queue(self):
        tid, ids = self.reserve(files=["手机=13800000001"] * 3)
        started, release = threading.Event(), threading.Event()

        def block(work, *args, **kwargs):
            if work.jid == ids[1]:
                started.set()
                release.wait(5)
            return self.worker(work)

        worker = threading.Thread(
            target=self.perform,
            args=(tid, ids, "process", ["F1", "F2", "F3"]),
            kwargs={"worker": block},
        )
        worker.start()
        try:
            self.assertTrue(started.wait(5))
            self.assertEqual(
                [x["state"] for x in self.last()["work_items"]], ["verified", "running", "queued"]
            )
            route = f"/turns/{tid}/cancel"
            self.assertEqual(
                self.client.post("/api/chats/" + uuid.uuid4().hex + route).status_code, 404
            )
            self.assertEqual(self.client.post(self.url + route).json()["state"], "cancelling")
        finally:
            release.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        result = self.last()
        self.assertEqual(result["state"], "cancelled")
        self.assertEqual(
            [i["state"] for i in result["work_items"]], ["verified", "cancelled", "cancelled"]
        )
        self.assertEqual([a["job"] for a in result["artifacts"]], ids[:1])
        self.assertEqual(self.store.get(ids[1])["state"], "cancelled")
        self.assertFalse(self.store.get(ids[2])["run"])
        self.assertEqual(self.client.post(self.url + route).json()["state"], "cancelled")

    def test_stop_during_model_request_cancels_in_flight_sdk_call(self):
        tid, ids = self.reserve(files=["手机=13800000001"])
        waiting, interrupted = threading.Event(), threading.Event()

        async def slow(*args, **kwargs):
            waiting.set()
            try:
                await asyncio.sleep(20)
            finally:
                interrupted.set()

        with patch("agents.Runner.run", new=slow):
            worker = threading.Thread(
                target=process_turn, args=(self.chats, self.cid, tid, "脱敏", self.profile, ids)
            )
            worker.start()
            self.assertTrue(waiting.wait(6))
            self.chats.cancel(self.cid, tid)
            worker.join(4)
        self.assertTrue(interrupted.is_set())
        self.assertEqual(self.last()["state"], "cancelled")
        self.assertFalse(self.store.get(ids[0])["run"])

    def test_stop_queued_turn_releases_chat_without_late_work(self):
        tid, ids = self.reserve(files=["手机=13800000001"])
        self.assertEqual(self.chats.cancel(self.cid, tid), "cancelled")
        next_tid, _ = self.reserve("这次只问问题")
        with patch("backend.agent.orchestrator.decide") as decide:
            process_turn(self.chats, self.cid, tid, "生成", self.profile, ids)
        decide.assert_not_called()
        self.assertEqual(self.last()["id"], next_tid)
        self.assertEqual(self.last()["state"], "running")
        self.assertFalse(self.store.get(ids[0])["run"])

    def test_unrecognized_text_is_not_released_as_a_masked_copy(self):
        tid, ids = self.reserve(files=["这段文字没有可识别的联系方式。"])
        self.perform(tid, ids, "process", ["F1"], "外发脱敏")
        turn = self.last()
        self.assertEqual(turn["state"], "needs_input")
        self.assertIn("未识别", turn["answer"])
        self.assertFalse(turn["artifacts"])

    def test_choice_for_another_column_cannot_resolve_a_missing_rule(self):
        tid, ids = self.reserve(files=["手机=13800000001\n部门=测试部"])

        def worker(work, *args, **kwargs):
            result, _ = work.configure({"choices": {"部门": "redact"}})
            self.assertEqual(result["state"], "needs_input")
            return self.worker(work)

        self.perform(
            tid,
            ids,
            "process",
            ["F1"],
            "手机全部遮挡，部门没规则先问我。",
            rules=[{"field": "部门", "method": "redact"}],
            worker=worker,
        )
        self.assertEqual(self.last()["state"], "needs_input")
        self.assertFalse(self.last()["artifacts"])

    def test_retry_after_project_conflict_can_reset_to_mandatory_treatment(self):
        tid, ids = self.reserve(files=["手机=13800000001"])
        project = self.client.post("/api/projects", json={"name": "合成项目"}).json()["id"]
        self.client.post(
            "/api/projects/assign", json={"ids": ids, "project": project}
        ).raise_for_status()
        self.client.put(
            "/api/projects/" + project + "/requirements",
            json={"version": 0, "redact": ["phone"], "require_review": False},
        ).raise_for_status()
        self.perform(
            tid,
            ids,
            "process",
            ["F1"],
            "手机号换成一致代号，生成副本。",
            rules=[{"field": "phone", "method": "pseudonym"}],
        )
        self.assertEqual(self.last()["state"], "needs_input")
        self.assertIn("项目要求", self.last()["answer"])
        next_turn, _ = self.reserve("就按项目要求继续处理。")
        self.perform(next_turn, [], "resume", ["F1"], "就按项目要求继续处理。")
        released = self.last()
        self.assertEqual(released["state"], "done", released["answer"])
        self.assertEqual(
            self.chats.output(self.cid, released["artifacts"][0]["id"])[1].read_text(
                encoding="utf-8"
            ),
            "手机=***",
        )

    def test_individual_instructions_are_honored_even_when_model_drops_the_choice(self):
        tid, ids = self.reserve(files=["手机=13800000001", "手机=13900000002"])
        items = [
            FileInstruction(
                target=f"F{i}", action="process", task="按需处理", policy_id=None, field_rules=[]
            )
            for i in (1, 2)
        ]
        self.perform(
            tid,
            ids,
            "process",
            ["F1", "F2"],
            "第一份 0.txt 的手机号全部遮挡，生成副本。第二份 1.txt 只检查字段，先不要生成。",
            items,
        )
        result = self.last()
        self.assertEqual([r["state"] for r in result["work_items"]], ["verified", "answered"])
        self.assertFalse(self.store.get(ids[1])["run"])
        self.assertEqual(
            self.chats.output(self.cid, result["artifacts"][0]["id"])[1].read_text(
                encoding="utf-8"
            ),
            "手机=***",
        )

    def test_use_specific_old_document_settings_not_the_latest_or_other_attachment(self):
        tid, ids = self.reserve(
            files=["手机=13800000001\n邮箱=qa@example.test", "手机=13900000002"]
        )
        self.perform(tid, ids, "process", ["F1"], "手机号全部遮挡。")
        first = self.last()["artifacts"][0]
        second, _ = self.reserve()
        self.perform(second, [], "process", ["F1"], "手机号保留前三后四，邮箱全部遮挡。")
        wrong, _ = self.reserve()
        self.perform(wrong, [], "process", ["F2"], "沿用附件 F1 第 1 版的字段规则，生成新版。")
        self.assertEqual(self.last()["state"], "needs_input")
        self.assertFalse(self.store.get(ids[1])["run"])
        third, _ = self.reserve()
        self.perform(third, [], "process", ["F1"], "请沿用附件 F1 第 1 版的规则生成第 3 版。")
        latest = self.last()["artifacts"][0]
        self.assertEqual(latest["revision"], 3)
        self.assertEqual(latest["evidence"]["report"]["rules_revision"], 1)
        self.assertEqual(
            self.chats.output(self.cid, latest["id"])[1].read_bytes(),
            self.chats.output(self.cid, first["id"])[1].read_bytes(),
        )
        self.client.post(
            "/api/reviews/" + first["review_id"] + "/decision",
            json={"decision": "revoked", "version": 1, "reason": "停用旧版"},
        ).raise_for_status()
        cancelled, _ = self.reserve()
        self.perform(cancelled, [], "process", ["F1"], "沿用第一版的规则再生成。")
        self.assertFalse(self.last()["artifacts"])
        self.assertIn("撤回", self.last()["answer"])

    def test_ordinary_revision_inherits_masks_until_requested_reset(self):
        tid, ids = self.reserve(files=["手机号=13800000001\n邮箱=qa@example.test"])
        self.perform(tid, ids, "process", ["F1"], "手机号全部遮挡，邮箱全部遮挡。")
        v1 = self.last()["artifacts"][0]
        second, _ = self.reserve("手机号只保留后四位。")
        self.perform(second, [], "process", ["F1"], "手机号只保留后四位。")
        v2 = self.last()["artifacts"][0]
        third, _ = self.reserve("恢复默认规则重新生成。")
        self.perform(third, [], "process", ["F1"], "恢复默认规则重新生成。")
        v3 = self.last()["artifacts"][0]
        contents = [
            self.chats.output(self.cid, r["id"])[1].read_text(encoding="utf-8")
            for r in [v1, v2, v3]
        ]
        self.assertEqual(
            contents,
            [
                "手机号=***\n邮箱=***",
                "手机号=*******0001\n邮箱=***",
                "手机号=138****0001\n邮箱=***@example.test",
            ],
        )

    def test_generated_candidates_are_checked_even_if_model_omits_verification(self):
        def worker(work, *args, **kwargs):
            work.call("make_preview", work.generate)
            return "无需核验"

        tid, ids = self.reserve(files=["手机=13800000001"])
        self.perform(tid, ids, "process", ["F1"], "生成", worker=worker)
        result = self.last()
        self.assertEqual(result["state"], "done")
        self.assertNotIn("无需核验", result["answer"])
        self.assertTrue(result["artifacts"][0]["evidence"]["report"]["passed"])
        self.assertIn("verify_preview", [e["name"] for e in result["events"]])

    def test_error_after_successful_tool_does_not_discard_verified_file(self):
        from agents.exceptions import MaxTurnsExceeded
        from backend.agent import file_agent as runtime

        tid, ids = self.reserve(files=["手机=13800000001"])

        def verified_then_error(work, *args, **kwargs):
            self.worker(work)
            with patch.object(runtime, "run_agent", side_effect=MaxTurnsExceeded("end")):
                return original(work, *args, **kwargs)

        original = runtime.run_model
        self.perform(tid, ids, "process", ["F1"], "生成", worker=verified_then_error)
        result = self.last()
        self.assertEqual(result["state"], "done")
        self.assertTrue(result["artifacts"][0]["evidence"]["report"]["passed"])
