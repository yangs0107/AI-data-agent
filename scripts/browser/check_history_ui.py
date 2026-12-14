"""Search a synthetic 36-turn conversation locally and through the real SDK."""

import io
import sys
import uuid
from pathlib import Path

from playwright.sync_api import expect

BASE = Path(__file__).resolve().parents[2]


def seed(app):
    from backend.agent.orchestrator import import_source

    chats = app.state.chats
    cid = uuid.uuid4().hex
    for index in range(36):
        question = (
            "这份演练资料约定通过雾蓝档案室交付，请记住这个渠道。"
            if index == 0
            else f"检查历史记录演练第 {index + 1} 次"
        )
        tid, _ = chats.reserve(cid, uuid.uuid4().hex, question, "local")
        if index == 2:
            import_source(
                chats,
                cid,
                tid,
                "历史售后明细.csv",
                io.BytesIO("手机,工单号\n13800000001,WO-001".encode()),
            )
        chats.finish(cid, tid, "已记录演练约定" if not index else "已完成例行检查", "answered")


def run(page, base):
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(base + "/")
    expect(page.locator(".turn")).to_have_count(36)
    page.locator("#findHistory").click()
    query = page.locator("#historySearch")
    query.fill("历史记录演练")
    expect(page.locator("[data-hit-turn]")).to_have_count(30)
    page.locator("[data-more-history]").click()
    expect(page.locator("[data-hit-turn]")).to_have_count(35)
    query.fill("历史售后明细")
    expect(page.locator("[data-hit-turn]")).to_have_count(1)
    page.locator("[data-hit-turn]").click()
    expect(page.locator(".turn.located")).to_contain_text("历史售后明细.csv")
    page.screenshot(path=BASE / ".local/qa/browser/history-result.png", animations="disabled")
    query.fill("雾蓝档案室")
    expect(page.locator("[data-hit-turn]")).to_contain_text("雾蓝档案室")
    query.press("Enter")
    expect(page.locator(".turn.located")).to_contain_text("雾蓝档案室")
    query.press("Escape")
    expect(query).not_to_be_visible()
    if "--live" in sys.argv:
        page.locator("#prompt").fill(
            "请回看本对话最开始的第 1 轮，告诉我当时约定的交付渠道叫什么。不要处理任何文件。"
        )
        page.locator("#send").click()
        turn = page.locator(".turn").nth(36)
        expect(turn).to_be_visible(timeout=25000)
        expect(turn).not_to_have_attribute("data-state", "running", timeout=150000)
        cid = page.url.split("#c/")[1].split("/")[0]
        last = page.request.get(base + "/api/chats/" + cid).json()["turns"][-1]
        names = [e["name"] for e in last["events"]]
        print(last["state"], names, last["answer"][:150], last["metrics"], flush=True)
        assert {"context_window", "search_conversation"} <= set(names)
        assert last["state"] == "answered" and "雾蓝档案室" in last["answer"]
        assert not last["artifacts"] and not last["work_items"]
        turn.locator(".trace summary").click()
        page.screenshot(path=BASE / ".local/qa/browser/history-agent.png", animations="disabled")
    assert not errors, errors
    print("History full-text search, pagination, jump and requested context checks passed.")
