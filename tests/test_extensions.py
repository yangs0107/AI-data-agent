"""Real HTTP tool transport and SDK tool loop using isolated stores and synthetic data."""

import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import patch
from zipfile import ZipFile

import uvicorn
from agents import OpenAIResponsesModel, ModelResponse, Usage
from fastapi.testclient import TestClient
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from openai.types.responses import ResponseFunctionToolCall

from backend.gateway.http_server import make_app
from backend.extensions import registry, skill_package, mcp_client
from backend.documents.field_rules import InputError

SKILL = """---
name: vendor-release
description: 给供应商外发联系记录时主动检查。
metadata:
  title: 供应商联络稿
  yinmo-redact: phone,email
  yinmo-review: required
---
生成经核验的外发版，按 references/review.md 核对业务条款。
"""

AUDIT = """---
name: audit-only
description: 仅用于统计检查，不能生成文件
metadata:
  yinmo-mode: inspect
---
统计字段命中次数。
"""
SAMPLE = b"phone=13800000001\nemail=qa@example.test\nticket=WO-123"
RULES = {"references/review.md": "只保留工单号，检查每一份已授权的文件。"}
ROUTE = (
    "route_turn",
    dict(
        action="process",
        targets=["F1"],
        task="按要求生成",
        reply="",
        sample="none",
        policy_id=None,
        field_rules=[],
    ),
)
ANSWER = (
    "route_turn",
    dict(
        action="answer",
        targets=[],
        task="",
        reply="查询到本机合成规则。",
        sample="none",
        policy_id=None,
        field_rules=[],
    ),
)
PREPARE = ("prepare_delivery", {})


def ref(item):
    return {k: item[k] for k in ("id", "version")}


class ExtensionCase(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(
                os.environ, {"MASKING_AGENT_PROVIDER": "openai", "OPENAI_API_KEY": "offline"}
            )
        )
        self.app = make_app(self.root)
        self.c = self.enterContext(TestClient(self.app))
        self.store = self.app.state.store
        self.enterContext(
            patch.object(self.app.state.pool, "submit", side_effect=lambda f, *a, **kw: f(*a, **kw))
        )
        self.cid = uuid.uuid4().hex
        self.base = "/api/chats/" + self.cid
        self.requests = []

    def create(self, text=SKILL, mode="manual"):
        r = self.c.post("/api/skills", json=dict(source=text, mode=mode, files=RULES))
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def turn(
        self,
        script,
        *,
        text="按知识库生成外发版。",
        files=True,
        skill=None,
        tools=(),
        key=None,
        allow_auto=True,
    ):
        self.requests.clear()
        opt = {"allow_auto": allow_auto}
        if skill:
            opt["skill"] = ref(skill)
        if tools:
            opt["tools"] = list(tools)

        async def model(adapter, *a, **kw):
            names = {t.name: t for t in kw["tools"]}
            action = script[len(self.requests)]
            self.requests.append(kw)
            if callable(action):
                action = action(names, kw)
            name, arguments = action
            if name == "route_turn" and "policy_id" not in names[name].params_json_schema.get(
                "properties", {}
            ):
                arguments = {
                    k: v for k, v in arguments.items() if k not in ("field_rules", "policy_id")
                }
            call = ResponseFunctionToolCall(
                name=name,
                arguments=json.dumps(arguments),
                type="function_call",
                call_id=f"x{len(self.requests)}",
            )
            return ModelResponse(output=[call], usage=Usage(requests=1), response_id=None)

        with patch.object(OpenAIResponsesModel, "get_response", new=model):
            response = self.c.post(
                self.base + "/turns",
                data={
                    "provider": "openai",
                    "client_key": key or uuid.uuid4().hex,
                    "text": text,
                    "extensions": json.dumps(opt),
                },
                files={"files": ("visit.txt", SAMPLE)} if files else None,
            )
        self.assertEqual(response.status_code, 202, response.text)
        return self.app.state.chats.get(self.cid)["turns"][-1]


class Skills(ExtensionCase):
    def test_import_preview_history_export_and_delete(self):
        original = skill_package.parse(SKILL, RULES)
        preview = self.c.post(
            "/api/skills/import", files={"file": ("entry.zip", original.export())}
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(preview.json()["files"], RULES)
        self.assertEqual(self.c.get("/api/extensions").json()["skills"], [])
        entry = self.create()
        url = "/api/skills/" + entry["id"]
        self.assertEqual(self.c.post("/api/skills", json={"source": SKILL}).status_code, 409)
        self.assertEqual(self.c.put(url, json={"source": SKILL, "version": 0}).status_code, 409)
        self.c.put(
            url, json={"source": SKILL.replace("供应商联络稿", "新联络稿"), "version": 1}
        ).raise_for_status()
        latest = self.c.get(url).json()
        self.assertEqual(latest["version"], 2)
        self.assertEqual(latest["title"], "新联络稿")
        out = self.c.get(url + "/export?revision=1")
        self.assertEqual(skill_package.unpack("entry.zip", out.content), original)
        self.assertEqual(self.c.get(url + "/export?format=md&revision=1").content.decode(), SKILL)
        self.assertEqual(self.c.delete(url + "?version=1").status_code, 409)
        self.c.delete(url + "?version=2").raise_for_status()
        self.assertEqual(registry.skills(self.store), [])

    def test_invalid_package_is_not_installed(self):
        for text in (
            "hello",
            SKILL.replace("vendor-release", "Two Words"),
            SKILL.replace("phone,email", "age"),
            SKILL.replace("description:", "name: second\ndescription:"),
            SKILL.replace("required", "wrong"),
        ):
            self.assertEqual(self.c.post("/api/skills", json={"source": text}).status_code, 422)
        stream = io.BytesIO()
        with ZipFile(stream, "w") as z:
            z.writestr("vendor-release/SKILL.md", SKILL)
            z.writestr("vendor-release/scripts/no.py", "")
        self.assertEqual(
            self.c.post(
                "/api/skills/import", files={"file": ("sample.zip", stream.getvalue())}
            ).status_code,
            422,
        )
        self.assertEqual(registry.skills(self.store), [])
        docs = self.c.get("/api/extensions").json()["builtins"]
        self.assertEqual(len(docs), 3)
        for item in docs:
            self.assertEqual(
                skill_package.unpack(
                    "item.zip", self.c.get("/api/skills/" + item["id"] + "/export").content
                ).name,
                item["name"],
            )

    def test_manual_skill_changes_real_content_and_release(self):
        entry = self.create()
        turn = self.turn([ROUTE, PREPARE], skill=entry)
        self.assertEqual(turn["state"], "done", turn["answer"])
        self.assertEqual([e["action"] for e in turn["extensions"]], ["activate_skill"])
        self.assertIn("references/review.md", str(self.requests[0]["input"]))
        self.assertIn("references/review.md", str(self.requests[1]["system_instructions"]))
        self.assertNotIn("只保留工单号，检查每一份", str(self.requests))
        a = turn["artifacts"][0]
        self.assertEqual(a["review_state"], "pending")
        self.assertEqual(
            self.c.get(self.base + "/outputs/" + a["id"] + "/download").status_code, 409
        )
        self.c.post(
            "/api/reviews/" + a["review_id"] + "/decision",
            json={"decision": "approved", "version": 1},
        ).raise_for_status()
        self.assertEqual(
            self.c.get(self.base + "/outputs/" + a["id"] + "/download").content,
            b"phone=***\nemail=***\nticket=WO-123",
        )
        self.assertEqual(a["evidence"]["settings"]["skill_contract"]["version"], 1)
        other = self.turn([ROUTE, PREPARE], files=False, text="按默认规则重新生成。")
        self.assertEqual(other["artifacts"][0]["review_state"], "direct")
        self.assertIn(
            b"138****0001",
            self.c.get(self.base + "/outputs/" + other["artifacts"][0]["id"] + "/download").content,
        )

    def test_auto_skill_is_loaded_on_demand_and_provides_its_reference(self):
        entry = self.create(mode="auto")
        result = self.turn(
            [
                ("load_skill", {"name": entry["name"]}),
                ("read_skill_reference", {"path": "references/review.md", "offset": 0}),
                ROUTE,
                PREPARE,
            ]
        )
        self.assertEqual(result["state"], "done", result["answer"])
        self.assertNotIn("按 references/review.md", str(self.requests[0]["input"]))
        self.assertIn("按 references/review.md", str(self.requests[1]["input"]))
        self.assertIn("只保留工单号", str(self.requests[2]["input"]))
        self.assertEqual(result["artifacts"][0]["review_state"], "pending")
        self.assertEqual(len(result["extensions"]), 2)
        self.assertNotIn("qa@example.test", str(self.requests))

    def test_dollar_invocation_and_read_only_skill(self):
        self.create(AUDIT)
        decision = (
            "route_turn",
            dict(action="inspect", reply="", task="检查", sample="none", targets=["F1"]),
        )
        calls = [decision, ("inspect_sensitive_content", {}), ("lookup_policy", {})]
        # Use a final message rather than a third tool on the read-only worker.
        from openai.types.responses import ResponseOutputMessage, ResponseOutputText
        from unittest.mock import patch as mock

        async def done(adapter, *a, **kw):
            idx = len(self.requests)
            self.requests.append(kw)
            if idx < 2:
                name, args = calls[idx]
                output = ResponseFunctionToolCall(
                    name=name, arguments=json.dumps(args), type="function_call", call_id=f"x{idx}"
                )
            else:
                output = ResponseOutputMessage(
                    id="msg",
                    role="assistant",
                    status="completed",
                    type="message",
                    content=[ResponseOutputText(type="output_text", text="结束", annotations=[])],
                )
            return ModelResponse(output=[output], usage=Usage(requests=1), response_id=None)

        with mock.object(OpenAIResponsesModel, "get_response", new=done):
            self.c.post(
                self.base + "/turns",
                data=dict(text="$audit-only 请检查文件", client_key=uuid.uuid4().hex),
                files={"files": ("sample.txt", SAMPLE)},
            ).raise_for_status()
        t = self.app.state.chats.get(self.cid)["turns"][0]
        self.assertEqual(t["action"], "inspect", t["answer"])
        self.assertTrue(t["inspect_only"])
        self.assertFalse(t["artifacts"])
        self.assertNotIn("prepare_delivery", {t.name for t in self.requests[1]["tools"]})
        self.assertIn("手机号", t["answer"])

    def test_preview_shorthand_and_automatic_matching_are_controllable(self):
        entry = self.create(mode="auto")
        shown = self.c.post(
            self.base + "/privacy-preview",
            json={"text": "$vendor-release 请处理文件。", "files": ["联系人.txt"]},
        ).json()
        self.assertEqual(shown["model_message"], "请处理文件。")
        self.assertEqual(shown["extensions"]["skill"]["title"], entry["title"])
        self.assertFalse(shown["extensions"]["automatic"])
        auto = self.c.post(self.base + "/privacy-preview", json={"text": "怎样准备清单？"}).json()
        self.assertEqual(auto["extensions"]["automatic"], [entry["name"]])
        other = self.c.post(
            self.base + "/privacy-preview",
            json={"text": "怎样准备清单？", "extensions": json.dumps({"allow_auto": False})},
        ).json()
        self.assertFalse(other["extensions"]["automatic"])
        self.assertFalse(self.c.get("/api/extensions").json()["activity"])
        self.assertFalse(self.store.list_jobs())
        self.turn([ROUTE, PREPARE], allow_auto=False)
        self.assertFalse(any(t.name == "load_skill" for t in self.requests[0]["tools"]))

    def test_waiting_file_inherits_instructions_without_sharing_reference_body(self):
        skill = self.create()
        wait = ("route_turn", dict(ANSWER[1], action="await_file", reply="请上传清单。"))
        first = self.turn([wait], skill=skill, files=False, text="请处理我接下来上传的供应商清单。")
        self.assertEqual(first["state"], "waiting_file", first)
        turn = self.turn([ROUTE, PREPARE], text="这是需要处理的清单，请生成。")
        self.assertEqual(turn["state"], "done", turn["answer"])
        self.assertEqual(turn["requested_extensions"]["skill"], ref(skill))
        self.assertIn("references/review.md", str(self.requests[0]["input"]))
        self.assertNotIn(RULES["references/review.md"], str(self.requests[0]["input"]))
        self.assertEqual(turn["artifacts"][0]["review_state"], "pending")

    def test_catalogue_can_find_an_older_automatic_skill(self):
        old = self.create(mode="auto")
        for n in range(24):
            self.create(
                SKILL.replace("vendor-release", f"handbook-{n}").replace("供应商", "仓库"),
                mode="auto",
            )
        plan = [
            ("search_skills", dict(query="供应商", offset=0)),
            ("load_skill", {"name": old["name"]}),
            ROUTE,
            PREPARE,
        ]
        turn = self.turn(plan)
        self.assertEqual(turn["state"], "done", turn["answer"])
        self.assertIn(old["name"], str(self.requests[1]["input"]))
        self.assertEqual(turn["requested_extensions"]["skill"], ref(old))

    def test_disabled_or_stale_skill_does_not_fall_back(self):
        entry = self.create()
        self.c.put(
            "/api/skills/" + entry["id"] + "/mode", json=dict(version=1, mode="off")
        ).raise_for_status()
        r = self.c.post(
            self.base + "/turns",
            data=dict(
                client_key=uuid.uuid4().hex,
                text="生成外发版",
                extensions=json.dumps({"skill": ref(entry)}),
            ),
            files={"files": ("sample.txt", SAMPLE)},
        )
        self.assertIn(r.status_code, (409, 422))
        self.assertFalse(self.store.list_jobs())


def tool_call(args):
    def choose(names, kw):
        return next(k for k in names if k.startswith("mcp__")), args

    return choose


class MCP(ExtensionCase):
    @classmethod
    def setUpClass(cls):
        cls.calls = []
        cls.book = MCPServer("local-policy", log_level="ERROR")

        @cls.book.tool(annotations=ToolAnnotations(read_only_hint=True))
        def policy_code(dept: str) -> dict:
            """Check a synthetic department policy."""
            cls.calls.append(dept)
            return dict(code="STD-604", department=dept)

        @cls.book.tool(annotations=ToolAnnotations(read_only_hint=False))
        def not_a_query() -> dict:
            """Tool with write semantics."""
            return {}

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        cls.url = f"http://127.0.0.1:{port}/mcp"
        cls.server = uvicorn.Server(
            uvicorn.Config(
                cls.book.streamable_http_app(json_response=True, stateless_http=True),
                host="127.0.0.1",
                port=port,
                log_level="error",
            )
        )
        worker = threading.Thread(target=cls.server.run, daemon=True)
        worker.start()
        cls.addClassCleanup(worker.join, 10)
        cls.addClassCleanup(setattr, cls.server, "should_exit", True)
        for _ in range(100):
            if cls.server.started:
                break
            time.sleep(0.05)

    def connect(self):
        draft = {"name": "规则查询", "url": self.url}
        discovery = self.c.post("/api/mcp/discover", json={"url": self.url})
        self.assertEqual(discovery.status_code, 200, discovery.text)
        tools = {t["name"]: t for t in discovery.json()["tools"]}
        self.assertFalse(tools["not_a_query"]["usable"])
        cfg = draft | dict(
            allowed=["policy_code"],
            fingerprints={"policy_code": tools["policy_code"]["fingerprint"]},
        )
        r = self.c.post("/api/mcp/connections", json=cfg)
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def test_query_tool_discovery_trial_and_changed_registration(self):
        cfg = self.connect()
        self.assertEqual(registry.connections(self.store)[0]["id"], cfg["id"])
        path = "/api/mcp/connections/" + cfg["id"]
        r = self.c.post(
            path + "/test", json=dict(version=1, tool="policy_code", arguments={"dept": "testing"})
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("STD-604", r.json()["text"])
        for tool, args in [("policy_code", {}), ("not_a_query", {}), ("policy_code", {"dept": 10})]:
            self.assertEqual(
                self.c.post(
                    path + "/test", json=dict(version=1, tool=tool, arguments=args)
                ).status_code,
                422,
            )
        self.c.put(path + "/enabled", json=dict(version=1, enabled=False)).raise_for_status()
        self.assertEqual(
            self.c.post(
                path + "/test", json=dict(version=2, tool="policy_code", arguments={"dept": "test"})
            ).status_code,
            422,
        )
        self.c.delete(path + "?version=2").raise_for_status()
        self.assertEqual(self.c.get("/api/extensions").json()["connections"], [])

    def test_test_and_chat_have_identical_argument_privacy(self):
        cfg = self.connect()
        path = "/api/mcp/connections/" + cfg["id"] + "/test"
        before = len(self.calls)
        for value in ("13800000001", "qa@example.test"):
            response = self.c.post(
                path, json=dict(version=1, tool="policy_code", arguments={"dept": value})
            )
            self.assertEqual(response.status_code, 422)
            self.assertNotIn(value, response.text)
        self.assertEqual(len(self.calls), before)
        from backend.extensions.tool_values import response_for_model, validated_arguments

        with self.assertRaises(InputError):
            validated_arguments({"filters": [{"phone": 13800000001}]})
        output = response_for_model(
            json.dumps(
                {"姓名": "测试甲", "电话": 13800000001, "规则": "已启用"}, ensure_ascii=False
            )
        )
        self.assertNotIn("测试甲", output)
        self.assertNotIn("13800000001", output)
        self.assertIn("已启用", output)

    def test_picker_and_preview_never_call_server_tools(self):
        cfg = self.connect()
        selection = ref(cfg) | {"tool": "policy_code"}
        before = len(self.calls)
        shown = self.c.get("/api/extensions/available").json()["connections"][0]
        self.assertNotIn("token_env", shown)
        self.assertEqual([t["name"] for t in shown["tools"]], ["policy_code"])
        data = self.c.post(
            self.base + "/privacy-preview",
            json={"text": "查询规则", "extensions": json.dumps({"tools": [selection]})},
        )
        data.raise_for_status()
        self.assertEqual(data.json()["extensions"]["tools"][0]["url"], self.url)
        self.assertEqual(len(self.calls), before)
        result = self.turn(
            [tool_call({"dept": "sample"}), ANSWER], files=False, tools=[selection], text="查看规则"
        )
        self.assertEqual(result["requested_extensions"]["tools"], [selection])
        self.assertNotIn("sample", str(result["requested_extensions"]))

    def test_await_file_does_not_reauthorize_network_traffic(self):
        cfg = self.connect()
        choice = ref(cfg) | {"tool": "policy_code"}
        wait = ("route_turn", dict(ANSWER[1], action="await_file", reply="请提供资料。"))
        first = self.turn(
            [tool_call({"dept": "sample"}), wait],
            files=False,
            tools=[choice],
            text="查询合成规则后处理下一份清单。",
        )
        self.assertEqual(first["state"], "waiting_file")
        before = len(self.calls)
        paused = self.turn([], text="文件来了，请继续。")
        self.assertEqual(paused["state"], "needs_input")
        self.assertIn("MCP", paused["answer"])
        self.assertFalse(paused["artifacts"])
        self.assertFalse(self.requests)
        self.assertEqual(len(self.calls), before)
        confirmed = self.turn(
            [tool_call({"dept": "sample"}), ROUTE, PREPARE],
            files=False,
            tools=[choice],
            text="请按指定的规则处理 F1 并生成副本。",
        )
        self.assertEqual(confirmed["state"], "done", confirmed["answer"])
        self.assertEqual(len(self.calls), before + 1)

    def test_changed_connection_fails_at_the_decision_boundary(self):
        cfg = self.connect()
        choice = ref(cfg) | {"tool": "policy_code"}

        def disable(names, kw):
            self.c.put(
                "/api/mcp/connections/" + cfg["id"] + "/enabled",
                json={"version": 1, "enabled": False},
            ).raise_for_status()
            return ROUTE

        result = self.turn([tool_call({"dept": "synthetic"}), disable], tools=[choice])
        self.assertEqual(result["state"], "needs_input")
        self.assertFalse(result["artifacts"])

    def test_real_call_and_feedback_through_sdk_with_explicit_selection(self):
        cfg = self.connect()
        k = ref(cfg) | dict(tool="policy_code")
        result = self.turn(
            [tool_call({"dept": "sample"}), ANSWER],
            files=False,
            tools=[k],
            text="查询演练部门的外发规范",
        )
        self.assertEqual(result["state"], "answered", result)
        self.assertIn("STD-604", str(self.requests[1]["input"]))
        self.assertEqual(self.calls[-1], "sample")
        self.assertEqual(result["extensions"][0]["tool"], "policy_code")
        self.assertNotIn("STD-604", str(result["extensions"]))
        self.assertNotIn("not_a_query", str(self.requests[0]["tools"]))
        self.turn([ANSWER], files=False, text="你好")
        self.assertFalse(any(t.name.startswith("mcp__") for t in self.requests[0]["tools"]))

    def test_cannot_claim_success_without_calling_selected_mcp(self):
        cfg = self.connect()
        before = len(self.calls)
        result = self.turn(
            [ANSWER] * 3,
            files=False,
            tools=[ref(cfg) | dict(tool="policy_code")],
            text="请查询业务要求",
        )
        self.assertNotEqual(result["state"], "answered")
        self.assertEqual(len(self.calls), before)
        self.assertFalse(result["artifacts"])

    def test_unsafe_parameters_do_not_leave_the_host(self):
        cfg = self.connect()
        n = len(self.calls)
        row = self.turn(
            [tool_call({"dept": "13800000001"})],
            files=False,
            tools=[ref(cfg) | dict(tool="policy_code")],
            text="请查询业务要求",
        )
        self.assertNotEqual(row["state"], "answered")
        self.assertEqual(len(self.calls), n)
        self.assertEqual(row["extensions"][-1]["status"], "failed")

    def test_changed_schema_and_unknown_tool_are_rejected(self):
        import asyncio

        cfg = self.connect()
        cfg["tools"][0]["fingerprint"] = "changed"
        for tool in cfg["tools"]:
            if tool["name"] == "policy_code":
                tool["fingerprint"] = "new"
        with self.assertRaises(InputError):
            asyncio.run(mcp_client.invoke(cfg, "policy_code", {"dept": "sample"}))
        for url in [
            "file:///test",
            "http://example.test/mcp",
            "http://user:password@localhost",
            "http://localhost/mcp?x=y",
        ]:
            with self.assertRaises(InputError):
                mcp_client.endpoint(url)
