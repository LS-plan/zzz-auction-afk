import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from auction_afk.pilot.app import AuctionAdvisorApp
from auction_afk.pilot.host_recovery import HostRecovery, HostScreen, identify_host_screen


def operation(words=None, visible=()):
    words = words or {}
    op = Mock()
    op.ctx.screen_loader.get_area.side_effect = lambda screen, name: SimpleNamespace(rect=name, color_range=None)
    op.ctx.ocr_service.get_ocr_result_list.side_effect = lambda image, rect, **kw: [
        SimpleNamespace(data=w) for w in words.get(rect if isinstance(rect,str) else 'headings', ())]
    op.round_by_find_area.side_effect = lambda frame, screen, name: SimpleNamespace(is_success=(screen, name) in visible)
    op.round_wait.side_effect = lambda status, **kwargs: ('wait', status)
    op.round_fail.side_effect = lambda status: ('fail', status)
    op.round_by_find_and_click_area.return_value = SimpleNamespace(is_success=True)
    return op


class RecoveryTests(unittest.TestCase):
    def test_framework_recognizes_login_update_loading_and_opt_in_rewards(self):
        cases = [
            ({'进入游戏点击后状态':['资源下载中 35%']}, (), '资源下载中','wait'),
            ({'游戏数据更新提示':['游戏数据已更新，请重新登录'],'游戏数据更新-确定':['确定']}, (), '游戏数据已更新','click'),
            ({'标题-退出登录':['退出登录']}, (), '退出登录确认','stop'),
            ({'国服-账号密码-新':['账号密码']}, (), '国服账号登录','stop'),
            ({'B服新-手机号登录':['登录/注册']}, (), 'B服账号登录','stop'),
            ({'国际服-点击登录':['点击登录']}, (), '国际服账号登录','stop'),
            ({}, (('打开游戏','二周年自选奖励'),), '二周年自选奖励','stop'),
            ({'headings':['惊喜补给']}, (('菜单','返回'),), '惊喜补给','click'),
            ({'headings':['今日到账']}, (), '今日到账','stop'),
            ({'进入游戏点击后状态':['点击进入游戏']}, (('打开游戏','游戏公告'),('打开游戏','设置')), '已识别游戏标题页','click'),
        ]
        for words, targets, label, action in cases:
            with self.subTest(label=label):
                state = identify_host_screen(operation(words, targets), object())
                self.assertEqual((state.label,state.action),(label,action))
        for text in ('确认','领取','返回','点击进入游戏','已领取01'):
            self.assertIsNone(identify_host_screen(operation({'进入游戏点击后状态':[text]}), object()))

    def test_first_screen_focus_observation_mode_and_uncertain_match_do_not_click(self):
        op=operation()
        recovery=HostRecovery()
        with patch('auction_afk.pilot.host_recovery.identify_host_screen', return_value=HostScreen('标题','click','点击进入游戏')):
            for focus,allow in ((True,True),(False,True),(True,False)):
                recovery.handle(op, object(), lambda: focus, allow_click=allow)
            op.round_by_find_and_click_area.assert_not_called()
            self.assertEqual(recovery.handle(op, object(), lambda: True, unfinished=True)[0],'fail')
            op.round_by_find_and_click_area.assert_not_called()
            recovery.handle(op, object(), lambda: True)
            recovery.handle(op, object(), lambda: True)
            op.round_by_find_and_click_area.assert_called_once()

    def test_resource_timeout_and_active_return_to_lobby(self):
        op=operation()
        with patch('auction_afk.pilot.host_recovery.identify_host_screen', return_value=HostScreen('资源下载中','wait')), \
             patch('auction_afk.pilot.host_recovery.monotonic', side_effect=[10,1250]):
            h=HostRecovery()
            self.assertEqual(h.handle(op,1,lambda: True)[0],'wait')
            self.assertEqual(h.handle(op,2,lambda: True)[0],'fail')
        op.cycle=SimpleNamespace(match_started=('A', 3),settled=set())
        op.unsettled_return=None
        frame={'phase':'LOBBY','venue':'大众场'}
        guard=lambda f,t: AuctionAdvisorApp.guard_unsettled_return(op,f,object(),t)
        self.assertEqual(guard(frame,10)[0],'wait')
        self.assertIsNone(guard({'phase':'PUBLIC_CLUE'},11))
        self.assertEqual(guard(frame,12)[0],'wait')
        self.assertEqual(guard(frame,15)[0],'fail')
        self.assertEqual(op.journal.observe.call_args.args[0]['match_id'],'A')
        op.cycle.settled.add('A')
        self.assertIsNone(guard(frame,16))
