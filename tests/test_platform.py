import json
import tempfile
import unittest

import av
import numpy as np
from fastapi.testclient import TestClient
from PIL import Image

from backend.media import media_redaction as media
from backend.documents.field_rules import (
    DEFAULT,
    Document,
    InputError,
    make_document,
    verify_document,
)
from backend.documents.text_detection import RecognizedDocument, sniff
from backend.delivery.masking_service import Work, claim, create_job, execute
from backend.workspace.job_store import Conflict, Store
from backend.gateway.http_server import BASE, make_app

FIX = BASE / "fixtures"
BOX = {"x": 0.05, "y": 0.38, "w": 0.85, "h": 0.32, "start": 0, "end": None}


class Documents(unittest.TestCase):
    def test_mixed_labels_do_not_exempt_later_sensitive_values(self):
        text = (
            "联系清单\r\n姓名=测试人，工单号=13900001111，手机号=13800000001\r\n"
            "邮箱=lin@example.test 电话=+86 139 0000 2222\r\n内线=客户说明，分机1234\r\n"
            "另一个号码 150-1000-2000。"
        )
        rules = DEFAULT | {"field:内线": "redact"}
        doc = RecognizedDocument(text.encode(), "txt", rules)
        out = doc.make(rules)
        self.assertEqual(
            out.decode(),
            "联系清单\r\n姓名=***，工单号=13900001111，手机号=138****0001\r\n"
            "邮箱=***@example.test 电话=+86 139 **** 2222\r\n内线=***\r\n"
            "另一个号码 150-****-2000。",
        )
        self.assertTrue(doc.verify(out, rules)["passed"])
        self.assertFalse(doc.verify(out.replace(b"138****0001", b"13800000001"), rules)["passed"])

    def test_contacts_on_first_line_cannot_be_copied_as_csv_headers(self):
        text = "工单号=123,手机=13800000001\n工单号=234,手机=13900001111".encode()
        self.assertEqual(sniff(text, "data.txt"), "txt")
        doc = RecognizedDocument(text, "txt", DEFAULT)
        self.assertEqual(doc.make(DEFAULT).count(b"****"), 2)
        with self.assertRaises(InputError):
            sniff(b"13800000001,lin@example.test\n13900001111,zhang@example.test", "a.csv")

    def test_mixed_reference_column_and_padded_custom_column(self):
        raw = "工单号, 内线 \nWO-123 联系13800000001,来电13900001111".encode()
        rules = DEFAULT | {"field:内线": "redact"}
        doc = RecognizedDocument(raw, "csv", rules)
        out = doc.make(rules)
        self.assertIn("WO-123 联系138****0001,***".encode(), out)
        self.assertTrue(doc.verify(out, rules)["passed"])

    def test_fields_and_format(self):
        for ext in ("txt", "csv", "json"):
            with self.subTest(ext=ext):
                data = (FIX / f"contacts.{ext}").read_bytes()
                doc = Document.read(data, ext)
                out = make_document(doc, DEFAULT)
                for value in ("138****0001", "***@example.test", "13900001111"):
                    self.assertIn(value, out.decode())
                self.assertNotIn("lin@example.test", out.decode())
                self.assertTrue(verify_document(doc, out, DEFAULT)["passed"])
                tampered = out.replace(b"138****0001", b"13800000001")
                self.assertFalse(verify_document(doc, tampered, DEFAULT)["passed"])
                self.assertFalse(
                    verify_document(doc, out.replace(b"13900001111", b"139****1111"), DEFAULT)[
                        "passed"
                    ]
                )

    def test_empty_number_and_quotes(self):
        data = '{"手机":13800000001,"工单号":123,"邮箱":null}'.encode()
        doc = Document.read(data, "json")
        out = make_document(doc, DEFAULT)
        self.assertEqual(json.loads(out), {"手机": "138****0001", "工单号": 123, "邮箱": None})
        doc = Document.read('工单号,邮箱\r\n"WO,007",lin@example.test\r\n'.encode(), "csv")
        self.assertEqual(
            Document.read(make_document(doc, DEFAULT), "csv").rows[0]["工单号"], "WO,007"
        )

    def test_fail_closed_inputs(self):
        for data, ext in [
            (b"raw notes", "txt"),
            (b"a,a\n1,2", "csv"),
            (b'{"a":1,"a":2}', "json"),
            (b'{"a":[]}', "json"),
            (b'{"a":1e999}', "json"),
            (b'{"a":"\\ud800"}', "json"),
            (b'{"a":' + b"1" * 5000 + b"}", "json"),
        ]:
            with self.subTest(ext=ext), self.assertRaises(InputError):
                Document.read(data, ext)
        d = Document.read("备注=任意值".encode(), "txt")
        with self.assertRaises(InputError):
            make_document(d, DEFAULT)


class Workspace(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def create(self, name="contacts.txt", policy="standard"):
        with (FIX / name).open("rb") as f:
            return create_job(self.store, name, f, policy, face=False, ocr=False)

    def run_job(self, jid, msg="生成外发版", config=None):
        claim(self.store, jid, msg, "local", config or {})
        execute(self.store, jid, msg, "local")
        return self.store.get(jid)

    def test_clarification_persistence_and_policy_snapshot(self):
        jid = self.create(policy="clarify")
        job = self.run_job(jid)
        self.assertEqual(job["state"], "needs_input")
        self.assertEqual(job["report"]["missing"], ["邮箱"])
        self.store = Store(self.temp.name)
        job = self.run_job(jid, "应用本次字段选择", config={"choices": {"邮箱": "email_domain"}})
        self.assertEqual(job["state"], "verified")
        old = self.create()
        self.store.save_policy("standard", "新版", dict(DEFAULT, email="redact"), 1)
        self.assertEqual(self.store.get(old)["policy"]["version"], 1)
        self.assertEqual(self.store.get(self.create())["policy"]["version"], 2)
        with self.assertRaises(Conflict):
            self.store.save_policy("standard", "旧编辑", DEFAULT, 1)

    def test_parallel_submission(self):
        jid = self.create()
        claim(self.store, jid, "生成", "local", {})
        with self.assertRaises(Conflict):
            claim(self.store, jid, "重复", "local", {})
        self.store.recover()
        self.assertEqual(self.store.get(jid)["state"], "failed")

    def test_readonly_followup_keeps_verified_artifact(self):
        jid = self.create()
        original = self.run_job(jid)
        claim(self.store, jid, "这份任务用了什么规则？", "local", {})
        work = Work(self.store, self.store.get(jid))
        work.call("lookup_policy", work.policy)
        work.finish("已查询此任务的规则。")
        after = self.store.get(jid)
        self.assertEqual(
            (after["state"], after["output"], after["digest"]),
            ("verified", original["output"], original["digest"]),
        )

    def test_frame_scan_returns_counts_only(self):
        jid = self.create("contact-card.png")
        work = Work(self.store, self.store.get(jid))
        result, _ = work.scan(0, False, True)
        self.assertGreater(result["counts"].get("敏感文字", 0), 0)
        self.assertNotIn("13800000001", str(result))

    def test_previous_scope_cannot_authorize_another_full_frame_or_wrong_time(self):
        jid = self.create("service-clip.mp4")
        previous = dict(x=0, y=0, w=1, h=1)
        claim(self.store, jid, "旧选区", "local", {"regions": [previous]})
        work = Work(self.store, self.store.get(jid))
        work.delivery_required = True
        work.config["validated_geometry"] = True
        work.user_directives = "只遮挡第1到2秒的下半部分。"
        self.assertEqual(work.generate()[0]["state"], "scope_not_confirmed")
        work.configure({"regions": [dict(x=0, y=0.5, w=1, h=0.5)]})
        self.assertEqual(work.generate()[0]["state"], "scope_not_confirmed")
        self.assertFalse(work.target.exists())
        work.configure({"regions": [dict(x=0, y=0.5, w=1, h=0.5, start=1, end=2)]})
        work.generate()
        self.assertEqual(work.verify()[0]["covered_frames"], 8)

    def test_only_ocr_hits_cannot_fulfil_explicit_plate_request(self):
        jid = self.create("contact-card.png")
        claim(self.store, jid, "车牌请求", "local", {"ocr": True, "plates": False})
        work = Work(self.store, self.store.get(jid))
        work.delivery_required = True
        work.user_directives = "遮挡这张图片里的车牌。"
        work.generate()
        report, _ = work.verify()
        self.assertFalse(report["passed"])
        self.assertIn("车牌", report["reason"])

    def test_actual_image_and_tamper(self):
        jid = self.create("contact-card.png")
        self.assertEqual(self.run_job(jid)["state"], "needs_input")
        j = self.run_job(jid, config={"regions": [BOX]})
        self.assertEqual(j["state"], "verified")
        src = np.asarray(Image.open(FIX / "contact-card.png"))
        path = self.store.directory(jid) / j["output"]
        out = np.asarray(Image.open(path))
        self.assertTrue(np.all(out[145:220, 50:530] == 0))
        np.testing.assert_array_equal(src[15:90, 30:600], out[15:90, 30:600])
        with self.assertRaises(InputError):
            media.verify_media(
                FIX / "contact-card.png", "image", [(0, [(50, 145, 530, 220, "测试")])]
            )

    def test_video_times_pixels_audio_and_frames(self):
        jid = self.create("service-clip.mp4")
        self.assertTrue(self.store.get(jid)["meta"]["audio"])
        j = self.run_job(jid, config={"regions": [BOX | {"start": 1, "end": 2}]})
        self.assertEqual(j["state"], "verified", j["progress"])
        self.assertEqual((j["report"]["frames"], j["report"]["covered_frames"]), (24, 8))
        with av.open(str(self.store.directory(jid) / j["output"])) as cc:
            self.assertFalse(cc.streams.audio)
            observed = [
                (f.time, float(f.to_ndarray(format="rgb24")[148:155, 100:520].mean()))
                for f in cc.decode(video=0)
            ]
        self.assertEqual(len(observed), 24)
        for t, mean in observed:
            self.assertTrue(mean < 8 if 1 <= t < 2 else mean > 120, (t, mean))

    def test_real_ocr_detection(self):
        self.assertFalse(media.sensitive_text("工单号：13900001111"))
        self.assertTrue(media.sensitive_text("工单号：13900001111 邮箱 lin@example.test"))
        jid = self.create("contact-card.png")
        j = self.run_job(jid, config={"ocr": True})
        self.assertEqual(j["state"], "verified", j["progress"])
        self.assertGreater(j["report"]["hits"].get("敏感文字", 0), 0)

    def test_region_validation_and_empty_detection(self):
        with self.assertRaises(InputError):
            media.regions_valid([BOX | {"x": 0.99}])
        jid = self.create("contact-card.png")
        j = self.run_job(jid, config={"face": True, "ocr": False})
        self.assertEqual(j["state"], "needs_input", j["progress"])
        self.assertFalse(j["output"])


class Http(unittest.TestCase):
    def test_interrupted_delete_is_resumable(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            with TestClient(make_app(tmp)) as client:
                jid = client.post("/api/samples/document").json()["id"]
                base = "/api/jobs/" + jid
                with patch(
                    "backend.gateway.http_server.shutil.rmtree", side_effect=PermissionError()
                ):
                    self.assertEqual(client.delete(base).status_code, 409)
                self.assertEqual(client.get(base).json()["state"], "deleting")
                self.assertEqual(client.get(base + "/download").status_code, 409)
            with TestClient(make_app(tmp)) as client:
                self.assertEqual(client.get(base).status_code, 404)

    def test_rules_task_download_gate_and_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            with TestClient(make_app(tmp)) as client:
                r = client.post(
                    "/api/jobs", files={"file": ("a.txt", "手机号=13800000001".encode())}
                )
                self.assertEqual(r.status_code, 201, r.text)
                jid = r.json()["id"]
                base = f"/api/jobs/{jid}"
                self.assertEqual(client.get(base + "/download").status_code, 409)
                store = Store(tmp)
                claim(store, jid, "执行", "local", {})
                execute(store, jid, "执行", "local")
                self.assertEqual(
                    client.get(base + "/download").content, "手机号=138****0001".encode()
                )
                job = store.get(jid)
                (store.directory(jid) / job["output"]).write_bytes(b"edited")
                self.assertEqual(client.get(base + "/download").status_code, 409)
                self.assertEqual(client.delete(base).status_code, 200)
                self.assertEqual(client.get(base).status_code, 404)
                self.assertFalse(client.get("/api/jobs").json())

    def test_reject_invalid_upload_and_foreign_origin(self):
        with tempfile.TemporaryDirectory() as tmp, TestClient(make_app(tmp)) as c:
            self.assertEqual(
                c.post("/api/jobs", files={"file": ("unknown.exe", b"bad")}).status_code, 422
            )
            self.assertEqual(
                c.post(
                    "/api/samples/image", headers={"Origin": "https://foreign.example"}
                ).status_code,
                403,
            )
            self.assertEqual(c.get("/").status_code, 200)


if __name__ == "__main__":
    unittest.main()
