"""v1.0.11 实机回测修复单元测试：覆盖插件 4 项核心修复（桥接防误判离线、局内弹窗防误退、BG_VIRTUAL 锚定防漂移、买线索->提前竞拍顺序执行）。"""

from __future__ import annotations

import inspect
import json
import socket
import sys
import threading
import time
import types
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

PLUGIN_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_REPO))

from auction_afk.predictor_bridge import PredictorBridgeClient  # noqa: E402
from auction_afk.state_parser import (  # noqa: E402
    CommandType,
    FrameObservation,
    ShopClueCard,
    detect_phase_and_round,
    parse_shop_clue_cards_from_ocr,
    plan_next_instruction,
)


# ---------------------------------------------------------------------------
# Item 1: Bridge timeout / busy=True / 3-consecutive offline / cache reuse
# ---------------------------------------------------------------------------


def test_item1_request_decision_defaults_and_wait_ms() -> None:
    sig = inspect.signature(PredictorBridgeClient.request_decision)
    assert sig.parameters["timeout_sec"].default == pytest.approx(1.8)

    received_bodies: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            received_bodies.append(json.loads(self.rfile.read(length).decode("utf-8")))
            raw = json.dumps(
                {
                    "ok": True,
                    "busy": False,
                    "decision": {"ready": True, "phase": "CLUE_BUY", "round_num": 2},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_args) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        cli = PredictorBridgeClient(base_url=f"http://127.0.0.1:{server.server_address[1]}")
        dec = cli.request_decision({"phase": "CLUE_BUY", "round_num": 2})
        assert dec is not None and dec["ready"] is True
        assert cli.is_online is True
        assert cli.last_status == "ok"
        assert received_bodies and received_bodies[0]["wait_ms"] == 400
    finally:
        server.shutdown()


def test_item1_busy_and_timeout_never_offline_and_reuse_cache(monkeypatch) -> None:
    cli = PredictorBridgeClient(base_url="http://127.0.0.1:28791")
    cli.is_online = True
    cached_dec = {
        "ready": True,
        "phase": "CLUE_BUY",
        "round_num": 2,
        "clue_buy": {"action": "buy_slot", "slot": 1},
    }
    cli.apply_server_feedback({"ok": True, "decision": cached_dec})
    assert cli.last_decision == cached_dec

    # 1. HTTP 200 busy=True with not-ready decision -> stays online, reuses <=3.0s same-round cache
    class _FakeResp:
        def __init__(self, payload: dict) -> None:
            self._raw = json.dumps(payload).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            return None

    monkeypatch.setattr(
        "auction_afk.predictor_bridge.urllib.request.urlopen",
        lambda req, timeout=1.8: _FakeResp(
            {
                "ok": True,
                "busy": True,
                "decision": {"ready": False, "phase": "CLUE_BUY", "round_num": 2, "computing": True},
            }
        ),
    )
    reused = cli.request_decision({"phase": "CLUE_BUY", "round_num": 2})
    assert cli.is_online is True
    assert cli.last_busy is True
    assert cli.last_status == "busy"
    assert cli.last_cache_reused is True
    assert reused is not None and reused["ready"] is True and reused["cached"] is True
    assert reused["clue_buy"]["slot"] == 1

    # 2. Single socket.timeout -> MUST NOT set is_online=False, reuses <=3.0s same-round cache
    def _raise_timeout(req, timeout=1.8):
        raise socket.timeout("timed out")

    monkeypatch.setattr("auction_afk.predictor_bridge.urllib.request.urlopen", _raise_timeout)
    reused_t = cli.request_decision({"phase": "CLUE_BUY", "round_num": 2})
    assert cli.is_online is True
    assert cli.last_busy is True
    assert cli.last_status == "timeout"
    assert cli.last_cache_reused is True
    assert reused_t is not None and reused_t["cached"] is True

    # 3. Different round/phase OR expired (>3.0s) cache -> does NOT reuse stale/mismatched cache
    assert cli.request_decision({"phase": "CLUE_BUY", "round_num": 3}) is None
    assert cli.is_online is True  # Still online on timeout!

    cli.last_decision_ts = time.monotonic() - 4.0
    assert cli.request_decision({"phase": "CLUE_BUY", "round_num": 2}) is None
    assert cli.is_online is True  # Still online on timeout!


def test_item1_three_consecutive_conn_refused_marks_offline_and_resets(monkeypatch) -> None:
    cli = PredictorBridgeClient(base_url="http://127.0.0.1:28792")
    cli.is_online = True

    def _raise_refused(req, timeout=1.8):
        raise urllib.error.URLError(ConnectionRefusedError(10061, "Connection refused"))

    monkeypatch.setattr("auction_afk.predictor_bridge.urllib.request.urlopen", _raise_refused)

    # 1st and 2nd failures: still online (transient)
    assert cli.request_decision({"phase": "FINAL_BID", "round_num": 4}) is None
    assert cli.is_online is True
    assert cli.last_status == "conn_error_transient"

    assert cli.request_decision({"phase": "FINAL_BID", "round_num": 4}) is None
    assert cli.is_online is True
    assert cli.last_status == "conn_error_transient"

    # A successful response resets the consecutive counter
    cli.apply_server_feedback({"ok": True})
    assert cli._consecutive_conn_failures == 0

    # Now 3 consecutive connection-refused failures -> marks offline
    for idx in range(2):
        assert cli.request_decision({"phase": "FINAL_BID", "round_num": 4}) is None
        assert cli.is_online is True, f"should stay online on failure #{idx + 1}"

    assert cli.request_decision({"phase": "FINAL_BID", "round_num": 4}) is None
    assert cli.is_online is False
    assert cli.last_status == "offline"


# ---------------------------------------------------------------------------
# Item 2: In-match popups, avatar misclick, early-rush banner & anti-misexit
# ---------------------------------------------------------------------------


def test_item2_in_match_popups_and_early_rush_banner_detection() -> None:
    # 1. 「当前已是最高出价」/「已达出价上限」弹窗
    assert detect_phase_and_round(["当前已是最高出价", "确定"]) == ("IN_MATCH_CONFIRM_POPUP", 0)
    assert detect_phase_and_round(["第2回合", "已达出价上限", "确定"]) == ("IN_MATCH_CONFIRM_POPUP", 2)

    inst_popup = plan_next_instruction(
        obs=FrameObservation(phase="IN_MATCH_CONFIRM_POPUP", round_num=2),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_popup.command == CommandType.DISMISS_IN_MATCH_POPUP
    assert inst_popup.target_text == "确定"

    # 2. 误点头像弹出「玩家详情」
    assert detect_phase_and_round(["玩家详情", "UID: 10023456", "更多操作"]) == (
        "PLAYER_DETAIL_POPUP",
        0,
    )
    assert detect_phase_and_round(["UID：99887766", "好友"]) == ("PLAYER_DETAIL_POPUP", 0)

    inst_detail = plan_next_instruction(
        obs=FrameObservation(phase="PLAYER_DETAIL_POPUP", round_num=2),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_detail.command == CommandType.DISMISS_PLAYER_DETAIL

    # 3. 提前抢拍金色横幅（绝不归类为 UNKNOWN，也不误归类为 FINAL_BID）
    assert detect_phase_and_round(["抢拍者", "即将进入最终拍卖"]) == ("EARLY_RUSH_BANNER", 0)
    assert detect_phase_and_round(["第2回合", "即将进入终拍"]) == ("EARLY_RUSH_BANNER", 2)

    inst_banner = plan_next_instruction(
        obs=FrameObservation(phase="EARLY_RUSH_BANNER", round_num=2),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_banner.command == CommandType.WAIT

    # 4. 提前竞拍二次确认弹窗
    assert detect_phase_and_round(["第2回合", "消耗竞拍硬币触发提前竞拍", "取消", "确认"]) == (
        "EARLY_RUSH_CONFIRM_MODAL",
        2,
    )
    inst_confirm_rush = plan_next_instruction(
        obs=FrameObservation(phase="EARLY_RUSH_CONFIRM_MODAL", round_num=2),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_confirm_rush.command == CommandType.CONFIRM_EARLY_AUCTION


def test_item2_in_match_anti_misexit_guard_behavior(monkeypatch) -> None:
    """直接驱动 AuctionAfkApp.detect_screen 校验：局内 unknown_streak 2..14 严禁跳转去进入大厅，达到 15 且无局内锚点才允许恢复。"""
    # 构造最小 one_dragon / zzz_od 桩模块以离线实例化 AuctionAfkApp
    class _Point:
        def __init__(self, x: int, y: int) -> None:
            self.x, self.y = x, y

    class _Res:
        def __init__(self, kind: str, status: str = "") -> None:
            self.kind = kind
            self.status = status

    class _BaseApp:
        def __init__(self, ctx, **_kw) -> None:
            self.ctx = ctx
            self.last_screenshot = None

        def round_wait(self, status: str = "", wait: float = 1.0):
            return _Res("wait", status)

        def round_success(self, status: str = "", wait: float = 0.0):
            return _Res("success", status)

        def round_fail(self, status: str = ""):
            return _Res("fail", status)

    def _identity_dec(*_a, **_kw):
        return lambda fn: fn

    stub_mods: dict[str, types.ModuleType] = {}
    for mod_name in (
        "one_dragon",
        "one_dragon.base",
        "one_dragon.base.config",
        "one_dragon.base.config.config_item",
        "one_dragon.base.geometry",
        "one_dragon.base.geometry.point",
        "one_dragon.base.operation",
        "one_dragon.base.operation.application",
        "one_dragon.base.operation.application.application_config",
        "one_dragon.base.operation.operation_edge",
        "one_dragon.base.operation.operation_node",
        "one_dragon.base.operation.operation_notify",
        "one_dragon.base.operation.operation_round_result",
        "one_dragon.utils",
        "one_dragon.utils.log_utils",
        "zzz_od",
        "zzz_od.application",
        "zzz_od.application.zzz_application",
        "zzz_od.operation",
        "zzz_od.operation.back_to_normal_world",
    ):
        stub_mods[mod_name] = types.ModuleType(mod_name)

    stub_mods["one_dragon.base.config.config_item"].ConfigItem = lambda label, val: SimpleNamespace(label=label, value=val)
    stub_mods["one_dragon.base.geometry.point"].Point = _Point
    stub_mods["one_dragon.base.operation.application.application_config"].ApplicationConfig = object
    stub_mods["one_dragon.base.operation.operation_edge"].node_from = _identity_dec
    stub_mods["one_dragon.base.operation.operation_node"].operation_node = _identity_dec
    stub_mods["one_dragon.base.operation.operation_notify"].NotifyTiming = SimpleNamespace(CURRENT_DONE="done")
    stub_mods["one_dragon.base.operation.operation_notify"].node_notify = _identity_dec
    stub_mods["one_dragon.base.operation.operation_round_result"].OperationRoundResult = _Res
    stub_mods["one_dragon.utils.log_utils"].log = SimpleNamespace(
        info=lambda *a, **k: None, warning=lambda *a, **k: None, error=lambda *a, **k: None
    )
    stub_mods["zzz_od.application.zzz_application"].ZApplication = _BaseApp
    stub_mods["zzz_od.operation.back_to_normal_world"].BackToNormalWorld = object

    for k, v in stub_mods.items():
        monkeypatch.setitem(sys.modules, k, v)
    sys.modules.pop("auction_afk.config", None)
    sys.modules.pop("auction_afk.input_helper", None)
    sys.modules.pop("auction_afk.app", None)

    import numpy as np
    from auction_afk.app import AuctionAfkApp

    cfg = SimpleNamespace(
        predictor_url="http://127.0.0.1:28799",
        enable_predictor_bridge=False,
        strategy="predictor_smart_play",
        effective_arena="upstart",
        preferred_agent="yeshunguang",
        target_matches=0,
        predictor_risk_profile="balanced",
        enable_bg_virtual_click=True,
        auto_enter_from_world=True,
        base_bid_cap=0,
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        enable_clue_buy_ai=True,
        enable_clue_auction_ai=True,
        max_clue_buy_cost=0,
        max_clue_auction_cost=0,
        max_final_bid_cap=0,
        predictor_dir="",
        enable_auto_start_predictor=False,
    )
    fake_ctx = SimpleNamespace(controller=SimpleNamespace(background_mode=False))
    app = AuctionAfkApp(fake_ctx, cfg)
    app._started_logged = True
    app.last_screenshot = np.full((1080, 1920, 3), 80, dtype=np.uint8)
    app.in_match = True
    app._active_round = 2
    app.check_and_update_current_screen = lambda: ""

    # 1. 有局内锚点时，连续 UNKNOWN 绝不累计、绝不跳转去进入大厅
    app._observe_frame = lambda request_decision=False: (
        setattr(app, "_last_full_texts", ["第2回合", "参考估值"]) or FrameObservation(phase="UNKNOWN", round_num=0)
    )
    for _ in range(5):
        r = app.detect_screen()
        assert r.kind == "wait"
        assert app.unknown_streak == 0

    # 2. 无局内锚点时，前 14 次 UNKNOWN 均保持局内等待（绝不在 unknown_streak>=2 时按 ESC）
    app._observe_frame = lambda request_decision=False: (
        setattr(app, "_last_full_texts", []) or FrameObservation(phase="UNKNOWN", round_num=0)
    )
    for step in range(1, 15):
        r = app.detect_screen()
        assert r.kind == "wait", f"unexpected exit at unknown_streak={step}"
        assert app.unknown_streak == step

    # 3. 第 15 次连续无锚点 UNKNOWN 才允许转入「去进入大厅」恢复
    r15 = app.detect_screen()
    assert r15.kind == "success" and r15.status == "去进入大厅"
    assert app.in_match is False


def test_item2_in_match_anti_misexit_guard_in_app_source() -> None:
    app_src = (PLUGIN_REPO / "auction_afk" / "app.py").read_text(encoding="utf-8")
    assert "self.in_match" in app_src
    assert "self.unknown_streak < 15" in app_src
    assert "_has_in_match_anchors" in app_src
    assert "_handle_in_match_overlay" in app_src
    assert "预测器计算繁忙，复用缓存/等待" in app_src
    assert '"wait_ms": 400 if request_decision else None' in app_src


# ---------------------------------------------------------------------------
# Item 3: BG_VIRTUAL dual SetCursorPos re-anchoring, DPI verify & duplicate bid
# ---------------------------------------------------------------------------


def test_item3_bg_virtual_reanchors_cursor_before_down_and_up_and_fixes_dpi(monkeypatch) -> None:
    # Stub minimal one_dragon modules so input_helper can be imported offline
    fake_point_mod = types.ModuleType("one_dragon.base.geometry.point")

    class _Point:
        def __init__(self, x: int, y: int) -> None:
            self.x = x
            self.y = y

    fake_point_mod.Point = _Point

    fake_log_mod = types.ModuleType("one_dragon.utils.log_utils")
    fake_log_mod.log = SimpleNamespace(
        info=lambda *a, **kw: None,
        warning=lambda *a, **kw: None,
        error=lambda *a, **kw: None,
    )

    for name, mod in [
        ("one_dragon", types.ModuleType("one_dragon")),
        ("one_dragon.base", types.ModuleType("one_dragon.base")),
        ("one_dragon.base.geometry", types.ModuleType("one_dragon.base.geometry")),
        ("one_dragon.base.geometry.point", fake_point_mod),
        ("one_dragon.utils", types.ModuleType("one_dragon.utils")),
        ("one_dragon.utils.log_utils", fake_log_mod),
    ]:
        monkeypatch.setitem(sys.modules, name, mod)

    sys.modules.pop("auction_afk.input_helper", None)
    import auction_afk.input_helper as ih

    events: list[tuple] = []
    fake_win32con = SimpleNamespace(
        WM_MOUSEMOVE=0x0200,
        WM_ACTIVATE=0x0006,
        WA_ACTIVE=1,
        WM_LBUTTONDOWN=0x0201,
        MK_LBUTTON=0x0001,
        WM_LBUTTONUP=0x0202,
    )
    fake_win32api = SimpleNamespace(
        GetCursorPos=lambda: (50, 50),
        SetCursorPos=lambda pos: events.append(("SetCursorPos", pos)),
    )
    fake_win32gui = SimpleNamespace(
        GetClientRect=lambda hwnd: (0, 0, 1280, 720),
        ClientToScreen=lambda hwnd, pt: (pt[0] + 100, pt[1] + 200),
        SendMessage=lambda hwnd, msg, w, l: events.append(("SendMessage", msg)),
        PostMessage=lambda hwnd, msg, w, l: events.append(("PostMessage", msg, l)),
    )

    monkeypatch.setattr(ih, "_WIN32_AVAILABLE", True)
    monkeypatch.setattr(ih, "win32con", fake_win32con, raising=False)
    monkeypatch.setattr(ih, "win32api", fake_win32api, raising=False)
    monkeypatch.setattr(ih, "win32gui", fake_win32gui, raising=False)
    monkeypatch.setattr(ih.time, "sleep", lambda _: None)

    # Deliberately supply a DPI-drifted scaled point (1680, 415) for a 1280x720 client rect
    fake_ctx = SimpleNamespace(
        controller=SimpleNamespace(
            game_win=SimpleNamespace(
                get_hwnd=lambda: 12345,
                get_scaled_game_pos=lambda p: _Point(1680, 415),
            )
        )
    )
    ok = ih._post_virtual_click(fake_ctx, _Point(1680, 415), press_time=0.20, target_label="slot1")
    assert ok is True

    # Expected corrected 1280x720 client pos: (1120, 277) -> screen (1220, 477)
    expected_screen = (1220, 477)
    down_idx = next(i for i, e in enumerate(events) if e[0] == "PostMessage" and e[1] == fake_win32con.WM_LBUTTONDOWN)
    up_idx = next(i for i, e in enumerate(events) if e[0] == "PostMessage" and e[1] == fake_win32con.WM_LBUTTONUP)

    # SetCursorPos MUST be called right before WM_LBUTTONDOWN AND again right before WM_LBUTTONUP
    before_down = [e for e in events[:down_idx] if e[0] == "SetCursorPos"]
    between_down_and_up = [e for e in events[down_idx:up_idx] if e[0] == "SetCursorPos"]
    assert len(before_down) >= 2 and before_down[-1] == ("SetCursorPos", expected_screen)
    assert len(between_down_and_up) >= 1 and between_down_and_up[-1] == ("SetCursorPos", expected_screen)
    # Restored to old_pos at the end
    assert events[-1] == ("SetCursorPos", (50, 50))


def test_item3_ocr_leading_tokens_prevent_duplicate_auction_bid() -> None:
    ocr_map = {
        "所有Z级藏品总件数为?件": SimpleNamespace(results=[SimpleNamespace(center=SimpleNamespace(x=1500, y=300))]),
        "当前已是最高出价": SimpleNamespace(results=[SimpleNamespace(center=SimpleNamespace(x=1660, y=400))]),
    }
    cards = parse_shop_clue_cards_from_ocr(ocr_map, img_w=1920, img_h=1080)
    assert len(cards) == 1
    assert cards[0].slot == 1 and cards[0].is_leading is True

    inst = plan_next_instruction(
        obs=FrameObservation(
            phase="CLUE_AUCTION",
            round_num=2,
            countdown_sec=10,
            shop_clues=cards,
            predictor_decision={
                "ready": True,
                "committed": True,
                "clue_auction": {"action": "bid_slot", "slot": 1, "current_cost": 4_000},
            },
        ),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst.command == CommandType.WAIT


# ---------------------------------------------------------------------------
# Item 4: Sequential 买线索 -> 提前竞拍 in CLUE_BUY, CLUE_AUCTION, CLUE_WAIT
# ---------------------------------------------------------------------------


def test_item4_sequential_buy_clue_then_early_auction_in_clue_buy() -> None:
    card1 = ShopClueCard(slot=1, text="随机揭示1件藏品品质", cost=3_000)
    dec_both = {
        "ready": True,
        "committed": True,
        "clue_buy": {"action": "buy_slot", "slot": 1, "net_evsi": 25_000, "reason": "正EVSI"},
        "early_auction": {"action": "rush", "rush_cost": 50_000, "reason": "R2已锁定肥局，提前抢拍"},
    }

    # Step 1: Not bought yet in R2 -> MUST buy clue FIRST (never skip clue to rush!)
    inst_buy_first = plan_next_instruction(
        obs=FrameObservation(
            phase="CLUE_BUY",
            round_num=2,
            countdown_sec=15,
            shop_clues=(card1,),
            bought_clue_this_round=False,
            continue_btn_enabled=True,
            predictor_decision=dec_both,
        ),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_buy_first.command == CommandType.BUY_CLUE_SLOT
    assert inst_buy_first.slot == 1

    # Step 2: Bought clue, re-checked predictor still recommends rush -> TRIGGER_EARLY_AUCTION (not SKIP_CLUE_STAGE!)
    inst_rush_after_buy = plan_next_instruction(
        obs=FrameObservation(
            phase="CLUE_BUY",
            round_num=2,
            countdown_sec=12,
            shop_clues=(card1,),
            bought_clue_this_round=True,
            continue_btn_enabled=True,
            predictor_decision=dec_both,
        ),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
        enable_early_auction_rush=True,
    )
    assert inst_rush_after_buy.command == CommandType.TRIGGER_EARLY_AUCTION
    assert inst_rush_after_buy.target_area == "局内-提前竞拍按钮"

    # Step 2b: Bought clue, predictor re-evaluated to wait -> falls through to SKIP_CLUE_STAGE (继续)
    dec_wait_after = {
        **dec_both,
        "early_auction": {"action": "wait", "reason": "新线索显示盘面一般"},
    }
    inst_continue = plan_next_instruction(
        obs=FrameObservation(
            phase="CLUE_BUY",
            round_num=2,
            countdown_sec=12,
            bought_clue_this_round=True,
            continue_btn_enabled=True,
            predictor_decision=dec_wait_after,
        ),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_continue.command == CommandType.SKIP_CLUE_STAGE

    # R1 must NEVER trigger early auction
    inst_r1_no_rush = plan_next_instruction(
        obs=FrameObservation(
            phase="CLUE_BUY",
            round_num=1,
            countdown_sec=12,
            bought_clue_this_round=True,
            continue_btn_enabled=True,
            predictor_decision=dec_both,
        ),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_r1_no_rush.command == CommandType.SKIP_CLUE_STAGE


def test_item4_early_auction_in_clue_auction_and_clue_wait() -> None:
    # CLUE_AUCTION R2: bid first if not leading, then rush once leading/done
    dec_auc_and_rush = {
        "ready": True,
        "committed": True,
        "clue_auction": {"action": "bid_slot", "slot": 1, "current_cost": 3_000},
        "early_auction": {"action": "rush", "rush_cost": 50_000, "reason": "提前锁定终拍"},
    }
    inst_bid_first = plan_next_instruction(
        obs=FrameObservation(
            phase="CLUE_AUCTION",
            round_num=2,
            countdown_sec=10,
            shop_clues=(ShopClueCard(slot=1, text="线索1", cost=3_000, is_leading=False),),
            predictor_decision=dec_auc_and_rush,
        ),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_bid_first.command == CommandType.BID_CLUE_AUCTION

    # Once leading on slot 1 -> sequentially trigger early auction!
    inst_rush_after_lead = plan_next_instruction(
        obs=FrameObservation(
            phase="CLUE_AUCTION",
            round_num=2,
            countdown_sec=8,
            shop_clues=(ShopClueCard(slot=1, text="线索1", cost=3_000, is_leading=True),),
            predictor_decision=dec_auc_and_rush,
        ),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
        enable_early_auction_rush=True,
    )
    assert inst_rush_after_lead.command == CommandType.TRIGGER_EARLY_AUCTION

    # CLUE_WAIT R2 -> triggers early auction; once early_bid_triggered=True -> WAIT
    dec_wait_rush = {
        "ready": True,
        "committed": True,
        "early_auction": {"action": "rush", "rush_cost": 50_000, "reason": "R2公共线索后提前抢拍"},
    }
    inst_wait_rush = plan_next_instruction(
        obs=FrameObservation(
            phase="CLUE_WAIT",
            round_num=2,
            countdown_sec=10,
            early_bid_triggered=False,
            predictor_decision=dec_wait_rush,
        ),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
        enable_early_auction_rush=True,
    )
    assert inst_wait_rush.command == CommandType.TRIGGER_EARLY_AUCTION

    inst_wait_already_triggered = plan_next_instruction(
        obs=FrameObservation(
            phase="CLUE_WAIT",
            round_num=2,
            countdown_sec=10,
            early_bid_triggered=True,
            predictor_decision=dec_wait_rush,
        ),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_wait_already_triggered.command == CommandType.WAIT
