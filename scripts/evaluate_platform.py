"""Run the same local suite as the app and, explicitly, record a clean full release result."""

import argparse
import json
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))


def main():
    from backend.quality.quality_checks import DEVELOPMENT, run, GROUPS

    p = argparse.ArgumentParser(description="在临时工作区运行内置合成资料自检。")
    p.add_argument("--quick", action="store_true")
    p.add_argument("--record-release", action="store_true")
    args = p.parse_args()
    if args.record_release and args.quick:
        p.error("发布记录需要完整自检。")

    def progress(key, done, total, passed):
        if done == 0 or done % 10 == 0 or key in ("files", "video"):
            print(GROUPS[key], done, total, passed, flush=True)

    result = run("quick" if args.quick else "full", progress)
    print(result["groups"])
    if result["passed"] != result["total"]:
        for row in result["rows"]:
            if not row["passed"]:
                print(row["group"], row["name"], row["note"])
        raise SystemExit(1)
    if args.record_release:
        DEVELOPMENT.write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print("Saved release check", result["build"][:12], result["total"])


if __name__ == "__main__":
    main()
