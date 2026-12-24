from hashlib import sha256
from pathlib import Path
from time import monotonic, time
from unittest.mock import Mock, patch

import numpy as np
import pytest

from auction_afk.pilot.advice import MatchMemory, final_bid_cap, local_advice
from auction_afk.pilot.automation import AuctionCycle, draft_raise
from auction_afk.pilot.bridge import PilotBridge
from auction_afk.pilot.reader import confirmed_clue_facts
from auction_afk.pilot.release_predictor import ReleaseSession, bound_forecast
from auction_afk.pilot.settings import DEFAULTS, LIMITS
from auction_afk.pilot.venue_learning import send_training_receipt
from auction_afk.pilot.venue_samples import match_key

HEALTH = {
    "ok": True,
    "licensed": True,
    "windows_session_id": 7,
    "pilot_ocr_hints": True,
    "stable_match_receipts": True,
    "match_identity_protocol": 2,
    "pilot_clues": True,
}


@pytest.mark.parametrize(
    ("venue", "step", "wrong"),
    [
        ("大众场", 20_000, 250_000),
        ("新贵场", 250_000, 500_000),
        ("富豪场", 500_000, 20_000),
    ],
)
def test_only_current_venue_step_can_release_a_bid_or_leading_draft(
    venue: str, step: int, wrong: int
) -> None:
    cycle = AuctionCycle(DEFAULTS | {"venue": venue})
    quote = {
        "highest_bid": 4 * step,
        "minimum_bid": 5 * step,
        "pending_bid": 5 * step,
        "step": step,
        "is_leading": False,
        "remaining_bids": 4,
        "confirm_button": True,
        "submit_label": "确认出价",
    }
    snapshot = {
        "phase": "FINAL_AUCTION",
        "match_id": "m",
        "round": 4,
        "seconds_left": 5,
        "venue": venue,
        "venue_confirmed": True,
        "decision_mode": "local",
        "final_bid_strategy": "gradual",
        "balance": 20 * step,
        "spent_this_match": 0,
        "ui_spent": 0,
        "allowed_actions": ["WAIT"],
        "ui_reference": {"low": 10 * step, "high": 10 * step},
        "request_id": "r", "hud_final_value": 10 * step,
        "decision": {"final_bid": {"action": "bid", "walk_away_bid": 8 * step, "remaining_bid_slots": 4}},
        "limits": LIMITS | {"max_final_bid": 6 * step - 1, "risk_reserve": 0},
        "final_auction": quote,
    }
    local_advice(snapshot)
    assert snapshot["final_auction"]["legal_bids"] == [5 * step]
    bid = {"action": "BID_FINAL", "amount": 5 * step}
    assert cycle.command(snapshot, snapshot, bid, 10).final_bid.value == 5 * step
    ranking = [
        {"rank": i, "amount": 4 * step if i == 1 else 0, "self": i == 1}
        for i in range(1, 5)
    ]
    lead = dict(
        quote,
        is_leading=True,
        submit_label="已领先",
        own_bid=4 * step,
        pending_bid=4 * step,
        small_raise_button=True,
        bid_ranking=ranking,
    )
    assert cycle.leading_draft(lead, snapshot).target == 5 * step
    large = 5 * step if venue == "大众场" else 4 * step
    adjust = quote | {"large_step": large, "large_raise_button": True}
    assert draft_raise(adjust, 5 * step + large, snapshot)[0] == "调高大档出价"
    assert (
        draft_raise(adjust | {"large_step": wrong}, 5 * step + large, snapshot) is None
    )
    for delta, tick in [
        ({"venue_conflict": True}, step),
        ({"venue_confirmed": False}, step),
        ({"hud_final_value": None}, step),
        ({"decision": None}, step),
        ({}, wrong),
    ]:
        altered = {"step": tick, "minimum_bid": 4 * step + tick}
        snap = (
            snapshot
            | delta
            | {"final_auction": quote | altered, "allowed_actions": ["WAIT"]}
        )
        local_advice(snap)
        assert not snap["final_auction"]["legal_bids"]
        assert cycle.leading_draft(lead | altered, snap) is None
        assert cycle.command(snap, snap, bid, 11) is None


def test_per_venue_override_cannot_remove_general_cap() -> None:
    memory = MatchMemory()
    limits = LIMITS | {
        "max_final_bid": 80_000,
        "max_final_bids": {"大众场": None, "富豪场": 900_000},
    }
    memory.update({"phase": "LOBBY", "venue": "大众场", "entry_fee": 0}, limits)
    memory.update({"phase": "MATCH_READY", "ready_venue": "大众场"}, limits)
    snap = memory.update(
        {
            "phase": "FINAL_AUCTION",
            "round": 4,
            "ui_spent": 0,
            "balance": 500_000,
            "ui_reference": {"low": 400_000, "high": 400_000},
        },
        limits,
    )
    snap.update(hud_final_value=400_000, decision=dict(final_bid=dict(action='bid', walk_away_bid=200_000)))
    assert final_bid_cap(snap) == 80_000
    assert final_bid_cap(snap | {"decision": None}) is None


def test_clues_require_two_raw_frames_and_never_cross_match_or_conflict() -> None:
    session = ReleaseSession()
    session.online = session.identity_protocol = session.pilot_clues = True
    session.session_id = 7
    frame = np.zeros((1, 1, 3), dtype=np.uint8)
    facts = confirmed_clue_facts("随机1件最高品质藏品的价值为68,000", "personal")
    snap = {
        "match_id": "m",
        "venue": "大众场",
        "venue_confirmed": True,
        "phase": "CLUE_PURCHASE",
        "round": 2,
        "ui_reference": {"low": 100_000, "high": 250_000},
        "confirmed_clues": facts,
    }
    raw = {"phase": "CLUE_PURCHASE", "round": 2, "new_clues": facts}

    def emit(stamp: float, observation: dict) -> dict:
        session.last_sync = 0
        session.observe(snap, frame, stamp, observation)
        return session.sync.get_nowait()

    assert "regional_clues" not in emit(1.0, raw)
    assert "regional_clues" not in emit(2.0, raw | {"new_clues": []})
    assert "regional_clues" not in emit(3.0, raw)
    sent = emit(4.0, raw)
    assert sent["match_key"] == match_key("m") and sent["ref_min"] == 100_000
    assert sent["regional_clues"] == [
        {
            "id": "extreme:highest_quality:item_value",
            "scope": "extreme",
            "qualifier": "highest_quality",
            "metric": "item_value",
            "unit": "coin",
            "value": 68_000,
            "source": "personal",
        }
    ]
    assert "regional_clues" not in emit(
        5.0, raw | {"new_clues": [facts[0] | {"value": 90_000}]}
    )
    assert "regional_clues" not in emit(6.0, raw)
    assert "regional_clues" not in emit(7.0, raw)
    snap["match_id"] = "b"
    assert "regional_clues" not in emit(8.0, raw)
    assert emit(9.0, raw)["match_key"] == match_key("b")
    session.pilot_clues = False
    assert "regional_clues" not in emit(10.0, raw)


def test_hud_requires_fresh_identity_and_unambiguous_interval() -> None:
    context = ("m", "dazhong", 4, 100.0)
    state = {
        "match_key": match_key("m"),
        "last_updated": 101.0,
        "phase": "出价阶段",
        "screen_type": "board",
        "detected_venue": "dazhong",
        "venue_confirmed": True,
        "round_num": 4,
        "parse_confidence": "high",
        "parse_warnings": [],
        "pilot108": {"phase": "FINAL_AUCTION", "venue": "dazhong", "round": 4},
    }
    data = {
        "state": state,
        "capture": {"running": True},
        "ready": True,
        "frame_stable": True,
        "settlement_pending": False,
        "license": {"licensed": True, "requires_activation": False},
        "prediction": {
            "simulation_stable": True,
            "p10": 10,
            "median_total": 20,
            "p90": 50,
        },
    }
    assert bound_forecast(data, context, 102.0)[2] == (10, 20, 50)
    for key, value in (
        ("match_key", None),
        ("match_key", match_key("other")),
        ("pilot108", {}),
        ("round_num", 2),
        ("last_updated", 90.0),
        ("last_updated", 103.0),
    ):
        assert (
            bound_forecast(data | {"state": state | {key: value}}, context, 102.0)
            is None
        )
    for drop in (
        "capture",
        "prediction",
        "state",
        "license",
        "ready",
        "frame_stable",
        "settlement_pending",
    ):
        assert (
            bound_forecast({k: v for k, v in data.items() if k != drop}, context, 102.0)
            is None
        )


def test_missing_health_or_wrong_session_never_starts_capture() -> None:
    client = PilotBridge()
    with (
        patch.object(client, "ensure_backend_monitoring_and_hud") as launch,
        patch.object(client, "_post_json") as post,
        patch("auction_afk.pilot.bridge.local_windows_session", return_value=7),
    ):
        for changes in (
            {"licensed": False},
            {"windows_session_id": 8},
            {"match_identity_protocol": None},
            {"stable_match_receipts": False},
            {"pilot_ocr_hints": None},
        ):
            launch.return_value = {"health": HEALTH | changes}
            assert not client.connect_pilot("")["online"]
        post.assert_not_called()


def test_receipt_rejects_wrong_key_before_post_and_requires_linked_reply() -> None:
    client = Mock(base_url="http://127.0.0.1:8765")
    client._get_json.return_value = HEALTH
    key = match_key("m")
    row = {
        "match_id": key,
        "label_fingerprint": "a" * 64,
        "venue": "大众场",
        "verified_entry_fee": 0,
        "box_value": 215_000,
        "observed_at": "2026-01-01T12:00:00Z",
        "ledger": {"profit": 100},
    }
    reply = {
        "ok": True,
        "venue": "dazhong",
        "match_id": key,
        "link_pending": False,
        "link_status": "linked",
    }
    with patch(
        "auction_afk.pilot.venue_learning.local_windows_session", return_value=7
    ):
        assert not send_training_receipt(
            row | {"native_match_id": "rec_od_" + match_key("x")}, client=client
        )
        client._post_json.assert_not_called()
        for bad in (
            {"link_pending": True},
            {"link_status": None},
            {"match_id": match_key("x")},
            {"venue": "fuhao"},
        ):
            client._post_json.return_value = reply | bad
            assert not send_training_receipt(row, client=client)
        client._post_json.return_value = reply
        assert send_training_receipt(row, client=client)
        assert client._post_json.call_args.args[1]["identity_protocol"] == 2


def test_withdrawn_fact_rejects_previous_hud_before_next_poll() -> None:
    session = ReleaseSession()
    session.online = session.identity_protocol = session.pilot_clues = True
    session.session_id = 8
    fact = {"id": "all:None:count", "scope": "all", "qualifier": None, "metric": "count",
            "unit": "item", "value": 32, "source": "personal"}
    snap = {"match_id": "isolated", "venue": "大众场", "venue_confirmed": True, "phase": "CLUE_PURCHASE",
            "round": 4, "ui_reference": {"low": 200000, "high": 400000}, "confirmed_clues": [fact]}
    frame = np.zeros((8, 8, 3), dtype=np.uint8)
    start = monotonic()
    for index in range(2):
        session.observe(snap, frame, start + index * .1, {"phase": snap["phase"], "round": 4, "new_clues": [fact]})
    assert session.clues.accepted
    snap["phase"] = "FINAL_AUCTION"
    raw = {"phase": snap["phase"], "round": 4, "new_clues": []}
    session.observe(snap, frame, start + .2, raw)
    interval = (220000, 260000, 300000)
    cached = (session.final_context, time(), interval, interval)
    session.forecast = cached
    assert session.final_estimate(snap) == interval
    snap["confirmed_clues"] = []
    session.observe(snap, frame, start + .3, raw)
    assert session.final_estimate(snap) is None
    session.forecast = cached
    assert session.final_reading(snap) is None


def test_prerelease_requires_version_and_binary_identity(tmp_path: Path) -> None:
    exe = tmp_path / "zzz-auction-server.exe"
    exe.write_bytes(b"offline fixture")
    client = PilotBridge()
    version = "1.0.11-rc.1"
    health = {"build_fingerprint": sha256(exe.read_bytes()).hexdigest()}
    with patch("auction_afk.pilot.bridge.subprocess.run", return_value=Mock(stdout=f"server {version}\r\n".encode())):
        with patch.object(client, "_get_json", side_effect=[{"version": version}, health]):
            assert client.configured_release_mismatch(str(tmp_path)) == ""
        with patch.object(client, "_get_json", return_value={"version": "1.0.11"}):
            assert client.configured_release_mismatch(str(tmp_path))
        exe.write_bytes(b"other build")
        with patch.object(client, "_get_json", side_effect=[{"version": version}, health]):
            assert client.configured_release_mismatch(str(tmp_path))


def test_decision_rejects_old_matches_withdrawals_and_disconnects(monkeypatch):
    from auction_afk.pilot import release_predictor as bridge

    monkeypatch.setattr(bridge, "monotonic", lambda: 12.0)
    session = bridge.ReleaseSession()
    session.online = session.policy = True
    snap = dict(match_id="m", venue="大众场", venue_confirmed=True, phase="FINAL_AUCTION", round=4)
    key = bridge.match_key("m")
    payload = dict(seq=2, captured=11.5, match_key=key, venue="dazhong", phase=snap["phase"], round=4)
    pick = dict(ready=True, committed=True, round_num=4, arena="public", phase="FINAL_BID",
                final_bid=dict(action="bid", walk_away_bid=180_000, remaining_bid_slots=3))
    reply = dict(seq=2, capture=True, match_key=key, decision=pick)
    session.accept(payload, reply, 0)
    assert session.decision(snap)["final_bid"] == pick["final_bid"]
    for delta in (dict(match_id="b"), dict(venue="新贵场"), dict(round=3), dict(panel="TABLE"), dict(venue_conflict=True)):
        assert session.decision(snap | delta) is None
    session.generation += 1
    session.accept(payload, reply, 0)
    assert session.decision(snap) is None
    session.accept(payload, reply, 1)
    assert session.decision(snap)
    session.accept(payload, reply | dict(capture=False), 1)
    assert not session.connected() and session.decision(snap) is None
    session.accept(payload | dict(captured=10), reply, 1)
    assert session.decision(snap) is None
