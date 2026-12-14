"""License-plate localization from a center heatmap and four corners, independent of text recognition."""

import os
import threading
from pathlib import Path

import cv2
import numpy as np
import onnxruntime as ort
from backend.media.frame_pipeline import PARALLEL_INFERENCE

MODEL = Path(__file__).resolve().parents[1] / "assets" / "plate" / "damo_resnet18.onnx"
_state = threading.local()
SIZE = 512
MEAN = np.array([0.408, 0.447, 0.470], dtype=np.float32)
STD = np.array([0.289, 0.274, 0.278], dtype=np.float32)
MIN_CONFIDENCE = 0.30
# Two jobs run concurrently. Bound each native runtime and release idle CPU between frames.
INFERENCE_THREADS = min(4, max(1, (os.process_cpu_count() or 2) // 2))


def session():
    if not hasattr(_state, "net"):
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = (
            min(INFERENCE_THREADS, 2) if PARALLEL_INFERENCE.get() else INFERENCE_THREADS
        )
        opts.inter_op_num_threads = 1
        opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
        _state.net = ort.InferenceSession(
            str(MODEL), sess_options=opts, providers=["CPUExecutionProvider"]
        )
    return _state.net


def locate(frame):
    """Return padded rectangles for actual plate-shaped objects, even when no characters can be read."""
    h, w = frame.shape[:2]
    ratio = SIZE / max(h, w)
    dx, dy = (SIZE - w * ratio) / 2, (SIZE - h * ratio) / 2
    affine = np.array([[ratio, 0, dx], [0, ratio, dy]], dtype=np.float32)
    image = cv2.warpAffine(frame, affine, (SIZE, SIZE), flags=cv2.INTER_LINEAR)
    batch = ((image.astype(np.float32) / 255 - MEAN) / STD).transpose(2, 0, 1)[None]
    scores, corners, offsets = session().run(None, {"bgr": np.ascontiguousarray(batch)})
    score = scores[0, 0]
    maxima = cv2.dilate(score, np.ones((3, 3), np.uint8))
    ys, xs = np.where((score >= MIN_CONFIDENCE) & (score == maxima))
    proposals, weights = [], []
    stride = SIZE / score.shape[1]
    for k in np.argsort(score[ys, xs])[::-1][:64]:
        y, x = int(ys[k]), int(xs[k])
        center = np.array([x, y]) + offsets[0, :, y, x]
        pts = ((center - corners[0, :, y, x].reshape(4, 2)) * stride - (dx, dy)) / ratio
        left, top = pts.min(axis=0)
        right, bottom = pts.max(axis=0)
        if not np.isfinite(pts).all() or right - left < 3 or bottom - top < 2:
            continue
        proposals.append([float(left), float(top), float(right - left), float(bottom - top)])
        weights.append(float(score[y, x]))
    keep = cv2.dnn.NMSBoxes(proposals, weights, MIN_CONFIDENCE - 1e-5, 0.35)
    result = []
    for i in np.asarray(keep, dtype=int).flatten():
        x, y, ww, hh = proposals[i]
        # Oblique plates expose a narrow far edge. Size the side margin in both
        # axes so that a short projected width cannot trim characters at that edge.
        pad_x, pad_y = max(5.0, ww * 0.19, hh * 1.08), max(6.0, hh * 0.45)
        result.append((x - pad_x, y - pad_y, x + ww + pad_x, y + hh + pad_y, "车牌"))
    return result
