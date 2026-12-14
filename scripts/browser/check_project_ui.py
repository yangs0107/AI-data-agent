"""Project selection, semantic search, status rollup and quantitative operation receipts."""

from pathlib import Path
import sys

from playwright.sync_api import expect

BASE = Path(__file__).resolve().parents[2]


def run(page, base):
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(base + "/#files")
    files = [BASE / "fixtures/contacts.txt", BASE / "fixtures/contacts.csv"]
    with page.expect_file_chooser() as choose:
        page.get_by_role("button", name="上传文件").click()
    choose.value.set_files(files)
    expect(page.locator("[data-file]")).to_have_count(2)
    page.get_by_role("button", name="新增项目").click()
    page.get_by_label("项目名").fill("售后回访")
    page.get_by_role("button", name="保存", exact=True).click()
    expect(page.locator("#filters select[name=project]")).to_contain_text("售后回访")
    for el in page.locator("[data-file]").all():
        el.check()
    page.get_by_role("button", name="批量归类").click()
    page.get_by_label("目标项目").select_option(label="售后回访")
    page.get_by_role("button", name="保存", exact=True).click()
    expect(page.locator("#rows")).to_contain_text("售后回访")
    for el in page.locator("[data-file]").all():
        el.check()
    page.locator("[data-act=batchChat]").click()
    expect(page.locator("[data-stored]")).to_have_count(2)
    expect(page.locator("#prompt")).to_have_value("按知识库分别生成这 2 份文件的外发版。")
    page.locator("[data-cut^=reuse-]").first.click()
    expect(page.locator("[data-stored]")).to_have_count(1)
    page.locator("#newChat").click()
    expect(page.locator("[data-stored]")).to_have_count(0)
    if "--live" in sys.argv:

        def send(text):
            count = page.locator(".turn").count()
            page.locator("#prompt").fill(text)
            page.locator("#send").click()
            turn = page.locator(".turn").nth(count)
            expect(turn).to_be_visible(timeout=18000)
            expect(turn).not_to_have_attribute("data-state", "running", timeout=210000)
            receipt = page.request.get(base + "/api/chats/" + page.url.split("#c/")[1]).json()[
                "turns"
            ][count]
            print(
                receipt["state"],
                [e["name"] for e in receipt["events"]],
                receipt["metrics"],
                receipt["answer"][:160],
                flush=True,
            )
            return receipt

        inspection = send(
            "只查文件库里“售后回访”项目现在有多少份待处理文件，告诉我数量，先别执行。"
        )
        assert inspection["state"] == "answered" and not inspection["artifacts"]
        assert any(
            e["name"] in ("workspace_overview", "search_library") for e in inspection["events"]
        )
        assert len(page.request.get(base + "/api/jobs").json()) == 2
        processed = send(
            "请从文件库里找出“售后回访”项目中待处理的 CSV，只为它生成外发版，保留工单号。"
        )
        assert processed["state"] == "done" and len(processed["artifacts"]) == 1
        assert processed["artifacts"][0]["filename"].endswith(".csv")
        status = page.request.get(base + "/api/portal").json()
        assert {f["ext"]: f["state"] for f in status["files"]} == {
            "csv": "verified",
            "txt": "ready",
        }
        assert status["outputs"][0]["project_name"] == "售后回访"
        saved = page.request.get(base + status["outputs"][0]["url"]).body()
        assert b"138****0001" in saved and b"13900001111" in saved
        page.screenshot(path=BASE / ".local/qa/browser/project-query.png")
        assert processed["metrics"]["requests"] >= 2 and processed["metrics"]["total_tokens"] > 0
        usage = send("请查询今天工作区的运营统计，已记录多少次模型请求，用了多少 Token？")
        assert usage["state"] == "answered" and any(
            e["name"] == "operation_summary" for e in usage["events"]
        )
        page.locator("[data-nav=files]").click()
        page.get_by_role("button", name="运营", exact=True).click()
        expect(page.locator("#opsSummary")).to_contain_text("Token")
        page.locator("#opsState").select_option("done")
        expect(page.locator("[data-receipt]")).to_have_count(1)
        page.screenshot(path=BASE / ".local/qa/browser/metrics.png", full_page=True)
        with page.expect_download() as download:
            page.locator("#opsExport").click()
        csv = Path(download.value.path()).read_text(encoding="utf-8-sig")
        assert "售后回访" not in csv and str(processed["metrics"]["total_tokens"]) in csv
        page.locator("[data-receipt]").click()
        expect(page.locator(".turn.located")).to_have_attribute("data-turnid", processed["id"])
    assert not errors, errors
    print("Project file selection and requested query checks passed.")
