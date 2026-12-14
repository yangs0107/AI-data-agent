"""Local fixed-format identifiers. Rules store a literal prefix, an alphabet and a length."""

import json
import re
import time
import uuid
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from backend.documents.field_rules import InputError, normalized

LABEL = "业务编码"
SCHEMA = """
CREATE TABLE IF NOT EXISTS code_revisions(
 id TEXT NOT NULL, version INTEGER NOT NULL, name TEXT NOT NULL, enabled INTEGER NOT NULL,
 prefix TEXT NOT NULL, alphabet TEXT NOT NULL, width INTEGER NOT NULL, created REAL NOT NULL,
 PRIMARY KEY(id,version));
CREATE VIEW IF NOT EXISTS current_codes AS
 SELECT r.* FROM code_revisions r JOIN (SELECT id,max(version) AS version FROM code_revisions GROUP BY id) c
 ON c.id=r.id AND c.version=r.version;
CREATE TABLE IF NOT EXISTS code_proposals(turn TEXT PRIMARY KEY,spec TEXT NOT NULL);
"""
ALPHABETS = {"digits": "[0-9]", "letters": "[a-z]", "alnum": "[a-z0-9]"}


class CodeSpec(BaseModel):
    model_config = {"extra": "forbid"}
    prefix: str = Field(min_length=1, max_length=24)
    alphabet: Literal["digits", "letters", "alnum"]
    width: int = Field(ge=1, le=48)

    @field_validator("prefix")
    @classmethod
    def literal(cls, value):
        prefix = normalized(value.strip())
        if not re.fullmatch(r"[a-zA-Z0-9_\u3400-\u9fff-]{1,24}", prefix) or not re.search(
            r"[a-zA-Z\u3400-\u9fff]", prefix
        ):
            raise ValueError("前缀仅支持字母、汉字、数字、下划线和短横线，且须包含字母或汉字。")
        return prefix


class CodeEntry(CodeSpec):
    name: str = Field(min_length=1, max_length=60)
    enabled: bool = True
    version: int = Field(default=0, ge=0)


class Trial(BaseModel):
    spec: CodeSpec
    text: str = Field(min_length=1, max_length=16000)


def validate(spec):
    if len(spec.prefix) + spec.width < 4:
        raise InputError("前缀和后续编码合计至少需 4 个字符。")
    return spec


def compile_codes(rows):
    expressions = set()
    for r in rows:
        prefix = normalized(r["prefix"]).lower()
        expressions.add(
            re.escape(prefix) + ALPHABETS[r["alphabet"]] + "{" + str(int(r["width"])) + "}"
        )
    if not expressions:
        return None
    return re.compile(
        "(?<![a-z0-9])(?:" + "|".join(sorted(expressions, key=len, reverse=True)) + ")(?![a-z0-9])"
    )


SIZE_HINT = re.compile(r"([0-9]{1,2}|[零一二两三四五六七八九十]{1,3})\s*(?:位|个)")
DECLARATION = re.compile(
    r"(?<![a-z0-9_-])([a-z][a-z0-9_-]{0,23})(?![a-z0-9_-])"
    r"[ \t\x60”’'\",、]*(?:(?:为)?前缀|开头)?[ \t,、]*"
    r"(?:后(?:面)?(?:接|跟|跟着|是)|加上?|接着|接|\+)?\s*"
    + SIZE_HINT.pattern
    + r"\s*((?:英文)?字母(?:[和或及与、/]*数字)?|数字(?:[和或及与、/]*(?:英文)?字母)?|英数(?:字母)?)",
    re.I,
)


def alphabet_for(text):
    digits = "数字" in text or "英数" in text
    letters = "字母" in text or "英数" in text
    return "alnum" if digits and letters else "letters" if letters else "digits" if digits else None


def declared(text):
    """Keep the prefix, width and alphabet together when a request names several formats."""
    from backend.rules.masking_scope import seconds

    text = normalized(text)
    return {
        (m[1].lower(), int(seconds(m[2])), alphabet_for(m[3])) for m in DECLARATION.finditer(text)
    }


def identity(value):
    return (value["prefix"].lower(), value["width"], value["alphabet"])


def proposals(value):
    data = json.loads(value)
    return data if isinstance(data, list) else [data]


def format_instruction(text):
    text = normalized(text)
    if re.search(
        r"(?:不遮|不要处理|不要遮挡|无需脱敏|保留)(?:这些|所有|全部)?(?:业务编码|内部编号|供应商编号|员工编号|工号|以)",
        text,
    ):
        return False
    return bool(
        declared(text)
        or (
            SIZE_HINT.search(text)
            and re.search("开头|前缀|后接|后跟|接着", text)
            and re.search("数字|字母|英数", text)
            and re.search("[a-zA-Z]|业务编码|编号|工号|序列号|料号", text)
        )
    )


def authorized(spec, question):
    """Validate a one-task template against explicit user-supplied parameters."""
    from backend.rules.masking_scope import seconds

    message = normalized(question).lower()
    if not format_instruction(message):
        return False
    if expected := declared(message):
        return identity(spec.model_dump()) in expected
    literal = r"(?<![a-z0-9])" + re.escape(spec.prefix.lower()) + r"(?![a-z0-9])"
    if not re.search(literal, message) or not re.search("开头|前缀|后接|后跟|接着", message):
        return False
    if spec.width not in {int(seconds(m[1])) for m in SIZE_HINT.finditer(message)}:
        return False
    return alphabet_for(message) == spec.alphabet


def active(db):
    return list(db.execute("SELECT * FROM current_codes WHERE enabled=1 ORDER BY id"))


def for_conversation(db, cid):
    return list(
        db.execute(
            """SELECT * FROM current_codes WHERE enabled=1
           UNION SELECT r.* FROM code_revisions r JOIN chat_sources cs
           JOIN jobs j ON j.id=cs.job JOIN json_each(j.policy,'$.code_rules') x
           ON r.id=json_extract(x.value,'$.id') AND r.version=json_extract(x.value,'$.version')
           WHERE cs.chat=?""",
            (cid,),
        )
    )


def load_versions(db, items):
    if not items:
        return []
    rows = list(
        db.execute(
            """SELECT r.* FROM code_revisions r JOIN json_each(?) x
           ON r.id=json_extract(x.value,'$.id') AND r.version=json_extract(x.value,'$.version')""",
            (json.dumps(items),),
        )
    )
    if {(r["id"], r["version"]) for r in rows} != {(r["id"], r["version"]) for r in items}:
        raise InputError("该文件使用的业务编码规则版本不完整。")
    return rows


def _public(row):
    return {k: row[k] for k in ("id", "name", "version", "alphabet", "width", "created")} | {
        "enabled": bool(row["enabled"])
    }


def save(store, entry, rule=None):
    from backend.workspace.job_store import Conflict
    from backend.rules.term_dictionary import CATEGORIES, canonical

    validate(entry)
    name = entry.name.strip()
    if not name:
        raise InputError("请填写规则名称。")
    with store.connection(True) as db:
        previous = (
            db.execute("SELECT * FROM current_codes WHERE id=?", (rule,)).fetchone()
            if rule
            else None
        )
        if rule and not previous:
            raise KeyError(rule)
        if entry.version != (previous["version"] if previous else 0):
            raise Conflict("业务编码规则已更新，请刷新后再试。")
        key = rule or uuid.uuid4().hex
        if entry.enabled:
            if any(
                other["id"] != key
                and canonical(other["prefix"]) == canonical(entry.prefix)
                and other["alphabet"] == entry.alphabet
                and other["width"] == entry.width
                for other in active(db)
            ):
                raise Conflict("相同格式已启用，请编辑已有规则。")
            pattern = compile_codes([entry.model_dump()])
            for group in db.execute(
                "SELECT category,token FROM current_terms WHERE enabled=1 AND method='alias'"
            ):
                if pattern.search(
                    canonical("〔" + CATEGORIES[group["category"]] + "·" + group["token"] + "〕")
                ):
                    raise Conflict("该格式与正在使用的专有词代号冲突，请调整前缀。")
        db.execute(
            "INSERT INTO code_revisions VALUES(?,?,?,?,?,?,?,?)",
            (
                key,
                entry.version + 1,
                name,
                entry.enabled,
                entry.prefix,
                entry.alphabet,
                entry.width,
                time.time(),
            ),
        )
        return _public(db.execute("SELECT * FROM current_codes WHERE id=?", (key,)).fetchone())


def mount(app):
    @app.get("/api/code-rules")
    def codes():
        with app.state.store.connection() as db:
            return [
                _public(r) for r in db.execute("SELECT * FROM current_codes ORDER BY created DESC")
            ]

    @app.get("/api/code-rules/{rid}")
    def view(rid: str):
        with app.state.store.connection() as db:
            row = db.execute("SELECT * FROM current_codes WHERE id=?", (rid,)).fetchone()
            if not row:
                raise KeyError(rid)
            return _public(row) | {"prefix": row["prefix"]}

    @app.post("/api/code-rules", status_code=201)
    def add(data: CodeEntry):
        return save(app.state.store, data)

    @app.put("/api/code-rules/{rid}")
    def change(rid: str, data: CodeEntry):
        return save(app.state.store, data, rid)

    @app.post("/api/code-rules/trial")
    def trial(data: Trial):
        from backend.rules.term_dictionary import Vocabulary

        vocab = Vocabulary(codes=[validate(data.spec).model_dump()])
        found = list(vocab.matches(data.text))
        parts = []
        cursor = 0
        for a, b, _, replacement in found:
            parts.extend([data.text[cursor:a], replacement])
            cursor = b
        return {"matches": len(found), "output": "".join(parts) + data.text[cursor:]}
