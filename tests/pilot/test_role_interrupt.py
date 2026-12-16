import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from auction_afk.pilot.app import AuctionAdvisorApp
from auction_afk.pilot.automation import AuctionCycle
from auction_afk.pilot.reader import ScreenReader
from auction_afk.pilot.settings import DEFAULTS
from lobby_fixtures import lobby_frame


class RoleAndRecoveryTests(unittest.TestCase):
    snap = {'match_id':'one','round':None}
    lobby = lobby_frame(balance=1000) | {'character':{'name':'叶瞬光','skill':'品类揭示'}}
    panel = dict(phase='CHARACTER_SELECT',pending_character='叶瞬光',pending_skill='品类揭示',
                 role_confirm=(1344,848),role_close=(1525,274), role_locked=False,
                 character_buttons={'雅':(785,476)})

    def command(self, cycle, screen, at=10.0):
        return cycle.command(screen,self.snap,{},at)

    def test_auto_uses_current_selection_and_closes_existing_dialog(self):
        c=AuctionCycle(DEFAULTS)
        self.assertEqual(self.command(c,self.lobby).name,'匹配')
        close=self.command(c,self.panel)
        self.assertEqual(c.refreshed_control(close,self.panel),(1525,274))
        self.assertIsNone(c.refreshed_control(close,self.panel | {'role_close':None}))

    def test_named_role_verifies_panel_pair_and_lobby_before_match(self):
        c=AuctionCycle(DEFAULTS | {'character':'雅'})
        self.assertEqual(self.command(c,self.lobby).name,'打开角色选择')
        choose=self.command(c,self.panel)
        self.assertEqual(c.refreshed_control(choose,self.panel),(785,476))
        named=self.panel | {'pending_character':'雅','pending_skill':'逐级揭示'}
        confirm=self.command(c,named)
        self.assertIsNone(c.refreshed_control(confirm,named | {'role_locked':True}))
        self.assertIsNone(c.refreshed_control(confirm,named | {'pending_skill':'品类揭示'}))
        self.assertIsNone(c.refreshed_control(confirm,named | {'pending_character':'叶瞬光'}))
        c.sent(confirm,11)
        self.assertFalse(c.role_matches_lobby(self.lobby))
        selected=self.lobby | {'character':{'name':'雅','skill':'逐级揭示'}}
        self.assertEqual(self.command(c,selected,12).name,'匹配')
        self.assertFalse(c.role_matches_lobby(self.lobby | {'character':{'name':'雅','skill':'品类揭示'}}))

    def test_locked_role_and_wrong_skill_do_not_confirm(self):
        for raw in [self.panel | {'role_locked':True}, self.panel | {'pending_skill':'逐级揭示'},
                    self.panel | {'role_confirm':None}]:
            with self.subTest(raw=raw):
                c=AuctionCycle(DEFAULTS | {'character':'叶瞬光'})
                self.assertIsNone(self.command(c,raw))
                self.assertIsNone(self.command(c,raw,17))
                self.assertTrue(c.stop_reason)

    def test_ready_requires_stable_visible_button_once_per_request(self):
        c=AuctionCycle(DEFAULTS)
        first=self.command(c,self.lobby)
        c.sent(first,10)
        popup={'phase':'MATCH_READY','ready_point':(1130,798),'ready_venue':'大众场'}
        self.assertIsNone(self.command(c,popup,11))
        stable=popup | {'ready_point':(1130,822)}
        self.assertIsNone(self.command(c,stable,12))
        ready=self.command(c,stable,12.5)
        self.assertEqual(ready.point,(1130,822))
        c.sent(ready,12.5)
        self.assertIsNone(self.command(c,stable,20))
        self.assertIsNone(self.command(c,{'phase':'WAITING_FOR_START'},21))

    def test_unknown_and_ambiguous_popups_never_click(self):
        c=AuctionCycle(DEFAULTS)
        for raw in [{'phase':'UNCERTAIN'}, {'phase':'FINAL_BID_TOO_LOW','confirm':None}]:
            self.assertIsNone(self.command(c,raw))
        dialog={'phase':'INTERRUPT','notice':'匹配已取消','ack':(960,660)}
        ack=self.command(c,dialog)
        self.assertIsNone(c.refreshed_control(ack,{'phase':'UNCERTAIN'}))
        self.assertIsNone(c.refreshed_control(ack,dialog | {'notice':'其他设备登录'}))
        c.sent(ack,10)
        self.assertIsNone(self.command(c,dialog,13))
        self.assertIsNone(self.command(c,{'phase':'INTERRUPT','notice':'登录已失效','ack':None},14))
        self.assertTrue(c.stop_reason)

    def test_unrelated_obtain_popup_requires_recent_matching_settlement(self):
        app=SimpleNamespace(memory=SimpleNamespace(match_id='one'), reward_context=None, unscoped_reward_saved=False)
        scope=lambda state,time: AuctionAdvisorApp.scope_reward_notice(app,state,time)
        preview={'phase':'REWARD_NOTICE','confirm':(965,758),'auction_currency':True}
        self.assertEqual(scope(preview,2)['phase'],'UNCERTAIN')
        self.assertEqual(scope(preview | {'lobby_reward':True},2)['reward_kind'],'daily_lobby')
        scope({'phase':'SETTLEMENT'},10)
        self.assertEqual(scope(preview | {'lobby_reward':True},10.5)['reward_kind'],'settlement')
        self.assertEqual(scope(preview | {'auction_currency':False},11)['phase'],'UNCERTAIN')
        self.assertEqual(scope(preview,12)['phase'],'LOOT_CONFIRM')
        self.assertEqual(scope(preview,25)['phase'],'UNCERTAIN')
        scope({'phase':'LOOT_SELECTION'},30)
        app.memory.match_id='another'
        self.assertEqual(scope(preview,31)['phase'],'UNCERTAIN')
        app.memory.match_id='one'
        scope({'phase':'LOBBY'},34)
        self.assertEqual(scope(preview,35)['phase'],'UNCERTAIN')

    def test_settlement_coin_notice_can_follow_loot_directly_or_after_confirmation(self):
        app = SimpleNamespace(memory=SimpleNamespace(match_id='one'), reward_context=None, unscoped_reward_saved=False)
        scope = lambda state, now: AuctionAdvisorApp.scope_reward_notice(app, state, now)
        reward = {'phase': 'REWARD_NOTICE', 'confirm': (978, 762), 'auction_currency': True, 'reward_amount': 214750}
        for intervening in (None, {'phase': 'INTERRUPT', 'loot_confirm': (1118, 680)}):
            scope({'phase': 'LOOT_SELECTION'}, 10)
            if intervening:
                scope(intervening, 11)
            self.assertEqual(scope(reward, 12)['reward_kind'], 'settlement')
        scope({'phase': 'INTERRUPT', 'notice': '未识别的游戏提示'}, 13)
        self.assertEqual(scope(reward, 14)['phase'], 'UNCERTAIN')

    def test_interrupt_recognizer_requires_known_message_and_one_safe_action(self):
        reader=object.__new__(ScreenReader)
        reader.line=Mock(return_value='匹配已取消，请重新匹配')
        reader.controls=Mock(return_value={'确认':(960,660)})
        check=lambda: reader._read_interrupt(None)
        self.assertEqual(check()['ack'],(960,660))
        reader.controls.return_value={'确认':(960,660),'知道了':(963,662)}
        self.assertIsNone(check()['ack'])
        reader.line.return_value='匹配超时，请支付后重试'
        self.assertIsNone(check()['ack'])
        reader.line.return_value='确认支付一万拍币'
        self.assertIsNone(check())

    def test_named_reward_receipt_and_waiting_queue(self):
        reader=object.__new__(ScreenReader)
        reader.line=Mock(return_value='获得')
        reader.controls=Mock(return_value={'确认':(979,762)})
        for labels,currency in ((['1991750','竞拍硬币'],True),(['加密母带'],False),
                                (['竞拍硬币','加密母带'],False),(['1991750'],False)):
            reader.lines=Mock(return_value=labels)
            state=reader._reward_notice(None)
            self.assertIs(state['auction_currency'],currency)
            self.assertEqual(state['confirm'],(979,762) if currency else None)
        reader.line=Mock(side_effect=['匹配中','取消匹配'])
        self.assertTrue(reader._center_matching(None))
        reader.line=Mock(side_effect=['匹配中','重新匹配'])
        self.assertFalse(reader._center_matching(None))
