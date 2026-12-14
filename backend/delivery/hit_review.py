"""Local review coordinates for additive, version-bound document edits."""

from dataclasses import replace
from hashlib import sha256

from backend.documents.field_rules import FIELD_NAMES, RULE_NAMES, InputError, kind_of, rule_for
from backend.inspection.hit_locations import located_spans

LIMIT = 100


def editable(work):
    if work.doc is None or work.job["ext"] == "pdf":
        return False
    return hasattr(work.doc, "_cells") or hasattr(work.doc, "slots")


def _hits(work):
    # Coordinates and document digest bind the edit to an exact occurrence, never to a value.
    shared = {id(hit) for _, hit in getattr(work.doc, "shared", ())}
    for index, (where, hit, _) in enumerate(located_spans(work)):
        if id(hit) in shared or hit.fixed is not None:
            continue
        kind = kind_of(hit.field)
        if kind not in FIELD_NAMES or kind == "reference":
            continue
        identity = (
            work.job["id"],
            work.job["meta"].get("source_digest"),
            index,
            where,
            hit.start,
            hit.end,
            kind,
        )
        key = sha256(repr(identity).encode()).hexdigest()
        yield key, where, kind, hit


def checklist(work):
    if not editable(work):
        return {}
    entries = []
    for key, where, kind, hit in _hits(work):
        method = rule_for(hit.field, work.rules)
        if method in ("redact", "keep") or method not in RULE_NAMES:
            continue
        if len(entries) == LIMIT:
            return {"review_hits": entries, "review_hits_truncated": True}
        entries.append(
            dict(key=key, where=where, label=FIELD_NAMES[kind], method=RULE_NAMES[method])
        )
    return {"review_hits": entries} if entries else {}


def apply(work):
    wanted = set(work.config.get("review_masks", ()))
    if not wanted:
        return
    if not editable(work):
        raise InputError("复核位置与文档格式不一致，请重新检查。")
    matches = {key: id(hit) for key, _, _, hit in _hits(work) if key in wanted}
    if set(matches) != wanted:
        raise InputError("原文命中位置已变化，请重新检查后再补遮。")
    selected = set(matches.values())
    groups = (
        (s.hits for s in work.doc.slots)
        if hasattr(work.doc, "slots")
        else (hits for row in work.doc._cells for hits in row.values())
    )
    for hits in groups:
        for i, hit in enumerate(hits):
            if id(hit) in selected:
                hits[i] = replace(hit, fixed="***")
