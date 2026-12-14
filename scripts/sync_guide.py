"""Update the single development guide and check that the examples match the release."""

import argparse
import html
import re
import tempfile
from pathlib import Path
from urllib.parse import unquote
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT.parent / "开发与学习路线.md"
BUNDLE = ROOT / "发布" / "AI-data-agent-2.3.0-windows-x64.zip"
SNAPSHOT = "<!-- local-source-" + "snapshot -->"
CONTENTS = "<!-- learning-index -->"
END_CONTENTS = "<!-- /learning-index -->"
OPEN = "[" + "打开实际代码" + "]"
FOLDERS = {
    ".": ("start", "启动和依赖"),
    "backend": ("backend", "Agent 与脱敏引擎"),
    "frontend": ("frontend", "界面"),
    "scripts": ("scripts", "样例、评测和发布"),
    "tests": ("tests", "自动化测试"),
}
BOOT = (
    "environment.yml",
    "model-providers.json",
    "requirements-dev.txt",
    "requirements.txt",
    "start-conda.ps1",
    "start-portable.cmd",
    "start.cmd",
    "start.py",
    "启动.ps1",
)
LANGUAGES = {
    ".py": "python",
    ".md": "markdown",
    ".js": "javascript",
    ".html": "html",
    ".svg": "xml",
    ".css": "css",
    ".cmd": "bat",
    ".ps1": "powershell",
    ".txt": "text",
    ".yml": "yaml",
    ".json": "json",
}
# Keep anchors independent of section order. Titles can evolve without breaking the main shortcuts.
SHORTCUTS = (
    ("专用 Agent", "专用 Agent 原理", "agent"),
    ("先在浏览器", "验收成品", "demo"),
    ("从 0 到 1", "八步开发", "roadmap"),
    ("执行链路", "模型与工具循环", "loop"),
    ("在产品里运行", "质量自检", "quality"),
    ("Skill 与 MCP", "Skill 与 MCP", "extensions"),
    ("附录", "源码索引", "source"),
)


def source_files(root: Path) -> dict[str, list[str]]:
    files = {".": list(BOOT)}
    for folder in list(FOLDERS)[1:]:
        files[folder] = sorted(
            p.relative_to(root).as_posix()
            for p in (root / folder).rglob("*")
            if p.is_file()
            and (p.suffix in {".py", ".js", ".css", ".html", ".svg"} or p.name == "SKILL.md")
            and not set(p.relative_to(root).parts) & {"assets", "__pycache__"}
        )
    for group in files.values():
        for name in group:
            p = root / name
            if not p.is_file() or not p.resolve().is_relative_to(root.resolve()):
                raise ValueError(f"缺少源码，或文件不在项目内 {name}")
    return files


def navigation(body: str) -> str:
    if CONTENTS in body:
        if body.count(CONTENTS) != 1 or body.count(END_CONTENTS) != 1:
            raise ValueError("学习目录标记重复或不完整")
        before, rest = body.split(CONTENTS)
        body = before.rstrip() + "\n\n" + rest.split(END_CONTENTS)[1].lstrip()
    body = re.sub(r'^<a id="learn-[a-z0-9-]+"></a>\n\n', "", body, flags=re.M)
    headings = re.findall(r"^## (.+)$", body, flags=re.M)
    if not headings or len(set(headings)) != len(headings):
        raise ValueError("章节标题缺失或重复")
    index = {}
    for i, title in enumerate(headings, 1):
        slug = next(
            (key for prefix, _, key in SHORTCUTS if title.startswith(prefix)), f"part-{i:02}"
        )
        if slug in index.values():
            raise ValueError(f"章节标记重复 {slug}")
        index[title] = slug
    shortcuts = " · ".join(
        f"[{label}](#learn-{key})" for _, label, key in SHORTCUTS if key in index.values()
    )
    sections = "\n".join(
        f"{i}. [{title}](#learn-{key})" for i, (title, key) in enumerate(index.items(), 1)
    )
    toc = (
        f'{CONTENTS}\n<a id="learn-index"></a>\n\n**快速定位**　{shortcuts}\n\n'
        f"<details>\n<summary>展开学习目录（{len(index)} 章）</summary>\n\n{sections}\n\n"
        f"</details>\n\n{END_CONTENTS}\n\n"
    )
    section_start = re.search(r"^## ", body, re.M).start()
    annotated = re.sub(
        r"^## (.+)$",
        lambda m: f'<a id="learn-{index[m[1]]}"></a>\n\n## {m[1]}',
        body[section_start:],
        flags=re.M,
    )
    return body[:section_start] + toc + annotated


def check_links(body: str, folder: Path) -> int:
    # Restrict checks to Markdown prose. Embedded source contains illustrative Markdown strings.
    local = re.findall(r"\]\(<?(\.\.?/[^)>#]+)", body)
    missing = [ref for ref in local if not (folder / unquote(ref)).exists()]
    if missing:
        raise ValueError(f"下列本地参考不存在 {sorted(set(missing))}")
    anchors = re.findall(r'<a id="([^"]+)">', body)
    targets = set(re.findall(r"\]\(#([^)]*)\)", body))
    if len(anchors) != len(set(anchors)) or (targets - set(anchors)):
        raise ValueError(f"目录链接无效或标记重复 {targets - set(anchors)}")
    return len(local)


def render(original: str, root: Path, files: dict[str, list[str]]) -> tuple[str, int]:
    if SNAPSHOT not in original:
        raise ValueError("未找到源码附录标记，已保留原文件")
    prefix = navigation(original.partition(SNAPSHOT)[0].rstrip())
    groups = " · ".join(
        f"[{title}（{len(files[key])}）](#code-{anchor})"
        for key, (anchor, title) in FOLDERS.items()
    )
    parts = [prefix, SNAPSHOT, groups]
    prose = parts.copy()
    for key, (anchor, title) in FOLDERS.items():
        heading = [f'<a id="code-{anchor}"></a>', f"### {title}", "[返回学习目录](#learn-index)"]
        parts.extend(heading)
        prose.extend(heading)
        for name in files[key]:
            body = (root / name).read_text(encoding="utf-8-sig").rstrip("\n")
            longest = max([3] + [len(m[0]) for m in re.finditer(chr(96) + "+", body)])
            fence = chr(96) * (longest + 1)
            language = LANGUAGES[Path(name).suffix]
            parts.append(
                f"<details>\n<summary>{html.escape(name)}</summary>\n\n"
                f"{OPEN}(<./demo_1/{name}>)\n\n{fence}{language}\n{body}\n{fence}\n\n</details>"
            )
    result = "\n\n".join(parts) + "\n"
    count = check_links("\n\n".join(prose), root.parent)
    return result, count


def check_release(bundle: Path, root: Path, files: dict[str, list[str]]):
    with ZipFile(bundle) as package:
        zipped = set(package.namelist())
        if any(".local" in Path(n).parts or "__pycache__" in Path(n).parts for n in zipped):
            raise ValueError("压缩包内包含工作区或缓存文件")
        expected = {name for group in files.values() for name in group}
        expected.update({"README.md", "验收记录.md"})
        for name in sorted(expected):
            if name not in zipped or package.read(name) != (root / name).read_bytes():
                raise ValueError(f"发行包文件需要更新 {name}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="只比对，不写入")
    parser.add_argument("--release", action="store_true", help="另对照本地 ZIP 内的源码")
    args = parser.parse_args()
    if not GUIDE.is_file():
        parser.error(f"请在含独立学习指南的开发目录运行。未找到 {GUIDE}")
    original = GUIDE.read_text(encoding="utf-8-sig")
    files = source_files(ROOT)
    result, links = render(original, ROOT, files)
    if args.release:
        check_release(BUNDLE, ROOT, files)
    if original != result:
        if args.check:
            parser.error("学习指南与当前源码不同步，请先运行 python scripts/sync_guide.py")
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                dir=GUIDE.parent,
                suffix=".md.tmp",
                encoding="utf-8",
                newline="\n",
                delete=False,
            ) as f:
                tmp = Path(f.name)
                f.write(result)
            if GUIDE.read_text(encoding="utf-8-sig") != original:
                raise ValueError("写入前发现学习指南已改变，已保留最新文件")
            tmp.replace(GUIDE)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
        print("已更新学习导航和附录")
    print(
        f"共 {sum(map(len, files.values()))} 份源码、{links} 个正文文件链接。目录和本地引用有效。"
    )
    if args.release:
        print("已核对发行包的源码和说明文件。")


if __name__ == "__main__":
    main()
