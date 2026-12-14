"""Drive the actual Agents SDK loop against a deterministic model with no external calls."""

import asyncio
import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from agents import Model, ModelResponse, Runner, RunConfig, Usage
from openai.types.responses import ResponseFunctionToolCall

from backend.agent import file_agent as runtime
from backend.delivery.masking_service import Work, claim, create_job
from backend.workspace.job_store import Store


class ScriptedModel(Model):
    def __init__(self, *actions):
        self.actions = list(actions)
        self.calls = []

    async def get_response(self, *args, **kwargs):
        self.calls.append(kwargs)
        if not self.actions:
            raise AssertionError("不应多发一次模型请求")
        name, inputs = self.actions.pop(0)
        call = ResponseFunctionToolCall(
            name=name,
            arguments=json.dumps(inputs),
            type="function_call",
            call_id=f"request_{len(self.calls)}",
        )
        return ModelResponse(output=[call], usage=Usage(requests=1), response_id=None)

    async def stream_response(self, *args, **kwargs):
        raise AssertionError("本用例不应进入流式分支")
        yield


class AgentDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"OPENAI_API_KEY": "dummy"}))

    def work(self, body="手机号=13800000001\n工单号=13900001111", message="按知识库生成外发版本"):
        jid = create_job(self.store, "contact.txt", io.BytesIO(body.encode()), "standard")
        claim(self.store, jid, message, "sdk", {})
        w = Work(self.store, self.store.get(jid))
        w.delivery_required = True
        w.user_directives = message
        return w

    def perform(self, work, model):
        def run(profile, agent, prompt, **kwargs):
            return asyncio.run(
                Runner.run(
                    agent.clone(model=model),
                    prompt,
                    **kwargs,
                    run_config=RunConfig(tracing_disabled=True),
                )
            )

        with patch("backend.agent.file_agent.run_agent", side_effect=run):
            reply = runtime.run_model(work, work.user_directives)
        work.finish(reply)
        return self.store.get(work.jid)

    def test_ready_delivery_stops_after_one_request_and_keeps_all_local_evidence(self):
        w = self.work()
        model = ScriptedModel(("prepare_delivery", {}))
        job = self.perform(w, model)
        self.assertEqual(len(model.calls), 1)
        self.assertTrue(job["report"]["passed"])
        self.assertEqual(job["state"], "verified")
        self.assertIn("138****0001", w.target.read_text(encoding="utf-8"))
        self.assertEqual(
            [e["name"] for e in job["events"]],
            [
                "inspect_asset",
                "lookup_policy",
                "make_preview",
                "verify_preview",
                "prepare_delivery",
                "model",
            ],
        )

    def test_missing_custom_field_returns_to_agent_for_supplied_treatment(self):
        w = self.work("站点=合成站点\n手机号=13800000001", "站点全部遮挡，手机号按知识库")
        index = list(w.doc.fields()).index("站点") + 1
        model = ScriptedModel(
            ("prepare_delivery", {}),
            ("set_field_rule", {"field_ref": f"f{index}", "method": "redact"}),
            ("prepare_delivery", {}),
        )
        job = self.perform(w, model)
        self.assertEqual(job["state"], "verified")
        self.assertEqual(len(model.calls), 3)
        self.assertNotIn("合成站点", w.target.read_text(encoding="utf-8"))
        self.assertNotIn("合成站点", str(model.calls))
        self.assertNotIn("13800000001", str(model.calls))
        self.assertEqual([e["name"] for e in job["events"]].count("make_preview"), 1)

    def test_failed_verification_does_not_stop_the_agent_with_a_false_success(self):
        w = self.work()
        original = w.generate

        def corrupted():
            result = original()
            w.target.write_bytes(w.source.read_bytes())
            return result

        w.generate = corrupted
        result, _ = w.prepare()
        self.assertFalse(result["passed"])
        tool = runtime.bind(w, "verify_preview")
        from agents.tool import FunctionToolResult

        checked = runtime.final_on_verified(w, [FunctionToolResult(tool, result, None)])
        self.assertFalse(checked.is_final_output)
        w.finish("错误的模型成功说明")
        job = self.store.get(w.jid)
        self.assertEqual(job["state"], "failed")
        self.assertFalse(job["output"])
        self.assertNotIn("成功", job["progress"])

    def test_composite_tool_refuses_an_inspection_even_when_called_directly(self):
        w = self.work()
        w.read_only = True
        status, _ = w.prepare()
        self.assertEqual(status["state"], "read_only")
        self.assertFalse(w.target.exists())
        self.assertFalse(w.generated)
        self.assertFalse(w.report)

    def test_active_rule_cannot_be_weakened_by_model_or_negated_request(self):
        w = self.work(message="手机号全部遮挡")
        result, _ = w.configure({"choices": {"手机号": "redact"}})
        self.assertEqual(result["state"], "configured")
        for text in ("生成外发版", "邮箱保留域名", "手机号不要保留前三后四"):
            w.user_directives = text
            changed, _ = w.configure({"choices": {"手机号": "phone_edges"}})
            self.assertEqual(changed["state"], "keep_active_rule")
        w.prepare()
        self.assertIn("手机号=***", w.target.read_text(encoding="utf-8"))

    def test_explicit_sibling_column_choice_has_bounded_effect(self):
        from backend.agent.orchestrator import _selections
        from backend.gateway.http_server import public

        w = self.work("员工手机=13800000001\n收件人手机=13900000002", "只把收件人手机全部遮挡。")
        step = {
            "directives": w.user_directives,
            "field_rules": [{"field": "phone", "method": "redact"}],
        }
        self.assertEqual(_selections(w.job, step), {"收件人手机": "redact"})
        w.configure({"choices": _selections(w.job, step)})
        w.prepare()
        self.assertEqual(
            w.target.read_text(encoding="utf-8"), "员工手机=138****0001\n收件人手机=***"
        )
        self.assertEqual(
            {f["key"]: f["method"] for f in public(w.job)["fields"]},
            {"员工手机": "phone_edges", "收件人手机": "redact"},
        )

    def test_denied_custom_keep_and_literal_chinese_edges(self):
        from backend.rules.masking_scope import permits_rule

        self.assertFalse(permits_rule("keep", "不要保留原值", "站点", ["站点"]))
        self.assertFalse(
            permits_rule("keep", "工单号保留，站点先请确认。", "站点", ["工单号", "站点"])
        )
        self.assertTrue(permits_rule("keep", "保留站点。", "站点", ["工单号", "站点"]))
        self.assertTrue(permits_rule("phone_edges", "手机保留前３后４", "手机", ["手机"]))
