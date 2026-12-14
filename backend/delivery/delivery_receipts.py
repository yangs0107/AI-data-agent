"""Local comparison of an operator's file digest and version-specific release state."""

import json
import re
import time
from collections import Counter
from pathlib import Path
from urllib.parse import quote

from fastapi.responses import Response
from pydantic import BaseModel, Field

from backend.agent.cancellation import checkpoint
from backend.documents.field_rules import FIELD_NAMES, RULE_NAMES, kind_of, rule_for
from backend.rules.project_rules import effective
from backend.delivery.release_review import ALLOWED, audit
from backend.workspace.job_store import Conflict, checked_source, checksum
from backend.media.ocr_detection import TARGETS

SCHEMA = """
CREATE INDEX IF NOT EXISTS review_digest_idx ON delivery_reviews(digest);
CREATE TABLE IF NOT EXISTS chat_comparisons(turn TEXT PRIMARY KEY, results TEXT NOT NULL);
"""
TOPIC = re.compile(
    r"验真|核对|比对|一致|相同|改动|修改过|篡改|验副本|核实|核验|放行|查验|还能外发|重新外发|核查|可信|摘要|校验|哈希|SHA.?256",
    re.I,
)
STATES = {
    "direct": "自动放行",
    "approved": "人工放行",
    "pending": "待复核",
    "rejected": "已退回",
    "revoked": "已撤回",
    "blocked": "已拦截",
}
TEXT = {
    "released": "内容与登记副本一致，核对时该版本已放行。",
    "held": "内容一致，但核对时该版本未放行。请勿使用这份文件外发。",
    "ambiguous": "相同内容对应多个版本，请指定交付记录后核对，不自动认定可以外发。",
    "different": "文件内容与指定版本不一致，请核对所选文件或重新取回正确的副本。",
    "unknown": "工作区没有找到与此内容一致的副本。仅凭这一点无法判断文件是否被修改。",
    "unavailable": "本机登记的副本已缺失或内容发生变化，无法确认一致性。",
}
COLUMNS = """SELECT d.id,d.job,d.path,d.digest,d.state,d.version,d.created,d.policy_version,
                j.filename,j.kind,o.revision,json_extract(d.report,'$.passed') AS verified
           FROM delivery_status d JOIN jobs j ON j.id=d.job AND j.state!='deleting'
           LEFT JOIN published_outputs o ON o.job=d.job AND o.path=d.path AND o.digest=d.digest"""
MAX_CHOICES = 24


class Comparison(BaseModel):
    model_config = {"extra": "forbid"}
    digest: str = Field(pattern="^[A-Fa-f0-9]{64}$")
    review_id: str | None = Field(default=None, pattern="^[a-f0-9]{32}$")


def _matches(db, digest, rid):
    if rid:
        rows = db.execute(COLUMNS + " WHERE d.id=?", (rid,)).fetchall()
        if not rows:
            raise KeyError(rid)
        return 1, rows
    rows = db.execute(
        COLUMNS + " WHERE d.digest=? ORDER BY d.created DESC LIMIT ?", (digest, MAX_CHOICES + 1)
    ).fetchall()
    if len(rows) <= MAX_CHOICES:
        return len(rows), rows
    count = db.execute(
        """SELECT count(*) FROM delivery_reviews d JOIN jobs j ON j.id=d.job
           WHERE d.digest=? AND j.state!='deleting'""",
        (digest,),
    ).fetchone()[0]
    return count, rows[:MAX_CHOICES]


def _intact(store, row):
    if not row["verified"]:
        return False
    path = store.directory(row["job"]) / row["path"]
    try:
        return path.is_file() and checksum(path) == row["digest"]
    except OSError:
        return False


def _record(row):
    return {
        "id": row["id"],
        "ref": "YM-" + row["id"][:12].upper(),
        "revision": row["revision"],
        "created": row["created"],
        "format": Path(row["path"]).suffix.lstrip(".").upper(),
        "state": row["state"],
        "label": STATES.get(row["state"], "状态待核对"),
        "review_version": row["version"],
    }


def _key(matches):
    n, rows = matches
    return n, [(r["id"], r["version"], r["state"], r["digest"], r["revision"]) for r in rows]


def compare(store, digest, review_id=None, *, from_chat=False):
    digest = digest.lower()
    with store.connection() as db:
        db.execute("BEGIN")
        before = _matches(db, digest, review_id)
    total, rows = before
    if not total:
        outcome = "unknown"
    elif review_id and rows[0]["digest"] != digest:
        outcome = "different"
    elif total > 1:
        # Byte identity alone cannot distinguish a pending/revoked version from an approved one.
        outcome = "ambiguous"
    elif not _intact(store, rows[0]):
        outcome = "unavailable"
    elif rows[0]["state"] in ALLOWED:
        outcome = "released"
    else:
        outcome = "held"
    checkpoint()
    with store.connection(True) as db:
        if _key(_matches(db, digest, review_id)) != _key(before):
            raise Conflict("核对期间交付记录发生变化，请重新核对当前状态。")
        if total == 1:
            audit(db, "compare", rows[0], TEXT[outcome])
    records = [] if outcome == "different" else [_record(r) for r in rows]
    if from_chat:
        for record in records:
            # Never send an internal review ID, a digest, a source name or a download URL to the model.
            record.pop("id")
    return {
        "outcome": outcome,
        "message": TEXT[outcome],
        "checked_at": time.time(),
        "count": 0 if outcome == "different" else total,
        "items": records,
    }


def compare_source(store, jid, rid=None):
    job = store.get(jid)
    if job["state"] == "deleting":
        raise Conflict("所选附件正在移除。")
    source = checked_source(store, job)
    digest = job["meta"].get("source_digest") or checksum(source)
    return compare(store, digest, rid, from_chat=True)


def _safe_counts(raw):
    allowed = TARGETS | {"人脸", "车牌", "车标", "敏感文字", "手动选区", "复扫补遮"}
    return {label: n for label, n in raw.items() if label in allowed and type(n) is int}


def receipt(store, rid):
    with store.connection() as db:
        _, rows = _matches(db, "", rid)
    row = rows[0]
    if not _intact(store, row):
        raise Conflict("当前副本与核验记录不一致，无法导出核对单。")
    with store.connection(True) as db:
        current = _matches(db, "", rid)
        if _key(current) != _key((1, rows)):
            raise Conflict("导出期间复核状态已更新，请重新核对。")
        raw = db.execute(
            """SELECT d.report,o.evidence FROM delivery_reviews d
               LEFT JOIN published_outputs o ON o.job=d.job AND o.path=d.path AND o.digest=d.digest
               WHERE d.id=?""",
            (rid,),
        ).fetchone()
        audit(db, "receipt", row)
    info = _record(row)
    evidence = json.loads(raw["evidence"] or "{}")
    summary = json.loads(raw["report"])
    methods = effective(
        evidence.get("policy") or {}, evidence.get("settings") or {}, evidence.get("format")
    )
    totals = Counter()
    for field, n in summary.get("detected", {}).items():
        if type(n) is not int:
            continue
        label = FIELD_NAMES.get(kind_of(field), "自定义字段")
        method = RULE_NAMES.get(rule_for(field, methods))
        totals[label + (" · " + method if method else "")] += n
    structure = summary.get("structure") or {}
    return {
        "核对单版本": 1,
        "交付编号": info["ref"],
        "副本格式": info["format"],
        "对话版本": info["revision"],
        "登记时间": _stamp(info["created"]),
        "核对时间": _stamp(time.time()),
        "核对时状态": info["label"],
        "复核记录版本": info["review_version"],
        "SHA-256": row["digest"],
        "规则版本": row["policy_version"],
        "自动核验": bool(row["verified"]),
        "字段统计": dict(totals),
        "文档结构": {
            k: structure[k]
            for k in ("pages", "slides", "hidden_slides", "sheets", "hidden_sheets", "tables")
            if type(structure.get(k)) is int
        },
        "检查数量": {
            k: summary[k]
            for k in (
                "frames",
                "covered_frames",
                "changed",
                "preserved",
                "verified_pages",
                "residual_checks",
            )
            if type(summary.get(k)) is int
        },
        "画面类别": _safe_counts(summary.get("categories", {})),
        "内嵌图像": _safe_counts(summary.get("image_hits", {})),
        "说明": "核对单仅记录生成时的内容摘要与核对时的状态。使用前需回工作台重新核对当前放行状态。核对单不含数字签名。",
    }


def _stamp(value):
    return time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(value))


def mount(app):
    @app.post("/api/receipts/compare")
    def check(data: Comparison):
        return compare(app.state.store, data.digest, data.review_id)

    @app.get("/api/receipts/{rid}")
    def get_receipt(rid: str):
        data = receipt(app.state.store, rid)
        name = quote("交付核对单-" + data["交付编号"] + ".json")
        return Response(
            content=json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"),
            media_type="application/json",
            headers={"Content-Disposition": "attachment; filename*=UTF-8''" + name},
        )
