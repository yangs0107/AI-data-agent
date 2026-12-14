"""Consistent, paged preview of verified delivery bytes for chat, review and offline work."""

from typing import Annotated

from fastapi import Query
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field

from backend.documents.field_rules import InputError
from backend.documents.office_documents import read_office
from backend.documents.json_records import decode_input
from backend.documents.pdf_redaction import PdfDocument, preview_page

CHARS = 18000


class PreviewOptions(BaseModel):
    layout: bool = False
    page: int | None = Field(default=None, ge=1, le=120000)
    sheet: int = Field(default=1, ge=1, le=48)
    picture: int | None = Field(default=None, ge=1, le=48)


PreviewQuery = Annotated[PreviewOptions, Query()]


def preview_response(path, kind, options):
    if kind != "document":
        return FileResponse(path, media_type="image/png" if kind == "image" else "video/mp4")
    ext = path.suffix.lower()[1:]
    page = options.page or 1
    if ext == "pdf":
        if options.layout:
            pdf = PdfDocument(path)
            return JSONResponse({"type": "pdf", "total": pdf.rows, "page": page})
        if options.page is not None:
            return Response(preview_page(path, page), media_type="image/png")
        return FileResponse(path, media_type="application/pdf")
    if ext in ("xlsx", "docx", "pptx"):
        doc = read_office(path.read_bytes(), ext, delivery=True)
        if options.picture is not None:
            if options.picture > len(doc.pictures):
                raise InputError("所选图片超出范围。")
            return Response(doc.pictures[options.picture - 1], media_type="image/png")
        if options.layout:
            return JSONResponse(doc.preview(page=page, sheet=options.sheet))
        lines = []
        size = 0
        for cell in doc.slots:
            line = f"{cell.location}  {cell.value}"
            lines.append(line)
            size += len(line)
            if size > CHARS:
                break
        return PlainTextResponse("\n".join(lines)[:CHARS])
    text, _ = decode_input(path.read_bytes())
    if not options.layout:
        return PlainTextResponse(text)
    total = max(1, (len(text) + CHARS - 1) // CHARS)
    if page > total:
        raise InputError("预览页码超出范围。")
    return JSONResponse(
        {"type": ext, "page": page, "total": total, "text": text[(page - 1) * CHARS : page * CHARS]}
    )
