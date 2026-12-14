"""Verify container and encoding preservation for service logs, JSON events and Excel exports."""

import codecs
import json
import tempfile
import unittest

from fastapi.testclient import TestClient

from backend.agent.intent_parser import paste
from backend.documents.field_rules import DEFAULT, InputError
from backend.documents.text_detection import RecognizedDocument, sniff
from backend.delivery.masking_service import claim, execute
from backend.gateway.http_server import make_app


class ImportTests(unittest.TestCase):
    def setUp(self):
        app = make_app(self.enterContext(tempfile.TemporaryDirectory()))
        self.c = self.enterContext(TestClient(app))
        self.store = app.state.store

    def process(self, name, raw, choices=None):
        response = self.c.post("/api/jobs", files={"file": (name, raw)})
        self.assertEqual(response.status_code, 201, response.text)
        jid = response.json()["id"]
        claim(self.store, jid, "执行", "local", {"choices": choices or {}})
        execute(self.store, jid, "执行", "local")
        info = self.store.get(jid)
        self.assertEqual(info["state"], "verified", info["progress"])
        data = self.c.get("/api/jobs/" + jid + "/download")
        data.raise_for_status()
        return info, data.content, self.c.get("/api/jobs/" + jid + "/preview").text

    def test_bom_gbk_and_utf16_tsv_roundtrip(self):
        text = "员工姓名\t手机号码\t工单号\r\n合成人\t13800000001\t13900001111\r\n"
        masked = "员工姓名\t手机号码\t工单号\r\n***\t138****0001\t13900001111\r\n"
        for encoding, bom in [
            ("utf-8", codecs.BOM_UTF8),
            ("utf-16-le", codecs.BOM_UTF16_LE),
            ("utf-16-be", codecs.BOM_UTF16_BE),
            ("gbk", b""),
        ]:
            with self.subTest(encoding=encoding):
                job, out, preview = self.process("无扩展名", bom + text.encode(encoding))
                self.assertEqual(job["ext"], "tsv")
                self.assertEqual(out, bom + masked.encode(encoding))
                self.assertEqual(preview, masked)

    def test_chinese_log_lines_do_not_turn_into_json(self):
        text = "[2026-12-12 10:00:00] 手机 13800000001\n[2026-12-12 10:00:01] 工单号 13900001111\n"
        job, out, preview = self.process("工单.log", text.encode("gb18030"))
        self.assertEqual(job["ext"], "txt")
        self.assertEqual(out.decode("gb18030"), text.replace("13800000001", "138****0001"))
        self.assertEqual(preview, out.decode("gb18030"))
        self.assertEqual(paste(text)[1][0].split(".")[-1], "txt")

    def test_nested_json_preserves_decimal_and_escape_spelling_and_array_order(self):
        raw = r'{"entries":[{"姓名":"测试甲","phone":[13800000001,"13900000002",null],"id":12345678901234567890,"amount":10.10000000000000001,"ok":true,"ticket":"WO-\u0031\u0030"}],"empty":[]}'
        expected = (
            raw.replace("测试甲", "***")
            .replace("13800000001", '"138****0001"')
            .replace("13900000002", "139****0002")
        )
        job, data, preview = self.process(
            "log.json", raw.encode(), {"id": "keep", "amount": "keep"}
        )
        self.assertEqual(expected, data.decode())
        self.assertEqual(preview, expected)
        self.assertEqual(job["report"]["changed"], 3)
        self.assertEqual(job["report"]["structure"]["depth"], 4)
        doc = RecognizedDocument(raw.encode(), "json")
        rules = DEFAULT | {"field:id": "keep", "field:amount": "keep"}
        self.assertFalse(
            doc.verify(data.replace(b"10.10000000000000001", b"10.10"), rules)["passed"]
        )
        self.assertFalse(doc.verify(data.replace(b'"amount"', b'"amount_other"'), rules)["passed"])

    def test_jsonl_preserves_blank_lines_and_keeps_shape(self):
        text = '{"contact":{"phone":"13800000001"}}\r\n\r\n{"email":"qa@example.test"}\r\n'
        for name, ext in [("event.log", "jsonl"), ("events.ndjson", "ndjson")]:
            job, data, _ = self.process(name, text.encode())
            self.assertEqual(job["ext"], ext)
            self.assertEqual(
                data.decode(), text.replace("13800000001", "138****0001").replace("qa@", "***@")
            )
            self.assertEqual(job["report"]["rows"], 2)
        self.assertEqual(sniff(text.encode(), "data.txt"), "jsonl")

    def test_boolean_field_rule_applies_to_downloaded_json_and_jsonl(self):
        rows = [
            {"sample_flag": True, "ok": False, "ticket": "WO-10"},
            {"sample_flag": False, "ok": True, "ticket": "WO-11"},
        ]
        expected = [row | {"sample_flag": "***"} for row in rows]
        for ext in ("json", "jsonl"):
            with self.subTest(ext=ext):
                raw = (
                    json.dumps(rows) if ext == "json" else "\n".join(map(json.dumps, rows))
                ).encode()
                job, payload, _ = self.process("flags." + ext, raw, {"sample_flag": "redact"})
                delivered = (
                    json.loads(payload)
                    if ext == "json"
                    else list(map(json.loads, payload.splitlines()))
                )
                self.assertEqual(delivered, expected)
                self.assertEqual(job["report"]["detected"]["sample_flag"], 2)
                self.assertEqual(job["report"]["changed"], 2)
                view = self.c.get("/api/jobs/" + job["id"]).json()
                methods = {f["key"]: (f["method"], f["count"]) for f in view["fields"]}
                self.assertEqual(methods["sample_flag"], ("redact", 2))
                self.assertEqual(methods["ok"], ("keep", 2))
                doc = RecognizedDocument(raw, ext)
                rules = DEFAULT | {"field:sample_flag": "redact"}
                self.assertEqual(doc.make(rules), payload)
                self.assertFalse(doc.verify(raw, rules)["passed"])
                self.assertEqual(doc.make(DEFAULT | {"field:sample_flag": "keep"}), raw)

    def test_registered_rule_applies_to_boolean_array_and_leaves_unrelated_flags(self):
        self.c.post(
            "/api/knowledge",
            json={"name": "测试标志", "target": "sample_flag", "method": "redact"},
        ).raise_for_status()
        raw = b'{"sample_flag":[true,false,null],"ok":true}'
        job, data, _ = self.process("flags.json", raw)
        self.assertEqual(data, b'{"sample_flag":["***","***",null],"ok":true}')
        self.assertEqual(job["meta"]["fields"], {"sample_flag": 2})
        self.assertEqual(job["report"]["changed"], 2)

    def test_invalid_documents_fail_without_creating_hidden_jobs(self):
        for name, raw in [
            ("x.json", b'{"c":{"name":"one","name":"two"}}'),
            ("x.json", b'{"\\ud800":1}'),
            ("x.json", b'{"tel":"\\ud800"}'),
            ("x.json", b'{"n":1e999}'),
            ("x.json", b'{"13800000001":42}'),
            ("x.jsonl", b'{"phone":13800000001}\n{bad}'),
            ("x.json", b"[" * 35 + b'"abc"' + b"]" * 35),
            ("x.tsv", b"13800000001\tname\n1\t2"),
            ("x.txt", codecs.BOM_UTF16_LE + b"\x00"),
        ]:
            with self.subTest(name=name):
                response = self.c.post("/api/jobs", files={"file": (name, raw)})
                self.assertEqual(response.status_code, 422, response.text[:160])
        self.assertFalse(self.store.list_jobs())

    def test_unknown_json_column_cannot_be_silently_kept(self):
        content = json.dumps(
            {"people": [{"姓名": "合成甲", "部门": "测试部"}]}, ensure_ascii=False
        ).encode()
        doc = RecognizedDocument(content, "json")
        with self.assertRaises(InputError):
            doc.make(DEFAULT)
        job, data, _ = self.process("profiles.json", content, {"部门": "redact"})
        self.assertEqual(json.loads(data)["people"][0], {"姓名": "***", "部门": "***"})
        self.assertEqual(job["report"]["changed"], 2)
