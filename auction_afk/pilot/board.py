from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from cv2.typing import MatLike


ROWS, COLS = 10, 12
X = tuple(round(268 + i * 67.55) for i in range(COLS + 1))
Y = tuple(round(268 + i * 67.55) for i in range(ROWS + 1))


def bounds(row: int, col: int, height: int = 1, width: int = 1) -> tuple[int, int, int, int]:
    return X[col - 1], Y[row - 1], X[col - 1 + width], Y[row - 1 + height]


def glyph(rgb: MatLike, box: tuple[int, int, int, int]) -> MatLike:
    x1, y1, x2, y2 = box
    x, y = (x1 + x2) // 2, (y1 + y2) // 2
    gray = cv2.cvtColor(rgb[y - 29:y + 29, x - 29:x + 29], cv2.COLOR_RGB2GRAY).astype(np.int16)
    corners = (gray[8:13, 8:13], gray[8:13, -13:-8], gray[-13:-8, 8:13], gray[-13:-8, -13:-8])
    background = int(np.median(np.stack(corners)))
    return np.clip((gray - background - 10) * 4, 0, 255).astype(np.uint8)


@lru_cache(maxsize=2)
def templates(path: Path) -> dict[str, MatLike]:
    # imdecode 支持包含中文的 Windows 安装目录。
    return {p.stem: cv2.imdecode(np.frombuffer(p.read_bytes(), dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
            for p in sorted(path.glob('*.png'))}


def category(rgb: MatLike, box: tuple[int, int, int, int], icons: dict[str, MatLike]) -> str | None:
    if len(icons) < 2:
        return None
    candidate = glyph(rgb, box)
    ranked = sorted(((float(cv2.matchTemplate(candidate, mask, cv2.TM_CCOEFF_NORMED).max()), name)
                     for name, mask in icons.items()), reverse=True)
    score, name = ranked[0]
    return name if score >= 0.67 and score - ranked[1][0] >= 0.12 else None


def table_icon(rgb: MatLike) -> MatLike | None:
    """表格行首图标使用白色剪影，归一化到紧包围框。"""
    binary = np.where(rgb.min(axis=2) > 195, 255, 0).astype(np.uint8)
    points = cv2.findNonZero(binary)
    if points is None or len(points) < 130:
        return None
    x, y, w, h = cv2.boundingRect(points)
    return cv2.resize(binary[y:y + h, x:x + w], (40, 40), interpolation=cv2.INTER_NEAREST)


def observe(hsv: MatLike, box: tuple[int, int, int, int]) -> tuple[str | None, int]:
    x1, y1, x2, y2 = box
    strips = (hsv[y1 + 12:y2 - 12, x1 + 9:x1 + 16], hsv[y1 + 12:y2 - 12, x2 - 16:x2 - 9],
              hsv[y1 + 9:y1 + 16, x1 + 12:x2 - 12], hsv[y2 - 16:y2 - 9, x1 + 12:x2 - 12])
    pixels = np.concatenate([strip.reshape(-1, 3) for strip in strips])
    _, saturation, brightness = np.median(pixels, axis=0)
    if brightness < 55:
        return None, int(brightness)
    if saturation < 50:
        return 'gray', int(brightness)
    hue = pixels[(pixels[:, 1] >= 55) & (pixels[:, 2] >= 55), 0]
    if not len(hue):
        return 'gray', int(brightness)
    ranges = {'Z': (hue <= 12) | (hue >= 170), 'S': (hue >= 16) & (hue <= 43),
              'C': (hue >= 49) & (hue <= 87), 'B': (hue >= 90) & (hue <= 119),
              'A': (hue >= 120) & (hue <= 161)}
    grade = max(ranges, key=lambda key: float(ranges[key].mean()))
    return grade if ranges[grade].mean() >= 0.60 else 'gray', int(brightness)


def same_outline(v: MatLike, row: int, col: int, across: bool) -> bool:
    x1, y1, x2, y2 = bounds(row, col)
    seam = v[y1 + 9:y2 - 9, x2 - 3:x2 + 4] if across else v[y2 - 3:y2 + 4, x1 + 9:x2 - 9]
    return bool((seam < 47).mean(axis=0 if across else 1).max() < 0.77)


def one_cell_kind(v: MatLike, row: int, col: int, background: int) -> str:
    x1, y1, x2, y2 = bounds(row, col)
    strips = ((v[y1 + 7:y2 - 7, x1 - 1:x1 + 11], 1), (v[y1 + 7:y2 - 7, x2 - 11:x2 + 1], 1),
              (v[y1 - 1:y1 + 11, x1 + 7:x2 - 7], 0), (v[y2 - 11:y2 + 1, x1 + 7:x2 - 7], 0))
    fractions = [float((area.max(axis=axis) > min(245, background + 28)).mean()) for area, axis in strips]
    if sum(value >= 0.88 for value in fractions) >= 3:
        return 'outline'
    return 'anchor' if sum(value >= 0.53 for value in fractions) >= 3 else 'uncertain'


def read_board(rgb: MatLike, templates_path: Path) -> dict[str, Any]:
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
    v = hsv[:, :, 2]
    observed = {(r, c): observe(hsv, bounds(r, c)) for r in range(1, ROWS + 1) for c in range(1, COLS + 1)}
    overlay = rgb[281:307, 307:335]
    red = (overlay[:, :, 0] > 175) & (overlay[:, :, 1] < 90) & (overlay[:, :, 2] < 90)
    occluded = {(1, 1)} if red.sum() > 125 else set()
    visible = {cell for cell, (grade, _) in observed.items() if grade is not None} - occluded
    all_visible = sorted(visible)
    items = []
    icons = templates(templates_path)
    while visible:
        row, col = min(visible)
        group = {(row, col)}
        stack = [(row, col)]
        visible.remove((row, col))
        while stack:
            r, c = stack.pop()
            for rr, cc in ((r, c + 1), (r, c - 1), (r + 1, c), (r - 1, c)):
                target = (rr, cc)
                if target in visible and same_outline(v, min(r, rr), min(c, cc), r == rr):
                    group.add(target)
                    stack.append(target)
                    visible.remove(target)
        top = min(r for r, _ in group)
        left = min(c for _, c in group)
        height = max(r for r, _ in group) - top + 1
        width = max(c for _, c in group) - left + 1
        box = bounds(top, left, height, width)
        grade, background = observe(hsv, box)
        adjacent_to_cover = bool(occluded and ((1, 2) in group or (2, 1) in group))
        kind = 'outline'
        if adjacent_to_cover or len(group) != height * width:
            kind = 'uncertain'
        elif len(group) == 1:
            kind = one_cell_kind(v, top, left, background)
        items.append({'row': top, 'col': left, 'quality': grade if grade != 'gray' else None,
                      'category': category(rgb, box, icons) if kind != 'uncertain' else None,
                      'height': height if kind == 'outline' else None,
                      'width': width if kind == 'outline' else None, 'kind': kind})
    return {'rows': ROWS, 'columns': COLS, 'items': items,
            'visible_cells': all_visible, 'occluded_cells': sorted(occluded)}
