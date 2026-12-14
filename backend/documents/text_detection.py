"""Detect actual media formats and project text into locally recognized sensitive spans."""

import csv
import io
import re
from array import array
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from backend.rules.term_dictionary import EMPTY
from backend.documents.contact_lists import (
    NO_NAME,
    ROLE_AT_END,
    address_end,
    following_names,
    reviewed_groups,
    residual_name_list as residual_name_list,
)
from backend.documents.json_records import decode_input, JsonRecords

from backend.documents.field_rules import (
    EMAIL_DOMAIN,
    FIELD_NAMES,
    FOLD,
    INVISIBLE,
    LOOKUP,
    OPTIONS,
    PHONE,
    ROLE,
    Document,
    InputError,
    conforms,
    kind_of,
    normalized,
    rule_for,
    transform,
)

PROVINCES = "京津沪渝冀豫云辽黑湘皖鲁新苏浙赣鄂桂甘晋蒙陕吉闽贵粤青藏川宁琼"
PATTERN = re.compile(
    r"(?P<reference>(?:工单(?:号|编号)?|订单(?:号|编号)|ticket(?:[ _-]?id)?|work[ -]?order)"
    r"[ \t:：=#-]*[A-Z0-9][A-Z0-9_-]{2,})"
    r"|(?P<email>(?<![a-z0-9._%+-])(?:[a-z0-9._%+-]{1,128}|"
    r"(?<![\u3400-\u9fff])[\u3400-\u9fffa-z0-9._%+-]{1,64})"
    rf" {{0,3}}@ {{0,3}}{EMAIL_DOMAIN})"
    r"|(?P<identity>(?<![0-9])[1-9]\d{5}[ -]{0,2}(?:18|19|20)\d{2}[ -]{0,2}(?:0[1-9]|1[0-2])"
    r"[ -]{0,2}(?:0[1-9]|[12]\d|3[01])[ -]{0,2}\d{3}[\dX](?![0-9]))"
    rf"|(?P<phone>(?<![0-9]){PHONE.pattern}(?![0-9]))"
    r"|(?P<landline>(?<![0-9])(?:\(0[1-9][0-9]{1,2}\)|0[1-9][0-9]{1,2}|"
    r"(?:\+|00)86[ -]?0?[1-9][0-9]{1,2})[ -]{0,2}[0-9]{3,4}[ -]?[0-9]{4}"
    r"(?:[ ]{0,2}(?:转|分机|ext\.?|#|-)[ ]{0,2}[0-9]{1,6})?(?![0-9]))"
    r"|(?P<bank>(?<![0-9])[3-6][0-9]{3}(?:[ -]?[0-9]{4}){2}[ -]?[0-9]{3,4}(?:[ -]?[0-9]{1,3})?(?![0-9]))"
    r"|(?P<vin>(?<![A-Z0-9])(?=[A-HJ-NPR-Z0-9]{0,16}[A-HJ-NPR-Z])[A-HJ-NPR-Z0-9]{13}[0-9]{4}(?![A-Z0-9]))"
    rf"|(?P<plate>[{PROVINCES}][ ·•・.-]{{0,2}}[A-HJ-NP-Z](?:[ ·•・.-]{{0,2}}[A-Z0-9]){{4,5}}"
    r"[ ·•・.-]{0,2}[A-Z0-9挂学警港澳使领](?![a-z0-9]))",
    re.I | re.ASCII,
)


def sniff(data, filename, stream=None):
    """Recognize signatures first. Use text structure before a filename hint."""
    hint = Path(filename or "").suffix.lstrip(".").lower()
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    if data[4:8] == b"ftyp":
        return "mov" if data[8:12] == b"qt  " else "mp4"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return "webm" if b"webm" in data[:512].lower() else "mkv"
    if data.startswith(b"PK\x03\x04"):
        from backend.documents.office_documents import package_type

        return package_type(stream if stream is not None else io.BytesIO(data))
    if data.startswith(b"%PDF-") and len(data) > 40:
        return "pdf"
    if data.startswith((b"%PDF-", b"MZ")) or (
        b"\0" in data and not data.startswith((b"\xff\xfe", b"\xfe\xff"))
    ):
        raise InputError(
            "文件不完整或格式尚未支持。可发送 TXT、CSV、JSON、XLSX、DOCX、PPTX、PDF、图片或视频。"
        )
    text, _ = decode_input(data, partial=True)
    clean = text.lstrip()
    if not clean or any(ord(c) < 32 and c not in "\t\r\n" for c in clean):
        raise InputError("文件为空或未识别出支持的格式。")
    if hint in ("jsonl", "ndjson"):
        return hint
    if re.match(r"^\{[^\r\n]*\}[ \t]*[\r\n]+\s*\{", clean):
        return "jsonl"
    if (
        hint == "json"
        or clean[0] == "{"
        or (clean[0] == "[" and not re.match(r"^\[\d{4}[-/]", clean))
    ):
        return "json"
    first = clean.splitlines()
    delimiter = (
        "\t" if hint == "tsv" or (len(first) > 1 and "\t" in first[0] and "\t" in first[1]) else ","
    )
    if hint in ("csv", "tsv") or (
        len(first) > 1 and delimiter in first[0] and delimiter in first[1]
    ):
        # A row of actual values must never become an unmasked CSV header.
        try:
            head = next(csv.reader([first[0]], delimiter=delimiter))
        except csv.Error as exc:
            raise InputError("CSV 表头格式有误。") from exc
        if any(PATTERN.search(key) or re.match(r"^[^=：:]{1,80}[=：:]", key) for key in head):
            if hint in ("csv", "tsv"):
                raise InputError("表格首行含有数据，请添加字段名作为表头。")
            return "txt"
        if hint in ("csv", "tsv") or len(head) > 1:
            return "tsv" if delimiter == "\t" else "csv"
    if (
        hint in ("", "txt", "text", "log", "md")
        or PATTERN.search(clean)
        or re.match(r"[^=：:\n]{1,60}[=：:]", clean)
    ):
        return "txt"
    raise InputError("没有识别出支持的文件内容。请发送 UTF-8 文档、图片或视频。")


@dataclass(frozen=True)
class Span:
    start: int
    end: int
    field: str
    fixed: str | None = None

    def replacement(self, value, rules):
        return (
            self.fixed
            if self.fixed is not None
            else transform(value, rule_for(self.field, rules), key=self.field, rules=rules)
        )

    def valid(self, source, candidate, rules):
        if self.fixed is not None:
            return candidate == self.fixed
        return conforms(source, candidate, rule_for(self.field, rules), key=self.field, rules=rules)


def valid_card(value):
    """Use the checksum for unlabeled card-like numbers, not for explicitly named columns."""
    digits = [int(c) for c in value if c.isdigit()]
    if len(digits) not in (15, 16, 17, 18, 19):
        return False
    total = 0
    for i, digit in enumerate(reversed(digits)):
        if i % 2:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


CONTEXT_HINT = re.compile(
    r"姓名|联系人|收货人|收件人|经办人|申请人|持卡人|负责人|参会人|住址|地址|街道|"
    r"(?i:\b(?:full name|contact name|passenger name)\b)"
)
NAME_CONTEXT = re.compile(
    r"(?P<label>姓名|(?:联系人|收件人|收货人|经办人|申请人|持卡人|负责人|参会人)(?:姓名|名单|列表)?|"
    r"(?i:\b(?:full name|contact name|passenger name)))"
    r"(?P<sep>[ \t]*[:=][ \t]*|[ \t]{1,5}|[为是叫][ \t]{0,3}|(?=[\u3400-\u9fff]))"
    r"(?P<value>[\u3400-\u9fff·•]{2,12}|[A-Za-z]{1,30}(?:[ .-][A-Za-z]{1,30}){1,3})"
    r"(?=$|[\s,，;；。|、/（(）)】])"
)


def _other_names(text, pos, limit, field, offset=0):
    for start, end in following_names(text, pos, limit):
        yield Span(offset + start, offset + end, field)


def name_review_failure():
    return {
        "passed": False,
        "residual_names": True,
        "reason": "姓名列表可能仍有未遮挡内容，请人工复核。",
    }


ADDRESS_CONTEXT = re.compile(
    r"(?:住址|地址|街道)(?:[ \t]*[:=][ \t]*|[ \t]{1,5}|(?:位于|是在|在|是|为)[ \t]{0,3}|(?=[\u3400-\u9fff]))"
    r"(?P<value>[\u3400-\u9fffA-Za-z0-9][\u3400-\u9fffA-Za-z0-9# ·()/-]{2,158})"
)
ADDRESS_END = re.compile(
    r"\s+(?:(?:手机|电话|联系|座机|邮箱|姓名|工单|车牌|车架|身份证|请|收件|收货|订单|备注|邮编)|[/|])"
)
ADDRESS_MARKERS = re.compile(
    r"省|自治区|市|县|区|乡|镇|街道|街|村|路|弄|巷|大道|小区|大厦|单元|楼|室|号|栋|幢"
)


def _context_spans(text, start, stop):
    """Look only between stronger identifiers, e.g. a name before a phone in the same row."""
    if start >= stop or not CONTEXT_HINT.search(text, start, stop):
        return []
    items = []
    for m in NAME_CONTEXT.finditer(text, start, stop):
        name = m["value"]
        if not m["sep"] and len(name) > 4 and not re.search("[·•]", name):
            continue
        if kind_of(name) == "unknown" and not NO_NAME.search(name):
            items.append(Span(m.start("value"), m.end("value"), FIELD_NAMES["name"]))
            items.extend(_other_names(text, m.end("value"), stop, FIELD_NAMES["name"]))
    for m in ADDRESS_CONTEXT.finditer(text, start, stop):
        address = ADDRESS_END.split(m["value"], maxsplit=1)[0].rstrip()
        end = address_end(text, m.start("value") + len(address), stop)
        address = text[m.start("value") : end]
        markers = ADDRESS_MARKERS.findall(address)
        if len(markers) >= 2 or (markers and re.search(r"[0-9]", address)):
            pos = m.start("value")
            items.append(Span(pos, pos + len(address), FIELD_NAMES["address"]))
    merged = []
    for item in sorted(items, key=lambda x: x.start):
        if merged and item.start < merged[-1].end:
            prev = merged.pop()
            item = Span(prev.start, max(prev.end, item.end), prev.field)
        merged.append(item)
    return merged


def spans(text, offset=0):
    folded = text.translate(FOLD) if not text.isascii() else text
    original = None
    if INVISIBLE.search(folded):
        original = array("I", (i for i, ch in enumerate(folded) if not INVISIBLE.match(ch)))
        folded = INVISIBLE.sub("", folded)
    found = []
    cursor = 0
    for m in PATTERN.finditer(folded):
        start, end = m.span()
        if m.lastgroup == "bank" and not valid_card(m.group()):
            continue
        if m.lastgroup == "email":
            # Keep a Chinese e-mail cue joined directly to an address, including OCR runs.
            cue = re.match(
                r"(?:(?:请|工作|个人|联系|用户|客户|乘客|常用|公司|企业|电子|备用|发|主|副|收件人){0,3}"
                r"(?:邮件|邮箱)(?:地址)?(?:是|为|到)?|请联系)(?=[^@ ]+ *@)",
                m.group(),
            )
            if cue:
                start += cue.end()
        if m.lastgroup == "reference":
            # Protect the identifier as a whole, preserving its label if the rule changes.
            prefix = re.match(
                r"(?:工单(?:编号|号)?|订单(?:编号|号)|ticket(?:[ _-]?id)?|work[ -]?order)[ \t:：=#-]*",
                m.group(),
                re.ASCII | re.I,
            )
            if prefix:
                start += prefix.end()
        if start >= end:
            continue
        found.extend(_context_spans(folded, cursor, m.start()))
        found.append(Span(start, end, FIELD_NAMES[m.lastgroup]))
        cursor = end
    found.extend(_context_spans(folded, cursor, len(folded)))
    if original is None and not offset:
        return found
    return [
        Span(
            offset + (p.start if original is None else original[p.start]),
            offset + (p.end if original is None else original[p.end - 1] + 1),
            p.field,
        )
        for p in found
    ]


class TextDetector:
    """One recognizer for free text and typed values across all document containers."""

    def __init__(self, rules=None, knowledge=(), terms=EMPTY):
        self.terms = terms
        self.rules = rules or {}
        self.column_rules = {k[6:] for k in (rules or {}) if k.startswith("field:")}
        # Even when disabled, a named column must wait for a choice about its entire value.
        self.column_rules.update(
            r["target"][6:] for r in knowledge if r["target"].startswith("field:")
        )
        aliases = "|".join(re.escape(k) for k in sorted(LOOKUP, key=len, reverse=True))
        labels = [
            f"(?i:{ROLE}?(?:{aliases}))",
            *(re.escape(k) for k in sorted(self.column_rules, key=len, reverse=True)),
        ]
        self.label = re.compile(
            rf"(?:^|(?<=[\s,，;；。|、:：=/【（(将把的与和及]))({'|'.join(labels)})[ \t]*(?:[（(](?:必填|选填)[）)])?[=＝：:][ \t]*"
        )

    def recognize(self, key, value):
        if self.terms.contains(key):
            raise InputError("字段名本身命中了专有词，请重命名该列后再处理。")
        areas = self._basic(key, value)
        if not self.terms or value is None:
            return areas
        extra = [Span(*parts) for parts in self.terms.matches(str(value))]
        if not extra:
            return areas
        # For free text inside an otherwise unknown column, the term is the recognized value.
        if key and kind_of(key) == "unknown" and key.strip() not in self.column_rules:
            areas = self.prose(str(value))
        combined = []
        for area in sorted(areas + extra, key=lambda part: part.start):
            if not combined or area.start >= combined[-1].end:
                combined.append(area)
                continue
            prior = combined.pop()
            if (area.start, area.end) == (prior.start, prior.end):
                combined.append(area if area.fixed is not None else prior)
            else:
                # An overlap with a longer identifier must never expose a partial value.
                label = area.field if area.fixed is not None else prior.field
                combined.append(
                    Span(min(area.start, prior.start), max(area.end, prior.end), label, "***")
                )
        return combined

    def _basic(self, key, value):
        if value is None or value == "":
            return []
        if key is None:
            return self.prose(str(value))
        value_text = str(value)
        if kind_of(key) not in ("unknown", "name", "address", "reference"):
            matches = spans(value_text)
            if matches and matches[0].start == 0 and matches[0].end < len(value_text):
                end = matches[0].end
                if re.match(r"[\s,，;；。|、/／]", value_text[end:]):
                    return [Span(0, end, key), *self.prose(value_text[end:], end)]
        if kind_of(key) == "reference":
            token = re.match(r"\s*[\w-]+", value_text)
            if token and token.end() < len(value_text):
                extra = self.prose(value_text[token.end() :], token.end())
                if extra:
                    return [Span(0, token.end(), key), *extra]
        if kind_of(key) == "unknown" and rule_for(key, self.rules) == "keep":
            # Keeping the business field preserves its prose, not unrelated identifiers in it.
            return self.prose(value_text) or [Span(0, len(value_text), key)]
        if kind_of(key) != "unknown" or key.strip() in self.column_rules:
            return [Span(0, len(value_text), key)]
        return self.prose(value_text) or [Span(0, len(value_text), key)]

    def prose(self, text, offset=0):
        """Recognize labeled values and scan the intervening prose independently."""
        parts = []
        pos = 0
        labels = list(self.label.finditer(text))
        for i, label in enumerate(labels):
            field = label[1]
            parts.extend(spans(text[pos : label.start()], offset + pos))
            start = label.end()
            limit = labels[i + 1].start() if i + 1 < len(labels) else len(text)
            boundary = (
                r"[\r\n]"
                if field in self.column_rules
                else r"[\r\n\t,，;；。|、]|[ \t]+[/／][ \t]+"
            )
            value = re.split(boundary, text[start:limit], maxsplit=1)[0].rstrip()
            if kind_of(field) == "reference":
                token = re.match(r"[\w-]+", value)
                value = token[0] if token else ""
            if kind_of(field) == "name":
                value = ROLE_AT_END.sub("", value).rstrip()
            if kind_of(field) == "address":
                end = address_end(text, start + len(value), limit)
                value = text[start:end]
            pos = start + len(value)
            if value:
                if kind_of(field) == "unknown" and rule_for(field, self.rules) == "keep":
                    nested = spans(value, offset + start)
                    if nested:
                        parts.extend(nested)
                        continue
                parts.append(Span(offset + start, offset + pos, field))
                if kind_of(field) == "name" and not NO_NAME.search(value):
                    for name in _other_names(text, pos, limit, field, offset):
                        parts.append(name)
                        pos = name.end - offset
        parts.extend(spans(text[pos:], offset + pos))
        return parts


def edit_value(value, parts, rules):
    if not parts:
        return value
    if len(parts) == 1 and parts[0].start == 0 and parts[0].end == len(str(value)):
        return parts[0].replacement(value, rules)
    raw = str(value)
    pieces = []
    previous = 0
    for part in parts:
        pieces.append(raw[previous : part.start])
        pieces.append(str(part.replacement(raw[part.start : part.end], rules)))
        previous = part.end
    pieces.append(raw[previous:])
    return "".join(pieces)


def has_residual(value, candidate, parts, rules):
    """Re-scan the delivered text, exempting only the original protected ticket spans."""
    if candidate is None or isinstance(candidate, bool):
        return False
    text = str(candidate)
    risks = [p for p in spans(text) if kind_of(p.field) != "reference"]
    if not risks:
        return False
    raw = str(value)
    shift = 0
    exempt = []
    for part in parts:
        before = raw[part.start : part.end]
        after = part.replacement(before, rules)
        if (
            kind_of(part.field) == "reference"
            and before == after
            and re.fullmatch(r"\s*[\w-]+\s*", before)
        ):
            exempt.append((part.start + shift, part.end + shift))
        shift += len(after) - len(before)
    return any(not any(a <= hit.start and b >= hit.end for a, b in exempt) for hit in risks)


def check_value(value, candidate, parts, rules):
    """Verify every sensitive span and each untouched gap, preserving scalar types."""
    if has_residual(value, candidate, parts, rules):
        return False, 0, 0
    if not parts:
        return type(value) is type(candidate) and value == candidate, 0, 1
    raw = str(value)
    if len(parts) == 1 and parts[0].start == 0 and parts[0].end == len(raw):
        valid = parts[0].valid(value, candidate, rules)
        return valid, int(value != candidate), int(value == candidate)
    if not isinstance(candidate, str):
        return False, 0, 0
    src = dst = changed = 0
    for part in parts:
        gap = raw[src : part.start]
        if not candidate.startswith(gap, dst):
            return False, 0, 0
        dst += len(gap)
        before = raw[part.start : part.end]
        length = len(part.replacement(before, rules))
        after = candidate[dst : dst + length]
        if not part.valid(before, after, rules):
            return False, 0, 0
        changed += int(before != after)
        src = part.end
        dst += length
    return candidate[dst:] == raw[src:], changed, len(parts) - changed


class RecognizedDocument:
    """Keep the input layout while detecting sensitive values inside unlabeled text."""

    def __init__(self, data, ext, rules=None, knowledge=(), terms=EMPTY):
        self.terms = terms
        self.private_hits = Counter()
        detector = TextDetector(rules, knowledge, terms)
        self.ext = ext
        decoded, self.codec = decode_input(data)
        if not decoded.strip() or "\x00" in decoded:
            raise InputError("请上传有效的非空文档。")
        data = decoded.encode("utf-8")
        self.base = None
        self.text = ""
        if ext == "txt":
            self.text = decoded
            if len(decoded.splitlines()) > 60000:
                raise InputError("文本最多支持 60000 行。")
            try:
                base = Document.read(data, ext)
                # A sentence followed by a colon is often prose rather than a field.
                if all(
                    re.fullmatch(r"[a-zA-Z_\u3400-\u9fff][\w -]{0,31}", k.strip())
                    and not spans(k)
                    and not terms.contains(k)
                    and not detector.label.search(value)
                    for row in base.rows
                    for k, value in row.items()
                ):
                    self.base = base
            except InputError:
                pass
        elif ext in ("json", "jsonl", "ndjson"):
            self.base = JsonRecords(decoded, ext, terms)
        else:
            self.base = Document.read(data, ext)
            if any(spans(k) or terms.contains(k) for k in self.base.style):
                raise InputError("表头含有敏感标识，请先改成普通字段名。")
        self.rows = self.base.rows if self.base else [{"正文": self.text}]
        self.record_count = (
            self.base.records if isinstance(self.base, JsonRecords) else len(self.rows)
        )
        self._cells = []
        self._counts = {}
        self.optional_flags = Counter()
        for row in self.rows:
            group = {}
            for key, val in row.items():
                if isinstance(val, bool):
                    parts = []
                    if key is not None:
                        if key.strip() in detector.column_rules or kind_of(key) != "unknown":
                            parts = [Span(0, len(str(val)), key)]
                        else:
                            self.optional_flags[key] += 1
                else:
                    parts = detector.recognize(key if self.base else None, val)
                group[key] = parts
                if val not in (None, ""):
                    for p in parts:
                        if p.fixed is not None:
                            self.private_hits[p.field] += 1
                        else:
                            self._counts[p.field] = self._counts.get(p.field, 0) + 1
            self._cells.append(group)
        if len(self._counts) > 80:
            raise InputError("需处理的字段超过 80 种，请按业务对象拆分文档。")

    def fields(self, rules=None):
        counts = self._counts.copy()
        if rules:
            for key, count in self.optional_flags.items():
                if rule_for(key, rules):
                    counts[key] = counts.get(key, 0) + count
        return counts

    def repair_names(self, rules, authorize):
        """Extend an already-authorized name span only within its original labelled list."""
        edits = []
        for row, cells in zip(self.rows, self._cells, strict=True):
            for key, hits in cells.items():
                raw = row[key]
                if not isinstance(raw, str) or not hits:
                    continue
                text = normalized(raw)
                if len(text) != len(raw):
                    continue
                by_start = {hit.start: hit for hit in hits}
                for group in reviewed_groups(text):
                    first = by_start.get(group[0].start())
                    if (
                        not first
                        or kind_of(first.field) != "name"
                        or first.fixed is not None
                        or rule_for(first.field, rules) != "redact"
                    ):
                        continue
                    for part in group:
                        start, end = part.span()
                        if not any(h.start < end and start < h.end for h in hits):
                            edits.append((hits, Span(start, end, first.field)))
        if not edits or not authorize(f"复核发现并列姓名漏遮，补遮 {len(edits)} 处并重新核验"):
            return False
        touched = {}
        for hits, span in edits:
            hits.append(span)
            touched[id(hits)] = hits
            self._counts[span.field] += 1
        for hits in touched.values():
            hits.sort(key=lambda span: span.start)
        return True

    def make(self, rules):
        if any(rule_for(k, rules) not in OPTIONS[kind_of(k)] for k in self.fields(rules)):
            raise InputError("需要补充未识别字段的处理方式。")
        rows = [
            {
                k: transform(v, rule_for(k, rules) or "keep", key=k, rules=rules)
                if k is not None and isinstance(v, bool)
                else edit_value(v, group[k], rules)
                for k, v in row.items()
            }
            for row, group in zip(self.rows, self._cells)
        ]
        if self.base:
            return self.codec.encode(self.base.render(rows).decode("utf-8"))
        return self.codec.encode(rows[0]["正文"])

    def verify(self, data, rules):
        fields = self.fields(rules)
        if any(rule_for(k, rules) not in OPTIONS[kind_of(k)] for k in fields):
            return {"passed": False, "reason": "缺少适用的字段规则"}
        try:
            text = self.codec.decode(data)
        except UnicodeError:
            return {"passed": False, "reason": "副本的编码不一致"}
        if isinstance(self.base, JsonRecords):
            parsed = JsonRecords(text, self.ext, self.terms)
            if parsed.structure != self.base.structure:
                return {"passed": False, "reason": "JSON 键、顺序或层级发生变化"}
            other = parsed.rows
        else:
            other = (
                Document.read(text.encode("utf-8"), self.ext).rows
                if self.base
                else [{"正文": text}]
            )
        if len(other) != len(self.rows):
            return {"passed": False, "reason": "行数不一致"}
        issues = set()
        changed = preserved = 0
        for index, (a, b, group) in enumerate(zip(self.rows, other, self._cells)):
            if list(a) != list(b):
                return {"passed": False, "reason": "字段结构不一致"}
            for k, v in a.items():
                if residual_name_list(b[k], k if self.base else None):
                    return name_review_failure()
                if k is not None and isinstance(v, bool):
                    # Check the field policy directly, even if initial discovery had no span.
                    valid = conforms(v, b[k], rule_for(k, rules) or "keep", key=k, rules=rules)
                    edits = int(type(b[k]) is not bool or b[k] != v)
                    kept = 1 - edits
                else:
                    valid, edits, kept = check_value(v, b[k], group[k], rules)
                if isinstance(self.base, JsonRecords) and not edits:
                    start, end = self.base.offsets[index]
                    first, last = parsed.offsets[index]
                    valid = valid and self.base.text[start:end] == parsed.text[first:last]
                if not valid or self.terms.contains(str(b[k])):
                    issues.add(k or "正文")
                changed += edits
                preserved += kept
        return {
            "passed": not issues,
            "changed": changed,
            "preserved": preserved,
            "rows": self.record_count,
            "encoding": self.codec.label,
            "structure": {"depth": self.base.max_depth, "leaves": len(self.rows)}
            if isinstance(self.base, JsonRecords)
            else {},
            "issues": sorted(issues),
            "detected": fields,
            "private_hits": dict(self.private_hits),
            "residual_checks": sum(len(row) for row in self.rows),
        }
