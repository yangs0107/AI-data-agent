"""Mutate conversation data atomically, keeping file and release ownership independent."""

from backend.workspace.job_store import Conflict

SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_lifecycle (
    chat TEXT PRIMARY KEY, state TEXT NOT NULL CHECK (state IN ('archived','deleted'))
);
CREATE VIEW IF NOT EXISTS chat_history AS
    SELECT c.*, (s.state IS 'archived') AS archived FROM chats c
    LEFT JOIN chat_lifecycle s ON s.chat=c.id WHERE s.state IS NOT 'deleted';

CREATE TABLE IF NOT EXISTS retained_outputs(
    id TEXT PRIMARY KEY, job TEXT NOT NULL, revision INTEGER NOT NULL, filename TEXT NOT NULL,
    path TEXT NOT NULL, digest TEXT NOT NULL, kind TEXT NOT NULL, evidence TEXT NOT NULL,
    created REAL NOT NULL, UNIQUE(job,path)
);
CREATE VIEW IF NOT EXISTS published_outputs AS
    SELECT o.id,o.chat,o.job,o.revision,o.filename,o.path,o.digest,o.kind,o.evidence,t.created
    FROM chat_outputs o JOIN chat_turns t ON t.id=o.turn
    UNION ALL
    SELECT id,NULL,job,revision,filename,path,digest,kind,evidence,created FROM retained_outputs;
"""

TURN_TABLES = (
    "chat_agent_events",
    "chat_models",
    "chat_inspect_only",
    "chat_harness",
    "chat_report_links",
    "chat_rule_requests",
    "chat_plans",
    "chat_work",
    "chat_reused",
    "chat_inspections",
    "turn_stats",
    "chat_bundle_goals",
    "chat_comparisons",
    "chat_locations",
    "chat_value_reports",
    "chat_extra_terms",
    "code_proposals",
    "chat_extension_choices",
    "extension_activity",
    "chat_runs",
)


def require_writable(db, cid):
    state = db.execute("SELECT state FROM chat_lifecycle WHERE chat=?", (cid,)).fetchone()
    if state:
        if state["state"] == "deleted":
            raise KeyError(cid)
        raise Conflict("此对话已归档，请先恢复再继续。")


def require_idle(db, cid):
    if not db.execute("SELECT 1 FROM chats WHERE id=?", (cid,)).fetchone():
        raise KeyError(cid)
    if db.execute(
        """SELECT 1 FROM chat_turns WHERE chat=? AND state='running'
           UNION ALL SELECT 1 FROM jobs j JOIN chat_sources s ON j.id=s.job
           WHERE s.chat=? AND j.state IN ('running','deleting')""",
        (cid, cid),
    ).fetchone():
        raise Conflict("对话仍有任务在执行，请先停止或等待完成。")
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if (
        "automation_runs" in tables
        and db.execute(
            "SELECT 1 FROM automation_runs WHERE chat=? AND state IN ('queued','running')", (cid,)
        ).fetchone()
    ):
        raise Conflict("自动化任务尚未结束，请稍后重试。")
    if (
        "quality_runs" in tables
        and db.execute(
            """SELECT 1 FROM quality_runs q JOIN chat_turns t ON t.id=q.turn
           WHERE t.chat=? AND q.state IN ('queued','running')""",
            (cid,),
        ).fetchone()
    ):
        raise Conflict("本轮质量自检尚未结束，请稍后重试。")
    return tables


def archive(store, cid, archived):
    with store.connection(True) as db:
        require_idle(db, cid)
        if archived:
            db.execute("INSERT OR IGNORE INTO chat_lifecycle VALUES(?,'archived')", (cid,))
        else:
            db.execute("DELETE FROM chat_lifecycle WHERE chat=? AND state='archived'", (cid,))
    return {"id": cid, "archived": archived}


def delete(store, cid):
    with store.connection(True) as db:
        tables = require_idle(db, cid)
        # Only non-conversational evidence is needed to verify retained versions.
        db.execute(
            """INSERT INTO retained_outputs
            SELECT id,job,revision,filename,path,digest,kind,
            json_remove(evidence,'$.settings.base','$.settings.rules_source',
                        '$.settings.extra_terms','$.settings.skill_contract'),created
            FROM published_outputs WHERE chat=?""",
            (cid,),
        )
        if "automation_runs" in tables:
            db.execute("UPDATE automation_runs SET chat='',turn='',note='' WHERE chat=?", (cid,))
        turns = "SELECT id FROM chat_turns WHERE chat=?"
        jobs = "SELECT job FROM chat_sources WHERE chat=?"
        if "quality_runs" in tables:
            db.execute(f"UPDATE quality_runs SET turn=NULL WHERE turn IN ({turns})", (cid,))
        # A library selection is a separate job. Never follow file_origins to other copies.
        db.execute(f"DELETE FROM messages WHERE job IN ({jobs})", (cid,))
        db.execute(
            f"DELETE FROM events WHERE (job,run) IN (SELECT job,run FROM chat_runs WHERE turn IN ({turns}))",
            (cid,),
        )
        db.execute(
            f"""UPDATE jobs SET config=json_remove(config,'$.extra_terms',
            '$.base','$.rules_source','$.skill_contract'),progress=CASE
            WHEN state='verified' THEN '已完成核验' ELSE '' END WHERE id IN ({jobs})""",
            (cid,),
        )
        db.execute(f"DELETE FROM chat_extra_bindings WHERE term_set IN ({turns})", (cid,))
        for table in TURN_TABLES:
            db.execute(f"DELETE FROM {table} WHERE turn IN ({turns})", (cid,))
        for table in ("chat_references", "chat_outputs", "chat_sources", "chat_turns"):
            db.execute(f"DELETE FROM {table} WHERE chat=?", (cid,))
        db.execute("DELETE FROM chats WHERE id=?", (cid,))
        # Stale tabs must not recreate this id on a late POST.
        db.execute("INSERT OR REPLACE INTO chat_lifecycle VALUES(?,'deleted')", (cid,))
    return {"deleted": True}
