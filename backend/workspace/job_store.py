"""Durable, local task state. Each accepted request gets a unique run identifier."""

import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from backend.documents.field_rules import DEFAULT, OPTIONS, PRESETS, InputError
from backend.rules.policy_catalog import apply_snapshot, init_catalog, DESCRIPTIONS
from backend.rules import project_rules
from backend.rules import term_dictionary as vocabulary
from backend.rules import code_rules
from backend.rules import pseudonyms

SCHEMA = """
CREATE TABLE IF NOT EXISTS model_profiles(id TEXT PRIMARY KEY,config TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS output_reviews(digest TEXT PRIMARY KEY,note TEXT NOT NULL,at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS policies(id TEXT PRIMARY KEY, name TEXT NOT NULL, version INTEGER NOT NULL, rules TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, filename TEXT NOT NULL, kind TEXT NOT NULL, ext TEXT NOT NULL,
 created REAL NOT NULL, updated REAL NOT NULL, state TEXT NOT NULL, policy TEXT NOT NULL, config TEXT NOT NULL,
 meta TEXT NOT NULL, runtime TEXT NOT NULL DEFAULT '', run TEXT NOT NULL DEFAULT '', progress TEXT NOT NULL DEFAULT '',
 output TEXT NOT NULL DEFAULT '', digest TEXT NOT NULL DEFAULT '', report TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT, job TEXT NOT NULL, run TEXT NOT NULL,
 at REAL NOT NULL, name TEXT NOT NULL, note TEXT NOT NULL, ms INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS event_job ON events(job,seq);
CREATE TABLE IF NOT EXISTS messages(seq INTEGER PRIMARY KEY AUTOINCREMENT, job TEXT NOT NULL, role TEXT NOT NULL, body TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS message_job ON messages(job,seq);
CREATE TABLE IF NOT EXISTS job_execution(job TEXT PRIMARY KEY, run TEXT NOT NULL, started REAL NOT NULL);
"""


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def checksum(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def checked_source(store, job, *, content=None):
    """Match a new job to the bytes that were indexed. Old records may only have a size."""
    path = store.directory(job["id"]) / ("source." + job["ext"])
    meta = job.get("meta") or {}
    try:
        size = len(content) if content is not None else path.stat().st_size
        if meta.get("bytes", size) != size:
            raise Conflict("源文件大小已变化，请重新添加原件。")
        if meta.get("source_digest"):
            actual = hashlib.sha256(content).hexdigest() if content is not None else checksum(path)
            if actual != meta["source_digest"]:
                raise Conflict("源文件与建档时的摘要不一致，请重新添加原件。")
    except OSError as exc:
        raise Conflict("源文件无法读取，请重新添加原件。") from exc
    return path


class Conflict(InputError):
    pass


@dataclass(frozen=True)
class PreparedJob:
    jid: str
    filename: str
    kind: str
    ext: str
    policy: dict
    config: dict
    meta: dict
    origin: str | None


class Store:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = self.root / "workbench.db"
        with self.connection() as c:
            from backend.extensions import registry

            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(SCHEMA)
            registry.initialize(c)
            c.executescript(vocabulary.SCHEMA + code_rules.SCHEMA + pseudonyms.SCHEMA)
            c.executemany(
                "INSERT OR IGNORE INTO policies VALUES(?,?,1,?)",
                [(key, name, encode(rules)) for key, name, rules in PRESETS],
            )
            for key, _, template in PRESETS:
                c.execute(
                    "UPDATE policies SET rules=json_set(rules,'$.plate',?),version=version+1 WHERE id=? AND version=1 AND json_type(rules,'$.plate') IS NULL",
                    (template["plate"], key),
                )
            init_catalog(c)
            from backend.delivery.release_review import initialize

            initialize(c)

    @contextmanager
    def connection(self, write=False):
        c = sqlite3.connect(self.db, timeout=15)
        c.row_factory = sqlite3.Row
        try:
            if write:
                c.execute("BEGIN IMMEDIATE")
            yield c
            c.commit()
        finally:
            c.close()

    def recover(self):
        with self.connection(True) as c:
            c.execute(
                "UPDATE jobs SET state='failed', progress='服务重启，可重新执行', updated=? WHERE state='running'",
                (time.time(),),
            )

    def flagged(self, digest):
        with self.connection() as c:
            row = c.execute("SELECT note FROM output_reviews WHERE digest=?", (digest,)).fetchone()
            return row["note"] if row else None

    def directory(self, jid):
        if len(jid) != 32 or any(ch not in "0123456789abcdef" for ch in jid):
            raise KeyError(jid)
        return self.root / "jobs" / jid

    def policies(self):
        with self.connection() as c:
            return [
                dict(r) | {"rules": json.loads(r["rules"])}
                for r in c.execute("SELECT * FROM policies ORDER BY rowid")
            ]

    def save_policy(self, pid, name, rules, version):
        if (
            not name.strip()
            or len(name.strip()) > 60
            or any(
                (k not in DEFAULT and not (k.startswith("field:") and 6 < len(k) <= 86))
                or v not in OPTIONS.get(k, OPTIONS["unknown"])
                for k, v in rules.items()
            )
        ):
            raise InputError("请输入有效规则名称，并使用字段允许的处理方式。")
        with self.connection(True) as c:
            if pid:
                if pid == "standard":
                    existing = c.execute("SELECT rules FROM policies WHERE id=?", (pid,)).fetchone()
                    if existing:
                        rules = {
                            k: v
                            for k, v in json.loads(existing["rules"]).items()
                            if k.startswith("field:")
                        } | rules
                changed = c.execute(
                    "UPDATE policies SET name=?,rules=?,version=version+1 WHERE id=? AND version=?",
                    (name.strip(), encode(rules), pid, version),
                ).rowcount
                if not changed:
                    raise Conflict("规则版本已变化，请刷新规则列表。")
            else:
                pid = uuid.uuid4().hex
                c.execute(
                    "INSERT INTO policies VALUES(?,?,1,?)", (pid, name.strip(), encode(rules))
                )
            if pid == "standard":
                for field in OPTIONS:
                    c.execute(
                        "UPDATE workspace_rules SET enabled=?,method=COALESCE(?,method),description=COALESCE(?,description),version=version+1 WHERE target=? AND (enabled!=? OR method!=COALESCE(?,method))",
                        (
                            field in rules,
                            rules.get(field),
                            DESCRIPTIONS.get(rules.get(field)),
                            field,
                            field in rules,
                            rules.get(field),
                        ),
                    )
        return pid

    @staticmethod
    def _snapshot(c, pid, kind, config):
        policy = c.execute("SELECT * FROM policies WHERE id=?", (pid,)).fetchone()
        if policy is None:
            raise InputError("请选择已有规则。")
        snap = dict(policy) | {"rules": json.loads(policy["rules"])}
        apply_snapshot(c, snap, kind, config)
        return snap

    def prepare_job(self, jid, filename, kind, ext, pid, config, meta, origin=None, summarize=None):
        """Analyze with a coherent read snapshot. No writer lock during parsing or OCR."""
        with self.connection() as db:
            db.execute("BEGIN")
            snap = self._snapshot(db, pid, kind, config)
            terms = vocabulary.active(db)
        if terms:
            snap["vocabulary"] = terms.snapshot
            if terms.code_snapshot:
                snap["code_rules"] = terms.code_snapshot
            filename = terms.hide(filename)
        if summarize:
            meta.update(summarize(snap, terms))
        return PreparedJob(jid, filename, kind, ext, snap, config, meta, origin)

    def create(self, jid, filename, kind, ext, pid, config, meta, origin=None, summarize=None):
        staged = self.prepare_job(jid, filename, kind, ext, pid, config, meta, origin, summarize)
        with self.connection(True) as c:
            self.insert_job(c, staged)

    def insert_job(self, c, staged):
        """Commit only if the current scene, rules and dictionary still match the analysis."""
        jid, origin, meta = staged.jid, staged.origin, staged.meta
        snap, config = staged.policy, staged.config
        current = self._snapshot(c, snap["id"], staged.kind, dict(config))
        ready_terms = [(v["id"], v["version"]) for v in snap.get("vocabulary", [])]
        terms = c.execute("SELECT id,version FROM current_terms WHERE enabled=1 ORDER BY id")
        ready_codes = [(v["id"], v["version"]) for v in snap.get("code_rules", [])]
        current_codes = c.execute(
            "SELECT id,version FROM current_codes WHERE enabled=1 ORDER BY id"
        )
        if (
            current != {k: v for k, v in snap.items() if k not in ("vocabulary", "code_rules")}
            or ready_terms != [tuple(r) for r in terms]
            or ready_codes != [tuple(r) for r in current_codes]
        ):
            raise Conflict("文件识别期间规则或词库已更新，请重新提交以应用新版本。")
        now = time.time()
        if origin:
            previous = c.execute(
                """SELECT z.source,json_extract(j.meta,'$.source_digest') AS digest
                   FROM workspace_sources z JOIN jobs j ON j.id=z.job
                   WHERE z.job=? AND j.state!='deleting'""",
                (origin,),
            ).fetchone()
            if not previous:
                raise InputError("关联源文件已移除。")
            if previous["digest"] and previous["digest"] != meta.get("source_digest"):
                raise InputError("关联原件内容发生变化，请重新上传并核对。")
            c.execute("INSERT INTO file_origins VALUES(?,?)", (jid, previous["source"]))
        c.execute(
            "INSERT INTO jobs(id,filename,kind,ext,created,updated,state,policy,config,meta) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                jid,
                staged.filename,
                staged.kind,
                staged.ext,
                now,
                now,
                "ready",
                encode(snap),
                encode(config),
                encode(meta),
            ),
        )

    def list_jobs(self):
        with self.connection() as c:
            return [
                dict(r)
                for r in c.execute(
                    "SELECT id,filename,kind,ext,state,created,updated FROM jobs ORDER BY created DESC"
                )
            ]

    def library_files(self):
        """Return one selectable file per original, excluding internal working copies."""
        from backend.workspace.file_library import sources

        with self.connection() as c:
            return sources(c)

    def get(self, jid):
        with self.connection() as c:
            row = c.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
            if row is None:
                raise KeyError(jid)
            job = dict(row)
            for k in ("meta", "config", "policy", "report"):
                job[k] = json.loads(job[k])
            job["events"] = [
                dict(x)
                for x in c.execute(
                    "SELECT at,run,name,note,ms FROM events WHERE job=? ORDER BY seq", (jid,)
                )
            ]
            job["messages"] = [
                dict(x)
                for x in c.execute(
                    "SELECT role,body FROM messages WHERE job=? ORDER BY seq", (jid,)
                )
            ]
            return job

    def claim(self, jid, mode, message, config, expected_run, *, selection=None):
        run = uuid.uuid4().hex
        with self.connection(True) as c:
            row = c.execute("SELECT state,run,config FROM jobs WHERE id=?", (jid,)).fetchone()
            if row is None:
                raise KeyError(jid)
            if row["state"] == "running":
                raise Conflict("此任务正在执行。")
            if row["state"] == "deleting":
                raise Conflict("此任务正在清理。")
            if row["run"] != expected_run:
                raise Conflict("任务已更新，请刷新后继续。")
            project_rules.ensure_current(c, jid, config)
            if selection:
                from backend.workspace.file_library import validate_selection

                validate_selection(c, [selection])
                if not c.execute(
                    "SELECT 1 FROM workspace_sources WHERE job=? AND source=?",
                    (jid, selection["source"]),
                ).fetchone():
                    raise Conflict("本轮选中的源文件已变化，请重新选择。")
            if row["state"] != "verified" or json.loads(row["config"]) != config:
                c.execute("UPDATE jobs SET output='',digest='',report='{}' WHERE id=?", (jid,))
            c.execute(
                "UPDATE jobs SET state='running',runtime=?,run=?,config=?,updated=?,progress='排队中' WHERE id=?",
                (mode, run, encode(config), time.time(), jid),
            )
            c.execute("INSERT INTO messages(job,role,body) VALUES(?,'user',?)", (jid, message))
        return run

    def begin_execution(self, jid, run, mode):
        """Ignore stale, duplicate and already-completed queue entries across processes."""
        with self.connection(True) as db:
            return (
                db.execute(
                    """INSERT INTO job_execution(job,run,started)
                   SELECT id,run,? FROM jobs
                   WHERE id=? AND run=? AND run!='' AND state='running' AND runtime=?
                   ON CONFLICT(job) DO UPDATE SET run=excluded.run,started=excluded.started
                   WHERE job_execution.run<>excluded.run""",
                    (time.time(), jid, run, mode),
                ).rowcount
                == 1
            )

    def event(self, jid, run, name, note, ms=0):
        with self.connection(True) as c:
            c.execute(
                "INSERT INTO events(job,run,at,name,note,ms) VALUES(?,?,?,?,?,?)",
                (jid, run, time.time(), name, note, ms),
            )

    def progress(self, jid, run, note):
        with self.connection(True) as c:
            c.execute(
                "UPDATE jobs SET progress=?,updated=? WHERE id=? AND run=? AND state='running'",
                (note, time.time(), jid, run),
            )

    def finish(self, jid, run, state, body, report, output="", digest=""):
        with self.connection(True) as c:
            count = c.execute(
                "UPDATE jobs SET state=?,progress=?,report=?,output=?,digest=?,updated=? WHERE id=? AND run=? AND state='running'",
                (state, body, encode(report), output, digest, time.time(), jid, run),
            ).rowcount
            if count:
                if state == "verified":
                    from backend.delivery.release_review import register, STATUS

                    release = register(c, jid, run, output, digest, report)
                    if release in STATUS:
                        body = STATUS[release]
                        c.execute("UPDATE jobs SET progress=? WHERE id=?", (body, jid))
                c.execute(
                    "INSERT INTO messages(job,role,body) VALUES(?,'assistant',?)", (jid, body)
                )
