import unittest
from unittest.mock import Mock

import cv2
import numpy as np

from auction_afk.pilot.reader import ScreenReader


class BidReaderTests(unittest.TestCase):
    def setUp(self):
        self.frame = np.zeros((1112, 1922, 3), dtype=np.uint8)
        self.reader = ScreenReader(Mock(), None)
        self.reader.line = Mock()

    def test_exhausted_counter_requires_red_text_and_both_parts_of_warning(self):
        self.reader.line.return_value = "出价次数耗尽，已无法出价"
        self.assertIsNone(self.reader._read_remaining_bids(self.frame))
        self.frame[940:956, 1294:1334] = (222, 64, 66)
        for text in ("出价次数耗尽，已无法出价", "出价次数耗尽, 已无法出价！"):
            self.reader.line.return_value = text
            self.assertEqual(self.reader._read_remaining_bids(self.frame), 0)
            self.assertEqual(self.reader.line.call_args.args[1], (1286, 934, 1683, 976))
        for text in ("", "已无法出价", "出价次数耗尽", "剩余次数1", "对手出价次数耗尽，已无法出价"):
            self.reader.line.return_value = text
            self.assertIsNone(self.reader._read_remaining_bids(self.frame))
        self.frame.fill(0)
        self.reader.line.return_value = "可出价次数 1/5"
        self.assertEqual(self.reader._read_remaining_bids(self.frame), 1)

    def test_spend_reads_both_sides_of_moving_coin(self):
        for center, value in ((1470, '314,000'), (1490, '1,700'), (1505, '0')):
            with self.subTest(value=value):
                self.frame.fill(0)
                cv2.circle(self.frame, (center, 216), 15, (35, 130, 240), -1)
                self.reader.line.reset_mock()
                self.reader.line.side_effect = ['本局投入' + value, value]
                self.assertEqual(self.reader._read_spend(self.frame), int(value.replace(',', '')))
                self.assertEqual(self.reader.line.call_args.args[1][0], center + 16)

    def test_spend_rejects_truncated_conflicting_or_unanchored_number(self):
        cv2.circle(self.frame, (1470, 216), 15, (35, 130, 240), -1)
        for responses in (['本局投入314,000', '14,000'], ['本局投入14,000', '314,000'],
                          ['14,000'], ['投入314,000'], ['本局投入314,00']):
            with self.subTest(responses=responses):
                self.reader.line.side_effect = responses
                self.assertIsNone(self.reader._read_spend(self.frame))
        self.frame.fill(0)
        self.reader.line.side_effect = ['本局投入314,000']
        self.assertIsNone(self.reader._read_spend(self.frame))

    def draw_badge(self, offset):
        badge = self.frame[300 + offset:344 + offset, 1728:1806]
        cv2.circle(badge, (28, 20), 18, (236, 35, 42), -1)
        cv2.circle(badge, (28, 13), 7, (235, 235, 235), -1)
        cv2.ellipse(badge, (28, 28), (9, 6), 0, 0, 360, (235, 235, 235), -1)

    def test_local_marker_requires_both_red_arcs_and_white_figure(self):
        self.draw_badge(106)
        self.assertTrue(self.reader._final_self_badge(self.frame, 106))
        self.assertFalse(self.reader._final_self_badge(self.frame, 0))
        self.frame[305 + 106:338 + 106, 1735:1750] = 0
        self.assertFalse(self.reader._final_self_badge(self.frame, 106))
        self.frame[300 + 106:344 + 106, 1728:1806] = (240, 0, 0)
        self.assertFalse(self.reader._final_self_badge(self.frame, 106))

    def test_leader_rect_excludes_animated_fourth_seat_label(self):
        normal = (1548, 298, 1727, 345)
        self.assertEqual(self.reader._leader_amount_rect(self.frame), normal)
        cv2.circle(self.frame, (1526, 323), 15, (35,130,240), -1)
        self.assertEqual(self.reader._leader_amount_rect(self.frame), normal)
        self.frame.fill(0)
        cv2.circle(self.frame, (1522, 313), 14, (35,130,240), -1)
        self.assertEqual(self.reader._leader_amount_rect(self.frame), (1542,289,1705,336))
        cv2.circle(self.frame, (1522, 344), 13, (35,130,240), -1)
        self.assertEqual(self.reader._leader_amount_rect(self.frame), normal)

    def test_moving_badge_needs_a_single_row_and_agreeing_amount(self):
        self.draw_badge(301)
        self.reader.line.return_value = '0'
        quote = {'highest_bid': 140000, 'submit_label': '请提高出价'}
        self.assertEqual(self.reader._moving_bidder(self.frame, quote, [140000,120000,100000,0]), (3,0))
        self.assertIsNone(self.reader._moving_bidder(self.frame, quote, [140000,120000,100000,20000]))
        self.draw_badge(122)
        self.assertIsNone(self.reader._moving_bidder(self.frame, quote, [140000,120000,100000,0]))

    def test_two_local_markers_during_animation_do_not_attribute_an_amount(self):
        self.reader._read_final_quote = Mock(return_value={'highest_bid': 3600000, 'submit_label': '确认出价'})
        self.reader.line.return_value = '0'
        self.draw_badge(106)
        self.draw_badge(213)
        quote = self.reader._read_final(self.frame)
        self.assertIsNone(quote['own_bid'])
        self.assertTrue(all(row['self'] is None for row in quote['bid_ranking']))
