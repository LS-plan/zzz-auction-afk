import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from auction_afk.pilot.advice import MatchMemory
from auction_afk.pilot.app import AuctionAdvisorApp
from auction_afk.pilot.automation import AuctionCycle, Command
from auction_afk.pilot.reader import ScreenReader
from auction_afk.pilot.settings import DEFAULTS
from lobby_fixtures import lobby_frame


class GameInterruptTests(unittest.TestCase):
    snap = {"match_id":"game", "round":2}
    left = (825,686)
    right = (1130,686)
    center = (980,659)

    def prompt(self, message, buttons):
        reader = ScreenReader(Mock(),None)
        reader.line = Mock(return_value=message)
        reader.controls = Mock(return_value=buttons)
        return reader._read_interrupt(None)

    def test_room_error_requires_complete_body_and_single_ack(self):
        for message, buttons, expected in [
            ("房间出现问题，双端不一致", {"确定":self.center}, self.center),
            ("房间出现问题，双端不一致", {"确定":self.right}, None),
            ("房间出现问题，双端不一致", {"确认":self.center}, None),
            ("房间出现问题，请支付50000", {"确定":self.center}, None),
            ("房间出现问题，双端不一致", {"确定":self.center,"重新匹配":self.right}, None),
        ]:
            self.assertEqual(self.prompt(message,buttons)["ack"],expected)

    def test_room_error_returns_to_verified_lobby_and_rearms_only_for_next_request(self):
        c = AuctionCycle(DEFAULTS | {"venue": "大众场"})
        snap = {"match_id": "game", "round": None}
        state = self.prompt("房间出现问题，双端不一致", {"确定": self.center})
        c.sent(c.command(lobby_frame(), snap, {}, 1), 1)
        c.command({"phase": "MATCHING"}, snap, {}, 1.5)
        ack = c.command(state, snap, {}, 2)
        self.assertEqual(c.refreshed_control(ack, state, 2.05), self.center)
        c.sent(ack, 2.1)
        self.assertIsNone(c.command(state, snap, {}, 2.2))
        for when in (2.3, 2.4):
            self.assertIsNone(c.command({"phase": "MATCH_READY", "ready_point": self.right,
                                         "ready_venue": "大众场"}, snap, {}, when))
        behind = lobby_frame("新贵场", 50000)
        self.assertIsNone(c.command(behind, snap, {}, 3))
        self.assertEqual(c.command(behind, snap, {}, 11.2).name, "选择大众场")
        self.assertIsNone(c.stop_reason)
        self.assertEqual(c.count, 0)
        retry = c.command(lobby_frame(), snap, {}, 12)
        self.assertEqual(retry.name, "匹配")
        c.sent(retry, 12)
        self.assertEqual(c.command(state, snap, {}, 14).name, "确认房间同步异常")

    def test_expired_result_has_one_distinct_confirmation_and_no_requeue(self):
        for message, buttons in [
            ("对局已结束", {"确定": self.center}),
            ("对局已结束", {"确认": self.right}),
            ("对局已结束", {"确认": self.center, "重新匹配": self.right}),
            ("对局已结束，是否退出", {"确认": self.center}),
            ("对局已结束，支付50000", {"确认": self.center}),
        ]:
            self.assertIsNone(self.prompt(message, buttons)["ack"])
        state = self.prompt("对局已结束", {"确认": self.center})
        c = AuctionCycle(DEFAULTS | {"venue": "大众场"})
        ack = c.command(state, self.snap, {}, 1)
        self.assertEqual(ack.name, "确认对局已结束")
        self.assertEqual(c.refreshed_control(ack, state, 1.05), self.center)
        self.assertIsNone(c.refreshed_control(ack, self.prompt("房间出现问题，双端不一致", {"确定":self.center}), 1.1))
        c.sent(ack, 1.2)
        self.assertIsNone(c.command(state, self.snap, {}, 1.3))
        self.assertEqual(c.count, 0)

    def test_expired_notice_can_uncover_the_same_unfinished_settlement(self):
        state = self.prompt("对局已结束", {"确认": self.center})
        for phase in ("LOBBY", "SETTLEMENT"):
            c = AuctionCycle(DEFAULTS | {"venue": "大众场"})
            c.match_started = ("game", 0.1)
            c.sent(c.command(state, self.snap, {}, 1), 1.2)
            self.assertIsNone(c.stop_reason)
            self.assertTrue(c.awaiting_lobby_transition({"phase": "MATCH_READY"}, 1.4))
            self.assertEqual(c.awaiting_lobby_transition({"phase": phase}, 2), phase == "LOBBY")
            self.assertEqual(bool(c.stop_reason), phase == "LOBBY")
            self.assertEqual(c.count, 0)

    def test_room_ack_is_scoped_to_queue_even_when_memory_changes_id(self):
        for venue, fee in [("大众场", 0), ("新贵场", 50000)]:
            memory = MatchMemory()
            c = AuctionCycle(DEFAULTS | {"venue": venue})
            def step(raw, now):
                return c.command(raw, memory.update(raw, {}), {}, now)
            c.sent(step(lobby_frame(venue, fee), 1), 1)
            old_id = memory.match_id
            state = self.prompt("房间出现问题，双端不一致", {"确定": self.center})
            c.sent(step(state, 2), 2)
            ready = {"phase": "MATCH_READY", "ready_point": self.right, "ready_venue": venue}
            self.assertIsNone(step(ready, 2.5))
            self.assertNotEqual(memory.match_id, old_id)
            self.assertIsNone(step(ready, 3))
            self.assertFalse(c.queue_seen)
            self.assertIsNone(step(state, 3.5))
            self.assertIsNone(step(ready, 10.5))
            self.assertTrue(c.stop_reason)

    def test_room_error_cannot_release_an_unverified_paid_queue(self):
        snap = {"match_id": "game", "round": None}
        state = self.prompt("房间出现问题，双端不一致", {"确定": self.center})
        for observed, balance, allowed in [(False, 200000, False), (True, 150000, False), (True, 200000, True)]:
            with self.subTest(observed=observed, balance=balance):
                c = AuctionCycle(DEFAULTS | {"venue": "新贵场"})
                lobby = lobby_frame("新贵场", 50000)
                start = c.command(lobby, snap, {}, 1)
                c.sent(start, 1)
                if observed:
                    c.command({"phase": "MATCHING"}, snap, {}, 1.5)
                c.sent(c.command(state, snap, {}, 2), 2)
                returned = lobby | {"lobby_balance": balance}
                self.assertIsNone(c.command(returned, snap, {}, 3))
                self.assertEqual(c.command(returned, snap, {}, 12) is not None, allowed)
                self.assertEqual(start.token in c.paid, not allowed)
                self.assertEqual(c.stop_reason is None, allowed)

    def test_reconnect_requires_explicit_reconnect_and_caps_attempts(self):
        self.assertIsNone(self.prompt("网络异常",{"确定":self.center})["ack"])
        self.assertIsNone(self.prompt("网络连接失败",{"重试":self.center,"离开":self.right})["ack"])
        c=AuctionCycle(DEFAULTS)
        state=self.prompt("网络连接失败",{"重新连接":self.center})
        cmd=c.command(state,self.snap,{},0)
        self.assertEqual(c.refreshed_control(cmd,state,1),self.center)
        c.sent(cmd,1)
        c.command({"phase":"UNCERTAIN"},self.snap,{},3)
        self.assertIsNone(c.command(state,self.snap,{},4))
        self.assertIsNone(c.command(state,self.snap,{},10))
        self.assertTrue(c.stop_reason)

    def test_desync_does_not_release_paid_order_or_reenter(self):
        c=AuctionCycle(DEFAULTS)
        previous=("game",2,"FINAL_AUCTION","提交终拍出价")
        c.paid.add(previous)
        c.last_submitted_slot["game"]=4
        c.awaiting_match=True
        c.match_started=("game",3)
        state=self.prompt("房间出现问题，双端不一致",{"确定":self.center})
        cmd=c.command(state,self.snap,{},8)
        self.assertIsNone(c.refreshed_control(cmd,state|{"ack":self.right},8.1))
        self.assertIsNone(c.refreshed_control(cmd,state|{"message":"房间出现问题，请支付"},8.1))
        c.sent(cmd,9)
        self.assertIn("本局入场或结算仍待核对",c.stop_reason)
        self.assertIn(previous,c.paid)
        self.assertEqual(c.last_submitted_slot["game"],4)
        self.assertNotIn("game",c.settled)

    def test_unverified_transaction_leave_and_reward(self):
        for msg in ("确认购买", "是否竞拍", "确认离开", "未选择任何物品将转化为竞拍硬币"):
            with self.subTest(msg=msg):
                self.assertIsNone(self.prompt(msg,{"确认":self.center})["ack"])
                s=self.prompt(msg,{"取消":self.left,"确认":self.right})
                c=AuctionCycle(DEFAULTS);cmd=c.command(s,self.snap,{},5)
                self.assertEqual(c.refreshed_control(cmd,s,6),self.left)
                c.sent(cmd,6)
                if msg.startswith("未选择"):
                    self.assertTrue(c.stop_reason)
        self.assertIsNone(self.prompt("余额不足，是否支付",{"确定":self.center})["ack"])
        self.assertEqual(self.prompt("余额不足",{"确定":self.center})["ack"],self.center)

    def test_skip_requires_exact_prompt_recently_sent_same_round_and_receipt(self):
        s=self.prompt("本轮未购买线索，确认跳过？",{"取消":self.left,"确认":self.right})
        self.assertEqual(s["skip_confirm"],self.right)
        for token, when, point in [
            (("game",2,"CLUE_PURCHASE","继续"),10,self.right),
            (("game",1,"CLUE_PURCHASE","继续"),10,self.left),
            (("other",2,"CLUE_PURCHASE","继续"),10,self.left),
            (("game",2,"PUBLIC_CLUE","继续"),10,self.left),
            (("game",2,"CLUE_PURCHASE","继续"),0,self.left),
        ]:
            c=AuctionCycle(DEFAULTS);c.sent(Command("继续",(1,1),token),when)
            cmd=c.command(s,self.snap,{},11)
            self.assertEqual(c.refreshed_control(cmd,s,11.3),point)
            if point==self.right:
                self.assertIsNone(c.refreshed_control(cmd,s,18))
        self.assertIsNone(self.prompt("未购买线索，现在付费跳过？",{"取消":self.left,"确认":self.right})["skip_confirm"])

    def test_fixed_panel_click_is_blocked_when_modal_arrives(self):
        c=AuctionCycle(DEFAULTS)
        ctrl=Mock();ctrl.screenshot.return_value=(0,object())
        reader=Mock();reader.blocks_background_click.return_value=True
        host=SimpleNamespace(settings={"automatic":True},game_is_foreground=lambda:True,cycle=c,
                             reader=reader,journal=Mock(),ctx=SimpleNamespace(controller=ctrl,run_context=SimpleNamespace(is_context_running=True)))
        cmd=Command("关闭已有线索",(1773,94),("game",2,"CLUE_PURCHASE","关闭已有线索","TABLE"))
        with patch("auction_afk.pilot.app.auction_log"):
            AuctionAdvisorApp.send_command(host,cmd,self.snap)
        ctrl.click.assert_not_called()
        self.assertIsNone(c.recent)

    def test_acknowledged_room_error_marks_existing_match_for_training_exclusion(self):
        c=AuctionCycle(DEFAULTS);c.awaiting_match=True
        state=self.prompt("房间出现问题，双端不一致",{"确定":self.center})
        cmd=c.command(state,self.snap,{},5)
        ctrl=Mock();ctrl.screenshot.return_value=(0,object());ctrl.click.return_value=True
        reader=Mock();reader.read.return_value=state
        journal=Mock();journal.directory="active-match"
        host=SimpleNamespace(settings={"automatic":True},game_is_foreground=lambda:True,cycle=c,
                             reader=reader,journal=journal,ctx=SimpleNamespace(controller=ctrl,run_context=SimpleNamespace(is_context_running=True)))
        with patch("auction_afk.pilot.app.auction_log"):
            AuctionAdvisorApp.send_command(host,cmd,self.snap)
        journal.write.assert_any_call("interrupted_match",{"match_id":"game","reason":c.stop_reason,"notice":"房间出现问题，双端不一致"})
