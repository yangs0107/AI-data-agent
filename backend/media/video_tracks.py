"""Short, shot-local temporal coverage for partially occluded faces and physical plates."""

import math

import cv2
import numpy as np

MAX_GAP = 0.48
EDGE_SECONDS = 0.30


def shot_signature(frame):
    return cv2.resize(
        cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (32, 18), interpolation=cv2.INTER_AREA
    )


def is_cut(last, current):
    return last is not None and float(np.abs(last.astype("int16") - current).mean()) > 32


def match_cost(a, b):
    aw, ah = a[2] - a[0], a[3] - a[1]
    bw, bh = b[2] - b[0], b[3] - b[1]
    ratio = max(aw / bw, bw / aw, ah / bh, bh / ah)
    if ratio > 2.7:
        return float("inf")
    dx = ((a[0] + a[2]) - (b[0] + b[2])) / (2 * max(aw, bw))
    dy = ((a[1] + a[3]) - (b[1] + b[3])) / (2 * max(ah, bh))
    return math.hypot(dx, dy) + 0.15 * math.log(ratio)


def tracks(detections, times, shots, allowed, label):
    active = []
    result = []
    for i, boxes in enumerate(detections):
        if not allowed[i]:
            active = []
            continue
        active = [
            t
            for t in active
            if times[i] - times[t[-1][0]] <= MAX_GAP and shots[t[-1][0]] == shots[i]
        ]
        observations = [np.asarray(box[:4], dtype=float) for box in boxes if box[4] == label]
        pairs = sorted(
            (match_cost(track[-1][1], box), a, b)
            for a, track in enumerate(active)
            for b, box in enumerate(observations)
        )
        linked = set()
        consumed = set()
        for cost, a, b in pairs:
            if cost > 1.05:
                break
            if a not in linked and b not in consumed:
                active[a].append((i, observations[b]))
                linked.add(a)
                consumed.add(b)
        for j, box in enumerate(observations):
            if j not in consumed:
                track = [(i, box)]
                active.append(track)
                result.append(track)
    return result


def complete(manifest, shots, allowed, width, height):
    times = [s for s, _ in manifest]
    boxes = [b for _, b in manifest]

    def add(i, b, label):
        x, y, xx, yy = b
        x = max(0, math.floor(x))
        y = max(0, math.floor(y))
        xx = min(width, math.ceil(xx))
        yy = min(height, math.ceil(yy))
        if x < xx and y < yy:
            boxes[i].append((x, y, xx, yy, label))

    for label in ("人脸", "车牌", "车标"):
        for track in tracks(boxes, times, shots, allowed, label):
            if len(track) < 2:
                continue
            for (a, p), (b, q) in zip(track, track[1:]):
                for i in range(a + 1, b):
                    frac = (times[i] - times[a]) / max(1e-6, times[b] - times[a])
                    add(i, p + (q - p) * frac, label)
            for (a, p), (b, q), direction in [(track[0], track[1], -1), (track[-1], track[-2], 1)]:
                # Include the edge observation as well as a motion projection. A partially
                # emerging plate can grow in width while its occluding boundary stays still.
                span = max(1e-6, abs(times[a] - times[b]))
                i = a + direction
                while (
                    0 <= i < len(boxes)
                    and allowed[i]
                    and shots[i] == shots[a]
                    and abs(times[i] - times[a]) <= EDGE_SECONDS
                ):
                    travel = min(6.0, abs(times[i] - times[a]) / span)
                    predicted = p + (p - q) * travel
                    edge = np.r_[np.minimum(p[:2], predicted[:2]), np.maximum(p[2:], predicted[2:])]
                    limit = np.array([p[2] - p[0], p[3] - p[1]])
                    edge[:2] = np.maximum(edge[:2], p[:2] - limit)
                    edge[2:] = np.minimum(edge[2:], p[2:] + limit)
                    add(i, edge, label)
                    i += direction
    return manifest
