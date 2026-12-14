from __future__ import annotations

from pathlib import Path
from typing import Any

import cv2
import numpy as np
from cv2.typing import MatLike

from .board import bounds
from .catalog_valuation import catalog_items
from .item_embedder import EmbeddingMatch, OnnxItemEmbedder, load_item_embedder
from .reader import normalized_frame
from .settlement_atlas import GRADES, MIN_SIMILARITY, check_consensus, icon_hash, nearest
from .weapon_marks import VARIANT_IDS, resolve_weapon_crop


def artwork(frame: MatLike, item: dict[str, Any]) -> MatLike | None:
    """提取实物彩色图案，排除只有底色和白色品类标记的轮廓。"""
    x1, y1, x2, y2 = bounds(item['row'], item['col'], item['height'], item['width'])
    image = frame[y1 + 11:y2 - 11, x1 + 11:x2 - 11]
    hsv = cv2.cvtColor(image, cv2.COLOR_RGB2HSV)
    background = int(np.median(hsv[:6, :6, 0]))
    difference = np.abs(hsv[:, :, 0].astype(np.int16) - background)
    mask = (np.minimum(difference, 180 - difference) > 8) & (hsv[:, :, 1] > 80) & (hsv[:, :, 2] > 85)
    if mask.mean() < 0.08:
        return None
    return cv2.resize(np.where(mask[:, :, None], image, 0), (32, 32), interpolation=cv2.INTER_AREA)


def compatible(item: dict[str, Any], entry: dict[str, Any]) -> bool:
    return (item['quality'] == entry['quality'] and item.get('category') in (None, entry['category'])
            and sorted((item['width'], item['height'])) == sorted((entry['width'], entry['height'])))


class ItemArtworkIndex:
    def __init__(self, directory: Path, *, ml_dir: Path | None = None) -> None:
        self.directory = directory
        self.entries = {item['id']: item for item in catalog_items()}
        self.templates: dict[int, MatLike] = {}
        self.embedder: OnnxItemEmbedder | None = load_item_embedder(ml_dir)
        for path in directory.glob('*.png'):
            if not path.stem.isdigit() or (item_id := int(path.stem)) not in self.entries:
                continue
            try:
                template = cv2.imdecode(np.frombuffer(path.read_bytes(), dtype=np.uint8), cv2.IMREAD_COLOR)
            except OSError:
                continue
            if template is not None and template.shape == (32, 32, 3):
                self.templates[item_id] = template

    def learn(self, frame: MatLike, item: dict[str, Any], detail: dict[str, Any]) -> None:
        if len(detail['prices']) != 1:
            return
        candidates = [entry for entry in self.entries.values()
                      if entry['value'] == detail['prices'][0] and entry['category'] == detail['category']
                      and compatible(item, entry)]
        if len(candidates) != 1 or (item_id := candidates[0]['id']) in self.templates:
            return
        template = artwork(normalized_frame(frame), item)
        if template is None:
            return
        self.templates[item_id] = template
        ok, encoded = cv2.imencode('.png', template)
        if ok:
            try:
                self.directory.mkdir(parents=True, exist_ok=True)
                (self.directory / f'{item_id}.png').write_bytes(encoded.tobytes())
            except OSError:
                return

    def identify(self, frame: MatLike, board: dict[str, Any]) -> None:
        if not self.templates and self.embedder is None:
            return
        normalized = normalized_frame(frame)
        for item in board.get('items', []):
            if item['kind'] != 'outline' or not item.get('quality'):
                continue
            existing = item.get('detail_prices')
            if isinstance(existing, list) and len(existing) == 1:
                continue
            sample = artwork(normalized, item)
            if sample is None:
                continue
            if self.templates:
                candidates = [(item_id, template) for item_id, template in self.templates.items()
                              if compatible(item, self.entries[item_id])]
                if candidates:
                    scores = sorted(((float(cv2.matchTemplate(sample, template, cv2.TM_CCOEFF_NORMED)[0, 0]), item_id)
                                     for item_id, template in candidates), reverse=True)
                    score, item_id = scores[0]
                    if score >= 0.96 and (len(scores) == 1 or score - scores[1][0] >= 0.06):
                        entry = self.entries[item_id]
                        item['visual_match'] = {'source': 'learned_template', 'catalog_id': item_id,
                                                'name': entry['name'], 'category': entry['category'],
                                                'price': entry['value'], 'similarity': round(score, 4)}
                        continue
            # 仅在未检测到白字品类图标（确认为实物图案）时启用 ONNX 嵌入识别，避免误识未揭示轮廓。
            if self.embedder is not None and item.get('category') is None:
                matched = self.embedder.match_board_item(normalized, item)
                candidate = self.visual_candidate(item, matched)
                if candidate:
                    item['visual_match'] = candidate

    def visual_candidate(self, item: dict[str, Any], matched: EmbeddingMatch | None) -> dict[str, Any] | None:
        if matched is None or matched.margin < 0.25 or matched.quality != item.get('quality'):
            return None
        entries = [entry for entry in self.entries.values() if entry['category'] == matched.category
                   and entry['value'] == matched.price and compatible(item, entry)]
        if not entries:
            return None
        return {'source': 'visual_embedding', 'category': matched.category, 'price': matched.price,
                'catalog_id': entries[0]['id'] if len(entries) == 1 else None,
                'name': entries[0]['name'] if len(entries) == 1 else None,
                'candidates': len(entries), 'similarity': round(matched.similarity, 4),
                'margin': round(matched.margin, 4)}

    def annotate_settlement(self, box: MatLike, items: list[dict[str, Any]], *,
                            previous_box: MatLike | None = None, previous_items: list[dict[str, Any]] | None = None) -> None:
        if self.embedder is None:
            return
        prior = {tuple(i['image_rect']):i.get('quality') for i in previous_items or []}
        for item in items:
            x1, y1, x2, y2 = item['image_rect']
            crop = box[y1 + 2:y2 - 2, x1 + 2:x2 - 2]
            candidate = self._settlement_match(crop,item,box[y1:y2,x1:x2])
            if not candidate:
                continue
            quality = item['quality']
            if quality in {'S','Z'} and previous_box is not None:
                previous = previous_box[y1 + 2:y2 - 2, x1 + 2:x2 - 2]
                if quality == 'Z' or self._moving_art(crop,previous):
                    old = (self._settlement_match(previous,item,previous_box[y1:y2,x1:x2])
                           if prior.get((x1,y1,x2,y2)) == quality else None)
                    if not old or (old['price'],old['category'],old.get('catalog_id')) != (candidate['price'],candidate['category'],candidate.get('catalog_id')):
                        continue
                    candidate['multi_frame'] = True
            item['visual_match'] = candidate

    @staticmethod
    def _moving_art(crop,previous) -> bool:
        if crop.shape != previous.shape or not crop.size:
            return True
        small, old = (cv2.resize(image,(24,24),interpolation=cv2.INTER_AREA) for image in (crop,previous))
        return float((np.max(cv2.absdiff(small,old),axis=2)>22).mean()) >= .10

    def _settlement_match(self,crop,item,full_tile):
        if not crop.size:
            return None
        if item['quality']=='S' and sorted((item['width'],item['height']))==[2,3] and item.get('category') in (None,'战术装备'):
            # Similar casings confuse the embedding model even at high confidence.
            # Require a sprite-mark check for candidates in this family.
            needs_mark_check = True
        else:
            needs_mark_check = False
        match = self.embedder.match_crop(crop, item['quality'], item['width'], item['height'],
                                        category=item.get('category'), min_margin=0)
        candidate = self.visual_candidate(item, match)
        if needs_mark_check and match is not None and match.category=='战术装备':
            mark = resolve_weapon_crop(full_tile)
            if not mark:
                return None
            item_id,error,gap = mark
            entry = self.entries.get(item_id)
            if item_id not in VARIANT_IDS or not entry or not compatible(item,entry):
                return None
            return dict(source='atlas_variant',category=entry['category'],price=entry['value'],name=entry['name'],
                        catalog_id=item_id,candidates=1,template_error=round(error,4),template_gap=round(gap,4))
        if candidate is None and match is not None and min(crop.shape[:2]) >= 24:
            for inset in (4, 2):
                trimmed = self.embedder.match_crop(crop[inset:-inset, inset:-inset], item['quality'],
                                                   item['width'], item['height'], category=item.get('category'))
                if trimmed and (trimmed.category, trimmed.price) == (match.category, match.price):
                    candidate = self.visual_candidate(item, trimmed)
                    if candidate is not None:
                        break
        if (candidate is None and match is None and item['quality'] in {'A', 'B'}
                and item.get('category_source') == 'in_game_clues'
                and item.get('category')
                and min(item['width'], item['height']) == 1 and min(crop.shape[:2]) >= 28):
            # 窄图容易带上外框。两个内缩量须分别通过相似度和区分度检查，
            # 还须指向同一件有独立品类证据的藏品，不用箱值差额选候选。
            views = [self.embedder.match_crop(crop[i:-i, i:-i], item['quality'], item['width'],
                                              item['height'], category=item['category'],
                                              min_similarity=.86, min_margin=.30) for i in (1, 2)]
            if (all(views) and views[0].price == views[1].price
                    and all(v.category == item['category'] and v.quality == item['quality']
                            and v.similarity >= .86 and v.margin >= .30 for v in views)):
                agreed = self.visual_candidate(item, min(views, key=lambda m: m.similarity))
                if agreed and agreed['catalog_id'] is not None:
                    candidate = agreed | {'insets': [3, 4]}
        if (candidate is None and match is None and item['quality'] == 'C'
                and item.get('category_source') == 'in_game_clues' and min(crop.shape[:2]) >= 28):
            # A narrow tile can lose enough similarity to fail before inset retry.
            # Require two crop views to agree within the independently read category.
            trimmed = self.embedder.match_crop(crop[4:-4, 4:-4], item['quality'], item['width'], item['height'],
                                               category=item['category'], min_margin=.35)
            if trimmed is not None:
                corroborated = self.embedder.match_crop(crop[2:-2, 2:-2], item['quality'], item['width'], item['height'],
                                                        category=item['category'], min_similarity=.83, min_margin=.35)
                if corroborated and (trimmed.category, trimmed.price) == (corroborated.category, corroborated.price):
                    candidate = self.visual_candidate(item, trimmed)
        if (candidate is None and item['quality'] in GRADES and match is not None
                and match.similarity >= MIN_SIMILARITY and min(full_tile.shape[:2]) >= 40):
            candidate = self._atlas_consensus(full_tile, item, match)
        return candidate

    def _atlas_consensus(self, tile, item, first):
        """Resolve low-margin identities only if both unconstrained views agree on the price."""
        mark = icon_hash(tile)
        result = nearest(mark, item)
        if result is None:
            return None
        entry, distance, gap = result
        if gap is None or first.price != entry['value']:
            return None
        views = []
        for inset in (2, 4):
            match = first if inset == 2 and not item.get('category') else self.embedder.match_crop(
                tile[inset:-inset, inset:-inset], item['quality'], item['width'], item['height'],
                min_similarity=MIN_SIMILARITY, min_margin=0)
            if not match or match.price != entry['value']:
                return None
            views.append(dict(inset=inset, category=match.category, price=match.price, quality=match.quality,
                              similarity=match.similarity, margin=match.margin))
        answer = dict(source='atlas_consensus', catalog_id=entry['id'], name=entry['name'],
                      category=entry['category'], price=entry['value'], candidates=1,
                      icon_hash=f'{mark:064x}', hash_distance=distance, hash_gap=gap, views=views)
        return answer if check_consensus(item, answer) else None
