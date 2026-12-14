"""The SDK must measure each candidate. Only matching files may be transformed."""

import io
import sys
from pathlib import Path
from zipfile import ZipFile

from openpyxl import load_workbook
from playwright.sync_api import expect

ROOT = Path(__file__).resolve().parents[2]


def run(page, base):
    if "--live" not in sys.argv:
        raise RuntimeError("条件交付浏览器验收需显式传入 --live")
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(base + "/#new")
    page.locator("#upload").set_input_files(
        [
            {
                "name": "first.txt",
                "mimeType": "text/plain",
                "buffer": "手机=13800000001\n工单号=13900001111".encode(),
            },
            {
                "name": "second.txt",
                "mimeType": "text/plain",
                "buffer": "邮箱=qa@example.test".encode(),
            },
            {
                "name": "third.png",
                "mimeType": "image/png",
                "buffer": (ROOT / "fixtures/contact-card.png").read_bytes(),
            },
        ]
    )

    def send(text, i):
        page.locator("#prompt").fill(text)
        page.locator("#send").click()
        turn = page.locator(".turn").nth(i)
        expect(turn).to_be_visible(timeout=30000)
        expect(turn).not_to_have_attribute("data-state", "running", timeout=220000)
        data = page.request.get(base + "/api/chats/" + page.url.split("#c/")[1]).json()["turns"][i]
        print(data["state"], [e["name"] for e in data["events"]], data["answer"][:220], flush=True)
        return turn, data

    turn, result = send(
        "先实际检查这三份附件，只有含手机号的文件才生成外发版，按知识库处理。没有手机号的仅报告检查结果，不要生成。",
        0,
    )
    assert result["state"] == "done" and len(result["artifacts"]) == 2
    assert all(i["observations"] for i in result["work_items"])
    assert [i["screening"]["matched"] for i in result["work_items"]] == [True, False, True]
    assert [i["state"] for i in result["work_items"]] == ["verified", "answered", "verified"]
    assert sum(1 for e in result["events"] if e["name"] == "screen_files") == 3
    before = [
        page.request.get(base + "/api/jobs/" + source["id"]).json()
        for source in result["attachments"]
    ]
    assert before[1]["state"] == "ready" and not before[1]["events"]
    expect(turn.locator(".screen-outcome.skip")).to_have_count(1)
    with page.expect_download() as dl:
        turn.locator("a.inspection-export").click()
    book = load_workbook(io.BytesIO(Path(dl.value.path()).read_bytes()))
    assert book["检查概览"].max_row == 7
    assert "不符合" in book["检查概览"]["G6"].value
    book.close()
    with page.expect_download() as dl:
        turn.locator("[data-batch]").click()
    with ZipFile(dl.value.path()) as bundle:
        assert len(bundle.namelist()) == 2
        assert not any("second" in name for name in bundle.namelist())
        assert any(b"138****0001" in bundle.read(name) for name in bundle.namelist())
    page.screenshot(path=ROOT / ".local/qa/browser/screened-results.png", animations="disabled")
    _, empty = send(
        "再筛选刚才的三份原始附件，只给含银行卡号的生成外发版本。若没有命中，全部仅报告。", 1
    )
    assert empty["state"] == "answered" and not empty["artifacts"]
    assert len(empty["work_items"]) == 3
    assert all(not item["screening"]["matched"] for item in empty["work_items"])
    after = [
        page.request.get(base + "/api/jobs/" + source["id"]).json()
        for source in result["attachments"]
    ]
    assert before == after
    assert not errors, errors
    print(
        "Measured screening, two matched deliveries, one skipped source, no-match recheck passed."
    )
