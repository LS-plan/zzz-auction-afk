"""Secondary check for ambiguous ordinary settlement icons. Never use a box total."""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np


ATLAS_PATH = Path(__file__).with_name('assets') / 'ml' / 'settlement-hashes.json'
GRADES = ('C', 'B', 'A')
MAX_DISTANCE = 52
MIN_SEPARATION = 40
MIN_SIMILARITY = .85


def icon_hash(tile: np.ndarray) -> int:
    """256 low-frequency bits of the centred square, discarding frame and gradient."""
    height, width = tile.shape[:2]
    size = min(height, width)
    y, x = (height - size) // 2, (width - size) // 2
    border = max(1, round(.045 * size))
    inner = tile[y+border:y+size-border, x+border:x+size-border]
    resized = cv2.resize(inner, (32, 32), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(resized, cv2.COLOR_RGB2GRAY).astype(np.float32)
    coeffs = cv2.dct(gray)[:16, :16].ravel()
    coeffs[[0, 1, 16]] = 0
    return int.from_bytes(np.packbits(coeffs > np.median(coeffs)).tobytes(), 'big')


@lru_cache(maxsize=1)
def _gallery():
    from .catalog_valuation import catalog_items

    # Compare against the entire quality/size group before applying any clue.
    entries = {e['id']: e for e in catalog_items() if e['quality'] in GRADES}
    groups = {}
    try:
        data = json.loads(ATLAS_PATH.read_text(encoding='ascii'))
        if set(data) != {str(k) for k in entries}:
            return {}
        for key, entry in entries.items():
            marks = data[str(key)]
            if (not isinstance(marks, list) or len(marks) != 4
                    or any(not isinstance(h, str) or len(h) != 64 or f'{int(h, 16):064x}' != h for h in marks)):
                return {}
            group = (entry['quality'], *entry['size'])
            groups.setdefault(group, []).append((entry, tuple(int(h, 16) for h in marks)))
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    return groups


def nearest(mark: int, item: dict):
    """Return a unique icon or abstain. A singleton still needs an absolute match."""
    width, height = item.get('width'), item.get('height')
    if type(width) is not int or type(height) is not int or item.get('quality') not in GRADES:
        return None
    group = _gallery().get((item['quality'], *sorted((width, height))), ())
    if not group:
        return None
    ranked = sorted(((min((mark ^ v).bit_count() for v in marks), entry) for entry, marks in group),
                    key=lambda pair: pair[0])
    distance, entry = ranked[0]
    gap = ranked[1][0] - distance if len(ranked) > 1 else None
    if (distance > MAX_DISTANCE or (gap is not None and gap < MIN_SEPARATION)
            or item.get('category') not in (None, entry['category'])):
        return None
    return entry, distance, gap


def check_consensus(item: dict, match: dict) -> bool:
    """Recheck the stored fingerprint and both independent crop results before learning."""
    fingerprint, views = match.get('icon_hash'), match.get('views')
    if (not isinstance(fingerprint, str) or len(fingerprint) != 64
            or any(c not in '0123456789abcdef' for c in fingerprint)
            or not isinstance(views, list) or len(views) != 2):
        return False
    result = nearest(int(fingerprint, 16), item)
    if not result:
        return False
    entry, distance, gap = result
    if (match.get('catalog_id') != entry['id'] or match.get('price') != entry['value']
            or match.get('category') != entry['category'] or item.get('cells') != entry['cells']
            or match.get('hash_distance') != distance or match.get('hash_gap') != gap or gap is None):
        return False
    for inset, view in zip((2, 4), views):
        if (not isinstance(view, dict) or view.get('inset') != inset or view.get('price') != entry['value']
                or view.get('quality') != entry['quality']
                or type(view.get('similarity')) not in (float, int) or not MIN_SIMILARITY <= view['similarity'] <= 1
                or type(view.get('margin')) not in (float, int) or not 0 <= view['margin'] <= 1
                or not view.get('category')
                or (view['category'] != entry['category'] and view['margin'] >= .20)):
            return False
    return True
