"""One-turn inspection lock, visible traces, follow-up delivery and compact layout."""

import sys
import io
from pathlib import Path

from playwright.sync_api import expect
from openpyxl import load_workbook

BASE = Path(__file__).resolve().parents[2]


def run(page, base):
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(base + "/")
    inspect = page.locator("#inspectOnly")
    expect(inspect).to_have_attribute("aria-pressed", "false")
    page.locator("#upload").set_input_files(BASE / "fixtures/contacts.csv")
    inspect.click()
    expect(inspect).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#inspectionHint")).to_be_visible()
    for width, height in ((375, 812), (1140, 760), (1440, 960)):
        page.set_viewport_size({"width": width, "height": height})
        if width < 720:
            expect(page.locator(".rail")).not_to_be_in_viewport()
        expect(inspect).to_be_in_viewport()
        expect(page.locator("#send")).to_be_in_viewport()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        if width != 1140:
            page.screenshot(
                path=BASE / f".local/qa/browser/inspect-{width}.png", animations="disabled"
            )
    if "--live" in sys.argv:

        def send(index):
            page.locator("#send").click()
            turn = page.locator(".turn").nth(index)
            expect(turn).to_be_visible(timeout=15000)
            expect(turn).not_to_have_attribute("data-state", "running", timeout=120000)
            chat = page.request.get(base + "/api/chats/" + page.url.split("#c/")[1]).json()
            return chat["turns"][index], chat["sources"][0]

        page.locator("#prompt").fill("按知识库生成这份清单的外发版，告诉我敏感字段。")
        first, source = send(0)
        print(first["state"], first["answer"][:140], first["metrics"], flush=True)
        assert first["inspect_only"] and first["state"] == "answered"
        assert first["action"] == "inspect" and not first["artifacts"]
        assert source["state"] == "ready" and len(first["work_items"]) == 1
        assert any(e["name"] == "inspect_asset" for e in first["events"])
        assert not any(e["name"] == "make_preview" for e in first["events"])
        expect(page.locator(".only-tag")).to_be_visible()
        expect(inspect).to_have_attribute("aria-pressed", "false")
        with page.expect_download() as report:
            page.locator("a.inspection-export").click()
        rows = load_workbook(io.BytesIO(Path(report.value.path()).read_bytes()))
        assert rows["检查概览"]["A5"].value == "F1"
        assert rows["识别明细"]["D5"].value == 2
        assert not any(
            "contacts.csv" in str(cell.value) for sheet in rows for line in sheet for cell in line
        )
        rows.close()
        page.screenshot(path=BASE / ".local/qa/browser/inspect-result.png")
        page.locator("[data-suggestion]").first.click()
        second, source = send(1)
        print(second["state"], second["answer"][:160], second["metrics"], flush=True)
        assert not second["inspect_only"] and second["state"] == "done"
        assert source["state"] == "verified" and len(second["artifacts"]) == 1
        assert second["artifacts"][0]["revision"] == 1
        assert second["artifacts"][0]["evidence"]["report"]["passed"]
        page.locator("#prompt").fill(
            "请取回刚才已有的那份检查报告，告诉我命中了几个手机号。不要重新扫描或生成副本。"
        )
        third, source = send(2)
        assert third["state"] == "answered" and not third["artifacts"]
        assert not third["work_items"] and source["state"] == "verified"
        assert [r["turn"] for r in third["reports"]] == [first["id"]]
        assert any(e["name"] == "read_inspection" for e in third["events"])
        expect(page.locator(".turn").nth(2).locator("a.inspection-export")).to_be_visible()
        page.screenshot(path=BASE / ".local/qa/browser/inspection-history.png")
    assert not errors, errors
    print("Per-turn inspect-only mode and desktop/mobile layout passed.")
