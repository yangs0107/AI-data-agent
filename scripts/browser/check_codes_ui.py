"""A model-drafted rule applies to its attachment. Only the explicit save changes the workspace."""

import sys
from pathlib import Path

from playwright.sync_api import expect

BASE = Path(__file__).resolve().parents[2]


def run(page, base):
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    live = "--live" in sys.argv
    if live:
        page.goto(base + "/#new")
        source = "供应商编号,手机号,工单号\nSUP-004201,13800000001,13900001111\n"
        page.locator("#upload").set_input_files(
            {"name": "daily.csv", "mimeType": "text/csv", "buffer": source.encode()}
        )
        page.locator("#prompt").fill(
            "请把这份清单里以 SUP- 开头、后接 6 位数字的供应商编号全部遮挡，其他字段按知识库执行，生成外发版。先不要保存为全局规则。"
        )
        page.locator("#send").click()
        turn = page.locator(".turn")
        expect(turn).to_be_visible(timeout=20000)
        expect(turn).not_to_have_attribute("data-state", "running", timeout=175000)
        result = page.request.get(base + "/api/chats/" + page.url.split("#c/")[1]).json()["turns"][
            -1
        ]
        print(
            result["state"],
            [e["name"] for e in result["events"]],
            result["answer"][:190],
            flush=True,
        )
        assert result["state"] == "done"
        assert result["artifacts"][0]["evidence"]["report"]["private_hits"] == {"业务编码": 1}
        assert any(e["name"] == "draft_code_rule" for e in result["events"])
        with page.expect_download() as dl:
            turn.get_by_role("link", name="下载结果").click()
        data = Path(dl.value.path()).read_bytes()
        assert b"***,138****0001,13900001111" in data and b"SUP-004201" not in data
        assert not page.request.get(base + "/api/code-rules").json()
        page.screenshot(path=BASE / ".local/qa/browser/code-draft.png", animations="disabled")
        turn.locator("[data-code-draft]").click()
        expect(page.locator("#codeEditor [name=prefix]")).to_have_value("SUP-")
    else:
        page.goto(base + "/#rules/codes")
        page.locator("#addCode").click()
        page.locator("#codeEditor [name=prefix]").fill("SUP-")
    form = page.locator("#codeEditor")
    form.get_by_label("规则名称").fill("供应商编号")
    form.get_by_label("本地试算").fill("编号 SUP-123456 对照 SUP-1234567")
    page.locator("#testCode").click()
    expect(page.locator("#codeResult")).to_contain_text("编号 *** 对照 SUP-1234567")
    page.set_viewport_size({"width": 390, "height": 860})
    expect(form.locator("button[type=submit]")).to_be_in_viewport()
    page.screenshot(path=BASE / ".local/qa/browser/code-mobile.png", animations="disabled")
    form.locator("button[type=submit]").click()
    expect(page.locator("#dialog")).not_to_be_visible()
    page.set_viewport_size({"width": 1440, "height": 1000})
    page.goto(base + "/#rules/codes")
    expect(page.locator("[data-code-id]")).to_contain_text("已启用")
    page.locator("[data-code-toggle]").click()
    expect(page.locator("[data-code-id]")).to_contain_text("已停用")
    page.locator("[data-code-toggle]").click()
    expect(page.locator("[data-code-id]")).to_contain_text("v3")
    page.locator("[data-code-edit]").click()
    expect(form.locator("[name=width]")).to_have_value("6")
    page.locator("#closeDialog").click()
    page.screenshot(path=BASE / ".local/qa/browser/code-center.png", animations="disabled")
    assert not errors, errors
    print("Business code trial, versioning, activation and requested delivery passed.")
