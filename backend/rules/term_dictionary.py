"""Versioned workspace vocabulary. Originals stay in the local dictionary, never in job snapshots."""

import json
import heapq
import re
import time
import uuid
from array import array
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal

from pydantic import BaseModel, Field

from backend.documents.field_rules import FOLD, INVISIBLE, InputError
from backend.rules import code_rules
from backend.rules import attachment_terms as extra_terms

SCHEMA = """
CREATE TABLE IF NOT EXISTS term_revisions(
 id TEXT NOT NULL,version INTEGER NOT NULL,enabled INTEGER NOT NULL,category TEXT NOT NULL,
 method TEXT NOT NULL,token TEXT NOT NULL,forms TEXT NOT NULL,created REAL NOT NULL,
 PRIMARY KEY(id,version));
CREATE VIEW IF NOT EXISTS current_terms AS
 SELECT r.* FROM term_revisions r
 JOIN (SELECT id,max(version) AS version FROM term_revisions GROUP BY id) c
 ON c.id=r.id AND c.version=r.version;
"""
CATEGORIES = {
    "project": "项目",
    "company": "机构",
    "person": "人员",
    "product": "产品",
    "other": "自定义",
}
CASE_FOLD = FOLD | {ord(ch): ord(ch.lower()) for ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"}
for code in range(0xFF21, 0xFF3B):
    CASE_FOLD[code] = code - 0xFEE0 + 32


def canonical(value):
    return INVISIBLE.sub("", value.translate(CASE_FOLD))


class TermEntry(BaseModel):
    category: Literal["project", "company", "person", "product", "other"]
    method: Literal["redact", "alias"]
    forms: list[str] = Field(min_length=1, max_length=30)
    version: int = 0
    enabled: bool = True


class Toggle(BaseModel):
    enabled: bool
    version: int


class Trial(BaseModel):
    text: str = Field(min_length=1, max_length=16000)


def _metadata(row):
    return {k: row[k] for k in ("id", "version", "category", "method", "token")}


def _public(row):
    return _metadata(row) | {
        "enabled": bool(row["enabled"]),
        "count": len(json.loads(row["forms"])),
        "updated": row["created"],
    }


class Vocabulary:
    def __init__(self, rows=(), codes=(), extras=()):
        codes = list(codes)
        self.code_snapshot = [
            {"id": r["id"], "version": r["version"]} for r in codes if "id" in r.keys()
        ]
        self.code_pattern = code_rules.compile_codes(codes)
        self.patterns = {}
        self.snapshot = []
        for row in rows:
            self.snapshot.append(_metadata(row))
            category = CATEGORIES[row["category"]]
            label = category + "词"
            replacement = (
                "***" if row["method"] == "redact" else "〔" + category + "·" + row["token"] + "〕"
            )
            for form in json.loads(row["forms"]):
                self.patterns[canonical(form)] = (label, replacement)
        self.extras = {canonical(word) for word in extras if word}
        self.extra_seen = set()
        self.extra_initial = {}
        for word in self.extras:
            self.extra_initial.setdefault(word[0], []).append(word)
            self.patterns[word] = (extra_terms.LABEL, "***")
        self.regex = None
        if self.patterns:
            # Prefer the longest variant at the same starting point. Strings are always literal.
            self.regex = re.compile(
                "(?=("
                + "|".join(re.escape(v) for v in sorted(self.patterns, key=len, reverse=True))
                + "))"
            )

    def __bool__(self):
        return bool(self.patterns or self.code_pattern)

    def _hits(self, raw):
        literals = (
            ((m.start(1), m.end(1), *self.patterns[m[1]]) for m in self.regex.finditer(raw))
            if self.regex
            else ()
        )
        codes = (
            ((m.start(), m.end(), code_rules.LABEL, "***") for m in self.code_pattern.finditer(raw))
            if self.code_pattern
            else ()
        )
        pending = None
        for start, end, label, replacement in heapq.merge(literals, codes):
            if self.extras:
                nested = [
                    term
                    for term in self.extra_initial.get(raw[start], ())
                    if raw.startswith(term, start, end)
                ]
                if nested:
                    self.extra_seen.update(nested)
                    label, replacement = extra_terms.LABEL, "***"
            if pending:
                if start < pending[1]:
                    if end <= pending[1] and label not in {extra_terms.LABEL, code_rules.LABEL}:
                        continue
                    # Merge partial overlaps, including literals starting inside another literal.
                    if extra_terms.LABEL in (label, pending[2]):
                        category = extra_terms.LABEL
                    elif code_rules.LABEL in (label, pending[2]):
                        category = code_rules.LABEL
                    else:
                        category = "专有词"
                    pending = (pending[0], max(end, pending[1]), category, "***")
                    continue
                yield pending
            pending = (start, end, label, replacement)
        if pending:
            yield pending

    def matches(self, text):
        if not self or not isinstance(text, str):
            return
        raw = text.translate(CASE_FOLD)
        original = None
        if INVISIBLE.search(raw):
            original = array("I", (i for i, ch in enumerate(raw) if not INVISIBLE.match(ch)))
            raw = INVISIBLE.sub("", raw)
        for start, end, category, replacement in self._hits(raw):
            if original is not None:
                start, end = original[start], original[end - 1] + 1
            yield start, end, category, replacement

    def contains(self, text):
        if not self or not isinstance(text, str):
            return False
        raw = canonical(text)
        return bool(
            (self.regex and self.regex.search(raw))
            or (self.code_pattern and self.code_pattern.search(raw))
        )

    def hide(self, text):
        if not self or not isinstance(text, str):
            return text
        pieces = []
        pos = 0
        for start, end, category, _ in self.matches(text):
            pieces.extend((text[pos:start], "〈" + category + "〉"))
            pos = end
        return "".join(pieces) + text[pos:]


EMPTY = Vocabulary()
MODEL_TERMS = ContextVar("model_terms", default=EMPTY)


def active(db):
    return Vocabulary(
        db.execute("SELECT * FROM current_terms WHERE enabled=1 ORDER BY id"), code_rules.active(db)
    )


def for_job(store, job):
    records = job["policy"].get("vocabulary", [])
    specs = job["policy"].get("code_rules", [])
    temporary = job["config"].get("code_specs")
    if not records and not specs and not temporary and not job["config"].get("extra_terms"):
        return EMPTY
    with store.connection() as db:
        extras = extra_terms.resolve(db, job)
        codes = code_rules.load_versions(db, specs)
        if temporary:
            codes.extend(temporary)
        expected = {(r["id"], r["version"]) for r in records}
        rows = list(
            db.execute(
                """SELECT r.* FROM term_revisions r JOIN json_each(?) x
                  ON r.id=json_extract(x.value,'$.id') AND r.version=json_extract(x.value,'$.version')""",
                (json.dumps(records),),
            )
        )
    if {(r["id"], r["version"]) for r in rows} != expected:
        raise InputError("该文件使用的专有词库版本不完整，请重新添加原件。")
    return Vocabulary(rows, codes, extras=extras)


@contextmanager
def model_context(store, cid=None, additional=()):
    """Mask both active terms and old terms still referenced by this conversation."""
    with store.connection() as db:
        if cid:
            rows = db.execute(
                """SELECT * FROM current_terms WHERE enabled=1
                UNION SELECT r.* FROM term_revisions r JOIN chat_sources cs
                JOIN jobs j ON j.id=cs.job JOIN json_each(j.policy,'$.vocabulary') x
                ON r.id=json_extract(x.value,'$.id') AND r.version=json_extract(x.value,'$.version')
                WHERE cs.chat=?""",
                (cid,),
            ).fetchall()
            codes = code_rules.for_conversation(db, cid)
            codes.extend(
                spec
                for r in db.execute(
                    """SELECT p.spec FROM code_proposals p JOIN chat_turns t ON p.turn=t.id
                   WHERE t.chat=?""",
                    (cid,),
                )
                for spec in code_rules.proposals(r["spec"])
            )
            vocabulary = Vocabulary(
                rows, codes, extras=[*extra_terms.for_chat(db, cid), *additional]
            )
        else:
            vocabulary = active(db)
    marker = MODEL_TERMS.set(vocabulary)
    try:
        yield vocabulary
    finally:
        MODEL_TERMS.reset(marker)


def _save(store, data, group=None):
    from backend.workspace.job_store import Conflict

    forms = [s.strip() for s in data.forms]
    if any(
        not 2 <= len(canonical(s)) <= 120
        or "\n" in s
        or "\r" in s
        or not any(ch.isalnum() for ch in s)
        for s in forms
    ):
        raise InputError("每个词条需为 2 至 120 个字符，包含文字或数字。")
    keys = set(map(canonical, forms))
    if len(keys) != len(forms):
        raise InputError("本组有重复写法，请合并后再保存。")
    with store.connection(True) as db:
        if group:
            old = db.execute("SELECT * FROM current_terms WHERE id=?", (group,)).fetchone()
            if not old:
                raise KeyError(group)
            if old["version"] != data.version:
                raise Conflict("该词组已更新，请刷新后重试。")
            token = old["token"]
        else:
            if data.version:
                raise InputError("新增词组时无需指定旧版本。")
            group = uuid.uuid4().hex
            token = group[:10].upper()
        if data.enabled:
            others = Vocabulary(
                db.execute("SELECT * FROM current_terms WHERE enabled=1 AND id<>?", (group,)),
                code_rules.active(db),
            )
            if keys.intersection(others.patterns):
                raise Conflict("该写法已属于其他启用中的词组。")
            if len(keys) + len(others.patterns) > 1500:
                raise InputError("工作区最多同时启用 1500 条写法。")
            aliases = [
                "〔" + CATEGORIES[row["category"]] + "·" + row["token"] + "〕"
                for row in others.snapshot
                if row["method"] == "alias"
            ]
            if data.method == "alias":
                aliases.append("〔" + CATEGORIES[data.category] + "·" + token + "〕")
            if any(
                others.contains(alias) or any(k in canonical(alias) for k in keys)
                for alias in aliases
            ):
                raise InputError("专有词与替代代号冲突，请使用更具体的词组或整体遮挡。")
        db.execute(
            "INSERT INTO term_revisions VALUES(?,?,?,?,?,?,?,?)",
            (
                group,
                data.version + 1,
                data.enabled,
                data.category,
                data.method,
                token,
                json.dumps(forms, ensure_ascii=False),
                time.time(),
            ),
        )
        row = db.execute("SELECT * FROM current_terms WHERE id=?", (group,)).fetchone()
        return _public(row)


def mount_vocabulary(app):
    @app.get("/api/terms")
    def groups():
        with app.state.store.connection() as db:
            items = [
                _public(row)
                for row in db.execute("SELECT * FROM current_terms ORDER BY created DESC")
            ]
        return {"categories": CATEGORIES, "items": items}

    @app.get("/api/terms/{group}")
    def read(group: str):
        with app.state.store.connection() as db:
            row = db.execute("SELECT * FROM current_terms WHERE id=?", (group,)).fetchone()
        if not row:
            raise KeyError(group)
        return _public(row) | {"forms": json.loads(row["forms"])}

    @app.post("/api/terms", status_code=201)
    def create(data: TermEntry):
        return _save(app.state.store, data)

    @app.put("/api/terms/{group}")
    def update(group: str, data: TermEntry):
        return _save(app.state.store, data, group)

    @app.put("/api/terms/{group}/enabled")
    def toggle(group: str, data: Toggle):
        entry = read(group)
        return _save(app.state.store, TermEntry.model_validate(entry | data.model_dump()), group)

    @app.post("/api/terms/try")
    def trial(data: Trial):
        from backend.documents.text_detection import TextDetector, edit_value
        from backend.rules.pseudonyms import transient

        with app.state.store.connection() as db:
            terms = active(db)
            rules = json.loads(
                db.execute("SELECT rules FROM policies WHERE id='standard'").fetchone()[0]
            )
        rules = transient(rules)
        hits = TextDetector(rules, terms=terms).recognize(None, data.text)
        return {
            "output": edit_value(data.text, hits, rules),
            "counts": dict(Counter(h.field for h in hits if h.fixed is not None)),
        }

    @app.post("/api/terms/search")
    def search(data: Trial):
        term = canonical(data.text.strip())
        with app.state.store.connection() as db:
            rows = db.execute("SELECT id,token,forms FROM current_terms")
            return {
                "ids": [
                    r["id"]
                    for r in rows
                    if term in r["token"].lower()
                    or any(term in canonical(s) for s in json.loads(r["forms"]))
                ]
            }
