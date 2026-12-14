"""Offline acceptance of a two-file bundle across review, release and withdrawal."""

import io
import uuid
from zipfile import ZipFile

from playwright.sync_api import expect

from backend.agent import batch_goal
from backend.agent.orchestrator import import_source
from backend.delivery.masking_service import claim, execute
from scripts.browser.check_task_plan_ui import CAP, SIZES, fits


PROMPT = "处理这两份文件，全部通过才打包。"
FILES = (
    ("回访记录.txt", "手机号=13800000001", "手机号=138****0001"),
    ("联系清单.csv", "工单号,手机号\nWO-02,13900000002\n", "工单号,手机号\nWO-02,139****0002\n"),
)


def seed(app):
    chats, store = app.state.chats, app.state.store
    cid = uuid.uuid4().hex
    tid, _ = chats.reserve(cid, uuid.uuid4().hex, PROMPT, "local")
    sources = [
        import_source(chats, cid, tid, name, io.BytesIO(text.encode())) for name, text, _ in FILES
    ]
    steps = [dict(job=jid, action="process") for jid in sources]
    batch_goal.bind(PROMPT, tid, steps, sources)
    assert all(s["bundle_goal"]["jobs"] == sources for s in steps)
    chats.plan(tid, "process", steps)
    with chats.running(tid):
        for jid in sources:
            chats.update_item(tid, jid, "running", "正在核对规则")
            run_id = claim(store, jid, PROMPT, "local", {})
            chats.bind_run(tid, jid, run_id)
            execute(store, jid, PROMPT, "local", expected_run=run_id)
            job = store.get(jid)
            assert job["state"] == "verified", job["progress"]
            chats.publish(cid, tid, job)
            chats.update_item(tid, jid, "pending", "已核验，等待复核")
        chats.finish(cid, tid, "两份文件已核验。全部放行后可整批下载。", "done")
    return cid, tid


def check_status(page, api, available, pending, capture=None):
    ready = available == len(FILES)
    gate = page.locator(".batch-goal")
    expect(gate).to_have_attribute("data-ready", str(ready).lower())
    expect(gate).to_contain_text(f"已放行 {available}/2 份")
    expect(page.locator("[data-batch]")).to_have_count(int(ready))
    turn = page.request.get(api).json()["turns"][-1]
    summary = turn["plan"]["bundle"]
    assert summary["total"] == 2 and summary["available"] == available
    assert summary["pending"] == pending and summary["missing"] == 2 - available - pending
    assert summary["ready"] is ready
    url = api + "/turns/" + turn["id"] + "/download"
    if not ready:
        assert page.request.get(url).status == 409
    else:
        expect(page.locator("[data-batch]")).to_have_attribute("href", url[url.index("/api/") :])
    if capture:
        for width, height, suffix in SIZES:
            page.set_viewport_size({"width": width, "height": height})
            fits(page, ".batch-goal, .outputs, .artifact")
            extra = page.locator("#scroll").evaluate("el => el.scrollHeight - el.clientHeight")
            page.set_viewport_size({"width": width, "height": height + extra + 8})
            expect(gate).to_be_in_viewport(ratio=1)
            page.screenshot(path=CAP / f"batch-goal-{capture}{suffix}.png", animations="disabled")


def decide(page, base, review_id, *, revoke=False):
    if revoke:
        page.goto(base + "/#files/review/" + review_id)
    else:
        page.locator(f'.artifact a[href="#files/review/{review_id}"]').click()
    detail = page.locator("#reviewDetail")
    decision = "revoked" if revoke else "approved"
    if revoke:
        detail.locator("#reviewReason").fill("本次外发已结束。")
    with page.expect_response(f"{base}/api/reviews/{review_id}/decision") as result:
        detail.locator(f"[data-decision={decision}]").click()
    assert result.value.ok
    expect(detail.locator(".review-state")).to_have_attribute("data-status", decision)
    detail.get_by_text("查看对话", exact=True).click()


def run(page, base, *, app):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    settings = page.request.get(base + "/api/reviews").json()["settings"]
    assert page.request.put(
        base + "/api/reviews/settings", data={"enabled": True, "version": settings["version"]}
    ).ok
    cid, tid = seed(app)
    api = base + "/api/chats/" + cid
    page.goto(base + "/#c/" + cid)
    page.locator(".turn").wait_for()
    turn = page.request.get(api).json()["turns"][-1]
    assert turn["id"] == tid
    first, second = [item["review_id"] for item in turn["artifacts"]]
    check_status(page, api, 0, 2)
    decide(page, base, first)
    check_status(page, api, 1, 1, "pending")
    decide(page, base, second)
    check_status(page, api, 2, 0, "ready")
    with page.expect_download() as download:
        page.get_by_role("link", name="打包下载", exact=True).click()
    with ZipFile(download.value.path()) as bundle:
        assert len(set(bundle.namelist())) == len(bundle.namelist()) == 2
        copies = {
            bundle.read(n).decode("utf-8-sig").replace("\r\n", "\n") for n in bundle.namelist()
        }
        assert copies == {text for _, _, text in FILES}
    decide(page, base, first, revoke=True)
    check_status(page, api, 1, 0)
    page.reload()
    check_status(page, api, 1, 0, "revoked")
    assert page.request.get(download.value.url).status == 409
    assert not errors, errors
    print("Batch goal passed: pending, partial approval, both verified copies in ZIP, withdrawal.")
