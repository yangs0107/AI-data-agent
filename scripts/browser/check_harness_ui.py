"""Opt-in real SDK check of the specialized loop and evidence visible to the user."""

from pathlib import Path
from playwright.sync_api import expect

CAP = Path(__file__).resolve().parents[2] / ".local/qa/browser"


def run(page, base):
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(base + "/#new")
    meta = page.request.get(base + "/api/info").json()
    assert (
        meta["harness"]["runtime"] == "OpenAI Agents SDK"
        and meta["harness"]["native_codex"] is False
    )
    page.locator("#upload").set_input_files(
        {
            "name": "case.txt",
            "mimeType": "text/plain",
            "buffer": "售后协作方为青岚试制，处理站为暮湾站。\n手机=13800000001\n工单号=WO-027".encode(),
        }
    )
    prompt = "按知识库生成外发版，保留工单号，额外遮挡“青岚试制”和“暮湾站”。"
    page.locator("#prompt").fill(prompt)
    with page.expect_response("**/privacy-preview") as info:
        page.locator("#privacyPreview").click()
    before = info.value.json()
    assert before["extra_count"] == 2 and "青岚" not in str(before) and "暮湾" not in str(before)
    page.get_by_role("button", name="发送本轮").click()

    def result(i):
        t = page.locator(".turn").nth(i)
        expect(t).to_be_visible(timeout=25000)
        expect(t).not_to_have_attribute("data-state", "running", timeout=175000)
        url = base + "/api/chats/" + page.url.split("#c/")[1]
        data = page.request.get(url).json()["turns"][i]
        print(
            data["state"],
            [e["name"] for e in data["events"]],
            data["answer"][:120],
            data.get("harness"),
            flush=True,
        )
        assert not any(v in str(data) for v in ("青岚试制", "暮湾站", "13800000001"))
        assert data["harness"]["model_calls"] <= meta["harness"]["limits"]["model_calls"]
        assert data["harness"]["router_calls"] >= 1
        assert data["harness"]["model_calls"] == data["metrics"]["requests"]
        return t, data

    first, data = result(0)
    assert data["state"] == "done" and data["harness"]["file_calls"] >= 1
    assert data["artifacts"][0]["evidence"]["report"]["extra_terms"]["seen"] == 2
    with page.expect_download() as dl:
        first.get_by_role("link", name="下载结果").click()
    raw = Path(dl.value.path()).read_text(encoding="utf-8-sig")
    assert "青岚" not in raw and "暮湾" not in raw and "WO-027" in raw and "138****0001" in raw
    first.locator("details.trace summary").click()
    expect(first.locator(".harness-stats")).to_contain_text("模型耗时")
    page.screenshot(path=CAP / "bounded-agent.png", animations="disabled")
    jobs = page.request.get(base + "/api/jobs").json()
    page.locator("#prompt").fill("你可以做什么工作？")
    page.locator("#send").click()
    _, second = result(1)
    assert second["state"] == "answered" and not second["artifacts"] and not second["work_items"]
    assert second["harness"]["file_calls"] == 0
    assert jobs == page.request.get(base + "/api/jobs").json()
    assert not errors, errors
    print("SDK and tool budget verified, exact masks passed, follow-up did not launch a file job.")
