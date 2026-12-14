import unittest
from unittest.mock import Mock

from auction_afk.pilot.advice import MatchMemory, can_take_clue, early_fee_ceiling, local_advice, prepare_policy
from auction_afk.pilot.automation import AuctionCycle
from auction_afk.pilot.reader import ScreenReader, SKILLS, category_reveal_scope, character_name, confirmed_clue_facts, parse_stat
from auction_afk.pilot.role_clues import reward_from_receipt, role_clue_score
from auction_afk.pilot.advice import select_purchase_clue


def test_purchase_ranking_accounts_for_fee_when_candidates_have_estimates():
    high = dict(slot=1, price=3000, information_score=5, information_value_estimate=4500)
    value = dict(slot=2, price=1000, information_score=4, information_value_estimate=3600)
    free = dict(slot=3, price=0, information_score=3, information_value_estimate=2700, free_claim=True)
    assert select_purchase_clue({}, [high, value]) is value
    assert select_purchase_clue({}, [high, value, free]) is free
    assert select_purchase_clue({}, [high, dict(slot=2, price=1000, information_score=4)]) is high
from auction_afk.pilot.clue_results import ClueResultTracker
from auction_afk.pilot.catalog_valuation import role_valuation_constraints
from auction_afk.pilot.miyabi import role_context
from auction_afk.pilot.yeshunguang import yeshunguang_context
from auction_afk.pilot.settings import DEFAULTS, LIMITS


def context(role, rnd=1, phase='CLUE_PURCHASE', facts=None):
    return dict(phase=phase, round=rnd, character={'name': role, 'skill': SKILLS[role]},
                confirmed_clues=facts or [], available=True)


def evaluate(role, text, rnd=1, phase='CLUE_PURCHASE', facts=None):
    card = dict(description=text)
    candidate = parse_stat(text.replace('？','0').replace('?','0'), 'candidate')
    return role_clue_score(context(role, rnd, phase, facts), card, candidate, 5)


class RoleClueTests(unittest.TestCase):
    def test_every_selection_requires_its_own_skill_with_full_or_short_label(self):
        expected = {
            '挽昼': ('挽昼','高阶线索'), '蕾米埃尔': ('蕾米埃尔・丹','品质全显'), '雅': ('星见雅','逐级揭示'),
            '薇薇安': ('薇薇安·班希','线索窃取'), '卡芙卡': ('卡芙卡','Z级检测'), '南宫羽': ('南宫羽','贵重检测'),
            '佩洛伊斯': ('佩洛伊斯','免费线索'), '艾莲': ('艾莲·乔','收藏揭示'),
            '赛维里安': ('赛维里安·洛威尔','额外揭示'), '叶瞬光': ('叶瞬光','品类揭示'),
            '菲欧妮': ('菲欧妮·蕾法爱菈','额外线索'), '妮可': ('妮可・德玛拉','轮廓透视')}
        self.assertEqual(set(SKILLS),set(expected))
        for name,(label,skill) in expected.items():
            with self.subTest(name=name):
                self.assertEqual(character_name(label),name)
                self.assertIsNone(character_name('未解锁'+label))
                self.assertEqual(SKILLS[name],skill)
                cycle = AuctionCycle(DEFAULTS | {'character':name})
                sel = dict(phase='CHARACTER_SELECT',pending_character=character_name(label),pending_skill=skill,
                           role_confirm=(1344,848),role_locked=False)
                confirm = cycle.command(sel,{'match_id':'m','round':None},{},10)
                self.assertEqual(confirm.name,'确定角色')
                self.assertIsNone(cycle.refreshed_control(confirm,sel | {'pending_skill':'未知技能'}))
                cycle.sent(confirm,10)
                self.assertTrue(cycle.role_matches_lobby({'character':{'name':name,'skill':skill}}))

    def test_conflicting_character_and_skill_disables_specialized_valuation(self):
        snapshot = context('雅', 3) | {'character':{'name':'雅','skill':'品类揭示'},
                                       'board':{'items':[{'kind':'outline','quality':'B'}]}}
        self.assertIsNone(role_context(snapshot))
        self.assertIsNone(yeshunguang_context(snapshot))
        self.assertFalse(role_valuation_constraints(snapshot)['role_notes'])

    def test_yeshunguang_requires_an_observed_whole_category_to_exclude_unknown_items(self):
        item = {'kind':'outline','quality':'A','category':'珠宝饰品'}
        s = context('叶瞬光',3) | {'board':{'items':[item,item]}}
        self.assertEqual(yeshunguang_context(s)['categories_revealed'],[])
        self.assertEqual(category_reveal_scope('显示1件珠宝饰品类藏品的品质。'),())
        s['confirmed_clues'] = confirmed_clue_facts('显示珠宝饰品类藏品的轮廓和品质。','skill')
        c = yeshunguang_context(s)
        self.assertIn('珠宝饰品',c['skill_categories'])
        self.assertNotIn('珠宝饰品',c['category_counts'])
        s['confirmed_clues'].append(parse_stat('珠宝饰品类藏品的总数量为3件。','table'))
        self.assertEqual(yeshunguang_context(s)['category_counts']['珠宝饰品'],3)

    def test_miyabi_and_remiel_use_only_reached_rounds(self):
        m = context('雅',2) | {'board':{'items':[{'kind':'outline','quality':q} for q in 'CBA']}}
        self.assertEqual(role_context(m)['visible_skill_ranks'],['C','B'])
        self.assertEqual(role_context(m)['future_skill_ranks'],['A'])
        for rnd,expected in ((2,False),(4,True)):
            r = context('蕾米埃尔',rnd) | {'early_final':True,'board':{'visible_cells':[[1,1]]}}
            self.assertEqual(role_valuation_constraints(r)['all_qualities_revealed'],expected)

    def test_severian_won_receipt_triggers_two_reveals_and_no_box_value(self):
        snap = context('赛维里安',2,'CLUE_AUCTION') | {'match_id':'m','clue_auction_result':None}
        tracker = ClueResultTracker()
        cards = [dict(slot=i,description=f'线索{i}',available=True,leading_self=i==1,leading_bid=700,
                      confirmed=False) for i in (1,2,3)]
        self.assertEqual(tracker.update(snap | {'clue_candidates':cards}),[])
        for event in ('purchase','auction_empty','BID_CLUE','early_auction_detected'):
            self.assertIsNone(reward_from_receipt(snap,event))
        won = snap | {'clue_candidates':[cards[0] | {'confirmed':True}],'clue_auction_result':'won'}
        receipt, = tracker.update(won)
        self.assertEqual(reward_from_receipt(snap,receipt['kind']),
                         {'skill':'额外揭示','kind':'item_full_reveal','count':2,'identity_source':'await_board'})
        self.assertEqual(tracker.update(won),[])
        self.assertEqual(snap['confirmed_clues'],[])

    def test_fione_rewards_only_self_in_rounds_two_through_four(self):
        for rnd in (1,2,3,4):
            for initiator in ('unknown','other','self'):
                reward = reward_from_receipt(context('菲欧妮',rnd),'early_auction_detected',initiator)
                self.assertEqual(reward is not None, rnd >= 2 and initiator == 'self')

    def test_fione_last_round_extra_clues_require_a_live_decision_to_improve(self):
        s = context('菲欧妮',4,'PUBLIC_CLUE') | {
            'balance':2_000_000,'spent_this_match':0,'limits':dict(LIMITS,max_final_bid=1_000_000),
            'early_auction':{'fee':10_000,'starting_bid':80_000,'available':True},
            'ui_reference':{'low':300_000,'high':1_000_000},'valuation_source':'screen',
            'confirmed_clues':[parse_stat('珠宝饰品类藏品的总价值为300,000。','personal')]}
        self.assertGreaterEqual(early_fee_ceiling(s),10_000)
        self.assertIsNone(early_fee_ceiling(s | {'character':{'name':'挽昼','skill':'高阶线索'}}))
        s['confirmed_clues'] = [parse_stat('所有藏品的总价值为300,000。','personal')]
        self.assertIsNone(early_fee_ceiling(s))

    def test_vivian_records_separate_received_clues_from_public_and_unresolved_rewards(self):
        reader = Mock()
        reader.lines.return_value = ['公共线索：所有A级藏品的总数量为2件。','窃取线索：所有Z级藏品的总数量为1件。',
                                     '技能线索：将随机获得一条线索。','技能线索：其他藏品的总价值为？']
        confirmed = ScreenReader._read_records(reader,None)
        self.assertEqual([(f['source'],f['qualifier'],f['value']) for f in confirmed],
                         [('public','A',2),('skill','Z',1)])

    def test_fixed_role_scopes_and_rounds(self):
        cases = [
            ('南宫羽', '显示珠宝饰品类藏品的轮廓。', 3, True),
            ('南宫羽', '显示珠宝饰品类藏品的轮廓和品质。', 3, False),
            ('南宫羽', '显示战术装备类藏品的轮廓。', 1, False),
            ('艾莲', '收藏纪念类藏品的总数量为？件。', 1, True),
            ('艾莲', '显示收藏纪念类藏品的品质。', 2, False),
            ('艾莲', '显示收藏纪念类藏品的品质。', 3, True),
            ('艾莲', '显示收藏纪念类藏品的完整信息。', 4, False),
            ('卡芙卡', '所有Z级藏品的总数量为？件。', 1, True),
            ('卡芙卡', '所有Z级藏品的总价值为？。', 1, False),
            ('蕾米埃尔', '随机显示3件藏品的品质。', 3, False),
            ('蕾米埃尔', '随机显示3件藏品的品质。', 4, True),
            ('蕾米埃尔', '随机显示1件最高价值藏品的品质。', 4, False),
        ]
        for name, clue, rnd, expected in cases:
            with self.subTest(name=name, clue=clue, rnd=rnd):
                self.assertEqual(evaluate(name,clue,rnd)[2], expected)

    def test_nicole_only_recognized_category_is_covered(self):
        facts = [dict(f,first_seen_round=2) for f in confirmed_clue_facts('显示珠宝饰品类藏品的品质与品类信息。','skill')]
        self.assertTrue(evaluate('妮可','显示珠宝饰品类藏品的品质。',2,facts=facts)[2])
        self.assertFalse(evaluate('妮可','显示战术装备类藏品的品质。',2,facts=facts)[2])
        self.assertFalse(evaluate('妮可','显示珠宝饰品类藏品的轮廓。',2,facts=facts)[2])
        self.assertTrue(evaluate('妮可','显示珠宝饰品类藏品的轮廓。',4,facts=facts)[2])
        late = [dict(f,first_seen_round=4) for f in facts]
        self.assertFalse(evaluate('妮可','显示珠宝饰品类藏品的轮廓。',4,facts=late)[2])
        self.assertFalse(evaluate('妮可','显示珠宝饰品类藏品的品质。',4,facts=[])[2])

    def test_rewards_affect_value_only_in_the_right_phase(self):
        text = '随机显示1件藏品的完整信息。'
        self.assertEqual(evaluate('赛维里安',text,2,'CLUE_AUCTION')[0],7)
        self.assertEqual(evaluate('赛维里安',text,2,'CLUE_PURCHASE')[0],5)
        self.assertEqual(evaluate('薇薇安',text,2)[0],5)
        self.assertEqual(evaluate('挽昼',text,1)[0],5)

    def test_free_claim_limited_to_three_distinct_attempts_in_match(self):
        cycle = AuctionCycle(DEFAULTS)
        c = dict(slot=1, description='所有藏品的总价值为？', price=0, free_claim=True, available=True, clue_cap=0)
        s = context('佩洛伊斯') | dict(match_id='m',request_id='rq',balance=0,seconds_left=15,remaining_purchases=0,
                        clue_candidates=[c],local_valuation=None,limits=dict(LIMITS),allowed_actions=['WAIT'])
        for i in range(1,5):
            s.update(round=i,allowed_actions=['WAIT'])
            prepare_policy(s)
            MatchMemory._allow(s)
            choice=local_advice(s)
            self.assertEqual(choice['action'],'BUY_CLUE')
            cmd=cycle.command(s,s,choice,10*i)
            if i==4:
                self.assertIsNone(cmd)
            else:
                self.assertTrue(cmd)
                cycle.sent(cmd,10*i)
                self.assertIsNone(cycle.command(s,s,choice,10*i+3))

    def test_fione_extra_purchase_is_paid_and_uses_quota(self):
        cycle = AuctionCycle(DEFAULTS)
        s=context('菲欧妮') | dict(match_id='m',req_id='rq',balance=1000,remaining_purchases=2,seconds_left=15,
                    clue_candidates=[dict(slot=1,description='高价值线索',available=True,price=1000,clue_cap=1000)],
                    allowed_actions=['BUY_CLUE'])
        a=dict(action='BUY_CLUE',amount=1000,clue_slot=1)
        cmd=cycle.command(s,s,a,1)
        self.assertFalse(cmd.token[8])
        self.assertEqual(cmd.token[5],1000)
        cycle.sent(cmd,1)
        self.assertIsNone(cycle.command(s,s,a,4))
        s['remaining_purchases']=1
        self.assertIsNotNone(cycle.command(s,s,a,6))
        self.assertFalse(can_take_clue(s,s['clue_candidates'][0] | {'clue_cap':0,'information_score':10},'price'))
