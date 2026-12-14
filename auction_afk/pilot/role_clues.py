"""Role-specific information already available and conditional clue rewards."""

from .reader import CANONICAL_CATEGORIES, SKILLS, character_name


def role_name(snapshot):
    role = snapshot.get('character') or {}
    raw_name, skill = role.get('name'), role.get('skill')
    name = character_name(raw_name) if isinstance(raw_name, str) else None
    if name in SKILLS and (not skill or skill == SKILLS[name]):
        return name
    if not raw_name:
        return next((name for name, label in SKILLS.items() if label == skill), None)
    return None


def reward_from_receipt(snapshot, event, initiator=None):
    """Only record a skill entitlement after the game confirms its triggering event."""
    actor = role_name(snapshot)
    if actor == '赛维里安' and event == 'auction_won':
        return {'skill': '额外揭示', 'kind': 'item_full_reveal', 'count': 2, 'identity_source': 'await_board'}
    if (actor == '菲欧妮' and event == 'early_auction_detected' and initiator == 'self'
            and snapshot.get('round') in (2, 3, 4)):
        return {'skill': '额外线索', 'kind': 'extra_private_clue', 'count': 2, 'identity_source': 'await_records'}
    return None


def role_clue_score(snapshot, card, candidate, score):
    name = role_name(snapshot)
    round_id = snapshot.get('round')
    text = (card.get('description') or '').replace('服饰日用', '日用服饰')
    if not name or type(round_id) is not int:
        return score, None, False
    facts = snapshot.get('confirmed_clues') or []
    cats = {c for c in CANONICAL_CATEGORIES if c in text}
    if candidate:
        lookup = (candidate['scope'], candidate.get('qualifier'), candidate['metric'])
        if ((name == '卡芙卡' and lookup == ('rank', 'Z', 'count'))
                or (name == '艾莲' and lookup == ('category', '收藏纪念', 'count'))):
            return 0, '开局技能已提供该数量', True
    # Revealing the location of a special item can still be useful even when
    # its quality is known. Only suppress a request whose entire result is covered.
    requested = text.rsplit('藏品的', 1)[-1]
    attrs = {key for key in ('轮廓', '品质', '品类') if key in requested}
    if ('完整信息' not in text and '显示' in text and not candidate and attrs
            and not any(word in text for word in ('最高', '最多', '最少', '最大', '最小', '价值', '随机选择'))):
        if name == '蕾米埃尔' and round_id >= 4 and attrs == {'品质'}:
            return 0, '第4回合技能已显示全部品质', True
        if name == '南宫羽' and cats and cats <= {'珠宝饰品', '收藏纪念'} and attrs == {'轮廓'}:
            return 0, '技能已显示指定品类全部轮廓', True
        if name == '艾莲' and cats == {'收藏纪念'} and round_id >= 2:
            existing = {'轮廓', '品质', '品类'} if round_id >= 3 else {'轮廓'}
            if attrs <= existing:
                return 0, '技能已覆盖收藏纪念类所求属性', True
        if name == '妮可':
            qualities = [f for f in facts if f.get('scope') == 'category'
                         and f.get('metric') == 'quality_revealed' and f.get('value') == 1]
            seen = {f.get('qualifier') for f in qualities}
            before_four = {f.get('qualifier') for f in qualities if f.get('first_seen_round') in (1, 2, 3)}
            if cats and cats <= seen and (attrs <= {'品质', '品类'} or (round_id >= 4 and cats <= before_four)):
                return 0, '已读记录确认这些品类的品质已揭示', True
    if name == '赛维里安' and snapshot['phase'] == 'CLUE_AUCTION' and score > 0 and card.get('description'):
        return score + 2, '拍得后会额外揭示两件藏品，仍按本卡限价', False
    if name == '佩洛伊斯' and card.get('free_claim'):
        return score, '本次按钮明确免费，按已显示的候选领取', False
    if name == '菲欧妮' and snapshot['phase'] == 'CLUE_PURCHASE' and round_id == 1:
        return score, '额外选购仍按卡面价格扣费', False
    if name == '薇薇安' and round_id in (2, 3) and snapshot['phase'] == 'CLUE_PURCHASE':
        return score, '选购结束后再补读窃取线索', False
    if name == '挽昼' and snapshot['phase'] == 'CLUE_PURCHASE':
        return score, '高阶候选按实际内容与价格判断', False
    return score, None, False
