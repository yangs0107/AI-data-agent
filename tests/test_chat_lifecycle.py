"""Exercise chat retention against fresh and pre-archive workspaces, entirely offline."""

import io
import sqlite3
import tempfile
import unittest
import uuid
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.agent.orchestrator import import_source
from backend.delivery.masking_service import claim, execute
from backend.gateway.http_server import make_app
from backend.gateway.model_gateway import Profile
from backend.rules import attachment_terms


QUESTION = "青禾演练只处理清单"
ANSWER = "远山演练交付完成"
SOURCE = b"phone=13800000001"
MASKED = b"phone=138****0001"


class ChatLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.server = self.enterContext(ExitStack())
        self.cid = uuid.uuid4().hex
        self.url = f"/api/chats/{self.cid}"
        self.restart()

    def restart(self):
        self.server.close()
        app = make_app(self.root)
        self.client = self.server.enter_context(TestClient(app))
        self.chats = app.state.chats
        self.store = app.state.store
        self.pool = app.state.pool

    def get(self, url):
        response = self.client.get(url)
        response.raise_for_status()
        return response.json()

    def search(self, query, *, archived=False):
        body = {"query": query}
        if archived:
            body["archived"] = True
        response = self.client.post("/api/history/search", json=body)
        response.raise_for_status()
        return [hit["id"] for hit in response.json()["items"]]

    def archive(self, value=True):
        self.client.patch(self.url, json={"archived": value}).raise_for_status()

    def blocked_send(self, statuses):
        with patch.object(Profile, "ensure_ready"), patch.object(self.pool, "submit") as submit:
            response = self.client.post(
                self.url + "/turns",
                data={"client_key": uuid.uuid4().hex, "text": "继续处理"},
            )
            self.assertIn(response.status_code, statuses, response.text)
            submit.assert_not_called()

    def publish(self, existing=None):
        tid, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, QUESTION, "local")
        jid = existing or import_source(
            self.chats, self.cid, tid, "合成售后清单.txt", io.BytesIO(SOURCE)
        )
        step = {"job": jid, "action": "process", "directives": QUESTION}
        self.chats.plan(tid, "process", [step])
        changes = {"choices": {"phone": "redact"}} if existing else {}
        run = claim(self.store, jid, QUESTION, "local", changes)
        self.chats.bind_run(tid, jid, run)
        execute(self.store, jid, QUESTION, "local")
        job = self.store.get(jid)
        self.assertEqual(job["state"], "verified", job["progress"])
        self.chats.publish(self.cid, tid, job)
        self.chats.update_item(tid, jid, "verified", "已核验")
        self.chats.finish(self.cid, tid, ANSWER, "done")
        return self.get(self.url)["turns"][-1]["artifacts"][0]

    def test_upgrade_preserves_pre_archive_history(self):
        self.server.close()
        self.root = self.root / "旧版"
        self.root.mkdir()
        with closing(sqlite3.connect(self.root / "workbench.db")) as db:
            db.executescript("""
                CREATE TABLE chats(id TEXT PRIMARY KEY, title TEXT NOT NULL,
                    created REAL NOT NULL, updated REAL NOT NULL);
                CREATE TABLE chat_turns(id TEXT PRIMARY KEY, chat TEXT NOT NULL,
                    client_key TEXT NOT NULL, created REAL NOT NULL, mode TEXT NOT NULL,
                    question TEXT NOT NULL, state TEXT NOT NULL, answer TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT '[]', UNIQUE(chat,client_key));
            """)
            db.execute("INSERT INTO chats VALUES(?,?,1,2)", (self.cid, QUESTION))
            db.execute(
                "INSERT INTO chat_turns VALUES(?,?,?,1,'local',?,'answered',?,'[]')",
                (uuid.uuid4().hex, self.cid, uuid.uuid4().hex, QUESTION, ANSWER),
            )
            db.commit()
        self.restart()
        self.assertEqual([c["id"] for c in self.get("/api/chats")], [self.cid])
        self.assertEqual(self.get("/api/chats?archived=true"), [])
        self.archive()
        self.restart()
        self.assertEqual(self.get("/api/chats"), [])
        self.assertEqual(self.get(self.url)["turns"][0]["answer"], ANSWER)
        self.assertEqual(self.search(QUESTION, archived=True), [self.cid])
        self.archive(False)
        self.assertEqual(self.search(ANSWER), [self.cid])

    def test_archive_is_read_only_searchable_and_restorable(self):
        item = self.publish()
        before = self.get(self.url)
        self.archive()
        self.assertEqual(self.get("/api/chats"), [])
        self.assertEqual([c["id"] for c in self.get("/api/chats?archived=true")], [self.cid])
        for query in (QUESTION, ANSWER, "合成售后清单"):
            self.assertEqual(self.search(query), [])
            self.assertEqual(self.search(query, archived=True), [self.cid])
        self.blocked_send({409})
        download = f"{self.url}/outputs/{item['id']}/download"
        self.assertEqual(self.client.get(download).content, MASKED)
        self.archive(False)
        self.assertEqual(self.get(self.url)["turns"], before["turns"])
        self.assertEqual(self.get(self.url)["sources"], before["sources"])
        self.assertEqual(self.search(ANSWER, archived=True), [])
        self.assertEqual(self.search(QUESTION), [self.cid])
        tid, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, "继续检查", "local")
        self.chats.finish(self.cid, tid, "已继续", "answered")
        self.assertEqual(len(self.get(self.url)["turns"]), 2)

    def test_active_turn_must_stop_before_archive_or_delete(self):
        tid, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, QUESTION, "local")
        self.assertEqual(self.client.patch(self.url, json={"archived": True}).status_code, 409)
        self.assertEqual(self.client.delete(self.url).status_code, 409)
        self.assertEqual(self.get(self.url)["turns"][0]["state"], "running")
        self.client.post(f"{self.url}/turns/{tid}/cancel").raise_for_status()
        self.archive()
        self.assertEqual(self.get(self.url)["turns"][0]["state"], "cancelled")

    def test_delete_removes_context_but_preserves_sources_and_all_versions(self):
        first = self.publish()
        jid = first["job"]
        self.publish(existing=jid)
        tid, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, "补充要求", "local")
        attachment_terms.save(self.store, self.cid, tid, ["蓝柏临时加遮词"])
        self.chats.event(tid, "inspect_asset", "隐墨演练工具记录")
        self.chats.finish(self.cid, tid, ANSWER, "answered")
        other = uuid.uuid4().hex
        other_tid, _ = self.chats.reserve(other, uuid.uuid4().hex, "另一份记录", "local")
        copy = import_source(
            self.chats, other, other_tid, "合成售后清单.txt", io.BytesIO(SOURCE), origin=jid
        )
        self.chats.finish(other, other_tid, "留存", "answered")
        self.assertIn(QUESTION, str(self.store.get(jid)["messages"]))
        self.archive()
        self.client.delete(self.url).raise_for_status()
        self.restart()
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.blocked_send({404, 409})
        self.assertEqual(self.search(QUESTION), [])
        self.assertEqual(self.search(QUESTION, archived=True), [])
        self.assertEqual(self.get("/api/chats?archived=true"), [])
        with self.store.connection() as db:
            persisted = "\n".join(db.iterdump())
            for value in (QUESTION, ANSWER, "蓝柏临时加遮词", "隐墨演练工具记录"):
                self.assertNotIn(value, persisted)
        self.assertEqual(self.get(f"/api/chats/{other}")["sources"][0]["id"], copy)
        self.assertEqual(self.search("另一份记录"), [other])
        self.assertEqual((self.store.directory(jid) / "source.txt").read_bytes(), SOURCE)
        portal = self.get("/api/portal")
        self.assertEqual([f["id"] for f in portal["files"]], [jid])
        outputs = {o["revision"]: o for o in portal["outputs"]}
        self.assertEqual(set(outputs), {1, 2})
        for revision, payload in ((1, MASKED), (2, b"phone=***")):
            row = outputs[revision]
            self.assertEqual(row["source_id"], jid)
            self.assertFalse(row.get("chat"))
            self.assertEqual(self.client.get(row["url"]).content, payload)
        self.assertEqual(
            self.client.get(f"{self.url}/outputs/{first['id']}/download").status_code, 404
        )

    def test_delete_keeps_pending_review_enforceable(self):
        settings = self.get("/api/reviews")["settings"]
        self.client.put(
            "/api/reviews/settings", json=settings | {"enabled": True}
        ).raise_for_status()
        artifact = self.publish()
        self.assertEqual(artifact["review_state"], "pending")
        self.client.delete(self.url).raise_for_status()
        item = self.get("/api/reviews")["items"][0]
        self.assertEqual(item["id"], artifact["review_id"])
        self.assertEqual(item["revision"], 1)
        self.assertFalse(item.get("chat"))
        self.assertEqual(self.client.get(item["preview_url"]).content, MASKED)
        review = f"/api/reviews/{item['id']}"
        self.assertEqual(self.client.get(review + "/download").status_code, 409)
        self.assertFalse(self.get("/api/portal")["outputs"])
        for decision, expected in (("approved", 200), ("revoked", 409)):
            current = self.get("/api/reviews")["items"][0]
            self.client.post(
                review + "/decision",
                json={"version": current["version"], "decision": decision, "reason": "演练复核"},
            ).raise_for_status()
            self.assertEqual(self.client.get(review + "/download").status_code, expected)
            self.assertEqual(bool(self.get("/api/portal")["outputs"]), expected == 200)

    def test_delete_clears_automation_reply_without_rearming_a_fired_schedule(self):
        tid, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, QUESTION, "local")
        self.chats.finish(self.cid, tid, ANSWER, "done")
        task = uuid.uuid4().hex
        with self.store.connection(True) as db:
            db.execute(
                """INSERT INTO automations(id,name,prompt,trigger,kind,source,provider,due,enabled,created)
                   VALUES(?, '单次演练', '只检查', 'once', 'document', 'sample:document', '', 1, 0, 1)""",
                (task,),
            )
            db.execute(
                """INSERT INTO automation_runs(id,task,event,source,state,chat,turn,note,created)
                   VALUES(?, ?, 'schedule', 'sample:document', 'done', ?, ?, ?, 2)""",
                (uuid.uuid4().hex, task, self.cid, tid, ANSWER),
            )
        self.client.delete(self.url).raise_for_status()
        item = next(row for row in self.get("/api/automations") if row["id"] == task)
        self.assertTrue(item["fired"])
        self.assertEqual(item["completed"], 1)
        self.assertNotIn(ANSWER, str(item))
        self.assertNotIn(self.cid, str(item))
        self.assertNotIn(tid, str(item))
        response = self.client.put(f"/api/automations/{task}/enabled", json={"enabled": True})
        self.assertEqual(response.status_code, 409)
