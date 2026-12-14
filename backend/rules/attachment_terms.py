"""User-supplied literal masks scoped to selected attachments. Never interpolate a phrase in prompts."""

import json
import re
from collections import defaultdict

from backend.documents.field_rules import InputError, kind_of

LABEL = "指定词"
MAX_BATCH = 20
SCOPE_ERROR = (
    "请逐份写明指定词对应的附件编号，例如 F1 额外遮挡“原词”。如需共同遮挡，请写“全部附件额外遮挡”。"
)
MARK = re.compile(r"〈加遮序号([0-9]+)〉")
SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_extra_terms (
 turn TEXT PRIMARY KEY, chat TEXT NOT NULL, forms TEXT NOT NULL, count INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS extra_terms_by_chat ON chat_extra_terms(chat);
CREATE TABLE IF NOT EXISTS chat_extra_bindings(
 job TEXT NOT NULL, term_set TEXT NOT NULL, PRIMARY KEY(job,term_set)
);
CREATE INDEX IF NOT EXISTS extra_jobs_by_set ON chat_extra_bindings(term_set);
"""
QUOTE = r"(?:“[^“”\r\n]*”|「[^「」\r\n]*」|‘[^‘’\r\n]*’|\x22[^\x22\r\n]*\x22|'[^'\r\n]*')"
JOIN = r"(?:\s*(?:和|与|及|还有|以及|、|,|，|并且)?\s*)"
PIECES = re.compile(QUOTE)
LIST = re.compile(QUOTE + r"(?:" + JOIN + QUOTE + r")*")
ACTION = r"(?:遮挡|全遮|遮住|加遮|隐藏|打码|屏蔽|涂黑|抹除|替换成?星号|替换(?:为|成)\s*\*{3})"
LEADING = re.compile(
    rf"(?:{ACTION}|(?:本次|临时|额外|附加|本轮)(?:的)?(?:遮挡词|敏感词|加遮词|额外词|专有词))"
    r"(?:以下(?:内容|词语|词汇|名字|词))?[\s：:]*$"
)
TRAILING = re.compile(
    rf"^\s*(?:(?:也|再|另外|一并|一起|都|全部|都要|统统|完全|额外|整体|整个|给我|需要|要|请)\s*){{0,5}}{ACTION}"
)
INDICATOR = re.compile(r"(?:本次加遮|临时遮挡词|额外遮挡|额外遮住|本次遮挡词|指定加遮词)\s*[:：]?")
DISALLOW = re.compile(
    r"不要|不要再|无需|不需要|不用|不必|(?<![识分区个特])别|不能|不应|禁止|取消|解除|撤销|无需再|无需进行|不做|排除"
)
SPECIFIC = re.compile(
    r"(?:只|仅)(?:需要|要|需|针对|对|处理|把|将|能|允许|给|遮挡|遮住|全遮|打码|额外|加遮)*$"
)
SUFFIX_FILE = re.compile(
    r"\.(?:txt|tsv|csv|json|ndjson|jsonl|png|jpeg|jpg|webp|docx|pptx|xlsx|pdf|mp4|webm|mkv|mov)$",
    re.I,
)


def validated(forms):
    from backend.rules.term_dictionary import canonical

    selected = {}
    for raw in forms:
        if not isinstance(raw, str):
            raise InputError("请逐行填写本次需要加遮的文字。")
        value = raw.strip()
        key = canonical(value)
        if (
            not 2 <= len(key) <= 120
            or not any(ch.isalnum() for ch in key)
            or any(ord(ch) < 32 for ch in value)
        ):
            raise InputError("每个指定词需要 2 至 120 个字符，含文字或数字，不可跨行。")
        if kind_of(value) != "unknown":
            raise InputError(
                "指定词中有内置字段名。请在处理要求中说明该字段的规则，或改用具体的值。"
            )
        selected.setdefault(key, value)
    if len(selected) > MAX_BATCH:
        raise InputError(f"一次最多增加 {MAX_BATCH} 个指定词。")
    return list(selected.values())


def from_json(raw):
    if not raw:
        return []
    if len(raw) > 20000:
        raise InputError("指定词过长，请分批添加。")
    try:
        data = json.loads(raw)
        if not isinstance(data, list):
            raise ValueError
    except (ValueError, RecursionError) as exc:
        raise InputError("请重新填写指定词。") from exc
    return validated(data)


class _Batch(list):
    """A list for existing intake paths, plus local-only, redacted attachment cues."""

    def __init__(self, forms, template, common):
        super().__init__(forms)
        self.template = template
        self.common = common


def extract(question, provided=()):
    """Only extract a quoted object of an explicit mask instruction, after data blocks were removed."""
    from backend.rules.term_dictionary import Vocabulary, canonical

    forms = validated(provided)
    common = len(forms)
    quoted = []
    if INDICATOR.search(question) or re.search(ACTION, question):
        for left, right in (("“", "”"), ("‘", "’"), ("「", "」"), (chr(34), chr(34))):
            if (left != right and question.count(left) != question.count(right)) or (
                left == right and question.count(left) % 2
            ):
                raise InputError("指定词的引号未闭合，请补全引号后再发送。")
    for span in LIST.finditer(question):
        before = question[max(0, span.start() - 55) : span.start()]
        after = question[span.end() : span.end() + 45]
        lead = LEADING.search(before)
        tail = TRAILING.match(after)
        if not (lead or tail):
            continue
        if re.match(
            r"^\s*(?:列|字段|这一列|的(?:资料|文件|工作簿|文档|表格|清单|数据|视频|图片|信息)|中的|里面的)",
            after,
        ):
            continue
        intent = re.split(r"[，,。；;\n]", before)[-1]
        if DISALLOW.search(intent):
            if re.search("原样|保留|不用|不要|无需|不必|不能|禁止|不应|取消|解除|撤销", intent):
                raise InputError(
                    "本次加遮不支持取消指定原词的遮挡。请将字段规则和新增遮挡要求分开说明。"
                )
            continue
        values = [m[0][1:-1] for m in PIECES.finditer(span[0])]
        if any(kind_of(v) != "unknown" or SUFFIX_FILE.search(v) for v in values):
            if all(kind_of(v) != "unknown" or SUFFIX_FILE.search(v) for v in values):
                continue
            raise InputError("请将文件名或字段名与需要加遮的原词分开填写。")
        if SPECIFIC.search(intent) and not re.search(r"额外|加遮|附加", intent):
            raise InputError(
                "指定词会在现有规则上追加遮挡。若同意保留其他规则，请写“额外遮挡”并用引号标出原词。"
            )
        quoted.append((span, values))
        forms.extend(values)
    if not forms:
        for marker in INDICATOR.finditer(question):
            tail = question[marker.end() :].strip()
            if tail.startswith(("“", "「", "‘", chr(34), "'")) and not PIECES.match(tail):
                raise InputError("指定词的引号未闭合。请补全引号，或通过“加遮词”单独填写。")
        return question, []
    forms = validated(forms)
    hide = Vocabulary(extras=forms).hide
    if not quoted:
        return hide(question), forms
    if MARK.search(question):
        raise InputError(SCOPE_ERROR)
    indices = {canonical(word): i for i, word in enumerate(forms)}
    parts = []
    start = 0
    for span, values in quoted:
        parts.append(hide(question[start : span.start()]))
        parts.extend(f"〈加遮序号{indices[canonical(v.strip())]}〉" for v in values)
        start = span.end()
    parts.append(hide(question[start:]))
    return hide(question), _Batch(forms, "".join(parts), common)


def _assign(template, common, chat, fresh):
    """Resolve the user's own clauses, never a model's paraphrase or reordering."""
    from backend.agent import file_instructions as directives
    from backend.agent.intent_parser import disclosure_safe

    refs = directives.references.sources(chat["sources"])
    ordered = list(fresh) or list(refs.values())
    names = defaultdict(set)
    for row in chat["sources"]:
        if name := row.get("filename"):
            names[disclosure_safe(name).casefold()].add(row["id"])
    assigned = defaultdict(set)
    assigned["*"].update(range(common))
    current = set()
    mentioned = set()
    for clause in directives._split(template):
        targets = set()
        for name in sorted(names, key=len, reverse=True):
            if name and name in clause.casefold():
                jobs = names[name]
                if len(jobs) != 1:
                    raise InputError(SCOPE_ERROR)
                targets.update(jobs)
                clause = re.sub(re.escape(name), "", clause, flags=re.I)
        for code in directives.REFERENCE.findall(clause):
            if code.upper() not in refs:
                raise InputError(SCOPE_ERROR)
            targets.add(refs[code.upper()])
        for number in directives.ORDINAL.findall(clause):
            pos = int(directives.seconds(number)) - 1
            if pos >= len(ordered):
                raise InputError(SCOPE_ERROR)
            targets.add(ordered[pos])
        if targets:
            current = targets
            mentioned.update(targets)
        elif directives.COMMON_SCOPE.search(clause):
            current = set()
        elif re.match(r"(?:其余|其他)(?:文件|附件|的)", clause):
            current = set(ordered) - mentioned
            if not current:
                raise InputError(SCOPE_ERROR)
        if ids := MARK.findall(clause):
            if len(current) != 1 and (
                re.search(r"分别|依次|对应|或者?", clause)
                or len(targets) > 1
                and directives.REFERENCE.search(clause, MARK.search(clause).end())
            ):
                raise InputError(SCOPE_ERROR)
            if re.search(
                r"其中一|某一|前者|后者|第.{1,3}份|[\w-]+\.\w+", directives.ORDINAL.sub("", clause)
            ):
                raise InputError(SCOPE_ERROR)
            for jid in current or {"*"}:
                assigned[jid].update(map(int, ids))
    return {jid: sorted(ids) for jid, ids in assigned.items()}


def _read(raw):
    data = json.loads(raw)
    # Historical rows and manually supplied term sets were plain arrays.
    return {"words": data} if isinstance(data, list) else data


def _for_job(batch, jid):
    if "template" in batch:
        # A library/sample may be attached by a tool only after routing. Without
        # an initial file list, only an unqualified, shared request is usable.
        _assign(batch["template"], batch["common"], {"sources": []}, [])
    if "scope" not in batch:
        return batch["words"]
    scope = batch["scope"]
    return [batch["words"][i] for i in sorted(set(scope["*"]) | set(scope.get(jid, [])))]


def prepare(store, chat, ids, fresh):
    """Freeze scopes before any model-driven screening or file processing."""
    if not ids:
        return
    with store.connection(True) as db:
        for key in ids:
            row = db.execute(
                "SELECT forms FROM chat_extra_terms WHERE turn=? AND chat=?", (key, chat["id"])
            ).fetchone()
            if not row:
                raise InputError(SCOPE_ERROR)
            batch = _read(row[0])
            if "template" not in batch or not chat["sources"]:
                continue
            batch["scope"] = _assign(batch.pop("template"), batch.pop("common"), chat, fresh)
            if {i for group in batch["scope"].values() for i in group} != set(
                range(len(batch["words"]))
            ):
                raise InputError(SCOPE_ERROR)
            db.execute(
                "UPDATE chat_extra_terms SET forms=? WHERE turn=?",
                (json.dumps(batch, ensure_ascii=False), key),
            )


def by_job(store, ids, selected):
    """Require all explicitly named attachments to be present before binding any."""
    result = {jid: [] for jid in selected}
    if not ids:
        return result
    with store.connection() as db:
        for key in ids:
            row = db.execute("SELECT forms FROM chat_extra_terms WHERE turn=?", (key,)).fetchone()
            if not row:
                raise InputError(SCOPE_ERROR)
            batch = _read(row[0])
            if set(batch.get("scope", {})) - {"*"} - result.keys():
                raise InputError(SCOPE_ERROR)
            for jid in result:
                if _for_job(batch, jid):
                    result[jid].append(key)
    return result


def save(store, cid, tid, forms):
    if not forms:
        return
    with store.connection(True) as db:
        save_in_turn(db, cid, tid, forms)


def save_in_turn(db, cid, tid, forms):
    from backend.agent.intent_parser import disclosure_safe

    if not db.execute(
        "SELECT 1 FROM chat_turns WHERE chat=? AND id=? AND state='running'", (cid, tid)
    ).fetchone():
        raise InputError("当前对话已变化，请重新填写加遮词。")
    payload = forms
    if isinstance(forms, _Batch):
        payload = {
            "words": list(forms),
            "template": disclosure_safe(forms.template),
            "common": forms.common,
        }
    db.execute(
        "INSERT INTO chat_extra_terms VALUES(?,?,?,?)",
        (tid, cid, json.dumps(payload, ensure_ascii=False), len(forms)),
    )


def for_chat(db, cid):
    return [
        word
        for row in db.execute("SELECT forms FROM chat_extra_terms WHERE chat=?", (cid,))
        for word in _read(row[0])["words"]
    ]


def pending(chat, tid, fresh):
    ids = []
    for turn in reversed(chat["turns"]):
        if turn["id"] == tid:
            if turn.get("extra_count"):
                ids.append(tid)
            continue
        if (
            not fresh
            or turn.get("action") == "cancel_pending"
            or turn["scope"]
            or turn["attachments"]
        ):
            break
        if turn["state"] in ("waiting_file", "needs_input") and turn.get("extra_count"):
            ids.append(turn["id"])
    return list(reversed(ids))


def bind(db, tid, jid, requested):
    if not requested:
        return
    for key in set(requested):
        row = db.execute(
            """SELECT x.forms FROM chat_turns t JOIN chat_sources cs ON cs.chat=t.chat
               JOIN chat_extra_terms x ON x.chat=t.chat WHERE t.id=? AND cs.job=? AND x.turn=?""",
            (tid, jid, key),
        ).fetchone()
        if not row:
            raise InputError("加遮词与目标附件不属于同一对话，请重新确认。")
        if not _for_job(_read(row[0]), jid):
            raise InputError(SCOPE_ERROR)
        db.execute("INSERT OR IGNORE INTO chat_extra_bindings VALUES(?,?)", (jid, key))


def references(store, jid, requested=()):
    with store.connection() as db:
        existing = [
            r[0]
            for r in db.execute(
                "SELECT term_set FROM chat_extra_bindings WHERE job=? ORDER BY rowid", (jid,)
            )
        ]
        applicable = []
        for key in requested:
            row = db.execute("SELECT forms FROM chat_extra_terms WHERE turn=?", (key,)).fetchone()
            if not row:
                raise InputError(SCOPE_ERROR)
            if _for_job(_read(row[0]), jid):
                applicable.append(key)
    return list(dict.fromkeys([*existing, *applicable]))


def resolve(db, job):
    ids = list(dict.fromkeys(job["config"].get("extra_terms") or []))
    if not ids:
        return []
    rows = list(
        db.execute(
            """SELECT x.turn,x.forms FROM chat_extra_terms x JOIN chat_sources c ON c.chat=x.chat
           JOIN json_each(?) req ON req.value=x.turn WHERE c.job=?""",
            (json.dumps(ids), job["id"]),
        )
    )
    if {r["turn"] for r in rows} != set(ids):
        raise InputError("本文件的加遮词记录已变化，未生成新副本。请重新添加原件和指定词。")
    words = []
    for row in rows:
        selected = _for_job(_read(row["forms"]), job["id"])
        if not selected:
            raise InputError(SCOPE_ERROR)
        words.extend(selected)
    return words


def detach(db, jid):
    links = [
        r[0] for r in db.execute("SELECT term_set FROM chat_extra_bindings WHERE job=?", (jid,))
    ]
    db.execute("DELETE FROM chat_extra_bindings WHERE job=?", (jid,))
    for tid in links:
        db.execute(
            "DELETE FROM chat_extra_terms WHERE turn=? AND NOT EXISTS(SELECT 1 FROM chat_extra_bindings WHERE term_set=?)",
            (tid, tid),
        )
