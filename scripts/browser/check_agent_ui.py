"""Verify multi-file action selection, recovery and historical tools with synthetic files."""

from pathlib import Path
from zipfile import ZipFile

from playwright.sync_api import expect

BASE = Path(__file__).resolve().parents[2]


def run(page, base):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(base + "/#new")
    prompt = page.locator("#prompt")

    def receipt():
        cid = page.url.split("#c/")[1]
        return page.request.get(base + "/api/chats/" + cid).json()["turns"][-1]

    def send(text, state, stop=False):
        count = page.locator(".turn").count()
        prompt.fill(text)
        page.locator("#send").click()
        turn = page.locator(".turn").nth(count)
        if stop:
            page.locator("#stopTurn").click(timeout=15000)
        expect(turn).to_be_visible(timeout=30000)
        expect(turn).not_to_have_attribute("data-state", "running", timeout=240000)
        result = receipt()
        print(
            result["action"],
            result["state"],
            [i["state"] for i in result["work_items"]],
            [e["name"] for e in result["events"]],
            flush=True,
        )
        assert result["state"] == state, result["answer"][:400]
        return result

    expect(prompt).to_be_visible()
    page.locator("#upload").set_input_files(
        [BASE / "fixtures/contacts.txt", BASE / "fixtures/contacts.csv"]
    )
    first = send(
        "第一份 contacts.txt 的手机号全部遮挡，生成外发版。第二份 contacts.csv 只检查有哪些字段，先不要生成文件。",
        "done",
    )
    states = {item["filename"]: item["state"] for item in first["work_items"]}
    assert states == {"contacts.txt": "verified", "contacts.csv": "answered"}, states
    assert len(first["artifacts"]) == 1
    page.locator(".artifact [data-evidence]").first.click()
    page.locator("[data-base-version='1']").click()
    expect(prompt).to_have_value("请沿用附件 F1 第 1 版的字段规则，生成新版。")
    assert first["artifacts"][0]["evidence"]["effective_methods"]["手机号"] == "redact", first[
        "artifacts"
    ][0]["evidence"]["effective_methods"]
    first_data = page.request.get(
        base
        + "/api/chats/"
        + page.url.split("#c/")[1]
        + "/outputs/"
        + first["artifacts"][0]["id"]
        + "/download"
    ).body()
    assert "手机号=***".encode() in first_data and b"***@example.test" in first_data
    second = send("只修改 contacts.txt，沿用第一版，把邮箱也全部遮挡，生成第二版。", "done")
    assert second["artifacts"][0]["revision"] == 2
    assert second["artifacts"][0]["evidence"]["report"]["rules_revision"] == 1
    second_data = page.request.get(
        base
        + "/api/chats/"
        + page.url.split("#c/")[1]
        + "/outputs/"
        + second["artifacts"][0]["id"]
        + "/download"
    ).body()
    assert "手机号=***".encode() in second_data and b"example.test" not in second_data
    again = send(
        "请比较 contacts.txt 第一版、第二版的规则差异，再把这两份历史副本一起发给我。直接取回原版本，不要重做。",
        "done",
    )
    assert any(e["name"] == "compare_deliveries" for e in again["events"])
    assert {a["id"] for a in again["artifacts"] if a.get("reused")} == {
        first["artifacts"][0]["id"],
        second["artifacts"][0]["id"],
    }
    with page.expect_download() as dl:
        page.locator("[data-batch]").last.click()
    with ZipFile(dl.value.path()) as archive:
        files = [archive.read(n) for n in archive.namelist()]
        assert len(files) == 2 and all("手机号=***".encode() in f for f in files)
        assert sum(b"***@example.test" in f for f in files) == 1
    page.screenshot(path=BASE / ".local/qa/browser/agent-versions.png")
    page.locator("#newChat").click()
    expect(page.locator(".turn")).to_have_count(0)
    page.locator("#upload").set_input_files(
        [
            {"name": "甲.txt", "mimeType": "text/plain", "buffer": "手机=13800000001".encode()},
            {"name": "乙.txt", "mimeType": "text/plain", "buffer": "部门=测试部".encode()},
        ]
    )
    pending = send("两份附件分别按知识库脱敏并生成外发版，缺规则的那份请向我确认。", "needs_input")
    assert len(pending["artifacts"]) == 1 and len(pending["work_items"]) == 2
    page.locator("[data-suggestion]").filter(has_text="全部遮挡").first.click()
    reply = prompt.input_value()
    assert "部门" in reply
    done = send(reply, "done")
    assert [i["filename"] for i in done["work_items"]] == ["乙.txt"]
    assert done["artifacts"][0]["revision"] == 1
    page.screenshot(path=BASE / ".local/qa/browser/agent-continue.png")
    stopped = send("重新生成这两份外发文件。", "cancelled", stop=True)
    assert not stopped["artifacts"]
    assert not errors, errors
    print("Agent UI passed: separate actions, comparison, ZIP, resume, cancellation.")
