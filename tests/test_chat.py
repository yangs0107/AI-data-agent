import json
import os
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.media import media_redaction as media
from backend.documents.text_detection import RecognizedDocument, sniff
from backend.documents.field_rules import DEFAULT
from backend.gateway.http_server import BASE, make_app

FIX = BASE / "fixtures"


class Recognition(unittest.TestCase):
    def test_face_detector_accepts_unicode_install_directory(self):
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "新位置" / media.MODEL.name
            target.parent.mkdir()
            target.write_bytes(media.MODEL.read_bytes())
            with (
                patch.object(media, "MODEL", target),
                patch.object(media, "LOCAL", threading.local()),
            ):
                self.assertIsInstance(
                    media.detect(media.photo(FIX / "contact-card.png"), True, False), list
                )

    def test_magic_no_name_and_misleading_extension(self):
        self.assertEqual(sniff((FIX / "contact-card.png").read_bytes()[:100], "notes.txt"), "png")
        self.assertEqual(sniff((FIX / "service-clip.mp4").read_bytes()[:100], "upload"), "mp4")
        self.assertEqual(sniff((FIX / "contacts.csv").read_bytes(), "无后缀"), "csv")

    def test_prose_and_unlabeled_column(self):
        original = "联系 15010002000，邮箱 lin@example.test，车牌沪A12345，工单号 13900001111。"
        for ext, data in [
            ("txt", original.encode()),
            ("json", json.dumps({"内容": original}, ensure_ascii=False).encode()),
        ]:
            with self.subTest(ext=ext):
                doc = RecognizedDocument(data, ext)
                self.assertEqual(set(doc.fields()), {"手机号", "邮箱", "车牌号", "工单号"})
                out = doc.make(DEFAULT)
                self.assertIn(b"150****2000", out)
                self.assertIn(b"***@example.test", out)
                self.assertIn(b"13900001111", out)
                self.assertNotIn("沪A12345".encode(), out)
                self.assertTrue(doc.verify(out, DEFAULT)["passed"])
                self.assertFalse(
                    doc.verify(out.replace(b"13900001111", b"13900001112"), DEFAULT)["passed"]
                )

    def test_all_ocr_sessions_load_local_weights(self):
        import onnxruntime

        paths = []
        construct = onnxruntime.InferenceSession.__init__

        def record(session, source, *args, **kwargs):
            paths.append(Path(source).resolve())
            return construct(session, source, *args, **kwargs)

        with (
            patch.dict(os.environ, {"MASKING_OCR_MODEL_DIR": "Z:/missing-old-project"}),
            patch.object(onnxruntime.InferenceSession, "__init__", record),
        ):
            engine = media.make_ocr()
            result = engine(media.photo(FIX / "contact-card.png"))
        self.assertTrue(any("13800000001" in txt for txt in result.txts))
        self.assertEqual(set(paths), set((BASE / "backend" / "assets" / "rapidocr").glob("*.onnx")))


class ChatFlow(unittest.TestCase):
    def setUp(self):
        # Script the model's decisions; use real tools and storage. The browser
        # suite separately exercises semantic routing with live providers.
        creds = patch.dict(os.environ, {"OPENAI_API_KEY": "offline-test-placeholder"})
        creds.start()
        self.addCleanup(creds.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.client = TestClient(make_app(self.tmp.name))
        self.client.__enter__()
        self.cid = uuid.uuid4().hex
        self.path = "/api/chats/" + self.cid

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def send(
        self,
        text="",
        files=None,
        key=None,
        *,
        action="process",
        sample="none",
        policy=None,
        choices=None,
        extracted=None,
        config=None,
        library=False,
        inspect_only=False,
    ):
        from backend.agent.task_router import Decision

        def decision(store, chat, tid, question, fresh, event, profile):
            refs = {f"F{i}": v["id"] for i, v in enumerate(chat["sources"], 1)}
            if action == "clarify" and sample != "none":
                refs["F1"] = "sample:" + sample
            if library:
                refs = {"L1": store.list_jobs()[0]["id"]}
            event("agent_decision", "测试模型决策：" + action)
            return Decision(
                action=action,
                reply="已回答，请提供文件。" if action != "inspect" else "",
                task=question,
                targets=list(refs),
                sample=sample,
                policy_id=policy,
                field_rules=extracted or [],
            ), refs

        def worker(work, *args, **kwargs):
            work.call("inspect_asset", work.inspect)
            work.call("lookup_policy", work.policy)
            if work.read_only:
                return "已检查手机号等字段。"
            if choices or config:
                work.configure({"choices": choices or {}, **(config or {})})
            if work.missing or work.need_area:
                work.call("request_input", work.ask)
            else:
                work.call("make_preview", work.generate)
                work.call("verify_preview", work.verify)
            return "操作完成。"

        with (
            patch("backend.agent.orchestrator.decide", side_effect=decision),
            patch("backend.agent.orchestrator.run_model", side_effect=worker),
            patch("backend.agent.file_agent.run_model", side_effect=worker),
        ):
            response = self.client.post(
                self.path + "/turns",
                data={
                    "text": text,
                    "client_key": key or uuid.uuid4().hex,
                    "provider": "openai",
                    "inspect_only": str(inspect_only).lower(),
                },
                files=files,
            )
            self.assertEqual(response.status_code, 202, response.text)
            tid = response.json()["turn"]
            for _ in range(600):
                chat = self.client.get(self.path).json()
                turn = next(t for t in chat["turns"] if t["id"] == tid)
                if turn["state"] != "running":
                    return turn
                time.sleep(0.05)
        self.fail("对话没有结束")

    def get_out(self, turn):
        return self.client.get(self.path + "/outputs/" + turn["artifacts"][0]["id"] + "/download")

    def test_pre_file_request_and_revision(self):
        first = self.send(
            "请把手机号全部遮挡，保留工单号。",
            action="await_file",
            extracted=[{"field": "phone", "method": "redact"}],
        )
        self.assertEqual(first["state"], "waiting_file")
        t = self.send(
            files=[("files", ("来访清单", (FIX / "contacts.txt").read_bytes()))],
        )
        self.assertEqual(t["state"], "done", t["answer"])
        content = self.get_out(t).content
        self.assertNotIn(b"138****0001", content)
        self.assertIn("手机号=***".encode(), content)
        self.assertIn(b"13900001111", content)
        updated = self.send("把邮箱也全部遮挡并重新生成。", choices={"邮箱": "redact"})
        self.assertEqual(updated["artifacts"][0]["revision"], 2)
        self.assertNotIn(b"example.test", self.get_out(updated).content)
        self.assertEqual(self.get_out(t).content, content)
        self.client.__exit__(None, None, None)
        self.client = TestClient(make_app(self.tmp.name))
        self.client.__enter__()
        self.assertEqual(self.get_out(t).content, content)

    def test_inspect_only_restricts_wrong_model_action_and_suppresses_upload_trigger(self):
        from backend.documents.field_rules import InputError

        files = [("files", ("contact.txt", (FIX / "contacts.txt").read_bytes()))]
        app = self.client.app.state
        with patch.object(app.automations, "uploaded") as trigger:
            receipt = self.send("生成外发副本", files=files, action="process", inspect_only=True)
            self.assertTrue(receipt["inspect_only"])
            self.assertEqual(receipt["state"], "answered")
            self.assertFalse(receipt["artifacts"])
            self.assertEqual(receipt["action"], "inspect")
            source = app.store.get(receipt["attachments"][0]["id"])
            self.assertEqual(source["run"], "")
            self.assertEqual(source["state"], "ready")
            trigger.assert_not_called()
            with self.assertRaises(InputError):
                app.chats.reuse(self.cid, receipt["id"], ["not-authorized"])
            with self.assertRaises(InputError):
                app.chats.plan(receipt["id"], "process")
            copy = self.send("按检查结果继续生成外发版")
            self.assertFalse(copy["inspect_only"])
            self.assertEqual(len(copy["artifacts"]), 1)
            self.assertEqual(copy["artifacts"][0]["revision"], 1)
            trigger.assert_not_called()

    def test_only_inspection_in_chinese_and_mixed_file_upload_automation(self):
        from backend.agent.intent_parser import only_inspection

        self.assertTrue(only_inspection("先不要执行，只检查。"))
        self.assertFalse(only_inspection("第一份只检查，第二份生成脱敏文件"))
        self.assertFalse(only_inspection("检查后生成外发版"))
        for text in (
            "分别生成两份外发版",
            "先检查，再分别执行。",
            "先识别处理。",
            "第一份只检查第二份生成外发版",
            "只有命中才生成，没命中不要处理",
            "F1 只检查，不生成脱敏文件，F2 生成脱敏副本。",
            "先检查，再生成脱敏文件。",
        ):
            self.assertFalse(only_inspection(text), text)
        for text in (
            "仅看一下，不生成文件。",
            "先别生成，告诉我命中多少项。",
            "仅检查图片里的手机号，暂时不要生成。",
            "只检查，不要生成脱敏文件。",
            "只检查，不要生成可下载的副本。",
            "只检查，不需要生成任何可下载的脱敏文件。",
            "仅检查，暂时不需要生成可下载的脱敏副本。",
            "先不生成或下载脱敏副本。",
        ):
            self.assertTrue(only_inspection(text), text)
        files = [("files", ("contact.txt", (FIX / "contacts.txt").read_bytes()))]
        with patch.object(self.client.app.state.automations, "uploaded") as trigger:
            locked = self.send(
                "只检查清单里的字段，先不要生成脱敏文件。", files=files, action="process"
            )
            self.assertTrue(locked["inspect_only"])
            self.assertEqual(locked["action"], "inspect")
            self.assertFalse(locked["artifacts"])
            trigger.assert_not_called()
            inspected = self.send("这里有哪些敏感信息？", files=files, action="inspect")
            self.assertEqual(inspected["action"], "inspect")
            trigger.assert_not_called()
            processed = self.send("都生成副本", files=files, action="process")
            trigger.assert_called_once_with(processed["attachments"][0]["id"])
            self.assertEqual(len(processed["artifacts"]), 3)

    def test_paste_no_upload_and_idempotency(self):
        key = uuid.uuid4().hex
        req = "请脱敏，原文：请联系 15010002000 或 lin@example.test。工单号 13900001111。"
        t = self.send(req, key=key)
        self.assertEqual(t["state"], "done", t["answer"])
        self.assertIn(b"150****2000", self.get_out(t).content)
        self.assertNotIn("15010002000", t["question"])
        again = self.send(req, key=key)
        self.assertEqual(t["id"], again["id"])
        self.assertEqual(len(self.client.get(self.path).json()["sources"]), 1)
        other = self.client.get(
            "/api/chats/" + uuid.uuid4().hex + "/outputs/" + t["artifacts"][0]["id"] + "/download"
        )
        self.assertEqual(other.status_code, 404)

    def test_clarification_by_chat_alone_and_inspection(self):
        pending = self.send(
            "使用邮箱待确认规则生成示例联系清单", sample="document", policy="clarify"
        )
        self.assertEqual(pending["state"], "needs_input")
        self.assertFalse(pending["artifacts"])
        done = self.send(
            "只保留域名，请继续。", sample="document", choices={"邮箱": "email_domain"}
        )
        self.assertEqual(len(done["artifacts"]), 1)
        self.assertIn(b"***@example.test", self.get_out(done).content)
        reply = self.send("只查看识别结果，先不要生成。", action="inspect")
        self.assertEqual(reply["state"], "answered")
        self.assertFalse(reply["artifacts"])
        self.assertIn("手机号", reply["answer"])

    def test_router_clarification_keeps_named_sample_without_starting_work(self):
        pending = self.send(
            "按邮箱待确认的规则生成外发版示例联系清单。",
            action="clarify",
            sample="document",
        )
        self.assertEqual(pending["state"], "needs_input")
        self.assertFalse(pending["artifacts"])
        self.assertEqual(len(pending["attachments"]), 1)
        jid = pending["attachments"][0]["id"]
        self.assertEqual(pending["scope"], [jid])
        job = self.client.get("/api/jobs/" + jid).json()
        self.assertEqual(job["policy"]["id"], "clarify")
        self.assertEqual(job["events"], [])
        done = self.send("邮箱只保留域名，请继续。", choices={"邮箱": "email_domain"})
        self.assertEqual(done["scope"], [jid])
        self.assertIn(b"***@example.test", self.get_out(done).content)

    def test_multiple_attachments_and_automatic_image(self):
        t = self.send(
            "自动识别并生成外发版",
            files=[
                ("files", ("清单", (FIX / "contacts.csv").read_bytes())),
                ("files", ("错误后缀.txt", (FIX / "contact-card.png").read_bytes())),
            ],
        )
        self.assertEqual(t["state"], "done", t["answer"])
        self.assertEqual([a["kind"] for a in t["artifacts"]], ["document", "image"])
        self.assertGreater(t["artifacts"][1]["evidence"]["report"]["hits"].get("敏感文字", 0), 0)

    def test_video_scope_entirely_in_natural_language(self):
        t = self.send(
            "请把示例视频第1秒到第2秒的下半部分遮住",
            sample="video",
            config={
                "face": False,
                "ocr": False,
                "plates": False,
                "regions": [dict(x=0, y=0.5, w=1, h=0.5, start=1, end=2)],
                "window": dict(start=1, end=2),
            },
        )
        self.assertEqual(t["state"], "done", t["answer"])
        report = t["artifacts"][0]["evidence"]["report"]
        self.assertEqual((report["frames"], report["covered_frames"]), (24, 8))
        self.assertTrue(report["audio_removed"])

    def test_reject_unsupported_file_in_chat(self):
        t = self.send("自动脱敏", files=[("files", ("spread.pdf", b"%PDF-1.5"))])
        self.assertEqual(t["state"], "failed")
        self.assertIn("尚未支持", t["answer"])
        self.assertFalse(t["artifacts"])

    def test_question_about_rules_then_file_only_is_a_new_delivery(self):
        t = self.send("知识库有哪些规则？", action="answer")
        self.assertEqual(t["state"], "answered")
        done = self.send(files=[("files", ("list.txt", (FIX / "contacts.txt").read_bytes()))])
        self.assertIn(b"138****0001", self.get_out(done).content)

    def test_reuse_a_file_by_name_from_another_conversation(self):
        initial = self.send(
            "按规则处理附件",
            files=[("files", ("service-record.csv", (FIX / "contacts.csv").read_bytes()))],
        )
        self.assertEqual(initial["state"], "done")
        self.cid = uuid.uuid4().hex
        self.path = "/api/chats/" + self.cid
        again = self.send("请用文件工作区里的 service-record.csv 生成外发版。", library=True)
        self.assertEqual(again["state"], "done", again["answer"])
        self.assertIn(b"13900001111", self.get_out(again).content)

    def test_invalid_video_time_is_explained_in_chat(self):
        t = self.send(
            "把示例视频第3到5秒的下半部分遮住",
            sample="video",
            config={"window": dict(start=3, end=5)},
        )
        self.assertEqual(t["state"], "needs_input")
        self.assertFalse(t["artifacts"])
        fixed = self.send(
            "改为第1到2秒的下半部分。",
            config={
                "face": False,
                "ocr": False,
                "plates": False,
                "regions": [dict(x=0, y=0.5, w=1, h=0.5, start=1, end=2)],
                "window": dict(start=1, end=2),
            },
        )
        self.assertEqual(fixed["artifacts"][0]["evidence"]["report"]["covered_frames"], 8)
