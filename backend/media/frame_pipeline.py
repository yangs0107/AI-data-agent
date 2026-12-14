"""Ordered, bounded local frame inference with exact-pixel reuse inside a single stage."""

import hashlib
import os
from collections import OrderedDict, deque
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextvars import ContextVar, copy_context

import numpy as np

from backend.agent.cancellation import checkpoint


def worker_count():
    cpu = os.process_cpu_count() or 1
    default = 3 if cpu >= 12 else 2 if cpu >= 8 else 1
    try:
        limit = int(os.getenv("MASKING_VIDEO_WORKERS", str(default)))
    except ValueError:
        limit = default
    return min(4, max(1, limit), max(1, cpu // 2))


WORKERS = worker_count()
PARALLEL_INFERENCE = ContextVar("parallel_frame_inference", default=False)
EXECUTOR = ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="mask-frame")
# Per active video. Neither pixels nor filenames are retained in the memo.
FRAME_BUDGET = 64 * 1024 * 1024


class FrameMemo:
    """Each instance is private to one detector configuration and one source OR verification."""

    def __init__(self, max_entries=2560, max_boxes=50000):
        self.max_entries = max_entries
        self.max_boxes = max_boxes
        self.values = OrderedDict()
        self.boxes = 0
        self.calls = self.reused = 0

    def remember(self, key, result):
        if key in self.values or len(result) > self.max_boxes:
            return
        self.values[key] = result
        self.boxes += len(result)
        while len(self.values) > self.max_entries or self.boxes > self.max_boxes:
            _, discarded = self.values.popitem(last=False)
            self.boxes -= len(discarded)

    def stats(self):
        return {
            "measurements": self.calls + self.reused,
            "detector_calls": self.calls,
            "reused": self.reused,
        }

    def ordered(self, images, measure, coverage, *, parallel=True):
        """Decode in timestamp order, infer on private worker contexts, deliver in that same order.

        A missing coverage value bypasses detection for an inactive time. Non-empty regions
        are included in the key. Re-encoding or a one-pixel change requires a fresh scan.
        """
        waiting = deque()
        pending = {}
        lanes = WORKERS if parallel else 1

        def take():
            at, frame, key, result = waiting.popleft()
            while isinstance(result, Future):
                checkpoint()
                if result.done():
                    result = result.result()
                    pending.pop(key, None)
                else:
                    wait([result], timeout=0.15)
            if key is not None:
                self.remember(key, result)
            checkpoint()
            return at, frame, list(result)

        def run(frame, at):
            checkpoint()
            token = PARALLEL_INFERENCE.set(lanes > 1)
            try:
                return tuple(measure(frame, at))
            finally:
                PARALLEL_INFERENCE.reset(token)

        try:
            for at, frame in images:
                checkpoint()
                key = None
                limits = coverage(frame, at)
                if limits is None:
                    result = ()
                else:
                    key = (
                        frame.shape,
                        limits,
                        hashlib.sha256(np.ascontiguousarray(frame)).digest(),
                    )
                    if key in self.values:
                        self.reused += 1
                        self.values.move_to_end(key)
                        result = self.values[key]
                    elif key in pending:
                        self.reused += 1
                        result = pending[key]
                    else:
                        self.calls += 1
                        if lanes > 1:
                            result = EXECUTOR.submit(copy_context().run, run, frame, at)
                            pending[key] = result
                        else:
                            result = run(frame, at)
                waiting.append((at, frame, key, result))
                capacity = (
                    min(lanes + 1, max(1, FRAME_BUDGET // max(1, frame.nbytes))) if lanes > 1 else 1
                )
                if len(waiting) >= capacity:
                    yield take()
            while waiting:
                yield take()
        finally:
            for job in pending.values():
                job.cancel()
            running = [job for job in pending.values() if job.running()]
            if running:
                wait(running)
