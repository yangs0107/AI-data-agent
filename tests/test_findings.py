"""Finding positions use real parser coordinates. No raw labels, paths or source values."""

import csv
import io
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from backend.inspection import hit_locations as findings
from backend.inspection import content_inspection as inspection
from backend.agent.orchestrator import import_source
from backend.documents.field_rules import InputError
from backend.inspection.inspection_report import inspection_summary
from backend.delivery.masking_service import Work
from backend.gateway.http_server import BASE, make_app


class FindingLocations(unittest.TestCase):
    def setUp(self):
        self.app = make_app(self.enterContext(tempfile.TemporaryDirectory()))
        self.client = self.enterContext(TestClient(self.app))
        self.chats = self.app.state.chats
        self.cid = uuid.uuid4().hex
        self.tid, _ = self.chats.reserve(
            self.cid, uuid.uuid4().hex, "检查合成文档", "sdk", inspect_only=True
        )
        self.route = f"/api/chats/{self.cid}/turns/{self.tid}"

    def work(self, name, content=None):
        if content is None:
            content = (BASE / "fixtures" / name).read_bytes()
        if isinstance(content, str):
            content = content.encode()
        jid = import_source(self.chats, self.cid, self.tid, "未公开" + name, io.BytesIO(content))
        work = Work(self.chats.store, self.chats.store.get(jid))
        work.observer = lambda *args: None
        work.read_only = True
        return work

    def read(self, work):
        self.assertIsNone(findings.collect(work))
        work.call("inspect_asset", work.inspect)
        data = findings.collect(work)
        total = sum(work.doc.fields().values()) + sum(work.doc.private_hits.values())
        self.assertIs(findings.collect(work), data)
        self.assertEqual(data.summary["total"], total)
        self.assertNotIn("未公开", json.dumps(data.page(), ensure_ascii=False))
        return data

    def save(self, work, idx):
        self.chats.plan(self.tid, "inspect", [{"action": "inspect", "job": work.jid}])
        self.chats.inspection(self.tid, work.jid, work.readings, idx)
        self.chats.update_item(self.tid, work.jid, "answered", "已检查")
        self.chats.finish(self.cid, self.tid, "已取证", "answered")
        return self.route + "/jobs/" + work.jid + "/locations"

    def test_coordinates_fit_original_structure_for_all_business_files(self):
        excel = self.read(self.work("service-contacts.xlsx"))
        self.assertEqual(excel.page("phone")["items"][0]["where"], "表 1 · C3")
        self.assertEqual(excel.page("手机")["items"][-1]["where"], "表 2 · B2（隐藏表）")
        self.assertEqual(excel.page("手机号")["locations"], 9)
        self.assertEqual(excel.page("邮箱")["locations"], 8)
        word = self.read(self.work("service-record.docx"))
        self.assertEqual(word.page("邮箱")["items"][-1]["where"], "节 1 页眉 · 段 1")
        self.assertIn("正文", word.page("phone")["items"][0]["where"])
        pdf = self.read(self.work("service-record.pdf"))
        self.assertEqual(pdf.page("email")["items"][0]["where"], "第 1 页")
        ppt = self.read(self.work("service-brief.pptx"))
        self.assertEqual(ppt.page("手机号")["category_count"], 4)
        self.assertIn("行 2 列 3", ppt.page("手机号")["items"][1]["where"])

    def test_plain_text_preserves_blank_lines_and_json_counts_escaped_values_once(self):
        a = self.read(self.work("a.txt", " \r\n\r\n 联系人 = 合成甲\r\n  电话=13800000001\r\n"))
        self.assertEqual(a.page("name")["items"][0]["where"], "第 3 行 · 第 8 列")
        self.assertEqual(a.page("phone")["items"][0]["where"], "第 4 行 · 第 6 列")
        b = self.read(self.work("b.txt", "演练\n第二行的值 13800000001\n"))
        self.assertEqual(b.page("phone")["items"][0]["where"], "第 2 行 · 第 7 列")
        c = self.read(
            self.work("c.json", '{"rows":[\n{"name":"合成\\u7532","phone":13800000001}\n]}')
        )
        self.assertEqual(c.page("name")["items"][0]["where"], "第 2 行 · 第 9 列")
        d = self.read(self.work("d.jsonl", '{"name":"合成甲"}\n\n{"name":"合成乙"}'))
        self.assertIn("第 3 行", d.page("name")["items"][1]["where"])

    def test_access_windows_category_filtering_and_csv_export(self):
        text = "私有字段,电话,工单号\n" + "".join(
            f"合成甲,13800000001,WO-{i:05}\n" for i in range(41)
        )
        work = self.work("a.csv", text)
        idx = self.read(work)
        url = self.save(work, idx)
        response = self.client.get(url, params={"category": "手机"}).json()
        self.assertEqual(response["next_offset"], 20)
        self.assertEqual(response["locations"], 41)
        self.assertEqual(response["items"][0]["where"], "B2")
        self.assertEqual(response["items"][19]["where"], "B21")
        last = self.client.get(url, params={"category": "手机号", "offset": 40}).json()
        self.assertEqual(last["items"][0]["where"], "B42")
        self.assertIsNone(last["next_offset"])
        self.assertEqual(last["previous_offset"], 20)
        for args in ({"offset": -1}, {"category": "私有字段"}):
            self.assertEqual(self.client.get(url, params=args).status_code, 422)
        download = self.client.get(url + ".csv", params={"category": "phone"})
        data = download.content.decode("utf-8-sig")
        self.assertEqual(len(list(csv.reader(io.StringIO(data)))), 42)
        self.assertNotIn("工单号", data)
        for token in ("私有字段", "13800000001", "WO-", "未公开", "合成甲"):
            self.assertNotIn(token, data + json.dumps(response, ensure_ascii=False))
        summary = inspection_summary(self.chats.store, self.cid, self.tid)["items"][0]
        self.assertEqual(len(summary["positions"]), 10)
        chat = self.chats.get(self.cid)["turns"][0]
        self.assertNotIn('"B42"', json.dumps(chat["work_items"]))
        self.assertTrue(
            any(
                item["tool"] == "document_locations"
                for item in chat["work_items"][0]["observations"]
            )
        )
        for token in (self.cid, self.tid, work.jid):
            self.assertEqual(self.client.get(url.replace(token, uuid.uuid4().hex)).status_code, 404)
        self.assertEqual(self.client.delete("/api/jobs/" + work.jid).status_code, 200)
        self.assertEqual(self.client.get(url + ".csv").status_code, 404)
        with self.chats.store.connection() as c:
            self.assertFalse(
                c.execute("SELECT * FROM chat_locations WHERE job=?", (work.jid,)).fetchall()
            )

    def test_workbook_and_history_call_use_positions_without_source_or_new_job(self):
        work = self.work("data.tsv", "姓名\t手机号\t外部编号\n合成甲\t13800000001\tA001\n")
        idx = self.read(work)
        url = self.save(work, idx)
        snapshot = self.chats.store.get(work.jid)
        source = self.chats.store.directory(work.jid) / "source.tsv"
        with patch.object(Path, "read_bytes", side_effect=AssertionError("must not read source")):
            data = findings.lookup(self.chats.store, self.cid, self.tid, work.jid)
            self.assertEqual(data.page("phone")["items"][0]["where"], "B2")
        self.assertTrue(source.exists())
        book = load_workbook(io.BytesIO(self.client.get(self.route + "/inspection.xlsx").content))
        rows = list(book["位置记录"].iter_rows(min_row=5, values_only=True))
        book.close()
        self.assertEqual(
            [(r[2], r[3]) for r in rows], [("A2", "姓名"), ("B2", "手机号"), ("C2", "自定义字段")]
        )
        self.assertNotIn("外部编号", str(rows))
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.chats.store.get(work.jid), snapshot)

    def test_location_request_requires_measurement_and_ignores_unsupported_categories(self):
        work = self.work("a.csv", "手机,邮箱\n13800000001,qa@example.test\n")
        work.inspection_directives = "手机号在哪个单元格"
        work.call("inspect_asset", work.inspect)
        self.assertIn("locate_document_hits", inspection.required_observation(work))
        self.assertIn("available", findings.measure(work, "无效类别", 0))
        self.assertTrue(inspection.required_observation(work))
        self.assertEqual(findings.measure(work, "phone", 0)["items"][0]["where"], "A2")
        self.assertIsNone(inspection.required_observation(work))
        work.read_only = False
        with self.assertRaises(InputError):
            findings.measure(work, "phone", 0)

    def test_retention_bound_is_labeled_separately_from_total(self):
        work = self.work("contacts.csv")
        with patch.object(findings, "MAX_ROWS", 2):
            idx = self.read(work)
        self.assertEqual(idx.summary["total"], 6)
        self.assertEqual(idx.summary["stored"], 2)
        self.assertEqual(idx.summary["omitted"], 4)
        self.assertEqual(idx.page("手机号")["category_count"], 2)
        self.assertEqual(idx.page("手机号")["locations"], 1)
        self.save(work, idx)
        row = inspection_summary(self.chats.store, self.cid, self.tid)["items"][0]
        self.assertIn("4 项未列位置", row["note"])
