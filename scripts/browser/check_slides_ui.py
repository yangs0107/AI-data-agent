"""Exercise editable slides, a hidden raster page, download, preview and review controls."""

import sys
from pathlib import Path
from zipfile import ZipFile

from playwright.sync_api import expect
from pptx import Presentation

ROOT = Path(__file__).resolve().parents[2]
CAP = ROOT / ".local/qa/browser"


def verify_file(path):
    with ZipFile(path) as package:
        assert package.testzip() is None
        assert not any("notesSlides" in n or "thumbnail" in n for n in package.namelist())
        xml = b"".join(package.read(n) for n in package.namelist() if n.endswith((".xml", ".rels")))
        assert b"13800000001" not in xml and b"qa@example.test" not in xml
        assert b"138****0001" in xml and b"13900001111" in xml
        assert b"13700001234" not in xml
    output = Presentation(path)
    assert len(output.slides) == 3
    assert output.slides[2]._element.get("show") == "0"
    assert any(s.has_table for s in output.slides[1].shapes)


def run(page, base):
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    if "--live" in sys.argv:
        page.goto(base + "/#new")
        page.locator("#sourcePick").select_option("sample:pptx")

        def send(text, i):
            page.locator("#prompt").fill(text)
            page.locator("#send").click()
            turn = page.locator(".turn").nth(i)
            expect(turn).to_be_visible(timeout=25000)
            expect(turn).not_to_have_attribute("data-state", "running", timeout=200000)
            chat = page.request.get(base + "/api/chats/" + page.url.split("#c/")[1]).json()
            result = chat["turns"][i]
            print(
                result["state"],
                [e["name"] for e in result["events"]],
                result["answer"][:190],
                flush=True,
            )
            return turn, result

        turn, result = send(
            "先只检查第 3 张幻灯片的图片里检测到什么，以及这张是否是隐藏页。不要生成。", 0
        )
        assert result["state"] == "answered" and not result["artifacts"]
        assert any(e["name"] == "inspect_document_part" for e in result["events"])
        turn.locator("[data-checks]").click()
        expect(page.locator("#dialogBody")).to_contain_text("隐藏页")
        expect(page.locator("#dialogBody")).to_contain_text("手机号")
        page.locator("#closeDialog").click()
        turn, result = send(
            "现在按知识库生成整份演示文稿的外发版，包含隐藏页和内嵌图，保留工单号。", 1
        )
        assert result["state"] == "done" and result["artifacts"][0]["filename"].endswith(".pptx")
        with page.expect_download() as dl:
            turn.get_by_role("link", name="下载结果").click()
        verify_file(dl.value.path())
        turn.locator("[data-preview]").click()
    else:
        page.goto(base + "/workbench")
        page.locator("[data-kind=document]").click()
        page.locator("#upload").set_input_files(ROOT / "fixtures/service-brief.pptx")
        page.locator("#run").click()
        expect(page.locator(".status.verified")).to_be_visible(timeout=55000)
        expect(page.locator("#docPreview .slide-page")).to_contain_text("138****0001")
        with page.expect_download() as dl:
            page.get_by_role("link", name="下载外发版").click()
        verify_file(dl.value.path())
        page.goto(base + "/#files/review")
        page.locator("#reviewPreview").click()
    shell = page.locator("#dialog .doc-reader")
    expect(shell.locator(".doc-format")).to_have_text("PPTX")
    expect(shell.locator(".slide-page")).to_contain_text("138****0001")
    expect(shell.locator(".slide-page")).to_contain_text("13900001111")
    page.screenshot(path=CAP / "slide-first.png", animations="disabled")
    shell.get_by_role("button", name="下一页").click()
    expect(shell.locator(".slide-grid")).to_contain_text("138****0002")
    expect(shell.locator(".slide-grid")).to_contain_text("***@example.test")
    page.screenshot(path=CAP / "slide-table.png", animations="disabled")
    shell.get_by_role("button", name="下一页").click()
    expect(shell.locator(".slide-hidden")).to_be_visible()
    page.wait_for_function("document.querySelector('#dialog .slide-photo')?.naturalWidth>0")
    page.screenshot(path=CAP / "slide-hidden.png", animations="disabled")
    page.set_viewport_size({"width": 390, "height": 850})
    shell.get_by_role("button", name="放大").click()
    expect(shell.locator(".zoom-slide")).to_have_count(1)
    assert shell.locator(".doc-view").evaluate("(v)=>v.scrollWidth>v.clientWidth")
    shell.get_by_role("button", name="适应宽度").click()
    shell.locator("summary").click()
    expect(shell.locator(".slide-summary")).to_contain_text("图中联系方式")
    page.screenshot(path=CAP / "slide-phone.png", animations="disabled")
    assert not errors, errors
    print("Editable slides, table, hidden picture, metadata and narrow-screen preview passed.")
