"""20-match Fuhao live postmortem regression tests:
1. Rolling animation wait (>5.5s ceiling -> 10.0s) & >=3 consecutive-equal early exit.
2. Timeout without stabilization -> value_verified=False / 待核对 & zero compute_exact_dividend call.
3. plugin_match_seq authoritative settled_total / winner_cost preference.
4. stats.json fake dividend: true prevention on pure negative PnL / losing wins.
5. End-of-task 3x duplicate notification dedup (NEED_NOTIFY=False, no @node_notify, idempotent finish push).
6. format_profit_report winner PnL line + all 8 qualitative evaluation tiers + 待核对 state.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

PLUGIN_REPO = Path(__file__).resolve().parent.parent
if str(PLUGIN_REPO) not in sys.path:
    sys.path.insert(0, str(PLUGIN_REPO))

from auction_afk import const as afk_const
from auction_afk import settlement_accounting
from auction_afk.settlement_accounting import (
    SETTLEMENT_MAX_DWELL_SEC,
    SETTLEMENT_STABLE_CONSECUTIVE_HITS,
    evaluate_winner_pnl_label,
)
from auction_afk.state_parser import FrameObservation, SettlementSnapshot
from tests.test_v1012_profit_notify_and_robustness import (
    _install_od_stubs,
    _make_config,
)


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
# 1. Fuhao 800w+ Rolling Animation Wait (>5.5s) & Consecutive-Equal Early Exit
# ---------------------------------------------------------------------------


def test_fuhao_rolling_animation_waits_past_5_5s_and_exits_early_on_3_equal_reads(monkeypatch) -> None:
    assert 9.5 <= SETTLEMENT_MAX_DWELL_SEC <= 10.5
    assert SETTLEMENT_STABLE_CONSECUTIVE_HITS >= 3

    app, _ctx, _ = _make_app(monkeypatch, enable_predictor_bridge=False, arena="tycoon")
    clicks: list[tuple[str, ...]] = []
    app._click_ocr_or_area = lambda kws, *_a, **_kw: clicks.append(tuple(kws)) or True

    clock = {"t": 100.0}
    monkeypatch.setattr("auction_afk.app.time.monotonic", lambda: clock["t"])

    def _obs(val: int) -> FrameObservation:
        return FrameObservation(
            phase="SETTLEMENT",
            round_num=4,
            settlement=SettlementSnapshot(
                won=True,
                dividend_triggered=False,
                actual_value=val,
                winner_cost=7_500_000,
                net_delta=val - 7_500_000,
            ),
        )

    # Rolling values climbing past 5.5s up to 8,850,000 at t=6.2s
    for dt, val in ((0.0, 450_000), (2.2, 2_100_000), (4.5, 5_600_000), (5.8, 7_900_000), (6.2, 8_850_000)):
        clock["t"] = 100.0 + dt
        app._observe_frame = lambda request_decision=False, _v=val: _obs(_v)
        res = app.settlement_and_return()
        assert res.kind == "wait"
        assert clicks == []
        assert app.completed_matches == 0

    # 2nd identical 8,850,000 at t=6.6s -> STILL waits (only 2/3)
    clock["t"] = 106.6
    res2 = app.settlement_and_return()
    assert res2.kind == "wait" and "滚动稳定" in res2.status and clicks == []

    # 3rd consecutive identical 8,850,000 at t=7.0s (< 10.0s cap!) -> exits early & records verified!
    clock["t"] = 107.0
    res3 = app.settlement_and_return()
    assert res3.status == "结算点击下一步"
    assert len(clicks) == 1
    entry = list(app._match_ledger.values())[-1]
    assert entry["actual_value"] == 8_850_000
    assert entry["value_verified"] is True


# ---------------------------------------------------------------------------
# 2. Unverified Timeout Bailout -> 待核对 & ZERO compute_exact_dividend Calls
# ---------------------------------------------------------------------------


def test_unverified_timeout_marks_pending_and_never_calls_compute_exact_dividend(monkeypatch) -> None:
    app, _ctx, _ = _make_app(monkeypatch, enable_predictor_bridge=False, arena="tycoon")
    clicks: list[tuple[str, ...]] = []
    app._click_ocr_or_area = lambda kws, *_a, **_kw: clicks.append(tuple(kws)) or True

    div_calls: list[tuple[int, int]] = []

    def _spy_div(actual_val: int, winner_cost: int) -> int:
        div_calls.append((actual_val, winner_cost))
        return max(0, int(winner_cost) - int(actual_val)) // 4

    monkeypatch.setattr(settlement_accounting, "compute_exact_dividend", _spy_div)

    clock = {"t": 300.0}
    monkeypatch.setattr("auction_afk.app.time.monotonic", lambda: clock["t"])

    # Mid-roll values never stabilize (keep changing every frame up to 10.1s timeout)
    rolling = iter([1_200_000, 2_800_000, 4_100_000, 5_300_000])
    app._observe_frame = lambda request_decision=False: FrameObservation(
        phase="SETTLEMENT",
        round_num=4,
        settlement=SettlementSnapshot(
            won=False,
            dividend_triggered=True,  # even if stale OCR frame had True!
            actual_value=next(rolling),
            winner_cost=8_000_000,
            net_delta=-100_000,
        ),
    )

    for dt in (0.0, 4.0, 8.5):
        clock["t"] = 300.0 + dt
        assert app.settlement_and_return().kind == "wait" and clicks == []

    # Timeout at t=10.1s with unstable mid-roll reading 5,300,000 (< 8,000,000 winner_cost!)
    clock["t"] = 310.1
    res = app.settlement_and_return()
    assert res.status == "结算点击下一步"
    assert div_calls == [], "Unstable mid-roll value MUST NEVER be passed into compute_exact_dividend!"

    entry = list(app._match_ledger.values())[-1]
    assert entry["value_verified"] is False
    assert entry["actual_value"] == 0
    assert entry["dividend_triggered"] is False

    snap = app._latest_ledger_settlement_snapshot()
    assert snap is not None and snap.value_verified is False
    report = app._format_profit_report(last_settlement=snap)
    assert "本局实值：待核对" in report
    assert "获拍者：对手 | 花费：800.0万 | 获拍者盈亏：待核对 | 评价：待核对" in report


# ---------------------------------------------------------------------------
# 3. Authoritative Predictor Settlement Preference by Strict plugin_match_seq
# ---------------------------------------------------------------------------


def test_authoritative_predictor_settlement_strict_plugin_match_seq_preference(monkeypatch) -> None:
    app, _ctx, _ = _make_app(monkeypatch, enable_predictor_bridge=True, arena="tycoon")
    app._bridge.is_online = True
    app._match_seq = 7

    # Wrong plugin_match_seq (seq=6) MUST be ignored; matching seq=7 in recent_matches MUST be preferred
    app._bridge.last_settlement_info = {
        "plugin_session_id": app._plugin_session_id,
        "plugin_match_seq": 6,
        "settled_total": 1_500_000,
        "winner_cost": 9_000_000,
        "my_won": False,
    }
    app._bridge.fetch_telemetry_summary = lambda timeout_sec=0.5: {
        "recent_matches": [
            {
                "plugin_session_id": app._plugin_session_id,
                "plugin_match_seq": 6,
                "settled_total": 1_500_000,
                "winner_cost": 9_000_000,
                "my_won": False,
            },
            {
                "plugin_session_id": app._plugin_session_id,
                "plugin_match_seq": 7,
                "settled_total": 9_200_000,
                "winner_cost": 8_000_000,
                "my_won": True,
                "my_net_profit": 1_100_000,
            },
        ]
    }

    st_unverified = SettlementSnapshot(
        won=True,
        dividend_triggered=False,
        actual_value=0,
        winner_cost=7_500_000,
        net_delta=0,
        value_verified=False,
    )
    auth = app._resolve_authoritative_settlement_fields(st_unverified)
    assert auth["predictor_matched"] is True
    assert auth["value_verified"] is True
    assert auth["actual_value"] == 9_200_000
    assert auth["winner_cost"] == 8_000_000
    assert auth["net_delta"] == 1_100_000
    assert auth["dividend_triggered"] is False


# ---------------------------------------------------------------------------
# 4. stats.json Pure Negative PnL -> dividend: false
# ---------------------------------------------------------------------------


def test_stats_json_pure_loss_never_marks_dividend_true(monkeypatch, tmp_path: Path) -> None:
    app, ctx, _ = _make_app(monkeypatch, enable_predictor_bridge=False, arena="tycoon")
    app._settlement_dwell_sec = 0.0
    app._click_ocr_or_area = lambda *_a, **_kw: True

    stats_path = tmp_path / "stats.json"

    def _stats_writer(strategy: str, arena: str, won: bool, dividend: bool, net_delta: int) -> None:
        payload = json.loads(stats_path.read_text(encoding="utf-8")) if stats_path.exists() else {"recent": []}
        effective_div = bool(dividend) and (not bool(won))
        payload["recent"].insert(
            0,
            {"strategy": strategy, "arena": arena, "won": bool(won), "dividend": effective_div, "net_delta": int(net_delta)},
        )
        stats_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    app.stats_writer = _stats_writer

    # Lobby start balance = 30,000,000
    real_observe = app._observe_frame
    ctx.ocr.run_ocr = lambda _img: {"富豪场": None, "入场费": None, "推荐本金": None, "匹配": None, "30,000,000 / 100K": None}
    app._observe_frame()

    # Case A: Opponent won with actual_value=8,500,000 >= winner_cost=7,000,000 (exact_div=0),
    # our lobby balance drops -250,000 (entry fee + clues). Even if OCR had stale dividend_triggered=True -> MUST be False!
    st_pure_loss = SettlementSnapshot(
        won=False,
        dividend_triggered=True,
        actual_value=8_500_000,
        winner_cost=7_000_000,
        net_delta=-250_000,
        value_verified=True,
    )
    app._observe_frame = lambda request_decision=False: FrameObservation(phase="SETTLEMENT", round_num=4, settlement=st_pure_loss)
    app.settlement_and_return()
    app._observe_frame = real_observe
    ctx.ocr.run_ocr = lambda _img: {"富豪场": None, "入场费": None, "推荐本金": None, "匹配": None, "29,750,000 / 100K": None}
    app._observe_frame()

    # Case B: Our own losing win (won=True, net_delta=-600,000) -> MUST be dividend: False!
    app._reset_match_state()
    st_own_loss = SettlementSnapshot(
        won=True,
        dividend_triggered=True,
        actual_value=5_500_000,
        winner_cost=6_000_000,
        net_delta=-600_000,
        value_verified=True,
    )
    app._observe_frame = lambda request_decision=False: FrameObservation(phase="SETTLEMENT", round_num=4, settlement=st_own_loss)
    app.settlement_and_return()
    app._observe_frame = real_observe
    ctx.ocr.run_ocr = lambda _img: {"富豪场": None, "入场费": None, "推荐本金": None, "匹配": None, "29,150,000 / 100K": None}
    app._observe_frame()

    # Case C: Opponent won and overpaid (actual=5,000,000 < cost=7,000,000 -> exact_div=500,000 > 0) -> MUST be dividend: True!
    app._reset_match_state()
    st_real_div = SettlementSnapshot(
        won=False,
        dividend_triggered=False,
        actual_value=5_000_000,
        winner_cost=7_000_000,
        net_delta=400_000,
        value_verified=True,
    )
    app._observe_frame = lambda request_decision=False: FrameObservation(phase="SETTLEMENT", round_num=4, settlement=st_real_div)
    app.settlement_and_return()
    app._observe_frame = real_observe
    ctx.ocr.run_ocr = lambda _img: {"富豪场": None, "入场费": None, "推荐本金": None, "匹配": None, "29,550,000 / 100K": None}
    app._observe_frame()

    rows = json.loads(stats_path.read_text(encoding="utf-8"))["recent"]
    assert len(rows) == 3
    assert rows[2]["net_delta"] == -250_000 and rows[2]["dividend"] is False
    assert rows[1]["won"] is True and rows[1]["net_delta"] == -600_000 and rows[1]["dividend"] is False
    assert rows[0]["won"] is False and rows[0]["net_delta"] == 400_000 and rows[0]["dividend"] is True
    assert app.session_dividend_matches == 1


# ---------------------------------------------------------------------------
# 5. End-of-Task 3x Duplicate Push Dedup
# ---------------------------------------------------------------------------


def test_end_of_task_notification_fires_strictly_once(monkeypatch) -> None:
    assert afk_const.NEED_NOTIFY is False

    app, ctx, _ = _make_app(
        monkeypatch,
        enable_predictor_bridge=False,
        arena="tycoon",
        profit_notify_interval=1,
        target_matches=1,
    )
    assert getattr(type(app).finish_all, "_node_notify_kwargs", None) is None

    pushed: list[str] = []

    class _FakePush:
        push_config = SimpleNamespace(send_image=False)

        def push_async(self, *, title: str, content: str, image=None) -> None:
            pushed.append(content)

    ctx.notify_config = SimpleNamespace(enable_notify=True, title="战报")
    ctx.push_service = _FakePush()
    app._settlement_dwell_sec = 0.0
    app._click_ocr_or_area = lambda *_a, **_kw: True

    st = SettlementSnapshot(
        won=True,
        dividend_triggered=False,
        actual_value=8_500_000,
        winner_cost=7_800_000,
        net_delta=600_000,
        value_verified=True,
    )
    app._observe_frame = lambda request_decision=False: FrameObservation(phase="SETTLEMENT", round_num=4, settlement=st)
    app.settlement_and_return()
    assert pushed == []  # target reached -> interval push suppressed

    # Even if finish_all() is called 3 times on exit/retry, summary push MUST fire strictly ONCE!
    app.finish_all()
    app.finish_all()
    app.finish_all()
    assert len(pushed) == 1
    assert "获拍者：我方 | 花费：780.0万 | 获拍者盈亏：+70.0万 | 评价：漂亮拿下（大赚）" in pushed[0]


# ---------------------------------------------------------------------------
# 6. format_profit_report All 8 Qualitative Evaluation Tiers + 待核对
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("won", "actual_value", "winner_cost", "expected_winner", "expected_pnl_str", "expected_label"),
    [
        # 我方获拍 4 档（富豪场精确阈值：>=+50w, >0, <=0, <=-30w）
        (True, 8_500_000, 8_000_000, "我方", "+50.0万", "漂亮拿下（大赚）"),
        (True, 8_200_000, 8_000_000, "我方", "+20.0万", "稳健成交"),
        (True, 7_800_000, 8_000_000, "我方", "-20.0万", "小幅买贵"),
        (True, 7_700_000, 8_000_000, "我方", "-30.0万", "买贵亏多了（需复盘高估）"),
        # 对手获拍 4 档（富豪场精确阈值：<=-100w, <0, >=+150w, >=0）
        (False, 7_000_000, 8_000_000, "对手", "-100.0万", "避坑成功（对手接盘大亏）"),
        (False, 7_500_000, 8_000_000, "对手", "-50.0万", "成功止损"),
        (False, 9_500_000, 8_000_000, "对手", "+150.0万", "踏空可惜（让对手大赚）"),
        (False, 8_400_000, 8_000_000, "对手", "+40.0万", "正常让拍"),
    ],
)
def test_format_profit_report_all_8_fuhao_evaluation_tiers(
    monkeypatch,
    won: bool,
    actual_value: int,
    winner_cost: int,
    expected_winner: str,
    expected_pnl_str: str,
    expected_label: str,
) -> None:
    app, _ctx, _ = _make_app(monkeypatch, enable_predictor_bridge=False, arena="tycoon")
    st = SettlementSnapshot(
        won=won,
        dividend_triggered=(not won and actual_value < winner_cost),
        actual_value=actual_value,
        winner_cost=winner_cost,
        net_delta=(actual_value - winner_cost - 100_000) if won else -100_000,
        value_verified=True,
    )
    report = app._format_profit_report(last_settlement=st)
    expected_line = (
        f"获拍者：{expected_winner} | 花费：800.0万 | "
        f"获拍者盈亏：{expected_pnl_str} | 评价：{expected_label}"
    )
    assert expected_line in report


def test_format_profit_report_unverified_and_venue_scaled_thresholds(monkeypatch) -> None:
    # Unverified actual_value -> 待核对, NO misleading winner PnL or qualitative label
    app, _ctx, _ = _make_app(monkeypatch, enable_predictor_bridge=False, arena="tycoon")
    st_unverified = SettlementSnapshot(
        won=False,
        dividend_triggered=False,
        actual_value=3_200_000,
        winner_cost=8_000_000,
        net_delta=-100_000,
        value_verified=False,
    )
    report = app._format_profit_report(last_settlement=st_unverified)
    assert "本局实值：待核对" in report
    assert "获拍者：对手 | 花费：800.0万 | 获拍者盈亏：待核对 | 评价：待核对" in report
    assert "避坑成功" not in report

    # Venue scaling (upstart = 0.5x tycoon: big_win=+25w, big_loss=-15w, opp_big_loss=-50w, opp_big_win=+75w)
    assert evaluate_winner_pnl_label(won=True, winner_pnl=250_000, arena="upstart") == "漂亮拿下（大赚）"
    assert evaluate_winner_pnl_label(won=True, winner_pnl=-150_000, arena="upstart") == "买贵亏多了（需复盘高估）"
    assert evaluate_winner_pnl_label(won=False, winner_pnl=-500_000, arena="upstart") == "避坑成功（对手接盘大亏）"
    assert evaluate_winner_pnl_label(won=False, winner_pnl=750_000, arena="upstart") == "踏空可惜（让对手大赚）"
