"""The host must verify the goal even when the model takes a shortcut."""

import io
import uuid
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from tests import test_agent_turns as turns
from tests import test_intake_parity as intake
from backend.agent.task_router import Decision
from backend.agent.orchestrator import process_turn
from backend.workspace.conversation_store import unfinished

SAMPLE = "手机=13800000001"
ALL = "处理这两份文件，全部通过才打包。"


class TurnContract(unittest.TestCase):
    def setUp(self):
        self.flow = t = turns.TurnTests()
        t.setUp()
        self.addCleanup(t.doCleanups)

    def answer(self, text, reply, inputs=()):
        t = self.flow
        tid, ids = t.reserve(text, inputs)
        selected = Decision(
            action="answer", reply=reply, task="", targets=[], sample="none", policy_id=None
        )
        refs = {f"F{i}": jid for i, jid in enumerate(ids, 1)}
        with patch("backend.agent.orchestrator.decide", return_value=(selected, refs)):
            process_turn(t.chats, t.cid, tid, text, t.profile, ids)
        return t.last()

    def test_claiming_delivery_does_not_create_or_announce_a_copy(self):
        turn = self.answer("请生成文件。", "已经生成并核验通过，可以下载。", [SAMPLE])
        self.assertNotIn("可以下载", turn["answer"])
        self.assertFalse(turn["artifacts"])
        self.assertEqual(turn["state"], "needs_input")

    def test_previous_report_has_the_last_word_on_counts_and_delivery(self):
        t = self.flow
        tid, ids = t.reserve("仅检查", [SAMPLE])
        t.perform(tid, ids, "inspect", ["F1"], "仅检查手机号。")
        previous = t.last()
        self.assertEqual(previous["report_ref"], "I1")
        for claim in ("F1 命中 77 个手机号。", "没有检出手机号。", "外发版已准备好，请查收附件。"):
            with self.subTest(claim=claim):
                answer = self.answer("查看已保存的 I1 检查报告，F1 命中多少个手机号？", claim)
                self.assertIn("手机号 1 项", answer["answer"])
                self.assertNotIn(claim, answer["answer"])
                self.assertEqual(answer["reports"][0]["ref"], "I1")
                self.assertFalse(answer["artifacts"])
                self.assertFalse(answer["work_items"])

    def test_wrong_attachment_limit_is_replaced_by_the_host_value(self):
        limit = self.flow.client.get("/api/info").json()["limits"]["attachments"]
        for question in (
            "你支持一次处理多少份附件？",
            "一次可以上传几个文件？",
            "单轮附件数量上限是多少？",
        ):
            turn = self.answer(question, "每次可以处理 78 份文档和图片。")
            self.assertIn(f"{limit} 份", turn["answer"])
            self.assertNotIn("78", turn["answer"])

    def test_workspace_statistics_have_independent_counts(self):
        t = self.flow
        q = "工作区现在有几份副本待复核？"
        empty = self.answer(q, "37 份待审核")
        self.assertIn("0 份", empty["answer"])
        t.client.put(
            "/api/reviews/settings",
            json=t.client.get("/api/reviews").json()["settings"] | {"enabled": True},
        ).raise_for_status()
        tid, ids = t.reserve(files=[SAMPLE])
        t.perform(tid, ids, "process", ["F1"], "生成副本")
        one = self.answer(q, "37 份待审核")
        self.assertIn("1 份", one["answer"])
        self.assertNotIn("37", one["answer"])
        for text in ("工作区里有多少份待人工复核的副本？", "查一下当前待审数量。"):
            self.assertIn("1 份", self.answer(text, "有 37 份待审。")["answer"])

    def test_status_answer_uses_the_specific_delivery_and_current_review(self):
        t = self.flow
        tid, ids = t.reserve(files=[SAMPLE])
        t.perform(tid, ids, "process", ["F1"], "生成外发副本")
        original = t.last()["artifacts"][0]
        self.assertIn("允许下载", self.answer("F1 的文件是否可以下载？", "不可以")["answer"])
        t.client.post(
            "/api/reviews/" + original["review_id"] + "/decision",
            json=dict(version=1, decision="revoked", reason="收回"),
        ).raise_for_status()
        current = self.answer("D1 现在可以下载吗？", "已经放行，可以下载。")
        self.assertIn("撤回", current["answer"])
        self.assertFalse(current["artifacts"])

    def test_answer_without_observation_cannot_invent_numbers(self):
        turn = self.answer("只检查 F1 的手机号有几项，不生成。", "已查到 77 个手机号。", [SAMPLE])
        self.assertNotIn("77", turn["answer"])
        self.assertIn("手机号", turn["answer"])
        self.assertTrue(turn["work_items"][0]["observations"])
        self.assertFalse(turn["artifacts"])

    def test_query_cannot_reuse_a_prior_write(self):
        t = self.flow
        tid, ids = t.reserve(files=[SAMPLE])
        t.perform(tid, ids, "process", ["F1"], "生成副本")
        before = t.store.get(ids[0])["run"]
        text = "你可以做什么工作？"
        next_id, _ = t.reserve(text)
        t.perform(next_id, [], "process", ["F1"], text)
        self.assertEqual(t.last()["action"], "answer")
        self.assertIn("视频", t.last()["answer"])
        self.assertFalse(t.last()["artifacts"])
        self.assertEqual(t.store.get(ids[0])["run"], before)

    def test_cancel_pending_survives_reload_and_ignores_old_rules(self):
        t = self.flow
        first, _ = t.reserve("下一份附件的手机号全部遮挡。")
        t.chats.plan(first, "await_file")
        t.chats.remember_rules(first, [{"field": "phone", "method": "redact"}])
        t.chats.finish(t.cid, first, "请上传附件", "waiting_file")
        text = "撤销刚才的要求，换个任务。"
        tid, _ = t.reserve(text)
        with patch("backend.agent.orchestrator.decide") as route:
            process_turn(t.chats, t.cid, tid, text, t.profile, [])
            route.assert_not_called()
        self.assertEqual(t.last()["action"], "cancel_pending")
        self.assertFalse(unfinished(t.chats.get(t.cid)))
        text = "按默认规则生成。"
        tid, ids = t.reserve(text, [SAMPLE])
        t.perform(tid, ids, "process", ["F1"], text)
        a = t.last()["artifacts"][0]
        self.assertEqual(
            t.client.get(t.url + "/outputs/" + a["id"] + "/download").content.decode(),
            "手机=138****0001",
        )

    def test_conditional_zip_waits_for_resume_then_rechecks_all_versions(self):
        t = self.flow
        tid, ids = t.reserve(ALL, [SAMPLE, "手机=13800000002"])

        def first_only(work, *a, **kw):
            if work.jid == ids[1]:
                raise RuntimeError("simulated interruption")
            return t.worker(work)

        t.perform(tid, ids, "process", ["F1", "F2"], ALL, worker=first_only)
        first = t.last()
        self.assertEqual(len(first["artifacts"]), 1)
        self.assertFalse(first["plan"]["bundle"]["ready"])
        self.assertEqual(t.client.get(t.url + f"/turns/{tid}/download").status_code, 409)
        again, new = t.reserve("只继续上次未完成的附件")
        t.perform(again, new, "process", ["F2"], "只继续上次未完成的附件")
        second = t.last()
        self.assertTrue(second["plan"]["bundle"]["ready"], second)
        self.assertEqual(second["plan"]["bundle"]["total"], 2)
        url = t.url + f"/turns/{again}/download"
        download = t.client.get(url)
        self.assertEqual(download.status_code, 200, download.content[:200])
        with ZipFile(io.BytesIO(download.content)) as z:
            self.assertEqual(len(z.namelist()), 2)
            self.assertTrue(all(b"138****" in z.read(name) for name in z.namelist()))
        rid = first["artifacts"][0]["review_id"]
        t.client.post(
            "/api/reviews/" + rid + "/decision",
            json=dict(version=1, decision="revoked", reason="收回"),
        ).raise_for_status()
        self.assertFalse(t.last()["plan"]["bundle"]["ready"])
        self.assertEqual(t.client.get(url).status_code, 409)

    def test_batch_goal_disallows_incomplete_initial_selection(self):
        t = self.flow
        tid, ids = t.reserve(ALL, [SAMPLE, "手机=13800000002"])
        t.perform(tid, ids, "process", ["F1"], ALL)
        self.assertEqual(t.last()["state"], "needs_input")
        self.assertFalse(t.last()["artifacts"])


class CapabilityLoop(unittest.TestCase):
    def test_normal_sdk_final_message_is_not_lost(self):
        c = intake.IntakeParity()
        c.setUp()
        self.addCleanup(c.doCleanups)
        count = []
        answer = "我可以检查文档和图片、处理视频、核验脱敏副本。"

        async def scripted(model, *a, **kw):
            count.append(kw["input"])
            if len(count) == 1:
                message = intake.ResponseFunctionToolCall(
                    name="describe_capabilities",
                    arguments="{}",
                    type="function_call",
                    call_id="act",
                )
            elif len(count) == 2:
                message = intake.ResponseOutputMessage(
                    id="msg",
                    role="assistant",
                    status="completed",
                    type="message",
                    content=[
                        intake.ResponseOutputText(type="output_text", text=answer, annotations=[])
                    ],
                )
            else:
                raise AssertionError("无需再次提交已经有效的能力答复")
            return intake.ModelResponse(
                output=[message], usage=intake.Usage(requests=1), response_id=None
            )

        cid = uuid.uuid4().hex
        with patch.object(intake.OpenAIResponsesModel, "get_response", new=scripted):
            c.client.post(
                f"/api/chats/{cid}/turns",
                data=dict(client_key=uuid.uuid4().hex, text="你可以做什么工作？"),
            ).raise_for_status()
        turn = c.chats.get(cid)["turns"][0]
        self.assertEqual(turn["state"], "answered", turn)
        self.assertEqual(len(count), 2)
        self.assertIn("视频", turn["answer"])
        self.assertFalse(turn["artifacts"])
