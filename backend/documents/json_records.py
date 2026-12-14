"""Text codecs and token-preserving traversal of JSON payloads and event logs."""

import codecs
import json
import math
import re
from dataclasses import dataclass

from backend.documents.field_rules import InputError, invalid_number, unique_object
from backend.agent.cancellation import checkpoint

BYTE_ORDER_MARKS = {
    codecs.BOM_UTF8: "utf-8",
    codecs.BOM_UTF16_LE: "utf-16-le",
    codecs.BOM_UTF16_BE: "utf-16-be",
}


@dataclass(frozen=True)
class TextCodec:
    encoding: str
    prefix: bytes = b""

    def decode(self, content, *, partial=False):
        if self.prefix and not content.startswith(self.prefix):
            raise InputError("副本的文本编码标记发生变化。")
        value = content[len(self.prefix) :]
        return codecs.getincrementaldecoder(self.encoding)().decode(value, final=not partial)

    def encode(self, text):
        return self.prefix + text.encode(self.encoding)

    @property
    def label(self):
        return self.encoding.upper() + (" BOM" if self.prefix else "")


def decode_input(data, *, partial=False):
    if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        raise InputError("请将 UTF-32 文件另存为 UTF-8 或带 BOM 的 UTF-16。")
    for mark, encoding in BYTE_ORDER_MARKS.items():
        if data.startswith(mark):
            codec = TextCodec(encoding, mark)
            try:
                return codec.decode(data, partial=partial), codec
            except UnicodeError as exc:
                raise InputError("文件的编码标记与内容不符。") from exc
    for encoding in ("utf-8", "gb18030"):
        codec = TextCodec(encoding)
        try:
            value = codec.decode(data, partial=partial)
        except UnicodeError:
            continue
        if encoding == "gb18030" and (
            not re.search(r"[\u3400-\u9fff]", value)
            or (not partial and codec.encode(value) != data)
        ):
            continue
        return value, codec
    raise InputError("请使用 UTF-8、带 BOM 的 UTF-16 或 GB18030 / GBK 中文文本。")


def parse_json(value):
    try:
        return json.loads(
            value, object_pairs_hook=unique_object, parse_constant=lambda _: invalid_number()
        )
    except InputError:
        raise
    except (ValueError, RecursionError) as exc:
        raise InputError("JSON 格式有误。") from exc


def _scalar_offsets(text):
    """Yield scalar source spans after validation; keys, punctuation and whitespace are immutable."""
    current = 0
    syntax = re.compile(r"[\t\r\n :,\[\]{}]+")
    decoder = json.JSONDecoder()
    while current < len(text):
        punctuation = syntax.match(text, current)
        if punctuation:
            current = punctuation.end()
            continue
        start = current
        value, current = decoder.raw_decode(text, current)
        if isinstance(value, str):
            after = current
            while after < len(text) and text[after] in "\r\n \t":
                after += 1
            if after < len(text) and text[after] == ":":
                continue
        yield start, current


class JsonRecords:
    """Use one ordered cell per leaf, retaining enclosing objects and list nesting exactly."""

    def __init__(self, text, kind, terms):
        self.text = text
        self.kind = kind
        self.rows = []
        self.keys = set()
        self.max_depth = 0
        self.offsets = []
        self.structure = []
        self.terms = terms
        if kind == "json":
            root = parse_json(text)
            self.records = len(root) if isinstance(root, list) else 1
            self._visit_record(root)
        else:
            self.records = 0
            for index, line in enumerate(text.split("\n"), 1):
                if not line.strip():
                    continue
                try:
                    self._visit_record(parse_json(line))
                except InputError as exc:
                    raise InputError(f"第 {index} 行读取失败。{exc}") from exc
                self.records += 1
        if not self.rows or not 1 <= self.records <= 60000:
            raise InputError("JSON 需要 1 至 60000 条记录，且至少包含一个值。")
        previous = 0
        for start, end in _scalar_offsets(text):
            self.structure.append(text[previous:start])
            self.offsets.append((start, end))
            previous = end
        self.structure.append(text[previous:])
        if len(self.rows) != len(self.offsets):
            raise InputError("JSON 值与原文位置不一致，请检查数据。")

    def _visit_record(self, root):
        if not isinstance(root, (dict, list)):
            raise InputError("JSON 记录需要为对象或数组。")
        self._walk(root, None, 0)

    def _walk(self, value, key, depth):
        if depth > 32:
            raise InputError("JSON 层级超过 32 层，请分拆后再处理。")
        self.max_depth = max(depth, self.max_depth)
        if isinstance(value, dict):
            for k, v in value.items():
                self._validate_key(k)
                self._walk(v, k, depth + 1)
        elif isinstance(value, list):
            for child in value:
                self._walk(child, key, depth + 1)
        else:
            if len(self.rows) >= 120000:
                raise InputError("JSON 标量值超过 12 万个，请分拆后再处理。")
            if len(self.rows) % 1000 == 0:
                checkpoint()
            if isinstance(value, float) and not math.isfinite(value):
                invalid_number()
            if isinstance(value, str):
                try:
                    value.encode("utf-8")
                except UnicodeError as exc:
                    raise InputError("JSON 含有无效 Unicode 字符。") from exc
            self.rows.append({key: value})

    def _validate_key(self, key):
        if key in self.keys:
            return
        from backend.documents.text_detection import spans

        if not key.strip() or len(key) > 80 or len(self.keys) >= 256:
            raise InputError("JSON 最多支持 256 种键名，键名须为 1 至 80 个字符。")
        try:
            key.encode("utf-8")
        except UnicodeError as exc:
            raise InputError("JSON 键名包含无效 Unicode 字符。") from exc
        if spans(key) or self.terms.contains(key):
            raise InputError("JSON 键名含敏感标识，请改成普通字段名后重新上传。")
        self.keys.add(key)

    def render(self, rows):
        parts = []
        for i, (original, output) in enumerate(zip(self.rows, rows, strict=True)):
            parts.append(self.structure[i])
            key = next(iter(original))
            before = original[key]
            after = output[key]
            if type(before) is type(after) and before == after:
                start, end = self.offsets[i]
                parts.append(self.text[start:end])
            else:
                parts.append(json.dumps(after, ensure_ascii=False, allow_nan=False))
        parts.append(self.structure[-1])
        return "".join(parts).encode("utf-8")
