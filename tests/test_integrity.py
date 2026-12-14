"""Lifecycle checks for source binding, idempotent execution and post-verification changes."""

import hashlib
import io
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.documents.field_rules import InputError
from backend.intake.attachment_intake import receive_sources
from backend.delivery.masking_service import Work, claim, create_job, execute
from backend.gateway.http_server import make_app


class IntegrityTests(unittest.TestCase):
    def setUp(self):
        app = make_app(self.enterContext(tempfile.TemporaryDirectory()))
        self.c = self.enterContext(TestClient(app))
        self.store = app.state.store
        self.chat = app.state.chats
        self.origin = b"phone=13800000001"
        self.jid = create_job(self.store, "check.txt", io.BytesIO(self.origin), "standard")
        self.root = self.store.directory(self.jid)
        self.file = self.root / "source.txt"
        self.url = "/api/jobs/" + self.jid

    def begin(self):
        return claim(self.store, self.jid, "测试", "local", {})

    def run_copy(self, version):
        execute(self.store, self.jid, "测试", "local", expected_run=version)

    def test_changed_source_of_same_length_cannot_be_reused_or_erase_last_good_copy(self):
        self.run_copy(self.begin())
        original = self.store.get(self.jid)
        self.assertEqual(original["meta"]["source_digest"], hashlib.sha256(self.origin).hexdigest())
        self.file.write_bytes(b"phone=13900000002")
        self.assertEqual(self.c.post(self.url + "/execute", json={}).status_code, 409)
        self.assertEqual(original, self.store.get(self.jid))
        self.assertEqual(self.c.get(self.url + "/download").content, b"phone=138****0001")
        with self.assertRaisesRegex(InputError, "摘要"):
            Work(self.store, original)
        cid = uuid.uuid4().hex
        tid, _ = self.chat.reserve(cid, uuid.uuid4().hex, "引用", "sdk")
        with self.assertRaisesRegex(InputError, "原件"):
            receive_sources(self.store, cid, tid, existing=[self.jid])
        self.assertEqual(self.chat.get(cid)["sources"], [])
        self.assertEqual(len(self.store.list_jobs()), 1)

    def test_change_after_verification_is_not_registered_and_candidate_is_cleaned(self):
        original = Work.verify
        for which in ("source", "candidate"):
            with self.subTest(which=which):
                self.file.write_bytes(self.origin)
                version = self.begin()

                def changed(work):
                    result = original(work)
                    self.assertTrue(work.report["passed"])
                    (work.source if which == "source" else work.target).write_bytes(
                        b"phone=13900000002"
                    )
                    return result

                with patch.object(Work, "verify", new=changed):
                    self.run_copy(version)
                job = self.store.get(self.jid)
                self.assertEqual(job["state"], "failed")
                self.assertFalse(job["output"] or job["digest"])
                self.assertNotIn("13900000002", job["progress"])
                self.assertFalse(list(self.root.glob("output-*")))
                self.assertEqual(self.c.get(self.url + "/download").status_code, 409)
                with self.store.connection() as db:
                    self.assertEqual(
                        db.execute("SELECT count(*) FROM delivery_reviews").fetchone()[0], 0
                    )

    def test_duplicate_queue_call_is_a_noop_even_while_first_runs(self):
        version = self.begin()
        started = threading.Event()
        release = threading.Event()
        generate = Work.generate
        counter = []

        def blocked(work):
            counter.append(work.run)
            started.set()
            release.wait(6)
            return generate(work)

        with patch.object(Work, "generate", new=blocked), ThreadPoolExecutor(2) as pool:
            future = pool.submit(self.run_copy, version)
            try:
                self.assertTrue(started.wait(2))
                pool.submit(self.run_copy, version).result(timeout=2)
            finally:
                release.set()
            future.result(timeout=4)
        self.assertEqual(counter, [version])
        prior = self.store.get(self.jid)
        self.assertEqual(prior["state"], "verified")
        self.run_copy(version)
        self.assertEqual(self.store.get(self.jid), prior)
        next_version = self.begin()
        self.run_copy(version)
        self.assertEqual(self.store.get(self.jid)["state"], "running")
        self.run_copy(next_version)
        self.assertEqual(self.store.get(self.jid)["state"], "verified")
        self.assertEqual((self.root / prior["output"]).read_bytes(), b"phone=138****0001")

    def test_legacy_metadata_without_digest_remains_readable(self):
        with self.store.connection(True) as c:
            c.execute(
                "UPDATE jobs SET meta=json_remove(meta,'$.source_digest') WHERE id=?", (self.jid,)
            )
        self.run_copy(self.begin())
        self.assertEqual(self.c.get(self.url + "/download").content, b"phone=138****0001")
