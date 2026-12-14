"""Conditional file delivery compares actually measured values in a well-defined unit."""

import io
import json
import tempfile
import unittest
import uuid

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from backend.rules import count_rules as counts
from backend.agent.orchestrator import import_source
from backend.documents.field_rules import InputError
from backend.workspace.file_library import WorkspaceIndex
from backend.inspection.file_screening import (
    Selection,
    conditional,
    normalize,
    note,
    requested_categories,
)
from backend.gateway.http_server import make_app


def parse(text):
    return counts.parse(text, requested_categories)


class Rules(unittest.TestCase):
    def test_ordered_predicates_include_boundaries(self):
        for phrase, values in (
            ("只给含至少两个手机号的文件生成版本。", [2, 3, 4]),
            ("只处理手机号出现次数大于等于2次的资料。", [2, 3, 4]),
            ("筛选手机号命中 2 次以上的附件。", [2, 3, 4]),
            ("筛选入选资料，手机号不少于2次。", [2, 3, 4]),
            ("只给出现过手机号 ２ 至 ３ 次的文件处理。", [2, 3]),
            ("仅对正文命中手机号为二到三项的生成。", [2, 3]),
            ("只给手机号刚好 2 个的文件生成外发版。", [2]),
            ("只给含有恰好一个手机号的文件生成副本。", [1]),
            ("只处理手机号少于2项的文件。", [0, 1]),
            ("只处理手机号<=2个的文件。", [0, 1, 2]),
            ("只处理手机号不大于2次的文件。", [0, 1, 2]),
            ("只处理手机号不小于两次的文件。", [2, 3, 4]),
            ("只处理手机号不等于2次的文件。", [0, 1, 3, 4]),
            ("只处理手机号≠2次的文件。", [0, 1, 3, 4]),
            ("只处理手机号!=2次的文件。", [0, 1, 3, 4]),
            ("只要手机号不超过 2 条才处理。", [0, 1, 2]),
            ("只对有3个以下手机号的表格。", [0, 1, 2, 3]),
            ("只处理手机号超过 2 次的附件。", [3, 4]),
            ("只处理手机号≥０次的文件。", [0, 1, 2, 3, 4]),
        ):
            with self.subTest(phrase=phrase):
                self.assertTrue(conditional(phrase))
                rule = parse(phrase)
                self.assertEqual(rule.label, "手机号")
                self.assertEqual([v for v in range(5) if rule.check(v)], values)
        self.assertEqual(counts.number("三百二十五"), 325)
        self.assertEqual(counts.number("一千零五"), 1005)

    def test_count_and_masking_instructions_are_different(self):
        for message in (
            "只处理这3个附件，手机号全部遮挡。",
            "只有同时含有手机号和邮箱的才生成，手机号保留前三位后四位。",
            "请只对有手机号的资料生成，使用后四位规则。",
            "只检查第三页手机号，别生成。",
            "请在前 2 秒识别车牌。",
            "筛选至少 2 份文件，每份统计姓名字段。",
        ):
            with self.subTest(message=message):
                self.assertIsNone(parse(message))
        task = "只给至少含有2个手机号的文件生成。邮箱继续遮挡。"
        self.assertEqual(normalize(["phone"], "any", task), ["手机号"])
        with self.assertRaises(InputError):
            normalize(["email"], "any", task)

    def test_fail_closed_on_ambiguous_conditions_and_unique_people(self):
        messages = [
            "只处理至少有2个不同的人脸的文件。",
            "只处理有手机号去重后人数达到2个的文件。",
            "只处理有大约两个手机号的清单。",
            "只处理含2个手机号的文件。",
            "只处理至少两个手机号，而且包含邮箱的文件。",
            "只处理手机号3到1次的材料。",
            "只对手机号至少两次且最多5次的处理。",
            "只处理手机号至少两个，最多五个的文档。",
            "只处理人脸连续出现超过二十帧的视频。",
            "只处理手机号超过2.5次的文件。",
            "只处理手机号超过3万项的文件。",
            "只处理手机号不是不大于2次的文件。",
            "只处理手机号不至少2次的文件。",
            "只处理手机号未达到2次的文件。",
        ]
        for phrase in messages:
            with self.subTest(phrase=phrase), self.assertRaises(InputError):
                parse(phrase)
        with self.assertRaises(InputError):
            counts.number("一千二")

    def test_document_image_and_video_have_separate_units(self):
        measured = {
            "kind": "document",
            "field_counts": {"phone": 2},
            "visual_hits": {"手机号": 1},
            "visual_units_checked": 1,
        }
        phrase = "只为至少含两个手机号的文档生成外发版本。"
        with self.assertRaises(InputError):
            parse(phrase).measure(measured)
        predicate = parse("只给正文有至少两个手机号的文件生成。")
        self.assertTrue(predicate.measure(measured)["matched"])
        self.assertEqual(predicate.measure(measured)["measurement"]["unit"], "项")
        self.assertFalse(
            parse("只为内嵌图片中至少出现两次手机号的文件生成").measure(measured)["matched"]
        )
        image = {"kind": "image", "visual": {"categories": {"人脸": 2, "车牌": 1, "车牌号": 1}}}
        self.assertEqual(
            parse("只处理含至少2张人脸的图片").measure(image)["measurement"]["value"], 2
        )
        self.assertFalse(parse("只处理含至少2个车牌的图片").measure(image)["matched"])
        movie = {"kind": "video", "timeline": {"frames_by_target": {"车牌": 13, "车牌号": 14}}}
        self.assertEqual(parse("只选车牌超过10帧的视频").measure(movie)["measurement"]["value"], 13)
        with self.assertRaises(InputError):
            parse("只处理至少出现一张人脸的文件").measure(movie)
        with self.assertRaises(InputError):
            parse("只选车牌超过10帧的视频").measure(image)


class CountScreening(unittest.TestCase):
    def test_inspect_two_files_held_choice_and_real_report_are_consistent(self):
        app = make_app(self.enterContext(tempfile.TemporaryDirectory()))
        client = self.enterContext(TestClient(app))
        chats, store = app.state.chats, app.state.store
        cid = uuid.uuid4().hex
        text = "只给命中至少 2 个手机号的附件生成外发版，未达到的仅报告。"
        tid, _ = chats.reserve(cid, uuid.uuid4().hex, text, "sdk")
        sources = {
            "F1": import_source(
                chats,
                cid,
                tid,
                "1.csv",
                io.BytesIO("电话,工单号\n13800000001,WO-01\n13800000001,WO-02\n".encode()),
            ),
            "F2": import_source(chats, cid, tid, "2.json", io.BytesIO(b'{"phone":13800000001}')),
        }
        check = Selection(
            store,
            cid,
            tid,
            sources,
            WorkspaceIndex(store),
            set(sources),
            list(sources.values()),
            text,
            lambda *args: None,
        )
        self.assertIsNotNone(check.guard_plan("process", ["F1"]))
        self.assertIsNotNone(check.guard_plan("resume", ["F1"]))
        result = check.measure(list(sources), ["phone"], "any", [])
        self.assertEqual(result["eligible"], ["F1"])
        self.assertEqual(check.measure(list(sources), ["手机号"], "any", []), result)
        self.assertNotIn("13800000001", json.dumps(result))
        self.assertIsNotNone(check.guard_plan("process", ["F2"]))
        self.assertIsNone(check.guard_plan("process", ["F1"]))
        self.assertIn("命中 2 项", note(check.results["F1"]["findings"]))
        self.assertIn("不符合", note(check.results["F2"]["findings"]))
        chats.plan(
            tid,
            "inspect",
            [
                dict(job=item["job"], action="inspect", screening=item["findings"])
                for item in check.results.values()
            ],
        )
        for item in check.results.values():
            chats.inspection(tid, item["job"], item["observations"], item["locations"])
            chats.update_item(tid, item["job"], "answered", "读取完成")
            self.assertFalse(store.get(item["job"])["run"])
        chats.finish(cid, tid, "已检查", "answered")
        data = client.get(f"/api/chats/{cid}/turns/{tid}/inspection.xlsx")
        wb = load_workbook(io.BytesIO(data.content))
        self.assertIn("至少 2 项", wb["检查概览"]["G5"].value)
        self.assertIn("不符合", wb["检查概览"]["G6"].value)
        self.assertIn("命中 1 项", wb["检查概览"]["G6"].value)
        wb.close()
