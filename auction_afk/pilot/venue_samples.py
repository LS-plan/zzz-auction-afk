import json
from hashlib import sha256


def _key(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def match_key(match_id):
    """Use the same opaque key from the first live frame through journal retries."""
    return _key(['match', match_id])


def settlement_ledger(settled):
    """Preserve the identities and individual profits printed on the four-player result."""
    ledger = dict(winner_cost=settled['winner_total_cost'], winner_net=settled['winner_net'],
                  profit=settled['personal_net'], won=settled['won'])
    other_net = settled.get('other_net_by_seat') or {}
    seats = {'1P', '2P', '3P', '4P'}
    if len(other_net) == 3 and other_net.keys() <= seats and all(type(v) is int for v in other_net.values()):
        winner_seat = (seats - other_net.keys()).pop()
        all_net = other_net | {winner_seat: settled['winner_net']}
        if (winner_seat == '1P') == settled['won'] and all_net['1P'] == settled['personal_net']:
            ledger.update(winner_seat=winner_seat, seat_net=all_net)
    return ledger
