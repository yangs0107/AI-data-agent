"""Cross-file and within-file comparison must not persist original values or equality tokens."""

import asyncio
import io
import json
import os
import tempfile
import unittest
import uuid
import zlib
from types import SimpleNamespace
from unittest.mock import patch

from agents.tool_context import ToolContext
from fastapi.testclient import TestClient

from backend.inspection import value_matching as values
from backend.agent.orchestrator import import_source, process_turn
from backend.documents.field_rules import InputError
from backend.workspace.file_library import WorkspaceIndex
from backend.gateway.model_gateway import configured
from backend.inspection.file_screening import Selection
from backend.delivery.masking_service import Work
from backend.workspace.job_store import Conflict
from backend.gateway.http_server import BASE, make_app
from scripts.browser.check_matches_ui import DATA, QUESTION


class ValueChecks(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"OPENAI_API_KEY": "test-only"}))
        app = make_app(self.enterContext(tempfile.TemporaryDirectory()))
        self.c = self.enterContext(TestClient(app))
        self.chats = app.state.chats
        self.store = app.state.store
        self.cid = uuid.uuid4().hex

    def sources(self, data=DATA, question=QUESTION, locked=True):
        self.tid, _ = self.chats.reserve(
            self.cid, uuid.uuid4().hex, question, "sdk", inspect_only=locked
        )
        self.route = f"/api/chats/{self.cid}/turns/{self.tid}"
        files = {}
        for i, (name, body) in enumerate(data, 1):
            content = body.encode() if isinstance(body, str) else body
            files[f"F{i}"] = import_source(
                self.chats, self.cid, self.tid, name, io.BytesIO(content)
            )
        self.ids = list(files.values())
        self.selection = Selection(
            self.store,
            self.cid,
            self.tid,
            files,
            WorkspaceIndex(self.store),
            set(files),
            self.ids,
            question,
            lambda *args: None,
        )

    def save(self):
        report = self.selection.comparison
        self.chats.plan(
            self.tid, "inspect", [{"job": jid, "action": "inspect"} for jid in self.ids]
        )
        for row in report.checks.values():
            self.chats.inspection(self.tid, row["job"], row["observations"], row["locations"])
            self.chats.update_item(self.tid, row["job"], "answered", "已比较")
        values.save(self.store, self.cid, self.tid, report)
        self.chats.finish(self.cid, self.tid, report.answer(), "answered")

    def group(self, ids):
        pid = self.c.post("/api/projects", json={"name": "同值试点"}).json()["id"]
        self.c.post("/api/projects/assign", json={"ids": ids, "project": pid}).raise_for_status()

    def test_compare_counts_and_no_raw_storage(self):
        self.sources()
        original = [self.store.get(j) for j in self.ids]
        with patch(
            "backend.inspection.value_matching.secrets.token_bytes",
            return_value=b"private-material",
        ):
            result = self.selection.compare(["F1", "F2"], ["手机号", "邮箱"])
        self.assertEqual(self.selection.compare(["F2", "F1"], ["手机号", "邮箱"]), result)
        self.assertEqual(
            result["stats"]["手机号"],
            {"within": 1, "cross": 1, "checked": 4, "distinct": 2, "ignored": 1},
        )
        self.assertEqual(result["stats"]["邮箱"]["distinct"], 4)
        self.assertEqual(result["groups"][0]["count"], 3)
        self.assertEqual(
            result["groups"][0]["locations"][1], dict(source="F1", where="B4", count=1)
        )
        self.save()
        self.assertEqual([self.store.get(j) for j in self.ids], original)
        self.assertFalse(self.chats.get(self.cid)["turns"][-1]["artifacts"])
        with self.store.connection() as db:
            row = db.execute(
                "SELECT * FROM chat_value_reports WHERE turn=?", (self.tid,)
            ).fetchone()
            self.assertFalse(db.execute("SELECT 1 FROM alias_scopes").fetchone())
        public = (
            json.dumps(result, ensure_ascii=False)
            + row["overview"]
            + zlib.decompress(row["payload"]).decode()
        )
        for literal in [
            "north.csv",
            "south.jsonl",
            "合成",
            "WO-0",
            "13800000001",
            "13900000002",
            "@",
            "private-material",
        ]:
            self.assertNotIn(literal, public)
        self.assertEqual(self.c.get(self.route + "/matches?scope=within").json()["total"], 1)
        self.assertEqual(
            self.c.get(self.route + "/matches", params={"category": "邮箱"}).json()["total"], 1
        )
        self.assertEqual(self.c.get(self.route + "/matches?scope=wrong").status_code, 422)
        self.assertEqual(
            self.c.get(self.route.replace(self.cid, uuid.uuid4().hex) + "/matches").status_code, 404
        )
        with self.assertRaises(InputError):
            self.selection.compare(["F1", "F2"], ["手机号"])
        self.c.delete("/api/jobs/" + self.ids[0]).raise_for_status()
        self.assertEqual(self.c.get(self.route + "/matches.csv").status_code, 404)
        self.assertNotIn("value_report", self.chats.get(self.cid)["turns"][0])

    def test_duplicates_can_be_detected_across_three_different_projected_layouts(self):
        self.sources(
            [
                ("one.txt", "姓名=合成甲\n手机号=13800000001\n工单号=13800000001"),
                ("two.tsv", "客户姓名\t手机号\n合成甲\t+86 138 0000 0001\n"),
                ("three.json", '[{"phone":"１３８０００００００１","name":"合成乙"}]'),
            ]
        )
        result = self.selection.compare(["F1", "F2", "F3"], ["姓名", "手机号", "工单号"])
        self.assertEqual(result["stats"]["手机号"]["distinct"], 1)
        self.assertEqual(result["stats"]["工单号"]["cross"], 0)
        self.assertEqual(result["stats"]["姓名"]["cross"], 1)
        self.assertIn("同名不能确定", self.selection.comparison.answer())
        phones = next(g for g in result["groups"] if g["category"] == "手机号")
        self.assertEqual(phones["count"], 3)
        self.assertEqual({row["source"] for row in phones["locations"]}, {"F1", "F2", "F3"})

    def test_text_layer_in_office_and_pdf_returns_no_cell_value(self):
        paths = [
            BASE / "fixtures" / name
            for name in (
                "service-brief.pptx",
                "service-record.docx",
                "service-contacts.xlsx",
                "service-record.pdf",
            )
        ]
        self.sources([(p.name, p.read_bytes()) for p in paths])
        info = self.selection.compare(["F1", "F2", "F3", "F4"], ["手机号"])
        self.assertEqual(info["stats"]["手机号"]["checked"], 15)
        self.assertNotIn("138000", json.dumps(info))
        self.assertNotIn("C:/", json.dumps(info))

    def test_different_projects_and_changed_scope_block_the_comparison(self):
        self.sources()
        self.selection.compare(["F1", "F2"], ["手机号"])
        self.group(self.ids[:1])
        with self.assertRaises(Conflict):
            values.save(self.store, self.cid, self.tid, self.selection.comparison)
        self.selection.comparison = None
        with self.assertRaisesRegex(InputError, "同一项目"):
            self.selection.compare(["F1", "F2"], ["手机号"])
        with self.store.connection() as db:
            self.assertIsNone(db.execute("SELECT * FROM chat_value_reports").fetchone())

    def test_one_file_and_ignored_placeholder(self):
        self.sources(
            [("a.csv", "手机号,工单号\n13800000001,WO-01\n13800000001,WO-02\n138****0001,WO-03\n")]
        )
        result = self.selection.compare(["F1"], ["手机号"])
        self.assertEqual(
            result["stats"]["手机号"], dict(within=1, cross=0, ignored=1, distinct=1, checked=2)
        )
        w = Work(self.store, self.store.get(self.ids[0]))
        self.assertEqual(values.distinct(w, "手机号"), dict(distinct=1, comparable=2, ignored=1))

    def test_distinct_predicate_does_not_count_identical_occurrences(self):
        self.sources(
            [
                ("one.csv", "手机号,工单号\n13800000001,WO-01\n+86 138 0000 0001,WO-02"),
                ("two.json", '[{"phone":13800000001},{"phone":"13900000002"}]'),
            ],
            question="只处理正文有至少两个不同手机号的文件。",
        )
        response = self.selection.measure(["F1", "F2"], ["手机号"], "any", [])
        self.assertEqual(response["eligible"], ["F2"])
        self.assertEqual(response["results"][0]["measurement"]["distinct"], 1)
        self.assertEqual(response["results"][0]["measurement"]["comparable"], 2)

    def test_tool_requires_supported_user_mentions_and_refuses_invalid_scope(self):
        for choice in ([], ["自定义字段"], ["身份证号"]):
            with self.assertRaises(InputError):
                values.labels_for(choice, {"手机号", "邮箱"})
        self.assertEqual(
            values.labels_for(["手机", "email"], {"手机号", "邮箱"}), ["手机号", "邮箱"]
        )
        for phrase in ("不要重复执行任务", "不要重复生成副本", "请另存一个版本，避免重复处理"):
            self.assertFalse(values.requested(phrase))
        for phrase in (
            "删除重复行后生成外发版",
            "只处理重复手机号，生成外发版",
            "查重，不要生成文件",
        ):
            self.assertFalse(values.may_write(phrase))
        self.sources()
        with self.assertRaises(InputError):
            self.selection.compare(["F1"], ["手机号"])
        with patch.object(values, "MAX_VALUES", 2), self.assertRaises(InputError):
            self.selection.compare(["F1", "F2"], ["手机号"])

    def test_model_initiated_comparison_is_read_only_even_when_worker_is_requested(self):
        prompt = "请给这两份名单做手机号和邮箱查重，列出位置。"
        self.sources(question=prompt, locked=False)
        seen = []

        async def invoke(agent):
            tools = {t.name: t for t in agent.tools}

            async def use(name, **args):
                arg = json.dumps(args, ensure_ascii=False)
                ctx = ToolContext(
                    context=None, tool_name=name, tool_call_id=uuid.uuid4().hex, tool_arguments=arg
                )
                return await tools[name].on_invoke_tool(ctx, arg)

            planned = dict(
                action="process",
                reply="",
                task="生成外发版",
                targets=["F1", "F2"],
                sample="none",
                policy_id=None,
                field_rules=[],
            )
            self.assertIn("compare_document_values", await use("route_turn", **planned))
            seen.append(
                str(
                    await use(
                        "compare_document_values",
                        targets=["F1", "F2"],
                        categories=["手机号", "邮箱"],
                    )
                )
            )
            self.assertIn("已接收", await use("route_turn", **planned))

        def run(profile, agent, prompt, **options):
            asyncio.run(invoke(agent))
            return SimpleNamespace(
                context_wrapper=SimpleNamespace(usage=SimpleNamespace(requests=2))
            )

        with (
            patch("backend.agent.task_router.run_agent", side_effect=run),
            patch("backend.agent.orchestrator._run_file") as worker,
        ):
            process_turn(self.chats, self.cid, self.tid, prompt, configured(self.store), self.ids)
        self.assertNotIn("13800000001", str(seen))
        self.assertNotIn("example.test", str(seen))
        worker.assert_not_called()
        t = self.chats.get(self.cid)["turns"][0]
        self.assertEqual(t["state"], "answered", t["answer"])
        self.assertEqual(t["value_report"]["group_count"], 2)
        self.assertFalse(t["artifacts"])
        self.assertTrue(t["suggestions"])

    def test_explicit_comparison_and_all_file_delivery_keep_their_original_positions(self):
        prompt = "先查重两份清单的手机号和邮箱，再给两份文件按知识库生成外发版，保留工单号。"
        self.sources(question=prompt, locked=False)
        self.selection.compare(["F1", "F2"], ["手机号", "邮箱"])
        from backend.agent.task_router import Decision

        decision = Decision(
            action="process",
            targets=["F1", "F2"],
            task=prompt,
            sample="none",
            policy_id=None,
            reply="",
            value_report=self.selection.comparison,
        )

        def run(work, *args, **kwargs):
            work.prepare()
            return "核验完成"

        with (
            patch(
                "backend.agent.orchestrator.decide",
                return_value=(decision, dict(zip(decision.targets, self.ids))),
            ),
            patch("backend.agent.file_agent.run_model", side_effect=run),
        ):
            process_turn(self.chats, self.cid, self.tid, prompt, configured(self.store), self.ids)
        item = self.chats.get(self.cid)["turns"][0]
        self.assertEqual(item["state"], "done", item["answer"])
        self.assertEqual(item["value_report"]["stats"]["手机号"]["distinct"], 2)
        self.assertEqual(len(item["artifacts"]), 2)
        self.assertEqual(self.c.get(self.route + "/matches").json()["total"], 2)
        self.assertEqual([a["ref"] for a in item["artifacts"]], ["D1", "D2"])
        for row in item["work_items"]:
            self.assertTrue(row["observations"])
        self.assertIn("B2", self.selection.comparison.answer("给出位置"))
