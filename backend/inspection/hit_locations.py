"""Measured document positions, detached from source text, customer labels and file names."""

import csv
import io
import json
import re
import zlib
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass

from openpyxl.utils import get_column_letter

from backend.agent.cancellation import checkpoint
from backend.documents.field_rules import FIELD_NAMES, RULE_NAMES, InputError, kind_of, rule_for
from backend.rules.term_dictionary import CATEGORIES

SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_locations (
 turn TEXT NOT NULL, job TEXT NOT NULL, payload BLOB NOT NULL, PRIMARY KEY(turn,job)
);
CREATE INDEX IF NOT EXISTS chat_locations_job ON chat_locations(job);
"""
MAX_ROWS = 50000
EXCEL_ROWS = 1000
PAGE = 20
TOPIC = re.compile(
    r"位置|定位|坐标|第?哪(?:几|些|一)?(?:个)?(?:行|页|列|张表|个表|段|工作表|单元格|对象|部分)|"
    r"在哪|在什么地方|单元格|段落号|行号|页码|列号|具体分布|where\b|location\b",
    re.I,
)
HELP = (
    "文档正文的位置可以用 locate_document_hits 获取。必须依据返回值回答，不得猜行号、页码或表名。"
    "这项查询给出正文中的位置，图片或扫描页请另用 inspect_sensitive_content。"
    "Excel 的表号和 CSV、TSV 的坐标从 1 开始，CSV 第一行是表头。"
    "报告按实际字段出现次数计数，工单号可能按规则保留。"
)
PRIVATE = {v + "词" for v in CATEGORIES.values()} | {"专有词", "业务编码", "指定词"}
LABELS = PRIVATE | set(FIELD_NAMES.values()) | {"自定义字段"}
NOTES = {
    "xlsx": "工作表按文件内顺序编号，包含隐藏表。坐标按单元格显示。",
    "csv": "按表格打开后的坐标定位，第 1 行为表头。带换行的字段仍占一个单元格。",
    "tsv": "按表格打开后的坐标定位，第 1 行为表头。带换行的字段仍占一个单元格。",
    "docx": "按正文、各节页眉和页脚分别标注非空段落，含表格内文字。",
    "pdf": "仅定位文字层。扫描页和图像的识别结果请查看图像检查记录。",
    "pptx": "按幻灯片、非组合对象与段落顺序计数。跨文本框的同一标识只列起点。",
    "txt": "按原件行号和字符列定位，换行和空行计入行号。",
}
JSON_NOTE = "标注原文件中值开始的行号和字符列，包含引号。不会列出键名。"
OFFICE_POSITION = re.compile(
    r"表 \d+ · [A-Z]{1,3}\d+|"
    r"(?:正文|节 \d+ (?:首页|偶数页)?页[眉脚]) · 段 \d+|"
    r"幻灯片 \d+ · 对象 \d+(?: · 行 \d+ 列 \d+)? · 段 \d+"
)


def category(raw):
    """Normalize field vocabulary without reflecting an unrecognized label to the model."""
    if not raw or raw.strip().casefold() in ("all", "全部", "所有", "全部类别", ""):
        return ""
    clean = raw.strip()
    if clean in LABELS:
        return clean
    key = clean.casefold()
    if key in FIELD_NAMES:
        return FIELD_NAMES[key]
    if key == "unknown":
        return "自定义字段"
    return FIELD_NAMES.get(kind_of(clean))


def _label(hit):
    if hit.fixed is not None:
        return hit.field if hit.field in PRIVATE else "专有词"
    return FIELD_NAMES.get(kind_of(hit.field), "自定义字段")


def located_spans(work):
    """Iterate local source spans for inspection. Callers must not persist the third item."""
    doc, ext = work.doc, work.job["ext"]
    if ext == "pdf":
        for i, page in enumerate(doc.pages, 1):
            for hit in page.hits:
                yield f"第 {i} 页", hit, page.text
        return
    if ext in ("xlsx", "docx", "pptx"):
        values = (
            doc._logical_hits()
            if ext == "pptx"
            else ((slot, hit) for slot in doc.slots for hit in slot.hits)
        )
        merged = {
            id(hit): "".join(str(cell.value) for cell in cells)
            for cells, hit in getattr(doc, "shared", ())
        }
        for slot, hit in values:
            loc = slot.location
            if not OFFICE_POSITION.fullmatch(loc):
                raise InputError("无法确认文档内的位置编号，请核对文档结构。")
            if (
                ext == "xlsx"
                and doc.sheets[int(loc.split()[1]) - 1].source.sheet_state != "visible"
            ):
                loc += "（隐藏表）"
            if ext == "pptx" and doc.frames[int(loc.split()[1]) - 1]["hidden"]:
                loc += "（隐藏页）"
            yield loc, hit, merged.get(id(hit), slot.value)
        return
    if ext in ("csv", "tsv"):
        for r, cells in enumerate(doc._cells, 2):
            for c, (key, parts) in enumerate(cells.items(), 1):
                if parts:
                    column = get_column_letter(c) if c <= 18278 else f"第 {c} 列 · 行 "
                    for hit in parts:
                        yield f"{column}{r}", hit, doc.rows[r - 2][key]
        return
    if ext == "txt" and doc.base is not None:
        for line, (prefix, idx, _, _) in enumerate(doc.base.style, 1):
            if idx is not None:
                for key, parts in doc._cells[idx].items():
                    for hit in parts:
                        offset = len(prefix) + hit.start + 1
                        yield f"第 {line} 行 · 第 {offset} 列", hit, doc.rows[idx][key]
        return
    text = doc.text if ext == "txt" else doc.base.text
    starts = [0] + [m.end() for m in re.finditer(r"\r\n?|\n", text)]
    for i, cells in enumerate(doc._cells):
        for key, parts in cells.items():
            for hit in parts:
                position = hit.start if ext == "txt" else doc.base.offsets[i][0]
                line = bisect_right(starts, position)
                yield (
                    f"第 {line} 行 · 第 {position - starts[line - 1] + 1} 列",
                    hit,
                    doc.rows[i][key],
                )


@dataclass
class Map:
    note: str
    counts: dict
    rows: list

    @property
    def summary(self):
        total = sum(self.counts.values())
        saved = sum(r[3] for r in self.rows)
        return dict(
            note=self.note,
            counts=self.counts,
            total=total,
            stored=saved,
            groups=len(self.rows),
            omitted=total - saved,
        )

    def encode(self):
        return zlib.compress(
            json.dumps(
                [self.note, self.counts, self.rows], ensure_ascii=False, separators=(",", ":")
            ).encode(),
            3,
        )

    @classmethod
    def decode(cls, blob):
        return cls(*json.loads(zlib.decompress(blob)))

    def select(self, label):
        return [
            row
            for row in self.rows
            if not label
            or row[1] == label
            or (label == "专有词" and row[1] in PRIVATE - {"业务编码"})
        ]

    def page(self, label="", offset=0, limit=PAGE):
        label = category(label)
        if (
            label is None
            or type(offset) is not int
            or offset < 0
            or type(limit) is not int
            or not 1 <= limit <= 100
        ):
            raise InputError("请使用支持的字段类别和有效页码。")
        rows = self.select(label)
        total = sum(
            n
            for k, n in self.counts.items()
            if not label or k == label or (label == "专有词" and k in PRIVATE - {"业务编码"})
        )
        return {
            **self.summary,
            "category": label,
            "category_count": total,
            "locations": len(rows),
            "offset": offset,
            "previous_offset": max(0, offset - limit) if offset else None,
            "next_offset": offset + limit if offset + limit < len(rows) else None,
            "items": [
                {"where": w, "category": k, "method": m, "count": n}
                for w, k, m, n in rows[offset : offset + limit]
            ],
        }

    def csv(self, label):
        clean = category(label)
        if clean is None:
            raise InputError("请使用支持的字段类别。")
        out = io.StringIO(newline="")
        writer = csv.writer(out)
        writer.writerow(["原件位置", "类别", "检查时的规则", "命中项数"])
        writer.writerows(self.select(clean))
        return out.getvalue().encode("utf-8-sig")


def collect(work):
    """Index only a document whose text layer was actually inspected."""
    if (
        not getattr(work, "read_only", False)
        or work.doc is None
        or not any(record["tool"] == "inspect_asset" for record in work.readings)
    ):
        return None
    if not hasattr(work, "document_map"):
        counts = Counter()
        rows = Counter()
        for i, (where, hit, _) in enumerate(located_spans(work)):
            if not i % 1000:
                checkpoint()
            label = _label(hit)
            method = (
                "按词库"
                if hit.fixed is not None
                else RULE_NAMES.get(rule_for(hit.field, work.rules), "待确认")
            )
            if label == "业务编码":
                method = "编码全遮"
            counts[label] += 1
            key = (where, label, method)
            if len(rows) < MAX_ROWS or key in rows:
                rows[key] += 1
        work.document_map = Map(
            NOTES.get(work.job["ext"], JSON_NOTE),
            dict(counts),
            [(*key, n) for key, n in rows.items()],
        )
    return work.document_map


def measure(work, label, offset):
    if not getattr(work, "read_only", False) or work.doc is None:
        raise InputError("文档定位仅用于只读任务。")
    if not any(r["tool"] == "inspect_asset" for r in work.readings):
        work.call("inspect_asset", work.inspect)
    index = collect(work)
    try:
        result = index.page(label, offset)
    except InputError:
        return {
            "available": list(index.counts),
            "hint": "请使用列出的字段类别，或留空查看所有类别。",
        }
    work.record(
        "locate_document_hits",
        f"从正文中核对 {result['category_count']} 项，列出 {len(result['items'])} 处位置",
    )
    work.queried_positions = True
    if result not in work.location_pages:
        work.location_pages.append(result)
    return result


def lookup(store, cid, tid, jid):
    with store.connection() as db:
        row = db.execute(
            """SELECT l.payload FROM chat_locations l
            JOIN chat_turns t ON t.id=l.turn
            JOIN chat_sources s ON s.job=l.job AND s.chat=t.chat
            JOIN jobs j ON j.id=s.job AND j.state!='deleting'
            JOIN chat_inspections i ON i.turn=l.turn AND i.job=l.job
            WHERE t.chat=? AND l.turn=? AND l.job=? AND t.state!='running'""",
            (cid, tid, jid),
        ).fetchone()
    if not row:
        raise KeyError(tid)
    return Map.decode(row[0])
