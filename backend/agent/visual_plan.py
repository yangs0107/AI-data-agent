"""Bind a file agent's tool choices to a local measurement of the authorized source."""

import re
from collections import Counter

from backend.agent import task_plan
from backend.documents.field_rules import InputError
from backend.media import media_redaction as media
from backend.media.ocr_detection import TARGETS
from backend.rules import masking_scope as scope


def active(config):
    names = {
        name
        for key, name in (("face", "人脸"), ("plates", "车牌"), ("car_logo", "车标"))
        if config.get(key)
    }
    if config.get("ocr"):
        names.update(config.get("targets") or TARGETS)
    return names


def _selection(work, text):
    only, keep = scope.target_constraints(text)
    required = scope.required_visual_targets(text)
    disabled = {r["target"] for r in work.job["policy"].get("knowledge", []) if not r["enabled"]}
    defaults = {
        name
        for key, name in (("face", "人脸"), ("plates", "车牌"), ("car_logo", "车标"))
        if "visual:" + key not in disabled
    } | TARGETS
    if not only and not required and re.search("沿用|保持原|同上|和之前一样", text):
        defaults = active(work.config)
    # An optional target must still be looked for, even if another target is mandatory.
    named, _ = scope.target_constraints("，".join("仅" + c for c in scope.positive_clauses(text)))
    if re.search("按知识库|按默认|按标准|全部敏感|所有敏感|其他照常", text):
        named |= defaults
    names = (only or (required | named) or defaults) - keep
    if "敏感文字" in names:
        names = (names - {"敏感文字"}) | TARGETS
    if "敏感文字" in keep:
        names -= TARGETS - {"二维码"}
    if "车牌" in keep:
        names.discard("车牌号")
    if "车牌" in names and not only and not required and not named and "敏感文字" not in keep:
        names.add("车牌号")
    elif "车牌" not in names:
        names.discard("车牌号")
    words = sorted(names & TARGETS)
    return dict(
        face="人脸" in names,
        plates="车牌" in names,
        car_logo="车标" in names,
        require_plate="车牌" in required,
        ocr=bool(words),
        targets=words or None,
    )


def prime(work):
    """Preflight once before the model chooses delivery, adjustment or escalation."""
    text = work.user_directives
    scope.validate_subjects(text, document=work.doc is not None)
    if work.doc is not None or work.config.get("base") or getattr(work, "fixed_drawing", False):
        return None
    duration = work.job["meta"].get("duration", 0)
    areas = scope.requested_areas(text, duration)
    times = list(dict.fromkeys(scope.requested_times(text, duration)))
    if (areas and not scope.targeted_positions(text)) or len(times) > 1 or scope.FULL.search(text):
        return None  # The file agent must first supply and validate the exact geometry.
    if re.search("沿用|同上|和之前一样|继续处理|续做", text) and any(
        work.config.get(k) for k in ("regions", "window", "search_zones")
    ):
        return None
    changes = _selection(work, text)
    zones = [scope.manual_region(area, dict(start=a, end=b)) for area, a, b in areas]
    changes.update(
        regions=[],
        search_zones=zones,
        window=dict(zip(("start", "end"), times[0])) if times and not zones else None,
    )
    if not active(changes):
        raise InputError("当前没有获准的检测目标，请指定需要遮挡的类别。")
    scope.check_delivery(text, changes, duration)
    if any(work.config.get(k) != v for k, v in changes.items()):
        result, _ = work.configure(changes)
        if result["state"] != "configured":
            raise InputError(result.get("reason", "无法确认原始检测要求。"))
    work.visual_scope = changes
    return work.call("survey_visual_targets", lambda: survey(work))


def survey(work):
    config = work.config | {
        "terms": work.terms,
        "frame_stats": work.frame_stats,
        "source_scan": True,
    }

    def scan(cfg):
        if work.kind == "image":
            return [(0.0, media.regions_at(media.photo(work.source), 0, cfg))]
        return media.scan_video(
            work.source,
            cfg,
            lambda n: work.store.progress(work.jid, work.run, work.frame_progress("检查源画面", n)),
        )

    manifest = scan(config)
    required = scope.required_visual_targets(work.user_directives)
    if "车标" in required and not any(b[4] == "车标" for _, boxes in manifest for b in boxes):
        if work.correct("未定位到指定车标，按原范围翻转画面复查"):
            retry = scan(
                config | {"face": False, "plates": False, "ocr": False, "logo_retry": True}
            )
            for (at, boxes), (t, extra) in zip(manifest, retry, strict=True):
                if t != at:
                    raise InputError("复查时源画面时间轴已变化。")
                boxes.extend(extra)
            work.logo_retry = True
    counts = Counter()
    for _, boxes in manifest:
        hits = [label for *_, tag in boxes for label in (tag.split("|")[1:] or [tag])]
        counts.update(set(hits) if work.kind == "video" else hits)
    unit = "帧" if work.kind == "video" else "处"
    results = [f"{name} {count} {unit}" for name, count in sorted(counts.items())]
    for name in sorted(
        (required | ({"车标"} if config.get("car_logo") else set())) - counts.keys()
    ):
        if name != "车牌" or "车牌号" not in counts:
            results.append(name + "未检出")
    summary = "，".join(results) or "在指定范围内未检出目标"
    work.survey_manifest = manifest
    work.survey_config = work.config.copy()
    work.detected = dict(counts)
    measured = {k: v for k, v in counts.items() if v}
    if "车牌号" in measured:
        measured["车牌"] = measured["车牌号"]
    missed = sorted(required - measured.keys())
    decision = (
        "缺少指定目标 " + "、".join(missed) + "，停止交付"
        if missed
        else "按实测位置遮挡 " + "、".join(sorted(counts))
        if counts
        else "未命中，不生成空白副本"
    )
    task_plan.record(
        work,
        observations=[summary],
        decisions=[decision],
        rules=task_plan.rules(work),
        phase="等待补充" if missed or not counts else "确认检测结果",
    )
    work.record("visual_decision", decision)
    if missed or not counts:
        work.scope_error = decision + "。请确认目标位置或提供更清晰的原件。"
    return {
        "checked": sorted(active(config)),
        "hits": work.detected,
        "unit": unit,
        "missing": missed,
        "allowed": "request_input" if work.scope_error else "prepare_delivery",
    }, summary


def check_change(work, proposed):
    """If the proposed plan loses real evidence, give the agent an actionable correction."""
    original = getattr(work, "visual_scope", None)
    if not original:
        return
    current = active(proposed)
    detected = set(work.detected)
    if detected - {"车标", "人脸", "车牌", "车牌号"} and not proposed.get("ocr"):
        raise InputError("已命中的文字或二维码不能从处理范围中移除，请沿用实测设置。")
    if "车牌号" in detected and "车牌" in current:
        detected.remove("车牌号")
    if (
        current - active(original)
        or (detected & active(original)) - current
        or any(
            (proposed.get(k) or None) != (original.get(k) or None)
            for k in ("regions", "search_zones", "window")
        )
    ):
        raise InputError("工具选择与本轮授权或实际检测结果不符，请沿用已检查的范围。")
