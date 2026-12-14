"""Open the actual slide package again. Verify structure, metadata, text and original pixels."""

import io
import json
import tempfile
import unittest
import uuid
from zipfile import ZipFile

from fastapi.testclient import TestClient
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE
from pptx.util import Inches

from backend.documents.field_rules import DEFAULT, InputError
from backend.documents.office_documents import read_office
from backend.documents.text_detection import sniff
from backend.delivery.masking_service import claim, execute
from backend.rules.term_dictionary import Vocabulary
from backend.gateway.http_server import BASE, make_app


def fresh():
    presentation = Presentation()
    return presentation, presentation.slides.add_slide(presentation.slide_layouts[6])


def pack(presentation):
    stream = io.BytesIO()
    presentation.save(stream)
    return stream.getvalue()


def box(slide, text, x, y, w=1.2, h=0.65):
    shape = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
    shape.text = text
    return shape


def mask(presentation, terms=None):
    src = read_office(pack(presentation), "pptx").bind(DEFAULT, terms=terms or Vocabulary())
    candidate = src.make(DEFAULT, lambda _: None)
    report = src.verify(candidate, DEFAULT)
    assert report["passed"], report
    return src, Presentation(io.BytesIO(candidate)), report


class SlideTests(unittest.TestCase):
    def test_full_file_review_reopens_and_verifies_hidden_slides_notes_and_links(self):
        source = (BASE / "fixtures/service-brief.pptx").read_bytes()
        self.assertEqual(sniff(source, "data.docx"), "pptx")
        app = make_app(self.enterContext(tempfile.TemporaryDirectory()))
        c = self.enterContext(TestClient(app))
        jid = c.post("/api/jobs", files={"file": ("unknown.bin", source)}).json()["id"]
        claim(app.state.store, jid, "生成", "local", {})
        execute(app.state.store, jid, "生成", "local")
        path = f"/api/jobs/{jid}"
        record = c.get(path).json()
        self.assertEqual(record["state"], "verified", record["progress"])
        r = record["report"]
        self.assertEqual(r["changed"], 12)
        self.assertEqual(r["structure"]["slides"], 3)
        self.assertEqual(r["structure"]["hidden_slides"], 1)
        self.assertEqual(r["removed"]["演讲者备注"], 1)
        self.assertEqual(r["removed"]["超链接"], 1)
        self.assertTrue(r["image_hits"]["敏感文字"])
        output = c.get(path + "/download").content
        with ZipFile(io.BytesIO(output)) as z:
            self.assertIsNone(z.testzip())
            self.assertFalse(any("note" in n.lower() or "thumbnail" in n for n in z.namelist()))
            raw = b"".join(z.read(name) for name in z.namelist())
            for token in (
                b"13800000001",
                b"13700001234",
                b"mailto:",
                b"qa@example.test",
                "合成甲".encode(),
                "合成元数据作者".encode(),
                "合成图片原始替代文本".encode(),
            ):
                self.assertNotIn(token, raw)
        slides = Presentation(io.BytesIO(output))
        self.assertEqual(slides.slides[2]._element.get("show"), "0")
        self.assertEqual(slides.slides[1].shapes[-1].table.cell(1, 0).text, "13900001111")
        self.assertEqual(slides.slides[1].shapes[-1].table.cell(1, 2).text, "138****0001")
        preview = c.get(path + "/preview?layout=true&page=3").json()
        self.assertEqual(preview["type"], "pptx")
        self.assertTrue(preview["hidden"])
        self.assertEqual(preview["items"][-1]["picture"], 1)
        self.assertTrue(c.get(path + "/preview?picture=1").content.startswith(b"\x89PNG"))
        self.assertEqual(c.get(path + "/preview?layout=true&page=4").status_code, 422)

    def test_separate_text_runs_and_coincident_label_value_boxes_in_group(self):
        p, s = fresh()
        lhs = box(s, "姓名", 0.4, 0.6)
        rhs = box(s, "测试甲", 1.8, 0.6)
        group = s.shapes.add_group_shape([lhs, rhs])
        group.left = Inches(1)
        group.width = Inches(6)
        item = box(s, "请联系 ", 0.4, 3, 6)
        line = item.text_frame.paragraphs[0]
        for part in ("138", "0000", "0001"):
            run = line.add_run()
            run.text = part
            run.font.italic = True
        item.rotation = 8
        before, out, report = mask(p)
        texts = [sh.text for sh in out.slides[0].shapes]
        self.assertEqual(texts, ["姓名", "***", "请联系 138****0001"])
        self.assertEqual(before.scan(1)["text_hits"], {"name": 1, "phone": 1})
        self.assertEqual(out.slides[0].shapes[-1].rotation, 8)
        self.assertEqual(out.slides[0].shapes[0].left, Inches(1))
        self.assertEqual(report["preserved"], 1)

    def test_number_across_adjacent_boxes_and_split_proprietary_term(self):
        p, s = fresh()
        for i, text in enumerate(("138", "0000", "0001")):
            box(s, text, 0.5 + i * 1.22, 0.55)
        for i, text in enumerate(("合成星", "河研究所")):
            box(s, text, 0.5 + i * 1.22, 2)
        terms = Vocabulary(
            [
                {
                    "id": uuid.uuid4().hex,
                    "version": 1,
                    "token": "ALIAS",
                    "method": "redact",
                    "category": "company",
                    "forms": json.dumps(["合成星河研究所"]),
                }
            ]
        )
        doc, out, report = mask(p, terms)
        self.assertEqual(doc.fields(), {"手机号": 1})
        self.assertEqual(report["private_hits"], {"机构词": 1})
        self.assertEqual("".join(sh.text for sh in out.slides[0].shapes), "138****0001***")

    def test_merged_table_and_hidden_objects(self):
        p, s = fresh()
        tbl = s.shapes.add_table(3, 2, Inches(1), Inches(1), Inches(6), Inches(3)).table
        tbl.cell(0, 0).merge(tbl.cell(0, 1))
        tbl.cell(0, 0).text = "回访"
        tbl.cell(1, 0).text = "邮箱"
        tbl.cell(1, 1).text = "工单号"
        tbl.cell(2, 0).text = "test@example.test"
        tbl.cell(2, 1).text = "13900001111"
        hidden = box(s, "电话：13800000001", 0.4, 5, w=6)
        hidden._element.xpath("./*/p:cNvPr")[0].set("hidden", "1")
        _, out, report = mask(p)
        self.assertTrue(out.slides[0].shapes[0].table.cell(0, 0).is_merge_origin)
        self.assertEqual(out.slides[0].shapes[0].table.cell(2, 0).text, "***@example.test")
        self.assertEqual(out.slides[0].shapes[0].table.cell(2, 1).text, "13900001111")
        self.assertEqual(out.slides[0].shapes[-1].text, "电话：138****0001")
        self.assertEqual(report["structure"]["hidden_shapes"], 1)

    def test_reject_charts_rather_than_lose_their_data(self):
        p, s = fresh()
        series = CategoryChartData()
        series.categories = ["A", "B"]
        series.add_series("电话", (123, 456))
        s.shapes.add_chart(
            XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(1), Inches(1), Inches(6), Inches(3), series
        )
        with self.assertRaisesRegex(InputError, "PDF"):
            read_office(pack(p), "pptx")
