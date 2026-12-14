import io
import json
import tempfile
import unittest
import uuid
from pathlib import Path

from backend.workspace.conversation_store import Conversations
from backend.delivery.version_tools import DeliveryTools
from backend.documents.field_rules import DEFAULT, InputError
from backend.delivery.masking_service import claim, create_job, execute
from backend.workspace.job_store import Store


class DeliveryHistory(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(temp.name)
        self.chats = Conversations(self.store)
        self.cid = uuid.uuid4().hex

    def document(self):
        policy = self.store.save_policy(
            None, "合成私有策略", DEFAULT | {"field:合成私有列": "redact"}, 0
        )
        content = "电话=13800000001\n合成私有列=合成私有值\n工单号=WO-1001"
        return create_job(self.store, "合成私有清单.txt", io.BytesIO(content.encode()), policy)

    def publish(self, jid, *, first=True, **changes):
        tid, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, "合成私有要求", "local")
        if first:
            self.chats.add_source(self.cid, tid, jid)
        claim(self.store, jid, "生成", "local", changes)
        execute(self.store, jid, "生成", "local")
        job = self.store.get(jid)
        self.assertEqual(job["state"], "verified", job["progress"])
        self.chats.publish(self.cid, tid, job)
        self.chats.finish(self.cid, tid, "合成私有回复", "done")
        return self.chats.get(self.cid)["turns"][-1]["artifacts"][0]["id"]

    def test_versions_are_read_only_and_hide_values_names_and_paths(self):
        job = self.document()
        first = self.publish(job)
        second = self.publish(job, first=False, choices={"电话": "redact"})
        other = self.document()
        self.publish(other)
        original = self.store.get(job)
        chat = self.chats.get(self.cid)
        tools = DeliveryTools(self.store, chat)
        refs = tools.catalog()
        self.assertEqual([d["ref"] for d in refs], ["D1", "D2", "D3"])
        self.assertEqual([d["revision"] for d in refs], [1, 2, 1])
        self.assertEqual([d["source"] for d in refs], ["F1", "F1", "F2"])
        self.assertEqual(tools.resolve("D1"), first)
        self.assertEqual(tools.resolve("D2"), second)
        comparison = tools.compare("D1", "D2")
        self.assertTrue(comparison["same_source"])
        self.assertFalse(tools.compare("D2", "D3")["same_source"])
        self.assertEqual(
            comparison["rule_changes"],
            {"phone": {"before": "phone_edges", "after": "redact"}},
        )
        info = comparison["second"]
        self.assertEqual(info["status"], "verified")
        self.assertTrue(info["downloadable"])
        self.assertEqual(info["policy_version"], 1)
        self.assertEqual(info["report"]["detected"]["phone"], 1)
        self.assertEqual(info["settings"]["overrides"], {"phone": "redact"})
        self.assertEqual(info["rules"]["custom_1"], "redact")
        rendered = json.dumps([refs, comparison], ensure_ascii=False)
        for private in ("私有", "13800000001", "WO-1001", str(self.store.root), first, second, job):
            self.assertNotIn(private, rendered)
        self.assertEqual(self.store.get(job), original)
        self.assertEqual(self.chats.get(self.cid), chat)

    def test_recheck_review_and_bytes_after_listing(self):
        job = self.document()
        oid = self.publish(job)
        tools = DeliveryTools(self.store, self.chats.get(self.cid))
        self.assertTrue(tools.inspect("D1")["downloadable"])
        row, path = self.chats.output(self.cid, oid)
        with self.store.connection(True) as db:
            db.execute("INSERT INTO output_reviews VALUES(?,?,0)", (row["digest"], "私有复核说明"))
        info = tools.inspect("D1")
        self.assertFalse(info["downloadable"])
        self.assertTrue(info["review_failed"])
        self.assertNotIn("私有", str(info))
        with self.assertRaises(InputError) as rejected:
            tools.resolve("D1")
        self.assertNotIn("私有", str(rejected.exception))
        with self.store.connection(True) as db:
            db.execute("DELETE FROM output_reviews WHERE digest=?", (row["digest"],))
        self.assertEqual(tools.resolve("D1"), oid)
        path.write_bytes(b"changed")
        self.assertEqual(tools.inspect("D1")["status"], "integrity_failed")
        with self.assertRaises(InputError):
            tools.resolve("D1")

    def test_legacy_metadata_and_missing_verification(self):
        job = self.document()
        oid = self.publish(job)
        tools = DeliveryTools(self.store, self.chats.get(self.cid))
        legacy = {
            "report": {"passed": True, "rows": 4, "note": "私有报告"},
            "policy": {"name": "私有规则", "rules": {"email": "email_domain"}},
            "settings": {"overrides": {"email": "redact"}, "message": "私有指令"},
        }
        with self.store.connection(True) as db:
            db.execute("UPDATE chat_outputs SET evidence=? WHERE id=?", (json.dumps(legacy), oid))
        info = tools.inspect("D1")
        self.assertTrue(info["downloadable"])
        self.assertEqual(info["rules"], {"email": "redact"})
        self.assertEqual(info["report"], {"passed": True, "rows": 4})
        self.assertNotIn("私有", str(info))
        with self.store.connection(True) as db:
            db.execute("UPDATE chat_outputs SET evidence='{}' WHERE id=?", (oid,))
        self.assertEqual(tools.inspect("D1")["status"], "unverified")
        with self.assertRaises(InputError):
            tools.resolve("D1")

    def test_cross_chat_stale_and_duplicate_references(self):
        jid = self.document()
        oid = self.publish(jid)
        chat = self.chats.get(self.cid)
        chat["turns"].append({"artifacts": chat["turns"][0]["artifacts"]})
        tools = DeliveryTools(self.store, chat)
        self.assertEqual(len(tools.catalog()), 1)
        for wrong in (oid, "F1", "D2", "D0", "../D1", None):
            with self.subTest(ref=wrong), self.assertRaises(InputError):
                tools.resolve(wrong)
        foreign = DeliveryTools(self.store, chat | {"id": uuid.uuid4().hex})
        self.assertFalse(foreign.inspect("D1")["downloadable"])
        with self.assertRaises(InputError):
            foreign.resolve("D1")
        with self.store.connection(True) as db:
            db.execute("UPDATE jobs SET state='deleting' WHERE id=?", (jid,))
        self.assertEqual(tools.inspect("D1")["status"], "unavailable")
        with self.assertRaises(InputError):
            tools.resolve("D1")
        self.assertEqual(DeliveryTools(self.store, {}).catalog(), [])

    def test_video_comparison_uses_published_scope_and_coverage(self):
        fixture = Path(__file__).resolve().parents[1] / "fixtures" / "service-clip.mp4"
        with fixture.open("rb") as source:
            jid = create_job(self.store, fixture.name, source, "standard", face=False, ocr=False)
        region = dict(x=0, y=0.5, w=1, h=0.5, start=1, end=2)
        self.publish(jid, regions=[region], window={"start": 1, "end": 2})
        self.publish(jid, first=False, regions=[region | {"start": 0}], window={})
        tools = DeliveryTools(self.store, self.chats.get(self.cid))
        result = tools.compare("D1", "D2")
        self.assertEqual(result["rule_changes"], {})
        self.assertEqual(result["first"]["settings"]["regions"], [region])
        self.assertEqual(result["setting_changes"]["window"]["before"], {"start": 1, "end": 2})
        self.assertEqual(result["report_changes"]["covered_frames"], {"before": 8, "after": 16})
        self.assertTrue(result["second"]["report"]["audio_removed"])
