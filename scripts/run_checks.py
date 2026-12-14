"""Run isolated local tests. This command never requests a live model."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

if __package__ in (None, ""):
    from ui_cases import LOCAL_CASES
else:
    from .ui_cases import LOCAL_CASES

BASE = Path(__file__).resolve().parents[1]
QUICK = ("workspace", "inspect", "advanced")


def cases(quick=False, full=False, release=False, guide=False):
    if guide:
        yield "guide", ("scripts/sync_guide.py", "--check", *(["--release"] if release else []))
    yield "unit", ("-m", "unittest", "discover", "-s", "tests", "-q")
    for name in QUICK if quick else LOCAL_CASES:
        flags = ["scripts/check_browser.py", "--" + name]
        if name == "quality" and full:
            flags.append("--full")
        yield name, tuple(flags)
    if release:
        yield "release", ("scripts/check_offline_release.py",)


def isolated_environment(data):
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("OPENAI_", "DEEPSEEK_", "MASKING_"))
        and k.upper() not in ("PYTHONPATH", "PYTHONOPTIMIZE")
    }
    env.update(MASKING_DATA_DIR=str(data), PYTHONUTF8="1", PYTHONUNBUFFERED="1")
    return env


def run_case(name, args):
    started = time.monotonic()
    print(f"开始 {name}", flush=True)
    with tempfile.TemporaryDirectory(prefix="yinmo-qa-") as tmp:
        result = subprocess.run(
            [sys.executable, "-X", "utf8", *args],
            cwd=BASE,
            env=isolated_environment(tmp),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    elapsed = round(time.monotonic() - started, 2)
    passed = result.returncode == 0
    output = "\n".join(
        line
        for line in (result.stdout + "\n" + result.stderr).splitlines()
        if "[RapidOCR]" not in line and "setPreferableTarget" not in line and line.strip()
    )
    print(output[-(500 if passed else 2400) :])
    print(f"{'通过' if passed else '未通过'} {name} · {elapsed} 秒", flush=True)
    return {
        "case": name,
        "passed": passed,
        "seconds": elapsed,
        "command": ["python", *args],
        "exit_code": result.returncode,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--quick", action="store_true", help="单元测试和三组核心页面")
    selection.add_argument("--full", action="store_true", help="额外跑完整图像和视频质量自检")
    parser.add_argument("--release", action="store_true", help="额外从 ZIP 换目录启动离线测试")
    parser.add_argument("--guide", action="store_true", help="检查开发目录中单独的学习指南")
    args = parser.parse_args()
    directory = BASE / ".local" / "qa"
    directory.mkdir(exist_ok=True, parents=True)
    report = directory / "local-checks.json"
    checks = list(cases(**vars(args)))
    status = {
        "started": datetime.now(timezone.utc).isoformat(),
        "total": len(checks),
        "items": [],
        "complete": False,
    }
    for name, command in checks:
        status["items"].append(run_case(name, command))
        status["complete"] = len(status["items"]) == status["total"]
        status["passed"] = sum(row["passed"] for row in status["items"])
        status["finished"] = datetime.now(timezone.utc).isoformat() if status["complete"] else None
        report.write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"本机验收通过 {status['passed']} / {len(checks)} 组，报告在 {report}")
    if status["passed"] != len(checks):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
