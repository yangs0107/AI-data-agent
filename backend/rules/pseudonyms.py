"""Consistent, field-specific pseudonyms for editable local copies. No mapping of source values."""

import base64
import hmac
import re
import secrets
import time
import unicodedata
from collections import Counter

from backend.documents.field_rules import (
    FIELD_NAMES,
    PHONE,
    InputError,
    field_id,
    kind_of,
    normalized,
)

METHOD = "pseudonym"
SCHEMA = """
CREATE TABLE IF NOT EXISTS alias_scopes(
 scope TEXT PRIMARY KEY, material BLOB NOT NULL, created REAL NOT NULL
);
"""


def canonical(key, value):
    text = unicodedata.normalize("NFKC", normalized(str(value))).strip()
    kind = kind_of(key)
    if kind == "phone" and PHONE.fullmatch(text):
        return "".join(c for c in text if c.isascii() and c.isdigit())[-11:]
    if kind in ("identity", "bank", "vin", "plate", "landline"):
        return re.sub(r"[\s·・•().-]", "", text).upper()
    if kind == "email" and text.count("@") == 1:
        user, domain = text.split("@")
        return user.rstrip() + "@" + domain.lstrip().casefold()
    if kind in ("name", "address"):
        return " ".join(text.split())
    return text


class ScopedRules(dict):
    """Only rule names are serialized. The local key never appears among the mapping values."""

    def __init__(self, rules, scope, material):
        super().__init__(rules)
        self.scope = scope
        self._material = material
        self._seen = {}

    def replacement(self, key, value):
        token = canonical(key, value)
        if not token:
            return "***"
        category = field_id(key)
        message = ("yinmo:v1\0" + category + "\0" + token).encode("utf-8")
        digest = hmac.digest(self._material, message, "sha256")
        short = digest[:10]
        if self._seen.setdefault(short, (category, digest)) != (category, digest):
            raise InputError("同一任务内出现代号冲突，已停止交付。")
        code = base64.b32encode(short).decode("ascii")
        label = FIELD_NAMES.get(kind_of(key), "业务字段")
        return "〔" + label + "·" + "·".join(code[i : i + 4] for i in range(0, len(code), 4)) + "〕"

    def summary(self):
        values = Counter(key if key in FIELD_NAMES else "unknown" for key, _ in self._seen.values())
        return {"scope": self.scope, "distinct": len(self._seen), "by_type": dict(values)}


def transient(rules):
    if METHOD not in rules.values():
        return rules
    return ScopedRules(rules, "本次试算", secrets.token_bytes(32))


def bind(store, job, rules):
    if METHOD not in rules.values():
        return rules
    running = job["state"] == "running"
    with store.connection(write=running) as db:
        project = job["config"].get("project")
        if project:
            label, ref = "当前项目", "p:" + project["id"]
        else:
            attached = None
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chat_sources'"
            ).fetchone():
                attached = db.execute(
                    "SELECT chat FROM chat_sources WHERE job=?", (job["id"],)
                ).fetchone()
            if attached:
                label, ref = "当前对话", "c:" + attached["chat"]
            else:
                source = db.execute(
                    "SELECT source FROM workspace_sources WHERE job=?", (job["id"],)
                ).fetchone()
                label, ref = "当前源文件", "s:" + (source["source"] if source else job["id"])
        if running:
            db.execute(
                "INSERT OR IGNORE INTO alias_scopes VALUES(?,?,?)",
                (ref, secrets.token_bytes(32), time.time()),
            )
        row = db.execute("SELECT material FROM alias_scopes WHERE scope=?", (ref,)).fetchone()
    # Read-only preflight never persists a new scope.
    return ScopedRules(rules, label, row["material"] if row else secrets.token_bytes(32))
