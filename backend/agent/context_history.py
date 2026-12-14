"""Bound the active Agent context, with read-only retrieval inside the current chat."""

import re
from collections import Counter

from pydantic import BaseModel, Field

from backend.agent.intent_parser import disclosure_safe
from backend.agent.model_context import model_text

HISTORY = 8
RECENT_CHARS = 1024
FILES = 18
DELIVERIES = 16
PENDING = 12
REPORTS = 12
PAGE = 5
REF = re.compile(r"(?<![a-z0-9_])[FDI][1-9][0-9]{0,7}(?![a-z0-9_])", re.I | re.ASCII)


def _excerpt(text, query, limit):
    if len(text) <= limit:
        return text
    i = text.casefold().find(query.casefold()) if query else 0
    start = min(len(text) - limit, max(0, i - limit // 3))
    return (
        ("…" if start else "")
        + text[start : start + limit]
        + ("…" if start + limit < len(text) else "")
    )


def recent_text(turn):
    """Keep short messages intact. Advertise search even if just one message was clipped."""
    user = model_text(turn["question"])
    assistant = model_text(turn["answer"])
    return {
        "user": user[:RECENT_CHARS],
        "assistant": assistant[:RECENT_CHARS],
        "truncated": len(user) > RECENT_CHARS or len(assistant) > RECENT_CHARS,
    }


def _select(values, priority, limit):
    refs = {r["ref"] for r in values}
    selected = set()
    for ref in priority:
        if ref in refs:
            selected.add(ref)
        if len(selected) >= limit:
            break
    for item in reversed(values):
        if len(selected) >= limit:
            break
        selected.add(item["ref"])
    return [item for item in values if item["ref"] in selected]


class ConversationWindow:
    def __init__(self, payload, prior, by_id, reports):
        self.prior = prior
        self.by_id = by_id
        self.files = {f["ref"]: f for f in payload["files"]}
        self.outputs = {d["ref"]: d for d in payload["deliveries"]}
        self.by_revision = {(d["source"], d["revision"]): d for d in self.outputs.values()}
        self.reports = {
            tid: {"report": ref, "files": files} for ref, (tid, files) in reports.items()
        }
        self.allowed = set()
        self.pending = {v["ref"]: v for v in payload["unfinished"]}
        self.partial = (
            len(prior) > HISTORY
            or any(row.get("truncated") for row in payload["history"])
            or len(self.files) > FILES
            or len(self.outputs) > DELIVERIES
            or len(self.pending) > PENDING
            or len(reports) > REPORTS
        )
        self._prepare(payload)

    def _prepare(self, payload):
        question = payload["current_message"]
        priority = [*payload["new_attachments"], *payload["explicitly_named_available_files"]]
        priority.extend(r.upper() for r in REF.findall(question))
        priority.extend(
            k
            for k, item in self.files.items()
            if item["name"] and item["name"].casefold() in question.casefold()
        )
        if payload.get("selected_revision"):
            priority.insert(0, payload["selected_revision"])
        if payload.get("selected_drawing"):
            priority.insert(0, payload["selected_drawing"]["ref"])
        pending = sorted(self.pending.values(), key=lambda u: u["batch"])
        payload["unfinished"] = _select(pending, priority, PENDING)
        priority.extend(d["source"] for ref, d in self.outputs.items() if ref in priority)
        priority.extend(v["ref"] for v in reversed(payload["unfinished"]))
        priority.extend(ref for h in reversed(payload["history"]) for ref in h["files"])
        selected = _select(payload["files"], priority, FILES)
        payload["files"] = selected
        selected_outputs = dict.fromkeys(priority)
        for row in reversed(payload["deliveries"]):
            if row["source"] in priority:
                selected_outputs.setdefault(row["ref"], None)
        payload["deliveries"] = _select(payload["deliveries"], selected_outputs, DELIVERIES)
        self.allowed.update(
            r["ref"] for r in selected + payload["deliveries"] + payload["unfinished"]
        )
        if self.reports:
            # Preserve chronological order and the latest report, even when an older one is named.
            all_reports = [dict(ref=r["report"], **r) for r in self.reports.values()]
            short = _select(all_reports, priority, REPORTS)
            payload["inspection_reports_oldest_to_newest"] = [
                {"report": r["report"], "files": r["files"]} for r in short
            ]
            self.allowed.update(r["ref"] for r in short)
            self.allowed.update(f for r in short for f in r["files"])
        self.allowed.update(row["source"] for row in payload["deliveries"])
        for h in payload["history"]:
            self.allowed.update(h["files"])
        if self.partial:
            payload["conversation_counts"] = {
                "turns": len(self.prior),
                "files": len(self.files),
                "versions": len(self.outputs),
                "inspection_reports": len(self.reports),
                "unfinished": len(self.pending),
                "latest_states": dict(Counter(f["state"] for f in self.files.values())),
                "history_is_excerpt": True,
            }

    def _links(self, turn):
        ids = [*turn.get("scope", ()), *(f["id"] for f in turn.get("attachments", ()))]
        versions = []
        for art in turn.get("artifacts", ()):
            ref = self.by_id.get(art.get("job"))
            row = self.by_revision.get((ref, art["revision"]))
            if row:
                versions.append(row)
                ids.append(art["job"])
        files = list(dict.fromkeys(self.by_id[j] for j in ids if j in self.by_id))
        return files, versions, self.reports.get(turn["id"])

    def search(self, query="", turn_number=0, offset=0, oldest_first=False):
        """Return up to five historical turn excerpts, with stable file and output references."""
        if not 0 <= offset <= len(self.prior) or turn_number < 0 or len(query) > 120:
            return {"error": "请指定有效的历史轮次、偏移和不超过 120 字的关键词。"}
        query = query.strip()
        needle = query.casefold()
        indices = range(len(self.prior)) if oldest_first else range(len(self.prior) - 1, -1, -1)
        found = []
        seen = 0
        for i in indices:
            if turn_number and i + 1 != turn_number:
                continue
            turn = self.prior[i]
            refs, versions, report = self._links(turn)
            if needle:
                targets = [*refs, *(v["ref"] for v in versions)]
                if report:
                    targets.append(report["report"])
                if REF.fullmatch(query):
                    if query.upper() not in targets:
                        continue
                elif not any(
                    needle in str(x).casefold()
                    for x in (
                        turn["question"],
                        turn["answer"],
                        *targets,
                        *(self.files[ref]["name"] for ref in refs),
                    )
                ):
                    continue
            if seen < offset:
                seen += 1
                continue
            if len(found) == PAGE:
                return {"items": found, "next_offset": offset + len(found)}
            data = {
                "turn": i + 1,
                "state": turn["state"],
                "user": _excerpt(model_text(turn["question"]), query, 230),
                "assistant": _excerpt(model_text(turn["answer"]), query, 170),
                "files": [self.files[x] for x in refs[:6]],
                "deliveries": versions[:6],
            }
            if report:
                data["inspection"] = report
                self.allowed.add(report["report"])
            if outstanding := [self.pending[ref] for ref in refs[:6] if ref in self.pending]:
                data["unfinished"] = outstanding
            self.allowed.update(refs[:6])
            self.allowed.update(v["ref"] for v in versions[:6])
            found.append(data)
        return {"items": found, "next_offset": None}


class LocalSearch(BaseModel):
    model_config = {"extra": "forbid"}
    archived: bool = False
    query: str = Field(min_length=1, max_length=120)
    offset: int = Field(default=0, ge=0)


def search_turns(store, data):
    """Local sidebar only. Never search uploaded file bodies. Use POST to keep keywords out of URLs."""
    term = data.query.strip()
    if not term:
        return {"items": [], "next_offset": None}
    with store.connection() as db:
        rows = list(
            db.execute(
                """WITH content(turn,part,value,priority) AS (
                 SELECT id,'提问',question,1 FROM chat_turns
                 UNION ALL SELECT id,'答复',answer,2 FROM chat_turns
                 UNION ALL SELECT s.added_in,'附件',j.filename,3 FROM chat_sources s
                    JOIN jobs j ON j.id=s.job WHERE j.state!='deleting'
                 UNION ALL SELECT o.turn,'交付',o.filename,4 FROM chat_outputs o
                    JOIN jobs j ON j.id=o.job WHERE j.state!='deleting'
             ), hits AS (
                 SELECT turn,part,value,row_number() over (partition by turn order by priority) AS n
                 FROM content WHERE instr(lower(value),lower(?))>0
             )
             SELECT c.id,c.title,t.id AS turn,t.created,h.part,h.value FROM hits h
             JOIN chat_turns t ON t.id=h.turn JOIN chat_history c ON c.id=t.chat
             WHERE n=1 AND c.archived=? ORDER BY t.created DESC,t.rowid DESC LIMIT 31 OFFSET ?""",
                (term, int(data.archived), data.offset),
            )
        )
    items = []
    for row in rows[:30]:
        entry = dict(row)
        entry["snippet"] = _excerpt(disclosure_safe(entry.pop("value")), term, 80)
        items.append(entry)
    return {"items": items, "next_offset": data.offset + 30 if len(rows) > 30 else None}
