"""Separate local document data from the user instruction sent to the model."""

import re
from pathlib import Path

from backend.agent.authorization import only_inspection as only_inspection
from backend.documents.field_rules import FIELD_NAMES, kind_of
from backend.documents.text_detection import TextDetector, spans
from backend.rules.term_dictionary import MODEL_TERMS, Vocabulary
from backend.rules import code_rules

CUE = "按知识库自动识别并脱敏附件，生成可下载的外发版。"
INSPECTION_CUE = "仅检查各份附件的敏感信息类别、数量和缺少的规则，先不要生成副本。"
SAMPLES = {
    "document": "contacts.txt",
    "xlsx": "service-contacts.xlsx",
    "docx": "service-record.docx",
    "pptx": "service-brief.pptx",
    "pdf": "service-record.pdf",
    "image": "contact-card.png",
    "video": "service-clip.mp4",
}


def sample_type(kind):
    return "document" if kind in ("xlsx", "docx", "pptx", "pdf") else kind


DETECTOR = TextDetector()
LITERAL_LABELS = {"name", "address", "identity", "bank", "vin", "plate", "landline"}
RULE_TERMS = re.compile(
    r"^(?:〈|请|需要|全部|完全|保留|仅留|整[体个]|不[要用]|脱敏|遮挡|打码|隐藏|用星号|字段|规则|\*)"
)


def private_spans(text):
    """Keep literal labeled values local, including names and addresses without digit patterns."""
    result = []
    for part in DETECTOR.prose(text):
        value = text[part.start : part.end]
        if kind_of(part.field) in LITERAL_LABELS and not RULE_TERMS.match(value.strip()):
            result.append(part)
        else:
            # A field can also include a direct identifier followed by instructions.
            result.extend(
                spans(value, part.start) if kind_of(part.field) != "reference" else [part]
            )
    return result


def paste(text):
    """Split a user's instruction and pasted document before invoking a remote model."""
    fenced = re.search(
        r"\x60{3}(txt|text|csv|tsv|json|jsonl|ndjson)?[ \t]*\r?\n([\s\S]+?)\r?\n?\x60{3}",
        text,
        re.I,
    )
    if fenced:
        ext = (fenced[1] or "txt").lower()
        return (text[: fenced.start()] + text[fenced.end() :]).strip() or CUE, (
            "粘贴的清单." + ("txt" if ext == "text" else ext),
            fenced[2],
        )
    label = re.search(r"(?:原文|待脱敏文本|文本内容|以下内容|待处理内容)\s*[:：]\s*", text)
    if label and text[label.end() :].strip():
        return text[: label.start()].strip(" \n，,。:：") or CUE, (
            "粘贴的文本.txt",
            text[label.end() :].strip(),
        )
    if text.lstrip().startswith(("{", "[")) and not re.match(r"\s*\[\d{4}[-/]", text):
        return CUE, ("粘贴的数据.json", text)
    lines = text.splitlines()
    # Include the entire record, including any unknown columns before the first recognized one.
    assignment = re.compile(r"^[ \t]*[a-zA-Z_\u3400-\u9fff][\w .-]{0,79}\s*[=：:][ \t]*\S")
    if (
        len(lines) > 1
        and assignment.match(lines[0])
        and any(assignment.match(line) for line in lines[1:])
    ):
        return CUE, ("粘贴的清单.txt", text)
    for n, line in enumerate(lines):
        if re.match(r"^.{1,80}?[=：:]", line) and (
            any(kind_of(p.field) != "reference" for p in private_spans(line))
            or (n > 0 and "=" in line)
        ):
            while n and assignment.match(lines[n - 1]):
                n -= 1
            rest = "\n".join(lines[n:])
            return "\n".join(lines[:n]).strip() or CUE, ("粘贴的清单.txt", rest)
    if MODEL_TERMS.get().contains(text) and not re.search("文件库|工作区|词库|规则|\\?|？", text):
        return CUE, ("粘贴的文本.txt", text)
    if any(kind_of(p.field) != "reference" for p in private_spans(text)):
        instruction = (
            disclosure_safe(text)
            if re.search(r"脱敏|处理|保留|遮|打码|检查|生成|识别|[?？]", text)
            else CUE
        )
        return instruction, ("粘贴的文本.txt", text)
    return text, None


def disclosure_safe(text):
    """Leave explicit rule choices readable but keep pasted identifiers out of model instructions."""
    text = MODEL_TERMS.get().hide(text)
    if re.search("数字|字母|英数", text):
        # A user may include example identifiers in the same request that defines a new format.
        proposed = [
            {"prefix": prefix, "width": width, "alphabet": alphabet}
            for prefix, width, alphabet in code_rules.declared(text)
            if 1 <= width <= 48 and len(prefix) + width >= 4
        ]
        if proposed:
            text = Vocabulary(codes=proposed).hide(text)
    pieces = []
    pos = 0
    for part in private_spans(text):
        label = FIELD_NAMES.get(kind_of(part.field), part.field)
        pieces.extend([text[pos : part.start], "〈" + label + "〉"])
        pos = part.end
    pieces.append(text[pos:])
    return "".join(pieces)


def delivery_name(filename, suffix, revision=None):
    """Prevent literal identifiers from reappearing in the delivered file name."""
    stem = disclosure_safe(Path(filename).stem)
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", stem).strip(" .") or "附件"
    version = f"-v{revision}" if revision else ""
    return stem[:110] + "-外发版" + version + suffix
