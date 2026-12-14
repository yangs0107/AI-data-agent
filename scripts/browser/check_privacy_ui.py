"""Preview the exact question without uploading file bytes, then optionally run the live SDK."""

import sys
from pathlib import Path

from playwright.sync_api import expect

BASE = Path(__file__).resolve().parents[2]


def run(page, base):
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.goto(base + "/#new")
    asset = "合成团队清单13800000001.csv"
    uploaded = "手机号,工单号\n13800000001,13900001111\n"
    block = chr(96) * 3
    text = (
        "两份文件都按知识库生成外发版，保留工单号。\n"
        + block
        + "txt\n邮箱=qa@example.test\n"
        + block
    )
    page.locator("#upload").set_input_files(
        {"name": asset, "mimeType": "text/csv", "buffer": uploaded.encode()}
    )
    page.locator("#prompt").fill(text)
    with page.expect_request("**/privacy-preview") as pending:
        page.locator("#privacyPreview").click()
    body = pending.value.post_data_json
    assert body["files"] == [asset] and uploaded not in str(body)
    modal = page.locator(".privacy-card")
    expect(modal.locator(".privacy-question")).to_have_text(
        "两份文件都按知识库生成外发版，保留工单号。"
    )
    expect(modal.locator("code")).to_have_count(2)
    for term in ("合成团队", "13800000001", "13900001111", "qa@example.test"):
        expect(modal).not_to_contain_text(term)
    assert page.request.get(base + "/api/jobs").json() == []
    assert page.request.get(base + "/api/chats").json() == []
    page.screenshot(path=BASE / ".local/qa/browser/privacy-preview.png", animations="disabled")
    page.set_viewport_size({"width": 390, "height": 830})
    assert modal.evaluate("(el)=>el.scrollWidth<=el.clientWidth+1")
    page.screenshot(path=BASE / ".local/qa/browser/privacy-mobile.png", animations="disabled")
    modal.get_by_role("button", name="返回修改").click()
    expect(page.locator("#prompt")).to_have_value(text)
    expect(page.locator("#attached")).to_contain_text(asset)
    expect(page.locator("#privacyPreview")).to_be_in_viewport()
    if "--live" in sys.argv:
        page.set_viewport_size({"width": 1440, "height": 1000})
        page.locator("#privacyPreview").click()
        modal.get_by_role("button", name="发送本轮").click()
        expect(page.locator(".turn")).to_be_visible(timeout=20000)
        expect(page.locator(".turn")).not_to_have_attribute("data-state", "running", timeout=180000)
        chat = page.request.get(base + "/api/chats/" + page.url.split("#c/")[1]).json()
        record = chat["turns"][0]
        assert record["state"] == "done" and len(record["artifacts"]) == 2, record["answer"]
        data = []
        for artifact in record["artifacts"]:
            data.append(
                page.request.get(
                    base + "/api/chats/" + chat["id"] + "/outputs/" + artifact["id"] + "/download"
                ).body()
            )
        assert any(b"138****0001" in a and b"13900001111" in a for a in data)
        assert any(b"***@example.test" in a for a in data)
        print("Confirmed draft delivered both local content blocks.", record["metrics"])
    assert not errors, errors
    print("Privacy preview and mobile layout passed without creating jobs before submit.")
