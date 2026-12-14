"""Opt-in, billable integration test using synthetic documents, images and video."""

import os
import sys
import uuid
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]


def check_media(store):
    from backend.delivery.masking_service import claim, create_job, execute

    for name, config, expected in [
        ("contact-card.png", {"face": False, "ocr": True}, 1),
        (
            "service-clip.mp4",
            {
                "face": False,
                "ocr": False,
                "regions": [{"x": 0.05, "y": 0.38, "w": 0.85, "h": 0.32, "start": 1, "end": 2}],
            },
            8,
        ),
    ]:
        with (BASE / "fixtures" / name).open("rb") as f:
            jid = create_job(store, name, f, "standard")
        msg = "请按当前识别设置和手动选区处理画面，生成副本并核验。"
        claim(store, jid, msg, "sdk", config)
        execute(store, jid, msg, "sdk")
        job = store.get(jid)
        print(name, job["state"], job["report"], flush=True)
        assert job["state"] == "verified", job["progress"]
        assert job["report"]["covered_frames"] == expected
        assert any(e["name"] == "model" for e in job["events"])


def main():
    sys.path.insert(0, str(BASE))
    from backend.delivery.masking_service import claim, create_job, execute
    from backend.workspace.job_store import Store

    if not os.getenv("OPENAI_API_KEY"):
        raise SystemExit("请在此进程配置 OPENAI_API_KEY。")
    store = Store(BASE / ".local" / "qa" / ("sdk-" + uuid.uuid4().hex))
    if "--media-only" in sys.argv:
        check_media(store)
        return
    for policy, sequence in [
        ("standard", [("按当前规则生成并核验外发副本。", "verified")]),
        (
            "clarify",
            [
                ("按当前规则生成并核验外发副本。", "needs_input"),
                ("这份清单的邮箱只保留域名。请继续生成并核验。", "verified"),
            ],
        ),
    ]:
        with (BASE / "fixtures" / "contacts.txt").open("rb") as f:
            jid = create_job(store, "contacts.txt", f, policy)
        for msg, expected in sequence:
            claim(store, jid, msg, "sdk", {})
            execute(store, jid, msg, "sdk")
            job = store.get(jid)
            events = [ev for ev in job["events"] if ev["run"] == job["run"]]
            print(policy, job["state"], " → ".join(ev["name"] for ev in events), flush=True)
            assert job["state"] == expected, job["progress"]
            assert any(ev["name"] == "model" for ev in events)
            if expected == "verified":
                text = (store.directory(jid) / job["output"]).read_text(encoding="utf-8-sig")
                assert (
                    "138****0001" in text and "***@example.test" in text and "13900001111" in text
                )
            else:
                assert not job["output"] and "邮箱" in job["report"]["missing"]
    check_media(store)


if __name__ == "__main__":
    main()
