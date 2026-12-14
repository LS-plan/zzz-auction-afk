"""Distinguish the three near-identical high-grade weapon cases by their official artwork."""
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np


VARIANT_IDS = (4325401, 4325407, 4325410)
ASSET_PATH = Path(__file__).with_name("assets") / "ml" / "weapon-marks.npz"
MAX_ERROR = 0.30
MIN_GAP = 0.055


@lru_cache(maxsize=8)
def templates(short_side):
    bank = {}
    try:
        with np.load(ASSET_PATH, allow_pickle=False) as asset:
            for item_id in VARIANT_IDS:
                art = asset[str(item_id)]
                if art.ndim != 3 or art.shape[2] != 4:
                    return {}
                views = [art] + [cv2.rotate(art, turn) for turn in
                                 (cv2.ROTATE_90_CLOCKWISE, cv2.ROTATE_180, cv2.ROTATE_90_COUNTERCLOCKWISE)]
                bank[item_id] = []
                for view in views:
                    for longest in range(round(short_side*.44),round(short_side*.87)+1,3):
                        ratio = longest/max(view.shape[:2])
                        dims = (round(view.shape[1]*ratio), round(view.shape[0]*ratio))
                        resized = cv2.resize(view,dims,interpolation=cv2.INTER_AREA)
                        alpha = (resized[:,:,3] > 235).astype(np.uint8)
                        if alpha.any():
                            bank[item_id].append((np.ascontiguousarray(resized[:,:,:3]), alpha))
    except (OSError, KeyError, ValueError):
        return {}
    return bank


def resolve_weapon_crop(rgb):
    if rgb.size == 0 or min(rgb.shape[:2]) < 30:
        return None
    return _resolve(rgb.shape, rgb.tobytes())


@lru_cache(maxsize=48)
def _resolve(shape, data):
    rgb = np.frombuffer(data,np.uint8).reshape(shape)
    bank = templates(min(rgb.shape[:2]))
    if not bank or not all(bank.values()):
        return None
    scores = []
    for item_id, views in bank.items():
        best = 2.0
        for view, mask in views:
            result = cv2.matchTemplate(rgb,view,cv2.TM_SQDIFF_NORMED,mask=mask)
            valid = result[np.isfinite(result)]
            if valid.size:
                best = min(best,float(valid.min()))
        scores.append((best,item_id))
    scores.sort()
    (error,item_id),(next_error,_) = scores[:2]
    gap = next_error-error
    if error <= MAX_ERROR and gap >= MIN_GAP:
        return item_id,error,gap
    return None
