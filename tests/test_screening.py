"""The decision to generate a copy must be grounded in measurements for the same source."""

import asyncio
import io
import json
import tempfile
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

from agents.tool_context import ToolContext
from fastapi.testclient import TestClient
from backend.agent.orchestrator import import_source, process_turn
from backend.documents.field_rules import InputError
from backend.workspace.file_library import WorkspaceIndex
from backend.gateway.model_gateway import configured
from backend.inspection.file_screening import (
    Selection,
    conditional,
    normalize,
    categories,
    evaluation,
)
from backend.gateway.http_server import make_app


class ConditionalTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {"OPENAI_API_KEY": "test-only"}))
        app = make_app(self.enterContext(tempfile.TemporaryDirectory()))
        self.c = self.enterContext(TestClient(app))
        self.store = app.state.store
        self.chats = app.state.chats
        self.cid = uuid.uuid4().hex
        self.prompt = "先检查这批附件，只给含有手机号的生成外发版，其他文件只报告。"

    def add(self, text=None, locked=False):
        tid, _ = self.chats.reserve(
            self.cid, uuid.uuid4().hex, text or self.prompt, "sdk", inspect_only=locked
        )
        ids = [
            import_source(self.chats, self.cid, tid, f"{i}.txt", io.BytesIO(body.encode()))
            for i, body in enumerate(
                ["手机=13800000001\n工单号=13900001111", "邮箱=qa@example.test"]
            )
        ]
        return tid, ids

    def test_clear_conditions_require_all_named_arguments_and_correct_relation(self):
        together = "只给同时含手机号和邮箱的文件生成副本。"
        self.assertTrue(conditional(together))
        self.assertFalse(conditional("这是一份只有手机号的清单，脱敏。"))
        with self.assertRaises(InputError):
            normalize(["手机号"], "all", together)
        with self.assertRaises(InputError):
            normalize(["手机号", "邮箱"], "any", together)
        self.assertEqual(set(normalize(["phone", "email"], "all", together)), {"手机号", "邮箱"})
        self.assertEqual(normalize(["姓名"], "none", "只为没有姓名的文件生成"), ["姓名"])
        with self.assertRaises(InputError):
            normalize(["姓名"], "none", "只处理含姓名的资料")
        self.assertEqual(normalize(["手机号"], "any", "只处理含至少三个手机号的文件"), ["手机号"])
        self.assertEqual(
            normalize(["手机号"], "any", "只处理含至少三个不同手机号的文件"), ["手机号"]
        )
        self.assertFalse(evaluation({"手机号"}, ["手机号", "邮箱"], "all")["matched"])
        self.assertTrue(evaluation({"手机号"}, ["手机号", "邮箱"], "any")["matched"])
        self.assertFalse(evaluation({"手机号"}, ["手机号"], "none")["matched"])
        self.assertIn("车牌号", categories({"timeline": {"frames_by_target": {"车牌": 4}}}))

    def test_sdk_receives_categories_only_and_cannot_route_process_first(self):
        tid, ids = self.add()
        observations = []
        activated = []

        async def route(agent):
            tools = {t.name: t for t in agent.tools}

            async def use(name, **items):
                args = json.dumps(items, ensure_ascii=False)
                ctx = ToolContext(
                    context=None, tool_name=name, tool_call_id=uuid.uuid4().hex, tool_arguments=args
                )
                return await tools[name].on_invoke_tool(ctx, args)

            plan = dict(
                action="process",
                reply="",
                task="按知识库处理符合条件的文件",
                targets=["F1", "F2"],
                sample="none",
                policy_id=None,
                field_rules=[],
            )
            self.assertIn("先用", await use("route_turn", **plan))
            result = await use(
                "screen_files", targets=["F1", "F2"], categories=["手机号"], relation="any"
            )
            observations.append(str(result))
            self.assertNotIn("13800000001", str(result))
            self.assertNotIn("example.test", str(result))
            self.assertNotIn(ids[0], str(result))
            self.assertIn("已接收", await use("route_turn", **(plan | {"targets": ["F1"]})))

        def decision(profile, agent, prompt, **kwargs):
            asyncio.run(route(agent))
            return SimpleNamespace(
                context_wrapper=SimpleNamespace(usage=SimpleNamespace(requests=3))
            )

        def worker(work, *args, **kwargs):
            self.assertEqual(work.jid, ids[0])
            work.prepare()
            return "已完成"

        with (
            patch("backend.agent.task_router.run_agent", side_effect=decision),
            patch("backend.agent.file_agent.run_model", side_effect=worker) as used,
        ):
            process_turn(
                self.chats,
                self.cid,
                tid,
                self.prompt,
                configured(self.store),
                ids,
                on_processing=activated.append,
            )
        last = self.chats.get(self.cid)["turns"][-1]
        self.assertEqual(last["state"], "done", last["answer"])
        self.assertEqual(activated, [ids[0]])
        self.assertEqual(len(last["artifacts"]), 1)
        self.assertEqual(len(observations), 1)
        self.assertEqual([i["screening"]["matched"] for i in last["work_items"]], [True, False])
        self.assertTrue(all(i["observations"] for i in last["work_items"]))
        self.assertFalse(self.store.get(ids[1])["run"])
        self.assertEqual(self.store.get(ids[1])["state"], "ready")
        self.assertEqual(used.call_count, 1)

    def test_explicit_files_must_be_measured_together_before_filtering(self):
        question = "检查 F1、F2，只处理手机号不等于 0 次的文件。"
        tid, ids = self.add(question)
        files = {"F1": ids[0], "F2": ids[1]}
        events = []
        selection = Selection(
            self.store,
            self.cid,
            tid,
            files,
            WorkspaceIndex(self.store),
            set(files),
            ids,
            question,
            lambda *event: events.append(event),
        )
        with self.assertRaises(InputError):
            selection.measure(["F1"], ["手机号"], "any", [])
        self.assertEqual(events[0][0], "target_mismatch")
        result = selection.measure(["F2", "F1"], ["手机号"], "any", [])
        self.assertEqual(result["eligible"], ["F1"])
        self.assertIsNone(selection.guard_plan("process", ["F1"]))
        self.assertIsNone(selection.guard_plan("process", ["F1", "F2"], process_targets=["F1"]))
        self.assertIsNotNone(selection.guard_plan("process", ["F1", "F2"], process_targets=["F2"]))

    def test_mixed_plan_validates_every_assignment_not_just_writes(self):
        question = "F1 只检查，不要生成脱敏文件。F2 生成外发版。"
        tid, ids = self.add(question)
        files = {"F1": ids[0], "F2": ids[1]}
        selection = Selection(
            self.store,
            self.cid,
            tid,
            files,
            WorkspaceIndex(self.store),
            set(files),
            ids,
            question,
            lambda *a: None,
        )
        self.assertIsNone(selection.guard_plan("process", ["F1", "F2"], process_targets=["F2"]))
        self.assertIsNotNone(selection.guard_plan("process", ["F2"], process_targets=["F2"]))

    def test_reusing_the_measurements_does_not_duplicate_library_sources(self):
        job = self.c.post("/api/samples/document").json()["id"]
        tid, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, self.prompt, "sdk")
        index = WorkspaceIndex(self.store)
        self.assertEqual(index.search(ext="txt")["matched"], 1)
        probe = Selection(
            self.store, self.cid, tid, {}, index, set(), [], self.prompt, lambda *a: None
        )
        result = probe.measure(["L1"], ["手机号"], "any", [])
        self.assertEqual(result["eligible"], ["L1"])
        self.assertEqual(result, probe.measure(["L1"], ["手机号"], "any", []))
        self.assertEqual(len(self.chats.get(self.cid)["sources"]), 1)
        self.assertFalse(self.store.get(job)["run"])
        self.assertIsNotNone(probe.guard_plan("process", ["F1"]))
        self.assertIsNone(probe.guard_plan("process", ["L1"]))
        with self.assertRaises(InputError):
            probe.measure(["L1"], ["邮箱"], "any", [])

    def test_zero_matches_and_read_only_measurement_leave_jobs_unchanged(self):
        question = "只为含银行卡的资料生成副本。"
        tid, ids = self.add(question, True)
        files = {"F1": ids[0], "F2": ids[1]}
        before = [self.store.get(j) for j in ids]
        selector = Selection(
            self.store,
            self.cid,
            tid,
            files,
            WorkspaceIndex(self.store),
            set(files),
            ids,
            question,
            lambda *a: None,
        )
        with self.assertRaises(InputError):
            selector.measure(["F1"], ["银行卡号"], "any", [])
        result = selector.measure(["F1", "F2"], ["银行卡号"], "any", [])
        self.assertEqual(result["eligible"], [])
        self.assertEqual(before, [self.store.get(j) for j in ids])
