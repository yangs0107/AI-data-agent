"""Local face/OCR detection, region painting and decoded-output verification."""

import math
import threading
from contextlib import closing
from fractions import Fraction
from pathlib import Path

import av
import cv2
import numpy as np
from PIL import Image, ImageOps

from backend.agent.cancellation import checkpoint
from backend.media.frame_pipeline import FrameMemo, WORKERS, PARALLEL_INFERENCE
from backend.documents.field_rules import InputError
from backend.media.ocr_detection import QR, qr_regions, text_regions, text_types
from backend.media import detection_zones
from backend.media import license_plates as plates
from backend.media import video_tracks, car_logos
from backend.media import video_timeline as timeline

MAX_PIXELS = 16_000_000
MAX_SECONDS = 120
MAX_FRAMES = 7200
cv2.setNumThreads(plates.INFERENCE_THREADS)
MODEL = Path(__file__).resolve().parents[1] / "assets" / "face_detection_yunet_2023mar.onnx"
LOCAL = threading.local()


def dimensions(width, height):
    if width < 2 or height < 2 or width * height > MAX_PIXELS:
        raise InputError("图像尺寸超出范围，每帧最多 1600 万像素。")


def photo(path):
    with Image.open(path) as im:
        dimensions(*im.size)
        if getattr(im, "n_frames", 1) != 1:
            raise InputError("动态图请先导出为视频。")
        rgb = np.asarray(ImageOps.exif_transpose(im).convert("RGB"))
    return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)


def oriented(frame):
    dimensions(frame.width, frame.height)
    mat = frame.to_ndarray(format="bgr24")
    quarter = round(getattr(frame, "rotation", 0) / 90) % 4
    return np.ascontiguousarray(np.rot90(mat, quarter)) if quarter else mat


def info(path, kind):
    if kind == "image":
        pixels = photo(path)
        height, width = pixels.shape[:2]
        return {"width": width, "height": height}
    with av.open(str(path)) as src:
        if not src.streams.video:
            raise InputError("文件中没有视频轨道。")
        st = src.streams.video[0]
        dimensions(st.width, st.height)
        rate = float(st.average_rate or 25)
        duration = (
            float(st.duration * st.time_base)
            if st.duration
            else float(src.duration or 0) / av.time_base
        )
        if duration > MAX_SECONDS + 0.1 or st.frames > MAX_FRAMES or rate > 120:
            raise InputError("视频支持 120 秒以内、最多 7200 帧。")
        first = next(src.decode(st), None)
        if first is None:
            raise InputError("无法解码视频的第一帧。")
        h, w = oriented(first).shape[:2]
        return {
            "width": w,
            "height": h,
            "duration": round(duration, 3),
            "fps": round(rate, 3),
            "frames": st.frames,
            "audio": bool(src.streams.audio),
        }


def read_frame(path, kind, seconds):
    if kind == "image":
        frame = photo(path)
    else:
        with av.open(str(path)) as src:
            st = src.streams.video[0]
            start = float((st.start_time or 0) * st.time_base)
            if seconds > 0:
                src.seek(round((seconds + start) * av.time_base), backward=True)
            frame = None
            for item in src.decode(st):
                frame = item
                if item.time is None or item.time - start >= seconds - 0.01:
                    break
            if frame is None:
                raise InputError("此时间点没有可读取的画面。")
            frame = oriented(frame)
    return frame


def thumbnail(path, kind, seconds):
    frame = read_frame(path, kind, seconds)
    h, w = frame.shape[:2]
    if max(h, w) > 1200:
        scale = 1200 / max(h, w)
        frame = cv2.resize(frame, (round(w * scale), round(h * scale)))
    ok, data = cv2.imencode(".jpg", frame)
    if not ok:
        raise InputError("预览图无法生成。")
    return data.tobytes()


def regions_valid(regions):
    if not isinstance(regions, list) or len(regions) > 80:
        raise InputError("每个任务最多 80 个选区。")
    output = []
    for region in regions:
        try:
            values = {k: float(region[k]) for k in ("x", "y", "w", "h")}
            start = float(region.get("start", 0))
            end = None if region.get("end") is None else float(region["end"])
        except (KeyError, TypeError, ValueError) as exc:
            raise InputError("选区坐标有误。") from exc
        if not all(math.isfinite(x) and 0 <= x <= 1 for x in values.values()):
            raise InputError("选区坐标须在画面以内。")
        x, y, w, h = (values[k] for k in ("x", "y", "w", "h"))
        if min(w, h) <= 0 or x + w > 1.00001 or y + h > 1.00001:
            raise InputError("选区超出画面。")
        if (
            not math.isfinite(start)
            or start < 0
            or (end is not None and (not math.isfinite(end) or end <= start))
        ):
            raise InputError("选区结束时间须晚于开始时间。")
        output.append({**values, "start": start, "end": end})
    return output


def make_ocr():
    from rapidocr import EngineType, RapidOCR

    options = {
        "Det.engine_type": EngineType.ONNXRUNTIME,
        "Cls.engine_type": EngineType.ONNXRUNTIME,
        "Rec.engine_type": EngineType.ONNXRUNTIME,
        "EngineConfig.onnxruntime.intra_op_num_threads": 1 if PARALLEL_INFERENCE.get() else 2,
        "EngineConfig.onnxruntime.inter_op_num_threads": 1,
    }
    folder = MODEL.parent / "rapidocr"
    weights = {
        "Det.model_path": "ch_PP-OCRv4_det_mobile.onnx",
        "Cls.model_path": "ch_ppocr_mobile_v2.0_cls_mobile.onnx",
        "Rec.model_path": "ch_PP-OCRv4_rec_mobile.onnx",
    }
    for key, filename in weights.items():
        path = folder / filename
        if not path.is_file():
            raise InputError("随平台分发的 OCR 模型缺少 " + filename)
        options[key] = str(path)
    return RapidOCR(params=options)


def detect(
    frame,
    face,
    text,
    targets=None,
    *,
    license_plates=False,
    car_logo=False,
    logo_retry=False,
    source_scan=False,
    terms=None,
):
    checkpoint()
    h, w = frame.shape[:2]
    findings = []
    if car_logo:
        if logo_retry:
            findings.extend(
                (w - right, y, w - x, bottom, tag)
                for x, y, right, bottom, tag in car_logos.locate(cv2.flip(frame, 1))
            )
        else:
            findings.extend(
                car_logos.source_boxes(frame) if source_scan else car_logos.locate(frame)
            )
    if license_plates:
        findings.extend(plates.locate(frame))
    if face:
        if not hasattr(LOCAL, "face"):
            # OpenCV's Windows filename loader can reject Unicode directories.
            weights = np.frombuffer(MODEL.read_bytes(), dtype=np.uint8)
            LOCAL.face = cv2.FaceDetectorYN.create(
                "onnx", weights, np.empty(0, dtype=np.uint8), (320, 320), 0.7, 0.3
            )
        scale = min(1.0, 900 / max(h, w))
        size = (max(2, round(w * scale)), max(2, round(h * scale)))
        resized = cv2.resize(frame, size) if size != (w, h) else frame
        LOCAL.face.setInputSize(size)
        _, boxes = LOCAL.face.detect(resized)
        for box in [] if boxes is None else boxes:
            x, y, bw, bh = box[:4] / scale
            findings.append((x - bw * 0.12, y - bh * 0.15, x + bw * 1.12, y + bh * 1.15, "人脸"))
    if text and (targets is None or QR in targets):
        checkpoint()
        findings.extend(qr_regions(frame))
    # Disambiguate printed telephone rows even in plate-only mode. Never expose or
    # paint the OCR evidence unless text masking itself was requested.
    scan_text = text and (targets is None or bool(set(targets) - {QR}))
    corroborate = any(b[4] == "车牌" for b in findings) and flat_card(frame)
    if scan_text or corroborate:
        checkpoint()
        if not hasattr(LOCAL, "ocr"):
            LOCAL.ocr = make_ocr()
        result = LOCAL.ocr(frame)
        if result.boxes is not None and result.txts:
            if corroborate:
                phones = text_regions(result.boxes, result.txts, ["手机号"], None)
                checked = reconcile_document_text(frame, findings + phones)
                findings = [box for box in checked if box[4] != "敏感文字|手机号"]
            if scan_text:
                findings.extend(text_regions(result.boxes, result.txts, targets, terms))
    return reconcile_document_text(frame, findings)


def flat_card(frame):
    thumb = frame[::6, ::6].reshape(-1, 3)
    page = np.median(thumb, axis=0)
    return (np.abs(thumb - page).max(axis=1) < 12).mean() >= 0.85


def reconcile_document_text(frame, findings):
    """On flat cards, a row of phone digits can also activate the plate detector.
    Keep the real OCR mask when the two detections describe the same printed row.
    """
    text = [b for b in findings if b[4].startswith("敏感文字|") and "车牌号" not in b[4]]
    if not text or not any(b[4] == "车牌" for b in findings):
        return findings
    thumb = frame[::6, ::6].reshape(-1, 3)
    page = np.median(thumb, axis=0)
    if (np.abs(thumb - page).max(axis=1) < 12).mean() < 0.85:
        return findings
    h, w = frame.shape[:2]
    out = []
    for box in findings:
        x, y, xx, yy, label = box
        if label == "车牌":
            overlap = any(
                max(0, min(xx, b[2]) - max(x, b[0])) * max(0, min(yy, b[3]) - max(y, b[1]))
                > 0.88 * max(1, (b[2] - b[0]) * (b[3] - b[1]))
                for b in text
            )
            surround = frame[
                max(0, int(y) - 4) : min(h, math.ceil(yy) + 4) : 3,
                max(0, int(x) - 4) : min(w, math.ceil(xx) + 4) : 3,
            ]
            if (
                overlap
                and surround.size
                and (np.abs(surround - page).max(axis=2) < 12).mean() > 0.70
            ):
                continue
        out.append(box)
    return out


def sensitive_text(words):
    return bool(text_types(words))


def plate_enabled(config):
    if "plates" in config:
        return bool(config["plates"])
    targets = config.get("targets")
    return (
        "车牌号" in targets
        if targets is not None
        else bool(config.get("face") or config.get("ocr"))
    )


def active_at(seconds, config):
    window = config.get("window") or {}
    zones = config.get("search_zones")
    return detection_zones.inside(seconds, window) and (
        not zones or any(detection_zones.inside(seconds, r) for r in zones)
    )


def _automatic(frame, seconds, config):
    return detection_zones.detect(
        frame,
        seconds,
        config,
        detect,
        config.get("face", False),
        config.get("ocr", False),
        config.get("targets"),
        license_plates=plate_enabled(config),
        car_logo=bool(config.get("car_logo")),
        logo_retry=bool(config.get("logo_retry")),
        source_scan=bool(config.get("source_scan")),
        terms=config.get("terms"),
    )


def _ordered_frames(images, config, memo):
    enabled = bool(
        config
        and (
            config.get("face")
            or config.get("ocr")
            or config.get("car_logo")
            or plate_enabled(config)
        )
    )

    def coverage(frame, at):
        if not enabled or not active_at(at, config):
            return None
        return tuple(detection_zones.bounds(config, at, frame.shape[1], frame.shape[0]))

    return memo.ordered(images, lambda f, t: _automatic(f, t, config), coverage, parallel=enabled)


def regions_at(frame, seconds, config, detected=None):
    h, w = frame.shape[:2]
    if detected is None:
        detected = _automatic(frame, seconds, config) if active_at(seconds, config) else []
    found = list(detected)
    for r in config["regions"]:
        if seconds >= r["start"] and (r["end"] is None or seconds < r["end"]):
            found.append(
                (r["x"] * w, r["y"] * h, (r["x"] + r["w"]) * w, (r["y"] + r["h"]) * h, "手动选区")
            )
    boxes = []
    for left, top, right, bottom, label in found:
        x, y = max(0, math.floor(left)), max(0, math.floor(top))
        x2, y2 = min(w, math.ceil(right)), min(h, math.ceil(bottom))
        if x < x2 and y < y2:
            boxes.append((x, y, x2, y2, label))
    return boxes


def paint(frame, boxes):
    for x, y, x2, y2, _ in boxes:
        frame[y:y2, x:x2] = 0


def scan_video(src_path, config, progress):
    config = config | {"source_scan": True}
    manifest = []
    shots = []
    allowed = []
    previous = None
    previous_zones = None
    shot = 0
    memo = FrameMemo()
    with av.open(str(src_path)) as src:
        source = src.streams.video[0]
        rate = source.average_rate or Fraction(25)
        shape = None

        def frames():
            nonlocal shape
            origin = None
            for i, item in enumerate(src.decode(source)):
                checkpoint()
                when = item.time if item.time is not None else i / float(rate)
                if origin is None:
                    origin = when
                elapsed = max(0.0, when - origin)
                if i >= MAX_FRAMES or elapsed > MAX_SECONDS + 0.1:
                    raise InputError("视频超过处理上限。")
                frame = oriented(item)
                if shape is None:
                    shape = frame.shape[:2]
                if frame.shape[:2] != shape:
                    raise InputError("视频中途切换尺寸，请先分段。")
                yield elapsed, frame

        with closing(_ordered_frames(frames(), config, memo)) as measured:
            for i, (elapsed, frame, findings) in enumerate(measured):
                sig = video_tracks.shot_signature(frame)
                current_zones = detection_zones.bounds(config, elapsed, shape[1], shape[0])
                if video_tracks.is_cut(previous, sig) or (
                    previous_zones is not None and current_zones != previous_zones
                ):
                    shot += 1
                previous = sig
                previous_zones = current_zones
                shots.append(shot)
                allowed.append(active_at(elapsed, config))
                manifest.append((elapsed, regions_at(frame, elapsed, config, findings)))
                if i == 0 or (i + 1) % 12 == 0:
                    progress(i + 1)
        if not manifest or (source.frames and source.frames != len(manifest)):
            raise InputError("源视频解码不完整。")
    if len(manifest) % 12:
        progress(len(manifest))
    if "frame_stats" in config:
        config["frame_stats"]["source"] = memo.stats()
    h, w = shape
    result = video_tracks.complete(manifest, shots, allowed, w, h)
    return detection_zones.clip_tracks(result, config, w, h)


def render(src_path, kind, dest, config, progress):
    prepared = config.get("source_manifest")
    if kind == "image":
        frame = photo(src_path)
        boxes = (
            list(prepared[0][1])
            if prepared is not None
            else regions_at(frame, 0, config | {"source_scan": True})
        )
        paint(frame, boxes)
        Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)).save(dest, format="PNG")
        return [(0.0, boxes)]
    manifest = (
        [(at, list(boxes)) for at, boxes in prepared]
        if prepared is not None
        else scan_video(src_path, config, progress)
    )
    if "stage_progress" in config:
        config["stage_progress"]("正在写入静音视频")
    encode_video(src_path, dest, manifest)
    return manifest


def encode_video(src_path, dest, manifest):
    with (
        av.open(str(src_path)) as src,
        av.open(str(dest), "w", format="mp4", options={"movflags": "+faststart"}) as out,
    ):
        source = src.streams.video[0]
        rate = source.average_rate or Fraction(25)
        clock = Fraction(1, 90000)
        encoded = out.add_stream("libx264", rate=Fraction(float(rate)).limit_denominator(1001))
        encoded.pix_fmt = "yuv420p"
        encoded.codec_context.time_base = clock
        encoded.options = {"crf": "15", "preset": "veryfast", "bf": "0"}
        origin, last_pts = None, -1
        encoded_count = 0
        for i, item in enumerate(src.decode(source)):
            checkpoint()
            when = item.time if item.time is not None else i / float(rate)
            if origin is None:
                origin = when
            elapsed = max(0.0, when - origin)
            if i >= MAX_FRAMES or elapsed > MAX_SECONDS + 0.1:
                raise InputError("视频超过首版处理上限。")
            frame = oriented(item)
            if i >= len(manifest) or abs(manifest[i][0] - elapsed) > 0.01:
                raise InputError("源时间轴变化，请重新提交。")
            paint(frame, manifest[i][1])
            h, w = frame.shape[:2]
            if i == 0:
                encoded.width, encoded.height = w + w % 2, h + h % 2
            if (w + w % 2, h + h % 2) != (encoded.width, encoded.height):
                raise InputError("视频中途切换尺寸，请先分段。")
            if h % 2 or w % 2:
                frame = cv2.copyMakeBorder(frame, 0, h % 2, 0, w % 2, cv2.BORDER_REPLICATE)
            image = av.VideoFrame.from_ndarray(frame, format="bgr24")
            image.pts = max(last_pts + 1, round(elapsed / clock))
            image.time_base, last_pts = clock, image.pts
            for packet in encoded.encode(image):
                out.mux(packet)
            encoded_count += 1
        if encoded_count != len(manifest) or (source.frames and source.frames != len(manifest)):
            raise InputError("视频解码不完整，无法交付。")
        for packet in encoded.encode():
            out.mux(packet)


class ResidualTargets(InputError):
    def __init__(self, findings):
        types = sorted(
            {"车牌" if box[4] == "复扫补遮" else box[4].split("|")[1] for _, box in findings}
        )
        super().__init__(f"输出仍检测到可见{'、'.join(types)}候选，涉及 {len(findings)} 处。")
        self.findings = findings


def verify_media(path, kind, manifest, config=None, progress=None, *, memo=None):
    from collections import Counter

    counts = Counter()
    categories = Counter()
    covered_frames = 0
    checked = 0
    car_logo_frames = 0
    plate_frames = 0
    residual_checks = 0
    rescans = Counter()
    residuals = []
    zone_counts = [{"checked": 0, "covered": 0} for _ in (config or {}).get("search_zones", [])]

    def check(frame, at, findings=None):
        nonlocal checked, covered_frames, plate_frames, car_logo_frames, residual_checks
        checkpoint()
        if checked >= len(manifest):
            raise InputError("输出视频帧数不一致。")
        expected, boxes = manifest[checked]
        if abs(expected - at) > 0.09:
            raise InputError("输出时间戳核验失败。")
        checked += 1
        if (
            progress
            and len(manifest) > 1
            and (checked == 1 or checked % 12 == 0 or checked == len(manifest))
        ):
            progress(f"正在复扫输出 {checked}/{len(manifest)} 帧")
        covered_frames += bool(boxes)
        detection_zones.check_frame(
            config, expected, boxes, frame.shape[1], frame.shape[0], zone_counts
        )
        car_logo_frames += any(b[4] in ("车标", "复扫补遮|车标") for b in boxes)
        plate_frames += any(b[4] in ("车牌", "复扫补遮") for b in boxes)
        for x, y, xx, yy, label in boxes:
            area = frame[y:yy, x:xx]
            if (
                not area.size
                or float(area.mean()) > 9
                or float(np.percentile(area[::2, ::2], 99)) > 36
            ):
                raise InputError("输出画面的遮挡区域未通过像素核验。")
            kind, *parts = label.split("|")
            counts[kind] += 1
            categories.update(parts or [kind])
        # Re-detect on the encoded bytes, including targets missed in the first pass.
        if config is not None and active_at(expected, config):
            scan_plates = plate_enabled(config)
            scan_faces = config.get("face", False)
            scan_text = config.get("ocr", False)
            targets = config.get("targets")
            residual_checks += int(scan_plates)
            if config.get("car_logo"):
                rescans["车标"] += 1
            if scan_faces:
                rescans["人脸"] += 1
            if scan_plates:
                rescans["车牌"] += 1
            if scan_text and (targets is None or QR in targets):
                rescans[QR] += 1
            if scan_text and (targets is None or set(targets) - {QR}):
                rescans["敏感文字"] += 1
            measured = _automatic(frame, expected, config) if findings is None else findings
            if config.get("recheck_logo") and config.get("car_logo"):
                retry = _automatic(
                    frame,
                    expected,
                    config | {"face": False, "plates": False, "ocr": False, "logo_retry": True},
                )
                measured = list(measured) + retry
            for left, top, right, bottom, category in measured:
                h, w = frame.shape[:2]
                cx, cy = (left + right) * 0.5, (top + bottom) * 0.5
                rw, rh = max(1, (right - left) * 0.23), max(1, (bottom - top) * 0.18)
                core = frame[
                    max(0, int(cy - rh)) : min(h, math.ceil(cy + rh)),
                    max(0, int(cx - rw)) : min(w, math.ceil(cx + rw)),
                ]
                if core.size and float((core.max(axis=2) > 45).mean()) > 0.12:
                    residuals.append(
                        (
                            checked - 1,
                            (
                                max(0, math.floor(left)),
                                max(0, math.floor(top)),
                                min(w, math.ceil(right)),
                                min(h, math.ceil(bottom)),
                                "复扫补遮" if category == "车牌" else "复扫补遮|" + category,
                            ),
                        )
                    )

    if kind == "image":
        check(photo(path), 0.0)
    else:
        with av.open(str(path)) as src:
            if src.streams.audio:
                raise InputError("输出中仍含音轨。")

            def outputs():
                for index, item in enumerate(src.decode(video=0)):
                    checkpoint()
                    if index >= len(manifest):
                        raise InputError("输出视频帧数不一致。")
                    expected = manifest[index][0]
                    if abs(expected - (item.time or 0.0)) > 0.09:
                        raise InputError("输出时间戳核验失败。")
                    yield expected, item.to_ndarray(format="bgr24")

            with closing(_ordered_frames(outputs(), config, memo or FrameMemo())) as measured:
                for at, frame, candidates in measured:
                    check(frame, at, candidates)
    if checked != len(manifest):
        raise InputError("复核时发现缺失帧。")
    if any(not c["checked"] for c in zone_counts):
        raise InputError("有检测选区未覆盖任何可用画面，请重新确认时段。")
    if config:
        for r in config.get("regions", []):
            if not any(
                at >= r["start"] and (r["end"] is None or at < r["end"]) for at, _ in manifest
            ):
                raise InputError("部分标注时段内没有可用视频帧，请扩大该选区的起止范围。")
    if residuals:
        raise ResidualTargets(residuals)
    return {
        "passed": bool(counts),
        "frames": checked,
        "covered_frames": covered_frames,
        "hits": dict(counts),
        "categories": dict(categories),
        "zone_checks": zone_counts,
        "plate_detection": bool(config is not None and plate_enabled(config)),
        "car_logo_detection": bool(config and config.get("car_logo")),
        "car_logo_frames": car_logo_frames,
        "plate_frames": plate_frames,
        "residual_plate_checks": residual_checks,
        "rescans": dict(rescans),
        "audio_removed": kind == "video",
    }


def verify_delivery(source, kind, path, manifest, config, progress):
    """Repair newly detected output regions, then independently decode and test the new bytes."""
    repaired = set()
    memo = FrameMemo() if kind == "video" else None
    for attempt in range(3):
        progress("正在逐帧复核输出" if kind == "video" else "正在复核输出图片")
        try:

            def verify_progress(label):
                progress(label if attempt == 0 else f"{label} · 补遮后第 {attempt} 次")

            report = verify_media(path, kind, manifest, config, verify_progress, memo=memo)
            if kind == "image":
                expected = photo(source)
                paint(expected, manifest[0][1])
                if not np.array_equal(expected, photo(path)):
                    raise InputError("导出图片与已核准的遮挡范围不一致，请重新处理。")
                report["preserved_background"] = True
            if kind == "video":
                report["timeline"] = timeline.summarize(manifest)
                report["inference"] = {
                    "source": config.get("frame_stats", {}).get("source", {}),
                    "verification": memo.stats(),
                    "passes": attempt + 1,
                    "max_workers": WORKERS,
                }
            report["rescan_repaired_frames"] = len(repaired)
            return report
        except ResidualTargets as exc:
            request = config.get("request_correction")
            if attempt == 2 or (
                request and not request(f"复扫发现 {len(exc.findings)} 处待补遮区域")
            ):
                return {
                    "passed": False,
                    "reason": str(exc) + " 已停止交付，请人工复核。",
                    "rescan_repaired_frames": len(repaired),
                }
            for index, box in exc.findings:
                manifest[index][1].append(box)
                repaired.add(index)
            progress(f"正在局部补遮 {len(exc.findings)} 处复扫候选")
            if kind == "image":
                frame = photo(source)
                paint(frame, manifest[0][1])
                Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)).save(path, format="PNG")
            else:
                encode_video(source, path, manifest)
