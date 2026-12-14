"""Do not use frame sampling or approximate similarity as privacy verification."""

import contextvars
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import numpy as np

from backend.media import frame_pipeline
from backend.agent.cancellation import TurnCancelled, checkpoint, stop_event
from backend.media.frame_pipeline import FrameMemo, PARALLEL_INFERENCE


def frame(value):
    return np.full((48, 96, 3), value, dtype=np.uint8)


class OrderedFrames(unittest.TestCase):
    def test_pixel_identity_and_coverage_are_both_required(self):
        memo = FrameMemo()
        original = frame(12)
        changed = original.copy()
        changed[47, 95, 1] = 13
        calls = []

        def infer(img, at):
            calls.append((at, int(img[47, 95, 1])))
            return [(1, 2, 3, 4, str(img[47, 95, 1]))]

        def selection(img, at):
            if at == 4:
                return None
            if at >= 3:
                return ((48, 0, 96, 48),)
            return ((0, 0, 48, 48),)

        records = [
            (0, original),
            (1, original.copy()),
            (2, changed),
            (3, original),
            (4, original),
            (5, original),
        ]
        results = list(memo.ordered(records, infer, selection))
        self.assertEqual([t for t, _, _ in results], list(range(6)))
        self.assertEqual(len(calls), 3)
        self.assertEqual(results[2][-1][0][-1], "13")
        self.assertFalse(results[4][-1])
        results[0][-1].append((9, 9, 9, 9, "手动选区"))
        self.assertEqual(len(results[1][-1]), 1)
        self.assertEqual(memo.stats(), {"measurements": 5, "detector_calls": 3, "reused": 2})
        repeated = list(memo.ordered(records, infer, selection))
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(repeated[0][-1]), 1)

    def test_timestamps_are_ordered_even_if_second_frame_finishes_first(self):
        completed = []
        done = threading.Event()
        task = contextvars.ContextVar("test_task")
        token = task.set("isolated")

        def infer(img, at):
            self.assertEqual(task.get(), "isolated")
            self.assertTrue(PARALLEL_INFERENCE.get())
            if at == 0:
                self.assertTrue(done.wait(3))
            completed.append(at)
            if at == 1:
                done.set()
            return [int(img[0, 0, 0])]

        try:
            with (
                ThreadPoolExecutor(2) as executor,
                patch.object(frame_pipeline, "EXECUTOR", executor),
                patch.object(frame_pipeline, "WORKERS", 2),
            ):
                values = list(
                    FrameMemo().ordered([(0, frame(1)), (1, frame(2))], infer, lambda f, t: ())
                )
        finally:
            task.reset(token)
        self.assertEqual(completed, [1, 0])
        self.assertEqual([(at, hits) for at, _, hits in values], [(0, [1]), (1, [2])])
        self.assertFalse(PARALLEL_INFERENCE.get())

    def test_stopping_owner_signals_every_running_worker(self):
        signal = threading.Event()
        token = stop_event.set(signal)
        called = []

        def infer(img, at):
            self.assertIs(stop_event.get(), signal)
            called.append(at)
            signal.set()
            checkpoint()
            raise AssertionError("停止检查点被忽略")

        try:
            with self.assertRaises(TurnCancelled):
                list(
                    FrameMemo().ordered(((n, frame(n)) for n in range(30)), infer, lambda f, t: ())
                )
        finally:
            stop_event.reset(token)
        self.assertTrue(called)
        self.assertLess(len(called), 30)
        self.assertIsNone(stop_event.get())

    def test_limits_evict_old_results_and_failures_do_not_become_hits(self):
        memo = FrameMemo(max_entries=2, max_boxes=3)

        def scan(pixels, at):
            if at == 5:
                raise ValueError("read error")
            return [at]

        images = [(x, frame(x)) for x in range(4)]
        list(memo.ordered(images, scan, lambda f, t: (), parallel=False))
        self.assertLessEqual(memo.boxes, 3)
        self.assertEqual(len(memo.values), 2)
        list(memo.ordered(images[:1], scan, lambda f, t: ()))
        self.assertEqual(memo.calls, 5)
        with self.assertRaisesRegex(ValueError, "read error"):
            list(memo.ordered([(5, frame(5))], scan, lambda f, t: ()))
        result = list(memo.ordered([(6, frame(5))], scan, lambda f, t: ()))
        self.assertEqual(result[0][-1], [6])
        self.assertEqual(memo.reused, 0)

    def test_source_lookup_does_not_replace_independent_output_scan(self):
        first, second = FrameMemo(), FrameMemo()
        records = [(i, frame(15)) for i in range(24)]
        for memo in (first, second):
            measured = list(memo.ordered(records, lambda img, t: [], lambda img, t: ()))
            self.assertEqual(len(measured), 24)
            self.assertEqual(memo.stats(), {"measurements": 24, "detector_calls": 1, "reused": 23})
