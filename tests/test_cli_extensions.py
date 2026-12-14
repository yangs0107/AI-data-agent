"""Verify a shared catalogue across the terminal, the SDK and the HTTP application."""

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from backend.extensions import registry
from backend.extensions.runtime import named_automatic
from backend.documents.field_rules import InputError
from backend.gateway import cli
from backend.quality.agent_checks import SKILL, INPUT, Scenario, ScriptedModel, route
from backend.workspace.job_store import Store


class ExtensionTerminal(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data = self.root / "store"
        self.enterContext(patch.dict(os.environ, {"MASKING_DATA_DIR": str(self.data)}))
        self.file = self.root / "SKILL.md"
        self.file.write_text(SKILL, encoding="utf8")

    def call(self, *args):
        output = io.StringIO()
        with patch.object(sys, "argv", ["cli", *map(str, args)]), redirect_stdout(output):
            cli.main()
        return output.getvalue()

    def test_manual_skill_import_and_use(self):
        with patch(
            "backend.gateway.model_gateway.configured", side_effect=AssertionError("not needed")
        ):
            self.assertIn("自定义 0 个", self.call("--list-extensions"))
            self.call("--import-skill", self.file)
            catalog = self.call("--list-extensions")
            self.assertIn("$local-delivery-check", catalog)
            self.assertIn("手动选择", catalog)
        source = self.root / "contacts.txt"
        source.write_text(INPUT, encoding="utf8")
        model = ScriptedModel([route("process", ["F1"]), ("prepare_delivery", {})])
        with patch("backend.gateway.model_gateway.configured", return_value=model):
            answer = self.call("--file", source, "--skill", "local-delivery-check")
        self.assertIn("复核", answer)
        self.assertIn("合成交接检查", answer)
        self.assertNotIn("13800000001", str(model.requests))

    def test_catalogue_is_read_only_and_counted_from_store(self):
        self.call("--import-skill", self.file)
        store = Store(self.data)
        service = registry.save_connection(
            store,
            name="演示规则",
            url="http://127.0.0.1:1/mcp",
            token_env="",
            registry={"tools": [dict(usable=True, read_only=True, name="sample")]},
            allowed=["sample"],
            enabled=True,
        )
        chat = Scenario(store)
        turn = chat.send(
            "工作区里现在有哪些 Skills 和 MCP 工具？",
            [("list_extensions", {}), route("answer", reply="已经连接了 98 个服务。")],
        )
        self.assertEqual(turn["state"], "answered", turn)
        self.assertIn("自定义 1 个", turn["answer"])
        self.assertIn("演示规则", turn["answer"])
        self.assertIn("sample", turn["answer"])
        self.assertNotIn("98", turn["answer"])
        self.assertNotIn(service["url"], str(chat.model.requests))
        self.assertNotIn(service["url"], turn["answer"])
        self.assertFalse(store.list_jobs())
        self.assertFalse(registry.activity(store))

    def test_ask_without_an_attachment(self):
        model = ScriptedModel([("describe_capabilities", {}), route("answer", reply="100 份")])
        with patch("backend.gateway.model_gateway.configured", return_value=model):
            answer = self.call("--ask", "一轮最多可以上传多少份附件？")
        self.assertIn("6 份", answer)
        self.assertFalse(Store(self.data).list_jobs())

    def test_title_is_not_an_authorization_on_its_own(self):
        first = dict(id="1" * 32, name="release-check", title="交接核对", mode="auto", version=3)
        row = named_automatic([first], "请按交接核对的要求生成副本。")
        self.assertEqual(row.version, 3)
        self.assertIsNone(named_automatic([first], "先别用交接核对，麻烦解释一下。"))
        self.assertIsNone(named_automatic([first | {"mode": "off"}], "使用交接核对。"))
        self.assertIsNone(named_automatic([first | {"mode": "manual"}], "使用交接核对。"))
        with self.assertRaises(InputError):
            named_automatic([first, first | {"id": "2" * 32}], "使用交接核对。")
