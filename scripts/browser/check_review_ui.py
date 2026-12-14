"""Release, correction and recall with the real SDK and a fresh local workspace."""

from pathlib import Path
from playwright.sync_api import expect

BASE = Path(__file__).resolve().parents[2]


def run(page, base):
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.goto(base + "/#files/review")
    mode = page.locator("#reviewMode")
    expect(mode).to_have_attribute("aria-checked", "false")
    mode.click()
    expect(mode).to_have_attribute("aria-checked", "true")
    page.locator("#newChat").click()
    page.locator("#sourcePick").select_option("sample:document")

    def send(text=None):
        count = page.locator(".turn").count()
        if text:
            page.locator("#prompt").fill(text)
        page.locator("#send").click()
        turn = page.locator(".turn").nth(count)
        expect(turn).to_be_visible(timeout=30000)
        expect(turn).not_to_have_attribute("data-state", "running", timeout=180000)
        url = base + "/api/chats/" + page.url.split("#c/")[1]
        result = page.request.get(url).json()["turns"][-1]
        print(
            result["state"],
            [e["name"] for e in result["events"]],
            result["answer"][:180],
            flush=True,
        )
        return result, turn

    initial, turn = send("按知识库生成一份外发清单。")
    assert initial["artifacts"][0]["review_state"] == "pending"
    expect(turn.get_by_text("下载结果")).to_have_count(0)
    original = page.url
    status, _ = send("请查一下工作区现在有几份副本正在等待人工复核？")
    assert any(e["name"] == "review_overview" for e in status["events"])
    assert not status["artifacts"]
    turn.get_by_text("前往复核").click()
    expect(page.locator("#pendingCount")).to_contain_text("1 份")
    page.locator("#reviewReason").fill("手机号全部遮挡。")
    page.locator("[data-decision=rejected]").click()
    expect(page.locator("#reviewDetail .review-state")).to_have_text("已退回")
    page.locator("#reviewDetail").get_by_text("查看对话").click()
    page.locator("[data-rework]").first.click()
    updated, turn = send()
    assert any(e["name"] == "apply_review" for e in updated["events"])
    output = updated["artifacts"][0]
    assert output["revision"] == 2 and output["review_state"] == "pending"
    turn.get_by_text("前往复核").click()
    page.locator("#reviewPreview").click()
    expect(page.locator("#dialogBody")).to_contain_text("手机号=***")
    page.locator("#closeDialog").click()
    page.locator("#reviewReason").fill("已核对脱敏结果")
    page.locator("[data-decision=approved]").click()
    expect(page.locator("[data-decision=revoked]")).to_be_visible()
    page.screenshot(path=BASE / ".local/qa/browser/review-live.png", full_page=True)
    review_url = page.url
    page.goto(original)
    with page.expect_download() as download:
        page.get_by_role("link", name="下载结果", exact=True).click()
    assert "手机号=***".encode() in Path(download.value.path()).read_bytes()
    page.goto(review_url)
    page.locator("#reviewReason").fill("本次外发已结束")
    page.locator("[data-decision=revoked]").click()
    expect(page.locator("#reviewDetail .review-state")).to_have_text("已撤回")
    assert page.request.get(download.value.url).status == 409
    assert not errors, errors
    print("Review flow passed: queue status, rejection, SDK revision, approval, download, recall.")
