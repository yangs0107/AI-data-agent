"""Long conversations are paged locally. Old context is data, not authority to issue copies."""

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

from backend.agent.orchestrator import import_source
from backend.agent.task_router import decide
from backend.agent.context_history import ConversationWindow
from backend.agent.model_context import named_context
from backend.gateway.model_gateway import configured
from backend.gateway.http_server import make_app


class HistoryTests(unittest.TestCase):
    def setUp(self):
        app = make_app(self.enterContext(tempfile.TemporaryDirectory()))
        self.client = self.enterContext(TestClient(app))
        self.store = app.state.store
        self.chats = app.state.chats
        self.cid = uuid.uuid4().hex

    def window(self, count=65, query="请查看 F3、D2、I1 和新来的附件"):
        payload = {
            "current_message": query,
            "new_attachments": [f"F{count}"],
            "explicitly_named_available_files": [],
            "files": [],
            "deliveries": [],
            "history": [],
            "unfinished": [],
        }
        prior, by_id, reports = [], {}, {}
        for i in range(1, count + 1):
            ref, job, tid = f"F{i}", f"source-{i}", f"turn-{i}"
            by_id[job] = ref
            payload["files"].append({"ref": ref, "name": f"资料-{i}.csv", "state": "verified"})
            payload["deliveries"].append({"ref": f"D{i}", "source": ref, "revision": 1})
            if i <= 25:
                reports[f"I{i}"] = (tid, [ref])
            if i > 30:
                payload["unfinished"].append({"ref": ref, "batch": i, "state": "needs_input"})
            prior.append(
                {
                    "id": tid,
                    "state": "done",
                    "question": f"查询第{i}批 13800000001",
                    "answer": "核验完成",
                    "scope": [job],
                    "artifacts": [{"job": job, "revision": 1}],
                }
            )
        original_size = len(json.dumps(payload, ensure_ascii=False))
        window = ConversationWindow(payload, prior, by_id, reports)
        return window, payload, original_size

    def test_window_size_is_bounded_and_refs_remain_stable(self):
        view, payload, before = self.window(180)
        self.assertTrue(view.partial)
        self.assertLess(len(json.dumps(payload, ensure_ascii=False)), before // 3)
        self.assertLessEqual(len(payload["files"]), 18)
        self.assertLessEqual(len(payload["deliveries"]), 16)
        self.assertLessEqual(len(payload["unfinished"]), 12)
        self.assertEqual(payload["conversation_counts"]["files"], 180)
        self.assertTrue({"F3", "F180", "I1", "D2"} <= view.allowed)
        self.assertFalse({"F7", "D7", "I7"} & view.allowed)
        entry = view.search("D7")["items"][0]
        self.assertEqual(entry["files"][0]["ref"], "F7")
        self.assertEqual(entry["inspection"]["report"], "I7")
        self.assertNotIn("13800000001", str(entry))
        self.assertTrue({"F7", "D7", "I7"} <= view.allowed)

    def test_earliest_specific_and_paged_records(self):
        view, _, _ = self.window()
        oldest = view.search(oldest_first=True)
        self.assertEqual([r["turn"] for r in oldest["items"]], [1, 2, 3, 4, 5])
        page = view.search(offset=oldest["next_offset"], oldest_first=True)
        self.assertEqual(page["items"][0]["turn"], 6)
        self.assertEqual(view.search("第21批")["items"][0]["turn"], 21)
        self.assertEqual(view.search("F1")["items"][0]["turn"], 1)
        self.assertEqual(len(view.search("F1")["items"]), 1)
        self.assertEqual(view.search(turn_number=25)["items"][0]["turn"], 25)
        self.assertIn("error", view.search(offset=-1))

    def test_sidebar_retrieval_is_local_paged_and_does_not_search_file_contents(self):
        for n in range(35):
            tid, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, f"回访问题{n}", "sdk")
            if n == 2:
                import_source(
                    self.chats,
                    self.cid,
                    tid,
                    "待交付资料.csv",
                    io.BytesIO("备注,手机\n不可搜的附件原文,13800000001".encode()),
                )
            self.chats.finish(self.cid, tid, f"答复编号{n}", "answered")

        def search(keyword, offset=0):
            r = self.client.post("/api/history/search", json={"query": keyword, "offset": offset})
            r.raise_for_status()
            return r.json()

        with patch("agents.Runner.run") as external:
            first = search("回访问题")
            self.assertEqual(len(first["items"]), 30)
            second = search("回访问题", first["next_offset"])
            self.assertEqual(len(second["items"]), 5)
            self.assertEqual(search("答复编号34")["items"][0]["part"], "答复")
            self.assertEqual(search("待交付资料")["items"][0]["part"], "附件")
            self.assertEqual(search("不可搜的附件原文")["items"], [])
            external.assert_not_called()

    def test_actual_router_reads_older_turn_and_cannot_select_an_unseen_ref(self):
        for n in range(24):
            tid, _ = self.chats.reserve(
                self.cid, uuid.uuid4().hex, "早期交付约定" if not n else f"普通记录{n}", "sdk"
            )
            import_source(
                self.chats, self.cid, tid, f"隐藏清单{n}.txt", io.BytesIO(b"phone=13800000001")
            )
            self.chats.finish(self.cid, tid, "无需执行", "answered")
        question = "找出第一轮对应的文件，只检查这一份。"
        tid, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, question, "sdk")
        events = []

        async def act(agent, prompt):
            self.assertNotIn("早期交付约定", prompt)
            self.assertNotIn("隐藏清单", prompt)
            tools = {t.name: t for t in agent.tools}

            async def call(name, payload):
                args = json.dumps(payload)
                context = ToolContext(
                    context=None, tool_name=name, tool_call_id=uuid.uuid4().hex, tool_arguments=args
                )
                return await tools[name].on_invoke_tool(context, args)

            plan = dict(
                action="inspect",
                targets=["F1"],
                reply="",
                task="检查",
                sample="none",
                policy_id=None,
                field_rules=[],
            )
            first = await call("route_turn", plan)
            self.assertIn("先检索", first)
            result = await call(
                "search_conversation", dict(query="", turn_number=1, offset=0, oldest_first=True)
            )
            self.assertIn("早期交付约定", str(result))
            self.assertNotIn("隐藏清单", str(result))
            self.assertIn("已接收", await call("route_turn", plan))

        def fake(profile, agent, prompt, **kwargs):
            asyncio.run(act(agent, prompt))
            return SimpleNamespace(
                context_wrapper=SimpleNamespace(usage=SimpleNamespace(requests=2))
            )

        with (
            named_context(self.store, self.cid),
            patch("backend.agent.task_router.run_agent", side_effect=fake),
        ):
            plan, refs = decide(
                self.store,
                self.chats.get(self.cid),
                tid,
                question,
                [],
                lambda name, *args: events.append(name),
                configured(self.store),
            )
        self.assertIn("context_window", events)
        self.assertIn("search_conversation", events)
        self.assertEqual(plan.targets, ["F1"])
        self.assertEqual(self.store.get(refs["F1"])["filename"], "隐藏清单0.txt")
        self.assertFalse(self.store.get(refs["F1"])["run"])
