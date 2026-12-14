"""Portable, instruction-only Agent Skills. Archives are parsed in memory and never executed."""

from dataclasses import dataclass
import io
import re
from pathlib import PurePosixPath
from zipfile import BadZipFile, ZipFile, ZIP_DEFLATED

import yaml

from backend.documents.field_rules import FIELD_NAMES, InputError

MAX_IMPORT = 512 * 1024
MAX_BODY = 18000
MAX_REF = 48000
MAX_FILES = 16
MAX_TOTAL = 192000
SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
FRONT = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)", re.S)
REF = re.compile(r"(?:references|assets|templates)/[^/]+(?:/[^/]+){0,3}")
ALLOWED_SUFFIXES = {".md", ".txt", ".json", ".csv", ".yaml", ".yml"}
CUSTOM = ("yinmo-mode", "yinmo-redact", "yinmo-review", "yinmo-bundle")


class HeaderLoader(yaml.SafeLoader):
    """Scalar strings preserve such metadata as 'yes' and version numbers."""

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise InputError("Skill 元数据不支持 YAML 别名。")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        mapping = {}
        for key_node, value_node in node.value:
            if not isinstance(key_node, yaml.ScalarNode) or key_node.value in mapping:
                raise InputError("Skill 元数据的键必须唯一且为文本。")
            if not isinstance(value_node, (yaml.ScalarNode, yaml.MappingNode)):
                raise InputError("元数据使用键值对，请勿使用数组。")
            mapping[key_node.value] = (
                value_node.value
                if isinstance(value_node, yaml.ScalarNode)
                else self.construct_object(value_node, deep=True)
            )
        return mapping


def slug(name):
    if not isinstance(name, str) or len(name) > 64 or not SLUG.fullmatch(name):
        raise InputError("Skill 标识请使用 1–64 位小写英文字母、数字及单连字符，首尾不能是连字符。")
    return name


def text_content(content, limit):
    if not isinstance(content, str) or len(content) > limit or "\0" in content:
        raise InputError(f"请提供不超过 {limit:,} 字符的 UTF-8 文本。")
    return content.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")


def path_allowed(key):
    if (
        not isinstance(key, str)
        or len(key) > 160
        or not REF.fullmatch(key)
        or "\\" in key
        or ":" in key
        or any(x in ("", ".", "..") for x in key.split("/"))
        or any(ord(c) < 32 for c in key)
        or PurePosixPath(key).suffix.lower() not in ALLOWED_SUFFIXES
    ):
        raise InputError(
            "仅支持 references、assets、templates 下的文本参考资料，不支持可执行脚本或外部路径。"
        )
    return key


@dataclass(frozen=True)
class Package:
    name: str
    description: str
    source: str
    instructions: str
    metadata: dict
    files: dict
    constraints: dict

    def form_extras(self):
        """Keep every supported header field when a user switches to the form editor."""
        info = yaml.load(FRONT.match(self.source)[1], Loader=HeaderLoader)
        return {
            "header": {
                k: v for k, v in info.items() if k not in ("name", "description", "metadata")
            },
            "metadata": {
                k: v for k, v in self.metadata.items() if k != "title" and k not in CUSTOM
            },
        }

    def summary(self):
        return dict(
            name=self.name,
            title=self.metadata.get("title") or self.name,
            description=self.description,
            references=list(self.files),
            constraints=self.constraints,
        )

    def export(self):
        result = io.BytesIO()
        with ZipFile(result, "w", ZIP_DEFLATED) as z:
            z.writestr(self.name + "/SKILL.md", self.source.encode())
            for key, value in self.files.items():
                z.writestr(self.name + "/" + key, value.encode())
        return result.getvalue()


def parse(source, files=None):
    source = text_content(source, MAX_BODY)
    header = FRONT.match(source)
    if not header or len(header[1]) > 5000:
        raise InputError(
            "需要以 --- 分隔的 YAML 元数据，包含 name、description 和随后的 Markdown 指令。"
        )
    try:
        info = yaml.load(header[1], Loader=HeaderLoader)
    except (yaml.YAMLError, RecursionError, ValueError, TypeError) as exc:
        raise InputError("无法解析 SKILL.md 头部，请检查缩进、引号和字段格式。") from exc
    if not isinstance(info, dict):
        raise InputError("SKILL.md 需要有效的 YAML 头部。")
    name = slug(info.get("name"))
    desc = info.get("description")
    if not isinstance(desc, str) or not 1 <= len(desc.strip()) <= 1024:
        raise InputError("description 需要 1–1024 个字符，请说明用途和适用时机。")
    body = source[header.end() :].strip()
    if not body:
        raise InputError("请在元数据之后添加 Skill 执行指令。")
    meta = info.get("metadata", {})
    if not isinstance(meta, dict) or not all(isinstance(v, str) for v in meta.values()):
        raise InputError("metadata 需要文本键值对。")
    if len(meta.get("title", "")) > 70 or len(str(info.get("compatibility", ""))) > 500:
        raise InputError("展示名称上限 70 字，兼容性说明上限 500 字。")
    if any(k.startswith("yinmo-") and k not in CUSTOM for k in meta):
        raise InputError("含未识别的 yinmo- 设置，请检查工作台专用字段名。")
    mode = meta.get("yinmo-mode", "assist")
    review = meta.get("yinmo-review", "inherit")
    bundle = meta.get("yinmo-bundle", "inherit")
    requested = [s for s in re.split(r"[\s,，、]+", meta.get("yinmo-redact", "").strip()) if s]
    canonical = {v: k for k, v in FIELD_NAMES.items()}
    kinds = sorted({canonical.get(s, s) for s in requested})
    if (
        mode not in ("assist", "inspect")
        or review not in ("inherit", "required")
        or bundle not in ("inherit", "all")
    ):
        raise InputError(
            "yinmo-mode 支持 assist / inspect，yinmo-review 支持 inherit / required，yinmo-bundle 支持 inherit / all。"
        )
    if any(k not in FIELD_NAMES for k in kinds):
        raise InputError("yinmo-redact 只接受内置字段，例如 phone,email,name。")
    if mode == "inspect" and (kinds or review == "required" or bundle == "all"):
        raise InputError("只读 Skill 不能同时指定生成规则、强制复核或整批打包。")
    if files is None:
        files = {}
    if not isinstance(files, dict) or len(files) > MAX_FILES:
        raise InputError(f"每个 Skill 最多 {MAX_FILES} 份参考资料。")
    docs = {path_allowed(k): text_content(v, MAX_REF) for k, v in files.items()}
    if (
        len(set(k.casefold() for k in docs)) != len(docs)
        or sum(len(v) for v in docs.values()) > MAX_TOTAL
    ):
        raise InputError("参考资料存在重复路径或总字数超过 192,000。")
    constraints = dict(mode=mode, redact=kinds, review=review == "required", bundle=bundle == "all")
    return Package(name, desc.strip(), source, body, meta, docs, constraints)


def unpack(filename, data):
    if not data or len(data) > MAX_IMPORT:
        raise InputError("Skill 文件不能为空且最大 512 KiB。")
    try:
        if filename.lower().endswith(".md"):
            return parse(data.decode("utf-8-sig"))
        if not filename.lower().endswith(".zip"):
            raise InputError("请选择 SKILL.md 或包含该文件的 ZIP。")
        with ZipFile(io.BytesIO(data)) as z:
            members = [x for x in z.infolist() if not x.is_dir()]
            if len(members) > MAX_FILES + 1 or sum(x.file_size for x in members) > 1024 * 1024:
                raise InputError("解压后最多 1 MiB，包含 1 份 SKILL.md 和最多 16 份参考资料。")
            mains = [x for x in members if x.filename.split("/")[-1] == "SKILL.md"]
            if len(mains) != 1:
                raise InputError("压缩包中必须有且只有一个 SKILL.md。")
            prefix = mains[0].filename.removesuffix("SKILL.md")
            if prefix and (prefix.count("/") != 1 or not SLUG.fullmatch(prefix[:-1])):
                raise InputError("请将 SKILL.md 放在 ZIP 根目录或以 Skill 标识命名的一级目录。")
            docs = {}
            for member in members:
                if member is mains[0]:
                    continue
                if not member.filename.startswith(prefix):
                    raise InputError("参考资料必须位于同一个 Skill 目录。")
                key = path_allowed(member.filename[len(prefix) :])
                if key in docs:
                    raise InputError("压缩包中有重名文件。")
                docs[key] = z.read(member).decode("utf-8-sig")
            package = parse(z.read(mains[0]).decode("utf-8-sig"), docs)
            if prefix and prefix[:-1] != package.name:
                raise InputError("SKILL.md 的 name 必须与 ZIP 中的目录名一致。")
            return package
    except (UnicodeError, BadZipFile, RuntimeError, NotImplementedError, OSError, EOFError) as exc:
        raise InputError("无法读取 Skill，请使用 UTF-8 文本或未加密的 ZIP。") from exc
