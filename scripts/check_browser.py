"""End-to-end checks against a fresh private store and a real browser."""

import os
import socket
from threading import Thread
import sys
import tempfile
import time
from pathlib import Path
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright

BASE = Path(__file__).resolve().parents[1]
FIX = BASE / "fixtures"
CAPTURES = BASE / ".local" / "qa" / "browser"
CAPTURES.mkdir(parents=True, exist_ok=True)


def run(page, base):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(base + "/workbench")
    expect(page.get_by_role("heading", name="脱敏工作台")).to_be_visible()
    live = "--live" in sys.argv
    if live and not os.getenv("OPENAI_API_KEY"):
        raise RuntimeError("浏览器实模验收需要 OPENAI_API_KEY。")
    page.screenshot(path=CAPTURES / "workbench.png", full_page=True)
    page.locator("#preset").select_option("clarify")
    page.locator("#upload").set_input_files(FIX / "contacts.txt")
    page.locator("#run").click()
    expect(page.locator(".status.needs_input")).to_be_visible(timeout=120000 if live else 20000)
    page.get_by_label("邮箱规则", exact=True).select_option("email_domain")
    page.locator("#run").click()
    expect(page.locator(".status.verified")).to_be_visible(timeout=120000 if live else 20000)
    with page.expect_download() as got:
        page.get_by_role("link", name="下载外发版").click()
    download = got.value
    assert "外发版" in download.suggested_filename
    text = Path(download.path()).read_text(encoding="utf-8-sig")
    assert "138****0001" in text and "***@example.test" in text and "13900001111" in text
    for kind in ("image", "video"):
        page.locator("[data-nav=home]").click()
        page.locator(f"[data-kind={kind}]").click()
        page.locator("#sample").click()
        page.locator("#frame").wait_for()
        page.wait_for_function("document.querySelector('#frame')?.naturalWidth > 0")
        page.locator("#face").uncheck()
        page.locator("#plate").uncheck()
        page.locator("#ocr").uncheck()
        if kind == "video":
            page.locator("#startSec").fill("1")
            page.locator("#endSec").fill("2")
        box = page.locator("#overlay").bounding_box()
        page.mouse.move(box["x"] + 0.05 * box["width"], box["y"] + 0.38 * box["height"])
        page.mouse.down()
        page.mouse.move(box["x"] + 0.9 * box["width"], box["y"] + 0.70 * box["height"], steps=6)
        page.mouse.up()
        expect(page.locator("[data-region]")).to_have_count(1)
        page.locator("#run").click()
        expect(page.locator(".status.verified")).to_be_visible(timeout=120000 if live else 30000)
        with page.expect_download() as got:
            page.get_by_role("link", name="下载外发版").click()
        assert Path(got.value.path()).stat().st_size > 2000
        if kind == "video":
            expect(page.locator(".result > p")).to_contain_text("24 帧，其中 8 帧")
            page.locator(".timeline-track button").first.click()
            expect(page.locator(".timeline-caption")).to_contain_text("1 秒 至 2 秒")
            page.wait_for_function(
                "Math.abs(document.querySelector('.result video').currentTime - 1)<0.07"
            )
            page.screenshot(path=CAPTURES / "video.png", full_page=True)
    page.locator("[data-nav=policies]").click()
    page.locator("#addPolicy").click()
    page.get_by_label("规则名称").fill("浏览器验收规则")
    page.locator("[data-rule=email]").select_option("redact")
    page.get_by_role("button", name="保存规则").click()
    expect(page.get_by_role("heading", name="浏览器验收规则")).to_be_visible()
    page.set_viewport_size({"width": 390, "height": 844})
    page.locator("[data-nav=home]").click()
    expect(page.get_by_role("heading", name="脱敏工作台")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=CAPTURES / "mobile.png", full_page=True)
    assert not errors, errors
    print(
        "Browser passed: upload, clarification, canvas selection, timed video, three downloads, rules, mobile."
    )


def main():
    sys.path.insert(0, str(BASE))
    from scripts.ui_cases import parse, select

    options = parse(sys.argv[1:])
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    import uvicorn

    from backend.gateway.http_server import make_app

    with tempfile.TemporaryDirectory(dir=CAPTURES) as data:
        server = uvicorn.Server(
            uvicorn.Config(make_app(data), host="127.0.0.1", port=port, log_level="error")
        )
        thread = Thread(target=server.run, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                try:
                    with urlopen(base + "/api/info", timeout=1):
                        break
                except OSError:
                    time.sleep(0.15)
            with sync_playwright() as p:
                edge = (
                    Path(os.getenv("PROGRAMFILES(X86)", "C:/Program Files (x86)"))
                    / "Microsoft/Edge/Application/msedge.exe"
                )
                browser = p.chromium.launch(
                    executable_path=str(edge) if edge.is_file() else None, headless=True
                )
                try:
                    check = select(options, server.config.app, run)
                    check(
                        browser.new_page(
                            viewport={"width": 1440, "height": 1000}, accept_downloads=True
                        ),
                        base,
                    )
                finally:
                    browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=30)
            if thread.is_alive():
                raise RuntimeError("临时验收服务未正常退出。")


if __name__ == "__main__":
    main()
