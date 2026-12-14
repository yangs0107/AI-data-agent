"""Local quality measurements, deliberately separate from customer uploads and output reviews."""

import csv
import io
import json
import re
import threading
import time
import uuid
from typing import Literal

from fastapi.responses import Response
from pydantic import BaseModel

from backend.quality import quality_checks as suite
from backend.agent.cancellation import TurnCancelled, stop_event, checkpoint
from backend.documents.field_rules import InputError
from backend.workspace.job_store import Conflict, encode

SCHEMA = """
CREATE TABLE IF NOT EXISTS quality_runs(
 id TEXT PRIMARY KEY,turn TEXT UNIQUE,mode TEXT NOT NULL,build TEXT NOT NULL,
 state TEXT NOT NULL,stage TEXT NOT NULL,created REAL NOT NULL,updated REAL NOT NULL,
 checked INTEGER NOT NULL,total INTEGER NOT NULL,passed INTEGER NOT NULL,
 problem TEXT NOT NULL DEFAULT '',report TEXT NOT NULL DEFAULT '{}');
CREATE INDEX IF NOT EXISTS quality_latest ON quality_runs(created DESC);
"""
SUMMARY = """id,mode,build,state,stage,created,updated,checked,total,passed,problem"""
TOPIC = re.compile(
    "自检|引擎验收|质量评测|合成样本评测|回归测试|内置评测|质量检查|质量报告|self.check", re.I
)


def requested_mode(text):
    """A model can propose a run only for an explicit request, never for a status question."""
    if not TOPIC.search(text) or re.search(
        r"不要|不必|不用|先别|别跑|只查|仅查|上次|如何|怎么|能不能|有无|是否|查看|不需要|禁止|已经|取消|停止|了吗|了没|有没有",
        text,
    ):
        return None
    if not re.search(
        r"请|启动|运行|执行|开始|跑|做一|做个|发起|帮我|^(?:快速|完整)?自检[。!！]?$", text
    ):
        return None
    if re.search("查询|结果|记录|报告|状态", text) and not re.search(
        "启动|开始|执行|运行|发起|跑一次|做一次", text
    ):
        return None
    return "full" if re.search("完整|全量|全套|全部|全面", text) else "quick"


class QualityRequest(BaseModel):
    model_config = {"extra": "forbid"}
    mode: Literal["quick", "full"]


class QualityCenter:
    def __init__(self, store, pool):
        self.store, self.pool = store, pool
        self.lock = threading.Lock()
        self.active = None
        self.build = suite.engine_digest()
        self.release = suite.release_summary()
        with store.connection() as db:
            db.executescript(SCHEMA)
            db.execute(
                "UPDATE quality_runs SET state='failed',problem='服务重启，自检已中断。',updated=? WHERE state IN ('queued','running')",
                (time.time(),),
            )

    def summary(self):
        with self.store.connection() as db:
            items = [
                dict(r)
                for r in db.execute(
                    f"SELECT {SUMMARY} FROM quality_runs ORDER BY created DESC LIMIT 12"
                )
            ]
        return {
            "build": self.build,
            "release": self.release,
            "modes": {
                k: {"name": v, "groups": suite.counts(k)} for k, v in suite.EXECUTION.items()
            },
            "labels": suite.GROUPS,
            "items": items,
        }

    def for_model(self):
        summary = self.summary()

        def facts(row):
            if not row:
                return None
            return {
                k: row[k] for k in ("mode", "total", "checked", "passed", "state") if k in row
            } | {
                "current_build": row["build"] == self.build,
                "date": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(row["created"])),
            }

        return {
            "recent_local_run": facts(summary["items"][0]) if summary["items"] else None,
            "release_test": facts(self.release),
            "scope": "仅限固定合成样本与内置标准规则。不能作为实际文件已通过审核的证明。",
        }

    def detail(self, rid):
        if rid == "release":
            if not self.release:
                raise KeyError(rid)
            return json.loads(suite.DEVELOPMENT.read_text(encoding="utf-8")) | {
                "state": "done",
                "id": "release",
            }
        with self.store.connection() as db:
            row = db.execute("SELECT * FROM quality_runs WHERE id=?", (rid,)).fetchone()
        if not row:
            raise KeyError(rid)
        record = dict(row)
        return record | json.loads(record.pop("report"))

    def _begin(self, mode, turn=None, signal=None):
        with self.lock:
            if self.active is not None:
                raise Conflict("已有合成资料自检在执行，请在能力中心查看进度。")
            rid = uuid.uuid4().hex
            now = time.time()
            total = sum(suite.counts(mode).values())
            with self.store.connection(True) as db:
                db.execute(
                    """INSERT INTO quality_runs(id,turn,mode,build,state,stage,created,updated,checked,total,passed)
                           VALUES(?,?,?,?,'queued','',?,?,0,?,0)""",
                    (rid, turn, mode, self.build, now, now, total),
                )
            self.active = (rid, signal if signal is not None else threading.Event())
            return self.active

    def _finish(self, rid, state, problem="", report=None):
        with self.lock:
            try:
                with self.store.connection(True) as db:
                    if report:
                        db.execute(
                            "UPDATE quality_runs SET checked=?,passed=?,report=? WHERE id=?",
                            (report["checked"], report["passed"], encode(report), rid),
                        )
                    db.execute(
                        "UPDATE quality_runs SET state=?,problem=?,updated=? WHERE id=?",
                        (state, problem, time.time(), rid),
                    )
            finally:
                if self.active and self.active[0] == rid:
                    self.active = None

    def schedule(self, mode):
        rid, signal = self._begin(mode)
        try:
            self.pool.submit(self._execute, rid, mode, signal)
        except RuntimeError as exc:
            self._finish(rid, "failed", "自检未能入队。")
            raise Conflict("自检暂时不能启动。") from exc
        return rid

    def in_conversation(self, mode, tid):
        rid, signal = self._begin(mode, turn=tid, signal=stop_event.get())
        self._execute(rid, mode, signal)
        checkpoint()
        return self.detail(rid)

    def _execute(self, rid, mode, signal):
        marker = stop_event.set(signal)

        def progress(group, n, total, passed):
            checkpoint()
            with self.store.connection(True) as db:
                db.execute(
                    """UPDATE quality_runs SET checked=?,total=?,passed=?,stage=?,state='running',updated=? WHERE id=?""",
                    (n, total, passed, group, time.time(), rid),
                )

        try:
            checkpoint()
            if suite.engine_digest() != self.build:
                self._finish(rid, "failed", "引擎版本已更新，请重新启动工作台后自检。")
                return
            result = suite.run(mode, progress)
            checkpoint()
        except TurnCancelled:
            self._finish(rid, "cancelled", "自检已停止。")
        except Exception as exc:
            self._finish(
                rid, "failed", f"未完成自检（{type(exc).__name__}），请检查随包依赖和中文字体。"
            )
        else:
            self._finish(
                rid, "done" if result["passed"] == result["total"] else "issues", report=result
            )
        finally:
            stop_event.reset(marker)

    def cancel(self, rid):
        with self.lock:
            if self.active and self.active[0] == rid:
                self.active[1].set()
                return "cancelling"
        return self.detail(rid)["state"]

    def close(self):
        with self.lock:
            if self.active:
                self.active[1].set()


def chat_progress(db, cid):
    return {
        r["turn"]: dict(r)
        for r in db.execute(
            """SELECT q.turn,q.id,q.mode,q.stage,q.checked,q.total,q.passed,q.state FROM quality_runs q
        JOIN chat_turns t ON t.id=q.turn WHERE t.chat=?""",
            (cid,),
        )
    }


def mount(app):
    @app.get("/api/quality")
    def status():
        return app.state.store.quality.summary()

    @app.post("/api/quality/runs", status_code=202)
    def run(data: QualityRequest):
        return {"id": app.state.store.quality.schedule(data.mode)}

    @app.get("/api/quality/runs/{rid}")
    def report(rid: str):
        return app.state.store.quality.detail(rid)

    @app.post("/api/quality/runs/{rid}/cancel")
    def cancel(rid: str):
        return {"state": app.state.store.quality.cancel(rid)}

    @app.get("/api/quality/runs/{rid}/export")
    def export(rid: str):
        report = app.state.store.quality.detail(rid)
        if not report.get("rows"):
            raise InputError("本次检查未完成，暂时没有逐项结果。")
        stream = io.StringIO(newline="")
        out = csv.writer(stream)
        out.writerow(
            [
                "检查环境",
                "自检类型",
                "时间（本机）",
                "引擎摘要",
                "分组",
                "样例编号",
                "结果",
                "说明",
                "耗时毫秒",
                "应遮文本数",
                "完整原值残留数",
                "应保留文本数",
                "保留内容变化数",
                "预标视频目标帧数",
                "漏遮目标帧数",
            ]
        )
        for row in report["rows"]:
            counts = row.get("measurements") or {}
            out.writerow(
                [
                    "开发机" if rid == "release" else "本机",
                    suite.EXECUTION[report["mode"]],
                    time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(report["created"])),
                    report["build"],
                    suite.GROUPS[row["group"]],
                    row["name"],
                    "通过" if row["passed"] else "需核查",
                    row["note"],
                    row["ms"],
                    *(
                        counts.get(k, "")
                        for k in (
                            "targets",
                            "missed",
                            "controls",
                            "altered",
                            "target_frames",
                            "missed_frames",
                        )
                    ),
                ]
            )
        return Response(
            content=stream.getvalue().encode("utf-8-sig"),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=masking-quality.csv"},
        )
