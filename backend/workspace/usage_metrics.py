"""Local operational metrics from returned SDK usage, turn outcomes and live release decisions."""

import csv
import io
import sqlite3
import statistics
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta

from fastapi import Query
from fastapi.responses import Response

from backend.documents.field_rules import InputError

SCHEMA = """
CREATE TABLE IF NOT EXISTS turn_stats(
 turn TEXT PRIMARY KEY,finished REAL, runs INTEGER NOT NULL DEFAULT 0,
 requests INTEGER NOT NULL DEFAULT 0, tool_calls INTEGER NOT NULL DEFAULT 0,
 input_tokens INTEGER NOT NULL DEFAULT 0,output_tokens INTEGER NOT NULL DEFAULT 0,
 total_tokens INTEGER NOT NULL DEFAULT 0, cached INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS turns_created ON chat_turns(created DESC);
CREATE INDEX IF NOT EXISTS outputs_turn ON chat_outputs(turn);
"""
current_turn = ContextVar("usage_turn", default=None)


@contextmanager
def measure(store, tid):
    token = current_turn.set((store, tid))
    try:
        yield
    finally:
        current_turn.reset(token)


def record_result(result):
    context = current_turn.get()
    if not context:
        return
    store, tid = context
    usage = result.context_wrapper.usage
    calls = sum(
        getattr(item, "type", None) == "tool_call_item" for item in getattr(result, "new_items", [])
    )
    inputs = int(getattr(usage, "input_tokens", 0) or 0)
    outputs = int(getattr(usage, "output_tokens", 0) or 0)
    total = int(getattr(usage, "total_tokens", 0) or inputs + outputs)
    cached = int(getattr(getattr(usage, "input_tokens_details", None), "cached_tokens", 0) or 0)
    try:
        with store.connection(True) as db:
            db.execute(
                """UPDATE turn_stats SET runs=runs+1, requests=requests+?,tool_calls=tool_calls+?,
                input_tokens=input_tokens+?,output_tokens=output_tokens+?,total_tokens=total_tokens+?,cached=cached+?
                WHERE turn=? AND finished IS NULL""",
                (usage.requests, calls, inputs, outputs, total, cached, tid),
            )
    except sqlite3.OperationalError:
        # Optional accounting must not turn an already verified delivery into a failed run.
        import logging

        logging.warning("本次模型统计未能写入，已跳过该次用量记录。")


def public_metrics(row):
    result = {}
    if row["finished"] is not None:
        result["elapsed_ms"] = max(0, round((row["finished"] - row["created"]) * 1000))
    if row["runs"]:
        for key in (
            "runs",
            "requests",
            "tool_calls",
            "input_tokens",
            "output_tokens",
            "total_tokens",
            "cached",
        ):
            result[key] = row[key]
    return result


def chat_metrics(db, cid):
    rows = db.execute(
        """SELECT s.*,t.created FROM turn_stats s
        JOIN chat_turns t ON t.id=s.turn WHERE t.chat=?""",
        (cid,),
    )
    return {row["turn"]: public_metrics(row) for row in rows}


STATES = ("running", "done", "answered", "needs_input", "waiting_file", "cancelled", "failed")


def activity(store, days=7, state="", offset=0, limit=30, *, export=False, exclude=None):
    if state and state not in STATES:
        raise InputError("请选择有效的执行状态。")
    if days not in (0, 1, 7, 30, 90):
        raise InputError("请选择今天、最近 7、30、90 天或全部。")
    start = (
        datetime.combine(date.today() - timedelta(days=days - 1), datetime.min.time()).timestamp()
        if days
        else 0
    )
    records = []
    outcomes = Counter()
    actions = Counter()
    channels = defaultdict(Counter)
    durations = []
    usage = Counter()
    outputs = Counter()
    reliability = Counter()
    matched = 0
    with store.connection() as db:
        # Count files once, even when several verification passes were necessary.
        stats = db.execute(
            """SELECT count(*) AS planned,
              sum(w.state IN ('verified','pending','answered')) AS completed,
              sum(COALESCE(json_array_length(w.request,'$.plan.corrections'),0)>0) AS corrected,
              sum(COALESCE(json_array_length(w.request,'$.plan.corrections'),0)>0
                  AND w.state IN ('verified','pending','answered')) AS recovered,
              sum(w.state IN ('needs_input','pending')) AS assisted
              FROM chat_work w JOIN chat_turns t ON t.id=w.turn
              WHERE t.created>=? AND t.id!=? AND w.state NOT IN ('queued','running','cancelled')
              AND json_type(w.request,'$.plan')='object'""",
            (start, exclude or ""),
        ).fetchone()
        reliability.update({k: stats[k] or 0 for k in stats.keys()})
        reliability["selection_errors"] = db.execute(
            """SELECT count(*) FROM chat_agent_events e
            JOIN chat_turns t ON t.id=e.turn WHERE t.created>=? AND t.id!=?
            AND e.name='target_mismatch'""",
            (start, exclude or ""),
        ).fetchone()[0]
        data = db.execute(
            """WITH deliveries AS (
              SELECT o.turn,COUNT(*) AS made,
              SUM(d.state IN ('direct','approved')) AS available,
              SUM(d.state='pending') AS pending,
              SUM(d.state IN ('rejected','blocked','revoked')) AS held
              FROM chat_outputs o JOIN jobs j ON j.id=o.job AND j.state!='deleting'
              JOIN delivery_status d ON d.job=o.job AND d.path=o.path AND d.digest=o.digest
              JOIN chat_turns t ON t.id=o.turn AND t.created>=?
              GROUP BY o.turn
            )
            SELECT t.id,t.created,t.chat,t.state,substr(t.question,1,96) AS question,
                p.action,m.provider,m.model,s.*,d.made,d.available,d.pending,d.held
            FROM chat_turns t LEFT JOIN chat_plans p ON p.turn=t.id
            LEFT JOIN chat_models m ON m.turn=t.id LEFT JOIN turn_stats s ON s.turn=t.id
            LEFT JOIN deliveries d ON d.turn=t.id
            WHERE t.created>=? AND t.id!=? ORDER BY t.created DESC,t.rowid DESC""",
            (start, start, exclude or ""),
        )
        for row in data:
            outcomes[row["state"]] += 1
            actions[row["action"] or "other"] += 1
            stats = public_metrics(row)
            if "elapsed_ms" in stats:
                durations.append(stats["elapsed_ms"])
            if stats.get("runs"):
                channel = channels[(row["provider"] or "", row["model"] or "")]
                channel["turns"] += 1
                for key in (
                    "requests",
                    "tool_calls",
                    "total_tokens",
                    "input_tokens",
                    "output_tokens",
                    "cached",
                ):
                    usage[key] += stats[key]
                    channel[key] += stats[key]
                usage["metered_turns"] += 1
            for key in ("made", "available", "pending", "held"):
                outputs[key] += row[key] or 0
            if state and row["state"] != state:
                continue
            matched += 1
            if export or (offset < matched <= offset + limit):
                item = {
                    k: row[k]
                    for k in (
                        "id",
                        "created",
                        "chat",
                        "state",
                        "action",
                        "model",
                        "provider",
                        "made",
                        "available",
                        "pending",
                        "held",
                    )
                }
                if not export:
                    item["question"] = row["question"]
                item["metrics"] = stats
                records.append(item)
    return {
        "days": days,
        "total": sum(outcomes.values()),
        "by_state": dict(outcomes),
        "by_action": dict(actions),
        "reliability": dict(reliability),
        "outputs": dict(outputs),
        "usage": dict(usage),
        "models": [{"provider": p, "model": m, **v} for (p, m), v in channels.items()],
        "median_ms": round(statistics.median(durations)) if durations else None,
        "timed_turns": len(durations),
        "matched": matched,
        "offset": offset,
        "limit": limit,
        "items": records,
    }


def activity_summary(store, days):
    ctx = current_turn.get()
    results = activity(store, days, limit=0, exclude=ctx[1] if ctx else None)
    return {
        k: results[k]
        for k in (
            "days",
            "total",
            "by_state",
            "by_action",
            "reliability",
            "outputs",
            "usage",
            "timed_turns",
            "median_ms",
        )
    }


def mount_operations(app):
    @app.get("/api/operations")
    def operations(
        days: int = 7,
        state: str = "",
        offset: int = Query(0, ge=0),
        limit: int = Query(30, ge=1, le=100),
    ):
        return activity(app.state.store, days, state, offset, limit)

    @app.get("/api/operations/export")
    def export(days: int = 7, state: str = ""):
        snapshot = activity(app.state.store, days, state, export=True)
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer)
        writer.writerow(
            [
                "时间（本机）",
                "会话轮次",
                "动作",
                "状态",
                "模型接入",
                "模型",
                "新副本",
                "当前可用",
                "待复核",
                "未放行",
                "耗时毫秒",
                "模型请求",
                "工具调用",
                "输入 Token",
                "其中缓存",
                "输出 Token",
                "总 Token",
            ]
        )
        for item in snapshot["items"]:
            values = [
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(item["created"])),
                item["id"],
                item["action"] or "",
                item["state"],
                item["provider"] or "",
                item["model"] or "",
                *[item[k] or 0 for k in ("made", "available", "pending", "held")],
                *[
                    item["metrics"].get(k, "")
                    for k in (
                        "elapsed_ms",
                        "requests",
                        "tool_calls",
                        "input_tokens",
                        "cached",
                        "output_tokens",
                        "total_tokens",
                    )
                ],
            ]
            writer.writerow(
                [
                    "'" + v
                    if isinstance(v, str) and v.lstrip().startswith(("+", "-", "@", "="))
                    else v
                    for v in values
                ]
            )
        return Response(
            buffer.getvalue().encode("utf-8-sig"),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=agent-activity.csv"},
        )
