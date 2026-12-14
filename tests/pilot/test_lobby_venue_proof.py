import unittest
from dataclasses import replace
from unittest.mock import Mock, patch
from types import SimpleNamespace

from auction_afk.pilot.automation import AuctionCycle
from auction_afk.pilot.app import AuctionAdvisorApp
from auction_afk.pilot.settings import DEFAULTS, LIMITS
from lobby_fixtures import lobby_frame


class VenueProofTests(unittest.TestCase):
    snap = {'match_id':'example', 'round':None}

    def configure(self, target, mode='local'):
        self.cycle = AuctionCycle(DEFAULTS | {'venue':target, 'decision_mode': mode})
        self.ctrl = Mock()
        self.ctrl.screenshot.return_value = (0,object())
        self.host = SimpleNamespace(sidecar_startup=Mock(), settings={'automatic':True}, cycle=self.cycle, reader=Mock(),
                                    ctx=SimpleNamespace(controller=self.ctrl,run_context=SimpleNamespace(is_context_running=True)),
                                    game_is_foreground=lambda:True,journal=Mock())
        self.host.reader.blocks_background_click.return_value = False

    def command(self, frame, now=100):
        return self.cycle.command(frame,self.snap,{},now)

    def dispatch(self, cmd, fresh):
        self.host.reader.read.return_value=fresh
        with patch('auction_afk.pilot.app.auction_log'):
            AuctionAdvisorApp.send_command(self.host,cmd,self.snap)

    def test_verified_reward_is_clickable_even_with_modal_background(self):
        self.configure('大众场')
        self.host.reader.blocks_background_click.return_value = True
        self.host.scope_reward_notice = lambda state, now: (
            state | {'phase':'LOOT_CONFIRM'} if state.get('auction_currency') else state
        )
        reward = {'phase':'REWARD_NOTICE','confirm':(979, 762),'auction_currency':True,'reward_amount':214750}
        click = self.command(reward | {'phase':'LOOT_CONFIRM'})
        self.dispatch(click, reward | {'auction_currency':False})
        self.dispatch(click, reward | {'reward_amount':40_000})
        self.ctrl.click.assert_not_called()
        self.dispatch(click, reward)
        self.dispatch(click, reward)
        self.ctrl.click.assert_called_once()

    def test_consecutive_coin_rewards_each_receive_one_confirm(self):
        self.configure('大众场')
        raw = {'phase': 'LOOT_CONFIRM', 'reward_kind': 'settlement', 'reward_amount': 214750, 'confirm': (979, 762)}
        first = self.command(raw)
        self.cycle.sent(first, 100)
        self.assertIsNone(self.command(raw, 103))
        followup = raw | {'reward_amount': 43_800}
        second = self.command(followup, 103)
        self.assertEqual(second.token[4:], ('settlement', 43_800))
        self.cycle.sent(second, 103)
        self.assertIsNone(self.command(followup, 106))
        self.assertIsNone(self.command(raw, 106))
        self.command({'phase': 'UNCERTAIN'}, 107)
        self.assertIsNone(self.command(raw, 108))
        self.command(lobby_frame('大众场',0), 109)
        self.assertIsNotNone(self.command(raw, 110))
    def test_target_card_click_rereads_name_position_and_current_selection(self):
        self.configure('大众场')
        lobby=lobby_frame('新贵场',50000)
        click=self.command(lobby)
        self.assertEqual(click.point,lobby['venue_buttons']['大众场'])
        for change in [{'venue_buttons':{}},{'venue':'大众场'}, {'highlighted_venues':[]},
                       {'locked_venues':['大众场']}, {'venue_buttons':lobby['venue_buttons'] | {'大众场':(700,626)}},
                       {'phase':'MATCH_READY'}, {'panel':'OTHER'}]:
            self.dispatch(click,lobby|change)
            self.ctrl.click.assert_not_called()
        self.dispatch(click,lobby); self.ctrl.click.assert_called_once()

    def test_match_requires_the_same_card_fee_wallet_and_actual_button_twice(self):
        self.configure('follow')
        lobby=lobby_frame('富豪场',100000)
        click=self.command(lobby)
        for change in [{'venue_buttons':{}},{'highlighted_venues':['大众场','富豪场']},{'venue_fees':{'富豪场':0}},
                       {'match_fee':0},{'match_fee':None},{'lobby_balance':None},{'match_point':None},
                       {'entry_fee':None},{'locked_venues':['富豪场']}]:
            self.assertIsNone(self.command(lobby|change))
            self.dispatch(click,lobby|change)
            self.ctrl.click.assert_not_called()
        self.dispatch(click,lobby|{'lobby_balance':201000})
        self.dispatch(click,lobby_frame('新贵场',50000))
        self.ctrl.click.assert_not_called()
        self.dispatch(click,lobby); self.ctrl.click.assert_called_once()

    def test_bankroll_downgrades_an_unlocked_venue_below_its_unlock_balance(self):
        cycle = AuctionCycle(DEFAULTS | {'venue':'bankroll', 'limits':LIMITS})
        cycle.bankroll_prices = {'大众场':160_000, '新贵场':2_000_000, '富豪场':6_000_000}
        for balance, target in ((10_000_000, '富豪场'), (9_999_999, '新贵场'),
                                (3_000_000, '新贵场'), (2_999_999, '大众场'), (None, None)):
            with self.subTest(balance=balance):
                self.assertEqual(cycle.bankroll_target(lobby_frame('富豪场',100_000,balance)), target)
        cycle.bankroll_prices['富豪场'] = 10_000_000
        self.assertEqual(cycle.bankroll_target(lobby_frame('富豪场',100_000,10_000_000)), '新贵场')

    def test_bankroll_match_rereads_the_unlock_balance_before_click(self):
        self.configure('bankroll')
        self.cycle.bankroll_prices = {'大众场':160_000, '新贵场':2_000_000}
        lobby = lobby_frame('新贵场',50_000,3_000_000)
        match = self.command(lobby)
        self.assertEqual(match.name, '匹配')
        self.dispatch(match,lobby | {'lobby_balance':2_999_999})
        self.ctrl.click.assert_not_called()
        self.dispatch(match,lobby)
        self.ctrl.click.assert_called_once()

    def test_ready_is_bound_to_venue_of_this_queue_even_when_following(self):
        self.configure('follow')
        popup={'phase':'MATCH_READY','ready_point':(1130,821),'ready_venue':'新贵场'}
        self.assertIsNone(self.command(popup)); self.assertIsNone(self.command(popup,101))
        lobby=lobby_frame('新贵场',50000)
        self.cycle.sent(self.command(lobby),100)
        self.assertIsNone(self.command(popup,101)); cmd=self.command(popup,102)
        self.assertEqual(cmd.name,'准备')
        for change in [{'ready_venue':None},{'ready_venue':'富豪场'},{'ready_point':(1130,800)}]:
            self.dispatch(cmd,popup|change)
            self.ctrl.click.assert_not_called()
        self.dispatch(cmd,popup); self.dispatch(cmd,popup)
        self.ctrl.click.assert_called_once()

    def test_public_venue_is_always_free_even_when_both_prices_agree(self):
        free = lobby_frame('大众场', 0)
        for target in ('大众场', 'follow'):
            for mode in ('local', 'lie_flat'):
                for fee in (1, 50000, 100000):
                    with self.subTest(target=target, mode=mode, fee=fee):
                        self.configure(target, mode)
                        paid = lobby_frame('大众场', fee)
                        valid = self.command(free)
                        self.assertEqual(valid.name, '匹配')
                        self.assertIsNone(self.command(paid))
                        self.assertIn('大众场入场费必须为零', self.cycle.stop_reason)
                        self.dispatch(valid, paid)
                        stale = replace(valid, token=valid.token[:5] + (fee,) + valid.token[6:])
                        self.dispatch(stale, paid)
                        self.ctrl.click.assert_not_called()
                        self.cycle.sent(stale, 100)
                        ready = {'phase':'MATCH_READY', 'ready_point':(1130,821), 'ready_venue':'大众场'}
                        self.assertIsNone(self.command(ready, 101))
                        self.assertIsNone(self.command(ready, 102))
                        self.assertFalse(self.cycle.ready_venue_matches(ready))
