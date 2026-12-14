"""Independent pixel acceptance for the reported 10.125-second synthetic gatehouse clip.

The anchors were annotated on the unmodified source. No production detector, manifest
or tool receipt is used by this check; it is a fixture-specific regression oracle.
"""

import argparse
import hashlib
from pathlib import Path

import av
import cv2
import numpy as np

SOURCE_SHA = "3cf041c43725b6bf0f6800ff76ef66f5317875c48c9707bb53073f9dcdc4f05e"
# Frame, approximate center of the visible plate. The blue bodywork and sky are
# excluded by the annotated neighborhood plus the selected connected component.
ANCHORS = np.array(
    [
        (9, 532, 405),
        (14, 551, 422),
        (24, 608, 447),
        (48, 811, 515),
        (72, 999, 578),
        (96, 1131, 623),
        (120, 1170, 634),
        (144, 1167, 633),
        (192, 1160, 632),
        (242, 1162, 633),
    ]
)
FACE_POINTS = {
    0: (375, 174),
    24: (377, 174),
    48: (389, 170),
    72: (400, 177),
    96: (415, 178),
    120: (388, 177),
    228: (565, 184),
    242: (530, 180),
}


def check(source, output):
    if hashlib.sha256(source.read_bytes()).hexdigest() != SOURCE_SHA:
        raise ValueError("原片摘要不匹配此标注集。")
    worst = 0.0
    visible = faces = frames = 0
    bad = []
    background_error = 0.0
    with av.open(str(source)) as a, av.open(str(output)) as b:
        if len(b.streams.audio):
            raise ValueError("输出仍有音轨")
        decoded = b.decode(video=0)
        for i, original in enumerate(a.decode(video=0)):
            result = next(decoded, None)
            if result is None or abs(original.time - result.time) > 0.01:
                raise ValueError("帧或时间戳不一致")
            src = original.to_ndarray(format="bgr24")
            out = result.to_ndarray(format="bgr24")
            frames += 1
            background_error = max(
                background_error,
                float(np.abs(src[25:75, 1040:1240].astype(float) - out[25:75, 1040:1240]).mean()),
            )
            if i in FACE_POINTS:
                x, y = FACE_POINTS[i]
                area = out[y - 6 : y + 7, x - 6 : x + 7]
                if np.percentile(area, 99) > 32:
                    bad.append((i, "face"))
                faces += 1
            if i < 9:
                continue
            cx, cy = (int(np.interp(i, ANCHORS[:, 0], ANCHORS[:, col])) for col in (1, 2))
            left, top = cx - 62, cy - 35
            hsv = cv2.cvtColor(src[top : cy + 36, left : cx + 63], cv2.COLOR_BGR2HSV)
            blue = cv2.inRange(
                hsv, np.array([96, 100, 74], np.uint8), np.array([124, 255, 255], np.uint8)
            )
            closed = cv2.morphologyEx(blue, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
            contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            if not contours:
                raise ValueError(f"标注区在第 {i} 帧无蓝牌像素")
            cnt = max(contours, key=cv2.contourArea)
            # A hull also covers the white character strokes between blue pixels.
            hull = np.zeros_like(blue)
            cv2.fillConvexPoly(hull, cv2.convexHull(cnt), 255)
            pixels = out[top : cy + 36, left : cx + 63][hull.astype(bool)]
            bright = float((np.max(pixels, axis=1) > 34).mean())
            worst = max(worst, bright)
            visible += 1
            if bright > 0.015:
                bad.append((i, round(bright, 3)))
        if next(decoded, None) is not None:
            raise ValueError("有多余输出帧")
    print(
        f"frames={frames} visible_plate_frames={visible} face_anchors={faces} "
        f"worst_bright_fraction={worst:.4f} background_MAE={background_error:.3f} failures={len(bad)}"
    )
    if bad:
        print("first failures", bad[:18])
    return frames == 243 and visible == 234 and not bad and background_error < 9


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("source", type=Path)
    p.add_argument("output", type=Path)
    args = p.parse_args()
    raise SystemExit(0 if check(args.source, args.output) else 1)
