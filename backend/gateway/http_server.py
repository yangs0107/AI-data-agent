import asyncio
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, File, Form, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from backend.intake import limits
from backend.media import media_redaction as media
from backend import VERSION, installation_id
from backend.gateway.chat_routes import mount_chats
from backend.extensions import routes as extension_routes
from backend.agent import execution_budget as harness
from backend.agent.intent_parser import SAMPLES, delivery_name
from backend.gateway.workspace_routes import mount_portal
from backend.delivery.file_preview import PreviewQuery, preview_response
from backend.delivery.release_review import lookup, mount_reviews, require_release
from backend.rules.term_dictionary import mount_vocabulary
from backend.rules import code_rules
from backend.quality import quality_routes as quality
from backend.delivery import delivery_receipts as receipts
from backend.workspace.usage_metrics import mount_operations
from backend.workspace.automation import Automations
from backend.workspace.conversation_store import Conversations
from backend.documents.field_rules import (
    FIELD_NAMES,
    OPTIONS,
    RULE_NAMES,
    InputError,
    kind_of,
    rule_for,
    options_for,
)
from backend.rules import project_rules
from backend.delivery.masking_service import claim, create_job, execute, rules_for, media_input
from backend.workspace.job_store import Conflict, Store, checksum
from backend.gateway.model_gateway import configured, profiles, save_profile

BASE = Path(__file__).resolve().parents[2]


class ExplicitExecution(BaseModel):
    model_config = {"extra": "forbid"}
    choices: dict[str, str] = Field(default_factory=dict, max_length=80)
    regions: list[dict] | None = Field(default=None, max_length=80)
    search_zones: list[dict] | None = Field(default=None, max_length=24)
    face: bool | None = None
    ocr: bool | None = None
    plates: bool | None = None
    car_logo: bool | None = None


class Policy(BaseModel):
    id: str | None = None
    version: int = 0
    name: str = Field(min_length=1, max_length=60)
    rules: dict[str, str]


class ProviderInput(BaseModel):
    model_config = {"extra": "forbid"}
    id: str
    label: str
    protocol: str
    model: str
    base_url: str
    key_env: str


def public(job):
    view = {k: v for k, v in job.items() if k not in ("run", "output")}
    rules = rules_for(job)
    fields = job["meta"].get("fields", {})
    counts = dict(fields)
    for key, count in job["meta"].get("optional_flags", {}).items():
        counts[key] = counts.get(key, 0) + count
    view["fields"] = [
        {
            "key": k,
            "kind": kind_of(k),
            "count": count,
            "method": rule_for(k, rules) or ("keep" if k not in fields else None),
            "options": options_for(k, job["ext"]),
            "required": kind_of(k) in (job["config"].get("project") or {}).get("redact", ()),
        }
        for k, count in counts.items()
    ]
    return view


async def purge_files(store, jid):
    from backend.rules import attachment_terms as extra_terms

    directory = store.directory(jid)
    if directory.resolve().parent != (store.root / "jobs").resolve():
        raise InputError("任务目录无效。")
    if (store.root / "sessions.db").exists():
        from agents import SQLiteSession

        session = SQLiteSession(jid, str(store.root / "sessions.db"))
        try:
            await session.clear_session()
        finally:
            session.close()
    try:
        await asyncio.to_thread(shutil.rmtree, directory)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise Conflict("文件暂被占用，关闭文件后可重试删除。") from exc
    with store.connection(True) as c:
        c.execute("DELETE FROM events WHERE job=?", (jid,))
        c.execute("DELETE FROM messages WHERE job=?", (jid,))
        c.execute(
            """INSERT OR IGNORE INTO file_projects(job,project)
               SELECT f.job,p.project FROM file_origins f JOIN file_projects p ON p.job=f.source
               WHERE f.source=?""",
            (jid,),
        )
        c.execute("DELETE FROM retained_outputs WHERE job=?", (jid,))
        c.execute("DELETE FROM file_projects WHERE job=?", (jid,))
        c.execute("DELETE FROM file_origins WHERE job=?", (jid,))
        c.execute(
            "DELETE FROM chat_value_reports WHERE turn IN (SELECT turn FROM chat_inspections WHERE job=?)",
            (jid,),
        )
        c.execute("DELETE FROM chat_inspections WHERE job=?", (jid,))
        c.execute("DELETE FROM chat_locations WHERE job=?", (jid,))
        extra_terms.detach(c, jid)
        c.execute("DELETE FROM job_execution WHERE job=?", (jid,))
        c.execute("DELETE FROM jobs WHERE id=? AND state='deleting'", (jid,))


def make_app(root=None):
    data_root = root or os.getenv("MASKING_DATA_DIR") or BASE / ".local" / "data"

    @asynccontextmanager
    async def lifespan(app):
        store = Store(data_root)
        # One server owns recovery for one store. OS releases the lock even on a crash.
        lock = (store.root / "server.lock").open("a+b")
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            store.recover()
            app.state.chats = Conversations(store)
            app.state.chats.recover()
            for entry in store.list_jobs():
                if entry["state"] == "deleting":
                    try:
                        await purge_files(store, entry["id"])
                    except Conflict:
                        pass  # Keep the visible, retryable cleanup record.
            app.state.store = store
            with ThreadPoolExecutor(max_workers=2, thread_name_prefix="mask-job") as pool:
                app.state.pool = pool
                store.quality = quality.QualityCenter(store, pool)
                async with app.state.mcp_app.router.lifespan_context(app.state.mcp_app):
                    app.state.automations = Automations(app)
                    try:
                        yield
                    finally:
                        store.quality.close()
                        app.state.automations.close()
        finally:
            lock.close()

    app = FastAPI(
        title="隐墨 · 数据脱敏工作台", lifespan=lifespan, docs_url="/api/docs", redoc_url=None
    )
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "[::1]", "testserver"]
    )
    app.mount("/static", StaticFiles(directory=BASE / "frontend"), name="static")

    @app.middleware("http")
    async def local_requests(req: Request, call_next):
        if req.method not in ("GET", "HEAD", "OPTIONS"):
            origin = req.headers.get("origin")
            if req.headers.get("sec-fetch-site") == "cross-site" or (
                origin and urlsplit(origin).netloc != req.headers.get("host")
            ):
                return JSONResponse({"detail": "请求来源无效。"}, 403)
        response = await call_next(req)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(InputError)
    async def invalid(req, exc):
        return JSONResponse({"detail": str(exc)}, 409 if isinstance(exc, Conflict) else 422)

    @app.exception_handler(KeyError)
    async def missing(req, exc):
        return JSONResponse({"detail": "找不到任务。"}, 404)

    @app.get("/")
    def index():
        return FileResponse(BASE / "frontend" / "index.html")

    @app.get("/workbench")
    def workbench():
        return FileResponse(BASE / "frontend" / "offline" / "workbench.html")

    @app.get("/api/info")
    def info():
        registered = profiles(app.state.store)
        default = configured(app.state.store)

        return {
            "sdk_available": any(p.public()["configured"] for p in registered.values()),
            "workspace_type": "yinmo-chat",
            "version": VERSION,
            "harness": harness.describe(),
            "installation": installation_id(),
            "model": default.model,
            "default_provider": default.id,
            "providers": [p.public() for p in registered.values()],
            "runtime_env": Path(__import__("sys").prefix).name,
            "ocr_source": "demo_1 内置 ONNX 权重",
            "fields": FIELD_NAMES,
            "limits": {
                "attachments": limits.MAX_ATTACHMENTS,
                "message": limits.MAX_MESSAGE,
                "instructions": limits.MAX_INSTRUCTIONS,
            },
            "methods": RULE_NAMES,
            "options": OPTIONS,
        }

    @app.get("/api/policies")
    def policies():
        return app.state.store.policies()

    @app.post("/api/chats/{cid}/turns/{tid}/cancel")
    def cancel_turn(cid: str, tid: str):
        return {"state": app.state.chats.cancel(cid, tid)}

    @app.get("/api/models")
    def list_models():
        return [p.public() for p in profiles(app.state.store).values()]

    @app.post("/api/models")
    def put_model(data: ProviderInput):
        return save_profile(app.state.store, data.model_dump())

    @app.post("/api/policies")
    def save_policy(p: Policy):
        return {"id": app.state.store.save_policy(p.id, p.name, p.rules, p.version)}

    @app.get("/api/jobs")
    def jobs(sources_only: bool = False):
        store = app.state.store
        return store.library_files() if sources_only else store.list_jobs()

    @app.post("/api/jobs", status_code=201)
    def upload(
        file: UploadFile = File(...),
        policy: str = Form("standard"),
        face: bool = Form(True),
        ocr: bool | None = Form(None),
        plates: bool | None = Form(None),
        car_logo: bool | None = Form(None),
    ):
        try:
            jid = create_job(
                app.state.store,
                file.filename,
                file.file,
                policy,
                face=face,
                ocr=ocr,
                plates=plates,
                car_logo=car_logo,
            )
            app.state.automations.uploaded(jid)
            return {"id": jid}
        finally:
            file.file.close()

    @app.post("/api/samples/{kind}", status_code=201)
    def sample(
        kind: str,
        policy: str = "standard",
        face: bool = True,
        ocr: bool | None = None,
        plates: bool | None = None,
        car_logo: bool | None = None,
    ):
        if kind not in SAMPLES:
            raise InputError("未知示例。")
        name = SAMPLES[kind]
        with (BASE / "fixtures" / name).open("rb") as stream:
            return {
                "id": create_job(
                    app.state.store,
                    name,
                    stream,
                    policy,
                    face=face,
                    ocr=(kind == "image") if ocr is None else ocr,
                    plates=plates,
                    car_logo=car_logo,
                )
            }

    @app.get("/api/jobs/{jid}")
    def job(jid: str):
        store = app.state.store
        current = store.get(jid)
        result = public(
            project_rules.current_job(store, current)
            if current["state"] not in ("verified", "running")
            else current
        )
        if current["state"] == "verified":
            with store.connection() as db:
                review = lookup(db, jid, current["output"], current["digest"])
            result.update(review_id=review["id"], review_state=review["state"])
        return result

    @app.post("/api/jobs/{jid}/messages")
    def old_file_chat(jid: str):
        raise Conflict("自然语言消息请从聊天入口发送；离线工具的执行按钮使用 /execute。")

    @app.post("/api/jobs/{jid}/execute", status_code=202)
    def explicit_execution(jid: str, data: ExplicitExecution):
        msg = "按已选规则和范围执行本地处理。"
        changes = data.model_dump(exclude_none=True)
        # The offline UI explicitly selects full-timeline detectors and all OCR classes.
        if {"face", "ocr", "plates"} <= changes.keys():
            changes.update(window=None, targets=None, require_plate=False)
            changes.setdefault("car_logo", False)
            changes.setdefault("search_zones", [])
        run = claim(app.state.store, jid, msg, "local", changes)
        try:
            app.state.pool.submit(execute, app.state.store, jid, msg, "local", expected_run=run)
        except RuntimeError as exc:
            app.state.store.finish(jid, run, "failed", "任务入队失败，请重试。", {})
            raise Conflict("任务暂时无法入队，请稍后重试。") from exc
        return {"id": jid, "state": "running"}

    @app.get("/api/jobs/{jid}/frame")
    def frame(jid: str, t: float = Query(default=0, ge=0, le=120)):
        store = app.state.store
        job = store.get(jid)
        if job["kind"] == "document":
            raise InputError("文档没有画面。")
        return Response(
            media.thumbnail(media_input(store, job), job["kind"], t),
            media_type="image/jpeg",
        )

    def verified(jid, action):
        store = app.state.store
        job = store.get(jid)
        if job["state"] != "verified" or not job["output"] or not job["report"].get("passed"):
            raise Conflict("当前任务还没有通过核验的副本。")
        issue = store.flagged(job["digest"])
        if issue is not None:
            raise Conflict(issue)
        path = store.directory(jid) / job["output"]
        if not path.is_file() or checksum(path) != job["digest"]:
            raise Conflict("副本和核验记录不一致，请重新执行。")
        with store.connection(True) as db:
            require_release(db, jid, job["output"], job["digest"], action)
        return job, path

    @app.get("/api/jobs/{jid}/preview")
    def preview(jid: str, options: PreviewQuery):
        job, path = verified(jid, "preview")
        return preview_response(path, job["kind"], options)

    @app.get("/api/jobs/{jid}/download")
    def download(jid: str):
        job, path = verified(jid, "download")
        name = delivery_name(job["filename"], path.suffix)
        return FileResponse(
            path,
            media_type="application/octet-stream",
            headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(name, safe="")},
        )

    @app.delete("/api/jobs/{jid}")
    async def delete(jid: str):
        store = app.state.store
        with store.connection(True) as c:
            row = c.execute("SELECT state FROM jobs WHERE id=?", (jid,)).fetchone()
            if row is None:
                raise KeyError(jid)
            if row["state"] == "running":
                raise Conflict("请在任务结束后删除。")
            c.execute("UPDATE jobs SET state='deleting',output='',digest='' WHERE id=?", (jid,))
        await purge_files(store, jid)
        return {"deleted": True}

    mount_chats(app)
    extension_routes.mount(app)
    mount_portal(app)
    mount_reviews(app)
    mount_vocabulary(app)
    code_rules.mount(app)
    quality.mount(app)
    receipts.mount(app)
    mount_operations(app)
    return app


app = make_app()
