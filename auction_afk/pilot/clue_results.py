from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import numpy as np
import cv2
from cv2.typing import MatLike


CARD_OFFSETS = (0, 216, 433)
EN_TEXT = {
    '第 {round} 回合未拍得线索': 'Round {round} · No clue won',
    '第 {round} 回合抢拍阶段未显示获拍线索': 'Round {round} · No won clue shown during early auction',
    '已购买线索': 'Clue purchased',
    '已拍得线索': 'Clue won',
    '第 {slot} 张': 'Card {slot}',
    '原卡位待核对': 'Original card position unknown',
    '线索文字待核对': 'Clue text unknown',
    '价格待核对': 'Price unknown',
    '第 {round} 回合{action}｜{slot}｜{description}｜{price}': 'Round {round} · {action} | {slot} | {description} | {price}',
}


def clue_panel_state(frame: MatLike) -> tuple[list[bool], list[bool]]:
    """读取每个卡位右侧的绿勾和卡面是否留空。"""
    confirmed, empty = [], []
    for offset in CARD_OFFSETS:
        patch = frame[350 + offset:470 + offset, 1686:1810].astype(np.int16)
        red, green, blue = patch.transpose(2, 0, 1)
        mark = (green > 140) & (green - red > 50) & (green - blue > 35)
        rows, columns = np.where(mark)
        confirmed.append(bool(len(rows) >= 1200 and np.ptp(rows) >= 45 and np.ptp(columns) >= 60))
        card = frame[286 + offset:476 + offset, 1171:1631]
        dark = cv2.countNonZero(cv2.inRange(card, (0, 0, 0), (39, 39, 39)))
        empty.append(dark >= 0.985 * card.shape[0] * card.shape[1])
    return confirmed, empty


def clue_text_key(text: str) -> str:
    return re.sub(r'[\s、，,。.!！?？]', '', text)


@dataclass(frozen=True)
class ClueOrder:
    slot: int
    price: int
    spent_before: int | None
    purchases_before: int | None = None

    def expense_matches(self, snapshot: dict[str, Any]) -> bool:
        spent = snapshot.get('ui_spent')
        return type(spent) is int and type(self.spent_before) is int and spent - self.spent_before == self.price


class ClueResultTracker:
    """用同一回合的出卡画面补齐获拍结果中的原卡位和价格。"""

    def __init__(self) -> None:
        self.round_key: tuple[str, int] | None = None
        self.purchase_candidates: dict[int, dict[str, Any]] = {}
        self.auction_slots: dict[str, set[int]] = {}
        self.purchases: set[int] = set()
        self.auction_recorded: bool = False
        self.empty_frames: int = 0
        self.auction_observed: bool = False
        self.buy_orders: dict[int, ClueOrder] = {}
        self.buy_offers: dict[int, ClueOrder] = {}
        self.bid_orders: dict[int, ClueOrder] = {}
        self.leading_order: ClueOrder | None = None

    def sent(self, token: tuple, snapshot: dict[str, Any]) -> None:
        """Called only after the controller reports dispatch. A dispatch alone incurs no recorded expense."""
        if (len(token) < 8 or tuple(token[:2]) != self.round_key
                or self.round_key != (snapshot.get('match_id'), snapshot.get('round'))
                or token[2] != snapshot.get('phase')):
            return
        phase, action, slot, price = token[2:6]
        if slot not in (1, 2, 3) or type(price) is not int or price < 0:
            return
        order = ClueOrder(slot, price, snapshot.get('ui_spent'), token[7])
        if (phase, action) == ('CLUE_PURCHASE', '购买线索'):
            self.buy_orders[slot] = order
        elif (phase, action) == ('CLUE_AUCTION', '竞价线索'):
            self.bid_orders[slot] = order
            self.leading_order = None

    def _observe_leader(self, cards: list[dict[str, Any]]) -> None:
        for card in cards:
            slot, price = card['slot'], card.get('leading_bid')
            order = self.bid_orders.get(slot)
            if card.get('leading_self'):
                self.leading_order = order if order and price == order.price else None
            elif self.leading_order and slot == self.leading_order.slot and (
                    card.get('outbid_self') or type(price) is int and price > self.leading_order.price):
                self.leading_order = None

    def update(self, snapshot: dict[str, Any]) -> list[dict[str, Any]]:
        if snapshot.get('panel') or snapshot.get('round') is None:
            return []
        phase, round_id = snapshot['phase'], snapshot['round']
        if phase not in {'CLUE_PURCHASE', 'CLUE_AUCTION', 'EARLY_STAGE'}:
            return []
        key = (snapshot['match_id'], round_id)
        if self.round_key != key:
            self.round_key = key
            self.purchase_candidates.clear()
            self.auction_slots.clear()
            self.purchases.clear()
            self.auction_recorded = self.auction_observed = False
            self.empty_frames = 0
            self.buy_orders.clear()
            self.buy_offers.clear()
            self.bid_orders.clear()
            self.leading_order = None
        cards = snapshot.get('clue_candidates') or []
        events = []
        if phase == 'CLUE_PURCHASE':
            for card in cards:
                slot = card['slot']
                if card.get('available') and not card.get('confirmed') and card.get('description'):
                    self.purchase_candidates[slot] = card
                    if type(card.get('price')) is int:
                        self.buy_offers[slot] = ClueOrder(slot, card['price'], snapshot.get('ui_spent'),
                                                         snapshot.get('remaining_purchases'))
                if not card.get('confirmed') or slot in self.purchases:
                    continue
                previous = self.purchase_candidates.get(slot, {})
                description = card.get('description') or previous.get('description')
                order = self.buy_orders.get(slot)
                offered = self.buy_offers.get(slot)
                basis = order or offered
                if basis is None:
                    # The new round's title appears before the previous auction green check fades.
                    continue
                remaining = snapshot.get('remaining_purchases')
                count_known = type(remaining) is int and type(basis.purchases_before) is int
                if count_known and remaining >= basis.purchases_before:
                    continue
                exact_spend = basis.expense_matches(snapshot)
                spend = snapshot.get('ui_spent')
                if type(spend) is int and type(basis.spent_before) is int and not exact_spend:
                    continue
                if not order and not (exact_spend and count_known):
                    continue
                if type(card.get('price')) is int and card['price'] != basis.price and not exact_spend:
                    continue
                price = basis.price
                source = ('submitted_and_spend_confirmed' if order and exact_spend else
                          'submitted_and_receipt' if order else 'offer_and_spend_confirmed')
                self.purchases.add(slot)
                events.append({'kind': 'purchase', 'round': round_id, 'slot': slot,
                               'description': description, 'price': price, 'price_source': source})
            return events

        result = snapshot.get('clue_auction_result')
        if self.auction_recorded:
            return []
        if phase == 'CLUE_AUCTION' and result is None:
            self._observe_leader(cards)
            if len(cards) == 3 and all(c.get('description') for c in cards):
                self.auction_observed = True
                for card in cards:
                    self.auction_slots.setdefault(clue_text_key(card['description']), set()).add(card['slot'])
        if result == 'won':
            won = [card for card in cards if card.get('confirmed')]
            if not won or any(not card.get('description') for card in won):
                return []
            # The auction header can appear while the previous public GIVEN card still shows its checkmark.
            if not self.auction_observed and not all(
                    card.get('leading_self') is True and type(card.get('leading_bid')) is int for card in won):
                return []
            for card in won:
                slots = self.auction_slots.get(clue_text_key(card['description']), set())
                slot = next(iter(slots)) if len(slots) == 1 else None
                price = card.get('leading_bid') if card.get('leading_self') is True else None
                source = 'own_winning_receipt' if type(price) is int else None
                order = self.leading_order
                if len(won) == 1 and order and (not slots or order.slot in slots):
                    if price == order.price:
                        # The original leading card and the rearranged result both show our seat and amount.
                        slot = order.slot
                    elif price is None and order.expense_matches(snapshot):
                        slot, price, source = order.slot, order.price, 'own_lead_won_and_spend_confirmed'
                events.append({'kind': 'auction_won', 'round': round_id,
                               'slot': slot,
                               'display_slot': card['slot'], 'description': card['description'],
                               'price': price, 'price_source': source})
            self.auction_recorded = True
        elif result == 'empty' and (phase == 'EARLY_STAGE' or self.auction_observed):
            self.empty_frames += 1
            if phase == 'EARLY_STAGE' or self.empty_frames >= 2:
                self.auction_recorded = True
                events.append({'kind': 'auction_empty', 'round': round_id, 'phase': phase,
                               'auction_observed': self.auction_observed})
        else:
            self.empty_frames = 0
        return events
