"""Verify immutable policy snapshots and keep proprietary names out of provider traffic."""

import asyncio
import io
import json
import tempfile
import time
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from agents.tool_context import ToolContext
from docx import Document
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from backend.delivery.masking_service import claim, execute
from backend.workspace.job_store import Store
from backend.media.ocr_detection import text_regions
from backend.rules.term_dictionary import for_job, model_context
from backend.agent.intent_parser import disclosure_safe
from backend.gateway.http_server import make_app

FORMS = ["合成星河研究所", "合成星河", "Nebula-19"]


class LocalTerms(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        app = make_app(self.tmp)
        self.client = self.enterContext(TestClient(app))
        self.store = app.state.store
        self.chats = app.state.chats

    def group(self, method="alias", forms=None):
        r = self.client.post(
            "/api/terms", json={"forms": forms or FORMS, "category": "company", "method": method}
        )
        self.assertEqual(r.status_code, 201, r.text)
        data = r.json()
        self.assertNotIn("forms", data)
        return data

    def upload(self, text, name="样例.txt"):
        r = self.client.post(
            "/api/jobs", files={"file": (name, text.encode() if isinstance(text, str) else text)}
        )
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()["id"]

    def run_job(self, job):
        claim(self.store, job, "执行", "local", {})
        execute(self.store, job, "执行", "local")
        result = self.store.get(job)
        self.assertEqual(result["state"], "verified", result["progress"])
        return self.client.get(f"/api/jobs/{job}/download").content

    def test_private_aliases_do_not_cross_versions(self):
        first = self.group()
        alias = f"〔机构·{first['token']}〕"
        original = "合成星河研究所、合成星河、NEBULA-19、Ｎｅｂｕｌａ－１９"
        job = self.upload(original, "合成星河.txt")
        row = self.store.get(job)
        for value in FORMS:
            self.assertNotIn(value, json.dumps(row, ensure_ascii=False))
        url = "/api/terms/" + first["id"]
        body = self.client.get(url).json() | {"method": "redact"}
        self.assertEqual(self.client.put(url, json=body).status_code, 200)
        self.assertEqual(self.client.put(url, json=body).status_code, 409)
        newer = self.upload(original)
        self.store = Store(self.tmp)
        self.assertEqual(self.run_job(job).decode(), "、".join([alias] * 4))
        self.assertEqual(self.run_job(newer).decode(), "***、***、***、***")
        self.assertEqual(
            self.client.put(url + "/enabled", json={"version": 2, "enabled": False}).status_code,
            200,
        )
        self.assertFalse(self.store.get(self.upload(original))["meta"]["private_hits"])
        self.assertEqual(self.run_job(job).decode(), "、".join([alias] * 4))

    def test_literals_longest_match_and_collision_checks(self):
        group = self.group(forms=["Project.*", "Project", "星河（甲）"])
        trial = self.client.post(
            "/api/terms/try", json={"text": "PROJECT.* / Project / 星河(甲)"}
        ).json()
        self.assertEqual(trial["counts"], {"机构词": 3})
        self.assertEqual(trial["output"].count(group["token"]), 3)
        self.assertNotIn(".*", trial["output"])
        conflict = self.client.post(
            "/api/terms",
            json={"category": "project", "method": "redact", "forms": ["ＰＲＯＪＥＣＴ"]},
        )
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(
            self.client.post("/api/terms/search", json={"text": "星河"}).json()["ids"],
            [group["id"]],
        )
        self.assertNotIn("星河", self.client.get("/api/terms").text)

    def test_raw_names_never_reach_the_model_decision_or_worker(self):
        self.group()
        sensitive = "合成星河"
        usages = []

        def router(profile, agent, prompt, **kwargs):
            tools = {t.name: t for t in agent.tools}
            usages.append(prompt)
            usages.append(agent.instructions)

            async def act():
                context = ToolContext(
                    context=None, tool_name="qa", tool_call_id="qa_01", tool_arguments="{}"
                )
                for name in ["vocabulary_overview", "read_rule_library"]:
                    usages.append(str(await tools[name].on_invoke_tool(context, "{}")))
                await tools["route_turn"].on_invoke_tool(
                    context,
                    json.dumps(
                        dict(
                            action="process",
                            targets=["F1"],
                            sample="none",
                            policy_id=None,
                            field_rules=[],
                            reply="",
                            task="生成外发版",
                        )
                    ),
                )

            asyncio.run(act())
            return SimpleNamespace(
                context_wrapper=SimpleNamespace(usage=SimpleNamespace(requests=2))
            )

        def worker(work, task, conversation):
            usages.extend([task, conversation, str(work.inspect()[0]), str(work.policy()[0])])
            work.call("make_preview", work.generate)
            work.call("verify_preview", work.verify)
            return "执行完成"

        cid = uuid.uuid4().hex
        with (
            patch.dict("os.environ", {"OPENAI_API_KEY": "test-only"}),
            patch("backend.agent.task_router.run_agent", side_effect=router),
            patch("backend.agent.file_agent.run_model", side_effect=worker),
        ):
            r = self.client.post(
                f"/api/chats/{cid}/turns",
                data={"client_key": uuid.uuid4().hex, "text": "请将合成星河文件脱敏"},
                files=[
                    ("files", ("合成星河.txt", "与合成星河研究所对接。手机 13800000001".encode()))
                ],
            )
            self.assertEqual(r.status_code, 202)
            for _ in range(140):
                chat = self.chats.get(cid)
                if chat["turns"][0]["state"] != "running":
                    break
                time.sleep(0.02)
            self.assertEqual(chat["turns"][0]["state"], "done", chat["turns"][0]["answer"])
        self.assertGreaterEqual(len(usages), 8)
        for value in [sensitive, "13800000001"]:
            self.assertNotIn(value, "\n".join(usages))
            self.assertNotIn(value, json.dumps(chat, ensure_ascii=False))

    def test_office_packages_and_ocr_use_the_frozen_dictionary(self):
        item = self.group()
        book = Workbook()
        book.active.title = "合成星河项目"
        book.active["A1"] = "合成星河记录"
        word = Document()
        p = word.add_paragraph("联系合成")
        p.add_run("星河研究所").bold = True
        for doc, ext in [(book, "xlsx"), (word, "docx")]:
            data = io.BytesIO()
            doc.save(data)
            jid = self.upload(data.getvalue(), "业务." + ext)
            out = self.run_job(jid)
            with ZipFile(io.BytesIO(out)) as z:
                whole = b"".join(z.read(name) for name in z.namelist())
            self.assertNotIn("合成星河".encode(), whole)
            self.assertIn(item["token"].encode(), whole)
            if ext == "xlsx":
                self.assertEqual(load_workbook(io.BytesIO(out)).active.title, "工作表 1")
        vocab = for_job(self.store, self.store.get(jid))
        polygons = [[(0, 0), (34, 0), (34, 25), (0, 25)], [(43, 0), (84, 0), (84, 25), (43, 25)]]
        hits = text_regions(polygons, ["合成", "星河"], terms=vocab)
        self.assertEqual([h[-1] for h in hits], ["敏感文字|专有词"] * 2)

    def test_deactivated_names_in_older_chat_remain_filtered_for_the_model(self):
        entry = self.group()
        jid = self.upload("合成星河研究所")
        cid = uuid.uuid4().hex
        tid, _ = self.chats.reserve(cid, uuid.uuid4().hex, "test", "sdk")
        self.chats.add_source(cid, tid, jid)
        self.chats.finish(cid, tid, "完成", "done")
        self.client.put(
            "/api/terms/" + entry["id"] + "/enabled", json={"enabled": False, "version": 1}
        ).raise_for_status()
        with model_context(self.store, cid):
            self.assertNotIn("合成星河", disclosure_safe("请重新处理合成星河的文档"))
        with model_context(self.store, uuid.uuid4().hex):
            self.assertIn("合成星河", disclosure_safe("请重新处理合成星河的文档"))

    def test_partial_overlap_fails_closed_and_opaque_header_is_not_published(self):
        self.group(forms=["1380000"])
        job = self.upload("手机号=13800000001")
        self.assertEqual(self.run_job(job).decode(), "手机号=***")
        response = self.client.post(
            "/api/jobs", files={"file": ("x.csv", "公司1380000,手机\nabc,13800000001".encode())}
        )
        self.assertEqual(response.status_code, 422)
