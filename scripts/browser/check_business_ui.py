"""Browser-level verification with the sample selectors exposed to end users."""

from pathlib import Path
from zipfile import ZipFile

from playwright.sync_api import expect

ROOT = Path(__file__).resolve().parents[2]
FIX = ROOT / "fixtures"
CAP = ROOT / ".local/qa/browser"


def run(page, base):
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(base + "/#new")
    picker = page.locator("#sourcePick")
    expect(picker.locator("optgroup option")).to_have_count(7)
    page.goto(base + "/workbench")
    for kind, name in [
        ("xlsx", "service-contacts.xlsx"),
        ("docx", "service-record.docx"),
        ("pdf", "service-record.pdf"),
    ]:
        page.locator("[data-nav=home]").click()
        page.locator("[data-kind=document]").click()
        page.locator("#upload").set_input_files(FIX / name)
        page.locator("#run").click()
        expect(page.locator(".status.verified")).to_be_visible(timeout=60000)
        view = page.locator("#docPreview")
        expect(view.locator(".doc-format")).to_have_text(kind.upper())
        if kind == "xlsx":
            expect(view.locator('[data-cell="C3"]')).to_have_text("138****0001")
            view.get_by_label("选择预览内容").select_option("2")
            expect(view.locator('[data-cell="B2"]')).to_have_text("138****0009")
            expect(view.locator('[data-cell="C2"]')).to_have_text("***")
        elif kind == "docx":
            expect(view.locator(".doc-paper")).to_contain_text("***@example.test")
            view.get_by_label("选择预览内容").select_option("-1")
            page.wait_for_function("document.querySelector('#docPreview img')?.naturalWidth>0")
        else:
            page.wait_for_function("document.querySelector('#docPreview img')?.naturalWidth>0")
            view.get_by_text("下一页").click()
            expect(view.locator("img")).to_have_attribute("alt", "脱敏 PDF 第 2 页")
            page.wait_for_function("document.querySelector('#docPreview img')?.naturalWidth>0")
        with page.expect_download() as download:
            page.get_by_role("link", name="下载外发版").click()
        result = download.value
        assert result.suggested_filename.endswith("." + kind)
        if kind == "pdf":
            assert Path(result.path()).read_bytes().startswith(b"%PDF-")
        else:
            with ZipFile(result.path()) as package:
                assert package.testzip() is None
        page.screenshot(path=CAP / f"document-{kind}.png", full_page=True)
        print("Verified", kind, "browser upload, preview and download.", flush=True)
    page.goto(base + "/#files/review")
    expect(page.locator("[data-review-id]")).to_have_count(3)
    page.locator("[data-review-id]").filter(has_text="xlsx").click()
    page.locator("#reviewPreview").click()
    expect(page.locator('[data-cell="C3"]')).to_have_text("138****0001")
    page.screenshot(path=CAP / "review-workbook.png")
    page.set_viewport_size({"width": 390, "height": 844})
    expect(page.locator(".doc-grid")).to_be_visible()
    assert page.evaluate(
        "document.documentElement.scrollWidth<=innerWidth && document.querySelector('dialog').scrollWidth<=document.querySelector('dialog').clientWidth+1"
    )
    page.screenshot(path=CAP / "review-workbook-mobile.png")
    assert not errors, errors
    print("Multi-format review on desktop and mobile passed.")


def live(page, base):
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(base + "/#new")
    page.locator("#sourcePick").select_option("sample:pdf")

    def send(text):
        old = page.locator(".turn").count()
        page.locator("#prompt").fill(text)
        page.locator("#send").click()
        el = page.locator(".turn").nth(old)
        expect(el).to_be_visible(timeout=40000)
        expect(el).not_to_have_attribute("data-state", "running", timeout=300000)
        result = page.request.get(base + "/api/chats/" + page.url.split("#c/")[1]).json()["turns"][
            -1
        ]
        print(
            result["action"],
            result["state"],
            [e["name"] for e in result["events"]],
            result["answer"][:260],
            flush=True,
        )
        return result, el

    scanned, _ = send(
        "先只检查这个 PDF 的第 2 页，告诉我检测到的敏感信息类别和数量，暂时不要生成文件。"
    )
    assert not scanned["artifacts"] and scanned["state"] == "answered"
    assert any(e["name"] == "inspect_document_part" for e in scanned["events"])
    assert "13800000001" not in scanned["answer"]
    page.locator("[data-checks]").first.click()
    expect(page.locator("#dialogBody")).to_contain_text("第 2 页")
    expect(page.locator("#dialogBody")).to_contain_text("手机号")
    page.locator("#closeDialog").click()
    page.locator("#upload").set_input_files(
        [FIX / "service-contacts.xlsx", FIX / "service-record.docx"]
    )
    batch, turn = send(
        "请按知识库分别生成刚才的 PDF 和本次新增 Excel、Word 的外发副本。所有文件都要处理，保留工单号。"
    )
    assert batch["state"] == "done" and len(batch["artifacts"]) == 3
    assert "未绑定" not in batch["answer"] and "未检测到" not in batch["answer"]
    assert "已交付 3 份" in batch["answer"]
    with page.expect_download() as dl:
        turn.locator("[data-batch]").click()
    with ZipFile(dl.value.path()) as archive:
        assert {Path(n).suffix for n in archive.namelist()} == {".pdf", ".xlsx", ".docx"}
    for kind in ("xlsx", "docx", "pdf"):
        art = turn.locator(".artifact").filter(has_text="." + kind)
        art.locator("[data-preview]").click()
        dialog = page.locator("#dialog")
        expect(dialog.locator(".doc-format")).to_have_text(kind.upper())
        if kind == "xlsx":
            expect(dialog.locator('[data-cell="C3"]')).to_have_text("138****0001")
        elif kind == "docx":
            expect(dialog.locator(".doc-paper")).to_contain_text("13900001111")
        else:
            page.wait_for_function("document.querySelector('#dialog img')?.naturalWidth>0")
        page.locator("#closeDialog").click()
    page.screenshot(path=CAP / "agent-business-documents.png")
    assert not errors, errors
