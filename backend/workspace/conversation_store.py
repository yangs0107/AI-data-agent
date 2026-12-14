"""Persistent conversations, idempotent submissions and immutable verified downloads."""

import json
import threading
import time
import uuid
from contextlib import contextmanager

from backend.agent.cancellation import TurnCancelled, stop_event
from backend.agent import batch_goal
from backend.extensions import registry
from backend.agent.intent_parser import delivery_name
from backend.documents.field_rules import InputError, field_id, rule_for, options_for
from backend.workspace.job_store import Conflict, checksum, encode
from backend.delivery.release_review import require_release
from backend.workspace import usage_metrics as operations, chat_lifecycle
from backend.rules import project_rules
from backend.rules import code_rules
from backend.agent import task_plan
from backend.agent import resume
from backend.inspection.content_inspection import document_coverage
from backend.delivery import delivery_receipts as receipts
from backend.inspection import hit_locations as findings
from backend.inspection import value_matching
from backend.workspace import file_references as references
from backend.rules import attachment_terms as extra_terms
from backend.agent import execution_budget as harness

SCHEMA = """
CREATE TABLE IF NOT EXISTS chats(id TEXT PRIMARY KEY, title TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS chat_turns(id TEXT PRIMARY KEY, chat TEXT NOT NULL, client_key TEXT NOT NULL,
 created REAL NOT NULL, mode TEXT NOT NULL, question TEXT NOT NULL, state TEXT NOT NULL, answer TEXT NOT NULL DEFAULT '',
 scope TEXT NOT NULL DEFAULT '[]', UNIQUE(chat,client_key));
CREATE INDEX IF NOT EXISTS chat_turn_order ON chat_turns(chat,created);
CREATE TABLE IF NOT EXISTS chat_sources(chat TEXT NOT NULL, job TEXT PRIMARY KEY, added_in TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS chat_source_owner ON chat_sources(chat);
CREATE TABLE IF NOT EXISTS chat_runs(turn TEXT NOT NULL, job TEXT NOT NULL, run TEXT NOT NULL, PRIMARY KEY(job,run));
CREATE INDEX IF NOT EXISTS chat_runs_by_turn ON chat_runs(turn);
CREATE TABLE IF NOT EXISTS chat_agent_events(seq INTEGER PRIMARY KEY AUTOINCREMENT, turn TEXT NOT NULL, at REAL NOT NULL,
 name TEXT NOT NULL, note TEXT NOT NULL, ms INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS chat_agent_events_turn ON chat_agent_events(turn,seq);
CREATE TABLE IF NOT EXISTS chat_models(turn TEXT PRIMARY KEY,provider TEXT NOT NULL,model TEXT NOT NULL,protocol TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS chat_inspect_only(turn TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS chat_harness(turn TEXT PRIMARY KEY,stats TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS chat_report_links(turn TEXT NOT NULL,report TEXT NOT NULL,PRIMARY KEY(turn,report));
CREATE TABLE IF NOT EXISTS chat_rule_requests(turn TEXT PRIMARY KEY,field_rules TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS chat_outputs(id TEXT PRIMARY KEY, chat TEXT NOT NULL, turn TEXT NOT NULL, job TEXT NOT NULL,
 revision INTEGER NOT NULL, filename TEXT NOT NULL, path TEXT NOT NULL, digest TEXT NOT NULL, kind TEXT NOT NULL,
 evidence TEXT NOT NULL, UNIQUE(job,revision), UNIQUE(job,path));
CREATE INDEX IF NOT EXISTS chat_output_owner ON chat_outputs(chat,turn);
CREATE TABLE IF NOT EXISTS chat_plans(
 turn TEXT PRIMARY KEY, action TEXT NOT NULL DEFAULT '', cancelling INTEGER NOT NULL DEFAULT 0,
 suggestions TEXT NOT NULL DEFAULT '[]');
CREATE TABLE IF NOT EXISTS chat_work(
 turn TEXT NOT NULL, job TEXT NOT NULL, action TEXT NOT NULL, state TEXT NOT NULL,
 detail TEXT NOT NULL, request TEXT NOT NULL, PRIMARY KEY(turn,job));
CREATE TABLE IF NOT EXISTS chat_reused(turn TEXT NOT NULL,output TEXT NOT NULL,PRIMARY KEY(turn,output));
CREATE TABLE IF NOT EXISTS chat_inspections(turn TEXT NOT NULL,job TEXT NOT NULL,observations TEXT NOT NULL,
 PRIMARY KEY(turn,job));
"""


def valid_id(value):
    if (
        not isinstance(value, str)
        or len(value) != 32
        or any(c not in "0123456789abcdef" for c in value)
    ):
        raise InputError("对话标识无效。")


def unfinished(chat):
    """Latest outstanding request per source, independent of the model's short history."""
    pending = {}
    for index, turn in enumerate(chat["turns"], 1):
        if turn.get("action") == "cancel_pending":
            pending.clear()
            continue
        for item in turn.get("work_items", []):
            jid = item["job"]
            if item["state"] in ("failed", "needs_input", "cancelled"):
                pending[jid] = (index, turn["id"], item)
            elif item["state"] in (
                "verified",
                "pending",
                "approved",
                "rejected",
                "revoked",
                "blocked",
            ):
                pending.pop(jid, None)
            elif (
                item["state"] == "answered"
                and jid in pending
                and pending[jid][2]["action"] == "inspect"
            ):
                pending.pop(jid)
    return pending


def questions(missing, ext=None):
    """One answer per policy key, even if a file uses more than one column alias."""
    groups = {}
    for name in missing:
        key = field_id(name)
        entry = groups.setdefault(key, {"names": [], "options": options_for(name, ext)})
        entry["names"].append(name)
    return list(groups.values())


class Conversations:
    def __init__(self, store, *, initialize=True):
        self.store = store
        self.active = {}
        self.lock = threading.Lock()
        if initialize:
            with store.connection() as c:
                c.executescript(
                    SCHEMA
                    + chat_lifecycle.SCHEMA
                    + operations.SCHEMA
                    + batch_goal.SCHEMA
                    + receipts.SCHEMA
                    + findings.SCHEMA
                    + value_matching.SCHEMA
                    + extra_terms.SCHEMA
                    + references.SCHEMA
                )

    def recover(self):
        with self.store.connection(True) as c:
            c.execute("""UPDATE chat_turns SET state='cancelled',answer='任务已停止。'
                       WHERE state='running' AND id IN (SELECT turn FROM chat_plans WHERE cancelling=1)""")
            c.execute("UPDATE chat_plans SET cancelling=0 WHERE cancelling=1")
            c.execute(
                "UPDATE chat_turns SET state='failed', answer='上次处理因服务重启而中断。发送“继续”可重新处理。' WHERE state='running'"
            )
            c.execute("""UPDATE chat_work SET state='verified', detail='已核验'
                       WHERE state='running' AND EXISTS(SELECT 1 FROM chat_outputs o
                       WHERE o.turn=chat_work.turn AND o.job=chat_work.job)""")
            c.execute("""UPDATE chat_work SET state=CASE WHEN turn IN
                       (SELECT id FROM chat_turns WHERE state='cancelled') THEN 'cancelled' ELSE 'failed' END,
                       detail='处理已中断' WHERE state IN ('queued','running')""")

    def history(self, archived=False):
        with self.store.connection() as c:
            return [
                dict(r)
                for r in c.execute(
                    "SELECT * FROM chat_history WHERE archived=? ORDER BY updated DESC",
                    (int(archived),),
                )
            ]

    def reserve(self, cid, key, question, mode, *, inspect_only=False):
        valid_id(cid)
        valid_id(key)
        now = time.time()
        with self.store.connection(True) as c:
            chat_lifecycle.require_writable(c, cid)
            prior = c.execute(
                "SELECT id FROM chat_turns WHERE chat=? AND client_key=?", (cid, key)
            ).fetchone()
            if prior:
                return prior["id"], False
            if c.execute(
                "SELECT 1 FROM chat_turns WHERE chat=? AND state='running'", (cid,)
            ).fetchone():
                raise Conflict("上一条消息还在处理中。")
            title = " ".join(question.split())[:36] or "附件脱敏"
            c.execute("INSERT OR IGNORE INTO chats VALUES(?,?,?,?)", (cid, title, now, now))
            c.execute("UPDATE chats SET updated=? WHERE id=?", (now, cid))
            tid = uuid.uuid4().hex
            c.execute(
                "INSERT INTO chat_turns(id,chat,client_key,created,mode,question,state) VALUES(?,?,?,?,?,?,'running')",
                (tid, cid, key, now, mode, question),
            )
            c.execute("INSERT INTO chat_plans(turn) VALUES(?)", (tid,))
            c.execute("INSERT INTO turn_stats(turn) VALUES(?)", (tid,))
            if inspect_only:
                c.execute("INSERT INTO chat_inspect_only(turn) VALUES(?)", (tid,))
            return tid, True

    @contextmanager
    def running(self, tid):
        signal = threading.Event()
        with self.lock:
            self.active[tid] = signal
        token = stop_event.set(signal)
        try:
            with self.store.connection() as c:
                row = c.execute(
                    """SELECT p.cancelling,t.state FROM chat_plans p JOIN chat_turns t ON t.id=p.turn
                    WHERE p.turn=?""",
                    (tid,),
                ).fetchone()
            if not row or row["cancelling"] or row["state"] != "running":
                raise TurnCancelled
            with operations.measure(self.store, tid):
                yield
        finally:
            stop_event.reset(token)
            with self.lock:
                self.active.pop(tid, None)

    def cancel(self, cid, tid):
        with self.store.connection(True) as c:
            row = c.execute(
                "SELECT state FROM chat_turns WHERE chat=? AND id=?", (cid, tid)
            ).fetchone()
            if not row:
                raise KeyError(tid)
            if row["state"] != "running":
                return row["state"]
            c.execute("UPDATE chat_plans SET cancelling=1 WHERE turn=?", (tid,))
        with self.lock:
            signal = self.active.get(tid)
            if signal:
                signal.set()
        if signal is None:
            # A queued turn must release its conversation immediately, even if both workers are busy.
            self.finish(cid, tid, "已停止。", "cancelled")
            return "cancelled"
        return "cancelling"

    @staticmethod
    def _require_delivery(db, tid):
        if db.execute("SELECT 1 FROM chat_inspect_only WHERE turn=?", (tid,)).fetchone():
            raise InputError("本轮仅检查，未授权生成或取回副本。")

    def lock_inspection(self, tid):
        with self.store.connection(True) as db:
            db.execute(
                "INSERT OR IGNORE INTO chat_inspect_only(turn) SELECT id FROM chat_turns WHERE id=? AND state='running'",
                (tid,),
            )

    def plan(self, tid, action, steps=()):
        with self.store.connection(True) as c:
            if action not in (
                "inspect",
                "answer",
                "clarify",
                "await_file",
                "cancel_pending",
            ) or any(s["action"] != "inspect" for s in steps):
                self._require_delivery(c, tid)
            c.execute("UPDATE chat_plans SET action=? WHERE turn=?", (action, tid))
            if steps:
                execution = task_plan.TaskPlan.compile(action, steps)
                batch_goal.persist(c, tid, steps)
                resume.pin(c, tid, steps)
                c.execute(
                    "UPDATE chat_turns SET scope=? WHERE id=?",
                    (encode([s["job"] for s in steps]), tid),
                )
                for step in steps:
                    extra_terms.bind(c, tid, step["job"], step.get("extra_terms", []))
                c.executemany(
                    "INSERT INTO chat_work VALUES(?,?,?,'queued','等待处理',?)",
                    execution.records(tid, steps),
                )

    def update_item(self, tid, jid, state, detail):
        with self.store.connection(True) as c:
            c.execute(
                "UPDATE chat_work SET state=?,detail=? WHERE turn=? AND job=?",
                (state, detail[:300], tid, jid),
            )

    def previous_request(self, tid, jid):
        with self.store.connection() as c:
            row = c.execute(
                "SELECT request FROM chat_work WHERE turn=? AND job=?", (tid, jid)
            ).fetchone()
        if not row:
            raise InputError("上次的处理记录已变化，请重新选择文件。")
        return json.loads(row["request"])

    def inspection(self, tid, jid, observations, locations=None):
        if observations:
            blob = locations.encode() if locations and locations.rows else None
            if blob:
                observations = [
                    *observations,
                    {"tool": "document_locations", "data": locations.summary},
                ]
            with self.store.connection(True) as c:
                c.execute("DELETE FROM chat_locations WHERE turn=? AND job=?", (tid, jid))
                if blob:
                    c.execute("INSERT INTO chat_locations VALUES(?,?,?)", (tid, jid, blob))
                c.execute(
                    "INSERT OR REPLACE INTO chat_inspections VALUES(?,?,?)",
                    (tid, jid, encode(observations)),
                )

    def link_reports(self, cid, tid, report_ids):
        with self.store.connection(True) as c:
            for report in dict.fromkeys(report_ids):
                found = c.execute(
                    """SELECT 1 FROM chat_turns a JOIN chat_turns b ON a.chat=b.chat
                       JOIN chat_inspections i ON i.turn=b.id
                       WHERE a.chat=? AND a.id=? AND b.id=? AND a.state='running'
                       AND b.state!='running' AND b.rowid<a.rowid LIMIT 1""",
                    (cid, tid, report),
                ).fetchone()
                if not found:
                    raise InputError("该份检查报告已不可用，请查看原对话的记录。")
                c.execute("INSERT OR IGNORE INTO chat_report_links VALUES(?,?)", (tid, report))

    def reuse(self, cid, tid, ids):
        with self.store.connection(True) as c:
            self._require_delivery(c, tid)
            for oid in dict.fromkeys(ids):
                row = c.execute(
                    """SELECT o.job,o.path,o.digest FROM chat_outputs o JOIN chat_turns t ON t.chat=o.chat
                            JOIN jobs j ON j.id=o.job LEFT JOIN output_reviews r ON r.digest=o.digest
                            WHERE t.id=? AND o.chat=? AND o.id=? AND t.state='running'
                            AND j.state!='deleting' AND r.digest IS NULL""",
                    (tid, cid, oid),
                ).fetchone()
                if not row:
                    raise Conflict("所选版本当前不可下载，请重新核验。")
                require_release(c, row["job"], row["path"], row["digest"])
                c.execute("INSERT OR IGNORE INTO chat_reused VALUES(?,?)", (tid, oid))

    def add_source(self, cid, tid, jid):
        with self.store.connection(True) as c:
            c.execute("INSERT INTO chat_sources VALUES(?,?,?)", (cid, jid, tid))

    def scope(self, tid, ids):
        with self.store.connection(True) as c:
            c.execute("UPDATE chat_turns SET scope=? WHERE id=?", (encode(ids), tid))

    def model(self, tid, profile):
        with self.store.connection(True) as c:
            c.execute(
                "INSERT OR REPLACE INTO chat_models VALUES(?,?,?,?)",
                (tid, profile.id, profile.model, profile.protocol),
            )

    def remember_rules(self, tid, rules):
        with self.store.connection(True) as c:
            c.execute("INSERT OR REPLACE INTO chat_rule_requests VALUES(?,?)", (tid, encode(rules)))

    def code_proposal(self, tid, spec):
        with self.store.connection(True) as db:
            db.execute("INSERT INTO code_proposals VALUES(?,?)", (tid, encode(spec)))

    def comparison(self, tid, status):
        with self.store.connection(True) as db:
            db.execute("INSERT INTO chat_comparisons VALUES(?,?)", (tid, encode(status)))

    def bind_run(self, tid, jid, run):
        with self.store.connection(True) as c:
            self._require_delivery(c, tid)
            c.execute("INSERT INTO chat_runs VALUES(?,?,?)", (tid, jid, run))

    def event(self, tid, name, note, ms=0):
        with self.store.connection(True) as c:
            c.execute(
                "INSERT INTO chat_agent_events(turn,at,name,note,ms) VALUES(?,?,?,?,?)",
                (tid, time.time(), name, note, ms),
            )

    def finish(self, cid, tid, answer, state, suggestions=()):
        with self.store.connection(True) as c:
            row = c.execute(
                """SELECT p.cancelling FROM chat_plans p JOIN chat_turns t ON t.id=p.turn
                             WHERE t.chat=? AND t.id=? AND t.state='running'""",
                (cid, tid),
            ).fetchone()
            if not row:
                return
            if row["cancelling"] or state == "cancelled":
                state = "cancelled"
                answer = "已停止本轮处理。已交付的副本仍可下载。"
                suggestions = (
                    ["只继续处理上次未完成的附件。"]
                    if c.execute(
                        "SELECT 1 FROM chat_work WHERE turn=? AND state IN ('queued','running')",
                        (tid,),
                    ).fetchone()
                    else []
                )
            if state in ("failed", "cancelled"):
                c.execute(
                    """UPDATE chat_work SET state=?,detail=? WHERE turn=? AND state IN ('queued','running')""",
                    (state, "已停止" if state == "cancelled" else "处理未完成", tid),
                )
            c.execute(
                "UPDATE chat_plans SET cancelling=0,suggestions=? WHERE turn=?",
                (encode(suggestions), tid),
            )
            c.execute(
                "UPDATE chat_turns SET state=?,answer=? WHERE chat=? AND id=? AND state='running'",
                (state, answer, cid, tid),
            )
            budget = harness.current()
            if budget and (budget.model_calls or budget.reason):
                c.execute(
                    "INSERT OR REPLACE INTO chat_harness VALUES(?,?)",
                    (tid, encode(budget.summary())),
                )
            now = time.time()
            c.execute(
                "UPDATE turn_stats SET finished=? WHERE turn=? AND finished IS NULL", (now, tid)
            )
            c.execute("UPDATE chats SET updated=? WHERE id=?", (now, cid))

    def publish(self, cid, tid, job):
        if job["state"] != "verified" or not job["report"].get("passed") or not job["output"]:
            return
        source = self.store.directory(job["id"]) / job["output"]
        if not source.is_file() or checksum(source) != job["digest"]:
            raise Conflict("副本已变化，无法作为已核验结果发布。")
        issue = self.store.flagged(job["digest"])
        if issue is not None:
            raise Conflict(issue)
        policy = job["config"].get("active_policy") or job["policy"]
        methods = project_rules.effective(policy, job["config"], job["ext"])
        recognized = job["report"].get("detected", job["meta"].get("fields", {}))
        evidence = {
            "report": job["report"],
            "policy": policy,
            "settings": job["config"],
            "knowledge": job["policy"].get("knowledge", []),
            "format": job["ext"],
            "integrity": {"source": job["meta"].get("source_digest"), "output": job["digest"]},
            "recognition": recognized,
            "effective_methods": {key: rule_for(key, methods) for key in recognized},
            "runtime": job["runtime"],
        }
        with self.store.connection(True) as c:
            self._require_delivery(c, tid)
            engine = c.execute(
                "SELECT provider,model,protocol FROM chat_models WHERE turn=?", (tid,)
            ).fetchone()
            if engine:
                evidence["engine"] = dict(engine)
            if c.execute(
                "SELECT id FROM chat_outputs WHERE job=? AND path=?", (job["id"], job["output"])
            ).fetchone():
                return
            revision = c.execute(
                "SELECT COALESCE(MAX(revision),0)+1 FROM published_outputs WHERE job=?",
                (job["id"],),
            ).fetchone()[0]
            name = delivery_name(job["filename"], source.suffix, revision)
            c.execute(
                "INSERT INTO chat_outputs VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    uuid.uuid4().hex,
                    cid,
                    tid,
                    job["id"],
                    revision,
                    name,
                    job["output"],
                    job["digest"],
                    job["kind"],
                    encode(evidence),
                ),
            )

    def get(self, cid):
        with self.store.connection() as c:
            c.execute("BEGIN")
            chat = c.execute("SELECT * FROM chat_history WHERE id=?", (cid,)).fetchone()
            if chat is None:
                raise KeyError(cid)
            turns = [
                dict(r)
                for r in c.execute(
                    """SELECT t.id,t.created,t.mode,t.question,t.state,t.answer,t.scope,
                           COALESCE(p.action,'') AS action,COALESCE(p.cancelling,0) AS cancelling,
                           COALESCE(p.suggestions,'[]') AS suggestions,
                           EXISTS(SELECT 1 FROM chat_inspect_only l WHERE l.turn=t.id) AS inspect_only
                       FROM chat_turns t LEFT JOIN chat_plans p ON p.turn=t.id WHERE t.chat=? ORDER BY t.rowid""",
                    (cid,),
                )
            ]
            sources = [
                dict(r)
                for r in c.execute(
                    "SELECT j.id,j.filename,j.kind,j.ext,j.state,j.progress,json_extract(j.meta,'$.sample_kind') AS sample_kind,s.added_in FROM chat_sources s JOIN jobs j ON j.id=s.job WHERE s.chat=? ORDER BY s.rowid",
                    (cid,),
                )
            ]
            labels = references.by_kind(c, cid)
            extra_counts = dict(
                c.execute("SELECT turn,count FROM chat_extra_terms WHERE chat=?", (cid,))
            )
            for turn in turns:
                if turn["id"] in extra_counts:
                    turn["extra_count"] = extra_counts[turn["id"]]
            for source in sources:
                source["ref"] = labels["F"][source["id"]]
            by_turn = {t["id"]: t for t in turns}
            for row in c.execute(
                "SELECT p.* FROM chat_comparisons p JOIN chat_turns t ON p.turn=t.id WHERE t.chat=?",
                (cid,),
            ):
                by_turn[row["turn"]]["comparison"] = json.loads(row["results"])
            for row in c.execute(
                "SELECT h.turn,h.stats FROM chat_harness h JOIN chat_turns t ON t.id=h.turn WHERE t.chat=?",
                (cid,),
            ):
                by_turn[row["turn"]]["harness"] = json.loads(row["stats"])
            metrics = operations.chat_metrics(c, cid)
            if hasattr(self.store, "quality"):
                from backend.quality.quality_routes import chat_progress

                for turn_id, progress in chat_progress(c, cid).items():
                    if turn_id in by_turn:
                        by_turn[turn_id]["self_check"] = progress
            for t in turns:
                t.update(
                    inspect_only=bool(t["inspect_only"]),
                    metrics=metrics.get(t["id"], {}),
                    scope=json.loads(t["scope"]),
                    attachments=[],
                    artifacts=[],
                    reports=[],
                    events=[],
                    work_items=[],
                    cancelling=bool(t["cancelling"]),
                    suggestions=json.loads(t["suggestions"]),
                )
            for r in c.execute(
                """SELECT w.turn,w.job,w.action,j.filename,j.kind,j.ext,i.observations,
                   CASE WHEN j.kind='document' AND i.observations IS NOT NULL THEN j.meta END AS inspected_meta,
                   json_extract(w.request,'$.screening') AS screening,
                   json_extract(w.request,'$.plan') AS _plan,
                   CASE WHEN w.state='needs_input' AND j.state='needs_input' AND cr.run=j.run
                     THEN json_extract(j.report,'$.missing') END AS waiting_fields,
                   CASE WHEN d.state IN ('pending','approved','rejected','revoked','blocked') THEN d.state
                   ELSE w.state END AS state,
                   CASE WHEN d.state='approved' THEN '人工复核已通过'
                   WHEN d.state IN ('rejected','revoked','blocked') THEN '请查看版本复核记录'
                   WHEN w.state='running' AND j.state='running' AND cr.run=j.run
                   THEN j.progress ELSE w.detail END AS detail
                   FROM chat_work w JOIN chat_turns t ON t.id=w.turn JOIN jobs j ON j.id=w.job
                   LEFT JOIN chat_inspections i ON i.turn=w.turn AND i.job=w.job
                   LEFT JOIN chat_outputs o ON o.turn=w.turn AND o.job=w.job
                   LEFT JOIN delivery_status d ON d.job=w.job AND d.path=o.path
                   LEFT JOIN chat_runs cr ON cr.turn=w.turn AND cr.job=w.job WHERE t.chat=? ORDER BY w.rowid""",
                (cid,),
            ):
                item = dict(r)
                item["observations"] = json.loads(item["observations"] or "[]")
                if document_meta := item.pop("inspected_meta"):
                    item["coverage"] = document_coverage(
                        item["observations"], item["ext"], json.loads(document_meta)
                    )
                item["screening"] = json.loads(item["screening"]) if item.get("screening") else None
                item["questions"] = questions(
                    json.loads(item.pop("waiting_fields") or "[]"), item["ext"]
                )
                by_turn[item.pop("turn")]["work_items"].append(item)
            for r in c.execute(
                "SELECT m.* FROM chat_models m JOIN chat_turns t ON t.id=m.turn WHERE t.chat=?",
                (cid,),
            ):
                by_turn[r["turn"]]["engine"] = {
                    "provider": r["provider"],
                    "model": r["model"],
                    "protocol": r["protocol"],
                }
            for r in c.execute(
                "SELECT q.* FROM chat_rule_requests q JOIN chat_turns t ON t.id=q.turn WHERE t.chat=?",
                (cid,),
            ):
                by_turn[r["turn"]]["field_rules"] = json.loads(r["field_rules"])
            for r in c.execute(
                "SELECT p.* FROM code_proposals p JOIN chat_turns t ON p.turn=t.id WHERE t.chat=?",
                (cid,),
            ):
                by_turn[r["turn"]]["code_proposals"] = code_rules.proposals(r["spec"])
            source_refs = {s["id"]: s["ref"] for s in sources}
            for turn in turns:
                if any(item["observations"] for item in turn["work_items"]):
                    turn["report_ref"] = labels["I"].get(turn["id"])
            for row in c.execute(
                """SELECT r.overview,r.turn FROM chat_value_reports r JOIN chat_turns t ON t.id=r.turn
                   WHERE t.chat=? AND t.state NOT IN ('running','cancelled')""",
                (cid,),
            ):
                record = value_matching.public_summary(row["overview"], source_refs)
                if record is not None:
                    by_turn[row["turn"]]["value_report"] = record
            for s in sources:
                by_turn[s["added_in"]]["attachments"].append(s)
            rows = c.execute(
                """SELECT turn,o.id,o.revision,o.filename,o.kind,o.evidence,o.job,
                   d.id AS review_id,COALESCE(d.state,'blocked') AS review_state,d.reason AS review_reason,
                   CASE WHEN r.digest IS NOT NULL THEN COALESCE(NULLIF(r.note,''),'该版本已被标记为复核失败') END AS review_issue
                   FROM chat_outputs o JOIN jobs j ON j.id=o.job LEFT JOIN output_reviews r ON r.digest=o.digest
                   LEFT JOIN delivery_status d ON d.job=o.job AND d.path=o.path AND d.digest=o.digest
                   WHERE o.chat=? AND j.state!='deleting' ORDER BY o.rowid""",
                (cid,),
            )
            for link in c.execute(
                """SELECT l.turn,l.report,r.created FROM chat_report_links l JOIN chat_turns t ON t.id=l.turn
                   JOIN chat_turns r ON r.id=l.report AND t.chat=r.chat
                   WHERE t.chat=? AND EXISTS(SELECT 1 FROM chat_inspections i WHERE i.turn=r.id)
                   ORDER BY l.rowid""",
                (cid,),
            ):
                by_turn[link["turn"]]["reports"].append(
                    {
                        "turn": link["report"],
                        "created": link["created"],
                        "ref": labels["I"].get(link["report"]),
                    }
                )
            artifacts = {}
            for row in rows:
                out = dict(row)
                out["evidence"] = json.loads(out["evidence"])
                out["ref"] = labels["D"][out["id"]]
                by_turn[out.pop("turn")]["artifacts"].append(out)
                artifacts[out["id"]] = out
            for row in c.execute(
                """SELECT u.turn,u.output FROM chat_reused u JOIN chat_turns t
                                  ON t.id=u.turn WHERE t.chat=? ORDER BY u.rowid""",
                (cid,),
            ):
                if row["output"] in artifacts:
                    by_turn[row["turn"]]["artifacts"].append(
                        artifacts[row["output"]] | {"reused": True}
                    )
            for r in c.execute(
                """SELECT cr.turn,e.job,e.name,e.note,e.ms,e.at FROM chat_runs cr
              JOIN chat_turns t ON t.id=cr.turn JOIN events e ON e.job=cr.job AND e.run=cr.run
              WHERE t.chat=? ORDER BY e.seq""",
                (cid,),
            ):
                evt = dict(r)
                by_turn[evt.pop("turn")]["events"].append(evt)
            for r in c.execute(
                """SELECT e.turn,e.at,e.name,e.note,e.ms FROM chat_agent_events e
                 JOIN chat_turns t ON t.id=e.turn WHERE t.chat=? ORDER BY e.seq""",
                (cid,),
            ):
                evt = dict(r)
                by_turn[evt.pop("turn")]["events"].append(evt)
            registry.attach_history(c, cid, by_turn)
            bundled = {
                r[0]
                for r in c.execute(
                    "SELECT b.turn FROM chat_bundle_goals b JOIN chat_turns t ON t.id=b.turn WHERE t.chat=?",
                    (cid,),
                )
            }
            for t in turns:
                t["events"].sort(key=lambda evt: evt["at"])
                task_plan.attach(t, source_refs)
                if t["id"] in bundled:
                    info, _ = batch_goal.status(c, cid, t["id"])
                    t.setdefault("plan", {"steps": []})["bundle"] = info | {
                        "note": batch_goal.describe(info)
                    }
            return dict(chat) | {
                "turns": turns,
                "sources": sources,
                "next_source_number": len(labels["F"]) + 1,
            }

    def output(self, cid, oid, action=None):
        with self.store.connection() as c:
            row = c.execute(
                """SELECT o.* FROM chat_outputs o JOIN jobs j ON j.id=o.job
              WHERE o.chat=? AND o.id=? AND j.state!='deleting'""",
                (cid, oid),
            ).fetchone()
        if not row:
            raise KeyError(oid)
        issue = self.store.flagged(row["digest"])
        if issue is not None:
            raise Conflict(issue)
        path = self.store.directory(row["job"]) / row["path"]
        if not path.is_file() or checksum(path) != row["digest"]:
            raise Conflict("文件和本版本的核验摘要不一致，请重新生成。")
        with self.store.connection(write=bool(action)) as db:
            require_release(db, row["job"], row["path"], row["digest"], action)
        return dict(row), path
