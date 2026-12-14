import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from auction_afk.pilot.venue_model import predict_venue, train_venue
from auction_afk.pilot.venue_samples import store_sample, read_samples


class VenueModelTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.venue = '大众场'
        self.rows = [
            {'match_id': f'game{i}', 'venue': self.venue, 'box_value': 3*(1000+i*50)//2,
             'ref_low': 1000+i*50, 'ref_high': 1000+i*50+100, 'observed_at': f'2026-12-{1+i:02d}T12:00:00Z'}
            for i in range(20)]
        for row in self.rows:
            row['ref_at'] = row['observed_at'].replace('12:00', '11:59')
            store_sample(self.root, row)

    def run_fit(self, rows=None, items=()):
        return train_venue(self.root, self.venue, self.rows if rows is None else rows, items)

    def test_wrong_venue_duplicate_or_invalid_rows_rejected(self):
        for change in ({'venue': '富豪场'}, {'match_id': 'game1'}, {'box_value': True},
                       {'ref_low': -1}, {'observed_at': '2026-12-01T12:00:00'}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.run_fit([self.rows[0]|change, *self.rows[1:]])

    def test_validation_truth_never_fitted_in_validation_or_any_other_venue(self):
        model = self.run_fit()
        self.assertEqual(model['validation']['train_count'],15)
        self.assertEqual(model['validation']['count'],5)
        self.assertEqual(model['status'],'active')
        p = predict_venue(self.root,self.venue,1450,1550)
        self.assertGreater(p['predicted_value'],1500)
        self.assertIsNone(predict_venue(self.root,'新贵场',1450,1550))
        altered = [r | {'box_value': 20*r['box_value']} if i>=15 else r for i,r in enumerate(self.rows)]
        model = self.run_fit(altered)
        self.assertEqual(model['validation']['cutoff_utc'],'2026-12-16T12:00:00+00:00')
        self.assertGreater(model['validation']['mae'],10000)

    def test_incomplete_snapshot_wrong_file_and_corruption_never_served(self):
        model = self.run_fit()
        with self.assertRaises(ValueError):
            self.run_fit(self.rows[:-1])
        path = self.root/'public/model.json'
        other = self.root/'upstart/model.json'
        other.parent.mkdir()
        other.write_bytes(path.read_bytes())
        self.assertIsNone(predict_venue(self.root,'新贵场',1200,1500))
        self.assertEqual(predict_venue(self.root,self.venue,1200,1500)['model_id'],model['model_id'])
        model['linear']['intercept'] = 4.0
        path.write_text(json.dumps(model),encoding='utf8')
        self.assertIsNone(predict_venue(self.root,self.venue,1200,1500))

    def test_failed_fitter_preserves_previous_and_untimed_items_not_in_holdout(self):
        old = self.run_fit()
        item = {'venue': self.venue, 'box_value': 1000, 'match_id': 'item-a', 'item_ids':[7], 'observed_at': None}
        with self.assertRaises(ValueError):
            self.run_fit(items=[item])
        self.assertEqual(predict_venue(self.root,self.venue,1100,1500)['model_id'], old['model_id'])
        def item_prior(rows, *args):
            return {'mean_box': 2500} if rows else None
        with patch('auction_afk.pilot.venue_model._item_prior', side_effect=item_prior):
            m = self.run_fit(items=[item])
        self.assertEqual(m['validation']['item_train_count'],0)
        self.assertEqual(m['status'],'shadow')
        self.assertNotEqual(m['linear']['intercept'],old['linear']['intercept'])

    def test_very_small_set_can_train_without_authorizing_automatic_prices(self):
        self.assertEqual(self.run_fit(self.rows[:2])['status'],'shadow')
        self.assertTrue(predict_venue(self.root,self.venue,1000,1100)['predicted_value'] > 0)

    def test_other_publication_while_fitting_cannot_be_overwritten(self):
        self.run_fit(self.rows[:10])
        from auction_afk.pilot import venue_model
        original = venue_model._linear
        newer = {}
        def finish_newer(*args):
            if not newer:
                with patch('auction_afk.pilot.venue_model._linear', original):
                    newer.update(self.run_fit())
            return original(*args)
        with patch('auction_afk.pilot.venue_model._linear', side_effect=finish_newer), self.assertRaises(ValueError):
            self.run_fit(self.rows[:12])
        self.assertEqual(predict_venue(self.root,self.venue,1100,1500)['model_id'],newer['model_id'])

    def test_unchanged_verified_inventory_does_not_require_refitting(self):
        item = {'venue': self.venue, 'box_value': 1000, 'match_id': 'item-b',
                'item_ids':[7], 'observed_at': '2026-11-21T00:00:00Z'}
        def item_prior(rows, *args):
            return {'mean_box': 2500} if rows else None
        with patch('auction_afk.pilot.venue_model._item_prior', side_effect=item_prior):
            self.run_fit(self.rows[:15], [item])
        with patch('auction_afk.pilot.venue_model._item_prior', side_effect=AssertionError('unnecessary refit')):
            model = self.run_fit(items=[item])
        self.assertEqual(model['sample_count'],20)

    def test_quarantined_sample_immediately_revokes_existing_model_and_allows_clean_refit(self):
        old = self.run_fit()
        self.assertEqual(old['status'], 'active')
        conflict = self.rows[0] | {'venue': '富豪场'}
        self.assertEqual(store_sample(self.root, conflict), 'quarantined')
        self.assertIsNone(predict_venue(self.root,self.venue,1450,1550))
        with self.assertRaises(ValueError):
            self.run_fit()  # identical cached input used to return the published model
        rows = read_samples(self.root,self.venue)
        self.assertEqual(len(rows),19)
        repaired = self.run_fit(rows)
        self.assertNotEqual(repaired['model_id'], old['model_id'])
        self.assertIsNotNone(predict_venue(self.root,self.venue,1450,1550))
        with self.assertRaises(ValueError):
            self.run_fit()

    def test_item_quarantine_after_fit_starts_blocks_publication(self):
        row = self.rows[0] | {'item_ids':[7]}
        from auction_afk.pilot import venue_model
        prior_fit = venue_model._item_prior
        def revoke_during_fit(items, *args):
            if items:
                store_sample(self.root, self.rows[0] | {'venue': '新贵场'})
                return {'mean_box': 2000}
            return prior_fit(items,*args)
        with patch('auction_afk.pilot.venue_model._item_prior', side_effect=revoke_during_fit), self.assertRaises(ValueError):
            self.run_fit(self.rows[1:], [row])
        self.assertFalse((self.root / 'public/model.json').exists())

    def test_missing_identity_index_disables_model_after_creation(self):
        self.run_fit()
        (self.root / 'identity-index.sqlite3').unlink()
        self.assertIsNone(predict_venue(self.root,self.venue,1450,1550))

    def test_last_training_row_can_be_revoked_without_leaving_a_forecast(self):
        self.run_fit(self.rows[:1])
        self.assertIsNotNone(predict_venue(self.root,self.venue,1050,1250))
        store_sample(self.root, self.rows[0] | {'venue': '新贵场'})
        empty = self.run_fit([])
        self.assertEqual(empty['sample_count'], 0)
        self.assertIsNone(predict_venue(self.root,self.venue,1050,1250))
        with self.assertRaises(ValueError):
            self.run_fit(self.rows[:1])
