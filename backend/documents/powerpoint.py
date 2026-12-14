"""Rebuild editable PPTX files from text, drawings, tables and independently cleaned pictures."""

import io
from collections import Counter
from zipfile import ZipFile

from defusedxml.ElementTree import fromstring
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_CONNECTOR, MSO_SHAPE_TYPE
from pptx.enum.text import MSO_ANCHOR, MSO_AUTO_SIZE, PP_ALIGN
from pptx.opc.constants import RELATIONSHIP_TYPE as RT
from pptx.oxml.ns import qn
from pptx.util import Pt

from backend.media import media_redaction as media
from backend.agent.cancellation import checkpoint
from backend.documents.field_rules import InputError, kind_of, rule_for
from backend.documents.text_detection import Span, spans
from backend.rules.term_dictionary import EMPTY
from backend.documents.office_documents import OfficeDocument

MAX_SLIDES = 150
MAX_SHAPES = 6000
ANCHORS = {MSO_ANCHOR.TOP: "start", MSO_ANCHOR.MIDDLE: "center", MSO_ANCHOR.BOTTOM: "end"}
ALIGN = {PP_ALIGN.CENTER: "center", PP_ALIGN.RIGHT: "right", PP_ALIGN.JUSTIFY: "justify"}
FONTS = {
    "微软雅黑",
    "等线",
    "宋体",
    "黑体",
    "楷体",
    "Microsoft YaHei",
    "Aptos",
    "Arial",
    "Calibri",
    "Tahoma",
    "Times New Roman",
    "Segoe UI",
    "SimSun",
    "SimHei",
}
UNSUPPORTED = "演示文稿含有暂不支持的图表、音视频、嵌入对象或复杂图形。请导出为 PDF 后处理。"


def _color(node, theme, default=None):
    if node is None:
        return default
    for child in node:
        token = child.get("val", "")
        if child.tag == qn("a:schemeClr"):
            token = theme.get(token, "")
        elif child.tag != qn("a:srgbClr"):
            continue
        if len(token) == 6 and all(ch in "0123456789abcdefABCDEF" for ch in token):
            return token.upper()
    return default


def _read_theme(archive):
    theme = {"dk1": "1B2335", "lt1": "FFFFFF", "accent1": "41599F"}
    if "ppt/theme/theme1.xml" in archive.namelist():
        root = fromstring(archive.read("ppt/theme/theme1.xml"))
        palette = root.find(".//" + qn("a:clrScheme"))
        if palette is not None:
            for item in palette:
                if not len(item):
                    continue
                color = _color(item, {}) or item[0].get("lastClr")
                if (
                    color
                    and len(color) == 6
                    and all(ch in "0123456789abcdefABCDEF" for ch in color)
                ):
                    theme[item.tag.split("}")[-1]] = color.upper()
    theme.update(
        tx1=theme["dk1"],
        bg1=theme["lt1"],
        tx2=theme.get("dk2", "233053"),
        bg2=theme.get("lt2", "F1F3F9"),
    )
    return theme


def _contrast(bg):
    return (
        "FFFFFF"
        if sum(int(bg[n : n + 2], 16) * w for n, w in zip((0, 2, 4), (0.299, 0.587, 0.114))) < 140
        else "20263D"
    )


def _fill(element, theme, default=None):
    if element is None:
        return default
    if element.find(qn("a:noFill")) is not None:
        return None
    solid = element.find(qn("a:solidFill"))
    return _color(solid, theme, default)


def _apply_fill(fill, color):
    if color:
        fill.solid()
        fill.fore_color.rgb = RGBColor.from_string(color)
    else:
        fill.background()


def _font(paragraph, run, theme, default_color, default_size):
    src = run.font if run else paragraph.font
    main = paragraph.font
    size = (src.size or main.size or Pt(default_size)).pt
    name = src.name or main.name
    color_node = run._r.find(qn("a:rPr")) if run else None
    ppr = paragraph._p.find(qn("a:pPr"))
    def_color = _fill(ppr.find(qn("a:defRPr")) if ppr is not None else None, theme, default_color)
    return {
        "font": name if name in FONTS else "Microsoft YaHei",
        "size": min(400, max(1, round(size, 2))),
        "strong": bool(main.bold if src.bold is None else src.bold),
        "italic": bool(main.italic if src.italic is None else src.italic),
        "ink": _fill(color_node, theme, def_color) or default_color,
    }


def _apply_font(target, style):
    target.name = style["font"]
    target.size = Pt(style["size"])
    target.bold = style["strong"]
    target.italic = style["italic"]
    target.color.rgb = RGBColor.from_string(style["ink"])


def _write_frame(target, block):
    target.clear()
    target.word_wrap = block["wrap"]
    target.auto_size = MSO_AUTO_SIZE.NONE
    target.vertical_anchor = block["anchor"]
    for key, value in block["margins"].items():
        setattr(target, key, value)
    for i, paragraph in enumerate(block["paragraphs"]):
        out = target.add_paragraph() if i else target.paragraphs[0]
        out.level = paragraph["level"]
        out.alignment = paragraph["align"]
        if paragraph["before"] is not None:
            out.space_before = paragraph["before"]
        if paragraph["after"] is not None:
            out.space_after = paragraph["after"]
        _apply_font(out.font, paragraph["font"])
        cell = paragraph["slot"]
        if cell.value == cell.output and paragraph["runs"]:
            for text, style in paragraph["runs"]:
                item = out.add_run()
                item.text = text
                _apply_font(item.font, style)
        else:
            out.text = cell.output
            for run in out.runs:
                _apply_font(run.font, paragraph["font"])


def _preview_text(frame):
    return {
        "anchor": ANCHORS.get(frame["anchor"], "start"),
        "margins": frame["margins"],
        "wrap": frame["wrap"],
        "paragraphs": [
            {"text": p["slot"].value, "align": ALIGN.get(p["align"], "left"), **p["font"]}
            for p in frame["paragraphs"]
        ],
    }


class PresentationDocument(OfficeDocument):
    def read(self):
        self.frames = []
        self.extra_cells = []
        self.picture_slides = []
        self.measured = {}
        self.grid = []
        self.adjacent = []
        self.total_shapes = 0
        with ZipFile(io.BytesIO(self.data)) as archive:
            self.theme = _read_theme(archive)
            names = archive.namelist()
            for name in names:
                if name.startswith("ppt/notesSlides/notesSlide") and name.endswith(".xml"):
                    self.stripped["演讲者备注"] += 1
                if name.startswith(("ppt/comments/", "ppt/threadedComments/")) and name.endswith(
                    ".xml"
                ):
                    self.stripped["批注"] += 1
            if any(
                n.startswith(("ppt/embeddings/", "ppt/diagrams/", "ppt/charts/")) for n in names
            ):
                raise InputError(UNSUPPORTED)
        source = Presentation(io.BytesIO(self.data))
        self.width, self.height = int(source.slide_width), int(source.slide_height)
        if not 1 <= len(source.slides) <= MAX_SLIDES:
            raise InputError("演示文稿需有 1 至 150 张幻灯片，请拆分后上传。")
        if not all(914400 <= n <= 51206400 for n in (self.width, self.height)):
            raise InputError("请将幻灯片另存为标准页面尺寸。")
        for number, slide in enumerate(source.slides, 1):
            checkpoint()
            root = slide._element
            if root.xpath(".//p:oleObj|.//a:videoFile|.//a:audioFile|.//a:blip[@r:link]"):
                raise InputError(UNSUPPORTED)
            if root.xpath(".//p:timing|.//p:transition"):
                self.stripped["动画或切换"] += 1
            self.stripped["超链接"] += len(root.xpath(".//a:hlinkClick|.//a:hlinkHover"))
            background = root.find("./" + qn("p:cSld") + "/" + qn("p:bg") + "/" + qn("p:bgPr"))
            fill = _fill(background, self.theme, "FFFFFF") or "FFFFFF"
            frame = {
                "number": number,
                "hidden": root.get("show", "1") in ("0", "false"),
                "background": fill,
                "items": [],
            }
            self.frames.append(frame)
            if background is not None:
                image = background.find(".//" + qn("a:blip"))
                if image is not None:
                    part = slide.part.related_part(image.get(qn("r:embed")))
                    self._picture(frame, part.blob, (0, 0, self.width, self.height), False, 0)
            self._read_shapes(frame, slide.shapes, (0, 0, 1, 1), 0, False)
            self._inline_labels(frame)
        self.stripped = Counter({k: v for k, v in self.stripped.items() if v})
        items = [item for frame in self.frames for item in frame["items"]]
        self.rows = len(self.frames)
        self.structure = {
            "slides": self.rows,
            "hidden_slides": sum(f["hidden"] for f in self.frames),
            "text_boxes": sum(it["kind"] == "text" for it in items),
            "tables": sum(it["kind"] == "table" for it in items),
            "shapes": len(items),
            "hidden_shapes": sum(it["hidden"] for it in items),
        }
        self.layout_signature = (
            self.width,
            self.height,
            tuple(
                (
                    f["hidden"],
                    tuple(
                        (it["kind"], it["box"], it["hidden"], it["rotation"]) for it in f["items"]
                    ),
                )
                for f in self.frames
            ),
            self.grid,
        )

    def _picture(self, frame, data, box, hidden, rotation, crop=(0, 0, 0, 0)):
        index = self.picture(data)
        self.picture_slides.append(frame["number"])
        frame["items"].append(
            {
                "kind": "picture",
                "picture": index,
                "box": box,
                "hidden": hidden,
                "rotation": rotation,
                "crop": crop,
            }
        )

    def _frame(self, text, location, color, size):
        paragraphs = []
        for i, p in enumerate(text.paragraphs, 1):
            slot = self.slot(f"{location} · 段 {i}", p.text)
            runs = [(r.text, _font(p, r, self.theme, color, size)) for r in p.runs]
            if "".join(value for value, _ in runs) != p.text:
                runs = []
            style = next((style for value, style in runs if value.strip()), None) or _font(
                p, None, self.theme, color, size
            )
            paragraphs.append(
                {
                    "slot": slot,
                    "align": p.alignment or PP_ALIGN.LEFT,
                    "font": style,
                    "level": p.level,
                    "before": p.space_before,
                    "after": p.space_after,
                    "runs": runs,
                }
            )
        return {
            "paragraphs": paragraphs,
            "wrap": text.word_wrap is not False,
            "anchor": text.vertical_anchor or MSO_ANCHOR.TOP,
            "margins": {
                k: getattr(text, k)
                for k in ("margin_top", "margin_left", "margin_right", "margin_bottom")
                if getattr(text, k) is not None
            },
        }

    def _table(self, shape, location, base):
        tbl = shape.table
        rows, cols = len(tbl.rows), len(tbl.columns)
        if rows * cols > 120000:
            raise InputError("幻灯片表格过大，请拆分后上传。")
        widths = [c.width for c in tbl.columns]
        heights = [r.height for r in tbl.rows]
        cells = []
        detected = []
        for i, row in enumerate(tbl.rows):
            checkpoint()
            line = {}
            for j, cell in enumerate(row.cells):
                if cell.is_spanned:
                    continue
                fill = _fill(
                    cell._tc.find(qn("a:tcPr")), self.theme, "E9E4F8" if i == 0 else "FFFFFF"
                )
                text = self._frame(
                    cell.text_frame,
                    f"{location} · 行 {i + 1} 列 {j + 1}",
                    _contrast(fill or "FFFFFF"),
                    14,
                )
                group = [p["slot"] for p in text["paragraphs"]]
                if group:
                    line[j] = group[0]
                    self.extra_cells.extend((group[0], extra) for extra in group[1:])
                cells.append(
                    dict(
                        row=i,
                        column=j,
                        rows=cell.span_height,
                        columns=cell.span_width,
                        fill=fill,
                        text=text,
                    )
                )
            detected.append(line)
        self.grid.append(
            (rows, cols, [(c["row"], c["column"], c["rows"], c["columns"]) for c in cells])
        )
        self.tables.append(detected)
        return base | dict(kind="table", widths=widths, heights=heights, cells=cells)

    def _read_shapes(self, frame, source, transform, depth, parent_hidden):
        if depth > 12:
            raise InputError("幻灯片组合层级过多，请取消部分分组。")
        left, top, sx, sy = transform
        for shape in source:
            self.total_shapes += 1
            if self.total_shapes > MAX_SHAPES:
                raise InputError("幻灯片对象过多，请拆分后处理。")
            checkpoint()
            node = shape._element
            kind = shape.shape_type
            if kind in (MSO_SHAPE_TYPE.MEDIA, MSO_SHAPE_TYPE.LINKED_PICTURE) or shape.has_chart:
                raise InputError(UNSUPPORTED)
            if None in (shape.left, shape.top, shape.width, shape.height):
                if shape.is_placeholder and not getattr(shape, "text", ""):
                    continue
                raise InputError("有对象缺少位置信息，请重新保存演示文稿。")
            box = (
                round(left + shape.left * sx),
                round(top + shape.top * sy),
                round(shape.width * sx),
                round(shape.height * sy),
            )
            flags = node.xpath("./*/p:cNvPr")
            hidden = parent_hidden or bool(flags and flags[0].get("hidden", "0") in ("1", "true"))
            rotation = round(shape.rotation, 3)
            if kind == MSO_SHAPE_TYPE.GROUP:
                xf = node.grpSpPr.xfrm
                if (
                    rotation
                    or xf is None
                    or xf.get("flipH") == "1"
                    or xf.get("flipV") == "1"
                    or not xf.chExt.cx
                    or not xf.chExt.cy
                ):
                    raise InputError("请先取消旋转或翻转的组合，或者将演示文稿导出为 PDF。")
                gx = box[2] / xf.chExt.cx
                gy = box[3] / xf.chExt.cy
                self._read_shapes(
                    frame,
                    shape.shapes,
                    (box[0] - xf.chOff.x * gx, box[1] - xf.chOff.y * gy, gx, gy),
                    depth + 1,
                    hidden,
                )
                continue
            base = dict(box=box, hidden=hidden, rotation=rotation)
            loc = f"幻灯片 {frame['number']} · 对象 {len(frame['items']) + 1}"
            if node.tag == qn("p:pic"):
                if flags and (
                    flags[0].get("title") or flags[0].get("descr") not in (None, "", "image.png")
                ):
                    self.stripped["图片替代文本"] += 1
                crop = tuple(
                    float(getattr(shape, "crop_" + k)) for k in ("left", "top", "right", "bottom")
                )
                self._picture(frame, shape.image.blob, box, hidden, rotation, crop)
                continue
            if node.xpath(".//a:blip"):
                raise InputError("请把图形填充中的图片改为普通图片，或另存为 PDF。")
            if shape.has_table:
                item = self._table(shape, loc, base)
            elif kind == MSO_SHAPE_TYPE.LINE:
                xfrm = node.find(".//" + qn("a:xfrm"))
                item = base | dict(
                    kind="line", reverse=bool(xfrm is not None and xfrm.get("flipV") == "1")
                )
            elif shape.has_text_frame:
                sppr = node.find(qn("p:spPr"))
                fill = _fill(sppr, self.theme)
                auto = shape.auto_shape_type if kind == MSO_SHAPE_TYPE.AUTO_SHAPE else None
                size = 30 if shape.is_placeholder and shape.placeholder_format.idx == 0 else 18
                text = self._frame(
                    shape.text_frame, loc, _contrast(fill or frame["background"]), size
                )
                item = base | dict(kind="text", text=text, fill=fill, auto=auto)
            else:
                raise InputError(UNSUPPORTED)
            frame["items"].append(item)

    def _inline_labels(self, frame):
        # Side-by-side text boxes on a form often hold a label and its value separately.
        singles = [
            it
            for it in frame["items"]
            if it["kind"] == "text"
            and len(it["text"]["paragraphs"]) == 1
            and it["text"]["paragraphs"][0]["slot"].value.strip()
        ]
        cells = []
        for it in sorted(singles, key=lambda obj: (obj["box"][1], obj["box"][0])):
            x, y, w, h = it["box"]
            if cells and abs(cells[0][1] - y) > min(h, cells[0][2]) * 0.35:
                self._group_row(cells)
                cells = []
            cells.append((x, y, h, it["text"]["paragraphs"][0]["slot"], w))
        self._group_row(cells)

    def _group_row(self, cells):
        if len(cells) > 1:
            cells.sort(key=lambda c: c[0])
            self.tables.append([{i: c[3] for i, c in enumerate(cells)}])
            group = []
            for cell in cells:
                if group:
                    prev = group[-1]
                    distance = cell[0] - prev[0] - prev[4]
                    if not -min(cell[4], prev[4]) * 0.1 <= distance <= min(cell[2], prev[2]):
                        if len(group) > 1:
                            self.adjacent.append([c[3] for c in group])
                        group = []
                group.append(cell)
            if len(group) > 1:
                self.adjacent.append([c[3] for c in group])

    def bind(self, rules, knowledge=(), terms=EMPTY):
        super().bind(rules, knowledge, terms)
        self.measured.clear()
        self.fragment_ids = set()
        self.shared = []
        for cells in self.adjacent:
            checkpoint()
            raw = "".join(cell.value for cell in cells)
            starts = [0]
            for cell in cells:
                starts.append(starts[-1] + len(cell.value))
            joined = spans(raw)
            joined.extend(Span(*m) for m in self.terms.matches(raw))
            chosen = []
            for hit in sorted(joined, key=lambda h: (h.start, -h.end)):
                if not any(hit.start < x < hit.end for x in starts[1:-1]):
                    continue
                if kind_of(hit.field) == "reference":
                    continue
                if chosen and chosen[-1].end > hit.start:
                    old = chosen.pop()
                    chosen.append(Span(old.start, max(old.end, hit.end), hit.field, "***"))
                else:
                    chosen.append(hit)
            for hit in chosen:
                indices = [
                    i
                    for i in range(len(cells))
                    if starts[i + 1] > hit.start and starts[i] < hit.end
                ]
                raw_value = raw[hit.start : hit.end]
                replacement = hit.replacement(raw_value, rules)
                method = rule_for(hit.field, rules)
                for i in indices:
                    cell = cells[i]
                    a, b = max(0, hit.start - starts[i]), min(len(cell.value), hit.end - starts[i])
                    other = []
                    for old in cell.hits:
                        if old.end <= a or old.start >= b:
                            other.append(old)
                        elif old.start < a or old.end > b or kind_of(old.field) == "reference":
                            raise InputError(
                                "相邻文本框存在交叠的识别范围，请将完整编号合并到一个文本框。"
                            )
                    offset = starts[i] + a - hit.start
                    if len(raw_value) == len(replacement):
                        part = replacement[offset : offset + b - a]
                    elif (
                        method == "email_domain"
                        and replacement.startswith("***@")
                        and "@" in raw_value
                    ):
                        part = ("***" if offset == 0 else "") + raw_value[
                            max(offset, raw_value.index("@")) : offset + b - a
                        ]
                    else:
                        part = replacement if offset == 0 else ""
                    projected = Span(a, b, hit.field, part)
                    self.fragment_ids.add(id(projected))
                    cell.hits = sorted([*other, projected], key=lambda p: p.start)
                self.shared.append((cells, hit))
        if self.shared:
            self._fields = Counter()
            self.private_hits = Counter()
            for _, hit in self._logical_hits():
                (self._fields if hit.fixed is None else self.private_hits)[hit.field] += 1
        return self

    def _logical_hits(self):
        for slot in self.slots:
            for hit in slot.hits:
                if id(hit) not in self.fragment_ids:
                    yield slot, hit
        for cells, hit in self.shared:
            yield cells[0], hit

    def verify_joined(self, other):
        if not self.shared:
            return True
        actual = {id(a): b.value for a, b in zip(self.slots, other.slots, strict=True)}
        for cells, _ in self.shared:
            joined = "".join(actual[id(c)] for c in cells)
            if any(kind_of(p.field) != "reference" for p in spans(joined)) or self.terms.contains(
                joined
            ):
                return False
        return True

    def render(self, pictures):
        out = Presentation()
        out.slide_width = self.width
        out.slide_height = self.height
        out.core_properties.title = "脱敏演示文稿"
        out.core_properties.author = "隐墨"
        out.core_properties.last_modified_by = "隐墨"
        rels = out.part.package._rels
        for rid in [rel.rId for rel in rels.values() if rel.reltype == RT.THUMBNAIL]:
            rels.pop(rid)
        for frame in self.frames:
            checkpoint()
            slide = out.slides.add_slide(out.slide_layouts[6])
            if frame["hidden"]:
                slide._element.set("show", "0")
            _apply_fill(slide.background.fill, frame["background"])
            for item in frame["items"]:
                x, y, w, h = item["box"]
                if item["kind"] == "picture":
                    shape = slide.shapes.add_picture(
                        io.BytesIO(pictures[item["picture"]]), x, y, w, h
                    )
                    for key, value in zip(("left", "top", "right", "bottom"), item["crop"]):
                        setattr(shape, "crop_" + key, value)
                elif item["kind"] == "table":
                    shape = slide.shapes.add_table(
                        len(item["heights"]), len(item["widths"]), x, y, w, h
                    )
                    table = shape.table
                    for col, width in zip(table.columns, item["widths"]):
                        col.width = width
                    for row, height in zip(table.rows, item["heights"]):
                        row.height = height
                    shape.width, shape.height = w, h
                    for cell in item["cells"]:
                        a, b = cell["row"], cell["column"]
                        output = table.cell(a, b)
                        if cell["rows"] > 1 or cell["columns"] > 1:
                            output.merge(table.cell(a + cell["rows"] - 1, b + cell["columns"] - 1))
                        _apply_fill(output.fill, cell["fill"])
                        _write_frame(output.text_frame, cell["text"])
                elif item["kind"] == "line":
                    y0, y1 = (y + h, y) if item["reverse"] else (y, y + h)
                    shape = slide.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, x, y0, x + w, y1)
                else:
                    shape = (
                        slide.shapes.add_shape(item["auto"], x, y, w, h)
                        if item["auto"]
                        else slide.shapes.add_textbox(x, y, w, h)
                    )
                    _apply_fill(shape.fill, item["fill"])
                    shape.line.fill.background()
                    _write_frame(shape.text_frame, item["text"])
                if item["rotation"]:
                    shape.rotation = item["rotation"]
                if item["hidden"]:
                    shape._element.xpath("./*/p:cNvPr")[0].set("hidden", "1")
        data = io.BytesIO()
        out.save(data)
        return data.getvalue()

    def scan(self, number):
        if not 1 <= number <= self.rows:
            raise InputError("请选择文档内实际存在的幻灯片页码。")
        if number not in self.measured:
            prefix = f"幻灯片 {number} · "
            text = Counter(
                kind_of(h.field) if h.fixed is None else h.field
                for s, h in self._logical_hits()
                if s.location.startswith(prefix)
            )
            images = Counter()
            for index, slide_no in enumerate(self.picture_slides):
                if slide_no != number:
                    continue
                checkpoint()
                frame = media.photo(io.BytesIO(self.pictures[index]))
                boxes = media.detect(frame, True, True, license_plates=True, terms=self.terms)
                images.update(label for *_, tag in boxes for label in (tag.split("|")[1:] or [tag]))
            self.measured[number] = {
                "slide": number,
                "hidden": self.frames[number - 1]["hidden"],
                "text_hits": dict(text),
                "visual_hits": dict(images),
            }
        return self.measured[number]

    def preview(self, page=1, sheet=1):
        if not 1 <= page <= self.rows:
            raise InputError("预览页码超出范围。")
        frame = self.frames[page - 1]
        items = []
        for raw in frame["items"]:
            item = {key: raw[key] for key in ("box", "hidden", "rotation", "kind")}
            if raw["kind"] == "picture":
                item.update(picture=raw["picture"] + 1, crop=raw["crop"])
            elif raw["kind"] == "text":
                item.update(fill=raw["fill"], text=_preview_text(raw["text"]))
            elif raw["kind"] == "table":
                item.update(
                    widths=raw["widths"],
                    heights=raw["heights"],
                    cells=[cell | {"text": _preview_text(cell["text"])} for cell in raw["cells"]],
                )
            else:
                item["reverse"] = raw["reverse"]
            items.append(item)
        return {
            "type": "pptx",
            "page": page,
            "total": self.rows,
            "width": self.width,
            "height": self.height,
            "background": frame["background"],
            "hidden": frame["hidden"],
            "items": items,
        }
