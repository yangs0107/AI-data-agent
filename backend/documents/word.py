"""Rebuild DOCX stories from visible text and cleaned images, never from the source ZIP."""

from dataclasses import dataclass
from io import BytesIO
from zipfile import ZipFile

from docx import Document
from docx.enum.text import WD_BREAK
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph
from docx.text.run import Run

from backend.agent.cancellation import checkpoint
from backend.documents.field_rules import InputError
from backend.documents.office_documents import OfficeDocument

STORIES = (
    ("header", "页眉"),
    ("first_page_header", "首页页眉"),
    ("even_page_header", "偶数页页眉"),
    ("footer", "页脚"),
    ("first_page_footer", "首页页脚"),
    ("even_page_footer", "偶数页页脚"),
)
SKIP = {qn("w:del"), qn("w:moveFrom"), qn("w:commentRangeStart"), qn("w:commentRangeEnd")}
WML = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
WRAPPERS = {qn("w:ins"), qn("w:moveTo"), qn("w:sdt"), qn("w:sdtContent"), qn("w:customXml")}
PROPERTIES = {
    "sectPr": {"pgSz", "pgMar", "titlePg", "type", "cols"},
    "tblPr": {"tblW", "jc", "tblLayout", "tblInd"},
    "trPr": {"trHeight", "tblHeader", "cantSplit", "gridBefore", "gridAfter"},
    "tcPr": {"tcW", "gridSpan", "vMerge", "vAlign", "shd"},
    "pPr": {"jc", "spacing", "ind", "pageBreakBefore", "keepNext", "keepLines", "bidi"},
}
SAFE_VALUES = {
    "center",
    "left",
    "right",
    "both",
    "distribute",
    "fixed",
    "auto",
    "pct",
    "dxa",
    "top",
    "bottom",
    "restart",
    "continue",
    "landscape",
    "portrait",
    "nextPage",
    "continuous",
    "oddPage",
    "evenPage",
    "true",
    "false",
    "clear",
    "atLeast",
    "exact",
    "nil",
    "single",
    "nextColumn",
}


def simple_property(tag, source):
    """Retain only document layout numbers and known Word enums, never arbitrary attributes."""
    prop = OxmlElement("w:" + tag)
    if source is None:
        return prop
    for key, value in source.attrib.items():
        if key.startswith(WML) and (
            value in SAFE_VALUES
            or value.lstrip("-").isdigit()
            or (
                key == qn("w:fill")
                and len(value) == 6
                and all(c in "0123456789ABCDEFabcdef" for c in value)
            )
        ):
            prop.set(key, value)
    return prop


def properties(name, src):
    out = OxmlElement("w:" + name)
    if src is not None:
        for element in src:
            tag = element.tag.split("}")[-1] if isinstance(element.tag, str) else ""
            if tag in PROPERTIES[name]:
                out.append(simple_property(tag, element))
    return out


def visible_nodes(node):
    for child in node:
        if child.tag in WRAPPERS:
            yield from visible_nodes(child)
        elif child.tag not in SKIP:
            yield child


@dataclass
class RunData:
    text: str
    source: object
    images: list
    page_breaks: int


class WordDocument(OfficeDocument):
    def read(self):
        with ZipFile(BytesIO(self.data)) as archive:
            names = archive.namelist()
            if any(
                n.startswith(
                    ("word/embeddings/", "word/charts/", "word/diagrams/", "word/altChunk")
                )
                for n in names
            ):
                raise InputError("Word 包含嵌入对象、图表或图示。请先导出为 PDF。")
            for part in ("word/footnotes.xml", "word/endnotes.xml"):
                if part in names:
                    from defusedxml.ElementTree import fromstring

                    if any(
                        (t.text or "").strip()
                        for t in fromstring(archive.read(part)).iter(qn("w:t"))
                    ):
                        raise InputError("Word 含有脚注或尾注，请先导出为 PDF 以保留这些内容。")
            if "word/comments.xml" in names:
                self.stripped["批注部件"] += 1
        self.word = Document(BytesIO(self.data))
        self.stories = []
        self.lines = {}
        self.extra_cells = []
        self.table_count = 0
        self._read_story(self.word._element.body, self.word.part, "正文")
        if len(self.word.sections) > 48:
            raise InputError("Word 分节超过 48 个，请拆分后再试。")
        for idx, section in enumerate(self.word.sections):
            for attr, label in STORIES:
                story = getattr(section, attr)
                if story.is_linked_to_previous:
                    continue
                self._read_story(story._element, story.part, f"节 {idx + 1} {label}")
                self.stories.append((idx, attr, story._element))
        self.structure = {
            "sections": len(self.word.sections),
            "stories": len(self.stories) + 1,
            "tables": self.table_count,
        }
        self.rows = len(self.slots)
        if not self.slots and not self.pictures:
            raise InputError("Word 中未找到可处理的文字或图片。")

    def _read_story(self, root, part, title):
        if root.xpath(".//w:txbxContent|.//w:pict|.//w:object|.//w:altChunk|.//m:oMath"):
            raise InputError("Word 含文本框、旧版图形、公式或嵌入对象。请导出为 PDF 后处理。")
        for tag, label in (
            ("hyperlink", "超链接"),
            ("del", "修订删除内容"),
            ("instrText", "动态域"),
        ):
            n = sum(1 for _ in root.iter(qn("w:" + tag)))
            if n:
                self.stripped[label] += n
        n = 0
        for p in root.iter(qn("w:p")):
            if any(a.tag in SKIP for a in p.iterancestors()):
                continue
            runs = []
            for node in p.iter(qn("w:r")):
                if any(a.tag in SKIP for a in node.iterancestors()):
                    continue
                if node.xpath("./w:rPr/w:vanish[not(@w:val='0') and not(@w:val='false')]"):
                    self.stripped["隐藏文本"] += 1
                    continue
                pictures = []
                for drawing in node.iter(qn("w:drawing")):
                    blips = list(drawing.iter(qn("a:blip")))
                    dims = list(drawing.iter(qn("wp:extent")))
                    if len(blips) != 1 or not blips[0].get(qn("r:embed")) or not dims:
                        raise InputError("Word 中存在外部链接图片或复杂图形，请先导出为 PDF。")
                    image = part.related_parts[blips[0].get(qn("r:embed"))].blob
                    pictures.append(
                        (self.picture(image), int(dims[0].get("cx")), int(dims[0].get("cy")))
                    )
                page_breaks = sum(
                    1 for br in node.iter(qn("w:br")) if br.get(qn("w:type")) == "page"
                )
                runs.append(RunData(node.text, Run(node, None), pictures, page_breaks))
            text = "".join(r.text for r in runs)
            slot = None
            if text:
                n += 1
                slot = self.slot(f"{title} · 段 {n}", text)
            self.lines[p] = (slot, runs)
        for table in root.iter(qn("w:tbl")):
            if any(a.tag in SKIP for a in table.iterancestors()):
                continue
            self.table_count += 1
            grid = []
            for row in visible_nodes(table):
                if row.tag != qn("w:tr"):
                    continue
                cols = {}
                index = 0
                for cell in visible_nodes(row):
                    if cell.tag != qn("w:tc"):
                        continue
                    entries = [
                        self.lines[p][0]
                        for p in visible_nodes(cell)
                        if p.tag == qn("w:p") and self.lines[p][0]
                    ]
                    if entries:
                        cols[index] = entries[0]
                        self.extra_cells.extend((entries[0], other) for other in entries[1:])
                    span = cell.find("w:tcPr/w:gridSpan", cell.nsmap)
                    index += int(span.get(qn("w:val"), 1)) if span is not None else 1
                if cols:
                    grid.append(cols)
            self.tables.append(grid)

    def _paragraph(self, src, parent, pictures):
        node = OxmlElement("w:p")
        p = Paragraph(node, parent)
        ppr = src.find(qn("w:pPr"))
        settings = properties("pPr", ppr)
        if ppr is not None:
            style = ppr.find(qn("w:pStyle"))
            if style is not None and style.get(qn("w:val")) in (
                "Title",
                "Subtitle",
                "Normal",
                "ListBullet",
                "ListNumber",
                *(f"Heading{i}" for i in range(1, 10)),
            ):
                name = OxmlElement("w:pStyle")
                name.set(qn("w:val"), style.get(qn("w:val")))
                settings.insert(0, name)
            section = ppr.find(qn("w:sectPr"))
            if section is not None:
                settings.append(properties("sectPr", section))
        node.append(settings)
        slot, runs = self.lines[src]
        replaced = bool(slot and slot.value != slot.output)
        wrote = False
        for data in runs:
            text = data.text
            if replaced and text:
                text = "" if wrote else slot.output
                wrote = True
            if text:
                run = p.add_run(text)
                r = data.source
                run.bold, run.italic = r.bold, r.italic
                run.font.size = r.font.size
                run.font.underline = r.font.underline
                if r.font.color.rgb:
                    run.font.color.rgb = r.font.color.rgb
            for index, width, height in data.images:
                p.add_run().add_picture(BytesIO(pictures[index]), width=width, height=height)
            for _ in range(data.page_breaks):
                p.add_run().add_break(WD_BREAK.PAGE)
        return node

    def _copy_story(self, src, target, parent, pictures):
        for node in visible_nodes(src):
            tag = node.tag
            if tag == qn("w:p"):
                target.append(self._paragraph(node, parent, pictures))
            elif tag in (qn("w:tbl"), qn("w:tr"), qn("w:tc")):
                name = tag.split("}")[-1]
                out = OxmlElement("w:" + name)
                prop_name = name + "Pr"
                props = properties(prop_name, node.find(qn("w:" + prop_name)))
                if name == "tbl":
                    style = OxmlElement("w:tblStyle")
                    style.set(qn("w:val"), "TableGrid")
                    props.insert(0, style)
                out.append(props)
                self._copy_story(node, out, parent, pictures)
                target.append(out)
            elif tag == qn("w:tblGrid"):
                grid = OxmlElement("w:tblGrid")
                for col in node.iter(qn("w:gridCol")):
                    grid.append(simple_property("gridCol", col))
                target.append(grid)
            elif tag == qn("w:sectPr"):
                target.append(properties("sectPr", node))

    def render(self, pictures):
        checkpoint()
        target = Document()
        target.core_properties.author = "隐墨"
        target.core_properties.last_modified_by = ""
        target.core_properties.comments = ""
        body = target._element.body
        body.clear()
        self._copy_story(self.word._element.body, body, target, pictures)
        target.settings.odd_and_even_pages_header_footer = (
            self.word.settings.odd_and_even_pages_header_footer
        )
        for section, attr, root in self.stories:
            story = getattr(target.sections[section], attr)
            story.is_linked_to_previous = False
            story._element.clear()
            self._copy_story(root, story._element, story, pictures)
        out = BytesIO()
        target.save(out)
        return out.getvalue()

    def preview(self, page=1, sheet=1):
        total = max(1, (len(self.slots) + 79) // 80)
        if not 1 <= page <= total:
            raise InputError("文档页码超出范围。")
        return {
            "type": "docx",
            "page": page,
            "total": total,
            "images": len(self.pictures),
            "paragraphs": [
                {"where": s.location, "text": s.value}
                for s in self.slots[(page - 1) * 80 : page * 80]
            ],
        }
