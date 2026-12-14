import math
import unittest

from auction_afk.pilot.venue_model import _forecast, _linear


class VenueForecastPriceBoundaryTests(unittest.TestCase):
    def test_proportional_fit_preserves_exact_bid_boundaries(self):
        # Twenty historical rows and the current one all obey value = midpoint * 6/5.
        centers = [150_000 + 50_000 * (i // 2) for i in range(1, 21)] + [900_000]
        rows = [
            dict(ref_low=x - 50_000, ref_high=x + 50_000, box_value=x * 6 // 5)
            for x in centers
        ]
        model = _linear(rows, None)
        for center in (250_000, 1_250_000, 10_000_000):
            price = center * 6 // 5
            with self.subTest(price=price):
                self.assertEqual(
                    _forecast(model, center - 50_000, center + 50_000), (price, price)
                )

    def test_cap_still_floors_fractional_values(self):
        model = dict(intercept=0.0, slope=1.0, lower_log_error=0.0)
        self.assertEqual(_forecast(model, 200_000, 399_999)[1], 299_999)
        for price in (300_000, 1_500_000, 25_000_000):
            for gap in (0.25, 0.000001):
                with self.subTest(price=price, gap=gap):
                    model['lower_log_error'] = math.log1p(-gap / price)
                    self.assertEqual(
                        _forecast(model, price - 1, price + 1), (price, price - 1)
                    )

    def test_revealed_minimum_and_one_coin_floor_remain_hard(self):
        model = dict(intercept=-1.0, slope=0.0, lower_log_error=-0.5)
        self.assertEqual(_forecast(model, 200_000, 300_000), (200_000, 200_000))
        self.assertEqual(_forecast(model, 0, 1), (1, 1))
