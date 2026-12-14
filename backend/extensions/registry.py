"""Workspace-local extension catalog. Use immutable skill versions and explicit tool approvals."""

import json
import re
import time
import uuid

from backend.documents.field_rules import InputError
from backend.extensions.skill_package import parse
from backend.workspace.job_store import Conflict, encode


SCHEMA = """
CREATE TABLE IF NOT EXISTS skills(
    id TEXT PRIMARY KEY,name TEXT UNIQUE NOT NULL,version INTEGER NOT NULL,
    mode TEXT NOT NULL,updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS skill_revisions(
    skill TEXT NOT NULL,version INTEGER NOT NULL,source TEXT NOT NULL,docs TEXT NOT NULL,
    summary TEXT NOT NULL,created REAL NOT NULL,PRIMARY KEY(skill,version));
CREATE TABLE IF NOT EXISTS mcp_connections(
    id TEXT PRIMARY KEY,name TEXT NOT NULL COLLATE NOCASE UNIQUE,url TEXT NOT NULL,token_env TEXT NOT NULL,
    enabled INTEGER NOT NULL,version INTEGER NOT NULL,registry TEXT NOT NULL,allowed TEXT NOT NULL,
    updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS chat_extension_choices(
    turn TEXT PRIMARY KEY, selection TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS extension_activity(
    seq INTEGER PRIMARY KEY AUTOINCREMENT,turn TEXT NOT NULL,kind TEXT NOT NULL,item TEXT NOT NULL,
    label TEXT NOT NULL,version INTEGER NOT NULL,action TEXT NOT NULL,tool TEXT NOT NULL,
    status TEXT NOT NULL,ms INTEGER NOT NULL,at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS extension_activity_by_turn ON extension_activity(turn,seq);
CREATE INDEX IF NOT EXISTS extension_activity_by_item ON extension_activity(item,seq);
"""


def initialize(db):
    db.executescript(SCHEMA)


def record(store, tid, kind, config, action, *, tool="", status="ok", ms=0):
    """History contains labels and outcome only. No parameters, documents or server response."""
    label = config.get("title") or config["name"]
    with store.connection(True) as db:
        db.execute(
            "INSERT INTO extension_activity(turn,kind,item,label,version,action,tool,status,ms,at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                tid,
                kind,
                config["id"],
                label,
                config["version"],
                action,
                tool,
                status,
                ms,
                time.time(),
            ),
        )


def save_selection(store, tid, selection):
    """Only references, never parameters. Another turn needs a new confirmation."""
    if not selection["skill"] and not selection["tools"]:
        return
    with store.connection(True) as db:
        db.execute(
            "INSERT INTO chat_extension_choices(turn,selection) VALUES(?,?) ON CONFLICT(turn) DO UPDATE SET selection=excluded.selection",
            (tid, encode(selection)),
        )


def attach_history(db, cid, by_turn):
    for row in db.execute(
        """SELECT e.turn,e.selection FROM chat_extension_choices e
        JOIN chat_turns t ON t.id=e.turn WHERE t.chat=?""",
        (cid,),
    ):
        by_turn[row["turn"]]["requested_extensions"] = json.loads(row["selection"])
    for row in db.execute(
        """SELECT a.turn,a.kind,a.item,a.label,a.version,a.action,a.tool,a.status,a.ms
        FROM extension_activity a JOIN chat_turns t ON t.id=a.turn WHERE t.chat=? ORDER BY a.seq""",
        (cid,),
    ):
        event = dict(row)
        by_turn[event.pop("turn")].setdefault("extensions", []).append(event)


def activity(store):
    with store.connection() as db:
        return [
            dict(r)
            for r in db.execute("""SELECT a.kind,a.label,a.item,a.version,a.action,a.tool,a.status,
               a.ms,a.at,a.turn,t.chat FROM extension_activity a LEFT JOIN chat_turns t ON t.id=a.turn
               ORDER BY a.seq DESC LIMIT 50""")
        ]


def _skill(row):
    return dict(
        id=row["id"],
        version=row["version"],
        mode=row["mode"],
        updated=row["updated"],
        **json.loads(row["summary"]),
    )


def skills(store):
    with store.connection() as db:
        return [
            _skill(r)
            for r in db.execute("""SELECT s.*,r.summary FROM skills s
            JOIN skill_revisions r ON s.id=r.skill AND r.version=s.version ORDER BY s.updated DESC""")
        ]


def skill_detail(store, sid, version=None):
    with store.connection() as db:
        current = db.execute("SELECT * FROM skills WHERE id=?", (sid,)).fetchone()
        if not current:
            raise InputError("Skill 已移除，请重新选择。")
        rev = db.execute(
            "SELECT * FROM skill_revisions WHERE skill=? AND version=?",
            (sid, version or current["version"]),
        ).fetchone()
        if not rev:
            raise InputError("该 Skill 版本不可用，请重新选择。")
        versions = [
            dict(r)
            for r in db.execute(
                "SELECT version,created FROM skill_revisions WHERE skill=? ORDER BY version DESC LIMIT 100",
                (sid,),
            )
        ]
        return _skill(dict(current) | {"summary": rev["summary"]}) | dict(
            revision=rev["version"],
            source=rev["source"],
            files=json.loads(rev["docs"]),
            versions=versions,
        )


def active_package(store, sid, version):
    detail = skill_detail(store, sid)
    if detail["mode"] == "off":
        raise InputError("该 Skill 已停用，请启用后重新选择。")
    if detail["version"] != version:
        raise Conflict("Skill 已更新，请复核最新指令并重新选择。")
    return parse(detail["source"], detail["files"])


def save_skill(store, package, mode, *, sid=None, version=0):
    if mode not in ("manual", "auto", "off"):
        raise InputError("请指定 Skill 的启用方式。")
    when = time.time()
    with store.connection(True) as db:
        owner = db.execute("SELECT id FROM skills WHERE name=?", (package.name,)).fetchone()
        if sid:
            row = db.execute("SELECT * FROM skills WHERE id=?", (sid,)).fetchone()
            if not row or row["version"] != version:
                raise Conflict("Skill 已变化，请刷新后重试。")
            if package.name != row["name"]:
                raise InputError("不能更改已发布的标识，使用复制新增。")
            db.execute(
                "UPDATE skills SET version=version+1,mode=?,updated=? WHERE id=?", (mode, when, sid)
            )
        else:
            if owner:
                raise Conflict("Skill 标识已存在，请编辑原条目或更换标识。")
            if db.execute("SELECT COUNT(*) FROM skills").fetchone()[0] >= 100:
                raise InputError("工作区最多保存 100 项 Skill。")
            sid = uuid.uuid4().hex
            version = 0
            db.execute("INSERT INTO skills VALUES(?,?,?,?,?)", (sid, package.name, 1, mode, when))
        db.execute(
            "INSERT INTO skill_revisions VALUES(?,?,?,?,?,?)",
            (
                sid,
                version + 1,
                package.source,
                encode(package.files),
                encode(package.summary()),
                when,
            ),
        )
    return skill_detail(store, sid)


def set_skill_mode(store, sid, mode, version):
    current = skill_detail(store, sid)
    if version != current["version"]:
        raise Conflict("Skill 已变化，请重新选择。")
    if mode == current["mode"]:
        return current
    return save_skill(
        store, parse(current["source"], current["files"]), mode, sid=sid, version=version
    )


def remove_skill(store, sid, version):
    with store.connection(True) as db:
        if db.execute("DELETE FROM skills WHERE id=? AND version=?", (sid, version)).rowcount != 1:
            raise Conflict("Skill 已变化，请刷新后重试。")
        db.execute("DELETE FROM skill_revisions WHERE skill=?", (sid,))
    return {"deleted": True}


def _connection(row):
    result = dict(row)
    registry = json.loads(result.pop("registry"))
    result.update(registry, enabled=bool(row["enabled"]), allowed=json.loads(row["allowed"]))
    return result


def connections(store):
    with store.connection() as db:
        return [
            _connection(row)
            for row in db.execute("SELECT * FROM mcp_connections ORDER BY updated DESC")
        ]


def connection(store, sid, version=None, *, enabled=False):
    with store.connection() as db:
        row = db.execute("SELECT * FROM mcp_connections WHERE id=?", (sid,)).fetchone()
    if not row:
        raise InputError("MCP 服务已移除，请重新选择。")
    if version is not None and row["version"] != version:
        raise Conflict("MCP 配置发生变化，请刷新后确认工具。")
    if enabled and not row["enabled"]:
        raise InputError("该 MCP 服务已停用。")
    return _connection(row)


def save_connection(
    store, *, name, url, token_env, registry, allowed, enabled, sid=None, version=0
):
    name = name.strip()
    if not 1 <= len(name) <= 48 or re.search(r"[\x00-\x1f]", name):
        raise InputError("请填写 1–48 字的 MCP 服务名称。")
    allowed = sorted(set(allowed))
    if len(allowed) > 24:
        raise InputError("每项服务最多授权 24 个工具。")
    supported = {t["name"] for t in registry["tools"] if t["usable"]}
    if not set(allowed) <= supported:
        raise InputError("工具列表已变化或包含不兼容的工具。请重新发现。")
    if enabled and not allowed:
        raise InputError("启用前至少选择一个已确认的查询工具。")
    with store.connection(True) as db:
        if db.execute(
            "SELECT 1 FROM mcp_connections WHERE name=? AND id!=?", (name, sid or "")
        ).fetchone():
            raise Conflict("服务名称重复，请改用其他名称。")
        values = (
            name,
            url,
            token_env,
            int(enabled),
            encode(registry),
            encode(allowed),
            time.time(),
        )
        if sid:
            changed = db.execute(
                """UPDATE mcp_connections SET name=?,url=?,token_env=?,enabled=?,registry=?,
                    allowed=?,updated=?,version=version+1 WHERE id=? AND version=?""",
                (*values, sid, version),
            ).rowcount
            if not changed:
                raise Conflict("MCP 服务已变化，请刷新后重试。")
        else:
            if db.execute("SELECT COUNT(*) FROM mcp_connections").fetchone()[0] >= 40:
                raise InputError("工作区最多保存 40 项 MCP 服务。")
            sid = uuid.uuid4().hex
            db.execute(
                """INSERT INTO mcp_connections(name,url,token_env,enabled,registry,allowed,updated,id,version)
               VALUES(?,?,?,?,?,?,?,?,1)""",
                (*values, sid),
            )
    return connection(store, sid)


def switch_connection(store, sid, version, enabled):
    with store.connection(True) as db:
        row = db.execute(
            "SELECT allowed FROM mcp_connections WHERE id=? AND version=?", (sid, version)
        ).fetchone()
        if not row:
            raise Conflict("MCP 配置已变化，请刷新后重试。")
        if enabled and not json.loads(row["allowed"]):
            raise InputError("请先编辑服务并选择允许的工具。")
        db.execute(
            "UPDATE mcp_connections SET enabled=?,updated=?,version=version+1 WHERE id=?",
            (int(enabled), time.time(), sid),
        )
    return connection(store, sid)


def remove_connection(store, sid, version):
    with store.connection(True) as db:
        if (
            db.execute(
                "DELETE FROM mcp_connections WHERE id=? AND version=?", (sid, version)
            ).rowcount
            != 1
        ):
            raise Conflict("MCP 配置已变化，请刷新后重试。")
    return {"deleted": True}
