"""Shared cell/paragraph masking and verification for editable Office documents."""

import hashlib
import io
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from defusedxml.ElementTree import fromstring

from backend.media import media_redaction as media
from backend.agent.cancellation import TurnCancelled, checkpoint
from backend.documents.field_rules import InputError, kind_of, missing_fields, rule_for
from backend.documents.text_detection import (
    TextDetector,
    check_value,
    edit_value,
    name_review_failure,
    residual_name_list,
    spans,
)
from backend.rules.term_dictionary import EMPTY

MAX_OFFICE_BYTES = 24 * 1024 * 1024
MAX_CONTENT = 96 * 1024 * 1024
MAX_CELLS = 120_000
MAX_PICTURES = 48
ZIP_TYPES = {"xl/workbook.xml": "xlsx", "word/document.xml": "docx", "ppt/presentation.xml": "pptx"}


def package_type(stream):
    """Inspect the package directory, even if the extension is missing or misleading."""
    pos = stream.tell()
    try:
        stream.seek(0, 2)
        if stream.tell() > MAX_OFFICE_BYTES:
            raise InputError("Office 文档上限为 24 MiB。")
        with ZipFile(stream) as archive:
            files = archive.infolist()
            names = set(archive.namelist())
            formats = [ext for key, ext in ZIP_TYPES.items() if key in names]
            if len(formats) != 1 or "[Content_Types].xml" not in names:
                raise InputError(
                    "请选择标准 XLSX、DOCX 或 PPTX 文件。压缩包和旧版 Office 格式尚未支持。"
                )
            if (
                len(names) != len(files)
                or len(files) > 2200
                or sum(f.file_size for f in files) > MAX_CONTENT
                or any(f.file_size > 32 * 1024 * 1024 or f.flag_bits & 1 for f in files)
            ):
                raise InputError(
                    "Office 文件已加密、包含重复部件或解压后过大。请另存或分拆后上传。"
                )
            if any(n.lower().endswith(("vbaproject.bin", ".vba")) for n in names):
                raise InputError("请移除宏并另存为 XLSX、DOCX 或 PPTX。")
            root = fromstring(archive.read("[Content_Types].xml"))
            if "macroenabled" in str([n.get("ContentType", "") for n in root]).lower():
                raise InputError("请移除宏并另存为 XLSX、DOCX 或 PPTX。")
            return formats[0]
    except InputError:
        raise
    except (
        OSError,
        KeyError,
        ValueError,
        BadZipFile,
        RuntimeError,
        NotImplementedError,
        SyntaxError,
    ) as exc:
        raise InputError("Office 文件无法读取，请确认文件未损坏且未加密。") from exc
    finally:
        stream.seek(pos)


@dataclass
class Slot:
    """A cell, sheet title or paragraph. Location is a structural label, never its contents."""

    location: str
    value: object
    header: str | None = None
    hits: list = field(default_factory=list)
    output: object = None


def _heading(value, detector):
    if not isinstance(value, str):
        return None
    label = value.strip().rstrip("：:").strip()
    if kind_of(label) != "unknown" or label in detector.column_rules:
        return label
    return None


def identify_table(rows, detector):
    """Map columns and adjacent label/value pairs, ignoring title rows and empty cells."""
    # In a list, data can start several rows below its heading. Track the next
    # occupied cell in each column without repeatedly scanning sparse sheets.
    list_headings = set()
    right_only_below = set()
    next_cells = {}
    for i in reversed(range(len(rows))):
        cols = sorted(rows[i])
        if (
            cols
            and not any(c in next_cells for c in cols[::2])
            and any(c in next_cells for c in cols[1::2])
        ):
            right_only_below.add(i)
        for col, cell in rows[i].items():
            below = next_cells.get(col)
            if below is not None and _heading(cell.value, detector):
                # Consecutive colon-marked labels also identify a form when one
                # label is outside the configured vocabulary.
                explicit_labels = all(
                    str(value).rstrip().endswith(("：", ":")) for value in (cell.value, below.value)
                )
                if not _heading(below.value, detector) and not explicit_labels:
                    list_headings.add(i)
            next_cells[col] = cell

    headers = {}
    for row_index, row in enumerate(rows):
        marked = {
            col: label for col, cell in row.items() if (label := _heading(cell.value, detector))
        }
        cols = sorted(row)
        if not cols:
            continue
        if marked:
            pairs = len(cols) >= 2 and len(cols) % 2 == 0 and set(cols[::2]) == marked.keys()
            if pairs and row_index in right_only_below:
                raise InputError(
                    "表格的字段和值排列不明确。若为清单，请先移除空数据列或配置其他列的字段名；"
                    "若为横向表单，请为每个值填写对应的字段名。"
                )
            if pairs and row_index in list_headings:
                # A recognizable value beside a label can still identify an
                # inline form. An empty cell below a heading cannot.
                pairs = any(spans(str(row[c].value)) for c in cols[1::2])
                if not pairs and any(
                    str(row[c].value).rstrip().endswith(("：", ":")) for c in marked
                ):
                    raise InputError(
                        "表格的字段和值排列不明确。请为纵向清单使用不带冒号的列名，"
                        "或将横向表单中的每个字段名标上冒号后重新上传。"
                    )
            if pairs:
                for a, b in zip(cols[::2], cols[1::2]):
                    row[b].header = marked[a]
                headers = {}
                continue
            if any(spans(str(v.value)) for col, v in row.items() if col not in marked):
                # Never let a row of actual identifiers become an exempt header.
                for pos, col in enumerate(cols[:-1]):
                    if col in marked and cols[pos + 1] not in marked:
                        row[cols[pos + 1]].header = marked[col]
                continue
            headers = {
                k: str(cell.value).strip().rstrip("：:").strip()
                for k, cell in row.items()
                if isinstance(cell.value, str)
                and 0 < len(cell.value.strip()) <= 80
                and not spans(cell.value)
            }
            continue
        for col, cell in row.items():
            if col in headers:
                cell.header = headers[col]


def picture_copy(data, terms=EMPTY):
    """Decode a picture, apply local detectors and emit a fresh PNG without the original metadata."""
    checkpoint()
    config = {"face": True, "ocr": True, "plates": True, "regions": [], "terms": terms}
    with tempfile.TemporaryDirectory(prefix="mask-picture-") as temp:
        path = Path(temp) / "picture.png"
        source = io.BytesIO(data)
        manifest = media.render(source, "image", path, config, lambda _: checkpoint())
        report = media.verify_delivery(
            source, "image", path, manifest, config, lambda _: checkpoint()
        )
        if report.get("reason") or (report.get("hits") and not report["passed"]):
            raise InputError("文档中的图片未通过像素核验。请单独处理该图片后重新上传。")
        return path.read_bytes(), report


class OfficeDocument:
    """Concrete readers collect all text slots, then rebuild a separate, limited output package."""

    def __init__(self, data):
        self.data = data
        self.slots = []
        self.tables = []
        self.pictures = []
        self.rows = 0
        self.stripped = Counter()
        self.structure = {}
        self._fields = Counter()
        self.picture_reports = []
        self.image_checks = []
        self.read()

    def slot(self, location, value):
        if len(self.slots) >= MAX_CELLS:
            raise InputError("文档的有效单元格或段落超过 12 万个，请分拆后上传。")
        cell = Slot(location, value)
        self.slots.append(cell)
        return cell

    def picture(self, data):
        if len(self.pictures) >= MAX_PICTURES:
            raise InputError("文档内嵌图片最多支持 48 张，请分拆后处理。")
        self.pictures.append(data)
        return len(self.pictures) - 1

    def bind(self, rules, knowledge=(), terms=EMPTY):
        self.terms = terms
        detector = TextDetector(rules, knowledge, terms)
        self._fields.clear()
        for cell in self.slots:
            cell.header = None
        for rows in self.tables:
            identify_table(rows, detector)
        for first, other in getattr(self, "extra_cells", ()):
            other.header = first.header
        self.private_hits = Counter()
        for i, cell in enumerate(self.slots):
            if i % 500 == 0:
                checkpoint()
            cell.hits = detector.recognize(cell.header, cell.value)
            self._fields.update(h.field for h in cell.hits if h.fixed is None)
            self.private_hits.update(h.field for h in cell.hits if h.fixed is not None)
        if len(self._fields) > 80:
            raise InputError("识别字段超过 80 种，请拆分后上传。")
        return self

    def fields(self):
        return dict(self._fields)

    def scan(self, number):
        units = self.structure.get("sheets", self.structure.get("stories", 0))
        if not 1 <= number <= units:
            raise InputError("请选择文件中有效的工作表或正文、页眉页脚序号。")
        sections = list(dict.fromkeys(s.location.split(" · ")[0] for s in self.slots))
        if "sheets" in self.structure:
            title = f"表 {number}"
        else:
            title = sections[number - 1] if number <= len(sections) else ""
        counts = Counter(
            kind_of(hit.field)
            for slot in self.slots
            if slot.location.startswith(title + " · ")
            for hit in slot.hits
        )
        return {"part": number, "text_hits": dict(counts)}

    def summary(self):
        return {
            "fields": self.fields(),
            "private_hits": dict(self.private_hits),
            "rows": self.rows,
            "structure": self.structure,
            "embedded_images": len(self.pictures),
            "removed": dict(self.stripped),
        }

    def make(self, rules, progress):
        if missing_fields(self, rules):
            raise InputError("请先为文档中缺少规则的字段选择处理方式。")
        for i, cell in enumerate(self.slots):
            if i % 500 == 0:
                checkpoint()
            cell.output = edit_value(cell.value, cell.hits, rules)
        cleaned = []
        self.picture_reports = []
        self.image_checks = []
        for i, data in enumerate(self.pictures, 1):
            progress(f"正在处理文档内图片 {i}/{len(self.pictures)}")
            result, report = picture_copy(data, self.terms)
            self.image_checks.append(hashlib.sha256(result).digest())
            self.picture_reports.append(report)
            cleaned.append(result)
        checkpoint()
        output = self.render(cleaned)
        if len(output) > MAX_CONTENT:
            raise InputError("生成的文件过大，请拆分原文档。")
        self.candidate_digest = hashlib.sha256(output).digest()
        return output

    def verify(self, output, rules):
        if hashlib.sha256(output).digest() != self.candidate_digest:
            return {"passed": False, "reason": "核验前副本字节发生变化。"}
        other = type(self)(output)
        if getattr(self, "layout_signature", None) != getattr(other, "layout_signature", None):
            return {"passed": False, "reason": "副本的页面、表格或画面位置发生变化。"}
        if self.structure != other.structure or len(self.slots) != len(other.slots):
            return {"passed": False, "reason": "副本中的文档结构发生变化。"}
        if hasattr(self, "verify_joined") and not self.verify_joined(other):
            return {"passed": False, "reason": "相邻文本框拼接后仍存在敏感内容。"}
        if any(other.stripped.values()):
            return {"passed": False, "reason": "副本中仍包含待清理的附属数据。"}
        if self.image_checks != [hashlib.sha256(data).digest() for data in other.pictures]:
            return {"passed": False, "reason": "内嵌图片未正确写入。"}
        if missing_fields(self, rules):
            return {"passed": False, "reason": "缺少适用的处理规则。"}
        changed = preserved = 0
        locations = []
        for i, (before, after) in enumerate(zip(self.slots, other.slots, strict=True)):
            if i % 500 == 0:
                checkpoint()
            if residual_name_list(after.value, before.header):
                return name_review_failure()
            ok, edits, kept = check_value(before.value, after.value, before.hits, rules)
            if not ok or before.location != after.location or self.terms.contains(str(after.value)):
                return {"passed": False, "reason": f"{before.location} 的内容不符合规则。"}
            changed += edits
            preserved += kept
            if before.hits and len(locations) < 80:
                locations.append(
                    {
                        "where": before.location,
                        "methods": [
                            "private" if h.fixed is not None else rule_for(h.field, rules)
                            for h in before.hits[:8]
                        ],
                    }
                )
        image_hits = Counter()
        for report in self.picture_reports:
            image_hits.update(report["hits"])
        report = self.summary()
        report.update(
            passed=bool(self.fields() or image_hits or self.private_hits),
            changed=changed,
            preserved=preserved,
            residual_checks=len(self.slots),
            detected=report.pop("fields"),
            locations=locations,
            image_hits=dict(image_hits),
        )
        if not report["passed"]:
            report["reason"] = "文档未命中可核验的敏感信息，请提供具体字段或规则。"
        return report


def read_office(data, ext, *, delivery=False):
    if ext == "pptx":
        from backend.documents.powerpoint import PresentationDocument

        reader = PresentationDocument
    elif ext == "xlsx":
        from backend.documents.excel import WorkbookDocument

        reader = WorkbookDocument
    else:
        from backend.documents.word import WordDocument

        reader = WordDocument
    try:
        if not delivery and package_type(io.BytesIO(data)) != ext:
            raise InputError("文档实际类型与建档记录不一致。")
        return reader(data)
    except (InputError, TurnCancelled):
        raise
    except Exception as exc:
        raise InputError("无法读取该 Office 文档。请另存为标准格式后再试。") from exc
