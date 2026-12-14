"""Known-answer checks for labeled name lists and independent output measurements."""

import csv
import io
import json
import re
import tempfile
import unittest
from unittest.mock import patch

from docx import Document
from openpyxl import Workbook, load_workbook
from pptx import Presentation
from pptx.util import Inches

from backend.inspection import hit_locations as findings
from backend.quality import quality_checks as quality_suite
from backend.agent.intent_parser import disclosure_safe
from backend.documents.field_rules import DEFAULT, kind_of
from backend.documents.office_documents import read_office
from backend.documents.text_detection import RecognizedDocument, TextDetector, residual_name_list
from backend.delivery.masking_service import Work, claim, create_job, execute
from backend.workspace.job_store import Store
from scripts.evaluate_masking import analyze_text, score_text, text_cases

SOURCE = "客户回访记录。联系人：测试甲、测试乙；手机：13800000001。工单号：13900001111。"
COPY = "客户回访记录。联系人：***、***；手机：138****0001。工单号：13900001111。"


def fixture(ext):
    if ext == "txt":
        return SOURCE.encode()
    if ext == "csv":
        return ("内容\r\n" + SOURCE + "\r\n").encode()
    if ext == "json":
        return json.dumps({"内容": SOURCE}, ensure_ascii=False).encode()
    if ext == "xlsx":
        file = Workbook()
        file.active["A1"] = SOURCE
    elif ext == "docx":
        file = Document()
        file.add_paragraph(SOURCE)
    else:
        file = Presentation()
        slide = file.slides.add_slide(file.slide_layouts[6])
        slide.shapes.add_textbox(0, 0, Inches(8), Inches(2)).text = SOURCE
    buffer = io.BytesIO()
    file.save(buffer)
    return buffer.getvalue()


def read_output(path):
    if path.suffix == ".txt":
        return path.read_text(encoding="utf-8")
    if path.suffix == ".csv":
        return list(csv.DictReader(io.StringIO(path.read_text(encoding="utf-8"))))[0]["内容"]
    if path.suffix == ".json":
        return json.loads(path.read_bytes())["内容"]
    if path.suffix == ".xlsx":
        book = load_workbook(path)
        try:
            return book.active["A1"].value
        finally:
            book.close()
    if path.suffix == ".docx":
        return Document(path).paragraphs[0].text
    return Presentation(path).slides[0].shapes[0].text


class NameListTests(unittest.TestCase):
    def test_verified_repair_starts_from_original_and_respects_budget(self):
        from unittest.mock import patch
        from backend.agent import execution_budget

        store = Store(self.enterContext(tempfile.TemporaryDirectory()))
        for budget in (0, 2):
            jid = create_job(store, "names.txt", io.BytesIO(fixture("txt")), "standard")
            claim(store, jid, "按规则处理", "local", {})
            with (
                patch("backend.documents.text_detection._other_names", return_value=()),
                execution_budget.turn(execution_budget.Limits(correction_rounds=budget)),
            ):
                execute(store, jid, "按规则处理", "local")
            job = store.get(jid)
            if budget:
                self.assertEqual(job["state"], "verified", job["progress"])
                self.assertEqual(len(job["report"]["corrections"]), 1)
                self.assertEqual(
                    (store.directory(jid) / job["output"]).read_text(encoding="utf-8"), COPY
                )
            else:
                self.assertEqual(job["state"], "needs_input")
                self.assertFalse(job["output"])

    def test_measured_hits_match_the_six_reopened_deliveries(self):
        store = Store(self.enterContext(tempfile.TemporaryDirectory()))
        for ext in ("txt", "csv", "json", "xlsx", "docx", "pptx"):
            with self.subTest(ext=ext):
                jid = create_job(store, "names." + ext, io.BytesIO(fixture(ext)), "standard")
                work = Work(store, store.get(jid))
                names = [
                    value[p.start : p.end]
                    for _, p, value in findings.located_spans(work)
                    if kind_of(p.field) == "name"
                ]
                self.assertEqual(names, ["测试甲", "测试乙"])
                version = claim(store, jid, "生成外发版", "local", {})
                execute(store, jid, "生成外发版", "local", expected_run=version)
                result = store.get(jid)
                self.assertEqual(result["state"], "verified", result["report"])
                self.assertEqual(read_output(store.directory(jid) / result["output"]), COPY)

    def test_independent_check_rejects_a_missed_name_without_echoing_it(self):
        with patch("backend.documents.text_detection._other_names", return_value=()):
            text = RecognizedDocument(fixture("txt"), "txt", DEFAULT)
            office = read_office(fixture("docx"), "docx").bind(DEFAULT)
            for doc, data in (
                (text, text.make(DEFAULT)),
                (office, office.make(DEFAULT, lambda _: None)),
            ):
                report = doc.verify(data, DEFAULT)
                self.assertFalse(report["passed"])
                self.assertTrue(report["residual_names"])
                self.assertNotIn("测试乙", str(report))
        self.assertTrue(residual_name_list("经办人：***、***，测试乙。"))
        self.assertTrue(residual_name_list("***、测试乙", "姓名"))
        self.assertTrue(residual_name_list("联系人 〔姓名·ABCD〕、合成乙"))
        self.assertFalse(residual_name_list("姓名：***、***，前台 ***。"))

    def test_punctuation_columns_and_ordinary_prose(self):
        source = "回访记录：联系人 测试甲、测试乙，前台 021-55550000。"
        text = RecognizedDocument(source.encode(), "txt", DEFAULT)
        self.assertEqual(text.make(DEFAULT).decode(), "回访记录：联系人 ***、***，前台 ***。")
        for sentence in (
            "联系人：测试甲、测试乙，测试丙, 测试丁。",
            "联系人 测试甲、测试乙，测试丙, 测试丁。",
        ):
            self.assertEqual(disclosure_safe(sentence).count("〈姓名〉"), 4)
        document = RecognizedDocument("姓名,工单号\r\n测试甲、测试乙,WO123\r\n".encode(), "csv")
        self.assertEqual(document.make(DEFAULT).decode(), "姓名,工单号\r\n***,WO123\r\n")
        for line in ("姓名、邮箱、手机", "联系人字段，全部遮挡。", "姓名还是按知识库。"):
            self.assertFalse(TextDetector().prose(line))
            self.assertFalse(residual_name_list(line))


class QualityMeasurements(unittest.TestCase):
    def test_every_annotated_target_and_control_is_independently_scorable(self):
        for case in text_cases():
            with self.subTest(case=case.name):
                self.assertEqual(len(case.targets), len(re.findall(r"\*+", case.expected)))
                self.assertEqual(score_text(case, case.source)["missed"], len(case.targets))
                correct = score_text(case, case.expected)
                self.assertEqual((correct["missed"], correct["altered"]), (0, 0))
        rows = [dict(group="text", **row) for row in analyze_text()]
        self.assertEqual([row["name"] for row in rows if not row["passed"]], [])
        scores = quality_suite.metrics(rows)
        self.assertEqual(scores["text_recall"]["value"], 1)
        self.assertEqual(scores["text_preservation"]["value"], 1)
        self.assertIsNone(scores["video_frame_leak_rate"]["value"])

    def test_unmeasured_is_not_zero_and_counts_are_pooled(self):
        case = next(c for c in text_cases() if c.name == "names-phone-ticket")
        damaged = COPY.replace("***、***", "***、测试乙").replace("13900001111", "***")
        rows = [
            dict(group="text", measurements=score_text(case, damaged)),
            dict(group="text", measurements=score_text(case, COPY)),
            dict(group="video", measurements={"target_frames": 24, "missed_frames": 1}),
        ]
        scores = quality_suite.metrics(rows)
        self.assertEqual(scores["text_leak_rate"]["value"], 1 / 6)
        self.assertEqual(scores["text_recall"]["value"], 5 / 6)
        self.assertEqual(scores["text_overmask_rate"]["value"], 1 / 4)
        self.assertEqual(scores["text_preservation"]["value"], 3 / 4)
        self.assertEqual(scores["video_frame_leak_rate"]["value"], 1 / 24)
        rows.append(dict(group="text", measurements=None))
        self.assertIsNone(quality_suite.metrics(rows)["text_recall"]["value"])
