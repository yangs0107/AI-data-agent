"""Exercise the local self-check UI using a disposable workspace."""

import csv
import sys
from pathlib import Path

from playwright.sync_api import expect

CAP = Path(__file__).resolve().parents[2] / ".local" / "qa" / "browser"


def run(page, base):
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(base + "/#rules/quality")
    output = page.locator("#qualityOutput")
    expect(output).to_contain_text("开发机发行前验收")
    expect(output).to_contain_text("当前引擎")
    page.screenshot(path=CAP / "quality-release.png", animations="disabled")
    page.locator("#qualityDetails").click()
    cases = page.locator("#dialogBody .quality-cases")
    page.get_by_label("筛选自检分组").select_option("agent")
    from backend.quality.agent_checks import CASES

    expect(cases.locator("section")).to_have_count(len(CASES))
    expect(cases).to_contain_text("车标和车牌缺少命中时禁止交付")
    expect(cases).to_contain_text("按需加载 Skill 与参考资料")
    expect(cases).to_contain_text("MCP 授权撤销后拒绝旧选择")
    page.get_by_label("筛选自检分组").select_option("forms")
    expect(cases.locator("section")).to_have_count(28)
    page.get_by_label("仅看未通过").check()
    expect(cases).to_contain_text("没有匹配的样例")
    page.locator("#closeDialog").click()
    page.locator("[data-check-mode=full]").click()
    expect(page.locator("#qualityProgress")).to_be_visible(timeout=20000)
    page.locator("#qualityCancel").click()
    expect(output).to_contain_text("已停止", timeout=55000)
    if "--live" in sys.argv:
        page.locator("#newChat").click()

        def send(text, i):
            page.locator("#prompt").fill(text)
            page.locator("#send").click()
            turn = page.locator(".turn").nth(i)
            expect(turn).to_be_visible(timeout=20000)
            expect(turn).not_to_have_attribute("data-state", "running", timeout=170000)
            last = page.request.get(base + "/api/chats/" + page.url.split("#c/")[1]).json()[
                "turns"
            ][i]
            print(
                last["state"], [e["name"] for e in last["events"]], last["answer"][:155], flush=True
            )
            assert last["state"] == "answered" and not last["artifacts"]
            return turn, last

        turn, result = send("请用平台内置的合成资料立即运行一次快速自检。", 0)
        assert result["self_check"]["state"] == "done"
        assert result["self_check"]["total"] == result["self_check"]["passed"]
        _, snapshot = send("只查询最近一次本机自检结果，通过了多少例？不要重新运行。", 1)
        assert any(e["name"] == "quality_results" for e in snapshot["events"])
        assert not snapshot.get("self_check")
        turn.get_by_role("link", name="查看自检记录").click()
    else:
        page.locator("[data-check-mode=quick]").click()
        expect(page.locator("#qualityProgress")).to_be_visible()
    expect(output).to_contain_text("本机 · 快速自检", timeout=100000)
    expect(output).to_contain_text("全部通过")
    with page.expect_download() as saved:
        page.get_by_role("link", name="导出 CSV").click()
    with Path(saved.value.path()).open(encoding="utf-8-sig") as stream:
        table = list(csv.reader(stream))
    runs = page.request.get(base + "/api/quality").json()["items"]
    assert len(runs) == 2 and runs[0]["state"] == "done" and runs[1]["state"] == "cancelled"
    assert len(table) == runs[0]["total"] + 1
    assert not page.request.get(base + "/api/jobs").json()
    assert not page.request.get(base + "/api/reviews").json()["items"]
    if "--full" in sys.argv:
        page.locator("[data-check-mode=full]").click()
        expect(page.locator("#qualityProgress")).to_be_visible()
        expect(output).to_contain_text("本机 · 完整自检", timeout=500000)
        expect(output).to_contain_text("全部通过")
        status = page.request.get(base + "/api/quality").json()
        newest = status["items"][0]
        assert newest["state"] == "done" and newest["passed"] == status["release"]["total"]
        assert not page.request.get(base + "/api/jobs").json()
        assert not page.request.get(base + "/api/reviews").json()["items"]
        page.screenshot(path=CAP / "quality-full-local.png", animations="disabled")
        print("Full local browser run", newest["passed"], "passed", flush=True)
    page.set_viewport_size({"width": 390, "height": 850})
    assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
    page.screenshot(path=CAP / "quality-mobile.png", animations="disabled")
    assert not errors, errors
    print("Isolated self-check, cancellation, quick results and export passed.", len(table) - 1)
