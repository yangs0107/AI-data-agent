"""Exercise provider-bound prompts and function tool outputs, including file-library names."""

import asyncio
import json
import tempfile
import time
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

from agents.tool_context import ToolContext
from fastapi.testclient import TestClient

from backend.agent.model_context import file_label, model_text, named_context
from backend.gateway.http_server import make_app


def block(ext, text):
    return chr(96) * 3 + ext + "\n" + text + "\n" + chr(96) * 3


class ModelViewTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {"OPENAI_API_KEY": "test-only"}))
        self.app = make_app(self.enterContext(tempfile.TemporaryDirectory()))
        self.client = self.enterContext(TestClient(self.app))
        self.cid = uuid.uuid4().hex
        self.url = "/api/chats/" + self.cid
        self.project = "长河合成客户"
        self.client.post("/api/projects", json={"name": self.project}).raise_for_status()
        self.filename = "机密名称13800000001.csv"

    def preview(self, text, **args):
        response = self.client.post(self.url + "/privacy-preview", json={"text": text, **args})
        response.raise_for_status()
        return response.json()

    def test_local_preview_creates_no_job_chat_or_sdk_request(self):
        content = (
            "请检查长河合成客户项目，先不要生成副本。\n"
            + block("json", '{"phone":"13800000001"}')
            + "\n"
            + block("txt", "姓名=合成乙")
        )
        with patch("agents.Runner.run") as model:
            preview = self.preview(content, files=[self.filename])
            self.assertTrue(preview["inspect_only"])
            self.assertEqual(preview["project_aliases"], 1)
            self.assertEqual(preview["pasted"], ["JSON", "TXT"])
            self.assertEqual(len(preview["attachments"]), 3)
            self.assertTrue(preview["attachments"][0].endswith(".csv"))
            for name in ("长河合成客户", "机密名称", "13800000001", "合成乙"):
                self.assertNotIn(name, json.dumps(preview, ensure_ascii=False))
            self.assertEqual(self.client.get(self.url).status_code, 404)
            self.assertEqual(self.client.get("/api/jobs").json(), [])
            model.assert_not_called()

    def test_filename_lookup_does_not_turn_its_embedded_phone_into_an_attachment(self):
        job = self.client.post(
            "/api/jobs", files={"file": (self.filename, b"phone,ticket\n13800000001,WO-001\n")}
        )
        job.raise_for_status()
        preview = self.preview("请从文件库查找" + self.filename + "，先不要执行。")
        self.assertFalse(preview["attachments"] or preview["pasted"])
        self.assertNotIn("机密名称", preview["model_message"])
        self.assertIn("资料-", preview["model_message"])
        with named_context(self.app.state.store, self.cid):
            a = file_label(self.filename)
            self.assertIn(a, model_text("请检查" + self.filename))
        with named_context(self.app.state.store, uuid.uuid4().hex):
            self.assertNotEqual(a, file_label(self.filename))

    def test_multi_paste_and_mixed_attachment_are_registered_atomically(self):
        query = (
            "先检查，不要生成。\n"
            + block("txt", "姓名=合成甲")
            + "\n"
            + block("json", '{"phone":"13800000001"}')
        )
        with patch("backend.gateway.chat_routes.process_turn"):
            reply = self.client.post(
                self.url + "/turns",
                data={"text": query, "client_key": uuid.uuid4().hex},
                files={"files": (self.filename, b"phone,ticket\n13800000001,WO-001\n")},
            )
            self.assertEqual(reply.status_code, 202)
            turn = self.client.get(self.url).json()["turns"][0]
            self.assertEqual([a["ext"] for a in turn["attachments"]], ["csv", "txt", "json"])
            self.assertNotIn("合成甲", turn["question"])
            self.assertNotIn("13800000001", turn["question"])
            self.assertTrue(turn["inspect_only"])

    def test_unclosed_or_too_many_blocks_fail_before_upload(self):
        for text in (
            "请处理\n" + chr(96) * 3 + "txt\nphone=13800000001",
            "\n".join([block("txt", "手机=13800000001")] * 7),
        ):
            reply = self.client.post(
                self.url + "/turns", data={"client_key": uuid.uuid4().hex, "text": text}
            )
            self.assertEqual(reply.status_code, 422)
            self.assertNotIn("13800000001", reply.text)
            self.assertEqual(self.client.get(self.url).status_code, 404)
            self.assertEqual(self.client.get("/api/jobs").json(), [])

    def test_workspace_and_worker_prompts_match_preview_not_sensitive_names(self):
        query = f"按要求处理{self.project}项目的{self.filename}，生成外发版"
        self.check_model_boundary(
            query,
            [
                (
                    self.filename,
                    "手机号,客户姓名,工单号\n13800000001,合成个人,13900001111\n".encode(),
                )
            ],
        )

    def test_extracted_table_is_not_in_router_or_worker_prompts_or_returns(self):
        self.check_model_boundary(
            "请把这张表生成外发版，按知识库保留工单号。\n手机号\t客户姓名\t工单号\n13800000001\t合成个人\t13900001111",
            [],
        )

    def check_model_boundary(self, query, files):
        preview = self.preview(query, files=[f[0] for f in files])
        visible = []

        async def invoke(agent):
            tools = {t.name: t for t in agent.tools}

            async def use(name, kwargs):
                args = json.dumps(kwargs, ensure_ascii=False)
                ctx = ToolContext(
                    context=None, tool_name=name, tool_call_id="s1", tool_arguments=args
                )
                result = await tools[name].on_invoke_tool(ctx, args)
                visible.append(str(result))

            if "route_turn" in tools:
                await use("workspace_overview", {})
                await use("find_files", {"filename": preview["attachments"][0]})
                await use("check_requirements", {"targets": ["F1"], "policy_id": None})
                await use(
                    "route_turn",
                    dict(
                        action="process",
                        reply="",
                        task="生成外发版",
                        targets=["F1"],
                        sample="none",
                        policy_id=None,
                        field_rules=[],
                    ),
                )
            else:
                await use("inspect_asset", {})
                await use("lookup_policy", {})
                await use("prepare_delivery", {})

        def run(profile, agent, prompt, **kwargs):
            visible.extend([prompt, agent.instructions])
            asyncio.run(invoke(agent))
            return SimpleNamespace(
                final_output="核验完成",
                context_wrapper=SimpleNamespace(usage=SimpleNamespace(requests=2, total_tokens=64)),
            )

        with (
            patch("backend.agent.task_router.run_agent", side_effect=run),
            patch("backend.agent.file_agent.run_agent", side_effect=run),
        ):
            self.client.post(
                self.url + "/turns",
                data={"text": query, "client_key": uuid.uuid4().hex},
                files=[("files", f) for f in files],
            ).raise_for_status()
            for _ in range(150):
                turn = self.client.get(self.url).json()["turns"][0]
                if turn["state"] != "running":
                    break
                time.sleep(0.02)
        self.assertEqual(turn["state"], "done", turn["answer"])
        self.assertTrue(turn["artifacts"])
        payload = json.loads(visible[0])
        self.assertEqual(payload["current_message"], preview["model_message"])
        self.assertEqual(payload["files"][0]["name"], preview["attachments"][0])
        self.assertGreater(len(visible), 8)
        for term in (self.project, "机密名称", "13800000001", "13900001111", "合成个人"):
            self.assertNotIn(term, "\n".join(visible))
