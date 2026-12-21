import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from one_dragon.base.geometry.point import Point
from auction_afk.pilot.advice import MatchMemory, final_bid_cap
from auction_afk.pilot.cursor import PARK_POINT, release_hover
from auction_afk.pilot.release_predictor import final_forecast
from auction_afk.pilot.settings import LIMITS


class HudForecastTests(unittest.TestCase):
    def test_only_fresh_confident_final_forecast_from_the_confirmed_venue_is_used(self):
        context = ('dazhong', 2, 100.0)
        state = dict(screen_type='board', phase='出价阶段', round_num=2, venue_confirmed=True,
                     detected_venue='dazhong', parse_confidence='high', parse_warnings=[], last_updated=103.0,
                     pilot108=dict(phase='FINAL_AUCTION', venue='dazhong', round=2))
        prediction = dict(p10=191_750, median_total=375_200, p90=952_950)
        data = dict(state=state, capture=dict(running=True), prediction=prediction)
        self.assertEqual(final_forecast(data, context, 105.0), (103.0, (191_750, 375_200, 952_950)))
        self.assertIsNone(final_forecast(data, context, 106.6))
        for p90 in (None, 190_000, float('inf')):
            self.assertIsNone(final_forecast(data | {'prediction': prediction | {'p90': p90}}, context, 105.0))
        for changes in ({'round_num':3}, {'detected_venue':'xingui'}, {'last_updated':99.0},
                        {'parse_warnings':['线索冲突']}, {'phase':'结算'}):
            with self.subTest(changes=changes):
                self.assertIsNone(final_forecast(data | {'state':state | changes}, context, 105.0))

    def test_public_budget_responds_to_uncertainty_and_keeps_wallet_and_hard_cap(self):
        snap = dict(phase='FINAL_AUCTION', venue='大众场', venue_confirmed=True, hud_public_enabled=True,
                    hud_final_interval=(166_000, 286_200, 1_125_300), balance=800_000, spent_this_match=1_000,
                    limits=LIMITS, decision=dict(final_bid=dict(action='bid',walk_away_bid=500_000)))
        cap = final_bid_cap(snap)
        self.assertGreaterEqual(cap, 220_000)
        self.assertLess(cap, 240_000)
        self.assertGreater(final_bid_cap(snap | {'hud_final_interval': (260_000, 286_200, 300_000)}), cap)
        self.assertEqual(final_bid_cap(snap | {'balance': 197_000}), 197_000)
        self.assertEqual(final_bid_cap(snap | {'limits': LIMITS | {'max_final_bid': 210_000}}), 210_000)
        self.assertEqual(final_bid_cap(snap | {'limits': LIMITS | {'min_profit': 500}}), cap - 500)
        self.assertIsNone(final_bid_cap(snap | {'hud_final_interval': None}))
        self.assertIsNone(final_bid_cap(snap | {'cell_mean_evidence': {'status': 'conflict'}}))


class VenueLearningTests(unittest.TestCase):
    def test_match_identity_is_bound_to_ready_and_cleared_at_new_round(self):
        m = MatchMemory()
        update = lambda phase, **k: m.update({'phase': phase, **k}, LIMITS)
        self.assertFalse(update('LOBBY', venue='大众场', entry_fee=0)['venue_confirmed'])
        self.assertTrue(update('MATCH_READY', ready_venue='大众场')['venue_confirmed'])
        self.assertEqual(update('ROUND_TRANSITION', round=2)['venue'], '大众场')
        self.assertFalse(update('ROUND_TRANSITION', round=1)['venue_confirmed'])
        self.assertIsNone(m.venue)
        update('LOBBY',venue='新贵场',entry_fee=50000)
        bad = update('MATCH_READY', ready_venue='富豪场')
        self.assertTrue(bad['venue_conflict'])
        self.assertFalse(bad['venue_confirmed'])
        self.assertIsNone(bad['venue'])

    def test_park_only_after_our_click_and_outside_manual_views(self):
        controller = Mock()
        point = Point(630,580)
        controller.game_win.game2win_pos.side_effect = lambda p: (
            SimpleNamespace(x=1920,y=180) if p == PARK_POINT else SimpleNamespace(x=680,y=590))
        with patch('auction_afk.pilot.cursor.win32api.GetCursorPos',return_value=(680,590)) as pos, \
                patch('auction_afk.pilot.cursor.win32api.GetAsyncKeyState',return_value=0) as key, \
                patch('auction_afk.pilot.cursor.win32api.SetCursorPos') as move:
            for phase in ('UNCERTAIN','LOOT_SELECTION','CHARACTER_SELECT'):
                self.assertFalse(release_hover(controller,point,{'phase':phase},lambda:True))
            self.assertFalse(release_hover(controller,point,{'phase':'LOBBY'},lambda:False))
            pos.return_value=(700,590)
            self.assertFalse(release_hover(controller,point,{'phase':'LOBBY'},lambda:True))
            pos.return_value=(680,590)
            key.return_value=0x8000
            self.assertFalse(release_hover(controller,point,{'phase':'LOBBY'},lambda:True))
            key.return_value=0
            self.assertTrue(release_hover(controller,point,{'phase':'LOBBY'},lambda:True))
            move.assert_called_once_with((1920,180))
            controller.click.assert_not_called()


def test_manual_mode_shows_interval_and_cap_without_game_input():
    from auction_afk.pilot.app import AuctionAdvisorApp

    host = SimpleNamespace(cycle=None, valuation_overlay=Mock(), round_success=Mock(), ctx=Mock())
    AuctionAdvisorApp.ensure_auction_screen(host)
    host.ctx.controller.screenshot.assert_not_called()
    host.ctx.controller.click.assert_not_called()
    snapshot = dict(phase='FINAL_AUCTION', venue='新贵场', venue_confirmed=True,
                    balance=500_000, spent_this_match=50_000, limits=LIMITS, hud_final_value=400_000,
                    decision=dict(final_bid=dict(action='bid', walk_away_bid=350_000)),
                    hud_final_reading=dict(p10=400_000, median=600_000, p90=700_000))
    with patch('auction_afk.pilot.app.OverlayEstimate', side_effect=lambda *fields: fields):
        AuctionAdvisorApp.update_valuation_overlay(host, snapshot)
        show, estimate, cap = host.valuation_overlay.updated.emit.call_args.args
        assert show and estimate[:3] == (400_000, 600_000, 700_000) and cap == 300_000
        AuctionAdvisorApp.update_valuation_overlay(host, snapshot | dict(decision=None, hud_final_reading=None))
        host.valuation_overlay.updated.emit.assert_called_with(True, None, None)
        AuctionAdvisorApp.update_valuation_overlay(host, dict(phase='LOBBY'))
        host.valuation_overlay.updated.emit.assert_called_with(False, None, None)
