"""Ground historical answers in the same observations and units as the exported report."""

import re

from backend.documents.field_rules import FIELD_NAMES, InputError
from backend.inspection import inspection_report, value_matching
from backend.inspection.hit_locations import TOPIC
from backend.workspace import file_references

PAST = re.compile(
    r"已保存|上(?:次|一份|一轮|一版|一个)|刚才|之前|原来|历史|已有|前一份|原检查|刚刚"
)
REPORT = re.compile(r"检查报告|检查结果|检测结果|实测记录|检查记录|扫描结果|检出|命中|发现了")
FRESH = re.compile(
    r"(?<!不要)(?<!不用)(?<!无需)(?:重新|再次|实际|全新|再)(?:做一次|进行一次)?(?:检查|扫描|检测|测量)"
)


def wants_previous(text):
    if FRESH.search(text):
        return False
    return bool(file_references.specified(text, "I") or (PAST.search(text) and REPORT.search(text)))


def select_reports(chat, text, linked):
    """An explicit I reference wins over a guess, a different tool call, or ungrounded prose."""
    if not wants_previous(text):
        return linked
    known = {
        t["report_ref"]: t["id"]
        for t in chat["turns"]
        if t.get("report_ref") and t["state"] != "running"
    }
    named = file_references.specified(text, "I")
    if named:
        if named - set(known):
            raise InputError("找不到指定的检查报告，请核对本对话的 I 编号。")
        return [tid for name, tid in known.items() if name in named]
    if linked:
        return linked
    if known and re.search(r"刚才|刚刚|上(?:次|一份|一轮|一个)|前一份|最近一次|最新", text):
        return [list(known.values())[-1]]
    if len(known) == 1:
        return list(known.values())
    raise InputError("请明确要查看的检查报告 I 编号。没有既往报告时，可以指定原件重新检查。")


def history_answer(store, chat, text, plan, note):
    names = {t["id"]: t.get("report_ref") for t in chat["turns"]}
    sources = file_references.specified(text, "F")
    labels = inspection_report.requested_categories(text)
    results = []
    found = set()
    for tid in plan.report_ids:
        ref = names.get(tid)
        if not ref:
            raise InputError("无法核对本对话中的检查编号，请重新选择报告。")
        if re.search(r"相同|重复|查重|一致代号", text):
            matches = value_matching.load(store, chat["id"], tid)
            if matches:
                results.append(ref + " · " + matches.answer(text))
                continue
        # The stored report uses separate units for text, images and video segments.
        snapshot = inspection_report.inspection_summary(store, chat["id"], tid)
        for item in snapshot["items"]:
            source = item["ref"]
            if sources and source not in sources:
                continue
            found.add(source)
            lines = [f"{ref} · {source} · {item['status']}（{item['measured']}）"]
            seen = set()
            ordered = sorted(item["results"], key=lambda row: row["category"] not in labels)
            for row in ordered:
                if labels and row["category"] not in labels:
                    continue
                seen.add(row["category"])
                method = row["method_or_targets"]
                extra = f"（{method}）" if method and method != "—" else ""
                lines.append(
                    f"{row['scope']} · {row['category']} {row['count']} {row['unit']}{extra}"
                )
            missing = labels.intersection(FIELD_NAMES.values()) - seen
            if missing:
                verdict = (
                    "正文未检出"
                    if "文档文本" in item["measured"] and not item["omitted_rows"]
                    else "当前摘要未列出"
                )
                lines.append(verdict + " · " + "、".join(sorted(missing)))
            positions = [
                page
                for page in plan.report_pages
                if page["report"] == tid and page["source"] == source
            ]
            if positions:
                for page in positions:
                    data = page["data"]
                    lines.append(
                        f"正文定位 · {data['category'] or '全部类别'}共 {data['category_count']} 项"
                    )
                    for p in data["items"][:12]:
                        lines.append(f"{p['where']} · {p['category']} {p['count']} 项")
                    if data["next_offset"] is not None or len(data["items"]) > 12:
                        lines.append("更多位置见原检查的正文定位记录。")
            elif TOPIC.search(text):
                for p in item["positions"]:
                    if labels and p["category"] not in labels:
                        continue
                    where = p["location"]
                    if p["start_s"] is not None and p["end_s"] is not None:
                        where = f"{p['start_s']:g} 至 {p['end_s']:g} 秒"
                    lines.append(f"{where} · {p['category']} {p['count']} {p['unit']}")
            if item["note"] and item["note"] != "—":
                lines.append(item["note"])
            if item["omitted_rows"]:
                lines.append("部分明细省略，完整范围见原检查报告。")
            results.append("\n".join(dict.fromkeys(lines)))
    if not results or (found and sources - found):
        raise InputError("这份报告没有所选原件的实测记录，请核对 F 编号和 I 编号。")
    note("verify_answer", "已按历史报告的检测范围、单位与实测数核对答复，未重新扫描。")
    return "\n\n".join(results)
