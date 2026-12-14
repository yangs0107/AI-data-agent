"""Regression cases for visual delegation. Only the model and synthetic logo boxes are scripted."""

import io
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

from backend.agent.orchestrator import import_source, process_turn
from backend.documents.field_rules import InputError
from backend.inspection.file_screening import categories, normalize
from backend.media import car_logos
from backend.quality.agent_checks import ScriptedModel, route, run
from backend.rules import masking_scope as scope
from backend.workspace.conversation_store import Conversations
from backend.workspace.job_store import Store

PREPARE = ("prepare_delivery", {})
PLATE = (
    "set_visual_scope",
    dict(
        faces=False,
        license_plates=True,
        car_logo=False,
        text_types=[],
        area="auto",
        start_seconds=None,
        end_seconds=None,
    ),
)


class CarLogoAgent(unittest.TestCase):
    def setUp(self):
        self.store = Store(self.enterContext(tempfile.TemporaryDirectory()))
        self.chats = Conversations(self.store)
        self.cid = uuid.uuid4().hex
        self.frame = np.full((160, 320, 3), 190, np.uint8)
        self.frame[40:80, 200:250] = (10, 50, 210)
        self.image = cv2.imencode(".png", self.frame)[1].tobytes()

    @staticmethod
    def detector(frame):
        rows, cols = np.where(frame[:, :, 2] == 210)
        if not len(cols):
            return []
        return [
            (int(cols.min()), int(rows.min()), int(cols.max() + 1), int(rows.max() + 1), "车标")
        ]

    def send(self, text, script, files=None, *, inspect=False):
        self.model = ScriptedModel(script)
        tid, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, text, "sdk", inspect_only=inspect)
        self.chats.model(tid, self.model)
        inputs = files or [self.image]
        ids = [
            import_source(self.chats, self.cid, tid, f"sample{i}.png", io.BytesIO(data))
            for i, data in enumerate(inputs)
        ]
        process_turn(self.chats, self.cid, tid, text, self.model, ids)
        return self.chats.get(self.cid)["turns"][-1]

    def test_real_negative_and_wrong_detector_proposal(self):
        for name in ("logo", "missing_logo"):
            with self.subTest(name=name):
                self.assertTrue(run(self.store, name))

    def test_positive_only_and_refuse_wrong_change(self):
        with patch.object(car_logos, "locate", side_effect=self.detector) as detector:
            turn = self.send(
                "请只给图中的车标打码，生成一份脱敏副本。",
                [route("process", ["F1"]), PLATE, PREPARE],
            )
        self.assertEqual(turn["state"], "done", turn["answer"])
        artifact = turn["artifacts"][0]
        self.assertEqual(artifact["review_state"], "direct")
        self.assertEqual(artifact["evidence"]["report"]["rescans"], {"车标": 1})
        self.assertEqual(
            detector.call_count, 2
        )  # one source measurement, one independent output scan
        self.assertTrue(turn["plan"]["steps"][0]["corrections"])
        self.assertIn("车标", str(turn["plan"]["steps"][0]["observations"]))
        _, dest = self.chats.output(self.cid, artifact["id"], "download")
        actual = cv2.imdecode(np.frombuffer(dest.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
        expected = self.frame.copy()
        expected[40:80, 200:250] = 0
        np.testing.assert_array_equal(expected, actual)

    def test_user_scope_excludes_logo_and_regions_restrict_inference(self):
        with patch.object(car_logos, "locate", side_effect=self.detector) as spy:
            rejected = self.send("保留车标，只遮人脸。", [route("process", ["F1"]), PREPARE])
            self.assertEqual(rejected["state"], "needs_input")
            spy.assert_not_called()
            turn = self.send("仅遮挡右半部分的汽车车标。", [route("process", ["F2"]), PREPARE])
            self.assertEqual(turn["state"], "done", turn["answer"])
            self.assertTrue(all(call.args[0].shape[1] == 160 for call in spy.call_args_list))

    def test_human_review_is_an_explicit_choice(self):
        with patch.object(car_logos, "locate", side_effect=self.detector):
            t = self.send(
                "只给车标打码，提交人工复核。",
                [route("process", ["F1"]), ("submit_for_review", {})],
            )
        self.assertEqual(t["artifacts"][0]["review_state"], "pending")
        self.assertTrue(t["artifacts"][0]["evidence"]["report"]["agent_review"])

    def test_conditional_delivery_corrects_premature_finish(self):
        both = ["F1", "F2"]
        question = "检查两份图，只有包含车标的才生成外发版，没命中的只报告。"
        blank = cv2.imencode(".png", np.full_like(self.frame, 190))[1].tobytes()
        screen = ("screen_files", dict(targets=both, categories=["车标"], relation="any"))
        with patch.object(car_logos, "locate", side_effect=self.detector):
            turn = self.send(
                question,
                [route("inspect", both), screen, route("process", ["F2"]), PREPARE],
                [blank, self.image],
            )
        self.assertEqual(turn["state"], "done", turn["answer"])
        self.assertEqual(len(turn["artifacts"]), 1)
        self.assertEqual(turn["artifacts"][0]["job"], turn["attachments"][1]["id"])
        self.assertEqual([s["screening"]["matched"] for s in turn["work_items"]], [False, True])
        self.assertIn("replan_route", [e["name"] for e in turn["events"]])

    def test_logo_is_not_a_text_field_or_a_plate(self):
        self.assertEqual(normalize(["car_logo"], "any", "只处理包含汽车车标的照片"), ["车标"])
        self.assertEqual(categories({"visual": {"categories": {"车标": 1}}}), {"车标"})
        for label in ("车标", "汽车标志", "车辆品牌标志", "car_logo"):
            self.assertEqual(scope.required_visual_targets(f"只遮挡{label}"), {"车标"})
        report = {"passed": True, "categories": {"车牌": 1}}
        scope.confirm_visual_targets(report, "必须遮挡车标和车牌。")
        self.assertFalse(report["passed"])
        self.assertEqual(report["missing_targets"], ["车标"])
        for text in ("只遮挡水印", "请只给商标打码", "仅遮挡宝马车标", "只遮挡刺绣图案"):
            with self.assertRaises(InputError):
                scope.validate_subjects(text)
        with self.assertRaises(InputError):
            scope.validate_subjects("把文档里的车标遮住", document=True)

    def test_optional_targets_still_measured_but_preserved_targets_never_selected(self):
        from backend.agent.visual_plan import _selection
        from types import SimpleNamespace

        work = SimpleNamespace(job={"policy": {"knowledge": []}})
        cfg = _selection(work, "遮挡车牌，若有车标也遮挡。")
        self.assertTrue(cfg["car_logo"] and cfg["plates"])
        self.assertFalse(cfg["face"])
        self.assertEqual(scope.required_visual_targets("遮挡车牌，若有车标也遮挡。"), {"车牌"})
        self.assertFalse(_selection(work, "按默认规则脱敏，保留车标。")["car_logo"])
        self.assertFalse(_selection(work, "只遮挡人脸，保留车标。")["car_logo"])
        self.assertTrue(_selection(work, "帮我脱敏。")["car_logo"])
        work.job["policy"]["knowledge"].append({"target": "visual:car_logo", "enabled": False})
        self.assertFalse(_selection(work, "帮我脱敏。")["car_logo"])
        self.assertTrue(_selection(work, "只遮车标。")["car_logo"])

    def test_missing_model_blocks_delivery(self):
        with patch.object(car_logos, "MODEL", Path(self.store.root) / "absent.onnx"):
            t = self.send("只遮车标。", [route("process", ["F1"]), PREPARE])
        self.assertFalse(t["artifacts"])
        self.assertIn("车标", t["answer"])
