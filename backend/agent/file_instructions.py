"""Bind explicit attachment names, ordinals and version references to their local evidence."""

import json
import re
from collections import defaultdict

from backend.agent.intent_parser import disclosure_safe
from backend.documents.field_rules import InputError, normalized
from backend.rules.project_rules import effective
from backend.rules.masking_scope import seconds
from backend.workspace import file_references as references

ORDINAL = re.compile(r"第\s*([1-6一二两三四五六])\s*(?:份|个附件|个文件|个文档|张图片|段视频)")
REFERENCE = re.compile(r"(?<![a-zA-Z0-9])([FL][1-9]\d*)(?![a-zA-Z0-9])", re.I)
# Common field directives and added terms must reset per-file scope in the same way.
COMMON_SCOPE = re.compile(
    r"每一?(?:份|个(?:文件|附件|文档))|(?:所有|全部|全体)(?:文件|附件|文档|资料)|"
    r"(?<!前)(?:[两二三四五六几2-6](?:份|个)(?:文件|附件|文档|资料|清单)?)(?:都|均)|"
    r"^(?:请|再|另外|同时)?共同"
)
VERSION = re.compile(
    r"(?:沿用|采用|照着|按(?:照)?|回到|恢复(?:到)?|继承|套用|基于|从|以|在)"
    r"(?P<middle>[^，,。;；\n]{0,45}?)(?:第\s*(?P<ordinal>\d{1,5}|[一二两三四五六七八九十百]{1,6})\s*(?:个)?版|[Vv]\s*(?P<short>\d{1,5})(?![A-Za-z0-9])|(?P<first>首版))",
)


def selected_revision(text):
    revisions = set()
    for m in VERSION.finditer(normalized(text)):
        if m["short"] and re.match(r"\.[a-z0-9]{1,8}\b", text[m.end() :], re.I):
            continue
        if re.search(
            r"生成|制作|导出|新建|另存|交付|取回|复核|比较|重做|变成|对比|命名", m["middle"]
        ):
            continue
        if re.search(r"不(?:要|用|再|能|准)?$|禁止$|勿$", text[max(0, m.start() - 3) : m.start()]):
            continue
        n = 1 if m["first"] else int(seconds(m["ordinal"] or m["short"]))
        if n > 0:
            revisions.add(n)
    if len(revisions) > 1:
        raise InputError("同一文件指定了多个规则版本，请明确要沿用哪一版。")
    return next(iter(revisions), None)


def check_version_target(text, chat, jid):
    """Explicit human F references must agree with the file whose settings are loaded."""
    mapping = references.sources(chat["sources"])
    for ref in references.specified(text, "F"):
        if mapping.get(ref) != jid:
            raise InputError("指定的历史规则与本轮选中的附件不一致，请核对附件编号。")


def _split(text):
    return [
        value.strip()
        for value in re.split(
            r"[,，。；;\n]|(?=第\s*[1-6一二两三四五六]\s*(?:份|个附件|个文件|个文档|张图片|段视频))",
            text,
        )
        if value.strip()
    ]


def per_file(text, chat, selected, fresh):
    """Only bind independently resolvable references. No use of model paraphrases as consent."""
    if len(selected) < 2 and len(fresh) < 2:
        return {}
    refs = references.sources(chat["sources"])
    names = defaultdict(set)
    for row in chat["sources"]:
        name = row["filename"]
        if name:
            names[name.casefold()].add(row["id"])
            names[disclosure_safe(name).casefold()].add(row["id"])
    for jid, item in selected.items():
        if item:
            refs[item.target] = jid
    ordered = list(fresh) or list(refs.values())
    groups = defaultdict(list)
    current = set()
    mentioned = set()
    common = []
    for clause in _split(text):
        targets = set()
        for code in REFERENCE.findall(clause):
            if code.upper() in refs:
                targets.add(refs[code.upper()])
        for number in ORDINAL.findall(clause):
            i = int(seconds(number)) - 1
            if 0 <= i < len(ordered):
                targets.add(ordered[i])
        for name, ids in names.items():
            if name and name in clause.casefold() and len(ids) == 1:
                targets.update(ids)
        if targets:
            current = targets
            mentioned.update(targets)
        elif COMMON_SCOPE.search(clause):
            current = set()
        elif re.match("其余(?:文件|附件|的)|其他(?:文件|附件|的)", clause):
            current = set(selected) - mentioned
            mentioned.update(current)
        if current:
            for jid in current:
                groups[jid].append(clause)
        else:
            common.append(clause)
    if len(mentioned) < 2:
        return {}
    return {jid: "，".join(common + groups[jid]) for jid in selected if groups.get(jid)}


def document_settings(chats, cid, job, revision):
    """Read a published version by identity and digest, keeping its settings separate from the latest job."""
    with chats.store.connection() as db:
        row = db.execute(
            "SELECT id FROM chat_outputs WHERE chat=? AND job=? AND revision=?",
            (cid, job["id"], revision),
        ).fetchone()
    if not row:
        raise InputError("这份附件没有指定的历史版本，请重新确认要沿用的版本。")
    item, _ = chats.output(cid, row["id"])
    if item["kind"] != "document":
        raise InputError("只有文档任务可以沿用字段规则。")
    evidence = json.loads(item["evidence"])
    original = (evidence.get("integrity") or {}).get("source")
    if original and original != job["meta"].get("source_digest"):
        raise InputError("历史版本与当前原件的摘要不一致，请重新选择。")
    policy = evidence.get("policy") or {}
    if not isinstance(policy.get("rules"), dict) or not (evidence.get("report") or {}).get(
        "passed"
    ):
        raise InputError("这份副本缺少完整的字段核验记录。")
    settings = evidence.get("settings") or {}
    # A stricter requirement that was active then must not vanish if the project has since changed.
    methods = effective(policy, settings, job["ext"])
    saved = {
        k: v
        for k, v in methods.items()
        if v != policy["rules"].get(k) or k in settings.get("overrides", {})
    }
    return {
        "policy": {k: policy[k] for k in ("id", "name", "version", "rules") if k in policy},
        "overrides": saved,
        "code_specs": settings.get("code_specs", []),
        "reference": {"id": item["id"], "revision": revision, "chat": cid},
    }
