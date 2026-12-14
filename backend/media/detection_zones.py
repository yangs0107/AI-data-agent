"""Restrict automatic image detection to selected space and time, including output rescans."""

import math

import numpy as np

from backend.agent.cancellation import checkpoint
from backend.documents.field_rules import InputError


def inside(seconds, region):
    return seconds >= region.get("start", 0) and (
        region.get("end") is None or seconds < region["end"]
    )


def rect(zone, width, height):
    return (
        max(0, math.floor(zone["x"] * width)),
        max(0, math.floor(zone["y"] * height)),
        min(width, math.ceil((zone["x"] + zone["w"]) * width)),
        min(height, math.ceil((zone["y"] + zone["h"]) * height)),
    )


def bounds(config, at, width, height):
    return [
        rect(zone, width, height) for zone in config.get("search_zones", ()) if inside(at, zone)
    ]


def clip(box, limits):
    x, y, right, bottom, tag = box
    x1, y1, x2, y2 = limits
    a, b, c, d = max(x, x1), max(y, y1), min(right, x2), min(bottom, y2)
    return (a, b, c, d, tag) if a < c and b < d else None


def detect(frame, at, config, detector, *args, **kwargs):
    """Crop before inference. A detector margin never authorizes masking a neighboring region."""
    if not config.get("search_zones"):
        return detector(frame, *args, **kwargs)
    height, width = frame.shape[:2]
    detections = {}
    for limits in bounds(config, at, width, height):
        checkpoint()
        x, y, right, bottom = limits
        if min(right - x, bottom - y) < 16:
            raise InputError("自动检测范围太小，请扩大选区或直接遮挡该区域。")
        patch = np.ascontiguousarray(frame[y:bottom, x:right])
        for a, b, c, d, label in detector(patch, *args, **kwargs):
            area = clip((a + x, b + y, c + x, d + y, label), limits)
            if area:
                detections[area] = None
    return list(detections)


def clip_tracks(manifest, config, width, height):
    """Tracking can expand a box; keep projections within the same authorized area."""
    if not config.get("search_zones"):
        return manifest
    for at, boxes in manifest:
        zones = bounds(config, at, width, height)
        unique = {}
        for box in boxes:
            for limits in zones:
                part = clip(box, limits)
                if part:
                    unique[part] = None
        boxes[:] = list(unique)
    return manifest


def check_frame(config, at, boxes, width, height, counts):
    """Make a separate containment check after decoding the export."""
    if not counts:
        return
    approved = set()
    for index, zone in enumerate(config["search_zones"]):
        if not inside(at, zone):
            continue
        counts[index]["checked"] += 1
        x, y, right, bottom = rect(zone, width, height)
        hits = {
            i
            for i, (a, b, c, d, _) in enumerate(boxes)
            if x - 1 <= a < c <= right + 1 and y - 1 <= b < d <= bottom + 1
        }
        counts[index]["covered"] += int(bool(hits))
        approved.update(hits)
    if len(approved) != len(boxes):
        raise InputError("输出遮挡超出允许的检测区域，已停止交付。")
