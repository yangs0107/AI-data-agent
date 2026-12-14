"""Verify that visual corrections are strictly additive and bound to the selected delivery."""

import io
import json
import tempfile
import time
import unittest
import uuid
from unittest.mock import patch

import av
import numpy as np
from PIL import Image
from fastapi.testclient import TestClient

from backend.agent.orchestrator import import_source
from backend.agent.task_router import Decision
from backend.delivery.masking_service import claim, execute
from backend.gateway.http_server import BASE, make_app

FIRST = dict(x=0.1, y=0.15, w=0.18, h=0.2)
SECOND = dict(x=0.65, y=0.6, w=0.25, h=0.18)


class AdditiveMasks(unittest.TestCase):
    def test_multi_region_times_cannot_be_swapped_or_dropped(self):
        from backend.rules import masking_scope as scope
        from backend.documents.field_rules import InputError

        prompt = "请把第 0 到 1 秒左上角和第 1 到 2 秒右下角遮住。"
        regions = [
            scope.manual_region("top_left", dict(start=0, end=1)),
            scope.manual_region("bottom_right", dict(start=1, end=2)),
        ]
        scope.validate_positions(prompt, regions, 3)
        with self.assertRaises(InputError):
            scope.validate_positions(prompt, regions[:1], 3)
        with self.assertRaises(InputError):
            scope.validate_positions(
                prompt, [regions[0] | dict(start=1, end=2), regions[1] | dict(start=0, end=1)], 3
            )

    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict("os.environ", {"OPENAI_API_KEY": "qa"}))
        app = make_app(folder)
        self.client = self.enterContext(TestClient(app))
        self.store = app.state.store
        self.chats = app.state.chats
        self.cid = uuid.uuid4().hex

    def initial(self, kind="image"):
        tid, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, "原版", "local")
        if kind == "image":
            stream = io.BytesIO()
            Image.new("RGB", (500, 300), (235, 240, 245)).save(stream, "PNG")
            stream.seek(0)
            region = FIRST
        else:
            stream = (BASE / "fixtures/service-clip.mp4").open("rb")
            region = FIRST | {"start": 0, "end": 1}
        with stream:
            jid = import_source(self.chats, self.cid, tid, "源文件", stream)
        claim(
            self.store,
            jid,
            "遮挡",
            "local",
            dict(face=False, plates=False, ocr=False, regions=[region]),
        )
        execute(self.store, jid, "遮挡", "local")
        self.chats.publish(self.cid, tid, self.store.get(jid))
        self.chats.finish(self.cid, tid, "第一版", "done")
        return self.chats.get(self.cid)["turns"][-1]["artifacts"][0]

    def send(self, oid, regions=None, *, worker=None, expect=202, cid=None):
        cid = cid or self.cid
        data = {"text": "请在已放行版本补遮右上角。", "client_key": uuid.uuid4().hex}
        if regions is not None:
            data["drawing"] = json.dumps({"output": oid, "regions": regions})
        plan = Decision(
            action="process" if regions is not None else "overlay",
            targets=["D1"],
            policy_id=None,
            sample="none",
            task="",
            reply="",
        )

        def run(work, *args, **kwargs):
            if worker:
                worker(work)
            work.call("make_preview", work.generate)
            work.call("verify_preview", work.verify)
            return "已完成"

        with (
            patch("backend.agent.orchestrator.decide", return_value=(plan, {})),
            patch("backend.agent.file_agent.run_model", side_effect=run),
        ):
            r = self.client.post(f"/api/chats/{cid}/turns", data=data)
            self.assertEqual(r.status_code, expect, r.text)
            if expect != 202:
                return
            for _ in range(300):
                row = self.chats.get(cid)["turns"][-1]
                if row["state"] != "running":
                    return row
                time.sleep(0.02)
            self.fail("超时")

    def output(self, oid):
        return self.chats.output(self.cid, oid)[1]

    def test_correction_retains_first_pixels_and_cannot_be_moved_by_the_model(self):
        original = self.initial()
        first = self.output(original["id"]).read_bytes()

        def attempt(work):
            result, _ = work.configure(dict(regions=[dict(x=0, y=0, w=1, h=1)]))
            self.assertEqual(result["state"], "fixed_selection")

        turn = self.send(original["id"], [SECOND], worker=attempt)
        self.assertEqual(turn["state"], "done", turn["answer"])
        item = turn["artifacts"][0]
        self.assertEqual(item["revision"], 2)
        self.assertEqual(item["evidence"]["report"]["base_revision"], 1)
        self.assertEqual(self.output(original["id"]).read_bytes(), first)
        with Image.open(self.output(item["id"])) as im:
            self.assertEqual(im.getpixel((65, 60)), (0, 0, 0))
            self.assertEqual(im.getpixel((350, 195)), (0, 0, 0))
            self.assertEqual(im.getpixel((360, 35)), (235, 240, 245))
        turn = self.send(original["id"], [dict(x=0.65, y=0.1, w=0.1, h=0.1)])
        next_version = turn["artifacts"][0]
        self.assertEqual(next_version["revision"], 3)
        with Image.open(self.output(next_version["id"])) as im:
            self.assertEqual(im.getpixel((65, 60)), (0, 0, 0))
            self.assertEqual(im.getpixel((350, 195)), (235, 240, 245))
            self.assertEqual(im.getpixel((360, 35)), (0, 0, 0))

    def test_video_times_both_layers_and_no_extra_frames(self):
        first = self.initial("video")
        turn = self.send(first["id"], [SECOND | {"start": 1, "end": 2}])
        self.assertEqual(turn["state"], "done", turn["answer"])
        out = turn["artifacts"][0]
        self.assertEqual(out["evidence"]["report"]["covered_frames"], 8)
        with av.open(str(self.output(out["id"]))) as stream:
            frames = [v.to_ndarray(format="bgr24") for v in stream.decode(video=0)]
            self.assertEqual(len(frames), 24)
            self.assertFalse(stream.streams.audio)
        for i, frame in enumerate(frames):
            self.assertEqual(bool(np.max(frame[62:82, 85:118]) < 15), i < 8)
            self.assertEqual(bool(np.max(frame[224:240, 440:485]) < 15), 8 <= i < 16)

    def test_unavailable_version_foreign_conversation_and_invalid_coordinates(self):
        doc = self.initial()
        for boxes in ([], [dict(x=0, y=0, w=1, h=1)], [dict(x=1, y=1, w=0.1, h=0.1)]):
            self.send(doc["id"], boxes, expect=422)
        foreign = self.send(doc["id"], [SECOND], cid=uuid.uuid4().hex)
        self.assertFalse(foreign["artifacts"])
        r = self.client.post(
            "/api/reviews/" + doc["review_id"] + "/decision",
            json={"decision": "revoked", "version": 1, "reason": "已撤回"},
        )
        self.assertEqual(r.status_code, 200)
        held = self.send(doc["id"], [SECOND])
        self.assertEqual(held["state"], "needs_input")
        self.assertFalse(held["artifacts"])

    def test_revocation_during_preparation_stops_release(self):
        doc = self.initial()

        def revoke(work):
            with self.store.connection(True) as db:
                db.execute(
                    "UPDATE delivery_reviews SET state='revoked' WHERE id=?", (doc["review_id"],)
                )

        turn = self.send(doc["id"], [SECOND], worker=revoke)
        self.assertFalse(turn["artifacts"])
        self.assertIn(turn["state"], ("needs_input", "failed"))

    def test_model_can_extend_a_pinned_prior_version_with_validated_geometry(self):
        first = self.initial()

        def propose(work):
            work.configure({"regions": [dict(x=0.5, y=0, w=0.5, h=0.5)]})

        turn = self.send(first["id"], worker=propose)
        self.assertEqual(turn["state"], "done", turn["answer"])
        with Image.open(self.output(turn["artifacts"][0]["id"])) as image:
            self.assertEqual(image.getpixel((65, 60)), (0, 0, 0))
            self.assertEqual(image.getpixel((360, 35)), (0, 0, 0))
