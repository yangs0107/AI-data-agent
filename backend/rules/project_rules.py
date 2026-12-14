"""Optional per-project minimum document rules and release requirements, pinned per run."""

import json
import time

from pydantic import BaseModel, Field

from backend.documents.field_rules import FIELD_NAMES, InputError, kind_of

SCHEMA = """
CREATE TABLE IF NOT EXISTS project_requirements(
 project TEXT NOT NULL, version INTEGER NOT NULL,
 require_review INTEGER NOT NULL, redact TEXT NOT NULL, created REAL NOT NULL,
 PRIMARY KEY(project,version));
CREATE VIEW IF NOT EXISTS active_requirements AS
 SELECT p.* FROM project_requirements p JOIN
 (SELECT project,max(version) AS version FROM project_requirements GROUP BY project) v
 ON v.project=p.project AND v.version=p.version;
"""


class Requirements(BaseModel):
    model_config = {"extra": "forbid"}
    version: int = Field(ge=0)
    require_review: bool
    redact: list[str] = Field(max_length=len(FIELD_NAMES))


def _public(row):
    return {
        "version": row["version"] or 0,
        "redact": json.loads(row["redact"] or "[]"),
        "require_review": bool(row["require_review"]),
        "created": row["created"],
    }


def all_settings(db):
    return {row["project"]: _public(row) for row in db.execute("SELECT * FROM active_requirements")}


def summary(settings):
    if not settings:
        return {}
    return {
        "version": settings["version"],
        "document_full_mask": [FIELD_NAMES[k] for k in settings["redact"]],
        "requires_human_review": settings["require_review"],
    }


def snapshot(db, jid):
    row = db.execute(
        """SELECT p.id,r.version,r.require_review,r.redact,r.created
           FROM workspace_sources s JOIN file_projects fp ON fp.job=s.source
           JOIN projects p ON p.id=fp.project
           LEFT JOIN active_requirements r ON r.project=fp.project WHERE s.job=?""",
        (jid,),
    ).fetchone()
    return {"id": row["id"], **_public(row)} if row else None


def current_job(store, job):
    """Bind the current project only for a new claim or inspection. Old versions stay immutable."""
    with store.connection() as db:
        settings = snapshot(db, job["id"])
    config = dict(job["config"])
    if settings:
        config["project"] = settings
    else:
        config.pop("project", None)
    return job | {"config": config}


def ensure_current(db, jid, config):
    from backend.workspace.job_store import Conflict

    if snapshot(db, jid) != config.get("project"):
        raise Conflict("文件所属项目或项目要求发生变化，请重新检查后再生成。")


def forced_fields(config):
    project = set((config.get("project") or {}).get("redact") or ())
    skill = (config.get("skill_contract") or {}).get("constraints", {})
    return project.union(skill.get("redact") or ())


def check_choices(config, selected):
    forced = forced_fields(config)
    refused = [
        FIELD_NAMES[kind_of(k)]
        for k, v in selected.items()
        if kind_of(k) in forced and v != "redact"
    ]
    if refused:
        names = "、".join(dict.fromkeys(refused))
        if config.get("skill_contract"):
            raise InputError(f"当前 Skill 或项目要求{names}全部遮挡，不能降低遮挡级别。")
        raise InputError(f"当前项目要求{names}全部遮挡。请按项目要求生成，或由负责人修改项目要求。")


def effective(policy, config, file_type=None):
    """A project can require stronger masking but cannot relax the workspace treatment."""
    rules = dict(policy.get("rules") or {}) | (config.get("overrides") or {})
    forced = forced_fields(config)
    for key in forced:
        rules[key] = "redact"
    if forced:
        for key in rules:
            if key.startswith("field:") and kind_of(key[6:]) in forced:
                rules[key] = "redact"
    if file_type == "pdf":
        rules = {k: ("redact" if value == "pseudonym" else value) for k, value in rules.items()}
    return rules


def _view(c, pid):
    project = c.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
    if not project:
        raise KeyError(pid)
    history = [
        _public(row)
        for row in c.execute(
            "SELECT * FROM project_requirements WHERE project=? ORDER BY version DESC LIMIT 25",
            (pid,),
        )
    ]
    defaults = {"version": 0, "redact": [], "require_review": False, "created": None}
    return dict(project) | {"current": history[0] if history else defaults, "history": history}


def mount_project_rules(app):
    @app.get("/api/projects/{pid}/requirements")
    def requirements(pid: str):
        with app.state.store.connection() as db:
            return _view(db, pid)

    @app.put("/api/projects/{pid}/requirements")
    def save_requirements(pid: str, data: Requirements):
        from backend.workspace.job_store import Conflict, encode

        if any(k not in FIELD_NAMES for k in data.redact):
            raise InputError("请选择支持的项目字段。")
        ordered = [k for k in FIELD_NAMES if k in data.redact]
        with app.state.store.connection(True) as db:
            view = _view(db, pid)
            current = view["current"]
            if current["version"] != data.version:
                raise Conflict("项目要求已由其他窗口更新，请刷新后核对。")
            if current["redact"] == ordered and current["require_review"] == data.require_review:
                return view
            db.execute(
                "INSERT INTO project_requirements VALUES(?,?,?,?,?)",
                (pid, data.version + 1, data.require_review, encode(ordered), time.time()),
            )
            return _view(db, pid)
