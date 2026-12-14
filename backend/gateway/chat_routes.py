"""HTTP intake for chat. File attachment is explicit; the SDK decides what to do with it."""

import hashlib
import re
import tempfile
from pathlib import Path
from urllib.parse import quote
from zipfile import ZipFile

from fastapi import File, Form, UploadFile
from pydantic import BaseModel, Field, ValidationError
from fastapi.responses import FileResponse, Response, StreamingResponse

from backend.intake.limits import MAX_ATTACHMENTS, MAX_MESSAGE
from backend.agent.orchestrator import process_turn
from backend.extensions.runtime import selection as parse_extensions
from backend.agent import batch_goal
from backend.media.media_redaction import regions_valid
from backend.agent.intent_parser import SAMPLES
from backend.intake.request_parser import PreviewInput, preview_draft, reserve_draft
from backend.agent.context_history import LocalSearch, search_turns
from backend.documents.field_rules import InputError
from backend.gateway.model_gateway import configured
from backend.delivery.file_preview import PreviewQuery, preview_response
from backend.delivery.release_review import require_release
from backend.intake.attachment_intake import receive_sources
from backend.inspection.inspection_report import inspection_workbook
from backend.inspection import hit_locations as findings
from backend.inspection import value_matching
from backend.rules import attachment_terms as extra_terms
from backend.workspace.job_store import Conflict
from backend.workspace import chat_lifecycle

CHUNK = 1024 * 1024


class ArchiveChange(BaseModel):
    model_config = {"extra": "forbid", "strict": True}
    archived: bool


class MarkedOutput(BaseModel):
    model_config = {"extra": "forbid"}
    output: str = Field(pattern="^[0-9a-f]{32}$")
    regions: list[dict] = Field(min_length=1, max_length=24)


class FieldReply(BaseModel):
    model_config = {"extra": "forbid"}
    turn: str = Field(pattern="^[0-9a-f]{32}$")
    selections: dict[str, list[str]] = Field(min_length=1, max_length=80)


def _drawing(value):
    if not value:
        return None
    if len(value) > 20000:
        raise InputError("选区数据过长，请重新标注。")
    try:
        request = MarkedOutput.model_validate_json(value)
    except ValidationError as exc:
        raise InputError("请在已放行的图片或视频上添加有效的遮挡选区。") from exc
    regions = regions_valid(request.regions)
    if any(r["w"] >= 0.99 and r["h"] >= 0.99 for r in regions):
        raise InputError("补遮只支持局部区域。要遮住整个画面，请在聊天里明确说明。")
    return {"output": request.output, "regions": regions}


class _BundleResponse(StreamingResponse):
    """Always release the temporary archive, including on client disconnect."""

    def __init__(self, archive, size):
        self.archive = archive
        super().__init__(
            iter(lambda: archive.read(CHUNK), b""),
            media_type="application/zip",
            headers={
                "Content-Disposition": "attachment; filename*=UTF-8''" + quote("本轮脱敏结果.zip"),
                "Content-Length": str(size),
            },
        )

    async def __call__(self, scope, receive, send):
        with self.archive:
            await super().__call__(scope, receive, send)


def _confirm_deliveries(store, cid, tid, ids):
    # Deleted sources are hidden from chats.get(). Also catch reviews that changed during copying.
    with store.connection(True) as c:
        required = batch_goal.checked_ids(c, cid, tid)
        if required is not None:
            if ids != required:
                raise Conflict("打包期间文件或放行状态发生变化，请重新核对。")
            for oid in ids:
                row = c.execute(
                    "SELECT job,path,digest FROM chat_outputs WHERE chat=? AND id=?", (cid, oid)
                ).fetchone()
                require_release(c, row["job"], row["path"], row["digest"], "download")
            return
        rows = c.execute(
            """WITH expected(id) AS (
                   SELECT id FROM chat_outputs WHERE chat=? AND turn=?
                   UNION SELECT output FROM chat_reused WHERE turn=?
               )
               SELECT e.id,o.job,o.path,o.digest, j.id AS available, r.digest AS rejected FROM expected e
               LEFT JOIN chat_outputs o ON o.id=e.id AND o.chat=?
               LEFT JOIN jobs j ON j.id=o.job AND j.state!='deleting'
               LEFT JOIN output_reviews r ON r.digest=o.digest""",
            (cid, tid, tid, cid),
        ).fetchall()
        if set(ids) != {r["id"] for r in rows} or any(
            not r["available"] or r["rejected"] is not None for r in rows
        ):
            raise Conflict("本轮部分文件已移除或复核失败，请检查各文件的核验状态。")
        for row in rows:
            require_release(c, row["job"], row["path"], row["digest"], "download")


def _bundle(chats, cid, tid):
    turn = next((t for t in chats.get(cid)["turns"] if t["id"] == tid), None)
    if turn is None:
        raise KeyError(tid)
    if turn["state"] == "running":
        raise Conflict("请在本轮处理完成后打包下载。")
    with chats.store.connection() as db:
        ids = batch_goal.checked_ids(db, cid, tid)
    if ids is None:
        ids = list(dict.fromkeys(a["id"] for a in turn["artifacts"]))
    if not ids:
        raise Conflict("本轮没有完整可下载的结果，请先检查各文件的核验状态。")

    archive = tempfile.TemporaryFile(dir=chats.store.root)
    try:
        with ZipFile(archive, "w") as bundle:
            for index, oid in enumerate(ids, 1):
                row, path = chats.output(cid, oid)
                # Numeric prefixes avoid collisions and reserved Windows device names.
                stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", Path(row["filename"]).stem)
                name = f"{index:02d}-{stem[:100]}{path.suffix}"
                digest = hashlib.sha256()
                with path.open("rb") as source, bundle.open(name, "w") as member:
                    while block := source.read(CHUNK):
                        digest.update(block)
                        member.write(block)
                if digest.hexdigest() != row["digest"]:
                    raise Conflict("打包时文件已变化，请重新核验。")
        _confirm_deliveries(chats.store, cid, tid, ids)
        size = archive.tell()
        archive.seek(0)
        return _BundleResponse(archive, size)
    except BaseException:
        archive.close()
        raise


def mount_chats(app):
    @app.get("/api/chats")
    def list_chats(archived: bool = False):
        return app.state.chats.history(archived)

    @app.patch("/api/chats/{cid}")
    def archive_chat(cid: str, change: ArchiveChange):
        return chat_lifecycle.archive(app.state.store, cid, change.archived)

    @app.delete("/api/chats/{cid}")
    def delete_chat(cid: str):
        return chat_lifecycle.delete(app.state.store, cid)

    @app.post("/api/history/search")
    def search(data: LocalSearch):
        return search_turns(app.state.store, data)

    @app.get("/api/chats/{cid}")
    def chat(cid: str):
        return app.state.chats.get(cid)

    @app.post("/api/chats/{cid}/privacy-preview")
    def preview(cid: str, data: PreviewInput):
        with app.state.store.connection() as db:
            chat_lifecycle.require_writable(db, cid)
        return preview_draft(app.state.store, cid, data)

    @app.post("/api/chats/{cid}/turns", status_code=202)
    def send(
        cid: str,
        client_key: str = Form(...),
        text: str = Form(""),
        runtime: str = Form("sdk"),
        inspect_only: bool = Form(False),
        require_bundle: bool = Form(False),
        sample: str = Form(""),
        existing: list[str] = Form(default=[]),
        revision_target: str = Form(""),
        drawing: str = Form(""),
        field_reply: str = Form(""),
        additional: str = Form(""),
        extensions: str = Form(""),
        provider: str = Form(""),
        files: list[UploadFile] = File(default=[]),
    ):
        chats = app.state.chats
        try:
            if runtime != "sdk":
                raise InputError(
                    "此聊天入口已升级为模型 Agent。请刷新页面；离线规则处理可从文件工作区单独启动。"
                )
            with chats.store.connection() as db:
                chat_lifecycle.require_writable(db, cid)
            profile = configured(chats.store, provider or None)
            profile.ensure_ready()
            existing = list(dict.fromkeys(x for x in existing if x))
            if (
                len(files) + len(existing) + bool(sample) > MAX_ATTACHMENTS
                or len(text) > MAX_MESSAGE
            ):
                raise InputError(f"每条消息最多 {MAX_ATTACHMENTS} 个附件、{MAX_MESSAGE} 字符。")
            if not text.strip() and not files and not sample and not existing:
                raise InputError("写下要求或添加附件后发送。")
            if sample and sample not in SAMPLES:
                raise InputError("找不到此示例。")
            if inspect_only and (revision_target or drawing or field_reply):
                raise InputError("仅检查模式不能同时提交重做、框选补遮或字段确认。")
            if revision_target and (files or existing or sample):
                raise InputError("按退回意见重做时，请单独选择一个已退回版本。")
            overlay = _drawing(drawing)
            resolved = None
            if field_reply:
                if (
                    revision_target
                    or files
                    or existing
                    or sample
                    or drawing
                    or len(field_reply) > 80000
                ):
                    raise InputError("请单独提交当前待补充文件的规则。")
                try:
                    resolved = FieldReply.model_validate_json(field_reply).model_dump()
                except ValidationError as exc:
                    raise InputError("请检查补充的字段规则。") from exc
            if overlay and (revision_target or files or existing or sample):
                raise InputError("请单独提交一份图片或视频的补遮要求。")
            selected_extensions = parse_extensions(chats.store, extensions)
            if selected_extensions and (overlay or revision_target or field_reply):
                raise InputError("复核重做、框选和补充字段按原任务执行，请移除新扩展。")
            tid, fresh, draft = reserve_draft(
                chats,
                cid,
                client_key,
                text,
                len(files) + len(existing) + bool(sample),
                filenames=[f.filename for f in files],
                inspect_only=inspect_only,
                structured=bool(revision_target or drawing or field_reply),
                additional=extra_terms.from_json(additional),
            )
            if not fresh:
                return {"chat": cid, "turn": tid}
            new = []
            try:
                chats.model(tid, profile)
                new = receive_sources(
                    chats.store,
                    cid,
                    tid,
                    files,
                    existing,
                    draft.pasted,
                    sample,
                    additional=draft.additional,
                )
                options = {"revision_target": revision_target} if revision_target else {}
                if require_bundle:
                    options["require_bundle"] = True
                if selected_extensions:
                    options["extensions"] = selected_extensions
                if files and not draft.inspect_only:
                    # Defer upload rules until routing, so questions and mixed inspections stay read-only.
                    uploaded = set(new[: len(files)])
                    options["on_processing"] = lambda jid: (
                        app.state.automations.uploaded(jid) if jid in uploaded else None
                    )
                if overlay:
                    options["drawing"] = overlay
                if resolved:
                    options["field_reply"] = resolved
                app.state.pool.submit(
                    process_turn, chats, cid, tid, draft.question, profile, new, **options
                )
            except Exception as exc:
                chats.scope(tid, new)
                note = str(exc) if isinstance(exc, InputError) else "请求未能完成。"
                if not new and (files or existing or draft.pasted or sample):
                    note += " 本轮附件均未入库，请修正后重新提交。"
                chats.finish(cid, tid, note, "failed")
            return {"chat": cid, "turn": tid}
        finally:
            for f in files:
                f.file.close()

    @app.get("/api/chats/{cid}/turns/{tid}/jobs/{jid}/locations")
    def inspection_locations(cid: str, tid: str, jid: str, category: str = "", offset: int = 0):
        return findings.lookup(app.state.store, cid, tid, jid).page(category, offset)

    @app.get("/api/chats/{cid}/turns/{tid}/jobs/{jid}/locations.csv")
    def inspection_locations_csv(cid: str, tid: str, jid: str, category: str = ""):
        measured = findings.lookup(app.state.store, cid, tid, jid)
        return Response(
            content=measured.csv(category),
            media_type="text/csv",
            headers={
                "Content-Disposition": "attachment; filename*=UTF-8''" + quote("文档命中位置.csv"),
                "Cache-Control": "no-store",
            },
        )

    @app.get("/api/chats/{cid}/turns/{tid}/matches")
    def matched_values(cid: str, tid: str, scope: str = "", category: str = "", offset: int = 0):
        return value_matching.require(app.state.store, cid, tid).page(scope, category, offset)

    @app.get("/api/chats/{cid}/turns/{tid}/matches.csv")
    def matching_csv(cid: str, tid: str):
        return Response(
            content=value_matching.require(app.state.store, cid, tid).csv(),
            media_type="text/csv",
            headers={
                "Content-Disposition": "attachment; filename*=UTF-8''" + quote("同值位置对照.csv"),
                "Cache-Control": "no-store",
            },
        )

    @app.get("/api/chats/{cid}/turns/{tid}/inspection.xlsx")
    def inspection_download(cid: str, tid: str):
        return Response(
            content=inspection_workbook(app.state.store, cid, tid),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": "attachment; filename*=UTF-8''"
                + quote("敏感信息检查报告.xlsx"),
                "Cache-Control": "no-store",
            },
        )

    @app.get("/api/chats/{cid}/turns/{tid}/download")
    def download_turn(cid: str, tid: str):
        try:
            return _bundle(app.state.chats, cid, tid)
        except OSError as exc:
            raise Conflict("无法打包本轮文件，请检查文件状态和可用磁盘空间。") from exc

    @app.get("/api/chats/{cid}/outputs/{oid}/{action}")
    def artifact(cid: str, oid: str, action: str, options: PreviewQuery):
        if action not in ("preview", "download"):
            raise KeyError(action)
        row, path = app.state.chats.output(cid, oid, action)
        if action == "preview":
            return preview_response(path, row["kind"], options)
        return FileResponse(
            path,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": "attachment; filename*=UTF-8''"
                + quote(row["filename"], safe="")
            },
        )
