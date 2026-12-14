"""Mask PDF glyphs and scanned regions, then build and independently read an image-only PDF."""

import hashlib
import io
import math
import threading
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import dataclass

import numpy as np
import pypdfium2 as pdfium
import pypdfium2.raw as raw_pdf
from PIL import Image

from backend.media import media_redaction as media
from backend.agent.cancellation import TurnCancelled, checkpoint
from backend.documents.field_rules import (
    InputError,
    PHONE,
    INVISIBLE,
    missing_fields,
    normalized,
    rule_for,
    transform,
    kind_of,
)
from backend.documents.office_documents import MAX_CONTENT, picture_copy
from backend.documents.text_detection import TextDetector
from backend.rules.term_dictionary import EMPTY

# PDFium's API is process-global. Do not overlap any native calls across worker threads.
PDF_LOCK = threading.RLock()
MAX_PAGES = 50
MAX_RENDER_PIXELS = 65_000_000


@contextmanager
def _open(data):
    with PDF_LOCK:
        try:
            with pdfium.PdfDocument(data) as pdf:
                yield pdf
        except (InputError, TurnCancelled):
            raise
        except (pdfium.PdfiumError, ValueError, IndexError, OverflowError, OSError) as exc:
            raise InputError("PDF 已损坏、加密或采用尚未支持的结构，请另存为普通 PDF。") from exc


@dataclass
class PageData:
    width: float
    height: float
    scale: float
    text: str
    raster: bool
    hits: list


def _page_data(page):
    width, height = page.get_size()
    if not (5 <= width <= 7200 and 5 <= height <= 7200):
        raise InputError("PDF 的页面尺寸异常，请重新导出文档。")
    scale = min(2.5, 2500 / max(width, height), math.sqrt(4_000_000 / (width * height)))
    with closing(page.get_textpage()) as text:
        count = text.count_chars()
        if count > 150000:
            raise InputError("单页文字过多，请分拆 PDF。")
        # One code point per native index, including soft separators. get_text_range can
        # insert or remove characters, making its offsets unreliable for redaction.
        value = "".join(chr(raw_pdf.FPDFText_GetUnicode(text, i) or 32) for i in range(count))
    has_raster = any(True for _ in page.get_objects(filter=[raw_pdf.FPDF_PAGEOBJ_IMAGE]))
    return PageData(
        width, height, scale, value, has_raster or not value.strip() or "\ufffd" in value, []
    )


def _extent(value, method):
    """Select the glyphs actually replaced, preserving visible prefix/suffix where requested."""
    if method == "keep":
        return None
    folded = normalized(value)
    replace = transform(value, method)
    if replace == "***":
        return 0, len(value)
    visible = [i for i, ch in enumerate(value) if not INVISIBLE.match(ch)]
    if method == "phone_edges" and (phone := PHONE.fullmatch(folded)):
        start, end = phone.span(1)
        return visible[start], visible[end - 1] + 1
    if method == "email_domain" and "@" in folded:
        return 0, visible[folded.index("@")]
    if method == "last_four" and len(visible) > 4:
        return 0, visible[-4]
    return 0, len(value)


def _glyph_box(text, conv, start, end, w, h):
    rects = []
    for i in range(start, end):
        char = chr(raw_pdf.FPDFText_GetUnicode(text, i) or 32)
        if char.isspace() or INVISIBLE.match(char):
            continue
        x, y, xx, yy = text.get_charbox(i)
        if xx <= x or yy <= y:
            continue
        a, b = conv.to_bitmap(x, y)
        c, d = conv.to_bitmap(xx, yy)
        rects.append((min(a, c), min(b, d), max(a, c), max(b, d)))
    if not rects:
        raise InputError("检测到敏感文字，但无法可靠定位其坐标。请检查原页或重新导出。")
    box = (
        max(0, min(r[0] for r in rects) - 2),
        max(0, min(r[1] for r in rects) - 2),
        min(w, max(r[2] for r in rects) + 3),
        min(h, max(r[3] for r in rects) + 3),
    )
    if box[0] >= box[2] or box[1] >= box[3]:
        raise InputError("PDF 敏感文字位于可见区域以外，请重新导出。")
    return box


def _render(page, info, rules):
    with closing(page.render(scale=info.scale, draw_annots=False)) as bitmap:
        conv = bitmap.get_posconv(page)
        rgb = bitmap.to_pil().convert("RGB")
        areas = []
        if info.hits:
            with closing(page.get_textpage()) as text:
                for hit in info.hits:
                    raw = info.text[hit.start : hit.end]
                    extent = _extent(
                        raw, "redact" if hit.fixed is not None else rule_for(hit.field, rules)
                    )
                    if not extent:
                        continue
                    start, end = extent
                    box = _glyph_box(text, conv, hit.start + start, hit.start + end, *rgb.size)
                    rgb.paste((0, 0, 0), box)
                    areas.append(box)
    return rgb, areas


def _append(target, info, rgb):
    with closing(target.new_page(info.width, info.height)) as page:
        image = pdfium.PdfImage.new(target)
        bitmap = pdfium.PdfBitmap.from_pil(rgb)
        image.set_bitmap(bitmap)
        image.set_matrix(pdfium.PdfMatrix(info.width, 0, 0, info.height, 0, 0))
        page.insert_obj(image)
        page.gen_content()


class PdfDocument:
    def __init__(self, data):
        self.data = data
        self.pages = []
        self.counts = Counter()
        self.visual = {}
        self.stripped = {}
        total_pixels = total_chars = 0
        with _open(data) as pdf:
            if not 1 <= len(pdf) <= MAX_PAGES:
                raise InputError(f"单个 PDF 支持 1 至 {MAX_PAGES} 页，请拆分后处理。")
            if pdf.get_formtype():
                raise InputError("PDF 包含交互表单。请先打印为普通 PDF，以免丢失表单内容。")
            if pdf.count_attachments():
                self.stripped["附件"] = pdf.count_attachments()
            for i in range(len(pdf)):
                checkpoint()
                with closing(pdf[i]) as page:
                    info = _page_data(page)
                    total_pixels += math.ceil(info.width * info.scale) * math.ceil(
                        info.height * info.scale
                    )
                    total_chars += len(info.text)
                    if total_pixels > MAX_RENDER_PIXELS or total_chars > 500000:
                        raise InputError("PDF 渲染总量超过本机处理上限，请分成几个文件。")
                    self.pages.append(info)
        self.rows = len(self.pages)
        self.structure = {"pages": self.rows, "scan_pages": sum(p.raster for p in self.pages)}

    def bind(self, rules, knowledge=(), terms=EMPTY):
        self.terms = terms
        self.private_hits = Counter()
        detector = TextDetector(rules, knowledge, terms)
        self.counts.clear()
        for page in self.pages:
            page.hits = detector.recognize(None, page.text)
            self.counts.update(h.field for h in page.hits if h.fixed is None)
            self.private_hits.update(h.field for h in page.hits if h.fixed is not None)
        return self

    def fields(self):
        return dict(self.counts)

    def summary(self):
        return {
            "fields": self.fields(),
            "private_hits": dict(self.private_hits),
            "rows": self.rows,
            "structure": self.structure,
            "removed": self.stripped,
            "flattened": True,
        }

    def scan(self, number):
        if not 1 <= number <= self.rows:
            raise InputError("请选择文档内有效的页码。")
        info = self.pages[number - 1]
        counts = Counter(kind_of(hit.field) for hit in info.hits)
        if info.raster and number not in self.visual:
            with (
                _open(self.data) as pdf,
                closing(pdf[number - 1]) as page,
                closing(page.render(scale=info.scale, draw_annots=False)) as bitmap,
            ):
                bgr = np.array(bitmap.to_pil().convert("RGB"))[:, :, ::-1].copy()
            boxes = media.detect(bgr, True, True, license_plates=True, terms=self.terms)
            self.visual[number] = dict(
                Counter(label for *_, tag in boxes for label in (tag.split("|")[1:] or [tag]))
            )
        return {
            "page": number,
            "text_hits": dict(counts),
            "visual_hits": self.visual.get(number, {}),
        }

    def make(self, rules, progress):
        if missing_fields(self, rules):
            raise InputError("请先补齐 PDF 的字段规则。")
        self.image_hits = Counter()
        self.page_checks = []
        self.changed = self.preserved = 0
        self.locations = []
        checkpoint()
        # Store compressed intermediates so the PDF lock is not held while OCR runs.
        encoded = []
        for index, info in enumerate(self.pages):
            checkpoint()
            progress(f"正在处理 PDF 第 {index + 1}/{self.rows} 页")
            with _open(self.data) as src, closing(src[index]) as page:
                rgb, areas = _render(page, info, rules)
            self.changed += len(areas)
            self.preserved += len(info.hits) - len(areas)
            packet = io.BytesIO()
            rgb.save(packet, format="PNG", compress_level=1)
            data = packet.getvalue()
            if info.raster:
                data, report = picture_copy(data, self.terms)
                self.image_hits.update(report["hits"])
                rgb = Image.open(io.BytesIO(data)).convert("RGB")
            self.page_checks.append((hashlib.sha256(rgb.tobytes()).digest(), areas))
            if info.hits or info.raster:
                self.locations.append(
                    {
                        "where": f"第 {index + 1} 页",
                        "methods": [
                            "private" if h.fixed is not None else rule_for(h.field, rules)
                            for h in info.hits[:8]
                        ],
                        "scanned": info.raster,
                    }
                )
            encoded.append(data)
            if sum(map(len, encoded)) > MAX_CONTENT:
                raise InputError("PDF 副本过大，请分拆后处理。")
        buf = io.BytesIO()
        with PDF_LOCK, pdfium.PdfDocument.new() as out:
            for info, data in zip(self.pages, encoded, strict=True):
                checkpoint()
                with Image.open(io.BytesIO(data)) as image:
                    _append(out, info, image.convert("RGB"))
            out.save(buf)
        if buf.tell() > MAX_CONTENT:
            raise InputError("PDF 副本过大，请分拆后处理。")
        value = buf.getvalue()
        self.candidate_digest = hashlib.sha256(value).digest()
        return value

    def verify(self, output, rules):
        if hashlib.sha256(output).digest() != self.candidate_digest or missing_fields(self, rules):
            return {"passed": False, "reason": "PDF 内容或规则发生变化。"}
        with _open(output) as pdf:
            if len(pdf) != self.rows or pdf.count_attachments() or pdf.get_formtype():
                return {"passed": False, "reason": "PDF 页数或附件状态异常。"}
            for i, (digest, areas) in enumerate(self.page_checks):
                checkpoint()
                with closing(pdf[i]) as page:
                    info = self.pages[i]
                    if any(
                        abs(a - b) > 0.02
                        for a, b in zip(page.get_size(), (info.width, info.height))
                    ):
                        raise InputError("PDF 页面尺寸与原文件不符。")
                    with closing(page.get_textpage()) as text:
                        if text.count_chars():
                            raise InputError("PDF 输出仍有可提取的文字层。")
                    objects = list(page.get_objects())
                    if len(objects) != 1 or objects[0].type != raw_pdf.FPDF_PAGEOBJ_IMAGE:
                        raise InputError("PDF 输出页面结构异常。")
                    # Copy pixels before the PDFium-owned bitmap and page are released.
                    bitmap = objects[0].get_bitmap()
                    frame = np.array(bitmap.to_pil().convert("RGB"), copy=True)
                    del bitmap
                    if hashlib.sha256(frame.tobytes()).digest() != digest:
                        raise InputError("PDF 写入的页面与已处理画面不同。")
                    for x, y, xx, yy in areas:
                        region = frame[y:yy, x:xx]
                        if not region.size or region.max() != 0:
                            raise InputError("PDF 遮挡区域未通过独立像素检查。")
        result = {
            "passed": bool(self.fields() or self.image_hits or self.private_hits),
            "rows": self.rows,
            "detected": self.fields(),
            "private_hits": dict(self.private_hits),
            "structure": self.structure,
            "changed": self.changed,
            "preserved": self.preserved,
            "image_hits": dict(self.image_hits),
            "removed": self.stripped,
            "flattened": True,
            "verified_pages": self.rows,
            "locations": self.locations,
        }
        if not result["passed"]:
            result["reason"] = (
                "没有检测到可核验的 PDF 目标。请确认扫描质量，或明确标注需要处理的内容。"
            )
        return result


def preview_page(path, number):
    with _open(path) as pdf:
        if not 1 <= number <= len(pdf):
            raise InputError("页码超出范围。")
        with closing(pdf[number - 1]) as page:
            scale = min(2.0, 1700 / max(page.get_size()))
            with closing(page.render(scale=scale, draw_annots=False)) as bmp:
                buf = io.BytesIO()
                bmp.to_pil().save(buf, format="PNG")
    return buf.getvalue()
