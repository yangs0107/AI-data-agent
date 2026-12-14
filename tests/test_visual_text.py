"""Independent checks of region geometry, second-pass failure and user-selected scope."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
from PIL import Image

from backend.media import media_redaction as media
from backend.documents.field_rules import InputError
from backend.media.ocr_detection import QR, qr_regions, text_regions, text_types


def boxes(words, y=10):
    x = 10
    result = []
    for word in words:
        width = len(word) * 15
        result.append([(x, y), (x + width, y), (x + width, y + 22), (x, y + 22)])
        x += width + 9
    return result


class LayoutChecks(unittest.TestCase):
    def test_reorient_label_value_pairs_and_leave_unrelated_columns_visible(self):
        # Separate OCR boxes with a gap of more than six character heights.
        source = [
            [(15, 10), (100, 10), (100, 35), (15, 35)],
            [(280, 10), (367, 10), (367, 35), (280, 35)],
        ]
        for turns in range(4):

            def rotate(x, y):
                for _ in range(turns):
                    x, y = 500 - y, x
                return x, y

            polygons = [[rotate(*p) for p in quad] for quad in source]
            result = text_regions(polygons, ["姓名：", "合成甲"])
            self.assertEqual(len(result), 1)
            x, y, xx, yy, label = result[0]
            self.assertEqual(label, "敏感文字|姓名")
            self.assertTrue(all(x <= a < xx and y <= b < yy for a, b in polygons[1]))
            self.assertTrue(all(not (x <= a < xx and y <= b < yy) for a, b in polygons[0]))
            for value in ("工单号：13900001111", "服务日期 2026-12-12", "业务清单"):
                self.assertEqual(text_regions(polygons, ["姓名：", value]), [])

    def test_adjacent_fragments_and_separate_rows(self):
        words = ["手机：", "138", "0000", "0001"]
        locations = boxes(words)
        hits = text_regions(locations, words)
        self.assertEqual(len(hits), 3)
        self.assertTrue(all(b[-1] == "敏感文字|手机号" for b in hits))
        self.assertTrue(all(left > locations[0][1][0] for left, *_ in hits))
        self.assertEqual(text_regions(locations, words, ["邮箱"]), [])
        split = locations[:-1] + boxes(["0001"], y=100)
        self.assertEqual(text_regions(split, words), [])

    def test_labeled_person_and_protected_ticket(self):
        words = ["姓名", "测试员甲", "工单号：", "13900001111", "邮箱", "demo@example.test"]
        found = text_regions(boxes(words), words)
        self.assertEqual({b[-1] for b in found}, {"敏感文字|姓名", "敏感文字|邮箱"})
        self.assertEqual(text_types("VIN LSVAB123456789012"), {"车架号"})
        self.assertEqual(text_types("详细地址：样例路1号"), {"详细地址"})
        self.assertFalse(text_types("工单号 13900001111"))

    def test_qr_only_scope_and_decoded_output(self):
        code = cv2.QRCodeEncoder_create().encode("example synthetic QR")
        frame = np.full((480, 640, 3), 235, dtype=np.uint8)
        frame[90:350, 115:375] = cv2.cvtColor(
            cv2.resize(code, (260, 260), interpolation=cv2.INTER_NEAREST), cv2.COLOR_GRAY2BGR
        )
        self.assertEqual(len(qr_regions(frame)), 1)
        with tempfile.TemporaryDirectory() as temp:
            src, dst = Path(temp) / "src.png", Path(temp) / "dst.png"
            Image.fromarray(frame).save(src)
            config = dict(face=False, ocr=True, targets=[QR], plates=False, regions=[])
            with patch(
                "backend.media.media_redaction.make_ocr",
                side_effect=AssertionError("QR mode should not start OCR"),
            ):
                m = media.render(src, "image", dst, config, lambda n: None)
                report = media.verify_delivery(src, "image", dst, m, config, lambda m: None)
            self.assertEqual(report["hits"], {QR: 1})
            self.assertEqual(report["rescans"], {QR: 1})
            out = media.photo(dst)
            self.assertEqual(qr_regions(out), [])
            self.assertEqual(int(out[170:300, 170:270].max()), 0)
            self.assertTrue(np.array_equal(frame[:40], out[:40]))

    def test_rescan_recovers_missed_region_from_original(self):
        with tempfile.TemporaryDirectory() as temp:
            src, dst = Path(temp) / "src.png", Path(temp) / "dst.png"
            Image.new("RGB", (240, 160), (229, 229, 229)).save(src)
            config = dict(face=False, ocr=True, plates=False, regions=[])
            missed = (64, 19, 130, 70, "敏感文字|手机号")
            with patch.object(media, "detect", side_effect=[[], [missed], []]):
                m = media.render(src, "image", dst, config, lambda n: None)
                report = media.verify_delivery(src, "image", dst, m, config, lambda m: None)
            self.assertTrue(report["passed"])
            self.assertEqual(report["rescan_repaired_frames"], 1)
            self.assertEqual(report["plate_frames"], 0)
            self.assertEqual(report["rescans"]["敏感文字"], 1)
            self.assertEqual(media.photo(dst)[20:69, 65:129].max(), 0)

    def test_unresolved_face_residual_rejects_candidate(self):
        with tempfile.TemporaryDirectory() as temp:
            src = Path(temp) / "src.png"
            Image.new("RGB", (160, 120), (221, 221, 221)).save(src)
            with patch.object(media, "detect", return_value=[(30, 30, 90, 90, "人脸")]):
                with self.assertRaisesRegex(InputError, "可见人脸"):
                    media.verify_media(
                        src, "image", [(0, [])], dict(face=True, ocr=False, plates=False)
                    )
