"""Numbered chat cards must continue to refer to the exact source after an earlier one is removed."""

import io
import uuid
from pathlib import Path

from playwright.sync_api import expect

CAP = Path(__file__).resolve().parents[2] / ".local/qa/browser"


def seed(app):
    from backend.agent.orchestrator import import_source
    from backend.delivery.masking_service import claim, execute, Work
    from backend.inspection.hit_locations import collect

    chats = app.state.chats
    store = app.state.store
    cid = uuid.uuid4().hex
    for i in range(1, 3):
        tid, _ = chats.reserve(cid, uuid.uuid4().hex, f"检查并按知识库处理第 {i} 份文档", "local")
        jid = import_source(
            chats,
            cid,
            tid,
            f"sample-{i}.txt",
            io.BytesIO(f"手机号=1380000000{i}\n工单号=WO-00{i}".encode()),
        )
        work = Work(store, store.get(jid))
        work.observer = lambda *args: None
        work.read_only = True
        work.call("inspect_asset", work.inspect)
        chats.plan(tid, "process", [dict(job=jid, action="process")])
        chats.inspection(tid, jid, work.readings, collect(work))
        claim(store, jid, "生成", "local", {})
        execute(store, jid, "生成", "local")
        chats.publish(cid, tid, store.get(jid))
        chats.update_item(tid, jid, "verified", "已核验")
        chats.finish(cid, tid, "已完成本机测试", "done")


def run(page, base):
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(base + "/")
    expect(page.locator(".turn")).to_have_count(2)
    turn = page.locator(".turn").last
    expect(turn.locator(".sourcechips .document-ref")).to_have_text("F2")
    expect(turn.locator(".inspection-export .document-ref")).to_have_text("I2")
    expect(turn.locator(".artifact .document-ref")).to_have_text("D2")
    cid = page.url.split("#c/")[1]
    source = page.request.get(base + "/api/chats/" + cid).json()["sources"][0]
    assert source["filename"] == "sample-1.txt"
    removed = page.request.delete(base + "/api/jobs/" + source["id"])
    assert removed.ok
    page.reload()
    expect(page.locator(".turn")).to_have_count(2)
    expect(page.locator(".sourcechips .document-ref")).to_have_text("F2")
    expect(page.locator(".inspection-export .document-ref")).to_have_text("I2")
    expect(page.locator(".artifact .document-ref")).to_have_text("D2")
    with page.expect_download() as dl:
        turn.get_by_role("link", name="下载结果").click()
    assert b"138****0002" in Path(dl.value.path()).read_bytes()
    turn.get_by_role("button", name="依据", exact=True).click()
    page.locator("[data-base-version]").click()
    expect(page.locator("#prompt")).to_have_value("请沿用附件 F2 第 1 版的字段规则，生成新版。")
    page.screenshot(path=CAP / "stable-references.png", animations="disabled")
    assert not errors, errors
    print(
        "Isolated cleanup kept F2, D2 and I2 stable. Version prefill and download point to source 2."
    )
