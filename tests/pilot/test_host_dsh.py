import unittest

from auction_afk.pilot.host_recovery import HostRecovery, identify_host_screen
from test_host_recovery import operation


class DshRewardScreens(unittest.TestCase):
    signup = ['全新放送', '活动期间，累计登录7天即可获赠[加密母带]*10!', '已领取×01', '领取×03']
    back = (('菜单', '返回'),)

    def detect(self, words, visible=()):
        op = operation({'headings': words}, visible)
        return identify_host_screen(op, object())

    def test_signup_uses_only_the_native_back_after_reconfirmation(self):
        op = operation({'headings': self.signup}, self.back)
        h = HostRecovery()
        frame = object()
        h.handle(op, frame, lambda: True)
        op.round_by_find_and_click_area.assert_not_called()
        h.handle(op, frame, lambda: True)
        h.handle(op, frame, lambda: True)
        op.round_by_find_and_click_area.assert_called_once_with(frame, '菜单', '返回', pre_delay=0)

    def test_partial_and_ambiguous_signups_cannot_send_input(self):
        self.assertEqual(self.detect(self.signup).action, 'stop')
        for words in (['全新放送'], ['领取×03', '已领取×01'], ['确认'], ['全新放送', '累计登录7天获得其他奖励'],
                      self.signup + ['今日到账']):
            with self.subTest(words=words):
                state = self.detect(words, self.back)
                self.assertTrue(state is None or state.action == 'stop')

    def test_item_award_blocks_even_if_background_title_and_back_remain_visible(self):
        for background in (self.signup, ['今日到账', '月卡剩余35天']):
            with self.subTest(background=background):
                item = self.detect(background + ['获得', '加密母带', '确认'], self.back)
                self.assertEqual(item.action, 'stop')
                coin = self.detect(background + ['获得', '竞拍硬币', '确认'], self.back)
                self.assertIsNone(coin)

    def test_monthly_card_with_no_native_back_stops(self):
        state = self.detect(['今日到账', '月卡剩余35天'])
        self.assertEqual((state.label, state.action), ('今日到账', 'stop'))
