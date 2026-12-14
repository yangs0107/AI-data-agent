"""Local OCR layout handling. Only category labels and geometry leave the recognizer."""

import math
import re
from collections import defaultdict
from dataclasses import dataclass

import cv2

from backend.documents.field_rules import FIELD_NAMES, kind_of, normalized
from backend.documents.text_detection import TextDetector, spans
from backend.rules.code_rules import LABEL as CODE_LABEL

QR = "二维码"
TARGETS = (set(FIELD_NAMES.values()) - {"工单号"}) | {QR, "专有词", CODE_LABEL}
DETECTOR = TextDetector()
LABEL_TEXT = {"name", "address", "landline", "vin", "identity", "plate", "bank"}


@dataclass(frozen=True)
class Fragment:
    text: str
    left: int
    top: int
    right: int
    bottom: int

    @property
    def mid(self):
        return (self.top + self.bottom) * 0.5

    @property
    def height(self):
        return max(1, self.bottom - self.top)


_DIGIT_SIMILAR = str.maketrans({"O": "0", "o": "0", "I": "1", "l": "1", "B": "8", "S": "5"})
_DATE_OR_TIME = re.compile(r"(?:19|20)\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?$")
_PHONE_HINT = re.compile(
    r"(?:手机号(?:码)?|移动电话|手机|mobile(?:[ _]phone)?)\s*[:=]?\s*(.+)$", re.I
)


def _plausible(kind, value):
    """A nearby label can survive OCR even when one or two glyphs of a value were lost."""
    value = normalized(value).strip()
    if not value or _DATE_OR_TIME.fullmatch(value) or re.fullmatch(r"[*·#\-_/:\s]+", value):
        return False
    if kind == "phone":
        raw = re.sub(r"[\s.()\-+]", "", value.translate(_DIGIT_SIMILAR))
        return bool(re.fullmatch(r"\d{9,15}", raw)) and sum(ch.isdigit() for ch in value) >= 8
    if kind == "email":
        return bool(re.search(r"[\w.+-]+@[\w.-]+|[\w+-]+(?:\.[A-Za-z0-9_-]+){2,}", value))
    if kind in ("identity", "landline", "bank"):
        return sum(ch.isdigit() for ch in value) >= 5
    if kind in ("vin", "plate"):
        return sum(ch.isalnum() for ch in value) >= 4
    if kind in ("name", "address"):
        return sum(ch.isalnum() for ch in value) >= 2
    return False


def _typed_hits(text):
    hint = _PHONE_HINT.search(normalized(text))
    if hint and _plausible("phone", hint[1]):
        yield hint.start(1), hint.end(1), FIELD_NAMES["phone"]
    # The explicit value of a name/address field cannot be discovered by a phone regex.
    for match in DETECTOR.prose(text):
        kind = kind_of(match.field)
        if kind in LABEL_TEXT or kind in ("phone", "email"):
            value = text[match.start : match.end].strip()
            if _plausible(kind, value):
                yield match.start, match.end, FIELD_NAMES[kind]
    for match in spans(text):
        if match.field != "工单号":
            yield match.start, match.end, match.field


def _groups(fragments):
    # Adjacent chunks on a single baseline often contain parts of one identifier.
    line = []
    for part in sorted(fragments, key=lambda f: f.mid):
        if line and part.mid - line[0].mid > 0.55 * max(part.height, line[0].height):
            yield from _neighbors(line)
            line = []
        line.append(part)
    if line:
        yield from _neighbors(line)


def _neighbors(line):
    run = []
    for part in sorted(line, key=lambda f: f.left):
        if run:
            gap = part.left - run[-1].right
            max_height = max(part.height, run[-1].height)
            # Long form rows may have a large gap between a key and its unpunctuated value.
            previous = _label(run[-1])
            independent = previous != "unknown" and _separate_column(part.text)
            allowance = 12 if previous != "unknown" and _label(part) == "unknown" else 3.5
            if independent or gap > allowance * max_height:
                yield run
                run = []
        run.append(part)
    if run:
        yield run


def _label(part):
    label = normalized(part.text).strip().rstrip(" :=\t")
    return "reference" if label in ("单号", "工单编号", "订单编号") else kind_of(label)


def _separate_column(text):
    """A blank form field must not inherit a neighboring ticket, date or column header."""
    raw = normalized(text).strip()
    if kind_of(raw.rstrip(" :=\t")) != "unknown":
        return True
    if re.match(
        r"^(?:工单|订单|业务清单|服务回访记录|服务记录|记录日期|服务日期|日期|时间|统计|报表|ticket\b)",
        raw,
        re.I,
    ):
        return True
    parts = re.split(r"[:=]", raw, maxsplit=1)
    return len(parts) == 2 and kind_of(parts[0]) != "unknown"


def _rotate(bounds, turns):
    """Rotate only coordinates, not recognized characters or the underlying input pixels."""
    left, top, right, bottom = bounds
    for _ in range(turns % 4):
        left, top, right, bottom = -bottom, left, -top, right
    return left, top, right, bottom


def _orient(fragments, turn):
    if not turn:
        return fragments
    return [Fragment(f.text, *_rotate((f.left, f.top, f.right, f.bottom), turn)) for f in fragments]


def _reading_score(groups):
    score = 0
    for group in groups:
        if len(group) < 2:
            continue
        labels = [_label(p) for p in group]
        for i, kind in enumerate(labels[:-1]):
            if kind == "unknown" or labels[i + 1] != "unknown":
                continue
            value = normalized(group[i + 1].text).strip()
            if not value:
                continue
            if any(kind_of(match.field) == kind for match in spans(value)):
                score += 5
            elif kind == "reference" and re.fullmatch(r"[A-Za-z0-9_-]+", value):
                score += 4
            elif kind in ("name", "address") and not re.search(r"[:=]", value):
                score += 2
            else:
                score += 1
        # With no printed keys, prefer the direction that reassembles split identifiers.
        if all(kind == "unknown" for kind in labels):
            raw = "".join(f.text.strip() for f in group)
            boundaries = set()
            index = 0
            for part in group[:-1]:
                index += len(part.text.strip())
                boundaries.add(index)
            score += sum(
                3 for hit in spans(raw) if any(hit.start < b < hit.end for b in boundaries)
            )
    return score


def _reading_order(fragments):
    # The OCR engine returns upright strings with boxes in the original image coordinates.
    # Long text boxes establish the axis; label/value pairs disambiguate its direction.
    direction = 0
    for f in fragments:
        w, h = max(1, f.right - f.left), f.height
        if max(w, h) >= 1.35 * min(w, h):
            direction += (1 if h > w else -1) * min(16, len(f.text.strip()))
    turn = int(direction > 0)
    primary = list(_groups(_orient(fragments, turn)))
    if len(fragments) < 2:
        return turn, primary
    alternate = list(_groups(_orient(fragments, turn + 2)))
    if _reading_score(alternate) > _reading_score(primary):
        return turn + 2, alternate
    return turn, primary


def _match_group(group):
    values = [normalized(p.text).strip() for p in group]
    result = defaultdict(set)
    for compact in (False, True):
        chars = []
        owners = []
        for i, value in enumerate(values):
            if i and not compact:
                chars.append(" ")
                owners.append(i - 1)
            if compact:
                value = re.sub(r"\s+", "", value)
            chars.append(value)
            owners.extend([i] * len(value))
        for start, end, label in _typed_hits("".join(chars)):
            for i in set(owners[start:end]):
                result[i].add(label)
        if len(values) == 1 and not re.search(r"\s", values[0]):
            break
    # Label and value can be distinct OCR boxes, with no intervening punctuation.
    for i, value in enumerate(values[:-1]):
        kind = _label(group[i])
        if _label(group[i + 1]) == "unknown" and not _separate_column(values[i + 1]):
            if _plausible(kind, values[i + 1]):
                result[i + 1].add(FIELD_NAMES[kind])
        if kind == "reference" and re.fullmatch(r"[A-Za-z0-9_-]+", values[i + 1]):
            result.pop(i + 1, None)
    return result


def text_types(words):
    fragment = Fragment(words, 0, 0, 1, 1)
    return _match_group([fragment]).get(0, set())


def text_regions(polygons, strings, targets=None, terms=None):
    fragments = []
    for polygon, words in zip(polygons, strings):
        if not words.strip():
            continue
        xs, ys = zip(*polygon)
        fragments.append(Fragment(words, int(min(xs)), int(min(ys)), int(max(xs)), int(max(ys))))
    regions = []
    turn, groups = _reading_order(fragments)
    for group in groups:
        found = _match_group(group)
        if terms:
            values = [p.text for p in group]
            for sep in (" ", ""):
                if not sep:
                    values = [re.sub(r"\s+", "", v) for v in values]
                owners = [idx for idx, value in enumerate(values) for _ in value + sep]
                for start, end, category, _ in terms.matches(sep.join(values)):
                    for idx in set(owners[start:end]):
                        found[idx].add(CODE_LABEL if category == CODE_LABEL else "专有词")
        for index, labels in found.items():
            if (
                targets is not None
                and not labels.intersection({"专有词", CODE_LABEL})
                and not labels.intersection(targets)
            ):
                continue
            item = group[index]
            key = "敏感文字|" + "|".join(sorted(labels))
            # Narrow leading digits often sit partly outside the OCR polygon. Scale the
            # margin with the glyph height, stopping at unrelated adjacent OCR boxes.
            left = right = min(20, max(3, math.ceil(item.height * 0.2)))
            vertical = min(9, max(3, math.ceil(item.height * 0.1)))
            if index and not found.get(index - 1):
                left = min(left, max(0, item.left - group[index - 1].right - 1))
            if index + 1 < len(group) and not found.get(index + 1):
                right = min(right, max(0, group[index + 1].left - item.right - 1))
            bounds = (
                item.left - left,
                item.top - vertical,
                item.right + right + 1,
                item.bottom + vertical + 1,
            )
            regions.append((*_rotate(bounds, -turn), key))
    return regions


def qr_regions(frame):
    """Locate QR geometry without decoding the contents or following any embedded links."""
    height, width = frame.shape[:2]
    if min(height, width) < 35:
        return []
    scale = min(1.0, 1600 / max(height, width))
    image = (
        cv2.resize(frame, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        if scale < 1
        else frame
    )
    detector = cv2.QRCodeDetector()
    found, polygons = detector.detectMulti(image)
    if not found:
        return []
    regions = []
    for polygon in polygons:
        xs, ys = zip(*(polygon / scale))
        pad = max(3, round(max(max(xs) - min(xs), max(ys) - min(ys)) * 0.035))
        regions.append((min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad, QR))
    return regions
