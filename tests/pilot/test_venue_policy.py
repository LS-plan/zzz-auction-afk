import unittest
from unittest.mock import patch

from auction_afk.pilot.hybrid_policy import hybrid_assessment, hybrid_clue_evaluation, hybrid_final_bid_decision


class VenuePolicyTest(unittest.TestCase):
    def test_missing_venue_has_no_other_venues_trained_coefficients(self):
        other_venue = {'clue_rl': {'enabled': True}, 'final_rl': {'start_bid_sec': 2},
                       'weights': [0.0] * 14, 'beta': 1.0}
        policy = {'default': other_venue, 'venues': {'富豪场': other_venue}}
        for venue in (None, '大众场'):
            snapshot = {'venue': venue, 'seconds_left': 12, 'round': 2,
                        'local_valuation': {'low': 400_000, 'high': 400_000}}
            with self.subTest(venue=venue), patch('auction_afk.pilot.hybrid_policy.load_hybrid_policy', return_value=policy):
                self.assertIsNone(hybrid_assessment(snapshot))
                self.assertIsNone(hybrid_clue_evaluation(snapshot, {}, phase='CLUE_PURCHASE', base_price=1000))
                result = hybrid_final_bid_decision(snapshot, cap=100000, minimum=80000, step=20000)
                self.assertEqual(result['start_bid_sec'], 5)
