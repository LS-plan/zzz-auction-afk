import unittest

from auction_afk.pilot.advice import MatchMemory, final_bid_cap, local_advice, valuation
from auction_afk.pilot.companion import cell_mean_evidence, constrain_target
from auction_afk.pilot.reader import parse_stat


def confirmed(text):
    fact = parse_stat(text, 'public')
    assert fact is not None
    return fact


class CellMeanTests(unittest.TestCase):
    def test_known_count_and_precise_mean_leave_one_total(self):
        facts = [confirmed('所有藏品每格的均价为833.33。'), confirmed('所有藏品的总占格数为6格。')]
        data = cell_mean_evidence({'confirmed_clues': facts})
        self.assertEqual(data, {'status': 'exact', 'low': 5000, 'high': 5000, 'possible_cells': [6]})

    def test_display_precision_and_ties_preserved(self):
        count = confirmed('所有藏品的总占格数为100格。')
        broad = cell_mean_evidence({'confirmed_clues': [confirmed('所有藏品每格的均价为100。'), count]})
        narrow = cell_mean_evidence({'confirmed_clues': [confirmed('所有藏品每格的均价为100.00。'), count]})
        self.assertEqual((broad['low'], broad['high']), (9950, 10050))
        self.assertEqual((narrow['low'], narrow['high']), (10000, 10000))

    def test_visible_cells_and_item_count_only_constrain_lower_bound(self):
        visible = [[1, 1], [1, 2], [1, 2]]
        facts = [confirmed('所有藏品每格的均价为100.00。'), confirmed('所有藏品的总数量为3件。')]
        data = cell_mean_evidence({'confirmed_clues': facts, 'board': {'visible_cells': visible}})
        self.assertEqual((data['low'], data['high']), (300, 12000))
        self.assertEqual(data['possible_cells'], list(range(3, 121)))

    def test_candidate_and_scoped_means_do_not_value_whole_box(self):
        rank = confirmed('所有Z级藏品每格的均价为100。')
        candidate = dict(confirmed('所有藏品每格的均价为100。'), source='candidate')
        self.assertIsNone(cell_mean_evidence({'confirmed_clues': [rank, candidate]}))

    def test_inconsistent_total_or_cell_count_has_no_solution(self):
        base = [confirmed('所有藏品每格的均价为100.0。')]
        for extra in ([confirmed('所有藏品的总价值为123。')],
                      [confirmed('所有藏品的总数量为0件。')],
                      [confirmed('所有藏品的总占格数为2格。'), confirmed('所有藏品的总数量为3件。')]):
            with self.subTest(extra=extra):
                self.assertEqual(cell_mean_evidence({'confirmed_clues': base + extra})['status'], 'conflict')

    def test_rounded_whole_box_value_stays_an_interval(self):
        result = valuation([{'scope': 'all', 'metric': 'total_value', 'value': 600000, 'error': 5000}])
        self.assertEqual((result['low'], result['high']), (595000, 605000))

    def test_bound_never_increases_a_lower_bid_target(self):
        data = {'cell_mean_evidence': {'status': 'bounded', 'low': 1000, 'high': 5000}}
        self.assertEqual(constrain_target(data, 300), 300)
        self.assertEqual(constrain_target(data, 8700), 5000)
        self.assertIsNone(constrain_target(data, None))

    def test_live_flow_receives_exact_bound_and_stops_on_later_conflict(self):
        limits = {'max_clue_bid': 10000, 'max_final_bid': 1500000, 'min_profit': 0, 'risk_reserve': 0}
        memory = MatchMemory()
        memory.update({'phase': 'LOBBY', 'entry_fee': 0}, limits)
        observed = {
            'phase': 'FINAL_AUCTION', 'seconds_left': 4, 'ui_spent': 1000, 'balance': 100000,
            'ui_reference': {'low': 8000, 'high': 10000},
            'final_auction': {'highest_bid': 4000, 'own_bid': 0, 'minimum_bid': 5000, 'step': 1000,
                              'is_leading': False, 'remaining_bids': 2},
        }
        mean = confirmed('所有藏品每格的均价为833.33。')
        cells = confirmed('所有藏品的总占格数为6格。')
        current = memory.update(observed | {'new_clues': [mean, cells]}, limits, valuation_source='screen')
        self.assertEqual(current['cell_mean_evidence']['low'], 5000)
        self.assertEqual(final_bid_cap(current), 4000)
        self.assertNotIn('BID_FINAL', current['allowed_actions'])
        bad = memory.update(observed | {'new_clues': [confirmed('所有藏品每格的均价为1000.00。')]}, limits)
        self.assertEqual(bad['cell_mean_evidence']['status'], 'conflict')
        self.assertIsNone(final_bid_cap(bad))
        self.assertEqual(local_advice(bad)['action'], 'PASS')
        self.assertIsNone(local_advice(bad)['valuation'])
        memory.update({'phase': 'LOBBY', 'entry_fee': 0}, limits)
        next_match = memory.update(observed, limits)
        self.assertNotIn('cell_mean_evidence', next_match)


if __name__ == '__main__':
    unittest.main()
