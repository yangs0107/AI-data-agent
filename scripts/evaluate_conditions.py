"""Stress OCR using synthetic multi-field cards and independent glyph maps, entirely offline."""

import argparse
import io
import json
import sys
import tempfile
import time
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

BASE = Path(__file__).resolve().parents[1]
if __name__ == "__main__" and str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
FIELDS = (
    ("姓名", "合成甲"),
    ("手机号", "13800000001"),
    ("邮箱", "qa.service@example.test"),
    ("证件号", "11010119900101001X"),
    ("座机号", "021-55550000"),
    ("车牌号", "沪A·12345"),
    ("车架号", "LSVAB123456789012"),
)
SMALL_PRINT = (
    ("姓名", "演练乙"),
    ("手机号", "13900000071"),
    ("邮箱", "demo.team@example.test"),
    ("证件号", "11010119900101001X"),
    ("座机号", "025-55550002"),
    ("车牌号", "苏B·12345"),
    ("车架号", "LSVAB123456789012"),
)
PROTECTED = ("工单号：13900001111", "服务日期 2026-12-12")
SCENARIOS = {
    "desktop": {},
    "phone-low-resolution": {
        "fields": SMALL_PRINT,
        "font_size": 20,
        "scale": 0.58,
        "jpeg": 61,
        "blur": 0.6,
    },
    "phone-compact": {
        "fields": SMALL_PRINT,
        "font_size": 20,
        "scale": 0.60,
        "jpeg": 61,
        "blur": 0.6,
    },
    "pale-tilt": {
        "fields": SMALL_PRINT,
        "font_size": 20,
        "pale": True,
        "angle": -4,
        "jpeg": 50,
        "noise": 6,
    },
    "portrait-ticket": {
        "fields": SMALL_PRINT,
        "font_size": 22,
        "angle": 90,
        "night": True,
        "jpeg": 66,
    },
    "dark": {"night": True},
    "pale": {"pale": True},
    "quarter": {"angle": 90},
    "inverted": {"angle": 180},
    "sideways": {"angle": 270},
    "tilt": {"angle": 3},
    "camera": {"angle": -5, "jpeg": 65},
    "oblique": {"perspective": True},
    "compressed": {"jpeg": 38},
    "small": {"font_size": 19, "scale": 0.84},
    "large": {"font_size": 32, "scale": 2},
    "low-light": {"pale": True, "night": True, "jpeg": 45},
    "dot-matrix": {"family": "simhei.ttf", "font_size": 26},
    "wide-form": {"separation": 325},
    "soft": {"blur": 0.86, "jpeg": 70},
    "copy": {"angle": 2, "blur": 0.42, "jpeg": 60, "noise": 6},
    "mobile": {"font_size": 25, "angle": 90, "jpeg": 60},
    "angled-wide": {"angle": -3, "separation": 360, "jpeg": 62},
    "dark-portrait": {"night": True, "angle": 270, "jpeg": 58},
    "dense-portrait": {"angle": 90, "font_size": 20, "scale": 0.93},
    "form-upside-down": {"angle": 180, "font_size": 30, "separation": 380, "jpeg": 70},
    "thin-print": {"font_size": 17, "blur": 0.45, "jpeg": 78},
    "mobile-gray": {"pale": True, "angle": 3, "scale": 0.8, "jpeg": 55},
}


def card(
    *,
    font_size=29,
    family="msyh.ttc",
    night=False,
    pale=False,
    angle=0,
    jpeg=0,
    blur=0,
    noise=0,
    perspective=False,
    scale=1,
    separation=210,
    fields=None,
):
    fontfile = Path("C:/Windows/Fonts") / family
    if not fontfile.is_file():
        fontfile = Path("C:/Windows/Fonts/msyh.ttc")
    font = ImageFont.truetype(str(fontfile), font_size)
    width, height = 1024, 750
    background = (33, 38, 60) if night else (250, 250, 255)
    color = (
        ((151, 157, 169) if pale else (243, 246, 254))
        if night
        else ((147, 149, 158) if pale else (31, 37, 54))
    )
    edge = (65, 72, 103) if night else (227, 228, 240)
    im = Image.new("RGB", (width, height), background)
    pen = ImageDraw.Draw(im)
    masks = {}

    def put(key, x, y, text):
        ink = Image.new("L", im.size, 0)
        ImageDraw.Draw(ink).text((x, y), text, font=font, fill=255)
        masks[key] = np.asarray(ink)
        pen.text((x, y), text, font=font, fill=color)

    put("control-title", 44, 46, "服务回访记录")
    put("control-ticket", 555, 46, PROTECTED[0])
    for row, (label, token) in enumerate(fields or FIELDS):
        y = 138 + row * 73
        pen.line((44, y - 14, 940, y - 14), fill=edge, width=1)
        pen.text((55, y), label + "：", font=font, fill=color)
        put(label, separation, y, token)
    put("control-date", 44, 670, PROTECTED[1])
    rgb = np.array(im)
    if angle or perspective:
        if angle in (90, 180, 270):

            def turn(data, fill):
                return np.ascontiguousarray(np.rot90(data, angle // 90))
        elif perspective:
            src = np.float32([[0, 0], [width - 1, 0], [0, height - 1], [width - 1, height - 1]])
            dst = np.float32(
                [[70, 8], [width - 24, 53], [2, height - 39], [width - 2, height - 12]]
            )
            matrix = cv2.getPerspectiveTransform(src, dst)

            def turn(data, fill):
                return cv2.warpPerspective(data, matrix, (width, height), borderValue=fill)
        else:
            matrix = cv2.getRotationMatrix2D((width / 2, height / 2), angle, 0.9)

            def turn(data, fill):
                return cv2.warpAffine(data, matrix, (width, height), borderValue=fill)

        rgb = turn(rgb, background)
        masks = {k: turn(v, 0) for k, v in masks.items()}
    if scale != 1:
        rgb = cv2.resize(rgb, None, fx=scale, fy=scale)
        masks = {k: cv2.resize(v, None, fx=scale, fy=scale) for k, v in masks.items()}
    if noise:
        signal = np.random.default_rng(404).normal(0, noise, rgb.shape[:2])
        rgb = np.clip(rgb.astype(np.float32) + signal[:, :, None], 0, 255).astype(np.uint8)
    if blur:
        rgb = cv2.GaussianBlur(rgb, (0, 0), blur)
    stream = io.BytesIO()
    Image.fromarray(rgb).save(stream, "JPEG" if jpeg else "PNG", quality=jpeg or 95)
    return stream.getvalue(), {k: v > 148 for k, v in masks.items()}


def check(root, name, *, debug=False):
    from backend.media import media_redaction as media
    from backend.documents.field_rules import InputError

    start = time.perf_counter()
    data, areas = card(**SCENARIOS[name])
    src = root / "original"
    dst = root / "redacted.png"
    src.write_bytes(data)
    before = media.photo(src)
    cfg = dict(face=False, ocr=True, plates=False, regions=[])
    try:
        manifest = media.render(src, "image", dst, cfg, lambda _: None)
        report = media.verify_delivery(src, "image", dst, manifest, cfg, lambda _: None)
    except InputError:
        report = {"passed": False}
    after = media.photo(dst) if dst.exists() else before
    changed = np.max(np.abs(after.astype(np.int16) - before.astype(np.int16)), axis=2) > 0
    opaque = after.max(axis=2) < 5
    targets = {}
    controls = {}
    for k, area in areas.items():
        assert area.any(), (name, k)
        if k.startswith("control"):
            controls[k] = int(np.sum(changed & area))
        else:
            targets[k] = int(np.sum(~opaque & area))
    missed = [key for key, val in targets.items() if val]
    touched = [key for key, val in controls.items() if val]
    success = bool(report["passed"] and not missed and not touched and changed.mean() < 0.35)
    row = dict(
        name=name,
        passed=success,
        delivered=report["passed"],
        missed=missed,
        controls_changed=touched,
        target_ink_remaining=targets,
        control_ink_changed=controls,
        frame_changed=round(float(changed.mean()), 5),
        duration_ms=round((time.perf_counter() - start) * 1000),
    )
    if debug and not success:
        result = media.LOCAL.ocr(before)
        print(name, tuple(result.txts or ()), flush=True)
    return row


def main():
    p = argparse.ArgumentParser(description="不同拍摄条件下的合成表单独立像素评测")
    p.add_argument("--only", nargs="+", choices=tuple(SCENARIOS))
    p.add_argument("--strict", action="store_true")
    p.add_argument("--debug", action="store_true", help="仅为脚本内置的合成卡片打印 OCR 字符串")
    args = p.parse_args()
    rows = []
    with tempfile.TemporaryDirectory(prefix="masking-card-") as folder:
        for name in args.only or SCENARIOS:
            result = check(Path(folder), name, debug=args.debug)
            rows.append(result)
            if not result["passed"]:
                print(
                    name,
                    "uncovered",
                    result["missed"],
                    "control",
                    result["controls_changed"],
                    "released",
                    result["delivered"],
                    flush=True,
                )
    summary = {
        "cases": len(rows),
        "passed": sum(r["passed"] for r in rows),
        "targets": len(FIELDS) * len(rows),
        "missed_targets": sum(len(r["missed"]) for r in rows),
        "controls": len(PROTECTED + ("header",)) * len(rows),
        "touched_controls": sum(len(r["controls_changed"]) for r in rows),
        "failures": [r["name"] for r in rows if not r["passed"]],
    }
    folder = BASE / ".local" / "qa"
    folder.mkdir(parents=True, exist_ok=True)
    file = folder / ("conditions-selected.json" if args.only else "conditions-all.json")
    file.write_text(
        json.dumps({"summary": summary, "cases": rows}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(summary, flush=True)
    if args.strict and summary["failures"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
