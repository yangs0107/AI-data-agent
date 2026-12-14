"""Developer-only smoke test using a patch from the local exp4 training preview.

The preview and the generated media are never packaged with the product.
This exercises detection, rendering and independent checks, not field accuracy.
"""

import argparse
import hashlib
import json
import sys
import tempfile
from pathlib import Path

import av
import cv2
import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
PREVIEW = (
    ROOT.parents[1]
    / "product-data-safe_agent-master/models/yolo11-car-logo/car_logo_exp4/train_batch0.jpg"
)
PREVIEW_SHA = "b7eea8c919f3643d3b882ff63d2d4189abe40322178260b3b81a708dacbfb831"
PIPELINE = ROOT.parents[1] / "product-data-safe_agent-master/models/plate/description/Pipeline.jpg"
PIPELINE_SHA = "491859df3bc067e48bf21fd903f9b23df6878e24bca9fa5bc0eeb7bd1a184a44"
LOGO = "车标"


def positive_frame(preview=PREVIEW):
    """Return a BGR test frame. The 76-pixel crop excludes the blue training labels."""
    raw = preview.read_bytes()
    if hashlib.sha256(raw).hexdigest() != PREVIEW_SHA:
        raise ValueError("预览图摘要不匹配，无法使用已标定的车标位置。")
    image = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
    frame = np.full((384, 640, 3), (50, 60, 70), dtype=np.uint8)
    frame[168:216, 424:472] = cv2.resize(
        image[268:344, 100:176], (48, 48), interpolation=cv2.INTER_AREA
    )
    return frame


def config(**options):
    return dict(face=False, plates=False, ocr=False, car_logo=True, regions=[], **options)


def check(test, message):
    if not test:
        raise AssertionError(message)


def check_image(folder, frame):
    from backend.media import car_logos, media_redaction as media

    boxes = car_logos.locate(frame)
    check(
        any(tag == LOGO and x < 448 < xx and y < 192 < yy for x, y, xx, yy, tag in boxes),
        "正例的已知车标未命中。",
    )
    card = media.photo(ROOT / "fixtures/contact-card.png")
    check(not car_logos.locate(card), "将联系卡误判为车标。")
    check(not media.detect(card, False, False, license_plates=True), "将联系卡误判为车牌。")

    src, dst = folder / "input.png", folder / "masked.png"
    Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)).save(src)
    # An empty manifest cannot hide a missed target from the output rescan.
    try:
        media.verify_media(src, "image", [(0.0, [])], config())
    except media.ResidualTargets as error:
        check(LOGO in str(error), "复扫漏遮类别错误。")
    else:
        raise AssertionError("复扫错误接受未遮挡的车标。")

    settings = config()
    manifest = media.render(src, "image", dst, settings, lambda _: None)
    report = media.verify_delivery(src, "image", dst, manifest, settings, lambda _: None)
    check(report.get("passed") and report["rescans"] == {LOGO: 1}, report)
    check(report["categories"] == {LOGO: 1} and report["car_logo_frames"] == 1, report)
    output = media.photo(dst)
    check(not output[172:212, 428:468].any(), "图片车标仍有可见像素。")
    unchanged = np.all(frame == output, axis=2)
    unchanged[136:248, 392:504] = True
    check(unchanged.all(), "图片车标之外的保留区发生变化。")
    return report["categories"]


def write_clip(path, frame):
    with av.open(str(path), "w") as out:
        stream = out.add_stream("libx264", rate=8)
        stream.width, stream.height, stream.pix_fmt = 1280, 384, "yuv420p"
        stream.options = {"crf": "12", "preset": "veryfast", "bf": "0"}
        for i in range(8):
            shifted = np.roll(frame, 4 * i, axis=1)
            pixels = np.hstack((shifted, shifted))
            for packet in stream.encode(av.VideoFrame.from_ndarray(pixels, format="bgr24")):
                out.mux(packet)
        for packet in stream.encode():
            out.mux(packet)


def check_video(folder, frame):
    from backend.media import media_redaction as media

    src, dst = folder / "input.mp4", folder / "masked.mp4"
    write_clip(src, frame)
    # Leave the identical logo on the left intact for the entire clip. On the
    # right only frames 2 through 5 are authorized, including during tracking.
    settings = config(
        search_zones=[dict(x=0.5, y=0, w=0.5, h=1, start=0.25, end=0.75)],
        frame_stats={},
    )
    manifest = media.render(src, "video", dst, settings, lambda _: None)
    report = media.verify_delivery(src, "video", dst, manifest, settings, lambda _: None)
    check(report.get("passed") and report["frames"] == 8, report)
    check(report["covered_frames"] == 4 and report["rescans"] == {LOGO: 4}, report)
    check(report["timeline"]["frames_by_target"] == {LOGO: 4}, report)
    check(report["car_logo_frames"] == 4 and report["plate_frames"] == 0, report)
    # Use the known input coordinates and frame numbers independently of the manifest.
    with av.open(str(src)) as original, av.open(str(dst)) as masked:
        frames = zip(original.decode(video=0), masked.decode(video=0), strict=True)
        for i, (a, b) in enumerate(frames):
            before, after = a.to_ndarray(format="bgr24"), b.to_ndarray(format="bgr24")
            for side in (0, 640):
                x = 448 + 4 * i + side
                area = np.s_[172:212, x - 20 : x + 20]
                if side and 2 <= i < 6:
                    check(np.percentile(after[area], 99) < 24, f"第 {i + 1} 帧车标漏遮。")
                else:
                    mae = np.abs(before[area].astype(float) - after[area]).mean()
                    check(mae < 12, f"第 {i + 1} 帧保留区误遮，平均像素差 {mae:.1f}。")
    return report["timeline"]["segments"]


def check_road_photo(folder, diagram):
    """A second source: one rear view shown twice. Count positions, not unique vehicles."""
    from backend.media import media_redaction as media

    check(hashlib.sha256(diagram.read_bytes()).hexdigest() == PIPELINE_SHA, "车牌示意图已变化")
    page = media.photo(diagram)
    samples = (
        ("small", page[239:407, 8:232], [(68, 66)], [(68, 83)]),
        ("diagram", page, [(76, 305), (894, 227)], [(76, 322), (894, 244), (855, 488), (642, 590)]),
    )
    records = []
    for name, pixels, centers, keep in samples:
        src, dst = folder / (name + ".png"), folder / (name + "-out.png")
        Image.fromarray(cv2.cvtColor(pixels, cv2.COLOR_BGR2RGB)).save(src)
        manifest = media.render(src, "image", dst, config(), lambda _: None)
        report = media.verify_delivery(src, "image", dst, manifest, config(), lambda _: None)
        result = media.photo(dst)
        hidden = sum(not result[y - 2 : y + 3, x - 2 : x + 3].any() for x, y in centers)
        preserved = sum(
            np.array_equal(
                pixels[y - 2 : y + 3, x - 2 : x + 3], result[y - 2 : y + 3, x - 2 : x + 3]
            )
            for x, y in keep
        )
        check(
            report.get("passed")
            and hidden == len(centers)
            and preserved == len(keep)
            and report["categories"] == {LOGO: len(centers)},
            (name, hidden, preserved, report),
        )
        records.append(dict(sample=name, matched=hidden, kept=preserved))
    return records


def main():
    parser = argparse.ArgumentParser(
        description="本机 exp4 训练预览图冒烟测试，不衡量真实道路准确率。"
    )
    parser.add_argument("--preview", type=Path, default=PREVIEW, help="exp4 的 train_batch0.jpg")
    parser.add_argument(
        "--road", type=Path, default=None, help="可选，原工程车牌模型示意图 Pipeline.jpg"
    )
    args = parser.parse_args()
    if not args.preview.is_file():
        parser.error("需要本机 exp4 训练预览图，可通过 --preview 指定。")
    frame = positive_frame(args.preview)
    with tempfile.TemporaryDirectory(prefix="yinmo-car-logo-") as tmp:
        result = {
            "sample": "exp4 训练预览局部合成，仅用于流程验证",
            "image": check_image(Path(tmp), frame),
            "video": check_video(Path(tmp), frame),
        }
        if args.road or PIPELINE.is_file():
            result["road_controls"] = check_road_photo(Path(tmp), args.road or PIPELINE)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
