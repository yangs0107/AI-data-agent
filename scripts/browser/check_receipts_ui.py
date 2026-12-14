"""A browser compares local content by hash and an Agent rechecks another copy in chat."""

import hashlib
import json
import sys
import time
from pathlib import Path

from playwright.sync_api import expect

CAP = Path(__file__).resolve().parents[2] / ".local" / "qa" / "browser"


def run(page, base):
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    job = page.request.post(base + "/api/samples/document").json()["id"]
    path = base + "/api/jobs/" + job
    assert page.request.post(path + "/execute", data={}).status == 202
    limit = time.monotonic() + 30
    while True:
        record = page.request.get(path).json()
        if record["state"] != "running":
            break
        assert time.monotonic() < limit
        page.wait_for_timeout(60)
    original = page.request.get(path + "/download").body()
    assert hashlib.sha256(original).hexdigest() == record["digest"]
    page.goto(base + "/#files/review")
    page.locator("#verifyLocal").click()
    modal = page.locator("#dialog")

    def compare(payload, status, expected=None):
        with page.expect_request("**/api/receipts/compare") as request:
            page.locator("#receiptSource").set_input_files(
                {"name": "私有副本.txt", "mimeType": "text/plain", "buffer": payload}
            )
        assert request.value.post_data_json == {
            "digest": hashlib.sha256(payload).hexdigest(),
            "review_id": expected,
        }
        expect(modal.locator("[data-outcome]")).to_have_attribute("data-outcome", status)

    compare(original, "released")
    assert len(page.request.get(base + "/api/jobs").json()) == 1
    with page.expect_download() as dl:
        modal.locator(".receipt-link").click()
    receipt = json.loads(Path(dl.value.path()).read_text(encoding="utf-8"))
    assert receipt["核对时状态"] == "自动放行" and receipt["SHA-256"] == record["digest"]
    assert "13900001111" not in str(receipt)
    page.screenshot(path=CAP / "receipt-match.png", animations="disabled")
    page.locator("#closeDialog").click()
    page.locator("#verifyVersion").click()
    compare(original + b"changed", "different", record["review_id"])
    page.locator("#closeDialog").click()
    page.locator("#reviewReason").fill("本轮测试撤回")
    page.locator("[data-decision=revoked]").click()
    expect(page.locator("#reviewDetail .review-state")).to_have_text("已撤回")
    page.locator("#verifyLocal").click()
    compare(original, "held")
    expect(modal).to_contain_text("禁止外发")
    page.set_viewport_size({"width": 390, "height": 840})
    page.screenshot(path=CAP / "receipt-held-mobile.png", animations="disabled")
    assert modal.evaluate("(el)=>el.scrollWidth<=el.clientWidth+1")
    page.locator("#closeDialog").click()
    assert page.request.get(path + "/download").status == 409
    if "--live" in sys.argv:
        page.set_viewport_size({"width": 1440, "height": 1000})
        page.locator("#newChat").click()
        page.locator("#upload").set_input_files(
            {"name": "复核文件.txt", "mimeType": "text/plain", "buffer": original}
        )
        page.locator("#prompt").fill(
            "只核对这份收到的副本和工作台登记的交付内容是否一致，现在还允许外发吗？不要重新脱敏，也不要生成文件。"
        )
        page.locator("#send").click()
        expect(page.locator(".turn")).to_be_visible(timeout=15000)
        expect(page.locator(".turn")).not_to_have_attribute("data-state", "running", timeout=130000)
        last = page.request.get(base + "/api/chats/" + page.url.split("#c/")[1]).json()["turns"][-1]
        print(last["state"], [e["name"] for e in last["events"]], last["answer"][:150], flush=True)
        assert last["state"] == "answered" and not last["artifacts"] and not last["work_items"]
        assert last["comparison"]["outcome"] == "held"
        expect(page.locator(".verification-card")).to_contain_text("已撤回")
        assert page.request.get(path + "/download").status == 409
    assert not errors, errors
    print("Digest-only UI check, receipt, mismatch and held state passed.")
