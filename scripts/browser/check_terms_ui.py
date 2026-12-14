"""Vocabulary acceptance with synthetic terms only, in an isolated workspace."""

from pathlib import Path
import sys

from playwright.sync_api import expect

BASE = Path(__file__).resolve().parents[2]


def run(page, base):
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(base + "/#rules/terms")
    page.locator("#addTerm").click()
    form = page.locator("#termEditor")
    form.locator("[name=category]").select_option("company")
    form.locator("[name=forms]").fill("合成星河研究所\n合成星河\nNebula-19")
    form.locator("[name=method]").select_option("alias")
    form.locator("[type=submit]").click()
    expect(page.locator(".term-row")).to_contain_text("3 种写法")
    data = page.request.get(base + "/api/terms").json()["items"][0]
    code = "〔机构·" + data["token"] + "〕"
    page.locator("#tryTerms textarea").fill(
        "合成星河研究所和 NEBULA-19 是同一机构。手机 13800000001。"
    )
    page.locator("#tryTerms button").click()
    result = page.locator("#termResult pre")
    expect(result).to_contain_text(code)
    assert result.inner_text().count(code) == 2
    assert "138****0001" in result.inner_text()
    page.locator("#termQuery").fill("nebula")
    page.locator("#findTerms").click()
    expect(page.locator(".term-row")).to_have_count(1)
    page.screenshot(path=BASE / ".local/qa/browser/term-library.png")
    page.locator("[data-term-toggle]").click()
    expect(page.locator(".term-row")).to_contain_text("已停用")
    page.locator("[data-term-toggle]").click()
    expect(page.locator(".term-row")).to_contain_text("已启用")
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
    page.set_viewport_size({"width": 1440, "height": 1000})
    if "--live" in sys.argv:
        page.locator("#newChat").click()
        page.locator("#prompt").fill(
            "请生成外发版，原文：合成星河研究所与 Nebula-19 为同一机构。工单号 WO-202。"
        )
        page.locator("#send").click()
        turn = page.locator(".turn").last
        expect(turn).to_have_attribute("data-state", "done", timeout=150000)
        with page.expect_download() as dl:
            turn.get_by_role("link", name="下载结果").click()
        text = Path(dl.value.path()).read_text(encoding="utf-8-sig")
        assert text.count(code) == 2 and "WO-202" in text
        assert "合成星河" not in turn.inner_text()
        turn.locator("[data-evidence]").click()
        expect(page.locator("#dialogBody")).to_contain_text("机构词 2 处")
        page.locator("#closeDialog").click()
    assert not errors, errors
    print("Vocabulary: edit, search, enable, preview, mobile and requested delivery passed.")
