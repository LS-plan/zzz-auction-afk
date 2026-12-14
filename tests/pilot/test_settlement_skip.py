import unittest

from auction_afk.pilot.automation import AuctionCycle, LOOT_ACTIONS, SETTLEMENT_NEXT
from auction_afk.pilot.settings import DEFAULTS


class SettlementControlTests(unittest.TestCase):
    def setUp(self):
        self.cycle = AuctionCycle(DEFAULTS | {'decision_mode':'lie_flat'})
        self.snap = {'match_id':'paid','round':4}
        self.partial = dict(box_value=2_403,winner_total_cost=273_000,winner_net=-270_597,
                            personal_net=None,won=False,other_net_by_seat={'1P':None,'3P':None,'4P':None})
        self.rolling = dict(phase='SETTLEMENT', next=True, settlement_next_point=(963,915),
                            revealed_cells_while_animating=9, settlement=self.partial)
        self.full = self.rolling | {'revealed_cells_while_animating':None,
                                    'settlement':dict(box_value=232_450,winner_total_cost=273_000,winner_net=-40_550,
                                                      personal_net=8_137,won=False,other_net_by_seat={'1P':8137,'3P':8137,'4P':10137})}

    def test_wait_for_reveal_then_verify_and_exit_once(self):
        self.assertIsNone(self.cycle.command(self.rolling,self.snap,{},3.0))
        self.assertEqual(self.cycle.count, 0)
        self.assertIsNone(self.cycle.command(self.rolling | {'settlement':self.partial | {'box_value':5000}}, self.snap,{},4))
        self.assertIsNone(self.cycle.command(self.full,self.snap,{},5))
        leave=self.cycle.command(self.full,self.snap,{},6)
        self.assertEqual((leave.name,self.cycle.total_net),(SETTLEMENT_NEXT,8137))
        self.cycle.sent(leave,6.0)
        self.assertIsNone(self.cycle.command(self.full,self.snap,{},8))
        self.assertIsNone(self.cycle.settlement_click_point(leave,self.full))

    def test_screen_change_cancels_verified_exit(self):
        self.cycle.command(self.full,self.snap,{},1)
        leave=self.cycle.command(self.full,self.snap,{},2)
        for changed in (self.rolling,self.full | {'phase':'LOOT_SELECTION'},
                        self.full | {'panel':'TABLE'},self.full | {'next':False},
                        self.full | {'settlement_next_point':(1120,865)},
                        self.full | {'settlement_audit_mismatch':True}):
            with self.subTest(changed=changed):
                self.assertIsNone(self.cycle.settlement_click_point(leave,changed))

    def test_start_on_an_already_revealed_screen_waits_for_ledger(self):
        self.assertIsNone(self.cycle.command(self.full,self.snap,{},1))
        leave=self.cycle.command(self.full,self.snap,{},2)
        self.assertEqual(leave.name, SETTLEMENT_NEXT)
        changed=self.full | {'settlement':self.full['settlement'] | {'personal_net':None}}
        self.assertIsNone(self.cycle.settlement_click_point(leave,changed))
        self.assertIsNone(self.cycle.settlement_click_point(leave,self.full | {'phase':'LOOT_CONFIRM'}))

    def test_coin_conversion_requires_opt_in_and_follows_verified_win(self):
        loot = {'phase': 'LOOT_SELECTION', 'confirm_label': LOOT_ACTIONS[0],
                'loot_next': (1130, 862), 'loot': [{'selected': False}]}
        prompt = {'phase': 'INTERRUPT', 'action': 'keep_loot', 'notice': '未选择任何物品',
                  'message': '未选择任何物品将转化为竞拍硬币', 'loot_confirm': (1118, 680)}
        for enabled, won in [(False, True), (True, False), (True, True)]:
            with self.subTest(enabled=enabled, won=won):
                cycle = AuctionCycle(DEFAULTS | {'auto_convert_loot': enabled})
                result = self.full['settlement']
                if won:
                    result = result | {'won': True, 'personal_net': result['winner_net'],
                                       'other_net_by_seat': {'2P': 8137, '3P': 8137, '4P': 10137}}
                full = self.full | {'settlement': result}
                cycle.command(full, self.snap, {}, 1)
                settle = cycle.command(full, self.snap, {}, 2)
                self.assertEqual(settle.name, SETTLEMENT_NEXT)
                self.assertIsNone(cycle.loot_button('paid', loot, 3))
                cycle.sent(settle, 3)
                self.assertIsNone(cycle.loot_button('paid', prompt, 4))
                command = cycle.command(loot, self.snap, {}, 4)
                if not (enabled and won):
                    self.assertIsNone(command)
                    continue
                self.assertEqual(command.name, LOOT_ACTIONS[0])
                self.assertEqual(cycle.refreshed_control(command, loot, 4), loot['loot_next'])
                selected = loot | {'loot': [{'selected': True}]}
                self.assertIsNone(cycle.refreshed_control(command, selected, 4))
                store = loot | {'confirm_label': '放入仓库'}
                self.assertIsNone(cycle.refreshed_control(command, store, 4))
                cycle.sent(command, 5)
                self.assertIsNone(cycle.command(loot, self.snap, {}, 6))
                confirm = cycle.command(prompt, self.snap, {}, 7)
                self.assertEqual(confirm.name, LOOT_ACTIONS[1])
                self.assertEqual(cycle.refreshed_control(confirm, prompt, 8), prompt['loot_confirm'])
                self.assertIsNone(cycle.refreshed_control(confirm, prompt | {'message': '不同的确认提示'}, 8))
                self.assertIsNone(cycle.refreshed_control(confirm, prompt, 18))
                cycle.sent(confirm, 8)
                self.assertIsNone(cycle.command(prompt, self.snap, {}, 9))
                self.assertIsNone(cycle.stop_reason)
                reward = {'phase': 'LOOT_CONFIRM', 'reward_kind': 'settlement',
                          'reward_amount': 200_000, 'confirm': (960, 750)}
                self.assertEqual(cycle.command(reward, self.snap, {}, 10).name, '确认获得')

    def test_unsold_four_seats_count_once_without_a_winning_price(self):
        from auction_afk.pilot.automation import settlement_revealed
        row = dict(sold=False,won=False,box_value=386850,personal_net=0,winner_total_cost=None,winner_net=None,
                   other_net_by_seat={"1P":0,"2P":0,"3P":-32700,"4P":-900})
        raw = self.full | {"settlement":row}
        self.assertTrue(settlement_revealed(row))
        for change in (dict(winner_total_cost=386850),dict(hammer_price=0),dict(won=True),dict(personal_net=-900),
                       dict(other_net_by_seat={"1P":0,"2P":0,"3P":-32700}),dict(personal_net=None)):
            self.assertFalse(settlement_revealed(row|change))
        self.assertIsNone(self.cycle.command(raw,self.snap,{},5))
        cmd=self.cycle.command(raw,self.snap,{},6)
        self.assertEqual((cmd.name,self.cycle.total_net,self.cycle.count),(SETTLEMENT_NEXT,0,1))
        self.cycle.sent(cmd,6)
        self.assertIsNone(self.cycle.command(raw,self.snap,{},8))
        self.assertFalse(self.cycle.stop_reason)

    def test_explicit_unsold_with_unverified_personal_accounts_holds_the_screen(self):
        raw={'phase':'SETTLEMENT','next':False,'settlement':{'sold':False,'personal_net':None}}
        self.assertIsNone(self.cycle.command(raw,self.snap,{},0))
        self.assertIsNone(self.cycle.command(raw,self.snap,{},8))
        self.assertIn('流拍',self.cycle.stop_reason)
        self.assertEqual(self.cycle.count,0)
