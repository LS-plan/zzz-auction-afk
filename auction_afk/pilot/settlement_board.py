from __future__ import annotations

from collections import Counter
from typing import Any

import cv2
import numpy as np
from cv2.typing import MatLike

from .board import COLS, ROWS
from .settlement_atlas import icon_hash, nearest

# 结算页右侧缩略盘面，与局内左侧的行列编号一致。
BOX_RECT = (887, 321, 1505, 836)
CELL_SIZE = 51.5
QUALITY_HUE = {'Z': (0, 12), 'S': (13, 47), 'C': (48, 89), 'B': (90, 119), 'A': (120, 162)}


def crop_box(frame: MatLike) -> MatLike:
    x1, y1, x2, y2 = BOX_RECT
    return frame[y1:y2, x1:x2]


def cell_edge(index: int) -> int:
    return int(index * CELL_SIZE)


def has_divider(dark: MatLike, row: int, col: int, across: bool) -> bool:
    x1, x2 = cell_edge(col), cell_edge(col + 1)
    y1, y2 = cell_edge(row), cell_edge(row + 1)
    if across:
        band = dark[y1 + 5:y2 - 5, x2 - 2:x2 + 3]
    else:
        band = dark[y2 - 2:y2 + 3, x1 + 5:x2 - 5].T
    return bool(band.mean(axis=0).max() >= 0.84)


def read_quality(tile: MatLike) -> str | None:
    # 插画会覆盖中心，用品质底色更容易露出的四周投票。
    border = np.concatenate((tile[3:9, 5:-5].reshape(-1, 3), tile[-9:-3, 5:-5].reshape(-1, 3),
                             tile[5:-5, 3:9].reshape(-1, 3), tile[5:-5, -9:-3].reshape(-1, 3)))
    hues = border[(border[:, 1] >= 55) & (border[:, 2] >= 53), 0]
    if len(hues) < len(border) * 0.25:
        return None
    votes = {quality: int(((hues >= lo) & (hues <= hi)).sum()) for quality, (lo, hi) in QUALITY_HUE.items()}
    votes['Z'] += int((hues >= 170).sum())
    quality = max(votes, key=votes.__getitem__)
    return quality if votes[quality] >= len(hues) * 0.58 else None


def _closed_square(dark, row, col):
    """Require a complete outside border and no full internal divider."""
    for i in range(3):
        if ((row and not has_divider(dark, row - 1, col + i, False))
                or (row + 3 < ROWS and not has_divider(dark, row + 2, col + i, False))
                or (col and not has_divider(dark, row + i, col - 1, True))
                or (col + 3 < COLS and not has_divider(dark, row + i, col + 2, True))):
            return False
    cuts = sum(has_divider(dark, row + y, col + x, True) for y in range(3) for x in range(2))
    cuts += sum(has_divider(dark, row + y, col + x, False) for y in range(2) for x in range(3))
    return cuts <= 2


def _square_item(box, r, c, covered, evidence, artwork):
    x1, x2, y1, y2 = cell_edge(c-1), cell_edge(c+2), cell_edge(r-1), cell_edge(r+2)
    tile = box[y1:y2, x1:x2]
    quality = read_quality(cv2.cvtColor(tile, cv2.COLOR_RGB2HSV))
    if (quality, covered) not in {('B', 9), ('S', 7), ('S', 8)}:
        return None
    item = dict(row=r, col=c, width=3, height=3, cells=9, quality=quality, category=None,
                name=None, value=None, image_rect=[x1, y1, x2, y2], outline_source='closed_square')
    expected = None
    if quality == 'B':
        result = nearest(icon_hash(tile), item)
        if result is None or result[1] > 40 or result[2] is None:
            return None
        expected = result[0]['id']
    similarity, margin = (.94, .35) if quality == 'B' else (.92, .50)
    for inset in (2, 4):
        view = artwork.embedder.match_crop(tile[inset:-inset, inset:-inset], quality, 3, 3,
                                            min_similarity=similarity, min_margin=margin)
        if not view or view.similarity < similarity or view.margin < margin:
            return None
        identity = (artwork.visual_candidate(item, view) or {}).get('catalog_id')
        if not identity or expected not in (None, identity):
            return None
        if any(cat != view.category or q not in (None, quality) or w not in (None, 3) or h not in (None, 3)
               for cat, q, w, h in evidence):
            return None
        expected = identity
    return item


def restore_outlines(box, board, hints, artwork):
    """只复查局内已披露的轮廓和有图鉴证据的独立连通块。"""
    missing = {tuple(cell) for cell in board['uncertain_cells']}
    if not missing or not getattr(artwork, 'embedder', None):
        return board
    hints = hints or {}
    options = []
    for (r, c), evidence in hints.items():
        if (r, c) not in missing:
            continue
        sizes = {(category, w, h) for category, _, w, h in evidence if w and h}
        if len(sizes) != 1:
            continue
        category, w, h = next(iter(sizes))
        if not (1 <= w <= COLS and 1 <= h <= ROWS) or any(t[0] != category for t in evidence):
            continue
        cells = {(y, x) for y in range(r, r + h) for x in range(c, c + w)}
        if not cells <= missing:
            continue
        x1, x2 = cell_edge(c-1), cell_edge(c-1+w)
        y1, y2 = cell_edge(r-1), cell_edge(r-1+h)
        quality = read_quality(cv2.cvtColor(box[y1:y2, x1:x2], cv2.COLOR_RGB2HSV))
        if quality not in ('A', 'B', 'C') or any(t[1] and t[1] != quality for t in evidence):
            continue
        item = dict(row=r, col=c, width=w, height=h, cells=len(cells), quality=quality,
                    category=category, category_source='in_game_clues', name=None, value=None,
                    image_rect=[x1, y1, x2, y2], outline_source='in_game_clues')
        options.append((cells, item))
    used = Counter(cell for cells, _ in options for cell in cells)
    items = list(board['items'])
    for cells, item in options:
        if any(used[cell] != 1 for cell in cells):
            continue
        x1, y1, x2, y2 = item['image_rect']
        views = [artwork.embedder.match_crop(box[y1+i:y2-i, x1+i:x2-i], item['quality'],
                                             item['width'], item['height'], category=item['category'],
                                             min_similarity=.90, min_margin=.30) for i in (2, 4)]
        if (not all(views) or views[0].price != views[1].price
                or any(v.category != item['category'] or v.quality != item['quality'] for v in views)):
            continue
        candidate = artwork.visual_candidate(item, views[0])
        if not candidate or candidate['catalog_id'] is None:
            continue
        items.append(item)
        missing.difference_update(cells)
    # 深色图案会形成短断线。只重试原有连通块，绝不把相邻未知区域拼成一件。
    occupied = board['occupied_cells']
    squares = board.get('interrupted_squares', ())
    coverage = Counter((y, x) for r, c, _ in squares for y in range(r, r+3) for x in range(c, c+3))
    for r, c, covered in squares:
        cells = {(y, x) for y in range(r, r + 3) for x in range(c, c + 3)}
        if len(cells & missing) != covered or any(coverage[k] != 1 or k in used
                                                  or (k != (r, c) and k in hints) for k in cells):
            continue
        item = _square_item(box, r, c, covered, hints.get((r, c), ()), artwork)
        if item:
            items.append(item)
            occupied += 9 - covered
            missing.difference_update(cells)
    items.sort(key=lambda i: (i['row'], i['col']))
    return board | dict(items=items, item_count=len(items), occupied_cells=occupied,
                        uncertain_cells=[list(x) for x in sorted(missing)],
                        item_count_by_quality=dict(Counter(it['quality'] or 'unknown' for it in items)))


def read_settlement_board(box: MatLike) -> dict[str, Any]:
    hsv = cv2.cvtColor(box, cv2.COLOR_RGB2HSV)
    value = hsv[:, :, 2]
    dark = value < 72
    filled = set()
    shadowed = set()
    for row in range(ROWS):
        for col in range(COLS):
            cell = value[cell_edge(row) + 6:cell_edge(row + 1) - 6, cell_edge(col) + 6:cell_edge(col + 1) - 6]
            ratio = (cell >= 53).mean()
            if ratio >= 0.45:
                filled.add((row, col))
            elif ratio >= .30:
                shadowed.add((row, col))

    pending = filled.copy()
    items = []
    uncertain = []
    interrupted = []
    while pending:
        start = min(pending)
        pending.remove(start)
        group = {start}
        stack = [start]
        while stack:
            row, col = stack.pop()
            for r, c in ((row - 1, col), (row + 1, col), (row, col - 1), (row, col + 1)):
                if (r, c) in pending and not has_divider(dark, min(r, row), min(c, col), r == row):
                    group.add((r, c))
                    pending.remove((r, c))
                    stack.append((r, c))

        top, bottom = min(r for r, _ in group), max(r for r, _ in group)
        left, right = min(c for _, c in group), max(c for _, c in group)
        width, height = right - left + 1, bottom - top + 1
        if (len(group) != width * height
                or any(has_divider(dark, r, c, True) for r, c in group if c < right)
                or any(has_divider(dark, r, c, False) for r, c in group if r < bottom)):
            uncertain.extend([r + 1, c + 1] for r, c in sorted(group))
            if width == height == 3 and len(group) >= 7:
                square = {(y, x) for y in range(top, bottom+1) for x in range(left, right+1)}
                if square - group <= shadowed and _closed_square(dark, top, left):
                    interrupted.append([top + 1, left + 1, len(group)])
            continue
        x1, x2, y1, y2 = cell_edge(left), cell_edge(right + 1), cell_edge(top), cell_edge(bottom + 1)
        items.append({'row': top + 1, 'col': left + 1, 'width': width, 'height': height, 'cells': width * height,
                      'quality': read_quality(hsv[y1:y2, x1:x2]), 'category': None,
                      'name': None, 'value': None, 'image_rect': [x1, y1, x2, y2]})

    return {'rows': ROWS, 'columns': COLS, 'occupied_cells': len(filled), 'item_count': len(items),
            'item_count_by_quality': dict(Counter(item['quality'] or 'unknown' for item in items)),
            'uncertain_cells': uncertain, 'items': items,
            **({'interrupted_squares': interrupted} if interrupted else {})}
