from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import cv2
from cv2.typing import MatLike

from .accounting import SettlementAudit
from .automation import settlement_revealed
from .reader import VENUES


class MatchJournal:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.directory: Path | None = None
        self.match_id: str | None = None
        self.previous_answer = None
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
        settled = snapshot.get('settlement') or {}
        previous, self.previous_answer = self.previous_answer, settled
        if (settled != previous or not settlement_revealed(settled) or audit['conflicts']
                or not snapshot.get('venue_confirmed') or snapshot.get('venue_conflict')):
            return None
        answer = dict(match_id=self.match_id, venue=snapshot['venue'], settlement=settled,
                      settlement_status=audit['status'])
        target = self.directory / 'box-answer.json'
        if not target.exists():
            target.write_text(json.dumps(answer, ensure_ascii=False), encoding='utf-8')
        return answer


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
        self.previous_answer = None

    def write(self, event: str, data: dict[str, Any]) -> None:
        if self.directory is None:
            return
        line = {'index': self.index, 'time': datetime.now(timezone.utc).isoformat(timespec='milliseconds'),
                'event': event, **data}
        with (self.directory / 'events.jsonl').open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(line, ensure_ascii=False, separators=(',', ':')) + '\n')
        self.index += 1
