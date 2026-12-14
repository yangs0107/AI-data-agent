"""Exercise chat, automation and CLI through the SDK using an offline model transport."""

import io
import json
import os
import sys
import tempfile
import unittest
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agents import ModelResponse, OpenAIResponsesModel, Usage
from fastapi.testclient import TestClient
from openai.types.responses import (
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
)

from backend.gateway import cli
from backend.rules import attachment_terms as extra_terms
from backend.documents.field_rules import InputError
from backend.gateway.http_server import make_app


class IntakeParity(unittest.TestCase):
    word = "演练代称甲"
    missing = "演练代称乙"
    pasted = "用于本机检查的演练长句"
    source = "本文件包含演练代称甲。手机 13800000001"

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = root / "source.txt"
        self.file.write_text(self.source, encoding="utf-8")
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "MASKING_DATA_DIR": str(root / "data"),
                    "OPENAI_API_KEY": "offline-test",
                    "MASKING_AGENT_PROVIDER": "openai",
                },
            )
        )
        self.app = make_app(root / "data")
        self.client = self.enterContext(TestClient(self.app))
        self.chats = self.app.state.chats
        self.store = self.app.state.store
        self.enterContext(
            patch.object(
                self.app.state.pool, "submit", side_effect=lambda func, *a, **kw: func(*a, **kw)
            )
        )
        self.requests = []
        self.inspection = False
        self.targets = ["F1"]

        async def sample(model, *args, **kwargs):
            names = {t.name for t in kwargs["tools"]}
            self.requests.append((names, kwargs["system_instructions"], kwargs["input"]))
            if "route_turn" in names:
                name = "route_turn"
                params = dict(
                    action="inspect" if self.inspection else "process",
                    reply="",
                    task="检查附件" if self.inspection else "按要求生成并核验",
                    targets=self.targets,
                    sample="none",
                )
                if not self.inspection:
                    params.update(policy_id=None, field_rules=[])
            elif not self.inspection:
                name, params = "prepare_delivery", {}
            elif not any(
                isinstance(item, dict) and item.get("type") == "function_call_output"
                for item in kwargs["input"]
            ):
                name, params = "inspect_sensitive_content", {}
            else:
                output = ResponseOutputMessage(
                    id="offline-answer",
                    type="message",
                    role="assistant",
                    status="completed",
                    content=[
                        ResponseOutputText(type="output_text", text="已检查。", annotations=[])
                    ],
                )
                return ModelResponse(output=[output], usage=Usage(requests=1), response_id=None)
            output = ResponseFunctionToolCall(
                name=name,
                arguments=json.dumps(params),
                type="function_call",
                call_id=f"call_{len(self.requests)}",
            )
            return ModelResponse(output=[output], usage=Usage(requests=1), response_id=None)

        self.enterContext(patch.object(OpenAIResponsesModel, "get_response", new=sample))

    def submit(self, entry, prompt, resume=None):
        self.requests.clear()
        if entry == "chat":
            cid = uuid.uuid4().hex
            response = self.client.post(
                f"/api/chats/{cid}/turns",
                data={"text": prompt, "client_key": uuid.uuid4().hex},
                files={"files": (self.file.name, self.file.read_bytes())},
            )
            response.raise_for_status()
        elif entry == "automation":
            source = self.client.post(
                "/api/jobs", files={"file": (self.file.name, self.file.read_bytes())}
            ).json()["id"]
            response = self.client.post(
                "/api/automations",
                json={
                    "name": "离线验收",
                    "prompt": prompt,
                    "trigger": "manual",
                    "source": source,
                },
            )
            response.raise_for_status()
            task = response.json()["id"]
            self.client.post(f"/api/automations/{task}/run").raise_for_status()
            record = next(t for t in self.app.state.automations.items() if t["id"] == task)
            cid = record["history"][0]["chat"]
        else:
            source_args = ["--resume", resume] if resume else ["--file", str(self.file)]
            with (
                patch.object(sys, "argv", ["cli", *source_args, "--request", prompt]),
                redirect_stdout(io.StringIO()),
            ):
                cli.main()
            cid = self.chats.history()[0]["id"]
        return self.chats.get(cid)

    def _batch_turn(self, prompt, contents=(), cid=None, *, inspect=False, common=()):
        self.targets = ["F2", "F1"]  # Dispatch order must not change the user's assignments.
        self.inspection = inspect
        cid = cid or uuid.uuid4().hex
        self.client.post(
            f"/api/chats/{cid}/turns",
            data={
                "text": prompt,
                "client_key": uuid.uuid4().hex,
                "inspect_only": str(inspect).lower(),
                "additional": json.dumps(common),
            },
            files=[
                ("files", (f"sample{i}.txt", text.encode())) for i, text in enumerate(contents, 1)
            ],
        ).raise_for_status()
        return self.chats.get(cid)

    def test_quoted_masks_have_separate_scopes_and_independent_downloads(self):
        prompt = "F1 额外遮挡“青岚试制”，F2 额外遮挡“暮湾站”，两份都生成"
        words = ("青岚试制", "暮湾站")
        for sources in (words, ("青岚试制，暮湾站",) * 2):
            with self.subTest(sources=sources):
                chat = self._batch_turn(prompt, sources)
                for revision in (1, 2):
                    turn = chat["turns"][-1]
                    self.assertEqual(turn["state"], "done", turn["answer"])
                    self.assertEqual(len(turn["artifacts"]), 2)
                    for src, original, target in zip(chat["sources"], sources, words, strict=True):
                        job = src["id"]
                        download = self.client.get(f"/api/jobs/{job}/download")
                        self.assertEqual(download.status_code, 200)
                        self.assertEqual(
                            download.content.decode("utf-8-sig"), original.replace(target, "***")
                        )
                        self.assertEqual(self.store.get(job)["report"]["extra_terms"]["total"], 1)
                        self.assertNotIn(target, repr(self.requests))
                    if revision == 1:
                        chat = self._batch_turn("F1 和 F2 按原要求再生成一版", cid=chat["id"])

    def test_inspection_retains_private_scopes_and_shared_terms_for_generation(self):
        prompt = "第一份额外遮挡“青岚试制”，第二份额外遮挡“暮湾站”，全部附件额外遮挡“云港码头”"
        chat = self._batch_turn(
            prompt, ("青岚试制，暮湾站，云港码头，演练附加",) * 2, inspect=True, common=["演练附加"]
        )
        turn = chat["turns"][-1]
        self.assertEqual(turn["state"], "answered", turn["answer"])
        self.assertFalse(turn["artifacts"])
        for src in chat["sources"]:
            self.assertFalse(self.store.get(src["id"])["output"])
        chat = self._batch_turn("F1 和 F2 按上次检查结果生成副本", cid=chat["id"])
        for source, expected in zip(
            chat["sources"], ("***，暮湾站，***，***", "青岚试制，***，***，***"), strict=True
        ):
            download = self.client.get(f"/api/jobs/{source['id']}/download")
            self.assertEqual(download.status_code, 200)
            self.assertEqual(download.content.decode("utf-8-sig"), expected)
        for word in ("青岚试制", "暮湾站", "演练附加", "云港码头"):
            self.assertNotIn(word, repr(self.requests))

    def test_named_scope_excludes_unmentioned_file_from_screening_and_delivery(self):
        chat = self._batch_turn(
            "sample1.txt 额外遮挡“青岚试制”，两份都生成", ("青岚试制，13800000001",) * 2
        )
        turn = chat["turns"][-1]
        self.assertEqual(turn["state"], "done", turn["answer"])
        first, second = [s["id"] for s in chat["sources"]]
        for jid, wanted in ((first, "***，138****0001"), (second, "青岚试制，138****0001")):
            download = self.client.get(f"/api/jobs/{jid}/download")
            self.assertEqual(download.status_code, 200)
            self.assertEqual(download.content.decode("utf-8-sig"), wanted)
            references = extra_terms.references(self.store, jid, [turn["id"]])
            self.assertEqual(references, [turn["id"]] if jid == first else [])

    def test_unresolved_term_assignment_stops_before_processing(self):
        for prompt in (
            "F1、F2 分别额外遮挡“青岚试制”和“暮湾站”，两份都生成",
            "第三份额外遮挡“青岚试制”，两份都生成",
            "F1 额外遮挡“青岚试制” F2 额外遮挡“暮湾站”，两份都生成",
            "未知附件.txt 额外遮挡“青岚试制”，两份都生成",
        ):
            with self.subTest(prompt=prompt):
                chat = self._batch_turn(prompt, ("青岚试制，暮湾站",) * 2)
                turn = chat["turns"][-1]
                self.assertEqual(turn["state"], "needs_input", turn["answer"])
                self.assertFalse(turn["artifacts"])
                self.assertFalse(turn["work_items"])
                self.assertFalse(self.requests)
                for src in chat["sources"]:
                    self.assertFalse(extra_terms.references(self.store, src["id"]))

    def test_local_literals_and_pasted_text_stay_local_and_bind_only_to_selected_file(self):
        prompt = (
            f"请处理 F1，生成外发版，额外遮挡“{self.word}”和“{self.missing}”。"
            + "\n"
            + chr(96) * 3
            + "txt\n"
            + self.pasted
            + "\n"
            + chr(96) * 3
        )
        for entry in ("chat", "automation", "cli"):
            with self.subTest(entry=entry):
                chat = self.submit(entry, prompt)
                turn = chat["turns"][-1]
                self.assertEqual(turn["state"], "done", turn["answer"])
                self.assertEqual(turn["extra_count"], 2)
                self.assertEqual(len(chat["sources"]), 2)
                self.assertEqual(len(self.requests), 2)
                for private in (self.word, self.missing, self.pasted, "13800000001"):
                    self.assertNotIn(private, repr(self.requests))
                self.assertIn("〈指定词〉", repr(self.requests))
                job, other = [s["id"] for s in chat["sources"]]
                self.assertEqual(extra_terms.references(self.store, job), [turn["id"]])
                self.assertFalse(extra_terms.references(self.store, other))
                verified = self.store.get(job)
                self.assertEqual(verified["report"]["extra_terms"]["unconfirmed"], 1)
                body = (self.store.directory(job) / verified["output"]).read_text(encoding="utf-8")
                self.assertNotIn(self.word, body)
                self.assertIn("138****0001", body)
                self.assertEqual(turn["work_items"][0]["state"], "pending")
                self.assertEqual(self.client.get(f"/api/jobs/{job}/download").status_code, 409)

    def test_read_only_locks_tool_permissions_in_each_entry_and_cli_resume(self):
        self.inspection = True
        original = None
        for entry in ("chat", "automation", "cli", "resume"):
            with self.subTest(entry=entry):
                chat = self.submit(entry, "只检查附件中的敏感信息，不要生成副本。", original)
                turn = chat["turns"][-1]
                self.assertTrue(turn["inspect_only"])
                self.assertEqual(turn["state"], "answered", turn["answer"])
                self.assertFalse(turn["artifacts"])
                self.assertEqual(len(self.requests), 3)
                self.assertNotIn("plan_files", self.requests[0][0])
                self.assertNotIn("prepare_delivery", self.requests[1][0])
                if entry == "cli":
                    original = chat["sources"][0]["id"]
                if entry == "resume":
                    self.assertEqual([s["id"] for s in chat["sources"]], [original])
                    self.assertEqual(len(chat["turns"]), 2)

    def test_invalid_cli_prompt_does_not_import_files_or_start_model(self):
        with self.assertRaises(InputError):
            self.submit("cli", "额外遮挡“未闭合")
        self.assertFalse(self.requests)
        self.assertFalse(self.store.list_jobs())

    def test_cli_resume_attaches_preexisting_job_without_creating_a_copy(self):
        job = self.client.post(
            "/api/jobs", files={"file": (self.file.name, self.file.read_bytes())}
        ).json()["id"]
        chat = self.submit("cli", "按规则生成外发版", resume=job)
        self.assertEqual([s["id"] for s in chat["sources"]], [job])
        self.assertEqual(len(self.store.list_jobs()), 1)
        self.assertEqual(chat["turns"][0]["state"], "done")

    def test_cli_resume_in_multi_file_chat_keeps_selected_source_and_checks_target_conflicts(self):
        fence = chr(96) * 3
        pasted = f"\n{fence}txt\n手机 13900000002\n{fence}"
        chat = self.submit("cli", "处理 F1。" + pasted)
        first, selected = [s["id"] for s in chat["sources"]]
        self.targets = []
        chat = self.submit("resume", "按规则生成副本。", selected)
        turn = chat["turns"][-1]
        self.assertEqual(turn["state"], "done", turn["answer"])
        self.assertEqual(turn["scope"], [selected])
        self.assertEqual(json.loads(self.requests[0][2][0]["content"])["selected_source"], "F2")
        for targets in ([], ["F1"], ["F3"]):
            with self.subTest(targets=targets):
                self.targets = targets
                chat = self.submit(
                    "resume", f"生成副本，额外遮挡“{self.word}”。" + pasted, selected
                )
                turn = chat["turns"][-1]
                self.assertEqual(turn["state"], "needs_input", turn["answer"])
                self.assertFalse(turn["artifacts"])
                self.assertFalse(turn["work_items"])
                self.assertEqual(len(self.requests), 1)
                for source in chat["sources"]:
                    self.assertFalse(extra_terms.references(self.store, source["id"]))

        self.targets = ["F2", "F1"]
        chat = self.submit("resume", "给 F2 和 F1 都生成副本。", selected)
        turn = chat["turns"][-1]
        self.assertEqual(turn["state"], "done", turn["answer"])
        self.assertEqual(set(turn["scope"]), {selected, first})
        with self.assertRaisesRegex(InputError, "最多 6 份"):
            self.submit("resume", "生成副本。" + pasted * 6, selected)
        self.assertFalse(self.requests)
