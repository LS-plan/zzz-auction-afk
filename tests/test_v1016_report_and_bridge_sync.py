"""v1.0.16 regression tests for spatial settlement OCR, rolling counter stability,
authoritative predictor backfill, lobby balance reconciliation, single final-match
webhook notification, #17 seat_agents forwarding, #22 lock_guard_status gate,
and 1.0.16 version metadata.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

PLUGIN_REPO = Path(__file__).resolve().parent.parent
if str(PLUGIN_REPO) not in sys.path:
    sys.path.insert(0, str(PLUGIN_REPO))

from auction_afk.predictor_bridge import PredictorBridgeClient
from auction_afk.state_parser import (
    BoardQuickStats,
    CommandType,
    FinalBidSnapshot,
    FrameObservation,
    SettlementSnapshot,
    ShopClueCard,
    compute_dynamic_bid_cap,
    is_decision_trade_blocked,
    is_plausible_settlement_value,
    parse_settlement_snapshot,
    parse_settlement_snapshot_from_ocr_map,
    plan_next_instruction,
)
from tests.test_v1012_profit_notify_and_robustness import (
    _install_od_stubs,
    _make_config,
)


def _mrl(x: float, y: float) -> SimpleNamespace:
    pt = SimpleNamespace(x=x, y=y)
    res = SimpleNamespace(center=pt)
    return SimpleNamespace(max=res, results=[res])


def _make_app(monkeypatch, **cfg_overrides):
    AuctionAfkApp, AuctionAfkConfig, _, records = _install_od_stubs(monkeypatch)
    ctx = SimpleNamespace(
        controller=SimpleNamespace(background_mode=False),
        ocr=SimpleNamespace(run_ocr=lambda _img: {}, run_ocr_single_line=lambda _crop, **_kw: ""),
        screen_loader=SimpleNamespace(get_area=lambda *_a, **_kw: None),
    )
    cfg = _make_config(AuctionAfkConfig, **cfg_overrides)
    app = AuctionAfkApp(ctx, cfg)
    app.last_screenshot = np.full((1080, 1920, 3), 80, dtype=np.uint8)
    app._started_logged = True
    return app, ctx, records


# ---------------------------------------------------------------------------
# 1. Spatial ROI Settlement OCR & Text-Only Guards
# ---------------------------------------------------------------------------


def test_spatial_settlement_ocr_isolates_1p_and_ignores_unrelated_boxes_1080p_and_720p() -> None:
    """1P lost in tycoon: unrelated 26,000 / 74,000 boxes, winner -621.1万, and 2P/3P rows MUST NOT pollute 1P."""
    # 1080p coordinates = 720p * 1.5
    ocr_1080 = {
        "失之交臂": _mrl(640 * 1.5, 130 * 1.5),
        "盲盒价值": _mrl(340 * 1.5, 295 * 1.5),
        "26,000": _mrl(820 * 1.5, 335 * 1.5),  # right-side board item noise
        "74,000": _mrl(160 * 1.5, 335 * 1.5),  # left-side unrelated noise
        "3,850,000": _mrl(345 * 1.5, 336 * 1.5),  # true 盲盒价值 (x=265..425, y=312..365)
        "获拍者花费": _mrl(490 * 1.5, 295 * 1.5),
        "10,061,000": _mrl(495 * 1.5, 336 * 1.5),  # true 获拍者花费 (x=425..565, y=312..365)
        "-6,211,000": _mrl(410 * 1.5, 398 * 1.5),  # winner huge loss (NOT 1P!)
        "1P": _mrl(315 * 1.5, 490 * 1.5),
        "+1,452,750": _mrl(318 * 1.5, 520 * 1.5),  # 1P dividend profit
        "2P": _mrl(415 * 1.5, 490 * 1.5),
        "+1,300,000": _mrl(418 * 1.5, 520 * 1.5),
        "4P": _mrl(512 * 1.5, 490 * 1.5),
        "-250,000": _mrl(514 * 1.5, 520 * 1.5),
    }
    st_1080 = parse_settlement_snapshot_from_ocr_map(ocr_1080, (1080, 1920, 3), arena="tycoon")
    assert st_1080.won is False
    assert st_1080.actual_value == 3_850_000
    assert st_1080.winner_cost == 10_061_000
    assert st_1080.net_delta == 1_452_750
    assert st_1080.dividend_triggered is True

    # 720p coordinates directly: 1P LOST, 1P slot unreadable -> net_delta MUST be 0 (never winner -6.21M or 2P -350K)
    ocr_720 = {
        "BID LOST": _mrl(620, 125),
        "4,200,000": _mrl(340, 338),
        "10,411,000": _mrl(490, 338),
        "-6,211,000": _mrl(415, 398),
        "2P": _mrl(415, 490),
        "-350,000": _mrl(418, 522),
        "3P": _mrl(510, 490),
        "-280,000": _mrl(512, 522),
    }
    st_720 = parse_settlement_snapshot_from_ocr_map(ocr_720, (720, 1280, 3), arena="tycoon")
    assert st_720.won is False
    assert st_720.actual_value == 4_200_000
    assert st_720.winner_cost == 10_411_000
    assert st_720.net_delta == 0
    assert st_720.dividend_triggered is True


def test_spatial_settlement_ocr_1p_won_reads_winner_profit_not_rivals() -> None:
    """When 1P wins (bottom slots are 2P/3P/4P), extracts winner_profit and ignores rival P&L."""
    ocr_720 = {
        "满载而归": _mrl(630, 130),
        "6,450,000": _mrl(345, 338),
        "5,100,000": _mrl(495, 338),
        "+1,350,000": _mrl(415, 398),
        "2P": _mrl(315, 490),
        "-100,000": _mrl(318, 520),
        "3P": _mrl(415, 490),
        "-120,000": _mrl(418, 520),
        "4P": _mrl(510, 490),
        "-150,000": _mrl(512, 520),
        "26,000": _mrl(900, 340),  # unrelated right-board value
    }
    st = parse_settlement_snapshot_from_ocr_map(ocr_720, (720, 1280, 3), arena="tycoon")
    assert st.won is True
    assert st.dividend_triggered is False
    assert st.actual_value == 6_450_000
    assert st.winner_cost == 5_100_000
    assert st.net_delta == 1_350_000


def test_text_only_settlement_parser_guards_unrelated_numbers_and_sanity_checks() -> None:
    # 1) Label without adjacent value must NOT jump over another label to grab 26,000
    st_gap = parse_settlement_snapshot(
        ["BID LOST", "盲盒价值", "获拍者花费", "26,000", "-100,000"],
        arena="tycoon",
    )
    assert st_gap.actual_value == 0
    assert st_gap.winner_cost == 26_000

    # 2) Won match where first signed number was rival's -100,000 -> sanity check recovers actual - winner_cost
    st_won_fix = parse_settlement_snapshot(
        ["BID WON", "满载而归", "盲盒价值", "6,000,000", "获拍者花费", "4,800,000", "-100,000"],
        arena="tycoon",
    )
    assert st_won_fix.won is True
    assert st_won_fix.net_delta == 1_200_000

    # 3) Lost match with huge negative number (<-150万) -> clamped to 0
    st_huge_loss = parse_settlement_snapshot(
        ["BID LOST", "失之交臂", "盲盒价值", "2,000,000", "获拍者花费", "8,211,000", "-6,211,000"],
        arena="tycoon",
    )
    assert st_huge_loss.won is False
    assert st_huge_loss.net_delta == 0

    # 4) Lost match with NO dividend where positive winner profit was grabbed -> clamped to 0
    st_fake_pos = parse_settlement_snapshot(
        ["BID LOST", "失之交臂", "盲盒价值", "5,000,000", "获拍者花费", "3,800,000", "+1,200,000"],
        arena="tycoon",
    )
    assert st_fake_pos.won is False
    assert st_fake_pos.dividend_triggered is False
    assert st_fake_pos.net_delta == 0


# ---------------------------------------------------------------------------
# 2. Rolling Counter Stability Wait During SETTLEMENT Dwell
# ---------------------------------------------------------------------------


def test_settlement_rolling_counter_waits_for_two_identical_plausible_readings_and_respects_max_cap(
    monkeypatch,
) -> None:
    app, _ctx, _ = _make_app(monkeypatch, enable_predictor_bridge=True, arena="tycoon")
    clicks: list[tuple[str, ...]] = []
    app._click_ocr_or_area = lambda kws, *_a, **_kw: clicks.append(tuple(kws)) or True
    app._bridge.push_async = lambda *_a, **_kw: None

    fake_clock = {"t": 100.0}
    monkeypatch.setattr("auction_afk.app.time.monotonic", lambda: fake_clock["t"])

    def _obs_with_val(val: int) -> FrameObservation:
        return FrameObservation(
            phase="SETTLEMENT",
            round_num=4,
            settlement=SettlementSnapshot(
                won=False,
                dividend_triggered=False,
                actual_value=val,
                winner_cost=4_100_000,
                net_delta=-100_000,
            ),
        )

    # t=100.0: mid-roll implausible 26,000 (< 100k in tycoon) -> waits
    app._observe_frame = lambda request_decision=False: _obs_with_val(26_000)
    r1 = app.settlement_and_return()
    assert r1.kind == "wait" and clicks == [] and app.completed_matches == 0

    # t=101.2: still climbing 323,000 -> waits (< 2.0s dwell, hits=1)
    fake_clock["t"] = 101.2
    app._observe_frame = lambda request_decision=False: _obs_with_val(323_000)
    r2 = app.settlement_and_return()
    assert r2.kind == "wait" and clicks == []

    # t=102.2 (> 2.0s min dwell!): value jumped to 3,480,000 -> ONLY 1st reading, MUST STILL WAIT!
    fake_clock["t"] = 102.2
    app._observe_frame = lambda request_decision=False: _obs_with_val(3_480_000)
    r3 = app.settlement_and_return()
    assert r3.kind == "wait" and "滚动稳定" in r3.status and clicks == [] and app.completed_matches == 0

    # t=102.6: 2nd consecutive identical plausible 3,480,000 -> still waits (needs >= 3 consecutive hits!)
    fake_clock["t"] = 102.6
    r4 = app.settlement_and_return()
    assert r4.kind == "wait" and "滚动稳定" in r4.status and clicks == [] and app.completed_matches == 0

    # t=103.0: 3rd consecutive identical plausible 3,480,000 -> STABILIZED! Records & clicks 下一步
    fake_clock["t"] = 103.0
    r5 = app.settlement_and_return()
    assert r5.status == "结算点击下一步"
    assert len(clicks) == 1
    assert app.completed_matches == 1
    entry = list(app._match_ledger.values())[-1]
    assert entry["actual_value"] == 3_480_000
    assert entry["value_verified"] is True

    # Bounded max dwell cap (10.0s): if OCR keeps returning 0, waits past 5.5s and releases once elapsed >= 10.0s
    app._reset_match_state()
    clicks.clear()
    fake_clock["t"] = 200.0
    app._observe_frame = lambda request_decision=False: _obs_with_val(0)
    assert app.settlement_and_return().kind == "wait" and clicks == []
    fake_clock["t"] = 206.0  # past 5.5s old ceiling, still < 10.0s max cap -> waits
    assert app.settlement_and_return().kind == "wait" and clicks == []
    fake_clock["t"] = 210.1  # >= 10.0s max cap -> releases as unverified so never stalls
    r_cap = app.settlement_and_return()
    assert r_cap.status == "结算点击下一步" and len(clicks) == 1
    entry_cap = list(app._match_ledger.values())[-1]
    assert entry_cap["value_verified"] is False


# ---------------------------------------------------------------------------
# 3. Predictor Backfill, Implausible Value Guard & Lobby Balance Reconciliation
# ---------------------------------------------------------------------------


def test_predictor_settled_total_backfill_plausibility_guard_and_lobby_reconciliation(
    monkeypatch,
) -> None:
    assert is_plausible_settlement_value(26_000, "tycoon") is False
    assert is_plausible_settlement_value(99_999, "tycoon") is False
    assert is_plausible_settlement_value(100_000, "tycoon") is True
    assert is_plausible_settlement_value(49_999, "upstart") is False
    assert is_plausible_settlement_value(50_000, "upstart") is True

    app, ctx, _ = _make_app(monkeypatch, enable_predictor_bridge=True, arena="tycoon")
    app._settlement_dwell_sec = 0.0
    app._bridge.is_online = True
    app._bridge.push_async = lambda *_a, **_kw: None
    app._click_ocr_or_area = lambda *_a, **_kw: True

    # 1) Never overwrite a valid actual_value with 0 or implausibly tiny value from predictor
    st_valid = SettlementSnapshot(
        won=True, dividend_triggered=False, actual_value=4_850_000, winner_cost=4_100_000, net_delta=750_000
    )
    app._bridge.last_settlement_info = {
        "plugin_session_id": app._plugin_session_id,
        "plugin_match_seq": app._match_seq,
        "settled_total": 26_000,  # implausible!
        "winner_cost": 0,  # zero!
        "my_net_profit": 650_000,
    }
    app._bridge.fetch_telemetry_summary = lambda timeout_sec=0.5: None
    resolved = app._resolve_authoritative_settlement_fields(st_valid)
    assert resolved["actual_value"] == 4_850_000
    assert resolved["winner_cost"] == 4_100_000
    assert resolved["net_delta"] == 650_000

    # 2) Lobby start balance = 20,000,000
    real_observe = app._observe_frame
    ctx.ocr.run_ocr = lambda _img: {"富豪场": None, "入场费": None, "推荐本金": None, "匹配": None, "20,000,000 / 100K": None}
    app._observe_frame()
    assert app.session_start_coins == 20_000_000

    # 3) Settlement occurs with missing/implausible OCR actual_value=26,000 and predictor not archived yet
    app._bridge.last_settlement_info = None
    app._bridge.fetch_telemetry_summary = lambda timeout_sec=0.5: None
    st_missing = SettlementSnapshot(
        won=True, dividend_triggered=False, actual_value=26_000, winner_cost=0, net_delta=0
    )
    app._observe_frame = lambda request_decision=False: FrameObservation(
        phase="SETTLEMENT", round_num=4, settlement=st_missing
    )
    app.settlement_and_return()

    # Before predictor backfill, report displays 本局实值：待核对 (NOT fake 2.6万!)
    pre_report = app._format_profit_report(last_settlement=st_missing)
    assert "本局实值：待核对" in pre_report
    assert "2.6万" not in pre_report

    # 4) On lobby return, predictor has finished archiving settled_total=5,600,000 & winner_cost=4,600,000;
    #    lobby balance is 20,900,000 (+900,000 real delta after 100k fee) -> Phase 2 backfills settled_total
    #    AND keeps lobby_after - lobby_before (+900,000) authoritative!
    app._bridge.fetch_telemetry_summary = lambda timeout_sec=0.5: {
        "last_match": {
            "plugin_session_id": app._plugin_session_id,
            "plugin_match_seq": app._match_seq,
            "settled_total": 5_600_000,
            "winner_cost": 4_600_000,
            "my_won": True,
            "my_net_profit": 1_000_000,
        }
    }
    app._observe_frame = real_observe
    ctx.ocr.run_ocr = lambda _img: {"富豪场": None, "入场费": None, "推荐本金": None, "匹配": None, "20,900,000 / 100K": None}
    app._observe_frame()

    entry = list(app._match_ledger.values())[-1]
    assert entry["actual_value"] == 5_600_000
    assert entry["winner_cost"] == 4_600_000
    assert entry["net_delta"] == 900_000  # authoritative lobby_after - lobby_before!
    assert app.session_net_delta == app.session_latest_coins - app.session_start_coins == 900_000

    post_st = app._latest_ledger_settlement_snapshot()
    assert post_st is not None
    post_report = app._format_profit_report(last_settlement=post_st)
    assert "本局实值：560.0万 | 本局盈亏：+90.0万 | 获拍花费：460.0万" in post_report
    assert "累计净盈亏：+90.0万" in post_report
    assert "净变动 +90.0万" in post_report


# ---------------------------------------------------------------------------
# 4. Single Final-Match Webhook Notification (No Duplicate 20/20 Push)
# ---------------------------------------------------------------------------


def test_final_match_suppresses_interval_notify_and_sends_one_reconciled_finish_report(
    monkeypatch,
) -> None:
    pushed: list[dict[str, Any]] = []
    stats_rows: list[tuple[str, str, bool, bool, int]] = []

    class _FakePush:
        push_config = SimpleNamespace(send_image=False)

        def push_async(self, *, title: str, content: str, image=None) -> None:
            pushed.append({"title": title, "content": content})

    app, ctx, _ = _make_app(
        monkeypatch,
        enable_predictor_bridge=False,
        arena="tycoon",
        profit_notify_interval=5,
        target_matches=20,
    )
    ctx.notify_config = SimpleNamespace(enable_notify=True, title="拍卖大亨战报")
    ctx.push_service = _FakePush()
    app.stats_writer = lambda s, a, w, d, n: stats_rows.append((s, a, w, d, n))
    app._settlement_dwell_sec = 0.0
    app._click_ocr_or_area = lambda *_a, **_kw: True

    real_observe = app._observe_frame
    coins = 30_000_000
    ctx.ocr.run_ocr = lambda _img: {"富豪场": None, "入场费": None, "推荐本金": None, "匹配": None, f"{coins:,} / 100K": None}
    app._observe_frame()

    for m in range(1, 21):
        if m > 1:
            app._reset_match_state()
        won = (m % 2 == 1)
        delta = 400_000 if won else -100_000
        coins += delta
        st = SettlementSnapshot(
            won=won,
            dividend_triggered=(not won and m == 20),
            actual_value=3_500_000,
            winner_cost=3_100_000 if won else 3_900_000,
            net_delta=delta,
        )
        app._observe_frame = lambda request_decision=False, _st=st: FrameObservation(
            phase="SETTLEMENT", round_num=4, settlement=_st
        )
        app.settlement_and_return()

        app._observe_frame = real_observe
        cur_coins = coins
        ctx.ocr.run_ocr = lambda _img, _c=cur_coins: {
            "富豪场": None,
            "入场费": None,
            "推荐本金": None,
            "匹配": None,
            f"{_c:,} / 100K": None,
        }
        app._observe_frame()

    # Intermediate interval pushes at 5, 10, 15 ONLY -> Match 20 suppressed!
    assert len(pushed) == 3
    assert "已完成：5 局" in pushed[0]["content"]
    assert "已完成：10 局" in pushed[1]["content"]
    assert "已完成：15 局" in pushed[2]["content"]
    assert not any("已完成：20 局" in p["content"] for p in pushed)

    # finish_all sends ONE single reconciled 20/20 report including Match 20's last_settlement!
    app.finish_all()
    assert len(pushed) == 4
    final_body = pushed[-1]["content"]
    assert "已完成：20 局" in final_body
    assert "本局实值：350.0万 | 本局盈亏：-10.0万（分红）" in final_body
    assert len(stats_rows) == 20
    assert sum(r[4] for r in stats_rows) == coins - 30_000_000 == app.session_net_delta


def test_finish_all_flushes_unreconciled_entry_before_finish_notify(monkeypatch) -> None:
    """If finish_all is entered before returning to lobby, stats_writer flushes first without double-notifying."""
    events: list[str] = []

    class _FakePush:
        push_config = SimpleNamespace(send_image=False)

        def push_async(self, *, title: str, content: str, image=None) -> None:
            events.append(f"push:{content}")

    app, ctx, _ = _make_app(
        monkeypatch,
        enable_predictor_bridge=False,
        arena="upstart",
        profit_notify_interval=1,
        target_matches=1,
    )
    ctx.notify_config = SimpleNamespace(enable_notify=True, title="战报")
    ctx.push_service = _FakePush()
    app.stats_writer = lambda *_a: events.append("stats")
    app._settlement_dwell_sec = 0.0
    app._click_ocr_or_area = lambda *_a, **_kw: True
    app._match_lobby_balance_before = 5_000_000

    st = SettlementSnapshot(
        won=True, dividend_triggered=False, actual_value=2_400_000, winner_cost=2_000_000, net_delta=350_000
    )
    app._observe_frame = lambda request_decision=False: FrameObservation(
        phase="SETTLEMENT", round_num=4, settlement=st
    )
    app.settlement_and_return()
    assert events == []  # deferred until lobby or finish_all

    app.finish_all()
    assert len(events) == 2
    assert events[0] == "stats"
    assert events[1].startswith("push:")
    assert "本局实值：240.0万 | 本局盈亏：+35.0万 | 获拍花费：200.0万" in events[1]


# ---------------------------------------------------------------------------
# 5. #17 seat_agents Forwarding to /api/bridge/onedragon
# ---------------------------------------------------------------------------


def test_bridge_forwards_detected_kafka_seat_agents(monkeypatch) -> None:
    app, _ctx, _ = _make_app(
        monkeypatch,
        strategy="predictor_smart_play",
        arena="tycoon",
        enable_predictor_bridge=True,
    )
    sent: list[dict[str, Any]] = []
    app._bridge.request_decision = lambda payload, screen_rgb=None: sent.append(dict(payload)) or {
        "ready": True,
        "committed": True,
        "trade_allowed": True,
        "clue_buy": {"action": "skip"},
    }

    # Seat 2 detected as Kafka -> forwarded as {"2P": "kafka"}
    app.match_kafka_seat = 2
    app._dispatch_bridge_for_in_match(
        phase="CLUE_BUY",
        round_num=1,
        countdown_sec=20,
        final_snap=None,
        shop_clues=(),
        awarded_private_clues=(),
        bought_clue=False,
        shop_quota_used=0,
        shop_quota_max=1,
        skill_triggered=False,
        request_decision=True,
        t_obs0=time.perf_counter(),
    )
    assert sent[-1]["seat_agents"] == {"2P": "kafka"}

    # Fallback row sentinel 9 must NOT emit invalid "9P"
    app.match_kafka_seat = 9
    app.match_seat_agents.clear()
    app._dispatch_bridge_for_in_match(
        phase="FINAL_BID",
        round_num=4,
        countdown_sec=8,
        final_snap=FinalBidSnapshot(1_100_000, 0, False, 5, kafka_seat=9),
        shop_clues=(),
        awarded_private_clues=(),
        bought_clue=False,
        shop_quota_used=None,
        shop_quota_max=None,
        skill_triggered=False,
        request_decision=True,
        t_obs0=time.perf_counter(),
    )
    assert sent[-1]["seat_agents"] is None


# ---------------------------------------------------------------------------
# 6. #22 lock_guard_status Fail-Closed Gate (rejected / needs_consensus)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("lg_status", ["rejected", "needs_consensus"])
@pytest.mark.parametrize("placement", ["top", "prediction", "final_bid"])
def test_lock_guard_status_blocks_all_trades_and_zeroes_cap(
    lg_status: str,
    placement: str,
) -> None:
    dec: dict[str, Any] = {
        "ready": True,
        "committed": True,
        "trade_allowed": True,  # even if stale/older server forgot to flip trade_allowed!
        "prediction": {"posterior_kind": "exact", "expected_total": 12_000_000},
        "clue_buy": {"action": "buy_slot", "slot": 1},
        "clue_auction": {"action": "bid_slot", "slot": 1},
        "early_auction": {"action": "rush", "reason": "rush"},
        "final_bid": {
            "action": "bid",
            "recommended_button": "min_bid",
            "recommended_cap": 10_000_000,
            "walk_away_bid": 10_000_000,
            "effective_walk_away_bid": 10_000_000,
            "remaining_bid_slots": 5,
        },
    }
    if placement == "top":
        dec["lock_guard_status"] = lg_status
    else:
        dec[placement]["lock_guard_status"] = lg_status

    blocked, reason = is_decision_trade_blocked(dec)
    assert blocked is True
    assert lg_status in reason

    cap, _ = compute_dynamic_bid_cap(
        strategy="predictor_smart_play",
        arena_key="tycoon",
        base_cap=0,
        ref_min=2_500_000,
        board_stats=BoardQuickStats(red_cells=3),
        enable_ref_floor_boost=True,
        predictor_decision=dec,
    )
    assert cap == 0

    # FINAL_BID -> hard stop, never blind high-bidding
    inst_fb = plan_next_instruction(
        obs=FrameObservation(
            phase="FINAL_BID",
            round_num=4,
            countdown_sec=4,
            ref_min=2_500_000,
            final_bid=FinalBidSnapshot(600_000, 0, False, 5),
            predictor_decision=dec,
        ),
        strategy="predictor_smart_play",
        arena_key="tycoon",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_fb.command == CommandType.HOLD_OR_EAT_DIVIDEND
    assert inst_fb.dynamic_bid_cap == 0

    # CLUE_AUCTION -> WAIT, never bids
    inst_auc = plan_next_instruction(
        obs=FrameObservation(
            phase="CLUE_AUCTION",
            round_num=2,
            countdown_sec=12,
            shop_clues=(ShopClueCard(slot=1, text="S级件数?", cost=5_000),),
            predictor_decision=dec,
        ),
        strategy="predictor_smart_play",
        arena_key="tycoon",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
        enable_early_auction_rush=True,
    )
    assert inst_auc.command == CommandType.WAIT


def test_bridge_client_enforces_trade_allowed_false_on_lock_guard(monkeypatch) -> None:
    cli = PredictorBridgeClient("http://127.0.0.1:28799")

    class _FakeResp:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._raw = json.dumps(payload).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(
        "auction_afk.predictor_bridge.urllib.request.urlopen",
        lambda req, timeout=1.8: _FakeResp(
            {
                "ok": True,
                "decision": {
                    "ready": True,
                    "phase": "FINAL_BID",
                    "round_num": 4,
                    "lock_guard_status": "needs_consensus",
                    "trade_allowed": True,
                    "final_bid": {"action": "bid", "recommended_cap": 9_000_000},
                },
            }
        ),
    )
    dec = cli.request_decision({"phase": "FINAL_BID", "round_num": 4})
    assert dec is not None
    assert dec["trade_allowed"] is False
    assert "needs_consensus" in dec["trade_block_reason"]


# ---------------------------------------------------------------------------
# 7. Version 1.0.16 Metadata Check
# ---------------------------------------------------------------------------


def test_v1016_version_metadata() -> None:
    meta = json.loads((PLUGIN_REPO / "auction_afk" / "plugin.json").read_text(encoding="utf-8"))
    assert meta["version"] == "1.2.2"
    assert meta["versionCode"] == 22
    assert "v1.2.2" in meta["summary"]
    pyproject = (PLUGIN_REPO / "pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "1.2.2"' in pyproject
