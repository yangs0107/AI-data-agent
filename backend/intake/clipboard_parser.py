"""Separate clipboard data from instructions before chat reservation or any model call."""

import csv
import io
import json
import re

from backend.intake.limits import MAX_ATTACHMENTS
from backend.documents.field_rules import InputError, kind_of

LABEL = re.compile(r"(?:原文|待脱敏文本|文本内容|以下内容|待处理内容)\s*[:：]\s*")

INTRO = re.compile(
    r"(?:以下(?:是|为|的)?|下面(?:是|为|的)?|这是|这里是|这是我的)?"
    r"(?:表格|原始数据|数据|资料|原文|清单|样例|示例|内容|附件|名单|jsonl?|csv|tsv|markdown表格)"
    r"(?:如下|在这里)?[\s:：。]*$",
    re.I,
)
AFTER = re.compile(
    r"^(?:请|只(?:要|做|需|限|生成|处理|检查|看|识别|遮挡|检测)|仅|先|暂时|不要|帮我|按照|按知识库|规则[：:]|要求[：:]|处理要求[：:]|工作要求[：:])"
)
JSON_AT = re.compile(
    r"^(?P<lead>[\t \ufeff]*(?:[^{}\[\]\n\r]{1,160}[:：]\s*)?)"
    r"(?P<data>\{|\[(?=[\t ]*(?:[{\[\]\x22]|[-\d]+\s*[,\]]|true|false|null|$)))",
    re.I,
)
DIVIDER = re.compile(r":?-{2,}:?")
JSON_DECODER = json.JSONDecoder(parse_float=str, parse_int=str)
NOT_BALANCED = "粘贴的数据格式不完整。请核对 JSON 或表格，也可以将整段正文放在代码块中。"
UNCLEAR_END = "无法确认粘贴内容的结束位置。请把处理要求放在表格或 JSON 前面，或将正文放在代码块中。"


def _add_note(lines, note):
    note = note.strip()
    if note and not INTRO.fullmatch(note):
        lines.append(note)


def _json(lines, start, offset):
    """Consume one complete object or a run of complete single-line JSON records."""
    raw = "".join(lines[start:])[offset:]
    try:
        value, end = JSON_DECODER.raw_decode(raw)
    except (ValueError, RecursionError) as exc:
        raise InputError(NOT_BALANCED) from exc
    line_count = len(raw[:end].splitlines())
    if raw[:end].endswith(("\n", "\r")):
        raise InputError(NOT_BALANCED)
    rest = re.split(r"[\r\n]", raw[end:], maxsplit=1)[0].strip(" \t，,。；;")
    if rest and not AFTER.match(rest):
        raise InputError(UNCLEAR_END)
    pos = start + line_count
    if isinstance(value, dict) and line_count == 1 and not rest:
        records = [raw[:end]]
        while pos < len(lines) and lines[pos].lstrip().startswith("{"):
            candidate = lines[pos].strip()
            try:
                obj, last = JSON_DECODER.raw_decode(candidate)
                if last != len(candidate) or not isinstance(obj, dict):
                    raise InputError(NOT_BALANCED)
            except (ValueError, RecursionError) as exc:
                raise InputError(NOT_BALANCED) from exc
            records.append(candidate)
            pos += 1
        if len(records) > 1:
            return pos, "jsonl", "\n".join(records), ""
    return pos, "json", raw[:end], rest


def _pipe_values(line):
    clean = line.strip()
    if clean.startswith("|"):
        clean = clean[1:]
    if clean.endswith("|") and not clean.endswith(r"\|"):
        clean = clean[:-1]
    return [part.strip().replace(r"\|", "|") for part in re.split(r"(?<!\\)\|", clean)]


def _markdown(lines, i):
    if "|" not in lines[i] or "|" not in lines[i + 1]:
        return None
    bar = _pipe_values(lines[i + 1])
    if not bar or not all(DIVIDER.fullmatch(cell) for cell in bar):
        return None
    head = _pipe_values(lines[i])
    if len(head) != len(bar) or not all(head):
        raise InputError(NOT_BALANCED)
    rows = [head]
    pos = i + 2
    while pos < len(lines) and "|" in lines[pos]:
        row = _pipe_values(lines[pos])
        if len(row) != len(head):
            raise InputError(NOT_BALANCED)
        rows.append(row)
        pos += 1
    if len(rows) < 2:
        raise InputError(NOT_BALANCED)
    stream = io.StringIO(newline="")
    csv.writer(stream, lineterminator="\r\n").writerows(rows)
    return pos, "csv", stream.getvalue()


def _table(lines, i):
    if i + 1 == len(lines):
        return None
    if candidate := _markdown(lines, i):
        return candidate
    single = kind_of(lines[i].strip()) != "unknown"
    if single and (
        AFTER.match(lines[i + 1].strip())
        or re.match(r"(?:全部|全遮|保持|保留|需要|如何|怎么|是否|不处理)", lines[i + 1].strip())
    ):
        return None
    sep = "\t" if "\t" in lines[i] else ","
    if "，" in lines[i] and "，" in lines[i + 1] and sep not in lines[i]:
        sep = "，"
    if sep not in lines[i] and not single:
        return None
    try:
        header = next(csv.reader([lines[i]], delimiter=sep, strict=True))
    except csv.Error:
        if sep in lines[i + 1]:
            raise InputError(NOT_BALANCED) from None
        return None
    labeled = any(kind_of(key) != "unknown" for key in header)
    if not labeled and (sep not in lines[i + 1] or re.search(r"[：:=。？！]", lines[i])):
        return None
    if (len(header) < 2 and not single) or (sep == "，" and not labeled):
        return None
    if sep != "\t" and any(
        AFTER.match(key.strip())
        or re.search("全部遮挡|全遮|是否|怎么处理|知识库|生成外发|如何脱敏", key)
        for key in header
    ):
        return None
    if not labeled and sep == ",":
        # Two long command lines separated by commas are not a spreadsheet.
        if any(not re.fullmatch(r"[\w .()/（）-]{1,45}", key.strip()) for key in header):
            return None
    if not single and sep not in lines[i + 1] and not lines[i + 1].lstrip().startswith('"'):
        if (
            labeled
            and not AFTER.match(lines[i + 1].strip())
            and lines[i + 1].strip()
            and all(kind_of(key) != "unknown" for key in header)
        ):
            raise InputError(NOT_BALANCED)
        return None
    converted = [header] if sep == "，" else None
    rows = csv.reader(iter(lines[i + 1 :]), delimiter=sep, strict=True)
    pos = i + 1
    try:
        for row in rows:
            if not row:
                break
            if (len(row) == 1 and AFTER.match(row[0].strip())) or (
                len(row) != len(header) and pos > i + 1 and AFTER.match(lines[pos].strip())
            ):
                break
            if len(row) != len(header):
                raise InputError(NOT_BALANCED)
            if converted is not None:
                converted.append(row)
            pos = i + 1 + rows.line_num
    except csv.Error as exc:
        raise InputError(NOT_BALANCED) from exc
    if pos == i + 1:
        return None
    if converted is not None:
        stream = io.StringIO(newline="")
        csv.writer(stream, lineterminator="\r\n").writerows(converted)
        return pos, "csv", stream.getvalue()
    return pos, "tsv" if sep == "\t" else "csv", "".join(lines[i:pos])


def extract(text):
    """Return a model instruction and local attachments in visual order. Ambiguous tails stay local."""
    lines = text.splitlines(keepends=True)
    labels, blocks = [], []
    i = 0
    expecting_instruction = False
    while i < len(lines):
        line = lines[i].rstrip("\r\n")
        if m := JSON_AT.match(line):
            prefix = m["lead"].strip()
            if prefix and not INTRO.fullmatch(prefix) and not AFTER.match(prefix):
                if not re.search("脱敏|处理|检查|转换|生成|扫描|识别|盘点|遮挡|打码", prefix):
                    raise InputError(UNCLEAR_END)
            _add_note(labels, prefix.rstrip("：:"))
            i, ext, body, note = _json(lines, i, m.start("data"))
            if note:
                _add_note(labels, note)
        elif table := _table(lines, i):
            i, ext, body = table
        elif (marker := LABEL.search(line)) and "".join(lines[i:])[marker.end() :].strip():
            # A user-placed delimiter keeps even command-like lines in the local attachment.
            raw = "".join(lines[i:])[marker.end() :].strip(" \r\n")
            _add_note(labels, line[: marker.start()].strip(" \n，,。:："))
            part = raw.splitlines(keepends=True)
            table = _table(part, 0)
            if table and table[0] == len(part):
                _, ext, body = table
            else:
                ext, body = "txt", raw
            i = len(lines)
        else:
            if (
                expecting_instruction
                and line.strip()
                and not (AFTER.match(line.strip()) or INTRO.fullmatch(line.strip()))
            ):
                raise InputError(UNCLEAR_END)
            labels.append(line)
            i += 1
            continue
        blocks.append((ext, body))
        if len(blocks) > MAX_ATTACHMENTS:
            raise InputError(f"每条消息最多 {MAX_ATTACHMENTS} 份资料。")
        expecting_instruction = True
    if not blocks:
        return text, []
    return "\n".join(s for s in labels if not INTRO.fullmatch(s.strip())).strip(), blocks
