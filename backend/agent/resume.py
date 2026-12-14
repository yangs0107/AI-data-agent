"""Resume the recorded operation only while its inputs and constraints still hold."""

import json

from backend.documents.field_rules import InputError
from backend.rules import project_rules
from backend.rules.masking_scope import restore_defaults
from backend.workspace.job_store import checked_source

STALE = "任务的文件、项目要求或规则版本已变化，请重新检查后提交。"
INCOMPLETE = "该次任务缺少完整的续做记录，请重新选择文件并确认处理要求。"


def _snapshot(db, step):
    job = step["job"]
    row = db.execute("SELECT run FROM jobs WHERE id=? AND state!='deleting'", (job,)).fetchone()
    if not row:
        raise InputError(STALE)
    version = None
    if pid := step.get("policy_id"):
        policy = db.execute("SELECT version FROM policies WHERE id=?", (pid,)).fetchone()
        if not policy:
            raise InputError("指定的规则库已不可用，请重新选择。")
        version = policy[0]
    return {"run": row[0], "project": project_rules.snapshot(db, job), "policy_version": version}


def pin(db, turn, steps):
    """In the same transaction as chat_work. The contract precedes claim and survives a restart."""
    for step in steps:
        current = _snapshot(db, step)
        if step.get("resume_from") and step.get("checkpoint") != current:
            raise InputError(STALE)
        if step.get("screening") or step.get("value_comparison"):
            step.setdefault("measurement_turn", turn)
        step["checkpoint"] = current


def _validate(db, previous, turn):
    anchor = previous.get("checkpoint")
    if not anchor:
        raise InputError(INCOMPLETE)
    # A cancelled worker may have legitimately replaced the initial run by its own claim.
    attempt = db.execute(
        "SELECT run FROM chat_runs WHERE turn=? AND job=?", (turn, previous["job"])
    ).fetchone()
    expected = anchor | {"run": attempt[0]} if attempt else anchor
    if _snapshot(db, previous) != expected:
        raise InputError(STALE)
    return expected


def check_current(store, step):
    with store.connection() as db:
        if _snapshot(db, step) != step.get("checkpoint"):
            raise InputError(STALE)


def _validate_group(store, step, turn):
    """An unchanged F1 alone cannot prove the original cross-file comparison still holds."""
    origin = step.setdefault("measurement_turn", turn)
    with store.connection() as db:
        members = [
            json.loads(r[0])
            for r in db.execute("SELECT request FROM chat_work WHERE turn=?", (origin,))
        ]
        if not any(s["job"] == step["job"] for s in members):
            raise InputError(INCOMPLETE)
        for member in members:
            # Only a descendant of this measurement may advance the job's run number.
            latest = db.execute(
                """SELECT turn, request FROM chat_work
                     WHERE job=? AND json_extract(request,'$.measurement_turn')=?
                     ORDER BY rowid DESC LIMIT 1""",
                (member["job"], origin),
            ).fetchone()
            if latest:
                _validate(db, json.loads(latest["request"]), latest["turn"])
            else:
                _validate(db, member, origin)
    for member in members:
        checked_source(store, store.get(member["job"]))


def load(chats, turn, job):
    step = chats.previous_request(turn, job)
    if step.get("job") != job or step.get("action") not in ("inspect", "process"):
        raise InputError(INCOMPLETE)
    with chats.store.connection() as db:
        anchor = _validate(db, step, turn)
    step["checkpoint"] = anchor
    step["resume_from"] = turn
    step.pop("plan", None)  # Do not present the previous attempt's progress as fresh work.
    if step.get("screening") or step.get("value_comparison"):
        _validate_group(chats.store, step, turn)
        if step.get("screening"):
            step["screened_run"] = anchor["run"]
        if step.get("value_comparison"):
            step["compared_run"] = anchor["run"]
    return step


def restore(chats, turn, followup):
    step = load(chats, turn, followup["job"])
    if step.get("review_id") or step.get("confirmed") or step.get("drawing"):
        if (
            followup.get("policy_id")
            or followup.get("field_rules")
            or followup.get("extra_terms")
            or restore_defaults(followup["directives"])
        ):
            raise InputError("原任务包含已确认的要求。请单独续做，或重新确认需要修改的内容。")
        if step.get("confirmed"):
            step["answer_run"] = step["checkpoint"]["run"]
        return step
    if followup.get("policy_id") and followup["policy_id"] != step.get("policy_id"):
        raise InputError("续做时规则库与原任务不同，请重新选择处理要求。")
    for key in ("code_specs", "extra_terms"):
        for value in followup.get(key, []):
            if value not in step.setdefault(key, []):
                step[key].append(value)
    for key, limit in (("task", 5000), ("directives", 8000)):
        if not step.get(key):
            step[key] = followup[key]
        elif followup[key] and followup[key] not in step[key].split("\n本次补充："):
            step[key] += "\n本次补充：" + followup[key]
        if len(step[key]) > limit:
            raise InputError("上次任务的要求过长，请重新说明处理范围和规则。")
    step["scoped"] = bool(step.get("scoped") or followup.get("scoped"))
    step.setdefault("individual", False)
    step.setdefault("policy_id", None)
    step.setdefault("field_rules", []).extend(followup.get("field_rules", []))
    if len(step["field_rules"]) > 160:
        raise InputError("上次任务的规则过多，请重新确认。")
    return step
