from time import time
from unittest.mock import patch

from auction_afk.pilot.release_predictor import ReleaseSession
from auction_afk.pilot.venue_samples import match_key


def test_amount_alone_cannot_link_even_matching_venue():
    session = ReleaseSession()
    session.online = True
    stamp = time()
    state = dict(last_updated=stamp, screen_type="debrief", venue_confirmed=True, detected_venue="dazhong",
                 settlement_value=215000)
    hud = dict(state=state, settlement_live=dict(blind_box_value=215000))
    with patch.object(session.client, "_get_json", return_value=hud):
        assert session.settlement_status(1, "富豪场", 215000, 20) == "pending"
        assert session.settlement_status(1, "大众场", 215001, 21) == "pending"
        state["last_updated"] = stamp - 8
        assert session.settlement_status(1, "大众场", 215000, 25) == "pending"
        state["last_updated"] = stamp
        state["settlement_value"] = 5000
        assert session.settlement_status(1, "大众场", 215000, 26) == "pending"
        state["settlement_value"] = 215000
        assert session.settlement_status(1, "大众场", 215000, 27) == "pending"
        assert session.settlement_status(1, "大众场", 215000, 28) == "unconfirmed"
        assert session.settlement_status(2, "大众场", 215001, 27) == "pending"
        assert session.settlement_status(2, "大众场", 215001, 35) == "unconfirmed"


def test_stable_receipt_requires_two_new_accounting_frames():
    session = ReleaseSession()
    session.online = True
    session.identity_protocol = True
    state = dict(match_key=match_key(1), last_updated=99, screen_type="debrief", venue_confirmed=True,
                 detected_venue="dazhong", settlement_value=215000)
    reading = dict(blind_box_value=215000, match_id="rec_od_" + match_key(1), winner_cost=240000,
                   my_pnl=-1800, is_winner=False, unfolding=False, stabilized=True)
    hud = dict(stable_match_receipts=True, state=state, settlement_live=reading)
    settlement = dict(box_value=215000, winner_total_cost=240000, personal_net=-1800, won=False)
    with patch("auction_afk.pilot.release_predictor.time", return_value=100) as clock:
        with patch.object(session.client, "_get_json", return_value=hud):
            assert session.settlement_status(1, "大众场", 215000, 20, settlement) == "pending"
            assert session.settlement_link is None
            clock.return_value = 102
            state["last_updated"] = 101
            assert session.settlement_status(1, "大众场", 215000, 21, settlement) == "pending"
            assert session.settlement_status(1, "大众场", 215000, 22, settlement) == "pending"
            state["last_updated"] = 102
            reading["my_pnl"] = 100
            assert session.settlement_status(1, "大众场", 215000, 23, settlement) == "pending"
            clock.return_value = 104
            reading["my_pnl"] = settlement["personal_net"]
            state["last_updated"] = 103
            assert session.settlement_status(1, "大众场", 215000, 24, settlement) == "pending"
            state["last_updated"] = 104
            reading["unfolding"] = True
            assert session.settlement_status(1, "大众场", 215000, 25, settlement) == "pending"
            clock.return_value = 106
            reading["unfolding"] = False
            state["last_updated"] = 105
            assert session.settlement_status(1, "大众场", 215000, 26, settlement) == "pending"
            state["last_updated"] = 106
            reading.update(stabilized=False, verify_state="verifying")
            assert session.settlement_status(1, "大众场", 215000, 27, settlement) == "matched"
            assert session.settlement_link == "rec_od_" + match_key(1)


def test_same_amount_in_two_matches_is_not_settlement_identity() -> None:
    session = ReleaseSession()
    session.online = session.identity_protocol = True
    key = match_key("current")
    state = dict(last_updated=100., match_key=key, screen_type="debrief",
                 venue_confirmed=True, detected_venue="dazhong", settlement_value=215000)
    reading = dict(blind_box_value=215000, match_id="rec_od_" + key, winner_cost=240000,
                   my_pnl=-1800, is_winner=False, unfolding=False)
    data = dict(stable_match_receipts=True, state=state, settlement_live=reading)
    settlement = dict(box_value=215000, winner_total_cost=240000, personal_net=-1800, won=False)
    with patch("auction_afk.pilot.release_predictor.time", return_value=100.) as clock, \
            patch.object(session.client, "_get_json", return_value=data):
        for n in range(6):
            clock.return_value = state["last_updated"] = 100. + n
            state["match_key"] = match_key("previous") if n == 1 else key
            reading["match_id"] = "rec_od_" + (match_key("previous") if n == 3 else key)
            value = session.settlement_status("current", "大众场", 215000, n, settlement)
            assert value == ("matched" if n == 5 else "pending")
