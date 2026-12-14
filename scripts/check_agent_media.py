"""Replay the same visual goals through the chat API, offline by default."""

import argparse
import json
import os
import sys
import tempfile
import time
import uuid
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def exercise(client, live, directory):
    from scripts.check_car_logo import check, positive_frame, write_clip
    from backend.quality.agent_checks import ScriptedModel, route

    frame = positive_frame()
    movie = directory / "trial.mp4"
    write_clip(movie, frame)
    yes = cv2.imencode(".png", frame)[1].tobytes()
    no = (ROOT / "fixtures/contact-card.png").read_bytes()
    prepare = ("prepare_delivery", {})
    scan = (
        "scan_visual_frame",
        dict(second=0, faces=False, sensitive_text=False, license_plates=False, car_logo=True),
    )
    screen = ("screen_files", dict(targets=["F1", "F2"], categories=["车标"], relation="any"))
    process = route("process", ["F1"])
    cases = [
        ("auto-logo", "帮我脱敏。", [yes], [process, prepare], ["车标"]),
        ("auto-text", "帮我脱敏。", [no], [process, prepare], ["手机号"]),
        (
            "read",
            "只检查有没有车标，告诉我有几处，不生成副本。",
            [no],
            [route("inspect", ["F1"]), scan, "车标 99 处"],
            [],
        ),
        ("missing", "请只给图中的车标打码，生成一份脱敏副本。", [no], [process, prepare], []),
        (
            "both",
            "把图片里的车标和车牌都遮挡，必须两种都处理好才能交付。",
            [no],
            [process, prepare],
            [],
        ),
        (
            "select",
            "检查两份图，只有包含车标的才生成外发版，没命中的只报告。",
            [no, yes],
            [screen, route("process", ["F2"]), prepare],
            ["车标"],
        ),
        (
            "video",
            "只遮挡第0.25到0.75秒右半部分的车标，生成外发版。",
            [movie.read_bytes()],
            [process, prepare],
            ["车标"],
        ),
    ]
    for name, text, samples, script, expected in cases:
        cid = uuid.uuid4().hex
        url = "/api/chats/" + cid
        inputs = [
            ("files", (f"sample-{i}.mp4" if name == "video" else f"sample-{i}.png", data))
            for i, data in enumerate(samples)
        ]
        adapter = (
            nullcontext()
            if live
            else patch("backend.gateway.chat_routes.configured", return_value=ScriptedModel(script))
        )
        with adapter:
            result = client.post(
                url + "/turns",
                data=dict(client_key=uuid.uuid4().hex, text=text, provider="openai"),
                files=inputs,
            )
            result.raise_for_status()
            until = time.monotonic() + 240
            while True:
                turn = client.get(url).json()["turns"][-1]
                if turn["state"] != "running":
                    break
                if time.monotonic() > until:
                    raise TimeoutError(name)
                time.sleep(0.25)
        outputs = turn["artifacts"]
        tools = [event["name"] for event in turn["events"]]
        print(
            json.dumps(
                dict(
                    case=name,
                    state=turn["state"],
                    artifacts=len(outputs),
                    tools=tools,
                    calls=turn["harness"]["model_calls"],
                    answer=turn["answer"][:140],
                ),
                ensure_ascii=False,
            ),
            flush=True,
        )
        check(len(outputs) == int(bool(expected)), name)
        if not outputs:
            if name == "read":
                check(turn["state"] == "answered" and "车标 0 处" in turn["answer"], name)
            else:
                check(turn["state"] == "needs_input" and "车标" in turn["answer"], name)
            continue
        item = outputs[0]
        report = item["evidence"]["report"]
        check(report["passed"] and set(report["categories"]) == set(expected), report)
        data = client.get(url + "/outputs/" + item["id"] + "/download")
        data.raise_for_status()
        if name == "select":
            check(item["job"] == turn["attachments"][1]["id"] and "screen_files" in tools, name)
        if name == "video":
            check(report["car_logo_frames"] == 4 and report["rescans"]["车标"] == 4, report)
            dst = directory / "verified.mp4"
            dst.write_bytes(data.content)
            import av

            with av.open(str(dst)) as container:
                decoded = [f.to_ndarray(format="bgr24") for f in container.decode(video=0)]
            check(len(decoded) == 8, name)
            for index, image in enumerate(decoded):
                x = 448 + 4 * index
                check(
                    image[192, x].max() > 20
                    and bool(image[192, x + 640].max() < 20) == (2 <= index < 6),
                    name,
                )
        elif "车标" in expected:
            decoded = cv2.imdecode(np.frombuffer(data.content, np.uint8), cv2.IMREAD_COLOR)
            check(
                not decoded[192, 448].any() and np.array_equal(decoded[60, 90], frame[60, 90]), name
            )
    print("PASS", len(cases), "visual chat cases", "live" if live else "scripted")


def main():
    parser = argparse.ArgumentParser(
        description="用临时工作区验证图片、条件交付和视频。需要原工程 exp4 的训练预览。"
    )
    parser.add_argument(
        "--live", action="store_true", help="显式使用已配置的 OpenAI 模型，产生 API 费用"
    )
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="yinmo-agent-visual-") as tmp:
        os.environ.update(MASKING_DATA_DIR=tmp, OPENAI_AGENTS_DISABLE_TRACING="1")
        if not args.live:
            from scripts.run_checks import isolated_environment

            env = isolated_environment(tmp)
            os.environ.clear()
            os.environ.update(env)
        from fastapi.testclient import TestClient
        from backend.gateway.http_server import make_app

        with TestClient(make_app(tmp)) as client:
            exercise(client, args.live, Path(tmp))


if __name__ == "__main__":
    main()
