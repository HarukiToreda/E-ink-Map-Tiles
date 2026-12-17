"""Deterministic, tile-local label bounds and visible-line placement."""
from __future__ import annotations

import math


class LabelLayout(list):
    """Centers for legacy callers, plus actual padded label rectangles for collision checks."""

    def __init__(self):
        super().__init__()
        self.boxes: list[tuple[float, float, float, float]] = []
        self.records: list[dict] = []
        self.keys: set[tuple] = set()


def label_fits(placed, box, margin: int = 3) -> bool:
    left, top, right, bottom = box
    if left < margin or top < margin or right > 256 - margin or bottom > 256 - margin:
        return False
    boxes = placed.boxes if isinstance(placed, LabelLayout) else [
        (x - 40, y - 9, x + 40, y + 9) for x, y in placed
    ]
    return not any(left < r + margin and right > l - margin and top < b + margin and bottom > t - margin
                   for l, t, r, b in boxes)


def reserve_label(placed, box, kind: str, text: str, key=None, anchor=None) -> None:
    left, top, right, bottom = box
    placed.append(((left + right) / 2, (top + bottom) / 2))
    if isinstance(placed, LabelLayout):
        placed.boxes.append(tuple(box))
        placed.records.append({"kind": kind, "text": text, "box": tuple(box), "anchor": anchor})
        placed.keys.add((kind, key if key is not None else text.casefold()))


def label_seen(placed, kind: str, key) -> bool:
    return isinstance(placed, LabelLayout) and (kind, key) in placed.keys


def kind_count(placed, kind: str) -> int:
    return sum(item["kind"] == kind for item in placed.records) if isinstance(placed, LabelLayout) else 0


def _clip_segment(a, b, low=2.0, high=254.0):
    x, y = a
    dx, dy = b[0] - x, b[1] - y
    start, end = 0.0, 1.0
    for p, q in ((-dx, x - low), (dx, high - x), (-dy, y - low), (dy, high - y)):
        if p == 0:
            if q < 0:
                return None
            continue
        ratio = q / p
        if p < 0:
            start = max(start, ratio)
        else:
            end = min(end, ratio)
        if start > end:
            return None
    return ((x + start * dx, y + start * dy), (x + end * dx, y + end * dy))


def visible_paths(geometry: dict) -> list[list[tuple[float, float]]]:
    coordinates = geometry.get("coordinates", [])
    lines = [coordinates] if geometry.get("type") == "LineString" else coordinates if geometry.get("type") == "MultiLineString" else []
    result = []
    for line in lines:
        current = []
        for first, second in zip(line, line[1:]):
            a = (float(first[0]) / 16, float(first[1]) / 16)
            b = (float(second[0]) / 16, float(second[1]) / 16)
            clipped = _clip_segment(a, b)
            if clipped is None:
                if len(current) > 1:
                    result.append(current)
                current = []
                continue
            start, end = clipped
            if current and math.dist(current[-1], start) > .01:
                if len(current) > 1:
                    result.append(current)
                current = []
            if not current:
                current.append(start)
            if math.dist(current[-1], end) > .01:
                current.append(end)
        if len(current) > 1:
            result.append(current)
    return result


def path_length(path) -> float:
    return sum(math.dist(a, b) for a, b in zip(path, path[1:]))


def path_point(path, fraction):
    target = max(0, min(1, fraction)) * path_length(path)
    for a, b in zip(path, path[1:]):
        length = math.dist(a, b)
        if length and target <= length:
            ratio = target / length
            return a[0] + ratio * (b[0] - a[0]), a[1] + ratio * (b[1] - a[1])
        target -= length
    return path[-1]


def path_angle(path, fraction):
    a, b = path_point(path, max(0, fraction - .025)), path_point(path, min(1, fraction + .025))
    angle = math.degrees(math.atan2(b[1] - a[1], b[0] - a[0]))
    return angle - 180 if angle > 90 else angle + 180 if angle < -90 else angle


def angle_distance(a, b):
    difference = abs(a - b) % 180
    return min(difference, 180 - difference)


def line_candidates(paths, label_width=0, curved=False):
    """Try central, fully visible stretches, including lines whose source midpoint is off-tile."""
    result = []
    for path in sorted(paths, key=path_length, reverse=True)[:10]:
        length = path_length(path)
        if length < max(12, label_width * .8 if curved else 12):
            continue
        for fraction in (.5, .35, .65, .2, .8, .1, .9):
            if curved and min(fraction, 1 - fraction) * length < label_width * .42:
                continue
            x, y = path_point(path, fraction)
            angle = path_angle(path, fraction)
            span = min(.3, max(.04, label_width / max(length, 1) * .45))
            bend = max(angle_distance(angle, path_angle(path, max(0, min(1, fraction + offset))))
                       for offset in (-span, -span / 2, span / 2, span))
            if curved and bend > 24:
                continue
            centrality = math.hypot(x - 128, y - 128)
            score = centrality * .18 + bend * .7 - min(length, 500) * .025
            result.append((score, x, y, angle, length))
    return sorted(result)
