"""Local YOLO11l exp4. The exported graph emits only class 80 (carlogo)."""

from functools import lru_cache
from pathlib import Path
import hashlib
import threading

import cv2
import numpy as np
import onnxruntime as ort

from backend.agent.cancellation import checkpoint
from backend.agent.execution_budget import current
from backend.documents.field_rules import InputError
from backend.media.license_plates import INFERENCE_THREADS

MODEL = Path(__file__).resolve().parents[1] / "assets" / "car_logo" / "exp4.onnx"
DIGEST = "d07ed46c4af78ce723cca2791fed2b77f224c4b36262eab3dc78a8ce483282a7"
SIZE = 640
CONFIDENCE = 0.28
_lock = threading.Lock()


@lru_cache(maxsize=1)
def _session(path, size, modified):
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != DIGEST:
            raise InputError("车标模型校验失败，请恢复随包的 exp4.onnx 后重试。")
    options = ort.SessionOptions()
    options.intra_op_num_threads = INFERENCE_THREADS
    options.inter_op_num_threads = 1
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    return ort.InferenceSession(str(path), sess_options=options, providers=["CPUExecutionProvider"])


def source_boxes(frame):
    """Share only exact source crop hits between preflight, screening and rendering."""
    turn = current()
    if not turn:
        return locate(frame)
    checkpoint()
    key = (frame.shape, hashlib.blake2b(np.ascontiguousarray(frame), digest_size=16).digest())
    if key in turn.source_logos:
        return turn.source_logos[key]
    result = locate(frame)
    if len(turn.source_logos) < 7200 and len(result) < 64:
        turn.source_logos[key] = tuple(result)
    return result


def _predict(frame, edge=SIZE, confidence=CONFIDENCE):
    """Letterbox a BGR frame and decode only the requested class."""
    checkpoint()
    h, w = frame.shape[:2]
    scale = edge / max(h, w)
    nw, nh = max(1, round(w * scale)), max(1, round(h * scale))
    left, top = (SIZE - nw) // 2, (SIZE - nh) // 2
    canvas = np.full((SIZE, SIZE, 3), 114, dtype=np.uint8)
    canvas[top : top + nh, left : left + nw] = cv2.resize(frame, (nw, nh))
    batch = cv2.dnn.blobFromImage(canvas, 1 / 255, swapRB=True)
    try:
        # One shared CPU session for both jobs and all frame workers.
        with _lock:
            stat = MODEL.stat()
            session = _session(MODEL, stat.st_size, stat.st_mtime_ns)
        prediction = session.run(["logos"], {"rgb": batch})[0]
    except InputError:
        raise
    except Exception as exc:
        raise InputError("无法运行车标模型，请检查本机 exp4.onnx，未完成车标检测。") from exc
    checkpoint()
    if prediction.shape != (1, 5, 8400) or not np.isfinite(prediction).all():
        raise InputError("车标检测结果异常，请重新检查。")
    proposals, scores = [], []
    for x, y, bw, bh, score in prediction[0].T[prediction[0, 4] >= confidence]:
        if min(bw, bh) < 2:
            continue
        proposals.append(
            [
                float(x - bw / 2 - left) / scale,
                float(y - bh / 2 - top) / scale,
                float(bw) / scale,
                float(bh) / scale,
            ]
        )
        scores.append(float(score))
    result = []
    for index in np.asarray(
        cv2.dnn.NMSBoxes(proposals, scores, confidence - 1e-6, 0.45), dtype=int
    ).flatten():
        x, y, bw, bh = proposals[index]
        dx, dy = max(2, bw * 0.12), max(2, bh * 0.12)
        a, b, c, d = max(0, x - dx), max(0, y - dy), min(w, x + bw + dx), min(h, y + bh + dy)
        if a < c and b < d:
            result.append((a, b, c, d, "车标"))
    return result, float(prediction[0, 4].max())


def _overlap(a, b):
    dx = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    dy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - dx * dy
    return dx * dy / max(1, union)


def _photo(frame):
    hits, peak = _predict(frame)
    h, w = frame.shape[:2]
    if hits or max(h, w) > 384 or peak < 0.07:
        return hits
    # Upsampling a thumbnail can shift a small emblem onto nearby lettering.
    # Never promote the primary weak box. Require agreement of two alternate views.
    normal, _ = _predict(frame, 512, 0.18)
    if not normal:
        return []
    reflected, _ = _predict(cv2.flip(frame, 1), 512, 0.18)
    aligned = [(w - x2, y1, w - x1, y2, label) for x1, y1, x2, y2, label in reflected]
    return [box for box in normal if any(_overlap(box, b) >= 0.45 for b in aligned)]


def _panels(frame):
    """Find bounded photo panels in white-backed figures, without reading text."""
    h, w = frame.shape[:2]
    if min(h, w) < 256 or (frame[::8, ::8].min(2) > 240).mean() < 0.65:
        return []
    scale = min(1, 1280 / max(h, w))
    small = cv2.resize(frame, None, fx=scale, fy=scale) if scale < 1 else frame
    ink = (small.min(2) < 240).astype(np.uint8)
    solid = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((9, 9), np.uint8))
    panels = []
    for x, y, bw, bh, n in cv2.connectedComponentsWithStats(solid)[2][1:]:
        if min(bw, bh) < 80 or n < bw * bh * 0.8:
            continue
        gray = cv2.cvtColor(small[y : y + bh, x : x + bw], cv2.COLOR_BGR2GRAY)
        histogram = np.bincount((gray // 8).ravel(), minlength=32) / gray.size
        if histogram.max() < 0.4:
            panels.append(tuple(round(v / scale) for v in (x, y, x + bw, y + bh)))
    return sorted(panels, key=lambda b: -(b[2] - b[0]) * (b[3] - b[1]))[:4]


def locate(frame):
    boxes = _photo(frame)
    panels = _panels(frame)
    if not panels:
        return boxes
    # Check panel crops separately: downscaling the whole page loses small badges.
    # Ignore sparse drawing outlines on the white page outside photographic panels.
    result = []
    for box in boxes:
        x, y, r, b = (round(v) for v in box[:4])
        center = ((x + r) / 2, (y + b) / 2)
        if any(
            left <= center[0] < right and top <= center[1] < bottom
            for left, top, right, bottom in panels
        ):
            result.append(box)
        elif r > x and b > y and (frame[y:b, x:r].min(2) > 240).mean() < 0.75:
            result.append(box)
    for left, top, right, bottom in panels:
        for x, y, r, b, label in _photo(frame[top:bottom, left:right]):
            box = (x + left, y + top, r + left, b + top, label)
            if not any(_overlap(box, other) > 0.45 for other in result):
                result.append(box)
    return result
