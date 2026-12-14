"""Check location filters, direct coordinates in exports and actual SDK calls for inspection history."""

import csv
import io
import sys
import uuid
from pathlib import Path

from openpyxl import load_workbook
from playwright.sync_api import expect

ROOT = Path(__file__).resolve().parents[2]
SAMPLE = ROOT / "fixtures/service-contacts.xlsx"
CAP = ROOT / ".local/qa/browser"
QUESTION = "只检查这份 Excel。所有手机号具体位于哪张表的哪些单元格？请列出坐标，包含隐藏工作表。不要生成副本。"


def seed(app):
    from backend.agent.orchestrator import import_source
    from backend.delivery.masking_service import Work
    from backend.inspection.content_inspection import inspect_content
    from backend.inspection.hit_locations import collect

    chats = app.state.chats
    cid = uuid.uuid4().hex
    tid, _ = chats.reserve(cid, uuid.uuid4().hex, QUESTION, "sdk", inspect_only=True)
    with SAMPLE.open("rb") as source:
        jid = import_source(chats, cid, tid, SAMPLE.name, source)
    chats.plan(tid, "inspect", [{"action": "inspect", "job": jid}])
    work = Work(chats.store, chats.store.get(jid))
    work.read_only = True
    work.observer = lambda *args: None
    inspect_content(work)
    chats.inspection(tid, jid, work.readings, collect(work))
    chats.update_item(tid, jid, "answered", "已检查文档")
    chats.finish(cid, tid, "本机检查完成。", "answered")


def run(page, base):
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    live = "--live" in sys.argv
    page.goto(base + "/")

    def send(message, index):
        page.locator("#prompt").fill(message)
        page.locator("#send").click()
        turn = page.locator(".turn").nth(index)
        expect(turn).to_be_visible(timeout=20000)
        expect(turn).not_to_have_attribute("data-state", "running", timeout=200000)
        result = page.request.get(base + "/api/chats/" + page.url.split("#c/")[1]).json()["turns"][
            index
        ]
        tools = [e["name"] for e in result["events"]]
        print(result["state"], tools, result["answer"][:240], flush=True)
        assert result["state"] == "answered" and not result["artifacts"]
        return result, tools

    if live:
        page.locator("#upload").set_input_files(SAMPLE)
        first, names = send(QUESTION, 0)
        assert "locate_document_hits" in names
        assert "B2" in first["answer"] and "C3" in first["answer"]

    page.locator(".open-inspection").first.click()
    panel = page.locator("#dialog .location-panel")
    rows = panel.locator("tbody tr")
    expect(rows).to_have_count(20)
    panel.get_by_role("button", name="下一页").click()
    expect(panel.locator(".location-pages")).to_contain_text("21 – 40")
    panel.get_by_role("button", name="上一页").click()
    expect(panel.locator(".location-pages")).to_contain_text("1 – 20")
    panel.get_by_label("按类别筛选位置").select_option("手机号")
    expect(rows).to_have_count(9)
    expect(rows.first).to_contain_text("表 1 · C3")
    expect(rows.last).to_contain_text("表 2 · B2（隐藏表）")
    expect(panel).not_to_contain_text("13800000001")
    page.screenshot(path=CAP / "locations-filter.png", animations="disabled")
    with page.expect_download() as dl:
        panel.get_by_role("link", name="导出位置 CSV").click()
    with Path(dl.value.path()).open(encoding="utf-8-sig", newline="") as f:
        csv_rows = list(csv.reader(f))
    assert len(csv_rows) == 10 and all(row[1] == "手机号" for row in csv_rows[1:])
    assert csv_rows[-1][0] == "表 2 · B2（隐藏表）"
    page.set_viewport_size({"width": 375, "height": 812})
    assert panel.evaluate("(el)=>el.scrollWidth<=el.clientWidth+1")
    page.screenshot(path=CAP / "locations-mobile.png", animations="disabled")
    page.locator("#closeDialog").click()
    page.set_viewport_size({"width": 1440, "height": 1000})
    with page.expect_download() as dl:
        page.locator(".inspection-export").first.click()
    wb = load_workbook(io.BytesIO(Path(dl.value.path()).read_bytes()))
    found = [
        row[2]
        for row in wb["位置记录"].iter_rows(min_row=5, values_only=True)
        if row[3] == "手机号"
    ]
    wb.close()
    assert found == [r[0] for r in csv_rows[1:]]
    if live:
        before = page.request.get(base + "/api/jobs").json()
        later, names = send(
            "只从上一次检查报告找出邮箱的具体单元格位置，不要重新扫描，也不处理文件。", 1
        )
        assert "read_document_locations" in names
        assert "D3" in later["answer"] and "D10" in later["answer"]
        assert later.get("reports") and not later.get("work_items")
        assert (
            "inspect_asset" not in names and page.request.get(base + "/api/jobs").json() == before
        )
    assert not errors, errors
    print(
        "Position filtering, pagination, mobile and both exports match all 9 spreadsheet locations."
    )
