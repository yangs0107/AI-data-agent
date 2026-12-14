"""User-facing management, discovery, preview and tool tests for the local workbench."""

from typing import Literal
from urllib.parse import quote
import time

from fastapi import UploadFile, File, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from backend.agent.tool_playbooks import BUILTINS
from backend.documents.field_rules import InputError
from backend.extensions import mcp_client, registry, skill_package
from backend.workspace.job_store import Conflict


class Form(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SkillForm(Form):
    source: str = Field(max_length=skill_package.MAX_BODY)
    files: dict[str, str] = Field(default_factory=dict, max_length=skill_package.MAX_FILES)
    mode: Literal["manual", "auto", "off"] = "manual"
    version: int = Field(ge=0, default=0)


class SkillMode(Form):
    mode: Literal["manual", "auto", "off"]
    version: int = Field(ge=1)


class Endpoint(Form):
    url: str = Field(max_length=1024)
    token_env: str = Field(default="", max_length=90)


class ConnectionForm(Endpoint):
    name: str = Field(min_length=1, max_length=48)
    version: int = Field(default=0, ge=0)
    allowed: list[str] = Field(default_factory=list, max_length=24)
    fingerprints: dict[str, str] = Field(default_factory=dict, max_length=24)
    enabled: bool = True


class Toggle(Form):
    enabled: bool
    version: int = Field(ge=1)


class Trial(Form):
    version: int = Field(ge=1)
    tool: str = Field(max_length=128)
    arguments: dict = Field(default_factory=dict)


def preview(package):
    return package.summary() | dict(
        source=package.source, files=package.files, extras=package.form_extras()
    )


def check_name(package):
    if package.name in BUILTINS:
        raise InputError("该标识由内置 Skill 使用，请修改 name 后另存。")
    return package


def mount(app):
    @app.get("/api/extensions")
    def catalog():
        store = app.state.store
        return dict(
            skills=registry.skills(store),
            connections=registry.connections(store),
            builtins=[
                p.summary() | {"id": p.name, "version": 1, "mode": "builtin"}
                for p in BUILTINS.values()
            ],
            activity=registry.activity(store),
        )

    @app.get("/api/extensions/available")
    def available():
        """For the turn picker, omit unapproved tools, token settings, schemas and activity."""
        store = app.state.store
        connections = []
        for row in registry.connections(store):
            if not row["enabled"]:
                continue
            entry = {k: row[k] for k in ("id", "version", "name", "url", "allowed", "enabled")}
            entry["tools"] = [
                {k: tool[k] for k in ("name", "description", "usable")}
                for tool in row["tools"]
                if tool["name"] in row["allowed"] and tool["usable"]
            ]
            if entry["tools"]:
                connections.append(entry)
        return dict(
            skills=[s for s in registry.skills(store) if s["mode"] != "off"],
            connections=connections,
        )

    @app.post("/api/skills/validate")
    def validate(data: SkillForm):
        return preview(skill_package.parse(data.source, data.files))

    @app.post("/api/skills/import")
    async def import_skill(file: UploadFile = File(...)):
        """Import is a preview. Save is a separate explicit user decision."""
        try:
            raw = await file.read(skill_package.MAX_IMPORT + 1)
            return preview(skill_package.unpack(file.filename or "", raw))
        finally:
            await file.close()

    @app.post("/api/skills", status_code=201)
    def create_skill(data: SkillForm):
        return registry.save_skill(
            app.state.store, check_name(skill_package.parse(data.source, data.files)), data.mode
        )

    @app.get("/api/skills/{sid}")
    def read_skill(sid: str, revision: int | None = Query(None, ge=1)):
        if sid in BUILTINS:
            return preview(BUILTINS[sid]) | dict(
                id=sid, mode="builtin", revision=1, version=1, versions=[]
            )
        return registry.skill_detail(app.state.store, sid, revision)

    @app.put("/api/skills/{sid}")
    def update_skill(sid: str, data: SkillForm):
        return registry.save_skill(
            app.state.store,
            check_name(skill_package.parse(data.source, data.files)),
            data.mode,
            sid=sid,
            version=data.version,
        )

    @app.put("/api/skills/{sid}/mode")
    def switch_skill(sid: str, data: SkillMode):
        return registry.set_skill_mode(app.state.store, sid, data.mode, data.version)

    @app.get("/api/skills/{sid}/export")
    def export_skill(
        sid: str, revision: int | None = Query(None, ge=1), format: Literal["zip", "md"] = "zip"
    ):
        item = read_skill(sid, revision)
        package = skill_package.parse(item["source"], item["files"])
        name = package.name + ".zip" if format == "zip" else "SKILL.md"
        return Response(
            package.export() if format == "zip" else package.source.encode(),
            media_type="application/zip" if format == "zip" else "text/markdown",
            headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(name)},
        )

    @app.delete("/api/skills/{sid}")
    def delete_skill(sid: str, version: int = Query(ge=1)):
        return registry.remove_skill(app.state.store, sid, version)

    @app.post("/api/mcp/discover")
    async def discover(data: Endpoint):
        return await mcp_client.discover(data.url, data.token_env)

    async def save(data, sid=None):
        url = mcp_client.endpoint(data.url)
        if sid:
            registry.connection(app.state.store, sid, data.version)
        snapshot = await mcp_client.discover(url, data.token_env)
        hashes = {t["name"]: t["fingerprint"] for t in snapshot["tools"]}
        if any(not hashes.get(n) or hashes[n] != data.fingerprints.get(n) for n in data.allowed):
            raise Conflict("工具定义发生变化，请重新发现后再授权。")
        return registry.save_connection(
            app.state.store,
            name=data.name,
            url=url,
            token_env=data.token_env,
            registry=snapshot,
            allowed=data.allowed,
            enabled=data.enabled,
            sid=sid,
            version=data.version,
        )

    @app.post("/api/mcp/connections", status_code=201)
    async def add(data: ConnectionForm):
        return await save(data)

    @app.put("/api/mcp/connections/{sid}")
    async def edit(sid: str, data: ConnectionForm):
        return await save(data, sid)

    @app.put("/api/mcp/connections/{sid}/enabled")
    def switch(sid: str, data: Toggle):
        return registry.switch_connection(app.state.store, sid, data.version, data.enabled)

    @app.delete("/api/mcp/connections/{sid}")
    def remove(sid: str, version: int = Query(ge=1)):
        return registry.remove_connection(app.state.store, sid, version)

    @app.post("/api/mcp/connections/{sid}/test")
    async def test_tool(sid: str, data: Trial):
        config = registry.connection(app.state.store, sid, data.version, enabled=True)
        start = time.monotonic()
        ok = False
        try:
            result = await mcp_client.invoke(config, data.tool, data.arguments)
            ok = True
            return {**result, "milliseconds": round((time.monotonic() - start) * 1000)}
        finally:
            registry.record(
                app.state.store,
                "",
                "mcp",
                config,
                "test",
                tool=data.tool if data.tool in config["allowed"] else "",
                status="ok" if ok else "failed",
                ms=round((time.monotonic() - start) * 1000),
            )
