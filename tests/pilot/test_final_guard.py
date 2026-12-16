import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

from auction_afk.pilot.app import AuctionAdvisorApp
from auction_afk.pilot.automation import AuctionCycle
from auction_afk.pilot.settings import DEFAULTS
from lobby_fixtures import lobby_frame


class SubmissionGuardTests(unittest.TestCase):
    """Exercise the real cycle and dispatch path with a scripted next frame."""

    def setUp(self):
        self.cycle = AuctionCycle(DEFAULTS)
        self.quote = dict(highest_bid=40_000, minimum_bid=60_000, step=20_000,
                          remaining_bids=5, is_leading=False, minimum_button=True,
                          confirm_button=True, pending_bid=60_000, submit_label='确认出价')
        self.raw = dict(phase='FINAL_AUCTION', round=4, seconds_left=9, balance=300_000,
                        final_auction=self.quote, ui_spent=5_000)
        self.reference = dict(low=160_000, high=160_000)
        self.snapshot = self.raw | dict(match_id='match', venue='大众场', venue_confirmed=True, hud_final_value=160_000,
                                        decision=dict(final_bid=dict(action='bid', walk_away_bid=100_000_000)),
                                        spent_this_match=55_000, ui_reference=self.reference,
                                        final_auction=dict(legal_bids=[60_000, 80_000, 100_000]),
                                        limits=dict(max_final_bid=100_000, min_profit=10_000, risk_reserve=10_000))
        self.live = self.quote | dict(seconds_left=9, balance=300_000, ui_spent=5_000,
                                     ui_reference=self.reference)
        self.reader = Mock()
        self.reader.blocks_background_click.return_value = False
        self.reader.read_final_submission.return_value = self.live
        self.controller = Mock()
        self.controller.screenshot.return_value = (0, object())
        self.controller.click.return_value = True
        self.host = SimpleNamespace(
            memory=SimpleNamespace(match_id='match', confirmed_venue='大众场', venue_conflict=False),
            settings={'automatic': True}, game_is_foreground=lambda: True, cycle=self.cycle,
            reader=self.reader, journal=Mock(), ctx=SimpleNamespace(
                controller=self.controller, run_context=SimpleNamespace(is_context_running=True)))
        self.host.sidecar_startup = Mock()
        self.host.sidecar_startup.decision.side_effect = lambda snap: snap.get('decision')
        self.host.sidecar_startup.final_estimate.side_effect = lambda snap: snap.get('hud_final_value')
        self.host.send_command = lambda command, snapshot, **options: AuctionAdvisorApp.send_command(
            self.host, command, snapshot, **options)

    def proposed(self, price=60_000):
        return self.cycle.command(self.raw, self.snapshot, {'action': 'BID_FINAL', 'amount': price}, now=100.0)

    def dispatch(self, command):
        self.assertIsNotNone(command)
        with patch('auction_afk.pilot.app.auction_log'):
            AuctionAdvisorApp.send_command(self.host, command, self.snapshot)

    def test_normal_final_bid_waits_for_the_window_on_both_frames(self):
        self.snapshot['final_bid_strategy'] = 'gradual'
        self.raw['seconds_left'] = self.snapshot['seconds_left'] = 25
        self.assertIsNone(self.proposed())
        self.raw['seconds_left'] = self.snapshot['seconds_left'] = 8
        command = self.proposed()
        self.dispatch(command)
        self.controller.click.assert_not_called()
        self.live['seconds_left'] = 7
        self.dispatch(command)
        self.controller.click.assert_called_once()

    def test_last_adjustment_immediately_rereads_fixed_amount_before_spending(self):
        self.snapshot['final_bid_strategy'] = 'gradual'
        self.raw['seconds_left'] = self.snapshot['seconds_left'] = 5
        self.quote.update(pending_bid=40_000, confirm_button=False, small_raise_button=True)
        self.snapshot['final_auction'] = self.quote | {'legal_bids':[60_000]}
        pre = self.live | self.quote | {'seconds_left':5}
        ready = self.live | {'seconds_left':4}
        command = self.proposed()
        self.assertEqual(command.name,'调高出价')
        self.reader.read_final_submission.side_effect = [pre, ready | {'highest_bid':60_000,'minimum_bid':80_000}]
        self.dispatch(command)
        self.assertEqual(self.controller.click.call_count,1)
        self.assertFalse(self.cycle.last_submitted_slot)
        self.reader.read_final_submission.side_effect = [pre, ready]
        self.dispatch(command)
        self.assertEqual(self.controller.click.call_count,3)
        self.assertEqual(self.cycle.last_submitted_slot.get('match'),5)

    def test_two_remaining_adjustments_use_fresh_frames_without_full_screen_pass(self):
        self.snapshot['final_bid_strategy'] = 'gradual'
        self.raw['seconds_left'] = self.snapshot['seconds_left'] = 5
        self.quote.update(pending_bid=40_000, confirm_button=False, small_raise_button=True)
        self.snapshot['final_auction'] = self.quote | {'legal_bids':[60_000,80_000]}
        self.live.update(self.quote, seconds_left=5)
        middle = self.live | {'pending_bid':60_000, 'seconds_left':4}
        ready = middle | {'pending_bid':80_000, 'confirm_button':True, 'seconds_left':3}
        self.reader.read_final_submission.side_effect = [self.live, middle, ready]
        self.dispatch(self.proposed(80_000))
        self.assertEqual(self.controller.click.call_count, 3)
        self.assertEqual(self.reader.read_final_submission.call_count, 3)
        self.assertEqual(self.cycle.last_submitted_slot.get('match'), 5)

    def test_early_first_bid_uses_narrow_headroom_and_rechecks_hud_budget(self):
        self.snapshot.update(final_bid_strategy='gradual', valuation_source='mixed', venue_confirmed=True,
                             hud_final_value=135_000)
        self.quote['own_bid'] = self.live['own_bid'] = 0
        command = self.proposed()
        self.host.sidecar_startup.final_estimate.side_effect = None
        self.host.sidecar_startup.final_estimate.return_value = 125_000
        self.dispatch(command)
        self.controller.click.assert_not_called()
        self.host.sidecar_startup.final_estimate.side_effect = None
        self.host.sidecar_startup.final_estimate.return_value = 135_000
        self.dispatch(command)
        self.controller.click.assert_called_once()
        self.quote['remaining_bids'] = 4
        self.assertIsNone(self.proposed())

    def test_public_follow_after_outbid_rechecks_latest_range_and_balance(self):
        self.snapshot.update(venue='大众场', venue_confirmed=True, final_bid_strategy='gradual',
                             valuation_source='mixed', hud_public_enabled=True,
                             hud_final_interval=(125_000, 135_000, 140_000))
        self.quote.update(own_bid=20_000, remaining_bids=4)
        self.live.update(self.quote)
        command = self.proposed()
        self.host.sidecar_startup.final_estimate.side_effect = None
        self.host.sidecar_startup.final_estimate.return_value = None
        self.dispatch(command)
        self.host.sidecar_startup.final_estimate.side_effect = None
        self.host.sidecar_startup.final_estimate.return_value = (80_000, 95_000, 110_000)
        self.dispatch(command)
        self.host.sidecar_startup.final_estimate.side_effect = None
        self.host.sidecar_startup.final_estimate.return_value = (125_000, 135_000, 140_000)
        self.live['balance'] = 59_999
        self.dispatch(command)
        self.controller.click.assert_not_called()
        self.live['balance'] = 300_000
        self.dispatch(command)
        self.controller.click.assert_called_once()

    def test_public_fast_raise_batches_four_steps_and_checks_only_the_completed_draft(self):
        self.snapshot.update(venue='大众场', venue_confirmed=True, final_bid_strategy='gradual',
                             valuation_source='mixed', hud_public_enabled=True,
                             hud_final_interval=(245_000, 280_000, 650_000), spent_this_match=0,
                             limits=dict(max_final_bid=240_000, min_profit=0, risk_reserve=50_000))
        self.quote.update(highest_bid=220_000, minimum_bid=240_000, step=20_000, pending_bid=160_000,
                          remaining_bids=4, own_bid=140_000, small_raise_button=True)
        self.raw['seconds_left'] = self.snapshot['seconds_left'] = 5
        self.snapshot['final_auction'] = self.quote | {'legal_bids':[240_000]}
        self.live.update(self.quote, seconds_left=5, ui_spent=0)
        self.snapshot['ui_spent'] = 0
        self.host.sidecar_startup.final_estimate.side_effect = None
        self.host.sidecar_startup.final_estimate.return_value = self.snapshot['hud_final_interval']
        self.reader.read_final_submission.side_effect = [self.live,
            self.live | {'pending_bid': 220_000, 'seconds_left': 4},
            self.live | {'pending_bid': 240_000, 'seconds_left': 4}]
        self.dispatch(self.proposed(240_000))
        self.assertEqual(self.controller.click.call_count, 5)
        self.assertEqual(self.reader.read_final_submission.call_count, 3)
        self.assertEqual(self.cycle.last_submitted_slot.get('match'), 4)

    def test_even_with_two_ticks_of_headroom_only_the_fixed_price_is_submitted(self):
        self.snapshot.update(venue='大众场', venue_confirmed=True, final_bid_strategy='gradual',
                             valuation_source='mixed', hud_public_enabled=True,
                             hud_final_interval=(190_000, 200_000, 210_000), balance=100_000)
        self.raw.update(balance=100_000, seconds_left=5)
        self.quote.update(step=20_000, highest_bid=40_000)
        self.live.update(balance=100_000, seconds_left=5, step=20_000, highest_bid=40_000)
        self.cycle.entry_token = ('match', None, 'LOBBY', '匹配', '大众场', 0, 120_000)
        self.assertEqual(self.proposed().name, '确认出价')
        self.snapshot['limits']['max_final_bid'] = 120_000
        self.assertEqual(self.proposed().name, '确认出价')
        self.snapshot['limits']['max_final_bid'] = None
        command = self.proposed()
        self.assertEqual(command.name, '确认出价')
        self.host.sidecar_startup.final_estimate.side_effect = None
        self.host.sidecar_startup.final_estimate.return_value = (80_000, 90_000, 95_000)
        self.dispatch(command)
        self.controller.click.assert_not_called()
        self.host.sidecar_startup.final_estimate.side_effect = None
        self.host.sidecar_startup.final_estimate.return_value = self.snapshot['hud_final_interval']
        self.dispatch(command)
        self.controller.click.assert_called_once()

    def enable_leading(self, venue='大众场', step=20_000):
        highest = 4 * step
        self.cycle.venue = venue
        self.host.memory = SimpleNamespace(match_id='match', confirmed_venue=venue, venue_conflict=False)
        self.snapshot.update(decision_mode='local', final_bid_strategy='gradual', venue=venue, venue_confirmed=True, hud_final_value=100 * step,
                             venue_conflict=False, limits=dict(max_final_bid=highest + 2 * step, min_profit=0, risk_reserve=0),
                             ui_reference=dict(low=100 * step, high=100 * step), spent_this_match=0, ui_spent=0,
                             balance=100 * step, seconds_left=28)
        rows = [dict(rank=i, amount=highest if i == 1 else 0, self=i == 1) for i in range(1, 5)]
        self.quote.update(highest_bid=highest, own_bid=highest, minimum_bid=highest + step, pending_bid=highest,
                          step=step, remaining_bids=4, is_leading=True, submit_label='已领先', confirm_button=False,
                          bid_ranking=rows, small_raise_button=True, large_step=step * 5)
        self.raw.update(balance=self.snapshot['balance'], ui_spent=0, seconds_left=28)
        self.snapshot['final_auction'] = self.quote | {'legal_bids': []}
        self.live = self.quote | dict(seconds_left=28, balance=self.raw['balance'], ui_spent=0,
                                     ui_reference=self.snapshot['ui_reference'])
        self.reader.read_final_submission.return_value = self.live

    def prepare(self):
        return self.cycle.command(self.raw, self.snapshot, {'action': 'WAIT', 'amount': None}, now=100.0)

    def test_leading_prepares_two_steps_without_paying_or_repeating_unobserved_click(self):
        self.enable_leading()
        first = self.prepare()
        self.assertEqual((first.name, first.point, first.leading_draft.target), ('领先预调出价', (1481, 840), 120_000))
        self.assertFalse(first.spend_once)
        self.assertIsNone(first.final_bid)
        self.dispatch(first)
        self.assertIsNone(self.prepare())
        self.dispatch(first)
        self.controller.click.assert_called_once()
        self.quote['pending_bid'] = self.live['pending_bid'] = 100_000
        second = self.prepare()
        self.assertEqual((second.leading_draft.before, second.leading_draft.target), (100_000, 120_000))
        self.dispatch(second)
        self.assertEqual(self.controller.click.call_count, 2)
        self.quote['pending_bid'] = self.live['pending_bid'] = 120_000
        self.assertIsNone(self.prepare())
        self.assertFalse(self.cycle.last_submitted_slot)
        self.assertFalse(self.cycle.paid)
        self.quote.update(highest_bid=100_000, minimum_bid=120_000, is_leading=False,
                          confirm_button=True, submit_label='确认出价',
                          bid_ranking=[dict(rank=1, amount=100_000, self=False), dict(rank=2, amount=80_000, self=True),
                                       dict(rank=3, amount=0, self=False), dict(rank=4, amount=0, self=False)])
        self.snapshot['final_auction'] = self.quote | {'legal_bids':[120_000]}
        self.raw['seconds_left'] = self.snapshot['seconds_left'] = self.live['seconds_left'] = 7
        command = self.proposed(120_000)
        self.assertEqual(command.final_bid.value, 120_000)
        self.live.update(self.quote)
        self.live.update(highest_bid=120_000, minimum_bid=140_000)
        self.dispatch(command)
        self.assertEqual(self.controller.click.call_count, 2)
        self.live.update(self.quote)
        self.dispatch(command)
        self.assertEqual(self.controller.click.call_count, 3)

    def test_leading_uses_current_venue_step_and_only_affordable_drafts(self):
        for venue, step in [('大众场', 20_000), ('新贵场', 250_000), ('富豪场', 500_000)]:
            with self.subTest(venue=venue):
                self.enable_leading(venue, step)
                self.snapshot['limits']['max_final_bid'] = 6 * step - 1
                self.assertEqual(self.prepare().leading_draft.target, 5 * step)
                self.snapshot['limits']['max_final_bid'] = 5 * step - 1
                self.assertIsNone(self.prepare())
                self.quote['step'] = None
                self.snapshot['limits']['max_final_bid'] = 6 * step
                self.assertIsNone(self.prepare())

    def test_unaccepted_leading_tap_allows_one_stable_trailing_adjustment(self):
        self.enable_leading()
        first = self.prepare()
        self.cycle.sent(first, 100.0)
        self.quote.update(is_leading=False, submit_label='请提高出价', highest_bid=100_000, minimum_bid=120_000,
                          bid_ranking=[dict(rank=1, amount=100_000, self=False), dict(rank=2, amount=80_000, self=True),
                                       dict(rank=3, amount=0, self=False), dict(rank=4, amount=0, self=False)])
        self.snapshot['final_auction'] = self.quote | {'legal_bids':[120_000]}
        advice = dict(action='BID_FINAL', amount=120_000)
        def follow_at(now):
            return self.cycle.command(self.raw, self.snapshot, advice, now)
        self.assertIsNone(follow_at(100.6))
        self.assertIsNone(follow_at(101.0))
        retry = follow_at(101.6)
        self.assertEqual(retry.name, '调高出价')
        self.live.update(self.quote)
        self.dispatch(retry)
        self.controller.click.assert_called_once()
        self.assertIsNone(follow_at(105.0))
        self.quote['pending_bid'] = self.live['pending_bid'] = 100_000
        self.assertEqual(follow_at(106.0).name, '调高出价')
        self.quote.update(pending_bid=120_000, confirm_button=True, submit_label='确认出价')
        self.raw['seconds_left'] = self.snapshot['seconds_left'] = 7
        self.assertEqual(follow_at(107.0).final_bid.value, 120_000)

    def test_leading_requires_consistent_venue_rank_controls_and_live_amounts(self):
        self.enable_leading()
        cmd = self.prepare()
        for changes in (dict(step=None), dict(step=250_000), dict(large_step=500_000), dict(highest_bid=100_000),
                        dict(own_bid=60_000), dict(submit_label='确认出价'), dict(remaining_bids=0),
                        dict(remaining_bids=3), dict(small_raise_button=False), dict(remaining_bids=None),
                        dict(bid_ranking=[]), dict(is_leading=False), dict(seconds_left=1),
                        dict(pending_bid=100_000), dict(ui_spent=1), dict(balance=99_999)):
            with self.subTest(changes=changes):
                self.reader.read_final_submission.return_value = self.live | changes
                self.dispatch(cmd)
                self.controller.click.assert_not_called()
        self.reader.read_final_submission.return_value = self.live
        self.dispatch(replace(cmd, point=(1648, 1030)))
        self.dispatch(replace(cmd, leading_draft=None))
        self.host.memory.confirmed_venue = '新贵场'
        self.dispatch(cmd)
        self.controller.click.assert_not_called()
        self.snapshot['venue_confirmed'] = False
        self.assertIsNone(self.prepare())
        self.snapshot.update(venue_confirmed=True, venue_conflict=True)
        self.assertIsNone(self.prepare())
        self.snapshot.update(venue_conflict=False, venue='新贵场')
        self.assertIsNone(self.prepare())
        self.snapshot['venue'] = '大众场'
        self.cycle.final_bid_strategy = 'one_shot'
        self.assertIsNone(self.prepare())
        self.cycle.final_bid_strategy = 'gradual'
        self.cycle.lie_flat = True
        self.assertIsNone(self.prepare())

    def test_leading_rechecks_active_venue_model_cap_on_both_observations(self):
        self.enable_leading()
        model = self.snapshot['decision'] | dict(venue_cap=110_000)
        self.snapshot['decision'] = model
        cmd = self.prepare()
        self.assertEqual(cmd.leading_draft.target, 100_000)
        with patch.object(self.host.sidecar_startup, 'decision') as read:
            for new in (None, model | {'venue_cap':99_999}, model | {'arena':'tycoon'}):
                read.return_value = new
                self.dispatch(cmd)
                self.controller.click.assert_not_called()
            read.return_value = model
            self.dispatch(cmd)
            self.controller.click.assert_called_once()

    def test_only_verified_draft_can_be_submitted_once(self):
        command = self.proposed()
        self.assertEqual(command.name, '确认出价')
        self.dispatch(replace(command, name='最低出价', point=(1318, 1030)))
        self.dispatch(replace(command, point=(1318, 1030)))
        self.dispatch(replace(command, final_bid=None))
        self.controller.click.assert_not_called()
        self.dispatch(command)
        self.dispatch(command)
        self.controller.click.assert_called_once()
        self.assertEqual(self.reader.read_final_submission.call_count, 1)
        self.assertIsNone(self.proposed())

    def dispatch_opening_for_rejection(self, success=True):
        self.snapshot.update(round=2, venue='大众场', venue_confirmed=True, venue_conflict=False,
                             hud_final_value=500_000, decision_mode='local',
                             ui_reference={'low':500_000,'high':500_000}, spent_this_match=1000, ui_spent=1000,
                             limits={'max_final_bid':200_000,'min_profit':5000,'risk_reserve':35000})
        self.raw.update(round=2, ui_spent=1000)
        self.quote.update(highest_bid=0, minimum_bid=80_000, step=20_000, pending_bid=80_000, own_bid=0,
                          bid_ranking=[{'rank':i,'self':i==1,'amount':0} for i in range(1,5)])
        self.snapshot['final_auction'] = self.quote | {'legal_bids':[80_000]}
        self.live.update(self.quote, ui_spent=1000, ui_reference=self.snapshot['ui_reference'])
        self.controller.click.return_value = success
        with patch('auction_afk.pilot.app.monotonic',return_value=100):
            self.dispatch(self.proposed(80_000))
        self.assertEqual(self.cycle.last_submitted_slot['match'],5)
        self.controller.click.return_value = True

    def dismiss_low_modal(self, now=101, text='出价过低，请按最新价格重新出价'):
        raw = {'phase':'FINAL_BID_TOO_LOW', 'confirm':(962,660)}
        s = self.snapshot | {'phase':'FINAL_BID_TOO_LOW'}
        cmd = self.cycle.command(raw,s,{'action':'WAIT','amount':None},now)
        self.reader.read.return_value = raw
        self.reader.line.return_value = text
        self.controller.reset_mock()
        if cmd:
            with patch('auction_afk.pilot.app.normalized_frame',return_value=object()), patch('auction_afk.pilot.app.monotonic',return_value=now):
                self.dispatch(cmd)

    def observe_new_offer(self, index, now, own=0, slots=5, match='match'):
        self.quote.update(highest_bid=100_000,minimum_bid=120_000,own_bid=own,remaining_bids=slots,step=20_000,
                          pending_bid=120_000,submit_label='确认出价',confirm_button=True,is_leading=False,
                          bid_ranking=[{'rank':i,'amount':100_000 if i==1 else own if i==2 else 0,
                                        'self':i==2} for i in range(1,5)])
        self.snapshot['final_auction'] = self.quote | {'legal_bids':[120_000]}
        s = self.snapshot | {'match_id':match,'request_id':index}
        return self.cycle.command(self.raw,s,{'action':'BID_FINAL','amount':120_000},now)

    def test_explicit_refusal_two_distinct_stable_boards_release_only_new_confirmation(self):
        self.dispatch_opening_for_rejection()
        self.dismiss_low_modal()
        self.assertIsNone(self.observe_new_offer('a',102))
        self.assertIsNone(self.observe_new_offer('a',102.3))  # same frame reused
        self.assertIsNone(self.observe_new_offer('b',102.1))  # tighter than two fresh captures
        retry = self.observe_new_offer('c',103)
        self.assertEqual((retry.name,retry.final_bid.value),('确认出价',120_000))
        self.assertTrue(any(t[4:] == (80_000,0,5) for t in self.cycle.paid))
        self.live.update(self.quote)
        with patch('auction_afk.pilot.app.monotonic',return_value=103):
            self.dispatch(retry)
        self.assertEqual(self.cycle.last_submitted_slot['match'],5)
        self.assertIsNone(self.cycle.rejection_watch)  # another modal cannot resurrect this slot

    def test_refusal_missing_stale_ambiguous_or_post_price_changed_keeps_lock(self):
        for case in ('no popup','late','abbreviated text','lost mouse acknowledgement','accepted price',
                     'other match','no affordable quote','duplicate modal after board'):
            with self.subTest(case=case):
                self.setUp()
                self.dispatch_opening_for_rejection(success=case!='lost mouse acknowledgement')
                if case != 'no popup':
                    self.dismiss_low_modal(now=108 if case=='late' else 101,
                                           text='重新出价' if case=='abbreviated text' else '出价过低，请按最新价格重新出价')
                if case=='no affordable quote':
                    self.snapshot['limits']['max_final_bid']=116_242
                args = dict(own=80_000 if case=='accepted price' else 0)
                if case=='other match':
                    self.observe_new_offer('other',102,match='another')
                self.assertIsNone(self.observe_new_offer('a',109 if case=='late' else 102,**args))
                if case=='duplicate modal after board':
                    self.dismiss_low_modal(103)
                self.assertIsNone(self.observe_new_offer('b',110 if case=='late' else 104,**args))
                self.assertEqual(self.cycle.last_submitted_slot['match'],5)

    def test_exact_pending_value_uses_only_confirm(self):
        self.quote['pending_bid'] = self.live['pending_bid'] = 80_000
        command = self.proposed(80_000)
        self.assertEqual(command.final_bid.value, 80_000)
        self.assertEqual(command.name, '确认出价')
        self.live['confirm_button'] = False
        self.dispatch(command)
        self.controller.click.assert_not_called()
        self.live['confirm_button'] = True
        self.dispatch(command)
        self.controller.click.assert_called_once()

    def test_final_button_rechecks_current_model_and_latest_costs(self):
        prediction = self.snapshot['decision'] | dict(venue_cap=140_000)
        self.snapshot['decision'] = prediction
        command = self.proposed()
        with patch.object(self.host.sidecar_startup, 'decision', return_value=None) as read:
            self.dispatch(command)
            self.controller.click.assert_not_called()
            read.return_value = prediction
            self.live['ui_spent'] = 11_000
            self.dispatch(command)
            self.controller.click.assert_not_called()
            self.live['ui_spent'] = 5_000
            self.dispatch(command)
            self.controller.click.assert_called_once()

    def test_adjust_draft_rechecks_same_final_phase_and_quote(self):
        self.quote.update(pending_bid=60_000, small_raise_button=True)
        self.snapshot['final_auction'].update(self.quote)
        command = self.proposed(80_000)
        self.assertEqual(command.name, '调高出价')
        live = self.live | self.quote
        for new_frame in (None, live | {'small_raise_button':False}, live | {'is_leading':True},
                          live | {'highest_bid':80_000}, live | {'remaining_bids':0}, live | {'seconds_left':0}):
            self.reader.read_final_submission.return_value = new_frame
            self.dispatch(command)
            self.controller.click.assert_not_called()
        self.reader.read_final_submission.return_value = live
        self.dispatch(command)
        self.controller.click.assert_called_once()

    def test_no_button_substitution_when_new_frame_changes(self):
        self.quote.update(pending_bid=40_000, minimum_button=True, small_raise_button=False)
        self.assertIsNone(self.proposed())
        self.quote['pending_bid'] = 60_000
        command = self.proposed()
        for changes in ({'pending_bid':80_000}, {'submit_label':'出价'}, {'confirm_button':False}):
            self.reader.read_final_submission.return_value = self.live | changes
            self.dispatch(command)
            self.controller.click.assert_not_called()

    def test_opponent_raising_at_hard_cap_cannot_trigger_dynamic_bid(self):
        self.snapshot.update(hud_final_value=500_000, ui_reference=dict(low=500_000, high=500_000), spent_this_match=0,
                             ui_spent=0, limits=dict(max_final_bid=200_000, min_profit=0, risk_reserve=0))
        self.raw['ui_spent'] = 0
        self.quote.update(highest_bid=180_000, minimum_bid=200_000, pending_bid=140_000,
                          step=20_000, large_step=100_000, small_raise_button=True, large_raise_button=True,
                          confirm_button=False, submit_label='请提高出价')
        self.snapshot['final_auction'] = self.quote | {'legal_bids':[200_000]}
        for draft in (140_000, 160_000, 180_000):
            self.quote['pending_bid'] = draft
            command = self.proposed(200_000)
            self.assertEqual(command.name, '调高出价')
            self.assertIsNone(command.final_bid)
        self.quote.update(pending_bid=200_000, confirm_button=True, submit_label='确认出价')
        command = self.proposed(200_000)
        self.assertEqual((command.name, command.final_bid.value), ('确认出价', 200_000))
        self.reader.read_final_submission.return_value = self.quote | dict(highest_bid=200_000, minimum_bid=220_000,
            balance=300_000, seconds_left=7, ui_spent=0, ui_reference=self.snapshot['ui_reference'])
        self.dispatch(command)
        self.controller.click.assert_not_called()
        self.quote.update(highest_bid=200_000, minimum_bid=220_000, pending_bid=220_000)
        self.snapshot['final_auction']['legal_bids'] = [220_000]
        self.assertIsNone(self.proposed(220_000))

    def test_changed_wallet_spend_estimate_or_deadline_blocks_dispatch(self):
        command = self.proposed()
        # The old cap was 85k. An extra 26k of spending lowers it to 59k.
        for change in [dict(ui_spent=31_000), dict(ui_spent=None), dict(ui_spent=0),
                       dict(balance=59_999), dict(ui_reference={'low': 50_000, 'high': 60_000}),
                       dict(ui_reference=None), dict(seconds_left=0), dict(highest_bid=60_000),
                       dict(step=250_000)]:
            with self.subTest(change=change):
                self.reader.read_final_submission.return_value = self.live | change
                self.dispatch(command)
                self.controller.click.assert_not_called()
        self.reader.read_final_submission.return_value = self.live | {'ui_spent': 30_000}
        self.dispatch(command)
        self.controller.click.assert_called_once()  # equality to the 60k remaining cap

    def test_leading_and_remaining_must_be_unambiguous_on_both_frames(self):
        command = self.proposed()
        for field, values in [('is_leading', [True, None]), ('remaining_bids', [None, 0, 6])]:
            for value in values:
                with self.subTest(field=field, value=value):
                    self.reader.read_final_submission.return_value = self.live | {field: value}
                    self.dispatch(command)
                    self.controller.click.assert_not_called()
                    original = self.quote[field]
                    self.quote[field] = value
                    self.assertIsNone(self.proposed())
                    self.quote[field] = original
        self.reader.read_final_submission.return_value = self.live | {'remaining_bids': 4}
        self.dispatch(command)
        self.controller.click.assert_not_called()

    def test_uncertain_click_waits_for_lower_allowance_even_when_rank_price_changes(self):
        self.controller.click.return_value = False
        self.dispatch(self.proposed())
        self.quote.update(highest_bid=60_000, minimum_bid=80_000, pending_bid=80_000)
        self.assertIsNone(self.proposed(80_000))
        self.quote['remaining_bids'] = 4
        self.live.update(self.quote)
        self.dispatch(self.proposed(80_000))
        self.assertEqual(self.controller.click.call_count, 2)

    def test_proven_foreground_failure_does_not_consume_bid(self):
        self.controller.background_mode = False
        self.controller.click.return_value = False
        command = self.proposed()
        self.dispatch(command)
        self.assertNotIn('match', self.cycle.last_submitted_slot)
        self.controller.click.return_value = True
        self.dispatch(command)
        self.assertEqual(self.controller.click.call_count, 2)
        self.assertEqual(self.cycle.last_submitted_slot['match'], 5)

    def test_rising_highest_reuses_still_legal_prepared_amount_at_one_second(self):
        self.quote['pending_bid'] = 80_000
        self.raw['seconds_left'] = self.snapshot['seconds_left'] = 1
        self.live.update(seconds_left=1, highest_bid=60_000, minimum_bid=80_000, pending_bid=80_000)
        self.dispatch(self.proposed(80_000))
        self.controller.click.assert_called_once()

    def test_stale_ocr_or_focus_loss_prevents_mouse_input(self):
        command = self.proposed()
        with patch('auction_afk.pilot.app.monotonic', side_effect=[10.0, 15.0]):
            self.dispatch(command)
        self.controller.click.assert_not_called()
        self.host.game_is_foreground = Mock(side_effect=[True, True, True, False])
        self.dispatch(command)
        self.controller.click.assert_not_called()
        self.host.game_is_foreground = lambda: True
        self.host.settings['automatic'] = False
        self.dispatch(command)
        self.controller.click.assert_not_called()

    def test_dividend_mode_refuses_paid_actions_and_paid_entry(self):
        forged = self.proposed()
        self.host.cycle = self.cycle = AuctionCycle(DEFAULTS | {'decision_mode': 'lie_flat'})
        self.dispatch(forged)
        self.controller.click.assert_not_called()
        for phase, action in [('CLUE_PURCHASE', 'BUY_CLUE'), ('CLUE_AUCTION', 'BID_CLUE'),
                              ('PUBLIC_CLUE', 'EARLY_AUCTION'), ('FINAL_AUCTION', 'BID_FINAL')]:
            with self.subTest(phase=phase):
                cmd = self.cycle.command(self.raw | {'phase': phase}, self.snapshot, {'action': action, 'amount': 1}, 100)
                self.assertIsNone(cmd)
        lobby = lobby_frame(balance=300_000) | {'character': {'name': '叶瞬光'}}
        self.assertIsNone(self.cycle.command(lobby | {'entry_fee': 1}, self.snapshot, {}, 100))
        cmd = self.cycle.command(lobby | {'entry_fee': 0}, self.snapshot, {}, 100)
        self.assertEqual(cmd.name, '匹配')
        self.assertFalse(cmd.spend_once)

    def test_dividend_continue_requires_same_button_on_consecutive_frames(self):
        self.host.cycle = self.cycle = AuctionCycle(DEFAULTS | {'decision_mode': 'lie_flat'})
        raw = self.raw | {'phase': 'PUBLIC_CLUE', 'continue_button': True}
        command = self.cycle.command(raw, self.snapshot, {}, 100.0)
        self.assertEqual(command.name, '继续')
        self.reader.read_continue_seconds.return_value = None
        self.dispatch(command)
        self.reader.read_continue_seconds.assert_called_once_with(
            self.controller.screenshot.return_value[1], 'PUBLIC_CLUE', 4)
        self.controller.click.assert_not_called()
        self.reader.read_continue_seconds.return_value = 0
        self.dispatch(command)
        self.controller.click.assert_not_called()
        self.reader.read_continue_seconds.return_value = 4
        self.dispatch(command)
        self.controller.click.assert_called_once()

    def test_lobby_flash_after_ready_cannot_requeue_and_cancellation_can_recover(self):
        lobby = lobby_frame()
        start = self.cycle.command(lobby, self.snapshot, {}, 100.0)
        self.cycle.sent(start, 100.0)
        popup = {'phase': 'MATCH_READY', 'ready_point': (1130, 821), 'ready_venue': '大众场'}
        self.assertIsNone(self.cycle.command(popup, self.snapshot, {}, 100.5))
        ready = self.cycle.command(popup, self.snapshot, {}, 101)
        self.cycle.sent(ready, 101.0)
        self.assertIsNone(self.cycle.command(lobby, self.snapshot, {}, 102.0))
        self.assertIsNone(self.cycle.command({'phase': 'WAITING_FOR_START'}, self.snapshot, {}, 103.0))
        self.assertIsNone(self.cycle.command(lobby, self.snapshot, {}, 129.0))  # another single-frame flash
        self.assertIsNone(self.cycle.command(lobby, self.snapshot, {}, 135.0))
        self.assertEqual(self.cycle.command(lobby, self.snapshot, {}, 138.0).name, '匹配')

    def test_paid_requeue_requires_observed_queue_and_restored_wallet(self):
        lobby = lobby_frame('新贵场', 50000)
        for observed_queue, returned_wallet, should_retry in [
                (False, 200_000, False), (True, 150_000, False), (True, 200_000, True)]:
            with self.subTest(observed_queue=observed_queue, returned_wallet=returned_wallet):
                cycle = AuctionCycle(DEFAULTS | {'venue': '新贵场'})
                start = cycle.command(lobby, self.snapshot, {}, 100.0)
                cycle.sent(start, 100.0)
                if observed_queue:
                    cycle.command({'phase': 'MATCHING'}, self.snapshot, {}, 101.0)
                returned = lobby | {'lobby_balance': returned_wallet}
                self.assertIsNone(cycle.command(returned, self.snapshot, {}, 102.0))
                retry = cycle.command(returned, self.snapshot, {}, 111.0)
                self.assertEqual(retry is not None, should_retry)
                self.assertEqual(cycle.stop_reason is None, should_retry)

    def test_result_animation_waits_for_stable_balanced_four_seat_settlement(self):
        partial = dict(box_value=33_800, winner_total_cost=86_400, winner_net=-52_600,
                       personal_net=None, won=False, other_net_by_seat={'1P':None, '3P':None, '4P':None})
        complete = dict(box_value=371_050, winner_total_cost=86_400, winner_net=284_650,
                        personal_net=0, won=False, other_net_by_seat={'1P':0, '3P':-7000, '4P':-5500})
        raw = dict(phase='SETTLEMENT', next=True, settlement_next_point=(963,915), settlement=partial)
        for when in (100.0,105.0,107.0):
            self.assertIsNone(self.cycle.command(raw, self.snapshot, {}, when))
            self.assertEqual(self.cycle.count, 0)
        raw['settlement'] = complete
        self.assertIsNone(self.cycle.command(raw, self.snapshot, {}, 108.0))
        self.assertIsNone(self.cycle.command(raw | {'settlement_audit_mismatch': True}, self.snapshot, {}, 109.0))
        self.assertEqual(self.cycle.command(raw, self.snapshot, {}, 110.0).name, '结算下一步')
        self.assertEqual((self.cycle.count, self.cycle.known_net_count, self.cycle.last_result.personal_net), (1, 1, 0))

    def test_unknown_stalled_settlement_stops_on_page(self):
        raw = dict(phase='SETTLEMENT', next=True, settlement={})
        self.assertIsNone(self.cycle.command(raw, self.snapshot, {}, 100.0))
        self.assertIsNone(self.cycle.command(raw, self.snapshot, {}, 129.0))
        self.assertIsNone(self.cycle.command(raw, self.snapshot, {}, 131.0))
        self.assertIn('保留结算页', self.cycle.stop_reason)
        self.assertEqual(self.cycle.count, 0)

    def test_later_verified_settlement_corrects_unread_manual_carryout_only_once(self):
        self.cycle.command({'phase':'LOOT_SELECTION'}, self.snapshot, {}, 100)
        self.assertEqual((self.cycle.count, self.cycle.known_net_count), (1, 0))
        raw = dict(phase='SETTLEMENT', next=True, settlement_next_point=(963,915),
                   settlement=dict(box_value=1000, winner_total_cost=1200, winner_net=-200,
                                   personal_net=50, won=False, other_net_by_seat={'1P':50, '3P':50, '4P':50}))
        for when in (132.0,133.0,134.0):
            self.cycle.command(raw, self.snapshot, {}, when)
        self.assertEqual((self.cycle.count, self.cycle.known_net_count, self.cycle.total_net), (1,1,50))

    def test_long_animation_keeps_waiting_while_the_box_value_is_increasing(self):
        raw = dict(phase='SETTLEMENT', next=True, settlement_next_point=(963,915))
        for seconds, value in [(100,500), (120,55_000), (129,215_000), (132,265_200)]:
            progress = {'box_value':value,'personal_net':None}
            self.assertIsNone(self.cycle.command(raw | {'settlement':progress}, self.snapshot, {}, seconds))
        complete = dict(box_value=265_200,winner_total_cost=601_000,winner_net=-335_800,
                        personal_net=81_950,won=False,other_net_by_seat={'1P':81_950,'2P':81_450,'4P':52_950})
        result = raw | {'settlement':complete}
        self.assertIsNone(self.cycle.command(result,self.snapshot,{},133))
        self.assertEqual(self.cycle.command(result,self.snapshot,{},133.5).name,'结算下一步')
        self.assertEqual(self.cycle.total_net,81_950)


if __name__ == '__main__':
    unittest.main()
