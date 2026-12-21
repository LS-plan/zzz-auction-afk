"""v1.0.14 单元测试：双端顶号 / 断线「返回」弹窗安全自动点击恢复，且严禁在局内误触发。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

PLUGIN_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_REPO))

from auction_afk.state_parser import (  # noqa: E402
    CommandType,
    FrameObservation,
    detect_phase_and_round,
    is_kicked_or_disconnected_popup,
    plan_next_instruction,
)
from tests.test_v1012_profit_notify_and_robustness import (  # noqa: E402
    _install_od_stubs,
    _make_config,
)


def _mrl(x: int, y: int) -> SimpleNamespace:
    pt = SimpleNamespace(x=x, y=y)
    res = SimpleNamespace(center=pt)
    return SimpleNamespace(max=res, results=[res])


# ---------------------------------------------------------------------------
# 1. OCR 弹窗识别与阶段优先级
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ocr_texts",
    [
        ["提示", "您的账号已在其他设备登录", "返回"],
        ["提示", "账号在其他设备登录，请重新登录", "确认"],
        ["连接已断开", "请检查网络后重试", "返回"],
        ["网络断开", "返回登录"],
        ["登录已失效，请重新登录", "确定"],
        # 即使背景大厅文字仍被弱 OCR 扫到，顶号弹窗也应优先于 LOBBY 识别
        ["大众场", "新贵场", "匹配", "您的账号已在其他设备登录", "返回"],
    ],
)
def test_v1014_detect_kicked_or_disconnected_popup(ocr_texts: list[str]) -> None:
    assert is_kicked_or_disconnected_popup(ocr_texts) is True
    assert detect_phase_and_round(ocr_texts) == ("KICKED_RETURN_POPUP", 0)


def test_v1014_body_only_without_button_does_not_trigger() -> None:
    # 正文里虽然含「返回登录」，但没有独立按钮框，不能误触发
    texts = ["提示", "您的账号已在其他设备登录，请返回登录界面重新进入"]
    assert is_kicked_or_disconnected_popup(texts) is False
    assert detect_phase_and_round(texts) == ("UNKNOWN", 0)

    # 普通界面仅含「返回」按钮也不能误触发
    assert is_kicked_or_disconnected_popup(["新贵场", "匹配", "返回"]) is False
    assert detect_phase_and_round(["新贵场", "匹配", "返回"]) == ("LOBBY", 0)


@pytest.mark.parametrize(
    ("ocr_texts", "expected_phase"),
    [
        (["第1回合", "线索购买", "参考估值", "继续", "返回"], "CLUE_BUY"),
        (["第2回合", "抢拍阶段", "线索拍卖", "参考估值", "返回"], "CLUE_AUCTION"),
        (["第3回合", "公共线索", "已有线索", "提前竞拍", "返回"], "CLUE_WAIT"),
        (["第4回合", "最终拍卖", "我的出价", "最低出价", "确认出价", "返回"], "FINAL_BID"),
        # 即便局内界面出现奇怪玩家名命中关键词，活跃局内阶段也绝不能误判为顶号弹窗
        (["第4回合", "最终拍卖", "最低出价", "连接已断开", "返回"], "FINAL_BID"),
        (["第1回合", "线索购买", "其他设备登录", "返回"], "CLUE_BUY"),
    ],
)
def test_v1014_normal_in_match_boards_never_falsely_triggered(
    ocr_texts: list[str],
    expected_phase: str,
) -> None:
    phase, _ = detect_phase_and_round(ocr_texts)
    assert phase == expected_phase
    assert phase != "KICKED_RETURN_POPUP"


def test_v1014_plan_next_instruction_for_kicked_popup() -> None:
    inst = plan_next_instruction(
        obs=FrameObservation(phase="KICKED_RETURN_POPUP", round_num=0),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=0.0,
    )
    assert inst.command == CommandType.DISMISS_KICKED_RETURN_POPUP
    assert inst.target_text == "返回"


# ---------------------------------------------------------------------------
# 2. App 自动点击 OCR 定位的「返回」/「确认」与防误点护栏
# ---------------------------------------------------------------------------


def test_v1014_detect_screen_and_lobby_auto_click_return_button(monkeypatch) -> None:
    records: dict[str, list[str]] = {"info": [], "warning": [], "error": []}
    AuctionAfkApp, AuctionAfkConfig, _, _ = _install_od_stubs(monkeypatch, log_records=records)
    import auction_afk.app as app_mod

    clicks: list[tuple[int, int, str]] = []
    monkeypatch.setattr(
        app_mod,
        "smart_click_point",
        lambda _ctx, pt, **kw: clicks.append((int(pt.x), int(pt.y), str(kw.get("target_label", "")))) or True,
    )

    ctx = SimpleNamespace(controller=SimpleNamespace(background_mode=False))
    app = AuctionAfkApp(ctx, _make_config(AuctionAfkConfig))
    app.last_screenshot = np.full((1080, 1920, 3), 60, dtype=np.uint8)
    app._started_logged = True

    # Case A: detect_screen 检测到顶号弹窗 -> 点击 OCR 定位的弹窗「返回」按钮（并忽略左上角无关返回键）
    top_left_res = SimpleNamespace(center=SimpleNamespace(x=90, y=60))
    modal_btn_res = SimpleNamespace(center=SimpleNamespace(x=960, y=680))
    app._last_full_texts = ["提示", "您的账号已在其他设备登录", "返回"]
    app._last_ocr_map = {
        "提示": _mrl(960, 420),
        "您的账号已在其他设备登录": _mrl(960, 520),
        "返回": SimpleNamespace(max=top_left_res, results=[top_left_res, modal_btn_res]),
    }
    app._observe_frame = lambda request_decision=False: FrameObservation(phase="KICKED_RETURN_POPUP", round_num=0)

    res = app.detect_screen()
    assert res.kind == "wait"
    assert clicks == [(960, 680, "ocr:kicked_return:返回")]
    assert any("[拍卖挂机] 检测到顶号/断线提示弹窗，已自动点击「返回」" in m for m in records["info"])

    # Case B: enter_auction_lobby 兜底中遇到「连接已断开 + 确认」 -> 点击 OCR 定位的「确认」
    clicks.clear()
    app._last_full_texts = ["连接已断开，请重新登录", "确认"]
    app._last_ocr_map = {
        "连接已断开，请重新登录": _mrl(960, 500),
        "确认": _mrl(960, 690),
    }
    res_enter = app.enter_auction_lobby()
    assert res_enter.kind == "wait"
    assert clicks == [(960, 690, "ocr:kicked_return:确认")]
    assert any("[拍卖挂机] 检测到顶号/断线提示弹窗，已自动点击「确认」" in m for m in records["info"])

    # Case C: lobby_select_and_match 与 wait_match_and_ready 均能安全恢复
    clicks.clear()
    app._last_full_texts = ["网络断开", "返回"]
    app._last_ocr_map = {
        "网络断开": _mrl(960, 500),
        "返回": _mrl(955, 675),
    }
    res_lobby = app.lobby_select_and_match()
    assert res_lobby.kind == "wait"
    assert clicks == [(955, 675, "ocr:kicked_return:返回")]

    clicks.clear()
    app.saw_match_popup = True
    app.match_ready_clicked = True
    res_wait = app.wait_match_and_ready()
    assert res_wait.kind == "success"
    assert res_wait.status == "回到检测"
    assert app.saw_match_popup is False
    assert app.match_ready_clicked is False
    assert clicks == [(955, 675, "ocr:kicked_return:返回")]


def test_v1014_kicked_handler_guards_against_in_match_anchors_and_top_left_back(monkeypatch) -> None:
    records: dict[str, list[str]] = {"info": [], "warning": [], "error": []}
    AuctionAfkApp, AuctionAfkConfig, _, _ = _install_od_stubs(monkeypatch, log_records=records)
    import auction_afk.app as app_mod

    clicks: list[tuple[int, int]] = []
    monkeypatch.setattr(
        app_mod,
        "smart_click_point",
        lambda _ctx, pt, **_kw: clicks.append((int(pt.x), int(pt.y))) or True,
    )

    ctx = SimpleNamespace(controller=SimpleNamespace(background_mode=False))
    app = AuctionAfkApp(ctx, _make_config(AuctionAfkConfig))
    app.last_screenshot = np.full((1080, 1920, 3), 60, dtype=np.uint8)

    # 护栏 1：若帧内仍存在局内锚点（例如 第2回合 / 参考估值 / 1P），绝对拒绝点击返回
    app._last_full_texts = ["第2回合", "参考估值", "其他设备登录", "返回"]
    app._last_ocr_map = {"返回": _mrl(960, 680)}
    assert app._handle_kicked_return_popup(FrameObservation(phase="KICKED_RETURN_POPUP", round_num=0)) is None
    assert clicks == []

    # 护栏 2：若画面中只有左上角导航区的「返回」而无弹窗内按钮，不盲点
    app._last_full_texts = ["连接已断开", "返回"]
    app._last_ocr_map = {"连接已断开": _mrl(960, 500), "返回": _mrl(80, 55)}
    res = app._handle_kicked_return_popup(FrameObservation(phase="KICKED_RETURN_POPUP", round_num=0))
    assert res is not None and res.kind == "wait"
    assert clicks == []


def test_v1014_version_bumped() -> None:
    plugin_meta = json.loads((PLUGIN_REPO / "auction_afk" / "plugin.json").read_text(encoding="utf-8"))
    assert plugin_meta["version"] == "1.0.16"
    assert plugin_meta["versionCode"] == 16

    pyproject_text = (PLUGIN_REPO / "pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "1.0.16"' in pyproject_text
