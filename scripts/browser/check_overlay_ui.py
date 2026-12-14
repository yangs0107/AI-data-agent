"""Exercise the SDK video-inspection tool, new layers and version-specific pixels in Edge."""

import sys
from pathlib import Path

import av
from playwright.sync_api import expect

ROOT = Path(__file__).resolve().parents[2]


def run(page, base):
    if "--live" not in sys.argv:
        raise RuntimeError("视频补遮实模检查请指定 --live。")
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.goto(base + "/#new")
    page.locator("#sourcePick").select_option("sample:video")

    def wait(index):
        turn = page.locator(".turn").nth(index)
        expect(turn).to_be_visible(timeout=40000)
        expect(turn).not_to_have_attribute("data-state", "running", timeout=240000)
        result = page.request.get(base + "/api/chats/" + page.url.split("#c/")[1]).json()["turns"][
            index
        ]
        print(
            index,
            result["state"],
            [e["name"] for e in result["events"]],
            result["answer"][:230],
            flush=True,
        )
        return turn, result

    def send(index, text):
        page.locator("#prompt").fill(text)
        page.locator("#send").click()
        return wait(index)

    check, scan = send(
        0, "先只检查原视频里手机号出现的所有时段，请逐帧扫描全片，告诉我帧数，暂时不要生成文件。"
    )
    assert scan["state"] == "answered" and not scan["artifacts"]
    assert any(e["name"] == "inspect_video_timeline" for e in scan["events"])
    check.locator("[data-checks]").first.click()
    expect(page.locator("#dialogBody")).to_contain_text("24 / 24 帧")
    page.locator("#closeDialog").click()
    first, data = send(1, "生成一份副本，只遮挡视频第 1 到 2 秒的下半部分。")
    assert data["artifacts"][0]["evidence"]["report"]["covered_frames"] == 8
    first.get_by_role("button", name="框选补遮").click()
    expect(page.locator(".paint-message")).to_contain_text("拖动选区")
    page.locator("[data-whole]").uncheck()
    page.locator("[data-to]").fill("1")
    bounds = page.locator(".paint-layer").bounding_box()
    page.mouse.move(bounds["x"] + bounds["width"] * 0.04, bounds["y"] + bounds["height"] * 0.05)
    page.mouse.down()
    page.mouse.move(
        bounds["x"] + bounds["width"] * 0.38, bounds["y"] + bounds["height"] * 0.36, steps=9
    )
    page.mouse.up()
    expect(page.locator(".paint-box")).to_have_count(1)
    page.screenshot(path=ROOT / ".local/qa/browser/agent-overlay.png")
    page.locator("[data-commit]").click()
    new, extra = wait(2)
    assert extra["state"] == "done"
    output = extra["artifacts"][0]
    report = output["evidence"]["report"]
    assert (
        output["revision"] == 2 and report["base_revision"] == 1 and report["covered_frames"] == 8
    )
    assert not any(e["name"] == "set_visual_scope" for e in extra["events"])
    with page.expect_download() as dl:
        new.get_by_role("link", name="下载结果").click()
    with av.open(str(dl.value.path())) as stream:
        frames = [f.to_ndarray(format="bgr24") for f in stream.decode(video=0)]
    assert len(frames) == 24
    for i, frame in enumerate(frames):
        assert bool(frame[35:75, 42:115].max() < 18) == (i < 8)
        assert bool(frame[285:305, 450:520].max() < 18) == (8 <= i < 16)
    _, natural = send(3, "请只在第一版视频副本上补遮右上角，补遮覆盖全片，第一版原来的遮挡要保留。")
    assert natural["state"] == "done"
    assert natural["artifacts"][0]["evidence"]["report"]["base_revision"] == 1
    layer = natural["artifacts"][0]["evidence"]["settings"]
    assert not (layer["ocr"] or layer["plates"] or layer["face"])
    assert layer["regions"] == [dict(x=0.5, y=0, w=0.5, h=0.5, start=0, end=None)]
    _, multi = send(
        4,
        "请重新从原视频生成一份，只把第 0 到 1 秒的左上角和第 1 到 2 秒的右下角遮住。其余位置和时段保持原样。",
    )
    assert multi["state"] == "done"
    artifact = multi["artifacts"][0]
    assert artifact["evidence"]["report"]["covered_frames"] == 16
    assert "base" not in artifact["evidence"]["settings"]
    assert len(artifact["evidence"]["settings"]["regions"]) == 2
    assert any(e["name"] == "set_mask_regions" for e in multi["events"])
    assert not errors, errors
    print(
        "Verified read-only timeline, drawing, per-frame pixel coverage, pinned natural-language overlay and downloads."
    )
