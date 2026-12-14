"""Static Excel deliveries reconstructed from values, never by copying the source archive."""

from copy import copy
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from io import BytesIO
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.cell import MergedCell
from openpyxl.drawing.image import Image as SheetPicture
from openpyxl.styles import Font
from openpyxl.utils.cell import get_column_letter

from backend.agent.cancellation import checkpoint
from backend.documents.field_rules import InputError
from backend.documents.office_documents import MAX_CELLS, OfficeDocument
from backend.documents.text_detection import TextDetector
from backend.rules.term_dictionary import EMPTY


@dataclass
class Sheet:
    source: object
    title: str
    entries: list
    images: list


def _safe_title(name, index, titles):
    if TextDetector().prose(name):
        name = f"工作表 {index}"
    base = name
    n = 1
    while name.casefold() in titles:
        n += 1
        name = f"{base[:25]} ({n})"
    titles.add(name.casefold())
    return name


def _style(src, dst):
    if not src.has_style:
        return
    # Custom number-format literals may contain personal data. Copy visual attributes only.
    f = src.font
    dst.font = Font(
        name="Microsoft YaHei",
        size=f.sz,
        bold=f.b,
        italic=f.i,
        underline=f.u,
        strike=f.strike,
        color=copy(f.color),
        vertAlign=f.vertAlign,
    )
    dst.alignment = copy(src.alignment)
    dst.fill = copy(src.fill)
    dst.border = copy(src.border)
    value = dst.value
    if isinstance(value, (datetime, date, time, timedelta)):
        if isinstance(value, datetime):
            dst.number_format = "yyyy-mm-dd hh:mm:ss"
        elif isinstance(value, time):
            dst.number_format = "hh:mm:ss"
        elif isinstance(value, date):
            dst.number_format = "yyyy-mm-dd"
        else:
            dst.number_format = "[h]:mm:ss"
    elif isinstance(value, (int, float)) and src.number_format in (
        "0",
        "0.00",
        "#,##0",
        "#,##0.00",
        "0%",
        "0.00%",
        "@",
    ):
        dst.number_format = src.number_format


class WorkbookDocument(OfficeDocument):
    def bind(self, rules, knowledge=(), terms=EMPTY):
        super().bind(rules, knowledge, terms)
        if terms:
            titles = set()
            for i, sheet in enumerate(self.sheets, 1):
                if terms.contains(sheet.title):
                    sheet.title = f"工作表 {i}"
                    self.stripped["工作表名称"] += 1
                sheet.title = _safe_title(sheet.title, i, titles)
        return self

    def read(self):
        with ZipFile(BytesIO(self.data)) as archive:
            unsupported = (
                "xl/charts/",
                "xl/embeddings/",
                "xl/pivotTables/",
                "xl/diagrams/",
                "xl/chartsheets/",
            )
            if any(name.startswith(unsupported) for name in archive.namelist()):
                raise InputError("工作簿包含图表、嵌入对象或数据透视表。请另存为纯数据工作簿。")
        book = load_workbook(BytesIO(self.data), keep_links=False)
        if not 1 <= len(book.worksheets) <= 48:
            raise InputError("工作簿支持 1 至 48 张工作表。")
        cached = None
        self.sheets = []
        titles = set()
        hidden = 0
        for idx, source in enumerate(book.worksheets, 1):
            checkpoint()
            title = _safe_title(source.title, idx, titles)
            if title != source.title:
                self.stripped["工作表名称"] += 1
            if source.sheet_state != "visible":
                hidden += 1
            if (
                len(source._cells) > MAX_CELLS
                or source.max_row > 120000
                or source.max_column > 2048
            ):
                raise InputError("工作表的使用区域过大，请清理无内容的尾行尾列并拆分文件。")
            grid = {}
            entries = []
            # Sparse traversal avoids materializing every empty position in a formatted sheet.
            for pos, cell in sorted(source._cells.items()):
                if isinstance(cell, MergedCell):
                    continue
                if cell.comment:
                    self.stripped["批注"] += 1
                if cell.hyperlink:
                    self.stripped["超链接"] += 1
                value = cell.value
                if cell.data_type == "f":
                    if cached is None:
                        cached = load_workbook(BytesIO(self.data), data_only=True, keep_links=False)
                    value = cached.worksheets[idx - 1][cell.coordinate].value
                    if value is None:
                        raise InputError(
                            f"第 {idx} 张表 {cell.coordinate} 的公式没有已计算值。请先在 Excel 中重算保存，或粘贴为值。"
                        )
                    self.stripped["公式转值"] += 1
                if value is None or value == "":
                    continue
                if isinstance(value, float) and value.is_integer() and not cell.is_date:
                    value = int(value)
                # Excel cannot represent large numeric identifiers exactly.
                if isinstance(value, int) and abs(value) >= 10**15:
                    raise InputError(
                        f"第 {idx} 张表 {cell.coordinate} 的长数字存在精度风险。请从原数据以文本类型导入。"
                    )
                slot = self.slot(f"表 {idx} · {cell.coordinate}", value)
                grid.setdefault(pos[0], {})[pos[1]] = slot
                entries.append((cell, slot))
            self.rows += len(grid)
            self.tables.append(list(grid.values()))
            for section in (
                source.oddHeader,
                source.oddFooter,
                source.evenHeader,
                source.evenFooter,
                source.firstHeader,
                source.firstFooter,
            ):
                if any(piece.text for piece in (section.left, section.center, section.right)):
                    self.stripped["打印页眉页脚"] += 1
            images = []
            for picture in source._images:
                anchor = getattr(picture.anchor, "_from", None)
                if anchor is None:
                    raise InputError("该工作表包含无法定位的图片。请将图片设为单元格锚定后再上传。")
                ref = get_column_letter(anchor.col + 1) + str(anchor.row + 1)
                images.append((ref, self.picture(picture._data()), picture.width, picture.height))
            self.sheets.append(Sheet(source, title, entries, images))
        self.structure = {
            "sheets": len(self.sheets),
            "hidden_sheets": hidden,
            "merged_ranges": sum(len(s.source.merged_cells.ranges) for s in self.sheets),
        }
        if not self.slots and not self.pictures:
            raise InputError("工作簿中没有可处理的数据。")

    def render(self, pictures):
        result = Workbook()
        result.remove(result.active)
        result.properties.creator = "隐墨"
        for sheet in self.sheets:
            checkpoint()
            target = result.create_sheet(sheet.title)
            source = sheet.source
            target.sheet_state = source.sheet_state
            target.freeze_panes = source.freeze_panes
            for name, col in source.column_dimensions.items():
                dst = target.column_dimensions[name]
                dst.width, dst.hidden = col.width, col.hidden
                dst.min, dst.max = col.min, col.max
            for number, row in source.row_dimensions.items():
                dst = target.row_dimensions[number]
                dst.height, dst.hidden = row.height, row.hidden
            for src, slot in sheet.entries:
                dst = target[src.coordinate]
                dst.value = slot.output
                if isinstance(slot.output, str):
                    # Explicit text stays text even when it starts with '=' or resembles an error code.
                    dst.data_type = "s"
                _style(src, dst)
                if isinstance(slot.output, str) and "〔" in slot.output and "·" in slot.output:
                    col = target.column_dimensions[dst.column_letter]
                    col.width = max(col.width or 0, 36)
            for area in source.merged_cells.ranges:
                target.merge_cells(str(area))
            for ref, i, width, height in sheet.images:
                image = SheetPicture(BytesIO(pictures[i]))
                image.width, image.height = width, height
                target.add_image(image, ref)
        result.active = next(
            i for i, s in enumerate(self.sheets) if s.source.sheet_state == "visible"
        )
        out = BytesIO()
        result.save(out)
        return out.getvalue()

    def preview(self, page=1, sheet=1):
        if not 1 <= sheet <= len(self.sheets):
            raise InputError("工作表序号超出范围。")
        sheets = [
            {"title": s.title, "hidden": s.source.sheet_state != "visible"} for s in self.sheets
        ]
        entries = self.sheets[sheet - 1].entries
        pages = max(1, (len(entries) + 399) // 400)
        if not 1 <= page <= pages:
            raise InputError("工作表页码超出范围。")
        rows = {}
        columns = set()
        for cell, slot in entries[(page - 1) * 400 : page * 400]:
            columns.add(cell.column)
            rows.setdefault(cell.row, {})[get_column_letter(cell.column)] = str(slot.value)
        return {
            "type": "xlsx",
            "sheets": sheets,
            "sheet": sheet,
            "page": page,
            "total": pages,
            "columns": [get_column_letter(n) for n in sorted(columns)],
            "rows": [{"index": i, "values": values} for i, values in rows.items()],
            "images": len(self.pictures),
        }
