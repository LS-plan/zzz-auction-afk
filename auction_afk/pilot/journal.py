from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import cv2
from cv2.typing import MatLike

from .accounting import SettlementAudit
from .item_artwork import ItemArtworkIndex
from .automation import settlement_revealed
from .reader import VENUES, normalized_frame
from .settlement_board import BOX_RECT, crop_box, read_settlement_board, restore_outlines
from .venue_samples import reconciled_board_items


class MatchJournal:
    def __init__(self, root: Path, artwork: ItemArtworkIndex | None = None) -> None:
        self.root = root
        self.artwork = artwork
        self.directory: Path | None = None
        self.match_id: str | None = None
        self.index = 0
        self.category_hints: dict[tuple[int, int], set[tuple[str, str | None, int | None, int | None]]] = {}
        self.last_reference: dict[str, Any] | None = None
        self.last_independent: dict[str, Any] | None = None
        self.previous_answer: tuple[dict[str, Any], dict[str, Any]] | None = None
        self.previous_box: MatLike | None = None
        self.saved_answer_score: tuple[int, int, int, int, int, int, int] | None = None
        self.verified_at: str | None = None
        self.retry_partial_items = False
        self.audit: SettlementAudit | None = None
        self.saved_audit: dict[str, Any] | None = None
        self.opening_wallet_match: str | None = None
        self.previous_opening_wallet: int | None = None

    def recent_hammer_prices(self) -> dict[str, int]:
        prices: dict[str, list[int]] = {venue: [] for venue in VENUES}
        for folder in sorted(self.root.iterdir(), reverse=True)[:60] if self.root.is_dir() else ():
            try:
                answer = json.loads((folder / 'box-answer.json').read_bytes())
                venue = answer.get('venue')
                if venue not in prices or len(prices[venue]) == 5 or answer.get('settlement_status') != 'verified':
                    continue
                audit = json.loads((folder / 'settlement-audit.json').read_bytes())
                hammer = audit.get('hammer_price')
                settlement = answer['settlement']
                if (audit.get('match_id') == answer.get('match_id') and not audit.get('conflicts')
                        and audit.get('box_value') == settlement.get('box_value')
                        and type(hammer) is int and 0 < hammer <= settlement['winner_total_cost']):
                    prices[venue].append(hammer)
            except (OSError, TypeError, ValueError, KeyError):
                continue
            if all(len(values) == 5 for values in prices.values()):
                break
        return {venue: (sum(values) + len(values) - 1) // len(values) for venue, values in prices.items() if len(values) >= 2}

    def needs_opening_wallet(self, snapshot: dict) -> bool:
        return (snapshot.get('phase') == 'CLUE_PURCHASE' and snapshot.get('round') == 1
                and not snapshot.get('panel') and self.opening_wallet_match != snapshot['match_id'])

    def observe(self, snapshot: dict[str, Any], frame: MatLike | None, force: bool = False) -> None:
        phase = snapshot['phase']
        # 取消匹配不算完成，但同一次匹配的流程在开局之前也可回放。
        if not force and phase in {'AUCTION_HUB', 'LOBBY', 'UNCERTAIN'} and self.match_id != snapshot['match_id']:
            self.directory = None
            self.match_id = None
            return
        self._directory_for(snapshot['match_id'])
        reference = snapshot.get('ui_reference') or {}
        if type(reference.get('low')) is int and type(reference.get('high')) is int:
            self.last_reference = reference
        if independent := snapshot.get('independent_valuation'):
            self.last_independent = independent
        for item in (snapshot.get('board') or {}).get('items', []):
            if item.get('category') and item.get('kind') in {'outline', 'anchor'}:
                key = (item['row'], item['col'])
                self.category_hints.setdefault(key, set()).add((item['category'], item.get('quality'),
                                                                 item.get('width'), item.get('height')))
        image_name = None
        if frame is not None:
            image_name = f'{self.index:04d}.webp'
            safe = frame.copy()
            safe[-29:, -176:] = 0  # 避免将游戏 UID 保存在回放图片中。
            ok, img = cv2.imencode('.webp', cv2.cvtColor(safe, cv2.COLOR_RGB2BGR), [cv2.IMWRITE_WEBP_QUALITY, 78])
            if ok:
                assert self.directory is not None
                (self.directory / image_name).write_bytes(img.tobytes())
            else:
                image_name = None
        self.write('observation', {'snapshot': snapshot, 'image': image_name})
        balance = snapshot.get('balance')
        if (self.needs_opening_wallet(snapshot) and image_name and snapshot.get('venue_confirmed') is True
                and snapshot.get('venue_conflict') is False and type(snapshot.get('ui_spent')) is int
                and snapshot['ui_spent'] == 0 and type(balance) is int and balance >= 0):
            if self.previous_opening_wallet == balance:
                self.opening_wallet_match = snapshot['match_id']
            self.previous_opening_wallet = balance
        else:
            self.previous_opening_wallet = None

    def record_box_answer(self, snapshot: dict[str, Any], frame: MatLike | None) -> dict[str, Any] | None:
        # 观察模式也会走这里，并且保存发生在自动点击「下一步」之前。
        if self.audit is None or self.audit.match_id != snapshot['match_id']:
            self.audit = SettlementAudit(snapshot['match_id'])
            self.saved_audit = None
        self.audit.observe(snapshot if frame is not None else {'phase': 'UNCERTAIN'})
        if snapshot['phase'] != 'SETTLEMENT' or frame is None:
            self.previous_answer = None
            self.previous_box = None
            return None
        self._directory_for(snapshot['match_id'])
        assert self.directory is not None
        audit = self.audit.report()
        if self.saved_audit != audit:
            target = self.directory / 'settlement-audit.json'
            tmp = target.with_suffix('.json.tmp')
            tmp.write_text(json.dumps(audit, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
            tmp.replace(target)
            self.saved_audit = audit
        # A later frame may look more stable while losing an icon. Keep the first
        # fully reconciled board and its image. Payment evidence above still updates.
        previous_score = self.saved_answer_score
        if previous_score and previous_score[1]:
            return None
        frame = normalized_frame(frame)
        box = crop_box(frame)
        board = read_settlement_board(box)
        settlement = snapshot.get('settlement') or {}
        previous_board, previous_settlement = self.previous_answer or ({}, {})
        previous_box, self.previous_box = self.previous_box, box.copy()

        fields = ('box_value', 'winner_total_cost', 'winner_net')
        actual, cost, winner_net = (settlement.get(key) for key in fields)
        amounts_checked = (all(type(settlement.get(key)) is int and settlement[key] == previous_settlement.get(key)
                               for key in fields)
                           and actual - cost == winner_net)
        amounts_complete = ((amounts_checked or settlement.get('sold') is False)
                            and settlement == previous_settlement and settlement_revealed(settlement))
        if amounts_complete:
            board = restore_outlines(box, board, self.category_hints, self.artwork)
        self.previous_answer = (board, settlement)
        board_stable = bool(board['items'] and board == previous_board)
        status = 2 if amounts_complete else int(amounts_checked)
        geometry = (board['occupied_cells'], -len(board['uncertain_cells']),
                    -board['item_count_by_quality'].get('unknown', 0), int(board_stable))
        if previous_score and (status, *geometry) <= (previous_score[0], *previous_score[3:]):
            # One more view of a stationary board can resolve an animated or obscured icon.
            if not (amounts_complete and self.retry_partial_items):
                return None
            self.retry_partial_items = False

        items = [self._add_category(item) for item in board['items']]
        if amounts_complete and self.artwork is not None:
            self.artwork.annotate_settlement(box, items,previous_box=previous_box,
                                             previous_items=previous_board.get('items'))
        board_summary = board | {'items': items, 'stable': board_stable,
                                 'item_count_by_category': dict(Counter(item['category'] or 'unknown' for item in items))}
        exact = amounts_complete and bool(reconciled_board_items(board_summary, actual))
        score = (status, int(exact), sum(bool(i.get('visual_match')) for i in items), *geometry)
        if previous_score and score <= previous_score:
            return None
        first_verified = amounts_complete and (not previous_score or previous_score[0] < 2)
        captured_at = self.verified_at or datetime.now(timezone.utc).isoformat(timespec='milliseconds')
        answer = {
            'schema_version': 1, 'match_id': snapshot['match_id'],
            'captured_at': captured_at,
            'venue': snapshot.get('venue'), 'character': snapshot.get('character'),
            'round': snapshot.get('round'), 'early_final': snapshot.get('early_final'),
            'reference_estimate': self.last_reference,
            'independent_estimate': self.last_independent, 'valuation_source': snapshot.get('valuation_source'),
            'settlement_status': 'verified' if amounts_complete else 'partial' if amounts_checked else 'pending',
            'personal_settlement_audit_file': 'settlement-audit.json',
            'settlement': {
                'box_value': actual if amounts_checked else None,
                'winner_total_cost': cost if amounts_checked else None,
                'winner_net': winner_net if amounts_checked else None,
                'personal_net': settlement.get('personal_net') if amounts_complete else None,
                'won': settlement.get('won') if amounts_complete else None,
                'other_net_by_seat': settlement.get('other_net_by_seat', {}) if amounts_complete else {},
            },
            'images': {'settlement': 'settlement.webp', 'box': 'box.png', 'box_rect': BOX_RECT},
            'board': board_summary,
        }
        safe = frame.copy()
        safe[-29:, -176:] = 0
        self._write_answer_image('settlement.webp', safe, [cv2.IMWRITE_WEBP_QUALITY, 90])
        self._write_answer_image('box.png', box, [])
        target = self.directory / 'box-answer.json'
        tmp = target.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(answer, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        tmp.replace(target)
        if first_verified:
            self.verified_at = captured_at
            self.retry_partial_items = not exact
        self.saved_answer_score = score
        self.write('box_answer_saved', {'file': target.name, 'settlement_status': answer['settlement_status'],
                                        'box_value': answer['settlement']['box_value'], 'item_count': len(items)})
        return answer if not previous_score or status > previous_score[0] or exact else None

    def _add_category(self, item: dict[str, Any]) -> dict[str, Any]:
        hints = self.category_hints.get((item['row'], item['col']), set())
        categories = {category for category, quality, width, height in hints
                      if (quality is None or item['quality'] == quality)
                      and (width is None or item['width'] == width)
                      and (height is None or item['height'] == height)}
        if len(categories) == 1:
            return item | {'category': next(iter(categories)), 'category_source': 'in_game_clues'}
        return item | {'category_source': None}

    def _write_answer_image(self, name: str, rgb: MatLike, options: list[int]) -> None:
        assert self.directory is not None
        target = self.directory / name
        ok, data = cv2.imencode(target.suffix, cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR), options)
        if not ok:
            raise OSError(f'无法编码 {name}')
        tmp = target.with_suffix(target.suffix + '.tmp')
        tmp.write_bytes(data.tobytes())
        tmp.replace(target)

    def _directory_for(self, match_id: str) -> None:
        if self.match_id == match_id:
            return
        self.match_id = match_id
        self.previous_opening_wallet = None
        self.opening_wallet_match = None
        timestamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
        self.directory = self.root / f'{timestamp}-{match_id}'
        self.directory.mkdir(parents=True, exist_ok=True)
        self.index = 0
        self.category_hints.clear()
        self.last_reference = None
        self.last_independent = None
        self.previous_answer = None
        self.previous_box = None
        self.saved_answer_score = None
        self.verified_at = None
        self.retry_partial_items = False

    def write(self, event: str, data: dict[str, Any]) -> None:
        if self.directory is None:
            return
        line = {'index': self.index, 'time': datetime.now(timezone.utc).isoformat(timespec='milliseconds'),
                'event': event, **data}
        with (self.directory / 'events.jsonl').open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(line, ensure_ascii=False, separators=(',', ':')) + '\n')
        self.index += 1
