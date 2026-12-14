"""Role-specific information already available and conditional clue rewards."""

from .reader import SKILLS, character_name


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
