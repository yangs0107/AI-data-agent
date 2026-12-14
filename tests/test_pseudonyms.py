"""Value pseudonyms remain stable only within their configured scope and field type."""

import csv
import io
import json
import tempfile
import unittest
import uuid
from zipfile import ZipFile

from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from backend.agent.orchestrator import import_source, _selections
from backend.delivery.version_tools import DeliveryTools
from backend.documents.field_rules import InputError, DEFAULT
from backend.rules.pseudonyms import transient
from backend.documents.text_detection import RecognizedDocument
from backend.delivery.masking_service import claim, execute, Work
from backend.workspace.job_store import Store
from backend.gateway.http_server import make_app


class ScopedValues(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        app = make_app(self.root)
        self.c = self.enterContext(TestClient(app))
        self.store = app.state.store
        self.chats = app.state.chats

    def document(self, cid, name, text, project=None):
        tid, _ = self.chats.reserve(cid, uuid.uuid4().hex, "同手机号换成一致代号", "sdk")
        jid = import_source(
            self.chats,
            cid,
            tid,
            name,
            io.BytesIO(text if isinstance(text, bytes) else text.encode()),
        )
        if project:
            self.c.post(
                "/api/projects/assign", json={"project": project, "ids": [jid]}
            ).raise_for_status()
        return tid, jid

    def publish(self, cid, tid, jid, choices):
        version = claim(self.store, jid, "生成", "local", {"choices": choices})
        execute(self.store, jid, "生成", "local", expected_run=version)
        job = self.store.get(jid)
        self.assertEqual(job["state"], "verified", job["progress"])
        self.chats.publish(cid, tid, job)
        self.chats.finish(cid, tid, "完成", "done")
        return (self.store.directory(jid) / job["output"]).read_bytes(), job

    def text_token(self, cid, project=None):
        tid, jid = self.document(cid, "data.txt", "手机号=13800000001", project)
        candidate, job = self.publish(cid, tid, jid, {"手机号": "pseudonym"})
        return candidate.decode().split("=")[1], job["report"]["pseudonyms"]

    def test_same_chat_normalizes_country_code_and_keeps_protected_ticket(self):
        cid = uuid.uuid4().hex
        tid, jid = self.document(
            cid,
            "a.csv",
            "电话,姓名,工单号\n+86 138 0000 0001,测试甲,13900001111\n13800000001,测试甲,WO-11\n13800000002,测试乙,WO-22",
        )
        data, job = self.publish(cid, tid, jid, {"电话": "pseudonym", "姓名": "pseudonym"})
        rows = list(csv.DictReader(io.StringIO(data.decode())))
        self.assertEqual(rows[0]["电话"], rows[1]["电话"])
        self.assertEqual(rows[0]["姓名"], rows[1]["姓名"])
        self.assertNotEqual(rows[0]["电话"], rows[2]["电话"])
        self.assertEqual(rows[0]["工单号"], "13900001111")
        self.assertNotIn(b"13800000001", data)
        self.assertNotIn("测试甲".encode(), data)
        self.assertEqual(job["report"]["pseudonyms"]["distinct"], 4)
        token, scope = self.text_token(cid)
        self.assertEqual(scope["scope"], "当前对话")
        self.assertEqual(token, rows[0]["电话"])
        other_token, _ = self.text_token(uuid.uuid4().hex)
        self.assertNotEqual(other_token, token)
        exported = DeliveryTools(self.store, self.chats.get(cid)).inspect("D1")
        self.assertEqual(exported["report"]["pseudonyms"]["by_type"], {"name": 2, "phone": 2})
        self.assertNotIn(token, json.dumps(exported, ensure_ascii=False))

    def test_separate_projects_do_not_share_tokens_but_same_project_survives_restart(self):
        a, b = [
            self.c.post("/api/projects", json={"name": name}).json()["id"]
            for name in ("演练 A", "演练 B")
        ]
        original, stats = self.text_token(uuid.uuid4().hex, a)
        self.assertEqual(stats["scope"], "当前项目")
        Store(self.root)
        repeated, _ = self.text_token(uuid.uuid4().hex, a)
        independent, _ = self.text_token(uuid.uuid4().hex, b)
        self.assertEqual(original, repeated)
        self.assertNotEqual(original, independent)
        self.c.put(
            f"/api/projects/{a}/requirements",
            json={"version": 0, "require_review": False, "redact": ["phone"]},
        ).raise_for_status()
        cid = uuid.uuid4().hex
        _, jid = self.document(cid, "a.txt", "手机=13800000001", a)
        with self.assertRaisesRegex(InputError, "项目要求"):
            claim(self.store, jid, "生成", "local", {"choices": {"手机": "pseudonym"}})

    def test_structured_payload_and_real_excel_agree_without_exposing_key_in_evidence(self):
        cid = uuid.uuid4().hex
        tid, jid = self.document(cid, "a.json", '{"contact":{"phone":13800000001}}')
        raw, _ = self.publish(cid, tid, jid, {"phone": "pseudonym"})
        token = json.loads(raw)["contact"]["phone"]
        wb = Workbook()
        wb.active.append(["手机号", "工单号"])
        wb.active.append(["１３８－００００－０００１", "13900001111"])
        source = io.BytesIO()
        wb.save(source)
        tid, jid = self.document(cid, "b.xlsx", source.getvalue())
        raw, _ = self.publish(cid, tid, jid, {"手机号": "pseudonym"})
        book = load_workbook(io.BytesIO(raw))
        self.assertEqual(book.active["A2"].value, token)
        self.assertEqual(book.active["B2"].value, "13900001111")
        self.assertGreaterEqual(book.active.column_dimensions["A"].width, 36)
        book.close()
        with ZipFile(io.BytesIO(raw)) as z:
            self.assertNotIn(
                "１３８－００００－０００１".encode(), b"".join(z.read(f) for f in z.namelist())
            )
        ids = json.dumps(self.chats.get(cid))
        self.assertNotIn("material", ids)
        self.assertNotIn("alias_scopes", ids)
        self.assertNotIn("13800000001", ids)

    def test_altered_or_swapped_tokens_fail_recomputation(self):
        doc = RecognizedDocument(b'{"phone":"13800000001","mobile":"13800000002"}', "json")
        rules = transient(DEFAULT | {"phone": "pseudonym"})
        data = doc.make(rules)
        self.assertTrue(doc.verify(data, rules)["passed"])
        obj = json.loads(data)
        obj["phone"], obj["mobile"] = obj["mobile"], obj["phone"]
        self.assertFalse(doc.verify(json.dumps(obj).encode(), rules)["passed"])
        self.assertFalse(doc.verify(data, transient(rules))["passed"])
        unknown = transient({"field:a": "pseudonym", "field:b": "pseudonym"})
        self.assertNotEqual(unknown.replacement("a", "Z9"), unknown.replacement("b", "Z9"))

    def test_explicit_constraints_survive_missing_model_fields_and_exclude_neighbor(self):
        job = {"meta": {"fields": {"手机": 1, "办公电话": 1, "工单号": 1}}}
        choices = _selections(
            job, {"directives": "手机号都换为一致代号，工单号保留。", "field_rules": []}
        )
        self.assertEqual(choices, {"手机": "pseudonym", "工单号": "keep"})
        choices = _selections(job, {"directives": "办公电话全部遮挡。", "field_rules": []})
        self.assertEqual(choices, {"办公电话": "redact"})
        self.assertEqual(
            _selections(job, {"directives": "手机号只保留最后四位。", "field_rules": []}),
            {"手机": "last_four"},
        )

    def test_pdf_uses_pixel_masks_and_does_not_offer_value_pseudonyms(self):
        rule = self.c.post(
            "/api/policies", json={"name": "代号", "rules": DEFAULT | {"phone": "pseudonym"}}
        )
        self.assertEqual(rule.status_code, 200)
        jid = self.c.post("/api/samples/pdf?policy=" + rule.json()["id"]).json()["id"]
        info = self.c.get("/api/jobs/" + jid).json()
        phone = next(f for f in info["fields"] if f["kind"] == "phone")
        self.assertEqual(phone["method"], "redact")
        self.assertNotIn("pseudonym", phone["options"])
        work = Work(self.store, self.store.get(jid))
        self.assertNotIn("pseudonym", work.rules.values())
        with self.store.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM alias_scopes").fetchone()[0], 0)
