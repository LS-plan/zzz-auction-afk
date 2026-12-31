"""拍卖大亨挂机助手：纯函数感知解析、预测器联动决策与结构化操作指令生成器。

核心特性：
1. 支持游戏内 K / M / 万 金额缩写解析（如 325.83K、3.1M、20万）。
2. 顶部公共「参考估值」区间 ref_min ~ ref_max 精确解析。
3. 严格区分所有环节：
   大厅 / 匹配准备 / 选人 / 线索购买 / 线索二次确认 / 线索拍卖(抢拍) / 线索公示等待 / 终局出价 / 结算 / 选物 / 活动入口。
4. 支持「预测器智能联动（新贵场·叶瞬光全自动闭环）」：一条龙提供高可信 OCR 采信数据，
   由本地 zzz-auction-predictor 输出 EVSI 买线索、抢拍上限与终局动态出价决策；预测器离线时自动平滑降级为保底策略。
5. 终局出价结合右侧按钮「已领先 / 请提高出价 / 确认出价」精确识别是否领先，杜绝草稿价误判。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Any

from .const import (
    ARENA_ENTRY_FEES,
    ROI_IN_MATCH_P1_SKILL_BADGE_1080,
    ROI_LOBBY_SKILL_BADGE_1080,
    canonical_arena_key,
    compute_next_legal_bid,
    get_arena_bid_step,
    is_legal_bid_on_grid,
)

VALID_RISK_PROFILES: tuple[str, ...] = ("conservative", "balanced", "aggressive")


def normalize_risk_profile(profile: str | None) -> str:
    """将风险偏好归一化为 conservative / balanced / aggressive（默认 balanced）。"""
    cleaned = str(profile or "").strip().lower()
    if cleaned in VALID_RISK_PROFILES:
        return cleaned
    return "balanced"

# 各交互阶段默认时限（秒），与 Predictor 统一为 30 / 20 / 15 秒，用于 50% 回合超时监测与告警兜底
PHASE_DURATION_DEFAULTS: dict[str, float] = {
    "CLUE_BUY": 30.0,
    "CLUE_AUCTION": 20.0,
    "FINAL_BID": 15.0,
}

# 终局 <= 6s 高速轮询窗口参数
FINAL_BID_FAST_POLL_THRESHOLD_SEC: int = 6
FINAL_BID_FAST_POLL_INTERVAL_SEC: float = 0.25


class KafkaStatus(str, Enum):
    """4 态卡芙卡对手信号（4C：严格区分缺席、未知/漏读、在场沉默、已确认出价）。"""

    ABSENT = "ABSENT"
    UNKNOWN = "UNKNOWN"
    PRESENT_SILENT = "PRESENT_SILENT"
    PRESENT_ACTIVE = "PRESENT_ACTIVE"


def is_decision_stale_or_busy(decision: dict[str, Any] | None) -> bool:
    """判断决策是否为过期/繁忙/复用缓存态（严禁用于发起新增出价、买线索或提前抢拍）。"""
    if not isinstance(decision, dict):
        return False
    if bool(decision.get("stale")) or bool(decision.get("cached")) or bool(decision.get("busy")):
        return True
    fb = decision.get("final_bid")
    return bool(
        isinstance(fb, dict) and (bool(fb.get("stale")) or bool(fb.get("cached")) or bool(fb.get("busy")))
    )


# 结算画面各场次盲盒实值合理下界（拦截滚动计数器中段读数如 2.6万 / 7.4万）
SETTLEMENT_MIN_PLAUSIBLE_VALUE: dict[str, int] = {
    "public": 10_000,
    "upstart": 50_000,
    "tycoon": 100_000,
}

# #22 锁守门控阻塞状态集合（失败关闭：强制禁止新增交易）
LOCK_GUARD_BLOCKED_STATUSES: frozenset[str] = frozenset({"rejected", "needs_consensus"})


def is_plausible_settlement_value(actual_value: int | None, arena: str = "upstart") -> bool:
    """校验结算盲盒实值是否处于对应场次合理区间（拦截 0 或动画期极小误读）。"""
    if actual_value is None:
        return False
    try:
        val = int(actual_value)
    except (TypeError, ValueError):
        return False
    canon = canonical_arena_key(arena)
    min_val = SETTLEMENT_MIN_PLAUSIBLE_VALUE.get(canon, 50_000)
    max_val = (
        20_000_000
        if canon == "public"
        else (100_000_000 if canon == "upstart" else 200_000_000)
    )
    return min_val <= val <= max_val


def _extract_blocked_lock_guard_status(decision: dict[str, Any]) -> str | None:
    """提取决策字典中命中 #22 失败关闭门控的 lock_guard_status（rejected 优先于 needs_consensus）。"""
    containers: list[dict[str, Any]] = [decision]
    for key in ("prediction", "final_bid", "clue_buy", "clue_auction"):
        sub = decision.get(key)
        if isinstance(sub, dict):
            containers.append(sub)
    found_needs_consensus = False
    for obj in containers:
        for field in ("lock_guard_status", "box_clue_guard_status"):
            raw = obj.get(field)
            if raw is None or isinstance(raw, bool):
                continue
            norm = str(raw).strip().lower()
            if norm == "rejected":
                return "rejected"
            if norm == "needs_consensus":
                found_needs_consensus = True
    return "needs_consensus" if found_needs_consensus else None


def is_decision_trade_blocked(decision: dict[str, Any] | None) -> tuple[bool, str]:
    """端到端交易许可闸门（4B + #22 lock_guard）：显式 trade_allowed=False、bounds_only 或锁守阻塞强制禁止任何新增交易。"""
    if not isinstance(decision, dict):
        return False, ""
    lg_blocked = _extract_blocked_lock_guard_status(decision)
    if lg_blocked in LOCK_GUARD_BLOCKED_STATUSES:
        pred_sub = decision.get("prediction") if isinstance(decision.get("prediction"), dict) else {}
        fb_sub = decision.get("final_bid") if isinstance(decision.get("final_bid"), dict) else {}
        default_msg = (
            "预测器触发盒级线索/极端高估熔断(lock_guard_status=rejected)，禁止交易"
            if lg_blocked == "rejected"
            else "预测器高价值识别待多帧共识(lock_guard_status=needs_consensus)，禁止交易"
        )
        reason = str(
            decision.get("trade_block_reason")
            or pred_sub.get("trade_block_reason")
            or fb_sub.get("trade_block_reason")
            or fb_sub.get("stop_reason")
            or default_msg
        )
        return True, reason
    if decision.get("trade_allowed") is False:
        reason = str(
            decision.get("trade_block_reason")
            or (decision.get("final_bid") or {}).get("stop_reason")
            or (decision.get("final_bid") or {}).get("reason")
            or "预测器禁止交易(trade_allowed=False)"
        )
        return True, reason
    pred = decision.get("prediction")
    if isinstance(pred, dict):
        if pred.get("trade_allowed") is False:
            return True, str(pred.get("trade_block_reason") or "预测器后验不可交易(trade_allowed=False)")
        if str(pred.get("posterior_kind") or "").strip().lower() == "bounds_only":
            return True, "预测器仅存在数学边界(bounds_only)，禁止交易"
    if str(decision.get("posterior_kind") or "").strip().lower() == "bounds_only":
        return True, "预测器仅存在数学边界(bounds_only)，禁止交易"
    fb = decision.get("final_bid")
    if isinstance(fb, dict) and fb.get("trade_allowed") is False:
        return True, str(fb.get("trade_block_reason") or fb.get("stop_reason") or "终局禁止交易(trade_allowed=False)")
    return False, ""


def compute_exact_dividend(actual_value: int, winner_cost: int) -> int:
    """精确整数败方 25% 分红公式（3C.5）：D = max(0, winning_bid - settled_value) // 4。"""
    if winner_cost <= 0 or actual_value <= 0:
        return 0
    return max(0, int(winner_cost) - int(actual_value)) // 4


def _extract_rescue_status(decision: dict[str, Any]) -> str:
    """提取决策字典中的 rescue_status（\"none\" | \"pending\" | \"completed\" | \"exhausted\"）。"""
    containers: list[dict[str, Any]] = [decision]
    for key in ("final_bid", "prediction"):
        sub = decision.get(key)
        if isinstance(sub, dict):
            containers.append(sub)
    for obj in containers:
        raw = obj.get("rescue_status")
        if raw is None or isinstance(raw, bool):
            continue
        norm = str(raw).strip().lower()
        if norm:
            return norm
    return ""


def is_decision_rescue_pending(decision: dict[str, Any] | None) -> tuple[bool, str]:
    """判断预测器是否处于后台深度救援等待态（rescue_status == \"pending\" 或 refreshing 伴随 hold/rescue_pending）。

    该状态为权威暂态等待：必须继续轮询等待救援结果，严禁半程超时降级为 None/ref_min/base_cap，
    且严禁提前锁死终局停手标志 `_final_bid_stop_locked`。
    """
    if not isinstance(decision, dict):
        return False, ""
    pred = decision.get("prediction") if isinstance(decision.get("prediction"), dict) else {}
    fb = decision.get("final_bid") if isinstance(decision.get("final_bid"), dict) else {}

    def _pick_reason() -> str:
        for candidate in (
            fb.get("reason"),
            decision.get("reason"),
            decision.get("trade_block_reason"),
            pred.get("trade_block_reason"),
            fb.get("trade_block_reason"),
            fb.get("stop_reason"),
        ):
            s = str(candidate or "").strip()
            if s:
                return s
        return "预测器后台深度救援模拟中(rescue_status=pending)，继续等待新鲜决策"

    rescue_status = _extract_rescue_status(decision)
    if rescue_status == "pending":
        return True, _pick_reason()
    if rescue_status in ("exhausted", "completed"):
        return False, ""

    refreshing = bool(decision.get("refreshing")) or bool(pred.get("refreshing")) or bool(fb.get("refreshing"))
    if not refreshing:
        return False, ""

    fb_action = str(fb.get("action") or decision.get("action") or "").strip().lower()
    reason_blob = " ".join(
        str(x or "")
        for x in (
            decision.get("reason"),
            decision.get("reason_code"),
            decision.get("trade_block_reason"),
            pred.get("trade_block_reason"),
            fb.get("reason"),
            fb.get("trade_block_reason"),
            fb.get("stop_reason"),
        )
    ).lower()
    if fb_action == "hold" or "rescue_pending" in reason_blob:
        return True, _pick_reason()
    return False, ""


def is_decision_authoritative_stop(decision: dict[str, Any] | None) -> tuple[bool, str]:
    """判断预测器是否下发了权威失败关闭停手指令（严禁半程超时降级回离线 ref_min / base_cap）。

    触发条件（任一满足且非 rescue_pending、非 stale/busy/cached）：
    1. `rescue_status == \"exhausted\"`；
    2. 明确 `trade_allowed == False`（含 `is_decision_trade_blocked`），且非 `refreshing`，
       且 `walk_away_bid <= 0` 或 `walk_away_bid is None`（或 `final_bid` 缺失/action 为 stop/fold）。
    """
    if not isinstance(decision, dict):
        return False, ""
    if is_decision_stale_or_busy(decision):
        return False, ""
    if is_decision_rescue_pending(decision)[0]:
        return False, ""

    pred = decision.get("prediction") if isinstance(decision.get("prediction"), dict) else {}
    fb = decision.get("final_bid") if isinstance(decision.get("final_bid"), dict) else {}
    rescue_status = _extract_rescue_status(decision)
    if rescue_status == "exhausted":
        reason = str(
            fb.get("stop_reason")
            or decision.get("trade_block_reason")
            or pred.get("trade_block_reason")
            or fb.get("trade_block_reason")
            or fb.get("reason")
            or decision.get("reason")
            or "预测器深度救援耗尽(rescue_status=exhausted)，权威停手"
        )
        return True, reason

    refreshing = bool(decision.get("refreshing")) or bool(pred.get("refreshing")) or bool(fb.get("refreshing"))
    if refreshing:
        return False, ""

    blocked, block_reason = is_decision_trade_blocked(decision)
    if not blocked:
        return False, ""

    raw_walk = fb.get("walk_away_bid") if fb else None
    raw_eff_walk = fb.get("effective_walk_away_bid") if fb else None
    walk_non_positive_or_none = (
        raw_walk is None
        or (not isinstance(raw_walk, bool) and int(raw_walk) <= 0)
        or (raw_eff_walk is not None and not isinstance(raw_eff_walk, bool) and int(raw_eff_walk) <= 0)
    )
    fb_action = str(fb.get("action") or decision.get("action") or "").strip().lower()
    if walk_non_positive_or_none or fb_action in ("stop", "fold") or not fb:
        return True, block_reason or "预测器权威禁止交易(trade_allowed=False)，严禁离线降级出价"
    return False, ""


def is_provisional_or_wait_decision(
    decision: dict[str, Any] | None,
    phase: str = "",
) -> tuple[bool, str]:
    """判断预测器决策是否处于暂态（rescue_pending / refreshing / provisional / provisional_stale_posterior）或显式 wait。"""
    if not isinstance(decision, dict):
        return False, ""
    rescue_pending, rescue_reason = is_decision_rescue_pending(decision)
    if rescue_pending:
        return True, rescue_reason
    pred = decision.get("prediction") if isinstance(decision.get("prediction"), dict) else {}
    if bool(decision.get("refreshing")) or bool(pred.get("refreshing")):
        return True, "预测器后验刷新中（refreshing=True），短重试暂不跳过"
    if (
        bool(decision.get("provisional_stale_posterior"))
        or bool(pred.get("provisional_stale_posterior"))
        or bool(decision.get("provisional"))
    ):
        return True, "预测器后验暂态未稳定（provisional），短重试暂不跳过"

    ph = str(phase or decision.get("phase") or "").upper()
    if ph == "CLUE_BUY":
        cb = decision.get("clue_buy") if isinstance(decision.get("clue_buy"), dict) else {}
        act = str(cb.get("action") or "").strip().lower()
        if act == "wait":
            return True, str(cb.get("reason") or "预测器线索评估计算中（action=wait），短重试暂不跳过")
        if bool(cb.get("provisional")) or bool(cb.get("provisional_stale_posterior")):
            return True, str(cb.get("reason") or "预测器线索评估暂态（provisional），短重试暂不跳过")
    elif ph == "CLUE_AUCTION":
        ca = decision.get("clue_auction") if isinstance(decision.get("clue_auction"), dict) else {}
        act = str(ca.get("action") or "").strip().lower()
        if act == "wait":
            return True, str(ca.get("reason") or "预测器抢拍评估计算中（action=wait）")
        if bool(ca.get("provisional")) or bool(ca.get("provisional_stale_posterior")):
            return True, str(ca.get("reason") or "预测器抢拍评估暂态（provisional）")
    elif ph == "FINAL_BID":
        fb = decision.get("final_bid") if isinstance(decision.get("final_bid"), dict) else {}
        if bool(fb.get("provisional")) or bool(fb.get("provisional_stale_posterior")) or bool(fb.get("refreshing")):
            return True, str(fb.get("reason") or "预测器终局评估暂态（provisional/refreshing）")
    return False, ""


def is_legacy_final_bid_protocol(
    decision: dict[str, Any] | None,
    final_bid: dict[str, Any] | None = None,
) -> bool:
    """仅当响应明确属于无 `contract_version` 且无 `final_bid.action`（且无 W/target 字段）的历史旧协议时返回 True。"""
    if not isinstance(decision, dict):
        return False
    if decision.get("contract_version") is not None:
        return False
    fb = (
        final_bid
        if isinstance(final_bid, dict)
        else (decision.get("final_bid") if isinstance(decision.get("final_bid"), dict) else None)
    )
    if not isinstance(fb, dict):
        return False
    if str(fb.get("action") or "").strip():
        return False
    if (
        "walk_away_bid" in fb
        or "effective_walk_away_bid" in fb
        or "target_bid" in fb
    ):
        return False
    return fb.get("recommended_cap") is not None


def is_decision_same_match_round_phase(
    decision: dict[str, Any] | None,
    *,
    expected_phase: str,
    expected_round: int = 0,
    expected_match_epoch: int | None = None,
    expected_session_id: str | None = None,
    expected_match_seq: int | None = None,
) -> tuple[bool, str]:
    """校验预测器决策是否归属于当前局、当前回合、当前阶段（防止跨局/跨回合/跨阶段复用）。"""
    if not isinstance(decision, dict):
        return True, ""
    dec_phase = str(decision.get("phase") or "").strip().upper()
    exp_phase = str(expected_phase or "").strip().upper()
    if dec_phase and exp_phase and dec_phase != exp_phase:
        return False, f"决策阶段不匹配({dec_phase} != {exp_phase})"

    raw_dec_round = decision.get("round_num")
    if raw_dec_round is not None and not isinstance(raw_dec_round, bool) and int(expected_round or 0) > 0:
        try:
            dec_round = int(raw_dec_round)
        except (TypeError, ValueError):
            return False, f"决策回合字段非法({raw_dec_round!r})"
        if dec_round > 0 and dec_round != int(expected_round):
            return False, f"决策回合不匹配(R{dec_round} != R{int(expected_round)})"

    raw_dec_epoch = decision.get("match_epoch")
    if (
        expected_match_epoch is not None
        and raw_dec_epoch is not None
        and not isinstance(raw_dec_epoch, bool)
    ):
        try:
            if int(raw_dec_epoch) != int(expected_match_epoch):
                return False, f"决策局次不匹配(match_epoch={raw_dec_epoch} != {expected_match_epoch})"
        except (TypeError, ValueError):
            return False, f"决策局次字段非法({raw_dec_epoch!r})"

    dec_sess = str(decision.get("plugin_session_id") or "").strip()
    exp_sess = str(expected_session_id or "").strip()
    if exp_sess and dec_sess and dec_sess != exp_sess:
        return False, "决策会话 ID 不匹配"

    raw_dec_seq = decision.get("plugin_match_seq")
    if (
        expected_match_seq is not None
        and int(expected_match_seq) > 0
        and raw_dec_seq is not None
        and not isinstance(raw_dec_seq, bool)
    ):
        try:
            dec_seq = int(raw_dec_seq)
        except (TypeError, ValueError):
            return False, f"决策对局序号非法({raw_dec_seq!r})"
        if dec_seq > 0 and dec_seq != int(expected_match_seq):
            return False, f"决策对局序号不匹配(seq={dec_seq} != {int(expected_match_seq)})"

    return True, ""


def _resolve_walk_away_ceiling(
    decision: dict[str, Any],
    fb: dict[str, Any],
) -> tuple[str, int | None, str]:
    """统一解析终局放弃线三态：返回 (status, ceiling, reason)。

    status 取值：
    - "explicit_zero": `walk_away_bid <= 0` 或 `effective_walk_away_bid <= 0`（任何一方为 0 均严格停手，绝不互相覆盖）
    - "missing": 非旧协议下缺失有效放弃线（None），严格等待，绝不退回 `target_bid` 或 `recommended_cap`
    - "positive": 有效正放弃线，取 `min(W, effective_W)`（两者均给出时）
    - "legacy": 明确识别的历史旧协议响应（无 `contract_version`、无 `action`、无 W/target 字段）
    """
    raw_walk = fb.get("walk_away_bid")
    raw_eff_walk = fb.get("effective_walk_away_bid")

    # 显式零放弃线最高优先级：effective_walk_away_bid 绝不可覆盖 walk_away_bid == 0，反之亦然
    if raw_walk is not None and not isinstance(raw_walk, bool):
        w_val = int(raw_walk)
        if w_val <= 0:
            return (
                "explicit_zero",
                0,
                str(fb.get("stop_reason") or fb.get("reason") or "预测器放弃线为 0，明确停手"),
            )
    else:
        w_val = None

    if raw_eff_walk is not None and not isinstance(raw_eff_walk, bool):
        ew_val = int(raw_eff_walk)
        if ew_val <= 0:
            return (
                "explicit_zero",
                0,
                str(fb.get("stop_reason") or fb.get("reason") or "预测器有效放弃线为 0，明确停手"),
            )
    else:
        ew_val = None

    if is_legacy_final_bid_protocol(decision, fb):
        return "legacy", None, ""

    has_contract_ver = decision.get("contract_version") is not None
    has_walk_key = "walk_away_bid" in fb
    has_eff_walk_key = "effective_walk_away_bid" in fb

    if has_contract_ver:
        if w_val is None or ew_val is None:
            return (
                "missing",
                None,
                str(fb.get("reason") or "新版契约缺失 walk_away_bid/effective_walk_away_bid(None)，严格等待"),
            )
        return "positive", min(w_val, ew_val), ""

    # 非旧协议且未携带 contract_version：显式传入 None 或双缺失均视作 W 缺失，绝不退回 target_bid/recommended_cap
    if (has_walk_key and w_val is None) or (has_eff_walk_key and ew_val is None) or (w_val is None and ew_val is None):
        return (
            "missing",
            None,
            str(fb.get("reason") or "预测器放弃线缺失(None)，严格等待，不得回退 target_bid 或 recommended_cap"),
        )

    if w_val is not None and ew_val is not None:
        return "positive", min(w_val, ew_val), ""
    return "positive", int(w_val if w_val is not None else ew_val), ""


class CommandType(str, Enum):
    """状态机发往控制器的原子/组合操作指令枚举。"""

    WAIT = "wait"
    OPEN_AGENT_SELECT = "open_agent_select"
    SELECT_ARENA_AND_MATCH = "select_arena_and_match"
    RESPOND_MATCH_POPUP = "respond_match_popup"
    CONFIRM_AGENT = "confirm_agent"
    BUY_CLUE_SLOT = "buy_clue_slot"
    SKIP_CLUE_STAGE = "skip_clue_stage"
    CONFIRM_CLUE_SKIP = "confirm_clue_skip"
    BID_CLUE_AUCTION = "bid_clue_auction"
    TRIGGER_EARLY_AUCTION = "trigger_early_auction"
    CONFIRM_EARLY_AUCTION = "confirm_early_auction"
    DISMISS_IN_MATCH_POPUP = "dismiss_in_match_popup"
    DISMISS_PLAYER_DETAIL = "dismiss_player_detail"
    DISMISS_KICKED_RETURN_POPUP = "dismiss_kicked_return_popup"
    DISMISS_ROOM_ERROR_POPUP = "dismiss_room_error_popup"
    SUBMIT_MIN_BID = "submit_min_bid"
    HOLD_OR_EAT_DIVIDEND = "hold_or_eat_dividend"
    CONFIRM_SETTLEMENT_NEXT = "confirm_settlement_next"
    CONFIRM_REWARD_SELECT_NEXT = "confirm_reward_select_next"
    CONFIRM_REWARD_MODAL = "confirm_reward_modal"
    CONFIRM_COIN_REWARD = "confirm_coin_reward"
    FAIL_STOP = "fail_stop"


@dataclass(frozen=True)
class ShopClueCard:
    """一条龙从右侧面板高可信 OCR 提取的候选线索卡（购买/抢拍通用）。"""

    slot: int
    text: str
    cost: int
    is_leading: bool = False
    disabled: bool = False
    expired: bool = False
    purchased: bool = False

    def to_bridge_dict(self) -> dict[str, Any]:
        return {
            "slot": self.slot,
            "text": self.text,
            "cost": self.cost,
            "is_leading": self.is_leading,
            "disabled": self.disabled,
            "expired": self.expired,
            "purchased": self.purchased,
        }


@dataclass(frozen=True)
class FinalBidSnapshot:
    """终局出价阶段从右侧面板 OCR 提取的报价快照（含各席位报价与 4 态卡芙卡动向）。"""

    highest_bid: int
    my_bid: int
    is_leading: bool
    bid_chances_left: int | None
    seat_bids: tuple[tuple[int, int], ...] = ()
    kafka_seat: int | None = None
    kafka_has_bid: bool = False
    kafka_status: str = KafkaStatus.UNKNOWN.value


@dataclass(frozen=True)
class BidIntent:
    """终局出价前生成的不可变执行意图（3A 失败关闭草稿回读契约）。"""

    session_id: str
    match_seq: int
    decision_id: str
    issued_at: float
    expires_at: float
    current_highest_bid: int
    intended_bid: int
    max_allowed_bid: int
    walk_away_bid: int = 0
    recommended_cap: int = 0
    hard_cap: int = 0
    recommended_button: str = "min_bid"
    remaining_slots: int | None = None
    arena_key: str = "upstart"
    target_bid: int = 0
    strict_target_auth: bool = False


@dataclass(frozen=True)
class SettlementSnapshot:
    """结算画面提取的胜负、25% 败方分红与盈亏快照。"""

    won: bool
    dividend_triggered: bool
    actual_value: int
    winner_cost: int
    net_delta: int
    value_verified: bool = True


@dataclass(frozen=True)
class BoardQuickStats:
    """轻量 12×10 盘面 HSV 快扫统计（耗时 < 3ms，用于辅助判断是否白嫖出大货）。"""

    red_cells: int = 0
    gold_cells: int = 0
    purple_cells: int = 0
    revealed_cells: int = 0


@dataclass(frozen=True)
class FrameObservation:
    """单帧统一感知结果（由视觉/OCR层产出，传给纯函数策略引擎）。"""

    phase: str
    round_num: int = 0
    countdown_sec: int | None = None
    lobby_coins: int | None = None
    lobby_equipped_agent: str | None = None
    early_bid_triggered: bool = False
    ref_min: int = 0
    ref_max: int = 0
    final_bid: FinalBidSnapshot | None = None
    settlement: SettlementSnapshot | None = None
    board_stats: BoardQuickStats = BoardQuickStats()
    player1_ready: bool = False
    continue_btn_enabled: bool = True
    shop_clues: tuple[ShopClueCard, ...] = ()
    awarded_private_clues: tuple[str, ...] = ()
    bought_clue_this_round: bool = False
    shop_quota_used: int | None = None
    shop_quota_max: int | None = None
    skill_triggered: bool = False
    predictor_decision: dict[str, Any] | None = None


class DecisionStabilityGate:
    """竞拍决策稳态门控器：在剩余时间充足（>=5s）时，要求模型推荐连续维持 1.6s 以上才放行，且同一条件仅执行输出一次。"""

    def __init__(
        self,
        *,
        dwell_seconds: float = 1.6,
        min_countdown_for_dwell: int = 5,
        min_consistent_hits: int = 2,
    ) -> None:
        self.dwell_seconds = max(0.5, float(dwell_seconds))
        self.min_countdown_for_dwell = max(1, int(min_countdown_for_dwell))
        self.min_consistent_hits = max(1, int(min_consistent_hits))
        self._pending_sig: tuple[Any, ...] | None = None
        self._pending_since: float = 0.0
        self._pending_hits: int = 0
        self._last_executed_sig: tuple[Any, ...] | None = None
        self._last_phase_round: tuple[str, int] = ("", -1)

    def reset(self) -> None:
        self._pending_sig = None
        self._pending_since = 0.0
        self._pending_hits = 0
        self._last_executed_sig = None
        self._last_phase_round = ("", -1)

    def on_phase_or_round_change(self, phase: str, round_num: int) -> None:
        key = (phase, round_num)
        if key != self._last_phase_round:
            self._last_phase_round = key
            self._pending_sig = None
            self._pending_since = 0.0
            self._pending_hits = 0
            self._last_executed_sig = None

    def clear_pending(self) -> None:
        self._pending_sig = None
        self._pending_since = 0.0
        self._pending_hits = 0

    def mark_executed(self, signature: tuple[Any, ...]) -> None:
        """仅在真实确认点击成功返回 True 后提交执行标记，避免失败点击锁死同价位重试。"""
        self._last_executed_sig = signature
        self.clear_pending()

    def release_execution(self, signature: tuple[Any, ...] | None = None) -> None:
        """草稿复核或点击失败时释放待提交标记。"""
        if signature is None or self._last_executed_sig == signature:
            self._last_executed_sig = None
        self.clear_pending()

    def evaluate(
        self,
        signature: tuple[Any, ...],
        countdown_sec: int | None,
        now: float,
        *,
        commit_on_execute: bool = True,
    ) -> tuple[str, float]:
        """评估候选执行指令：返回 (status, elapsed_sec)。

        status 取值：
        - "already_executed": 同一条件已触发过一次，静默忽略，不重复输出与点击
        - "holding_first": 首次捕获候选指令，开始蓄力计时
        - "holding": 候选指令维持中但尚未达到 dwell_seconds，继续静默等待
        - "execute": 满足稳态维持时长（或倒计时 < 5s 紧急放行），允许执行并输出一次
        """
        if signature == self._last_executed_sig:
            return "already_executed", 0.0

        urgent = countdown_sec is not None and 0 < countdown_sec < self.min_countdown_for_dwell
        if urgent:
            if commit_on_execute:
                self._last_executed_sig = signature
                self.clear_pending()
            return "execute", 0.0

        if signature != self._pending_sig:
            self._pending_sig = signature
            self._pending_since = now
            self._pending_hits = 1
            return "holding_first", 0.0

        self._pending_hits += 1
        elapsed = max(0.0, now - self._pending_since)
        if elapsed >= self.dwell_seconds and self._pending_hits >= self.min_consistent_hits:
            if commit_on_execute:
                self._last_executed_sig = signature
                self.clear_pending()
            return "execute", elapsed
        return "holding", elapsed


@dataclass(frozen=True)
class ActionInstruction:
    """策略层输出给执行层的明确指令。"""

    command: CommandType
    reason: str
    wait_seconds: float = 1.0
    cooldown_seconds: float = 0.0
    target_text: str = ""
    target_area: str = ""
    dynamic_bid_cap: int = 0
    slot: int = 0
    recommended_button: str = ""
    target_bid: int = 0


ARENA_DISPLAY_NAMES: dict[str, str] = {
    "public": "大众场",
    "upstart": "新贵场",
    "tycoon": "富豪场",
}

ARENA_AREA_MAP: dict[str, str] = {
    "public": "大厅-大众场卡片",
    "upstart": "大厅-新贵场卡片",
    "tycoon": "大厅-富豪场卡片",
}

# 全部 12 位正式代理人选人 OCR 匹配关键词
AGENT_OCR_NAMES: dict[str, str] = {
    "yeshunguang": "叶瞬光",
    "nicole": "妮可",
    "miyabi": "雅",
    "wanzhou": "挽昼",
    "remiel": "蕾米埃尔",
    "lumiere": "露米埃尔",
    "vivian": "薇薇安",
    "kafka": "卡芙卡",
    "nangongyu": "南宫羽",
    "peloyis": "佩洛伊斯",
    "ellen": "艾莲",
    "severian": "赛维里安",
    "fiona": "菲欧妮",
}

# 大厅右侧头像上方黄色技能徽章 -> 代理人 ID（可直接识别当前已装备角色，无需误点切换）
AGENT_SKILL_BADGES: dict[str, str] = {
    "品类揭示": "yeshunguang",
    "轮廓透视": "nicole",
    "逐级揭示": "miyabi",
    "高阶线索": "wanzhou",
    "品质全显": "remiel",
    "预知洞察": "vivian",
    "Z级检测": "kafka",
    "贵重检测": "nangongyu",
    "免费线索": "peloyis",
    "收藏揭示": "ellen",
    "额外揭示": "severian",
    "额外线索": "fiona",
}


def detect_lobby_equipped_agent(ocr_texts: list[str]) -> str | None:
    """通过技能徽章文本识别代理人 ID（冲突、模糊或雅/叶互斥语义混杂时一律返回 None）。"""
    cleaned = [str(t).strip() for t in ocr_texts if str(t).strip()]
    if not cleaned:
        return None
    joined = " ".join(cleaned)
    matched: set[str] = set()
    for badge, agent_id in AGENT_SKILL_BADGES.items():
        if badge in joined:
            matched.add(agent_id)
    if len(matched) != 1:
        return None
    candidate = next(iter(matched))
    # 明确隔离星见雅（逐级揭示）与叶瞬光（品类揭示），出现跨角色冲突词一律拒识返回未知
    if candidate == "yeshunguang" and any(k in joined for k in ("逐级揭示", "逐级", "星见雅")):
        return None
    if candidate == "miyabi" and any(k in joined for k in ("品类揭示", "品类", "叶瞬光")):
        return None
    return candidate


def detect_lobby_equipped_agent_from_ocr_map(
    ocr_map: dict[str, Any],
    *,
    img_w: int = 1920,
    img_h: int = 1080,
    badge_rect_1080: tuple[int, int, int, int] = ROI_LOBBY_SKILL_BADGE_1080,
    allow_text_fallback: bool = True,
) -> str | None:
    """限定大厅右侧技能徽章 ROI 提取已装备代理人，屏蔽全屏干扰词与雅/叶混淆。"""
    if not ocr_map or img_w <= 0 or img_h <= 0:
        return None
    sx, sy = 1920.0 / float(img_w), 1080.0 / float(img_h)
    x0, y0, x1, y1 = badge_rect_1080
    roi_texts: list[str] = []
    raw_texts: list[str] = []
    has_any_coords = False
    for text, mrl in ocr_map.items():
        clean = str(text).strip()
        if not clean:
            continue
        raw_texts.append(clean)
        if mrl is None:
            continue
        results = getattr(mrl, "results", None)
        if not results:
            max_r = getattr(mrl, "max", None)
            results = [max_r] if max_r is not None else []
        for res in results:
            c = getattr(res, "center", None)
            if c is None:
                continue
            has_any_coords = True
            cx, cy = float(c.x) * sx, float(c.y) * sy
            if x0 <= cx <= x1 and y0 <= cy <= y1:
                roi_texts.append(clean)
    if has_any_coords:
        return detect_lobby_equipped_agent(roi_texts)
    if allow_text_fallback:
        return detect_lobby_equipped_agent(raw_texts)
    return None


def detect_in_match_p1_skill_badge(
    ocr_map: dict[str, Any],
    *,
    img_w: int = 1920,
    img_h: int = 1080,
    badge_rect_1080: tuple[int, int, int, int] = ROI_IN_MATCH_P1_SKILL_BADGE_1080,
) -> str | None:
    """严格限定局内 1P 左侧技能徽章 ROI 识别本人装备角色，禁止全屏文本回退。"""
    return detect_lobby_equipped_agent_from_ocr_map(
        ocr_map,
        img_w=img_w,
        img_h=img_h,
        badge_rect_1080=badge_rect_1080,
        allow_text_fallback=False,
    )
# 1080p 线索卡位垂直区间（与 vision_scanner.ROI_CLUE_SLOT_BANDS_1080 一致）
_SLOT_Y_BANDS_1080: tuple[tuple[int, int, int], ...] = (
    (1, 225, 458),
    (2, 458, 682),
    (3, 682, 908),
)


def parse_currency_value(raw_text: str) -> int | None:
    """解析游戏内各类金额写法，支持千分位逗号以及 K / M / 万 缩写。"""
    cleaned = raw_text.strip().replace(",", "").replace(" ", "")
    m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*([kKmM万])?", cleaned)
    if not m:
        return None
    try:
        num = float(m.group(1))
    except ValueError:
        return None
    unit = (m.group(2) or "").upper()
    if unit == "K":
        num *= 1_000.0
    elif unit == "M":
        num *= 1_000_000.0
    elif unit == "万":
        num *= 10_000.0
    return int(round(num))


def parse_ref_range_from_header(header_texts: list[str]) -> tuple[int, int]:
    """从棋盘正上方「参考估值 L ~ U」区域提取 (ref_min, ref_max)。"""
    joined = " ".join(header_texts)
    m_range = re.search(
        r"(\d[\d,\.]*\s*[kKmM万]?)\s*[~\-～]\s*(\d[\d,\.]*\s*[kKmM万]?)",
        joined,
    )
    if m_range:
        v1 = parse_currency_value(m_range.group(1))
        v2 = parse_currency_value(m_range.group(2))
        if v1 is not None and v2 is not None:
            return min(v1, v2), max(v1, v2)

    candidates: list[int] = []
    for token in re.findall(r"\d[\d,\.]*\s*[kKmM万]?", joined):
        val = parse_currency_value(token)
        if val is not None and val >= 300:
            candidates.append(val)
    if len(candidates) >= 2:
        return min(candidates), max(candidates)
    if len(candidates) == 1:
        return candidates[0], 0
    return 0, 0


def parse_ref_min_from_header(header_texts: list[str]) -> int:
    """从棋盘正上方「参考估值 L ~ U」区域提取绝对准确的最低下限 ref_min。"""
    return parse_ref_range_from_header(header_texts)[0]


def parse_countdown_seconds(raw_text: str) -> int | None:
    """解析顶部中央圆形倒计时数字（0~60 秒）。"""
    m = re.search(r"(?<!\d)(\d{1,2})(?!\d)", raw_text.strip())
    if not m:
        return None
    val = int(m.group(1))
    return val if 0 <= val <= 60 else None


def parse_private_clue_cards_from_ocr(
    ocr_map: dict[str, Any],
    img_w: int = 1920,
    img_h: int = 1080,
) -> tuple[str, ...]:
    """从右侧 3 张卡位提取「抢拍获赠私密线索」的真实线索内容（无需点开「已有线索」）。"""
    if not ocr_map or img_w <= 0 or img_h <= 0:
        return ()
    sx, sy = 1920.0 / float(img_w), 1080.0 / float(img_h)
    boxes: list[tuple[float, float, str]] = []
    for text, mrl in ocr_map.items():
        clean = str(text).strip()
        if not clean:
            continue
        results = getattr(mrl, "results", None)
        if not results:
            max_r = getattr(mrl, "max", None)
            results = [max_r] if max_r is not None else []
        for res in results:
            c = getattr(res, "center", None)
            if c is None:
                continue
            cx, cy = float(c.x) * sx, float(c.y) * sy
            if cx >= 1320.0 and 220.0 <= cy <= 915.0:
                boxes.append((cx, cy, clean))

    if not boxes:
        return ()

    header_tokens = ("抢拍获赠私密线索", "获赠私密线索", "私密线索", "CLUE", "已有线索", "继续")
    clues: list[str] = []
    for _slot, y0, y1 in _SLOT_Y_BANDS_1080:
        band = sorted(
            [(cx, cy, txt) for cx, cy, txt in boxes if y0 <= cy < y1],
            key=lambda t: (t[1], t[0]),
        )
        if not band:
            continue
        parts: list[str] = []
        for _cx, _cy, txt in band:
            if any(ht in txt for ht in header_tokens) and len(txt) <= 12:
                continue
            if re.fullmatch(r"[+★☆\*!！]+", txt):
                continue
            parts.append(txt)
        merged = "".join(parts).strip()
        if len(merged) >= 5:
            clues.append(merged)
    return tuple(clues)


def parse_shop_clue_cards_from_ocr(
    ocr_map: dict[str, Any],
    img_w: int = 1920,
    img_h: int = 1080,
    leading_slots: set[int] | tuple[int, ...] = (),
) -> tuple[ShopClueCard, ...]:
    """直接复用 OneDragon 整帧 OCR 结果，零额外 OCR 耗时提取右侧 1~3 张候选线索卡。"""
    if not ocr_map or img_w <= 0 or img_h <= 0:
        return ()
    sx, sy = 1920.0 / float(img_w), 1080.0 / float(img_h)
    lead_set = set(leading_slots)

    # 收集右侧面板文本盒 (x1080, y1080, text)
    boxes: list[tuple[float, float, str]] = []
    for text, mrl in ocr_map.items():
        clean = str(text).strip()
        if not clean:
            continue
        results = getattr(mrl, "results", None)
        if not results:
            max_r = getattr(mrl, "max", None)
            results = [max_r] if max_r is not None else []
        for res in results:
            c = getattr(res, "center", None)
            if c is None:
                continue
            cx, cy = float(c.x) * sx, float(c.y) * sy
            if cx >= 1320.0 and 220.0 <= cy <= 915.0:
                boxes.append((cx, cy, clean))

    if not boxes:
        return ()

    cards: list[ShopClueCard] = []
    skip_tokens = {"BUY", "BID", "购买", "竞价", "CLUE", "已有线索", "继续"}
    expired_tokens = ("已结束", "竞拍结束", "已成交", "已流拍")
    purchased_tokens = ("已购买", "已获得")
    disabled_tokens = ("已达上限", "已购买", "已获得", "售罄")
    leading_tokens = ("已领先", "当前已是最高", "已是最高", "最高出价")

    for slot, y0, y1 in _SLOT_Y_BANDS_1080:
        band = sorted(
            [(cx, cy, txt) for cx, cy, txt in boxes if y0 <= cy < y1],
            key=lambda t: (t[1], t[0]),
        )
        if not band:
            continue
        desc_parts: list[str] = []
        cost_val: int | None = None
        is_disabled = False
        is_expired = False
        is_purchased = False
        is_leading_ocr = False
        mid_y = y0 + (y1 - y0) * 0.56
        for _cx, cy, txt in band:
            if any(lt in txt for lt in leading_tokens):
                is_leading_ocr = True
                continue
            if any(et in txt for et in expired_tokens):
                is_expired = True
                is_disabled = True
                continue
            if any(pt in txt for pt in purchased_tokens):
                is_purchased = True
                is_disabled = True
                continue
            if any(dt in txt for dt in disabled_tokens):
                is_disabled = True
                continue
            if txt in skip_tokens or re.fullmatch(r"[+★☆\*]+", txt):
                continue
            if re.fullmatch(r"[1-4]P", txt, re.IGNORECASE):
                continue
            # 价格区域位于卡片下半部
            num_cand = re.sub(r"^[^0-9]+", "", txt)
            if cy >= mid_y and re.fullmatch(r"[\d,\.\s]+[kKmM万]?", num_cand):
                parsed = parse_currency_value(num_cand)
                if parsed is not None and 100 <= parsed <= 2_000_000:
                    # 抢拍阶段同一卡位可能同时显示「当前最高价 2,800」和「下一口竞价 4,200」
                    # 取较大值作为当前点击「竞价」需支付的实时价格
                    if cost_val is None or parsed > cost_val:
                        cost_val = parsed
                    continue
            desc_parts.append(txt)

        desc = "".join(desc_parts).strip()
        if len(desc) >= 4:
            cards.append(
                ShopClueCard(
                    slot=slot,
                    text=desc,
                    cost=cost_val if cost_val is not None else 1_000,
                    is_leading=(slot in lead_set or is_leading_ocr),
                    disabled=is_disabled,
                    expired=is_expired,
                    purchased=is_purchased,
                )
            )
    return tuple(cards)


KICKED_RETURN_POPUP_KEYWORDS: tuple[str, ...] = (
    "其他设备登录",
    "已在其他设备",
    "账号已在其他",
    "连接已断开",
    "连接断开",
    "断开连接",
    "返回登录",
    "网络断开",
    "网络连接异常",
    "重新登录",
    "登录已失效",
)
KICKED_RETURN_BUTTON_KEYWORDS: tuple[str, ...] = ("返回", "确认", "确定")

ROOM_ERROR_POPUP_KEYWORDS: tuple[str, ...] = (
    "房间出现问题",
    "双端不一致",
    "房间异常",
    "房间已解散",
    "房间已关闭",
    "房间状态异常",
    "房间信息异常",
    "房间不存在",
    "进入房间失败",
    "对局已解散",
    "数据不一致",
)
ROOM_ERROR_BUTTON_KEYWORDS: tuple[str, ...] = ("返回", "返回大厅", "确定", "确认")
_ACTIVE_IN_MATCH_GUARD_TOKENS: tuple[str, ...] = (
    "最终拍卖",
    "出价阶段",
    "我的出价",
    "最低出价",
    "请提高出价",
    "线索购买",
    "线索拍卖",
    "抢拍阶段",
    "线索公示",
    "公共线索",
    "线索展示",
    "参考估值",
    "抢拍获赠私密线索",
    "获赠私密线索",
    "私密线索",
    "本轮已购",
)


def is_room_error_popup(ocr_texts: list[str]) -> bool:
    """判断整帧 OCR 是否为「房间出现问题 / 双端不一致」等房间异常弹窗（Issue #10）。

    要求同时命中：
    1. 房间异常/双端不一致语义特征（直接短语或「房间+出现问题/异常/不一致/已解散」或「双端+不一致」组合）；
    2. 独立的按钮级文本（「返回」「返回大厅」「确定」「确认」，长度 <= 6）。
    """
    cleaned = [str(t).strip() for t in ocr_texts if str(t).strip()]
    if not cleaned:
        return False
    joined = " ".join(cleaned)
    semantic_hit = (
        any(k in joined for k in ROOM_ERROR_POPUP_KEYWORDS)
        or (
            "房间" in joined
            and any(k in joined for k in ("出现问题", "异常", "不一致", "已解散", "失效", "关闭"))
        )
        or ("双端" in joined and "不一致" in joined)
    )
    if not semantic_hit:
        return False
    has_button = any(
        s in ROOM_ERROR_BUTTON_KEYWORDS
        or (len(s) <= 6 and any(btn in s for btn in ("返回", "确定", "确认")))
        for s in cleaned
    )
    return has_button


def is_kicked_or_disconnected_popup(ocr_texts: list[str]) -> bool:
    """判断整帧 OCR 是否为双端顶号 / 断线 / 返回登录提示弹窗。

    要求同时命中：
    1. 顶号/断线语义关键词（如「其他设备登录」「已在其他设备」「连接已断开」「返回登录」「网络断开」「重新登录」）；
    2. 独立的按钮级文本（「返回」「返回登录」「确认」「确定」，长度 <= 6，避免仅凭正文里的「返回登录」误触发）。
    """
    cleaned = [str(t).strip() for t in ocr_texts if str(t).strip()]
    if not cleaned:
        return False
    joined = " ".join(cleaned)
    if not any(k in joined for k in KICKED_RETURN_POPUP_KEYWORDS):
        return False
    has_button = any(
        s in ("返回", "返回登录", "确认", "确定")
        or (len(s) <= 6 and any(btn in s for btn in KICKED_RETURN_BUTTON_KEYWORDS))
        for s in cleaned
    )
    return has_button


def detect_phase_and_round(ocr_texts: list[str]) -> tuple[str, int]:
    """根据整帧 OCR 文本精确判断当前界面阶段与回合数。

    返回阶段枚举：
    - CLUE_CONFIRM_MODAL: 放弃线索二次确认弹窗
    - REWARD_SELECT: 选物放入研究站仓库
    - SETTLEMENT: 结算画面
    - MATCH_POPUP: 匹配成功等待全员准备弹窗
    - CHAR_SELECT: 角色选择界面
    - FINAL_BID: 最终拍卖出价阶段
    - CLUE_BUY: 个人「线索购买」阶段
    - CLUE_AUCTION: 「线索拍卖 / 抢拍阶段」
    - CLUE_WAIT: 公共线索/线索公示/动画等非交互等待态
    - LOBBY: 拍卖大亨选场大厅
    - ACTIVITY_HUB: F2 活动/贝果计划入口页面
    - UNKNOWN: 过渡/加载/其他页面
    """
    joined = " ".join(ocr_texts)
    round_num = 0
    m_rd = re.search(r"第\s*([1-4])\s*(?:/4)?\s*回合", joined)
    if m_rd:
        round_num = int(m_rd.group(1))

    # 0. 局内弹窗 / 误点头像玩家详情 / 提前抢拍金色横幅（必须在 FINAL_BID/UNKNOWN 之前识别，杜绝误判退局）
    if any(k in joined for k in ("当前已是最高出价", "已达出价上限")) and any(
        k in joined for k in ("确定", "确认")
    ):
        return "IN_MATCH_CONFIRM_POPUP", round_num

    if any(k in joined for k in ("玩家详情", "更多操作")) or re.search(
        r"UID\s*[:：]", joined, re.IGNORECASE
    ):
        return "PLAYER_DETAIL_POPUP", round_num

    if any(k in joined for k in ("抢拍者", "即将进入终拍", "即将进入最终拍卖")):
        return "EARLY_RUSH_BANNER", round_num

    # 1. 二次确认弹窗：战利品选物未选确认 vs 提前竞拍确认 vs 放弃线索确认
    if (
        "取消" in joined
        and any(k in joined for k in ("确认", "确定"))
        and "匹配成功" not in joined
    ):
        if any(k in joined for k in ("未选择", "研究站", "仓库", "转化为竞拍硬币")):
            return "REWARD_CONFIRM_MODAL", 4
        if any(k in joined for k in ("提前竞拍", "提前拍卖", "抢拍", "进入终拍", "进入最终拍卖")):
            return "EARLY_RUSH_CONFIRM_MODAL", round_num
        if any(k in joined for k in ("未购买", "放弃", "跳过", "线索", "继续")):
            return "CLUE_CONFIRM_MODAL", round_num

    # 2. 结算硬币获得弹窗 / 战利品选物 / 结算
    if (
        "竞拍硬币" in joined
        and "取消" not in joined
        and "放入研究站仓库" not in joined
        and "未选择的物品" not in joined
        and any(k in joined for k in ("获得", "确认"))
    ):
        return "COIN_REWARD_POPUP", 4
    if any(
        k in joined
        for k in (
            "选择物品",
            "放入研究站仓库",
            "前往仓库",
            "未选择的物品也转化为竞拍硬币",
            "非研究站所需物品",
        )
    ):
        return "REWARD_SELECT", 4
    if any(
        k in joined
        for k in ("满载而归", "失之交臂", "焉知非福", "BID WON", "BID LOST", "盲盒价值")
    ):
        return "SETTLEMENT", round_num

    # 2.5 房间异常 / 双端不一致弹窗（Issue #10：先确认无活跃局内界面锚点，再优先于匹配弹窗/大厅识别）
    if not any(k in joined for k in _ACTIVE_IN_MATCH_GUARD_TOKENS) and is_room_error_popup(ocr_texts):
        return "ROOM_ERROR_POPUP", 0

    # 3. 匹配成功弹窗
    if (
        "匹配成功" in joined
        or "全员准备后将进入" in joined
        or ("拒绝" in joined and any(k in joined for k in ("准备", "确认")))
    ):
        return "MATCH_POPUP", round_num

    # 4. 选人弹窗
    if "角色选择" in joined or (
        "确认选择" in joined and any(n in joined for n in AGENT_OCR_NAMES.values())
    ):
        return "CHAR_SELECT", round_num

    # 5. 终局出价阶段
    if any(k in joined for k in ("最终拍卖", "出价阶段", "我的出价", "最低出价", "请提高出价")):
        return "FINAL_BID", 4

    # 5.5 三段式回合过渡横幅（2C.1）：同时出现多个互斥阶段词且缺少实际操作面板按钮/配额证据
    stage_banner_hits = sum(1 for k in ("线索购买", "线索公示", "线索拍卖") if k in joined)
    joined_without_titles = joined.replace("线索购买", " ").replace("线索公示", " ").replace("线索拍卖", " ")
    has_active_stage_controls = any(
        k in joined_without_titles for k in ("本轮已购", "购买", "竞价", "继续", "已达上限", "已购买")
    )
    if stage_banner_hits >= 3 or (stage_banner_hits >= 2 and not has_active_stage_controls):
        return "TRANSITION", round_num

    # 6. 线索购买 vs 抢拍获赠私密线索 vs 线索拍卖(抢拍) vs 公共线索/等待
    if "线索购买" in joined:
        return "CLUE_BUY", round_num
    if any(k in joined for k in ("抢拍获赠私密线索", "获赠私密线索", "私密线索")):
        return "EARLY_BID_CLUES", round_num
    if (
        "抢拍阶段" in joined
        and "已有线索" in joined
        and "继续" in joined
        and not any(k in joined for k in ("竞价", "出价", "BID"))
    ):
        return "EARLY_BID_CLUES", round_num
    if any(k in joined for k in ("线索拍卖", "抢拍阶段")):
        return "CLUE_AUCTION", round_num
    if any(
        k in joined
        for k in ("线索公示", "公共线索", "线索展示", "本轮已购", "已有线索", "提前竞拍", "参考估值")
    ):
        return "CLUE_WAIT", round_num

    # 6.5 双端顶号 / 断线 / 返回登录弹窗（置于局内阶段之后、大厅/兜底之前，绝不误触局内画面）
    if is_kicked_or_disconnected_popup(ocr_texts):
        return "KICKED_RETURN_POPUP", 0

    # 7. 拍卖大亨选场大厅
    if any(k in joined for k in ("大众场", "新贵场", "富豪场")) and any(
        k in joined for k in ("匹配", "推荐本金", "入场费", "累计净收益", "胜率")
    ):
        return "LOBBY", 0

    # 8. 迷宫诡域主界面（点击右侧「拍卖大亨」卡片进入选场大厅）
    if "拍卖大亨" in joined and any(
        k in joined
        for k in ("辉金中枢", "智造工坊", "研发中心", "仓储枢纽", "前往空洞", "解算中心", "赛季等级")
    ):
        return "MAZE_HUB", 0

    # 8.5 误入「丽都城募」（战令界面，非快捷手册，需立即 ESC 退出并重试打开快捷手册）
    if (
        "丽都城募" in joined
        or ("城募等级" in joined and any(k in joined for k in ("成长计划", "典藏计划", "城募奖励")))
    ) and not any(k in joined for k in ("迷宫诡域", "暗狱求生", "周期征讨")):
        return "LIDU_CITY_FUND", 0

    # 9. F2 快捷手册（目标 / 日常 / 训练 / 作战 -> 周期征讨 -> 迷宫诡域：暗狱求生 前往）
    manual_tabs_hit = sum(1 for k in ("目标", "日常", "训练", "作战", "战术") if k in joined)
    if (
        any(k in joined for k in ("迷宫诡域", "暗狱求生", "本周悬赏积分", "悬赏积分获取上限", "周期征讨"))
        or ("作战" in joined and manual_tabs_hit >= 2)
    ):
        return "QUICK_MANUAL", 0

    # 10. 其他活动入口页兜底
    if any(k in joined for k in ("贝果计划", "拍卖大亨", "活动总览", "限时活动")):
        return "ACTIVITY_HUB", 0

    return "UNKNOWN", round_num


def parse_shop_quota_from_ocr(ocr_texts: list[str]) -> tuple[int, int] | None:
    """三态解析「本轮已购 X/Y」配额；拒绝 3/2、0/0、112 等噪声，返回 (used, max_q) 或 None。"""
    if not ocr_texts:
        return None
    compact = re.sub(r"\s+", "", "".join(str(t) for t in ocr_texts))
    m_q = re.search(
        r"(?:本轮已购|已购(?:线索|次数)?|已购买)[:：]?(?<!\d)([0-9Oo])/([0-9])(?!\d)",
        compact,
    )
    if not m_q:
        return None
    raw_used = "0" if m_q.group(1) in ("O", "o") else m_q.group(1)
    used = int(raw_used)
    limit = int(m_q.group(2))
    if limit < 1 or limit > 4 or used < 0 or used > limit:
        return None
    return (used, limit)


def detect_bought_clue_this_round(ocr_texts: list[str]) -> bool:
    """判断本回合线索购买配额是否已用尽（优先解析权威「本轮已购 X/Y」，1/2 或 0/1 严禁误判已购满）。"""
    quota = parse_shop_quota_from_ocr(ocr_texts)
    if quota is not None:
        used, limit = quota
        return used >= limit
    joined = " ".join(ocr_texts)
    if "已达上限" in joined or "已购买" in joined:
        return True
    return False


def extract_lobby_coins(ocr_texts: list[str]) -> int | None:
    """从选场大厅 OCR 文本提取当前持币余额（支持逗号与 K/M/万 缩写）。"""
    joined = " ".join(ocr_texts)
    m_slash = re.search(r"(\d[\d,\.]*\s*[kKmM万]?)\s*/\s*\d[\d,\.]*\s*[kKmM万]?", joined)
    if m_slash:
        return parse_currency_value(m_slash.group(1))
    return None


def parse_final_bid_seat_bids_from_ocr(
    ocr_map: dict[str, Any],
    img_w: int = 1920,
    img_h: int = 1080,
    arena_key: str = "upstart",
) -> tuple[dict[int, int], list[int]]:
    """从终局右侧 1st~4th 排行榜解析各席位（2P/3P/4P）的实时出价及按行顺序的 4 行出价。"""
    if not ocr_map or img_w <= 0 or img_h <= 0:
        return {}, []
    sx, sy = 1920.0 / float(img_w), 1080.0 / float(img_h)
    max_sane = 1_500_000 if arena_key == "public" else 50_000_000

    seat_badges: list[tuple[int, float]] = []
    bid_nums: list[tuple[int, float]] = []

    for text, mrl in ocr_map.items():
        clean = str(text).strip()
        if not clean:
            continue
        results = getattr(mrl, "results", None)
        if not results:
            max_r = getattr(mrl, "max", None)
            results = [max_r] if max_r is not None else []
        for res in results:
            c = getattr(res, "center", None)
            if c is None:
                continue
            cx, cy = float(c.x) * sx, float(c.y) * sy
            # 排行榜位于 x=[1150..1830], y=[215..705]
            if not (1150.0 <= cx <= 1835.0 and 215.0 <= cy <= 705.0):
                continue
            m_seat = re.fullmatch(r"([2-4])\s*[pP]", clean)
            if m_seat and cx >= 1580.0:
                seat_badges.append((int(m_seat.group(1)), cy))
                continue
            if cx <= 1650.0 and not clean.startswith(("+", "-")):
                num_s = re.sub(r"^[^0-9]+", "", clean)
                if re.fullmatch(r"[\d,\.\s]+[kKmM万]?", num_s):
                    val = parse_currency_value(num_s)
                    if val is not None and (val == 0 or (30_000 <= val <= max_sane and val % 10_000 == 0)):
                        bid_nums.append((val, cy))

    seat_bids: dict[int, int] = {}
    for seat, sy_badge in seat_badges:
        best_val = 0
        best_dist = 48.0
        for val, sy_num in bid_nums:
            dist = abs(sy_num - sy_badge)
            if dist < best_dist:
                best_dist = dist
                best_val = val
        seat_bids[seat] = best_val

    # 按 4 行固定中心 y=[274, 398, 522, 646] 映射行出价（用于中途进局排行榜头像兜底识别卡芙卡）
    row_centers = (274.0, 398.0, 522.0, 646.0)
    row_bids: list[int] = []
    for rc in row_centers:
        best_val = 0
        best_dist = 50.0
        for val, sy_num in bid_nums:
            dist = abs(sy_num - rc)
            if dist < best_dist:
                best_dist = dist
                best_val = val
        row_bids.append(best_val)

    return seat_bids, row_bids


def parse_draft_bid_amount(raw_text: str, arena_key: str = "upstart") -> int | None:
    """严格解析 MY_PENDING_BID_ROI 中的草稿金额（失败关闭：增量文本/+/-、0、越界或非法尾数一律返回 None）。"""
    if not raw_text:
        return None
    cleaned = str(raw_text).strip()
    if not cleaned:
        return None
    # 剥离可能带入的标签前缀，仅保留金额片段
    cleaned = re.sub(r"^(?:我的出价|当前草稿|出价)[:：\s]*", "", cleaned).strip()
    if not cleaned or cleaned.startswith(("+", "-")) or any(tok in cleaned for tok in ("未出价", "--", "—")):
        return None
    m = re.search(r"(\d[\d,\.]*\s*[kKmM万]?)", cleaned)
    if not m:
        return None
    val = parse_currency_value(m.group(1))
    canon = canonical_arena_key(arena_key)
    max_sane = 1_500_000 if canon == "public" else 50_000_000
    if val is None or val <= 0 or val > max_sane or val < 30_000 or (val % 10_000 != 0):
        return None
    return int(val)


def verify_draft_bid_against_intent(
    intent: BidIntent,
    *,
    draft_bid: int | None,
    observed_highest_bid: int | None,
    countdown_sec: int | None,
    is_leading: bool,
    exited_final_bid: bool,
    remaining_slots: int | None,
    screenshot_fresh: bool = True,
    now: float | None = None,
) -> tuple[bool, str]:
    """3A 失败关闭（Fail-Closed）草稿回读校验闸门。

    仅当以下全部成立时返回 (True, ""):
    - 截屏刷新成功且意图未过期
    - 仍处于 FINAL_BID、未领先、剩余次数 > 0、倒计时 > 0
    - 观察到的最高价未在复核期间发生抬升变化
    - 实际回读草稿金额有效且 0 < draft_bid <= max_allowed_bid 且 draft_bid > current_highest_bid
    - draft_bid == intent.intended_bid（防止对手跳价改变原始意图）
    """
    if not screenshot_fresh:
        return False, "截图刷新失败，拒绝盲点确认"
    if now is not None and float(now) > float(intent.expires_at):
        return False, "出价意图已过期，中止确认出价"
    if exited_final_bid:
        return False, "画面已离开终局出价阶段，中止出价点击"
    if countdown_sec is None:
        return False, "终局倒计时未知，拒绝盲点确认"
    if countdown_sec <= 0:
        return False, "终局倒计时已归零(0s)，中止出价点击"
    if is_leading:
        return False, "二次复核检测到已领先，中止出价点击"
    if remaining_slots is not None and remaining_slots <= 0:
        return False, "剩余出价次数为 0，中止出价点击"
    if intent.max_allowed_bid <= 0:
        return False, "安全上限 <= 0，中止出价点击"
    if observed_highest_bid is not None and observed_highest_bid != intent.current_highest_bid:
        return (
            False,
            f"复核期间最高价已变化({intent.current_highest_bid:,} -> {observed_highest_bid:,})，中止确认并重新评估",
        )
    if draft_bid is None or draft_bid <= 0:
        return False, "草稿金额读取失败或为 0，拒绝盲点确认"
    if draft_bid > intent.max_allowed_bid:
        return (
            False,
            f"草稿金额 {draft_bid:,} 超出安全上限 {intent.max_allowed_bid:,}，立即中止确认",
        )
    eff_highest = observed_highest_bid if observed_highest_bid is not None else intent.current_highest_bid
    if draft_bid <= eff_highest:
        return (
            False,
            f"草稿金额 {draft_bid:,} 未高于当前最高价 {eff_highest:,}，中止确认",
        )
    if draft_bid != intent.intended_bid:
        return (
            False,
            f"草稿金额 {draft_bid:,} 与计划出价 {intent.intended_bid:,} 不一致，中止确认并重新评估",
        )
    return True, ""


def parse_final_bid_snapshot(
    right_panel_texts: list[str],
    arena_key: str = "public",
) -> FinalBidSnapshot:
    """解析终局右侧出价区报价快照（H14/H15：严格隔离草稿「我的出价」与排行榜最高价，杜绝 0 榜误判领先）。"""
    canon = canonical_arena_key(arena_key)
    max_sane_bid = 1_500_000 if canon == "public" else 50_000_000

    def _is_valid_bid_amount(val: int | None) -> bool:
        return (
            val is not None
            and 30_000 <= val <= max_sane_bid
            and (val % 10_000 == 0)
        )

    my_bid = 0
    pure_num_pat = re.compile(r"^\s*(\d[\d,\.]*\s*[kKmM万]?)\s*$")
    for idx, item in enumerate(right_panel_texts):
        if "我的出价" in item:
            tail = item.split("我的出价", 1)[1].strip()
            m_inline = re.match(r"^[:：\s]*(\d[\d,\.]*\s*[kKmM万]?)", tail)
            if m_inline:
                parsed = parse_currency_value(m_inline.group(1))
                if _is_valid_bid_amount(parsed):
                    my_bid = parsed or 0
                    break
            if idx + 1 < len(right_panel_texts):
                nxt = right_panel_texts[idx + 1].strip()
                if not nxt.startswith(("+", "-")) and pure_num_pat.match(nxt):
                    parsed = parse_currency_value(nxt)
                    if _is_valid_bid_amount(parsed):
                        my_bid = parsed or 0
                        break

    joined = " ".join(right_panel_texts)
    chances: int | None = None
    m_ch = re.search(r"可出价次数[^\d]*(\d+)", joined)
    if m_ch:
        chances = int(m_ch.group(1))

    has_draft_not_leading = ("请提高出价" in joined) or ("确认出价" in joined)
    explicit_leading = "已领先" in joined

    before_buttons = re.split(r"最低出价|确认出价|自定义出价|加价|已领先|请提高出价", joined, maxsplit=1)[0]
    # 始终先剥离「我的出价 <草稿值>」，彻底杜绝按钮被截断时把草稿 600,000 误算成排行榜最高价（H15）
    leaderboard_zone = re.sub(
        r"我的出价\s*[:：]?\s*(?:未出价|[-—]+|(?:\d[\d,\.]*\s*[kKmM万]?))?",
        " ",
        before_buttons,
    )

    cleaned_no_inc = re.sub(r"[+-]\s*\d[\d,\.]*\s*[kKmM万]?", " ", leaderboard_zone)
    valid_bids: list[int] = []
    for token in re.findall(r"\d[\d,\.]*\s*[kKmM万]?", cleaned_no_inc):
        val = parse_currency_value(token)
        if _is_valid_bid_amount(val):
            valid_bids.append(val)  # type: ignore[arg-type]

    # 排行榜全 0 时 highest 严格为 0，绝不把未提交的草稿 my_bid 提升为 highest_bid
    highest = max(valid_bids) if valid_bids else 0

    if explicit_leading:
        is_leading = True
        if highest == 0 and my_bid > 0:
            highest = my_bid
    elif has_draft_not_leading:
        is_leading = False
    else:
        # 仅当排行榜已有有效正出价且恰好等于我的出价时才可推断领先（草稿 > highest 或 highest == 0 均非领先）
        is_leading = highest > 0 and my_bid == highest

    return FinalBidSnapshot(
        highest_bid=highest,
        my_bid=my_bid,
        is_leading=is_leading,
        bid_chances_left=chances,
    )


def _should_hold_for_timing(
    timing: Any,
    countdown_sec: int | float | None,
) -> tuple[bool, str]:
    """根据预测器 v1.0.6+ `timing` 门控判断是否暂缓出价（hold / snipe 收尾窗等待）。"""
    if not isinstance(timing, dict):
        return False, ""
    mode = str(timing.get("mode") or "").strip().lower()
    reason = str(timing.get("reason") or "").strip()
    if mode == "hold":
        return True, reason or "预测器时机门控：暂不出价"
    if mode == "snipe":
        fire_at = timing.get("fire_at_s_left")
        if fire_at is not None and countdown_sec is not None:
            try:
                if float(countdown_sec) > float(fire_at):
                    return (
                        True,
                        reason
                        or f"收尾窗等待：余 {countdown_sec}s > 触发线 {float(fire_at):.1f}s",
                    )
            except (TypeError, ValueError):
                pass
    return False, ""


def compute_dynamic_bid_cap(
    strategy: str,
    arena_key: str,
    base_cap: int,
    ref_min: int,
    board_stats: BoardQuickStats,
    enable_ref_floor_boost: bool,
    *,
    predictor_decision: dict[str, Any] | None = None,
    max_final_bid_cap: int = 0,
    ref_max: int = 0,
    prior_stop_locked: bool = False,
) -> tuple[int, str]:
    """结合预测器动态决策、公共信息最低价 ref_min 与安全护栏，计算终局收手阈值。

    Codex §3.3 单一执行契约：
    - `walk_away_bid` / `effective_walk_away_bid` 即硬放弃线 W，严禁再用展示字段 `recommended_cap` 截断 W；
    - `W == 0` 明确停手；`prior_stop_locked=True` 时，缺失决策或 `None` 严禁复活已有停手指令；
    - 兼容旧预测器（仅提供 `recommended_cap` 而无 `walk_away_bid` / `target_bid`）。
    """
    if strategy == "pure_afk_dividend":
        return 0, "纯挂机模式固定上限 0"

    canon_arena = canonical_arena_key(arena_key)
    entry_fee = ARENA_ENTRY_FEES.get(canon_arena, 0)
    step = get_arena_bid_step(canon_arena)

    # 0. 预测器智能联动模式（核心闭环：端到端统一执行门禁 + 三态零放弃线不可复活 + 单一放弃线 min(W, effective_W)）
    if strategy == "predictor_smart_play":
        if isinstance(predictor_decision, dict):
            rescue_pending, rescue_reason = is_decision_rescue_pending(predictor_decision)
            if rescue_pending:
                return 0, rescue_reason
            auth_stop, auth_stop_reason = is_decision_authoritative_stop(predictor_decision)
            if auth_stop:
                return 0, auth_stop_reason
            if not predictor_decision.get("ready"):
                return 0, "预测器决策尚未就绪(ready=False)，等待新鲜决策"
            if is_decision_stale_or_busy(predictor_decision):
                return 0, "预测器决策处于 stale/busy/cached 态，禁止发起新增出价"
            is_prov, prov_reason = is_provisional_or_wait_decision(predictor_decision, "FINAL_BID")
            if is_prov:
                return 0, prov_reason or "预测器终局评估暂态(provisional/refreshing)，禁止发起新增出价"
            blocked, block_reason = is_decision_trade_blocked(predictor_decision)
            if blocked:
                return 0, block_reason
            if (
                predictor_decision.get("contract_version") is not None
                and predictor_decision.get("trade_allowed") is not True
            ):
                return 0, str(
                    predictor_decision.get("trade_block_reason")
                    or "新版契约未授权 trade_allowed=True，禁止交易"
                )
            fb = predictor_decision.get("final_bid")
            if not isinstance(fb, dict):
                return 0, "预测器缺少 final_bid 载荷，严格等待"

            fb_action = str(fb.get("action") or "").strip().lower()
            rec_btn = str(fb.get("recommended_button") or "").strip().lower()
            rem_slots = fb.get("remaining_bid_slots")
            if (
                fb_action in ("stop", "fold")
                or rec_btn == "none"
                or (rem_slots is not None and int(rem_slots) <= 0)
            ):
                stop_note = str(fb.get("stop_reason") or fb.get("reason") or "预测器判定超放弃线或无出价次数，停手吃分红")
                return 0, stop_note

            w_status, w_ceiling, w_reason = _resolve_walk_away_ceiling(predictor_decision, fb)
            if w_status == "explicit_zero":
                return 0, w_reason

            raw_target = fb.get("target_bid")
            if raw_target is not None and not isinstance(raw_target, bool) and int(raw_target) <= 0:
                return 0, str(fb.get("stop_reason") or fb.get("reason") or "预测器授权目标价为 0，明确停手")

            if w_status == "positive" and w_ceiling is not None and w_ceiling > 0:
                raw_cap = w_ceiling
                if max_final_bid_cap > 0:
                    raw_cap = min(raw_cap, max_final_bid_cap)
                note = str(fb.get("reason") or f"预测器单一放弃线 {raw_cap:,}")
                if max_final_bid_cap > 0 and raw_cap == max_final_bid_cap:
                    note += f" (触发硬封顶 {max_final_bid_cap:,})"
                return raw_cap, note

            if w_status == "missing":
                if prior_stop_locked:
                    return 0, "已锁定预测器停手指令，缺失放弃线(None)不得复活出价"
                return 0, w_reason

            # 仅限明确识别的历史旧协议响应（无 contract_version、无 action、无 W/target 字段）
            if w_status == "legacy":
                if prior_stop_locked:
                    return 0, "已锁定预测器停手指令，旧协议字段不得复活出价"
                raw_rec_cap = fb.get("recommended_cap")
                if raw_rec_cap is not None:
                    pred_cap = int(raw_rec_cap)
                    if pred_cap <= 0:
                        return 0, str(fb.get("stop_reason") or fb.get("reason") or "预测器推荐上限为 0，明确停手")
                    floor_cap = ref_min if (enable_ref_floor_boost and ref_min > 0) else 0
                    raw_cap = max(pred_cap, floor_cap)
                    if max_final_bid_cap > 0:
                        raw_cap = min(raw_cap, max_final_bid_cap)
                    note = str(fb.get("reason") or f"预测器动态上限 {raw_cap:,}")
                    if max_final_bid_cap > 0 and raw_cap == max_final_bid_cap:
                        note += f" (触发硬封顶 {max_final_bid_cap:,})"
                    return raw_cap, note
                return 0, "旧协议缺少有效推荐上限，停手等待"

        if prior_stop_locked:
            return 0, "已锁定预测器停手指令，空决策不得复活出价"

        # 预测器未上线/超时时的平滑降级：仅按 ref_min 绝对保底价套利
        fallback = ref_min if (enable_ref_floor_boost and ref_min > 0) else base_cap
        if max_final_bid_cap > 0 and fallback > 0:
            fallback = min(fallback, max_final_bid_cap)
        return fallback, f"预测器离线降级保底：ref_min={ref_min:,} -> 收手阈值 {fallback:,}"

    # 1. 公共信息绝对最低价 ref_min：开启后收手阈值取 max(base_cap, ref_min)
    arb_cap = ref_min if (enable_ref_floor_boost and ref_min > 0) else 0

    # 2. 仅在智能保底捡漏模式下，结合免费白嫖翻出的大红/大金格数做保守下界补强
    quick_floor_cap = 0
    if strategy == "smart_floor_arbitrage" and (
        board_stats.red_cells > 0 or board_stats.gold_cells >= 4
    ):
        conservative_visible = (
            board_stats.red_cells * 180_000 + board_stats.gold_cells * 55_000
        )
        safe_est = int(conservative_visible * 0.72) - entry_fee
        if safe_est > step:
            quick_floor_cap = (safe_est // step) * step

    final_cap = max(base_cap, arb_cap, quick_floor_cap)
    if arb_cap > base_cap and final_cap == arb_cap:
        return (
            final_cap,
            f"max(基础 {base_cap:,}, 公共最低价 {ref_min:,}) = {final_cap:,}",
        )
    if quick_floor_cap > base_cap and final_cap == quick_floor_cap:
        return (
            final_cap,
            f"盘面红金保守下界抬升：{base_cap:,} -> {final_cap:,} (红={board_stats.red_cells}, 金={board_stats.gold_cells})",
        )
    if enable_ref_floor_boost and ref_min > 0:
        return final_cap, f"max(基础 {base_cap:,}, 公共最低价 {ref_min:,}) = {final_cap:,}"
    return final_cap, f"采用基础收手阈值 {final_cap:,}"


def check_nicole_asset_guard(
    coins: int | None,
    enable_guard: bool,
) -> tuple[bool, str]:
    """校验妮可压分模式下持币是否处于 320万~350万 黄金区间。"""
    if not enable_guard or coins is None:
        return True, "跳过或未开启资产安全阀"
    if 3_200_000 < coins < 3_500_000:
        return True, f"持币 {coins:,} 处于 320万~350万 黄金区间"
    if coins >= 3_500_000:
        return (
            False,
            f"持币 {coins:,} ≥ 350万，建议去商店消费约 {coins - 3_450_000:,} 后再启用妮可压分",
        )
    return (
        False,
        f"持币 {coins:,} ≤ 320万（扣10万门票后不足310万起拍线），停止匹配保护本金",
    )


def should_accept_match_popup(
    strategy: str,
    wait_seconds: float,
    min_wait_for_low_asset: float = 3.0,
) -> tuple[bool, str]:
    """判断匹配成功弹窗是否点击准备。"""
    if strategy != "nicole_pressure_310w":
        return True, "常规/智能联动模式：点击「准备」进局"
    if wait_seconds < min_wait_for_low_asset:
        return (
            False,
            f"匹配等待 {wait_seconds:.1f}s < {min_wait_for_low_asset:.1f}s（高资产秒进池），点击「拒绝」重排",
        )
    return (
        True,
        f"匹配等待 {wait_seconds:.1f}s ≥ {min_wait_for_low_asset:.1f}s（低资产池），点击「准备」进局",
    )


def _should_trigger_early_auction(
    obs: FrameObservation,
    strategy: str,
    *,
    enable_early_auction_rush: bool = False,
    expected_match_epoch: int | None = None,
    expected_session_id: str | None = None,
    expected_match_seq: int | None = None,
) -> tuple[bool, str]:
    """判断 R2+ 阶段预测器是否推荐触发「提前竞拍」（early_auction.action == 'rush'）。"""
    if not enable_early_auction_rush:
        return False, ""
    if strategy != "predictor_smart_play":
        return False, ""
    if obs.early_bid_triggered or obs.round_num < 2:
        return False, ""
    dec = obs.predictor_decision
    if not isinstance(dec, dict) or not dec.get("ready"):
        return False, ""
    if dec.get("committed") is False or (
        dec.get("contract_version") is not None and dec.get("committed") is not True
    ):
        return False, ""
    if is_decision_stale_or_busy(dec):
        return False, ""
    is_prov, _ = is_provisional_or_wait_decision(dec, obs.phase)
    if is_prov:
        return False, ""
    same_scope, _ = is_decision_same_match_round_phase(
        dec,
        expected_phase=obs.phase,
        expected_round=obs.round_num,
        expected_match_epoch=expected_match_epoch,
        expected_session_id=expected_session_id,
        expected_match_seq=expected_match_seq,
    )
    if not same_scope:
        return False, ""
    blocked, _ = is_decision_trade_blocked(dec)
    if blocked:
        return False, ""
    ea = dec.get("early_auction")
    if not isinstance(ea, dict):
        return False, ""
    if str(ea.get("action") or "").strip().lower() != "rush":
        return False, ""
    return True, str(ea.get("reason") or "预测器建议提前竞拍")


def plan_next_instruction(
    obs: FrameObservation,
    strategy: str,
    arena_key: str,
    base_cap: int,
    preferred_agent: str,
    enable_asset_guard: bool,
    enable_ref_floor_boost: bool,
    match_wait_seconds: float,
    bid_cooldown_remaining: float = 0.0,
    clue_already_skipped: bool = False,
    match_ready_clicked: bool = False,
    *,
    enable_clue_buy_ai: bool = True,
    enable_clue_auction_ai: bool = True,
    enable_early_auction_rush: bool = False,
    clue_already_bought: bool = False,
    max_final_bid_cap: int = 0,
    agent_switch_done: bool = False,
    prior_stop_locked: bool = False,
    expected_match_epoch: int | None = None,
    expected_session_id: str | None = None,
    expected_match_seq: int | None = None,
) -> ActionInstruction:
    """核心策略决策函数：把感知快照（含预测器决策）转化为唯一、可执行、带防重保护的操作指令。"""
    if obs.phase == "LOBBY":
        if strategy == "nicole_pressure_310w":
            ok, msg = check_nicole_asset_guard(obs.lobby_coins, enable_asset_guard)
            if not ok:
                return ActionInstruction(command=CommandType.FAIL_STOP, reason=msg)

        # 选人在点击匹配之前：若配置了目标代理人且大厅当前装备角色不符，先点右侧头像切换
        target_agent = "nicole" if strategy == "nicole_pressure_310w" else preferred_agent
        if (
            target_agent
            and target_agent != "keep"
            and not agent_switch_done
            and obs.lobby_equipped_agent != target_agent
        ):
            target_cn = AGENT_OCR_NAMES.get(target_agent, target_agent)
            cur_cn = AGENT_OCR_NAMES.get(obs.lobby_equipped_agent or "", "未知")
            return ActionInstruction(
                command=CommandType.OPEN_AGENT_SELECT,
                target_area="大厅-切换代理人头像",
                target_text=target_cn,
                wait_seconds=1.2,
                reason=f"大厅选人前置检查：当前角色={cur_cn}，点击右侧头像切换为「{target_cn}」",
            )

        return ActionInstruction(
            command=CommandType.SELECT_ARENA_AND_MATCH,
            target_area=ARENA_AREA_MAP.get(arena_key, "大厅-新贵场卡片"),
            target_text="匹配",
            wait_seconds=1.2,
            reason=f"大厅就绪：选中{ARENA_DISPLAY_NAMES.get(arena_key, arena_key)}并点击匹配",
        )

    if obs.phase == "MATCH_POPUP":
        if obs.player1_ready or match_ready_clicked:
            return ActionInstruction(
                command=CommandType.WAIT,
                wait_seconds=1.2,
                reason="我方已点击「准备」，静默等待全员准备进入对局（若他人退出将自动重排）",
            )
        accept, reason = should_accept_match_popup(strategy, match_wait_seconds)
        return ActionInstruction(
            command=CommandType.RESPOND_MATCH_POPUP,
            target_text="准备" if accept else "拒绝",
            target_area="匹配-准备按钮" if accept else "匹配-拒绝按钮",
            wait_seconds=1.2,
            reason=reason,
        )

    if obs.phase == "CHAR_SELECT":
        eff_agent = "nicole" if strategy == "nicole_pressure_310w" else preferred_agent
        agent_cn = AGENT_OCR_NAMES.get(eff_agent, "")
        return ActionInstruction(
            command=CommandType.CONFIRM_AGENT,
            target_text=agent_cn,
            target_area="选人-确定按钮",
            wait_seconds=1.4,
            reason=f"选人界面：{'点选' + agent_cn + '并' if agent_cn else ''}确认进入对局",
        )

    if obs.phase == "IN_MATCH_CONFIRM_POPUP":
        return ActionInstruction(
            command=CommandType.DISMISS_IN_MATCH_POPUP,
            target_text="确定",
            wait_seconds=0.8,
            reason="局内提示弹窗（当前已是最高出价/已达出价上限）：点击「确定」关闭并保持在局内",
        )

    if obs.phase == "PLAYER_DETAIL_POPUP":
        return ActionInstruction(
            command=CommandType.DISMISS_PLAYER_DETAIL,
            target_text="关闭",
            wait_seconds=0.8,
            reason="检测到误点头像弹出的「玩家详情」弹窗：点击关闭/空白处返回局内",
        )

    if obs.phase == "KICKED_RETURN_POPUP":
        return ActionInstruction(
            command=CommandType.DISMISS_KICKED_RETURN_POPUP,
            target_text="返回",
            wait_seconds=1.5,
            reason="检测到顶号/断线提示弹窗：点击OCR定位的「返回」/「确认」按钮恢复",
        )

    if obs.phase == "ROOM_ERROR_POPUP":
        return ActionInstruction(
            command=CommandType.DISMISS_ROOM_ERROR_POPUP,
            target_text="返回",
            wait_seconds=1.5,
            reason="检测到房间异常/双端不一致弹窗：限定弹窗区域点击「返回/确定/确认」并清理匹配态重排",
        )

    if obs.phase == "TRANSITION":
        return ActionInstruction(
            command=CommandType.WAIT,
            wait_seconds=0.4,
            reason=f"第{obs.round_num or '?'}回合三段式横幅过渡中：静默等待（不执行购买/抢拍/计时）",
        )

    if obs.phase == "EARLY_RUSH_BANNER":
        return ActionInstruction(
            command=CommandType.WAIT,
            wait_seconds=0.8,
            reason="检测到提前抢拍金色横幅（即将进入终拍）：原地等待过渡完成",
        )

    if obs.phase == "EARLY_RUSH_CONFIRM_MODAL":
        return ActionInstruction(
            command=CommandType.CONFIRM_EARLY_AUCTION,
            target_text="确认",
            wait_seconds=1.0,
            reason=f"第{obs.round_num or '?'}回合提前竞拍二次确认弹窗：点击「确认」",
        )

    if obs.phase == "CLUE_CONFIRM_MODAL":
        return ActionInstruction(
            command=CommandType.CONFIRM_CLUE_SKIP,
            target_text="确认",
            wait_seconds=1.2,
            reason=f"第{obs.round_num or '?'}回合放弃线索二次确认弹窗：点击「确认」",
        )

    if obs.phase == "CLUE_BUY":
        if obs.player1_ready:
            return ActionInstruction(
                command=CommandType.WAIT,
                wait_seconds=1.1,
                reason=f"第{obs.round_num or '?'}回合我方头像已打勾，等待其他玩家确认中",
            )
        if clue_already_skipped:
            return ActionInstruction(
                command=CommandType.WAIT,
                wait_seconds=1.1,
                reason=f"第{obs.round_num or '?'}回合已点击继续，等待其他玩家确认中",
            )

        # 预测器智能联动：本回合尚未购买线索时，优先按 EVSI / 探盘决策购买最优线索卡（买完后再评估是否提前竞拍）
        if (
            strategy == "predictor_smart_play"
            and enable_clue_buy_ai
            and not obs.bought_clue_this_round
            and not clue_already_bought
        ):
            is_prov, prov_reason = is_provisional_or_wait_decision(obs.predictor_decision, "CLUE_BUY")
            is_stale_busy = is_decision_stale_or_busy(obs.predictor_decision)
            is_trade_blocked, _block_reason = is_decision_trade_blocked(obs.predictor_decision)
            same_scope_cb, scope_cb_reason = is_decision_same_match_round_phase(
                obs.predictor_decision,
                expected_phase="CLUE_BUY",
                expected_round=obs.round_num,
                expected_match_epoch=expected_match_epoch,
                expected_session_id=expected_session_id,
                expected_match_seq=expected_match_seq,
            )
            if is_prov or is_stale_busy or not same_scope_cb:
                if obs.countdown_sec is None or obs.countdown_sec > 2.5:
                    return ActionInstruction(
                        command=CommandType.WAIT,
                        wait_seconds=0.35,
                        reason=prov_reason
                        or scope_cb_reason
                        or f"第{obs.round_num or '?'}回合预测器线索计算繁忙/缓存过期，0.35s 短重试（严禁基于旧缓存购入）",
                    )
            elif is_trade_blocked:
                # 预测器明确禁止交易时不买线索，直接走后续继续/等待逻辑
                pass
            elif isinstance(obs.predictor_decision, dict) and obs.predictor_decision.get("ready"):
                cb = obs.predictor_decision.get("clue_buy") or {}
                uncommitted_cb = obs.predictor_decision.get("committed") is False or (
                    obs.predictor_decision.get("contract_version") is not None
                    and obs.predictor_decision.get("committed") is not True
                )
                if uncommitted_cb:
                    if obs.countdown_sec is None or obs.countdown_sec > 2.5:
                        return ActionInstruction(
                            command=CommandType.WAIT,
                            wait_seconds=0.35,
                            reason=str(
                                cb.get("reason")
                                or f"第{obs.round_num or '?'}回合等待预测器线索评估稳定（committed=False，暂不点继续）"
                            ),
                        )
                    # 倒计时 <= 2.5s 仅允许无花费继续/跳过，绝不允许基于 uncommitted 购买线索
                else:
                    slot = int(cb.get("slot") or 0)
                    if cb.get("action") == "buy_slot" and slot in (1, 2, 3):
                        card = next((c for c in obs.shop_clues if c.slot == slot), None)
                        if card is not None and (card.expired or card.disabled) and not card.purchased:
                            return ActionInstruction(
                                command=CommandType.WAIT,
                                wait_seconds=0.6,
                                reason=f"第{obs.round_num or '?'}回合卡位#{slot}已结束或不可购买，跳过点击等待刷新",
                            )
                        if card is None or not card.purchased:
                            return ActionInstruction(
                                command=CommandType.BUY_CLUE_SLOT,
                                slot=slot,
                                target_text="购买",
                                target_area=f"局内-线索卡位{slot}购买",
                                wait_seconds=0.85,
                                cooldown_seconds=1.2,
                                reason=f"第{obs.round_num or '?'}回合预测器建议购买：{cb.get('reason', f'卡位#{slot}')}",
                            )
            elif obs.countdown_sec is None or obs.countdown_sec > 2.5:
                return ActionInstruction(
                    command=CommandType.WAIT,
                    wait_seconds=0.35,
                    reason=f"第{obs.round_num or '?'}回合等待预测器完成线索评估（暂不跳过）",
                )

        # 顺序执行：本回合买完线索（或无需买线索）后，R2+ 检查预测器是否建议「提前竞拍」
        want_rush, rush_reason = _should_trigger_early_auction(
            obs,
            strategy,
            enable_early_auction_rush=enable_early_auction_rush,
            expected_match_epoch=expected_match_epoch,
            expected_session_id=expected_session_id,
            expected_match_seq=expected_match_seq,
        )
        if want_rush:
            return ActionInstruction(
                command=CommandType.TRIGGER_EARLY_AUCTION,
                target_text="提前竞拍",
                target_area="局内-提前竞拍按钮",
                wait_seconds=0.9,
                cooldown_seconds=2.5,
                reason=f"第{obs.round_num}回合线索阶段完成后触发提前竞拍：{rush_reason}",
            )

        if not obs.continue_btn_enabled:
            return ActionInstruction(
                command=CommandType.WAIT,
                wait_seconds=1.0,
                reason=f"第{obs.round_num or '?'}回合继续按钮暂不可点，等待画面就绪",
            )

        skip_note = (
            f"第{obs.round_num or '?'}回合已购完本轮线索，点击「继续」进入下一阶段"
            if (obs.bought_clue_this_round or clue_already_bought)
            else f"第{obs.round_num or '?'}回合线索购买阶段：点击一次「继续」零花费放弃线索"
        )
        return ActionInstruction(
            command=CommandType.SKIP_CLUE_STAGE,
            target_text="继续",
            target_area="局内-右下继续按钮",
            wait_seconds=1.2,
            cooldown_seconds=3.0,
            reason=skip_note,
        )

    if obs.phase == "CLUE_AUCTION":
        if (
            strategy == "predictor_smart_play"
            and enable_clue_auction_ai
            and isinstance(obs.predictor_decision, dict)
            and obs.predictor_decision.get("ready")
        ):
            if is_decision_stale_or_busy(obs.predictor_decision):
                return ActionInstruction(
                    command=CommandType.WAIT,
                    wait_seconds=0.35,
                    reason=f"第{obs.round_num or '?'}回合预测器繁忙/缓存过期，禁止发起新抢拍",
                )
            is_prov_auc, prov_auc_reason = is_provisional_or_wait_decision(
                obs.predictor_decision,
                "CLUE_AUCTION",
            )
            if is_prov_auc:
                return ActionInstruction(
                    command=CommandType.WAIT,
                    wait_seconds=0.35,
                    reason=prov_auc_reason or f"第{obs.round_num or '?'}回合预测器抢拍评估暂态(provisional/refreshing)，禁止发起新抢拍",
                )
            same_scope_auc, scope_auc_reason = is_decision_same_match_round_phase(
                obs.predictor_decision,
                expected_phase="CLUE_AUCTION",
                expected_round=obs.round_num,
                expected_match_epoch=expected_match_epoch,
                expected_session_id=expected_session_id,
                expected_match_seq=expected_match_seq,
            )
            if not same_scope_auc:
                return ActionInstruction(
                    command=CommandType.WAIT,
                    wait_seconds=0.35,
                    reason=f"第{obs.round_num or '?'}回合{scope_auc_reason}，禁止发起新抢拍",
                )
            blocked_auc, block_auc_reason = is_decision_trade_blocked(obs.predictor_decision)
            if blocked_auc:
                return ActionInstruction(
                    command=CommandType.WAIT,
                    wait_seconds=0.8,
                    reason=f"第{obs.round_num or '?'}回合预测器禁止交易（{block_auc_reason}），静默观望",
                )
            ca = obs.predictor_decision.get("clue_auction") or {}
            if obs.predictor_decision.get("committed") is False or (
                obs.predictor_decision.get("contract_version") is not None
                and obs.predictor_decision.get("committed") is not True
            ):
                return ActionInstruction(
                    command=CommandType.WAIT,
                    wait_seconds=0.5,
                    reason=str(
                        ca.get("reason")
                        or f"第{obs.round_num or '?'}回合等待预测器线索竞拍评估稳定（committed=False）"
                    ),
                )
            action = str(ca.get("action") or "skip")
            slot = int(ca.get("slot") or 0)
            if action == "bid_slot" and slot in (1, 2, 3):
                card = next((c for c in obs.shop_clues if c.slot == slot), None)
                if not (
                    ca.get("expired")
                    or (
                        card is not None
                        and (card.expired or card.is_leading or card.purchased or card.disabled)
                    )
                ):
                    hold_timing, timing_reason = _should_hold_for_timing(
                        ca.get("timing"), obs.countdown_sec
                    )
                    if hold_timing:
                        return ActionInstruction(
                            command=CommandType.WAIT,
                            wait_seconds=0.45,
                            reason=f"第{obs.round_num or '?'}回合线索抢拍时机等待：{timing_reason}",
                        )
                    if bid_cooldown_remaining > 0:
                        return ActionInstruction(
                            command=CommandType.WAIT,
                            wait_seconds=min(0.9, bid_cooldown_remaining),
                            reason=f"线索抢拍防连点冷却剩余 {bid_cooldown_remaining:.1f}s",
                        )
                    explore_tag = "[低价探盘]" if ca.get("auction_explore_pick") else ""
                    return ActionInstruction(
                        command=CommandType.BID_CLUE_AUCTION,
                        slot=slot,
                        target_text="竞价",
                        target_area=f"局内-线索卡位{slot}购买",
                        wait_seconds=1.0,
                        cooldown_seconds=2.2,
                        reason=f"第{obs.round_num or '?'}回合线索抢拍{explore_tag}：{ca.get('reason', f'竞价卡位#{slot}')}",
                    )
                # 卡位已结束/已领先/已获拍时，检查是否顺接提前竞拍
                want_rush, rush_reason = _should_trigger_early_auction(
                    obs,
                    strategy,
                    enable_early_auction_rush=enable_early_auction_rush,
                    expected_match_epoch=expected_match_epoch,
                    expected_session_id=expected_session_id,
                    expected_match_seq=expected_match_seq,
                )
                if want_rush:
                    return ActionInstruction(
                        command=CommandType.TRIGGER_EARLY_AUCTION,
                        target_text="提前竞拍",
                        target_area="局内-提前竞拍按钮",
                        wait_seconds=0.9,
                        cooldown_seconds=2.5,
                        reason=f"第{obs.round_num}回合线索抢拍完成后触发提前竞拍：{rush_reason}",
                    )
                return ActionInstruction(
                    command=CommandType.WAIT,
                    wait_seconds=0.8,
                    reason=f"第{obs.round_num or '?'}回合卡位#{slot}已结束/已领先/已获拍，禁止点击",
                )

            # 抢拍已领先或放弃加价后，R2+ 顺序检查是否触发提前竞拍
            want_rush, rush_reason = _should_trigger_early_auction(
                obs,
                strategy,
                enable_early_auction_rush=enable_early_auction_rush,
                expected_match_epoch=expected_match_epoch,
                expected_session_id=expected_session_id,
                expected_match_seq=expected_match_seq,
            )
            if want_rush:
                return ActionInstruction(
                    command=CommandType.TRIGGER_EARLY_AUCTION,
                    target_text="提前竞拍",
                    target_area="局内-提前竞拍按钮",
                    wait_seconds=0.9,
                    cooldown_seconds=2.5,
                    reason=f"第{obs.round_num}回合线索抢拍完成后触发提前竞拍：{rush_reason}",
                )

            if action == "hold_leading":
                return ActionInstruction(
                    command=CommandType.WAIT,
                    wait_seconds=1.0,
                    reason=str(ca.get("reason") or f"线索拍卖卡位#{slot}已领先，静默等待倒计时"),
                )
            return ActionInstruction(
                command=CommandType.WAIT,
                wait_seconds=1.0,
                reason=str(ca.get("reason") or "当前抢拍线索已超安全上限，放弃加价静默等待"),
            )

        return ActionInstruction(
            command=CommandType.WAIT,
            wait_seconds=1.2,
            reason=f"第{obs.round_num or '?'}回合线索拍卖阶段：未开启抢拍AI或预测器未就绪，静默观望",
        )

    if obs.phase == "CLUE_WAIT":
        want_rush, rush_reason = _should_trigger_early_auction(
            obs,
            strategy,
            enable_early_auction_rush=enable_early_auction_rush,
            expected_match_epoch=expected_match_epoch,
            expected_session_id=expected_session_id,
            expected_match_seq=expected_match_seq,
        )
        if want_rush:
            return ActionInstruction(
                command=CommandType.TRIGGER_EARLY_AUCTION,
                target_text="提前竞拍",
                target_area="局内-提前竞拍按钮",
                wait_seconds=0.9,
                cooldown_seconds=2.5,
                reason=f"第{obs.round_num}回合公共线索等待阶段触发提前竞拍：{rush_reason}",
            )
        return ActionInstruction(
            command=CommandType.WAIT,
            wait_seconds=1.2,
            reason=f"第{obs.round_num or '?'}回合非购买环节（公共线索/公示中），零点击静默等待",
        )

    if obs.phase == "FINAL_BID":
        in_final_6s = (
            obs.countdown_sec is not None
            and 0 < obs.countdown_sec <= FINAL_BID_FAST_POLL_THRESHOLD_SEC
        )
        hold_wait_sec = FINAL_BID_FAST_POLL_INTERVAL_SEC if in_final_6s else 0.5
        if obs.countdown_sec is not None and obs.countdown_sec <= 0:
            return ActionInstruction(
                command=CommandType.HOLD_OR_EAT_DIVIDEND,
                dynamic_bid_cap=0,
                wait_seconds=FINAL_BID_FAST_POLL_INTERVAL_SEC,
                reason="终局倒计时已归零(0s)，中止出价等待结算",
            )

        # 统一 AFK 执行门禁（v1.1.1）：
        # ready && committed && trade_allowed && !busy && !stale && !cached && !provisional && !refreshing
        # && same_match_round_phase && action == "bid" && W > 0 && effective_W > 0
        # && next_legal <= target <= min(W, effective_W, enabled_user_cap) && target_on_grid
        if strategy == "predictor_smart_play" and isinstance(obs.predictor_decision, dict):
            dec = obs.predictor_decision
            same_scope_fb, scope_fb_reason = is_decision_same_match_round_phase(
                dec,
                expected_phase="FINAL_BID",
                expected_round=obs.round_num,
                expected_match_epoch=expected_match_epoch,
                expected_session_id=expected_session_id,
                expected_match_seq=expected_match_seq,
            )
            if not same_scope_fb:
                return ActionInstruction(
                    command=CommandType.WAIT,
                    dynamic_bid_cap=0,
                    wait_seconds=FINAL_BID_FAST_POLL_INTERVAL_SEC if in_final_6s else 0.35,
                    reason=f"终局决策作用域不匹配（{scope_fb_reason}），禁止发起新增出价",
                )
            rescue_pending_fb, rescue_pending_reason = is_decision_rescue_pending(dec)
            if rescue_pending_fb:
                return ActionInstruction(
                    command=CommandType.WAIT,
                    dynamic_bid_cap=0,
                    wait_seconds=FINAL_BID_FAST_POLL_INTERVAL_SEC if in_final_6s else 0.35,
                    reason=rescue_pending_reason,
                )
            auth_stop_fb, auth_stop_reason = is_decision_authoritative_stop(dec)
            if auth_stop_fb:
                return ActionInstruction(
                    command=CommandType.HOLD_OR_EAT_DIVIDEND,
                    dynamic_bid_cap=0,
                    wait_seconds=hold_wait_sec,
                    reason=f"终局权威停手（{auth_stop_reason}），禁止离线降级出价，坐等结算吃25%败方分红",
                )
            if not dec.get("ready"):
                return ActionInstruction(
                    command=CommandType.WAIT,
                    dynamic_bid_cap=0,
                    wait_seconds=FINAL_BID_FAST_POLL_INTERVAL_SEC if in_final_6s else 0.35,
                    reason="预测器终局决策尚未就绪(ready=False)，严格等待",
                )
            if is_decision_stale_or_busy(dec):
                return ActionInstruction(
                    command=CommandType.WAIT,
                    dynamic_bid_cap=0,
                    wait_seconds=FINAL_BID_FAST_POLL_INTERVAL_SEC if in_final_6s else 0.35,
                    reason="预测器决策处于 stale/busy/cached 缓存态，禁止发起新增出价，等待新鲜决策",
                )
            is_prov_fb, prov_fb_reason = is_provisional_or_wait_decision(dec, "FINAL_BID")
            if is_prov_fb:
                return ActionInstruction(
                    command=CommandType.WAIT,
                    dynamic_bid_cap=0,
                    wait_seconds=FINAL_BID_FAST_POLL_INTERVAL_SEC if in_final_6s else 0.35,
                    reason=prov_fb_reason or "预测器终局评估处于 provisional/refreshing 暂态，禁止发起新增出价",
                )

        snap = obs.final_bid or FinalBidSnapshot(0, 0, False, None)
        pred_fb = (
            obs.predictor_decision.get("final_bid")
            if (
                strategy == "predictor_smart_play"
                and isinstance(obs.predictor_decision, dict)
                and obs.predictor_decision.get("ready")
                and isinstance(obs.predictor_decision.get("final_bid"), dict)
            )
            else None
        )
        pred_fb_action = str((pred_fb or {}).get("action") or "").strip().lower()
        pred_rec_btn = str((pred_fb or {}).get("recommended_button") or "").strip().lower()
        has_contract_ver = bool(
            isinstance(obs.predictor_decision, dict)
            and obs.predictor_decision.get("contract_version") is not None
        )
        is_legacy_fb = bool(
            isinstance(obs.predictor_decision, dict)
            and pred_fb is not None
            and is_legacy_final_bid_protocol(obs.predictor_decision, pred_fb)
        )

        # 未提交决策严禁发起新出价（v1.1.1：彻底移除 <=3s 与 0.8s 绕过路径）
        if (
            strategy == "predictor_smart_play"
            and isinstance(obs.predictor_decision, dict)
            and (
                obs.predictor_decision.get("committed") is False
                or (has_contract_ver and obs.predictor_decision.get("committed") is not True)
            )
        ):
            blocked_uncomm, block_uncomm_reason = is_decision_trade_blocked(obs.predictor_decision)
            if blocked_uncomm:
                return ActionInstruction(
                    command=CommandType.HOLD_OR_EAT_DIVIDEND,
                    dynamic_bid_cap=0,
                    wait_seconds=hold_wait_sec,
                    reason=f"终局不出价（{block_uncomm_reason}），坐等结算吃25%败方分红",
                )
            return ActionInstruction(
                command=CommandType.WAIT,
                dynamic_bid_cap=0,
                wait_seconds=0.20 if in_final_6s else 0.4,
                reason="等待预测器终局出价决策确认（committed=False，严禁绕过）",
            )

        dyn_cap, cap_note = compute_dynamic_bid_cap(
            strategy=strategy,
            arena_key=arena_key,
            base_cap=base_cap,
            ref_min=obs.ref_min,
            board_stats=obs.board_stats,
            enable_ref_floor_boost=enable_ref_floor_boost,
            predictor_decision=obs.predictor_decision,
            max_final_bid_cap=max_final_bid_cap,
            ref_max=obs.ref_max,
            prior_stop_locked=prior_stop_locked,
        )

        if strategy == "pure_afk_dividend" or dyn_cap <= 0:
            # 新版契约下 W 缺失（None）且未触发显式停手/锁定时严格 WAIT（绝不退回 target_bid/recommended_cap/ref_min）
            if (
                strategy == "predictor_smart_play"
                and isinstance(obs.predictor_decision, dict)
                and pred_fb is not None
                and not prior_stop_locked
                and not is_decision_trade_blocked(obs.predictor_decision)[0]
                and pred_fb_action not in ("stop", "fold", "hold")
                and pred_rec_btn != "none"
            ):
                w_st, _, w_msg = _resolve_walk_away_ceiling(obs.predictor_decision, pred_fb)
                raw_rc = pred_fb.get("recommended_cap")
                explicit_zero_rc = raw_rc is not None and not isinstance(raw_rc, bool) and int(raw_rc) <= 0
                if w_st == "missing" and not explicit_zero_rc:
                    return ActionInstruction(
                        command=CommandType.WAIT,
                        dynamic_bid_cap=0,
                        wait_seconds=FINAL_BID_FAST_POLL_INTERVAL_SEC if in_final_6s else 0.35,
                        reason=w_msg or cap_note,
                    )
            return ActionInstruction(
                command=CommandType.HOLD_OR_EAT_DIVIDEND,
                dynamic_bid_cap=0,
                wait_seconds=hold_wait_sec,
                reason=f"终局不出价（{cap_note}），坐等结算吃25%败方分红",
            )

        if pred_fb_action in ("hold", "fold", "stop"):
            return ActionInstruction(
                command=CommandType.HOLD_OR_EAT_DIVIDEND,
                dynamic_bid_cap=dyn_cap,
                wait_seconds=hold_wait_sec,
                reason=str((pred_fb or {}).get("reason") or f"预测器判定当前已领先/暂缓，收手阈值 {dyn_cap:,}"),
            )

        if pred_fb is not None and not is_legacy_fb and pred_fb_action != "bid":
            return ActionInstruction(
                command=CommandType.HOLD_OR_EAT_DIVIDEND,
                dynamic_bid_cap=dyn_cap,
                wait_seconds=hold_wait_sec,
                reason=str(
                    pred_fb.get("reason")
                    or f"统一执行门禁：action={pred_fb_action or 'missing'} 非 bid，停手观望"
                ),
            )

        if snap.is_leading:
            return ActionInstruction(
                command=CommandType.HOLD_OR_EAT_DIVIDEND,
                dynamic_bid_cap=dyn_cap,
                wait_seconds=hold_wait_sec,
                reason=f"已以 {max(snap.my_bid, snap.highest_bid):,} 领先（收手阈值 {dyn_cap:,}），停止操作等待成交",
            )

        if snap.bid_chances_left is not None and snap.bid_chances_left <= 0:
            return ActionInstruction(
                command=CommandType.HOLD_OR_EAT_DIVIDEND,
                dynamic_bid_cap=dyn_cap,
                wait_seconds=FINAL_BID_FAST_POLL_INTERVAL_SEC if in_final_6s else 0.8,
                reason="本局 5 次出价机会已用完，等待结算",
            )

        if bid_cooldown_remaining > 0:
            return ActionInstruction(
                command=CommandType.WAIT,
                dynamic_bid_cap=dyn_cap,
                wait_seconds=min(FINAL_BID_FAST_POLL_INTERVAL_SEC if in_final_6s else 0.6, bid_cooldown_remaining),
                reason=f"刚提交过出价，防连点冷却剩余 {bid_cooldown_remaining:.1f}s",
            )

        step = get_arena_bid_step(arena_key)
        next_bid = compute_next_legal_bid(snap.highest_bid, arena_key)
        bid_expr = (
            f"当前最高 {snap.highest_bid:,} + 最低加价 {step:,} = {next_bid:,}"
            if snap.highest_bid > 0
            else f"无人出价，首口起拍 {next_bid:,}"
        )

        if (
            strategy == "nicole_pressure_310w"
            and dyn_cap <= 3_100_000
            and snap.highest_bid >= 3_100_000
        ):
            return ActionInstruction(
                command=CommandType.HOLD_OR_EAT_DIVIDEND,
                dynamic_bid_cap=dyn_cap,
                wait_seconds=hold_wait_sec,
                reason=f"场上已有人出价 {snap.highest_bid:,}，妮可压分不追高，保本吃分红",
            )

        # Codex 统一执行门禁：新版契约必须提供合法网格内的 target_bid，严格校验 action=="bid" 且 next_legal <= target <= min(W, eff_W, hard_cap)
        raw_target_bid = pred_fb.get("target_bid") if pred_fb is not None else None
        if has_contract_ver and raw_target_bid is None:
            return ActionInstruction(
                command=CommandType.WAIT,
                dynamic_bid_cap=0,
                wait_seconds=FINAL_BID_FAST_POLL_INTERVAL_SEC if in_final_6s else 0.35,
                reason="统一执行门禁：新版契约缺少 target_bid，严格等待",
            )
        has_single_exec_target = pred_fb is not None and raw_target_bid is not None
        auth_target_bid = int(raw_target_bid) if has_single_exec_target else 0
        if has_single_exec_target:
            if pred_fb_action != "bid":
                return ActionInstruction(
                    command=CommandType.HOLD_OR_EAT_DIVIDEND,
                    dynamic_bid_cap=dyn_cap,
                    wait_seconds=hold_wait_sec,
                    reason=str(
                        (pred_fb or {}).get("reason")
                        or f"单一执行契约：action={pred_fb_action or 'unknown'} 非 bid，停手观望"
                    ),
                )
            if auth_target_bid <= 0 or auth_target_bid > dyn_cap:
                return ActionInstruction(
                    command=CommandType.HOLD_OR_EAT_DIVIDEND,
                    dynamic_bid_cap=dyn_cap,
                    wait_seconds=hold_wait_sec,
                    reason=f"单一执行契约：预测器授权目标价 {auth_target_bid:,} 超出允许上限 {dyn_cap:,}，中止加价",
                )
            if next_bid > auth_target_bid:
                return ActionInstruction(
                    command=CommandType.HOLD_OR_EAT_DIVIDEND,
                    dynamic_bid_cap=dyn_cap,
                    wait_seconds=hold_wait_sec,
                    reason=(
                        f"{bid_expr} > 预测器授权目标价 {auth_target_bid:,}（放弃线 {dyn_cap:,}），"
                        "绝不自行追至放弃线，停止加价"
                    ),
                )
            if not is_legal_bid_on_grid(
                auth_target_bid,
                arena_key,
                current_highest_bid=snap.highest_bid,
            ):
                return ActionInstruction(
                    command=CommandType.HOLD_OR_EAT_DIVIDEND,
                    dynamic_bid_cap=dyn_cap,
                    wait_seconds=hold_wait_sec,
                    reason=(
                        f"统一执行门禁：预测器授权目标价 {auth_target_bid:,} 不在场次合法出价网格上"
                        f"（next_legal={next_bid:,}, step={step:,}），拒绝执行"
                    ),
                )

        if next_bid <= dyn_cap:
            # 预测器 timing 门控（如博弈后手/留 3 次给收尾窗，在 fire_at_s_left 前暂不出价）
            if pred_fb is not None:
                hold_timing, timing_reason = _should_hold_for_timing(
                    pred_fb.get("timing"), obs.countdown_sec
                )
                if hold_timing:
                    return ActionInstruction(
                        command=CommandType.WAIT,
                        dynamic_bid_cap=dyn_cap,
                        wait_seconds=0.20 if in_final_6s else 0.4,
                        reason=f"终局出价时机等待：{timing_reason}",
                    )

            # 4C 4 态卡芙卡处理：移除 <5s 无条件放行绕过，且不做硬编码 15-20% 折价
            eff_kafka_status = str(snap.kafka_status or KafkaStatus.UNKNOWN.value).upper()
            if eff_kafka_status == KafkaStatus.UNKNOWN.value and snap.kafka_seat is not None:
                eff_kafka_status = (
                    KafkaStatus.PRESENT_ACTIVE.value
                    if snap.kafka_has_bid
                    else KafkaStatus.PRESENT_SILENT.value
                )
            if eff_kafka_status == KafkaStatus.PRESENT_SILENT.value:
                return ActionInstruction(
                    command=CommandType.WAIT,
                    dynamic_bid_cap=dyn_cap,
                    wait_seconds=FINAL_BID_FAST_POLL_INTERVAL_SEC if in_final_6s else 0.5,
                    reason=(
                        f"{bid_expr} ≤ 收手阈值 {dyn_cap:,}，但卡芙卡({snap.kafka_seat or '?'}P)"
                        f"处于 PRESENT_SILENT（在场未出价，余{obs.countdown_sec if obs.countdown_sec is not None else '?'}s），"
                        "遵守 4C 规则不因 <5s 无条件抢跑"
                    ),
                )
            kafka_tag = (
                f"[卡妈{snap.kafka_seat or '?'}P已动·跟进]"
                if eff_kafka_status == KafkaStatus.PRESENT_ACTIVE.value
                else ""
            )
            eff_btn = pred_rec_btn if pred_rec_btn in ("min_bid", "confirm_bid") else "min_bid"
            btn_desc = "直接点确认出价" if eff_btn == "confirm_bid" else "执行最低出价+确认"
            target_note = f"授权={auth_target_bid:,} / " if has_single_exec_target else ""
            return ActionInstruction(
                command=CommandType.SUBMIT_MIN_BID,
                target_text="确认出价" if eff_btn == "confirm_bid" else "最低出价",
                target_area="终局-确认出价按钮" if eff_btn == "confirm_bid" else "终局-最低出价按钮",
                dynamic_bid_cap=dyn_cap,
                wait_seconds=FINAL_BID_FAST_POLL_INTERVAL_SEC if in_final_6s else 0.6,
                cooldown_seconds=0.8 if in_final_6s else 1.5,
                recommended_button=eff_btn,
                target_bid=auth_target_bid,
                reason=f"{kafka_tag}{bid_expr} ≤ {target_note}收手阈值 {dyn_cap:,}（{cap_note}），{btn_desc}",
            )

        return ActionInstruction(
            command=CommandType.HOLD_OR_EAT_DIVIDEND,
            dynamic_bid_cap=dyn_cap,
            wait_seconds=hold_wait_sec,
            reason=f"{bid_expr} > 收手阈值 {dyn_cap:,}（{cap_note}），不再加价坐等吃25%分红",
        )

    if obs.phase == "COIN_REWARD_POPUP":
        return ActionInstruction(
            command=CommandType.CONFIRM_COIN_REWARD,
            target_text="确认",
            target_area="硬币结算-确认按钮",
            wait_seconds=1.1,
            reason="结算硬币获得弹窗：点击「确认」返回大厅",
        )

    if obs.phase == "REWARD_CONFIRM_MODAL":
        return ActionInstruction(
            command=CommandType.CONFIRM_REWARD_MODAL,
            target_text="确认",
            wait_seconds=1.2,
            reason="战利品选物二次确认弹窗：点击「确认」将未选物品转化为竞拍硬币",
        )

    if obs.phase == "REWARD_SELECT":
        return ActionInstruction(
            command=CommandType.CONFIRM_REWARD_SELECT_NEXT,
            target_text="下一步",
            target_area="选物-下一步按钮",
            wait_seconds=1.4,
            reason="战利品选物界面（选择物品放入研究站仓库）：点击「下一步」自动转化为竞拍硬币",
        )

    if obs.phase == "SETTLEMENT":
        return ActionInstruction(
            command=CommandType.CONFIRM_SETTLEMENT_NEXT,
            target_text="下一步",
            target_area="结算-下一步按钮",
            wait_seconds=1.5,
            reason="对局结算完成：自动点击「下一步」归档并返回大厅",
        )

    return ActionInstruction(
        command=CommandType.WAIT,
        wait_seconds=1.0,
        reason="过渡动画或加载中：静默等待画面就绪（不盲点）",
    )


def _parse_signed_settlement_value(raw_text: str) -> tuple[int | None, int | None]:
    """解析结算页带符号金额，返回 (abs_value, explicit_sign: +1/-1/None)。"""
    cleaned = str(raw_text).strip().replace("−", "-").replace("—", "-").replace("–", "-")
    if not cleaned:
        return None, None
    m = re.search(r"([+-])?\s*(\d[\d,\.]*\s*[kKmM万]?)", cleaned)
    if not m:
        return None, None
    sign_ch = m.group(1)
    mag = parse_currency_value(m.group(2))
    if mag is None:
        return None, None
    explicit_sign = 1 if sign_ch == "+" else (-1 if sign_ch == "-" else None)
    return abs(int(mag)), explicit_sign


def _extract_ocr_center_xy(res: Any) -> tuple[float, float] | None:
    c = getattr(res, "center", None)
    if c is None:
        return None
    if hasattr(c, "x") and hasattr(c, "y"):
        return float(c.x), float(c.y)
    if isinstance(c, tuple | list) and len(c) >= 2:
        return float(c[0]), float(c[1])
    return None


def _sanitize_settlement_net_delta(
    *,
    won: bool,
    actual_val: int,
    winner_cost: int,
    net_delta: int,
    dividend_triggered: bool,
    arena: str = "upstart",
) -> int:
    """对结算净盈亏执行物理合理性校验，拦截误抓获拍者亏空或他席盈亏。"""
    canon = canonical_arena_key(arena)
    entry_fee = ARENA_ENTRY_FEES.get(canon, 0)
    if won:
        if actual_val > 0 and winner_cost > 0:
            gross = actual_val - winner_cost
            max_cost_pad = max(500_000, entry_fee + 500_000)
            if (
                net_delta == 0
                or net_delta > gross + 50_000
                or net_delta < gross - max_cost_pad
            ):
                return gross
        return net_delta

    # 败方绝不按获拍者「真值 - 成交价」计算净盈亏（防止动画期/误读把获拍者亏损当成本人 -438万/-621万）
    if (
        winner_cost > 0
        and actual_val > 0
        and net_delta == (actual_val - winner_cost)
        and abs(net_delta) > 500_000
    ):
        return 0
    if net_delta < -1_500_000:
        return 0
    if (
        net_delta > 0
        and not dividend_triggered
        and actual_val > 0
        and winner_cost > 0
        and compute_exact_dividend(actual_val, winner_cost) == 0
    ):
        return 0
    return net_delta


def parse_settlement_snapshot_from_ocr_map(
    ocr_map: dict[str, Any],
    frame_shape: tuple[int, ...] = (1080, 1920),
    arena: str = "upstart",
) -> SettlementSnapshot:
    """基于经验证的 720p 空间 ROI 坐标解析结算画面，严格隔离 1P 净盈亏与 2P/3P/4P 及无关数值框。

    720p 基准坐标系（对齐 zzz-auction-predictor vision.py:4430-4639）：
    - 顶部胜负横幅：x=480..770, y=90..185
    - 盲盒价值：x=265..425, y=312..365
    - 获拍者花费：x=425..565, y=312..365
    - 获拍者收益：x=320..520, y=375..425
    - 左下 3 位未获拍者（1P/2P/3P/4P）：y=470..548，3 列 x in [270..372], [372..466], [466..565]
      （未获拍时 1P 固定位于第 0 列，绝不误抓 2P/3P/4P 或获拍者亏损）。
    """
    if not ocr_map:
        return SettlementSnapshot(
            won=False,
            dividend_triggered=False,
            actual_value=0,
            winner_cost=0,
            net_delta=0,
            value_verified=False,
        )

    img_h = int(frame_shape[0]) if len(frame_shape) >= 2 and int(frame_shape[0]) > 0 else 1080
    img_w = int(frame_shape[1]) if len(frame_shape) >= 2 and int(frame_shape[1]) > 0 else 1920
    sx = 1280.0 / float(img_w)
    sy = 720.0 / float(img_h)

    items: list[tuple[float, float, str]] = []
    raw_texts: list[str] = []
    for text, mrl in ocr_map.items():
        clean = str(text).strip()
        if not clean:
            continue
        raw_texts.append(clean)
        if mrl is None:
            continue
        results = getattr(mrl, "results", None)
        if not results:
            max_r = getattr(mrl, "max", None)
            results = [max_r] if max_r is not None else []
        for res in results:
            xy = _extract_ocr_center_xy(res)
            if xy is None:
                continue
            items.append((xy[0] * sx, xy[1] * sy, clean))

    # 若调用方仅提供无坐标框的桩字典（如单元测试 {text: None}），平滑回退到文本解析
    if not items:
        return parse_settlement_snapshot(raw_texts, arena=arena)

    joined_all = " ".join(t for _, _, t in items)

    # 1. 顶部胜负横幅（x=480..770, y=90..185；若未扫到再放宽至 y<=210）
    banner_lost_keys = (
        "失之交臂",
        "遗憾离场",
        "空手而归",
        "未获拍",
        "焉知非福",
        "LOST",
        "IOST",
        "1OST",
        "L0ST",
        "惜败",
    )
    banner_won_keys = (
        "满载而归",
        "血本无归",
        "高价接盘",
        "WON",
        "W0N",
        "一举拿下",
        "恭喜",
    )
    banner_txt = " ".join(
        t for x, y, t in items if 480.0 <= x <= 770.0 and 90.0 <= y <= 185.0
    ).upper()
    if not banner_txt:
        banner_txt = " ".join(
            t for x, y, t in items if 420.0 <= x <= 840.0 and 60.0 <= y <= 210.0
        ).upper()
    banner_lost = any(k in banner_txt for k in banner_lost_keys)
    banner_won = any(k in banner_txt for k in banner_won_keys)

    # 2. 盲盒价值（x=265..425, y=312..365）与获拍者花费（x=425..565, y=312..365）
    actual_candidates: list[tuple[float, int]] = []
    cost_candidates: list[tuple[float, int]] = []
    for x, y, t in items:
        t_norm = t.strip()
        if not t_norm or t_norm.startswith(("+", "-", "−", "—", "–")):
            continue
        if 312.0 <= y <= 365.0:
            if 265.0 <= x <= 425.0:
                stripped = re.sub(r"^盲盒价值[:：\s]*", "", t_norm).strip()
                val = parse_currency_value(stripped) if stripped else None
                if val is not None and 1_000 <= val <= 200_000_000:
                    actual_candidates.append((abs(y - 338.0), int(val)))
            elif 425.0 < x <= 565.0:
                stripped = re.sub(r"^获拍者花费[:：\s]*", "", t_norm).strip()
                val = parse_currency_value(stripped) if stripped else None
                if val is not None and 1_000 <= val <= 200_000_000:
                    cost_candidates.append((abs(y - 338.0), int(val)))
        # 兼容标签与数值合并在同一个 OCR 框中（中心 y 可能略高于 312）
        elif 285.0 <= y < 312.0:
            if 250.0 <= x <= 440.0 and "盲盒价值" in t_norm:
                m_inline = re.search(r"盲盒价值[:：\s]*(\d[\d,\.]*\s*[kKmM万]?)", t_norm)
                val = parse_currency_value(m_inline.group(1)) if m_inline else None
                if val is not None and 1_000 <= val <= 200_000_000:
                    actual_candidates.append((abs(y - 338.0) + 10.0, int(val)))
            elif 415.0 <= x <= 575.0 and "获拍者花费" in t_norm:
                m_inline = re.search(r"获拍者花费[:：\s]*(\d[\d,\.]*\s*[kKmM万]?)", t_norm)
                val = parse_currency_value(m_inline.group(1)) if m_inline else None
                if val is not None and 1_000 <= val <= 200_000_000:
                    cost_candidates.append((abs(y - 338.0) + 10.0, int(val)))

    actual_val = min(actual_candidates, key=lambda pair: (pair[0], -pair[1]))[1] if actual_candidates else 0
    winner_cost = min(cost_candidates, key=lambda pair: (pair[0], -pair[1]))[1] if cost_candidates else 0

    # 3. 获拍者收益（x=320..520, y=375..425）
    winner_profit: int | None = None
    for x, y, t in sorted(items, key=lambda e: (abs(e[1] - 399.0), e[0])):
        if 320.0 <= x <= 520.0 and 375.0 <= y <= 425.0:
            mag, exp_sign = _parse_signed_settlement_value(t)
            if mag is not None:
                if exp_sign is not None:
                    sign = exp_sign
                elif actual_val > 0 and winner_cost > 0:
                    sign = -1 if actual_val < winner_cost else 1
                else:
                    sign = 1
                winner_profit = sign * mag
                break
    if winner_profit is None and actual_val > 0 and winner_cost > 0:
        winner_profit = actual_val - winner_cost

    # 4. 左下 3 位未获拍者（y=470..548，3 列升序，1P 未获拍时固定在 col 0）
    cols: tuple[tuple[float, float], ...] = ((270.0, 372.0), (372.0, 466.0), (466.0, 565.0))
    non_winners: dict[str, int | None] = {}
    col_records: list[dict[str, Any]] = []
    for col_idx, (cx0, cx1) in enumerate(cols):
        seat: str | None = None
        pnl_val: int | None = None
        for x, y, t in sorted(items, key=lambda e: (e[1], e[0])):
            if not (cx0 <= x <= cx1 and 470.0 <= y <= 548.0):
                continue
            m_seat = re.search(r"([1-4Il])\s*[Pp]", t)
            if m_seat and y <= 512.0:
                ch = m_seat.group(1)
                seat = "1P" if ch in ("1", "I", "l") else f"{ch}P"
                tail = t[m_seat.end() :].strip()
                if tail and pnl_val is None:
                    mag, exp_sign = _parse_signed_settlement_value(tail)
                    if mag is not None:
                        pnl_val = (exp_sign if exp_sign is not None else -1) * mag
                continue
            if y >= 500.0 and pnl_val is None:
                mag, exp_sign = _parse_signed_settlement_value(t)
                if mag is not None:
                    sign = exp_sign if exp_sign is not None else -1
                    pnl_val = sign * mag
        col_records.append({"col_idx": col_idx, "seat": seat, "pnl_val": pnl_val})
        if seat is not None:
            non_winners[seat] = pnl_val

    # 5. 1P 锚定胜负与本人净盈亏归属（对齐 vision.py:4582-4638）
    col0 = col_records[0] if col_records else {"seat": None, "pnl_val": None}
    col1_seat = col_records[1]["seat"] if len(col_records) > 1 else None
    col2_seat = col_records[2]["seat"] if len(col_records) > 2 else None
    cols12_are_rivals = (
        col1_seat in ("2P", "3P", "4P")
        and col2_seat in ("2P", "3P", "4P")
        and col1_seat != col2_seat
    )
    if banner_lost and not banner_won:
        my_won = False
        if "1P" not in non_winners and col0["seat"] in (None, "1P") and col0["pnl_val"] is not None:
            non_winners["1P"] = col0["pnl_val"]
        my_net_profit = non_winners.get("1P")
    elif "1P" in non_winners:
        my_won = False
        my_net_profit = non_winners.get("1P")
    elif cols12_are_rivals and col0["seat"] is None and col0["pnl_val"] is not None and not banner_won:
        my_won = False
        non_winners["1P"] = col0["pnl_val"]
        my_net_profit = col0["pnl_val"]
    elif (
        (len(non_winners) == 3 and set(non_winners.keys()) == {"2P", "3P", "4P"})
        or (banner_won and not banner_lost)
    ):
        my_won = True
        my_net_profit = winner_profit
    else:
        my_won = False
        my_net_profit = non_winners.get("1P")

    raw_net_delta = int(my_net_profit) if my_net_profit is not None else 0
    val_plausible = is_plausible_settlement_value(actual_val, arena)
    div_amount = (
        compute_exact_dividend(actual_val, winner_cost)
        if (val_plausible and winner_cost > 0)
        else 0
    )
    dividend = (not my_won) and (
        (div_amount > 0)
        or (not val_plausible and "焉知非福" in joined_all)
        or (winner_cost == 0 and actual_val == 0 and raw_net_delta > 0)
    )
    net_delta = _sanitize_settlement_net_delta(
        won=my_won,
        actual_val=actual_val if val_plausible else 0,
        winner_cost=winner_cost,
        net_delta=raw_net_delta,
        dividend_triggered=dividend,
        arena=arena,
    )
    return SettlementSnapshot(
        won=my_won,
        dividend_triggered=dividend,
        actual_value=actual_val,
        winner_cost=winner_cost,
        net_delta=net_delta,
        value_verified=val_plausible,
    )


def parse_settlement_snapshot(
    ocr_texts: list[str],
    arena: str = "upstart",
) -> SettlementSnapshot:
    """解析开箱结算画面信息（纯文本兼容模式；3C.5 精确整数分红 + 防跨盒误抓护栏）。"""
    cleaned_tokens = [str(t).strip() for t in ocr_texts if str(t).strip()]
    joined = " ".join(cleaned_tokens)

    def _extract_labeled_unsigned_value(label: str) -> int:
        # 1) 优先逐 token 紧邻匹配（标签同行数值或紧随其后的纯数值 token），避免跨过其他标签抓错框
        for idx, tok in enumerate(cleaned_tokens):
            if label in tok:
                tail = tok.split(label, 1)[1].strip()
                m_inline = re.match(r"^[:：\s]*(\d[\d,\.]*\s*[kKmM万]?)", tail)
                if m_inline:
                    v = parse_currency_value(m_inline.group(1))
                    if v is not None and v >= 1_000:
                        return int(v)
                if not tail and idx + 1 < len(cleaned_tokens):
                    nxt = cleaned_tokens[idx + 1]
                    if not nxt.startswith(("+", "-", "−", "—", "–")) and re.fullmatch(
                        r"\d[\d,\.]*\s*[kKmM万]?", nxt
                    ):
                        v = parse_currency_value(nxt)
                        if v is not None and v >= 1_000:
                            return int(v)
        # 2) 仅允许标签与数值间无其他中文/席位标签的紧凑匹配
        m_compact = re.search(rf"{label}[:：\s]*(\d[\d,\.]*\s*[kKmM万]?)", joined)
        if m_compact:
            v = parse_currency_value(m_compact.group(1))
            if v is not None and v >= 1_000:
                return int(v)
        return 0

    actual_val = _extract_labeled_unsigned_value("盲盒价值")
    winner_cost = _extract_labeled_unsigned_value("获拍者花费")

    lost_hit = any(k in joined for k in ("BID LOST", "BID IOST", "BID 1OST", "失之交臂", "焉知非福"))
    won_hit = any(k in joined for k in ("满载而归", "BID WON", "血本无归", "高价接盘", "拍下", "恭喜获得"))

    net_delta = 0
    # 败方优先匹配显式 1P 后的带符号盈亏，避免误抓 2P/3P/4P 或获拍者亏损
    if lost_hit and not won_hit:
        m_1p = re.search(r"(?<!\d)1\s*[Pp][:：\s]*([+\-−—–]\s*\d[\d,\.]*\s*[kKmM万]?)", joined)
        if m_1p:
            mag, exp_sign = _parse_signed_settlement_value(m_1p.group(1))
            if mag is not None:
                net_delta = (exp_sign if exp_sign is not None else -1) * mag
    if net_delta == 0:
        m_net = re.search(r"([+\-−—–]\s*\d[\d,\.]*\s*[kKmM万]?)", joined)
        if m_net:
            mag, exp_sign = _parse_signed_settlement_value(m_net.group(1))
            if mag is not None:
                net_delta = (exp_sign if exp_sign is not None else 1) * mag

    won = (not lost_hit) and (
        won_hit
        or (
            actual_val > 0
            and winner_cost > 0
            and net_delta != 0
            and net_delta == (actual_val - winner_cost)
        )
    )

    val_plausible = is_plausible_settlement_value(actual_val, arena)
    div_amount = (
        compute_exact_dividend(actual_val, winner_cost)
        if (val_plausible and winner_cost > 0)
        else 0
    )
    dividend = (not won) and (
        (div_amount > 0)
        or (not val_plausible and "焉知非福" in joined)
        or (winner_cost == 0 and actual_val == 0 and net_delta > 0)
    )

    net_delta = _sanitize_settlement_net_delta(
        won=won,
        actual_val=actual_val if val_plausible else 0,
        winner_cost=winner_cost,
        net_delta=net_delta,
        dividend_triggered=dividend,
        arena=arena,
    )

    return SettlementSnapshot(
        won=won,
        dividend_triggered=dividend,
        actual_value=actual_val,
        winner_cost=winner_cost,
        net_delta=net_delta,
        value_verified=val_plausible,
    )
