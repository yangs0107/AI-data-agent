"""Read-only reports must reflect measured work and contain no original file data."""

import asyncio
import io
import json
import tempfile
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from fastapi.testclient import TestClient
from agents.tool_context import ToolContext
from openpyxl import load_workbook

from backend.agent.orchestrator import import_source, process_turn
from backend.agent.task_router import Decision
from backend.gateway.model_gateway import configured
from backend.inspection.content_inspection import inspect_content
from backend.inspection.inspection_report import _rows
from backend.inspection.inspection_report import inspection_summary, inspection_reply
from backend.documents.field_rules import InputError
from backend.delivery.masking_service import Work
from backend.media import media_redaction as media
from backend.gateway.http_server import BASE, make_app


class InspectionReportTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        app = make_app(folder)
        self.client = self.enterContext(TestClient(app))
        self.chats = app.state.chats
        self.cid = uuid.uuid4().hex
        self.tid, _ = self.chats.reserve(
            self.cid, uuid.uuid4().hex, "用户私有描述", "sdk", inspect_only=True
        )
        self.url = f"/api/chats/{self.cid}/turns/{self.tid}/inspection.xlsx"

    def inspect(self, sources):
        jobs = [
            import_source(self.chats, self.cid, self.tid, "私有名" + name, io.BytesIO(payload))
            for name, payload in sources
        ]
        steps = [{"action": "inspect", "job": jid} for jid in jobs]
        self.chats.plan(self.tid, "inspect", steps)
        measured = []
        for jid in jobs:
            original = self.chats.store.get(jid)
            work = Work(self.chats.store, original)
            work.read_only = True
            work.observer = lambda *a: None
            result, _ = inspect_content(work)
            observed = list(work.readings)
            self.assertEqual(inspect_content(work)[0], result)
            self.assertEqual(observed, work.readings)
            self.assertFalse(work.target.exists())
            self.assertEqual(self.chats.store.get(jid), original)
            self.chats.inspection(self.tid, jid, observed)
            self.chats.update_item(self.tid, jid, "answered", "模型私有回答")
            measured.append(result)
        self.chats.finish(self.cid, self.tid, "已测", "answered")
        return measured

    def test_report_matches_document_counts_does_not_include_raw_headers_or_data(self):
        self.assertEqual(self.client.get(self.url).status_code, 409)
        content = "私有业务列,手机号,工单号\n私有一号,13800000001,13900001111\n".encode()
        results = self.inspect(
            [("数据.csv", content), ("数据.txt", "邮箱=qa@example.test".encode())]
        )
        self.assertEqual(results[0]["field_counts"], {"unknown": 1, "phone": 1, "reference": 1})
        self.assertEqual(results[0]["missing_types"], ["unknown"])
        self.assertTrue("私有" not in json.dumps(results, ensure_ascii=False))
        reply = self.client.get(self.url)
        self.assertEqual(reply.status_code, 200)
        with ZipFile(io.BytesIO(reply.content)) as archive:
            blob = b"".join(archive.read(n) for n in archive.namelist())
            self.assertNotIn(b"13800000001", blob)
            self.assertNotIn(b"13900001111", blob)
            self.assertNotIn(b"example.test", blob)
        book = load_workbook(io.BytesIO(reply.content))
        self.assertEqual(book.sheetnames, ["检查概览", "识别明细", "位置记录"])
        self.assertIn("待确认", book["检查概览"]["G5"].value)
        self.assertEqual(book["检查概览"]["A6"].value, "F2")
        for ws in book:
            for line in ws:
                for cell in line:
                    self.assertNotIn("私有", str(cell.value))
                    self.assertNotEqual(cell.data_type, "f")
        book.close()
        self.assertEqual(
            self.client.get(self.url.replace(self.cid, uuid.uuid4().hex)).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(self.url.replace(self.tid, uuid.uuid4().hex)).status_code,
            404,
        )

    def test_no_report_without_measurements(self):
        self.chats.finish(self.cid, self.tid, "用户私有回答", "answered")
        self.assertEqual(self.client.get(self.url).status_code, 422)

    def test_previous_measurements_are_bound_to_the_same_conversation(self):
        self.inspect([("号码.txt", "手机=13800000001".encode())])
        snapshot = inspection_summary(self.chats.store, self.cid, self.tid)
        self.assertEqual(snapshot["items"][0]["results"][0]["count"], 1)
        serialized = json.dumps(snapshot, ensure_ascii=False)
        for excluded in ("私有", "13800000001", "号码.txt"):
            self.assertNotIn(excluded, serialized)
        follow, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, "再给我检查报告", "sdk")
        self.chats.link_reports(self.cid, follow, [self.tid, self.tid])
        self.chats.finish(self.cid, follow, "已取回", "answered")
        linked = self.chats.get(self.cid)["turns"][-1]
        self.assertEqual([r["turn"] for r in linked["reports"]], [self.tid])
        self.assertFalse(linked["artifacts"])
        other = uuid.uuid4().hex
        foreign, _ = self.chats.reserve(other, uuid.uuid4().hex, "查看", "sdk")
        from backend.documents.field_rules import InputError

        with self.assertRaises(InputError):
            self.chats.link_reports(other, foreign, [self.tid])

    def test_pdf_and_word_check_embedded_images_independently_from_text(self):
        entries = [("service-record." + ext) for ext in ("pdf", "docx")]
        results = self.inspect(
            [(name, (BASE / "fixtures" / name).read_bytes()) for name in entries]
        )
        for result in results:
            self.assertGreater(result["visual_units_checked"], 0)
            self.assertGreater(result["visual_hits"].get("手机号", 0), 0)
            self.assertTrue(result["field_counts"])
        report = self.client.get(self.url)
        self.assertEqual(report.status_code, 200)
        workbook = load_workbook(io.BytesIO(report.content))
        layers = {r[1].value for r in list(workbook["位置记录"].rows)[4:]}
        self.assertEqual(layers, {"PDF 图像页", "内嵌图片"})
        workbook.close()

    def scripted_pdf(self, question, *rounds):
        payload = (BASE / "fixtures/service-record.pdf").read_bytes()
        return self.scripted_file("mixed.pdf", payload, question, *rounds)

    def scripted_file(self, name, payload, question, *rounds):
        jid = import_source(self.chats, self.cid, self.tid, name, io.BytesIO(payload))
        actions = iter(rounds)

        def run(profile, agent, prompt, **kwargs):
            name, args = next(actions)
            tool = next(t for t in agent.tools if t.name == name)
            arguments = json.dumps(args)
            ctx = ToolContext(
                context=None,
                tool_name=name,
                tool_call_id="check",
                tool_arguments=arguments,
            )
            result = asyncio.run(tool.on_invoke_tool(ctx, arguments))
            self.assertIsInstance(result, dict)
            return SimpleNamespace(
                final_output="模型声称整份检查完成，共 77 个手机号。",
                context_wrapper=SimpleNamespace(usage=SimpleNamespace(requests=1, total_tokens=5)),
                to_input_list=lambda: [],
            )

        plan = Decision(
            action="inspect",
            task=question,
            targets=["F1"],
            reply="",
            sample="none",
            policy_id=None,
        )
        with (
            patch("backend.agent.orchestrator.decide", return_value=(plan, {"F1": jid})),
            patch("backend.agent.file_agent.run_agent", side_effect=run) as model,
        ):
            process_turn(
                self.chats,
                self.cid,
                self.tid,
                question,
                configured(self.chats.store),
                [jid],
            )
        turn = self.chats.get(self.cid)["turns"][0]
        self.assertEqual(model.call_count, len(rounds), turn["answer"])
        self.assertFalse(turn["artifacts"])
        self.assertEqual(self.client.get(self.url).status_code, 200, turn["answer"])
        return turn, inspection_summary(self.chats.store, self.cid, self.tid)["items"][0]

    def test_whole_pdf_policy_alone_cannot_finish(self):
        call = ("lookup_policy", {})
        turn, summary = self.scripted_pdf("全面检查这份文档", call, call)
        self.assertEqual(turn["state"], "needs_input")
        for note in (turn["answer"], summary["note"]):
            self.assertIn("待查：文档正文、扫描页 1 个", note)
        self.assertNotIn("模型声称", turn["answer"])

    def test_whole_pdf_text_alone_cannot_finish(self):
        call = ("inspect_asset", {})
        turn, summary = self.scripted_pdf("检查这里有哪些敏感信息", call, call)
        self.assertEqual(turn["state"], "needs_input")
        self.assertIn("已查：整份正文", turn["answer"])
        self.assertIn("待查：扫描页 1 个", summary["note"])

    def test_whole_pdf_completes_after_correction(self):
        turn, summary = self.scripted_pdf(
            "全面检查这份 PDF", ("inspect_asset", {}), ("inspect_sensitive_content", {})
        )
        self.assertEqual(turn["state"], "answered", turn["answer"])
        self.assertIn("扫描页 1/1", turn["answer"])
        self.assertIn("待查：无", summary["note"])
        self.assertIn("PDF 图像页", summary["measured"])
        self.assertIn("文档文本 · 手机号 1 项", turn["answer"])
        self.assertIn("PDF 图像页 · 手机号", turn["answer"])
        self.assertNotIn("模型声称", turn["answer"])
        step = turn["plan"]["steps"][0]
        self.assertEqual(step["action"], "inspect")
        self.assertEqual(step["corrections"], ["检查范围不足，补充实际测量"])
        self.assertEqual(turn["plan"]["completed"], 1)

    def test_complete_text_and_export_use_measured_labels_instead_of_model_numbers(self):
        turn, summary = self.scripted_file(
            "phone.txt",
            b"phone=13800000001",
            "只检查手机号和邮箱数量",
            ("inspect_sensitive_content", {}),
        )
        self.assertEqual(turn["state"], "answered")
        self.assertIn("手机号 1 项", turn["answer"])
        self.assertIn("正文未检出：邮箱", turn["answer"])
        self.assertNotIn("77", turn["answer"])
        self.assertNotIn("13800000001", turn["answer"])
        self.assertEqual(summary["results"][0]["category"], "手机号")
        self.assertEqual(summary["results"][0]["count"], 1)

    def test_no_claim_without_a_measurement(self):
        with self.assertRaisesRegex(InputError, "尚未取得实际检查结果"):
            inspection_reply(SimpleNamespace(readings=[]))

    def test_policy_answer_names_current_methods_but_does_not_claim_a_count(self):
        turn, summary = self.scripted_file(
            "phone.txt", b"phone=13800000001", "只检查规则", ("lookup_policy", {})
        )
        self.assertEqual(turn["state"], "answered")
        self.assertIn("当前规则 · 手机号 · 保留前三后四", turn["answer"])
        self.assertIn("无内容检测证据", turn["answer"])
        self.assertNotIn("77", turn["answer"])
        self.assertEqual(summary["results"], [])

    def test_screening_only_properties_cannot_answer_a_question_about_a_picture(self):
        call = ("inspect_asset", {})
        turn, summary = self.scripted_file(
            "photo.png", (BASE / "fixtures/contact-card.png").read_bytes(), "只检查图片", call, call
        )
        self.assertEqual(turn["state"], "needs_input")
        self.assertNotIn("77", turn["answer"])
        self.assertIn("无内容检测证据", summary["note"])
        self.assertFalse(turn["plan"]["completed"])

    def scripted_clip(self, text, *rounds):
        payload = (BASE / "fixtures/service-clip.mp4").read_bytes()
        with patch.object(media, "detect", return_value=[(2, 2, 60, 60, "敏感文字|手机号")]):
            return self.scripted_file("clip.mp4", payload, text, *rounds)

    @staticmethod
    def timeline(start=0, end=1):
        return (
            "inspect_video_timeline",
            dict(
                faces=False,
                license_plates=False,
                text_types=["手机号"],
                start_seconds=start,
                end_seconds=end,
            ),
        )

    def test_whole_clip_overrides_a_model_proposed_short_window(self):
        turn, summary = self.scripted_clip(
            "只检查视频整段，逐帧检查手机号，不生成。", self.timeline()
        )
        self.assertEqual(turn["state"], "answered", turn["answer"])
        self.assertIn("24 / 24 帧", turn["answer"])
        self.assertIn("手机号 24 帧", turn["answer"])
        self.assertNotIn("77", turn["answer"])
        self.assertIn("24 / 24 帧", summary["measured"])
        self.assertEqual(summary["results"][0]["count"], 24)

    def test_duration_question_only_requires_metadata(self):
        turn, summary = self.scripted_clip("只检查整段视频的时长和尺寸。", ("inspect_asset", {}))
        self.assertEqual(turn["state"], "answered", turn["answer"])
        self.assertIn("640 × 360", turn["answer"])
        self.assertIn("时长 3 秒", turn["answer"])
        self.assertIn("无内容检测证据", turn["answer"])
        self.assertEqual(summary["results"], [])
        self.assertNotIn("77", turn["answer"])

    def test_timeline_corrects_a_properties_only_attempt(self):
        turn, _ = self.scripted_clip("检查全片中的手机号。", ("inspect_asset", {}), self.timeline())
        self.assertEqual(turn["state"], "answered", turn["answer"])
        self.assertEqual(len(turn["plan"]["steps"][0]["corrections"]), 1)
        self.assertIn("24 / 24 帧", turn["answer"])
        self.assertEqual(turn["answer"].count("手机号 24 帧"), 1)

    def test_timeline_must_check_the_requested_detector(self):
        wrong = self.timeline()
        wrong[1].update(faces=True, text_types=[])
        turn, _ = self.scripted_clip("查整段视频，逐帧检查手机号。", wrong)
        data = turn["work_items"][0]["observations"][0]["data"]
        self.assertIn("手机号", data["targets"])
        self.assertEqual(data["checked_frames"], 24)

    def test_requested_interval_wins_over_model_and_reports_actual_timestamps(self):
        turn, summary = self.scripted_clip(
            "只检查视频第 1 到 2 秒的手机号，不生成。", self.timeline()
        )
        self.assertEqual(turn["state"], "answered", turn["answer"])
        self.assertIn("8 / 24 帧", turn["answer"])
        self.assertIn("1 至 2 秒 · 手机号 8 帧", turn["answer"])
        self.assertNotIn("77", turn["answer"])
        self.assertEqual(summary["positions"][0]["start_s"], 1)
        self.assertEqual(summary["positions"][0]["end_s"], 2)
        self.assertEqual(summary["status"], "局部检查")

    def test_disjoint_windows_do_not_scan_the_gap(self):
        turn, summary = self.scripted_clip(
            "检查第 0 到 1 秒和第 2 到 3 秒的手机号。", self.timeline()
        )
        self.assertEqual(turn["state"], "answered", turn["answer"])
        self.assertIn("16 / 24 帧", turn["answer"])
        self.assertIn("0 至 1 秒、2 至 3 秒", summary["measured"])
        self.assertEqual(
            [(s["start_s"], s["end_s"]) for s in summary["positions"]], [(0, 1), (2, 3)]
        )

    def test_single_frame_does_not_claim_whole_clip(self):
        args = dict(second=0, faces=False, sensitive_text=True, license_plates=False)
        turn, summary = self.scripted_clip(
            "只看第 2 秒的画面是否有手机号。", ("scan_visual_frame", args)
        )
        self.assertEqual(turn["state"], "answered", turn["answer"])
        self.assertIn("第 2.0 秒单帧", summary["measured"])
        self.assertIn("手机号 1 处", turn["answer"])
        self.assertNotIn("模型声称", turn["answer"])

    def test_partial_timeline_without_progress_needs_input(self):
        partial = dict(
            total_frames=24,
            checked_frames=8,
            window={"start": 0, "end": 1},
            targets=["手机号"],
            frames_by_target={"手机号": 8},
            segments=[],
            count=0,
        )
        with patch.object(Work, "scan_timeline", return_value=(partial, "已检查 8 帧")):
            turn, summary = self.scripted_clip(
                "逐帧检查整段视频的手机号。", self.timeline(), self.timeline()
            )
        self.assertEqual(turn["state"], "needs_input")
        self.assertIn("8 / 24 帧", turn["answer"])
        self.assertIn("8 / 24 帧", summary["measured"])
        self.assertEqual(turn["plan"]["completed"], 0)
        self.assertNotIn("模型声称", turn["answer"])

    def test_one_page_is_reported_without_demanding_a_whole_pdf_scan(self):
        turn, summary = self.scripted_pdf("只检查第1页", ("inspect_document_part", {"number": 1}))
        self.assertEqual(turn["state"], "answered", turn["answer"])
        self.assertEqual(summary["status"], "局部检查")
        self.assertEqual(turn["work_items"][0]["coverage"]["pending"], ["其余正文", "扫描页 1 个"])
        self.assertIn("第 1 页", turn["answer"])

    def test_only_body_is_a_valid_partial_inspection(self):
        turn, summary = self.scripted_pdf("仅检查正文，不查扫描页", ("inspect_asset", {}))
        self.assertEqual(turn["state"], "answered", turn["answer"])
        self.assertEqual(summary["status"], "局部检查")
        self.assertIn("待查：扫描页 1 个", turn["answer"])
        self.assertNotIn("模型声称", turn["answer"])

    def test_only_policy_is_a_valid_partial_inspection(self):
        turn, summary = self.scripted_pdf("只检查规则", ("lookup_policy", {}))
        self.assertEqual(turn["state"], "answered", turn["answer"])
        self.assertEqual(summary["status"], "局部检查")
        self.assertIn("无内容检测证据", summary["note"])

    def test_emphasizing_page_two_does_not_narrow_a_whole_document_request(self):
        call = ("inspect_document_part", {"number": 2})
        turn, summary = self.scripted_pdf("全面检查，特别是第2页", call, call)
        self.assertEqual(turn["state"], "needs_input", turn["answer"])
        self.assertIn("其余正文", summary["note"])

    def test_location_only_preserves_measured_page_and_needs_no_scan(self):
        turn, summary = self.scripted_pdf(
            "手机号在哪一页", ("locate_document_hits", {"category": "手机号", "offset": 0})
        )
        self.assertEqual(turn["state"], "answered", turn["answer"])
        self.assertIn("第 1 页 · 手机号", turn["answer"])
        self.assertIn("待查：扫描页 1 个", summary["note"])

    def test_video_and_incomplete_scans_are_separately_labeled(self):
        sample = {"ref": "F3", "format": "MP4", "state": "检查完成"}
        items = [{"tool": "inspect_asset", "data": {"kind": "video", "duration": 10}}]
        summary, details, _ = _rows(sample | {"items": items})
        self.assertIn("无内容检测证据", summary[-1])
        self.assertEqual(details, [])
        items.append(
            {
                "tool": "inspect_video_timeline",
                "data": {
                    "targets": ["车牌"],
                    "total_frames": 240,
                    "checked_frames": 48,
                    "frames_by_target": {"车牌": 30},
                    "window": {"start": 1, "end": 3},
                    "count": 1,
                    "segments": [{"label": "车牌", "start": 1, "end": 2.25, "frames": 30}],
                },
            }
        )
        summary, details, segments = _rows(sample | {"items": items})
        self.assertIn("48 / 240 帧", summary[3])
        self.assertEqual(details[0][3:5], (30, "帧"))
        self.assertEqual(segments[0][-2:], (1, 2.25))
