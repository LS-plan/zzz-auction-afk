"""v1.1.0 全链路升级回归测试。

覆盖全部 v1.1.0 交付项：
1. Issue #10: `ROOM_ERROR_POPUP`（房间出现问题 / 双端不一致）安全弹窗区点击、清匹配态重排、有限重试超限停机保护、绝不误点局内按钮、保留 `KICKED_RETURN_POPUP`；
2. Issue #1: `input_helper.smart_tap_key` 使用 `btn_press(key_name, press_time=0.08)`（兼容无 `press_time` / 无 `btn_press` mock controller、保留 KeyError 键盘/虚拟回退）及快捷手册/丽都城募退回核验；
3. Issue #2/#3: 区分「未启动 / 连接超时 / 尚未激活 / 版本不兼容」、首次全量引导含 Releases 链接与 1920×1080 窗口化要求（公开宣传/日志严禁提“90分钟免激活”）、后续限频防刷屏；
4. 皮肤星见雅防误识别为叶瞬光：技能徽章限定 ROI、区分「逐级揭示（雅）」与「品类揭示（叶瞬光）」、冲突/模糊返回未知、实际观测装备角色与配置期望角色解耦、未确认身份绝不强发叶瞬光技能触发态；
5. Codex §3.3 单一执行契约：不再用 `recommended_cap` 截断 `walk_away_bid`、严格校验 `action == "bid"` 与 `next_legal_bid <= target_bid <= min(W, hard_cap)`、点击前最高价变化重查预测器绝不追至放弃线、旧预测器兼容、`W=0` 停手与 `None` 不复活、`risk_profile` 透传、50% 回合无决策告警消费与限频；
6. 渐进式模块拆分（`nav_flow.py` / `settlement_accounting.py`）独立可测、原签名/re-export 与 OneDragon 状态节点名称零破坏；
7. 品牌更名（「千王之王 · 拍卖大亨挂机助手」）、16:9 `cover.webp`、版本号 `1.1.0` / `versionCode=17`、CI workflow。
"""

from __future__ import annotations

import ast
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

PLUGIN_REPO = Path(__file__).resolve().parent.parent
if str(PLUGIN_REPO) not in sys.path:
    sys.path.insert(0, str(PLUGIN_REPO))

from auction_afk import const, nav_flow, settlement_accounting
from auction_afk.const import (
    ROI_COUNTDOWN_1080,
    ROI_FINAL_TOP1_BID_1080,
)
from auction_afk.predictor_bridge import (
    ACTIVATION_HINT,
    BRIDGE_DIAG_INCOMPATIBLE_HINT,
    BRIDGE_DIAG_NOT_STARTED_HINT,
    BRIDGE_DIAG_TIMEOUT_HINT,
    PREDICTOR_RELEASES_URL,
    PredictorBridgeClient,
    check_predictor_compatibility,
)
from auction_afk.state_parser import (
    BoardQuickStats,
    CommandType,
    FinalBidSnapshot,
    FrameObservation,
    SettlementSnapshot,
    compute_dynamic_bid_cap,
    detect_in_match_p1_skill_badge,
    detect_lobby_equipped_agent,
    detect_lobby_equipped_agent_from_ocr_map,
    detect_phase_and_round,
    is_room_error_popup,
    normalize_risk_profile,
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
# 1. Issue #10: ROOM_ERROR_POPUP 检测、弹窗安全区点击、清匹配态重排与有限重试停机
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ocr_texts",
    [
        ["提示", "房间出现问题，请返回大厅", "返回"],
        ["提示", "双端不一致，即将退出当前房间", "确定"],
        ["房间状态", "出现问题", "双端", "不一致", "确认"],
        ["匹配成功", "房间出现问题", "返回"],
        ["新贵场", "匹配", "房间已解散", "确定"],
    ],
)
def test_issue10_room_error_popup_detection(ocr_texts: list[str]) -> None:
    assert is_room_error_popup(ocr_texts) is True
    assert detect_phase_and_round(ocr_texts) == ("ROOM_ERROR_POPUP", 0)


def test_issue10_room_error_never_triggers_in_match_or_without_button() -> None:
    # 无按钮正文不误触
    assert is_room_error_popup(["房间出现问题，请检查网络"]) is False
    assert detect_phase_and_round(["房间出现问题，请检查网络"]) == ("UNKNOWN", 0)

    # 活跃局内画面绝不误判为房间异常弹窗
    assert detect_phase_and_round(["第2回合", "线索购买", "房间出现问题", "确认"]) == ("CLUE_BUY", 2)
    assert detect_phase_and_round(["第4回合", "最终拍卖", "最低出价", "双端不一致", "返回"]) == ("FINAL_BID", 4)

    # 原有 KICKED_RETURN_POPUP 保持完好
    assert detect_phase_and_round(["您的账号已在其他设备登录", "返回"]) == ("KICKED_RETURN_POPUP", 0)

    inst = plan_next_instruction(
        obs=FrameObservation(phase="ROOM_ERROR_POPUP", round_num=0),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=0.0,
    )
    assert inst.command == CommandType.DISMISS_ROOM_ERROR_POPUP


def test_issue10_room_error_modal_only_click_requeue_and_retry_limit(monkeypatch) -> None:
    app, _ctx, records = _make_app(monkeypatch)
    import auction_afk.app as app_mod

    clicks: list[tuple[int, int, str]] = []
    monkeypatch.setattr(
        app_mod,
        "smart_click_point",
        lambda _ctx, pt, **kw: clicks.append((int(pt.x), int(pt.y), str(kw.get("target_label", "")))) or True,
    )

    # 护栏 1：存在局内锚点时绝不点击
    app._last_full_texts = ["第3回合", "参考估值", "房间出现问题", "确定"]
    app._last_ocr_map = {"确定": _mrl(960, 680)}
    assert app._handle_room_error_popup(FrameObservation(phase="ROOM_ERROR_POPUP")) is None
    assert clicks == []

    # 护栏 2：按钮位于弹窗安全区外（如左上返回 80,60 或右侧局内出价栏 1650,990）时绝不误点
    app._last_full_texts = ["房间出现问题", "双端不一致", "返回", "确认"]
    app._last_ocr_map = {
        "返回": _mrl(80, 60),
        "确认": _mrl(1650, 990),
    }
    res_no_btn = app._handle_room_error_popup(FrameObservation(phase="ROOM_ERROR_POPUP"))
    assert res_no_btn is not None and res_no_btn.kind == "wait"
    assert clicks == []

    # 正常弹窗区按钮：点击、清理匹配态并在 wait_match_and_ready 中退回大厅重排，连续超限后停机保护
    app._room_error_max_retries = 2
    app.saw_match_popup = True
    app.match_ready_clicked = True
    app.match_click_ts = 123.0
    app._last_ocr_map = {
        "房间出现问题": _mrl(960, 500),
        "返回": SimpleNamespace(
            max=SimpleNamespace(center=SimpleNamespace(x=90, y=60)),
            results=[
                SimpleNamespace(center=SimpleNamespace(x=90, y=60)),
                SimpleNamespace(center=SimpleNamespace(x=960, y=700)),
            ],
        ),
    }
    app._observe_frame = lambda request_decision=False: FrameObservation(phase="ROOM_ERROR_POPUP")

    r1 = app.wait_match_and_ready()
    assert r1.kind == "success" and r1.status == "退回大厅重排"
    assert app.room_error_retry_count == 1
    assert app.saw_match_popup is False and app.match_ready_clicked is False and app.match_click_ts == 0.0
    assert clicks == [(960, 700, "ocr:room_error:返回")]

    # 第 2 次允许恢复
    r2 = app.detect_screen()
    assert r2.kind == "wait"
    assert app.room_error_retry_count == 2

    # 第 3 次超限 -> fail-stop 停机保护，不再点击
    clicks.clear()
    r3 = app.wait_match_and_ready()
    assert r3.kind == "fail"
    assert "停机" in r3.status
    assert clicks == []
    assert any("房间异常" in w for w in records["warning"])


# ---------------------------------------------------------------------------
# 2. Issue #1: F2 防丢键 btn_press(press_time=0.08) 与兼容回退 + 丽都城募退回
# ---------------------------------------------------------------------------


def test_issue1_smart_tap_key_uses_btn_press_008_and_fallbacks(monkeypatch) -> None:
    _install_od_stubs(monkeypatch)
    import auction_afk.input_helper as ih

    monkeypatch.setattr(ih, "is_game_foreground", lambda _ctx: True)

    # 1) 标准控制器：调用 btn_press(key_name, press_time=0.08)
    calls: list[tuple[str, float | None]] = []

    class _CtrlWithPressTime:
        background_mode = False

        def btn_press(self, key: str, press_time: float = 0.0) -> None:
            calls.append((key, press_time))

    ctx1 = SimpleNamespace(controller=_CtrlWithPressTime())
    assert ih.smart_tap_key(ctx1, "f2") is True
    assert calls == [("f2", pytest.approx(0.08))]

    # 2) 无 press_time 参数的 mock controller：自动降级为 btn_press(key_name)
    calls_no_kw: list[str] = []

    class _CtrlPressOnly:
        background_mode = False

        def btn_press(self, key: str) -> None:
            calls_no_kw.append(key)

    ctx2 = SimpleNamespace(controller=_CtrlPressOnly())
    assert ih.smart_tap_key(ctx2, "f2") is True
    assert calls_no_kw == ["f2"]

    # 3) 仅实现旧 btn_tap 的 mock controller：平滑回退 btn_tap
    tap_calls: list[str] = []
    ctx3 = SimpleNamespace(
        controller=SimpleNamespace(background_mode=False, btn_tap=lambda k: tap_calls.append(k))
    )
    assert ih.smart_tap_key(ctx3, "f2") is True
    assert tap_calls == ["f2"]

    # 4) 前台手柄模式 btn_press 报 KeyError -> 回退 keyboard_controller.tap，再回退后台虚拟按键
    kb_calls: list[str] = []

    class _GamepadCtrl:
        background_mode = False
        keyboard_controller = SimpleNamespace(tap=lambda k: kb_calls.append(k))

        def btn_press(self, key: str, press_time: float = 0.0) -> None:
            raise KeyError(key)

    assert ih.smart_tap_key(SimpleNamespace(controller=_GamepadCtrl()), "f2") is True
    assert kb_calls == ["f2"]

    # 无 keyboard_controller 时回退 _post_virtual_key
    vk_calls: list[tuple[str, float]] = []
    monkeypatch.setattr(
        ih,
        "_post_virtual_key",
        lambda _ctx, key, press_time=0.08: vk_calls.append((key, press_time)) or True,
    )

    class _GamepadNoKb:
        background_mode = False
        keyboard_controller = None

        def btn_press(self, key: str, press_time: float = 0.0) -> None:
            raise KeyError(key)

    assert ih.smart_tap_key(SimpleNamespace(controller=_GamepadNoKb()), "f2") is True
    assert vk_calls == [("f2", pytest.approx(0.08))]


# ---------------------------------------------------------------------------
# 3. Issue #2/#3: 预测器四态诊断区分、Releases 引导、无“90分钟免激活”与限频防刷屏
# ---------------------------------------------------------------------------


def _start_mock_server(health_status: int, health_body: dict[str, Any], bridge_status: int = 200, bridge_body: dict[str, Any] | None = None):
    class _H(BaseHTTPRequestHandler):
        def _send(self, code: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):  # noqa: N802
            self._send(health_status, health_body)

        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(n)
            self._send(bridge_status, bridge_body or {"ok": True})

        def log_message(self, *_args) -> None:
            return

    srv = HTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_issue2_issue3_four_error_categories_guidance_rate_limit_and_no_90min_copy(monkeypatch) -> None:
    # 1) 检查公开文案与常量：包含 Releases、1920×1080、稳健/均衡/积极，且绝不提“90分钟免激活”
    readme_text = (PLUGIN_REPO / "README.md").read_text(encoding="utf-8")
    plugin_json_text = (PLUGIN_REPO / "auction_afk" / "plugin.json").read_text(encoding="utf-8")
    for text in (
        readme_text,
        plugin_json_text,
        ACTIVATION_HINT,
        BRIDGE_DIAG_NOT_STARTED_HINT,
        BRIDGE_DIAG_TIMEOUT_HINT,
        BRIDGE_DIAG_INCOMPATIBLE_HINT,
    ):
        assert "90分钟" not in text
        assert "90 分钟" not in text
    assert PREDICTOR_RELEASES_URL in readme_text
    assert "1920×1080" in readme_text
    assert "稳健" in readme_text and "均衡" in readme_text and "积极" in readme_text
    assert "未启动" in readme_text and "连接超时" in readme_text and "尚未激活" in readme_text and "版本不兼容" in readme_text

    # 2) 版本与契约兼容性校验（v1.1.1：智能联动要求 contract_version=="1.1.0" 与 algo_epoch==110）
    ok_cur, _ = check_predictor_compatibility(
        {"ok": True, "version": "1.1.0", "contract_version": "1.1.0", "algo_epoch": 110}
    )
    assert ok_cur is True
    ok_missing_contract, reason_missing = check_predictor_compatibility({"ok": True, "version": "1.1.0"})
    assert ok_missing_contract is False and "contract_version" in reason_missing
    ok_old, reason_old = check_predictor_compatibility(
        {"ok": True, "version": "0.9.5", "contract_version": "1.1.0", "algo_epoch": 110}
    )
    assert ok_old is False and "0.9.5" in reason_old
    ok_flag, _ = check_predictor_compatibility({"ok": True, "bridge_compatible": False})
    assert ok_flag is False

    # 3) HTTP 426 / 旧版健康响应标记为 version_incompatible
    srv = _start_mock_server(200, {"ok": True, "version": "0.9.0"}, 426, {"detail": "upgrade"})
    try:
        cli = PredictorBridgeClient(base_url=f"http://127.0.0.1:{srv.server_address[1]}")
        health = cli.check_health(timeout_sec=2.0)
        assert health is not None
        assert cli.version_incompatible is True
        assert cli.last_error_category == "version_incompatible"
        cat, msg = cli.get_diagnostic_guidance()
        assert cat == "version_incompatible"
        assert PREDICTOR_RELEASES_URL in msg
    finally:
        srv.shutdown()

    # 4) 首次全量引导 + 同类日志限频防刷屏
    app, _ctx, records = _make_app(monkeypatch, enable_predictor_bridge=True, strategy="predictor_smart_play")
    fake_t = {"now": 1000.0}
    monkeypatch.setattr("auction_afk.predictor_bridge.time.monotonic", lambda: fake_t["now"])

    assert app._emit_bridge_diagnostic("not_started") is True
    assert len(records["warning"]) == 1
    assert PREDICTOR_RELEASES_URL in records["warning"][0]
    assert "1920×1080" in records["warning"][0]

    # 5 秒后同类告警被限频抑制
    fake_t["now"] = 1005.0
    assert app._emit_bridge_diagnostic("not_started") is False
    assert len(records["warning"]) == 1

    # 另一类别（timeout）可立即输出首次全量引导
    assert app._emit_bridge_diagnostic("timeout") is True
    assert len(records["warning"]) == 2
    assert "超时" in records["warning"][1]

    # 65 秒后允许限频精简提醒
    fake_t["now"] = 1065.0
    assert app._emit_bridge_diagnostic("not_started") is True
    assert len(records["warning"]) == 3
    assert "限频提醒" in records["warning"][2]


# ---------------------------------------------------------------------------
# 4. 根治「皮肤星见雅误识别为叶瞬光」：ROI 隔离 + 冲突拒识 + 观测/期望解耦
# ---------------------------------------------------------------------------


def test_skin_miyabi_vs_yeshunguang_badge_roi_and_conflict_guard(monkeypatch) -> None:
    # 1) 纯文本冲突与互斥词防护
    assert detect_lobby_equipped_agent(["逐级揭示"]) == "miyabi"
    assert detect_lobby_equipped_agent(["品类揭示"]) == "yeshunguang"
    assert detect_lobby_equipped_agent(["逐级揭示", "品类揭示"]) is None
    assert detect_lobby_equipped_agent(["星见雅", "品类揭示"]) is None
    assert detect_lobby_equipped_agent(["叶瞬光", "逐级揭示"]) is None
    assert detect_lobby_equipped_agent(["揭示"]) is None

    # 2) 大厅 ROI 严格隔离：屏外出现「品类揭示」绝不覆盖右侧徽章 ROI 内的「逐级揭示」（皮肤雅）
    ocr_lobby_miyabi = {
        "品类揭示": _mrl(600, 300),  # 屏中干扰文本，不在右侧徽章 ROI (1630..1910, 680..945) 内
        "逐级揭示": _mrl(1780, 745),  # 右侧头像上方技能徽章 ROI 内
    }
    assert detect_lobby_equipped_agent_from_ocr_map(ocr_lobby_miyabi, img_w=1920, img_h=1080) == "miyabi"

    # 仅有屏外「品类揭示」、徽章 ROI 为空 -> 返回 None（绝不误认为叶瞬光）
    ocr_lobby_outside_only = {"品类揭示": _mrl(500, 260), "匹配": _mrl(1720, 1025)}
    assert detect_lobby_equipped_agent_from_ocr_map(ocr_lobby_outside_only, img_w=1920, img_h=1080) is None

    # 3) 局内 1P 徽章 ROI 严格隔离（不接受全屏回退）
    ocr_in_match_noise = {"品类揭示": _mrl(960, 150), "第1回合": _mrl(960, 80)}
    assert detect_in_match_p1_skill_badge(ocr_in_match_noise, img_w=1920, img_h=1080) is None
    ocr_in_match_miyabi = {"逐级揭示": _mrl(150, 220), "品类揭示": _mrl(960, 150)}
    assert detect_in_match_p1_skill_badge(ocr_in_match_miyabi, img_w=1920, img_h=1080) == "miyabi"

    # 4) app.py 实际观测装备角色与用户配置期望角色解耦：
    #    用户配置 preferred_agent="yeshunguang"，但身份未确认或实际装备为皮肤雅(miyabi)时，
    #    发给预测器的 agent_id 绝不伪造 yeshunguang，skill_triggered 严格为 False！
    app, ctx, _ = _make_app(
        monkeypatch,
        strategy="predictor_smart_play",
        preferred_agent="yeshunguang",
        enable_predictor_bridge=True,
    )
    sent_payloads: list[dict[str, Any]] = []
    app._bridge.request_decision = lambda payload, screen_rgb=None: sent_payloads.append(dict(payload)) or {
        "ready": True,
        "committed": True,
        "clue_buy": {"action": "skip"},
    }
    app._bridge.push_async = lambda payload, screen_rgb=None, force=False: sent_payloads.append(dict(payload))

    # Case A: 未经大厅确认身份，直接进入局内且画面中出现干扰词「品类揭示」（不在 1P 徽章 ROI）
    ctx.ocr.run_ocr = lambda _img: {
        "第1回合": _mrl(960, 80),
        "线索购买": _mrl(960, 140),
        "品类揭示": _mrl(1000, 500),  # 屏中非 1P 徽章区
    }
    obs_unconfirmed = app._observe_frame_full(request_decision=True)
    assert obs_unconfirmed.skill_triggered is False
    assert sent_payloads[-1]["agent_id"] is None
    assert sent_payloads[-1]["skill_triggered"] is False

    # Case B: 大厅右侧徽章 ROI 观测到皮肤雅（逐级揭示），即使配置仍是 preferred_agent="yeshunguang"
    ctx.ocr.run_ocr = lambda _img: {
        "新贵场": _mrl(950, 720),
        "匹配": _mrl(1720, 1025),
        "逐级揭示": _mrl(1780, 750),
    }
    obs_lobby = app._observe_frame_full(request_decision=False)
    assert obs_lobby.lobby_equipped_agent == "miyabi"
    assert app.observed_equipped_agent == "miyabi"
    assert app._desired_agent_id() == "yeshunguang"
    assert app._confirmed_agent_id() == "miyabi"

    # 进入局内后：发给预测器的是 miyabi，skill_triggered 严格为 False
    ctx.ocr.run_ocr = lambda _img: {
        "第1回合": _mrl(960, 80),
        "线索购买": _mrl(960, 140),
    }
    obs_in_match = app._observe_frame_full(request_decision=True)
    assert obs_in_match.skill_triggered is False
    assert sent_payloads[-1]["agent_id"] == "miyabi"
    assert sent_payloads[-1]["skill_triggered"] is False

    # Case C: 明确在大厅徽章 ROI 观测到叶瞬光（品类揭示）且无雅冲突 -> 允许发送 yeshunguang + skill_triggered=True
    ctx.ocr.run_ocr = lambda _img: {
        "新贵场": _mrl(950, 720),
        "匹配": _mrl(1720, 1025),
        "品类揭示": _mrl(1780, 750),
    }
    app._observe_frame_full(request_decision=False)
    assert app._confirmed_agent_id() == "yeshunguang"

    ctx.ocr.run_ocr = lambda _img: {
        "第1回合": _mrl(960, 80),
        "线索购买": _mrl(960, 140),
    }
    obs_ysg = app._observe_frame_full(request_decision=True)
    assert obs_ysg.skill_triggered is True
    assert sent_payloads[-1]["agent_id"] == "yeshunguang"
    assert sent_payloads[-1]["skill_triggered"] is True


# ---------------------------------------------------------------------------
# 5. Codex §3.3 单一执行契约 + W=0 停手锁定 + risk_profile + 50% 告警
# ---------------------------------------------------------------------------


def test_codex_33_single_execution_contract_no_recommended_cap_clamp(monkeypatch) -> None:
    board = BoardQuickStats()

    # 1) recommended_cap 仅为展示字段，不再截断 walk_away_bid（解除双重 0.80x 压顶）
    dec_v110 = {
        "ready": True,
        "committed": True,
        "trade_allowed": True,
        "final_bid": {
            "action": "bid",
            "recommended_button": "min_bid",
            "walk_away_bid": 5_600_000,
            "effective_walk_away_bid": 5_600_000,
            "recommended_cap": 4_100_000,  # 低于 target_bid 与 W，绝不能截断！
            "target_bid": 4_600_000,
            "remaining_bid_slots": 4,
        },
    }
    cap, _ = compute_dynamic_bid_cap(
        strategy="predictor_smart_play",
        arena_key="tycoon",
        base_cap=0,
        ref_min=2_000_000,
        board_stats=board,
        enable_ref_floor_boost=True,
        predictor_decision=dec_v110,
    )
    assert cap == 5_600_000

    # 2) next_legal_bid (4.6M) <= target_bid (4.6M) <= W (5.6M) -> 允许出价
    obs_ok = FrameObservation(
        phase="FINAL_BID",
        round_num=4,
        countdown_sec=4,
        final_bid=FinalBidSnapshot(4_100_000, 0, False, 4),
        predictor_decision=dec_v110,
    )
    inst_ok = plan_next_instruction(
        obs=obs_ok,
        strategy="predictor_smart_play",
        arena_key="tycoon",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_ok.command == CommandType.SUBMIT_MIN_BID
    assert inst_ok.dynamic_bid_cap == 5_600_000
    assert inst_ok.target_bid == 4_600_000

    # _build_bid_intent 同样不再用 recommended_cap (4.1M) 截断 target_bid (4.6M) / W (5.6M)
    app, _ctx, _ = _make_app(monkeypatch, strategy="predictor_smart_play", arena="tycoon")
    intent = app._build_bid_intent(obs_ok, inst_ok)
    assert intent.intended_bid == 4_600_000
    assert intent.target_bid == 4_600_000
    assert intent.strict_target_auth is True
    assert intent.max_allowed_bid == 4_600_000  # min(W=5.6M, target_bid=4.6M)，不被 rec_cap=4.1M 压死！

    # 3) next_legal_bid (5.1M) > target_bid (4.6M)，即使仍 <= W (5.6M)，绝不自行追至放弃线！
    obs_over_target = FrameObservation(
        phase="FINAL_BID",
        round_num=4,
        countdown_sec=4,
        final_bid=FinalBidSnapshot(4_600_000, 0, False, 4),
        predictor_decision=dec_v110,
    )
    inst_stop = plan_next_instruction(
        obs=obs_over_target,
        strategy="predictor_smart_play",
        arena_key="tycoon",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_stop.command == CommandType.HOLD_OR_EAT_DIVIDEND
    assert "绝不自行追至放弃线" in inst_stop.reason

    # 4) 用户硬封顶 max_final_bid_cap=4.5M < target_bid=4.6M -> 拦截不出价
    inst_hard_cap = plan_next_instruction(
        obs=obs_ok,
        strategy="predictor_smart_play",
        arena_key="tycoon",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
        max_final_bid_cap=4_500_000,
    )
    assert inst_hard_cap.command == CommandType.HOLD_OR_EAT_DIVIDEND

    # 5) 旧预测器兼容（无 target_bid、仅有 recommended_cap）仍可正常出价
    dec_legacy = {
        "ready": True,
        "committed": True,
        "final_bid": {
            "recommended_cap": 2_000_000,
        },
    }
    inst_legacy = plan_next_instruction(
        obs=FrameObservation(
            phase="FINAL_BID",
            round_num=4,
            countdown_sec=4,
            final_bid=FinalBidSnapshot(1_250_000, 0, False, 4),
            predictor_decision=dec_legacy,
        ),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_legacy.command == CommandType.SUBMIT_MIN_BID
    assert inst_legacy.target_bid == 0


def test_codex_33_price_change_before_click_clears_cache_and_sticky_stop_blocks_none_revival(
    monkeypatch,
) -> None:
    app, _ctx, _ = _make_app(
        monkeypatch,
        strategy="predictor_smart_play",
        arena="tycoon",
        enable_predictor_bridge=True,
    )
    clicks: list[tuple[str, ...]] = []
    app._click_ocr_or_area = lambda kws, *_a, **_kw: clicks.append(tuple(kws)) or True

    # 1) 点击前当前价变动：中止出价并清空预测器缓存强制重查（绝不追至 W）
    app._bridge.last_decision = {"ready": True}
    app._bridge.last_decision_ts = time.monotonic()
    obs_bid = FrameObservation(
        phase="FINAL_BID",
        round_num=4,
        countdown_sec=3,
        final_bid=FinalBidSnapshot(3_100_000, 0, False, 5),
        predictor_decision={
            "ready": True,
            "committed": True,
            "trade_allowed": True,
            "final_bid": {
                "action": "bid",
                "recommended_button": "min_bid",
                "walk_away_bid": 5_600_000,
                "effective_walk_away_bid": 5_600_000,
                "target_bid": 3_600_000,
                "remaining_bid_slots": 5,
            },
        },
    )
    app._observe_frame = lambda request_decision=False: obs_bid
    app._ocr_roi = lambda _rect=None, **_kw: (["最低出价", "确认出价", "可出价次数: 5"], {})
    # 复核时发现对手刚把最高价抬到了 3,600,000（仍在 W=5.6M 内，但已偏离原始价！）
    app._ocr_single_line = lambda r: (
        "2" if r == ROI_COUNTDOWN_1080 else ("3,600,000" if r == ROI_FINAL_TOP1_BID_1080 else "4,100,000")
    )
    res_jump = app.final_bid_decision()
    assert res_jump.kind == "wait"
    assert "重查预测器" in res_jump.status
    assert clicks == []
    assert app._bridge.last_decision is None

    # 2) W=0 明确停手后，下一帧收到 None（或缺失 W）绝不能借助 ref_min 复活出价！
    app._decision_gate.reset()
    obs_stop_zero = FrameObservation(
        phase="FINAL_BID",
        round_num=4,
        countdown_sec=4,
        ref_min=3_000_000,
        final_bid=FinalBidSnapshot(600_000, 0, False, 5),
        predictor_decision={
            "ready": True,
            "committed": True,
            "trade_allowed": True,
            "final_bid": {
                "action": "stop",
                "walk_away_bid": 0,
                "effective_walk_away_bid": 0,
                "target_bid": 0,
                "stop_reason": "W=0 停手",
            },
        },
    )
    app._observe_frame = lambda request_decision=False: obs_stop_zero
    app.final_bid_decision()
    assert app._final_bid_stop_locked is True
    assert clicks == []

    # 下一帧预测器返回 None（例如超时/离线），且 ref_min=3M > next_bid=1.1M -> 依然停手，绝不复活！
    obs_none_after_stop = FrameObservation(
        phase="FINAL_BID",
        round_num=4,
        countdown_sec=3,
        ref_min=3_000_000,
        final_bid=FinalBidSnapshot(600_000, 0, False, 5),
        predictor_decision=None,
    )
    app._observe_frame = lambda request_decision=False: obs_none_after_stop
    res_still_stop = app.final_bid_decision()
    assert res_still_stop.status == "终局观望等待结算"
    assert clicks == []


def test_risk_profile_passthrough_and_50pct_predictor_alert_rate_limit(monkeypatch) -> None:
    assert normalize_risk_profile("conservative") == "conservative"
    assert normalize_risk_profile("balanced") == "balanced"
    assert normalize_risk_profile("aggressive") == "aggressive"
    assert normalize_risk_profile("invalid_val") == "balanced"

    for profile in ("conservative", "balanced", "aggressive"):
        app, _ctx, records = _make_app(
            monkeypatch,
            strategy="predictor_smart_play",
            enable_predictor_bridge=True,
            predictor_risk_profile=profile,
        )
        sent: list[dict[str, Any]] = []

        def _fake_req(payload, screen_rgb=None, _sent=sent, _app=app):
            _sent.append(dict(payload))
            _app._bridge.apply_server_feedback(
                {
                    "ok": True,
                    "no_decision_alert": {
                        "active": True,
                        "message": "第2轮 CLUE_BUY 剩余时间不足50%，尚未算出建议，请准备手动操作",
                    },
                    "decision": {"ready": True, "committed": True, "clue_buy": {"action": "skip"}},
                }
            )
            return {"ready": True, "committed": True, "clue_buy": {"action": "skip"}}

        app._bridge.request_decision = _fake_req
        app._dispatch_bridge_for_in_match(
            phase="CLUE_BUY",
            round_num=2,
            countdown_sec=14,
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
        assert sent[-1]["risk_profile"] == profile
        # 50% 无决策告警被消费并输出告警日志，同回合短时间重复调用被限频防刷屏
        alert_logs = [w for w in records["warning"] if "[50%无决策告警]" in w]
        assert len(alert_logs) == 1
        app._consume_predictor_timeout_alert("CLUE_BUY", 2)
        assert len([w for w in records["warning"] if "[50%无决策告警]" in w]) == 1


# ---------------------------------------------------------------------------
# 6. 渐进式模块拆分验证 + OneDragon 节点名零变更
# ---------------------------------------------------------------------------


def test_extracted_modules_and_onedragon_node_names_intact(monkeypatch) -> None:
    # 1) settlement_accounting 独立函数可直接调用
    assert settlement_accounting.format_wan(2_697_000) == "269.7万"
    assert settlement_accounting.format_wan(-153_000, signed=True) == "-15.3万"
    assert settlement_accounting.format_millions(4_450_000) == "4.45M"
    assert nav_flow.ROOM_ERROR_MAX_RETRIES == 3

    # 2) app.py 保留全部 re-export 与方法委托
    app, _ctx, _ = _make_app(monkeypatch)
    import auction_afk.app as app_mod

    assert app_mod._format_wan is settlement_accounting.format_wan
    assert app_mod._format_millions is settlement_accounting.format_millions
    assert app_mod.SETTLEMENT_FULL_BOARD_DWELL_SEC == settlement_accounting.SETTLEMENT_FULL_BOARD_DWELL_SEC
    assert app_mod.ROOM_ERROR_MAX_RETRIES == nav_flow.ROOM_ERROR_MAX_RETRIES

    # 3) 校验 OneDragon @operation_node 节点名称 100% 未被修改
    tree = ast.parse((PLUGIN_REPO / "auction_afk" / "app.py").read_text(encoding="utf-8"))
    node_names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            for dec in node.decorator_list:
                if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Name) and dec.func.id == "operation_node":
                    for kw in dec.keywords:
                        if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                            node_names.append(str(kw.value.value))
    expected_nodes = [
        "检测当前画面",
        "进入拍卖大厅",
        "大厅选场匹配",
        "选择代理人",
        "等待匹配准备",
        "线索购买决策",
        "公共线索等待",
        "线索抢拍决策",
        "终局跟拍决策",
        "结算归档返回",
        "战利品选物",
        "任务完成",
    ]
    assert node_names == expected_nodes

    # 4) 验证通过 settlement_accounting 委托对账正常
    st = SettlementSnapshot(
        won=True, dividend_triggered=False, actual_value=3_000_000, winner_cost=2_500_000, net_delta=500_000
    )
    report = app._format_profit_report(last_settlement=st)
    assert "300.0万" in report and "+50.0万" in report


# ---------------------------------------------------------------------------
# 7. 品牌更名、16:9 封面、版本号与 CI 补全校验
# ---------------------------------------------------------------------------


def test_v110_branding_cover_manifest_and_ci() -> None:
    meta = json.loads((PLUGIN_REPO / "auction_afk" / "plugin.json").read_text(encoding="utf-8"))
    assert meta["id"] == "auction_afk"
    assert const.APP_ID == "auction_afk"
    assert meta["name"] == "千王之王 · 拍卖大亨挂机助手"
    assert const.APP_NAME == "千王之王 · 拍卖大亨挂机助手"
    assert meta["cover"] == "cover.webp"
    assert meta["version"] == "1.1.1"
    assert meta["versionCode"] == 18

    cover_path = PLUGIN_REPO / "auction_afk" / "cover.webp"
    assert cover_path.is_file()
    raw = cover_path.read_bytes()
    assert len(raw) <= 512 * 1024
    assert raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"

    pyproject = (PLUGIN_REPO / "pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "1.1.1"' in pyproject

    readme = (PLUGIN_REPO / "README.md").read_text(encoding="utf-8")
    assert readme.startswith("# 千王之王 · 拍卖大亨挂机助手")

    ci_yml = PLUGIN_REPO / ".github" / "workflows" / "ci.yml"
    assert ci_yml.is_file()
    ci_text = ci_yml.read_text(encoding="utf-8")
    assert "pytest" in ci_text and "ruff check" in ci_text
