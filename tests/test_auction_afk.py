"""拍卖大亨挂机助手离线单元测试（覆盖全环节识别、防重点击、我的出价防误抓、max(基础阈值, ref_min)策略、绿勾视觉检测与节点图完整性）。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import yaml

PLUGIN_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_REPO))

from auction_afk import const
from auction_afk.predictor_bridge import PredictorBridgeClient, encode_frame_jpeg_b64
from auction_afk.state_parser import (
    BoardQuickStats,
    CommandType,
    FinalBidSnapshot,
    FrameObservation,
    check_nicole_asset_guard,
    compute_dynamic_bid_cap,
    detect_bought_clue_this_round,
    detect_lobby_equipped_agent,
    detect_phase_and_round,
    extract_lobby_coins,
    parse_currency_value,
    parse_final_bid_snapshot,
    parse_ref_min_from_header,
    parse_ref_range_from_header,
    parse_settlement_snapshot,
    parse_shop_clue_cards_from_ocr,
    plan_next_instruction,
    should_accept_match_popup,
)
from auction_afk.vision_scanner import (
    GRID_XS_1080,
    GRID_YS_1080,
    ROI_AUCTION_SLOT_CHECK_1080,
    ROI_CLUE_CONTINUE_BTN,
    ROI_CLUE_P1_CHECK,
    ROI_MATCH_P1_CHECK,
    FrameDiffGate,
    is_auction_slot_leading,
    is_continue_btn_enabled,
    is_player1_ready_clue,
    is_player1_ready_match,
    is_screen_black,
    quick_scan_board_hsv,
)


def test_metadata_consistency() -> None:
    meta = json.loads((PLUGIN_REPO / "auction_afk" / "plugin.json").read_text(encoding="utf-8"))
    assert meta["id"] == const.APP_ID == "auction_afk"
    assert meta["name"] == const.APP_NAME
    assert meta["versionCode"] >= 1
    assert isinstance(meta["risk"], list) and "automation" in meta["risk"]


def test_screen_info_yaml_valid() -> None:
    yml = yaml.safe_load(
        (PLUGIN_REPO / "auction_afk" / "screen_info" / "auction_afk.yml").read_text(
            encoding="utf-8"
        )
    )
    assert yml["screen_id"] == "auction_afk_main"
    area_names = {a["area_name"] for a in yml["area_list"]}
    assert {
        "手册-作战页签",
        "手册-周期征讨页签",
        "手册-迷宫诡域前往",
        "迷宫诡域-拍卖大亨入口",
        "大厅-大众场卡片",
        "大厅-匹配按钮",
        "大厅-切换代理人头像",
        "匹配-准备按钮",
        "匹配-拒绝按钮",
        "局内-参考估值顶部区",
        "局内-盲盒棋盘区",
        "局内-右侧信息面板",
        "局内-线索卡位1购买",
        "局内-线索卡位2购买",
        "局内-线索卡位3购买",
        "局内-右下继续按钮",
        "终局-最低出价按钮",
        "终局-确认出价按钮",
        "结算-下一步按钮",
        "选物-前往仓库按钮",
        "选物-下一步按钮",
    } <= area_names


def test_currency_and_ref_min_parsing() -> None:
    assert parse_currency_value("3,100,000") == 3_100_000
    assert parse_currency_value("325.83K") == 325_830
    assert parse_currency_value("4.6M") == 4_600_000
    assert parse_currency_value("20万") == 200_000
    assert parse_currency_value("+203,312") == 203_312
    assert parse_currency_value("-50K") == -50_000
    assert parse_currency_value("无效文本") is None

    assert parse_ref_min_from_header(["参考估值", "10,300 ~ 1,542,300"]) == 10_300
    assert parse_ref_min_from_header(["参考估值", "325.83K ~ 1.42M"]) == 325_830
    assert parse_ref_min_from_header(["参考估值", "2,400,000 - 8,500,000"]) == 2_400_000
    assert parse_ref_min_from_header(["参考估值", "28万", "～", "95万"]) == 280_000
    assert parse_ref_min_from_header(["无数字"]) == 0


def test_phase_and_round_detection() -> None:
    assert detect_phase_and_round(["大众场", "入场费", "推荐本金", "匹配"]) == ("LOBBY", 0)
    assert detect_phase_and_round(["匹配成功", "全员准备后将进入", "拒绝", "准备"]) == ("MATCH_POPUP", 0)
    assert detect_phase_and_round(["角色选择", "妮可", "确定"]) == ("CHAR_SELECT", 0)
    assert detect_phase_and_round(["第3回合", "线索购买", "本轮已购0/1", "继续"]) == ("CLUE_BUY", 3)
    assert detect_phase_and_round(["第3回合", "线索公示", "已有线索", "提前竞拍"]) == ("CLUE_WAIT", 3)
    assert detect_phase_and_round(["第3回合", "本轮未购买线索，确认跳过？", "取消", "确认"]) == (
        "CLUE_CONFIRM_MODAL",
        3,
    )
    assert detect_phase_and_round(["最终拍卖", "出价阶段", "我的出价", "最低出价"]) == ("FINAL_BID", 4)
    assert detect_phase_and_round(["BID LOST", "焉知非福", "盲盒价值", "4,922,750"]) == ("SETTLEMENT", 0)
    assert detect_phase_and_round(["选择物品，放入研究站仓库", "前往仓库", "下一步"]) == ("REWARD_SELECT", 4)
    assert detect_phase_and_round(["非研究站所需物品已转化为竞拍硬币", "下一步"]) == ("REWARD_SELECT", 4)
    assert detect_phase_and_round(["未选择任何物品将转化为竞拍硬币", "取消", "确认"]) == (
        "REWARD_CONFIRM_MODAL",
        4,
    )
    assert detect_phase_and_round(["目标", "日常", "训练", "作战", "周期征讨", "迷宫诡域：暗狱求生", "前往"]) == (
        "QUICK_MANUAL",
        0,
    )
    assert detect_phase_and_round(["辉金中枢", "智造工坊", "研发中心", "仓储枢纽", "拍卖大亨", "前往空洞"]) == (
        "MAZE_HUB",
        0,
    )
    assert detect_phase_and_round(["贝果计划", "拍卖大亨", "前往参与"]) == ("ACTIVITY_HUB", 0)


def test_lobby_coins_and_nicole_guard() -> None:
    assert extract_lobby_coins(["8311685/100000", "匹配"]) == 8_311_685
    assert extract_lobby_coins(["3,450,000 / 100,000"]) == 3_450_000
    assert extract_lobby_coins(["3.45M / 100K"]) == 3_450_000
    assert check_nicole_asset_guard(3_450_000, True)[0] is True
    assert check_nicole_asset_guard(3_600_000, True)[0] is False
    assert check_nicole_asset_guard(3_100_000, True)[0] is False
    assert check_nicole_asset_guard(5_000_000, False)[0] is True


def test_match_popup_timing() -> None:
    assert should_accept_match_popup("public_snipe_20w", 0.5)[0] is True
    assert should_accept_match_popup("nicole_pressure_310w", 1.2)[0] is False
    assert should_accept_match_popup("nicole_pressure_310w", 3.4)[0] is True


def test_final_bid_snapshot_parsing_no_cross_capture() -> None:
    # 关键回归 1：当「我的出价」后紧跟「未出价 / -」而排行榜有对手 300,000 时，绝不能把对手 300,000 误判为我的出价
    snap_not_me = parse_final_bid_snapshot(
        ["我的出价", "未出价", "1st", "300,000", "可出价次数: 5", "+20,000", "最低出价"],
        arena_key="public",
    )
    assert snap_not_me.my_bid == 0
    assert snap_not_me.highest_bid == 300_000
    assert snap_not_me.is_leading is False

    # 关键回归 2：过滤非 10,000 整数倍噪点（如 82,829、持币 02329747）与大众场异常 2,000,000 噪点
    snap_noise = parse_final_bid_snapshot(
        ["我的出价", "82,829", "1st", "140,000", "2,000,000", "02329747", "最低出价"],
        arena_key="public",
    )
    assert snap_noise.my_bid == 0
    assert snap_noise.highest_bid == 140_000
    assert snap_noise.is_leading is False

    # 真实出价恰好为 200,000 时不被过滤，+20,000 增量被过滤
    snap_20w = parse_final_bid_snapshot(
        ["1st", "200,000", "我的出价", "0", "可出价次数: 5", "+20,000", "最低出价", "确认出价"],
        arena_key="public",
    )
    assert snap_20w.highest_bid == 200_000
    assert snap_20w.my_bid == 0
    assert snap_20w.is_leading is False
    assert snap_20w.bid_chances_left == 5

    snap_abbr = parse_final_bid_snapshot(
        ["1st", "3.1M", "我的出价", "3.1M", "可出价次数: 4"],
        arena_key="tycoon",
    )
    assert snap_abbr.highest_bid == 3_100_000
    assert snap_abbr.is_leading is True


def test_dynamic_bid_cap_arbitrage() -> None:
    cap_afk, _ = compute_dynamic_bid_cap(
        "pure_afk_dividend", "public", 0, 500_000, BoardQuickStats(red_cells=3), True
    )
    assert cap_afk == 0

    cap_boost, _ = compute_dynamic_bid_cap(
        "public_snipe_20w", "public", 200_000, 250_000, BoardQuickStats(), True
    )
    assert cap_boost == 250_000

    cap_custom, _ = compute_dynamic_bid_cap(
        "public_snipe_20w", "public", 260_000, 220_000, BoardQuickStats(), True
    )
    assert cap_custom == 260_000

    cap_off, _ = compute_dynamic_bid_cap(
        "public_snipe_20w", "public", 200_000, 280_000, BoardQuickStats(), False
    )
    assert cap_off == 200_000


def test_instruction_pipeline_all_phases() -> None:
    # 1. 匹配弹窗：未准备点「准备」，已准备（或已点过）静默 WAIT 不重复点
    inst_ready = plan_next_instruction(
        obs=FrameObservation(phase="MATCH_POPUP", player1_ready=False),
        strategy="public_snipe_20w",
        arena_key="public",
        base_cap=200_000,
        preferred_agent="keep",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=1.0,
        match_ready_clicked=False,
    )
    assert inst_ready.command == CommandType.RESPOND_MATCH_POPUP and inst_ready.target_text == "准备"

    inst_ready_wait = plan_next_instruction(
        obs=FrameObservation(phase="MATCH_POPUP", player1_ready=True),
        strategy="public_snipe_20w",
        arena_key="public",
        base_cap=200_000,
        preferred_agent="keep",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=2.0,
        match_ready_clicked=False,
    )
    assert inst_ready_wait.command == CommandType.WAIT

    # 2. 线索购买：未准备且按钮亮 -> 点一次「继续」；已绿勾或按钮灰暗或本回合已跳过 -> WAIT 绝不狂点
    inst_clue_click = plan_next_instruction(
        obs=FrameObservation(phase="CLUE_BUY", round_num=3, player1_ready=False, continue_btn_enabled=True),
        strategy="public_snipe_20w",
        arena_key="public",
        base_cap=200_000,
        preferred_agent="keep",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=4.0,
        clue_already_skipped=False,
    )
    assert inst_clue_click.command == CommandType.SKIP_CLUE_STAGE

    inst_clue_done = plan_next_instruction(
        obs=FrameObservation(phase="CLUE_BUY", round_num=3, player1_ready=True, continue_btn_enabled=False),
        strategy="public_snipe_20w",
        arena_key="public",
        base_cap=200_000,
        preferred_agent="keep",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=4.0,
        clue_already_skipped=False,
    )
    assert inst_clue_done.command == CommandType.WAIT

    # 3. 线索公示等待 & 过渡 UNKNOWN：均严格 WAIT，绝不盲点
    inst_wait_clue = plan_next_instruction(
        obs=FrameObservation(phase="CLUE_WAIT", round_num=3),
        strategy="public_snipe_20w",
        arena_key="public",
        base_cap=200_000,
        preferred_agent="keep",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=4.0,
    )
    assert inst_wait_clue.command == CommandType.WAIT

    inst_unknown = plan_next_instruction(
        obs=FrameObservation(phase="UNKNOWN"),
        strategy="public_snipe_20w",
        arena_key="public",
        base_cap=200_000,
        preferred_agent="keep",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=4.0,
    )
    assert inst_unknown.command == CommandType.WAIT

    # 4. 放弃线索二次确认弹窗 -> 点「确认」
    inst_modal = plan_next_instruction(
        obs=FrameObservation(phase="CLUE_CONFIRM_MODAL", round_num=2),
        strategy="public_snipe_20w",
        arena_key="public",
        base_cap=200_000,
        preferred_agent="keep",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=4.0,
    )
    assert inst_modal.command == CommandType.CONFIRM_CLUE_SKIP

    # 5. 终局 max(基础阈值, 公共最低价) 边界验证
    inst_arb_ok = plan_next_instruction(
        obs=FrameObservation(
            phase="FINAL_BID",
            round_num=4,
            ref_min=250_000,
            final_bid=FinalBidSnapshot(220_000, 0, False, 5),
        ),
        strategy="public_snipe_20w",
        arena_key="public",
        base_cap=200_000,
        preferred_agent="keep",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=4.0,
    )
    assert inst_arb_ok.command == CommandType.SUBMIT_MIN_BID and inst_arb_ok.dynamic_bid_cap == 250_000

    inst_arb_stop = plan_next_instruction(
        obs=FrameObservation(
            phase="FINAL_BID",
            round_num=4,
            ref_min=250_000,
            final_bid=FinalBidSnapshot(240_000, 0, False, 5),
        ),
        strategy="public_snipe_20w",
        arena_key="public",
        base_cap=200_000,
        preferred_agent="keep",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=4.0,
    )
    assert inst_arb_stop.command == CommandType.HOLD_OR_EAT_DIVIDEND and inst_arb_stop.dynamic_bid_cap == 250_000


def test_settlement_parser() -> None:
    s1 = parse_settlement_snapshot(
        ["BID WON", "满载而归", "盲盒价值", "6,705,200", "获拍者花费", "5,219,000", "+1,486,200"]
    )
    assert s1.won is True and s1.actual_value == 6_705_200 and s1.net_delta == 1_486_200

    s2 = parse_settlement_snapshot(
        ["BID LOST", "焉知非福", "盲盒价值", "4.92M", "获拍者花费", "6.21M", "+203.31K"]
    )
    assert s2.won is False and s2.dividend_triggered is True and s2.net_delta == 203_310


def test_vision_scanner_ready_and_frame_gate() -> None:
    black = np.zeros((1080, 1920, 3), dtype=np.uint8)
    assert is_screen_black(black) is True

    canvas = np.full((1080, 1920, 3), 24, dtype=np.uint8)
    assert is_screen_black(canvas) is False
    assert is_player1_ready_clue(canvas) is False
    assert is_player1_ready_match(canvas) is False
    assert is_continue_btn_enabled(canvas) is False

    # 在校准的 1P 绿勾位置绘制荧光绿圆圈、并点亮继续按钮
    x0, y0, x1, y1 = ROI_CLUE_P1_CHECK
    canvas[y0 + 8 : y1 - 8, x0 + 8 : x1 - 8] = (40, 220, 50)
    assert is_player1_ready_clue(canvas) is True

    mx0, my0, mx1, my1 = ROI_MATCH_P1_CHECK
    canvas[my0 + 8 : my1 - 8, mx0 + 8 : mx1 - 8] = (40, 220, 50)
    assert is_player1_ready_match(canvas) is True

    cx0, cy0, cx1, cy1 = ROI_CLUE_CONTINUE_BTN
    canvas[cy0 + 10 : cy1 - 10, cx0 + 20 : cx1 - 20] = (230, 230, 230)
    assert is_continue_btn_enabled(canvas) is True

    # 棋盘红金紫快扫
    def paint_cell(r: int, c: int, rgb: tuple[int, int, int]) -> None:
        py1, py2 = int(GRID_YS_1080[r] + 8), int(GRID_YS_1080[r + 1] - 8)
        px1, px2 = int(GRID_XS_1080[c] + 8), int(GRID_XS_1080[c + 1] - 8)
        canvas[py1:py2, px1:px2] = rgb

    paint_cell(0, 0, (220, 35, 35))
    paint_cell(1, 0, (230, 185, 30))
    paint_cell(2, 0, (165, 55, 210))
    stats = quick_scan_board_hsv(canvas)
    assert stats.red_cells == 1 and stats.gold_cells == 1 and stats.purple_cells == 1

    gate = FrameDiffGate(threshold=1.15)
    assert gate.has_changed(canvas) is True
    canvas_timer = canvas.copy()
    canvas_timer[10:80, 700:1100] = (255, 255, 255)
    assert gate.has_changed(canvas_timer) is False

    # 线索拍卖卡位右侧绿勾（已领先）检测
    assert is_auction_slot_leading(canvas, 1) is False
    ax0, ay0, ax1, ay1 = ROI_AUCTION_SLOT_CHECK_1080[1]
    canvas[ay0 + 10 : ay1 - 10, ax0 + 10 : ax1 - 10] = (40, 220, 50)
    assert is_auction_slot_leading(canvas, 1) is True
    assert is_auction_slot_leading(canvas, 2) is False


def test_xingui_yeshunguang_predictor_smart_play_full_loop() -> None:
    """端到端模拟「新贵场 + 叶瞬光」与预测器双向闭环完整一局。"""
    # 1. 新贵场校准参数：步长 250,000，起拍 250,000
    assert const.ARENA_BID_STEPS["upstart"] == 250_000
    assert const.ARENA_MIN_START_BIDS["upstart"] == 250_000

    # 2. 阶段识别覆盖 线索拍卖 / 抢拍阶段 & 本轮已购检测
    assert detect_phase_and_round(["第1回合", "15", "线索拍卖", "竞价"]) == ("CLUE_AUCTION", 1)
    assert detect_phase_and_round(["第2回合", "10", "抢拍阶段", "已有线索"]) == ("CLUE_AUCTION", 2)
    assert detect_bought_clue_this_round(["本轮已购1/1", "继续"]) is True
    assert detect_bought_clue_this_round(["本轮已购0/1", "继续"]) is False
    assert parse_ref_range_from_header(["参考估值", "808,623 ~ 6,588,650"]) == (808_623, 6_588_650)

    # 3. 终局草稿价「我的出价: 250,000」+「确认出价」绝不误判为领先；「已领先」精确判领先
    snap_draft = parse_final_bid_snapshot(
        ["1st", "0", "我的出价: 250,000", "可出价次数: 5", "最低出价", "确认出价"],
        arena_key="upstart",
    )
    assert snap_draft.highest_bid == 0
    assert snap_draft.is_leading is False

    snap_leading = parse_final_bid_snapshot(
        ["1st", "4,000,000", "2nd", "3,750,000", "我的出价: 4,000,000", "可出价次数: 3", "最低出价", "已领先"],
        arena_key="upstart",
    )
    assert snap_leading.highest_bid == 4_000_000
    assert snap_leading.is_leading is True

    # 4. 整帧 OCR 零额外开销提取右侧 3 张候选线索卡
    class _Pt:
        def __init__(self, x: float, y: float) -> None:
            self.x, self.y = x, y

    class _Res:
        def __init__(self, x: float, y: float) -> None:
            self.center = _Pt(x, y)

    class _Mrl:
        def __init__(self, pts: list[tuple[float, float]]) -> None:
            self.results = [_Res(x, y) for x, y in pts]
            self.max = self.results[0]

    fake_ocr = {
        "所有Z级藏品的总件数为?件": _Mrl([(1550, 290)]),
        "3,000": _Mrl([(1470, 415), (1470, 635)]),
        "随机显示2件藏品的品质": _Mrl([(1550, 520)]),
        "购买": _Mrl([(1680, 415), (1680, 635)]),
    }
    cards = parse_shop_clue_cards_from_ocr(fake_ocr, 1920, 1080, leading_slots={2})
    assert len(cards) == 2
    assert cards[0].slot == 1 and cards[0].cost == 3_000 and cards[0].is_leading is False
    assert cards[1].slot == 2 and cards[1].cost == 3_000 and cards[1].is_leading is True

    # 5. 大厅前置选人检查：当前角色不符先点右侧头像切换 -> 选人选叶瞬光 -> 回到大厅已装备叶瞬光直接选新贵场匹配
    assert detect_lobby_equipped_agent(["新贵场", "品类揭示", "匹配"]) == "yeshunguang"
    assert detect_lobby_equipped_agent(["新贵场", "轮廓透视", "匹配"]) == "nicole"

    inst_switch_agent = plan_next_instruction(
        obs=FrameObservation(phase="LOBBY", lobby_coins=6_266_418, lobby_equipped_agent="nicole"),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=0.0,
    )
    assert inst_switch_agent.command == CommandType.OPEN_AGENT_SELECT
    assert inst_switch_agent.target_area == "大厅-切换代理人头像"

    inst_lobby = plan_next_instruction(
        obs=FrameObservation(phase="LOBBY", lobby_coins=6_266_418, lobby_equipped_agent="yeshunguang"),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=0.0,
    )
    assert inst_lobby.command == CommandType.SELECT_ARENA_AND_MATCH
    assert inst_lobby.target_area == "大厅-新贵场卡片"

    inst_char = plan_next_instruction(
        obs=FrameObservation(phase="CHAR_SELECT"),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=2.0,
    )
    assert inst_char.command == CommandType.CONFIRM_AGENT
    assert inst_char.target_text == "叶瞬光"

    # 6. 线索购买：预测器建议买卡位#1 -> BUY_CLUE_SLOT；买完后(1/1) -> 点继续
    pred_buy = {
        "ready": True,
        "clue_buy": {"action": "buy_slot", "slot": 1, "net_evsi": 24_000, "reason": "Z级件数高收益"},
        "clue_auction": {"action": "skip", "slot": 0},
        "final_bid": {"recommended_cap": 2_450_000, "reason": "P50=260万"},
    }
    inst_buy = plan_next_instruction(
        obs=FrameObservation(
            phase="CLUE_BUY",
            round_num=1,
            ref_min=171_450,
            shop_clues=cards,
            bought_clue_this_round=False,
            predictor_decision=pred_buy,
        ),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_buy.command == CommandType.BUY_CLUE_SLOT
    assert inst_buy.slot == 1
    assert inst_buy.target_area == "局内-线索卡位1购买"

    inst_after_buy = plan_next_instruction(
        obs=FrameObservation(
            phase="CLUE_BUY",
            round_num=1,
            ref_min=171_450,
            bought_clue_this_round=True,
            predictor_decision=pred_buy,
        ),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_after_buy.command == CommandType.SKIP_CLUE_STAGE

    # 7. 线索抢拍：预测器建议抢卡位#1 -> BID_CLUE_AUCTION；已领先 -> WAIT
    pred_auc = {
        "ready": True,
        "clue_auction": {"action": "bid_slot", "slot": 1, "safe_auction_cap": 18_000, "reason": "低价抢拍"},
    }
    inst_auc = plan_next_instruction(
        obs=FrameObservation(phase="CLUE_AUCTION", round_num=1, predictor_decision=pred_auc),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_auc.command == CommandType.BID_CLUE_AUCTION and inst_auc.slot == 1

    pred_auc_lead = {"ready": True, "clue_auction": {"action": "hold_leading", "slot": 1}}
    inst_auc_hold = plan_next_instruction(
        obs=FrameObservation(phase="CLUE_AUCTION", round_num=1, predictor_decision=pred_auc_lead),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_auc_hold.command == CommandType.WAIT

    # 8. 终局出价：预测上限 2,450,000 -> 当前 1,750,000 (+250k=2,000,000) 跟拍；当前 2,250,000 (+250k=2,500,000) 收手吃分红
    inst_fb_bid = plan_next_instruction(
        obs=FrameObservation(
            phase="FINAL_BID",
            round_num=4,
            ref_min=1_773_345,
            ref_max=6_500_000,
            final_bid=FinalBidSnapshot(1_750_000, 0, False, 5),
            predictor_decision=pred_buy,
        ),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
        max_final_bid_cap=4_500_000,
    )
    assert inst_fb_bid.command == CommandType.SUBMIT_MIN_BID and inst_fb_bid.dynamic_bid_cap == 2_450_000

    inst_fb_hold = plan_next_instruction(
        obs=FrameObservation(
            phase="FINAL_BID",
            round_num=4,
            ref_min=1_773_345,
            ref_max=6_500_000,
            final_bid=FinalBidSnapshot(2_250_000, 0, False, 5),
            predictor_decision=pred_buy,
        ),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
        max_final_bid_cap=4_500_000,
    )
    assert inst_fb_hold.command == CommandType.HOLD_OR_EAT_DIVIDEND

    # 9. 预测器离线降级：仅按 ref_min=1,773,345 必赚套利，不盲追高
    inst_fb_offline = plan_next_instruction(
        obs=FrameObservation(
            phase="FINAL_BID",
            round_num=4,
            ref_min=1_773_345,
            final_bid=FinalBidSnapshot(1_500_000, 0, False, 5),
            predictor_decision=None,
        ),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
        max_final_bid_cap=4_500_000,
    )
    assert inst_fb_offline.command == CommandType.SUBMIT_MIN_BID and inst_fb_offline.dynamic_bid_cap == 1_773_345

    # 10. 战利品选物弹窗 & 二次确认弹窗指令
    inst_rw = plan_next_instruction(
        obs=FrameObservation(phase="REWARD_SELECT", round_num=4),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_rw.command == CommandType.CONFIRM_REWARD_SELECT_NEXT
    assert inst_rw.target_area == "选物-下一步按钮"

    inst_rw_cfm = plan_next_instruction(
        obs=FrameObservation(phase="REWARD_CONFIRM_MODAL", round_num=4),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_rw_cfm.command == CommandType.CONFIRM_REWARD_MODAL

    # 11. 压缩帧 JPEG Base64 编码 + 客户端自适应反馈校验
    b64 = encode_frame_jpeg_b64(np.zeros((1080, 1920, 3), dtype=np.uint8))
    assert b64 is not None and len(b64) > 100
    cli = PredictorBridgeClient("http://127.0.0.1:8765")
    cli.apply_server_feedback({"recommended_interval_sec": 0.45, "trust_demand_pct": 62.5})
    assert abs(cli.min_interval_sec - 0.45) < 1e-6 and cli.is_online is True


def test_v100_predictor_discovery_and_plugin_flag(tmp_path: Path, monkeypatch) -> None:
    meta = json.loads((PLUGIN_REPO / "auction_afk" / "plugin.json").read_text(encoding="utf-8"))
    assert meta["version"] == "1.1.1"
    assert meta["versionCode"] >= 18
    assert "network" in meta["risk"]

    fake_exe = tmp_path / "zzz-auction-server.exe"
    fake_exe.write_bytes(b"MZ")
    monkeypatch.setenv("ZZZ_AUCTION_PREDICTOR_EXE", str(fake_exe))
    cli = PredictorBridgeClient("http://127.0.0.1:18779")
    assert cli._discover_predictor_exe() == fake_exe

    launched_cmds: list[list[str]] = []

    class _FakeProc:
        pass

    def _fake_popen(cmd, **kwargs):
        launched_cmds.append(list(cmd))
        return _FakeProc()

    monkeypatch.setattr("auction_afk.predictor_bridge.subprocess.Popen", _fake_popen)
    monkeypatch.setattr(cli, "check_health", lambda timeout_sec=0.25: None)
    monkeypatch.setattr("auction_afk.predictor_bridge.time.sleep", lambda _: None)
    res = cli.ensure_backend_monitoring_and_hud(
        start_if_offline=True,
        auto_monitor=False,
        auto_hud=False,
        startup_wait_sec=0.1,
    )
    assert res["auto_started"] is True
    assert launched_cmds and "--plugin" in launched_cmds[0]
    assert launched_cmds[0][0] == str(fake_exe)


def test_v103_walk_away_and_remaining_slots_gate():
    board = BoardQuickStats()
    # action="stop" -> cap=0
    cap, note = compute_dynamic_bid_cap(
        strategy="predictor_smart_play",
        arena_key="xingui",
        base_cap=0,
        ref_min=500_000,
        board_stats=board,
        enable_ref_floor_boost=True,
        predictor_decision={
            "ready": True,
            "final_bid": {
                "action": "stop",
                "recommended_cap": 800_000,
                "walk_away_bid": 760_000,
                "remaining_bid_slots": 2,
                "stop_reason": "超放弃线 · 停手吃分红",
            },
        },
    )
    assert cap == 0 and "超放弃线" in note

    # remaining_bid_slots=0 -> cap=0
    cap2, _ = compute_dynamic_bid_cap(
        strategy="predictor_smart_play",
        arena_key="xingui",
        base_cap=0,
        ref_min=500_000,
        board_stats=board,
        enable_ref_floor_boost=True,
        predictor_decision={
            "ready": True,
            "final_bid": {
                "action": "bid",
                "recommended_cap": 800_000,
                "walk_away_bid": 800_000,
                "remaining_bid_slots": 0,
            },
        },
    )
    assert cap2 == 0

    # v1.1.1 统一门禁：上限严格取 min(walk_away_bid, effective_walk_away_bid)，且 recommended_cap 仅作展示
    cap3, _ = compute_dynamic_bid_cap(
        strategy="predictor_smart_play",
        arena_key="xingui",
        base_cap=0,
        ref_min=400_000,
        board_stats=board,
        enable_ref_floor_boost=True,
        predictor_decision={
            "ready": True,
            "final_bid": {
                "action": "bid",
                "recommended_cap": 900_000,
                "walk_away_bid": 760_000,
                "effective_walk_away_bid": 780_000,
                "remaining_bid_slots": 3,
            },
        },
    )
    assert cap3 == 760_000

    cap4, _ = compute_dynamic_bid_cap(
        strategy="predictor_smart_play",
        arena_key="xingui",
        base_cap=0,
        ref_min=400_000,
        board_stats=board,
        enable_ref_floor_boost=True,
        predictor_decision={
            "ready": True,
            "final_bid": {
                "action": "bid",
                "recommended_cap": 900_000,
                "walk_away_bid": 800_000,
                "effective_walk_away_bid": 760_000,
                "remaining_bid_slots": 3,
            },
        },
    )
    assert cap4 == 760_000


def test_v1011_committed_gate_blocks_premature_skip_and_bid() -> None:
    # 1. CLUE_BUY: committed=False must WAIT, never click 「继续」 prematurely
    inst_buy_wait = plan_next_instruction(
        obs=FrameObservation(
            phase="CLUE_BUY",
            round_num=1,
            countdown_sec=18,
            continue_btn_enabled=True,
            predictor_decision={
                "ready": True,
                "committed": False,
                "clue_buy": {
                    "action": "skip",
                    "slot": 0,
                    "reason": "等待线索卡片识别完成（暂不点继续）",
                },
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
    assert inst_buy_wait.command == CommandType.WAIT
    assert "暂不点继续" in inst_buy_wait.reason

    # 2. CLUE_AUCTION: committed=False must WAIT even if action is bid_slot
    inst_auc_wait = plan_next_instruction(
        obs=FrameObservation(
            phase="CLUE_AUCTION",
            round_num=2,
            countdown_sec=12,
            predictor_decision={
                "ready": True,
                "committed": False,
                "clue_auction": {"action": "bid_slot", "slot": 1, "reason": "评估未稳"},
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
    assert inst_auc_wait.command == CommandType.WAIT

    # 3. FINAL_BID: committed=False must WAIT on bid
    inst_fb_wait = plan_next_instruction(
        obs=FrameObservation(
            phase="FINAL_BID",
            round_num=4,
            countdown_sec=12,
            final_bid=FinalBidSnapshot(250_000, 0, False, 5),
            predictor_decision={
                "ready": True,
                "committed": False,
                "final_bid": {
                    "action": "bid",
                    "recommended_button": "min_bid",
                    "recommended_cap": 2_000_000,
                    "walk_away_bid": 2_000_000,
                    "remaining_bid_slots": 5,
                },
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
    assert inst_fb_wait.command == CommandType.WAIT


def test_v1011_expired_and_leading_slot_filtering_and_explore_pick() -> None:
    from types import SimpleNamespace

    from auction_afk.state_parser import ShopClueCard, parse_shop_clue_cards_from_ocr

    # OCR extracts expired / purchased flags cleanly
    ocr_map = {
        "存在至少2个金品藏品": SimpleNamespace(results=[SimpleNamespace(center=SimpleNamespace(x=1500, y=300))]),
        "已结束": SimpleNamespace(results=[SimpleNamespace(center=SimpleNamespace(x=1650, y=400))]),
        "最高价值藏品为工艺类": SimpleNamespace(results=[SimpleNamespace(center=SimpleNamespace(x=1500, y=520))]),
        "2,000": SimpleNamespace(results=[SimpleNamespace(center=SimpleNamespace(x=1660, y=620))]),
        "包含至少1个红品藏品": SimpleNamespace(results=[SimpleNamespace(center=SimpleNamespace(x=1500, y=740))]),
        "已购买": SimpleNamespace(results=[SimpleNamespace(center=SimpleNamespace(x=1660, y=840))]),
    }
    cards = parse_shop_clue_cards_from_ocr(ocr_map, img_w=1920, img_h=1080, leading_slots={2})
    by_slot = {c.slot: c for c in cards}
    assert by_slot[1].expired is True and by_slot[1].disabled is True
    assert by_slot[2].is_leading is True and by_slot[2].expired is False
    assert by_slot[3].purchased is True and by_slot[3].disabled is True
    assert by_slot[1].to_bridge_dict()["expired"] is True
    assert by_slot[3].to_bridge_dict()["purchased"] is True

    # Never click an expired slot even if predictor recommends it
    inst_exp = plan_next_instruction(
        obs=FrameObservation(
            phase="CLUE_AUCTION",
            round_num=2,
            countdown_sec=10,
            shop_clues=(
                ShopClueCard(slot=1, text="存在至少2个金品藏品", cost=4_000, expired=True, disabled=True),
            ),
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
    assert inst_exp.command == CommandType.WAIT

    # Never click a 1P-already-leading slot
    inst_lead = plan_next_instruction(
        obs=FrameObservation(
            phase="CLUE_AUCTION",
            round_num=2,
            countdown_sec=10,
            shop_clues=(
                ShopClueCard(slot=2, text="最高价值藏品为工艺类", cost=2_000, is_leading=True),
            ),
            predictor_decision={
                "ready": True,
                "committed": True,
                "clue_auction": {"action": "bid_slot", "slot": 2, "current_cost": 2_000},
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
    assert inst_lead.command == CommandType.WAIT

    # auction_explore_pick floor-price exploration executes cleanly without being dropped
    inst_explore = plan_next_instruction(
        obs=FrameObservation(
            phase="CLUE_AUCTION",
            round_num=2,
            countdown_sec=10,
            shop_clues=(
                ShopClueCard(slot=2, text="最高价值藏品为工艺类", cost=2_000, is_leading=False),
            ),
            predictor_decision={
                "ready": True,
                "committed": True,
                "clue_auction": {
                    "action": "bid_slot",
                    "slot": 2,
                    "current_cost": 2_000,
                    "net_evsi": -500.0,
                    "auction_explore_pick": True,
                    "timing": {"mode": "now", "fire_at_s_left": None, "reason": "开局出价"},
                    "reason": "卡位#2 底价探盘",
                },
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
    assert inst_explore.command == CommandType.BID_CLUE_AUCTION
    assert inst_explore.slot == 2
    assert "低价探盘" in inst_explore.reason


def test_v1011_timing_snipe_and_final_bid_button_and_single_walk_away() -> None:
    board = BoardQuickStats()
    # Single walk_away_bid: NOT lifted by ref_min and NEVER capped by ref_max
    cap_no_refmax, _ = compute_dynamic_bid_cap(
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        ref_min=2_100_000,
        ref_max=1_800_000,
        board_stats=board,
        enable_ref_floor_boost=True,
        predictor_decision={
            "ready": True,
            "final_bid": {
                "action": "bid",
                "recommended_button": "min_bid",
                "recommended_cap": 2_000_000,
                "walk_away_bid": 2_000_000,
                "effective_walk_away_bid": 2_000_000,
                "remaining_bid_slots": 4,
            },
        },
    )
    assert cap_no_refmax == 2_000_000

    # recommended_button="none" -> cap=0
    cap_none, _ = compute_dynamic_bid_cap(
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        ref_min=1_500_000,
        board_stats=board,
        enable_ref_floor_boost=True,
        predictor_decision={
            "ready": True,
            "final_bid": {
                "action": "bid",
                "recommended_button": "none",
                "recommended_cap": 2_000_000,
                "walk_away_bid": 2_000_000,
            },
        },
    )
    assert cap_none == 0

    # timing snipe: holds when countdown > fire_at_s_left, fires when <= fire_at_s_left
    snipe_dec = {
        "ready": True,
        "committed": True,
        "final_bid": {
            "action": "bid",
            "recommended_button": "confirm_bid",
            "recommended_cap": 2_250_000,
            "walk_away_bid": 2_250_000,
            "remaining_bid_slots": 3,
            "timing": {"mode": "snipe", "fire_at_s_left": 2.2, "reason": "留 3 次给收尾，倒计时 ≤2.2s 再追回"},
        },
    }
    inst_hold = plan_next_instruction(
        obs=FrameObservation(
            phase="FINAL_BID",
            round_num=4,
            countdown_sec=6,
            final_bid=FinalBidSnapshot(1_750_000, 2_000_000, False, 3),
            predictor_decision=snipe_dec,
        ),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_hold.command == CommandType.WAIT
    assert "收尾" in inst_hold.reason

    inst_fire = plan_next_instruction(
        obs=FrameObservation(
            phase="FINAL_BID",
            round_num=4,
            countdown_sec=2,
            final_bid=FinalBidSnapshot(1_750_000, 2_000_000, False, 3),
            predictor_decision=snipe_dec,
        ),
        strategy="predictor_smart_play",
        arena_key="upstart",
        base_cap=0,
        preferred_agent="yeshunguang",
        enable_asset_guard=True,
        enable_ref_floor_boost=True,
        match_wait_seconds=5.0,
    )
    assert inst_fire.command == CommandType.SUBMIT_MIN_BID
    assert inst_fire.recommended_button == "confirm_bid"
    assert inst_fire.target_text == "确认出价"


def test_v1011_app_settlement_buffer_and_yeshunguang_guard() -> None:
    app_src = (PLUGIN_REPO / "auction_afk" / "app.py").read_text(encoding="utf-8")
    assert '"品类揭示" in joined' in app_src
    assert "force=True" in app_src
    assert "SETTLEMENT_FULL_BOARD_DWELL_SEC" in app_src
    assert '"plugin_match_seq": self._match_seq' in app_src


if __name__ == "__main__":
    test_metadata_consistency()
    test_screen_info_yaml_valid()
    test_currency_and_ref_min_parsing()
    test_phase_and_round_detection()
    test_lobby_coins_and_nicole_guard()
    test_match_popup_timing()
    test_final_bid_snapshot_parsing_no_cross_capture()
    test_dynamic_bid_cap_arbitrage()
    test_instruction_pipeline_all_phases()
    test_settlement_parser()
    test_vision_scanner_ready_and_frame_gate()
    test_xingui_yeshunguang_predictor_smart_play_full_loop()
    print("ALL AUCTION_AFK UNIT TESTS PASSED (12/12).")
