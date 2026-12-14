import unittest
from unittest.mock import patch

from auction_afk.pilot.predictor_link import PredictorLink


class FinalReviewTest(unittest.TestCase):
    def setUp(self):
        self.link = PredictorLink()
        self.snapshot = {'phase': 'FINAL_AUCTION', 'round': 3, 'seconds_left': 4, 'venue': '新贵场', 'venue_confirmed': True,
                         'final_auction': {'remaining_bids': 2, 'is_leading': False,
                                           'highest_bid': 200_000, 'own_bid': 180_000},
                         'ui_reference': {'low': 250_000}}
        self.advice = {'action': 'BID_FINAL', 'amount': 220_000, 'max_amount': 240_000,
                       'reason': '本地报价'}
        self.final = {'action': 'bid', 'remaining_bid_slots': 2, 'recommended_cap': 240_000,
                      'timing': {'mode': 'now'}, 'target_bid': 250_000, 'model_cap': 300_000, 'walk_away_bid': 255_000, 'effective_walk_away_bid': 210_000}
        self.decision = {'phase': 'FINAL_BID', 'round_num': 3, 'arena': 'upstart',
                         'ready': True, 'committed': True, 'decision_id': 'final', 'final_bid': self.final}

    def review(self):
        with patch.object(self.link, '_request', return_value=(200, {'ok': True, 'decision': self.decision})):
            return self.link.review(self.snapshot, self.advice)

    def test_untrained_venues_keep_local_advice_without_contacting_service(self):
        for venue in ('大众场', '富豪场'):
            with self.subTest(venue=venue), patch.object(self.link, '_request') as sender:
                self.assertIs(self.link.review(self.snapshot | {'venue': venue}, self.advice), self.advice)
                sender.assert_not_called()

    def test_reference_and_large_model_cap_cannot_lift_stop(self):
        self.assertEqual(self.review()['action'], 'WAIT')
        self.final['effective_walk_away_bid'] = 0
        self.assertEqual(self.review()['action'], 'WAIT')

    def test_external_cap_can_only_reduce_local_cap(self):
        self.final['effective_walk_away_bid'] = 230_000
        self.assertEqual(self.review()['max_amount'], 230_000)
        self.final.update(effective_walk_away_bid=400_000, recommended_cap=400_000)
        self.assertEqual(self.review()['max_amount'], 240_000)

    def test_missing_commit_timing_or_ceiling_cannot_release_a_bid(self) -> None:
        self.final['effective_walk_away_bid'] = 230_000
        for key in ("target_bid", "recommended_cap", "model_cap", "walk_away_bid",
                    "effective_walk_away_bid", "timing", "remaining_bid_slots"):
            with self.subTest(key=key), patch.dict(self.final):
                self.final.pop(key)
                self.assertEqual(self.review()["action"], "WAIT")
        for key in ("decision_id", "committed", "ready"):
            with self.subTest(key=key), patch.dict(self.decision):
                self.decision.pop(key)
                self.assertEqual(self.review()["action"], "WAIT")
        self.final["timing"] = {"mode": "snipe", "fire_at_s_left": 2}
        self.assertEqual(self.review()["action"], "WAIT")
        self.snapshot["seconds_left"] = 2
        self.assertEqual(self.review()["action"], "BID_FINAL")

    def test_stale_and_mismatched_decisions_wait(self):
        self.final['effective_walk_away_bid'] = 230_000
        for key, value in [('arena', 'tycoon'), ('phase', 'CLUE_BUY'), ('round_num', 2)]:
            with self.subTest(key=key), patch.dict(self.decision, {key: value}):
                self.assertEqual(self.review()['action'], 'WAIT')
        for key, value in [('remaining_bid_slots', 3), ('action', 'hold')]:
            with self.subTest(key=key), patch.dict(self.final, {key: value}):
                self.assertEqual(self.review()['action'], 'WAIT')

    def test_server_unavailable_or_requires_activation_waits_without_retrying_same_frame(self):
        for status in (0, 403):
            link = PredictorLink()
            with patch.object(link, '_request', return_value=(status, {})) as sender:
                first = link.review(self.snapshot, self.advice)
                self.assertEqual(first['action'], 'WAIT')
                self.assertEqual(link.review(self.snapshot, self.advice), first)
                self.assertEqual(sender.call_count, 1)

    def test_never_turns_local_wait_into_purchase(self):
        with patch.object(self.link, '_request') as sender:
            self.advice['action'] = 'WAIT'
            self.assertIs(self.link.review(self.snapshot, self.advice), self.advice)
            sender.assert_not_called()


if __name__ == '__main__':
    unittest.main()
