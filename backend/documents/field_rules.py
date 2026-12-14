"""Strict parsers and field-level masking for supported UTF-8 documents."""

import csv
import io
import json
import math
import re
from dataclasses import dataclass

FIELD_NAMES = {
    "phone": "手机号",
    "email": "邮箱",
    "identity": "证件号",
    "name": "姓名",
    "reference": "工单号",
    "plate": "车牌号",
    "bank": "银行卡号",
    "address": "详细地址",
    "landline": "座机号",
    "vin": "车架号",
}
ALIASES = {
    "phone": (
        "电话",
        "手机号",
        "手机",
        "手机号码",
        "联系电话",
        "phone",
        "mobile",
        "telephone",
        "phone_number",
        "mobile_phone",
        "phonenumber",
        "mobilephone",
        "cell_phone",
        "mobile_no",
        "联系电话号码",
        "联系手机",
        "联系手机号",
        "移动电话",
    ),
    "email": (
        "邮箱",
        "邮箱地址",
        "电子邮箱",
        "电子邮件",
        "email",
        "e-mail",
        "email_address",
        "emailaddress",
        "email address",
        "电子邮箱地址",
        "邮件地址",
        "联系邮箱",
    ),
    "identity": (
        "身份证",
        "身份证号",
        "身份证号码",
        "证件号",
        "证件号码",
        "id_number",
        "idcard",
        "id_card",
        "idcardnumber",
    ),
    "name": (
        "姓名",
        "联系人",
        "联系人名单",
        "联系人列表",
        "备用联系人",
        "经办人",
        "申请人",
        "持卡人",
        "负责人",
        "参会人",
        "参会人员",
        "参会人名单",
        "名字",
        "客户姓名",
        "联系人姓名",
        "乘客姓名",
        "驾驶人姓名",
        "收件人",
        "收货人",
        "车主姓名",
        "name",
        "contact_name",
        "full_name",
        "fullname",
        "real_name",
        "customer_name",
        "contact name",
        "full name",
        "employee_name",
        "passenger_name",
    ),
    "reference": ("工单号", "工单编号", "订单号", "工单", "ticket", "ticket_id", "order_id"),
    "plate": (
        "车牌",
        "车牌号",
        "车牌号码",
        "号牌号码",
        "license_plate",
        "license plate",
        "plate",
        "plate_no",
    ),
    "bank": ("银行卡", "银行卡号", "借记卡号", "信用卡号", "收款卡号", "bank_card", "card_number"),
    "address": (
        "地址",
        "住址",
        "详细地址",
        "联系地址",
        "家庭住址",
        "通讯地址",
        "收件地址",
        "送达地址",
        "收货地址",
        "邮寄地址",
        "现居地址",
        "户籍地址",
        "配送地址",
        "街道",
        "常住地址",
        "居住地址",
        "address",
        "street_address",
    ),
    "landline": ("座机", "座机号", "办公电话", "固定电话", "固话", "住宅电话", "landline"),
    "vin": ("车架号", "车辆识别代号", "车辆识别码", "vin", "vin码"),
}
OPTIONS = {
    "phone": ["phone_edges", "redact", "last_four"],
    "email": ["email_domain", "redact"],
    "identity": ["last_four", "redact"],
    "name": ["redact"],
    "reference": ["keep", "redact"],
    "plate": ["redact"],
    "bank": ["last_four", "redact"],
    "address": ["redact"],
    "landline": ["redact"],
    "vin": ["redact", "last_four"],
    "unknown": ["redact", "keep"],
}
for _allowed_methods in OPTIONS.values():
    _allowed_methods.append("pseudonym")
RULE_NAMES = {
    "pseudonym": "一致代号",
    "phone_edges": "保留前三后四",
    "email_domain": "保留邮箱域名",
    "last_four": "仅保留末四位",
    "redact": "全部遮挡",
    "keep": "保留原值",
}
DEFAULT = {
    "phone": "phone_edges",
    "email": "email_domain",
    "identity": "last_four",
    "name": "redact",
    "reference": "keep",
    "plate": "redact",
    "bank": "last_four",
    "address": "redact",
    "landline": "redact",
    "vin": "redact",
}
PRESETS = [
    ("standard", "标准外发", DEFAULT),
    ("strict", "严格遮挡", {key: "redact" if key != "reference" else "keep" for key in DEFAULT}),
    ("clarify", "邮箱待确认", {k: v for k, v in DEFAULT.items() if k != "email"}),
    ("linkage", "同值关联模板", {k: "keep" if k == "reference" else "pseudonym" for k in DEFAULT}),
]
LINE = re.compile(r"^(\s*)([^=：:\r\n]{1,80}?)([ \t]*[=：:][ \t]*)(.*?)([ \t]*)$")
LOOKUP = {value.casefold(): key for key, values in ALIASES.items() for value in values}
ROLE = r"(?:员工|客户|用户|车主|驾驶员|司机|乘客|驾驶人|联系人|联系|收件人|经办人|申请人|注册人|本人|紧急联系人|收货人|维修人员|人员|持卡人)"
QUALIFIED = re.compile(rf"^{ROLE}(.+)$")
PHONE = re.compile(
    r"(?:(?:(?:\+|00)?86|\(\+?86\))[ -]{0,3})?1[3-9][0-9][ -]{0,3}([0-9]{4})[ -]{0,3}[0-9]{4}"
)
EMAIL_DOMAIN = r"(?:[a-z0-9-]{1,63}\.){1,12}[a-z]{2,63}"
EMAIL = re.compile(rf"(?P<user>[^@\s,，;；<>]+) {{0,3}}@ {{0,3}}{EMAIL_DOMAIN}", re.I | re.ASCII)
FOLD = {code: code - 0xFEE0 for code in range(0xFF01, 0xFF5F)}
FOLD[ord("\v")] = " "
FOLD.update(
    str.maketrans({ch: " " for ch in "\u00a0\u2002\u2003\u2007\u2008\u2009\u200a\u202f\u3000"})
)
FOLD.update(str.maketrans({ch: "-" for ch in "‑‐−–—"}))
INVISIBLE = re.compile(r"[\u00ad\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff]")


def normalized(text):
    """Match typography used in copy/paste and Office exports without changing the source."""
    return INVISIBLE.sub("", text.translate(FOLD))


class InputError(ValueError):
    """An actionable, user-facing validation error."""


def kind_of(key):
    label = normalized(key).strip().casefold()
    if label in LOOKUP:
        return LOOKUP[label]
    label = re.sub(r"^\*+|\s*(?:\*+|\((?:必填|选填)\))$", "", label).strip()
    match = QUALIFIED.match(label)
    return LOOKUP.get(match[1] if match else label, "unknown")


def field_id(key):
    kind = kind_of(key)
    return kind if kind != "unknown" else "field:" + key.strip()


def options_for(key, ext=None):
    methods = OPTIONS[kind_of(key)]
    return [m for m in methods if m != "pseudonym"] if ext == "pdf" else methods


def rule_for(key, rules):
    custom = "field:" + key.strip()
    return rules[custom] if custom in rules else rules.get(field_id(key))


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise InputError("JSON 对象里存在重名字段。")
        obj[key] = value
    return obj


@dataclass
class Document:
    kind: str
    rows: list
    style: object
    bom: bool = False

    @classmethod
    def read(cls, data, kind):
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise InputError("请将文档另存为 UTF-8。") from exc
        if not text.strip() or "\0" in text:
            raise InputError("请上传非空的文本文件。")
        bom = data.startswith(b"\xef\xbb\xbf")
        if kind == "txt":
            layout, rows = [], []
            for line in text.splitlines(keepends=True):
                raw = line.rstrip("\r\n")
                if not raw.strip():
                    layout.append((line, None, "", ""))
                    continue
                match = LINE.fullmatch(raw)
                if not match:
                    raise InputError("TXT 每个非空行需使用“字段=值”或“字段：值”。")
                indent, key, delim, value, tail = match.groups()
                layout.append((indent + key + delim, len(rows), key, tail + line[len(raw) :]))
                rows.append({key: value})
            doc = cls(kind, rows, layout, bom)
        elif kind in ("csv", "tsv"):
            try:
                parsed = csv.reader(
                    io.StringIO(text, newline=""),
                    delimiter="\t" if kind == "tsv" else ",",
                    strict=True,
                )
                head = next(parsed)
                if not head or any(not k.strip() for k in head) or len(set(head)) != len(head):
                    raise InputError("表格需要非空且唯一的列名。")
                rows = []
                for row in parsed:
                    if len(row) != len(head):
                        raise InputError("表格数据行的列数与表头不一致。")
                    rows.append(dict(zip(head, row)))
            except csv.Error as exc:
                raise InputError("表格引号或分隔格式有误。") from exc
            doc = cls(kind, rows, head, bom)
        elif kind == "json":
            try:
                obj = json.loads(
                    text, object_pairs_hook=unique_object, parse_constant=lambda _: invalid_number()
                )
            except InputError:
                raise
            except (ValueError, RecursionError) as exc:
                raise InputError("JSON 格式有误。") from exc
            rows = obj if isinstance(obj, list) else [obj]
            if any(
                not isinstance(row, dict)
                or not row
                or any(isinstance(v, (dict, list)) for v in row.values())
                for row in rows
            ):
                raise InputError("JSON 支持扁平对象或由扁平对象组成的数组。")
            for row in rows:
                for key, value in row.items():
                    if isinstance(value, float) and not math.isfinite(value):
                        invalid_number()
                    try:
                        key.encode("utf-8")
                        if isinstance(value, str):
                            value.encode("utf-8")
                    except UnicodeEncodeError as exc:
                        raise InputError("JSON 含有无效的 Unicode 字符。") from exc
            doc = cls(kind, rows, isinstance(obj, list), bom)
        else:
            raise InputError("不支持此文档类型。")
        if not doc.rows or len(doc.rows) > 60000:
            raise InputError("文档需包含 1 至 60000 行数据。")
        keys = {k for row in doc.rows for k in row}
        if len(keys) > 80 or any(not k.strip() or len(k) > 80 for k in keys):
            raise InputError("文档最多支持 80 种字段，字段名长度为 1 至 80。")
        return doc

    def fields(self):
        counts = {}
        for row in self.rows:
            for key, val in row.items():
                if val is not None and val != "":
                    counts[key] = counts.get(key, 0) + 1
        return counts

    def render(self, rows):
        if self.kind == "txt":
            value = "".join(
                prefix if idx is None else prefix + str(rows[idx][key]) + tail
                for prefix, idx, key, tail in self.style
            )
        elif self.kind in ("csv", "tsv"):
            buf = io.StringIO(newline="")
            writer = csv.DictWriter(
                buf,
                fieldnames=self.style,
                delimiter="\t" if self.kind == "tsv" else ",",
                lineterminator="\r\n",
            )
            writer.writeheader()
            writer.writerows(rows)
            value = buf.getvalue()
        else:
            value = json.dumps(rows if self.style else rows[0], ensure_ascii=False, indent=2)
        return (b"\xef\xbb\xbf" if self.bom else b"") + value.encode("utf-8")


def invalid_number():
    raise InputError("JSON 含有无效数值。")


def transform(value, method, *, key=None, rules=None):
    if value is None or value == "" or method == "keep":
        return value
    if method == "pseudonym":
        if not key or not hasattr(rules, "replacement"):
            raise InputError("一致代号需要绑定本机文件任务。")
        return rules.replacement(key, value)
    s = normalized(str(value))
    if method == "phone_edges" and (phone := PHONE.fullmatch(s)):
        return s[: phone.start(1)] + "****" + s[phone.end(1) :]
    if method == "email_domain" and (mail := EMAIL.fullmatch(s)):
        return "***" + s[mail.end("user") :]
    if method == "last_four" and len(s) >= 8:
        return "*" * (len(s) - 4) + s[-4:]
    return "***"


def missing_fields(doc, rules):
    return [k for k in doc.fields() if rule_for(k, rules) not in OPTIONS[kind_of(k)]]


def make_document(doc, rules):
    if missing_fields(doc, rules):
        raise InputError("须先补齐当前文档的字段规则。")
    return doc.render(
        [
            {k: transform(v, rule_for(k, rules), key=k, rules=rules) for k, v in row.items()}
            for row in doc.rows
        ]
    )


def conforms(src, out, method, *, key=None, rules=None):
    if src is None or src == "" or method == "keep":
        return type(src) is type(out) and src == out
    if method == "pseudonym":
        return bool(
            key
            and hasattr(rules, "replacement")
            and isinstance(out, str)
            and out != str(src)
            and out == rules.replacement(key, src)
        )
    text = normalized(str(src))
    if method == "phone_edges" and (phone := PHONE.fullmatch(text)):
        start, end = phone.span(1)
        return (
            isinstance(out, str)
            and len(out) == len(text)
            and out[:start] == text[:start]
            and out[start:end] == "****"
            and out[end:] == text[end:]
        )
    if method == "email_domain" and (mail := EMAIL.fullmatch(text)):
        return (
            isinstance(out, str) and out.startswith("***") and out[3:] == text[mail.end("user") :]
        )
    if method == "last_four" and len(text) >= 8:
        return (
            isinstance(out, str)
            and len(out) == len(text)
            and set(out[:-4]) == {"*"}
            and out[-4:] == text[-4:]
        )
    return out == "***"


def verify_document(src, output, rules):
    other = Document.read(output, src.kind)
    if len(src.rows) != len(other.rows) or missing_fields(src, rules):
        return {"passed": False, "reason": "行数或规则不匹配"}
    changed, preserved, issues = 0, 0, []
    for original, candidate in zip(src.rows, other.rows):
        if list(original) != list(candidate):
            return {"passed": False, "reason": "字段结构发生变化"}
        for key, value in original.items():
            new = candidate[key]
            if not conforms(value, new, rule_for(key, rules), key=key, rules=rules):
                issues.append(key)
            if new == value:
                preserved += 1
            else:
                changed += 1
    return {
        "passed": not issues,
        "changed": changed,
        "preserved": preserved,
        "rows": len(src.rows),
        "issues": sorted(set(issues)),
    }
