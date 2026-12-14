"""Conversation references are assigned once. Removing a file must never renumber its neighbours."""

import re

from backend.documents.field_rules import InputError

# The one-time backfill follows the old ordering of visible objects. Triggers allocate
# new numbers in the same transaction as uploads, publications or first inspection.
SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS chat_references(
    chat TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('F','D','I')),
    subject TEXT NOT NULL, number INTEGER NOT NULL CHECK(number>0),
    PRIMARY KEY(chat,kind,subject), UNIQUE(chat,kind,number)
);
INSERT INTO chat_references
 SELECT s.chat,'F',s.job,ROW_NUMBER() OVER(PARTITION BY s.chat ORDER BY s.rowid)
 FROM chat_sources s JOIN jobs j ON j.id=s.job
 WHERE NOT EXISTS (SELECT 1 FROM chat_references r WHERE r.chat=s.chat AND r.kind='F');

INSERT INTO chat_references
 SELECT o.chat,'D',o.id,ROW_NUMBER() OVER(PARTITION BY o.chat ORDER BY t.rowid,o.rowid)
 FROM chat_outputs o JOIN jobs j ON j.id=o.job JOIN chat_turns t ON t.id=o.turn
 WHERE NOT EXISTS (SELECT 1 FROM chat_references r WHERE r.chat=o.chat AND r.kind='D');

INSERT INTO chat_references
 SELECT t.chat,'I',t.id,ROW_NUMBER() OVER(PARTITION BY t.chat ORDER BY t.rowid)
 FROM chat_turns t
 WHERE EXISTS(SELECT 1 FROM chat_inspections i JOIN jobs j ON j.id=i.job WHERE i.turn=t.id)
   AND NOT EXISTS (SELECT 1 FROM chat_references r WHERE r.chat=t.chat AND r.kind='I');

CREATE TRIGGER IF NOT EXISTS reference_on_source AFTER INSERT ON chat_sources
WHEN NOT EXISTS(SELECT 1 FROM chat_references WHERE chat=NEW.chat AND kind='F' AND subject=NEW.job)
BEGIN
    INSERT INTO chat_references VALUES(NEW.chat,'F',NEW.job,
        (SELECT COALESCE(MAX(number),0)+1 FROM chat_references WHERE chat=NEW.chat AND kind='F'));
END;

CREATE TRIGGER IF NOT EXISTS reference_on_output AFTER INSERT ON chat_outputs
WHEN NOT EXISTS(SELECT 1 FROM chat_references WHERE chat=NEW.chat AND kind='D' AND subject=NEW.id)
BEGIN
    INSERT INTO chat_references VALUES(NEW.chat,'D',NEW.id,
        (SELECT COALESCE(MAX(number),0)+1 FROM chat_references WHERE chat=NEW.chat AND kind='D'));
END;

CREATE TRIGGER IF NOT EXISTS reference_on_inspection AFTER INSERT ON chat_inspections
BEGIN
    INSERT INTO chat_references
        SELECT t.chat,'I',NEW.turn,
            (SELECT COALESCE(MAX(number),0)+1 FROM chat_references WHERE chat=t.chat AND kind='I')
        FROM chat_turns t WHERE t.id=NEW.turn AND NOT EXISTS(
            SELECT 1 FROM chat_references WHERE chat=t.chat AND kind='I' AND subject=NEW.turn);
END;
COMMIT;
"""


def by_kind(db, cid):
    labels = {"F": {}, "D": {}, "I": {}}
    for kind, subject, number in db.execute(
        "SELECT kind,subject,number FROM chat_references WHERE chat=? ORDER BY kind,number", (cid,)
    ):
        labels[kind][subject] = f"{kind}{number}"
    return labels


def source_refs(db, cid):
    return {
        job: f"F{n}"
        for job, n in db.execute(
            """SELECT s.job,r.number FROM chat_sources s
          JOIN jobs j ON j.id=s.job AND j.state!='deleting'
          JOIN chat_references r ON r.chat=s.chat AND r.kind='F' AND r.subject=s.job
          WHERE s.chat=? ORDER BY r.number""",
            (cid,),
        )
    }


def sources(items):
    """Older in-memory fixtures may not yet carry assigned numbers."""
    return {s.get("ref") or f"F{i}": s["id"] for i, s in enumerate(items, 1) if s.get("id")}


REF = re.compile(r"(?<![A-Za-z0-9_])([FDI][1-9][0-9]{0,7})(?![A-Za-z0-9_]|\.[A-Za-z0-9])", re.I)
EXCEL = re.compile(r"单元格|工作表|表格坐标|[A-Z]{1,3}[0-9]+\s*[:：至到-]\s*[A-Z]{1,3}[0-9]+", re.I)
EXPANDED = re.compile(
    r"其余|另外的|其他文件|其他附件|和其他|(?:全部|所有)(?:文件|附件|文档|清单|结果|副本)|这几份|不同文件"
)
SKIP_ACTION = (
    r"(?:(?:先|暂时)?(?:不要|不用|无需|请勿|不必|不|别)(?:再)?"
    r"(?:处理|生成|取回|下载|发给|打包|动|修改|执行|操作)|跳过|排除|保持原样)"
)
SKIP_REST = re.compile(
    rf"(?:(?:其余|其他|其它)(?:的)?(?:文件|附件|副本|文档|资料)?\s*(?:都|均)?\s*{SKIP_ACTION}"
    rf"|{SKIP_ACTION}\s*(?:其余|其他|其它)(?:文件|附件|副本|文档|资料))"
)
JOIN = re.compile(r"\s*(?:、|，|,|和|与|及|以及|连同|还有|并且)?\s*")
EXCLUDE = re.compile(rf"(?:除(?:了|去)?|不包括|{SKIP_ACTION})\s*(?:附件|文件|副本)?\s*$")
EXCLUDE_SUFFIX = re.compile(rf"\s*(?:除外|以外|之外|{SKIP_ACTION})")


def _groups(text, kind):
    """Group enumerated references so a prefix also applies to the rest of the list."""
    groups = []
    cells = EXCEL.search(text)
    end = None
    for m in REF.finditer(text):
        ref = m[1].upper()
        if ref[0] != kind:
            continue
        after_exclusion = EXCLUDE_SUFFIX.match(text, m.end())
        # “处理 F1 和 F2，F3 不用处理” starts a new group after the comma.
        if (
            end is not None
            and JOIN.fullmatch(text[end : m.start()])
            and not (after_exclusion and text[end : m.start()].strip() in ("，", ","))
        ):
            groups[-1][1].add(ref)
            end = m.end()
            if after_exclusion:
                groups[-1] = (True, groups[-1][1])
            continue
        prefix = text[: m.start()]
        if cells and not re.search(r"(?:附件|文档|文件|副本|版本|原件|报告)\s*$", prefix):
            continue
        end = m.end()
        groups.append((bool(EXCLUDE.search(prefix) or after_exclusion), {ref}))
    return groups


def specified(text, kind):
    """Recognize only explicit references, without treating worksheet coordinates as files."""
    return {ref for _, refs in _groups(text, kind) for ref in refs}


def validate(text, kind, available, targets, *, event=None, partial=False):
    """Check the whole requested scope, except for lookups that read one record at a time."""
    groups = _groups(text, kind)
    if not groups:
        return
    named = {ref for negative, refs in groups if not negative for ref in refs}
    excluded = {ref for negative, refs in groups if negative for ref in refs}
    chosen = set(targets)
    missing = named - set(available)
    mismatch = bool(chosen & excluded)
    if named:
        if EXPANDED.search(text) and not SKIP_REST.search(text):
            mismatch |= not partial and not named <= chosen
        else:
            mismatch |= not chosen <= named if partial else chosen != named
    if not missing and not mismatch:
        return
    if event:
        event("target_mismatch", "选择范围与用户指定的编号不一致，已拦截。")
    if missing:
        raise InputError(f"当前对话找不到 {'、'.join(sorted(missing))}。请核对编号或重新添加文件。")
    raise InputError("本轮选择与明确指定的编号不一致，请核对要处理的文件。")
