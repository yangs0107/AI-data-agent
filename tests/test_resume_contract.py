"""Recheck resumed intent, persisted choices and the exact review version after interruptions."""

import asyncio
import json
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

from agents.tool_context import ToolContext

from backend.agent import resume, task_router
from backend.agent.cancellation import TurnCancelled
from backend.agent.orchestrator import process_turn
from backend.delivery.version_tools import DeliveryTools
from backend.documents.field_rules import InputError
from tests import test_agent_turns as turns


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.t = turns.TurnTests()
        self.t.setUp()
        self.addCleanup(self.t.doCleanups)

    def pause_at_plan(self, tid, action, steps=()):
        self.plan(tid, action, steps)
        if steps:
            self.t.chats.cancel(self.t.cid, tid)

    def pause(self):
        self.plan = self.t.chats.plan
        return patch.object(self.t.chats, "plan", side_effect=self.pause_at_plan)

    def rejected(self):
        t = self.t
        mode = t.client.get("/api/reviews").json()["settings"]
        t.client.put("/api/reviews/settings", json=mode | {"enabled": True}).raise_for_status()
        body = "回访单。手机：13800000021；备用 13800000022；邮箱 qa@example.test。工单号：13900001111。"
        tid, ids = t.reserve("按规则生成。", [body])
        t.perform(tid, ids, "process", ["F1"], "按规则生成。")
        first = t.last()["artifacts"][0]
        key = first["evidence"]["report"]["review_hits"][1]["key"]
        t.client.post(
            f"/api/reviews/{first['review_id']}/decision",
            json=dict(version=1, decision="rejected", marks=[key], reason="本地说明不要发给模型"),
        ).raise_for_status()
        return first, key

    def assert_review(self, old):
        t = self.t
        current = t.last()
        self.assertEqual(current["state"], "done", current["answer"])
        (new,) = current["artifacts"]
        self.assertEqual((new["revision"], new["review_state"]), (2, "pending"))
        self.assertEqual(new["evidence"]["report"]["review_mask_count"], 1)
        self.assertEqual(
            t.client.get(t.url + "/outputs/" + old["id"] + "/download").status_code, 409
        )
        self.assertEqual(
            t.client.get(t.url + "/outputs/" + new["id"] + "/download").status_code, 409
        )
        text = t.client.get(f"/api/reviews/{new['review_id']}/preview").text
        self.assertEqual(
            text,
            "回访单。手机：138****0021；备用 ***；邮箱 ***@example.test。工单号：13900001111。",
        )

    def repeat(self, **kwargs):
        t = self.t
        q = "只继续上次未完成的附件。"
        tid, _ = t.reserve(q)
        t.perform(tid, [], "resume", ["F1"], q, **kwargs)
        return t.last()

    def test_checked_position_has_an_actionable_local_contract(self):
        t = self.t
        first, key = self.rejected()
        info = DeliveryTools(t.store, t.chats.get(t.cid)).inspect("D1")
        self.assertEqual(info["mark_count"], 1)
        self.assertFalse(info["corrections"])
        for value in ("本地说明", "13800000022", key):
            self.assertNotIn(value, str(info))
        text = "请按附件 F1 第 1 版的退回意见重做，生成新版。"
        tid, _ = t.reserve(text)
        t.perform(tid, [], "clarify", [], text, revision_target=first["id"])
        self.assertIn("review_scope", [e["name"] for e in t.last()["events"]])
        self.assert_review(first)

    def test_explicit_card_with_new_rule_needs_clarification(self):
        t = self.t
        first, _ = self.rejected()
        text = "按意见重做，但是不要再遮第二个手机号。"
        tid, _ = t.reserve(text)
        t.perform(tid, [], "process", ["F1"], text, revision_target=first["id"])
        self.assertEqual(t.last()["state"], "needs_input")
        self.assertFalse(t.last()["artifacts"])

    def test_checked_position_survives_cancellation_before_and_after_claim(self):
        t = self.t
        first, _ = self.rejected()
        text = "按意见重做。"
        tid, _ = t.reserve(text)
        with self.pause():
            t.perform(tid, [], "revise", ["D1"], text, revision_target=first["id"])
        self.assertEqual(t.last()["state"], "cancelled")

        def interrupt(*args, **kwargs):
            raise TurnCancelled

        self.assertEqual(self.repeat(worker=interrupt)["state"], "cancelled")
        self.assertEqual(t.store.get(first["job"])["state"], "cancelled")
        with self.pause():
            self.assertEqual(self.repeat()["state"], "cancelled")
        t.chats.recover()
        self.repeat()
        self.assert_review(first)

    def test_confirmed_choice_survives_cancellation_before_claim(self):
        t = self.t
        tid, ids = t.reserve("请按知识库生成。", ["部门=合成部门"])
        t.perform(tid, ids, "process", ["F1"], "请按知识库生成。")
        self.assertEqual(t.last()["state"], "needs_input")
        next_id, _ = t.reserve("已确认。")
        with self.pause():
            process_turn(
                t.chats,
                t.cid,
                next_id,
                "已确认。",
                t.profile,
                [],
                field_reply={"turn": tid, "selections": {ids[0]: ["redact"]}},
            )
        self.assertEqual(t.last()["state"], "cancelled")
        restored = self.repeat()
        self.assertEqual(restored["state"], "done", restored["answer"])
        (output,) = restored["artifacts"]
        self.assertEqual(
            t.chats.output(t.cid, output["id"])[1].read_text(encoding="utf8"), "部门=***"
        )

    def test_pending_condition_is_rechecked_for_all_members_after_restart(self):
        t = self.t
        tid, ids = t.reserve("先检查再生成", ["手机=13800000001", "邮箱=qa@example.test"])
        steps = [
            dict(
                job=jid,
                action=action,
                task="生成",
                directives="按要求生成",
                field_rules=[],
                screening={"matched": action == "process"},
                screened_run="",
                screened_project=None,
                value_comparison=True,
                compared_run="",
                compared_project=None,
                bundle_goal={"origin": tid, "jobs": ids},
            )
            for jid, action in zip(ids, ("process", "inspect"))
        ]
        t.chats.plan(tid, "process", steps)
        t.chats.finish(t.cid, tid, "中断", "cancelled")
        t.chats.recover()
        request = dict(job=ids[0], task="继续", directives="继续", field_rules=[])
        restored = resume.restore(t.chats, tid, request)
        self.assertEqual(restored["bundle_goal"], steps[0]["bundle_goal"])
        self.assertEqual(restored["screening"], steps[0]["screening"])
        self.assertTrue(restored["value_comparison"])
        project = t.client.post("/api/projects", json={"name": "变更后的项目"}).json()["id"]
        t.client.post(
            "/api/projects/assign", json={"ids": ids[1:], "project": project}
        ).raise_for_status()
        with self.assertRaisesRegex(InputError, "已变化"):
            resume.restore(t.chats, tid, request)

    def test_legacy_plan_without_version_is_not_silently_downgraded(self):
        with patch.object(
            self.t.chats, "previous_request", return_value={"job": "j", "action": "process"}
        ):
            with self.assertRaisesRegex(InputError, "缺少"):
                resume.restore(self.t.chats, "old", {"job": "j"})

    def test_long_single_turn_clipping_keeps_search_reachable(self):
        t = self.t
        question = "请记住。" + ("合成样例。" * 250) + "交付渠道为演练云。"
        first, _ = t.reserve(question)
        t.chats.finish(t.cid, first, "已记录。", "answered")
        q = "上次的交付渠道是什么？"
        tid, _ = t.reserve(q)

        async def call(tool, args):
            data = json.dumps(args)
            ctx = ToolContext(
                context=None,
                tool_call_id=uuid.uuid4().hex,
                tool_name=tool.name,
                tool_arguments=data,
            )
            return await tool.on_invoke_tool(ctx, data)

        def fake(profile, agent, prompt, **kwargs):
            self.assertNotIn("演练云", prompt)
            self.assertTrue(json.loads(prompt)["history"][0]["truncated"])
            tools = {item.name: item for item in agent.tools}
            result = asyncio.run(
                call(
                    tools["search_conversation"],
                    dict(query="交付渠道", turn_number=1, offset=0, oldest_first=True),
                )
            )
            self.assertIn("演练云", str(result))
            choice = dict(
                action="answer",
                reply="演练云",
                task="",
                targets=[],
                sample="none",
                policy_id=None,
                field_rules=[],
            )
            asyncio.run(call(tools["route_turn"], choice))
            return SimpleNamespace(
                context_wrapper=SimpleNamespace(usage=SimpleNamespace(requests=2))
            )

        with patch.object(task_router, "run_agent", side_effect=fake):
            decision, _ = task_router.decide(
                t.store, t.chats.get(t.cid), tid, q, [], lambda *args: None, t.profile
            )
        self.assertEqual(decision.reply, "演练云")
