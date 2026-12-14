"""Version-specific release control for every channel, including historical chat results."""

import csv
import io
import json
import time
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from backend.documents.field_rules import InputError, RULE_NAMES, rule_for
from backend.agent.intent_parser import delivery_name, disclosure_safe
from backend.workspace.job_store import Conflict, checksum, encode
from backend.delivery.file_preview import PreviewQuery, preview_response
from backend.rules import project_rules

SCHEMA = """
CREATE TABLE IF NOT EXISTS review_settings(
 id INTEGER PRIMARY KEY CHECK (id=1), enabled INTEGER NOT NULL,version INTEGER NOT NULL);
INSERT OR IGNORE INTO review_settings VALUES(1,0,1);
CREATE TABLE IF NOT EXISTS delivery_reviews(
 id TEXT PRIMARY KEY,job TEXT NOT NULL,path TEXT NOT NULL,digest TEXT NOT NULL,
 created REAL NOT NULL,state TEXT NOT NULL,version INTEGER NOT NULL DEFAULT 1,
 reason TEXT NOT NULL DEFAULT '',policy TEXT NOT NULL,policy_version INTEGER NOT NULL,
 report TEXT NOT NULL,UNIQUE(job,path));
CREATE TABLE IF NOT EXISTS review_events(
 seq INTEGER PRIMARY KEY AUTOINCREMENT,at REAL NOT NULL,review TEXT,filename TEXT NOT NULL,
 action TEXT NOT NULL,reason TEXT NOT NULL,digest TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS review_adjustments(review TEXT PRIMARY KEY, marks TEXT NOT NULL);
CREATE VIEW IF NOT EXISTS delivery_status AS
 SELECT d.id,d.job,d.path,d.digest,d.created,d.version,d.policy,d.policy_version,d.report,
 CASE WHEN r.digest IS NOT NULL THEN 'blocked' ELSE d.state END AS state,
 COALESCE(r.note,d.reason) AS reason
 FROM delivery_reviews d LEFT JOIN output_reviews r ON r.digest=d.digest;
"""

ALLOWED = ("direct", "approved")
STATUS = {
    "pending": "已通过自动核验，等待人工复核。",
    "rejected": "该版本已退回，请按复核意见生成新版。",
    "revoked": "该版本已撤回，不能继续下载。",
    "blocked": "该版本未通过复核，不能下载。",
}


def initialize(db):
    db.executescript(SCHEMA)
    # Prior installations retain access to already released versions. Reopening a workspace
    # cannot change the disposition of any previously registered file.
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chat_outputs'"
    ).fetchone():
        db.execute("""INSERT OR IGNORE INTO delivery_reviews
            (id,job,path,digest,created,state,policy,policy_version,report)
            SELECT o.id,o.job,o.path,o.digest,t.created,'direct',
            COALESCE(json_extract(o.evidence,'$.policy.name'),''),COALESCE(json_extract(o.evidence,'$.policy.version'),0),
            json_extract(o.evidence,'$.report') FROM chat_outputs o
            JOIN chat_turns t ON t.id=o.turn JOIN jobs j ON j.id=o.job
            WHERE json_valid(o.evidence) AND json_extract(o.evidence,'$.report.passed')=1""")
    db.execute("""INSERT OR IGNORE INTO delivery_reviews
            (id,job,path,digest,created,state,policy,policy_version,report)
            SELECT run,id,output,digest,updated,'direct',
            COALESCE(json_extract(config,'$.active_policy.name'),json_extract(policy,'$.name'),''),
            COALESCE(json_extract(config,'$.active_policy.version'),json_extract(policy,'$.version'),0),report
            FROM jobs WHERE state='verified' AND output!='' AND json_extract(report,'$.passed')=1""")


def settings(db):
    row = db.execute("SELECT enabled,version FROM review_settings WHERE id=1").fetchone()
    return {"enabled": bool(row["enabled"]), "version": row["version"]}


def audit(db, action, item=None, reason=""):
    db.execute(
        """INSERT INTO review_events(at,review,filename,action,reason,digest) VALUES(?,?,?,?,?,?)""",
        (
            time.time(),
            item["id"] if item else None,
            disclosure_safe(item["filename"]) if item else "",
            action,
            reason,
            item["digest"] if item else "",
        ),
    )


def register(db, jid, run, output, digest, report):
    # The same file may be revisited by a read-only turn under a different run ID.
    previous = db.execute(
        "SELECT state FROM delivery_status WHERE job=? AND path=? AND digest=?",
        (jid, output, digest),
    ).fetchone()
    if previous:
        return previous["state"]
    if not report.get("passed") or not digest or not output:
        raise Conflict("缺少完整的核验结果。")
    row = db.execute("SELECT filename,policy,config FROM jobs WHERE id=?", (jid,)).fetchone()
    config = json.loads(row["config"])
    project_rules.ensure_current(db, jid, config)
    if base := config.get("base") or config.get("rules_source"):
        parent = db.execute(
            "SELECT path,digest FROM chat_outputs WHERE chat=? AND id=? AND job=? AND revision=?",
            (base["chat"], base["id"], jid, base["revision"]),
        ).fetchone()
        if not parent:
            raise Conflict("本次引用的历史版本已不存在。")
        require_release(db, jid, parent["path"], parent["digest"])
    policy = config.get("active_policy") or json.loads(row["policy"])
    needs_review = (
        settings(db)["enabled"]
        or (config.get("project") or {}).get("require_review")
        or (config.get("skill_contract") or {}).get("constraints", {}).get("review")
        or bool((report.get("extra_terms") or {}).get("unconfirmed"))
        or bool(report.get("review_mask_count"))
        or bool(report.get("agent_review"))
    )
    state = "pending" if needs_review else "direct"
    db.execute(
        """INSERT INTO delivery_reviews(id,job,path,digest,created,state,policy,policy_version,report)
            VALUES(?,?,?,?,?,?,?,?,?)""",
        (
            run,
            jid,
            output,
            digest,
            time.time(),
            state,
            policy["name"],
            policy["version"],
            encode(report),
        ),
    )
    audit(db, state, {"id": run, "filename": row["filename"], "digest": digest})
    return state


def lookup(db, job, path, digest):
    row = db.execute(
        """SELECT s.*,j.filename,j.kind FROM delivery_status s JOIN jobs j ON j.id=s.job
                    WHERE s.job=? AND s.path=? AND s.digest=? AND j.state!='deleting'""",
        (job, path, digest),
    ).fetchone()
    if not row:
        raise Conflict("找不到该版本的核验记录。")
    return row


def require_release(db, job, path, digest, action=None):
    item = lookup(db, job, path, digest)
    if item["state"] not in ALLOWED:
        raise Conflict(STATUS.get(item["state"], "当前版本不可下载。"))
    if action:
        audit(db, action, item)
    return item


def _path(store, item):
    path = store.directory(item["job"]) / item["path"]
    if not path.is_file() or checksum(path) != item["digest"]:
        raise Conflict("副本和核验摘要不一致，请重新生成。")
    return path


def _item(db, rid):
    item = db.execute(
        """SELECT s.*,j.filename,j.kind FROM delivery_status s JOIN jobs j ON j.id=s.job
                       WHERE s.id=? AND j.state!='deleting'""",
        (rid,),
    ).fetchone()
    if not item:
        raise KeyError(rid)
    return item


def _public(row):
    item = dict(row)
    path = item.pop("path")
    item["report"] = json.loads(item["report"])
    evidence = json.loads(item.pop("evidence") or "{}")
    item["model"] = (evidence.get("engine") or {}).get("model")
    rules = project_rules.effective(
        evidence.get("policy") or {}, evidence.get("settings") or {}, evidence.get("format")
    )
    item["methods"] = {
        k: RULE_NAMES[rule_for(k, rules)]
        for k in evidence.get("recognition") or {}
        if rule_for(k, rules) in RULE_NAMES
    }
    item["filename"] = item.pop("published_name") or delivery_name(
        item["filename"], Path(path).suffix
    )
    url = "/api/reviews/" + item["id"]
    item["preview_url"] = url + "/preview" if item["state"] in (*ALLOWED, "pending") else None
    item["download_url"] = url + "/download" if item["state"] in ALLOWED else None
    return item


class ReviewMode(BaseModel):
    enabled: bool
    version: int


class Decision(BaseModel):
    decision: Literal["approved", "rejected", "revoked"]
    version: int
    reason: str = Field(default="", max_length=300)
    marks: list[str] = Field(default_factory=list, max_length=100)


def _export(db):
    data = io.StringIO(newline="")
    writer = csv.writer(data)
    writer.writerow(["时间（本机）", "版本 ID", "文件名", "操作", "说明", "SHA-256"])
    for row in db.execute("SELECT * FROM review_events ORDER BY seq DESC"):
        cells = [
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(row["at"])),
            row["review"] or "",
            row["filename"],
            row["action"],
            row["reason"],
            row["digest"],
        ]
        writer.writerow(
            ["'" + s if s.lstrip().startswith(("=", "+", "-", "@")) else s for s in cells]
        )
    return Response(
        data.getvalue().encode("utf-8-sig"),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=delivery-audit.csv"},
    )


def _stamp(db):
    """Small status probe for a visible review page, without sending file reports."""
    row = db.execute(
        """SELECT
            (SELECT max(seq) FROM review_events),
            (SELECT max(rowid) FROM chat_outputs),
            (SELECT count(*) FROM retained_outputs),
            (SELECT count(*) FROM jobs WHERE state!='deleting'),
            (SELECT max(at) FROM output_reviews)"""
    ).fetchone()
    return ".".join(str(v or 0) for v in row)


def mount_reviews(app):
    @app.get("/api/reviews/changes")
    def changes():
        with app.state.store.connection() as db:
            return {"stamp": _stamp(db)}

    @app.get("/api/reviews")
    def queue():
        with app.state.store.connection() as db:
            db.execute("BEGIN")
            items = [
                _public(row)
                for row in db.execute("""SELECT s.*,j.filename,j.kind,
                  o.chat,o.revision,o.filename AS published_name,
                  CASE WHEN json_valid(o.evidence) THEN o.evidence END AS evidence FROM delivery_status s
                  JOIN jobs j ON j.id=s.job LEFT JOIN published_outputs o ON o.job=s.job AND o.path=s.path
                  WHERE j.state!='deleting' ORDER BY s.created DESC""")
            ]
            events = [
                dict(r)
                for r in db.execute("SELECT * FROM review_events ORDER BY seq DESC LIMIT 200")
            ]
            return {"settings": settings(db), "items": items, "events": events, "stamp": _stamp(db)}

    @app.put("/api/reviews/settings")
    def mode(data: ReviewMode):
        with app.state.store.connection(True) as db:
            if not db.execute(
                """UPDATE review_settings SET enabled=?,version=version+1
                                 WHERE id=1 AND version=?""",
                (data.enabled, data.version),
            ).rowcount:
                raise Conflict("复核设置已更新，请刷新后重试。")
            audit(db, "enabled" if data.enabled else "disabled")
            return settings(db)

    @app.get("/api/reviews/export")
    def export():
        with app.state.store.connection() as db:
            return _export(db)

    @app.post("/api/reviews/{rid}/decision")
    def decide(rid: str, data: Decision):
        reason = data.reason.strip()
        if data.marks:
            if data.decision != "rejected" or len(set(data.marks)) != len(data.marks):
                raise InputError("逐项补遮需要退回重做，不能同时放行。")
            reason = reason or f"将选中的 {len(data.marks)} 处改为全部遮挡"
        if data.decision != "approved" and not reason:
            raise InputError("请填写退回或撤回原因。")
        store = app.state.store
        if data.decision == "approved":
            with store.connection() as db:
                before = _item(db, rid)
            _path(store, before)
        with store.connection(True) as db:
            item = _item(db, rid)
            permitted = ALLOWED if data.decision == "revoked" else ("pending",)
            if item["state"] not in permitted or item["version"] != data.version:
                raise Conflict("该版本的复核状态已变化，请刷新后查看。")
            if data.marks:
                allowed = {h["key"] for h in json.loads(item["report"]).get("review_hits", [])}
                if (
                    not set(data.marks) <= allowed
                    or not db.execute(
                        "SELECT 1 FROM chat_outputs WHERE job=? AND path=? AND digest=?",
                        (item["job"], item["path"], item["digest"]),
                    ).fetchone()
                ):
                    raise InputError("请从该对话版本的复核清单中选择。")
                db.execute("INSERT INTO review_adjustments VALUES(?,?)", (rid, encode(data.marks)))
            db.execute(
                "UPDATE delivery_reviews SET state=?,reason=?,version=version+1 WHERE id=?",
                (data.decision, reason, rid),
            )
            audit(db, data.decision, item, reason)
            return {"id": rid, "version": data.version + 1, "state": data.decision}

    @app.get("/api/reviews/{rid}/{action}")
    def access(rid: str, action: str, options: PreviewQuery):
        if action not in ("preview", "download"):
            raise KeyError(action)
        store = app.state.store
        with store.connection() as db:
            item = _item(db, rid)
        path = _path(store, item)
        with store.connection(True) as db:
            item = _item(db, rid)
            if action == "preview" and item["state"] == "pending":
                audit(db, action, item)
            else:
                require_release(db, item["job"], item["path"], item["digest"], action)
            published = db.execute(
                "SELECT filename FROM published_outputs WHERE job=? AND path=?",
                (item["job"], item["path"]),
            ).fetchone()
        if action == "preview":
            return preview_response(path, item["kind"], options)
        name = published["filename"] if published else delivery_name(item["filename"], path.suffix)
        return FileResponse(
            path,
            media_type="application/octet-stream",
            headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(name, safe="")},
        )
