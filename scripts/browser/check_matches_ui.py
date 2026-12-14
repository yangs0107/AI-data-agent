"""Inspect equality without retaining or sending any of the compared values."""

import csv
import io
import json
import sys
import uuid
from pathlib import Path

from openpyxl import load_workbook
from playwright.sync_api import expect

CAP = Path(__file__).resolve().parents[2] / ".local/qa/browser"
QUESTION = "只检查这两份附件里的手机号和邮箱，做查重。请比对哪些值在两个文件中都有重复，给出各自的位置，文件内重复也要统计。不要生成脱敏副本。"
DATA = [
    (
        "north.csv",
        "姓名,手机号,邮箱,工单号\n合成甲,13800000001,qa@example.test,WO-001\n合成乙,13900000002,y@example.test,WO-002\n合成丙,13800000001,n@example.test,WO-003",
    ),
    (
        "south.jsonl",
        '{"phone":"+86 138 0000 0001","email":"qa@EXAMPLE.test"}\n{"phone":"139****0001","email":"x@example.test"}',
    ),
]


def seed(app):
    from backend.agent.orchestrator import import_source
    from backend.workspace.file_library import WorkspaceIndex
    from backend.inspection.file_screening import Selection
    from backend.inspection.value_matching import save

    chats, store = app.state.chats, app.state.store
    cid = uuid.uuid4().hex
    tid, _ = chats.reserve(cid, uuid.uuid4().hex, QUESTION, "sdk", inspect_only=True)
    files = {
        f"F{i}": import_source(chats, cid, tid, name, io.BytesIO(text.encode()))
        for i, (name, text) in enumerate(DATA, 1)
    }
    selector = Selection(
        store,
        cid,
        tid,
        files,
        WorkspaceIndex(store),
        set(files),
        list(files.values()),
        QUESTION,
        lambda *a: None,
    )
    selector.compare(list(files), ["手机号", "邮箱"])
    report = selector.comparison
    chats.plan(tid, "inspect", [{"job": jid, "action": "inspect"} for jid in files.values()])
    for row in report.checks.values():
        chats.inspection(tid, row["job"], row["observations"], row["locations"])
        chats.update_item(tid, row["job"], "answered", "已比对")
    save(store, cid, tid, report)
    chats.finish(cid, tid, report.answer(), "answered")


def run(page, base):
    live = "--live" in sys.argv
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.goto(base + "/")

    def send(text, index):
        page.locator("#prompt").fill(text)
        page.locator("#send").click()
        turn = page.locator(".turn").nth(index)
        expect(turn).to_be_visible(timeout=25000)
        expect(turn).not_to_have_attribute("data-state", "running", timeout=220000)
        result = page.request.get(base + "/api/chats/" + page.url.split("#c/")[1]).json()["turns"][
            index
        ]
        print(
            result["state"],
            [e["name"] for e in result["events"]],
            result["answer"][:260],
            flush=True,
        )
        return result

    if live:
        page.locator("#upload").set_input_files(
            [
                {"name": name, "mimeType": "text/plain", "buffer": body.encode()}
                for name, body in DATA
            ]
        )
        result = send(QUESTION, 0)
        assert result["state"] == "answered" and not result["artifacts"]
        assert "compare_document_values" in [e["name"] for e in result["events"]]
        assert result["value_report"]["group_count"] == 2
        assert "13800000001" not in json.dumps(result["value_report"], ensure_ascii=False)

    card = page.locator(".match-card")
    expect(card).to_contain_text("2 组重复值")
    card.get_by_role("button", name="查看同值分组").click()
    panel = page.locator(".matches")
    groups = panel.locator(".match-groups section")
    expect(groups).to_have_count(2)
    expect(groups.first).to_contain_text("B2、B4")
    expect(groups.first).to_contain_text("第 1 行")
    page.screenshot(path=CAP / "value-matches.png", animations="disabled")
    panel.get_by_label("重复范围").select_option("within")
    expect(groups).to_have_count(1)
    expect(groups.first).to_contain_text("手机号")
    panel.get_by_label("查重字段").select_option("邮箱")
    expect(panel).to_contain_text("没有重复项")
    panel.get_by_label("重复范围").select_option("cross")
    expect(groups).to_have_count(1)
    expect(groups.first).to_contain_text("C2")
    page.set_viewport_size({"width": 375, "height": 810})
    assert panel.evaluate("(e)=>e.scrollWidth<=e.clientWidth+1")
    page.screenshot(path=CAP / "value-matches-mobile.png", animations="disabled")
    page.locator("#closeDialog").click()
    with page.expect_download() as dl:
        card.get_by_role("link", name="导出同值位置 CSV").click()
    data = Path(dl.value.path()).read_bytes().decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(data)))
    assert len(rows) == 6
    assert all(
        value not in data
        for value in ("@", "合成", "13800000001", "13900000002", "north.csv", "WO-")
    )
    with page.expect_download() as dl:
        page.locator(".inspection-export").first.click()
    wb = load_workbook(io.BytesIO(Path(dl.value.path()).read_bytes()))
    assert wb["同值概览"]["C5"].value == 2 and wb["同值概览"]["D5"].value == 1
    assert wb["同值位置"].max_row == 9
    wb.close()
    assert not errors, errors
    if live:
        page.set_viewport_size({"width": 1440, "height": 1000})
        data = send(
            "请逐份核验刚才的两份原始附件，只有正文中包含至少 2 个不同手机号的文件才按知识库生成外发版，保留工单号。其他只报告。",
            1,
        )
        assert data["state"] == "done" and len(data["artifacts"]) == 1
        assert [row["screening"]["measurement"]["distinct"] for row in data["work_items"]] == [2, 1]
        assert [row["screening"]["measurement"]["ignored"] for row in data["work_items"]] == [0, 1]
        with page.expect_download() as dl:
            page.locator(".turn").nth(1).get_by_role("link", name="下载结果").click()
        output = Path(dl.value.path()).read_text(encoding="utf-8-sig")
        assert output.count("138****0001") == 2 and "139****0002" in output and "WO-003" in output
        print("Distinct count filter delivered only one matching file with all rows preserved.")
    assert not errors, errors
    print("Matched values across CSV and JSONL, anonymous groups and positions agree.")
