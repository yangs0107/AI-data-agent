"""Pixel-level browser acceptance. Only the requested phone in the right panel may change."""

import io
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from playwright.sync_api import expect

BASE = Path(__file__).resolve().parents[2]


def sample():
    original = Image.new("RGB", (1160, 380), "#f7f9ff")
    draw = ImageDraw.Draw(original)
    font = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 44)
    for x, phone, email in [
        (62, "13800000001", "qa@example.test"),
        (642, "13900000002", "team@example.test"),
    ]:
        draw.text((x, 97), phone, fill="#242035", font=font)
        draw.text((x, 229), email, fill="#242035", font=font)
    target = draw.textbbox((642, 97), "13900000002", font=font)
    content = io.BytesIO()
    original.save(content, "PNG")
    return original, content.getvalue(), target


def run(page, base):
    live = "--live" in sys.argv
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.goto(base + ("/#new" if live else "/workbench"))
    original, content, target = sample()
    if not live:
        page.locator("[data-kind=image]").click()
    page.locator("#upload").set_input_files(
        {"name": "panel.png", "mimeType": "image/png", "buffer": content}
    )
    if live:
        page.locator("#prompt").fill(
            "请只遮挡右半部分的手机号，左半部分与所有邮箱保留原样。生成并核验图片。"
        )
        page.locator("#send").click()
        expect(page.locator(".turn")).to_be_visible(timeout=25000)
        expect(page.locator(".turn")).not_to_have_attribute("data-state", "running", timeout=170000)
        result = page.request.get(base + "/api/chats/" + page.url.split("#c/")[1]).json()["turns"][
            -1
        ]
        print(
            result["state"],
            result["answer"][:220],
            [e["name"] for e in result["events"]],
            flush=True,
        )
        assert result["state"] == "done" and len(result["artifacts"]) == 1
        evidence = result["artifacts"][0]["evidence"]
        settings = evidence["settings"]
        assert not settings["regions"] and len(settings["search_zones"]) == 1
        assert settings["targets"] == ["手机号"]
        assert settings["search_zones"][0]["x"] == 0.5
        assert evidence["report"]["preserved_background"]
        download = page.get_by_role("link", name="下载结果", exact=True)
    else:
        page.locator("#frame").wait_for()
        page.wait_for_function("document.querySelector('#frame')?.naturalWidth > 0")
        page.locator("#face").uncheck()
        page.locator("#plate").uncheck()
        page.locator("#ocr").check()
        page.locator("#withinZones").check()
        rect = page.locator("#overlay").bounding_box()
        page.mouse.move(rect["x"] + rect["width"] * 0.51, rect["y"] + rect["height"] * 0.07)
        page.mouse.down()
        page.mouse.move(
            rect["x"] + rect["width"] * 0.99, rect["y"] + rect["height"] * 0.54, steps=7
        )
        page.mouse.up()
        expect(page.locator("[data-region]")).to_have_count(1)
        page.screenshot(path=BASE / ".local/qa/browser/zone-setup.png")
        page.locator("#run").click()
        expect(page.locator(".status.verified")).to_be_visible(timeout=35000)
        download = page.get_by_role("link", name="下载外发版")
    with page.expect_download() as saved:
        download.click()
    source = np.array(original)
    with Image.open(saved.value.path()) as output:
        final = np.array(output.convert("RGB"))
    x, y, xx, yy = target
    assert (final[y:yy, x:xx] == 0).all()
    # The other phone, both email addresses and the rest of the right panel must be intact.
    for a, b, c, d in (
        (0, 0, 580, 380),
        (580, 200, 1160, 380),
        (580, 0, 1160, 65),
        (1000, 0, 1160, 380),
    ):
        assert np.array_equal(source[b:d, a:c], final[b:d, a:c]), (a, b, c, d)
    if live:
        page.locator("[data-preview]").click()
        expect(page.locator("#dialog img")).to_be_visible()
        page.screenshot(path=BASE / ".local/qa/browser/zone-result.png")
        page.locator("#closeDialog").click()
        page.locator("#prompt").fill(
            "对原图只检查右半部分有几处手机号，保留其他内容，不要生成新文件。"
        )
        page.locator("#send").click()
        expect(page.locator(".turn").nth(1)).to_be_visible(timeout=25000)
        expect(page.locator(".turn").nth(1)).not_to_have_attribute(
            "data-state", "running", timeout=140000
        )
        inspected = page.request.get(base + "/api/chats/" + page.url.split("#c/")[1]).json()[
            "turns"
        ][1]
        assert inspected["state"] == "answered" and not inspected["artifacts"], inspected["answer"]
        measure = next(
            x["data"]
            for x in inspected["work_items"][0]["observations"]
            if x["tool"] == "scan_visual_frame"
        )
        assert measure["areas"] == ["右半部分"] and measure["categories"] == {"手机号": 1}, measure
        print("Original image was independently inspected inside the requested region only.")
    assert not errors, errors
    print("Only the right-hand phone was masked. All four control areas matched every input pixel.")
