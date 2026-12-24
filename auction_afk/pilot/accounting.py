"""Cross-check the player's reported settlement against independent game observations."""

from __future__ import annotations

from typing import Any


def _coins(value: Any) -> bool:
    return type(value) is int and value >= 0


class SettlementAudit:
    """One instance per match. Confirm readings on successive frames of the same phase."""

    def __init__(self, match_id: str):
        self.match_id = match_id
        self.phase = None
        self.previous: dict[str, Any] = {}
        self.values: dict[str, Any] = {}
        self.venue_fees: dict[str, int] = {}
        self.matched_venue: str | None = None
        self._previous_sale: tuple[str, int] | None = None

    def confirm_entry(self, venue: str, fee: int) -> None:
        """Bind the checked lobby fee only after the matching ready dialog was accepted."""
        if not venue or not _coins(fee):
            return
        self.matched_venue = venue
        self.venue_fees[venue] = self.values['entry_fee'] = fee

    def observe(self, snapshot: dict[str, Any]) -> None:
        phase = snapshot['phase']
        read: dict[str, Any] = {}
        transaction = snapshot.get('transaction') or {}
        sale = None
        if transaction.get('seat') in {'1P', '2P', '3P', '4P'} and _coins(transaction.get('price')) and transaction['price'] > 0:
            sale = transaction['seat'], transaction['price']
            saved = self.values.setdefault('transaction', dict(seat=sale[0], price=sale[1]))
            if (saved['seat'], saved['price']) != sale:
                self.values['transaction_conflict'] = True
            elif sale == self._previous_sale:
                self.values['transaction_confirmed'] = True
        self._previous_sale = sale
        if phase == 'LOBBY' and _coins(fee := snapshot.get('entry_fee')):
            venue = snapshot.get('venue')
            if venue and (snapshot.get('venue_fees') or {}).get(venue) == fee:
                self.venue_fees[venue] = fee
            if self.matched_venue is None:
                read['entry_fee'] = fee
        if phase == 'MATCH_READY' and (venue := snapshot.get('ready_venue')):
            self.matched_venue = venue
            if venue in self.venue_fees:
                self.confirm_entry(venue, self.venue_fees[venue])
            else:
                self.values.pop('entry_fee', None)
        if phase == 'FINAL_AUCTION' and not snapshot.get('panel'):
            final = snapshot.get('final_auction') or {}
            high, own = final.get('highest_bid'), final.get('own_bid')
            if _coins(high) and high > 0:
                read['last_seen_highest_bid'] = high
                self.values['maximum_seen_bid'] = max(self.values.get('maximum_seen_bid', 0), high)
                if (final.get('is_leading') is True and own == high
                        and type(final.get('remaining_bids')) is int and 0 <= final['remaining_bids'] < 5
                        and _coins(snapshot.get('ui_spent')) and _coins(snapshot.get('spent_this_match'))):
                    read['leading_bid_with_expense'] = (own, snapshot['spent_this_match'])
                if final.get('remaining_bids') == 0 and final.get('is_leading') is True and own == high:
                    read['own_exhausted_leading_bid'] = high
            if type(final.get('remaining_bids')) is int and final['remaining_bids'] > 0:
                read['bids_still_available'] = True
            # No more information costs are incurred in the final auction.
            # Take the calibrated match expense reading before the player has any final bid.
            spent = snapshot.get('spent_this_match')
            no_personal_bid = (type(own) is int and own == 0) or (
                _coins(spent) and spent > 0 and own is None and final.get('remaining_bids') == 5
                and snapshot.get('early_final') is False)
            if (no_personal_bid and final.get('is_leading') is False
                    and _coins(spent)):
                read['personal_fees_before_bidding'] = spent
        if phase == 'SETTLEMENT':
            result = snapshot.get('settlement') or {}
            for key in ('box_value', 'winner_total_cost', 'hammer_price', 'actual_coins_received',
                        'personal_fees', 'personal_clue_purchase_fees', 'personal_clue_auction_fees',
                        'personal_early_fee'):
                if _coins(result.get(key)):
                    read[key] = result[key]
            for key in ('winner_net', 'personal_net'):
                if type(result.get(key)) is int:
                    read[key] = result[key]
            for key in ('won', 'sold'):
                if type(result.get(key)) is bool:
                    read[key] = result[key]
            if isinstance(result.get('carried_items'), list):
                read['carried_items'] = result['carried_items']
            others = result.get('other_net_by_seat') or {}
            if len(others) == 3 and set(others) <= {'1P', '2P', '3P', '4P'} and all(
                    type(v) is int for v in others.values()):
                read['nonwinning_seats'] = sorted(others)
                read['other_net_by_seat'] = dict(others)
        if self.phase == phase:
            for key, value in read.items():
                if value == self.previous.get(key):
                    if key == 'bids_still_available' and 'own_exhausted_leading_bid' in self.values:
                        self.values['exhaustion_conflict'] = True
                    if (key == 'own_exhausted_leading_bid' and key in self.values
                            and value != self.values[key]):
                        self.values['exhaustion_conflict'] = True
                    self.values[key] = value
        self.previous, self.phase = read, phase

    def report(self) -> dict[str, Any]:
        v = self.values
        box, won, sold = v.get('box_value'), v.get('won'), v.get('sold')
        reported = v.get('personal_net')
        cost, winner_net = v.get('winner_total_cost'), v.get('winner_net')
        conflicts = []
        if 'nonwinning_seats' in v and won is not None and won == ('1P' in v['nonwinning_seats']):
            conflicts.append('player_seat')
        if sold is False and won is True:
            conflicts.append('unsold_with_winner')

        price = v.get('hammer_price')
        source = 'settlement' if price is not None else None
        transaction = v.get('transaction')
        if transaction and cost and 'nonwinning_seats' in v and sold is not False:
            if (v.get('transaction_conflict') or transaction['seat'] in v['nonwinning_seats']
                    or transaction['price'] > cost - self.venue_fees.get(self.matched_venue, 0)
                    or price is not None and price != transaction['price']):
                conflicts.append('transaction_banner')
            elif price is None:
                price, source = transaction['price'], 'transaction_banner'
        locked = v.get('own_exhausted_leading_bid') if won is True else None
        if locked is not None and (v.get('exhaustion_conflict') or v.get('last_seen_highest_bid', 0) > locked):
            conflicts.append('exhausted_bid_observations')
            locked = None
        if price is None and locked is not None:
            price, source = locked, 'exhausted_own_bid_and_settlement_win'
        elif price is not None and locked is not None and price != locked:
            conflicts.append('hammer_price')
        if price is not None and (price == 0 or sold is False):
            conflicts.append('invalid_sale_price')

        entry = v.get('entry_fee')
        fee_parts = {k: v.get(k) for k in ('personal_clue_purchase_fees', 'personal_clue_auction_fees',
                                           'personal_early_fee')}
        fees = v.get('personal_fees')
        fee_source = 'settlement' if fees is not None else None
        prebid_fees = v.get('personal_fees_before_bidding')
        if fees is None and prebid_fees is not None:
            fees, fee_source = prebid_fees, 'calibrated_before_first_final_bid'
        elif fees is not None and prebid_fees is not None and fees != prebid_fees:
            conflicts.append('personal_fees')
        known_fees = sum(f for f in (entry, *fee_parts.values()) if f is not None)
        if entry is not None and all(f is not None for f in fee_parts.values()):
            if fees is None:
                fees, fee_source = known_fees, 'itemized_fees'
            elif fees != known_fees:
                conflicts.append('fee_components')
        elif fees is not None and fees < known_fees:
            conflicts.append('known_fees_exceed_total')

        balance_check = None
        if None not in (box, cost, winner_net):
            balance_check = box - cost == winner_net
            if not balance_check:
                conflicts.append('reported_winner_balance')
        if 'nonwinning_seats' in v and balance_check and cost > 0:
            if sold is False:
                conflicts.append('unsold_with_reported_winner_cost')
            elif sold is None:
                sold = True
        # A winner may still have bids left. Require a repeated personal leaderboard
        # amount, fees confirmed before bidding, and a complete settlement. The
        # wallet may debit only the fees until the game awards the box. In either
        # case the final winner cost must equal the bid plus all fees exactly.
        leading = v.get('leading_bid_with_expense')
        if (not conflicts and won is True and price is None and balance_check and prebid_fees is not None
                and leading and v.get('nonwinning_seats') == ['2P', '3P', '4P']
                and v.get('maximum_seen_bid') == leading[0] == v.get('last_seen_highest_bid')
                and leading[0] + prebid_fees == cost and leading[1] in (prebid_fees, cost)
                and winner_net == reported):
            price, source = leading[0], 'confirmed_own_bid_and_cost'
        if won is True and None not in (cost, price, fees) and cost != price + fees:
            conflicts.append('winner_cost_components')
        if cost is not None and price is not None and price > cost:
            conflicts.append('hammer_exceeds_winner_total_cost')
        if won is True and winner_net is not None and reported is not None and winner_net != reported:
            conflicts.append('winner_and_player_net')

        premium, share, dividend, expected, premium_source = None, None, None, None, None
        dividend_source = None
        # Some game settlements credit a quarter of the winner's full loss.
        # Keep that credit independent of the amount explicitly seen on the sale banner.
        credit_basis_clear = source != 'transaction_banner' or cost is None or box is None or cost <= box or cost == price
        if price is not None and box is not None and sold is not False and credit_basis_clear:
            premium = max(price - box, 0)
            premium_source = 'hammer_and_box'
            # The rules specify a quarter but give no fractional-coin rounding convention.
            share = premium // 4 if premium % 4 == 0 else premium / 4
        elif sold is not False and balance_check and cost <= box:
            # The winner's total cost bounds the hammer price from above. This can
            # prove nobody overpaid without revealing the exact sale price.
            premium, share, premium_source = 0, 0, 'winner_total_cost_at_most_box_value'
        if sold is False:
            dividend = 0
            expected = -fees if fees is not None else None
        elif won is True:
            dividend = 0
            if None not in (box, price, fees):
                expected = box - price - fees
        elif won is False and premium is not None:
            if premium % 4 == 0:
                dividend = share
                expected = dividend - fees if fees is not None else None
                dividend_source = premium_source
        # The observed net on some sales includes a quarter of the winner's
        # *total* loss, rounded down. Verify this only when the banner, four
        # seats and our independently calibrated spend all support it. This
        # must never create a sale price or replace a directly reported net.
        if (not conflicts and won is False and sold is True and balance_check
                and source == 'transaction_banner' and v.get('transaction_confirmed')
                and price < cost and winner_net < 0 and reported is not None
                and entry is not None and prebid_fees is not None and prebid_fees == fees):
            seats = v['other_net_by_seat']
            loss = -winner_net
            credit = loss // 4
            if (credit > 0 and seats.get('1P') == reported and reported + fees == credit
                    and all(net <= credit for net in seats.values())):
                share = loss / 4 if loss % 4 else credit
                dividend, expected = credit, credit - fees
                dividend_source = 'winner_loss_confirmed_by_seats_and_prebid_fees'
        if expected is not None and reported is not None and expected != reported:
            conflicts.append('personal_net')
        status = ('mismatch' if conflicts else 'verified' if expected is not None and expected == reported
                  else 'partial')
        # The settlement total and pre-bid expenses can reveal a loser's credit
        # independently of the hammer price and dividend rounding convention.
        credited = None
        if won is False and fees is not None and reported is not None and not conflicts:
            if reported + fees >= 0:
                credited = reported + fees
        return {
            'schema_version': 1, 'match_id': self.match_id, 'status': status, 'conflicts': conflicts,
            'won': won, 'sold': sold if sold is not None else True if price is not None or won is True else None,
            'box_value': box, 'hammer_price': price, 'hammer_price_source': source,
            'last_seen_highest_bid_reference_only': v.get('last_seen_highest_bid'),
            'winner_total_cost_reported': cost, 'winner_net_reported': winner_net,
            'other_net_by_seat': v.get('other_net_by_seat'),
            'reported_winner_balance_matches': balance_check,
            'personal_fees': {'total': fees, 'source': fee_source, 'entry_fee': entry, **fee_parts},
            'overpayment': premium, 'overpayment_source': premium_source,
            'nonwinner_share_before_rounding': share, 'personal_dividend': dividend,
            'dividend_source': dividend_source,
            'personal_credit_from_reported_net_and_fees': credited,
            'personal_expected_net': expected, 'personal_reported_net': reported,
            'actual_coins_received': v.get('actual_coins_received'), 'carried_items': v.get('carried_items'),
        }
