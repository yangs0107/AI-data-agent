"""Bind one explicit numeric file predicate to comparable measured units."""

import re
from dataclasses import dataclass

from backend.documents.field_rules import FIELD_NAMES, InputError, normalized
from backend.rules.term_dictionary import CATEGORIES

# These expressions constrain which files may be delivered. A field treatment
# such as "只保留最后四位" or a batch size such as "至少两份附件" is not a count.
NUMBER = r"(?:[0-9]+|[零〇一二两三四五六七八九十百千]+)"
UNITS = r"(?:个|项|处|次|条|张|帧|枚|组)"
COMPARISONS = {
    "不得低于": "ge",
    "不能低于": "ge",
    "不应低于": "ge",
    "不应少于": "ge",
    "不应小于": "ge",
    "没有少于": "ge",
    "没有低于": "ge",
    "没有小于": "ge",
    "≧": "ge",
    "不小于": "ge",
    "不低于": "ge",
    "不少于": "ge",
    "大于等于": "ge",
    "大于或等于": "ge",
    "最少": "ge",
    "至少": "ge",
    "达到": "ge",
    "≥": "ge",
    ">=": "ge",
    "不得超过": "le",
    "不能超过": "le",
    "不应超过": "le",
    "没有超过": "le",
    "没有高于": "le",
    "没有大于": "le",
    "不应高于": "le",
    "不应大于": "le",
    "≦": "le",
    "不大于": "le",
    "不高于": "le",
    "不多于": "le",
    "小于等于": "le",
    "小于或等于": "le",
    "最多": "le",
    "至多": "le",
    "不超过": "le",
    "≤": "le",
    "<=": "le",
    "多于": "gt",
    "超过": "gt",
    "高于": "gt",
    "大于": "gt",
    ">": "gt",
    "不足": "lt",
    "不满": "lt",
    "小于": "lt",
    "少于": "lt",
    "低于": "lt",
    "不到": "lt",
    "<": "lt",
    "不等于": "ne",
    "≠": "ne",
    "!=": "ne",
    "恰好": "eq",
    "刚好": "eq",
    "正好": "eq",
    "等于": "eq",
    "恰有": "eq",
    "正好有": "eq",
    "恰好有": "eq",
    "==": "eq",
    "=": "eq",
}
OPS = {
    "ge": "至少",
    "le": "至多",
    "gt": "超过",
    "lt": "少于",
    "eq": "恰好",
    "ne": "不等于",
    "range": "范围",
}
OP_PATTERN = "|".join(re.escape(s) for s in sorted(COMPARISONS, key=len, reverse=True))
BEFORE = re.compile(
    rf"(?P<op>{OP_PATTERN})\s*(?:有|含有|含|命中|出现|为|检出|检测到|识别出)?\s*(?P<n>{NUMBER})\s*(?P<unit>{UNITS})?"
)
AFTER = re.compile(rf"(?P<n>{NUMBER})\s*(?P<unit>{UNITS})?\s*(?:及|或)?(?P<suffix>以上|以下)")
BETWEEN = re.compile(
    rf"(?P<n>{NUMBER})\s*(?P<unit>{UNITS})?\s*(?:至|到|~|-)\s*(?P<end>{NUMBER})\s*(?P<end_unit>{UNITS})?"
)
BOUND = re.compile(rf"{NUMBER}\s*{UNITS}\s*(?:不同的?|以上|以下)?")
SELECT = re.compile(
    r"筛[选查]|挑出|选出|符合条件|只(?:给|对|为|选|处理|有|要|交付|生成|把|导出|保留含|检查)|仅(?:给|对|为|选|处理|有|交付|生成|把|导出|检查)|才(?:给|再|处理|生成|导出|交付|外发|脱敏)|若|如果|满足|的(?:文件|资料|清单|表格|视频|图片|附件|文档|材料|工作簿)"
)
CRITERION_END = re.compile(
    r"的(?:文件|资料|清单|表格|视频|图片|附件|文档|材料|工作簿|生成|才)|才(?:生成|处理|导出|交付)|就(?:生成|处理|导出|交付)|则(?:处理|生成|导出|交付)"
)
DISTINCT = re.compile(r"不同(?:的)?(?!文件|项目|文档|类别|类型)|去重(?:后)?|唯一值|不重复(?:的)?")
REPEAT = re.compile(
    r"重复|独立|连续|每行|每页|每张表|不连续|种类|类别数|人数|行数|记录数|至少.{1,6}种|至多.{1,6}种"
)
COUNT_ERROR = (
    "数量筛选请明确一种类别、比较方式和次数，例如“只处理正文里至少出现 2 次手机号的文件”。"
)
UNIT_ERROR = "本次筛选的计量单位与文件不一致。文档正文按项数、图片按检测区域、视频按命中帧数。"


def number(raw):
    if raw.isascii() and raw.isdigit():
        if len(raw) > 7:
            raise InputError("请将数量限制在 0 至 100 万之间。")
        n = int(raw)
    else:
        digits = dict(zip("零一二三四五六七八九", range(10))) | {"两": 2, "〇": 0}
        factors = {"千": 1000, "百": 100, "十": 10}
        n, last, value = 0, 10000, None
        for c in raw:
            if c in factors:
                unit = factors[c]
                if unit >= last or value == 0 or value is None and not (unit == 10 and n == 0):
                    raise InputError(COUNT_ERROR)
                n += (value or 1) * unit
                value = None
                last = unit
            elif c in digits:
                if value not in (0, None):
                    raise InputError(COUNT_ERROR)
                value = digits[c]
            else:
                raise InputError(COUNT_ERROR)
        if n and last > 10 and value and not re.search(r"[零〇][一二两三四五六七八九]$", raw):
            raise InputError("该中文数量可能有歧义，请直接写数字。")
        n += value or 0
    if not 0 <= n <= 1000000:
        raise InputError("请将数量限制在 0 至 100 万之间。")
    return n


def _candidate(match, clause):
    start, end = match.span()
    before, after = clause[:start].rstrip(), clause[end:].lstrip()
    if re.match(
        r"(?:[个张份]?(?:文件|附件|表格|工作簿|清单|资料|文档)|份|位|天|秒|字节|KB|MB|GB|分钟|小时|页|张表|轮|版)",
        after,
        re.I,
    ):
        return False
    if re.search(r"(?:前|后|最后|保留|第|编号|前缀|尾号|后缀|首|末|V)$", before, re.I):
        return False
    return True


def clauses(text, subjects):
    # Keep the field condition separate from subsequent requests about masking style.
    text = normalized(text)
    if not SELECT.search(text):
        return
    # Keep an adjoining condition in the predicate so a second comparison or
    # a second category is never silently discarded.
    text = re.sub(
        r"[,，]\s*(?=(?:而且|并且|且|或者|或是|还要(?:含|有)|同时(?:有|含)|最多|至少|至多|小于|大于|不超过|不少于|低于|超过))",
        "",
        text,
    )
    for clause in re.split(r"[，,。；;\n]", text):
        predicate = CRITERION_END.split(clause, maxsplit=1)[0]
        labels = subjects(predicate)
        if not labels:
            continue
        parts = []
        for pattern in (BETWEEN, BEFORE, AFTER, BOUND):
            for match in pattern.finditer(predicate):
                if not _candidate(match, predicate):
                    continue
                if any(match.start() < m.end() and match.end() > m.start() for m in parts):
                    continue
                parts.append(match)
        if parts and (
            SELECT.search(clause)
            or any(m.re is not BOUND for m in parts)
            or re.search("含|有|检出|出现|数|命中|包含|检测到|识别到", clause)
        ):
            yield predicate, labels, parts


def requested(text, subjects):
    return next(clauses(text, subjects), None) is not None


@dataclass(frozen=True)
class Rule:
    label: str
    op: str
    n: int
    upper: int | None
    unit: str
    scope: str
    physical: bool
    distinct: bool = False

    def check(self, value):
        if self.op == "range":
            return self.n <= value <= self.upper
        return {
            "gt": value > self.n,
            "ge": value >= self.n,
            "eq": value == self.n,
            "ne": value != self.n,
            "lt": value < self.n,
            "le": value <= self.n,
        }[self.op]

    def measure(self, data, distinct_counts=None):
        kind = data["kind"]
        if self.distinct and (not distinct_counts or kind != "document" or self.scope == "visual"):
            raise InputError("不同值统计需要本机文档正文的实测结果。")
        label = self.label
        if kind == "document" and self.scope != "visual":
            if self.unit == "帧":
                raise InputError(UNIT_ERROR)
            if self.scope != "text" and data.get("visual_units_checked"):
                raise InputError(
                    "该文档含图片或扫描页。请明确按正文项数还是图像检测处数筛选，避免重复计数。"
                )
            if label in {"人脸", "二维码"}:
                raise InputError("人脸和二维码只能按图像检测结果统计。")
            counts = {FIELD_NAMES.get(k, k): v for k, v in data.get("field_counts", {}).items()}
            private = data.get("private_hits", {})
            if label == "专有词":
                counts[label] = sum(
                    private.get(v + "词", 0) for v in CATEGORIES.values()
                ) + private.get("指定词", 0)
            elif label == "业务编码":
                counts[label] = private.get(label, 0)
            amount = counts.get(label, 0)
            scope, unit = "正文", "项"
            if self.distinct:
                amount = distinct_counts["distinct"]
                scope, unit = "正文去重后", "个不同值"
        else:
            if kind == "video" and self.unit != "帧":
                raise InputError(
                    "视频只支持按实际命中帧数筛选，不能按画面中不同的人数或号码数统计。请明确帧数。"
                )
            if self.scope == "text" or (kind != "video" and self.unit == "帧"):
                raise InputError(UNIT_ERROR)
            if kind == "video":
                values = data["timeline"]["frames_by_target"]
                scope, unit = "视频", "帧"
            elif kind == "image":
                values = data["visual"]["categories"]
                scope, unit = "图片", "处"
            else:
                values = data.get("visual_hits", {})
                scope, unit = "文档图像", "处"
                if not data.get("visual_units_checked"):
                    raise InputError("本文件没有可供统计的扫描页或内嵌图像。")
            if label in {"工单号", "专有词", "业务编码"}:
                raise InputError("请在文档正文中统计这一类别。")
            if label == "车牌号" and self.physical:
                label = "车牌"
            amount = values.get(label, 0)
        detail = (
            f"{self.n} 至 {self.upper} {unit}"
            if self.op == "range"
            else f"{OPS[self.op]} {self.n} {unit}"
        )
        return {
            "matched": self.check(amount),
            "measurement": {
                "scope": scope,
                "label": label,
                "unit": unit,
                "value": amount,
                "operator": self.op,
                "threshold": self.n,
                "upper": self.upper,
                "requirement": detail,
                **(distinct_counts if self.distinct else {}),
            },
        }


def parse(text, subjects):
    records = list(clauses(text, subjects))
    if not records:
        return None
    predicate, fields, parts = records[0]
    distinct = bool(DISTINCT.search(predicate))
    if (
        len(records) != 1
        or len(parts) != 1
        or len(fields) != 1
        or REPEAT.search(DISTINCT.sub("", predicate))
    ):
        raise InputError(COUNT_ERROR)
    label = next(iter(fields))
    hit = parts[0]
    # A negation outside the recognized operator must never turn into its positive form.
    if label == "敏感文字" or re.search(
        r"(?:不(?:是|能|允许|要|可|该|得|应)?|没(?:有)?|未|非)\s*$", predicate[: hit.start()]
    ):
        raise InputError(COUNT_ERROR)
    if hit.re is BOUND:
        raise InputError("请明确数量条件是至少、超过、恰好、不等于、少于或至多。")
    groups = hit.groupdict()
    unit = groups.get("unit") or groups.get("end_unit") or ""
    if groups.get("unit") and groups.get("end_unit") and groups["unit"] != groups["end_unit"]:
        raise InputError(UNIT_ERROR)
    n = number(groups["n"])
    upper = None
    if hit.re is BETWEEN:
        upper = number(groups["end"])
        if upper < n:
            raise InputError("请把命中数量范围从小到大填写。")
        op = "range"
    elif hit.re is AFTER:
        op = "ge" if groups["suffix"] == "以上" else "le"
    else:
        op = COMPARISONS[groups["op"]]
    if re.match(
        r"[.]\d|[%％]|万|亿|千|余|多|种|位|列|行|以内|以上|以下|以外",
        predicate[hit.end() :].strip(),
    ) or re.search(r"[\d.%-]$", predicate[: hit.start()].strip()):
        raise InputError(COUNT_ERROR)
    scope = (
        "text"
        if re.search("正文|文本层|文字层|纯文本", predicate)
        else ("visual" if re.search("扫描页|内嵌图|嵌入图|文档图像|图片中", predicate) else "auto")
    )
    physical = label == "车牌号" and "车牌号" not in predicate
    if distinct and (label not in FIELD_NAMES.values() or unit == "帧" or scope == "visual"):
        raise InputError("不同值统计只支持文档正文中的内置字段。")
    return Rule(label, op, n, upper, unit, scope, physical, distinct)
