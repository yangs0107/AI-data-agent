"""Restore vetted Windows runtime files from the matching release without extracting code."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "offline" / "runtime-files.json"


def entries():
    bundle = json.loads(MANIFEST.read_text(encoding="utf-8"))
    records = {}
    for item in bundle["files"]:
        name = item["path"]
        path = ROOT / name
        is_model = name.startswith("backend/assets/") and name.endswith(".onnx")
        if not (
            is_model
            or name.startswith(("offline/python/", "offline/bootstrap/", "offline/wheels/"))
        ):
            raise ValueError(f"资源清单含不支持的路径 {name}")
        if name in records or ".." in path.parts or not path.resolve().is_relative_to(ROOT):
            raise ValueError(f"重复或越界的资源路径 {name}")
        records[name] = item
    return records


def verify(path, record):
    if not path.is_file() or path.stat().st_size != record["size"]:
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == record["sha256"]


def require_runtime():
    files = entries()
    for name, item in files.items():
        if not verify(ROOT / name, item):
            raise ValueError(f"运行资源缺失或内容有变动，请先恢复匹配版本的文件 {name}")
    return files


def restore(archive):
    expected = entries()
    pending = {}
    for name, item in expected.items():
        dest = ROOT / name
        if dest.exists():
            if not verify(dest, item):
                raise ValueError(f"已存在不同版本的文件，未覆盖 {name}。请先备份并移走该文件。")
        else:
            pending[name] = item
    if not pending:
        return 0
    with ZipFile(archive) as package, tempfile.TemporaryDirectory(dir=ROOT) as stage:
        for name, item in pending.items():
            info = package.getinfo(name)
            if info.file_size != item["size"]:
                raise ValueError(f"发行包版本不匹配 {name}")
            target = Path(stage) / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with package.open(info) as source, target.open("xb") as output:
                shutil.copyfileobj(source, output)
            if not verify(target, item):
                raise ValueError(f"资源未通过 SHA-256 校验 {name}")
        # Stage and check the entire set before populating the checkout.
        for name in pending:
            dest = ROOT / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                raise FileExistsError(dest)
            (Path(stage) / name).rename(dest)
    return len(pending)


def main():
    parser = argparse.ArgumentParser(
        description="从 Windows 发行包恢复依赖和模型，不覆盖源码或工作区数据。"
    )
    parser.add_argument("archive", type=Path, nargs="?", help="对应版本的 Windows x64 ZIP")
    parser.add_argument("--check", action="store_true", help="仅核验本地运行资源")
    args = parser.parse_args()
    if args.check == bool(args.archive):
        parser.error("请选择 ZIP 文件，或使用 --check 仅核验。")
    if args.archive:
        print("已恢复", restore(args.archive), "个文件。")
    print("通过 SHA-256 校验", len(require_runtime()), "个运行资源文件。")


if __name__ == "__main__":
    try:
        main()
    except (KeyError, ValueError, OSError) as exc:
        sys.exit(f"无法恢复运行资源。{exc}")
