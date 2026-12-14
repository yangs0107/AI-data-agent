"""Build synthetic multi-sheet, multi-story and mixed digital/scanned examples."""

import ctypes
import io
from pathlib import Path

import pypdfium2 as pdf
import pypdfium2.raw as raw
from docx import Document
from docx.shared import Inches, Pt, RGBColor
from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "fixtures"


def workbook():
    book = Workbook()
    book.properties.creator = "企业样例 · 仅含合成数据"
    sheet = book.active
    sheet.title = "售后回访"
    sheet.merge_cells("A1:E1")
    sheet["A1"] = "售后回访清单    /    合成样例"
    sheet["A1"].font = Font(name="Microsoft YaHei", bold=True, color="FFFFFF", size=16)
    sheet["A1"].fill = PatternFill("solid", fgColor="342462")
    sheet.row_dimensions[1].height = 42
    sheet.append(["工单号", "客户姓名", "手机号", "邮箱", "车架号"])
    for i in range(1, 9):
        sheet.append(
            [
                str(13900001110 + i),
                f"测试员{chr(64 + i)}",
                str(13800000000 + i),
                f"demo{i}@example.test",
                f"LSVAB12345678{i:04d}",
            ]
        )
    sheet["C3"].comment = Comment("合成回访号码 13800000001", "试用团队")
    sheet["D3"].hyperlink = "mailto:demo1@example.test"
    sheet.oddFooter.center.text = "内部联系人合成样例：13800000001"
    for col, width in enumerate((21, 17, 22, 31, 31), 1):
        sheet.column_dimensions[get_column_letter(col)].width = width
    sheet.freeze_panes = "B3"
    extra = book.create_sheet("备用联系记录")
    extra.append(["工单号", "手机号码", "详细地址"])
    extra.append(["WO-875", "13800000009", "样例市测试区模拟路一号"])
    extra.sheet_state = "hidden"
    for col, width in enumerate((18, 21, 36), 1):
        extra.column_dimensions[get_column_letter(col)].width = width
    for tab, head in ((sheet, 2), (extra, 1)):
        for row in tab.iter_rows(min_row=head):
            for cell in row:
                cell.alignment = Alignment(horizontal="left", vertical="center", indent=1)
                cell.font = Font(
                    name="Microsoft YaHei",
                    size=11,
                    bold=cell.row == head,
                    color="4A328C" if cell.row == head else "20263D",
                )
                cell.fill = PatternFill(
                    "solid",
                    fgColor="EDE7FF"
                    if cell.row == head
                    else "F6F7FC"
                    if cell.row % 2 == 0
                    else "FFFFFF",
                )
                tab.row_dimensions[cell.row].height = 26
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def word():
    doc = Document()
    doc.core_properties.author = "合成案例"
    section = doc.sections[0]
    section.header.paragraphs[0].text = "服务中心 · 内部联系邮箱：desk@example.test"
    section.footer.paragraphs[0].text = "座机：021-55550000"
    heading = doc.add_heading("维修记录与联络信息", 0)
    heading.runs[0].font.color.rgb = RGBColor.from_string("392868")
    doc.add_paragraph("仅用于演示，全部采用合成数据。")
    doc.add_paragraph("工单号：13900001111")
    p = doc.add_paragraph("手机号：138")
    p.add_run("0000").bold = True
    p.add_run("0001")
    doc.add_comment(p.runs[0], text="合成测试批注 13800000001", author="试用团队")
    table = doc.add_table(rows=2, cols=3)
    table.style = "Table Grid"
    for row, values in zip(
        table.rows,
        [["联系人", "电子邮箱", "车牌号"], ["测试员甲", "test@example.test", "沪A12345"]],
    ):
        for cell, value in zip(row.cells, values):
            cell.text = value
    doc.add_heading("现场联络卡", level=2)
    doc.add_picture(str(FIX / "contact-card.png"), width=Inches(4))
    doc.styles["Normal"].font.size = Pt(11)
    buffer = io.BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


def _text(doc, page, x, y, size, value, color):
    obj = raw.FPDFPageObj_NewTextObj(doc, b"Helvetica", size)
    string = ctypes.create_string_buffer(value.encode("utf-16-le") + b"\x00\x00")
    if not raw.FPDFText_SetText(obj, ctypes.cast(string, ctypes.POINTER(ctypes.c_ushort))):
        raise ValueError("样例文字写入失败")
    raw.FPDFPageObj_SetFillColor(obj, *color, 255)
    raw.FPDFPageObj_Transform(obj, 1, 0, 0, 1, x, y)
    raw.FPDFPage_InsertObject(page, obj)


def mixed_pdf():
    with pdf.PdfDocument.new() as doc:
        page = doc.new_page(480, 305)
        ink = (41, 38, 66)
        accent = (101, 68, 187)
        _text(doc, page, 32, 266, 11, "SERVICE DESK   /   SAMPLE DATA", accent)
        _text(doc, page, 32, 223, 28, "Field service record", ink)
        for i, line in enumerate(
            ["Phone: 13800000001", "Email: lin@example.test", "Ticket ID: 13900001111"]
        ):
            _text(doc, page, 32, 171 - i * 38, 16, line, ink)
        _text(doc, page, 32, 34, 11, "Page 2 includes the scanned contact card.", accent)
        page.gen_content()
        page.close()
        page = doc.new_page(480, 270)
        image = pdf.PdfImage.new(doc)
        with Image.open(FIX / "contact-card.png") as card:
            bitmap = pdf.PdfBitmap.from_pil(card.convert("RGB"))
            image.set_bitmap(bitmap)
            image.set_matrix(pdf.PdfMatrix(480, 0, 0, 270, 0, 0))
            page.insert_obj(image)
            page.gen_content()
        page.close()
        buf = io.BytesIO()
        doc.save(buf)
        return buf.getvalue()


if __name__ == "__main__":
    for name, build in (
        ("service-contacts.xlsx", workbook),
        ("service-record.docx", word),
        ("service-record.pdf", mixed_pdf),
    ):
        path = FIX / name
        path.write_bytes(build())
        print(name, path.stat().st_size)
