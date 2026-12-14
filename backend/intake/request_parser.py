"""One local message parser for the privacy preview and actual chat intake."""

import re
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, Field

from backend.intake.limits import MAX_ATTACHMENTS, MAX_MESSAGE, MAX_INSTRUCTIONS
from backend.agent.intent_parser import (
    CUE,
    INSPECTION_CUE,
    SAMPLES,
    disclosure_safe,
    only_inspection,
    paste,
)
from backend.workspace.conversation_store import valid_id
from backend.documents.field_rules import InputError
from backend.agent.model_context import file_label, model_text, named_context
from backend.intake.clipboard_parser import extract
from backend.rules import attachment_terms as extra_terms
from backend.rules.term_dictionary import model_context

FENCE = re.compile(r"\x60{3}([^\r\n\x60]*)\r?\n([\s\S]*?)\r?\n?\x60{3}")
TEXT_TYPES = {"txt", "csv", "tsv", "json", "jsonl", "ndjson"}


@dataclass
class Draft:
    question: str
    display: str
    pasted: list[tuple[str, str]]
    inspect_only: bool
    additional: list[str]


class PreviewInput(BaseModel):
    model_config = {"extra": "forbid"}
    text: str = Field(default="", max_length=MAX_MESSAGE)
    files: list[str] = Field(default_factory=list, max_length=MAX_ATTACHMENTS)
    existing: list[str] = Field(default_factory=list, max_length=MAX_ATTACHMENTS)
    sample: str = Field(default="", max_length=20)
    inspect_only: bool = False
    structured: bool = False
    extensions: str = Field(default="", max_length=5000)
    additional: list[str] = Field(default_factory=list, max_length=20)


def parse_draft(text, file_count, inspect_only, structured, names, additional=()):
    """Never leave a second fenced data block in the instruction sent to the model."""
    if len(text) > MAX_MESSAGE:
        raise InputError(f"每条消息最多 {MAX_MESSAGE} 字符。")
    question = text.strip() if structured else text.strip(" \n\r")
    local = []
    if structured and additional:
        raise InputError("本次加遮请单独用消息提出，不能与框选、复核意见或字段确认一同提交。")
    if not structured:
        notes = []

        def add(ext, value):
            if not value.strip():
                raise InputError("粘贴的资料为空，请检查代码块。")
            local.append((f"粘贴的清单{len(local) + 1}.{ext}", value))
            if file_count + len(local) > MAX_ATTACHMENTS:
                raise InputError(
                    f"每条消息最多 {MAX_ATTACHMENTS} 份资料，包含附件、示例和粘贴的代码块。"
                )

        def separate(part):
            if chr(96) * 3 in part:
                raise InputError("资料代码块未完整闭合，请检查开头和结尾的三个反引号。")
            if not part.strip():
                return
            note, data = extract(part)
            for ext, value in data:
                add(ext, value)
            if note:
                notes.append(note.strip())

        end = 0
        for match in FENCE.finditer(question):
            separate(question[end : match.start()])
            ext = match[1].strip().lower()
            add(ext if ext in TEXT_TYPES else "txt", match[2])
            end = match.end()
        separate(question[end:])
        question = "\n".join(s for s in notes if s).strip()
        question, additional = extra_terms.extract(question, additional)
        if question and (
            not file_count
            and not local
            or re.search(r"(?:^|\n)[^\n=：:]{1,48}[=：:]\s*\S", question)
        ):
            reference = names.mask(question)
            # A name containing digits or an assignment is still a file reference.
            if reference == question or paste(reference)[1]:
                before = question
                question, extra = paste(question)
                if extra:
                    local.append(extra)
                    if question == CUE and only_inspection(before):
                        inspect_only = True
        inspect_only = inspect_only or only_inspection(question)
    if file_count + len(local) > MAX_ATTACHMENTS:
        raise InputError(f"每条消息最多 {MAX_ATTACHMENTS} 份资料，包含附件、示例和粘贴的代码块。")
    if inspect_only and (not question or (local and question == CUE)):
        question = INSPECTION_CUE
    question = question or CUE
    if len(question) > MAX_INSTRUCTIONS:
        raise InputError(f"处理要求最多 {MAX_INSTRUCTIONS} 字。长文请作为附件或放在“原文：”之后。")
    display = disclosure_safe(question) if text.strip() or inspect_only else "已发送附件"
    return Draft(question, display, local, inspect_only, additional or [])


def reserve_draft(
    chats,
    cid,
    key,
    text,
    file_count,
    *,
    filenames=(),
    inspect_only=False,
    structured=False,
    additional=(),
):
    """All SDK entry points reserve only the locally parsed instruction and read-only flag."""
    with model_context(chats.store, cid), named_context(chats.store, cid, filenames) as view:
        draft = parse_draft(text, file_count, inspect_only, structured, view, additional)
    tid, fresh = chats.reserve(cid, key, draft.display, "sdk", inspect_only=draft.inspect_only)
    return tid, fresh, draft


def preview_draft(store, cid, data):
    valid_id(cid)
    names = list(data.files)
    if any(len(name) > 320 for name in names):
        raise InputError("文件名过长。")
    for ref in dict.fromkeys(data.existing):
        valid_id(ref)
        names.append(store.get(ref)["filename"])
    if data.sample:
        if data.sample not in SAMPLES:
            raise InputError("找不到此示例。")
        names.append(SAMPLES[data.sample])
    with model_context(store, cid), named_context(store, cid, names) as view:
        draft = parse_draft(
            data.text, len(names), data.inspect_only, data.structured, view, data.additional
        )
    with model_context(store, cid, draft.additional), named_context(store, cid, names) as view:
        aliases = [file_label(name) for name in names]
        aliases += [file_label(f) for f, _ in draft.pasted]
        from backend.extensions.runtime import preview_choices

        question, extensions = preview_choices(store, draft, data, bool(aliases), cid)
        message = model_text(question)
        with store.connection() as db:
            size = db.execute("SELECT count(*) FROM chat_turns WHERE chat=?", (cid,)).fetchone()[0]
        return {
            "model_message": message,
            "extensions": extensions,
            "extra_count": len(draft.additional),
            "attachments": aliases,
            "pasted": [Path(name).suffix.lstrip(".").upper() for name, _ in draft.pasted],
            "inspect_only": draft.inspect_only,
            "prior_turns": size,
            "project_aliases": sum(alias in view.projects.values() for alias in view.visible),
        }
