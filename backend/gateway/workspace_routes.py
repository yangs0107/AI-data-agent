"""Workspace management endpoints and the read-only MCP integration."""

import sqlite3
import uuid
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from backend.rules.policy_catalog import save_rule
from backend.workspace.file_library import sources
from backend.agent.intent_parser import delivery_name
from backend.documents.field_rules import InputError
from backend.agent.tool_playbooks import PLAYBOOKS
from backend.rules import project_rules

SCENES = [
    {
        "id": "document",
        "name": "联系清单外发",
        "formats": "TXT / CSV / TSV / JSON / JSONL / XLSX / DOCX / PPTX / PDF",
        "description": "按字段处理清单、工作簿、Word 与演示稿，定位 PDF 文字与扫描页并独立核验。",
        "prompt": "按知识库生成一份外发版示例联系清单，保留工单号。",
    },
    {
        "id": "image",
        "name": "文字图片脱敏",
        "formats": "图片",
        "description": "识别人脸、车标、实体车牌与 OCR 敏感文字，输出核验后的图片。",
        "prompt": "请自动识别这张示例图片中的敏感内容，生成外发版。",
    },
    {
        "id": "video",
        "name": "视频脱敏",
        "formats": "视频",
        "description": "按源时间轴逐帧检测，遮挡可见目标并复扫输出。",
        "prompt": "对示例视频逐帧识别并脱敏，生成核验过的外发版。",
    },
]


class RuleForm(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    target: str = Field(min_length=1, max_length=86)
    method: str
    description: str = Field(default="", max_length=300)
    enabled: bool = True
    version: int = 0


class AutomationForm(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    prompt: str = Field(min_length=1, max_length=2000)
    trigger: Literal["manual", "upload", "once"]
    kind: Literal["all", "document", "image", "video"] = "all"
    source: str = Field(default="sample:document", max_length=80)
    provider: str = Field(default="", max_length=50)
    due: float | None = None


class Switch(BaseModel):
    enabled: bool


class ProjectName(BaseModel):
    name: str = Field(min_length=1, max_length=60)


class Assignment(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=500)
    project: str


def dashboard(store):
    with store.connection() as c:
        c.execute("BEGIN")
        files = sources(c)
        outputs = [
            dict(r)
            for r in c.execute("""SELECT o.id,o.chat,o.job,z.source AS source_id,o.filename,o.revision,o.kind,o.created,d.id AS review_id,p.id AS project,p.name AS project_name
            FROM published_outputs o JOIN jobs j ON j.id=o.job
            JOIN workspace_sources z ON z.job=j.id LEFT JOIN output_reviews r ON r.digest=o.digest LEFT JOIN file_projects f ON f.job=z.source LEFT JOIN projects p ON p.id=f.project
            JOIN delivery_status d ON d.job=o.job AND d.path=o.path AND d.digest=o.digest
            WHERE d.state IN ('direct','approved') AND r.digest IS NULL AND j.state!='deleting' ORDER BY o.created DESC""")
        ]
        for o in outputs:
            o["url"] = (
                f"/api/chats/{o['chat']}/outputs/{o['id']}/download"
                if o["chat"]
                else f"/api/reviews/{o['review_id']}/download"
            )
        for r in c.execute("""SELECT j.id,z.source AS source_id,j.filename,j.output,j.kind,j.updated,p.id AS project,p.name AS project_name
            FROM jobs j JOIN workspace_sources z ON z.job=j.id LEFT JOIN output_reviews r ON r.digest=j.digest LEFT JOIN file_projects f ON f.job=z.source
            LEFT JOIN projects p ON p.id=f.project JOIN delivery_status d ON d.job=j.id AND d.path=j.output AND d.digest=j.digest
            WHERE d.state IN ('direct','approved') AND j.state='verified' AND r.digest IS NULL AND
            NOT EXISTS(SELECT 1 FROM published_outputs o WHERE o.job=j.id AND o.path=j.output)"""):
            outputs.append(
                {
                    "id": r["id"],
                    "job": r["id"],
                    "source_id": r["source_id"],
                    "filename": delivery_name(r["filename"], Path(r["output"]).suffix),
                    "kind": r["kind"],
                    "revision": None,
                    "created": r["updated"],
                    "project": r["project"],
                    "project_name": r["project_name"],
                    "url": "/api/jobs/" + r["id"] + "/download",
                }
            )
        return {
            "files": files,
            "outputs": outputs,
            "projects": [dict(r) for r in c.execute("SELECT * FROM projects ORDER BY name")],
            "project_requirements": project_rules.all_settings(c),
            "enabled_tasks": c.execute(
                "SELECT count(*) FROM automations WHERE enabled=1"
            ).fetchone()[0],
            "receipts": [
                dict(r)
                for r in c.execute(
                    "SELECT id,chat,created,state,substr(question,1,120) AS question FROM chat_turns ORDER BY created DESC LIMIT 60"
                )
            ],
        }


def mount_portal(app):
    project_rules.mount_project_rules(app)
    # The protocol server exposes workspace metadata only, without file bytes or credentials.
    server = MCPServer("yinmo-workspace", log_level="WARNING")

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    def list_rules() -> list[dict]:
        """Read enabled workspace masking rule names, methods and versions."""
        with app.state.store.connection() as c:
            return [
                dict(r)
                for r in c.execute(
                    "SELECT name,target,method,version FROM workspace_rules WHERE enabled=1 ORDER BY rowid"
                )
            ]

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    def task_status(job_id: str) -> dict:
        """Read a local job's state and kind by ID."""
        j = app.state.store.get(job_id)
        return {"id": j["id"], "state": j["state"], "kind": j["kind"]}

    child = server.streamable_http_app(json_response=True, stateless_http=True)
    app.mount("/integrations", child)
    app.state.mcp_app = child

    @app.get("/api/portal")
    def snapshot():
        return dashboard(app.state.store)

    @app.get("/api/knowledge")
    def knowledge():
        with app.state.store.connection() as c:
            return [dict(r) for r in c.execute("SELECT * FROM workspace_rules ORDER BY rowid")]

    @app.post("/api/knowledge", status_code=201)
    def new_rule(data: RuleForm):
        return {"id": save_rule(app.state.store, data)}

    @app.put("/api/knowledge/{rid}")
    def edit_rule(rid: str, data: RuleForm):
        return {"id": save_rule(app.state.store, data, rid)}

    @app.get("/api/scenes")
    def scenes():
        with app.state.store.connection() as c:
            settings = {
                r["kind"]: bool(r["enabled"]) for r in c.execute("SELECT * FROM workspace_scenes")
            }
        return [
            s | {"skill": PLAYBOOKS[s["id"]], "enabled": settings.get(s["id"], True)}
            for s in SCENES
        ]

    @app.put("/api/scenes/{kind}")
    def toggle_scene(kind: str, data: Switch):
        if kind not in PLAYBOOKS:
            raise KeyError(kind)
        with app.state.store.connection(True) as c:
            c.execute("INSERT OR REPLACE INTO workspace_scenes VALUES(?,?)", (kind, data.enabled))
        return {"enabled": data.enabled}

    @app.post("/api/projects", status_code=201)
    def project(data: ProjectName):
        name = data.name.strip()
        if not name:
            raise InputError("请输入项目名称。")
        pid = uuid.uuid4().hex
        with app.state.store.connection(True) as c:
            try:
                c.execute("INSERT INTO projects VALUES(?,?)", (pid, name))
            except sqlite3.IntegrityError as exc:
                raise InputError("项目名称已经存在。") from exc
        return {"id": pid}

    @app.post("/api/projects/assign")
    def assign(data: Assignment):
        with app.state.store.connection(True) as c:
            if (
                data.project
                and not c.execute("SELECT 1 FROM projects WHERE id=?", (data.project,)).fetchone()
            ):
                raise InputError("项目不存在。")
            for jid in set(data.ids):
                row = c.execute(
                    """SELECT z.source FROM workspace_sources z JOIN jobs j ON j.id=z.job
                       WHERE z.job=? AND j.state!='deleting'""",
                    (jid,),
                ).fetchone()
                if not row:
                    raise InputError("所选文件已变化。")
                c.execute(
                    "INSERT OR REPLACE INTO file_projects VALUES(?,?)",
                    (row["source"], data.project),
                )
        return {"assigned": len(set(data.ids))}

    @app.get("/api/automations")
    def tasks():
        return app.state.automations.items()

    @app.post("/api/automations", status_code=201)
    def create(data: AutomationForm):
        return {"id": app.state.automations.create(data)}

    @app.put("/api/automations/{tid}/enabled")
    def toggle(tid: str, data: Switch):
        app.state.automations.toggle(tid, data.enabled)
        return {"enabled": data.enabled}

    @app.post("/api/automations/{tid}/run", status_code=202)
    def run(tid: str, source: str | None = None):
        return {
            "run": app.state.automations.submit(tid, uuid.uuid4().hex, source=source, manual=True)
        }
