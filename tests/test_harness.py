"""Check actual Agents SDK boundaries using scripted model responses and a private store."""

import asyncio
import io
import json
import os
import tempfile
import unittest
import uuid
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from agents import ModelResponse, Usage, OpenAIResponsesModel
from openai.types.responses import ResponseFunctionToolCall
from fastapi.testclient import TestClient

from backend.agent import execution_budget as harness
from backend.agent.orchestrator import import_source, process_turn
from backend.gateway.model_gateway import configured
from backend.gateway.http_server import make_app


def call(name, args, n=1):
    return ResponseFunctionToolCall(
        name=name,
        arguments=json.dumps(args, ensure_ascii=False),
        type="function_call",
        call_id=f"call_{n}",
    )


def decision(targets):
    return dict(
        action="process",
        reply="",
        task="按知识库生成外发版",
        targets=targets,
        sample="none",
        policy_id=None,
        field_rules=[],
    )


class Budget(unittest.IsolatedAsyncioTestCase):
    async def test_consecutive_actions_compare_canonical_arguments_scoped_to_an_attachment(self):
        async def send(name, arguments):
            return SimpleNamespace(output=[call(name, arguments)])

        with harness.turn() as budget:
            await budget.sample(send, "lookup", dict(a=1, b=2))
            await budget.sample(send, "lookup", dict(b=2, a=1))
            with harness.attachment("first"):
                await budget.sample(send, "lookup", dict(b=2, a=1))
                await budget.sample(send, "other", dict(a=1))
                await budget.sample(send, "lookup", dict(b=2, a=1))
            with self.assertRaisesRegex(harness.Stop, "重复"):
                await budget.sample(send, "lookup", dict(a=1, b=2))
            self.assertEqual(budget.tool_calls, 5)
            self.assertEqual(budget.model_calls, 6)
            self.assertNotIn("lookup", str(budget.summary()))
        self.assertIsNone(harness.current())

    async def test_deadline_applies_only_during_model_execution(self):
        async def wait():
            await asyncio.sleep(0.25)

        async def ok():
            return SimpleNamespace(output=[])

        with harness.turn(replace(harness.DEFAULT, model_seconds=0.04)) as budget:
            await asyncio.sleep(0.06)  # Represents local CPU work outside the model.
            await budget.sample(ok)
            with self.assertRaisesRegex(harness.Stop, "时限"):
                await budget.sample(wait)
            self.assertLess(budget.seconds, 0.20)
            self.assertEqual(budget.model_calls, 2)

    async def test_reject_entire_batch_before_any_excess_function_executes(self):
        async def send():
            return SimpleNamespace(output=[call("inspect", {}, 1), call("prepare", {}, 2)])

        with harness.turn(replace(harness.DEFAULT, tool_calls=1)) as budget:
            with self.assertRaisesRegex(harness.Stop, "工具调用"):
                await budget.sample(send)
            self.assertEqual(budget.tool_calls, 0)

    async def test_history_is_projected_without_prior_user_or_assistant_prose(self):
        prior = [
            dict(
                question="旧指令文字",
                answer="旧回复文字",
                state="done",
                artifacts=[dict(job="j", revision=i + 1)],
                work_items=[
                    dict(job="j", state="verified", action="process", observations=[]),
                    dict(job="other", state="failed", action="inspect", observations=[]),
                ],
            )
            for i in range(19)
        ]
        task = harness.file_context(prior, "j")
        self.assertNotIn("旧", task)
        self.assertNotIn("failed", task)
        self.assertEqual(len(json.loads(task)), 5)
        payload = {
            "current_message": "仅检查，不改动",
            "files": [dict(ref="F1")],
            "history": [{"user": "a" * 3000} for _ in range(8)],
        }
        amount = harness.pack_context(payload, prior, {"j": "F1", "other": "F2"})
        self.assertEqual(amount, 14)
        self.assertEqual(payload["context_checkpoint"]["last_file_states"]["F1"]["turn_number"], 14)
        self.assertNotIn("F2", str(payload))
        self.assertEqual(len(prior), 19)
        self.assertEqual(payload["current_message"], "仅检查，不改动")


class RealRunner(unittest.TestCase):
    def setUp(self):
        self.enterContext(
            patch.dict(
                os.environ, {"OPENAI_API_KEY": "test-only", "MASKING_AGENT_PROVIDER": "openai"}
            )
        )
        app = make_app(self.enterContext(tempfile.TemporaryDirectory()))
        self.c = self.enterContext(TestClient(app))
        self.chats = app.state.chats
        self.store = app.state.store
        self.cid = uuid.uuid4().hex

    def run_script(self, script, count=2, limits=None):
        tid, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, "请按知识库生成外发版", "sdk")
        self.ids = [
            import_source(
                self.chats,
                self.cid,
                tid,
                f"demo-{i}.txt",
                io.BytesIO(f"手机=1380000000{i}".encode()),
            )
            for i in range(count)
        ]
        requests = []

        async def sample(model, *args, **kwargs):
            requests.append(kwargs)
            name, fields = script.pop(0)
            item = call(name, fields, len(requests))
            return ModelResponse(output=[item], usage=Usage(requests=1), response_id=None)

        with (
            patch.object(harness, "DEFAULT", limits or harness.DEFAULT),
            patch.object(OpenAIResponsesModel, "get_response", new=sample),
        ):
            process_turn(
                self.chats, self.cid, tid, "请按知识库生成外发版", configured(self.store), self.ids
            )
        self.requests = requests
        return self.chats.get(self.cid)["turns"][-1]

    def test_router_and_each_worker_share_one_budget_but_have_distinct_repetition_state(self):
        result = self.run_script(
            [
                ("route_turn", decision(["F1", "F2"])),
                ("prepare_delivery", {}),
                ("prepare_delivery", {}),
            ]
        )
        self.assertEqual(result["state"], "done", result["answer"])
        self.assertEqual(len(result["artifacts"]), 2)
        self.assertEqual(result["harness"]["model_calls"], 3)
        self.assertEqual(result["harness"]["router_calls"], 1)
        self.assertEqual(result["harness"]["file_calls"], 2)
        self.assertEqual(result["harness"]["tool_calls"], 3)
        self.assertTrue(all(k["model_settings"].max_tokens == 3072 for k in self.requests))
        self.assertNotIn("1380000000", str(self.requests))

    def test_no_new_claim_after_turn_limit_and_previous_download_is_still_verified(self):
        limits = replace(harness.DEFAULT, model_calls=2)
        result = self.run_script(
            [("route_turn", decision(["F1", "F2"])), ("prepare_delivery", {})], limits=limits
        )
        self.assertEqual(result["state"], "failed")
        self.assertIn("上限", result["answer"])
        self.assertEqual(result["harness"]["model_calls"], 2)
        self.assertTrue(result["harness"]["stop_reason"])
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(len(result["artifacts"]), 1)
        self.assertEqual([r["state"] for r in result["work_items"]], ["verified", "failed"])
        self.assertFalse(self.store.get(self.ids[1])["run"])
        self.assertTrue(result["suggestions"])
        url = f"/api/chats/{self.cid}/outputs/{result['artifacts'][0]['id']}/download"
        self.assertIn(b"138****0000", self.c.get(url).content)

    def test_repeating_tool_request_stops_in_runner_before_the_third_invocation(self):
        result = self.run_script([("describe_capabilities", {})] * 3, count=0)
        self.assertEqual(result["state"], "failed", result["answer"])
        self.assertIn("重复", result["answer"])
        self.assertEqual(result["harness"]["model_calls"], 3)
        self.assertEqual(result["harness"]["tool_calls"], 2)
        self.assertEqual(sum(e["name"] == "describe_capabilities" for e in result["events"]), 2)
        self.assertFalse(result["artifacts"])

    def test_no_implicit_general_purpose_tools(self):
        result = self.run_script(
            [("route_turn", decision(["F1"])), ("prepare_delivery", {})], count=1
        )
        self.assertEqual(result["state"], "done")
        scope = [{tool.name for tool in request["tools"]} for request in self.requests]
        self.assertIn("route_turn", scope[0])
        self.assertNotIn("prepare_delivery", scope[0])
        self.assertIn("prepare_delivery", scope[1])
        self.assertNotIn("route_turn", scope[1])
        for tools in scope:
            self.assertFalse(
                tools.intersection({"shell", "exec_command", "apply_patch", "web_search"})
            )
