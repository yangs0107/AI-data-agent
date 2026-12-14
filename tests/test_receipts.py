"""A digest match does not confer approval; always use the matching version's live decision."""

import hashlib
import io
import json
import tempfile
import unittest
import uuid
from unittest.mock import patch

from backend.delivery import delivery_receipts as receipts
from backend.agent.orchestrator import import_source
from backend.delivery.masking_service import claim, execute
from backend.gateway.http_server import make_app
from fastapi.testclient import TestClient


class ReceiptChecks(unittest.TestCase):
    def setUp(self):
        app = make_app(self.enterContext(tempfile.TemporaryDirectory()))
        self.client = self.enterContext(TestClient(app))
        self.store = app.state.store
        self.chats = app.state.chats
        self.cid = uuid.uuid4().hex

    def publish(self, job=None):
        tid, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, "测试私有业务指令", "local")
        if not job:
            job = import_source(
                self.chats,
                self.cid,
                tid,
                "合成私有文件.txt",
                io.BytesIO("手机=13800000001\n工单号=13900001111".encode()),
            )
        version = claim(self.store, job, "本地处理", "local", {})
        execute(self.store, job, "本地处理", "local", expected_run=version)
        result = self.store.get(job)
        self.assertEqual(result["state"], "verified", result["progress"])
        self.chats.publish(self.cid, tid, result)
        self.chats.finish(self.cid, tid, "完成", "done")
        return result

    def compare(self, digest, rid=None):
        resp = self.client.post("/api/receipts/compare", json={"digest": digest, "review_id": rid})
        resp.raise_for_status()
        return resp.json()

    def decide(self, job, decision):
        item = self.client.post(
            f"/api/reviews/{job['run']}/decision",
            json={"decision": decision, "version": 1, "reason": "内部合成说明"},
        )
        item.raise_for_status()

    def test_known_changed_and_unknown_contents_are_distinguished(self):
        original = self.publish()
        matched = self.compare(original["digest"].upper())
        self.assertEqual(matched["outcome"], "released")
        self.assertEqual(matched["items"][0]["revision"], 1)
        changed = hashlib.sha256(b"changed").hexdigest()
        self.assertEqual(self.compare(changed)["outcome"], "unknown")
        self.assertEqual(self.compare(changed, original["run"])["outcome"], "different")
        self.assertEqual(
            self.client.post("/api/receipts/compare", json={"digest": "short"}).status_code, 422
        )
        self.assertEqual(self.client.get("/api/receipts/" + uuid.uuid4().hex).status_code, 404)
        self.assertEqual(len(self.store.list_jobs()), 1)

    def test_receipt_omits_source_data_and_review_reason_and_never_releases(self):
        original = self.publish()
        self.decide(original, "revoked")
        rid = original["run"]
        link = "/api/receipts/" + rid
        receipt = self.client.get(link)
        self.assertEqual(receipt.status_code, 200)
        public = receipt.json()
        self.assertEqual(public["核对时状态"], "已撤回")
        self.assertEqual(public["SHA-256"], original["digest"])
        self.assertEqual(public["字段统计"]["手机号 · 保留前三后四"], 1)
        for prohibited in (
            "合成私有文件",
            "测试私有业务指令",
            "内部合成说明",
            "13800000001",
            "13900001111",
            original["id"],
            rid,
            str(self.store.root),
        ):
            self.assertNotIn(prohibited, receipt.text)
        self.assertEqual(self.compare(original["digest"])["outcome"], "held")
        self.assertEqual(
            self.client.get("/api/jobs/" + original["id"] + "/download").status_code, 409
        )
        audit = self.client.get("/api/reviews").json()["events"]
        self.assertEqual([item["action"] for item in audit[:2]], ["compare", "receipt"])

    def test_matching_hash_on_two_revisions_never_guesses_approval(self):
        first = self.publish()
        with self.store.connection(True) as db:
            db.execute("UPDATE review_settings SET enabled=1")
        second = self.publish(first["id"])
        self.assertEqual(first["digest"], second["digest"])
        summary = self.compare(first["digest"])
        self.assertEqual((summary["outcome"], summary["count"]), ("ambiguous", 2))
        self.assertEqual(self.compare(first["digest"], first["run"])["outcome"], "released")
        self.assertEqual(self.compare(first["digest"], second["run"])["outcome"], "held")

    def test_changed_stored_output_is_not_reported_as_unchanged(self):
        j = self.publish()
        path = self.store.directory(j["id"]) / j["output"]
        path.write_bytes(b"unregistered")
        self.assertEqual(self.compare(j["digest"])["outcome"], "unavailable")
        self.assertEqual(self.client.get("/api/receipts/" + j["run"]).status_code, 409)
        self.assertEqual(self.client.get("/api/jobs/" + j["id"] + "/download").status_code, 409)

    def test_decision_change_while_comparing_rechecks_before_reply(self):
        j = self.publish()
        check = receipts._intact

        def changed(store, row):
            ok = check(store, row)
            self.decide(j, "revoked")
            return ok

        with patch.object(receipts, "_intact", side_effect=changed):
            result = self.client.post("/api/receipts/compare", json={"digest": j["digest"]})
            self.assertEqual(result.status_code, 409)
        self.assertEqual(self.compare(j["digest"])["outcome"], "held")

    def test_chat_result_omits_digests_file_paths_and_internal_identifiers(self):
        j = self.publish()
        with (self.store.directory(j["id"]) / j["output"]).open("rb") as inp:
            from backend.delivery.masking_service import create_job

            jid = create_job(self.store, "用户给出的核对副本.txt", inp, "standard")
        status = receipts.compare_source(self.store, jid)
        self.assertEqual(status["outcome"], "released")
        text = json.dumps(status, ensure_ascii=False)
        for value in (
            j["digest"],
            j["run"],
            j["id"],
            "合成私有文件",
            "用户给出的核对副本",
            "13900001111",
        ):
            self.assertNotIn(value, text)
        self.assertEqual(self.store.get(jid)["state"], "ready")
