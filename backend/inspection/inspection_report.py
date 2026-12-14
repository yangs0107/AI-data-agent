"""Export inspection measurements. No raw names, headers, model prose or local paths."""

import io
import json
import time
from itertools import islice
from collections import Counter

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from backend.documents.field_rules import FIELD_NAMES, RULE_NAMES, InputError, kind_of
from backend.workspace.job_store import Conflict
from backend.rules.term_dictionary import CATEGORIES
from backend.inspection.content_inspection import AREA_NAMES, coverage_note, document_coverage
from backend.inspection.hit_locations import Map as LocationMap, EXCEL_ROWS
from backend.inspection.file_screening import note as screen_note, requested_categories
from backend.inspection import value_matching
from backend.workspace import file_references as references

LABELS = {
    "业务编码": "业务编码",
    "指定词": "指定词",
    **FIELD_NAMES,
    "unknown": "自定义字段",
    "自定义字段": "自定义字段",
    **{k: k for k in FIELD_NAMES.values()},
    **{v + "词": v + "词" for v in CATEGORIES.values()},
    **{k: k for k in ("人脸", "车牌", "车标", "二维码", "专有词", "敏感文字")},
}
FORMATS = set(
    "txt csv tsv json jsonl ndjson docx xlsx pptx pdf png jpg jpeg webp mp4 mov webm mkv".split()
)
STATE = {
    "verified": "筛选完成",
    "pending": "筛选完成",
    "answered": "检查完成",
    "needs_input": "需要补充",
    "cancelled": "已停止",
    "failed": "未完成",
    "skipped": "本次跳过",
}


def _number(n):
    return n if type(n) in (int, float) and 0 <= n <= 1_000_000_000 else None


def _label(k):
    return LABELS.get(k) or FIELD_NAMES.get(kind_of(k or ""), "其他类别")


def _targets(data):
    return "、".join(dict.fromkeys(_label(k) for k in data.get("targets", [])))


def _collect(store, cid, tid):
    with store.connection() as db:
        turn = db.execute(
            "SELECT state,created FROM chat_turns WHERE chat=? AND id=?", (cid, tid)
        ).fetchone()
        if turn is None:
            raise KeyError(tid)
        if turn["state"] == "running":
            raise Conflict("检查尚未结束，请等本轮完成后导出。")
        refs = references.source_refs(db, cid)
        files = []
        for row in db.execute(
            """SELECT j.id,j.ext,w.state,i.observations,l.payload,json_extract(w.request,'$.screening') AS screen,
               CASE WHEN j.kind='document' THEN j.meta END AS document_meta
               FROM chat_work w JOIN jobs j ON j.id=w.job
               LEFT JOIN chat_inspections i ON i.turn=w.turn AND i.job=w.job
               LEFT JOIN chat_locations l ON l.turn=w.turn AND l.job=w.job
               WHERE w.turn=? AND (w.action='inspect' OR i.observations IS NOT NULL)
               AND j.state!='deleting' ORDER BY w.rowid""",
            (tid,),
        ):
            if row["id"] not in refs:
                continue
            files.append(
                {
                    "ref": refs[row["id"]],
                    "format": row["ext"].upper() if row["ext"] in FORMATS else "附件",
                    "state": STATE.get(row["state"], "缺少完整记录"),
                    "items": json.loads(row["observations"] or "[]"),
                    "document_meta": json.loads(row["document_meta"])
                    if row["document_meta"]
                    else None,
                    "locations": LocationMap.decode(row["payload"]).rows[:EXCEL_ROWS]
                    if row["payload"]
                    else [],
                    "screening": json.loads(row["screen"]) if row["screen"] else None,
                }
            )
    if not any(f["items"] for f in files):
        raise InputError("本轮没有可导出的检查记录。请先选择仅检查并发送附件。")
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(turn["created"])), files


def _rows(file):
    """Preserve units and locations. Text, images and time segments must not be added together."""
    ref = file["ref"]
    layers = []
    details, positions = [], []
    needs = set()
    categories = set()
    version = ""

    def add(layer, counts, unit, method="", position=None):
        for key, n in counts.items():
            if not _number(n):
                continue
            label = _label(key)
            categories.add(label)
            if position:
                positions.append((ref, layer, position, label, n, unit, None, None))
            else:
                details.append((ref, layer, label, n, unit, method))

    for obs in file["items"]:
        tool, data = obs["tool"], obs["data"]
        areas = [k for k in data.get("areas", []) if k in AREA_NAMES.values()]
        area_note = " · " + "、".join(areas) if areas else ""
        if tool == "inspect_asset":
            if data.get("kind") != "document":
                layers.append("媒体属性")
                continue
            layers.append("文档文本")
            grouped = Counter()
            for row in data.get("methods", []):
                if _number(row.get("count")):
                    grouped[row["type"], row.get("method")] += row["count"]
            if not grouped:
                # Older observations may only contain aggregate field counts.
                add("文档文本", data.get("field_counts", {}), "项")
            for (key, method), count in grouped.items():
                if method not in RULE_NAMES:
                    needs.add(_label(key))
                add("文档文本", {key: count}, "项", RULE_NAMES.get(method, "待确认"))
            add("专有词", data.get("private_hits", {}), "项", "按词库")
        elif tool == "lookup_policy":
            layers.append("规则快照")
            needs.update(_label(k) for k in data.get("missing_types", []))
            if _number(data.get("version")):
                version = f"v{data['version']}"
            project = data.get("project_requirements") or {}
            if _number(project.get("version")):
                version += f" / 项目 v{project['version']}"
                if project.get("requires_human_review"):
                    layers.append("项目须人工复核")
        elif tool == "inspect_document_images":
            if not data.get("checked"):
                continue
            layer = "PDF 图像页" if data.get("scope") == "page" else "内嵌图片"
            layers.append(f"{layer} {_number(data['checked'])} 个")
            add(layer, data.get("counts", {}), "处", "区域检测")
            for u in data["units"]:
                unit = f"第 {_number(u['number'])} " + (
                    "页" if data.get("scope") == "page" else "个"
                )
                if u.get("slide"):
                    unit = f"幻灯片 {_number(u['slide'])} · 图片 {_number(u['number'])}" + (
                        "（隐藏）" if u.get("hidden") else ""
                    )
                add(layer, u["hits"], "处", position=unit)
        elif tool == "inspect_document_part":
            label = f"第 {_number(data.get('page') or data.get('part'))} " + (
                "页" if "page" in data else "部分"
            )
            if data.get("slide"):
                label = f"幻灯片 {_number(data['slide'])}" + (
                    "（隐藏页）" if data.get("hidden") else ""
                )
            layers.append(label)
            add("局部文本", data.get("text_hits", {}), "项", position=label)
            add("局部图像", data.get("visual_hits", {}), "处", position=label)
        elif tool == "scan_visual_frame":
            is_video = file["format"] in ("MKV", "MP4", "MOV", "WEBM")
            label = f"第 {_number(data.get('second'))} 秒单帧" if is_video else "图片"
            label += area_note
            layers.append(label)
            add(label, data.get("categories", {}), "处", _targets(data))
        elif tool == "inspect_video_timeline":
            window = data.get("window", {})
            start, end = _number(window.get("start")), _number(window.get("end"))
            label = f"{start:g} 至 {end:g} 秒" if None not in (start, end) else "已选时段"
            if data.get("windows"):
                label = "、".join(f"{w['start']:g} 至 {w['end']:g} 秒" for w in data["windows"])
            label += area_note
            layers.append(
                f"{label} · {_number(data.get('checked_frames'))} / {_number(data.get('total_frames'))} 帧"
            )
            add(label, data.get("frames_by_target", {}), "帧", _targets(data))
            for seg in data.get("segments", []):
                positions.append(
                    (
                        ref,
                        "视频区间",
                        "按时间戳",
                        _label(seg["label"]),
                        _number(seg["frames"]),
                        "帧",
                        _number(seg["start"]),
                        _number(seg["end"]),
                    )
                )
            if data.get("count", 0) > len(data.get("segments", [])):
                layers.append(f"区间仅列前 {len(data['segments'])} 段")
    notes = []
    if screen := file.get("screening"):
        method = {"any": "任一", "all": "全部", "none": "全不含"}.get(
            screen.get("relation"), "按类别"
        )
        decision = "符合" if screen.get("matched") else "不符合"
        if screen.get("measurement"):
            notes.append(screen_note(screen).rstrip("。"))
        else:
            notes.append(
                f"{decision}条件 · {method} "
                + "、".join(_label(k) for k in screen.get("categories", []))
            )
    for loc, label, _, count in file.get("locations", []):
        add("文档正文", {label: count}, "项", position=loc)
    for obs in file["items"]:
        if obs["tool"] == "document_locations":
            summary = obs["data"]
            if summary.get("groups", 0) > EXCEL_ROWS:
                notes.append(f"正文仅列前 {EXCEL_ROWS} 处，更多位置在聊天检查记录中")
            if summary.get("omitted"):
                notes.append(f"位置存储已达上限，另 {summary['omitted']} 项未列位置")
    if needs:
        notes.append("待确认 " + "、".join(sorted(needs)))
    if not layers or set(layers) <= {"规则快照", "媒体属性"}:
        notes.append("无内容检测证据")
    if layers and not categories and not notes:
        notes.append("本次检测范围未命中")
    state = file["state"]
    if file["format"] in ("MKV", "MP4", "MOV", "WEBM") and state == "检查完成":
        if not any(
            r["tool"] == "inspect_video_timeline"
            and r["data"].get("total_frames")
            and r["data"].get("checked_frames") == r["data"]["total_frames"]
            for r in file["items"]
        ):
            state = "局部检查"
    if file.get("document_meta") is not None:
        coverage = document_coverage(file["items"], file["format"].lower(), file["document_meta"])
        if coverage["pending"] and state == "检查完成":
            state = "局部检查"
        notes.append("待查：" + ("、".join(coverage["pending"]) or "无"))
    summary = (
        ref,
        file["format"],
        state,
        "、".join(dict.fromkeys(layers)) or "未取得数据",
        "、".join(sorted(categories)) or "—",
        version or "—",
        "。".join(notes) or "请复核检测范围",
    )
    return summary, details, positions


def inspection_reply(work):
    """Render a factual response from the same observations used by the report and export."""
    if not work.readings:
        raise InputError("尚未取得实际检查结果，请重新检查。")
    ext = work.job["ext"]
    file = {
        "ref": "",
        "format": ext.upper(),
        "state": "检查完成",
        "items": work.readings,
    }
    summary, details, positions = _rows(file)
    lines = []
    if work.doc is not None:
        lines.append(coverage_note(document_coverage(work.readings, ext, work.job["meta"])))
    else:
        lines.append("已查：" + summary[3] + "。")
    for obs in work.readings:
        data = obs["data"]
        if obs["tool"] == "inspect_asset" and work.doc is None:
            if data.get("width") and data.get("height"):
                size = f"{data['width']} × {data['height']} 像素"
                if data.get("duration"):
                    size += f"，时长 {data['duration']:g} 秒"
                if data.get("fps"):
                    size += f"，帧率 {data['fps']:g} 帧/秒"
                if data.get("frames"):
                    size += f"，共 {data['frames']} 帧"
                lines.append(size)
        if obs["tool"] in ("scan_visual_frame", "inspect_video_timeline") and data.get("targets"):
            lines.append("检测范围：" + _targets(data))
            if (
                "车标" in data["targets"]
                and not data.get("categories", {}).get("车标")
                and not data.get("frames_by_target", {}).get("车标")
            ):
                lines.append(
                    "车标 0 帧" if obs["tool"] == "inspect_video_timeline" else "车标 0 处"
                )
        if obs["tool"] == "lookup_policy":
            if (data.get("project_requirements") or {}).get("requires_human_review"):
                lines.append("项目要求人工复核。")
            if not details:
                for rule in data.get("methods", []):
                    method = RULE_NAMES.get(rule["effective_method"], "待确认")
                    lines.append(f"当前规则 · {_label(rule['kind'])} · {method}")
                if data.get("detectors"):
                    lines.append("当前检测设置：" + "、".join(map(_label, data["detectors"])))
    if summary[5] != "—":
        lines.append("规则版本 " + summary[5])
    focus = requested_categories(getattr(work, "inspection_directives", ""))
    details.sort(key=lambda r: r[2] not in focus)
    positions.sort(key=lambda r: r[3] not in focus)
    for _, layer, label, count, unit, method in details[:12]:
        suffix = f"（{method}）" if method and work.doc is not None else ""
        lines.append(f"{layer} · {label} {count} {unit}{suffix}")
    for _, layer, position, label, count, unit, start, end in positions[:12]:
        if layer == "视频区间":
            if None not in (start, end):
                lines.append(f"{start:g} 至 {end:g} 秒 · {label} {count} {unit}")
        else:
            lines.append(f"{position} · {layer} · {label} {count} {unit}")
    if work.doc is not None and any(r["tool"] == "inspect_asset" for r in work.readings):
        missing = focus.intersection(FIELD_NAMES.values()) - {
            label for _, layer, label, *_ in details if layer == "文档文本"
        }
        if missing:
            lines.append("正文未检出：" + "、".join(sorted(missing)))
    for page in work.location_pages:
        lines.append(f"正文定位 · {page['category'] or '全部类别'}共 {page['category_count']} 项")
        for row in page["items"][:12]:
            lines.append(f"{row['where']} · {row['category']} {row['count']} 项")
    if (
        len(details) > 12
        or len(positions) > 12
        or any(len(p["items"]) > 12 for p in work.location_pages)
    ):
        lines.append("更多结果见检查记录。")
    if summary[-1] != "请复核检测范围":
        lines.append(summary[-1])
    return "\n".join(dict.fromkeys(lines))


def inspection_summary(store, cid, tid):
    """The same bounded observations as Excel, without the original question or a new scan."""
    occurred, files = _collect(store, cid, tid)
    items = []
    for file in files:
        row, details, positions = _rows(file)
        items.append(
            {
                "ref": row[0],
                "format": row[1],
                "status": row[2],
                "measured": row[3],
                "categories": row[4],
                "policy": row[5],
                "note": row[6],
                "results": [
                    dict(
                        zip(
                            ("scope", "category", "count", "unit", "method_or_targets"),
                            d[1:],
                        )
                    )
                    for d in details[:20]
                ],
                "positions": [
                    dict(
                        zip(
                            (
                                "scope",
                                "location",
                                "category",
                                "count",
                                "unit",
                                "start_s",
                                "end_s",
                            ),
                            p[1:],
                        )
                    )
                    for p in positions[:10]
                ],
                "omitted_rows": max(0, len(details) - 20) + max(0, len(positions) - 10),
            }
        )
    result = {"checked_at": occurred, "items": items}
    if report := value_matching.load(store, cid, tid):
        result["value_report"] = report.for_model()
    return result


def _sheet(book, title, note, labels, widths, rows):
    sheet = book.create_sheet(title)
    sheet.sheet_view.showGridLines = False
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0
    sheet.freeze_panes = "B5"
    sheet.print_title_rows = "1:4"
    sheet.sheet_properties.tabColor = "7753BD"
    for col, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(col)].width = width
    for index, value in enumerate(["隐墨    /    " + title, note], 1):
        sheet.merge_cells(start_row=index, end_row=index, start_column=1, end_column=len(labels))
        cell = sheet.cell(index, 1, value)
        cell.font = Font(
            name="微软雅黑",
            size=15 if index == 1 else 10,
            color="FFFFFF" if index == 1 else "49376C",
            bold=index == 1,
        )
        cell.fill = PatternFill("solid", fgColor="45316D" if index == 1 else "F2EDFF")
        cell.alignment = Alignment(vertical="center", indent=1, wrap_text=True)
        sheet.row_dimensions[index].height = 36
    sheet.row_dimensions[3].height = 6
    for i, row in enumerate([labels, *rows], 4):
        lines = 1
        for j, value in enumerate(row, 1):
            cell = sheet.cell(i, j, value)
            if isinstance(value, str):
                cell.data_type = "s"
                lines = max(lines, 1 + (len(value) * 2) // (widths[j - 1] - 3))
            cell.font = Font(
                name="微软雅黑",
                size=10,
                bold=i == 4 or j == 1,
                color="513887" if j == 1 or i == 4 else "242737",
            )
            cell.fill = PatternFill(
                "solid", fgColor="E8E2F7" if i == 4 else "FAF9FE" if i % 2 else "FFFFFF"
            )
            cell.alignment = Alignment(
                vertical="center", horizontal="left", wrap_text=True, indent=1
            )
        sheet.row_dimensions[i].height = min(390, 11 + lines * 17)
    sheet.auto_filter.ref = f"A4:{get_column_letter(len(labels))}{4 + len(rows)}"


def inspection_workbook(store, cid, tid):
    occurred, files = _collect(store, cid, tid)
    overview, findings, locations = [], [], []
    for file in files:
        summary, details, positions = _rows(file)
        overview.append(summary)
        findings.extend(details)
        locations.extend(positions)
    book = Workbook()
    book.remove(book.active)
    book.properties.creator = "隐墨"
    book.properties.title = "敏感信息检查报告"
    _sheet(
        book,
        "检查概览",
        f"检查时间 {occurred}（本机）    ·    共 {len(files)} 份。编号对应聊天附件。只反映已检查的范围，不代表已生成副本或允许外发。",
        ["附件", "格式", "进度", "实际检查范围", "识别类别", "规则", "复核提示"],
        [11, 12, 18, 40, 37, 12, 34],
        overview,
    )
    _sheet(
        book,
        "识别明细",
        "文本和图像检测可能重叠。视频按命中帧数统计，同一帧可出现不同类别。局部检查另见位置记录。",
        ["附件", "检查范围", "类别", "数量", "单位", "规则或本次检测目标"],
        [11, 27, 20, 13, 12, 58],
        findings,
    )
    _sheet(
        book,
        "位置记录",
        "表格按单元格定位，CSV 首行为表头。JSON 标注值的起点。视频按原时间戳记录。未列出原文。",
        ["附件", "检查范围", "位置", "类别", "数量", "单位", "起始秒", "结束秒"],
        [11, 22, 48, 23, 12, 12, 16, 16],
        locations,
    )
    if report := value_matching.load(store, cid, tid):
        count = report.summary["positions"]
        limit = value_matching.EXCEL_ROWS
        report_note = "正文同值分组，组号只在此报告有效。同值不代表同一人。"
        if count > limit:
            report_note += f"列出前 {limit} / {count} 处，完整位置见聊天内的 CSV。"
        stats = [
            (
                label,
                row["checked"],
                row["distinct"],
                row["cross"],
                row["within"],
                row["ignored"],
            )
            for label, row in report.summary["stats"].items()
        ]
        _sheet(
            book,
            "同值概览",
            "文件内重复和跨文件相同可能出现在同一组。占位符或格式不完整的值未参与比较。",
            ["类别", "可比较项数", "不同值", "跨文件相同组", "文件内重复组", "未纳入"],
            [16, 16, 16, 18, 18, 15],
            stats,
        )
        _sheet(
            book,
            "同值位置",
            report_note,
            value_matching.COLUMNS,
            [11, 16, 16, 14, 50, 17],
            list(islice(report.rows(), limit)),
        )
    payload = io.BytesIO()
    book.save(payload)
    return payload.getvalue()
