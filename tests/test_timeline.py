"""A read-only inspection is independent of the most recent output and is bound to its turn."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.media import video_timeline as timeline
from backend.documents.field_rules import InputError
from backend.delivery.masking_service import Work, create_job, claim, execute
from backend.workspace.job_store import Store

BASE = Path(__file__).resolve().parents[1]


class Timeline(unittest.TestCase):
    def test_variable_timestamps_use_the_next_frame_as_end(self):
        face = (0, 0, 10, 10, "人脸")
        license_plate = (1, 1, 11, 11, "复扫补遮")
        text = (0, 0, 20, 12, "敏感文字|邮箱|手机号")
        manifest = [
            (0, []),
            (0.123, [face, face]),
            (0.151, [face, license_plate]),
            (0.206, [license_plate]),
            (0.327, []),
            (0.85, [face, text]),
        ]
        t = timeline.summarize(manifest, duration=1.0)
        self.assertEqual(t["frames_by_target"], {"人脸": 3, "车牌": 2, "邮箱": 1, "手机号": 1})
        self.assertEqual(t["count"], 5)
        self.assertEqual(
            t["segments"][0], {"label": "人脸", "start": 0.123, "end": 0.206, "frames": 2}
        )
        self.assertEqual(t["segments"][-1]["end"], 1.0)
        self.assertEqual(len(timeline.compact(t, 2)["segments"]), 2)

    def test_manual_interval_and_read_only_rescan(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        store = Store(directory)
        with (BASE / "fixtures/service-clip.mp4").open("rb") as stream:
            jid = create_job(
                store, "example.mp4", stream, "standard", face=False, ocr=False, plates=False
            )
        opts = {"regions": [dict(x=0.01, y=0.3, w=0.9, h=0.35, start=1, end=2)]}
        claim(store, jid, "按时段处理", "local", opts)
        execute(store, jid, "按时段处理", "local")
        job = store.get(jid)
        self.assertEqual(job["state"], "verified")
        duration = job["report"]["timeline"]
        self.assertEqual(
            duration["segments"], [{"label": "手动选区", "start": 1.0, "end": 2.0, "frames": 8}]
        )
        work = Work(store, job)
        work.read_only = True
        work.observer = lambda *args: None
        with patch("backend.media.media_redaction.detect", return_value=[(1, 3, 35, 55, "车牌")]):
            data = work.call(
                "inspect_video_timeline", lambda: work.scan_timeline(False, True, [], 1, 2)
            )
        self.assertEqual(data["frames_by_target"]["车牌"], 8)
        self.assertEqual(data["checked_frames"], 8)
        self.assertEqual(store.get(jid), job)
        self.assertEqual(work.readings[0]["data"]["total_frames"], 24)
        with self.assertRaises(InputError):
            work.scan_timeline(False, True, [], 5, 10)
