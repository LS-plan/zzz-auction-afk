from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal, ROUND_HALF_UP
import re
from typing import Any

import cv2
import numpy as np
from cv2.typing import MatLike

from .board import observe


DETAIL_CLOSE = (1794, 98)
DETAIL_TITLE = (1112, 70, 1460, 133)


def detail_close_visible(frame: MatLike) -> bool:
    red, green, blue = frame[80:114, 1754:1832].transpose(2, 0, 1)
    return np.count_nonzero((red > 170) & (green < 100) & (blue < 65)) > 300


def read_candidates(frame: MatLike, line: Callable[[tuple[int, int, int, int]], str],
                    amount: Callable[[str], int | None], categories: tuple[str, ...]) -> dict[str, Any] | None:
    """读取完整的一屏候选，使用缩略占格和页脚均价交叉核对。"""
    footer = line((1210, 890, 1740, 951)).replace(' ', '').replace('：', ':')
    match = re.fullmatch(r'所有藏品平均价值:((?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]{1,2})?)', footer.replace('，', ','))
    if match is None:
        return None
    average = Decimal(match[1].replace(',', ''))
    # 滑条未覆盖大部分轨道时，不能确认屏外是否还有候选。
    thumb = frame[233:804, 1792:1796].min(axis=(1, 2))
    if np.count_nonzero(thumb > 85) < len(thumb) * 0.95:
        return None

    prices = []
    signature = None
    seen_empty = False
    for index in range(6):
        x, y = index % 2 * 321, index // 2 * 195
        coin = frame[334 + y:357 + y, 1275 + x:1295 + x].astype(np.int16)
        has_price = np.count_nonzero((coin[:, :, 2] - coin[:, :, 0] > 18) & (coin[:, :, 2] > 100)) > 25
        if not has_price:
            if frame[230 + y, 1379 + x].min() > 150:
                return None
            seen_empty = True
            continue
        if seen_empty:
            return None
        price = amount(line((1298 + x, 327 + y, 1439 + x, 367 + y)))
        if price is None or price <= 0:
            return None
        occupied = frame[230 + y:285 + y:11, 1379 + x:1434 + x:11].min(axis=2) > 150
        height, width = np.count_nonzero(occupied.any(axis=1)), np.count_nonzero(occupied.any(axis=0))
        if not height or not width or not occupied[:height, :width].all() or occupied.sum() != height * width:
            return None
        text = line((1165 + x, 215 + y, 1325 + x, 257 + y)).replace(' ', '')
        category = '日用服饰' if text == '服饰日用' else text
        if category not in categories:
            return None
        icon = cv2.cvtColor(frame[272 + y:373 + y, 1154 + x:1257 + x], cv2.COLOR_RGB2HSV)
        quality, _ = observe(icon, (0, 0, icon.shape[1], icon.shape[0]))
        if quality in (None, 'gray'):
            return None
        current = (category, tuple(sorted((int(width), int(height)))), quality)
        if signature is not None and signature != current:
            return None
        signature = current
        prices.append(price)
    if signature is None or not prices:
        return None
    precision = Decimal(1).scaleb(average.as_tuple().exponent)
    if (Decimal(sum(prices)) / len(prices)).quantize(precision, rounding=ROUND_HALF_UP) != average:
        return None
    category, size, quality = signature
    return {'category': category, 'size': list(size), 'quality': quality, 'prices': sorted(prices)}


def item_key(item: dict[str, Any]) -> tuple[int, int, int, int, str]:
    return (item['row'], item['col'], item['width'], item['height'], item['quality'])


def resolve_item(board: dict[str, Any], detail: dict[str, Any],
                 target: tuple[int, int, int, int, str] | None) -> dict[str, Any] | None:
    candidates = [
        item for item in board.get('items', [])
        if item['kind'] == 'outline'
        and sorted((item['width'], item['height'])) == detail['size']
        and (detail['quality'] is None or detail['quality'] == item['quality'])
        and item['category'] in (None, detail['category'])
        and (target is None or item_key(item) == target)
    ]
    return candidates[0] if len(candidates) == 1 else None
