from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from auction_afk.pilot.advice import early_fee_ceiling, local_advice
from auction_afk.pilot.app import AuctionAdvisorApp
from auction_afk.pilot.automation import AuctionCycle
from auction_afk.pilot.reader import parse_stat
from auction_afk.pilot.settings import DEFAULTS, LIMITS, config_for, save_setting


class PaidPolicyTests(unittest.TestCase):
    def setUp(self):
        self.cycle = AuctionCycle(DEFAULTS)
        self.early = {'available': True, 'fee': 30_000, 'starting_bid': 80_000}
        self.snap = {'match_id': 'm', 'request_id': 'rq', 'phase': 'PUBLIC_CLUE', 'round': 2,
                     'early_final': False, 'balance': 500_000, 'spent_this_match': 2_000, 'ui_spent': 2_000,
                     'ui_reference': {'low': 200_000, 'high': 9_000_000}, 'local_valuation': None,
                     'confirmed_clues': [parse_stat('所有藏品的总价值为400,000。', 'personal')],
                     'early_auction': self.early, 'limits': dict(LIMITS), 'remaining_purchases': 0,
                     'allowed_actions': ['WAIT'], 'seconds_left': 20, 'venue': '大众场', 'venue_confirmed': True,
                     'decision': dict(early_auction=dict(action='rush', rush_cost=30_000), prediction=dict(p10=400_000))}

    def test_early_bid_respects_balance_fee_and_round(self):
        action = local_advice(self.snap)
        self.assertEqual((action['action'], action['amount']), ('EARLY_AUCTION', 30_000))
        for change in ({'round': 1}, {'early_final': True}, {'leading_clue': 2}, {'balance': 100_000},
                       {'limits': dict(LIMITS, max_early_fee=5_000)}, {'limits': dict(LIMITS, max_final_bid=70_000)}):
            self.assertIsNone(early_fee_ceiling(self.snap | change))

    def test_early_payment_waits_through_stage_close_and_verifies_exact_debit_once(self):
        snap = self.snap | dict(phase='CLUE_PURCHASE', round=2, balance=4_560_394,
                                ui_spent=2_000, spent_this_match=2_000)
        request = self.cycle.command(snap, snap, local_advice(snap), now=1)
        self.cycle.sent(request, 1)
        dialog = {'phase':'EARLY_CONFIRM', 'payment':30_000, 'confirm':(1130,686), 'cancel':(820,686)}
        waiting = {'action':'WAIT', 'amount':None}
        payment = self.cycle.command(dialog, snap, waiting, now=2)
        self.cycle.sent(payment, 2)
        self.assertIsNone(self.cycle.command(dialog, snap, waiting, now=3))
        self.assertIsNone(self.cycle.observe_early_debit(snap, 'm'))
        self.cycle.command(dict(snap, phase='EARLY_TRANSITION'), snap, waiting, now=5)
        after = dict(snap, early_auction=None, balance=4_530_394, ui_spent=32_000)
        self.assertIsNone(self.cycle.observe_early_debit(after, 'm'))
        self.assertIsNone(self.cycle.observe_early_debit(dict(after, balance=4_560_394), 'm'))
        self.assertIsNone(self.cycle.observe_early_debit(after, 'm'))
        receipt = self.cycle.observe_early_debit(after, 'm')
        self.assertEqual((receipt['status'], receipt['fee'], receipt['spent_after']), ('paid', 30_000, 32_000))
        self.assertIsNone(self.cycle.observe_early_debit(after, 'm'))
        self.assertIsNone(self.cycle.command(snap, snap, local_advice(snap), now=12))
        self.assertIsNone(self.cycle.recovery_note)

    def test_submitted_early_dialog_returning_to_normal_play_is_not_a_failure(self):
        opening = self.cycle.command(self.snap, self.snap, local_advice(self.snap), now=1)
        self.cycle.sent(opening, 1)
        waiting = {'action':'WAIT', 'amount':None}
        dialog = {'phase':'EARLY_CONFIRM', 'payment':30_000, 'confirm':(1130,686)}
        self.cycle.sent(self.cycle.command(dialog, self.snap, waiting, now=2), 2)
        self.assertIsNone(self.cycle.command(self.snap, self.snap, waiting, now=5))
        self.assertIsNone(self.cycle.recovery_note)
        self.assertIsNone(self.cycle.observe_early_debit(
            {'phase':'EARLY_STAGE','round':2,'early_stage':{'initiator':'other'}}, 'm'))
        self.assertIsNone(self.cycle.early_debit_request)

    def test_next_paid_clue_leaves_one_frame_for_pending_early_debit(self):
        start = dict(self.snap, phase='CLUE_PURCHASE', balance=4_527_794, ui_spent=2_600,
                     spent_this_match=2_600)
        self.cycle.sent(self.cycle.command(start, start, local_advice(start), now=1), 1)
        dialog = {'phase':'EARLY_CONFIRM', 'payment':30_000, 'confirm':(1130,686)}
        waiting = {'action':'WAIT', 'amount':None}
        self.cycle.sent(self.cycle.command(dialog, start, waiting, now=2), 2)
        self.cycle.command({'phase':'EARLY_TRANSITION'}, start, waiting, now=3)
        paid = dict(start, balance=4_497_794, ui_spent=32_600, early_auction=None,
                    remaining_purchases=1, allowed_actions=['BUY_CLUE'], clue_candidates=[
                        {'slot':1, 'description':'可购买线索', 'price':1000, 'available':True, 'clue_cap':1000}])
        buy = {'action':'BUY_CLUE', 'amount':1000, 'clue_slot':1}
        self.assertIsNone(self.cycle.observe_early_debit(paid, 'm'))
        self.assertIsNone(self.cycle.command(paid, paid, buy, now=7))
        self.assertEqual(self.cycle.observe_early_debit(paid.copy(), 'm')['fee'], 30_000)
        command = self.cycle.command(paid, paid, buy, now=8)
        self.assertEqual(command.name, '购买线索')
        self.cycle.sent(command, 8)
        self.assertIsNone(self.cycle.observe_early_debit(dict(paid, ui_spent=33_600, balance=4_496_794), 'm'))

    def test_regular_mode_requires_private_value(self):
        self.assertIsNone(early_fee_ceiling(self.snap | {'confirmed_clues': []}))
        self.snap['confirmed_clues'] = [parse_stat('所有藏品的总价值为400,000。', 'public')]
        self.assertIsNone(early_fee_ceiling(self.snap))
        self.snap['confirmed_clues'][0]['source'] = 'personal'
        self.assertGreaterEqual(early_fee_ceiling(self.snap), 30_000)
        self.assertIsNone(early_fee_ceiling(self.snap | {'round': 4}))

    def test_approved_early_request_precedes_opening_clue_records(self):
        for phase in ('PUBLIC_CLUE', 'CLUE_PURCHASE'):
            with self.subTest(phase=phase):
                snap = dict(self.snap, phase=phase, remaining_purchases=0, record_button=True,
                            allowed_actions=['WAIT'])
                command = self.cycle.command(snap, snap, local_advice(snap), now=1)
                self.assertEqual(command.name, '发起提前竞拍')
                self.assertEqual(command.early_request.fee, 30_000)

    def test_early_payment_does_not_repeat_after_uncertain_os_result(self):
        proposal = self.cycle.command(self.snap, self.snap, local_advice(self.snap), now=1)
        self.assertEqual(proposal.name, '发起提前竞拍')
        self.cycle.sent(proposal, now=1)
        dialog = {'phase': 'EARLY_CONFIRM', 'payment': 30_000, 'confirm': (1000, 680)}
        confirm = self.cycle.command(dialog, self.snap, {'action': 'WAIT', 'amount': None}, now=2)
        controller = Mock()
        controller.screenshot.return_value = (0, object())
        controller.click.return_value = False
        reader = Mock()
        reader.read_early_confirm.return_value = dialog
        with TemporaryDirectory() as d, patch('auction_afk.pilot.app.auction_log'):
            host = SimpleNamespace(settings={'automatic': True}, reader=reader, sidecar_startup=Mock(),
                        cycle=self.cycle, data_dir=Path(d), journal=Mock(), game_is_foreground=lambda: True,
                        ctx=SimpleNamespace(controller=controller, run_context=SimpleNamespace(is_context_running=True)))
            AuctionAdvisorApp.send_command(host, confirm, self.snap)
            AuctionAdvisorApp.send_command(host, confirm, self.snap)
            controller.click.assert_called_once()

    def test_retired_settings_cannot_silently_change_bidding(self):
        for key, value in [('predictor_review', True), ('early_covered_trial', True),
                           ('valuation_source', 'hybrid'), ('final_bid_strategy', 'dynamic_rl')]:
            with self.subTest(key=key), TemporaryDirectory() as d:
                save_setting(Path(d) / 'settings.yml', key, value)
                with self.assertRaises(ValueError):
                    config_for(Path(d))

    def test_purchase_waits_for_lower_quota_even_if_another_card_changes(self):
        cards = [dict(slot=i, description='有价值的线索', price=1_000, available=True, clue_cap=1_000) for i in (1, 2)]
        s = self.snap | dict(phase='CLUE_PURCHASE', clue_candidates=cards, remaining_purchases=2, allowed_actions=['BUY_CLUE'])
        action = {'action':'BUY_CLUE', 'amount':1_000, 'clue_slot':1}
        command = self.cycle.command(s, s, action, 1)
        self.assertIsNotNone(command)
        self.cycle.sent(command, 1)
        self.assertIsNone(self.cycle.command(s, s, dict(action, clue_slot=2), 4))
        s['remaining_purchases'] = 1
        self.assertIsNotNone(self.cycle.command(s, s, dict(action, clue_slot=2), 4))

    def test_clue_bid_switch_requires_outbid_on_original_slot(self):
        cards = [dict(slot=i, description='有价值的线索', next_bid=800, available=True, clue_cap=2_000) for i in (1,2)]
        s = self.snap | dict(phase='CLUE_AUCTION', clue_candidates=cards, allowed_actions=['BID_CLUE'])
        action = {'action':'BID_CLUE', 'amount':800, 'clue_slot':1}
        self.cycle.sent(self.cycle.command(s, s, action, 1),1)
        self.assertIsNone(self.cycle.command(s, s, dict(action,clue_slot=2),4))
        cards[0].update(outbid_self=True, leading_bid=1600)
        self.assertIsNotNone(self.cycle.command(s, s, dict(action,clue_slot=2),4))
        s['leading_clue'] = 1
        self.assertIsNone(self.cycle.command(s, s, dict(action,clue_slot=2),4))

    def test_clue_bid_follows_card_identity_when_rows_move(self):
        first = dict(slot=3, description='工业物资总价', next_bid=700, available=True, clue_cap=2_000)
        other = dict(slot=2, description='日用服饰总价', next_bid=700, available=True, clue_cap=2_000)
        s = self.snap | dict(phase='CLUE_AUCTION', clue_candidates=[first, other], allowed_actions=['BID_CLUE'])
        action = {'action':'BID_CLUE', 'amount':700, 'clue_slot':3}
        self.cycle.sent(self.cycle.command(s, s, action, 1), 1)
        s['clue_candidates'] = [first | {'slot': 1}, other | {'slot': 3, 'outbid_self': True, 'leading_bid': 1_400}]
        self.assertFalse(self.cycle.can_offer_clue(s, s['match_id'], s['round']))
        s['clue_candidates'][0].update(outbid_self=True, leading_bid=1_400)
        self.assertTrue(self.cycle.can_offer_clue(s, s['match_id'], s['round']))
        s['clue_candidates'][0]['leading_self'] = True
        self.assertFalse(self.cycle.can_offer_clue(s, s['match_id'], s['round']))

    def test_normal_settings_keep_venue_history_separate(self):
        with TemporaryDirectory() as d:
            path=Path(d)
            self.assertEqual(config_for(path)['opening_bids'], {0:80_000})
            save_setting(path/'observed-opening-bids.yml','50000',200_000)
            self.assertEqual(config_for(path)['opening_bids'], {0:80_000})
            save_setting(path/'observed-opening-bids.yml','0',100_000)
            self.assertEqual(config_for(path)['opening_bids'], {0:100_000})
            save_setting(path/'settings.yml','public_opening_reserve',0)
            self.assertEqual(config_for(path)['opening_bids'], {})

    def test_purchase_requires_exact_slot_price_and_local_limit(self):
        s = self.snap | dict(phase='CLUE_PURCHASE', round=1, limits=dict(LIMITS, max_clue_bid=10000),
                    character={}, venue='大众场',ui_reference={'low':200000, 'high':200500},
                    clue_candidates=[dict(slot=1, description='所有藏品的总价值为？',price=1000,available=True)])
        pick = dict(action='buy_slot', slot=1, cost=1000, text='所有藏品的总价值为？')
        s.update(remaining_purchases=1, decision=dict(clue_buy=pick))
        self.assertEqual(local_advice(s)['action'], 'BUY_CLUE')
        for change in [dict(slot=2), dict(text='另一张'), dict(cost=900)]:
            self.assertEqual(local_advice(s | dict(decision=dict(clue_buy=pick | change)))['action'], 'WAIT')
        s['limits']['max_clue_bid'] = 0
        self.assertEqual(local_advice(s)['action'], 'WAIT')

    def test_first_quote_stays_as_draft_until_final_window(self):
        s = self.snap | dict(phase='FINAL_AUCTION', venue='大众场', venue_confirmed=True, round=4, final_bid_strategy='gradual',
            final_auction=dict(highest_bid=0,minimum_bid=80000,step=20000,pending_bid=80000,
                               remaining_bids=5,is_leading=False,confirm_button=True,minimum_button=True,
                               submit_label='确认出价'))
        s.update(hud_final_value=400_000, decision=dict(final_bid=dict(action='bid', walk_away_bid=300_000, remaining_bid_slots=5)))
        local_advice(s)
        self.assertEqual(s['final_auction']['legal_bids'][0],80000)
        s['seconds_left'] = 25
        self.assertIsNone(self.cycle.command(s,s,local_advice(s),1))
        s['seconds_left'] = 7
        cmd = self.cycle.command(s,s,local_advice(s),1)
        self.assertEqual(cmd.name,'确认出价')
        self.assertEqual(cmd.final_bid.value, 80_000)
        s['final_auction']['pending_bid']=None
        self.assertIsNone(self.cycle.command(s,s,{'action':'BID_FINAL','amount':80000},2))
