"""Read-only measurements for the Agent. No original text, pixels or filenames in the result."""

import io
import re
from collections import Counter

from backend.media import media_redaction as media
from backend.media import video_timeline as timeline
from backend.rules import masking_scope as scope
from backend.inspection import hit_locations as findings
from backend.agent.cancellation import checkpoint
from backend.documents.field_rules import InputError
from backend.media.ocr_detection import TARGETS

AREA_NAMES = {
    "upper": "上半部分",
    "lower": "下半部分",
    "left": "左半部分",
    "right": "右半部分",
    "top_left": "左上角",
    "top_right": "右上角",
    "bottom_left": "左下角",
    "bottom_right": "右下角",
}


def document_coverage(readings, ext, meta):
    """Describe measured layers without looking at file contents or model prose."""
    structure = meta.get("structure", {})
    visual_count = structure.get("scan_pages", meta.get("embedded_images", 0))
    image_label = "扫描页" if ext == "pdf" else "内嵌图片"
    parts = {}
    names = {item["tool"] for item in readings}
    all_images = 0
    for item in readings:
        data = item["data"]
        if item["tool"] == "inspect_document_part":
            number = data.get("page") or data.get("slide") or data.get("part")
            if number:
                parts[number] = data.get("visual_units_checked", 0)
        elif item["tool"] == "inspect_document_images":
            all_images = data["checked"]
    total_parts = next(
        (structure[k] for k in ("pages", "slides", "sheets", "stories") if k in structure),
        0,
    )
    full_text = "inspect_asset" in names or bool(total_parts and len(parts) == total_parts)
    checked, pending = [], []
    if "lookup_policy" in names:
        checked.append("规则快照")
    if full_text:
        checked.append("整份正文")
    if parts:
        unit = {"pdf": "页", "pptx": "张幻灯片", "xlsx": "张表"}.get(ext, "部分")
        checked.append("第 " + "、".join(map(str, sorted(parts))) + " " + unit)
    if not full_text:
        pending.append("其余正文" if parts else "文档正文")
    image_count = max(all_images, sum(parts.values()))
    if visual_count and image_count:
        checked.append(f"{image_label} {image_count}/{visual_count}")
    elif not visual_count and "inspect_document_images" in names:
        checked.append(f"{image_label} 0 个")
    if visual_count > image_count:
        pending.append(f"{image_label} {visual_count - image_count} 个")
    return {"checked": checked, "pending": pending}


def coverage_note(coverage):
    return (
        "已查："
        + ("、".join(coverage["checked"]) or "无")
        + "。待查："
        + ("、".join(coverage["pending"]) or "无")
        + "。"
    )


PART_NUMBER = r"(?:\d{1,6}|[零一二两三四五六七八九十百]{1,6})"
PART_UNIT = r"(?:页|张表|张幻灯片|个工作表|部分)"
PART = re.compile(
    rf"(?:第\s*|(?<!\d)(?={PART_NUMBER}\s*(?:至|到|[-~～—–])))({PART_NUMBER})\s*"
    rf"(?:(?:{PART_UNIT}\s*)?(?:至|到|[-~～—–])\s*第?\s*({PART_NUMBER})\s*)?{PART_UNIT}"
)
IMAGES = re.compile("扫描页|内嵌图片|嵌入图片|文档图像|图像页|图片|照片")
TIMELINE = re.compile(
    "全片|逐帧|整段|整部|整条视频|整个视频|完整视频|全部帧|所有帧|时间轴|出现时段|哪些时段"
)
FRAME_TIME = re.compile(
    rf"(?:第\s*({scope.NUMBER})\s*秒|({scope.NUMBER})\s*秒(?:处|时|的?画面|那一帧))"
)
MEDIA_PROPERTIES = re.compile(
    "属性|尺寸|大小|宽度|高度|宽高|分辨率|像素|时长|片长|多长|总帧数|帧率|格式"
)


def frame_time(text, duration):
    """An explicit still-frame query must not silently turn into a whole-video query."""
    if scope.requested_times(text, duration) or TIMELINE.search(text):
        return None
    values = FRAME_TIME.findall(text)
    return scope.seconds(values[0][0] or values[0][1]) if len(values) == 1 else None


def video_gap(work, text, duration):
    requested = set(scope.requested_times(text, duration))
    second = frame_time(text, duration)
    if second is not None:
        if any(
            row["tool"] == "scan_visual_frame" and row["data"].get("second") == second
            for row in work.readings
        ):
            return None
        return f"请用 scan_visual_frame 检查指定的第 {second:g} 秒画面。"
    if not requested and not TIMELINE.search(text) and re.search("单帧|一帧|首帧", text):
        if not any(row["tool"] == "scan_visual_frame" for row in work.readings):
            return "请用 scan_visual_frame 检查所需画面。"
        return None
    scans = [r["data"] for r in work.readings if r["tool"] == "inspect_video_timeline"]
    if not scans:
        return "请用 inspect_video_timeline 取得所需时间范围的实测结果。"
    for data in scans:
        checked, total = data.get("checked_frames", 0), data.get("total_frames", 0)
        known_frames = work.job["meta"].get("frames")
        if not 0 < checked <= total or (known_frames and total != known_frames):
            continue
        windows = data.get("windows") or [data.get("window", {})]
        measured = {(w.get("start"), w.get("end")) for w in windows}
        if requested and requested != {(0, duration)}:
            if measured == requested:
                return None
        elif checked == total and (not duration or measured == {(0, duration)}):
            return None
    return "请用 inspect_video_timeline 按用户的完整时段重新检查，检查全片时起止秒数均传 null。"


def document_gap(work, names, text):
    # Excluded layers (e.g. “只检查正文，不查扫描页”) do not expand the request.
    text = "，".join(
        clause
        for clause in scope.positive_clauses(text)
        if not re.search(r"(?:不查|不检查|跳过|排除)", clause)
    )
    pages = {
        r["data"].get("page") or r["data"].get("slide") or r["data"].get("part")
        for r in work.readings
        if r["tool"] == "inspect_document_part"
    }
    part_requests = PART.findall(text)
    policy = re.search("规则|策略", text)
    whole = re.search("整份|整件|整个文件|全面|全部内容|所有内容|全量", text)
    if policy and "lookup_policy" not in names:
        return "请用 lookup_policy 核对规则快照。"
    if part_requests:
        for first, last in part_requests:
            start, end = (int(scope.seconds(s)) for s in (first, last or first))
            if (
                start > end
                or end - start >= len(pages)
                or not all(n in pages for n in range(start, end + 1))
            ):
                return "请用 inspect_document_part 逐一检查用户指定的部分。"
        # “全面检查第 2 页” scopes the adjective to that page; “全面检查，特别是第 2 页” adds a focus.
        if not whole or not re.search("特别|尤其|重点|其中|另外|同时|包括|[，,。；;]", text):
            return None
    coverage = document_coverage(work.readings, work.job["ext"], work.job["meta"])
    body = re.search("正文|文字层|文本层|文本内容", text)
    images = IMAGES.search(text)
    if re.search(
        r"(?:只|仅)(?:要|需)?(?:检查|看|查|扫描|检测)?\s*(?:整份(?:文档|文件)?的?)?(?:正文|文字层|文本|规则|策略|扫描页|内嵌图片)",
        text,
    ):
        whole = False
    if (
        not whole
        and policy
        and re.search(
            "只查|仅查|检查规则|查看规则|核对规则|检查策略|当前规则|当前策略|规则版本|策略版本|规则缺口|缺.*规则|规则.*(?:有哪些|是什么|哪些|版本|缺失|适用|缺口)",
            text,
        )
        and not (
            body
            or images
            or re.search("命中|识别|盘点|位置|有哪些字段|敏感(?:信息|内容|数据)", text)
        )
    ):
        return None
    if not whole and (body or images or findings.TOPIC.search(text)):
        if (body or findings.TOPIC.search(text) and not images) and "inspect_asset" not in names:
            return "请用 inspect_asset 检查文档正文。"
        if images and "inspect_document_images" not in names:
            return "请用 inspect_document_images 检查文档图像。"
        return None
    if coverage["pending"]:
        return "请用 inspect_sensitive_content 完成整份文件检查。" + coverage_note(coverage)
    return None


def required_observation(work):
    """An asset's width or a rule lookup cannot answer questions about actual detections."""
    names = {r["tool"] for r in work.readings}
    if not names:
        return "请先从绑定附件取得实测结果。"
    text = getattr(work, "inspection_directives", "")
    if (
        work.doc is not None
        and findings.TOPIC.search(text)
        and not getattr(work, "queried_positions", False)
        and not (
            {"inspect_document_images", "inspect_document_part"} & names
            and re.search("内嵌图片|图像页|扫描页|图片|照片|第.{1,6}(?:页|张表)", text)
        )
    ):
        return "请用 locate_document_hits 查询实际命中位置，先从 offset=0 开始。"
    if work.doc is not None:
        return document_gap(work, names, text)
    duration = work.job["meta"].get("duration") or 0
    # A request for dimensions or the rule version is not an instruction to scan pixels.
    policy = re.search("规则|策略", text)
    properties = MEDIA_PROPERTIES.search(text)
    if policy and "lookup_policy" not in names:
        return "请用 lookup_policy 核对规则快照。"
    if properties and "inspect_asset" not in names:
        return "请用 inspect_asset 核对媒体属性。"
    if (properties or policy) and not (
        scope.requested_times(text, duration)
        or frame_time(text, duration) is not None
        or re.search("命中|扫描|识别|敏感|出现|逐帧|时间轴", text)
        or (not policy and scope.AUTO_TARGETS.search(text))
    ):
        return None
    if scope.mentions_logo(text) and "车标" not in scope.target_constraints(text)[1]:
        if not any(
            "车标" in item["data"].get("targets", ())
            for item in work.readings
            if item["tool"] in ("scan_visual_frame", "inspect_video_timeline")
        ):
            return "本次要求检查车标，请使用 car_logo 检测，车牌结果不能替代。"
    if work.kind == "video" and (gap := video_gap(work, text, duration)):
        return gap
    if not {"scan_visual_frame", "inspect_video_timeline"} & names:
        return "画面属性不能回答问题。请获取画面或视频的实测结果。"
    return None


def visual_limits(work, faces, plates, text_types, car_logo=None):
    text = getattr(work, "inspection_directives", "")
    scope.validate_subjects(text)
    if scope.partial_item(text):
        raise InputError("检查时请指定完整目标所在的画面区域。")
    duration = work.job["meta"].get("duration", 0)
    areas = scope.requested_areas(text, duration)
    zones = [scope.manual_region(name, {"start": start, "end": end}) for name, start, end in areas]
    labels = [AREA_NAMES[name] for name, _, _ in areas]
    normalized = re.sub("查看|查找|检查|扫描|统计|查一下", "检测", text)
    requested, excluded = scope.target_constraints(normalized)
    named_logo = scope.mentions_logo(normalized)
    if car_logo is None or (
        not requested
        and getattr(work, "read_only", False)
        and (
            not normalized
            or re.search("全部|全量|完整|全面|敏感信息|有哪些风险|所有目标", normalized)
        )
    ):
        car_logo = work.config.get("car_logo", True)
    if named_logo:
        car_logo = True
    if requested:
        car_logo = "车标" in requested
    if "车标" in excluded:
        car_logo = False
    # An omitted detector cannot establish a zero count for an explicitly requested category.
    # Keep explicit "only" restrictions and preserve exclusions from the original request.
    if not requested:
        named, _ = scope.target_constraints(
            "，".join("仅" + c for c in scope.positive_clauses(normalized))
        )
        faces = faces or "人脸" in named
        plates = plates or "车牌" in named
        extra = (named & TARGETS) if "敏感文字" not in named else TARGETS
        text_types = set(text_types or ()) | extra
    types = set(text_types or ())
    if requested:
        faces = "人脸" in requested
        plates = "车牌" in requested
        types = (requested & TARGETS) if "敏感文字" not in requested else set(TARGETS)
    faces = faces and "人脸" not in excluded
    plates = plates and "车牌" not in excluded
    types.difference_update(excluded)
    if "车牌" in excluded:
        types.discard("车牌号")
    if "敏感文字" in excluded:
        types.intersection_update({"二维码"})
    if not (faces or plates or types or car_logo):
        raise InputError("请明确需要检查的目标。")
    return faces, plates, sorted(types), zones, labels, car_logo


def targets(faces, plates, text, car_logo=False):
    return (
        (["人脸"] if faces else [])
        + (["车牌"] if plates else [])
        + (["车标"] if car_logo else [])
        + sorted(set(text or ()))
    )


def document_visuals(work):
    if not work.rich or not getattr(work, "read_only", False):
        raise InputError("仅支持只读检查业务文档中的图像。")
    doc = work.doc
    counts = Counter()
    items = []
    progress = getattr(work, "inspection_progress", lambda _: None)
    pdf = work.job["ext"] == "pdf"
    if pdf:
        units = [(i, page) for i, page in enumerate(doc.pages, 1) if page.raster]
    else:
        units = list(enumerate(doc.pictures, 1))
    for i, (number, unit) in enumerate(units, 1):
        checkpoint()
        progress(f"正在只读检测文档图像 {i}/{len(units)}")
        if pdf:
            found = doc.scan(number)["visual_hits"]
        else:
            image = media.photo(io.BytesIO(unit))
            boxes = media.detect(image, True, True, license_plates=True, terms=work.terms)
            found = dict(
                Counter(label for *_, tag in boxes for label in (tag.split("|")[1:] or [tag]))
            )
        counts.update(found)
        item = {"number": number, "hits": found}
        if work.job["ext"] == "pptx":
            slide = doc.picture_slides[number - 1]
            item.update(slide=slide, hidden=doc.frames[slide - 1]["hidden"])
        items.append(item)
    return {
        "scope": "page" if pdf else "picture",
        "units": items,
        "counts": dict(counts),
        "checked": len(units),
    }, f"已只读检查 {len(units)} 个文档图像单元"


def inspect_content(work):
    """Inspect the entire bound source. Keep text and visual evidence separate."""
    if not getattr(work, "read_only", False):
        raise InputError("请在只读任务中执行文件盘点。")
    if getattr(work, "measured", None) is not None:
        return work.measured, "已复用本轮完整检查结果"
    info = work.call("inspect_asset", work.inspect)
    policy = work.call("lookup_policy", work.policy)
    result = {
        "kind": work.kind,
        "version": policy["version"],
        "missing_types": policy["missing_types"],
        "project_requirements": policy["project_requirements"],
    }
    if work.doc is not None:
        result.update(
            field_counts=info["field_counts"],
            private_hits=info.get("private_hits", {}),
            effective=work.rule_summary(),
            rows=info["rows"],
            structure=info.get("structure", {}),
        )
        if info.get("additional_literals"):
            result["additional_literals"] = info["additional_literals"]
        if work.rich:
            visuals = work.call("inspect_document_images", lambda: document_visuals(work))
            result.update(
                visual_hits=visuals["counts"],
                visual_units_checked=visuals["checked"],
                visual_unit=visuals["scope"],
            )
    elif (
        work.kind == "image"
        or frame_time(
            getattr(work, "inspection_directives", ""), work.job["meta"].get("duration") or 0
        )
        is not None
    ):
        result["visual"] = work.call("scan_visual_frame", lambda: work.scan(0, True, True, True))
    else:
        checked = work.call(
            "inspect_video_timeline",
            lambda: work.scan_timeline(True, True, sorted(TARGETS), None, None),
        )
        result["timeline"] = timeline.compact(checked)
    work.measured = result
    return result, "已按文件类型完成只读检查，无交付副本"
