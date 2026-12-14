"""Ephemeral local aliases for filenames and projects in model inputs and tool responses."""

import hashlib
import re
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from backend.agent.intent_parser import disclosure_safe
from backend.rules.term_dictionary import MODEL_TERMS

_CURRENT = ContextVar("model_name_view", default=None)
EXTENSIONS = set(
    "txt text log md csv tsv json jsonl ndjson xlsx docx pptx pdf jpg jpeg png webp mp4 mov webm mkv".split()
)


def _basename(name):
    return Path(str(name or "").replace("\\", "/")).name[:160]


class ModelView:
    def __init__(self, store, cid, additional=()):
        self.cid = cid
        self.literals = {}
        self.visible = {}
        self.projects = {}
        with store.connection() as db:
            db.execute("BEGIN")
            projects = [r[0] for r in db.execute("SELECT name FROM projects ORDER BY rowid")]
            filenames = [
                r[0]
                for r in db.execute(
                    """SELECT DISTINCT filename FROM jobs WHERE state!='deleting'
                UNION SELECT filename FROM chat_outputs WHERE chat=?""",
                    (cid,),
                )
            ]
        for index, name in enumerate(projects, 1):
            alias = f"P{index}"
            self.projects[name] = alias
            self._register(name, alias)
        for name in [*filenames, *additional]:
            self._register(_basename(name), self.file_token(name))

    def file_token(self, name):
        clean = MODEL_TERMS.get().hide(_basename(name))
        ext = Path(clean).suffix.lower().lstrip(".")
        token = hashlib.blake2s(
            (self.cid + "\0" + clean.casefold()).encode(), digest_size=5
        ).hexdigest()
        token = token.translate(str.maketrans("0123456789", "ghijklmnop"))
        return "资料-" + token + ("." + ext if ext in EXTENSIONS else "")

    def _register(self, name, alias):
        if not name:
            return
        for raw in {name, MODEL_TERMS.get().hide(name), disclosure_safe(name)}:
            if not raw or raw.startswith("〈") and raw.endswith("〉"):
                continue
            key = raw.casefold()
            if key not in self.literals:
                self.literals[key] = (alias, name)
            elif self.literals[key] != (alias, name):
                # Mask ambiguous names but do not arbitrarily bind them to one project/file.
                self.literals[key] = ("同名资料", None)

    def show(self, name, alias):
        if name:
            self.visible[alias] = disclosure_safe(name)
        return alias

    def mask(self, text):
        if not text:
            return text
        folded = text.casefold()
        found = [name for name in self.literals if name in folded]
        if not found:
            return text

        def substitute(m):
            alias, name = self.literals[m[0].casefold()]
            if len(m[0]) < 3:
                # A project called "A" or "外发" cannot rewrite unrelated words or date digits.
                before = text[max(0, m.start() - 5) : m.start()]
                after = text[m.end() : m.end() + 5]
                if (
                    text != m[0]
                    and not re.search(r"项目[ “「【'\x22]*$|[“「【'\x22]$", before)
                    and not re.match(r"^[ ”」】'\x22]*(?:项目|文件|附件)", after)
                ):
                    return m[0]
            return self.show(name, alias)

        return re.sub(
            "|".join(re.escape(s) for s in sorted(found, key=len, reverse=True)),
            substitute,
            text,
            flags=re.I,
        )

    def restore(self, text):
        if not self.visible or not text:
            return text
        pattern = (
            r"(?<![a-zA-Z0-9_])(?:"
            + "|".join(re.escape(a) for a in sorted(self.visible, key=len, reverse=True))
            + r")(?![a-zA-Z0-9_])"
        )
        return re.sub(pattern, lambda m: self.visible[m[0]], text)


@contextmanager
def named_context(store, cid, additional=()):
    view = ModelView(store, cid, additional)
    reset = _CURRENT.set(view)
    try:
        yield view
    finally:
        _CURRENT.reset(reset)


def model_text(text):
    view = _CURRENT.get()
    return disclosure_safe(view.mask(text) if view else text)


def file_label(name):
    view = _CURRENT.get()
    if not view:
        return disclosure_safe(name)
    return view.show(name, view.file_token(name))


def project_label(name):
    if not name:
        return "未归类"
    view = _CURRENT.get()
    if not view:
        return disclosure_safe(name)
    return view.show(name, view.projects.get(name, "新登记项目"))


def for_user(text):
    view = _CURRENT.get()
    return view.restore(text) if view else text
