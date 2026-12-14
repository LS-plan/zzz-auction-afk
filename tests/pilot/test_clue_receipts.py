import unittest

from auction_afk.pilot.clue_results import ClueResultTracker


def card(slot, text, **extra):
    return dict(slot=slot, description=text, **extra)


class ClueReceiptTests(unittest.TestCase):
    def setUp(self):
        self.tracker = ClueResultTracker()
        self.buy = dict(match_id='A', round=1, phase='CLUE_PURCHASE', ui_spent=0,
                        clue_candidates=[card(1, '随机选择1种品类，显示所选品类全部藏品的品质。',
                                              available=True, price=1000)])
        self.receipt = self.buy | dict(ui_spent=1000, clue_candidates=[
            card(1, '已揭示日用服饰品类下全部藏品的品质与品类信息。', confirmed=True)])
        self.buy_token = ('A',1,'CLUE_PURCHASE','购买线索',1,1000,'随机选择1种品类',1)
        self.auction = dict(match_id='A',round=1,phase='CLUE_AUCTION',ui_spent=1000,clue_candidates=[
            card(1,'随机品类'),card(2,'总数量为?'),card(3,'总价值为?')])
        self.bid_token = ('A',1,'CLUE_AUCTION','竞价线索',3,600,'总价值为?',None)
        self.win = self.auction | dict(clue_auction_result='won', ui_spent=1600, clue_candidates=[
            card(1,'总价值为500。',confirmed=True)])

    def test_private_order_reconciles_changed_text_once(self):
        self.tracker.update(self.buy)
        self.tracker.sent(self.buy_token, self.buy)
        self.assertEqual(self.tracker.update(self.buy), [])
        result, = self.tracker.update(self.receipt)
        self.assertEqual((result['price'],result['price_source']), (1000,'submitted_and_spend_confirmed'))
        self.assertEqual(self.tracker.update(self.receipt), [])

    def test_private_green_check_without_same_match_round_and_slot_has_no_price(self):
        for index, modified in [(0,'B'),(1,2),(4,2)]:
            with self.subTest(index=index):
                tracker = ClueResultTracker()
                tracker.update(self.buy)
                token = list(self.buy_token)
                token[index] = modified
                tracker.sent(tuple(token),self.buy)
                self.assertEqual(tracker.update(self.receipt), [])
        tracker = ClueResultTracker()
        tracker.update(self.buy)
        tracker.sent(self.buy_token,self.buy)
        self.assertEqual(tracker.update(self.receipt | {'round':2}), [])

    def test_previous_round_green_card_cannot_claim_slot_before_purchase(self):
        ghost = self.buy | dict(round=2, ui_spent=700, remaining_purchases=1, clue_candidates=[
            card(1,'已揭示上回合的获拍线索',confirmed=True,price=1400)])
        self.assertEqual(self.tracker.update(ghost), [])
        fresh = self.buy | dict(round=2,ui_spent=700,remaining_purchases=1)
        self.tracker.update(fresh)
        token = list(self.buy_token)
        token[1] = 2
        self.tracker.sent(token,fresh)
        self.assertEqual(self.tracker.update(ghost), [])
        final = self.receipt | dict(round=2,ui_spent=1700,remaining_purchases=0)
        result, = self.tracker.update(final)
        self.assertEqual((result['price'],result['price_source']),(1000,'submitted_and_spend_confirmed'))

    def test_private_uncharged_order_does_not_count_without_success_receipt(self):
        self.tracker.update(self.buy)
        self.tracker.sent(self.buy_token, self.buy)
        self.assertEqual(self.tracker.update(self.buy | {'ui_spent': 1000}), [])

    def accepted_lead(self):
        self.tracker.update(self.auction)
        self.tracker.sent(self.bid_token, self.auction)
        rows = self.auction['clue_candidates'].copy()
        rows[2] = rows[2] | {'leading_self':True,'leading_bid':600}
        self.tracker.update(self.auction | {'clue_candidates':rows})

    def test_auction_result_reorders_card_but_lead_and_charge_match(self):
        self.accepted_lead()
        result, = self.tracker.update(self.win)
        self.assertEqual((result['slot'],result['display_slot'],result['price']), (3,1,600))
        self.assertEqual(self.tracker.update(self.win), [])

    def test_public_green_check_during_auction_transition_does_not_consume_real_receipt(self):
        stale = self.auction | dict(clue_auction_result='won', clue_candidates=[
            card(1, '珠宝饰品的平均价值为3685.71。', confirmed=True)])
        self.assertEqual(self.tracker.update(stale), [])
        self.assertEqual(self.tracker.update(stale), [])
        self.accepted_lead()
        actual = self.win | dict(clue_candidates=[card(1,'总价值为500。', confirmed=True,
                                                       leading_self=True, leading_bid=600)])
        result, = self.tracker.update(actual)
        self.assertEqual((result['slot'], result['display_slot'], result['price']), (3, 1, 600))
        self.assertEqual(self.tracker.update(actual), [])

    def test_visible_own_win_is_recognized_when_candidates_were_missed(self):
        actual = self.win | dict(clue_candidates=[card(1,'总价值为500。', confirmed=True,
                                                       leading_self=True, leading_bid=600)])
        result, = self.tracker.update(actual)
        self.assertEqual((result['slot'], result['price'], result['price_source']), (None, 600, 'own_winning_receipt'))

    def test_unsuccessful_bid_and_unrecognized_spending_are_never_expenses(self):
        self.accepted_lead()
        self.tracker.update(self.auction | {'clue_candidates': [card(3,'总价值为?',outbid_self=True,leading_bid=800)]})
        result, = self.tracker.update(self.win)
        self.assertIsNone(result['price'])
        self.tracker = ClueResultTracker()
        self.accepted_lead()
        result, = self.tracker.update(self.win | {'ui_spent':2000})
        self.assertIsNone(result['price'])
        self.tracker = ClueResultTracker()
        self.accepted_lead()
        empty = self.auction | {'clue_auction_result':'empty','clue_candidates':[]}
        self.assertEqual(self.tracker.update(empty),[])
        result, = self.tracker.update(empty)
        self.assertEqual(result['kind'], 'auction_empty')
        self.assertNotIn('price',result)
