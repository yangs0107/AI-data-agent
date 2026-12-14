"""Stable F, D and I identifiers across new messages, cleanup, restart and old workspaces."""

import io
import sqlite3
import tempfile
import unittest
import uuid

from fastapi.testclient import TestClient

from backend.workspace import conversation_store as conversations
from backend.agent import file_instructions as directives
from backend.inspection import hit_locations as findings
from backend.workspace import file_references as references
from backend.inspection import value_matching
from backend.agent.orchestrator import import_source
from backend.delivery.version_tools import DeliveryTools
from backend.documents.field_rules import InputError
from backend.inspection.inspection_report import inspection_summary
from backend.delivery.masking_service import Work, claim, execute
from backend.gateway.http_server import make_app


class References(unittest.TestCase):
    def setUp(self):
        self.app = make_app(self.enterContext(tempfile.TemporaryDirectory()))
        self.c = self.enterContext(TestClient(self.app))
        self.chats = self.app.state.chats
        self.store = self.app.state.store
        self.cid = uuid.uuid4().hex

    def make_record(self):
        cid = self.cid
        tid, _ = self.chats.reserve(cid, uuid.uuid4().hex, "检查文档与交付", "sdk")
        jid = import_source(
            self.chats, cid, tid, "file.txt", io.BytesIO("手机=13800000001".encode())
        )
        self.chats.plan(tid, "process", [{"job": jid, "action": "process"}])
        work = Work(self.store, self.store.get(jid))
        work.read_only = True
        work.observer = lambda *args: None
        work.call("inspect_asset", work.inspect)
        for _ in range(2):
            self.chats.inspection(tid, jid, work.readings, findings.collect(work))
        claim(self.store, jid, "生成", "local", {})
        execute(self.store, jid, "生成", "local")
        self.chats.publish(cid, tid, self.store.get(jid))
        self.chats.finish(cid, tid, "已完成", "done")
        return tid, jid, self.chats.get(cid)["turns"][-1]["artifacts"][0]["id"]

    def test_delete_first_does_not_reindex_later_files_or_overwrite_old_report_numbers(self):
        first, j1, d1 = self.make_record()
        second, j2, d2 = self.make_record()
        self.c.delete("/api/jobs/" + j1).raise_for_status()
        self.chats = conversations.Conversations(self.store)
        third, j3, d3 = self.make_record()
        view = self.chats.get(self.cid)
        self.assertEqual(references.sources(view["sources"]), {"F2": j2, "F3": j3})
        self.assertEqual(view["next_source_number"], 4)
        self.assertEqual([t.get("report_ref") for t in view["turns"]], [None, "I2", "I3"])
        self.assertEqual(inspection_summary(self.store, self.cid, second)["items"][0]["ref"], "F2")
        self.assertEqual(inspection_summary(self.store, self.cid, third)["items"][0]["ref"], "F3")
        record = DeliveryTools(self.store, view)
        self.assertEqual([r["ref"] for r in record.catalog()], ["D2", "D3"])
        self.assertEqual(record.ref_for(d2), "D2")
        self.assertEqual(record.resolve("D3"), d3)
        with self.assertRaises(InputError):
            record.resolve("D1")
        with self.assertRaises(InputError):
            record.ref_for(d1)
        with self.assertRaises(InputError):
            directives.check_version_target("按附件 F1 第 1 版", view, j2)
        directives.check_version_target("按附件 F2 第 1 版", view, j2)
        with self.store.connection() as db:
            self.assertEqual(value_matching.source_refs(db, self.cid), {j2: "F2", j3: "F3"})
        self.assertEqual(
            self.c.get(f"/api/chats/{self.cid}/turns/{first}/inspection.xlsx").status_code, 422
        )

    def test_history_reuse_keeps_the_original_delivery_and_inspection_number(self):
        old, _, oid = self.make_record()
        t, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, "取回", "sdk")
        self.chats.reuse(self.cid, t, [oid])
        self.chats.link_reports(self.cid, t, [old])
        self.chats.finish(self.cid, t, "取回完毕", "done")
        view = self.chats.get(self.cid)
        last = view["turns"][-1]
        self.assertEqual(last["artifacts"][0]["ref"], "D1")
        self.assertEqual(last["reports"][0]["ref"], "I1")
        self.assertEqual(len(DeliveryTools(self.store, view).catalog()), 1)
        chat = self.cid
        self.cid = uuid.uuid4().hex
        self.make_record()
        self.assertEqual(self.chats.get(self.cid)["sources"][0]["ref"], "F1")
        self.assertEqual(self.chats.get(chat)["next_source_number"], 2)

    def test_rollback_does_not_consume_or_publish_a_reference(self):
        tid, jid, _ = self.make_record()
        with self.assertRaisesRegex(ValueError, "abort"), self.store.connection(True) as db:
            db.execute("INSERT INTO chat_sources VALUES(?,?,?)", (self.cid, "unused", tid))
            raise ValueError("abort")
        with self.store.connection() as db:
            labels = references.by_kind(db, self.cid)
        self.assertEqual(labels["F"], {jid: "F1"})
        self.assertEqual(len(labels["I"]), 1)
        self.make_record()
        self.assertEqual(self.chats.get(self.cid)["sources"][-1]["ref"], "F2")

    def test_pre_reference_workspace_backfill_preserves_previous_visible_order(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript(
            "CREATE TABLE jobs(id TEXT PRIMARY KEY,state TEXT);" + conversations.SCHEMA
        )
        for i in ("e", "z", "a", "b"):
            if i != "z":
                db.execute("INSERT INTO jobs VALUES(?,'ready')", (i,))
            db.execute("INSERT INTO chat_sources VALUES('c',?,?)", (i, i))
            db.execute(
                "INSERT INTO chat_turns(id,chat,client_key,created,mode,question,state) VALUES(?,'c',?,0,'sdk','','done')",
                (i, i),
            )
            db.execute("INSERT INTO chat_outputs VALUES(?,'c',?,?,1,'','','','','')", (i, i, i))
            db.execute("INSERT INTO chat_inspections VALUES(?,?,'[]')", (i, i))
        for _ in range(2):
            db.executescript(references.SCHEMA)
            labels = references.by_kind(db, "c")
            for kind in ("F", "D", "I"):
                self.assertEqual(labels[kind], {v: kind + str(n) for n, v in enumerate("eab", 1)})

    def test_user_number_checks_ignore_excel_coordinates_and_file_extensions(self):
        for text in ("只处理F1", "F1手机号全部遮挡", "请取回附件 f1", "沿用附件 F1 的规则"):
            with self.subTest(text=text), self.assertRaises(InputError):
                references.validate(text, "F", {"F1", "F2"}, ["F2"])
        with self.assertRaises(InputError):
            references.validate("把D1给我", "D", {"D2"}, ["D2"])
        self.assertEqual(references.specified("工作表中的 F2、D4、I1 单元格", "D"), set())
        self.assertEqual(references.specified("请检查附件 F2 工作表中的 F3 单元格", "F"), {"F2"})
        self.assertEqual(references.specified("请查找 f1.csv", "F"), set())
        references.validate("排除F2，其余处理", "F", {"F1", "F2"}, ["F1"])

    def test_explicit_lists_are_complete_but_single_source_lookups_are_partial(self):
        files = {"F1", "F2", "F3"}
        text = "只处理 F1 和 F2。"
        for targets in (["F3"], ["F1"], ["F1", "F3"], list(files)):
            with self.subTest(targets=targets), self.assertRaises(InputError):
                references.validate(text, "F", files, targets)
        references.validate(text, "F", files, ["F2", "F1"])
        references.validate(text, "F", files, ["F2"], partial=True)
        with self.assertRaises(InputError):
            references.validate(text, "F", files, ["F3"], partial=True)
        with self.assertRaises(InputError):
            references.validate("排除F2，其余处理", "F", files, ["F1", "F2"])
        references.validate("仅处理 F1 以及 F2，跳过 F3", "F", files, ["F1", "F2"])
        references.validate("除 F1、F2 外都处理", "F", files, ["F3"])
        references.validate("F1 和 F2 除外", "F", files, ["F3"])
        references.validate("检查附件 F1 和 F2 的工作表中的 F3 单元格", "F", files, ["F1", "F2"])
