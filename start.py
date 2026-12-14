"""Bootstrap the Windows x64 release using only the interpreter, wheels and models beside this file."""

import argparse
import hashlib
import json
import os
import shutil
import socket
import site
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
import uuid
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parent


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def inside(relative):
    path = (ROOT / relative).resolve()
    if not path.is_relative_to(ROOT):
        raise RuntimeError("发行清单包含无效路径。")
    return path


def prepare():
    manifest = ROOT / "offline" / "manifest.json"
    spec = json.loads(manifest.read_text(encoding="utf-8"))
    requirements = ROOT / "requirements.txt"
    build = hashlib.sha256(manifest.read_bytes() + requirements.read_bytes()).hexdigest()[:16]
    installs = ROOT / ".local" / "runtimes"
    target = installs / build
    for item in json.loads((ROOT / "backend/assets/manifest.json").read_text(encoding="utf-8"))[
        "models"
    ]:
        model = inside(item["file"])
        if not model.is_file():
            raise RuntimeError(
                "缺少运行资源。请使用 Releases 中的 Windows 便携版，"
                "或按 README.md 运行 scripts/restore_runtime.py 后再启动。"
            )
        if digest(model) != item["sha256"]:
            raise RuntimeError("随包模型的校验失败：" + item["file"])
    prefix = Path(sys.prefix)
    if prefix.name.casefold() == "codex_demo1" and (prefix / "conda-meta/history").is_file():
        from importlib.metadata import version

        for req in requirements.read_text(encoding="utf-8").splitlines():
            if "==" in req:
                name, wanted = req.split("==", 1)
                if version(name) != wanted:
                    raise RuntimeError(f"codex_demo1 需要 {req}。请在该环境安装 requirements.txt。")
        return prefix
    if Path(sys.executable).resolve() != (ROOT / "offline/python/python.exe").resolve():
        raise RuntimeError("请选择 Conda 环境 codex_demo1，或显式使用便携启动器。")
    installs.mkdir(parents=True, exist_ok=True)
    if not (target / "ready").is_file():
        stage = Path(tempfile.mkdtemp(prefix="install-", dir=installs))
        try:
            print("正在从本目录安装运行依赖，首次启动可能需要约一分钟。", flush=True)
            for item in spec["wheels"]:
                if digest(inside(item["file"])) != item["sha256"]:
                    raise RuntimeError("离线安装包校验失败：" + item["file"])
            subprocess.run(
                [
                    sys.executable,
                    "-X",
                    "utf8",
                    "-m",
                    "pip",
                    "--isolated",
                    "--disable-pip-version-check",
                    "--no-cache-dir",
                    "install",
                    "--quiet",
                    "--no-index",
                    "--only-binary=:all:",
                    "--find-links",
                    str(ROOT / "offline" / "wheels"),
                    "--no-compile",
                    "--no-warn-script-location",
                    "--target",
                    str(stage),
                    "-r",
                    str(requirements),
                ],
                check=True,
            )
            (stage / "ready").write_text(build, encoding="ascii")
            try:
                stage.rename(target)
            except OSError:
                if not (target / "ready").is_file():
                    raise
        finally:
            if stage.exists() and stage.resolve().parent == installs.resolve():
                shutil.rmtree(stage)
    site.addsitedir(str(target))
    return target


def main():
    p = argparse.ArgumentParser(description="隐墨脱敏 Agent 工作空间")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--open-browser", action="store_true")
    p.add_argument("--prepare-only", action="store_true")
    p.add_argument("--model")
    p.add_argument("--stop", action="store_true")
    args = p.parse_args()
    control = ROOT / ".local" / f"server-{args.port}.json"
    if args.stop:
        if not control.is_file():
            print("该工作区没有登记正在运行的实例。")
            return
        token = json.loads(control.read_text(encoding="utf-8"))["token"]
        marker = control.with_suffix(".stop")
        marker.write_text(token, encoding="ascii")
        print("已请求本实例停止，正在运行的任务结束后退出。", flush=True)
        until = time.monotonic() + 180
        while control.is_file():
            try:
                if json.loads(control.read_text(encoding="utf-8")).get("token") != token:
                    break
            except FileNotFoundError:
                break
            if time.monotonic() > until:
                raise RuntimeError("服务还在退出。请在任务结束后再移除环境。")
            time.sleep(0.3)
        print("此实例已停止。")
        return
    if args.model:
        os.environ["MASKING_AGENT_MODEL"] = args.model
    url = f"http://127.0.0.1:{args.port}/"
    if args.open_browser and not args.prepare_only:
        try:
            with urlopen(url + "api/info", timeout=0.8) as r:
                info = json.load(r)
            from backend import installation_id

            if (
                info.get("workspace_type") == "yinmo-chat"
                and info.get("installation") == installation_id()
            ):
                webbrowser.open(url)
                return
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                args.port = sock.getsockname()[1]
            url = f"http://127.0.0.1:{args.port}/"
        except (OSError, ValueError):
            pass
    setup = prepare()
    if args.prepare_only:
        print(setup)
        return
    if args.open_browser:

        def open_ready():
            for _ in range(100):
                try:
                    with urlopen(url + "api/info", timeout=0.5) as r:
                        if json.load(r).get("workspace_type") == "yinmo-chat":
                            webbrowser.open(url)
                            return
                except (OSError, ValueError):
                    time.sleep(0.2)

        threading.Thread(target=open_ready, daemon=True).start()
    import uvicorn
    from backend.gateway.http_server import app

    print("打开 " + url + " 进入聊天。按 Ctrl+C 停止。", flush=True)
    control = ROOT / ".local" / f"server-{args.port}.json"
    token = uuid.uuid4().hex
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=args.port))

    def monitor():
        while not server.started and not server.should_exit:
            time.sleep(0.1)
        if not server.started:
            return
        control.parent.mkdir(parents=True, exist_ok=True)
        control.write_text(json.dumps({"pid": os.getpid(), "token": token}), encoding="utf-8")
        marker = control.with_suffix(".stop")
        while not server.should_exit:
            if marker.is_file() and marker.read_text(encoding="ascii") == token:
                marker.unlink(missing_ok=True)
                server.should_exit = True
            time.sleep(0.3)

    threading.Thread(target=monitor, daemon=True).start()
    try:
        server.run()
    finally:
        if (
            control.is_file()
            and json.loads(control.read_text(encoding="utf-8")).get("token") == token
        ):
            control.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
