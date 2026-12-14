"""Keep a conditional ZIP bound to its original members across partial retries."""

import json
import re

from backend.documents.field_rules import InputError
from backend.workspace.job_store import Conflict

SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_bundle_goals(
    turn TEXT PRIMARY KEY, origin TEXT NOT NULL, jobs TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS chat_bundle_origin ON chat_bundle_goals(origin);
"""

# Keep the instruction's scope. An explicit "do not wait for all" must not create a gate.
PACKAGE = r"(?:打包|压缩包|整包|合并下载|一起下载|[Zz][Ii][Pp])"
EACH = r"(?:全部|都|均|所有|每(?:一)?(?:份|个|项)|全都|整批|全数|逐(?:一|份)|无一例外)"
PASS = r"(?:通过|放行|成功|完成|合格|核验完|齐全)"
_PARTIAL = re.compile(
    rf"(?:不用|无需|不必|不要|不需要|无须|不用再|(?<![分识区类特鉴个])别)(?:等待?|要求|等到|等候|必须|确保)?"
    rf".{{0,9}}{EACH}.{{0,14}}{PASS}|(?:先|仅|只){PACKAGE}(?:已)?(?:成功|放行|完成|通过|可用)(?:的|项)|"
    rf"(?:不(?:用|需要|必)?|无须|禁止)(?:一起|整批|全部)?{PACKAGE}(?!前)"
)
ALL = re.compile(
    rf"{EACH}.{{0,20}}{PASS}.{{0,16}}{PACKAGE}|"
    rf"{PACKAGE}.{{0,16}}{EACH}.{{0,15}}{PASS}|"
    rf"(?:任一|有一份|任何一份|有一个|一份|任意一).{{0,15}}(?:失败|未通过|没通过|未放行|缺失|不合格|未完成|没过)"
    rf".{{0,12}}(?:不|禁止|别|暂停|停止|不能|不要).{{0,4}}{PACKAGE}|"
    rf"(?:凑齐|集齐|齐套|备齐|缺一不可|一份也不能少|一个都不能少|全部就绪|无遗漏).{{0,20}}{PACKAGE}|"
    rf"{PACKAGE}.{{0,22}}(?:齐套|缺一不可|一份也不能少|一个都不能少|不允许缺项|不得缺项)|"
    rf"{PASS}(?:之?后|后才|再|才)(?:才|可以|能|允许|再|统一|一起|生成){{0,4}}{PACKAGE}"
)
_MEMBER_COUNT = re.compile(
    r"(?:凑齐|集齐|备齐|这|等齐|等到|全部|总共|共计|合计|一共|共|待)\s*([二两三四五六七八九十]|[2-9]\d*|1\d+)\s*(?:份|个|项)"
    r"|([二两三四五六七八九十]|[2-9]\d*|1\d+)\s*(?:份|个|项)(?:附件|文档|材料|文件|副本)?(?:都|均|全部)"
)


def requires_all(question):
    compact = re.sub(r"\s+", "", question)
    for clause in re.split("[。！？!?；;]", compact):
        if not ALL.search(clause):
            continue
        # "有一份未通过就不要打包" is a gate, not a waiver.
        if re.search(r"(?:失败|未通过|没通过|不合格|没过|未放行).{0,10}(?:别|不|禁止)", clause):
            return True
        if not _PARTIAL.search(clause):
            return True
    return False


def declared_count(question):
    values = []
    for match in _MEMBER_COUNT.finditer(question):
        raw = match[1] or match[2]
        if len(raw) > 4:
            raise InputError("请分批处理，指定本轮应一起打包的文件。")
        values.append(
            int(raw) if raw.isdigit() else "一二三四五六七八九十".index(raw.replace("两", "二")) + 1
        )
    if len(set(values)) > 1:
        raise InputError("打包份数不一致，请明确本轮整批交付的原件编号。")
    return values[0] if values else None


def bind(question, tid, steps, fresh, *, required=False):
    if not (required or requires_all(question)):
        return
    if any(s.get("bundle_goal") for s in steps):
        return  # A resume must not shrink the original group to only the unfinished jobs.
    if set(fresh) - {step["job"] for step in steps}:
        raise InputError("本轮计划没有覆盖全部新附件。请确认要一起打包的文件编号。")
    members = [s["job"] for s in steps if s["action"] == "process"]
    if not members:
        return
    expected = declared_count(question)
    if (
        expected is not None
        and expected != len(members)
        and not all(s.get("screening") for s in steps)
    ):
        raise InputError(
            f"要求整批 {expected} 份，目前仅确认 {len(members)} 份。请补齐原件或明确要一起打包的编号。"
        )
    if len(members) != len(steps) and not all(s.get("screening") for s in steps):
        raise InputError("整批打包需要明确生成范围。请分开说明仅检查和需要一起生成的文件。")
    for s in steps:
        if s["action"] == "process":
            s["bundle_goal"] = {"origin": tid, "jobs": members}


def persist(db, tid, steps):
    writes = [s for s in steps if s["action"] == "process"]
    goals = [s["bundle_goal"] for s in writes if s.get("bundle_goal")]
    if not goals:
        return
    goal = goals[0]
    if len(writes) != len(goals) or any(g != goal for g in goals):
        raise InputError("多批未完成任务的打包条件不同，请逐批继续。")
    if any(s["job"] not in goal["jobs"] for s in writes):
        raise InputError("本轮文件超出了约定的打包范围。")
    db.execute(
        "INSERT INTO chat_bundle_goals VALUES(?,?,?)",
        (tid, goal["origin"], json.dumps(goal["jobs"])),
    )


def status(db, cid, tid):
    """Pin results to this point in history. A later unrelated output may never fill a gap."""
    goal = db.execute(
        """SELECT b.origin,b.jobs,t.rowid AS idx,t.state FROM chat_bundle_goals b
              JOIN chat_turns t ON b.turn=t.id WHERE b.turn=? AND t.chat=?""",
        (tid, cid),
    ).fetchone()
    if not goal:
        return None, []
    jobs = json.loads(goal["jobs"])
    by_job = {}
    for record in db.execute(
        """SELECT w.job,o.id AS output,d.state AS review
          FROM chat_bundle_goals b JOIN chat_turns t ON t.id=b.turn
          JOIN chat_work w ON w.turn=t.id AND w.action='process'
          LEFT JOIN jobs j ON j.id=w.job AND j.state!='deleting'
          LEFT JOIN chat_outputs o ON o.turn=t.id AND o.chat=t.chat AND o.job=j.id
          LEFT JOIN delivery_status d ON d.job=o.job AND d.path=o.path AND d.digest=o.digest
          WHERE t.chat=? AND b.origin=? AND t.rowid<=? ORDER BY t.rowid""",
        (cid, goal["origin"], goal["idx"]),
    ):
        by_job[record["job"]] = record
    ids = []
    waiting = missing = 0
    for job in jobs:
        entry = by_job.get(job)
        if entry and entry["review"] in ("direct", "approved"):
            ids.append(entry["output"])
        elif entry and entry["review"] == "pending":
            waiting += 1
        else:
            missing += 1
    complete = bool(ids) and len(ids) == len(jobs)
    summary = dict(
        total=len(jobs),
        available=len(ids),
        pending=waiting,
        missing=missing,
        ready=complete and goal["state"] == "done",
        complete=complete,
    )
    return summary, ids


def describe(summary):
    note = f"整批打包 · 已放行 {summary['available']}/{summary['total']} 份"
    if summary["pending"]:
        note += f"，待复核 {summary['pending']} 份"
    if summary["missing"]:
        note += f"，未完成或不可用 {summary['missing']} 份"
    return note + "。"


def checked_ids(db, cid, tid):
    summary, ids = status(db, cid, tid)
    if summary and not summary["ready"]:
        raise Conflict(describe(summary) + "所有约定文件通过并放行后才可打包。")
    return ids if summary else None
