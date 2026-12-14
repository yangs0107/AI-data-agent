"""Isolated video benchmark. No provider, no change to the regular workspace and no frame export."""

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    p = argparse.ArgumentParser(description="用临时目录实测一次完整的视频脱敏与导出复核。")
    p.add_argument("--source", type=Path, default=ROOT / "fixtures/service-clip.mp4")
    p.add_argument("--workers", type=int, choices=(1, 2, 3, 4))
    p.add_argument("--no-ocr", action="store_true")
    p.add_argument(
        "--reported", action="store_true", help="仅适用于原标注合成样本，运行独立像素检查"
    )
    args = p.parse_args()
    if args.workers:
        os.environ["MASKING_VIDEO_WORKERS"] = str(args.workers)
    from backend.delivery.masking_service import create_job, claim, execute
    from backend.workspace.job_store import Store, checksum
    from check_reported_video import check, SOURCE_SHA

    if args.reported and checksum(args.source) != SOURCE_SHA:
        raise SystemExit("人工标注只匹配此前的合成视频。其他文件请移除 --reported。")
    with tempfile.TemporaryDirectory(prefix="yinmo-timing-") as root:
        store = Store(root)
        start = time.monotonic()
        with args.source.open("rb") as stream:
            jid = create_job(store, "example" + args.source.suffix, stream, "standard")
        if store.get(jid)["kind"] != "video":
            raise SystemExit("请选择视频。")
        version = claim(
            store,
            jid,
            "本地基准测试",
            "local",
            {"ocr": not args.no_ocr, "face": True, "plates": True, "require_plate": args.reported},
        )
        execute(store, jid, "本地基准测试", "local", expected_run=version)
        job = store.get(jid)
        if job["state"] != "verified":
            raise SystemExit(job["progress"])
        output = store.directory(jid) / job["output"]
        if checksum(output) != job["digest"]:
            raise SystemExit("输出摘要校验失败。")
        report = job["report"]
        totals = {
            "runtime_seconds": round(time.monotonic() - start, 3),
            "stage_ms": {e["name"]: e["ms"] for e in job["events"]},
            "ocr": not args.no_ocr,
            "frames": report["frames"],
            "covered_frames": report["covered_frames"],
            "repaired_frames": report["rescan_repaired_frames"],
            "inference": report.get("inference", {}),
            "rescan_checks": report["rescans"],
        }
        if args.reported:
            totals["anchor_check"] = check(args.source, output)
        if args.source.resolve() == (ROOT / "fixtures/service-clip.mp4").resolve():
            assert report["frames"] == report["covered_frames"] == 24
        print(json.dumps(totals, ensure_ascii=False, indent=2))
        if args.reported and not totals["anchor_check"]:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
