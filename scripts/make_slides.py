"""Synthetic presentation with split text runs, a table, an embedded card and a hidden page."""

from pathlib import Path
from pptx import Presentation
from pptx.util import Inches, Pt
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.dml.color import RGBColor
from pptx.opc.constants import RELATIONSHIP_TYPE as RT

BASE = Path(__file__).resolve().parents[1]
FIX = BASE / "fixtures"
DARK = "252045"
VIOLET = "6948C7"
LIGHT = "F3F0FB"
MINT = "C9F3D9"
WHITE = "FFFFFF"


def fill(shape, color):
    shape.fill.solid()
    shape.fill.fore_color.rgb = RGBColor.from_string(color)


def box(slide, x, y, w, h, color):
    shape = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(x), Inches(y), Inches(w), Inches(h))
    fill(shape, color)
    shape.line.fill.background()
    return shape


def caption(slide, x, y, w, h, text, size=18, color=DARK, bold=False):
    shape = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
    frame = shape.text_frame
    frame.margin_top = frame.margin_bottom = frame.margin_left = frame.margin_right = 0
    frame.vertical_anchor = MSO_ANCHOR.MIDDLE
    frame.word_wrap = True
    p = frame.paragraphs[0]
    p.alignment = PP_ALIGN.LEFT
    for chunk in text if isinstance(text, tuple) else (text,):
        run = p.add_run()
        run.text = chunk
        run.font.name = "Microsoft YaHei"
        run.font.size = Pt(size)
        run.font.bold = bold
        run.font.color.rgb = RGBColor.from_string(color)
    return p


def sample():
    out = Presentation()
    out.slide_width = Inches(13.333)
    out.slide_height = Inches(7.5)
    out.core_properties.title = "回访演练"
    out.core_properties.author = "合成元数据作者"
    out.core_properties.comments = "仅用于验证元数据清理，13800000001"
    rels = out.part.package._rels
    for rid in [r.rId for r in rels.values() if r.reltype == RT.THUMBNAIL]:
        rels.pop(rid)

    def page(number, title, subtitle):
        slide = out.slides.add_slide(out.slide_layouts[6])
        fill(slide.background, "FAFAFE")
        box(slide, 0.7, 0.53, 0.13, 0.31, VIOLET)
        caption(slide, 1, 0.47, 6, 0.4, "客户服务中心    /    交付演练", 13, VIOLET, True)
        caption(slide, 11.6, 0.47, 1.12, 0.4, f"0{number} / 03", 13, VIOLET, True)
        caption(slide, 0.7, 1.12, 12, 0.78, title, 34, DARK, True)
        caption(slide, 0.7, 1.99, 12, 0.4, subtitle, 16, "635E7A")
        caption(slide, 0.72, 6.91, 10, 0.3, "本演示文稿仅使用合成数据", 11, "716B86")
        return slide

    slide = page(1, "售后回访交接", "外发前核对以下联系人信息，并保留工单号。")
    box(slide, 0.7, 2.83, 7.15, 3.56, DARK)
    caption(slide, 1.11, 3.1, 6.48, 0.45, "本次回访", 16, MINT, True)
    caption(slide, 1.11, 3.86, 6.5, 0.65, ("手机号：138", "0000", "0001"), 26, WHITE, True)
    email = caption(slide, 1.11, 4.84, 6.4, 0.58, "邮箱：qa@example.test", 21, WHITE)
    email.runs[0].hyperlink.address = "mailto:qa@example.test"
    box(slide, 8.03, 2.83, 4.60, 3.56, LIGHT)
    caption(slide, 8.43, 3.09, 3.84, 0.48, "服务工单", 16, VIOLET, True)
    caption(slide, 8.43, 3.88, 4.07, 0.52, "工单号 13900001111", 18, DARK, True)
    caption(slide, 8.43, 4.84, 3.85, 0.54, "姓名：合成甲", 18, DARK)
    slide.notes_slide.notes_text_frame.text = "此处是需要移除的合成演讲备注，电话 13700001234。"

    slide = page(2, "回访联系表", "按列检查姓名、手机和邮箱。工单号用于核对后续处理。")
    table = slide.shapes.add_table(
        4, 4, Inches(0.7), Inches(2.85), Inches(11.93), Inches(3.35)
    ).table
    for c, w in zip(table.columns, (2.9, 1.85, 2.9, 4.28)):
        c.width = Inches(w)
    for i, row in enumerate(
        [
            ("工单号", "姓名", "手机号", "邮箱"),
            ("13900001111", "合成甲", "13800000001", "qa@example.test"),
            ("WO-102", "合成乙", "13800000002", "demo@example.test"),
            ("WO-103", "合成丙", "13800000003", "staff@example.test"),
        ]
    ):
        for j, value in enumerate(row):
            cell = table.cell(i, j)
            cell.text = value
            cell.vertical_anchor = MSO_ANCHOR.MIDDLE
            cell.margin_left = Inches(0.18)
            fill(cell, DARK if not i else WHITE if i % 2 else LIGHT)
            run = cell.text_frame.paragraphs[0].runs[0]
            run.font.name = "Microsoft YaHei"
            run.font.size = Pt(16)
            run.font.bold = not i
            run.font.color.rgb = RGBColor.from_string(WHITE if not i else DARK)

    slide = page(3, "附页 · 现场联系卡", "这张幻灯片在放映时隐藏，内嵌图片仍需要检查。")
    slide._element.set("show", "0")
    box(slide, 0.7, 2.8, 11.93, 3.76, LIGHT)
    caption(slide, 1.04, 3.42, 3.8, 0.6, "图中联系方式", 22, VIOLET, True)
    caption(slide, 1.04, 4.24, 3.5, 1.26, "复核图片中的号码区域，确认没有遮住无关内容。", 17, DARK)
    pic = slide.shapes.add_picture(
        str(FIX / "contact-card.png"), Inches(5), Inches(3), Inches(7.25), Inches(3.29)
    )
    pic._element.xpath("./*/p:cNvPr")[0].set("descr", "合成图片原始替代文本 13800000001")
    return out


if __name__ == "__main__":
    sample().save(FIX / "service-brief.pptx")
