"""Exact business identifier formats across revisions, data channels and the tool boundary."""

import io
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import numpy as np
from fastapi.testclient import TestClient
from openpyxl import Workbook
from PIL import Image, ImageDraw, ImageFont

from backend.rules import code_rules
from backend.agent.orchestrator import import_source
from backend.agent.intent_parser import disclosure_safe
from backend.documents.field_rules import DEFAULT
from backend.documents.text_detection import RecognizedDocument
from backend.delivery.masking_service import claim, create_job, execute
from backend.rules.term_dictionary import active, model_context
from backend.media.ocr_detection import text_regions
from backend.gateway.http_server import make_app

SPEC = {"prefix": "SUP-", "alphabet": "digits", "width": 6}
ENTRY = {"name": "合成供应商代码", **SPEC}


class CodeFormatTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        app = make_app(root)
        self.c = self.enterContext(TestClient(app))
        self.store = app.state.store
        self.chats = app.state.chats

    def install(self):
        response = self.c.post("/api/code-rules", json=ENTRY)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertNotIn("prefix", response.json())
        return "/api/code-rules/" + response.json()["id"]

    def run_copy(self, jid, **changes):
        version = claim(self.store, jid, "生成", "local", changes)
        execute(self.store, jid, "生成", "local", expected_run=version)
        job = self.store.get(jid)
        self.assertEqual(job["state"], "verified", job["progress"])
        return job, (self.store.directory(jid) / job["output"]).read_bytes()

    def test_fixed_width_unicode_and_boundary_checks(self):
        samples = [
            ("SUP-123456，sup-199101", "***，***", 2),
            ("订单 XSUP-123456 和 SUP-000001A", "订单 XSUP-123456 和 SUP-000001A", 0),
            ("SUP-0000010 和 SUP-00002", "SUP-0000010 和 SUP-00002", 0),
            ("编号ＳＵＰ－０００１２３，SUP-\u200b123456。", "编号***，***。", 2),
        ]
        with patch("agents.Runner.run") as calls:
            for text, output, count in samples:
                result = self.c.post("/api/code-rules/trial", json={"text": text, "spec": SPEC})
                self.assertEqual(result.json(), {"matches": count, "output": output})
            self.assertEqual(self.c.get("/api/code-rules").json(), [])
            calls.assert_not_called()

    def test_effective_snapshot_and_conversation_stay_pinned(self):
        url = self.install()
        cid = uuid.uuid4().hex
        tid, _ = self.chats.reserve(cid, uuid.uuid4().hex, "编码试算", "sdk")
        jid = import_source(
            self.chats,
            cid,
            tid,
            "SUP-016688.txt",
            io.BytesIO("编码 SUP-016688，工单号 13900001111".encode()),
        )
        first = self.store.get(jid)
        self.assertNotIn("SUP-", json.dumps(first["policy"]))
        self.assertNotIn("SUP-", first["filename"])
        self.c.put(url, json=ENTRY | {"version": 1, "enabled": False}).raise_for_status()
        self.assertEqual(self.c.put(url, json=ENTRY | {"version": 1}).status_code, 409)
        with model_context(self.store, cid):
            self.assertEqual(disclosure_safe("编码 SUP-016688"), "编码 〈业务编码〉")
        job, data = self.run_copy(jid)
        self.assertEqual(data.decode(), "编码 ***，工单号 13900001111")
        self.assertEqual(job["report"]["private_hits"], {"业务编码": 1})
        self.assertEqual(job["report"]["code_formats"], 1)
        next_id = create_job(
            self.store,
            "new.txt",
            io.BytesIO("编码 SUP-016688，手机 13800000001".encode()),
            "standard",
        )
        self.assertNotIn("code_rules", self.store.get(next_id)["policy"])

    def test_job_only_format_does_not_create_a_workspace_rule(self):
        raw = b'{"item":{"supplier":"SUP-123456"},"ticket":"13900001111"}'
        jid = create_job(self.store, "json.json", io.BytesIO(raw), "standard")
        job, data = self.run_copy(jid, code_specs=[SPEC])
        self.assertEqual(data, raw.replace(b"SUP-123456", b"***"))
        self.assertEqual(self.c.get("/api/code-rules").json(), [])
        second, out = self.run_copy(jid, code_specs=[SPEC])
        self.assertEqual(out, data)
        self.assertEqual(second["report"]["code_formats"], job["report"]["code_formats"])

    def test_formats_override_overlapping_aliases_and_scan_output_again(self):
        self.c.post(
            "/api/terms", json={"forms": ["SUP-"], "category": "product", "method": "alias"}
        ).raise_for_status()
        self.install()
        with self.store.connection() as db:
            terms = active(db)
        self.assertEqual(terms.hide("SUP-654321"), "〈业务编码〉")
        raw = b"SUP-654321"
        doc = RecognizedDocument(raw, "txt", DEFAULT, terms=terms)
        self.assertEqual(doc.make(DEFAULT), b"***")
        self.assertFalse(doc.verify(raw, DEFAULT)["passed"])
        self.assertEqual(doc.private_hits, {"业务编码": 1})
        self.assertEqual(self.c.post("/api/code-rules", json=ENTRY).status_code, 409)
        self.assertEqual(
            self.c.post("/api/code-rules", json=ENTRY | {"prefix": "A.*"}).status_code, 422
        )

    def test_table_package_and_actual_ocr_cover_synthetic_codes(self):
        self.install()
        book = Workbook()
        book.active.append(["供应商编码", "手机号"])
        book.active.append(["SUP-004201", "13800000001"])
        doc = io.BytesIO()
        book.save(doc)
        doc.seek(0)
        jid = create_job(self.store, "office.xlsx", doc, "standard")
        _, out = self.run_copy(jid)
        with ZipFile(io.BytesIO(out)) as z:
            blob = b"".join(z.read(n) for n in z.namelist())
        self.assertNotIn(b"SUP-004201", blob)
        self.assertIn(b"138****0001", blob)
        font = Path("C:/Windows/Fonts/msyh.ttc")
        if not font.exists():
            self.skipTest("OCR fixture requires a Windows Chinese font")
        im = Image.new("RGB", (830, 300), "white")
        ink = ImageDraw.Draw(im)
        ink.text((50, 44), "SUP-004201", fill="black", font=ImageFont.truetype(str(font), 44))
        raw = io.BytesIO()
        im.save(raw, "PNG")
        raw.seek(0)
        image = create_job(
            self.store, "image.png", raw, "standard", face=False, ocr=True, plates=False
        )
        job, content = self.run_copy(image)
        self.assertEqual(job["report"]["categories"].get("业务编码"), 1)
        result = np.array(Image.open(io.BytesIO(content)))
        self.assertFalse(result[54:94, 62:285].any())

    def test_fragmented_ocr_and_explicit_format_consent(self):
        self.install()
        with self.store.connection() as db:
            terms = active(db)
        locations = [
            [(20, 15), (90, 15), (90, 44), (20, 44)],
            [(100, 16), (176, 16), (176, 45), (100, 45)],
        ]
        hits = text_regions(locations, ["SUP-", "123456"], terms=terms)
        self.assertEqual([b[-1] for b in hits], ["敏感文字|业务编码"] * 2)
        spec = code_rules.CodeSpec(**SPEC)
        for statement in ("以 SUP- 开头后接六位数字的统一遮挡", "前缀SUP-后跟6个数字"):
            self.assertTrue(code_rules.authorized(spec, statement))
        for bad in (
            "生成一份外发版",
            "前缀TEST-后接6位数字",
            "前缀SUP-后接6位字母",
            "前缀SUP-后接8位数字",
        ):
            self.assertFalse(code_rules.authorized(spec, bad))

    def test_two_formats_are_indivisible_and_cannot_swap_lengths(self):
        text = "请遮挡以SUP-开头后接6位数字、QC_后接四位字母的编号。"
        other = {"prefix": "QC_", "width": 4, "alphabet": "letters"}
        self.assertEqual(code_rules.declared(text), {("sup-", 6, "digits"), ("qc_", 4, "letters")})
        for item in (SPEC, other):
            self.assertTrue(code_rules.authorized(code_rules.CodeSpec(**item), text))
        self.assertFalse(code_rules.authorized(code_rules.CodeSpec(**(SPEC | {"width": 4})), text))
        self.assertFalse(
            code_rules.authorized(code_rules.CodeSpec(**(other | {"alphabet": "digits"})), text)
        )
        self.assertFalse(
            code_rules.authorized(code_rules.CodeSpec(**SPEC), "不要遮挡以 SUP- 开头的 6 位数字")
        )
        data = b"SUP-012345, QC_ABCD, QC_AB12"
        jid = create_job(self.store, "sample.txt", io.BytesIO(data), "standard")
        job, result = self.run_copy(jid, code_specs=[SPEC, other])
        self.assertEqual(result, b"***, ***, QC_AB12")
        self.assertEqual(job["report"]["private_hits"], {"业务编码": 2})

    def test_proposals_roundtrip_and_hidden_content_in_follow_up(self):
        cid = uuid.uuid4().hex
        tid, _ = self.chats.reserve(cid, uuid.uuid4().hex, "起草", "sdk")
        specs = [SPEC, {"prefix": "QC_", "width": 4, "alphabet": "letters"}]
        self.chats.code_proposal(tid, specs)
        self.chats.finish(cid, tid, "草案已就绪", "answered")
        self.assertEqual(self.chats.get(cid)["turns"][0]["code_proposals"], specs)
        self.assertFalse(self.c.get("/api/code-rules").json())
        with model_context(self.store, cid):
            self.assertEqual(
                disclosure_safe("SUP-123456 和 QC_ABCD"), "〈业务编码〉 和 〈业务编码〉"
            )
        with model_context(self.store, uuid.uuid4().hex):
            self.assertEqual(disclosure_safe("SUP-123456"), "SUP-123456")

    def test_inline_example_is_removed_even_before_saving_a_rule(self):
        example = "请遮住以 SUP- 开头、后接 6 位数字的编号，例如 SUP-123456。"
        expected = "请遮住以 SUP- 开头、后接 6 位数字的编号，例如 〈业务编码〉。"
        self.assertEqual(disclosure_safe(example), expected)
        preview = self.c.post(
            "/api/chats/" + uuid.uuid4().hex + "/privacy-preview", json={"text": example}
        )
        self.assertEqual(preview.json()["model_message"], expected)
        self.assertFalse(self.c.get("/api/code-rules").json())
