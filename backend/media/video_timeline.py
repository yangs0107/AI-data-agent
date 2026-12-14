"""Compact time intervals from actual decoded frame timestamps; no images or transcripts."""

from collections import Counter


def labels(boxes):
    names = set()
    for *_, tag in boxes:
        top, *rest = tag.split("|")
        if top == "复扫补遮" and not rest:
            names.add("车牌")
        else:
            names.update(set(rest or [top]) - {"敏感文字"} or {top})
    return names


def summarize(manifest, *, duration=None, limit=80):
    active = {}
    intervals = []
    counts = Counter()
    if not manifest:
        return {"segments": [], "count": 0, "frames_by_target": {}, "duration": 0}
    last = manifest[-1][0]
    step = last - manifest[-2][0] if len(manifest) > 1 else 1 / 25
    stop = (
        duration
        if duration is not None and last < duration <= last + max(1, step * 3)
        else last + max(step, 0.001)
    )

    def close(label, timestamp, index):
        start, first = active.pop(label)
        intervals.append(
            {
                "label": label,
                "start": round(start, 4),
                "end": round(timestamp, 4),
                "frames": index - first,
            }
        )

    for index, (timestamp, boxes) in enumerate(manifest):
        current = labels(boxes)
        counts.update(current)
        for label in active.keys() - current:
            close(label, timestamp, index)
        for label in current - active.keys():
            active[label] = (timestamp, index)
    for label in list(active):
        close(label, stop, len(manifest))
    intervals.sort(key=lambda row: (row["start"], row["end"], row["label"]))
    return {
        "segments": intervals[:limit],
        "count": len(intervals),
        "frames_by_target": dict(sorted(counts.items())),
        "duration": round(stop, 4),
    }


def compact(timeline, limit=12):
    return {**timeline, "segments": timeline.get("segments", [])[:limit]}
