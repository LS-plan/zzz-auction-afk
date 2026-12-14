import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import numpy as np

from auction_afk.pilot.accounting import SettlementAudit
from auction_afk.pilot.journal import MatchJournal


def observe_twice(audit, phase, **fields):
    snapshot = dict(phase=phase, **fields)
    audit.observe(snapshot)
    audit.observe(snapshot)


class AuditTest(unittest.TestCase):
    def setUp(self):
        self.audit = SettlementAudit('match')

    def settle(self, **result):
        observe_twice(self.audit, 'SETTLEMENT', settlement=result)
        return self.audit.report()

    def test_winner_overpay_pays_all_costs_no_dividend(self):
        observe_twice(self.audit, 'LOBBY', entry_fee=50_000)
        result = self.settle(box_value=1_000_000, hammer_price=1_200_000, won=True,
                             personal_clue_purchase_fees=10_000, personal_clue_auction_fees=15_000,
                             personal_early_fee=5_000, winner_total_cost=1_280_000, winner_net=-280_000,
                             personal_net=-280_000)
        self.assertEqual(result['personal_fees']['total'], 80_000)
        self.assertEqual(result['nonwinner_share_before_rounding'], 50_000)
        self.assertEqual(result['personal_dividend'], 0)
        self.assertEqual(result['status'], 'verified')
        self.assertIsNone(result['actual_coins_received'])
        self.assertIsNone(result['carried_items'])

    def test_nonwinner_share_can_exceed_fees(self):
        for price, expected in ((1_200_000, 30_000), (1_000_000, -20_000), (600_000, -20_000)):
            with self.subTest(price=price):
                result = self.settle(box_value=1_000_000, hammer_price=price, won=False, personal_fees=20_000,
                                     personal_net=expected)
                self.assertEqual((result['personal_expected_net'], result['status']), (expected, 'verified'))

    def test_no_hammer_from_total_cost_or_last_highest_or_dividend(self):
        observe_twice(self.audit, 'FINAL_AUCTION', final_auction={'remaining_bids': 2, 'highest_bid': 100_000})
        result = self.settle(box_value=90_000, winner_total_cost=120_000, winner_net=-30_000,
                             won=False, personal_fees=0, personal_net=2_500)
        self.assertEqual(result['last_seen_highest_bid_reference_only'], 100_000)
        self.assertTrue(result['reported_winner_balance_matches'])
        self.assertIsNone(result['hammer_price'])
        self.assertIsNone(result['personal_expected_net'])
        self.assertEqual(result['status'], 'partial')

    def test_actual_exhausted_winning_bid_and_prebid_fees(self):
        observe_twice(self.audit, 'FINAL_AUCTION', spent_this_match=7_000,
                      final_auction={'remaining_bids': 5, 'is_leading': False, 'own_bid': 0})
        observe_twice(self.audit, 'FINAL_AUCTION', spent_this_match=107_000,
                      final_auction={'remaining_bids': 0, 'highest_bid': 100_000, 'own_bid': 100_000,
                                     'is_leading': True})
        result = self.settle(box_value=150_000, winner_total_cost=107_000, winner_net=43_000,
                             personal_net=43_000, won=True)
        self.assertEqual((result['hammer_price'], result['personal_fees']['total'], result['status']),
                         (100_000, 7_000, 'verified'))
        self.assertEqual(result['hammer_price_source'], 'exhausted_own_bid_and_settlement_win')
        self.assertIsNone(self.settle(won=False)['hammer_price'])

    def test_cannot_infer_price_when_other_player_later_bids_more(self):
        observe_twice(self.audit, 'FINAL_AUCTION', final_auction={'remaining_bids': 0, 'highest_bid': 100_000,
                      'own_bid': 100_000, 'is_leading': True})
        observe_twice(self.audit, 'FINAL_AUCTION', final_auction={'highest_bid': 105_000})
        result = self.settle(won=True)
        self.assertIsNone(result['hammer_price'])
        self.assertEqual(result['status'], 'mismatch')

    def test_loser_can_prove_no_dividend_even_when_hammer_is_unknown(self):
        result = self.settle(box_value=150_000, winner_total_cost=120_000, winner_net=30_000,
                             won=False, personal_fees=5_000, personal_net=-5_000)
        self.assertIsNone(result['hammer_price'])
        self.assertEqual(result['overpayment_source'], 'winner_total_cost_at_most_box_value')
        self.assertEqual((result['status'], result['personal_dividend']), ('verified', 0))

    def test_realized_credit_does_not_assume_an_unseen_hammer_price(self):
        result = self.settle(box_value=232450, winner_total_cost=273000, winner_net=-40550,
                             won=False, personal_fees=2000, personal_net=8137)
        self.assertEqual(result['personal_credit_from_reported_net_and_fees'], 10137)
        self.assertIsNone(result['hammer_price'])
        self.assertIsNone(result['personal_expected_net'])

    def test_acknowledged_venue_overrides_transient_selection_after_cancelled_queue(self):
        fees = {'大众场':0, '新贵场':50000}
        observe_twice(self.audit,'LOBBY',venue='新贵场',entry_fee=50000,venue_fees=fees)
        self.audit.observe({'phase':'LOBBY','venue':'大众场','entry_fee':0,'venue_fees':fees})
        self.audit.observe({'phase':'MATCH_READY','ready_venue':'大众场'})
        out = self.settle(box_value=293350,winner_total_cost=184900,winner_net=108450,
                          won=False,personal_fees=5400,personal_net=-5400)
        self.assertEqual(out['personal_fees']['entry_fee'],0)
        self.assertEqual(out['status'],'verified')

    def test_real_public_match_without_bid_counter_ocr(self):
        observe_twice(self.audit, 'LOBBY', entry_fee=0)
        observe_twice(self.audit, 'FINAL_AUCTION', spent_this_match=0,
                      final_auction={'own_bid': 0, 'remaining_bids': None, 'is_leading': False,
                                     'highest_bid': 80_000})
        result = self.settle(box_value=371_050, winner_total_cost=86_400, winner_net=284_650,
                             won=False, personal_net=0, other_net_by_seat={'1P': 0, '3P': -7_000, '4P': -5_500})
        self.assertTrue(result['sold'])
        self.assertEqual(result['personal_fees']['total'], 0)
        self.assertIsNone(result['hammer_price'])
        self.assertEqual((result['status'], result['personal_expected_net']), ('verified', 0))

    def test_zero_requires_two_explicit_unbid_and_nonleading_observations(self):
        zero = {'phase': 'FINAL_AUCTION', 'spent_this_match': 0, 'early_final': False}
        for own, leading in ((None, False), (None, False), (0, False), (0, None), (0, None)):
            self.audit.observe(dict(zero, final_auction={'own_bid': own, 'remaining_bids': 5, 'is_leading': leading}))
        self.assertIsNone(self.audit.report()['personal_fees']['total'])

    def test_fractional_dividend_and_unsold(self):
        result = self.settle(won=False, box_value=100_000, hammer_price=101_001, personal_fees=0, personal_net=250)
        self.assertEqual(result['nonwinner_share_before_rounding'], 250.25)
        self.assertIsNone(result['personal_expected_net'])
        self.assertEqual(result['status'], 'partial')
        self.audit = SettlementAudit('unsold')
        result = self.settle(won=False, sold=False, personal_fees=4_000, personal_net=-4_000)
        self.assertIsNone(result['hammer_price'])
        self.assertEqual(result['status'], 'verified')

    def test_fee_gaps_conflicting_net_and_actual_receipts(self):
        result = self.settle(won=True, box_value=150, hammer_price=100, personal_net=50,
                             personal_clue_purchase_fees=0, actual_coins_received=27, carried_items=['奖章'])
        self.assertIsNone(result['personal_fees']['total'])
        self.assertEqual((result['actual_coins_received'], result['carried_items']), (27, ['奖章']))
        self.assertEqual(result['status'], 'partial')
        result = self.settle(personal_fees=10)
        self.assertEqual(result['personal_expected_net'], 40)
        self.assertIn('personal_net', result['conflicts'])

    def test_report_written_independently_of_board_score_and_match_reset(self):
        frame = np.zeros((48, 64, 3), dtype=np.uint8)
        board = {'items': [], 'occupied_cells': 0, 'uncertain_cells': [], 'item_count_by_quality': {}}
        with TemporaryDirectory() as directory, patch('auction_afk.pilot.journal.normalized_frame', return_value=frame), \
                patch('auction_afk.pilot.journal.crop_box', return_value=frame), \
                patch('auction_afk.pilot.journal.read_settlement_board', return_value=board):
            journal = MatchJournal(Path(directory))
            snapshot = {'match_id': 'one', 'phase': 'SETTLEMENT', 'settlement': {
                'won': False, 'box_value': 80_000, 'hammer_price': 100_000, 'personal_fees': 1_000,
            }}
            journal.record_box_answer(snapshot, frame)
            journal.record_box_answer(snapshot, frame)
            path = journal.directory / 'settlement-audit.json'
            self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['status'], 'partial')
            snapshot['settlement']['personal_net'] = 4_000
            journal.record_box_answer(snapshot, frame)
            journal.record_box_answer(snapshot, frame)
            self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['status'], 'verified')
            journal.record_box_answer(dict(snapshot, match_id='two', settlement={}), frame)
            current = json.loads((journal.directory / path.name).read_text(encoding='utf-8'))
            self.assertIsNone(current['hammer_price'])
            self.assertEqual(current['status'], 'partial')


if __name__ == '__main__':
    unittest.main()
