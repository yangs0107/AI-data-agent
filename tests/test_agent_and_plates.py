import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from fastapi.testclient import TestClient

from backend.media import media_redaction as media
from backend.media import license_plates as plates
from backend.media import video_tracks
from backend.documents.field_rules import InputError
from backend.gateway.model_gateway import configured, profiles, save_profile
from backend.agent.file_agent import run_model
from backend.delivery.masking_service import Work, create_job
from backend.workspace.job_store import Store
from backend.gateway.http_server import BASE, make_app


class ProviderAndToolContracts(unittest.TestCase):
    def test_readonly_worker_has_no_file_writing_tools(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder)
            with (BASE / "fixtures" / "service-clip.mp4").open("rb") as f:
                jid = create_job(store, "clip.mp4", f, "standard")
            work = Work(store, store.get(jid))
            work.read_only = True
            notes = []
            work.observer = lambda name, note, ms=0: notes.append(name)
            received = []

            def fake(profile, agent, prompt, **kwargs):
                received.extend(t.name for t in agent.tools)
                return SimpleNamespace(
                    final_output="查询完成",
                    context_wrapper=SimpleNamespace(
                        usage=SimpleNamespace(requests=1, total_tokens=20)
                    ),
                )

            with patch("backend.agent.file_agent.run_agent", side_effect=fake):
                self.assertEqual(run_model(work, "只检查当前记录"), "查询完成")
            self.assertEqual(
                set(received),
                {"inspect_asset", "lookup_policy", "scan_visual_frame", "inspect_video_timeline"},
            )
            self.assertEqual(store.get(jid)["run"], "")
            self.assertEqual(store.get(jid)["events"], [])
            self.assertEqual(notes, ["model"])

    def test_config_and_secret_separation(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder)
            cfg = configured(store, "deepseek").public()
            self.assertEqual(cfg["key_env"], "DEEPSEEK_API_KEY")
            self.assertEqual(cfg["protocol"], "chat_completions")
            with self.assertRaises(InputError):
                save_profile(
                    store,
                    dict(
                        id="evil",
                        label="Test",
                        protocol="chat_completions",
                        base_url="https://example.test/v1",
                        model="a",
                        key_env="OPENAI_API_KEY",
                    ),
                )
            custom = dict(
                id="localserver",
                label="Local",
                protocol="chat_completions",
                base_url="http://127.0.0.1:11434/v1",
                model="test",
                key_env="MASKING_LOCAL_API_KEY",
            )
            save_profile(store, custom)
            self.assertEqual(configured(Store(folder), "localserver").model, "test")
            for bad in ("http://[invalid", "http://localhost:wrong", "https://example.test:99999"):
                with self.subTest(url=bad), self.assertRaises(InputError):
                    save_profile(store, custom | {"base_url": bad})
            with patch.dict("os.environ", {"MASKING_LOCAL_API_KEY": "server-secret-for-test"}):
                self.assertNotIn(
                    "server-secret-for-test", str(profiles(store)["localserver"].public())
                )

    def test_stale_local_chat_cannot_run_an_existing_job(self):
        with tempfile.TemporaryDirectory() as folder, TestClient(make_app(folder)) as client:
            job = client.post("/api/samples/video").json()["id"]
            before = client.get("/api/jobs/" + job).json()
            url = "/api/chats/" + uuid.uuid4().hex + "/turns"
            r = client.post(
                url,
                data={
                    "text": "你可以做什么工作？",
                    "runtime": "local",
                    "client_key": uuid.uuid4().hex,
                    "existing": job,
                },
            )
            self.assertEqual(r.status_code, 422)
            self.assertEqual(
                client.post(
                    "/api/jobs/" + job + "/messages",
                    json={"message": "你会什么？", "runtime": "local"},
                ).status_code,
                409,
            )
            after = client.get("/api/jobs/" + job).json()
            self.assertEqual(
                (before["updated"], before["events"]), (after["updated"], after["events"])
            )

    def test_model_api_rejects_cleartext_secrets(self):
        with tempfile.TemporaryDirectory() as folder, TestClient(make_app(folder)) as c:
            data = dict(
                id="x",
                label="X",
                model="m",
                base_url="https://example.test/v1",
                protocol="chat_completions",
                key_env="MASKING_X_API_KEY",
            )
            self.assertEqual(
                c.post("/api/models", json=data | {"api_key": "sensitive-example"}).status_code, 422
            )
            self.assertEqual(c.post("/api/models", json=data).status_code, 200)
            self.assertIn("x", [p["id"] for p in c.get("/api/models").json()])


class PlateContracts(unittest.TestCase):
    def test_whole_clip_cannot_authorize_full_frame_blackout_or_truncated_duration(self):
        from backend.rules.masking_scope import validate

        for request in ("对全片自动检测人脸与车牌", "不要把整个画面涂黑，请只处理车牌"):
            with self.assertRaises(InputError):
                validate(request, "full", None, None, 10.125)
        with self.assertRaises(InputError):
            validate("这段10秒视频全程脱敏", "auto", 0, 10, 10.125)
        self.assertEqual(validate("对全片自动检测", "auto", None, None, 10.125), {})
        self.assertEqual(
            validate("请把第1到2秒的下半部分遮住", "lower", 1, 2, 3), {"start": 1, "end": 2}
        )
        self.assertEqual(validate("请遮住整个画面。", "full", None, None, 3), {})
        with self.assertRaises(InputError):
            validate("请把第1到2秒的下半部分遮住", "lower", None, None, 3)
        with self.assertRaises(InputError):
            validate("不要遮上半部分，只遮下半部分", "upper", None, None, 3)

    def test_plate_repair_counts_as_a_covered_frame(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixed.png"
            Image.new("RGB", (120, 60)).save(path)
            report = media.verify_media(path, "image", [(0, [(20, 10, 40, 30, "复扫补遮")])])
            self.assertEqual(report["plate_frames"], 1)

    def test_heatmap_projects_corners_without_reading_characters(self):
        heat = np.zeros((1, 1, 128, 128), np.float32)
        heat[0, 0, 64, 64] = 0.95
        corners = np.zeros((1, 8, 128, 128), np.float32)
        corners[0, :, 64, 64] = [10, 4, -10, 4, -10, -4, 10, -4]
        offsets = np.zeros((1, 2, 128, 128), np.float32)
        with patch(
            "backend.media.license_plates.session",
            return_value=SimpleNamespace(run=lambda *_: (heat, corners, offsets)),
        ):
            boxes = plates.locate(np.zeros((256, 512, 3), np.uint8))
        self.assertEqual(len(boxes), 1)
        x, y, xx, yy, label = boxes[0]
        self.assertEqual(label, "车牌")
        self.assertLess(x, 216)
        self.assertLess(y, 112)
        self.assertGreater(xx, 296)
        self.assertGreater(yy, 144)

    def test_partial_occlusion_is_bridged_without_crossing_cuts_or_time_ranges(self):
        b = (20, 20, 70, 40, "车牌")
        m = [(i / 24, [b] if i in (3, 4, 7, 8) else []) for i in range(11)]
        video_tracks.complete(m, [0, 1, 1, 1, 1, 1, 1, 1, 1, 2, 2], [False] + [True] * 10, 120, 80)
        self.assertTrue(all(m[i][1] for i in range(1, 9)))
        self.assertFalse(m[0][1] or m[9][1] or m[10][1])

    def test_verification_rejects_visible_plate_outside_planned_masks(self):
        with tempfile.TemporaryDirectory() as folder:
            from PIL import Image

            p = Path(folder) / "uncovered.png"
            im = np.full((60, 100, 3), 160, np.uint8)
            im[:10, :10] = 0
            Image.fromarray(im).save(p)
            with patch(
                "backend.media.license_plates.locate", return_value=[(20, 20, 85, 49, "车牌")]
            ):
                with self.assertRaisesRegex(InputError, "仍检测到可见车牌"):
                    media.verify_media(
                        p,
                        "image",
                        [(0, [(0, 0, 10, 10, "人脸")])],
                        {"face": True, "ocr": False, "plates": True},
                    )
