"""Project-specific rule and release requirements across the workbench and chat."""

import sys
from pathlib import Path

from playwright.sync_api import expect

BASE = Path(__file__).resolve().parents[2]


def run(page, base):
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    job = page.request.post(base + "/api/samples/document").json()["id"]
    page.goto(base + "/#files/projects")
    page.get_by_role("button", name="新增项目").click()
    page.get_by_label("项目名").fill("供应商外发")
    page.get_by_role("button", name="保存", exact=True).click()
    page.get_by_role("button", name="编辑要求").click()
    dialog = page.locator("#dialog")
    dialog.get_by_label("手机号", exact=True).check()
    dialog.get_by_label("邮箱", exact=True).check()
    dialog.get_by_label("本项目所有新副本都须人工复核").check()
    dialog.get_by_role("button", name="保存要求").click()
    expect(page.locator(".project-card")).to_contain_text("要求 v1")
    page.get_by_role("button", name="文件工作区", exact=True).click()
    page.locator("[data-file]").check()
    page.get_by_role("button", name="批量归类").click()
    page.get_by_label("目标项目").select_option(label="供应商外发")
    page.get_by_role("button", name="保存", exact=True).click()
    expect(page.locator("#rows")).to_contain_text("供应商外发")
    page.get_by_role("button", name="项目要求", exact=True).click()
    expect(page.locator(".project-card")).to_contain_text("1 份源文件")
    expect(page.locator(".project-card")).to_contain_text("手机号、邮箱")
    expect(page.locator(".project-card")).to_contain_text("须人工复核")
    page.get_by_role("button", name="编辑要求").click()
    page.locator(".project-history summary").click()
    expect(page.locator(".project-history")).to_contain_text("v1")
    page.screenshot(path=BASE / ".local/qa/browser/project-requirements.png")
    page.set_viewport_size({"width": 390, "height": 850})
    expect(dialog.get_by_role("button", name="保存要求")).to_be_in_viewport()
    assert dialog.evaluate("(d)=>d.scrollWidth<=d.clientWidth+1")
    page.screenshot(
        path=BASE / ".local/qa/browser/project-requirements-mobile.png", animations="disabled"
    )
    page.locator("#closeDialog").click()
    page.set_viewport_size({"width": 1440, "height": 1000})
    if "--live" in sys.argv:
        page.locator("#newChat").click()

        def send(text):
            index = page.locator(".turn").count()
            page.locator("#prompt").fill(text)
            page.locator("#send").click()
            turn = page.locator(".turn").nth(index)
            expect(turn).to_be_visible(timeout=25000)
            expect(turn).not_to_have_attribute("data-state", "running", timeout=200000)
            data = page.request.get(base + "/api/chats/" + page.url.split("#c/")[1]).json()[
                "turns"
            ][index]
            print(
                data["action"],
                data["state"],
                data["answer"][:200],
                [e["name"] for e in data["events"]],
                flush=True,
            )
            return data, turn

        answer, _ = send("查询供应商外发项目有哪些字段必须全遮，是否需要人工复核？先不要处理。")
        assert not answer["artifacts"] and any(
            e["name"] == "workspace_overview" for e in answer["events"]
        )
        assert "手机" in answer["answer"] and (
            "邮箱" in answer["answer"] or "邮件" in answer["answer"]
        )
        result, card = send(
            "请在文件库找出供应商外发项目中待处理的 TXT，按项目和知识库要求生成外发版。"
        )
        assert result["state"] == "done"
        assert len(result["artifacts"]) == 1 and result["artifacts"][0]["review_state"] == "pending"
        job = result["artifacts"][0]["job"]
        card.get_by_text("前往复核").click()
    else:
        page.goto(base + "/#files/review")
        expect(page.locator("#reviewMode")).to_have_attribute("aria-checked", "false")
        expect(page.locator("#pendingCount")).to_contain_text("0 份")
        response = page.request.post(f"{base}/api/jobs/{job}/execute", data={})
        assert response.status == 202
        import time

        limit = time.monotonic() + 25
        while True:
            record = page.request.get(f"{base}/api/jobs/{job}").json()
            if record["state"] != "running":
                break
            if time.monotonic() > limit:
                raise TimeoutError("local job")
            page.wait_for_timeout(80)
        assert record["state"] == "verified" and record["review_state"] == "pending", record[
            "progress"
        ]
        snapshot = page.request.get(base + "/api/reviews").json()
        assert len(snapshot["items"]) == 1 and snapshot["items"][0]["state"] == "pending"
    expect(page.locator("#reviewMode")).to_have_attribute("aria-checked", "false")
    expect(page.locator("#reviewDetail")).to_contain_text("须人工复核", timeout=14000)
    assert page.request.get(f"{base}/api/jobs/{job}/download").status == 409
    page.locator("#reviewPreview").click()
    expect(page.locator("#dialogBody")).to_contain_text("手机号=***")
    expect(page.locator("#dialogBody")).not_to_contain_text("example.test")
    page.locator("#closeDialog").click()
    page.locator("[data-decision=approved]").click()
    expect(page.locator("[data-decision=revoked]")).to_be_visible()
    data = page.request.get(f"{base}/api/jobs/{job}/download").body()
    assert b"13900001111" in data and b"example.test" not in data and b"138****0001" not in data
    assert not errors, errors
    print("Project requirements, review and release verified.")
