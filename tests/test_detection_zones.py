"""Restrict detected targets, stabilization and repair to an expressly selected region."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import av
import numpy as np
from PIL import Image

from backend.media import detection_zones
from backend.media import media_redaction as media
from backend.rules import masking_scope as scope
from backend.documents.field_rules import InputError
from backend.inspection.content_inspection import required_observation
from backend.delivery.masking_service import Work, create_job
from backend.workspace.job_store import Store
from backend.gateway.http_server import BASE


def settings(**options):
    return {
        "face": False,
        "plates": False,
        "ocr": True,
        "targets": ["手机号"],
        "regions": [],
        "search_zones": [scope.manual_region("right", {})],
    } | options


class DetectionZoneTests(unittest.TestCase):
    def test_readonly_measurement_is_limited_to_the_requested_areas_and_times(self):
        store = Store(self.enterContext(tempfile.TemporaryDirectory()))
        with (BASE / "fixtures/service-clip.mp4").open("rb") as source:
            jid = create_job(store, "demo.mp4", source, "standard")
        work = Work(store, store.get(jid))
        work.read_only = True
        work.observer = lambda *a: None
        work.inspection_directives = "请只检查第1至2秒右半部分的手机号，先不生成文件。"
        work.call("inspect_asset", work.inspect)
        self.assertIsNotNone(required_observation(work))
        with patch.object(
            media, "detect", return_value=[(10, 10, 60, 60, "敏感文字|手机号")]
        ) as detector:
            result = work.call(
                "inspect_video_timeline",
                lambda: work.scan_timeline(True, True, ["手机号", "姓名"], None, None),
            )
            self.assertEqual(detector.call_count, 8)
            for invocation in detector.call_args_list:
                self.assertEqual(invocation.args[0].shape[:2], (360, 320))
                self.assertEqual(invocation.args[1:], (False, True, ["手机号"]))
                self.assertFalse(invocation.kwargs["license_plates"])
        self.assertEqual(result["checked_frames"], 8)
        self.assertEqual(result["areas"], ["右半部分"])
        self.assertEqual(result["targets"], ["手机号"])
        self.assertIsNone(required_observation(work))
        self.assertFalse(work.target.exists())
        self.assertEqual(store.get(jid)["run"], "")

    def test_a_request_for_a_target_cannot_be_fulfilled_by_a_solid_half_frame(self):
        text = "只处理右半边的手机号，左侧和邮箱保持原样。"
        scope.check_delivery(text, settings(), 0)
        with self.assertRaises(InputError):
            scope.check_delivery("只遮挡手机号的右半部分。", settings(), 0)
        for cfg in (
            settings(search_zones=[]),
            settings(search_zones=[], regions=[scope.manual_region("right", {})]),
            settings(search_zones=[scope.manual_region("left", {})]),
            settings(face=True),
            settings(targets=["邮箱"]),
        ):
            with self.subTest(cfg=cfg), self.assertRaises(InputError):
                scope.check_delivery(text, cfg, 0)
        with self.assertRaises(InputError):
            scope.check_delivery("仅遮住右半部分。", settings(), 0)
        with self.assertRaises(InputError):
            scope.check_delivery(
                "仅遮住右半部分。",
                settings(search_zones=[], regions=[scope.manual_region("right", {})]),
                0,
            )
        scope.check_delivery(
            "只处理敏感文字和人脸。", settings(search_zones=[], face=True, targets=None), 0
        )

    def test_order_of_regions_and_time_spans_must_agree(self):
        text = "第0到1秒只遮左半部分的手机号，第1到2秒只遮右半部分的手机号。"
        left = scope.manual_region("left", dict(start=0, end=1))
        right = scope.manual_region("right", dict(start=1, end=2))
        cfg = settings(search_zones=[left, right])
        scope.check_delivery(text, cfg, 3)
        with self.assertRaises(InputError):
            scope.check_delivery(text, settings(search_zones=[right]), 3)
        with self.assertRaises(InputError):
            scope.check_delivery(
                text,
                settings(search_zones=[left | dict(start=1, end=2), right | dict(start=0, end=1)]),
                3,
            )

    def test_timed_video_crops_and_decoded_control_areas(self):
        zones = [
            scope.manual_region("left", dict(start=0, end=1)),
            scope.manual_region("right", dict(start=1, end=2)),
        ]
        cfg = settings(search_zones=zones)
        src = BASE / "fixtures/service-clip.mp4"
        seen = []

        def detector(frame, *args, **kwargs):
            h, w = frame.shape[:2]
            seen.append((h, w))
            return [(w * 0.1, h * 0.12, w * 0.38, h * 0.42, "敏感文字|手机号")]

        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(media, "detect", side_effect=detector),
        ):
            dest = Path(folder) / "marked.mp4"
            manifest = media.render(src, "video", dest, cfg, lambda _: None)
            result = media.verify_delivery(src, "video", dest, manifest, cfg, lambda _: None)
            self.assertTrue(result["passed"])
            self.assertEqual(result["covered_frames"], 16)
            self.assertEqual(result["zone_checks"], [{"checked": 8, "covered": 8}] * 2)
            self.assertEqual(len(seen), 32)
            self.assertEqual(set(seen), {(360, 320)})
            with av.open(str(dest)) as stream:
                frames = [f.to_ndarray(format="bgr24") for f in stream.decode(video=0)]
            self.assertEqual(len(frames), 24)
            for i, frame in enumerate(frames):
                self.assertEqual(bool(frame[60:120, 55:105].max() < 20), i < 8)
                self.assertEqual(bool(frame[60:120, 375:425].max() < 20), 8 <= i < 16)

    def test_repair_remains_cropped_and_background_changes_are_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            src = Path(folder) / "a.png"
            target = Path(folder) / "b.png"
            Image.new("RGB", (300, 180), "white").save(src)
            cfg = settings()
            miss = (-50, 35, 60, 98, "敏感文字|手机号")
            with patch.object(media, "detect", side_effect=[[], [miss], []]):
                manifest = media.render(src, "image", target, cfg, lambda _: None)
                report = media.verify_delivery(src, "image", target, manifest, cfg, lambda _: None)
            self.assertTrue(report["passed"] and report["preserved_background"])
            self.assertEqual(report["rescan_repaired_frames"], 1)
            self.assertEqual(manifest[0][1][0][:4], (150, 35, 210, 98))
            image = media.photo(target)
            self.assertEqual(image[:, :150].min(), 255)
            image[0, 0] = 0
            Image.fromarray(image).save(target)
            with (
                patch.object(media, "detect", return_value=[]),
                self.assertRaisesRegex(InputError, "遮挡范围"),
            ):
                media.verify_delivery(src, "image", target, manifest, cfg, lambda _: None)

    def test_empty_invalid_scope_or_track_does_not_escape_authorization(self):
        cfg = settings()
        tracked = [(0, [(130, 12, 180, 56, "人脸"), (0, 12, 60, 20, "人脸")])]
        detection_zones.clip_tracks(tracked, cfg, 300, 180)
        self.assertEqual(tracked[0][1], [(150, 12, 180, 56, "人脸")])
        with self.assertRaisesRegex(InputError, "超出"):
            detection_zones.check_frame(
                cfg, 0, [(10, 15, 95, 85, "人脸")], 300, 180, [{"checked": 0, "covered": 0}]
            )
        with self.assertRaisesRegex(InputError, "太小"):
            detection_zones.detect(np.zeros((16, 16, 3)), 0, cfg, lambda _: [])
