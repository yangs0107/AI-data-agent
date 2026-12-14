"""File-level checks with synthetic customer data; verify raw packages as well as the APIs."""

import io
import json
import tempfile
import unittest
from contextlib import closing
from zipfile import ZipFile

import numpy as np
import pypdfium2 as pdf
from docx import Document
from docx.enum.section import WD_SECTION
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
from openpyxl.drawing.image import Image as ExcelImage
from PIL import Image

from backend.documents.field_rules import DEFAULT
from backend.documents.office_documents import read_office
from backend.delivery.masking_service import Work, claim, execute
from backend.gateway.http_server import BASE, make_app

FIX = BASE / "fixtures"


def as_bytes(document):
    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue()


def all_parts(data):
    with ZipFile(io.BytesIO(data)) as z:
        return b"".join(z.read(name) for name in z.namelist())


class BusinessFiles(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        app = make_app(root)
        self.client = self.enterContext(TestClient(app))
        self.store = app.state.store

    def upload(self, data, name="无后缀", policy="standard"):
        r = self.client.post("/api/jobs", data={"policy": policy}, files={"file": (name, data)})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()["id"]

    def run_job(self, jid, **opts):
        claim(self.store, jid, "按规则处理", "local", opts)
        execute(self.store, jid, "按规则处理", "local")
        job = self.store.get(jid)
        self.assertEqual(job["state"], "verified", job["progress"])
        response = self.client.get("/api/jobs/" + jid + "/download")
        self.assertEqual(response.status_code, 200)
        return job, response.content

    def test_xlsx_rebuilds_hidden_data_and_removes_secondary_copies(self):
        jid = self.upload((FIX / "service-contacts.xlsx").read_bytes(), "清单13800000001.txt")
        job, data = self.run_job(jid)
        self.assertEqual(job["ext"], "xlsx")
        self.assertEqual(job["report"]["changed"], 34)
        self.assertEqual(job["report"]["structure"]["hidden_sheets"], 1)
        raw = all_parts(data)
        for text in (
            "13800000001",
            "13800000009",
            "demo1@example.test",
            "模拟路",
            "测试员A",
            "LSVAB",
            "mailto:",
        ):
            self.assertNotIn(text.encode("utf-8"), raw)
        book = load_workbook(io.BytesIO(data))
        self.assertEqual(book.active["A3"].value, "13900001111")
        self.assertEqual(book.active["C3"].value, "138****0001")
        self.assertEqual(book.active["D3"].value, "***@example.test")
        self.assertIsNone(book.active["C3"].comment)
        self.assertIsNone(book.active["D3"].hyperlink)
        self.assertEqual(book.worksheets[1].sheet_state, "hidden")
        self.assertEqual(book.worksheets[1]["B2"].value, "138****0009")
        self.assertEqual(book.active.freeze_panes, "B3")
        self.assertEqual(str(book.active.merged_cells), "A1:E1")
        link = "/api/jobs/" + jid
        layout = self.client.get(link + "/preview?layout=true&sheet=2").json()
        self.assertTrue(layout["sheets"][1]["hidden"])
        self.assertEqual(layout["rows"][1]["values"]["C"], "***")
        self.assertEqual(self.client.get(link + "/preview?layout=true&sheet=3").status_code, 422)
        self.assertNotIn(
            "13800000001", self.client.get(link + "/download").headers["content-disposition"]
        )

    def test_docx_reopens_across_runs_headers_tables_and_embedded_png(self):
        jid = self.upload((FIX / "service-record.docx").read_bytes())
        job, data = self.run_job(jid)
        self.assertEqual(job["ext"], "docx")
        self.assertEqual(job["report"]["embedded_images"], 1)
        self.assertGreaterEqual(job["report"]["image_hits"]["敏感文字"], 1)
        raw = all_parts(data)
        for text in (
            "13800000001",
            "test@example.test",
            "desk@example.test",
            "55550000",
            "测试员甲",
            "沪A12345",
            "合成测试批注",
        ):
            self.assertNotIn(text.encode(), raw)
        doc = Document(io.BytesIO(data))
        self.assertIn("138****0001", "\n".join(p.text for p in doc.paragraphs))
        self.assertEqual(doc.tables[0].cell(1, 0).text, "***")
        self.assertIn("***@example.test", doc.sections[0].header.paragraphs[0].text)
        self.assertIn("***", doc.sections[0].footer.paragraphs[0].text)
        self.assertEqual(len(doc.inline_shapes), 1)
        img = self.client.get(f"/api/jobs/{jid}/preview?picture=1")
        self.assertEqual(img.headers["content-type"], "image/png")
        self.assertNotEqual(img.content, (FIX / "contact-card.png").read_bytes())
        pixels = np.asarray(Image.open(io.BytesIO(img.content)))
        self.assertEqual(pixels[174:185, 85:285].max(), 0)

    def test_docx_multiple_sections_merge_and_clear_hidden_content(self):
        doc = Document()
        doc.sections[0].header.paragraphs[0].text = "姓名：合成人"
        doc.add_paragraph("工单号：WO-1001")
        doc.add_paragraph().add_run("内部隐藏内容").font.hidden = True
        second = doc.add_section(WD_SECTION.NEW_PAGE)
        second.header.is_linked_to_previous = False
        second.header.paragraphs[0].text = "电话：13800000001"
        table = doc.add_table(rows=3, cols=2)
        table.cell(0, 0).merge(table.cell(0, 1)).text = "测试表"
        table.cell(1, 0).text = "联系人"
        table.cell(1, 1).text = "合成人"
        table.cell(2, 0).text = "邮箱"
        table.cell(2, 1).text = "service@example.test"
        _, out = self.run_job(self.upload(as_bytes(doc)))
        result = Document(io.BytesIO(out))
        self.assertEqual(len(result.sections), 2)
        self.assertEqual(result.sections[0].header.paragraphs[0].text, "姓名：***")
        self.assertEqual(result.sections[1].header.paragraphs[0].text, "电话：138****0001")
        self.assertEqual(result.tables[0].cell(1, 1).text, "***")
        self.assertEqual(result.tables[0].cell(2, 1).text, "***@example.test")
        self.assertNotIn("内部隐藏内容".encode(), all_parts(out))

    def test_embedded_image_only_workbook_is_processed(self):
        book = Workbook()
        book.active.add_image(ExcelImage(str(FIX / "contact-card.png")), "B2")
        job, data = self.run_job(self.upload(as_bytes(book)))
        self.assertGreaterEqual(job["report"]["image_hits"]["敏感文字"], 1)
        self.assertEqual(len(load_workbook(io.BytesIO(data)).active._images), 1)

    def test_formula_without_cached_value_and_invalid_packages_never_become_ready(self):
        book = Workbook()
        book.active["A1"] = "=1+1"
        for name, data in (
            ("notes.xlsx", as_bytes(book)),
            ("report.pdf", b"%PDF-1.7\n" + b"0" * 100),
            ("bad.docx", b"PK\x03\x04" + b"x" * 32),
        ):
            response = self.client.post("/api/jobs", files={"file": (name, data)})
            self.assertEqual(response.status_code, 422, response.text[:200])
        self.assertEqual(self.store.list_jobs(), [])

    def test_unknown_column_prompts_and_preserves_spreadsheet_text(self):
        book = Workbook()
        book.active.append(["电话", "部门"])
        book.active.append(["13800000001", "=合成文本"])
        book.active["B2"].data_type = "s"
        jid = self.upload(as_bytes(book))
        claim(self.store, jid, "外发", "local", {})
        execute(self.store, jid, "外发", "local")
        self.assertEqual(self.store.get(jid)["report"]["missing"], ["部门"])
        self.assertEqual(self.client.get(f"/api/jobs/{jid}/download").status_code, 409)
        _, out = self.run_job(jid, choices={"部门": "keep"})
        cell = load_workbook(io.BytesIO(out)).active["B2"]
        self.assertEqual((cell.value, cell.data_type), ("=合成文本", "s"))

    def test_sparse_lists_and_horizontal_forms_in_downloaded_workbook(self):
        book = Workbook()
        sheet = book.active
        for row in (("name", "team"), (None, "Alpha"), (None, "Beta"), ("Sample Person", "Gamma")):
            sheet.append(row)
        wider = book.create_sheet("List")
        wider.append(("name", "team", "email", "section"))
        wider.append((None, "Alpha", None, "West"))
        wider.append(("Sample Contact", "Beta", "sample@example.test", "East"))
        form = book.create_sheet("Form")
        form.append(("name", "Sample One"))
        form.append(("email", "one@example.test"))
        form.append(("name", "Sample Two", "email", "two@example.test"))
        labelled = book.create_sheet("Labelled form")
        labelled.append(("name:", "Sample Three"))
        labelled.append(("team:", "Alpha"))

        jid = self.upload(as_bytes(book))
        claim(self.store, jid, "按规则处理", "local", {})
        execute(self.store, jid, "按规则处理", "local")
        self.assertEqual(set(self.store.get(jid)["report"]["missing"]), {"team", "section"})
        self.assertEqual(self.client.get(f"/api/jobs/{jid}/download").status_code, 409)
        _, data = self.run_job(jid, choices={"team": "keep", "section": "keep"})
        with closing(load_workbook(io.BytesIO(data))) as result:
            self.assertEqual(
                list(result.active.values),
                [("name", "team"), (None, "Alpha"), (None, "Beta"), ("***", "Gamma")],
            )
            self.assertEqual(
                list(result["List"].values),
                [
                    ("name", "team", "email", "section"),
                    (None, "Alpha", None, "West"),
                    ("***", "Beta", "***@example.test", "East"),
                ],
            )
            self.assertEqual(
                list(result["Form"].values),
                [
                    ("name", "***", None, None),
                    ("email", "***@example.test", None, None),
                    ("name", "***", "email", "***@example.test"),
                ],
            )
            self.assertEqual(
                list(result["Labelled form"].values), [("name:", "***"), ("team:", "Alpha")]
            )

    def test_conflicting_column_and_inline_form_layout_needs_clarification(self):
        for first, second in (
            (("name:", "Sample Person"), ("team", "Alpha")),
            (("name", "team"), (None, "Alpha")),
            (("name", "Sample Person"), (None, "Sample Two")),
        ):
            with self.subTest(first=first, second=second):
                book = Workbook()
                book.active.append(first)
                book.active.append(second)
                response = self.client.post(
                    "/api/jobs", files={"file": ("list.xlsx", as_bytes(book))}
                )
                self.assertEqual(response.status_code, 422)
                self.assertIn("字段和值排列不明确", response.text)
        self.assertEqual(self.store.list_jobs(), [])

    def test_pdf_keeps_paper_size_hides_native_text_and_scans_page_two(self):
        data = (FIX / "service-record.pdf").read_bytes()
        jid = self.upload(data, "notes.docx")
        job, out = self.run_job(jid)
        self.assertEqual(job["ext"], "pdf")
        self.assertEqual(job["report"]["verified_pages"], 2)
        self.assertGreaterEqual(job["report"]["image_hits"]["敏感文字"], 1)
        self.assertTrue(job["report"]["flattened"])
        self.assertNotIn(b"13800000001", out)
        with pdf.PdfDocument(out) as copy, pdf.PdfDocument(data) as origin:
            self.assertEqual(len(copy), 2)
            self.assertFalse(copy.count_attachments())
            for i in range(2):
                self.assertEqual(origin.get_page_size(i), copy.get_page_size(i))
                with closing(copy[i]) as page, closing(page.get_textpage()) as text:
                    self.assertEqual(text.count_chars(), 0)
        link = f"/api/jobs/{jid}/preview"
        self.assertEqual(self.client.get(link + "?layout=true").json()["total"], 2)
        self.assertEqual(self.client.get(link + "?page=3").status_code, 422)
        response = self.client.get(link + "?page=2")
        self.assertEqual(response.headers["content-type"], "image/png")
        pixels = np.asarray(Image.open(io.BytesIO(response.content)))
        self.assertLessEqual(pixels[268:276, 140:393].max(), 2)
        work = Work(self.store, job)
        report = work.doc.scan(2)
        self.assertEqual(report["visual_hits"]["手机号"], 1)
        self.assertNotIn("1380000", json.dumps(report))

    def test_verifier_rejects_replacement_data_and_preview_uses_the_release_decision(self):
        source = (FIX / "service-contacts.xlsx").read_bytes()
        doc = read_office(source, "xlsx").bind(DEFAULT)
        doc.make(DEFAULT, lambda _: None)
        self.assertFalse(doc.verify(source, DEFAULT)["passed"])
        mode = self.client.get("/api/reviews").json()["settings"]
        self.client.put("/api/reviews/settings", json=mode | {"enabled": True}).raise_for_status()
        jid = self.upload(source)
        claim(self.store, jid, "生成", "local", {})
        execute(self.store, jid, "生成", "local")
        item = self.client.get("/api/reviews").json()["items"][0]
        self.assertEqual(self.client.get(f"/api/jobs/{jid}/preview?layout=true").status_code, 409)
        layout = self.client.get(item["preview_url"] + "?layout=true").json()
        self.assertEqual(layout["rows"][2]["values"]["C"], "138****0001")
        self.assertNotIn("13800000001", json.dumps(layout))
