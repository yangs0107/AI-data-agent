"""Local automation queue. A schedule is active only while the workspace service runs."""

import logging
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from starlette.datastructures import UploadFile

from backend.agent.orchestrator import process_turn
from backend.agent.intent_parser import SAMPLES, sample_type
from backend.intake.request_parser import reserve_draft
from backend.intake.attachment_intake import receive_sources
from backend.documents.field_rules import InputError
from backend.gateway.model_gateway import configured
from backend.workspace.job_store import Conflict

BASE = Path(__file__).resolve().parents[2]
SCHEMA = """
CREATE TABLE IF NOT EXISTS automations(id TEXT PRIMARY KEY,name TEXT NOT NULL,prompt TEXT NOT NULL,
 trigger TEXT NOT NULL,kind TEXT NOT NULL,source TEXT NOT NULL,provider TEXT NOT NULL,due REAL,
 enabled INTEGER NOT NULL,created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS automation_runs(id TEXT PRIMARY KEY,task TEXT NOT NULL,event TEXT NOT NULL,
 source TEXT NOT NULL,state TEXT NOT NULL,chat TEXT NOT NULL,turn TEXT NOT NULL,note TEXT NOT NULL,created REAL NOT NULL,
 UNIQUE(task,event));
"""
SEEDS = (
    (
        "contact-template",
        "联系清单外发",
        "按知识库遮挡手机号和邮箱，生成外发版本。",
        "upload",
        "document",
        "sample:document",
    ),
    (
        "road-template",
        "路测视频核验",
        "识别并遮挡视频中的车牌和人脸，核验后生成外发版。",
        "manual",
        "video",
        "sample:video",
    ),
)


class Automations:
    def __init__(self, app):
        self.app = app
        self.store = app.state.store
        self.stop = threading.Event()
        with self.store.connection() as c:
            c.executescript(SCHEMA)
            for row in SEEDS:
                c.execute(
                    "INSERT OR IGNORE INTO automations VALUES(?,?,?,?,?,?,'',NULL,0,?)",
                    (*row, time.time()),
                )
            c.execute(
                "UPDATE automation_runs SET state='failed',note='服务重启，原执行已中断' WHERE state IN ('queued','running')"
            )
        self.thread = threading.Thread(target=self._clock, daemon=True, name="automation-clock")
        self.thread.start()

    def close(self):
        self.stop.set()
        self.thread.join()

    def items(self):
        with self.store.connection() as c:
            rows = [
                dict(r)
                for r in c.execute(
                    """SELECT a.*, EXISTS(SELECT 1 FROM automation_runs r
                       WHERE r.task=a.id AND r.event='schedule') AS fired
                       FROM automations a ORDER BY a.created"""
                )
            ]
            for row in rows:
                row["history"] = [
                    dict(r)
                    for r in c.execute(
                        """SELECT r.state,r.chat,r.turn,r.note,r.created,
                           (SELECT d.state FROM chat_outputs o JOIN delivery_status d
                           ON d.job=o.job AND d.path=o.path AND d.digest=o.digest
                           WHERE o.turn=r.turn ORDER BY o.rowid DESC LIMIT 1) AS review_state FROM automation_runs r
                           WHERE r.task=? ORDER BY r.created DESC LIMIT 5""",
                        (row["id"],),
                    )
                ]
                row["completed"] = c.execute(
                    "SELECT count(*) FROM automation_runs WHERE task=? AND state='done'",
                    (row["id"],),
                ).fetchone()[0]
            return rows

    def create(self, data):
        if not data.name.strip() or not data.prompt.strip():
            raise InputError("任务名与处理要求不能为空。")
        if data.trigger == "once" and (not data.due or data.due <= time.time()):
            raise InputError("请选择未来的执行时间。")
        if data.trigger != "upload":
            self._source(data.source)
        configured(self.store, data.provider or None).ensure_ready()
        key = uuid.uuid4().hex
        with self.store.connection(True) as c:
            c.execute(
                "INSERT INTO automations VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    key,
                    data.name.strip(),
                    data.prompt.strip(),
                    data.trigger,
                    data.kind,
                    data.source,
                    data.provider,
                    data.due,
                    1,
                    time.time(),
                ),
            )
        return key

    def _source(self, ref):
        if ref.startswith("sample:"):
            kind = ref[7:]
            if kind not in SAMPLES:
                raise InputError("无效的示例。")
            return SAMPLES[kind], BASE / "fixtures" / SAMPLES[kind]
        try:
            j = self.store.get(ref)
        except KeyError as exc:
            raise InputError("任务的源文件已移除，请重新选择文件。") from exc
        if j["state"] == "deleting":
            raise Conflict("文件正在清理。")
        return j["filename"], self.store.directory(ref) / ("source." + j["ext"])

    def toggle(self, tid, enabled):
        with self.store.connection(True) as c:
            if (
                enabled
                and c.execute(
                    "SELECT 1 FROM automation_runs WHERE task=? AND event='schedule'", (tid,)
                ).fetchone()
            ):
                raise Conflict("此定时任务已触发。如需再次定时执行，请新建任务。")
            if not c.execute(
                "UPDATE automations SET enabled=? WHERE id=?", (enabled, tid)
            ).rowcount:
                raise KeyError(tid)

    def submit(self, tid, event, source=None, manual=False):
        run, cid, turn = (uuid.uuid4().hex for _ in range(3))
        with self.store.connection(True) as c:
            task = c.execute("SELECT * FROM automations WHERE id=?", (tid,)).fetchone()
            if task is None:
                raise KeyError(tid)
            if not manual and not task["enabled"]:
                return None
            if c.execute(
                "SELECT 1 FROM automation_runs WHERE task=? AND event=?", (tid, event)
            ).fetchone():
                return None
            if (
                manual
                and c.execute(
                    "SELECT 1 FROM automation_runs WHERE task=? AND state IN ('queued','running')",
                    (tid,),
                ).fetchone()
            ):
                raise Conflict("这项任务正在运行。")
            source = source or task["source"]
            if task["trigger"] == "upload" and task["kind"] != "all":
                if source.startswith("sample:"):
                    kind = sample_type(source[7:])
                else:
                    row = c.execute(
                        "SELECT kind FROM jobs WHERE id=? AND state!='deleting'", (source,)
                    ).fetchone()
                    if row is None:
                        raise InputError("所选文件不存在。")
                    kind = row["kind"]
                if kind != task["kind"]:
                    raise InputError("该文件类型与任务设置不符。")
            c.execute(
                "INSERT INTO automation_runs VALUES(?,?,?,?,?,?,?,?,?)",
                (run, tid, event, source, "queued", cid, "", "已排队", time.time()),
            )
            if event == "schedule":
                c.execute("UPDATE automations SET enabled=0 WHERE id=?", (tid,))
        try:
            self.app.state.pool.submit(self._run, run, dict(task), source, cid, turn)
        except RuntimeError as exc:
            with self.store.connection(True) as c:
                c.execute("DELETE FROM automation_runs WHERE id=? AND state='queued'", (run,))
                if event == "schedule":
                    c.execute("UPDATE automations SET enabled=1 WHERE id=?", (tid,))
            raise Conflict("任务未能入队，请稍后重试。") from exc
        return run

    def uploaded(self, jid):
        with self.store.connection() as c:
            rows = c.execute(
                """SELECT a.id FROM automations a JOIN jobs j ON j.id=?
                WHERE a.enabled=1 AND a.trigger='upload' AND (a.kind='all' OR a.kind=j.kind)""",
                (jid,),
            ).fetchall()
        for r in rows:
            self.submit(r["id"], "upload:" + jid, jid)

    def _clock(self):
        while not self.stop.wait(1):
            try:
                with self.store.connection() as c:
                    due = c.execute(
                        "SELECT id FROM automations WHERE enabled=1 AND trigger='once' AND due<=?",
                        (time.time(),),
                    ).fetchall()
                for t in due:
                    self.submit(t["id"], "schedule")
            except (sqlite3.OperationalError, Conflict):
                logging.exception("定时队列暂时不可用，下一轮重试")

    def _run(self, run, task, source, cid, turn_key):
        chats = self.app.state.chats
        tid = None
        try:
            with self.store.connection(True) as c:
                c.execute("UPDATE automation_runs SET state='running' WHERE id=?", (run,))
            profile = configured(self.store, task["provider"] or None)
            profile.ensure_ready()
            name, path = self._source(source)
            tid, _, draft = reserve_draft(chats, cid, turn_key, task["prompt"], 1, filenames=[name])
            chats.model(tid, profile)
            with self.store.connection(True) as c:
                c.execute("UPDATE automation_runs SET turn=? WHERE id=?", (tid, run))
            if source.startswith("sample:"):
                with path.open("rb") as stream:
                    new = receive_sources(
                        self.store,
                        cid,
                        tid,
                        [UploadFile(stream, filename=name)],
                        pasted=draft.pasted,
                        additional=draft.additional,
                    )
            else:
                new = receive_sources(
                    self.store,
                    cid,
                    tid,
                    existing=[source],
                    pasted=draft.pasted,
                    additional=draft.additional,
                )
            process_turn(chats, cid, tid, draft.question, profile, new)
            turn = next(t for t in chats.get(cid)["turns"] if t["id"] == tid)
            state = turn["state"]
            note = turn["answer"][:300]
            if state == "done" and not turn["artifacts"]:
                state = "needs_input"
        except Exception as exc:
            state = "failed"
            note = (
                str(exc)
                if isinstance(exc, InputError)
                else "任务执行失败（" + type(exc).__name__ + "）"
            )
            if tid:
                chats.finish(cid, tid, note, state)
        with self.store.connection(True) as c:
            c.execute(
                "UPDATE automation_runs SET state=?,turn=?,note=? WHERE id=?",
                (state, tid or "", note, run),
            )
