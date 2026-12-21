"""v1.0.15 Codex-audited P0 stability, execution safety, fast path & accounting regression tests.

Covers:
1. 3A — Immutable BidIntent + fail-closed draft-bid OCR readback on BOTH min_bid & direct confirm_bid
   paths, hidden full-screen OCR elimination, click-return checking, and resolution scaling.
2. 3B & 2B — FINAL_BID targeted-ROI fast path, ROI-to-global coordinate transform, exit/settlement
   sentinel, target-period pacing, stale/busy timestamp non-refresh & 1-in-flight latest-wins,
   and H14/H15 draft-vs-highest separation.
3. 4B (H10) & 4C — Three-state zero-revival fix (`effective_walk_away_bid=0` / `trade_allowed=False`)
   and 4-state Kafka (`ABSENT/UNKNOWN/PRESENT_SILENT/PRESENT_ACTIVE`) with `<5s` bypass removed.
4. 2C & 3C — Non-executable `TRANSITION` banner, `countdown_sec == 0` timeout guard, recoverable
   `ref_max`, `seq==0`/`hold_ms==0` lock rejection, two-phase idempotent accounting (`sum PnL == ΔB`),
   exact integer dividend `D = max(0, W - V) // 4`, and H26 bid-grid alignment.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

PLUGIN_REPO = Path(__file__).resolve().parent.parent
if str(PLUGIN_REPO) not in sys.path:
    sys.path.insert(0, str(PLUGIN_REPO))

from auction_afk import const
from auction_afk.const import (
    ROI_COUNTDOWN_1080,
    ROI_FINAL_ACTION_BAR_1080,
    ROI_FINAL_EXIT_SENTINEL_1080,
    ROI_FINAL_TOP1_BID_1080,
    ROI_MY_PENDING_BID_1080,
    compute_next_legal_bid,
)
from auction_afk.predictor_bridge import PredictorBridgeClient
from auction_afk.state_parser import (
    BidIntent,
    BoardQuickStats,
    CommandType,
    FinalBidSnapshot,
    FrameObservation,
    KafkaStatus,
    SettlementSnapshot,
    compute_dynamic_bid_cap,
    compute_exact_dividend,
    detect_phase_and_round,
    parse_draft_bid_amount,
    parse_final_bid_snapshot,
    parse_settlement_snapshot,
    plan_next_instruction,
    verify_draft_bid_against_intent,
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
# 1. 3A — Fail-Closed Draft-Bid Verification Guard (Codex Table 9.4)
# ---------------------------------------------------------------------------


def test_3a_match38_and_match41_overshoot_races_abort_with_zero_confirm_clicks(monkeypatch) -> None:
    """Replays Match #38 (intended 5.6M, cap 7.0M, draft 9.1M) & Match #41 (intended 3.6M, cap 4.0M, draft 4.1M)."""
    app, _ctx, _ = _make_app(
        monkeypatch,
        strategy="predictor_smart_play",
        arena="tycoon",
    )
    clicks: list[tuple[str, ...]] = []
    app._click_ocr_or_area = lambda kws, *_a, **_kw: clicks.append(tuple(kws)) or True
    monkeypatch.setattr("auction_afk.app.time.sleep", lambda _s: None)

    for highest, cap, bad_draft in (
        (5_100_000, 7_000_000, "9,100,000"),  # Match #38: intended 5.6M, opponent jumped so draft=9.1M
        (3_100_000, 4_000_000, "4,100,000"),  # Match #41: intended 3.6M, opponent jumped so draft=4.1M
    ):
        clicks.clear()
        app._decision_gate.reset()
        app.match_final_bids = 0
        obs = FrameObservation(
            phase="FINAL_BID",
            round_num=4,
            countdown_sec=3,
            final_bid=FinalBidSnapshot(highest, 0, False, 5),
            predictor_decision={
                "ready": True,
                "committed": True,
                "trade_allowed": True,
                "final_bid": {
                    "action": "bid",
                    "recommended_button": "min_bid",
                    "recommended_cap": cap,
                    "walk_away_bid": cap,
                    "effective_walk_away_bid": cap,
                    "remaining_bid_slots": 5,
                },
            },
        )
        app._observe_frame = lambda request_decision=False, _obs=obs: _obs
        app._ocr_roi = lambda _rect=None, **_kw: (["最低出价", "确认出价", "可出价次数: 5"], {})

        def _sl(rect, _hi=highest, _draft=bad_draft):
            if rect == ROI_COUNTDOWN_1080:
                return "2"
            if rect == ROI_FINAL_TOP1_BID_1080:
                return f"{_hi:,}"
            if rect == ROI_MY_PENDING_BID_1080:
                return _draft
            return ""

        app._ocr_single_line = _sl
        res = app.final_bid_decision()
        assert res.kind == "wait"
        assert ("确认出价",) not in clicks
        assert clicks == [("最低出价",)]
        assert app.match_final_bids == 0


def test_3a_direct_confirm_bid_path_and_failure_modes_fail_closed(monkeypatch) -> None:
    """Covers direct confirm_bid overshoot, OCR failure, screenshot error, highest jump, leading, 0 slots, click=False."""
    app, _ctx, _ = _make_app(
        monkeypatch,
        strategy="predictor_smart_play",
        arena="tycoon",
    )
    clicks: list[tuple[str, ...]] = []
    full_ocr_calls: list[Any] = []
    monkeypatch.setattr("auction_afk.app.time.sleep", lambda _s: None)

    def _make_obs(btn: str = "confirm_bid", highest: int = 3_100_000, cap: int = 4_000_000):
        return FrameObservation(
            phase="FINAL_BID",
            round_num=4,
            countdown_sec=3,
            final_bid=FinalBidSnapshot(highest, 3_600_000, False, 4),
            predictor_decision={
                "ready": True,
                "committed": True,
                "trade_allowed": True,
                "final_bid": {
                    "action": "bid",
                    "recommended_button": btn,
                    "recommended_cap": cap,
                    "walk_away_bid": cap,
                    "effective_walk_away_bid": cap,
                    "remaining_bid_slots": 4,
                },
            },
        )

    app._click_ocr_or_area = lambda kws, *_a, **_kw: clicks.append(tuple(kws)) or True
    app._ocr_roi = lambda rect=None, **_kw: (
        full_ocr_calls.append(rect) if rect is None else None,
        (["最低出价", "确认出价", "可出价次数: 4"], {}),
    )[1]

    # 1. Direct confirm_bid with draft exceeding cap (4.1M > 4.0M) -> 0 clicks
    app._observe_frame = lambda request_decision=False: _make_obs("confirm_bid")
    app._ocr_single_line = lambda r: "2" if r == ROI_COUNTDOWN_1080 else ("3,100,000" if r == ROI_FINAL_TOP1_BID_1080 else "4,100,000")
    app.final_bid_decision()
    assert clicks == [] and app.match_final_bids == 0

    # 2. Direct confirm_bid with draft OCR failure (empty / "+500,000" / "0") -> 0 clicks
    for bad_text in ("", "未出价", "+500,000", "0"):
        clicks.clear()
        app._decision_gate.reset()
        app._ocr_single_line = lambda r, _t=bad_text: "2" if r == ROI_COUNTDOWN_1080 else ("3,100,000" if r == ROI_FINAL_TOP1_BID_1080 else _t)
        app.final_bid_decision()
        assert clicks == [], f"must abort on invalid draft {bad_text!r}"

    # 3. Highest changed during recheck (3.1M -> 3.6M, draft=4.1M or even 3.6M) -> 0 confirm clicks
    clicks.clear()
    app._decision_gate.reset()
    app._ocr_single_line = lambda r: "2" if r == ROI_COUNTDOWN_1080 else "3,600,000"
    app.final_bid_decision()
    assert clicks == []

    # 4. Screenshot refresh raises -> fail-closed, 0 clicks
    clicks.clear()
    app._decision_gate.reset()
    app.screenshot = lambda: (_ for _ in ()).throw(RuntimeError("capture failed"))
    app._ocr_single_line = lambda r: "2" if r == ROI_COUNTDOWN_1080 else ("3,100,000" if r == ROI_FINAL_TOP1_BID_1080 else "3,600,000")
    res_shot = app.final_bid_decision()
    assert clicks == [] and "截图刷新失败" in res_shot.status
    del app.screenshot

    # 5. Recheck sees "已领先" -> 0 clicks
    clicks.clear()
    app._decision_gate.reset()
    app._ocr_roi = lambda _rect=None, **_kw: (["最低出价", "已领先", "可出价次数: 4"], {})
    app.final_bid_decision()
    assert clicks == []

    # 6. Recheck sees 0 remaining slots -> 0 clicks
    clicks.clear()
    app._decision_gate.reset()
    app._ocr_roi = lambda _rect=None, **_kw: (["最低出价", "确认出价", "可出价次数: 0"], {})
    app.final_bid_decision()
    assert clicks == []

    # 7. Settlement appears between min_bid and confirm_bid -> 0 confirm clicks
    clicks.clear()
    app._decision_gate.reset()
    app._observe_frame = lambda request_decision=False: _make_obs("min_bid")
    call_idx = {"n": 0}

    def _roi_exit_on_second(_rect=None, **_kw):
        call_idx["n"] += 1
        if call_idx["n"] == 1:
            return (["最低出价", "确认出价", "可出价次数: 4"], {})
        return (["BID LOST", "失之交臂", "下一步"], {})

    app._ocr_roi = _roi_exit_on_second
    app.final_bid_decision()
    assert clicks == [("最低出价",)] and app.match_final_bids == 0

    # 8. Confirm click returns False -> does NOT increment match_final_bids and does NOT lock out retry
    clicks.clear()
    app._decision_gate.reset()
    app._observe_frame = lambda request_decision=False: _make_obs("confirm_bid")
    app._ocr_roi = lambda _rect=None, **_kw: (["最低出价", "确认出价", "可出价次数: 4"], {})
    app._click_ocr_or_area = lambda kws, *_a, **_kw: clicks.append(tuple(kws)) or False
    res_fail_click = app.final_bid_decision()
    assert clicks == [("确认出价",)]
    assert app.match_final_bids == 0
    assert "未计入提交" in res_fail_click.status

    # 9. Retry now succeeds -> exactly 1 confirm click, match_final_bids == 1, and repeat tick does NOT double-click
    clicks.clear()
    app._click_ocr_or_area = lambda kws, *_a, **_kw: clicks.append(tuple(kws)) or True
    res_ok = app.final_bid_decision()
    assert res_ok.status == "已提交出价"
    assert clicks == [("确认出价",)]
    assert app.match_final_bids == 1
    assert full_ocr_calls == []

    # Immediate repeat tick blocked by cooldown, and post-cooldown repeat tick blocked by DecisionStabilityGate
    res_cd = app.final_bid_decision()
    assert res_cd.kind == "wait"
    assert clicks == [("确认出价",)]
    assert app.match_final_bids == 1

    app.last_bid_submit_ts = 0.0
    res_dup = app.final_bid_decision()
    assert "已出价" in res_dup.status
    assert clicks == [("确认出价",)]
    assert app.match_final_bids == 1


def test_3a_click_helper_disables_hidden_full_screen_ocr_and_scales_720p_draft_roi(monkeypatch) -> None:
    app, ctx, _ = _make_app(monkeypatch)
    full_ocr_invoked = []
    app._ocr_roi = lambda rect=None, **_kw: full_ocr_invoked.append(rect) or ([], {})
    # allow_full_ocr=False with no reuse_ocr_map MUST NOT call _ocr_roi(None)
    ok = app._click_ocr_or_area(("确认出价",), fallback_area="", reuse_ocr_map=None, allow_full_ocr=False)
    assert ok is False
    assert full_ocr_invoked == []

    # 720p frame scaling check for MY_PENDING_BID_ROI: 1080p (1290, 666, 1710, 726) -> 720p (860, 444, 1140, 484)
    seen_shapes: list[tuple[int, int]] = []
    app.last_screenshot = np.full((720, 1280, 3), 50, dtype=np.uint8)
    ctx.ocr.run_ocr_single_line = lambda crop, **_kw: seen_shapes.append(crop.shape[:2]) or "600,000"
    assert app._read_my_pending_bid_draft() == 600_000
    assert seen_shapes == [(484 - 444, 1140 - 860)]
    assert parse_draft_bid_amount("我的出价: 3.6M", "tycoon") == 3_600_000
    assert parse_draft_bid_amount("+500,000", "tycoon") is None


def test_3a_verify_draft_bid_against_intent_contract() -> None:
    intent = BidIntent(
        session_id="sess1",
        match_seq=1,
        decision_id="d1",
        issued_at=100.0,
        expires_at=102.5,
        current_highest_bid=3_100_000,
        intended_bid=3_600_000,
        max_allowed_bid=4_000_000,
        arena_key="tycoon",
    )
    ok, _ = verify_draft_bid_against_intent(
        intent,
        draft_bid=3_600_000,
        observed_highest_bid=3_100_000,
        countdown_sec=4,
        is_leading=False,
        exited_final_bid=False,
        remaining_slots=3,
        screenshot_fresh=True,
        now=100.5,
    )
    assert ok is True

    # Expired intent
    ok_exp, _ = verify_draft_bid_against_intent(
        intent,
        draft_bid=3_600_000,
        observed_highest_bid=3_100_000,
        countdown_sec=4,
        is_leading=False,
        exited_final_bid=False,
        remaining_slots=3,
        now=103.0,
    )
    assert ok_exp is False

    # Unknown countdown
    ok_cd, _ = verify_draft_bid_against_intent(
        intent,
        draft_bid=3_600_000,
        observed_highest_bid=3_100_000,
        countdown_sec=None,
        is_leading=False,
        exited_final_bid=False,
        remaining_slots=3,
        now=100.5,
    )
    assert ok_cd is False


# ---------------------------------------------------------------------------
# 2. 3B & 2B — FINAL_BID Fast Path, ROI->Global Transform, Stale/Busy, H14/H15
# ---------------------------------------------------------------------------


def test_3b_roi_to_global_coordinate_transform_1080p_and_720p(monkeypatch) -> None:
    app, ctx, _ = _make_app(monkeypatch)

    # 1080p: ROI starts at (1150, 847), local center (500, 150) -> global (1650, 997)
    app.last_screenshot = np.full((1080, 1920, 3), 40, dtype=np.uint8)
    ctx.ocr.run_ocr = lambda _crop: {"确认出价": _mrl(500, 150)}
    _, g_map = app._ocr_roi(ROI_FINAL_ACTION_BAR_1080, to_global=True)
    pt = app._find_ocr_center(g_map, ("确认出价",))
    assert pt is not None and (pt.x, pt.y) == (1650, 997)

    # 720p: ROI (1150, 847) scales to px0=766, py0=564; local (334, 100) -> global pixel (1100, 664) -> 1080p (1650, 996)
    app.last_screenshot = np.full((720, 1280, 3), 40, dtype=np.uint8)
    ctx.ocr.run_ocr = lambda _crop: {"确认出价": _mrl(334, 100)}
    _, g_map_720 = app._ocr_roi(ROI_FINAL_ACTION_BAR_1080, to_global=True)
    pt_720 = app._find_ocr_center(g_map_720, ("确认出价",))
    assert pt_720 is not None
    assert abs(pt_720.x - 1650) <= 2 and abs(pt_720.y - 996) <= 2


def test_3b_final_bid_fast_path_skips_full_ocr_and_exits_immediately_on_sentinel(monkeypatch) -> None:
    app, _ctx, _ = _make_app(
        monkeypatch,
        strategy="predictor_smart_play",
        arena="tycoon",
        enable_predictor_bridge=True,
    )
    app._in_final_bid_fast_mode = True
    app.match_kafka_scanned = True

    roi_calls: list[Any] = []
    sent_payloads: list[dict[str, Any]] = []
    app._bridge.request_decision = lambda payload, screen_rgb=None: sent_payloads.append(dict(payload)) or {
        "ready": True,
        "committed": True,
        "trade_allowed": True,
        "final_bid": {"action": "hold", "recommended_cap": 3_000_000, "walk_away_bid": 3_000_000},
    }

    def _mock_ocr_roi(rect=None, *, to_global=False):
        roi_calls.append(rect)
        if rect == ROI_FINAL_ACTION_BAR_1080:
            return (["最低出价", "确认出价", "可出价次数: 5"], {"确认出价": _mrl(1650, 995)})
        if rect == ROI_FINAL_EXIT_SENTINEL_1080:
            return ([], {})
        return (["BID LOST", "盲盒价值 3,000,000", "获拍者花费 4,000,000"], {})

    app._ocr_roi = _mock_ocr_roi
    app._ocr_single_line = lambda r: (
        "8" if r == ROI_COUNTDOWN_1080 else ("0" if r == ROI_FINAL_TOP1_BID_1080 else "600,000")
    )

    obs = app._observe_frame(request_decision=True)
    assert obs.phase == "FINAL_BID"
    assert None not in roi_calls  # ZERO full-screen OCR in steady FINAL_BID fast tick!
    assert obs.final_bid is not None
    assert obs.final_bid.highest_bid == 0
    assert obs.final_bid.my_bid == 600_000
    assert obs.final_bid.is_leading is False
    assert obs.final_bid.kafka_status == KafkaStatus.ABSENT.value
    assert sent_payloads and sent_payloads[0]["my_pending_bid"] == 600_000
    assert sent_payloads[0]["kafka_status"] == KafkaStatus.ABSENT.value

    # Now sentinel sees settlement banner -> immediately exits fast mode, invalidates intent, falls back to full OCR
    app._active_bid_intent = BidIntent(
        session_id="s", match_seq=1, decision_id="d", issued_at=0.0, expires_at=999.0,
        current_highest_bid=0, intended_bid=600_000, max_allowed_bid=3_000_000,
    )

    def _mock_ocr_roi_exit(rect=None, *, to_global=False):
        roi_calls.append(rect)
        if rect == ROI_FINAL_ACTION_BAR_1080:
            return (["下一步"], {})
        if rect == ROI_FINAL_EXIT_SENTINEL_1080:
            return (["BID LOST", "失之交臂"], {})
        return (["BID LOST", "失之交臂", "盲盒价值 3,000,000", "获拍者花费 4,000,000"], {})

    app._ocr_roi = _mock_ocr_roi_exit
    obs_exit = app._observe_frame(request_decision=True)
    assert obs_exit.phase == "SETTLEMENT"
    assert app._in_final_bid_fast_mode is False
    assert app._active_bid_intent is None
    assert None in roi_calls


def test_3b_h14_h15_draft_600k_with_all_zero_leaderboard_never_misread_as_highest_or_leading() -> None:
    """Replays Match #41 kf_019: leaderboard all 0, draft 600,000, buttons cropped off -> highest=0, is_leading=False."""
    snap = parse_final_bid_snapshot(
        ["1st", "0", "2nd", "0", "3rd", "0", "4th", "0", "我的出价", "600,000", "可出价次数: 5"],
        arena_key="tycoon",
    )
    assert snap.highest_bid == 0
    assert snap.my_bid == 600_000
    assert snap.is_leading is False
    assert snap.bid_chances_left == 5

    # Leaderboard 3.1M, draft 3.6M (unsubmitted, confirm button cropped) -> highest=3.1M, NOT leading!
    snap2 = parse_final_bid_snapshot(
        ["1st", "3,100,000", "2nd", "2,600,000", "我的出价", "3,600,000", "可出价次数: 4"],
        arena_key="tycoon",
    )
    assert snap2.highest_bid == 3_100_000
    assert snap2.my_bid == 3_600_000
    assert snap2.is_leading is False


def test_2b_bridge_stale_timestamp_never_refreshed_on_busy_and_blocks_trades(monkeypatch) -> None:
    """Continuous busy=True responses for 30s must NOT keep refreshing last_decision_ts; stale/busy NEVER trades."""
    fake_clock = {"t": 100.0}
    monkeypatch.setattr("auction_afk.predictor_bridge.time.monotonic", lambda: fake_clock["t"])

    cli = PredictorBridgeClient("http://127.0.0.1:28795")
    cli.apply_server_feedback(
        {
            "ok": True,
            "busy": False,
            "decision": {
                "ready": True,
                "phase": "FINAL_BID",
                "round_num": 4,
                "decision_id": "dec-1",
                "decision_age_ms": 500,
                "trade_allowed": True,
                "final_bid": {"action": "bid", "recommended_cap": 5_000_000, "walk_away_bid": 5_000_000},
            },
        }
    )
    origin_ts = cli.last_decision_ts
    assert origin_ts == pytest.approx(99.5)
    assert cli.get_decision_age_sec() == pytest.approx(0.5)

    # Repeated busy responses carrying the SAME stale decision over 30s
    class _FakeResp:
        def __init__(self, payload: dict) -> None:
            self._raw = __import__("json").dumps(payload).encode("utf-8")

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
                "busy": True,
                "decision": {
                    "ready": True,
                    "phase": "FINAL_BID",
                    "round_num": 4,
                    "decision_id": "dec-1",
                    "decision_age_ms": 500,
                    "final_bid": {"action": "bid", "recommended_cap": 5_000_000, "walk_away_bid": 5_000_000},
                },
            }
        ),
    )

    # At t=101.0 (age=1.5s <= 3.0s): returns read-only busy/stale decision with trade_allowed=False
    fake_clock["t"] = 101.0
    dec_busy = cli.request_decision({"phase": "FINAL_BID", "round_num": 4})
    assert cli.last_decision_ts == pytest.approx(origin_ts)  # NOT refreshed!
    assert dec_busy is not None
    assert dec_busy["busy"] is True and dec_busy["stale"] is True and dec_busy["trade_allowed"] is False

    # Passing busy/stale decision into planner MUST NOT initiate SUBMIT_MIN_BID!
    inst = plan_next_instruction(
        obs=FrameObservation(
            phase="FINAL_BID",
            round_num=4,
            countdown_sec=4,
            final_bid=FinalBidSnapshot(1_100_000, 0, False, 5),
            predictor_decision=dec_busy,
        ),
        strategy="predictor_smart_play",
        arena_key="tycoon",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst.command == CommandType.WAIT

    # Advance to t=130.0 (30s later): age=30.5s > 3.0s -> expired, returns None!
    fake_clock["t"] = 130.0
    assert cli.get_decision_age_sec() == pytest.approx(30.5)
    assert cli.request_decision({"phase": "FINAL_BID", "round_num": 4}) is None
    assert cli.last_decision_ts == pytest.approx(origin_ts)


def test_2b_bridge_single_inflight_latest_wins(monkeypatch) -> None:
    """Concurrent push_async calls enforce max 1 in-flight HTTP request and deliver the latest payload."""
    cli = PredictorBridgeClient("http://127.0.0.1:28796", min_interval_sec=0.0)
    gate = threading.Event()
    started = threading.Event()
    done_second = threading.Event()
    active = {"cur": 0, "max": 0}
    seen_bids: list[int] = []
    lock = threading.Lock()

    class _FakeResp:
        def read(self) -> bytes:
            return b'{"ok": true}'

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    def _fake_urlopen(req, timeout=1.0):
        import json as _json

        body = _json.loads(req.data.decode("utf-8"))
        with lock:
            active["cur"] += 1
            active["max"] = max(active["max"], active["cur"])
            seen_bids.append(int(body["highest_bid"]))
        if body["highest_bid"] == 100:
            started.set()
            gate.wait(timeout=3.0)
        else:
            done_second.set()
        with lock:
            active["cur"] -= 1
        return _FakeResp()

    monkeypatch.setattr("auction_afk.predictor_bridge.urllib.request.urlopen", _fake_urlopen)

    cli.push_async({"highest_bid": 100}, force=True)
    assert started.wait(timeout=2.0)
    # Burst 3 newer updates while #100 is in-flight -> latest (400) wins!
    cli.push_async({"highest_bid": 200}, force=True)
    cli.push_async({"highest_bid": 300}, force=True)
    cli.push_async({"highest_bid": 400}, force=True)
    gate.set()
    assert done_second.wait(timeout=2.0)

    assert active["max"] == 1
    assert seen_bids == [100, 400]


# ---------------------------------------------------------------------------
# 3. 4B (H10) & 4C — Zero-Revival Fix & 4-State Kafka
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "decision",
    [
        # H10: explicit effective_walk_away_bid=0 must NEVER revive walk_away_bid=7M or ref_min=2M
        {
            "ready": True,
            "committed": True,
            "final_bid": {
                "action": "bid",
                "recommended_button": "min_bid",
                "effective_walk_away_bid": 0,
                "walk_away_bid": 7_000_000,
                "recommended_cap": 7_000_000,
                "remaining_bid_slots": 5,
            },
        },
        # Explicit walk_away_bid=0
        {
            "ready": True,
            "committed": True,
            "final_bid": {
                "action": "bid",
                "recommended_button": "min_bid",
                "walk_away_bid": 0,
                "recommended_cap": 7_000_000,
                "remaining_bid_slots": 5,
            },
        },
        # Explicit recommended_cap=0
        {
            "ready": True,
            "committed": True,
            "final_bid": {
                "action": "bid",
                "recommended_button": "min_bid",
                "recommended_cap": 0,
                "remaining_bid_slots": 5,
            },
        },
        # Explicit trade_allowed=False at top level (even with positive walk_away_bid & ref_min!)
        {
            "ready": True,
            "committed": True,
            "trade_allowed": False,
            "trade_block_reason": "ESS=12 < 30",
            "final_bid": {
                "action": "bid",
                "recommended_button": "min_bid",
                "effective_walk_away_bid": 7_000_000,
                "walk_away_bid": 7_000_000,
                "recommended_cap": 7_000_000,
            },
        },
        # bounds_only posterior -> hard stop
        {
            "ready": True,
            "committed": True,
            "prediction": {"posterior_kind": "bounds_only"},
            "final_bid": {"action": "bid", "walk_away_bid": 80_500_000},
        },
    ],
)
def test_4b_h10_zero_revival_and_trade_allowed_hard_stop(decision: dict[str, Any]) -> None:
    cap, _ = compute_dynamic_bid_cap(
        strategy="predictor_smart_play",
        arena_key="tycoon",
        base_cap=0,
        ref_min=2_139_600,
        board_stats=BoardQuickStats(red_cells=2),
        enable_ref_floor_boost=True,
        predictor_decision=decision,
    )
    assert cap == 0

    inst = plan_next_instruction(
        obs=FrameObservation(
            phase="FINAL_BID",
            round_num=4,
            countdown_sec=4,
            ref_min=2_139_600,
            final_bid=FinalBidSnapshot(600_000, 0, False, 5),
            predictor_decision=decision,
        ),
        strategy="predictor_smart_play",
        arena_key="tycoon",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst.command == CommandType.HOLD_OR_EAT_DIVIDEND
    assert inst.dynamic_bid_cap == 0


def test_4c_four_state_kafka_removes_5s_bypass_and_applies_no_hardcoded_discount() -> None:
    pred_ok = {
        "ready": True,
        "committed": True,
        "trade_allowed": True,
        "final_bid": {
            "action": "bid",
            "recommended_button": "min_bid",
            "recommended_cap": 5_000_000,
            "walk_away_bid": 5_000_000,
            "effective_walk_away_bid": 5_000_000,
            "remaining_bid_slots": 4,
        },
    }

    # PRESENT_SILENT even at countdown=2s (< 5s!) MUST WAIT (no <5s unconditional bypass!)
    inst_silent_2s = plan_next_instruction(
        obs=FrameObservation(
            phase="FINAL_BID",
            round_num=4,
            countdown_sec=2,
            final_bid=FinalBidSnapshot(
                3_100_000, 0, False, 4,
                kafka_seat=2, kafka_has_bid=False, kafka_status=KafkaStatus.PRESENT_SILENT.value,
            ),
            predictor_decision=pred_ok,
        ),
        strategy="predictor_smart_play",
        arena_key="tycoon",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_silent_2s.command == CommandType.WAIT

    # PRESENT_ACTIVE, ABSENT, UNKNOWN proceed normally with full cap (NO hardcoded 15-20% discount!)
    for status, seat, has_bid in (
        (KafkaStatus.PRESENT_ACTIVE.value, 2, True),
        (KafkaStatus.ABSENT.value, None, False),
        (KafkaStatus.UNKNOWN.value, None, False),
    ):
        inst_go = plan_next_instruction(
            obs=FrameObservation(
                phase="FINAL_BID",
                round_num=4,
                countdown_sec=8,
                final_bid=FinalBidSnapshot(
                    4_100_000, 0, False, 4,
                    kafka_seat=seat, kafka_has_bid=has_bid, kafka_status=status,
                ),
                predictor_decision=pred_ok,
            ),
            strategy="predictor_smart_play",
            arena_key="tycoon",
            base_cap=0,
            preferred_agent="yeshunguang",
            enable_asset_guard=True,
            enable_ref_floor_boost=True,
            match_wait_seconds=5.0,
        )
        assert inst_go.command == CommandType.SUBMIT_MIN_BID
        assert inst_go.dynamic_bid_cap == 5_000_000


def test_4c_kafka_status_is_monotonic_and_distinguishes_ocr_miss_from_silent(monkeypatch) -> None:
    app, _ctx, _ = _make_app(monkeypatch)
    app.match_kafka_seat = 3
    app.match_kafka_scanned = True

    # OCR missed seat 3 -> UNKNOWN (NOT PRESENT_SILENT)
    _, has_bid, st_unknown = app._compute_kafka_status(seat_bids={}, row_bids=[0, 0, 0, 0], leaderboard_observed=False)
    assert st_unknown == KafkaStatus.UNKNOWN.value and has_bid is False

    # Seat 3 explicitly read as 0 -> PRESENT_SILENT
    _, has_bid, st_silent = app._compute_kafka_status(seat_bids={3: 0}, row_bids=[0, 0, 0, 0], leaderboard_observed=True)
    assert st_silent == KafkaStatus.PRESENT_SILENT.value and has_bid is False

    # Seat 3 bids 2,100,000 -> PRESENT_ACTIVE
    _, has_bid, st_active = app._compute_kafka_status(seat_bids={3: 2_100_000}, row_bids=[2_100_000, 0, 0, 0], leaderboard_observed=True)
    assert st_active == KafkaStatus.PRESENT_ACTIVE.value and has_bid is True

    # Subsequent OCR flicker reads 0 or missing -> stays PRESENT_ACTIVE monotonically!
    _, has_bid_after, st_still_active = app._compute_kafka_status(seat_bids={3: 0}, row_bids=[0, 0, 0, 0], leaderboard_observed=True)
    assert st_still_active == KafkaStatus.PRESENT_ACTIVE.value and has_bid_after is True


# ---------------------------------------------------------------------------
# 4. 2C & 3C — TRANSITION Banner, 0s Guard, ref_max Recovery, Two-Phase Accounting, Dividend, H26
# ---------------------------------------------------------------------------


def test_2c_transition_banner_detection_and_non_executable_handling(monkeypatch) -> None:
    assert detect_phase_and_round(["第2/4回合", "线索购买", "线索公示", "线索拍卖"]) == ("TRANSITION", 2)
    assert detect_phase_and_round(["第3/4回合", "线索购买", "线索公示", "线索拍卖", "参考估值", "已有线索"]) == (
        "TRANSITION",
        3,
    )
    assert detect_phase_and_round(["第1/4回合", "线索购买", "线索公示", "参考估值"]) == ("TRANSITION", 1)

    inst = plan_next_instruction(
        obs=FrameObservation(phase="TRANSITION", round_num=2),
        strategy="predictor_smart_play",
        arena_key="tycoon",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst.command == CommandType.WAIT

    app, ctx, _ = _make_app(monkeypatch, enable_predictor_bridge=True)
    app.match_ref_min = 2_139_600
    app.match_ref_max = 13_452_500
    ctx.ocr.run_ocr = lambda _img: {"第2/4回合": None, "线索购买": None, "线索公示": None, "线索拍卖": None}
    obs = app._observe_frame(request_decision=True)
    assert obs.phase == "TRANSITION"
    assert obs.round_num == 2
    assert app.in_match is True
    assert app.match_ref_min == 2_139_600 and app.match_ref_max == 13_452_500
    assert app._phase_timer_key is None  # did NOT start phase timer!

    res = app.clue_buy_decision()
    assert res.kind == "wait" and "过渡" in res.status


def test_3c_countdown_zero_never_triggers_half_phase_timeout_and_ref_max_recovers(monkeypatch) -> None:
    app, _ctx, records = _make_app(
        monkeypatch,
        strategy="predictor_smart_play",
        arena="tycoon",
        enable_predictor_bridge=True,
    )
    # 1. Start CLUE_BUY at 28s, then observe 0s transition frame -> MUST NOT trigger false "剩 0s" timeout!
    assert app._update_phase_timeout_tracker("CLUE_BUY", 2, 28, None) is False
    app._phase_started_ts -= 20.0  # even with elapsed > 50%
    assert app._update_phase_timeout_tracker("CLUE_BUY", 2, 0, None) is False
    assert app._active_bridge_timeout_alert is None
    assert not any("剩 0s" in w for w in records["warning"])

    # 2. ref_max recovers UPWARD from initial misread 2,169,600 -> 13,452,500 (Match #41 H22)
    app._update_match_ref_bounds(2_139_600, 2_169_600, 1)
    assert app.match_ref_min == 2_139_600 and app.match_ref_max == 2_169_600

    # Frame 1 with real upper bound stages confirmation; Frame 2 recovers ref_max to 13,452,500
    app._update_match_ref_bounds(2_139_600, 13_452_500, 1)
    app._update_match_ref_bounds(2_139_600, 13_452_500, 1)
    assert app.match_ref_min == 2_139_600 and app.match_ref_max == 13_452_500

    # Untrusted ref_max < ref_min is discarded without lowering ref_min
    app._update_match_ref_bounds(2_139_600, 1_500_000, 2)
    assert app.match_ref_min == 2_139_600 and app.match_ref_max == 13_452_500


def test_3c_exact_dividend_calculation_and_two_phase_idempotent_accounting(monkeypatch) -> None:
    # 1. Exact integer dividend D = max(0, W - V) // 4 without relying on "焉知非福" title
    assert compute_exact_dividend(3_000_000, 3_200_000) == 50_000
    assert compute_exact_dividend(3_000_000, 3_000_003) == 0
    assert compute_exact_dividend(3_000_000, 3_000_004) == 1

    # Lost match WITHOUT "焉知非福" where dividend (50k) < entry fee (100k) -> net_delta = -50k, STILL dividend=True & won=False!
    st_div_neg = parse_settlement_snapshot(
        ["BID LOST", "失之交臂", "盲盒价值 3,000,000", "获拍者花费 3,200,000", "-50,000"]
    )
    assert st_div_neg.won is False
    assert st_div_neg.dividend_triggered is True
    assert st_div_neg.net_delta == -50_000

    # Lost match where winner profited (W < V) -> dividend=False, won=False (even with negative ticket loss)
    st_no_div = parse_settlement_snapshot(
        ["盲盒价值 5,000,000", "获拍者花费 4,000,000", "-100,000"]
    )
    assert st_no_div.won is False
    assert st_no_div.dividend_triggered is False

    # 2. Reject seq == 0 and hold_ms == 0 lock shortcuts
    stats_rows: list[tuple[str, str, bool, bool, int]] = []
    app, ctx, _ = _make_app(monkeypatch, enable_predictor_bridge=True, arena="tycoon")
    app.stats_writer = lambda s, a, w, d, n: stats_rows.append((s, a, w, d, n))
    app._bridge.is_online = True
    app._settlement_frame_pushed_once = True
    app._bridge.last_settlement_hold_ms = 0

    # seq == 0 -> REJECTED
    app._bridge.last_settlement_info = {"plugin_match_seq": 0, "verify_state": "verified", "my_profit": -1_343_200}
    assert app._is_predictor_settlement_locked() is False

    # hold_ms == 0 without verified -> REJECTED (prevents -621.1万 mid-animation lock)
    app._bridge.last_settlement_info = {"plugin_match_seq": app._match_seq, "verify_state": "provisional"}
    assert app._is_predictor_settlement_locked() is False

    # Different session_id with same match_seq -> REJECTED
    app._bridge.last_settlement_info = {
        "plugin_session_id": "other-session",
        "plugin_match_seq": app._match_seq,
        "verify_state": "verified",
        "my_profit": -1_267_550,
    }
    assert app._is_predictor_settlement_locked() is False

    # 3. Full two-phase idempotent accounting invariant: sum(PnL_i) == B_end - B_start exact to 1 coin!
    app.config.enable_predictor_bridge = False
    app._settlement_dwell_sec = 0.0
    app._click_ocr_or_area = lambda *_a, **_kw: True
    real_observe = app._observe_frame

    # Start lobby balance: 28,768,021
    ctx.ocr.run_ocr = lambda _img: {"富豪场": None, "入场费": None, "推荐本金": None, "匹配": None, "28,768,021 / 100K": None}
    app._observe_frame()
    b_start = app.session_start_coins
    assert b_start == 28_768_021

    # Match 1: bogus mid-animation OCR -6,211,000, no dividend text; real lobby balance becomes 28,780,521 (+12,500)
    st_m1 = SettlementSnapshot(won=False, dividend_triggered=False, actual_value=0, winner_cost=0, net_delta=-6_211_000)
    app._observe_frame = lambda request_decision=False: FrameObservation(phase="SETTLEMENT", round_num=4, settlement=st_m1)
    app.settlement_and_return()
    # Duplicate settlement tick in same match -> idempotent, zero extra entries
    app.settlement_and_return()
    assert app.completed_matches == 1
    assert stats_rows == []  # Phase 1 deferred stats write until lobby balance confirmation!

    # Return to lobby (observed twice!) -> reconciles to +12,500 AND upgrades dividend_triggered=True, writes stats ONCE!
    app._observe_frame = real_observe
    ctx.ocr.run_ocr = lambda _img: {"富豪场": None, "入场费": None, "推荐本金": None, "匹配": None, "28,780,521 / 100K": None}
    app._observe_frame()
    app._observe_frame()
    assert len(stats_rows) == 1
    assert stats_rows[0][2:] == (False, True, 12_500)  # won=False, dividend=True, net=+12,500!
    assert app.session_dividend_matches == 1

    # Match 2: won match (+1,000,000), ends in lobby at 29,780,521
    app._reset_match_state()
    st_m2 = SettlementSnapshot(won=True, dividend_triggered=False, actual_value=6_100_000, winner_cost=5_100_000, net_delta=999_999)
    app._observe_frame = lambda request_decision=False: FrameObservation(phase="SETTLEMENT", round_num=4, settlement=st_m2)
    app.settlement_and_return()
    app._observe_frame = real_observe
    ctx.ocr.run_ocr = lambda _img: {"富豪场": None, "入场费": None, "推荐本金": None, "匹配": None, "29,780,521 / 100K": None}
    app._observe_frame()
    assert len(stats_rows) == 2
    assert stats_rows[1][2:] == (True, False, 1_000_000)

    # Exact accounting invariant to 1 coin: sum(PnL_i) == B_end - B_start
    b_end = app.session_latest_coins
    assert b_end == 29_780_521
    assert sum(row[4] for row in stats_rows) == b_end - b_start == 1_012_500
    assert app.session_net_delta == b_end - b_start


def test_h26_bid_grid_alignment() -> None:
    assert const.ARENA_MIN_START_BIDS["tycoon"] == 600_000
    assert const.ARENA_BID_STEPS["tycoon"] == 500_000
    assert compute_next_legal_bid(0, "tycoon") == 600_000
    assert compute_next_legal_bid(0, "fuhao") == 600_000
    assert compute_next_legal_bid(3_100_000, "tycoon") == 3_600_000
    assert compute_next_legal_bid(5_100_000, "fuhao") == 5_600_000
    assert compute_next_legal_bid(0, "upstart") == 250_000
    assert compute_next_legal_bid(0, "xingui") == 250_000
    assert compute_next_legal_bid(0, "public") == 30_000
    assert compute_next_legal_bid(220_000, "public") == 240_000
