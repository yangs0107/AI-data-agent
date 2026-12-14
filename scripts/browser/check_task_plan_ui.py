"""Offline UI check for live file progress, verified output and per-occurrence review."""

import io
from pathlib import Path
import uuid

from playwright.sync_api import expect

from backend.agent.orchestrator import import_source
from backend.delivery.masking_service import Work, claim, execute
from backend.inspection.hit_locations import collect

CAP = Path(__file__).resolve().parents[2] / ".local/qa/browser"
SIZES = ((1440, 1000, ""), (390, 844, "-mobile"))


def fits(page, selector):
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    overflow = page.locator(selector).evaluate_all(
        """els => els.filter(el => el.scrollWidth > el.clientWidth + 1 ||
            el.getBoundingClientRect().right > innerWidth + 1 ||
            el.getBoundingClientRect().left < -1).map(el => el.className || el.id)"""
    )
    assert not overflow, (page.viewport_size, overflow)


def exercise_plan(page, base, app):
    # Use the real plan, parser and file executor. Advance the job between browser
    # assertions so even fast local execution exposes stable, testable phases.
    chats, store = app.state.chats, app.state.store
    cid = uuid.uuid4().hex
    prompt = "只检查回访记录，联系清单脱敏后送审。"
    tid, _ = chats.reserve(cid, uuid.uuid4().hex, prompt, "local")
    first = import_source(
        chats, cid, tid, "回访记录.txt", io.BytesIO("手机号=13900000003".encode())
    )
    second = import_source(
        chats,
        cid,
        tid,
        "联系清单.csv",
        io.BytesIO(
            "工单号,手机号,邮箱\nA01,13800000001,one@example.test\nA02,13800000002,two@example.test".encode()
        ),
    )
    chats.plan(
        tid, "process", [dict(job=first, action="inspect"), dict(job=second, action="process")]
    )
    task = page.locator(".work-items")
    check = task.locator(".agent-plan[data-ref=F1]")
    delivery = task.locator(".agent-plan[data-ref=F2]")
    with chats.running(tid):
        page.goto(base + "/#c/" + cid)
        expect(task.locator("summary")).to_contain_text("任务计划")
        expect(task.locator("li[data-state=queued]")).to_have_count(2)
        expect(delivery).to_contain_text("核验副本并检查放行状态")
        chats.update_item(tid, first, "running", "检查文件")
        work = Work(store, store.get(first))
        work.read_only = True
        work.observer = lambda name, note, ms: chats.event(tid, name, note, ms)
        work.call("inspect_asset", work.inspect)
        for width, height, _ in SIZES:
            page.set_viewport_size({"width": width, "height": height})
            expect(check.locator(".working")).to_have_text("实际检查")
            expect(delivery.locator(".waiting")).to_have_count(5)
            fits(page, ".work-items, .agent-plan, .plan-steps")
        chats.inspection(tid, first, work.readings, collect(work))
        chats.update_item(tid, first, "answered", "已检查")
        chats.update_item(tid, second, "running", "正在核对规则")
        run_id = claim(store, second, prompt, "local", {})
        chats.bind_run(tid, second, run_id)
        expect(delivery.locator(".working")).to_have_text("检查规则")
        execute(store, second, prompt, "local", expected_run=run_id)
        job = store.get(second)
        assert job["state"] == "verified", job["progress"]
        chats.publish(cid, tid, job)
        chats.update_item(tid, second, "verified", "已核验")
        chats.finish(cid, tid, "联系清单已核验，等待复核。", "done")
    expect(page.locator(".turn")).to_have_attribute("data-state", "done")
    assert not store.get(first)["output"]
    assert page.request.get(f"{base}/api/jobs/{second}/download").status == 409
    page.reload()
    for width, height, suffix in SIZES:
        page.set_viewport_size({"width": width, "height": height})
        expect(check.locator(".complete")).to_have_count(3)
        expect(delivery.locator(".complete")).to_have_count(4)
        expect(delivery.locator(".paused")).to_have_text("放行")
        expect(delivery.locator(".plan-rules")).to_contain_text("手机号")
        expect(task.locator("summary")).to_contain_text("1 份待复核")
        expect(page.get_by_text("下载结果", exact=True)).to_have_count(0)
        fits(page, ".work-items, .agent-plan, .plan-steps, .artifact")
        # The chat has its own scroll container. After checking the device size,
        # extend only capture height to include the task and the review button.
        extra = page.locator("#scroll").evaluate("el => el.scrollHeight - el.clientHeight")
        page.set_viewport_size({"width": width, "height": height + extra + 8})
        expect(task).to_be_in_viewport(ratio=1)
        expect(page.get_by_text("前往复核", exact=True)).to_be_in_viewport(ratio=1)
        page.screenshot(path=CAP / f"task-plan{suffix}.png", animations="disabled")
    return run_id


def exercise_review(page, base, run_id):
    page.get_by_text("前往复核", exact=True).click()
    detail = page.locator("#reviewDetail")
    detail.locator(".review-hits summary").click()
    marks = detail.locator("input[data-hit]")
    expect(marks).to_have_count(4)
    expect(detail.locator(".review-hits")).not_to_contain_text("13800000001")
    approve = detail.locator("[data-decision=approved]")
    for width, height, _ in SIZES:
        page.set_viewport_size({"width": width, "height": height})
        marks.first.check()
        expect(approve).to_be_disabled()
        fits(page, "#reviewDetail, .review-hits, .review-hits > div")
        marks.first.uncheck()
        expect(approve).to_be_enabled()
    chosen = marks.nth(2)
    chosen.check()
    key = chosen.get_attribute("data-hit")
    with page.expect_response(f"{base}/api/reviews/{run_id}/decision") as result:
        detail.locator("[data-decision=rejected]").click()
    assert result.value.ok
    assert result.value.request.post_data_json["marks"] == [key]
    expect(detail.locator(".review-state")).to_have_text("已退回")
    assert page.request.get(f"{base}/api/reviews/{run_id}/download").status == 409
    detail.get_by_text("查看对话", exact=True).click()
    expect(page.locator(".work-items li[data-state=rejected]")).to_have_count(1)
    expect(page.locator("[data-rework]")).to_be_visible()


def run(page, base, *, app):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    settings = page.request.get(base + "/api/reviews").json()["settings"]
    assert page.request.put(
        base + "/api/reviews/settings", data={"enabled": True, "version": settings["version"]}
    ).ok
    run_id = exercise_plan(page, base, app)
    exercise_review(page, base, run_id)
    assert not errors, errors
    print("Task plan passed at 1440/390 px: live progress, reload, review selection and return.")
