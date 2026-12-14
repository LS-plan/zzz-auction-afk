import unittest
from unittest.mock import Mock

import numpy as np

from auction_afk.pilot.reader import ScreenReader


def test_dim_reward_needs_three_localized_bankroll_icons_and_red_back():
    for centers in [(430,882,1353),(441,913,1393)]:
        f = np.zeros((1112,1922,3),np.uint8)
        for cx in centers:
            f[829:853, cx-12:cx+12] = (13, 39, 70)
        assert not ScreenReader._reward_lobby_background(f)
        f[59:95,66:146] = (33,11,11)
        assert ScreenReader._reward_lobby_background(f)
        f[812:868,1328:1418] = 0
        assert not ScreenReader._reward_lobby_background(f)
        f[812:868,1328:1418] = (13,39,70)
        assert not ScreenReader._reward_lobby_background(f)


def test_line_cache_rechecks_one_changed_pixel_and_retries_empty_ocr():
    ocr = Mock()
    ocr.run_ocr_single_line.side_effect = ["200000", "", "220000"]
    reader = ScreenReader(ocr, None)
    frame = np.zeros((8, 8, 3), dtype=np.uint8)
    rect = (1, 1, 4, 4)
    assert reader.line(frame, rect) == "200000"
    assert reader.line(frame, rect) == "200000"
    frame[2, 2, 1] = 1
    assert reader.line(frame, rect) == ""
    assert reader.line(frame, rect) == "220000"
    assert ocr.run_ocr_single_line.call_count == 3


def test_caption_cache_never_reuses_text_for_changed_glyph_or_strict_payment_check():
    ocr = Mock()
    ocr.run_ocr.side_effect = [{"first": []}, {"changed": []}, {"strict": []}, {}, {"retry": []}]
    reader = ScreenReader(ocr, None)
    frame = np.full((15, 15, 3), 48, dtype=np.uint8)
    rect = (1, 1, 12, 12)
    assert "first" in reader._region_ocr(frame, rect, static_caption=True)
    frame[3, 4] += 14
    assert "first" in reader._region_ocr(frame, rect, static_caption=True)
    frame[3, 4] += 14  # movement is still measured from the last actual read
    assert "changed" in reader._region_ocr(frame, rect, static_caption=True)
    frame[3, 4] += 1
    assert "strict" in reader._region_ocr(frame, rect)
    frame[3, 4] = 240
    assert not reader._region_ocr(frame, rect, static_caption=True)
    assert "retry" in reader._region_ocr(frame, rect, static_caption=True)


def test_card_reader_tolerates_only_a_trailing_stop_and_rereads_card():

    reader = ScreenReader(Mock(), None)
    frame = np.zeros((1112, 1922, 3), dtype=np.uint8)
    frame[427:462, 1615:1765] = 235
    reader.lines = Mock(side_effect=[["随机显示1件藏品的品质。"], ["随机显示1件藏品的品质"],
                                     ["随机显示2件藏品的品质。"], ["每格均价 1.75。"]])
    reader.line = Mock(side_effect=["1,400", "竞价"] * 4)

    def snapshot(static=False):
        cards = reader._read_cards(frame, "CLUE_AUCTION", [False] * 3, slots=(1,), static_caption=static)
        return {"phase": "CLUE_AUCTION", "round": 4, "clue_candidates": cards,
                "balance": 10_000, "seconds_left": 2}

    before = snapshot(True)
    after = snapshot()
    assert not reader.lines.call_args.kwargs["static_caption"]
    assert before["clue_candidates"][0]["description"] == after["clue_candidates"][0]["description"]
    assert before["clue_candidates"][0]["description"] != snapshot()["clue_candidates"][0]["description"]
    assert snapshot()["clue_candidates"][0]["description"] == "每格均价 1.75"


def test_clear_bidding_ui_retains_interrupt_and_relevant_payment_checks():
    reader = ScreenReader(Mock(), None, read_tiles=False)
    frame = np.zeros((1112, 1922, 3), dtype=np.uint8)
    for x1, y1, x2, y2 in [(699, 69, 890, 115), (1562, 62, 1707, 100), (1300, 194, 1742, 239),
                           (1390, 1005, 1582, 1055), (890, 1020, 1010, 1069)]:
        frame[y1:y2, x1:x2] = 240
    reader._read_interrupt = Mock(return_value={"phase": "INTERRUPT"})
    reader._reward_notice = Mock(return_value=None)
    reader._read_early_confirm = Mock(return_value=None)
    reader._read_final_bid_too_low = Mock(return_value=None)
    reader._read_auction = Mock()
    labels = {(699, 69, 890, 115): "第3回合", (1025, 69, 1202, 115): "线索拍卖"}
    reader.line = Mock(side_effect=lambda _, rect: labels.get(rect, ""))
    assert reader.read(frame)["phase"] == "INTERRUPT"
    reader._reward_notice.assert_not_called()
    reader._read_early_confirm.assert_called_once()
    reader._read_auction.assert_not_called()
    reader._read_interrupt.return_value = None
    labels[(1025, 69, 1202, 115)] = "出价阶段"
    reader._read_final_bid_too_low.return_value = {"phase": "FINAL_BID_TOO_LOW"}
    assert reader.read(frame)["phase"] == "FINAL_BID_TOO_LOW"
    reader._read_early_confirm.assert_called_once()
    reader._read_auction.assert_not_called()
    frame[62:100, 1562:1707] = 120
    reader._reward_notice.return_value = {"phase": "REWARD_NOTICE"}
    assert reader.read(frame)["phase"] == "REWARD_NOTICE"
    reader._reward_notice.assert_called_once()


class ScreenControlTests(unittest.TestCase):
    def setUp(self):
        self.reader = ScreenReader(Mock(), None)
        self.reader.controls = Mock()
        self.reader.line = Mock()
        self.frame = np.zeros((1112, 1922, 3), dtype=np.uint8)

    def test_early_banner_uses_both_labels_in_any_observed_color(self):
        for color in ((177, 89, 152), (68, 163, 170)):
            with self.subTest(color=color):
                self.frame[470:675, 35:170] = color
                for first, second, expected in (
                    ('抢拍者', '即将进入终拍环节', 'EARLY_TRANSITION'),
                    ('', '即将进入终拍环节', 'UNCERTAIN'),
                    ('抢拍者', '线索公示', 'UNCERTAIN'),
                ):
                    self.reader.line.side_effect = lambda _, rect: {
                        (942, 484, 1086, 536): first, (930, 599, 1244, 650): second,
                    }.get(rect, '')
                    self.reader.controls.return_value = {}
                    self.reader.ocr.run_ocr.return_value = {}
                    self.assertEqual(self.reader.read(self.frame)['phase'], expected)

    def test_settlement_next_uses_whole_label_if_ocr_splits_glyphs(self):
        self.reader.controls.return_value = {}
        self.reader.line.return_value = '下 一 步'
        self.frame[905:927, 930:944] = 230
        self.frame[908:915, 956:966] = 230
        self.frame[905:927, 983:996] = 230
        self.assertEqual(self.reader.settlement_next_point(self.frame), (962, 915))
        self.reader.line.return_value = '跳 过'
        self.assertIsNone(self.reader.settlement_next_point(self.frame))
        self.reader.line.return_value = '下一步'
        self.frame[:] = 0
        self.assertIsNone(self.reader.settlement_next_point(self.frame))

    def test_early_confirm_requires_full_fee_and_opposing_button(self):
        self.reader.line.return_value = '确认支付100,000进行抢拍？'
        self.reader.controls.return_value = {'确认': (1130, 686), '取消': (827, 686)}
        raw = self.reader._read_early_confirm(self.frame)
        self.assertEqual((raw['payment'], raw['confirm']), (100000, (1130, 686)))
        for text in ('确认支付100,000另付500抢拍', '确认支付10.000进行抢拍？', '确认支付部分金额进行抢拍？',
                     '确认支付1,00进行抢拍？', '确认支付0进行抢拍？'):
            self.reader.line.return_value = text
            self.assertIsNone(self.reader._read_early_confirm(self.frame)['confirm'])
        self.reader.line.return_value = '确认支付100,000进行抢拍？'
        for controls in ({'确认': (1130, 686)}, {'确认': (827, 686), '取消': (1130, 686)},
                         {'确认': (1130, 686), '取消': (827, 724)}):
            self.reader.controls.return_value = controls
            self.assertIsNone(self.reader._read_early_confirm(self.frame)['confirm'])

    def test_final_reread_stops_on_an_open_clue_record(self):
        self.reader.line.side_effect = lambda frame, rect: {
            (617, 490, 1305, 570): '',
            (1025, 69, 1202, 115): '', (1097, 74, 1205, 116): '记录', (1330, 74, 1442, 116): '表格',
            (699, 69, 890, 115): '最终拍卖'}[rect]
        self.assertIsNone(self.reader.read_final_submission(self.frame))
