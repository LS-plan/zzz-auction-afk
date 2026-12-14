from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

import cv2
import numpy as np

from auction_afk.pilot.journal import MatchJournal
from auction_afk.pilot.venue_samples import Rejected, extract_match, quarantined_ids, read_item_samples, read_samples, store_sample


class VenueSamplesTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.match = self.root/'match'
        self.match.mkdir()
        self.venue = '新贵场'
        self.settled = {'box_value': 250000, 'winner_total_cost': 300000, 'winner_net': -50000,
                        'personal_net': -41000, 'won': False,
                        'other_net_by_seat': {'1P':-41000, '3P':0, '4P':0}}
        self.opening = {'phase':'CLUE_PURCHASE','round':1,'ui_spent':0,'balance':450000,
                        'venue':self.venue, 'venue_confirmed':True, 'venue_conflict':False}
        self.final = {'phase':'FINAL_AUCTION','seconds_left':7, 'ui_reference':{'low':150000,'high':275000},
                      'venue':self.venue,'venue_confirmed':True,'venue_conflict':False}
        self.lobby = {'phase':'LOBBY','lobby_balance':500000,'venue':self.venue,
                      'venue_fees':{'大众场':0,'新贵场':50000,'富豪场':100000}}
        self.frames = [self.lobby, {'phase':'WAITING_FOR_START','ready_venue':self.venue},
                       self.opening, self.opening, self.final, self.final,
                       {'phase':'SETTLEMENT','settlement':self.settled,'ui_reference':{'low':1,'high':2}}]
        self.save()

    def save(self):
        answer = {'settlement':self.settled, 'settlement_status':'verified', 'match_id':'game',
                  'venue':self.venue, 'captured_at':'2026-12-10T00:00:40+00:00', 'board':{}}
        (self.match/'box-answer.json').write_text(json.dumps(answer),encoding='utf8')
        records = [{'event':'observation','time':f'2026-12-10T00:00:{i:02}+00:00',
                    'snapshot':{'match_id':'game'}|s} for i,s in enumerate(self.frames)]
        (self.match/'events.jsonl').write_text('\n'.join(map(json.dumps, records)),encoding='utf8')

    def test_actual_entry_fee_and_pre_settlement_reference(self):
        row = extract_match(self.match)
        self.assertEqual((row['verified_entry_fee'],row['ref_low'],row['box_value']),(50000,150000,250000))
        self.assertLess(row['ref_at'],row['observed_at'])
        self.assertEqual(store_sample(self.root,row),'inserted')
        self.assertEqual(store_sample(self.root,row),'duplicate')
        self.assertEqual(len(read_samples(self.root,self.venue)),1)

    def test_mismatched_native_id_cannot_become_a_training_sample(self) -> None:
        event = {"event": "sidecar_settlement_sync", "result": "matched", "match_id": "game",
                 "venue": self.venue, "box_value": 250000, "native_match_id": "rec_od_" + "0" * 64}
        with (self.match / "events.jsonl").open("a", encoding="utf8") as stream:
            stream.write("\n" + json.dumps(event))
        with self.assertRaisesRegex(Rejected, "conflicting_native_identity"):
            extract_match(self.match)

    def test_interrupted_match_with_otherwise_valid_records_is_not_trainable(self):
        self.assertEqual(extract_match(self.match)['box_value'], 250000)
        with (self.match/'events.jsonl').open('a', encoding='utf8') as out:
            out.write('\n' + json.dumps({'event':'interrupted_match','reason':'unexpected return to lobby'}) + '\n')
        with self.assertRaisesRegex(Rejected, 'interrupted_game'):
            extract_match(self.match)

    def paid_opening(self):
        self.save()
        target = self.match/'events.jsonl'
        records = [json.loads(x) for x in target.read_text().splitlines()]
        records.pop(3)
        records[0]['snapshot']['entry_fee'] = 50000
        zero = records[2]
        zero['snapshot']['spent_this_match'] = 0
        paid = zero['snapshot'] | {'balance':449000,'ui_spent':1000,'spent_this_match':1000,'remaining_purchases':0}
        order = {'event':'click','name':'购买线索','sent':True,'amount':1000,
                 'token':['game',1,'CLUE_PURCHASE','购买线索',3,1000]}
        receipt = {'event':'clue_result','round':1,'slot':3,'kind':'purchase','price':1000,
                   'price_source':'submitted_and_spend_confirmed'}
        records[3:3] = [order,{'event':'observation','snapshot':paid.copy()},receipt,
                        {'event':'observation','snapshot':paid|{'panel':'RECORD'}},
                        {'event':'click','name':'关闭已有线索','sent':True},
                        {'event':'observation','snapshot':paid|{'balance':450000}},
                        {'event':'observation','snapshot':paid.copy()},
                        {'event':'observation','snapshot':paid|{'phase':'PUBLIC_CLUE'}}]
        for i,e in enumerate(records):
            e.update(index=i,time=f'2026-12-10T00:00:{i:02}+00:00')
            if e['event']=='observation':
                e['image'] = f'{i:04d}.webp'
                frame = np.full((40,40,3),i*12,dtype=np.uint8)
                (self.match/e['image']).write_bytes(cv2.imencode('.webp',frame)[1].tobytes())
        return records

    def test_single_opening_requires_receipt_independent_images_and_reconciled_wallet(self):
        for change in ('valid', 'wrong_fee', 'wrong_slot', 'missing_click', 'wrong_wallet', 'unexplained_stale',
                       'no_public_confirmation', 'mislabelled_venue', 'only_one_paid_frame'):
            with self.subTest(change=change):
                rows = self.paid_opening()
                if change=='wrong_fee': rows[0]['snapshot']['entry_fee'] = 0
                if change=='wrong_slot': rows[5]['slot'] = 1
                if change=='missing_click': rows[3]['sent'] = False
                if change=='wrong_wallet': rows[9]['snapshot']['balance'] += 20000
                if change=='unexplained_stale': rows[7]['sent'] = False
                if change=='no_public_confirmation': rows[10]['snapshot']['phase'] = 'CLUE_PURCHASE'
                if change=='mislabelled_venue': rows[9]['snapshot']['venue'] = '富豪场'
                if change=='only_one_paid_frame':
                    rows = [e for e in rows if e['index'] not in (6,7,8,9,10)]
                (self.match/'events.jsonl').write_text('\n'.join(map(json.dumps,rows)),encoding='utf8')
                if change=='valid':
                    self.assertEqual(extract_match(self.match)['verified_entry_fee'],50000)
                else:
                    with self.assertRaises(Rejected):
                        extract_match(self.match)

    def test_opening_capture_requires_two_saved_zero_wallet_frames_before_first_purchase(self):
        journal = MatchJournal(self.root/'live')
        frame = np.zeros((120,200,3),dtype=np.uint8)
        s = self.opening | {'match_id':'game'}
        for img in (frame,None,frame):
            journal.observe(s,img)
            self.assertTrue(journal.needs_opening_wallet(s))
        journal.observe(s,frame.copy())
        self.assertFalse(journal.needs_opening_wallet(s))
        new = s | {'match_id':'next'}
        journal.observe(new,frame)
        self.assertTrue(journal.needs_opening_wallet(new))

    def test_first_purchase_wallet_debits_before_spending_label_refresh(self):
        target = self.match/'events.jsonl'
        observations = [json.loads(line) for line in target.read_text().splitlines()]
        order = {'event':'click','name':'购买线索','sent':True,'amount':1000,
                 'token':['game',1,'CLUE_PURCHASE','购买线索',3,1000]}
        observations[4:4] = [order,dict(observations[3],snapshot=observations[3]['snapshot'] | {'balance':449000})]
        for i,event in enumerate(observations):
            event['time'] = f'2026-12-10T00:00:{i:02}+00:00'
        target.write_text('\n'.join(map(json.dumps,observations)),encoding='utf8')
        self.assertEqual(extract_match(self.match)['verified_entry_fee'],50000)
        observations[3]['snapshot']['balance']=449000
        observations[2]['snapshot']['balance']=440000
        target.write_text('\n'.join(map(json.dumps,observations)),encoding='utf8')
        with self.assertRaisesRegex(Rejected,'conflicting_opening_wallet'):
            extract_match(self.match)

    def test_settlement_and_single_frame_never_become_predictors(self):
        self.frames.pop(4)
        self.save()
        with self.assertRaisesRegex(Rejected,'no_confirmed_inputs'):
            extract_match(self.match)

    def test_lobby_name_and_conflicting_charge_cannot_identify_a_venue(self):
        self.frames[0] = self.lobby | {'lobby_balance':550000}
        self.save()
        with self.assertRaisesRegex(Rejected,'entry_charge_mismatch'):
            extract_match(self.match)
        self.frames[0] = self.lobby
        self.frames[2] = self.opening | {'venue_conflict':True}
        self.save()
        with self.assertRaisesRegex(Rejected,'conflicting_venue'):
            extract_match(self.match)

    def test_cancelled_ready_and_mixed_games_do_not_feed_training(self):
        self.frames[1:1] = [{'phase':'MATCH_READY','ready_venue':'富豪场'}, self.lobby]
        self.save()
        self.assertEqual(extract_match(self.match)['venue'],self.venue)
        self.frames.append(self.opening)
        self.save()
        with self.assertRaisesRegex(Rejected,'multiple_games'):
            extract_match(self.match)

    def test_enrichment_of_matching_rows_and_no_cross_venue_duplicates(self):
        row = extract_match(self.match)
        external = {k:v for k,v in row.items() if k not in ('ref_low','ref_high','ref_at','observed_at')}
        external.update(observed_at=None,exact_items=[{'quality':3,'value':250000,'cells':4}],
                        item_source='verified_items',item_ids=[123])
        self.assertEqual(store_sample(self.root,external),'inserted')
        self.assertEqual(store_sample(self.root,row),'inserted')
        self.assertEqual(read_samples(self.root,self.venue)[0]['ref_high'],275000)
        self.assertEqual(read_item_samples(self.root,self.venue)[0]['item_ids'],[123])
        self.assertEqual(store_sample(self.root,row|{'venue':'富豪场'}),'quarantined')
        self.assertEqual(quarantined_ids(self.root,self.venue),{row['match_id']})
        self.assertEqual(quarantined_ids(self.root,'富豪场'),{row['match_id']})
        self.assertEqual(quarantined_ids(self.root,'大众场'),set())
        self.assertEqual(read_samples(self.root,self.venue),[])
        self.assertEqual(read_samples(self.root,'富豪场'),[])
        self.assertEqual(store_sample(self.root,row),'quarantined')

    def test_equal_label_and_timestamp_do_not_cross_venues(self):
        row = extract_match(self.match)
        self.assertEqual(store_sample(self.root,row),'inserted')
        other = row | {'venue':'富豪场','match_id':'other-recorder'}
        self.assertEqual(store_sample(self.root,other),'inserted')
        self.assertEqual(quarantined_ids(self.root,self.venue),set())
        self.assertEqual(quarantined_ids(self.root,'富豪场'),set())

    def test_legacy_index_migrates_and_preserves_identical_boxes_with_different_ids(self):
        row = extract_match(self.match) | {'exact_items':[{'quality':3,'value':250000,'cells':4}]}
        self.assertEqual(store_sample(self.root,row),'inserted')
        with closing(sqlite3.connect(self.root / 'upstart' / 'samples.sqlite3')) as db, db:
            db.execute('CREATE UNIQUE INDEX by_items ON samples(item_digest) WHERE item_digest IS NOT NULL')
        other = row | {'match_id':'other-match'}
        self.assertEqual(store_sample(self.root,other),'inserted')
        self.assertEqual(store_sample(self.root,other),'duplicate')
        self.assertEqual({sample['match_id'] for sample in read_samples(self.root,self.venue)},
                         {row['match_id'], 'other-match'})

    def test_absent_or_corrupt_registry_does_not_resurrect_records(self):
        index = self.root/'identity-index.sqlite3'
        self.assertEqual(quarantined_ids(self.root,self.venue),set())
        self.assertFalse(index.exists())
        row = extract_match(self.match)
        self.assertEqual(store_sample(self.root,row),'inserted')
        index.unlink()
        with self.assertRaises(sqlite3.Error):
            quarantined_ids(self.root,self.venue)
        with self.assertRaises(sqlite3.Error):
            read_samples(self.root,self.venue)
        with self.assertRaises(sqlite3.Error):
            store_sample(self.root,row)
        self.assertFalse(index.exists())
        index.write_bytes(b'bad registry')
        with self.assertRaises(sqlite3.Error):
            quarantined_ids(self.root,self.venue)
