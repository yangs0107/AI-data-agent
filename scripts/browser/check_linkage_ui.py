"""Stable phone aliases across source files without sending identifiers to a provider."""

import csv
import io
import json
import sys
from pathlib import Path
from zipfile import ZipFile

from playwright.sync_api import expect

CAP = Path(__file__).resolve().parents[2] / ".local" / "qa" / "browser"


def run(page, base):
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    raw = "手机,姓名,工单号\n+86 138 0000 0001,合成甲,13900001111\n13800000002,合成乙,WO-2\n"
    events = '{"person":{"phone":13800000001},"ticket":"WO-3"}\n{"person":{"phone":13800000003},"ticket":"WO-4"}\n'
    first = {"name": "contacts.csv", "mimeType": "text/csv", "buffer": raw.encode()}
    second = {"name": "events.jsonl", "mimeType": "application/json", "buffer": events.encode()}
    if "--live" in sys.argv:
        page.goto(base + "/#new")
        page.locator("#upload").set_input_files([first, second])
        page.locator("#prompt").fill(
            "请同时处理两份附件。把两份里的相同手机号替换为一致代号用于关联分析，其他字段按知识库处理，保留工单号。请直接生成两份外发版。"
        )
        page.locator("#send").click()
        turn = page.locator(".turn")
        expect(turn).to_be_visible(timeout=30000)
        expect(turn).not_to_have_attribute("data-state", "running", timeout=180000)
        last = page.request.get(base + "/api/chats/" + page.url.split("#c/")[1]).json()["turns"][0]
        print(last["state"], [e["name"] for e in last["events"]], last["answer"][:160])
        assert last["state"] == "done" and len(last["artifacts"]) == 2
        with page.expect_download() as download:
            page.locator("[data-batch]").click()
        with ZipFile(download.value.path()) as z:
            by_type = {Path(name).suffix: z.read(name).decode("utf-8-sig") for name in z.namelist()}
        rows = list(csv.DictReader(io.StringIO(by_type[".csv"])))
        entries = [json.loads(line) for line in by_type[".jsonl"].splitlines()]
        assert rows[0]["手机"] == entries[0]["person"]["phone"]
        assert len({rows[0]["手机"], rows[1]["手机"], entries[1]["person"]["phone"]}) == 3
        assert rows[0]["姓名"] == "***" and rows[0]["工单号"] == "13900001111"
        assert rows[0]["手机"].startswith("〔手机号·")
        turn.locator("[data-evidence]").first.click()
        expect(page.locator("#dialogBody")).to_contain_text("当前对话")
        page.locator("#closeDialog").click()
        turn.locator("[data-preview]").first.click()
        expect(page.locator("#dialogBody")).to_contain_text("〔手机号·")
        page.screenshot(path=CAP / "consistent-alias-chat.png", animations="disabled")
    else:
        page.goto(base + "/workbench")
        page.locator("#preset").select_option("linkage")
        page.locator("#upload").set_input_files(first)
        expect(page.get_by_label("手机规则", exact=True)).to_have_value("pseudonym")
        page.locator("#run").click()
        expect(page.locator(".status.verified")).to_be_visible(timeout=25000)
        with page.expect_download() as download:
            page.get_by_role("link", name="下载外发版").click()
        data = Path(download.value.path()).read_text(encoding="utf-8-sig")
        assert "〔手机号·" in data and "〔姓名·" in data and "13900001111" in data
        assert "合成甲" not in data and "13800000002" not in data
    assert not errors, errors
    print("Field value aliasing, normalization and retained tickets passed.")
