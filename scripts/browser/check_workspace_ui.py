"""Exercise the four product pages against an isolated store, using one real SDK automation."""

import sys
from pathlib import Path
from playwright.sync_api import expect

ROOT = Path(__file__).resolve().parents[2]
CAP = ROOT / ".local/qa/browser"


def run(page, base):
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(base)
    expect(page.get_by_role("heading", name="聊天", exact=True)).to_be_visible()
    expect(page.locator("[data-nav]")).to_have_count(4)
    page.locator("[data-nav=rules]").click()
    expect(page.get_by_role("heading", name="合规规则")).to_be_visible()
    page.screenshot(path=CAP / "capabilities.png")
    page.get_by_role("button", name="新增规则").click()
    page.get_by_label("规则名称").fill("验收字段")
    page.get_by_label("自定义列名").fill("验收列")
    page.get_by_role("button", name="保存", exact=True).click()
    card = page.locator(".rulecard").filter(has_text="验收字段")
    expect(card).to_contain_text("已启用")
    card.get_by_role("button", name="停用").click()
    expect(card).to_contain_text("已停用")
    page.get_by_role("button", name="Skills", exact=True).click()
    expect(page.locator("#caps")).to_contain_text("外发文件脱敏与核验")
    page.get_by_role("button", name="MCP 集成").click()
    page.get_by_role("button", name="检测连接").click()
    expect(page.locator("#probeResult")).to_contain_text("list_rules")
    page.locator("[data-nav=files]").click()
    with page.expect_file_chooser() as fc:
        page.get_by_role("button", name="上传文件").click()
    fc.value.set_files(ROOT / "fixtures" / "contacts.txt")
    expect(page.locator("#rows")).to_contain_text("contacts.txt")
    page.get_by_role("button", name="新增项目").click()
    page.get_by_label("项目名").fill("浏览器试点")
    page.get_by_role("button", name="保存", exact=True).click()
    expect(page.locator("#filters select[name=project]")).to_contain_text("浏览器试点")
    page.locator("[data-file]").first.check()
    page.get_by_role("button", name="批量归类").click()
    page.get_by_label("目标项目").select_option(label="浏览器试点")
    page.get_by_role("button", name="保存", exact=True).click()
    expect(page.locator("#rows")).to_contain_text("浏览器试点")
    page.screenshot(path=CAP / "backoffice.png")
    page.get_by_role("button", name="数据脱敏场景管理").click()
    expect(page.locator("#deskcontent")).to_contain_text("视频脱敏")
    page.get_by_role("button", name="运营", exact=True).click()
    expect(page.locator("#deskcontent")).to_contain_text("最近回执")
    page.locator("[data-nav=automations]").click()
    expect(page.get_by_role("heading", name="我的任务")).to_be_visible()
    online = page.request.get(base + "/api/info").json()["sdk_available"]
    if not online:
        expect(page.locator(".automation-notice")).to_contain_text("已配置的模型")
        expect(page.get_by_role("button", name="新建任务")).to_have_count(0)
        expect(page.locator(".taskrow")).to_have_count(2)
        expect(page.locator(".taskrow").first).to_contain_text("待配置")
        page.get_by_role("button", name="配置模型").click()
        expect(page.locator("#profileForm")).to_be_visible()
        page.get_by_label("模型 ID").fill("bad model id")
        page.get_by_role("button", name="保存接入").click()
        expect(page.locator("#dialog #toast")).to_be_visible()
        page.locator("#closeDialog").click()
        page.locator("[data-nav=chat]").click()
        expect(page.locator("#offlineNotice")).to_be_visible()
        expect(page.locator("#offlineNotice a")).to_have_attribute("href", "/workbench")
        page.locator("#prompt").fill("合成检查消息")
        expect(page.locator("#send")).to_be_disabled()
        page.set_viewport_size({"width": 390, "height": 844})
        expect(page.locator("#privacyPreview")).to_be_in_viewport()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=CAP / "disconnected-phone.png", animations="disabled")
        assert not errors, errors
        print(
            "Four pages, MCP, offline tools, inline configuration errors and unavailable model states passed."
        )
        return
    page.get_by_role("button", name="新建任务").click()
    page.get_by_label("任务名称").fill("验收外发清单")
    page.get_by_label("业务要求").fill("按标准外发规则生成并核验联系清单。")
    page.get_by_role("button", name="保存", exact=True).click()
    task = page.locator(".taskrow").filter(has_text="验收外发清单")
    expect(task).to_contain_text("已启用")
    task.get_by_role("button", name="暂停").click()
    expect(task).to_contain_text("已暂停")
    task.get_by_role("button", name="启用", exact=True).click()
    expect(task).to_contain_text("已启用")
    page.screenshot(path=CAP / "automations.png")
    if "--live" in sys.argv:
        task.get_by_role("button", name="运行").click()
        expect(task).to_contain_text("已完成 1 次", timeout=120000)
        task.get_by_role("link", name="查看回执").click()
        expect(page.locator(".artifact")).to_be_visible()
        with page.expect_download() as result:
            page.get_by_role("link", name="下载结果").click()
        data = Path(result.value.path()).read_bytes()
        assert b"138****0001" in data and b"13900001111" in data
        page.screenshot(path=CAP / "platform-chat.png")
    page.set_viewport_size({"width": 390, "height": 844})
    page.locator("#menu").click()
    page.locator("[data-nav=files]").click()
    expect(page.locator("#rows")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert not errors, errors
    print(
        "Verified four workspace pages, project assignment, rule controls, MCP and automation lifecycle."
    )
