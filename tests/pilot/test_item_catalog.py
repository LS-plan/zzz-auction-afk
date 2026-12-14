import hashlib
import unittest
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

import numpy as np

from auction_afk.pilot.board import templates
from auction_afk.pilot.catalog_valuation import catalog_items, estimate_from_board, occupied_cells
from auction_afk.pilot.item_artwork import ItemArtworkIndex, compatible
from auction_afk.pilot.item_embedder import EmbeddingMatch


class ItemCatalogTest(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.index = ItemArtworkIndex(Path(self.folder.name), ml_dir=Path(self.folder.name))

    def test_catalog_and_board_glyphs_are_present(self):
        self.assertEqual(len(self.index.entries), 355)
        from auction_afk.pilot import catalog_valuation
        base = catalog_valuation.CATALOG_PATH.parent
        self.assertEqual(len(templates(base/'glyphs')), 6)
        self.assertEqual(len(templates(base/'table-glyphs')), 6)
        self.assertTrue((base/'ml/item_embedder.onnx').is_file())

    def test_340_catalog_width_is_columns_and_height_is_rows(self):
        entries = sorted(catalog_items(), key=lambda item: item['id'])
        # 3.4.0 形状表经 Nerou 的 w/h 逐 ID 复核；保留完整对照的签名。
        dimensions = ''.join(f"{i['id']}:{i['width']}x{i['height']}\n" for i in entries)
        self.assertEqual(hashlib.sha256(dimensions.encode('ascii')).hexdigest(),
                         '348e04093b81d01d52770479fb7dca89ce05725132402a6d7f3453656826578c')
        self.assertEqual(sum(i['width'] != i['height'] for i in entries), 202)
        item = self.index.entries[4150001]
        self.assertEqual((item['name'], item['width'], item['height']), ('适性符', 1, 2))

    def test_board_footprint_and_catalog_lookup_use_their_own_orientation(self):
        item = self.index.entries[4150001]
        upright = dict(item, row=2, col=3, kind='outline')
        sideways = dict(upright, width=2, height=1)
        self.assertEqual(occupied_cells(upright), {(2, 3), (3, 3)})
        self.assertEqual(occupied_cells(sideways), {(2, 3), (2, 4)})
        ranges = []
        for observed in (upright, sideways):
            self.assertTrue(compatible(observed, item))
            estimate = estimate_from_board({'board': {'items': [observed]}})
            self.assertEqual(estimate['matched_items'], 1)
            ranges.append((estimate['strict_low'], estimate['strict_high']))
        self.assertEqual(ranges[0], ranges[1])
        self.assertLessEqual(ranges[0][0], item['value'])
        self.assertGreaterEqual(ranges[0][1], item['value'])

    def test_same_visual_attributes_do_not_invent_unique_item(self):
        groups = defaultdict(list)
        for item in catalog_items():
            groups[item['quality'],item['category'],item['size'],item['value']].append(item)
        group = next(g for g in groups.values() if len(g)>1)
        a=group[0]
        candidate=self.index.visual_candidate(a, EmbeddingMatch(a['value'],a['category'],a['quality'],0.99,0.4))
        self.assertIsNone(candidate['catalog_id'])
        self.assertIsNone(candidate['name'])
        self.assertEqual(candidate['candidates'],len(group))
        self.assertIsNone(self.index.visual_candidate(a, EmbeddingMatch(a['value'],a['category'],a['quality'],0.99,0.20)))

    def test_unrevealed_squares_do_not_invoke_visual_matcher(self):
        self.index.embedder=Mock()
        sample={'kind':'outline','row':1,'col':1,'height':1,'width':1,'quality':'A','category':None}
        self.index.identify(np.zeros((1080,1920,3),np.uint8),{'items':[sample]})
        self.index.embedder.match_board_item.assert_not_called()
        self.assertNotIn('visual_match',sample)

    def test_low_grade_settlement_retries_two_insets_without_inventing_an_identity(self):
        item = dict(quality='C', category='珠宝饰品', width=1, height=2, category_source='in_game_clues')
        tile = np.zeros((99,47,3), np.uint8)
        self.index.embedder = Mock()
        strong = EmbeddingMatch(500, '珠宝饰品', 'C', .843, .55)
        weak = EmbeddingMatch(500, '珠宝饰品', 'C', .837, .45)
        self.index.embedder.match_crop.side_effect = [None, strong, weak]
        match = self.index._settlement_match(tile, item, tile)
        self.assertEqual(match['price'], 500)
        self.assertIsNone(match['catalog_id'])
        self.index.embedder.match_crop.side_effect = [None, strong, EmbeddingMatch(600, '珠宝饰品', 'C', .837, .45)]
        self.assertIsNone(self.index._settlement_match(tile, item, tile))

    def test_narrow_clue_confirmed_tile_requires_two_independent_consistent_views(self):
        item = dict(quality='A', category='日用服饰', width=1, height=2, category_source='in_game_clues')
        tile = np.zeros((99, 47, 3), np.uint8)
        self.index.embedder = Mock()
        score = EmbeddingMatch(29000, '日用服饰', 'A', .8723, .52)
        retry = self.index.embedder.match_crop
        retry.side_effect = [None, score, score]
        match = self.index._settlement_match(tile, item, tile)
        self.assertEqual((match['catalog_id'], match['name']), (412011346, '放马过来'))
        self.assertEqual([c.args[0].shape[:2] for c in retry.call_args_list], [(99,47), (97,45), (95,43)])
        for bad in (None, EmbeddingMatch(28000, '日用服饰', 'A', .91, .50),
                    EmbeddingMatch(29000, '日用服饰', 'A', .85, .51),
                    EmbeddingMatch(29000, '日用服饰', 'A', .98, .25),
                    EmbeddingMatch(29000, '珠宝饰品', 'A', .97, .50)):
            retry.side_effect = [None, score, bad]
            self.assertIsNone(self.index._settlement_match(tile, item, tile))
        retry.side_effect = [None]
        self.assertIsNone(self.index._settlement_match(tile, dict(item, category_source=None), tile))

    def test_one_item_with_known_value_does_not_price_the_whole_box(self):
        item = {'kind': 'outline', 'row': 1, 'col': 1, 'height': 1, 'width': 1,
                'quality': 'A', 'category': '收藏纪念', 'detail_prices': [1000]}
        board = {'items': [item], 'visible_cells': [[1, 1]]}
        estimate = estimate_from_board({'board': board})
        self.assertEqual(estimate['strict_low'], estimate['strict_high'])
        self.assertFalse(estimate['complete'])

    def test_unreadable_icon_on_visible_outline_can_belong_to_revealed_category(self):
        board = {'rows': 2, 'columns': 1, 'items': [
            {'kind': 'outline', 'row': 1, 'col': 1, 'height': 2, 'width': 1,
             'quality': 'C', 'category': None}]}
        facts = [{'scope': 'category', 'qualifier': '战术装备', 'metric': 'category_revealed', 'value': 1},
                 {'scope': 'category', 'qualifier': '战术装备', 'metric': 'count', 'value': 1}]
        snapshot = {'board': board, 'confirmed_clues': facts}
        self.assertFalse(estimate_from_board(snapshot)['conflict'])
        board['items'][0]['category'] = '工业物资'
        self.assertTrue(estimate_from_board(snapshot)['conflict'])

    def test_visual_candidate_does_not_raise_opening_floor(self):
        from auction_afk.pilot.advice import final_floor_cap
        from auction_afk.pilot.catalog_valuation import price_index
        prices = price_index()[0]
        sample = {'kind': 'outline', 'row': 1, 'col': 1, 'width': 1, 'height': 1,
                  'quality': 'A', 'category': None, 'visual_match': {'price': 999999}}
        estimate = estimate_from_board({'board': {'items': [sample]}})
        snapshot = {'independent_valuation': estimate, 'balance': 1000000, 'spent_this_match': 0,
                    'limits': {'min_profit': 0, 'risk_reserve': 0, 'max_final_bid': 1000000}}
        self.assertEqual(final_floor_cap(snapshot), prices[None, 'A', (1, 1)][0])
