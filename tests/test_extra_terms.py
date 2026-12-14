"""Additional masks stay in the local work context. Only counts and masked requests reach the model."""

import io
import json
import tempfile
import unittest
import uuid

from fastapi.testclient import TestClient

from backend.rules import attachment_terms as extra_terms
from backend.agent.orchestrator import import_source
from backend.documents.field_rules import InputError
from backend.delivery.masking_service import Work, claim, execute
from backend.rules.term_dictionary import Vocabulary, model_context
from backend.gateway.http_server import make_app


class ExtraTerms(unittest.TestCase):
    def setUp(self):
        app = make_app(self.enterContext(tempfile.TemporaryDirectory()))
        self.c = self.enterContext(TestClient(app))
        self.chats, self.store = app.state.chats, app.state.store
        self.cid = uuid.uuid4().hex
        self.tid, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, "加遮指定词", "sdk")
        self.raw = "本文件包含晨曦计划代称。手机 13800000001"

    def add(self):
        return import_source(
            self.chats, self.cid, self.tid, "词语测试.txt", io.BytesIO(self.raw.encode())
        )

    def activate(self, jid, words):
        extra_terms.save(self.store, self.cid, self.tid, words)
        self.chats.plan(
            self.tid, "process", [dict(job=jid, action="process", extra_terms=[self.tid])]
        )

    def generate(self, jid):
        ids = extra_terms.references(self.store, jid)
        claim(self.store, jid, "按知识库生成", "local", {"extra_terms": ids})
        execute(self.store, jid, "按知识库生成", "local")
        job = self.store.get(jid)
        self.assertEqual(job["state"], "verified", job["progress"])
        return job, (self.store.directory(jid) / job["output"]).read_text(encoding="utf-8")

    def test_quoted_terms_are_removed_before_dispatch_but_regular_fields_are_not(self):
        text = "请按知识库生成外发版，额外遮挡“晨曦计划”和“千屿中心”。"
        answer, forms = extra_terms.extract(text)
        self.assertEqual(forms, ["晨曦计划", "千屿中心"])
        self.assertNotIn("晨曦", answer)
        data = self.c.post(
            f"/api/chats/{self.cid}/privacy-preview", json={"text": text, "files": ["千屿中心.txt"]}
        ).json()
        self.assertEqual(data["extra_count"], 2)
        self.assertNotIn("千屿", json.dumps(data, ensure_ascii=False))
        for query in ("请把“手机号”全部遮挡", "请处理“晨曦计划.txt”", "请按“标准外发”处理附件"):
            self.assertEqual(extra_terms.extract(query), (query, []))
        for query in ("额外遮挡“晨曦计划", "额外遮挡“甲”", "只遮挡“晨曦计划”"):
            with self.assertRaises(InputError):
                extra_terms.extract(query)
        self.assertEqual(self.c.get("/api/terms").json()["items"], [])

    def test_overlapping_terms_bind_only_to_selected_source_and_follow_revisions(self):
        first, second = self.add(), self.add()
        self.activate(first, ["晨曦计划", "计划代称"])
        for _ in range(2):
            job, body = self.generate(first)
            self.assertEqual(body, "本文件包含***。手机 138****0001")
            self.assertEqual(job["report"]["extra_terms"]["seen"], 2)
            self.assertNotIn("晨曦", json.dumps(job, ensure_ascii=False))
        _, other = self.generate(second)
        self.assertIn("晨曦计划代称", other)
        with model_context(self.store, self.cid) as vocab:
            self.assertEqual(vocab.hide("晨曦计划代称"), "〈指定词〉")
        with model_context(self.store, uuid.uuid4().hex) as vocab:
            self.assertEqual(vocab.hide("晨曦计划"), "晨曦计划")
        self.c.delete("/api/jobs/" + first).raise_for_status()
        with self.store.connection() as db:
            self.assertEqual(extra_terms.for_chat(db, self.cid), [])

    def test_missing_term_holds_download_without_modifying_workspace_settings(self):
        jid = self.add()
        self.activate(jid, ["晨曦计划", "千屿中心"])
        job, _ = self.generate(jid)
        self.assertEqual(job["report"]["extra_terms"]["unconfirmed"], 1)
        self.assertEqual(self.c.get("/api/jobs/" + jid + "/download").status_code, 409)
        self.assertFalse(self.c.get("/api/reviews").json()["settings"]["enabled"])
        other = self.add()
        self.generate(other)
        self.assertEqual(self.c.get("/api/jobs/" + other + "/download").status_code, 200)
        bad = self.store.get(other)
        bad["config"]["extra_terms"] = [uuid.uuid4().hex]
        with self.assertRaises(InputError):
            Work(self.store, bad)

    def test_literal_mask_cannot_be_weakened_by_an_overlapping_alias(self):
        row = dict(
            id="fixture",
            category="other",
            token="ABC",
            method="alias",
            version=1,
            forms='["演练站点"]',
        )
        vocab = Vocabulary([row], extras=["演练", "站点甲"])
        self.assertEqual(list(vocab.matches("演练站点甲")), [(0, 5, "指定词", "***")])
        self.assertEqual(len(vocab.extra_seen), 2)
