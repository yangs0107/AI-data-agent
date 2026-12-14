"""Project requirements apply to fresh executions, never retroactively to historical releases."""

import tempfile
import unittest
import uuid
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.rules import project_rules
from backend.delivery.version_tools import DeliveryTools
from backend.intake.attachment_intake import receive_sources
from backend.workspace.file_library import WorkspaceIndex
from backend.delivery.masking_service import Work, claim, execute
from backend.workspace.job_store import Conflict
from backend.gateway.http_server import make_app


class ProjectRulesTests(unittest.TestCase):
    def setUp(self):
        app = make_app(self.enterContext(tempfile.TemporaryDirectory()))
        self.c = self.enterContext(TestClient(app))
        self.chats = app.state.chats
        self.store = app.state.store
        self.project = self.c.post("/api/projects", json={"name": "供应商外发"}).json()["id"]
        self.url = "/api/projects/" + self.project + "/requirements"
        self.source = self.c.post("/api/samples/document").json()["id"]
        self.assign([self.source], self.project)

    def assign(self, ids, project):
        self.c.post(
            "/api/projects/assign", json={"ids": ids, "project": project}
        ).raise_for_status()

    def save(self, version=0, redact=("phone", "email"), review=True):
        return self.c.put(
            self.url, json={"version": version, "redact": redact, "require_review": review}
        )

    def process(self, jid):
        run = claim(self.store, jid, "外发", "local", {})
        execute(self.store, jid, "外发", "local", expected_run=run)
        job = self.store.get(jid)
        self.assertEqual(job["state"], "verified", job["progress"])
        return job

    def test_updates_are_versioned_and_never_downgrade_workspace_review(self):
        self.assertEqual(self.c.get(self.url).json()["current"]["version"], 0)
        first = self.save().json()
        self.assertEqual(first["current"]["version"], 1)
        self.assertEqual(self.save().status_code, 409)
        self.assertEqual(self.save(1, ("email", "phone")).json(), first)
        self.assertEqual(self.save(1, ("unknown",)).status_code, 422)
        second = self.save(1, (), False).json()
        self.assertEqual([v["version"] for v in second["history"]], [2, 1])
        with self.store.connection(True) as db:
            db.execute("UPDATE review_settings SET enabled=1")
        self.process(self.source)
        self.assertEqual(self.c.get("/api/reviews").json()["items"][0]["state"], "pending")

    def test_library_copy_obeys_original_project_and_correctly_reports_its_actual_methods(self):
        self.save().raise_for_status()
        overview = WorkspaceIndex(self.store).overview()
        self.assertTrue(overview["projects"][0]["requirements"]["requires_human_review"])
        public = self.c.get("/api/jobs/" + self.source).json()["fields"]
        self.assertTrue(next(f["required"] for f in public if f["kind"] == "phone"))
        cid = uuid.uuid4().hex
        tid, _ = self.chats.reserve(cid, uuid.uuid4().hex, "已授权生成", "local")
        copy = receive_sources(self.store, cid, tid, existing=[self.source])[0]
        job = self.process(copy)
        self.chats.publish(cid, tid, job)
        self.chats.finish(cid, tid, "完成", "done")
        item = self.c.get("/api/reviews").json()["items"][0]
        self.assertEqual(item["state"], "pending")
        self.assertEqual(item["methods"]["手机号"], "全部遮挡")
        checked = DeliveryTools(self.store, self.chats.get(cid)).inspect("D1")
        self.assertEqual(checked["rules"]["phone"], "redact")
        self.assertFalse(checked["downloadable"])
        self.assertEqual(self.c.get("/api/jobs/" + copy + "/download").status_code, 409)
        content = self.c.get(item["preview_url"]).content
        self.assertNotIn(b"138****0001", content)
        self.assertNotIn(b"example.test", content)
        self.assertIn(b"13900001111", content)
        self.save(1, (), False).raise_for_status()
        self.assertEqual(self.c.get("/api/jobs/" + copy + "/download").status_code, 409)
        self.c.post(
            f"/api/reviews/{item['id']}/decision",
            json={"decision": "approved", "version": item["version"]},
        ).raise_for_status()
        self.assertEqual(self.c.get("/api/jobs/" + copy + "/download").content, content)
        next_job = self.process(copy)
        self.assertEqual(next_job["report"]["project_requirements"]["version"], 2)
        self.assertIn(b"138****0001", self.c.get("/api/jobs/" + copy + "/download").content)

    def test_plain_and_column_rules_cannot_weaken_a_project_limit(self):
        self.save().raise_for_status()
        response = self.c.post(
            "/api/jobs/" + self.source + "/execute", json={"choices": {"手机号": "phone_edges"}}
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn("项目要求", response.text)
        self.assertEqual(self.store.get(self.source)["run"], "")
        scoped = project_rules.current_job(self.store, self.store.get(self.source))
        scoped["config"]["overrides"] = {"field:手机号": "phone_edges"}
        work = Work(self.store, scoped)
        self.assertEqual(work.rules["field:手机号"], "redact")
        self.assertEqual(work.rules["phone"], "redact")

    def test_change_between_verification_and_registration_blocks_delivery(self):
        self.save().raise_for_status()
        before = Work.verify

        def update_during_run(work):
            result = before(work)
            self.save(1, ("bank",), False).raise_for_status()
            return result

        run = claim(self.store, self.source, "执行", "local", {})
        with patch.object(Work, "verify", new=update_during_run):
            execute(self.store, self.source, "执行", "local", expected_run=run)
        result = self.store.get(self.source)
        self.assertEqual(result["state"], "failed")
        self.assertIn("项目要求发生变化", result["progress"])
        self.assertFalse(self.c.get("/api/reviews").json()["items"])
        self.assertFalse(list(self.store.directory(self.source).glob("output-*")))

    def test_project_review_includes_images_and_does_not_change_other_sources(self):
        self.save().raise_for_status()
        image = self.c.post("/api/samples/image?ocr=true").json()["id"]
        unrelated = self.c.post("/api/samples/document").json()["id"]
        self.assign([image], self.project)
        self.process(unrelated)
        self.process(image)
        self.assertEqual(self.c.get("/api/jobs/" + image + "/download").status_code, 409)
        self.assertIn(b"138****0001", self.c.get("/api/jobs/" + unrelated + "/download").content)

    def test_a_change_after_library_query_blocks_the_stale_scope(self):
        index = WorkspaceIndex(self.store)
        result = index.search(project="供应商外发", state="ready")
        self.assertEqual(result["matched"], 1)
        bound = index.selections["L1"]
        cid = uuid.uuid4().hex
        tid, _ = self.chats.reserve(cid, uuid.uuid4().hex, "按项目处理", "local")
        self.assign([self.source], "")
        with self.assertRaisesRegex(Conflict, "重新查询文件库"):
            receive_sources(self.store, cid, tid, existing=[self.source], selections=[bound])
        self.assertEqual(self.chats.get(cid)["sources"], [])
        self.assertEqual(len(self.store.list_jobs()), 1)

    def test_claim_rechecks_status_and_requirements_even_after_copy_was_attached(self):
        index = WorkspaceIndex(self.store)
        index.search(project="供应商外发", state="ready")
        bound = index.selections["L1"]
        cid = uuid.uuid4().hex
        tid, _ = self.chats.reserve(cid, uuid.uuid4().hex, "按项目处理", "local")
        copy = receive_sources(self.store, cid, tid, existing=[self.source], selections=[bound])[0]
        self.save().raise_for_status()
        with self.assertRaisesRegex(Conflict, "旧清单"):
            claim(self.store, copy, "处理", "local", {}, selection=bound)
        self.assertEqual(self.store.get(copy)["run"], "")
        current = WorkspaceIndex(self.store)
        current.search(project="供应商外发", state="ready")
        self.process(self.source)
        with self.assertRaisesRegex(Conflict, "旧清单"):
            claim(self.store, copy, "处理", "local", {}, selection=current.selections["L1"])
        self.assertEqual(self.store.get(copy)["run"], "")
