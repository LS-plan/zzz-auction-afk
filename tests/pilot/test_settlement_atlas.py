from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import numpy as np

from auction_afk.pilot import item_artwork, settlement_atlas as atlas, settlement_board as grid
from auction_afk.pilot.item_embedder import EmbeddingMatch
from auction_afk.pilot.journal import MatchJournal
from auction_afk.pilot.venue_learning import update_after_match
from auction_afk.pilot.venue_samples import read_item_samples, reconciled_board_items as _board_items, store_sample


class SecondaryCheck(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.index = item_artwork.ItemArtworkIndex(Path(folder.name), ml_dir=Path(folder.name))
        self.index.embedder = Mock()
        self.item = dict(row=1, col=1, width=1, height=2, cells=2, quality='C', category=None)
        self.tile = np.zeros((103, 51, 3), np.uint8)
        marks = json.loads(atlas.ATLAS_PATH.read_text(encoding='ascii'))
        self.mark = int(marks['412021303'][1], 16)
        self.weak = EmbeddingMatch(500, '日用服饰', 'C', .93, .08)

    def answer(self, second=None):
        self.index.embedder.match_crop.return_value = second or self.weak
        with patch.object(item_artwork, 'icon_hash', return_value=self.mark):
            return self.index._atlas_consensus(self.tile, self.item, self.weak)

    def test_gallery_covers_every_ordinary_id_exactly_once(self):
        covered = [e['id'] for group in atlas._gallery().values() for e, _ in group]
        self.assertEqual(sorted(covered), sorted(k for k, e in self.index.entries.items()
                                                if e['quality'] in ('C', 'B', 'A')))
        self.assertEqual(len(covered), 187)

    def test_price_views_and_fingerprint_resolve_category_without_inflating_margin(self):
        self.index.embedder.match_crop.return_value = self.weak
        with patch.object(item_artwork, 'icon_hash', return_value=self.mark):
            m = self.index._settlement_match(self.tile[2:-2, 2:-2], self.item, self.tile)
        self.assertEqual((m['catalog_id'], m['category'], m['price']), (412021303, '珠宝饰品', 500))
        self.assertEqual([v['inset'] for v in m['views']], [2, 4])
        self.assertEqual(m['views'][0]['margin'], .08)
        self.assertNotIn('margin', m)
        self.assertTrue(atlas.check_consensus(self.item, m))

    def test_previous_strong_identity_wins_without_extra_work(self):
        self.index.embedder.match_crop.return_value = EmbeddingMatch(500, '日用服饰', 'C', .94, .36)
        with patch.object(item_artwork, 'icon_hash', side_effect=AssertionError('unexpected fallback')):
            m = self.index._settlement_match(self.tile[2:-2, 2:-2], self.item, self.tile)
        self.assertEqual(m['source'], 'visual_embedding')
        self.index.embedder.match_crop.assert_called_once()

    def test_conflicting_price_strong_category_or_weak_second_view_abstains(self):
        for v in [EmbeddingMatch(600, '珠宝饰品', 'C', .97, .80),
                  EmbeddingMatch(500, '日用服饰', 'C', .94, .22),
                  EmbeddingMatch(500, '珠宝饰品', 'C', .84, .60),
                  EmbeddingMatch(500, '珠宝饰品', 'B', .91, .30)]:
            with self.subTest(view=v):
                self.assertIsNone(self.answer(v))
        self.index.embedder.match_crop.return_value = None
        with patch.object(item_artwork, 'icon_hash', return_value=self.mark):
            self.assertIsNone(self.index._atlas_consensus(self.tile, self.item, self.weak))

    def test_distance_tie_bad_category_or_higher_quality_abstains(self):
        entry = self.index.entries[412021303]
        self.assertIsNone(atlas.nearest(self.mark, dict(self.item, category='日用服饰')))
        for quality in ['S', 'Z']:
            self.assertIsNone(atlas.nearest(self.mark, dict(self.item, quality=quality)))
        with patch.object(atlas, '_gallery', return_value={('C', 1, 2): [(entry, (0,)), (entry, (1,))]}):
            self.assertIsNone(atlas.nearest(0, self.item))
            self.assertIsNone(atlas.nearest(2**256-1, self.item))

    def test_missing_or_partial_asset_does_not_leave_a_single_winner(self):
        with TemporaryDirectory() as tmp, patch.object(atlas, 'ATLAS_PATH', Path(tmp)/'test.json'):
            self.addCleanup(atlas._gallery.cache_clear)
            for data in [None, '{', '{"412021303": ["bad"]}']:
                if data is not None:
                    atlas.ATLAS_PATH.write_text(data, encoding='ascii')
                atlas._gallery.cache_clear()
                self.assertIsNone(atlas.nearest(self.mark, self.item))

    def test_stored_match_rechecked_even_when_item_sum_is_exact(self):
        m = self.answer()
        item = dict(self.item, visual_match=m)
        board = dict(items=[item], item_count=1, occupied_cells=2)
        self.assertEqual(_board_items(board, 500), [dict(quality=1, value=500, cells=2)])
        self.assertIsNone(_board_items(board, 501))
        for key, bad in [('views', []), ('views', [m['views'][0]]*2), ('hash_distance', 99),
                         ('hash_gap', 0), ('icon_hash', 'z'*64), ('catalog_id', 0), ('category', '日用服饰')]:
            altered = dict(item, visual_match=dict(m, **{key: bad}))
            self.assertIsNone(_board_items(dict(board, items=[altered]), 500), key)
        altered = deepcopy(board)
        altered['items'][0]['visual_match']['views'][1]['similarity'] = float('nan')
        self.assertIsNone(_board_items(altered, 500))

    def test_no_overlap_or_out_of_grid_even_when_total_and_cell_count_match(self):
        item = dict(self.item, visual_match=self.answer())
        board = dict(items=[item, dict(item, col=2)], item_count=2, occupied_cells=4)
        self.assertIsNotNone(_board_items(board, 1000))
        for change in [dict(row=2, col=1), dict(row=10), dict(col=13), dict(col=True), dict(cells=3)]:
            self.assertIsNone(_board_items(dict(board, items=[item, board['items'][1] | change]), 1000))


class SettlementGeometry(unittest.TestCase):
    def setUp(self):
        self.box = np.zeros((515, 618, 3), np.uint8)
        self.box[2:152, 2:152] = (210, 173, 50)
        # A partly darkened tile used to be marked vacant.
        self.box[109:149, 58:82] = 0
        self.artwork = Mock()
        self.artwork.embedder.match_crop.return_value = EmbeddingMatch(120000, '日用服饰', 'S', .94, .56)
        self.artwork.visual_candidate.return_value = {'catalog_id': 4223021}

    def test_partial_dark_cell_requires_two_matching_views_and_preserves_coordinates(self):
        board = grid.read_settlement_board(self.box)
        self.assertEqual(board.get('interrupted_squares'), [[1, 1, 8]])
        fixed = grid.restore_outlines(self.box, board, {}, self.artwork)
        self.assertEqual((fixed['occupied_cells'], fixed['item_count'], fixed['uncertain_cells']), (9, 1, []))
        self.assertEqual(fixed['items'][0]['image_rect'], [0, 0, 154, 154])
        self.assertNotIn('visual_match', fixed['items'][0])
        self.assertEqual(self.artwork.embedder.match_crop.call_count, 2)
        self.assertEqual(grid.restore_outlines(self.box, fixed, {}, self.artwork), fixed)

    def test_empty_cell_and_real_divider_are_not_repaired(self):
        self.box[108:150, 57:98] = 0
        self.assertNotIn('interrupted_squares', grid.read_settlement_board(self.box))
        self.box[2:152, 50:53] = 0
        self.assertFalse(grid._closed_square(np.max(self.box, axis=2) < 72, 0, 0))

    def test_category_overlap_and_identity_conflict_remain_unknown(self):
        board = grid.read_settlement_board(self.box)
        for hints in [{(1, 1): {('珠宝饰品', 'S', None, None)}},
                      {(1, 2): {('日用服饰', 'S', None, None)}}]:
            self.assertEqual(grid.restore_outlines(self.box, board, hints, self.artwork)['item_count'], 0)
        self.artwork.visual_candidate.side_effect = [{'catalog_id': 4223021}, {'catalog_id': 1}]
        self.assertEqual(grid.restore_outlines(self.box, board, {}, self.artwork)['occupied_cells'], 8)

    def test_red_tiles_are_not_repaired_from_one_dark_square(self):
        self.box[self.box[:, :, 0] > 0] = (179, 35, 26)
        board = grid.read_settlement_board(self.box)
        self.assertEqual(grid.restore_outlines(self.box, board, {}, self.artwork)['item_count'], 0)
        self.artwork.embedder.match_crop.assert_not_called()


class JournalFrameSelection(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.artwork = Mock()
        self.log = MatchJournal(self.root / 'journal', self.artwork)
        self.snapshot = dict(match_id='id-one', phase='SETTLEMENT', venue='大众场',
                             settlement=dict(box_value=500, winner_total_cost=350, winner_net=150,
                                             personal_net=150, won=True,
                                             other_net_by_seat={'2P': -5, '3P': -10, '4P': -20}))
        item = dict(row=1, col=1, width=1, height=2, cells=2, quality='C', category=None)
        board = dict(items=[item], item_count=1, occupied_cells=2, uncertain_cells=[],
                     item_count_by_quality={'C': 1})
        read = patch('auction_afk.pilot.journal.read_settlement_board', return_value=board)
        read.start()
        self.addCleanup(read.stop)
        self.frame = np.zeros((1112, 1922, 3), np.uint8)
        self.writer = patch.object(self.log, '_write_answer_image')
        self.saved = self.writer.start()
        self.addCleanup(self.writer.stop)

    def reset_view(self, complete):
        def annotate(box, items, **kwargs):
            if complete:
                items[0]['visual_match'] = dict(source='visual_embedding', price=500,
                                                margin=.42, similarity=.97)
        self.artwork.annotate_settlement.side_effect = annotate
        return self.log.record_box_answer(self.snapshot, self.frame)

    def test_blurry_late_frame_cannot_replace_an_exact_board_or_send_twice(self):
        self.assertEqual(self.reset_view(False)['settlement_status'], 'pending')
        confirmed = self.reset_view(True)
        self.assertEqual(confirmed['settlement_status'], 'verified')
        written = self.saved.call_count
        path = self.log.directory / 'box-answer.json'
        original = path.read_bytes()
        self.assertIsNone(self.reset_view(False))
        self.assertEqual(self.saved.call_count, written)
        self.assertEqual(path.read_bytes(), original)
        self.snapshot['match_id'] = 'id-two'
        self.assertEqual(self.reset_view(False)['settlement_status'], 'pending')
        self.assertIsNone(self.log.verified_at)

    def test_exact_late_frame_notifies_once_with_same_id_and_first_timestamp(self):
        self.reset_view(False)
        partial = self.reset_view(False)
        self.assertEqual(partial['settlement_status'], 'verified')
        self.assertIsNone(_board_items(partial['board'], 500))
        exact = self.reset_view(True)
        self.assertIsNotNone(exact)
        for key in ('match_id', 'captured_at', 'settlement'):
            self.assertEqual(exact[key], partial[key])
        parts = _board_items(exact['board'], 500)
        self.assertIsNotNone(parts)
        self.assertIsNone(self.reset_view(True))
        base = dict(match_id=partial['match_id'], venue='大众场', box_value=500,
                    observed_at=partial['captured_at'], ledger={'profit': 150})
        enriched = base | dict(exact_items=parts, ledger={'profit': 150, 'verified_item_count': 1})
        self.assertEqual(store_sample(self.root, base), 'inserted')
        # This importer returns 'inserted' for both UPSERT paths. Check the row itself.
        self.assertEqual(store_sample(self.root, enriched), 'inserted')
        self.assertEqual(store_sample(self.root, enriched), 'duplicate')
        saved, = read_item_samples(self.root, '大众场')
        self.assertEqual(saved['match_id'], base['match_id'])
        self.assertEqual(saved['ledger'], enriched['ledger'])
        self.assertEqual(saved['exact_items'], parts)
        self.assertFalse(read_item_samples(self.root, '新贵场'))

    def test_partial_stationary_frame_retries_only_once(self):
        self.reset_view(False)
        self.reset_view(False)
        for _ in range(10):
            self.assertIsNone(self.reset_view(False))
        self.assertEqual(self.artwork.annotate_settlement.call_count, 2)

    def test_busy_training_coalesces_enrichment_and_native_link(self):
        pending = []
        match = self.root / 'matches'
        match.mkdir()
        with patch('auction_afk.pilot.venue_learning._worker.submit', side_effect=pending.append), \
                patch('auction_afk.pilot.venue_learning.import_match',
                      return_value=('大众场', 'accounting_only')) as importer:
            for _ in range(3):
                update_after_match(self.root, match, {}, Mock(), refresh_receipt=True)
            self.assertEqual(len(pending), 1)
            pending.pop()()
            self.assertEqual(len(pending), 1)
            pending.pop()()
            self.assertFalse(pending)
            self.assertEqual(importer.call_count, 2)
