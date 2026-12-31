from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np
from cv2.typing import MatLike


@lru_cache(maxsize=2)
def templates(path: Path) -> dict[str, MatLike]:
    # imdecode 支持包含中文的 Windows 安装目录。
    return {p.stem: cv2.imdecode(np.frombuffer(p.read_bytes(), dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
            for p in sorted(path.glob('*.png'))}


def table_icon(rgb: MatLike) -> MatLike | None:
    """表格行首图标使用白色剪影，归一化到紧包围框。"""
    binary = np.where(rgb.min(axis=2) > 195, 255, 0).astype(np.uint8)
    points = cv2.findNonZero(binary)
    if points is None or len(points) < 130:
        return None
    x, y, w, h = cv2.boundingRect(points)
    return cv2.resize(binary[y:y + h, x:x + w], (40, 40), interpolation=cv2.INTER_NEAREST)


DETAIL_CLOSE = (1794, 98)
DETAIL_TITLE = (1112, 70, 1460, 133)


def detail_close_visible(frame: MatLike) -> bool:
    red, green, blue = frame[80:114, 1754:1832].transpose(2, 0, 1)
    return np.count_nonzero((red > 170) & (green < 100) & (blue < 65)) > 300
