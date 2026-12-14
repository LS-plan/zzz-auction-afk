import unittest
from unittest.mock import patch

import numpy as np

from auction_afk.pilot.item_details import read_candidates
from auction_afk.pilot.reader import amount


class DetailFooterTest(unittest.TestCase):
    def read(self, prices, footer, full_page=True):
        frame = np.zeros((1112, 1922, 3), dtype=np.uint8)
        if full_page:
            frame[233:804, 1792:1796] = 255
        words = {(1210, 890, 1740, 951): '所有藏品平均价值：' + footer}
        for index, price in enumerate(prices):
            x, y = index % 2 * 321, index // 2 * 195
            frame[334+y:357+y, 1275+x:1295+x, 2] = 200
            frame[230+y:231+y, 1379+x:1380+x] = 255
            words[1298+x, 327+y, 1439+x, 367+y] = str(price)
            words[1165+x, 215+y, 1325+x, 257+y] = '音像文件'
        with patch('auction_afk.pilot.item_details.observe', return_value=('S', 1)):
            return read_candidates(frame, lambda rect: words.get(rect, ''), amount, ('音像文件',))

    def test_real_fractional_footer_rounding(self):
        self.assertEqual(self.read([95000, 340000, 400000], '278,333.33')['prices'], [95000, 340000, 400000])
        self.assertIsNotNone(self.read([1100000, 1200000, 1500000], '1,266,666.67'))
        self.assertIsNotNone(self.read([1500000, 4000000], '2,750,000'))

    def test_rejects_incomplete_or_inconsistent_details(self):
        for footer in ('278,333.34', '27,83,33.33', '278,333.333', '-278,333.33'):
            with self.subTest(footer=footer):
                self.assertIsNone(self.read([95000, 340000, 400000], footer))
        self.assertIsNone(self.read([95000, 340000, 400000], '278,333.33', False))
        self.assertIsNone(self.read(['95000.0', 340000, 400000], '278,333.33'))
