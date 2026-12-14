"""Browser acceptance from the empty chat. All instructions are entered as messages."""

import os
import sys
from pathlib import Path

from playwright.sync_api import expect

BASE = Path(__file__).resolve().parents[2]
FIX = BASE / "fixtures"
CAP = BASE / ".local" / "qa" / "browser"


def run(page, base):
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.goto(base)
    expect(page.get_by_role("heading", name="你想交付一份怎样的文件？")).to_be_visible()
    live = "--live" in sys.argv
    if live and not os.getenv("OPENAI_API_KEY"):
        raise RuntimeError("实模验收需要 API 密钥。")
    expect(page.locator("#mode")).to_have_value("openai")
    page.screenshot(path=CAP / "chat-home.png", full_page=True)
    timeout = 150000 if live else 45000

    def send(text, wanted, n):
        page.locator("#prompt").fill(text)
        page.get_by_role("button", name="发送消息").click()
        turn = page.locator(".turn").nth(n - 1)
        expect(turn).to_be_visible(timeout=timeout)
        page.wait_for_function(
            "n => { const t=document.querySelectorAll('.turn')[n-1];return t && t.dataset.state!=='running'; }",
            arg=n,
            timeout=timeout,
        )
        assert turn.get_attribute("data-state") == wanted, (
            turn.get_attribute("data-state"),
            turn.inner_text()[-500:],
        )
        return turn

    def download(card):
        with page.expect_download() as dl:
            card.get_by_role("link", name="下载结果").click()
        return Path(dl.value.path()).read_bytes()

    def new():
        page.locator("#newChat").click()
        expect(page.get_by_role("heading", name="你想交付一份怎样的文件？")).to_be_visible()

    send("我有一份清单需要外发。请把手机号全部遮挡，工单号保持原样。", "waiting_file", 1)
    page.locator("#upload").set_input_files(FIX / "contacts.txt")
    t = send("", "done", 2)
    v1 = download(t.locator(".artifact"))
    assert "手机号=***".encode() in v1 and b"13900001111" in v1 and b"***@example.test" in v1
    t = send("请把邮箱也全部遮挡，重新生成。", "done", 3)
    v2 = download(t.locator(".artifact"))
    assert b"example.test" not in v2
    assert download(page.locator(".artifact").first) == v1
    t.get_by_role("button", name="依据").click()
    expect(page.locator("#dialog")).to_be_visible()
    expect(page.locator("#dialogBody")).to_contain_text("v2")
    page.locator("#closeDialog").click()
    t.get_by_role("button", name="预览").click()
    expect(page.locator(".textpreview")).to_contain_text("13900001111")
    page.locator("#closeDialog").click()
    page.reload()
    expect(page.locator(".artifact")).to_have_count(2)
    page.screenshot(path=CAP / "chat-thread.png", full_page=True)
    new()
    p = send(
        "请处理以下内容：联系电话 15010002000，邮箱 lin@example.test。工单号 13900001111。",
        "done",
        1,
    )
    assert b"150****2000" in download(p.locator(".artifact"))
    new()
    page.locator("#upload").set_input_files(
        {
            "name": "attachment.data",
            "mimeType": "application/octet-stream",
            "buffer": (FIX / "contact-card.png").read_bytes(),
        }
    )
    image = send("请自动识别并脱敏这份附件。", "done", 1)
    assert download(image.locator(".artifact")).startswith(b"\x89PNG")
    new()
    video = send("请把示例视频第1到2秒的下半部分遮住，生成外发版。", "done", 1)
    expect(video.locator(".artifact")).to_contain_text("8 帧含遮挡")
    assert b"ftyp" in download(video.locator(".artifact"))[:16]
    cid = page.url.split("#c/")[1]
    before = page.request.get(base + "/api/chats/" + cid).json()["turns"][-1]
    jid = before["artifacts"][0]["job"]
    job_before = page.request.get(base + "/api/jobs/" + jid).json()
    for index, question in enumerate(
        ("你可以做什么工作？", "我只是想了解一下你的本事，具体能帮上哪些忙？"), 2
    ):
        option = page.locator('#mode option[value="deepseek"]')
        if index == 3 and option.count() and not option.is_disabled():
            page.locator("#mode").select_option("deepseek")
        turn = send(question, "answered", index)
        expect(turn.locator(".artifact")).to_have_count(0)
        receipt = page.request.get(base + "/api/chats/" + cid).json()["turns"][-1]
        assert receipt["engine"]["provider"] == page.locator("#mode").input_value()
        assert receipt["scope"] == [] and not receipt["artifacts"]
        assert all(
            ev["name"]
            in ("describe_capabilities", "read_rule_library", "find_files", "agent_decision")
            for ev in receipt["events"]
        )
        job_after = page.request.get(base + "/api/jobs/" + jid).json()
        assert (job_after["updated"], job_after["digest"], len(job_after["events"])) == (
            job_before["updated"],
            job_before["digest"],
            len(job_before["events"]),
        )
    page.locator("#mode").select_option("openai")
    page.locator("#manageModels").click()
    expect(page.locator("#profilePick")).to_contain_text("DeepSeek")
    page.locator("#closeDialog").click()
    new()
    send("按邮箱待确认的规则生成外发版示例联系清单。", "needs_input", 1)
    t = send("邮箱只保留域名，请继续。", "done", 2)
    assert b"***@example.test" in download(t.locator(".artifact"))
    page.locator("[data-nav=rules]").click()
    expect(page.locator("#library")).to_contain_text("合规规则")
    page.locator("[data-nav=files]").click()
    expect(page.locator("#library")).to_contain_text("contacts.txt")
    new()
    page.set_viewport_size({"width": 390, "height": 844})
    expect(page.get_by_role("heading", name="你想交付一份怎样的文件？")).to_be_visible()
    page.locator("#menu").click()
    expect(page.locator("[data-chat]").first).to_be_visible()
    page.locator("#scrim").click(position={"x": 370, "y": 90})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=CAP / "chat-mobile.png", full_page=True)
    assert not errors, errors
    print(
        "Chat UI passed:",
        "live SDK" if live else "offline",
        "capability questions after video produced zero file operations; provider switching, clarification, OCR, timed video, versioned downloads and persisted history.",
    )
