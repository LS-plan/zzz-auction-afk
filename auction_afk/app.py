from __future__ import annotations

import re
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from one_dragon.base.geometry.point import Point
from one_dragon.base.operation.operation_edge import node_from
from one_dragon.base.operation.operation_node import operation_node
from one_dragon.base.operation.operation_notify import NotifyTiming, node_notify
from one_dragon.base.operation.operation_round_result import OperationRoundResult
from one_dragon.utils.log_utils import log
from zzz_od.application.zzz_application import ZApplication
from zzz_od.operation.back_to_normal_world import BackToNormalWorld

from . import const
from .config import AuctionAfkConfig
from .const import (
    ROI_COUNTDOWN_1080,
    ROI_FINAL_ACTION_BAR_1080,
    ROI_FINAL_EXIT_SENTINEL_1080,
    ROI_FINAL_LEADERBOARD_1080,
    ROI_FINAL_RIGHT_EXTENDED_1080,
    ROI_FINAL_TOP1_BID_1080,
    ROI_MY_PENDING_BID_1080,
    compute_next_legal_bid,
)
from .input_helper import smart_click_point, smart_tap_key
from .predictor_bridge import ACTIVATION_HINT, PredictorBridgeClient
from .state_parser import (
    AGENT_OCR_NAMES,
    ARENA_DISPLAY_NAMES,
    FINAL_BID_FAST_POLL_INTERVAL_SEC,
    FINAL_BID_FAST_POLL_THRESHOLD_SEC,
    PHASE_DURATION_DEFAULTS,
    ActionInstruction,
    BidIntent,
    CommandType,
    DecisionStabilityGate,
    FinalBidSnapshot,
    FrameObservation,
    KafkaStatus,
    SettlementSnapshot,
    compute_exact_dividend,
    detect_bought_clue_this_round,
    detect_lobby_equipped_agent,
    detect_phase_and_round,
    extract_lobby_coins,
    is_decision_stale_or_busy,
    is_decision_trade_blocked,
    is_plausible_settlement_value,
    is_provisional_or_wait_decision,
    parse_countdown_seconds,
    parse_currency_value,
    parse_draft_bid_amount,
    parse_final_bid_seat_bids_from_ocr,
    parse_final_bid_snapshot,
    parse_private_clue_cards_from_ocr,
    parse_ref_range_from_header,
    parse_settlement_snapshot_from_ocr_map,
    parse_shop_clue_cards_from_ocr,
    parse_shop_quota_from_ocr,
    plan_next_instruction,
    verify_draft_bid_against_intent,
)
from .vision_scanner import (
    REF_H,
    REF_W,
    ROI_HEADER_REF,
    FrameDiffGate,
    detect_kafka_opponent_seat,
    detect_kafka_row_in_final_leaderboard,
    is_auction_slot_leading,
    is_continue_btn_enabled,
    is_player1_ready_clue,
    is_player1_ready_match,
    is_screen_black,
    quick_scan_board_hsv,
)

if TYPE_CHECKING:
    from zzz_od.context.zzz_context import ZContext

StatsWriter = Callable[[str, str, bool, bool, int], None]

STRATEGY_DISPLAY_NAMES: dict[str, str] = {
    "predictor_smart_play": "预测器智能联动",
    "public_snipe_20w": "大众场跟拍收手",
    "pure_afk_dividend": "纯挂机吃分红",
    "smart_floor_arbitrage": "智能保底捡漏",
    "nicole_pressure_310w": "富豪场妮可压分",
}

# 结算页满帧展开最短停留时间（秒），避免未展开完就点下一步导致丢帧或动画期误读
SETTLEMENT_FULL_BOARD_DWELL_SEC: float = 2.0
# 结算页盲盒价值滚动计数器等待稳态上限（秒），防 OCR 漏读时无限停留
SETTLEMENT_MAX_DWELL_SEC: float = 4.5

# 终局退出/结算/弹窗哨兵关键词（只要命中任一，立刻失效 BidIntent 并退出终局快路径）
_FINAL_BID_EXIT_TOKENS: tuple[str, ...] = (
    "满载而归",
    "失之交臂",
    "焉知非福",
    "盲盒价值",
    "BID WON",
    "BID LOST",
    "BID IOST",
    "下一步",
    "选择物品",
    "放入研究站仓库",
    "前往仓库",
    "当前已是最高出价",
    "已达出价上限",
    "玩家详情",
    "其他设备登录",
    "连接已断开",
    "返回登录",
)

# 终局操作区身份锚点（缺失全部锚点即认为可能已离场）
_FINAL_BID_ACTION_ANCHORS: tuple[str, ...] = (
    "最低出价",
    "确认出价",
    "已领先",
    "请提高出价",
    "可出价次数",
)


def _offset_ocr_map(ocr_map: dict, dx_px: int, dy_px: int) -> dict:
    """将局部裁剪 ROI 的 OCR 框显式平移至整屏像素坐标系（3B：x_global = x_roi + x0, y_global = y_roi + y0）。"""
    if not ocr_map or (dx_px == 0 and dy_px == 0):
        return ocr_map
    shifted: dict[Any, Any] = {}
    for text, mrl in ocr_map.items():
        if mrl is None:
            shifted[text] = None
            continue
        raw_results = getattr(mrl, "results", None)
        if not raw_results:
            max_r = getattr(mrl, "max", None)
            raw_results = [max_r] if max_r is not None else []
        new_results = []
        for res in raw_results:
            c = getattr(res, "center", None)
            if c is None:
                continue
            new_c = SimpleNamespace(x=float(c.x) + dx_px, y=float(c.y) + dy_px)
            new_results.append(SimpleNamespace(center=new_c))
        if new_results:
            shifted[text] = SimpleNamespace(max=new_results[0], results=new_results)
        else:
            shifted[text] = mrl
    return shifted


def _format_wan(value: int, *, signed: bool = False) -> str:
    """将金额格式化为易读中文万位表示（如 269.7万 / +32.5万 / -15.3万）。"""
    sign = ("+" if value >= 0 else "-") if signed else ("-" if value < 0 else "")
    abs_val = abs(int(value))
    if abs_val >= 10_000:
        return f"{sign}{abs_val / 10_000.0:.1f}万"
    return f"{sign}{abs_val:,}"


def _format_millions(value: int, *, signed: bool = False) -> str:
    """将持币余额格式化为 M/万 缩写（如 4.45M / +1.18M）。"""
    sign = ("+" if value >= 0 else "-") if signed else ("-" if value < 0 else "")
    abs_val = abs(int(value))
    if abs_val >= 1_000_000:
        return f"{sign}{abs_val / 1_000_000.0:.2f}M"
    return _format_wan(value, signed=signed)


class AuctionAfkApp(ZApplication):
    """拍卖大亨全自动游玩与挂机 12 节点状态机（新贵场·叶瞬光 × 本地预测器双端闭环）。

    每个真实游戏界面均对应独立 @operation_node 节点，保证一条龙顶部灵动岛
    始终准确展示当前所处阶段，并输出全链路感知/预测器/点击诊断日志：
    检测当前画面 -> 进入拍卖大厅 -> 大厅选场匹配 -> 等待匹配准备 -> 选择代理人 ->
    线索购买决策 <-> 公共线索等待 <-> 线索抢拍决策 -> 终局跟拍决策 ->
    结算归档返回 -> 战利品选物 -> 大厅选场匹配 / 任务完成。
    """

    def __init__(
        self,
        ctx: ZContext,
        config: AuctionAfkConfig,
        stats_writer: StatsWriter | None = None,
    ) -> None:
        ZApplication.__init__(
            self,
            ctx=ctx,
            app_id=const.APP_ID,
            op_name=const.APP_NAME,
            node_max_retry_times=60,
        )
        self.config: AuctionAfkConfig = config
        self.stats_writer: StatsWriter | None = stats_writer

        self._started_logged: bool = False
        self._activation_warned: bool = False
        self._plugin_session_id: str = uuid.uuid4().hex[:12]
        self.completed_matches: int = 0
        self._match_seq: int = 1
        self._match_dirty: bool = False
        self.in_match: bool = False
        self._active_round: int = 0
        self._last_full_texts: list[str] = []
        self.match_clue_auction_bids: dict[int, int] = {}
        self.match_final_bids: int = 0
        self.agent_switch_done: bool = False
        self.agent_switch_attempts: int = 0
        self.early_bid_triggered: bool = False
        self.last_early_rush_click_ts: float = 0.0
        self.match_kafka_seat: int | None = None
        self.match_kafka_scanned: bool = False
        self.match_kafka_ever_bid: bool = False
        self.match_kafka_last_bid: int = 0
        self.match_kafka_status: str = KafkaStatus.UNKNOWN.value
        self.match_seat_agents: dict[str, str] = {}
        self.match_click_ts: float = 0.0
        self.match_ready_clicked: bool = False
        self.saw_match_popup: bool = False
        self.last_bid_submit_ts: float = 0.0
        self.bid_cooldown_sec: float = 0.0
        self.last_auction_bid_ts: float = 0.0
        self.auction_cooldown_sec: float = 0.0
        self.last_clue_skip_ts: float = 0.0
        self.last_clue_buy_ts: float = 0.0
        self.clue_skipped_rounds: set[int] = set()
        self.clue_buy_attempts: dict[tuple[int, int], int] = {}
        self.clue_wait_key: tuple[str, int] | None = None
        self.clue_wait_entered_ts: float = 0.0
        self.clue_wait_continue_clicked_key: tuple[str, int] | None = None
        self.settlement_recorded_for_match: bool = False
        self.match_ref_min: int = 0
        self.match_ref_max: int = 0
        self._pending_ref_pair: tuple[int, int] | None = None
        self._pending_ref_max: int | None = None
        self.match_max_observed_bid: int = 0
        self.unknown_streak: int = 0
        self.nav_non_world_streak: int = 0
        self.nav_esc_steps: int = 0
        self._last_hud_log_ts: float = 0.0
        self._last_hud_msg: str = ""
        self._last_phase_logged: tuple[str, int] = ("", -1)
        self._last_ocr_map: dict = {}
        self._last_final_action_ocr_map: dict = {}
        self._in_final_bid_fast_mode: bool = False
        self._final_bid_fast_ticks: int = 0
        self._active_bid_intent: BidIntent | None = None
        self._frame_gate = FrameDiffGate(threshold=1.15)
        self._decision_gate = DecisionStabilityGate(
            dwell_seconds=1.6,
            min_countdown_for_dwell=5,
            min_consistent_hits=2,
        )
        self._idle_skip_streak: int = 0
        self._bridge = PredictorBridgeClient(base_url=config.predictor_url)

        # 会期收益统计与两阶段幂等对账账本（key = f"{plugin_session_id}:{plugin_match_seq}"）
        self.session_start_coins: int | None = None
        self.session_latest_coins: int | None = None
        self.session_won_matches: int = 0
        self.session_dividend_matches: int = 0
        self.session_net_delta: int = 0
        self.session_best_delta: int = 0
        self.session_worst_delta: int = 0
        self._session_delta_recorded: bool = False
        self._session_match_deltas: list[int] = []
        self._match_ledger: dict[str, dict[str, Any]] = {}
        self._pending_reconcile_match_id: str | None = None
        self._match_lobby_balance_before: int | None = None
        self._pending_lobby_pnl_index: int | None = None
        self._pending_lobby_pnl_delta: int | None = None
        self.session_started_at: float = time.monotonic()

        # v1.0.13 导航/超时告警/终局提速/结算留帧状态
        self._lidu_misclick_count: int = 0
        self._phase_timer_key: tuple[int, int, str] | None = None
        self._phase_started_ts: float = 0.0
        self._phase_initial_countdown: int | None = None
        self._phase_last_countdown: int | None = None
        self._phase_stable_decision_received: bool = False
        self._phase_timeout_triggered: bool = False
        self._active_bridge_timeout_alert: dict[str, Any] | None = None
        self._final_bid_uncommitted_since: float = 0.0
        self._settlement_entered_ts: float = 0.0
        self._settlement_dwell_sec: float = SETTLEMENT_FULL_BOARD_DWELL_SEC
        self._settlement_max_dwell_sec: float = SETTLEMENT_MAX_DWELL_SEC
        self._settlement_frame_pushed_once: bool = False
        self._settlement_last_actual_val: int = 0
        self._settlement_stable_val_hits: int = 0
        self._settlement_best_actual_val: int = 0
        self._settlement_best_winner_cost: int = 0

        # 实盘鲁棒性一次性标志
        self._resolution_warned: bool = False
        self._first_match_warmed: bool = False

    def _reset_match_state(self) -> None:
        """新开一局或退回大厅时清理单局状态，避免跨局串数据。"""
        if self._match_dirty:
            self._match_seq += 1
            self._match_dirty = False
        self.in_match = False
        self._active_round = 0
        self.match_clue_auction_bids.clear()
        self.match_final_bids = 0
        self.settlement_recorded_for_match = False
        self.early_bid_triggered = False
        self.last_early_rush_click_ts = 0.0
        self.match_kafka_seat = None
        self.match_kafka_scanned = False
        self.match_kafka_ever_bid = False
        self.match_kafka_last_bid = 0
        self.match_kafka_status = KafkaStatus.UNKNOWN.value
        self.match_seat_agents.clear()
        self.match_ready_clicked = False
        self.saw_match_popup = False
        self.match_ref_min = 0
        self.match_ref_max = 0
        self._pending_ref_pair = None
        self._pending_ref_max = None
        self.match_max_observed_bid = 0
        self.last_bid_submit_ts = 0.0
        self.bid_cooldown_sec = 0.0
        self.last_auction_bid_ts = 0.0
        self.auction_cooldown_sec = 0.0
        self.last_clue_skip_ts = 0.0
        self.last_clue_buy_ts = 0.0
        self.clue_skipped_rounds.clear()
        self.clue_buy_attempts.clear()
        self.clue_wait_key = None
        self.clue_wait_entered_ts = 0.0
        self.clue_wait_continue_clicked_key = None
        self._in_final_bid_fast_mode = False
        self._final_bid_fast_ticks = 0
        self._last_final_action_ocr_map = {}
        self._active_bid_intent = None
        self._frame_gate.reset()
        self._decision_gate.reset()
        self._idle_skip_streak = 0
        self._phase_timer_key = None
        self._phase_started_ts = 0.0
        self._phase_initial_countdown = None
        self._phase_last_countdown = None
        self._phase_stable_decision_received = False
        self._phase_timeout_triggered = False
        self._active_bridge_timeout_alert = None
        self._final_bid_uncommitted_since = 0.0
        self._reset_settlement_dwell_state()

    def _reset_settlement_dwell_state(self) -> None:
        self._settlement_entered_ts = 0.0
        self._settlement_frame_pushed_once = False
        self._settlement_last_actual_val = 0
        self._settlement_stable_val_hits = 0
        self._settlement_best_actual_val = 0
        self._settlement_best_winner_cost = 0

    def _log_sync(self, msg: str, *, force: bool = False) -> None:
        """统一日志输出（每 5 秒至少刷新一次心跳，状态变化立即输出）。"""
        now = time.monotonic()
        if force or msg != self._last_hud_msg or (now - self._last_hud_log_ts >= 5.0):
            log.info(f"[拍卖挂机] {msg}")
            self._last_hud_msg = msg
            self._last_hud_log_ts = now

    def _check_resolution_once(self) -> None:
        """首次捕获有效截屏时校验 16:9 宽高比，偏离超过 3% 时仅告警一次。"""
        if self._resolution_warned:
            return
        img = self.last_screenshot
        if img is None or getattr(img, "size", 0) == 0:
            return
        h, w = img.shape[:2]
        if h <= 0 or w <= 0:
            return
        self._resolution_warned = True
        if abs((w / float(h)) - (16.0 / 9.0)) > 0.03:
            log.warning(
                f"[拍卖挂机] 检测到当前窗口分辨率 {w}x{h} 非 16:9，"
                "建议切至 1920×1080 窗口模式以确保 OCR/点击坐标准确"
            )

    def _warmup_bridge_before_first_match(self, *, phase: str) -> None:
        """首局开局前向预测器发送一次非阻塞预热心跳，避免第1局 R1 冷启动卡顿。"""
        if self._first_match_warmed or not self.config.enable_predictor_bridge:
            return
        self._first_match_warmed = True
        log.info(f"[拍卖挂机][预测器] 首局开局预热（阶段={phase}）：向本地预测器发送预热心跳")
        self._bridge.warmup(
            {
                "source": "onedragon_auction_afk",
                "phase": phase,
                "round_num": 0,
                "arena": self.config.effective_arena,
                "agent_id": self._effective_agent_id(),
                "plugin_session_id": self._plugin_session_id,
                "plugin_match_seq": self._match_seq,
                "lobby_balance": self.session_latest_coins,
            },
            screen_rgb=self.last_screenshot,
        )

    def _format_profit_report(
        self,
        *,
        last_settlement: SettlementSnapshot | None = None,
    ) -> str:
        """生成清晰可读的中文收益战报正文。"""
        arena_cn = ARENA_DISPLAY_NAMES.get(self.config.effective_arena, self.config.effective_arena)
        strategy_cn = STRATEGY_DISPLAY_NAMES.get(self.config.strategy, self.config.strategy)
        lines = [
            f"【拍卖大亨收益战报】{arena_cn} · {strategy_cn}",
            (
                f"已完成：{self.completed_matches} 局"
                f"（获拍 {self.session_won_matches} 局 / 分红 {self.session_dividend_matches} 局）"
            ),
        ]
        if last_settlement is not None:
            val_str = (
                _format_wan(last_settlement.actual_value)
                if is_plausible_settlement_value(
                    last_settlement.actual_value,
                    self.config.effective_arena,
                )
                else "待核对"
            )
            match_line = (
                f"本局实值：{val_str} | "
                f"本局盈亏：{_format_wan(last_settlement.net_delta, signed=True)}"
            )
            if last_settlement.won and last_settlement.winner_cost > 0:
                match_line += f" | 获拍花费：{_format_wan(last_settlement.winner_cost)}"
            elif last_settlement.dividend_triggered:
                match_line += "（分红）"
            lines.append(match_line)
        lines.append(
            f"累计净盈亏：{_format_wan(self.session_net_delta, signed=True)}"
            f"（最高 {_format_wan(self.session_best_delta, signed=True)} / "
            f"最低 {_format_wan(self.session_worst_delta, signed=True)}）"
        )
        if self.session_start_coins is not None and self.session_latest_coins is not None:
            coin_diff = self.session_latest_coins - self.session_start_coins
            lines.append(
                f"持有硬币：{_format_millions(self.session_start_coins)} → "
                f"{_format_millions(self.session_latest_coins)}"
                f"（净变动 {_format_millions(coin_diff, signed=True)}）"
            )
        elif self.session_latest_coins is not None:
            lines.append(f"持有硬币：{_format_millions(self.session_latest_coins)}")
        return "\n".join(lines)

    def _format_compact_profit_summary(self) -> str:
        """生成紧凑单行收益摘要（拼入 finish_all 状态文本，供 @node_notify detail 携带）。"""
        parts = [
            f"已完成 {self.completed_matches} 局",
            f"获拍 {self.session_won_matches} / 分红 {self.session_dividend_matches}",
            f"净盈亏 {_format_wan(self.session_net_delta, signed=True)}",
        ]
        if self.session_start_coins is not None and self.session_latest_coins is not None:
            coin_diff = self.session_latest_coins - self.session_start_coins
            parts.append(
                f"硬币 {_format_millions(self.session_start_coins)}→"
                f"{_format_millions(self.session_latest_coins)}"
                f"({_format_millions(coin_diff, signed=True)})"
            )
        return " | ".join(parts)

    def _push_profit_notify(
        self,
        *,
        trigger: str,
        last_settlement: SettlementSnapshot | None = None,
    ) -> bool:
        """通过 OneDragon 原生 push_service 推送会期收益战报；关闭或不可用时静默跳过。"""
        interval = int(getattr(self.config, "profit_notify_interval", 5))
        if interval < 0:
            return False
        if trigger == "interval":
            # 达到目标局数时由 finish_all 统一发送唯一一份完整终局战报，避免末尾连发两条冲突推送
            if self._check_target_reached():
                return False
            if interval <= 0 or self.completed_matches <= 0 or (self.completed_matches % interval) != 0:
                return False

        notify_config = getattr(self.ctx, "notify_config", None)
        if not bool(getattr(notify_config, "enable_notify", False)):
            return False

        push_service = getattr(self.ctx, "push_service", None)
        if push_service is None or not callable(getattr(push_service, "push_async", None)):
            return False

        push_cfg = getattr(push_service, "push_config", None)
        send_img = bool(getattr(push_cfg, "send_image", False))
        title = str(getattr(notify_config, "title", None) or "拍卖大亨收益战报")
        content = self._format_profit_report(last_settlement=last_settlement)

        try:
            push_service.push_async(
                title=title,
                content=content,
                image=self.last_screenshot if send_img else None,
            )
            return True
        except Exception as exc:
            log.warning(f"[拍卖挂机][通知] 推送收益战报失败（已忽略）: {exc}")
            return False

    def _ocr_single_line(self, rect_1080: tuple[int, int, int, int]) -> str:
        """优先调用一条龙单行极速 OCR（run_ocr_single_line strict_one_line=True），低版本自动降级。"""
        img = self.last_screenshot
        if img is None or img.size == 0:
            return ""
        h, w = img.shape[:2]
        sx, sy = w / float(REF_W), h / float(REF_H)
        x0, y0, x1, y1 = rect_1080
        crop = img[
            max(0, int(y0 * sy)) : min(h, int(y1 * sy)),
            max(0, int(x0 * sx)) : min(w, int(x1 * sx)),
        ]
        if crop.size == 0:
            return ""
        fn = getattr(self.ctx.ocr, "run_ocr_single_line", None)
        if callable(fn):
            try:
                res = fn(crop, strict_one_line=True)
                if isinstance(res, str):
                    return res.strip()
            except TypeError:
                try:
                    res = fn(crop)
                    if isinstance(res, str):
                        return res.strip()
                except Exception:
                    pass
            except Exception:
                pass
        texts, _ = self._ocr_roi(rect_1080)
        return " ".join(texts).strip()

    def _ocr_roi(
        self,
        rect_1080: tuple[int, int, int, int] | None = None,
        *,
        to_global: bool = False,
    ) -> tuple[list[str], dict]:
        """对整帧或指定 1080p 裁剪区域运行 OCR，返回文本列表与原始框字典（to_global=True 显式转整屏坐标）。"""
        img = self.last_screenshot
        if img is None or img.size == 0:
            return [], {}
        dx_px = 0
        dy_px = 0
        if rect_1080 is not None:
            h, w = img.shape[:2]
            sx, sy = w / float(REF_W), h / float(REF_H)
            x0, y0, x1, y1 = rect_1080
            px0 = max(0, int(x0 * sx))
            py0 = max(0, int(y0 * sy))
            px1 = min(w, int(x1 * sx))
            py1 = min(h, int(y1 * sy))
            crop = img[py0:py1, px0:px1]
            if crop.size > 0:
                img = crop
                dx_px = px0
                dy_px = py0
        ocr_map = self.ctx.ocr.run_ocr(img) or {}
        if to_global and (dx_px != 0 or dy_px != 0):
            ocr_map = _offset_ocr_map(ocr_map, dx_px, dy_px)
        texts = [str(k).strip() for k in ocr_map if str(k).strip()]
        return texts, ocr_map

    def _find_ocr_center(self, ocr_map: dict, keywords: tuple[str, ...]) -> Point | None:
        """从整帧 OCR 结果中查找匹配关键词的中心点（精确匹配优先，自动归一到 1920x1080）。"""
        img = self.last_screenshot
        h, w = (img.shape[:2] if img is not None and img.size > 0 else (REF_H, REF_W))
        sx, sy = REF_W / float(w), REF_H / float(h)
        for exact_only in (True, False):
            for kw in keywords:
                for text, mrl in ocr_map.items():
                    s = str(text).strip()
                    matched = (s == kw) if exact_only else (kw in s)
                    if matched and getattr(mrl, "max", None) is not None:
                        c = mrl.max.center
                        return Point(int(round(c.x * sx)), int(round(c.y * sy)))
        return None

    def _find_ocr_center_in_rect(
        self,
        ocr_map: dict,
        keywords: tuple[str, ...],
        rect_1080: tuple[int, int, int, int],
    ) -> Point | None:
        """在指定 1080p 区域内精确查找关键词中心点（精确匹配优先，避免同名提示误点）。"""
        img = self.last_screenshot
        h, w = (img.shape[:2] if img is not None and img.size > 0 else (REF_H, REF_W))
        sx, sy = REF_W / float(w), REF_H / float(h)
        x0, y0, x1, y1 = rect_1080
        for exact_only in (True, False):
            for kw in keywords:
                for text, mrl in ocr_map.items():
                    s = str(text).strip()
                    matched = (s == kw) if exact_only else (kw in s)
                    if not matched:
                        continue
                    results = getattr(mrl, "results", None)
                    if not results:
                        max_r = getattr(mrl, "max", None)
                        results = [max_r] if max_r is not None else []
                    for res in results:
                        c = getattr(res, "center", None)
                        if c is None:
                            continue
                        px, py = int(round(c.x * sx)), int(round(c.y * sy))
                        if x0 <= px <= x1 and y0 <= py <= y1:
                            return Point(px, py)
        return None

    def _click_area_smart(self, area_name: str, *, press_time: float = 0.20) -> bool:
        """按画面配置区域中心执行自适应点击。"""
        area = self.ctx.screen_loader.get_area("拍卖挂机-主流程画面", area_name)
        if area is None:
            log.warning(f"[拍卖挂机][CLICK] 未找到画面区域: {area_name}")
            return False
        return smart_click_point(
            self.ctx,
            area.center,
            prefer_bg_virtual=self.config.enable_bg_virtual_click,
            press_time=press_time,
            target_label=f"area:{area_name}",
        )

    def _click_ocr_or_area(
        self,
        keywords: tuple[str, ...],
        fallback_area: str = "",
        *,
        reuse_ocr_map: dict | None = None,
        rect_1080: tuple[int, int, int, int] | None = None,
        press_time: float = 0.20,
        allow_full_ocr: bool = True,
    ) -> bool:
        """优先按 OCR 精确定位目标文本，失败时回退至标定区域（allow_full_ocr=False 严禁隐式触发整屏 OCR）。"""
        if reuse_ocr_map is not None:
            ocr_map = reuse_ocr_map
        elif allow_full_ocr:
            ocr_map = self._ocr_roi(None)[1]
        else:
            ocr_map = {}
        if rect_1080 is not None:
            pt = self._find_ocr_center_in_rect(ocr_map, keywords, rect_1080)
        else:
            pt = self._find_ocr_center(ocr_map, keywords)
        if pt is not None:
            return smart_click_point(
                self.ctx,
                pt,
                prefer_bg_virtual=self.config.enable_bg_virtual_click,
                press_time=press_time,
                target_label=f"ocr:{'/'.join(keywords[:2])}",
            )
        if fallback_area:
            return self._click_area_smart(fallback_area, press_time=press_time)
        log.warning(f"[拍卖挂机][CLICK] OCR 未找到关键词 {keywords} 且无回退区域")
        return False

    def _effective_agent_id(self) -> str | None:
        if self.config.strategy == "nicole_pressure_310w":
            return "nicole"
        ag = self.config.preferred_agent
        return ag if ag and ag != "keep" else None

    def _log_phase_change(self, phase: str, round_num: int, full_texts: list[str], extra: str = "") -> None:
        key = (phase, round_num)
        if key != self._last_phase_logged:
            prev_p, prev_r = self._last_phase_logged
            self._last_phase_logged = key
            sample = " | ".join(full_texts[:8])
            if len(sample) > 120:
                sample = sample[:120] + "..."
            log.info(
                f"[拍卖挂机][感知] 阶段切换 {prev_p or 'INIT'}(R{prev_r}) -> {phase}(R{round_num}) "
                f"{('| ' + extra) if extra else ''} | OCR=[{sample}]"
            )

    def _has_in_match_anchors(self, full_texts: list[str]) -> bool:
        """判断当前帧是否仍包含局内锚点文本，防止局内弹窗或过渡帧触发误按 ESC 退局。"""
        if not full_texts:
            return False
        joined = " ".join(full_texts)
        anchors = (
            "第1回合",
            "第2回合",
            "第3回合",
            "第4回合",
            "参考估值",
            "已有线索",
            "提前竞拍",
            "本轮已购",
            "线索购买",
            "线索拍卖",
            "抢拍阶段",
            "抢拍者",
            "公共线索",
            "盲盒",
            "我的出价",
            "最低出价",
            "1P",
            "2P",
            "3P",
            "4P",
        )
        return any(a in joined for a in anchors)

    def _is_slot_unclickable_for_auction(
        self,
        obs: FrameObservation,
        slot: int,
    ) -> tuple[bool, str]:
        """点击抢拍卡位前二次校验：若卡位已领先/已是最高出价/已获拍/已结束，严禁重复点击。"""
        card = next((c for c in obs.shop_clues if c.slot == slot), None)
        if card is not None:
            if card.is_leading:
                return True, f"卡位#{slot}已领先，跳过重复竞价"
            if card.purchased:
                return True, f"卡位#{slot}已购买/已获得，跳过点击"
            if card.expired or card.disabled:
                return True, f"卡位#{slot}已结束/不可竞价，跳过点击"

        if is_auction_slot_leading(self.last_screenshot, slot):
            return True, f"卡位#{slot}检测到绿色领先标记，跳过重复竞价"

        # OCR 兜底扫描目标卡位垂直带，拦截「已领先 / 当前已是最高出价 / 已结束 / 已获得」
        slot_y_bands = {1: (225, 458), 2: (458, 682), 3: (682, 908)}
        band = slot_y_bands.get(int(slot))
        if band and self._last_ocr_map:
            img = self.last_screenshot
            h, w = (img.shape[:2] if img is not None and img.size > 0 else (REF_H, REF_W))
            sx, sy = REF_W / float(w), REF_H / float(h)
            y0, y1 = band
            blocked_tokens = (
                "已领先",
                "当前已是最高",
                "已是最高",
                "最高出价",
                "已获得",
                "已购买",
                "已结束",
                "已成交",
                "已流拍",
                "竞拍结束",
                "已达上限",
            )
            for text, mrl in self._last_ocr_map.items():
                s = str(text).strip()
                if not s or not any(tok in s for tok in blocked_tokens):
                    continue
                results = getattr(mrl, "results", None)
                if not results:
                    max_r = getattr(mrl, "max", None)
                    results = [max_r] if max_r is not None else []
                for res in results:
                    c = getattr(res, "center", None)
                    if c is None:
                        continue
                    px, py = float(c.x) * sx, float(c.y) * sy
                    if px >= 1320.0 and y0 <= py < y1:
                        return True, f"卡位#{slot}OCR检测到「{s}」，禁止重复竞价"
        return False, ""

    def _handle_in_match_overlay(self, obs: FrameObservation) -> OperationRoundResult | None:
        """统一处理局内弹窗/误点头像玩家详情/提前抢拍横幅，保持在局内绝不误退。"""
        if obs.phase == "TRANSITION":
            self.unknown_streak = 0
            self._log_sync(f"[局内过渡] 第{obs.round_num or '?'}回合三段式横幅过渡中，原地静默等待")
            return self.round_wait(status="回合横幅过渡等待", wait=0.4)

        if obs.phase == "IN_MATCH_CONFIRM_POPUP":
            self.unknown_streak = 0
            self._log_sync("[局内弹窗] 检测到「当前已是最高出价/已达出价上限」弹窗，点击「确定」关闭", force=True)
            self._click_ocr_or_area(
                ("确定", "确认"),
                reuse_ocr_map=self._last_ocr_map,
                press_time=0.20,
            )
            return self.round_wait(status="已关闭局内提示弹窗", wait=0.8)

        if obs.phase == "PLAYER_DETAIL_POPUP":
            self.unknown_streak = 0
            self._log_sync("[局内弹窗] 检测到「玩家详情」弹窗，点击关闭/空白区域返回对局", force=True)
            closed = self._click_ocr_or_area(
                ("关闭",),
                reuse_ocr_map=self._last_ocr_map,
                press_time=0.20,
            )
            if not closed:
                # 右上角安全空白区域（远离左侧 1P~4P 头像与底部按钮）
                smart_click_point(
                    self.ctx,
                    Point(1780, 120),
                    prefer_bg_virtual=self.config.enable_bg_virtual_click,
                    press_time=0.18,
                    target_label="safe_blank:close_player_detail",
                )
            return self.round_wait(status="已关闭玩家详情弹窗", wait=0.8)

        if obs.phase == "EARLY_RUSH_BANNER":
            self.unknown_streak = 0
            self.early_bid_triggered = True
            self._log_sync("[局内过渡] 检测到提前抢拍横幅（即将进入终拍），原地等待过渡完成", force=True)
            return self.round_wait(status="提前抢拍过渡等待终拍", wait=0.8)

        if obs.phase == "EARLY_RUSH_CONFIRM_MODAL":
            self.unknown_streak = 0
            self._log_sync("[指令] 提前竞拍二次确认弹窗：点击「确认」", force=True)
            ok = self._click_ocr_or_area(
                ("确认", "确定"),
                reuse_ocr_map=self._last_ocr_map,
                press_time=0.20,
            )
            if ok:
                self.early_bid_triggered = True
            return self.round_wait(status="已确认提前竞拍", wait=1.0)

        return None

    def _find_kicked_return_button(self, ocr_map: dict) -> tuple[str, Point] | None:
        """从顶号/断线弹窗 OCR 框中安全定位「返回」/「确认」按钮，避开左上角导航返回键与正文长句。"""
        if not ocr_map:
            return None
        img = self.last_screenshot
        h, w = (img.shape[:2] if img is not None and img.size > 0 else (REF_H, REF_W))
        sx, sy = REF_W / float(w), REF_H / float(h)

        exact_targets = ("返回", "返回登录", "确认", "确定")
        sub_targets = ("返回", "确认", "确定")

        for exact_only, targets in ((True, exact_targets), (False, sub_targets)):
            for kw in targets:
                for text, mrl in ocr_map.items():
                    s = str(text).strip()
                    if not s:
                        continue
                    if exact_only:
                        matched = s == kw
                    else:
                        matched = len(s) <= 6 and kw in s
                    if not matched:
                        continue
                    results = getattr(mrl, "results", None)
                    if not results:
                        max_r = getattr(mrl, "max", None)
                        results = [max_r] if max_r is not None else []
                    for res in results:
                        c = getattr(res, "center", None)
                        if c is None:
                            continue
                        px, py = int(round(c.x * sx)), int(round(c.y * sy))
                        # 避开左上角常规导航「返回」图标区域，防止误点无关返回键
                        if px < 260 and py < 150:
                            continue
                        label = "返回" if "返回" in s else ("确认" if "确认" in s else "确定")
                        return label, Point(px, py)
        return None

    def _handle_kicked_return_popup(self, obs: FrameObservation) -> OperationRoundResult | None:
        """安全处理双端顶号 / 断线 / 返回登录提示弹窗（仅限大厅/空闲/异常兜底，局内锚点存在时绝不误触）。"""
        if obs.phase != "KICKED_RETURN_POPUP":
            return None
        if self._has_in_match_anchors(self._last_full_texts):
            return None
        found = self._find_kicked_return_button(self._last_ocr_map)
        if found is None:
            self._log_sync("检测到顶号/断线提示弹窗，但未定位到安全弹窗按钮，等待画面刷新")
            return self.round_wait(status="等待顶号/断线弹窗按钮就绪", wait=1.0)
        btn_label, pt = found
        clicked = smart_click_point(
            self.ctx,
            pt,
            prefer_bg_virtual=self.config.enable_bg_virtual_click,
            press_time=0.20,
            target_label=f"ocr:kicked_return:{btn_label}",
        )
        if not clicked:
            return self.round_wait(status="顶号/断线弹窗按钮点击重试", wait=1.0)
        self.unknown_streak = 0
        self.in_match = False
        self._active_round = 0
        self.nav_non_world_streak = 0
        self.nav_esc_steps = 0
        self.saw_match_popup = False
        self.match_ready_clicked = False
        self.match_click_ts = 0.0
        self._log_sync(f"检测到顶号/断线提示弹窗，已自动点击「{btn_label}」", force=True)
        return self.round_wait(status=f"已自动点击顶号/断线弹窗「{btn_label}」", wait=1.5)

    def _execute_early_auction(
        self,
        obs: FrameObservation,
        inst: ActionInstruction,
    ) -> OperationRoundResult:
        """顺序执行「提前竞拍」按钮点击（含防连点冷却与稳态确认）。"""
        now = time.monotonic()
        if now - self.last_early_rush_click_ts < 2.5:
            return self.round_wait(status="已触发提前竞拍，等待确认弹窗", wait=0.7)
        rd_key = obs.round_num if obs.round_num > 0 else self._active_round
        gate_status, held_sec = self._decision_gate.evaluate(
            ("EARLY_AUCTION", rd_key),
            obs.countdown_sec,
            now,
        )
        if gate_status == "already_executed":
            return self.round_wait(status="已执行提前竞拍等待过渡", wait=0.8)
        if gate_status in ("holding_first", "holding"):
            return self.round_wait(status="提前竞拍指令稳态确认中", wait=0.5)
        dwell_tag = f"稳态{held_sec:.1f}s" if held_sec > 0 else f"紧急(余{obs.countdown_sec}s)"
        self._log_sync(f"[指令]({dwell_tag}) {inst.reason}", force=True)
        ok = self._click_ocr_or_area(
            ("提前竞拍",),
            fallback_area=inst.target_area or "局内-提前竞拍按钮",
            reuse_ocr_map=self._last_ocr_map,
            rect_1080=(760, 945, 1140, 1065),
            press_time=0.20,
        )
        if ok:
            self.last_early_rush_click_ts = time.monotonic()
        return self.round_wait(status="已点击提前竞拍，等待确认弹窗", wait=0.7)

    def _is_stable_predictor_decision(
        self,
        decision: dict[str, Any] | None,
        phase: str,
    ) -> bool:
        """判断预测器是否已返回非暂态稳定决策（ready=True 且非 committed=False / provisional / wait / stale / busy）。"""
        if not isinstance(decision, dict) or not decision.get("ready"):
            return False
        if decision.get("committed") is False:
            return False
        if decision.get("stale") or self._bridge.last_busy:
            return False
        is_prov, _ = is_provisional_or_wait_decision(decision, phase)
        return not is_prov

    def _update_phase_timeout_tracker(
        self,
        phase: str,
        round_num: int,
        countdown_sec: int | None,
        decision: dict[str, Any] | None,
    ) -> bool:
        """监测交互阶段是否超过 50% 时限仍未拿到稳定决策（3C.1：0s 过期/过渡态严禁触发半场超时）。"""
        if phase not in PHASE_DURATION_DEFAULTS:
            return False
        # 倒计时 <= 0 代表已过期或过渡帧：既不初始化计时器，也不触发 50% 超时告警
        if countdown_sec is not None and countdown_sec <= 0:
            return False
        eff_round = int(round_num or (4 if phase == "FINAL_BID" else 0))
        key = (self._match_seq, eff_round, phase)
        now = time.monotonic()
        countdown_restarted = (
            countdown_sec is not None
            and self._phase_last_countdown is not None
            and countdown_sec >= self._phase_last_countdown + 5
        )
        if key != self._phase_timer_key or countdown_restarted:
            self._phase_timer_key = key
            self._phase_started_ts = now
            self._phase_initial_countdown = countdown_sec if (countdown_sec is not None and countdown_sec > 0) else None
            self._phase_last_countdown = countdown_sec
            self._phase_stable_decision_received = False
            self._phase_timeout_triggered = False
            self._active_bridge_timeout_alert = None
        else:
            if self._phase_initial_countdown is None and countdown_sec is not None and countdown_sec > 0:
                self._phase_initial_countdown = countdown_sec
            if countdown_sec is not None:
                self._phase_last_countdown = countdown_sec

        if self._is_stable_predictor_decision(decision, phase):
            self._phase_stable_decision_received = True
            self._phase_timeout_triggered = False
            self._active_bridge_timeout_alert = None
            return False

        if self.config.strategy != "predictor_smart_play" or not self.config.enable_predictor_bridge:
            return False

        if not self._phase_stable_decision_received:
            limit_sec = PHASE_DURATION_DEFAULTS[phase]
            elapsed_sec = max(0.0, now - self._phase_started_ts)
            elapsed_over_half = elapsed_sec > (0.5 * limit_sec)
            cd_under_half = (
                self._phase_initial_countdown is not None
                and self._phase_initial_countdown > 0
                and countdown_sec is not None
                and countdown_sec > 0
                and float(countdown_sec) <= (0.5 * float(self._phase_initial_countdown))
            )
            if elapsed_over_half or cd_under_half:
                r_disp = eff_round if eff_round > 0 else "?"
                cd_disp = countdown_sec if countdown_sec is not None else "?"
                msg = (
                    f"[拍卖挂机][超时告警] 第{r_disp}轮 {phase} 已过半（剩 {cd_disp}s）"
                    "仍未拿到预测器稳定决策，已切换本地兜底策略"
                )
                first_trigger = not self._phase_timeout_triggered
                self._phase_timeout_triggered = True
                self._active_bridge_timeout_alert = {
                    "active": True,
                    "phase": phase,
                    "round_num": eff_round,
                    "elapsed_sec": round(elapsed_sec, 2),
                    "message": msg,
                }
                if first_trigger:
                    log.warning(msg)
                return True
        return self._phase_timeout_triggered

    def _read_my_pending_bid_draft(self) -> int | None:
        """3A 定向高速回读 MY_PENDING_BID_ROI 草稿金额（按分辨率等比缩放，失败关闭返回 None）。"""
        line = self._ocr_single_line(ROI_MY_PENDING_BID_1080)
        parsed = parse_draft_bid_amount(line, arena_key=self.config.effective_arena)
        if parsed is not None:
            return parsed
        texts, _ = self._ocr_roi(ROI_MY_PENDING_BID_1080)
        if texts:
            parsed_roi = parse_draft_bid_amount(" ".join(texts), arena_key=self.config.effective_arena)
            if parsed_roi is not None:
                return parsed_roi
        return None

    def _read_final_top1_highest_bid(self) -> int | None:
        """3B 定向高速回读排行榜第 1 名最高价（严格区分 0、正出价与 OCR 失败 None）。"""
        line = self._ocr_single_line(ROI_FINAL_TOP1_BID_1080)
        raw = line.strip() if line else ""
        if not raw:
            texts, _ = self._ocr_roi(ROI_FINAL_TOP1_BID_1080)
            raw = " ".join(texts).strip()
        if not raw:
            return None
        cleaned = re.sub(r"^(?:1st|第一名|最高价)[:：\s]*", "", raw, flags=re.IGNORECASE).strip()
        if cleaned in ("0", "0.0", "暂无", "未出价", "-"):
            return 0
        parsed = parse_draft_bid_amount(cleaned, arena_key=self.config.effective_arena)
        if parsed is not None:
            return parsed
        val = parse_currency_value(cleaned)
        if val == 0:
            return 0
        return None

    def _build_bid_intent(self, obs: FrameObservation, inst: ActionInstruction) -> BidIntent:
        """3A 构造不可变出价意图 BidIntent，绑定会话、局序号、最高价、计划价与全部安全上限。"""
        now = time.monotonic()
        current_highest = obs.final_bid.highest_bid if obs.final_bid is not None else 0
        intended_bid = compute_next_legal_bid(current_highest, self.config.effective_arena)
        dec = obs.predictor_decision if isinstance(obs.predictor_decision, dict) else {}
        fb = dec.get("final_bid") if isinstance(dec.get("final_bid"), dict) else {}

        walk_away = 0
        raw_eff_walk = fb.get("effective_walk_away_bid")
        raw_walk = fb.get("walk_away_bid")
        if raw_eff_walk is not None:
            walk_away = max(0, int(raw_eff_walk))
        elif raw_walk is not None:
            walk_away = max(0, int(raw_walk))

        rec_cap = max(0, int(fb["recommended_cap"])) if fb.get("recommended_cap") is not None else 0
        hard_cap = max(0, int(getattr(self.config, "max_final_bid_cap", 0) or 0))

        # 计算严格最小执行上限 C_exec（任何显式 0 必须保留为 0）
        caps: list[int] = [max(0, int(inst.dynamic_bid_cap))]
        if raw_eff_walk is not None or raw_walk is not None:
            caps.append(walk_away)
        if fb.get("recommended_cap") is not None:
            caps.append(rec_cap)
        if hard_cap > 0:
            caps.append(hard_cap)
        max_allowed = min(caps) if caps else 0

        dec_id = str(dec.get("decision_id") or dec.get("decision_revision") or "")
        rem_slots = obs.final_bid.bid_chances_left if obs.final_bid is not None else None
        return BidIntent(
            session_id=self._plugin_session_id,
            match_seq=self._match_seq,
            decision_id=dec_id,
            issued_at=now,
            expires_at=now + 2.5,
            current_highest_bid=current_highest,
            intended_bid=intended_bid,
            max_allowed_bid=max_allowed,
            walk_away_bid=walk_away,
            recommended_cap=rec_cap,
            hard_cap=hard_cap,
            recommended_button=inst.recommended_button or "min_bid",
            remaining_slots=rem_slots,
            arena_key=self.config.effective_arena,
        )

    def _recheck_final_bid_before_click(
        self,
        obs: FrameObservation,
        *,
        intent: BidIntent | None = None,
        verify_draft: bool = False,
    ) -> tuple[bool, str]:
        """3A 失败关闭（Fail-Closed）点击前定向 ROI 复核与草稿回读校验。"""
        screenshot_fresh = True
        shot_fn = getattr(self, "screenshot", None)
        if callable(shot_fn):
            try:
                shot_fn()
            except Exception:
                screenshot_fresh = False
        if not screenshot_fresh:
            return False, "截图刷新失败，拒绝盲点确认"

        timer_line = self._ocr_single_line(ROI_COUNTDOWN_1080)
        cd_now = parse_countdown_seconds(timer_line)
        if cd_now is not None and cd_now <= 0:
            return False, "终局倒计时已归零(0s)，中止出价点击"

        # 使用定向操作栏 ROI + 显式整屏坐标平移（避免整屏 OCR 与裁剪坐标错位）
        try:
            action_texts, action_ocr_map = self._ocr_roi(ROI_FINAL_ACTION_BAR_1080, to_global=True)
        except TypeError:
            action_texts, action_ocr_map = self._ocr_roi(ROI_FINAL_ACTION_BAR_1080)
        if action_ocr_map:
            self._last_final_action_ocr_map = action_ocr_map

        joined_r = " ".join(action_texts)
        exited = any(k in joined_r for k in _FINAL_BID_EXIT_TOKENS)
        if exited:
            self._in_final_bid_fast_mode = False
            self._active_bid_intent = None
            return False, "画面已离开终局出价阶段，中止出价点击"
        is_leading = "已领先" in joined_r
        if is_leading:
            return False, "二次复核检测到已领先，中止出价点击"

        rem_slots: int | None = None
        m_ch = re.search(r"可出价次数[^\d]*(\d+)", joined_r)
        if m_ch:
            rem_slots = int(m_ch.group(1))
        elif obs.final_bid is not None:
            rem_slots = obs.final_bid.bid_chances_left
        if rem_slots is not None and rem_slots <= 0:
            return False, "剩余出价次数为 0，中止出价点击"

        if verify_draft and intent is not None:
            draft_bid = self._read_my_pending_bid_draft()
            observed_highest = self._read_final_top1_highest_bid()
            return verify_draft_bid_against_intent(
                intent,
                draft_bid=draft_bid,
                observed_highest_bid=observed_highest,
                countdown_sec=cd_now,
                is_leading=is_leading,
                exited_final_bid=exited,
                remaining_slots=rem_slots,
                screenshot_fresh=screenshot_fresh,
                now=time.monotonic(),
            )

        if intent is not None:
            if cd_now is None:
                return False, "终局倒计时未知，拒绝盲点出价"
            if time.monotonic() > intent.expires_at:
                return False, "出价意图已过期，中止出价点击"
            observed_highest = self._read_final_top1_highest_bid()
            if observed_highest is not None and observed_highest != intent.current_highest_bid:
                return (
                    False,
                    f"复核期间最高价已变化({intent.current_highest_bid:,} -> {observed_highest:,})，中止出价并重新评估",
                )
        return True, ""

    def _current_match_id(self) -> str:
        """返回当前局唯一幂等主键 f'{plugin_session_id}:{plugin_match_seq}'（要求 seq > 0）。"""
        return f"{self._plugin_session_id}:{max(1, int(self._match_seq))}"

    def _settlement_info_matches_current_match(
        self,
        st_info: dict[str, Any] | None,
        *,
        target_match_seq: int | None = None,
    ) -> bool:
        """严格校验预测器结算信息归属目标局（3C：严禁接受 seq == 0 或跨 session/跨局记录）。"""
        expected_seq = self._match_seq if target_match_seq is None else int(target_match_seq)
        if not isinstance(st_info, dict) or expected_seq <= 0:
            return False
        raw_seq = st_info.get("plugin_match_seq")
        if raw_seq is None:
            return False
        try:
            seq_val = int(raw_seq)
        except (TypeError, ValueError):
            return False
        if seq_val <= 0 or seq_val != expected_seq:
            return False
        remote_sid = str(st_info.get("plugin_session_id") or "").strip()
        return not (remote_sid and remote_sid != self._plugin_session_id)

    def _is_predictor_settlement_locked(self) -> bool:
        """判断本地预测器是否已严格验证当前局结算（3C：拒绝 seq==0 与 hold_ms==0 快捷放行）。"""
        if not self.config.enable_predictor_bridge or not self._bridge.is_online:
            return False
        st_info = self._bridge.last_settlement_info
        if not self._settlement_info_matches_current_match(st_info):
            return False
        assert isinstance(st_info, dict)
        return str(st_info.get("verify_state") or "") == "verified" or bool(st_info.get("reconciled_exact"))

    def _resolve_authoritative_settlement_fields(
        self,
        st: SettlementSnapshot,
        *,
        target_match_seq: int | None = None,
    ) -> dict[str, Any]:
        """结合当前局严格绑定的预测器结算记录与 /api/telemetry/summary，回填权威真值/花费/胜负/盈亏。

        铁律：
        - 仅采信严格匹配 (plugin_session_id, plugin_match_seq == target_match_seq > 0) 的预测器记录；
        - 绝不用 0 或不合理的极小值（富豪场 <100,000 / 新贵场 <50,000）覆盖已有的有效 actual_value；
        - 绝不用 0 覆盖已有的有效 winner_cost。
        """
        arena = self.config.effective_arena
        out_actual = int(st.actual_value)
        out_cost = int(st.winner_cost)
        out_won = bool(st.won)
        out_dividend = bool(st.dividend_triggered)
        out_delta = int(st.net_delta)

        if not (self.config.enable_predictor_bridge and self._bridge.is_online):
            return {
                "actual_value": out_actual,
                "winner_cost": out_cost,
                "won": out_won,
                "dividend_triggered": out_dividend,
                "net_delta": out_delta,
                "predictor_matched": False,
            }

        predictor_matched = False
        pred_actual: int | None = None
        pred_cost: int | None = None
        pred_won: bool | None = None
        pred_dividend: bool | None = None
        pred_profit: int | None = None

        def _extract_int(src: dict[str, Any], keys: tuple[str, ...]) -> int | None:
            for k in keys:
                v = src.get(k)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    return round(v)
            return None

        def _ingest_source(src: dict[str, Any], *, summary_top: dict[str, Any] | None = None) -> None:
            nonlocal predictor_matched, pred_actual, pred_cost, pred_won, pred_dividend, pred_profit
            predictor_matched = True
            cand_actual = _extract_int(src, ("settled_total", "actual_total", "actual_value"))
            if cand_actual is not None and is_plausible_settlement_value(cand_actual, arena):
                pred_actual = cand_actual
            cand_cost = _extract_int(src, ("winner_cost", "winner_bid"))
            if cand_cost is not None and cand_cost > 0:
                pred_cost = cand_cost
            if isinstance(src.get("my_won"), bool):
                pred_won = bool(src["my_won"])
            elif isinstance(src.get("is_winner"), bool):
                pred_won = bool(src["is_winner"])
            for dk in ("dividend_triggered", "dividend"):
                if isinstance(src.get(dk), bool):
                    pred_dividend = bool(src[dk])
                    break
            cand_profit: int | None = None
            if summary_top is not None:
                cand_profit = _extract_int(summary_top, ("last_my_profit",))
            if cand_profit is None:
                cand_profit = _extract_int(src, ("my_net_profit", "my_profit"))
            if cand_profit is None and summary_top is not None:
                cand_profit = _extract_int(summary_top, ("my_profit",))
            if cand_profit is not None:
                pred_profit = cand_profit

        st_info = self._bridge.last_settlement_info
        if self._settlement_info_matches_current_match(st_info, target_match_seq=target_match_seq):
            assert isinstance(st_info, dict)
            _ingest_source(st_info)

        # 若 last_settlement_info 尚未覆盖关键字段（如 settled_total / winner_cost / my_net_profit），补查 telemetry/summary
        if pred_actual is None or pred_cost is None or pred_profit is None:
            summary = self._bridge.fetch_telemetry_summary(timeout_sec=0.5)
            if isinstance(summary, dict):
                candidates: list[dict[str, Any]] = []
                for sub_key in ("last_match", "last_match_summary"):
                    sub = summary.get(sub_key)
                    if isinstance(sub, dict):
                        candidates.append(sub)
                if not candidates:
                    candidates.append(summary)
                for cand_src in candidates:
                    if self._settlement_info_matches_current_match(
                        cand_src,
                        target_match_seq=target_match_seq,
                    ):
                        _ingest_source(cand_src, summary_top=summary)
                        break

        # 严禁用 0 或极小噪声值覆盖已有合理实值
        if pred_actual is not None and is_plausible_settlement_value(pred_actual, arena):
            out_actual = pred_actual
        if pred_cost is not None and pred_cost > 0:
            out_cost = pred_cost
        if pred_won is not None:
            out_won = pred_won
        if pred_profit is not None:
            out_delta = pred_profit
        exact_div = compute_exact_dividend(out_actual, out_cost)
        out_dividend = bool(
            (not out_won)
            and (
                bool(pred_dividend)
                or out_dividend
                or exact_div > 0
            )
        )
        return {
            "actual_value": out_actual,
            "winner_cost": out_cost,
            "won": out_won,
            "dividend_triggered": out_dividend,
            "net_delta": out_delta,
            "predictor_matched": predictor_matched,
        }

    def _resolve_authoritative_settlement_profit(self, st: SettlementSnapshot) -> int:
        """结合当前局严格绑定的预测器权威 my_profit 校验单局盈亏（拒绝无身份/错位 summary）。"""
        return int(self._resolve_authoritative_settlement_fields(st)["net_delta"])

    def _sync_session_stats_from_ledger(self) -> None:
        """按幂等对局账本确定性重算全部会期统计，杜绝重复计数或漂移。"""
        entries = list(self._match_ledger.values())
        self.completed_matches = len(entries)
        self.session_won_matches = sum(1 for e in entries if e["won"])
        self.session_dividend_matches = sum(1 for e in entries if e["dividend_triggered"])
        self._session_match_deltas = [int(e["net_delta"]) for e in entries]
        if self._session_match_deltas:
            self.session_net_delta = sum(self._session_match_deltas)
            self.session_best_delta = max(self._session_match_deltas)
            self.session_worst_delta = min(self._session_match_deltas)
            self._session_delta_recorded = True
        else:
            self.session_net_delta = 0
            self.session_best_delta = 0
            self.session_worst_delta = 0
            self._session_delta_recorded = False

    def _finalize_and_flush_match_entry(self, entry: dict[str, Any], *, allow_interval_notify: bool = True) -> None:
        """两阶段记账 Phase 2：对指定 match_id 幂等写入 stats_writer 并发送至多一次周期通知。"""
        if self.stats_writer is not None and not entry.get("stats_written"):
            self.stats_writer(
                str(entry["strategy"]),
                str(entry["arena"]),
                bool(entry["won"]),
                bool(entry["dividend_triggered"]),
                int(entry["net_delta"]),
            )
            entry["stats_written"] = True
        if allow_interval_notify and not entry.get("notified"):
            if self._check_target_reached():
                # 达到目标局数时禁止发送 interval 通知，交由 finish_all 发送唯一一份完整终局战报
                return
            entry["notified"] = True
            interval = int(getattr(self.config, "profit_notify_interval", 5))
            if interval > 0 and self.completed_matches > 0 and self.completed_matches % interval == 0:
                st_final = SettlementSnapshot(
                    won=bool(entry["won"]),
                    dividend_triggered=bool(entry["dividend_triggered"]),
                    actual_value=int(entry["actual_value"]),
                    winner_cost=int(entry["winner_cost"]),
                    net_delta=int(entry["net_delta"]),
                )
                self._push_profit_notify(trigger="interval", last_settlement=st_final)

    def _latest_ledger_settlement_snapshot(self) -> SettlementSnapshot | None:
        """从幂等对局账本提取最后一局的已对账快照，供 finish_all 战报附带本局实值与盈亏。"""
        if not self._match_ledger:
            return None
        entry = list(self._match_ledger.values())[-1]
        return SettlementSnapshot(
            won=bool(entry["won"]),
            dividend_triggered=bool(entry["dividend_triggered"]),
            actual_value=int(entry["actual_value"]),
            winner_cost=int(entry["winner_cost"]),
            net_delta=int(entry["net_delta"]),
        )

    def _backfill_ledger_entry_from_predictor(self, entry: dict[str, Any]) -> None:
        """在不破坏权威余额差 net_delta 的前提下，回填预测器归档完成的 settled_total / winner_cost / won。"""
        if not (self.config.enable_predictor_bridge and self._bridge.is_online):
            return
        cur_st = SettlementSnapshot(
            won=bool(entry["won"]),
            dividend_triggered=bool(entry["dividend_triggered"]),
            actual_value=int(entry["actual_value"]),
            winner_cost=int(entry["winner_cost"]),
            net_delta=int(entry["net_delta"]),
        )
        auth = self._resolve_authoritative_settlement_fields(
            cur_st,
            target_match_seq=int(entry.get("plugin_match_seq") or 0),
        )
        if not auth.get("predictor_matched"):
            return
        arena = self.config.effective_arena
        cand_actual = int(auth["actual_value"])
        if is_plausible_settlement_value(cand_actual, arena):
            entry["actual_value"] = cand_actual
        cand_cost = int(auth["winner_cost"])
        if cand_cost > 0:
            entry["winner_cost"] = cand_cost
        entry["won"] = bool(auth["won"])
        exact_div = compute_exact_dividend(int(entry["actual_value"]), int(entry["winner_cost"]))
        if not entry["won"] and (bool(auth["dividend_triggered"]) or exact_div > 0):
            entry["dividend_triggered"] = True

    def _flush_pending_match_entries(self, *, allow_interval_notify: bool = False) -> None:
        """退出任务或跨局前将未落盘的待对账局幂等刷入 stats_writer，避免数据丢失。"""
        for entry in self._match_ledger.values():
            if not entry.get("stats_written"):
                self._finalize_and_flush_match_entry(entry, allow_interval_notify=allow_interval_notify)

    def _reconcile_lobby_balance_pnl(self, lobby_balance_after: int) -> None:
        """两阶段记账 Phase 2：回到大厅读到稳定余额后，以真实余额差 (after - before) 校准上一局 PnL 与分红，再幂等落盘统计与通知。"""
        if lobby_balance_after <= 0:
            return
        pending_id = self._pending_reconcile_match_id
        entry = self._match_ledger.get(pending_id) if pending_id else None
        if (
            entry is not None
            and not entry.get("reconciled")
            and self._match_lobby_balance_before is not None
            and self._match_lobby_balance_before > 0
        ):
            real_delta = int(lobby_balance_after) - int(self._match_lobby_balance_before)
            old_delta = int(entry["net_delta"])
            # 回大厅时再次查询预测器归档结果，回填 settled_total / winner_cost / won（若预测器刚完成归档）
            self._backfill_ledger_entry_from_predictor(entry)
            # 始终以大厅前后真实余额差作为权威 net_delta，确保累计净盈亏与持有硬币净变动严格一致
            entry["net_delta"] = real_delta
            # 3C.5 大厅余额差与精确分红兜底判定：未获拍且净余额增加或 W > V 必然命中分红
            exact_div = compute_exact_dividend(int(entry["actual_value"]), int(entry["winner_cost"]))
            if not entry["won"] and not entry["dividend_triggered"] and (real_delta > 0 or exact_div > 0):
                entry["dividend_triggered"] = True
            entry["reconciled"] = True
            self._sync_session_stats_from_ledger()
            if real_delta != old_delta:
                log.info(
                    f"[拍卖挂机][战报校准] 大厅真实余额差校准本局盈亏({pending_id}): {old_delta:+,} -> {real_delta:+,} "
                    f"({self._match_lobby_balance_before:,} -> {lobby_balance_after:,})"
                )
            self._finalize_and_flush_match_entry(entry, allow_interval_notify=True)
            self._pending_reconcile_match_id = None
            self._pending_lobby_pnl_index = None
            self._pending_lobby_pnl_delta = None
        elif (
            self._pending_lobby_pnl_index is not None
            and self._match_lobby_balance_before is not None
            and self._match_lobby_balance_before > 0
        ):
            real_delta = int(lobby_balance_after) - int(self._match_lobby_balance_before)
            idx = self._pending_lobby_pnl_index
            old_delta = (
                self._session_match_deltas[idx]
                if 0 <= idx < len(self._session_match_deltas)
                else int(self._pending_lobby_pnl_delta or 0)
            )
            if 0 <= idx < len(self._session_match_deltas):
                self._session_match_deltas[idx] = real_delta
            else:
                self._session_match_deltas.append(real_delta)
            self.session_net_delta = sum(self._session_match_deltas)
            self.session_best_delta = max(self._session_match_deltas)
            self.session_worst_delta = min(self._session_match_deltas)
            self._session_delta_recorded = True
            if real_delta != old_delta:
                log.info(
                    f"[拍卖挂机][战报校准] 大厅真实余额差校准本局盈亏: {old_delta:+,} -> {real_delta:+,} "
                    f"({self._match_lobby_balance_before:,} -> {lobby_balance_after:,})"
                )
            self._pending_lobby_pnl_index = None
            self._pending_lobby_pnl_delta = None
        self._match_lobby_balance_before = int(lobby_balance_after)

    def _compute_kafka_status(
        self,
        *,
        seat_bids: dict[int, int],
        row_bids: list[int],
        leaderboard_observed: bool,
    ) -> tuple[int | None, bool, str]:
        """计算 4 态单调卡芙卡信号（ABSENT / UNKNOWN / PRESENT_SILENT / PRESENT_ACTIVE）。"""
        if self._effective_agent_id() == "kafka":
            self.match_kafka_status = KafkaStatus.ABSENT.value
            return None, False, KafkaStatus.ABSENT.value

        kafka_seat = self.match_kafka_seat
        k_row: int | None = None
        if kafka_seat is None:
            k_row = detect_kafka_row_in_final_leaderboard(self.last_screenshot)
            if k_row is not None:
                kafka_seat = 9  # 中途接管排行榜头像兜底识别到卡芙卡
                self.match_kafka_seat = kafka_seat

        if kafka_seat is None:
            status = KafkaStatus.ABSENT.value if self.match_kafka_scanned else KafkaStatus.UNKNOWN.value
            self.match_kafka_status = status
            return None, False, status

        observed_bid: int | None = None
        if kafka_seat in seat_bids:
            observed_bid = seat_bids[kafka_seat]
        elif kafka_seat == 9:
            if k_row is None:
                k_row = detect_kafka_row_in_final_leaderboard(self.last_screenshot)
            if k_row is not None and k_row < len(row_bids) and leaderboard_observed:
                observed_bid = row_bids[k_row]

        if observed_bid is not None and observed_bid > 0:
            self.match_kafka_ever_bid = True
            self.match_kafka_last_bid = max(self.match_kafka_last_bid, observed_bid)

        if self.match_kafka_ever_bid:
            self.match_kafka_status = KafkaStatus.PRESENT_ACTIVE.value
            return kafka_seat, True, KafkaStatus.PRESENT_ACTIVE.value

        if observed_bid is not None and observed_bid == 0:
            self.match_kafka_status = KafkaStatus.PRESENT_SILENT.value
            return kafka_seat, False, KafkaStatus.PRESENT_SILENT.value

        # OCR 未能读到卡芙卡席位价格：返回 UNKNOWN，绝不将漏读混同为 PRESENT_SILENT
        self.match_kafka_status = KafkaStatus.UNKNOWN.value
        return kafka_seat, False, KafkaStatus.UNKNOWN.value

    def _update_match_ref_bounds(self, ref_min_now: int, ref_max_now: int, round_num: int) -> None:
        """3C.2 分离维护 ref_min（单调严谨）与 ref_max（双方向可恢复，绝不因错读偏低永久锁死）。"""
        arena_ref_ceil = 2_000_000 if self.config.effective_arena == "public" else (
            15_000_000 if self.config.effective_arena == "upstart" else 40_000_000
        )
        valid_min = 2_000 <= ref_min_now <= arena_ref_ceil
        valid_max = ref_max_now > 0 and ref_max_now <= arena_ref_ceil * 2
        if not valid_min:
            return
        if valid_max and ref_max_now < ref_min_now:
            # 上界小于下界时优先丢弃不可信上界，绝不压低 ref_min
            ref_max_now = 0
            valid_max = False

        if (
            round_num == 1
            and self.match_ref_min > 0
            and 0 < ref_min_now < self.match_ref_min * 0.5
        ):
            self._reset_match_state()

        # 1) 更新 ref_min（单调不降；大跨度 >25% 需连续 2 帧确认）
        if self.match_ref_min == 0:
            self.match_ref_min = ref_min_now
            self._pending_ref_pair = None
        elif ref_min_now >= self.match_ref_min:
            big_min_jump = ref_min_now > self.match_ref_min * 1.25
            pair_now = (ref_min_now, ref_max_now)
            if not big_min_jump or (self._pending_ref_pair is not None and self._pending_ref_pair[0] == ref_min_now):
                self.match_ref_min = ref_min_now
                self._pending_ref_pair = None
            else:
                self._pending_ref_pair = pair_now

        # 2) 更新 ref_max（弱参考上界：向上/向下均可恢复；>35% 大跳变 2 帧一致即修正）
        if valid_max and ref_max_now >= self.match_ref_min:
            if self.match_ref_max == 0 or self.match_ref_max < self.match_ref_min:
                self.match_ref_max = ref_max_now
                self._pending_ref_max = None
            elif ref_max_now != self.match_ref_max:
                big_max_change = (
                    ref_max_now > self.match_ref_max * 1.35
                    or ref_max_now < self.match_ref_max * 0.65
                )
                if not big_max_change or self._pending_ref_max == ref_max_now:
                    self.match_ref_max = ref_max_now
                    self._pending_ref_max = None
                else:
                    self._pending_ref_max = ref_max_now

    def _build_bridge_seat_agents(self) -> dict[str, str] | None:
        """构造回传预测器 #17 的对手席位代理人映射（仅包含有效 2P/3P/4P 席位）。"""
        agents: dict[str, str] = {}
        for raw_seat, raw_aid in self.match_seat_agents.items():
            seat = str(raw_seat or "").strip().upper()
            aid = str(raw_aid or "").strip().lower()
            if seat in ("2P", "3P", "4P") and aid:
                agents[seat] = aid
        if self.match_kafka_seat in (2, 3, 4):
            agents[f"{self.match_kafka_seat}P"] = "kafka"
        return agents or None

    def _dispatch_bridge_for_in_match(
        self,
        *,
        phase: str,
        round_num: int,
        countdown_sec: int | None,
        final_snap: FinalBidSnapshot | None,
        shop_clues: tuple[Any, ...],
        awarded_private_clues: tuple[str, ...],
        bought_clue: bool,
        shop_quota_used: int | None,
        shop_quota_max: int | None,
        skill_triggered: bool,
        request_decision: bool,
        t_obs0: float,
    ) -> dict[str, Any] | None:
        """统一构造并发送桥接载荷（含 plugin_session_id / my_pending_bid / 4 态 kafka_status / max_match_clue_spend）。"""
        sane_ref_min = (
            self.match_ref_min
            if (self.match_ref_min > 0 and (self.match_ref_max == 0 or self.match_ref_min <= self.match_ref_max))
            else None
        )
        sane_ref_max = (
            self.match_ref_max
            if (self.match_ref_max > 0 and (sane_ref_min is None or self.match_ref_max >= sane_ref_min))
            else None
        )
        my_bids_round: int | None = None
        if phase == "CLUE_AUCTION":
            my_bids_round = self.match_clue_auction_bids.get(round_num, 0)
        elif phase == "FINAL_BID":
            my_bids_round = self.match_final_bids
        obs_overhead_ms = (time.perf_counter() - t_obs0) * 1000.0
        self._bridge.record_action_overhead_ms(obs_overhead_ms + 180.0)
        exec_lat_ms = self._bridge.estimate_exec_latency_ms()
        is_final_fast = (
            phase == "FINAL_BID"
            and countdown_sec is not None
            and countdown_sec <= FINAL_BID_FAST_POLL_THRESHOLD_SEC
        )
        req_wait_ms = (180 if is_final_fast else 400) if request_decision else None
        max_match_clue_spend = int(getattr(self.config, "max_match_clue_spend", 0) or 0)
        bridge_payload: dict[str, Any] = {
            "source": "onedragon_auction_afk",
            "phase": phase,
            "round_num": round_num,
            "countdown_sec": countdown_sec,
            "arena": self.config.effective_arena,
            "ref_min": sane_ref_min,
            "ref_max": sane_ref_max,
            "highest_bid": final_snap.highest_bid if final_snap else None,
            "my_bid": final_snap.my_bid if final_snap else None,
            "my_pending_bid": final_snap.my_bid if final_snap else None,
            "is_leading": final_snap.is_leading if final_snap else None,
            "bid_chances_left": final_snap.bid_chances_left if final_snap else None,
            "kafka_status": final_snap.kafka_status if final_snap else self.match_kafka_status,
            "kafka_seat": final_snap.kafka_seat if final_snap else self.match_kafka_seat,
            "kafka_has_bid": final_snap.kafka_has_bid if final_snap else self.match_kafka_ever_bid,
            "kafka_last_bid": self.match_kafka_last_bid if self.match_kafka_ever_bid else 0,
            "seat_agents": self._build_bridge_seat_agents(),
            "agent_id": self._effective_agent_id(),
            "skill_triggered": skill_triggered,
            "shop_clues": [c.to_bridge_dict() for c in shop_clues],
            "awarded_private_clues": list(awarded_private_clues),
            "shop_quota_used": shop_quota_used,
            "shop_quota_max": shop_quota_max,
            "bought_clue_this_round": bought_clue if phase == "CLUE_BUY" else None,
            "risk_profile": self.config.predictor_risk_profile,
            "max_clue_buy_cost": self.config.max_clue_buy_cost,
            "max_clue_auction_cost": self.config.max_clue_auction_cost,
            "max_match_clue_spend": max_match_clue_spend if max_match_clue_spend > 0 else None,
            "plugin_session_id": self._plugin_session_id,
            "plugin_match_seq": self._match_seq,
            "my_bids_this_round": my_bids_round,
            "exec_latency_ms": exec_lat_ms,
            "wait_ms": req_wait_ms,
            "bridge_timeout_alert": (
                dict(self._active_bridge_timeout_alert)
                if self._active_bridge_timeout_alert is not None
                else {"active": False}
            ),
        }

        predictor_decision = None
        prev_alert_active = bool((self._active_bridge_timeout_alert or {}).get("active"))
        if self.config.enable_predictor_bridge:
            if request_decision and self.config.strategy == "predictor_smart_play":
                predictor_decision = self._bridge.request_decision(
                    bridge_payload,
                    screen_rgb=self.last_screenshot,
                )
                if isinstance(predictor_decision, dict) and predictor_decision.get("ready"):
                    pred_meta = predictor_decision.get("prediction") or {}
                    cb = predictor_decision.get("clue_buy") or {}
                    ca = predictor_decision.get("clue_auction") or {}
                    ea = predictor_decision.get("early_auction") or {}
                    fb = predictor_decision.get("final_bid") or {}
                    walk_away = int(fb["walk_away_bid"]) if fb.get("walk_away_bid") is not None else 0
                    rem_slots = fb.get("remaining_bid_slots")
                    slots_str = f" 余{rem_slots}次" if rem_slots is not None else ""
                    walk_str = f" 放弃线={walk_away:,}" if walk_away > 0 else ""
                    ea_str = f" 提前竞拍={ea.get('action')}" if ea else ""
                    busy_prefix = (
                        "预测器计算繁忙，复用缓存/等待 | "
                        if (self._bridge.last_busy or self._bridge.last_cache_reused)
                        else ""
                    )
                    log.info(
                        f"[拍卖挂机][预测器] {busy_prefix}RTT={self._bridge.last_rtt_ms:.0f}ms "
                        f"采信={self._bridge.last_trust_demand_pct:.0f}%({self._bridge.min_interval_sec:.2f}s) | "
                        f"P50={int(pred_meta.get('median_total') or 0):,} "
                        f"买线索={cb.get('action')}#{cb.get('slot', 0)} "
                        f"抢拍={ca.get('action')}#{ca.get('slot', 0)}{ea_str} "
                        f"终局={fb.get('action', 'bid')}/{int(fb.get('recommended_cap') or 0):,}{walk_str}{slots_str}"
                    )
                elif self._bridge.last_busy or self._bridge.last_status in ("busy", "timeout"):
                    log.info(
                        f"[拍卖挂机][预测器] 预测器计算繁忙，复用缓存/等待 "
                        f"(RTT={self._bridge.last_rtt_ms:.0f}ms, status={self._bridge.last_status})"
                    )
                elif self._bridge.is_online:
                    log.info(
                        f"[拍卖挂机][预测器] 预测器在线但决策尚未就绪 "
                        f"(RTT={self._bridge.last_rtt_ms:.0f}ms)，等待下一帧"
                    )
                else:
                    log.warning(
                        f"[拍卖挂机][预测器] 决策未就绪/离线 (RTT={self._bridge.last_rtt_ms:.0f}ms)，将使用保底策略"
                    )
            else:
                push_frame = self.last_screenshot if phase in ("CLUE_WAIT", "EARLY_BID_CLUES") else None
                self._bridge.push_async(
                    bridge_payload,
                    screen_rgb=push_frame,
                    force=(phase == "EARLY_BID_CLUES"),
                )

        self._update_phase_timeout_tracker(phase, round_num, countdown_sec, predictor_decision)
        now_alert_active = bool((self._active_bridge_timeout_alert or {}).get("active"))
        if self.config.enable_predictor_bridge and now_alert_active and not prev_alert_active:
            alert_payload = dict(bridge_payload)
            alert_payload["bridge_timeout_alert"] = dict(self._active_bridge_timeout_alert or {})
            alert_payload["request_decision"] = False
            self._bridge.push_async(alert_payload, force=True)

        return predictor_decision

    def _observe_final_bid_fast(self, *, request_decision: bool = False) -> FrameObservation:
        """3B 终局定向 ROI 快路径：零整屏 OCR，每帧哨兵检测离场/结算，显式 ROI->整屏坐标平移。"""
        t_obs0 = time.perf_counter()
        self._check_resolution_once()
        self._final_bid_fast_ticks += 1

        # 1) 退出/结算/弹窗哨兵 + 操作栏（领先/次数/按钮坐标一次性定向读取）
        try:
            action_texts, action_ocr_map = self._ocr_roi(ROI_FINAL_ACTION_BAR_1080, to_global=True)
        except TypeError:
            action_texts, action_ocr_map = self._ocr_roi(ROI_FINAL_ACTION_BAR_1080)
        sentinel_texts, _ = self._ocr_roi(ROI_FINAL_EXIT_SENTINEL_1080)

        joined_action = " ".join(action_texts)
        joined_sentinel = " ".join(sentinel_texts)
        hit_exit = any(k in joined_action or k in joined_sentinel for k in _FINAL_BID_EXIT_TOKENS)
        has_final_anchor = any(k in joined_action for k in _FINAL_BID_ACTION_ANCHORS)
        if hit_exit or not has_final_anchor:
            # 只要终局身份失效，立刻失效 BidIntent 并回退整帧状态识别
            self._active_bid_intent = None
            self._in_final_bid_fast_mode = False
            self._final_bid_fast_ticks = 0
            return self._observe_frame_full(request_decision=request_decision)

        self._last_final_action_ocr_map = action_ocr_map
        self._last_ocr_map = action_ocr_map

        # 2) 定向倒计时、第1名最高价、草稿金额
        timer_line = self._ocr_single_line(ROI_COUNTDOWN_1080)
        countdown_sec = parse_countdown_seconds(timer_line)
        top1_bid = self._read_final_top1_highest_bid()
        draft_bid = self._read_my_pending_bid_draft() or 0

        explicit_leading = "已领先" in joined_action
        chances: int | None = None
        m_ch = re.search(r"可出价次数[^\d]*(\d+)", joined_action)
        if m_ch:
            chances = int(m_ch.group(1))

        if top1_bid is not None and top1_bid > self.match_max_observed_bid:
            self.match_max_observed_bid = top1_bid
        eff_highest = max(top1_bid or 0, self.match_max_observed_bid)
        is_leading = bool(explicit_leading)

        # 3) 按需读取排行榜席位（仅在存在卡芙卡且尚未确认 PRESENT_ACTIVE 时定向扫描排行榜 ROI）
        seat_bids: dict[int, int] = {}
        row_bids: list[int] = []
        lb_observed = False
        need_kafka_scan = (
            self._effective_agent_id() != "kafka"
            and not self.match_kafka_ever_bid
            and (
                self.match_kafka_seat is not None
                or (not self.match_kafka_scanned and self._final_bid_fast_ticks == 1)
            )
            and (top1_bid is not None and top1_bid > 0 or self._final_bid_fast_ticks % 3 == 1)
        )
        if need_kafka_scan:
            img = self.last_screenshot
            img_h, img_w = (img.shape[:2] if img is not None and img.size > 0 else (REF_H, REF_W))
            try:
                lb_texts, lb_ocr_map = self._ocr_roi(ROI_FINAL_LEADERBOARD_1080, to_global=True)
            except TypeError:
                lb_texts, lb_ocr_map = self._ocr_roi(ROI_FINAL_LEADERBOARD_1080)
            if lb_texts:
                lb_observed = True
                seat_bids, row_bids = parse_final_bid_seat_bids_from_ocr(
                    lb_ocr_map,
                    img_w=img_w,
                    img_h=img_h,
                    arena_key=self.config.effective_arena,
                )
        kafka_seat, kafka_has_bid, kafka_status = self._compute_kafka_status(
            seat_bids=seat_bids,
            row_bids=row_bids,
            leaderboard_observed=lb_observed,
        )

        final_snap = FinalBidSnapshot(
            highest_bid=eff_highest,
            my_bid=draft_bid,
            is_leading=is_leading,
            bid_chances_left=chances,
            seat_bids=tuple(sorted(seat_bids.items())),
            kafka_seat=kafka_seat,
            kafka_has_bid=kafka_has_bid,
            kafka_status=kafka_status,
        )
        self._decision_gate.on_phase_or_round_change("FINAL_BID", 4)
        predictor_decision = self._dispatch_bridge_for_in_match(
            phase="FINAL_BID",
            round_num=4,
            countdown_sec=countdown_sec,
            final_snap=final_snap,
            shop_clues=(),
            awarded_private_clues=(),
            bought_clue=False,
            shop_quota_used=None,
            shop_quota_max=None,
            skill_triggered=(self._effective_agent_id() == "yeshunguang"),
            request_decision=request_decision,
            t_obs0=t_obs0,
        )
        return FrameObservation(
            phase="FINAL_BID",
            round_num=4,
            countdown_sec=countdown_sec,
            early_bid_triggered=self.early_bid_triggered,
            ref_min=self.match_ref_min,
            ref_max=self.match_ref_max,
            final_bid=final_snap,
            predictor_decision=predictor_decision,
        )

    def _observe_frame(self, *, request_decision: bool = False) -> FrameObservation:
        """感知层入口：已锁定终局时自动走 3B 定向 ROI 快路径，其余阶段执行完整状态感知。"""
        if self._in_final_bid_fast_mode:
            return self._observe_final_bid_fast(request_decision=request_decision)
        return self._observe_frame_full(request_decision=request_decision)

    def _observe_frame_full(self, *, request_decision: bool = False) -> FrameObservation:
        """完整感知层：整帧/分区 OCR + 绿勾与按钮亮暗检测 + 12×10 快扫 + 预测器双向联动。"""
        t_obs0 = time.perf_counter()
        self._check_resolution_once()
        full_texts, ocr_map = self._ocr_roi(None)
        self._last_ocr_map = ocr_map
        self._last_full_texts = full_texts
        phase, round_num = detect_phase_and_round(full_texts)

        if phase != "FINAL_BID":
            self._in_final_bid_fast_mode = False
            self._final_bid_fast_ticks = 0
            self._active_bid_intent = None

        if phase == "LOBBY":
            self.in_match = False
            self._active_round = 0
            self._active_bridge_timeout_alert = None
            coins = extract_lobby_coins(full_texts)
            if coins is not None and coins > 0:
                if self.session_start_coins is None:
                    self.session_start_coins = coins
                self.session_latest_coins = coins
                self._reconcile_lobby_balance_pnl(coins)
            equipped = detect_lobby_equipped_agent(full_texts)
            diag_parts = []
            if coins is not None:
                diag_parts.append(f"余额={coins:,}")
            if equipped:
                diag_parts.append(f"已装备={AGENT_OCR_NAMES.get(equipped, equipped)}")
            self._log_phase_change(phase, 0, full_texts, " ".join(diag_parts))
            if self.config.enable_predictor_bridge:
                self._bridge.push_async(
                    {
                        "source": "onedragon_auction_afk",
                        "phase": "LOBBY",
                        "round_num": 0,
                        "arena": self.config.effective_arena,
                        "agent_id": equipped or self._effective_agent_id(),
                        "plugin_session_id": self._plugin_session_id,
                        "plugin_match_seq": self._match_seq,
                        "lobby_balance": coins,
                    }
                )
            return FrameObservation(
                phase=phase,
                round_num=0,
                lobby_coins=coins,
                lobby_equipped_agent=equipped,
            )

        if phase == "MATCH_POPUP":
            p1_r = is_player1_ready_match(self.last_screenshot)
            self._log_phase_change(phase, 0, full_texts, f"1P绿勾={p1_r}")
            return FrameObservation(phase=phase, round_num=0, player1_ready=p1_r)

        if phase == "SETTLEMENT":
            self._match_dirty = True
            self.in_match = False
            self._active_round = 0
            img = self.last_screenshot
            frame_shape = img.shape if (img is not None and getattr(img, "size", 0) > 0) else (REF_H, REF_W)
            st = parse_settlement_snapshot_from_ocr_map(
                ocr_map,
                frame_shape,
                arena=self.config.effective_arena,
            )
            self._log_phase_change(
                phase,
                4,
                full_texts,
                f"获拍={st.won} 分红={st.dividend_triggered} 真值={st.actual_value:,} 盈亏={st.net_delta:+,}",
            )
            return FrameObservation(phase=phase, round_num=4, settlement=st)

        if phase in ("REWARD_SELECT", "REWARD_CONFIRM_MODAL", "COIN_REWARD_POPUP"):
            self.in_match = False
            self._active_round = 0
            self._log_phase_change(phase, 4, full_texts)
            return FrameObservation(phase=phase, round_num=4)

        if phase == "TRANSITION":
            # 2C.1 非可执行过渡横幅态：保持在局内，不清空盘面/ref，不启动阶段超时计时，不发起桥接决策
            self._match_dirty = True
            self.in_match = True
            eff_rd = round_num or self._active_round
            self._log_phase_change(phase, eff_rd, full_texts)
            return FrameObservation(
                phase=phase,
                round_num=eff_rd,
                early_bid_triggered=self.early_bid_triggered,
                ref_min=self.match_ref_min,
                ref_max=self.match_ref_max,
            )

        if phase in (
            "IN_MATCH_CONFIRM_POPUP",
            "PLAYER_DETAIL_POPUP",
            "EARLY_RUSH_BANNER",
            "EARLY_RUSH_CONFIRM_MODAL",
        ):
            self._match_dirty = True
            self.in_match = True
            if round_num > 0:
                self._active_round = max(self._active_round, round_num)
            eff_rd = round_num or self._active_round
            if phase == "EARLY_RUSH_BANNER":
                self.early_bid_triggered = True
            self._log_phase_change(phase, eff_rd, full_texts)
            return FrameObservation(
                phase=phase,
                round_num=eff_rd,
                early_bid_triggered=self.early_bid_triggered,
            )

        if phase in ("CLUE_BUY", "CLUE_AUCTION", "EARLY_BID_CLUES", "CLUE_WAIT", "CLUE_CONFIRM_MODAL", "FINAL_BID"):
            self._match_dirty = True
            self.in_match = True
            if round_num > 0:
                self._active_round = max(self._active_round, round_num)
            self._decision_gate.on_phase_or_round_change(phase, round_num)
            # 优先从整帧 OCR 的「参考估值 L ~ U」文本提取（避免单行裁剪把左侧硬币图标误读为多余首位数字！）
            ref_min_now, ref_max_now = 0, 0
            for idx_t, t_str in enumerate(full_texts):
                if "~" in t_str or "～" in t_str:
                    c_min, c_max = parse_ref_range_from_header([t_str])
                    if c_min > 0 and c_max >= c_min:
                        ref_min_now, ref_max_now = c_min, c_max
                        break
                if "参考估值" in t_str and idx_t + 1 < len(full_texts):
                    c_min, c_max = parse_ref_range_from_header([full_texts[idx_t + 1]])
                    if c_min > 0 and (c_max == 0 or c_max >= c_min):
                        ref_min_now, ref_max_now = c_min, c_max
                        break
            if ref_min_now == 0:
                # x0=505 跳过数字左侧的圆形硬币图标，杜绝把图标误读为首位数字（如 816,600 -> 8,816,600）
                ref_line = self._ocr_single_line((505, 160, 895, 222))
                ref_min_now, ref_max_now = parse_ref_range_from_header([ref_line]) if ref_line else (0, 0)
            if ref_min_now == 0:
                header_texts, _ = self._ocr_roi(ROI_HEADER_REF)
                ref_min_now, ref_max_now = parse_ref_range_from_header(header_texts)

            self._update_match_ref_bounds(ref_min_now, ref_max_now, round_num)

            countdown_sec: int | None = None
            if phase in ("CLUE_BUY", "CLUE_AUCTION", "EARLY_BID_CLUES", "FINAL_BID"):
                timer_line = self._ocr_single_line(ROI_COUNTDOWN_1080)
                countdown_sec = parse_countdown_seconds(timer_line)

            board_stats = quick_scan_board_hsv(self.last_screenshot)
            p1_ready = is_player1_ready_clue(self.last_screenshot)
            cont_enabled = is_continue_btn_enabled(self.last_screenshot)
            if phase in ("CLUE_BUY", "CLUE_WAIT", "CLUE_AUCTION", "EARLY_BID_CLUES"):
                self.match_kafka_scanned = True
                if self.match_kafka_seat is None and self._effective_agent_id() != "kafka":
                    k_seat = detect_kafka_opponent_seat(self.last_screenshot)
                    if k_seat is not None:
                        self.match_kafka_seat = k_seat
                        if k_seat in (2, 3, 4):
                            self.match_seat_agents[f"{k_seat}P"] = "kafka"
                        log.info(f"[拍卖挂机][感知] 识别到对手 {k_seat}P 为卡芙卡（启用 4 态卡芙卡信号跟踪）")
            joined_full = " ".join(full_texts)
            if ("抢拍阶段" in joined_full or phase == "EARLY_BID_CLUES") and not self.early_bid_triggered:
                self.early_bid_triggered = True
                log.info(
                    f"[拍卖挂机][感知] 检测到玩家触发提前抢拍（第{round_num or '?'}回合），"
                    "本回合结束后将跳过剩余回合直接进入终局出价"
                )
            skill_triggered = ("品类揭示" in joined_full) or (
                self._effective_agent_id() == "yeshunguang" and round_num >= 1
            )

            img = self.last_screenshot
            img_h, img_w = (img.shape[:2] if img is not None and img.size > 0 else (REF_H, REF_W))

            shop_clues = ()
            awarded_private_clues: tuple[str, ...] = ()
            bought_clue = False
            shop_quota_used: int | None = None
            shop_quota_max: int | None = None
            if phase in ("CLUE_BUY", "CLUE_AUCTION"):
                lead_slots = {
                    s for s in (1, 2, 3) if is_auction_slot_leading(self.last_screenshot, s)
                }
                shop_clues = parse_shop_clue_cards_from_ocr(
                    ocr_map,
                    img_w=img_w,
                    img_h=img_h,
                    leading_slots=lead_slots,
                )
                if phase == "CLUE_BUY":
                    quota = parse_shop_quota_from_ocr(full_texts)
                    if quota is not None:
                        shop_quota_used, shop_quota_max = quota
                    bought_clue = detect_bought_clue_this_round(full_texts)
            elif phase == "EARLY_BID_CLUES":
                awarded_private_clues = parse_private_clue_cards_from_ocr(
                    ocr_map,
                    img_w=img_w,
                    img_h=img_h,
                )

            final_snap = None
            if phase == "FINAL_BID":
                # 首次确认进入终局后启用 3B 定向 ROI 快路径；同时扩展右侧面板下界覆盖按钮区 [958..1040]
                self._in_final_bid_fast_mode = True
                self._final_bid_fast_ticks = 0
                try:
                    right_texts, right_ocr_global = self._ocr_roi(ROI_FINAL_RIGHT_EXTENDED_1080, to_global=True)
                except TypeError:
                    right_texts, right_ocr_global = self._ocr_roi(ROI_FINAL_RIGHT_EXTENDED_1080)
                if right_ocr_global:
                    self._last_final_action_ocr_map = right_ocr_global
                raw_snap = parse_final_bid_snapshot(
                    right_texts or full_texts,
                    arena_key=self.config.effective_arena,
                )
                seat_bids, row_bids = parse_final_bid_seat_bids_from_ocr(
                    ocr_map,
                    img_w=img_w,
                    img_h=img_h,
                    arena_key=self.config.effective_arena,
                )
                kafka_seat, kafka_has_bid, kafka_status = self._compute_kafka_status(
                    seat_bids=seat_bids,
                    row_bids=row_bids,
                    leaderboard_observed=bool(seat_bids or any(v > 0 for v in row_bids) or right_texts),
                )
                if raw_snap.highest_bid > self.match_max_observed_bid:
                    self.match_max_observed_bid = raw_snap.highest_bid
                eff_highest = max(raw_snap.highest_bid, self.match_max_observed_bid)
                final_snap = FinalBidSnapshot(
                    highest_bid=eff_highest,
                    my_bid=raw_snap.my_bid,
                    is_leading=raw_snap.is_leading,
                    bid_chances_left=raw_snap.bid_chances_left,
                    seat_bids=tuple(sorted(seat_bids.items())),
                    kafka_seat=kafka_seat,
                    kafka_has_bid=kafka_has_bid,
                    kafka_status=kafka_status,
                )

            extra_diag = (
                f"倒计时={countdown_sec if countdown_sec is not None else '-'}s "
                f"ref={self.match_ref_min:,}~{self.match_ref_max:,} "
                f"线索卡={len(shop_clues)} 私密线索={len(awarded_private_clues)} "
                f"已购={bought_clue} 1P绿勾={p1_ready} 继续亮={cont_enabled}"
            )
            if final_snap is not None:
                k_diag = f" 卡妈={final_snap.kafka_status}"
                extra_diag += (
                    f" 最高={final_snap.highest_bid:,} 草稿={final_snap.my_bid:,} "
                    f"领先={final_snap.is_leading} 次数={final_snap.bid_chances_left}{k_diag}"
                )
            self._log_phase_change(phase, round_num, full_texts, extra_diag)

            predictor_decision = self._dispatch_bridge_for_in_match(
                phase=phase,
                round_num=round_num,
                countdown_sec=countdown_sec,
                final_snap=final_snap,
                shop_clues=shop_clues,
                awarded_private_clues=awarded_private_clues,
                bought_clue=bought_clue,
                shop_quota_used=shop_quota_used,
                shop_quota_max=shop_quota_max,
                skill_triggered=skill_triggered,
                request_decision=request_decision,
                t_obs0=t_obs0,
            )

            return FrameObservation(
                phase=phase,
                round_num=round_num,
                countdown_sec=countdown_sec,
                early_bid_triggered=self.early_bid_triggered,
                ref_min=self.match_ref_min,
                ref_max=self.match_ref_max,
                final_bid=final_snap,
                board_stats=board_stats,
                player1_ready=p1_ready,
                continue_btn_enabled=cont_enabled,
                shop_clues=shop_clues,
                awarded_private_clues=awarded_private_clues,
                bought_clue_this_round=bought_clue,
                shop_quota_used=shop_quota_used,
                shop_quota_max=shop_quota_max,
                skill_triggered=skill_triggered,
                predictor_decision=predictor_decision,
            )

        if phase in ("QUICK_MANUAL", "MAZE_HUB", "ACTIVITY_HUB"):
            self.in_match = False
            self._active_round = 0
        self._log_phase_change(phase, round_num, full_texts)
        return FrameObservation(phase=phase, round_num=round_num)

    def _check_target_reached(self) -> bool:
        target = self.config.target_matches
        return target > 0 and self.completed_matches >= target

    # ------------------------------------------------------------------
    # 节点 1：检测当前画面（总路由入口）
    # ------------------------------------------------------------------
    @node_from(from_name="进入拍卖大厅", status="回到检测")
    @node_from(from_name="大厅选场匹配", status="回到检测")
    @node_from(from_name="等待匹配准备", status="回到检测")
    @node_from(from_name="选择代理人", status="回到检测")
    @node_from(from_name="线索购买决策", status="回到检测")
    @node_from(from_name="公共线索等待", status="回到检测")
    @node_from(from_name="线索抢拍决策", status="回到检测")
    @node_from(from_name="终局跟拍决策", status="回到检测")
    @node_from(from_name="结算归档返回", status="回到检测")
    @node_from(from_name="战利品选物", status="回到检测")
    @operation_node(name="检测当前画面", is_start_node=True, node_max_retry_times=60)
    def detect_screen(self) -> OperationRoundResult:
        if not self._started_logged:
            self._started_logged = True
            arena_cn = ARENA_DISPLAY_NAMES.get(self.config.effective_arena, "新贵场")
            agent_cn = AGENT_OCR_NAMES.get(self._effective_agent_id() or "", "当前角色")
            target = self.config.target_matches
            target_str = "无限挂机" if target <= 0 else f"{target} 局"
            if self.config.enable_predictor_bridge:
                boot = self._bridge.ensure_backend_monitoring_and_hud(
                    configured_dir=self.config.predictor_dir,
                    start_if_offline=self.config.enable_auto_start_predictor,
                    auto_monitor=True,
                    auto_hud=True,
                )
                health = boot.get("health")
                if boot.get("online") and self._bridge.requires_activation:
                    bridge_str = "在线·尚未激活"
                elif boot.get("online"):
                    sp_cnt = (health or {}).get("sprites_loaded", 0)
                    auto_s = "·自动拉起" if boot.get("auto_started") else ""
                    mon_s = "监控开" if boot.get("monitor_running") else "监控关"
                    hud_s = "悬浮窗开" if boot.get("hud_running") else "悬浮窗关"
                    bridge_str = f"在线{auto_s}(图鉴{sp_cnt}|{mon_s}|{hud_s})"
                else:
                    bridge_str = f"离线({boot.get('detail') or '自动降级保底'})"
            else:
                bridge_str = "已关闭联动"
            od_bg = bool(getattr(self.ctx.controller, "background_mode", False))
            self._log_sync(
                f"启动 | 策略={self.config.strategy} | 场次={arena_cn} | 代理人={agent_cn} | "
                f"预测器={bridge_str} | 风险={self.config.predictor_risk_profile} | "
                f"OD后台={od_bg} 虚拟后台={self.config.enable_bg_virtual_click} | 目标={target_str}",
                force=True,
            )

        if self.config.enable_predictor_bridge and self._bridge.requires_activation:
            if self.config.strategy == "predictor_smart_play":
                # 智能联动离不开预测器：未激活时停下并明确告知，而不是悄悄降级成保底策略继续打
                self._log_sync(f"[预测器] {ACTIVATION_HINT}", force=True)
                return self.round_fail(status=ACTIVATION_HINT)
            if not self._activation_warned:
                self._activation_warned = True
                self._log_sync(f"[预测器] {ACTIVATION_HINT}（当前策略不依赖预测器，继续运行）", force=True)

        if self._check_target_reached():
            return self.round_success(status="达到目标局数")

        if is_screen_black(self.last_screenshot):
            self._log_sync("检测到黑屏或窗口已最小化，请保持游戏非最小化")
            return self.round_wait(status="等待有效游戏画面", wait=1.5)

        self._check_resolution_once()
        obs = self._observe_frame()
        overlay_res = self._handle_in_match_overlay(obs)
        if overlay_res is not None:
            return overlay_res
        kicked_res = self._handle_kicked_return_popup(obs)
        if kicked_res is not None:
            return kicked_res
        if obs.phase == "LOBBY":
            self.unknown_streak = 0
            return self.round_success(status="去大厅匹配")
        if obs.phase == "MATCH_POPUP":
            self.unknown_streak = 0
            return self.round_success(status="去匹配准备")
        if obs.phase == "CHAR_SELECT":
            self.unknown_streak = 0
            return self.round_success(status="去选择代理人")
        if obs.phase in ("CLUE_BUY", "CLUE_CONFIRM_MODAL"):
            self.unknown_streak = 0
            return self.round_success(status="去线索购买")
        if obs.phase in ("CLUE_WAIT", "EARLY_BID_CLUES"):
            self.unknown_streak = 0
            return self.round_success(status="去公共线索等待")
        if obs.phase == "CLUE_AUCTION":
            self.unknown_streak = 0
            return self.round_success(status="去线索抢拍")
        if obs.phase == "FINAL_BID":
            self.unknown_streak = 0
            return self.round_success(status="去终局出价")
        if obs.phase == "SETTLEMENT":
            self.unknown_streak = 0
            return self.round_success(status="去结算归档")
        if obs.phase in ("REWARD_SELECT", "REWARD_CONFIRM_MODAL", "COIN_REWARD_POPUP"):
            self.unknown_streak = 0
            return self.round_success(status="去战利品选物")
        if obs.phase in ("QUICK_MANUAL", "MAZE_HUB", "ACTIVITY_HUB", "LIDU_CITY_FUND"):
            self.unknown_streak = 0
            return self.round_success(status="去进入大厅")

        self.unknown_streak += 1
        if self.config.auto_enter_from_world:
            cur_scr = self.check_and_update_current_screen()
            is_out_of_match = cur_scr in ("大世界-普通", "大世界-勘域", "快捷手册", "空洞") or (
                bool(cur_scr) and any(k in str(cur_scr) for k in ("大世界", "手册", "空洞"))
            )
            if self.in_match or self._active_round > 0:
                if is_out_of_match:
                    self.in_match = False
                    self._active_round = 0
                    self.unknown_streak = 0
                    self._log_sync(
                        f"画面校验({cur_scr})：已离开对局，转入自动导航（F2 -> 作战 -> 迷宫诡域 -> 拍卖大亨）",
                        force=True,
                    )
                    return self.round_success(status="去进入大厅")
                if self._has_in_match_anchors(self._last_full_texts):
                    self.unknown_streak = 0
                    self._log_sync("局内过渡/弹窗画面仍含局内锚点，保持局内等待（禁止ESC）")
                    return self.round_wait(status="局内过渡等待", wait=0.8)
                if self.unknown_streak < 15:
                    self._log_sync(
                        f"局内画面暂未识别({self.unknown_streak}/15)，保持局内等待（禁止误按ESC）"
                    )
                    return self.round_wait(status="局内画面识别等待", wait=1.0)
                self.in_match = False
                self._active_round = 0
                self.unknown_streak = 0
                self._log_sync(
                    f"画面校验({cur_scr or '未知界面'})：连续15次无局内锚点，转入自动导航",
                    force=True,
                )
                return self.round_success(status="去进入大厅")
            elif is_out_of_match or self.unknown_streak >= 2:
                self.unknown_streak = 0
                self._log_sync(
                    f"画面校验({cur_scr or '未知界面'})：转入自动导航（逐步ESC回大世界 -> F2 -> 作战 -> 迷宫诡域 -> 拍卖大亨）",
                    force=True,
                )
                return self.round_success(status="去进入大厅")

        self._log_sync("检测当前画面中，等待过渡动画结束")
        return self.round_wait(status="等待画面识别", wait=1.0)

    # ------------------------------------------------------------------
    # 节点 2：进入拍卖大厅（F2 -> 作战 -> 周期征讨 -> 迷宫诡域前往 -> 拍卖大亨）
    # ------------------------------------------------------------------
    @node_from(from_name="检测当前画面", status="去进入大厅")
    @operation_node(name="进入拍卖大厅", node_max_retry_times=40)
    def enter_auction_lobby(self) -> OperationRoundResult:
        obs = self._observe_frame()
        kicked_res = self._handle_kicked_return_popup(obs)
        if kicked_res is not None:
            return kicked_res
        if obs.phase == "LOBBY":
            self.nav_non_world_streak = 0
            self._log_sync("已进入拍卖大亨大厅", force=True)
            return self.round_success(status="已到达大厅", wait=0.6)
        if obs.phase in (
            "MATCH_POPUP",
            "CHAR_SELECT",
            "CLUE_BUY",
            "CLUE_AUCTION",
            "EARLY_BID_CLUES",
            "CLUE_WAIT",
            "TRANSITION",
            "IN_MATCH_CONFIRM_POPUP",
            "PLAYER_DETAIL_POPUP",
            "EARLY_RUSH_BANNER",
            "EARLY_RUSH_CONFIRM_MODAL",
            "FINAL_BID",
            "SETTLEMENT",
            "REWARD_SELECT",
            "REWARD_CONFIRM_MODAL",
            "COIN_REWARD_POPUP",
        ):
            self.nav_non_world_streak = 0
            self.nav_esc_steps = 0
            return self.round_success(status="回到检测")

        joined = " ".join(str(k) for k in self._last_ocr_map)

        if obs.phase == "MAZE_HUB":
            self.nav_non_world_streak = 0
            self._click_ocr_or_area(
                ("拍卖大亨",),
                fallback_area="迷宫诡域-拍卖大亨入口",
                reuse_ocr_map=self._last_ocr_map,
                rect_1080=(1260, 600, 1890, 830),
            )
            self._log_sync("迷宫诡域主界面：点击「拍卖大亨」入口", force=True)
            return self.round_wait(status="正在进入拍卖大亨大厅", wait=1.5)

        if obs.phase == "LIDU_CITY_FUND" or (
            "丽都城募" in joined and obs.phase != "QUICK_MANUAL"
        ):
            self.nav_non_world_streak = 0
            self._lidu_misclick_count += 1
            log.warning(
                f"[拍卖挂机][导航] 检测到误入「丽都城募」（第 {self._lidu_misclick_count} 次），"
                "立即按 ESC 退出并改用 F2 重试打开快捷手册"
            )
            smart_tap_key(
                self.ctx,
                "esc",
                prefer_bg_virtual=self.config.enable_bg_virtual_click,
            )
            return self.round_wait(status="退出丽都城募重试快捷手册", wait=1.0)

        if obs.phase == "QUICK_MANUAL":
            self.nav_non_world_streak = 0
            self._lidu_misclick_count = 0
            if "迷宫诡域" in joined or "暗狱求生" in joined:
                self._click_ocr_or_area(
                    ("前往",),
                    fallback_area="手册-迷宫诡域前往",
                    reuse_ocr_map=self._last_ocr_map,
                    rect_1080=(1250, 540, 1700, 730),
                )
                self._log_sync("快捷手册：点击「迷宫诡域：暗狱求生」右侧「前往」", force=True)
                return self.round_wait(status="正在进入迷宫诡域", wait=1.8)

            if "周期征讨" in joined:
                self._click_ocr_or_area(
                    ("周期征讨",),
                    fallback_area="手册-周期征讨页签",
                    reuse_ocr_map=self._last_ocr_map,
                )
                self._log_sync("快捷手册·作战：点击左侧「周期征讨」", force=True)
                return self.round_wait(status="切换到周期征讨", wait=1.2)

            self._click_ocr_or_area(
                ("作战",),
                fallback_area="手册-作战页签",
                reuse_ocr_map=self._last_ocr_map,
            )
            self._log_sync("快捷手册：点击顶部「作战」页签", force=True)
            return self.round_wait(status="切换到作战页签", wait=1.2)

        if obs.phase == "ACTIVITY_HUB":
            self.nav_non_world_streak = 0
            if self._click_ocr_or_area(
                ("拍卖大亨", "迷宫诡域"),
                reuse_ocr_map=self._last_ocr_map,
            ):
                self._log_sync("活动页：点击「拍卖大亨 / 迷宫诡域」入口", force=True)
                return self.round_wait(status="进入目标活动页", wait=1.5)
            if self._click_ocr_or_area(
                ("前往参与", "开始游戏", "进入活动", "立即参与", "前往"),
                reuse_ocr_map=self._last_ocr_map,
            ):
                self._log_sync("活动页：点击「前往/进入」", force=True)
                return self.round_wait(status="正在进入活动", wait=1.5)
            return self.round_wait(status="等待活动页面加载", wait=1.2)

        current_screen = self.check_and_update_current_screen()
        if current_screen in ("大世界-普通", "大世界-勘域"):
            self.nav_non_world_streak = 0
            self.nav_esc_steps = 0
            goto_fn = getattr(self, "round_by_goto_screen", None)
            if self._lidu_misclick_count == 0 and callable(goto_fn):
                self._log_sync(
                    f"检测到当前位于 {current_screen}，优先使用原生导航跳转「快捷手册-作战」",
                    force=True,
                )
                goto_res = goto_fn(screen=self.last_screenshot, screen_name="快捷手册-作战")
                if goto_res is not None and (
                    getattr(goto_res, "is_success", False) or getattr(goto_res, "is_wait", False)
                ):
                    return self.round_wait(status="原生导航打开快捷手册", wait=1.2)
            self._log_sync(
                f"检测到当前位于 {current_screen}，按 F2 快捷键打开快捷手册（防误点丽都城募）",
                force=True,
            )
            smart_tap_key(
                self.ctx,
                "f2",
                prefer_bg_virtual=self.config.enable_bg_virtual_click,
            )
            return self.round_wait(status="已按F2打开快捷手册等待展开", wait=1.5)

        # 执行前校验画面：先尝试通用返回/关闭按钮，再逐步按 ESC 退回大世界，多步未回则走 BackToNormalWorld
        self.nav_non_world_streak += 1
        back_res = self.round_by_find_and_click_area(self.last_screenshot, "画面-通用", "返回")
        if back_res.is_success:
            self._log_sync(f"当前位于 {current_screen or '其他界面'}，点击返回按钮逐步退回大世界", force=True)
            return self.round_wait(status="点击返回退回大世界", wait=1.1)
        close_res = self.round_by_find_and_click_area(self.last_screenshot, "画面-通用", "关闭")
        if close_res.is_success:
            self._log_sync(f"当前位于 {current_screen or '其他界面'}，点击关闭按钮逐步退回大世界", force=True)
            return self.round_wait(status="点击关闭退回大世界", wait=1.1)

        if self.nav_esc_steps < 4:
            self.nav_esc_steps += 1
            self._log_sync(
                f"当前位于 {current_screen or '其他界面'}，执行第 {self.nav_esc_steps}/4 步 ESC 返回大世界",
                force=True,
            )
            smart_tap_key(
                self.ctx,
                "esc",
                prefer_bg_virtual=self.config.enable_bg_virtual_click,
            )
            return self.round_wait(status=f"已按ESC({self.nav_esc_steps}/4)等待回大世界", wait=1.2)

        self.nav_esc_steps = 0
        self.nav_non_world_streak = 0
        self._log_sync("连续 ESC 尚未回到大世界，调用原生 BackToNormalWorld 兜底返回大世界", force=True)
        op = BackToNormalWorld(self.ctx, timeout_seconds=20)
        op.execute()
        return self.round_wait(status="已尝试返回大世界", wait=1.0)

    # ------------------------------------------------------------------
    # 节点 3：大厅选场匹配（匹配前先检查右侧头像并按需切换代理人）
    # ------------------------------------------------------------------
    @node_from(from_name="检测当前画面", status="去大厅匹配")
    @node_from(from_name="进入拍卖大厅", status="已到达大厅")
    @node_from(from_name="选择代理人", status="返回大厅")
    @node_from(from_name="等待匹配准备", status="退回大厅重排")
    @node_from(from_name="结算归档返回", status="返回大厅")
    @node_from(from_name="战利品选物", status="返回大厅")
    @operation_node(name="大厅选场匹配", node_max_retry_times=40)
    def lobby_select_and_match(self) -> OperationRoundResult:
        if self._check_target_reached():
            return self.round_success(status="达到目标局数")

        obs = self._observe_frame()
        kicked_res = self._handle_kicked_return_popup(obs)
        if kicked_res is not None:
            return kicked_res
        if obs.phase == "CHAR_SELECT":
            return self.round_success(status="去选择代理人")
        if obs.phase == "MATCH_POPUP":
            return self.round_success(status="进入匹配等待")
        if obs.phase in ("REWARD_SELECT", "REWARD_CONFIRM_MODAL", "COIN_REWARD_POPUP"):
            return self.round_success(status="去战利品选物")
        if obs.phase != "LOBBY":
            return self.round_success(status="回到检测")

        self._reset_match_state()
        target_agent = self._effective_agent_id()
        if target_agent and obs.lobby_equipped_agent == target_agent:
            self.agent_switch_done = True
            self.agent_switch_attempts = 0
        elif target_agent and self.agent_switch_attempts >= 3:
            self.agent_switch_done = True
            log.warning(
                f"[拍卖挂机] 代理人切换已重试 {self.agent_switch_attempts} 次（当前识别={obs.lobby_equipped_agent}，目标={target_agent}），继续匹配"
            )
        inst = plan_next_instruction(
            obs=obs,
            strategy=self.config.strategy,
            arena_key=self.config.effective_arena,
            base_cap=self.config.base_bid_cap,
            preferred_agent=self.config.preferred_agent,
            enable_asset_guard=self.config.enable_asset_guard,
            enable_ref_floor_boost=self.config.enable_ref_floor_boost,
            match_wait_seconds=0.0,
            agent_switch_done=self.agent_switch_done,
        )
        if inst.command == CommandType.FAIL_STOP:
            self._log_sync(inst.reason, force=True)
            return self.round_fail(status=inst.reason)

        if inst.command == CommandType.OPEN_AGENT_SELECT:
            self._log_sync(f"[指令] {inst.reason}", force=True)
            self._click_area_smart(inst.target_area, press_time=0.20)
            return self.round_success(status="去选择代理人", wait=1.3)

        arena_cn = ARENA_DISPLAY_NAMES.get(self.config.effective_arena, "新贵场")
        self._log_sync(f"[指令] {inst.reason}（已完成 {self.completed_matches} 局）", force=True)

        self._click_ocr_or_area((arena_cn,), fallback_area=inst.target_area, reuse_ocr_map=self._last_ocr_map)
        time.sleep(0.35)
        clicked = self._click_ocr_or_area(
            ("匹配",),
            fallback_area="大厅-匹配按钮",
            rect_1080=(1540, 960, 1900, 1075),
        )
        if clicked:
            self.match_click_ts = time.monotonic()
            return self.round_success(status="进入匹配等待", wait=1.2)
        return self.round_retry(status="未成功点击匹配按钮", wait=1.0)

    # ------------------------------------------------------------------
    # 节点 4：选择代理人（位于大厅匹配之前，点右侧头像切换角色后返回大厅校验）
    # ------------------------------------------------------------------
    @node_from(from_name="检测当前画面", status="去选择代理人")
    @node_from(from_name="大厅选场匹配", status="去选择代理人")
    @operation_node(name="选择代理人", node_max_retry_times=30)
    def select_agent(self) -> OperationRoundResult:
        obs = self._observe_frame()
        if obs.phase == "LOBBY":
            # 返回大厅后由 lobby_select_and_match 校验右侧徽章是否已切为目标代理人
            target_agent = self._effective_agent_id()
            if not target_agent or obs.lobby_equipped_agent == target_agent:
                self.agent_switch_done = True
            return self.round_success(status="返回大厅")
        if obs.phase != "CHAR_SELECT":
            return self.round_success(status="回到检测")

        joined = " ".join(str(k) for k in self._last_ocr_map)
        if self._effective_agent_id() == "yeshunguang" and "品类揭示" in joined:
            self._click_ocr_or_area(("确认选择", "确定", "确认"), reuse_ocr_map=self._last_ocr_map, press_time=0.20)
            self.agent_switch_done = True
            self._warmup_bridge_before_first_match(phase="CHAR_SELECT")
            return self.round_wait(status="已是叶瞬光（品类揭示），直接确认", wait=1.0)

        inst = plan_next_instruction(
            obs=obs,
            strategy=self.config.strategy,
            arena_key=self.config.effective_arena,
            base_cap=self.config.base_bid_cap,
            preferred_agent=self.config.preferred_agent,
            enable_asset_guard=self.config.enable_asset_guard,
            enable_ref_floor_boost=self.config.enable_ref_floor_boost,
            match_wait_seconds=5.0,
        )
        self._log_sync(f"[指令] {inst.reason}", force=True)
        if inst.target_text:
            if self._click_ocr_or_area((inst.target_text,), reuse_ocr_map=self._last_ocr_map, press_time=0.20):
                time.sleep(0.40)
        self._click_ocr_or_area(
            ("确认选择", "确定", "确认", "装备", "锁定"),
            fallback_area="选人-确定按钮",
            press_time=0.20,
        )
        self.agent_switch_attempts += 1
        self._warmup_bridge_before_first_match(phase="CHAR_SELECT")
        return self.round_wait(status="已确认代理人等待返回大厅校验", wait=1.4)

    # ------------------------------------------------------------------
    # 节点 5：等待匹配准备（点击「准备」；全员准备后直接进入第1回合线索购买）
    # ------------------------------------------------------------------
    @node_from(from_name="检测当前画面", status="去匹配准备")
    @node_from(from_name="大厅选场匹配", status="进入匹配等待")
    @operation_node(name="等待匹配准备", node_max_retry_times=180)
    def wait_match_and_ready(self) -> OperationRoundResult:
        obs = self._observe_frame()
        kicked_res = self._handle_kicked_return_popup(obs)
        if kicked_res is not None:
            return self.round_success(status="回到检测", wait=1.5)

        if obs.phase in ("CLUE_BUY", "CLUE_CONFIRM_MODAL"):
            self._warmup_bridge_before_first_match(phase="CLUE_BUY")
            self._log_sync("全员准备完毕，已进入第1回合线索购买", force=True)
            return self.round_success(status="进入线索购买")
        if obs.phase in ("CLUE_WAIT", "CLUE_AUCTION", "FINAL_BID", "SETTLEMENT", "REWARD_SELECT"):
            return self.round_success(status="回到检测")

        if obs.phase == "MATCH_POPUP":
            self.saw_match_popup = True
            wait_sec = (
                time.monotonic() - self.match_click_ts if self.match_click_ts > 0 else 5.0
            )
            inst = plan_next_instruction(
                obs=obs,
                strategy=self.config.strategy,
                arena_key=self.config.effective_arena,
                base_cap=self.config.base_bid_cap,
                preferred_agent=self.config.preferred_agent,
                enable_asset_guard=self.config.enable_asset_guard,
                enable_ref_floor_boost=self.config.enable_ref_floor_boost,
                match_wait_seconds=wait_sec,
                match_ready_clicked=self.match_ready_clicked,
            )
            if inst.command == CommandType.WAIT:
                self._log_sync(inst.reason)
                return self.round_wait(status="已准备，等待其余玩家", wait=inst.wait_seconds)

            if inst.command == CommandType.RESPOND_MATCH_POPUP:
                self._log_sync(f"[指令] {inst.reason}", force=True)
                if inst.target_text == "准备":
                    kws = ("准备", "确认")
                    btn_rect = (935, 720, 1300, 865)
                    fb_area = inst.target_area or "匹配-准备按钮"
                else:
                    kws = ("拒绝",)
                    btn_rect = (625, 720, 965, 865)
                    fb_area = inst.target_area or "匹配-拒绝按钮"
                ok = self._click_ocr_or_area(
                    kws,
                    fallback_area=fb_area,
                    reuse_ocr_map=self._last_ocr_map,
                    rect_1080=btn_rect,
                )
                if ok:
                    if inst.target_text == "准备":
                        self.match_ready_clicked = True
                        self._warmup_bridge_before_first_match(phase="MATCH_POPUP")
                    else:
                        self.match_click_ts = 0.0
                        self.match_ready_clicked = False
                return self.round_wait(status=f"已点击{inst.target_text}", wait=inst.wait_seconds)

        if obs.phase == "LOBBY":
            joined = " ".join(self._last_ocr_map.keys())
            if "取消匹配" in joined or "匹配中" in joined:
                elapsed = int(time.monotonic() - self.match_click_ts) if self.match_click_ts > 0 else 0
                self._log_sync(f"队列匹配中（已等待 {elapsed}s）")
                return self.round_wait(status="匹配队列等待中", wait=1.2)
            if (
                self.saw_match_popup
                or self.match_ready_clicked
                or (self.match_click_ts > 0 and time.monotonic() - self.match_click_ts >= 3.5)
            ):
                self._log_sync("检测到他人取消或退出匹配，返回大厅重新点击匹配", force=True)
                self.saw_match_popup = False
                self.match_ready_clicked = False
                self.match_click_ts = 0.0
                return self.round_success(status="退回大厅重排", wait=0.8)
            return self.round_wait(status="等待进入匹配队列", wait=1.0)

        self._log_sync("等待匹配弹窗响应中")
        return self.round_wait(status="等待匹配状态同步", wait=1.0)

    def _expected_clue_quota_max(self, obs: FrameObservation) -> int:
        """返回本轮最大可购线索数（优先权威 footer 配额，缺失时菲奥娜 R1 按 2 处理）。"""
        if obs.shop_quota_max is not None and obs.shop_quota_max >= 1:
            return int(obs.shop_quota_max)
        agent_id = (self._effective_agent_id() or "").strip().lower()
        if agent_id == "fiona" and int(obs.round_num or 0) == 1:
            return 2
        return 1

    def _is_clue_buy_exhausted(self, obs: FrameObservation) -> bool:
        """判断本轮线索购买是否已达上限或所有待购槽位均已耗尽补点预算。"""
        if obs.bought_clue_this_round:
            return True
        if obs.shop_quota_used is not None and obs.shop_quota_max is not None:
            if obs.shop_quota_used >= obs.shop_quota_max:
                return True
        rd_key = obs.round_num if obs.round_num > 0 else 0
        if rd_key <= 0:
            return False
        quota_max = self._expected_clue_quota_max(obs)
        total_attempts = sum(cnt for (r, _s), cnt in self.clue_buy_attempts.items() if r == rd_key)
        if total_attempts >= max(2, quota_max * 2):
            return True
        if isinstance(obs.predictor_decision, dict) and obs.predictor_decision.get("ready"):
            cb = obs.predictor_decision.get("clue_buy") or {}
            if cb.get("action") == "buy_slot":
                target_slot = int(cb.get("slot") or 0)
                if target_slot in (1, 2, 3) and self.clue_buy_attempts.get((rd_key, target_slot), 0) >= 2:
                    return True
        return False

    # ------------------------------------------------------------------
    # 节点 6：线索购买决策（仅在 CLUE_BUY / CLUE_CONFIRM_MODAL 停留）
    # ------------------------------------------------------------------
    @node_from(from_name="检测当前画面", status="去线索购买")
    @node_from(from_name="等待匹配准备", status="进入线索购买")
    @node_from(from_name="公共线索等待", status="进入下轮线索购买")
    @node_from(from_name="线索抢拍决策", status="进入下轮线索购买")
    @operation_node(name="线索购买决策", node_max_retry_times=240)
    def clue_buy_decision(self) -> OperationRoundResult:
        if (
            self._idle_skip_streak < 3
            and (time.monotonic() - self.last_clue_skip_ts < 10.0)
            and not self._frame_gate.has_changed(self.last_screenshot)
        ):
            self._idle_skip_streak += 1
            return self.round_wait(status="线索购买已就绪等待", wait=0.9)
        self._idle_skip_streak = 0

        want_decision = (
            self.config.strategy == "predictor_smart_play"
            and self.config.enable_predictor_bridge
            and self.config.enable_clue_buy_ai
        )
        obs = self._observe_frame(request_decision=want_decision)
        overlay_res = self._handle_in_match_overlay(obs)
        if overlay_res is not None:
            return overlay_res

        if obs.phase in ("CLUE_WAIT", "EARLY_BID_CLUES"):
            return self.round_success(status="进入公共线索")
        if obs.phase == "CLUE_AUCTION":
            return self.round_success(status="进入线索抢拍")
        if obs.phase == "FINAL_BID":
            return self.round_success(status="进入终局")
        if obs.phase not in ("CLUE_BUY", "CLUE_CONFIRM_MODAL"):
            return self.round_success(status="回到检测")

        rd_key = obs.round_num if obs.round_num > 0 else 0
        already_bought = self._is_clue_buy_exhausted(obs)
        already_skipped = (
            (obs.round_num > 0 and obs.round_num in self.clue_skipped_rounds)
            or (time.monotonic() - self.last_clue_skip_ts < 2.8)
        )
        timeout_fallback = self._update_phase_timeout_tracker(
            "CLUE_BUY",
            obs.round_num,
            obs.countdown_sec,
            obs.predictor_decision,
        )
        if want_decision and not already_bought and not already_skipped and not obs.player1_ready and not timeout_fallback:
            is_prov, prov_reason = is_provisional_or_wait_decision(obs.predictor_decision, "CLUE_BUY")
            if is_prov and (obs.countdown_sec is None or obs.countdown_sec > 2.5):
                self._decision_gate.clear_pending()
                self._log_sync(
                    f"第{obs.round_num or '?'}回合{prov_reason or '预测器线索计算中'}，"
                    "0.35s 后短重试（不抢跑点继续）"
                )
                return self.round_wait(status="等待预测器线索稳态决策重试", wait=0.35)
            dec_ready = isinstance(obs.predictor_decision, dict) and bool(obs.predictor_decision.get("ready"))
            if (
                not dec_ready
                and (self._bridge.last_busy or self._bridge.last_status in ("busy", "timeout", "not_ready"))
                and (obs.countdown_sec is None or obs.countdown_sec > 2.5)
            ):
                self._decision_gate.clear_pending()
                self._log_sync(
                    f"第{obs.round_num or '?'}回合预测器繁忙/未就绪({self._bridge.last_status})，"
                    "0.35s 后快速重试（不跳过本轮线索）"
                )
                return self.round_wait(status="等待预测器线索决策重试", wait=0.35)

        inst = plan_next_instruction(
            obs=replace(obs, predictor_decision=None) if timeout_fallback else obs,
            strategy=self.config.strategy,
            arena_key=self.config.effective_arena,
            base_cap=self.config.base_bid_cap,
            preferred_agent=self.config.preferred_agent,
            enable_asset_guard=self.config.enable_asset_guard,
            enable_ref_floor_boost=self.config.enable_ref_floor_boost,
            match_wait_seconds=5.0,
            clue_already_skipped=already_skipped,
            enable_clue_buy_ai=False if timeout_fallback else self.config.enable_clue_buy_ai,
            enable_early_auction_rush=False if timeout_fallback else bool(getattr(self.config, "enable_early_auction_rush", False)),
            clue_already_bought=already_bought,
        )

        if inst.command == CommandType.BUY_CLUE_SLOT:
            slot_btn_rects = {
                1: (1540, 365, 1820, 460),
                2: (1540, 585, 1820, 680),
                3: (1540, 800, 1820, 895),
            }
            slot_key = (rd_key, int(inst.slot))
            attempts = self.clue_buy_attempts.get(slot_key, 0)
            if rd_key > 0 and attempts >= 2:
                return self.round_wait(status=f"卡位#{inst.slot}已达补点上限，等待状态刷新", wait=0.8)
            # 若首次点击后尚未检测到购买生效，允许在 1.2s 后对该槽位自动补点一次（单槽最多 2 次）
            if attempts > 0 and (time.monotonic() - self.last_clue_buy_ts < 1.2):
                return self.round_wait(status="等待购买状态刷新", wait=0.55)
            gate_status, held_sec = self._decision_gate.evaluate(
                ("CLUE_BUY", rd_key, inst.slot, attempts),
                obs.countdown_sec,
                time.monotonic(),
            )
            if gate_status == "already_executed":
                return self.round_wait(status="已执行本轮买线索指令", wait=0.9)
            if gate_status in ("holding_first", "holding"):
                return self.round_wait(status="买线索指令稳态确认中", wait=0.55)
            dwell_tag = f"稳态{held_sec:.1f}s" if held_sec > 0 else f"紧急(余{obs.countdown_sec}s)"
            retry_tag = f"[补点#{attempts + 1}]" if attempts > 0 else ""
            self._log_sync(f"[指令]({dwell_tag}){retry_tag} {inst.reason}", force=True)
            ok = self._click_ocr_or_area(
                ("购买",),
                fallback_area=inst.target_area,
                reuse_ocr_map=self._last_ocr_map,
                rect_1080=slot_btn_rects.get(inst.slot),
                press_time=0.22,
            )
            if ok:
                self.last_clue_buy_ts = time.monotonic()
                if rd_key > 0 and inst.slot in (1, 2, 3):
                    self.clue_buy_attempts[slot_key] = attempts + 1
            self._frame_gate.reset()
            return self.round_wait(status=f"已购买卡位#{inst.slot}线索", wait=inst.wait_seconds)

        if inst.command == CommandType.TRIGGER_EARLY_AUCTION:
            return self._execute_early_auction(obs, inst)

        if inst.command == CommandType.CONFIRM_CLUE_SKIP:
            self._decision_gate.clear_pending()
            self._log_sync(f"[指令] {inst.reason}", force=True)
            self._click_ocr_or_area(("确认", "确定"), reuse_ocr_map=self._last_ocr_map, press_time=0.20)
            if obs.round_num > 0:
                self.clue_skipped_rounds.add(obs.round_num)
            self.last_clue_skip_ts = time.monotonic()
            return self.round_wait(status="已确认放弃线索", wait=1.2)

        if inst.command == CommandType.SKIP_CLUE_STAGE:
            # 尚未购入线索且开启买线索 AI 时，跳过「继续」也做稳态确认，防止首帧预测未稳就提前跳过（超时兜底时直接放行）
            if (
                want_decision
                and not timeout_fallback
                and not obs.bought_clue_this_round
                and not already_bought
            ):
                skip_st, _ = self._decision_gate.evaluate(
                    ("CLUE_SKIP", rd_key),
                    obs.countdown_sec,
                    time.monotonic(),
                )
                if skip_st == "already_executed":
                    return self.round_wait(status="等待其他玩家确认中", wait=0.9)
                if skip_st in ("holding_first", "holding"):
                    return self.round_wait(status="线索评估稳态确认中", wait=0.55)
            else:
                self._decision_gate.clear_pending()
            self._log_sync(
                f"[指令] {inst.reason} | ref_min={obs.ref_min:,}",
                force=True,
            )
            ok = self._click_ocr_or_area(
                ("继续",),
                fallback_area=inst.target_area,
                reuse_ocr_map=self._last_ocr_map,
                rect_1080=(1480, 940, 1835, 1055),
                press_time=0.20,
            )
            if ok:
                if obs.round_num > 0:
                    self.clue_skipped_rounds.add(obs.round_num)
                self.last_clue_skip_ts = time.monotonic()
            return self.round_wait(status=f"第{obs.round_num or '?'}回合已点击继续", wait=1.1)

        self._decision_gate.clear_pending()
        self._log_sync(f"{inst.reason} | ref_min={obs.ref_min:,}")
        wait_status = "等待其他玩家确认中" if obs.player1_ready else "线索购买已就绪等待"
        return self.round_wait(
            status=wait_status,
            wait=inst.wait_seconds if inst.wait_seconds > 0 else 1.0,
        )

    # ------------------------------------------------------------------
    # 节点 7：公共线索等待（检测左侧 1P 头像绿勾；未打勾且「继续」可点时先让预测器读完再点继续）
    # ------------------------------------------------------------------
    @node_from(from_name="检测当前画面", status="去公共线索等待")
    @node_from(from_name="线索购买决策", status="进入公共线索")
    @node_from(from_name="线索抢拍决策", status="进入公共线索")
    @operation_node(name="公共线索等待", node_max_retry_times=180)
    def public_clue_wait(self) -> OperationRoundResult:
        want_early_decision = (
            self.config.strategy == "predictor_smart_play"
            and self.config.enable_predictor_bridge
            and bool(getattr(self.config, "enable_early_auction_rush", False))
            and not self.early_bid_triggered
            and self._active_round >= 2
        )
        obs = self._observe_frame(request_decision=want_early_decision)
        overlay_res = self._handle_in_match_overlay(obs)
        if overlay_res is not None:
            return overlay_res
        if obs.phase == "CLUE_AUCTION":
            return self.round_success(status="进入线索抢拍")
        if obs.phase in ("CLUE_BUY", "CLUE_CONFIRM_MODAL"):
            return self.round_success(status="进入下轮线索购买")
        if obs.phase == "FINAL_BID":
            return self.round_success(status="进入终局")
        if obs.phase not in ("CLUE_WAIT", "EARLY_BID_CLUES"):
            return self.round_success(status="回到检测")

        if obs.phase == "CLUE_WAIT" and obs.round_num >= 2 and not self.early_bid_triggered:
            inst_wait = plan_next_instruction(
                obs=obs,
                strategy=self.config.strategy,
                arena_key=self.config.effective_arena,
                base_cap=self.config.base_bid_cap,
                preferred_agent=self.config.preferred_agent,
                enable_asset_guard=self.config.enable_asset_guard,
                enable_ref_floor_boost=self.config.enable_ref_floor_boost,
                match_wait_seconds=5.0,
                enable_early_auction_rush=bool(getattr(self.config, "enable_early_auction_rush", False)),
            )
            if inst_wait.command == CommandType.TRIGGER_EARLY_AUCTION:
                return self._execute_early_auction(obs, inst_wait)

        cur_key = (obs.phase, obs.round_num)
        if cur_key != self.clue_wait_key:
            self.clue_wait_key = cur_key
            self.clue_wait_entered_ts = time.monotonic()

        # 左侧 1P 头像已打绿勾 -> 状态明确为「等待其他玩家确认中」
        if obs.player1_ready:
            self._log_sync(f"第{obs.round_num or '?'}回合我方头像已打勾，等待其他玩家确认中")
            return self.round_wait(status="等待其他玩家确认中", wait=1.0)

        # 右下「继续」按钮可点击（如公共线索已发/抢拍获赠私密线索已展示）：留 1.5s 给预测器读取线索后点一次继续
        joined_ocr = " ".join(str(k) for k in self._last_ocr_map)
        has_continue = ("继续" in joined_ocr) and obs.continue_btn_enabled
        if (
            has_continue
            and self.clue_wait_continue_clicked_key != cur_key
            and (time.monotonic() - self.clue_wait_entered_ts >= 1.5)
        ):
            phase_cn = "抢拍获赠私密线索" if obs.phase == "EARLY_BID_CLUES" else "公共线索"
            self._log_sync(f"[指令] 第{obs.round_num or '?'}{phase_cn}已读取，点击「继续」确认", force=True)
            ok = self._click_ocr_or_area(
                ("继续",),
                fallback_area="局内-右下继续按钮",
                reuse_ocr_map=self._last_ocr_map,
                rect_1080=(1480, 940, 1835, 1055),
                press_time=0.20,
            )
            if ok:
                self.clue_wait_continue_clicked_key = cur_key
            return self.round_wait(status="已点击继续，等待其他玩家确认中", wait=1.0)

        if obs.phase == "EARLY_BID_CLUES":
            preview = " | ".join(obs.awarded_private_clues[:3]) if obs.awarded_private_clues else "识别中"
            self._log_sync(
                f"第{obs.round_num or '?'}回合抢拍获赠私密线索（已透传截屏与线索给预测器）| {preview}"
            )
            return self.round_wait(status=f"第{obs.round_num or '?'}回合抢拍私密线索公示", wait=0.9)

        self._log_sync(
            f"第{obs.round_num or '?'}回合公共线索/公示阶段（已透传截屏给预测器）| ref_min={obs.ref_min:,}"
        )
        return self.round_wait(status=f"第{obs.round_num or '?'}回合公共线索等待", wait=0.9)

    # ------------------------------------------------------------------
    # 节点 8：线索抢拍决策（线索拍卖/抢拍阶段：按预测器安全上限理性抢拍）
    # ------------------------------------------------------------------
    @node_from(from_name="检测当前画面", status="去线索抢拍")
    @node_from(from_name="线索购买决策", status="进入线索抢拍")
    @node_from(from_name="公共线索等待", status="进入线索抢拍")
    @operation_node(name="线索抢拍决策", node_max_retry_times=180)
    def clue_auction_decision(self) -> OperationRoundResult:
        want_decision = (
            self.config.strategy == "predictor_smart_play"
            and self.config.enable_predictor_bridge
            and self.config.enable_clue_auction_ai
        )
        obs = self._observe_frame(request_decision=want_decision)
        overlay_res = self._handle_in_match_overlay(obs)
        if overlay_res is not None:
            return overlay_res

        if obs.phase in ("CLUE_BUY", "CLUE_CONFIRM_MODAL"):
            return self.round_success(status="进入下轮线索购买")
        if obs.phase in ("CLUE_WAIT", "EARLY_BID_CLUES"):
            return self.round_success(status="进入公共线索")
        if obs.phase == "FINAL_BID":
            return self.round_success(status="进入终局")
        if obs.phase != "CLUE_AUCTION":
            return self.round_success(status="回到检测")

        timeout_fallback = self._update_phase_timeout_tracker(
            "CLUE_AUCTION",
            obs.round_num,
            obs.countdown_sec,
            obs.predictor_decision,
        )
        if want_decision and not timeout_fallback:
            dec_ready = isinstance(obs.predictor_decision, dict) and bool(obs.predictor_decision.get("ready"))
            if not dec_ready and (
                self._bridge.last_busy or self._bridge.last_status in ("busy", "timeout", "not_ready")
            ):
                self._decision_gate.clear_pending()
                self._log_sync(
                    f"第{obs.round_num or '?'}回合预测器繁忙/未就绪({self._bridge.last_status})，"
                    "0.35s 后快速重试线索抢拍"
                )
                return self.round_wait(status="等待预测器抢拍决策重试", wait=0.35)

        cooldown_rem = max(
            0.0,
            self.auction_cooldown_sec - (time.monotonic() - self.last_auction_bid_ts),
        )
        inst = plan_next_instruction(
            obs=replace(obs, predictor_decision=None) if timeout_fallback else obs,
            strategy=self.config.strategy,
            arena_key=self.config.effective_arena,
            base_cap=self.config.base_bid_cap,
            preferred_agent=self.config.preferred_agent,
            enable_asset_guard=self.config.enable_asset_guard,
            enable_ref_floor_boost=self.config.enable_ref_floor_boost,
            match_wait_seconds=5.0,
            bid_cooldown_remaining=cooldown_rem,
            enable_clue_auction_ai=False if timeout_fallback else self.config.enable_clue_auction_ai,
            enable_early_auction_rush=False if timeout_fallback else bool(getattr(self.config, "enable_early_auction_rush", False)),
        )

        if inst.command == CommandType.BID_CLUE_AUCTION:
            blocked, block_reason = self._is_slot_unclickable_for_auction(obs, inst.slot)
            if blocked:
                self._decision_gate.clear_pending()
                self._log_sync(f"[防重拦截] {block_reason}")
                return self.round_wait(status=block_reason, wait=0.8)
            slot_cost = next(
                (c.cost for c in obs.shop_clues if c.slot == inst.slot),
                0,
            )
            gate_status, held_sec = self._decision_gate.evaluate(
                ("CLUE_AUCTION", obs.round_num, inst.slot, slot_cost),
                obs.countdown_sec,
                time.monotonic(),
            )
            if gate_status == "already_executed":
                return self.round_wait(status="当前抢拍价位已执行一次", wait=0.9)
            if gate_status in ("holding_first", "holding"):
                return self.round_wait(status="线索抢拍指令稳态确认中", wait=0.55)
            dwell_tag = f"稳态{held_sec:.1f}s" if held_sec > 0 else f"紧急(余{obs.countdown_sec}s)"
            self._log_sync(f"[指令]({dwell_tag}) {inst.reason}", force=True)
            ok = self._click_area_smart(inst.target_area)
            if ok:
                self.last_auction_bid_ts = time.monotonic()
                self.auction_cooldown_sec = inst.cooldown_seconds
                self.match_clue_auction_bids[obs.round_num] = self.match_clue_auction_bids.get(obs.round_num, 0) + 1
            return self.round_wait(status=f"已竞价卡位#{inst.slot}", wait=inst.wait_seconds)

        if inst.command == CommandType.TRIGGER_EARLY_AUCTION:
            return self._execute_early_auction(obs, inst)

        self._decision_gate.clear_pending()
        self._log_sync(inst.reason)
        return self.round_wait(status="线索抢拍观望", wait=inst.wait_seconds)

    # ------------------------------------------------------------------
    # 节点 9：终局跟拍决策（预测器动态上限 + 公共最低价 ref_min 保底）
    # ------------------------------------------------------------------
    @node_from(from_name="检测当前画面", status="去终局出价")
    @node_from(from_name="线索购买决策", status="进入终局")
    @node_from(from_name="公共线索等待", status="进入终局")
    @node_from(from_name="线索抢拍决策", status="进入终局")
    @operation_node(name="终局跟拍决策", node_max_retry_times=240)
    def final_bid_decision(self) -> OperationRoundResult:
        t_tick0 = time.perf_counter()

        def _paced_wait(target_sec: float) -> float:
            elapsed = time.perf_counter() - t_tick0
            return round(max(0.0, float(target_sec) - elapsed), 3)

        want_decision = (
            self.config.strategy == "predictor_smart_play"
            and self.config.enable_predictor_bridge
        )
        obs = self._observe_frame(request_decision=want_decision)
        overlay_res = self._handle_in_match_overlay(obs)
        if overlay_res is not None:
            return overlay_res

        if obs.phase == "SETTLEMENT":
            self._in_final_bid_fast_mode = False
            self._active_bid_intent = None
            return self.round_success(status="进入结算")
        if obs.phase in ("REWARD_SELECT", "REWARD_CONFIRM_MODAL", "COIN_REWARD_POPUP"):
            self._in_final_bid_fast_mode = False
            self._active_bid_intent = None
            return self.round_success(status="去战利品选物")
        if obs.phase != "FINAL_BID":
            self._in_final_bid_fast_mode = False
            self._active_bid_intent = None
            return self.round_success(status="回到检测")

        timeout_fallback = self._update_phase_timeout_tracker(
            "FINAL_BID",
            obs.round_num or 4,
            obs.countdown_sec,
            obs.predictor_decision,
        )
        in_final_6s = (
            obs.countdown_sec is not None
            and 0 < obs.countdown_sec <= FINAL_BID_FAST_POLL_THRESHOLD_SEC
        )
        now_ts = time.monotonic()
        dec_is_stale_busy = is_decision_stale_or_busy(obs.predictor_decision) or (
            want_decision and (self._bridge.last_busy or self._bridge.last_cache_reused)
        )
        dec_is_blocked, _ = is_decision_trade_blocked(obs.predictor_decision)
        if (
            not timeout_fallback
            and not dec_is_stale_busy
            and not dec_is_blocked
            and isinstance(obs.predictor_decision, dict)
            and obs.predictor_decision.get("committed") is False
        ):
            if self._final_bid_uncommitted_since <= 0.0:
                self._final_bid_uncommitted_since = now_ts
            allow_uncommitted = in_final_6s and ((now_ts - self._final_bid_uncommitted_since) >= 0.8)
        else:
            self._final_bid_uncommitted_since = 0.0
            allow_uncommitted = False

        # 2B.4 / 3B：当预测器处于 busy/stale 且未触发安全离线降级时，严禁发起新出价
        if want_decision and not timeout_fallback and dec_is_stale_busy and not dec_is_blocked:
            self._decision_gate.clear_pending()
            self._log_sync("[终局安全] 预测器处于 stale/busy 状态，禁止发起新增出价，等待新鲜决策")
            return self.round_wait(
                status="预测器繁忙/缓存过期，等待新鲜决策",
                wait=_paced_wait(FINAL_BID_FAST_POLL_INTERVAL_SEC if in_final_6s else 0.35),
            )

        cooldown_rem = max(
            0.0,
            self.bid_cooldown_sec - (now_ts - self.last_bid_submit_ts),
        )
        obs_for_plan = replace(obs, predictor_decision=None) if timeout_fallback else obs
        inst: ActionInstruction = plan_next_instruction(
            obs=obs_for_plan,
            strategy=self.config.strategy,
            arena_key=self.config.effective_arena,
            base_cap=self.config.base_bid_cap,
            preferred_agent=self.config.preferred_agent,
            enable_asset_guard=self.config.enable_asset_guard,
            enable_ref_floor_boost=self.config.enable_ref_floor_boost,
            match_wait_seconds=5.0,
            bid_cooldown_remaining=cooldown_rem,
            max_final_bid_cap=self.config.max_final_bid_cap,
            allow_uncommitted_final_bid=allow_uncommitted,
        )

        if inst.command == CommandType.SUBMIT_MIN_BID:
            snap_highest = obs.final_bid.highest_bid if obs.final_bid is not None else 0
            bid_sig = ("FINAL_BID", snap_highest)
            gate_status, held_sec = self._decision_gate.evaluate(
                bid_sig,
                obs.countdown_sec,
                time.monotonic(),
                commit_on_execute=False,
            )
            if gate_status == "already_executed":
                return self.round_wait(
                    status="当前最高价已出价等待对手响应",
                    wait=_paced_wait(FINAL_BID_FAST_POLL_INTERVAL_SEC if in_final_6s else 0.5),
                )
            if gate_status in ("holding_first", "holding"):
                return self.round_wait(
                    status="终局出价指令稳态确认中",
                    wait=_paced_wait(0.20 if in_final_6s else 0.35),
                )

            # 3A 构造不可变 BidIntent，所有路径统一强制草稿回读校验（失败关闭）
            intent = self._build_bid_intent(obs_for_plan, inst)
            self._active_bid_intent = intent
            if intent.max_allowed_bid <= 0 or intent.intended_bid > intent.max_allowed_bid:
                self._active_bid_intent = None
                self._decision_gate.clear_pending()
                abort_msg = (
                    f"计划出价 {intent.intended_bid:,} 超过安全上限 {intent.max_allowed_bid:,}，中止出价"
                )
                self._log_sync(f"[终局防误点] {abort_msg}", force=True)
                return self.round_wait(
                    status=abort_msg,
                    wait=_paced_wait(FINAL_BID_FAST_POLL_INTERVAL_SEC),
                )

            dwell_tag = f"稳态{held_sec:.1f}s" if held_sec > 0 else f"紧急(余{obs.countdown_sec}s)"
            t_click0 = time.perf_counter()
            confirmed_ok = False
            if inst.recommended_button == "confirm_bid":
                # 直接确认路径同样必须执行草稿回读与全量安全校验（H16）
                can_confirm, abort_confirm = self._recheck_final_bid_before_click(
                    obs_for_plan,
                    intent=intent,
                    verify_draft=True,
                )
                if not can_confirm:
                    self._active_bid_intent = None
                    self._decision_gate.clear_pending()
                    self._log_sync(f"[终局防误点] {abort_confirm}", force=True)
                    return self.round_wait(
                        status=abort_confirm,
                        wait=_paced_wait(FINAL_BID_FAST_POLL_INTERVAL_SEC),
                    )
                self._log_sync(f"[指令]({dwell_tag}) {inst.reason}", force=True)
                confirmed_ok = self._click_ocr_or_area(
                    ("确认出价",),
                    fallback_area="终局-确认出价按钮",
                    reuse_ocr_map=self._last_final_action_ocr_map or self._last_ocr_map,
                    rect_1080=(1480, 940, 1825, 1055),
                    allow_full_ocr=False,
                )
            else:
                # 最低出价 -> 短等待 -> 强制草稿回读验证 -> 仅验证通过才点击确认出价（3A + H17）
                can_click, abort_reason = self._recheck_final_bid_before_click(
                    obs_for_plan,
                    intent=intent,
                    verify_draft=False,
                )
                if not can_click:
                    self._active_bid_intent = None
                    self._decision_gate.clear_pending()
                    self._log_sync(f"[终局防误点] {abort_reason}", force=True)
                    return self.round_wait(
                        status=abort_reason,
                        wait=_paced_wait(FINAL_BID_FAST_POLL_INTERVAL_SEC),
                    )
                self._log_sync(f"[指令]({dwell_tag}) {inst.reason}", force=True)
                min_ok = self._click_ocr_or_area(
                    ("最低出价",),
                    fallback_area="终局-最低出价按钮",
                    reuse_ocr_map=self._last_final_action_ocr_map or self._last_ocr_map,
                    rect_1080=(1150, 940, 1485, 1055),
                    allow_full_ocr=False,
                )
                if not min_ok:
                    self._active_bid_intent = None
                    self._decision_gate.clear_pending()
                    self._log_sync("[终局防误点] 点击「最低出价」失败，中止确认出价", force=True)
                    return self.round_wait(
                        status="点击最低出价失败，未确认",
                        wait=_paced_wait(FINAL_BID_FAST_POLL_INTERVAL_SEC),
                    )
                time.sleep(0.18 if in_final_6s else 0.25)
                can_confirm, abort_confirm = self._recheck_final_bid_before_click(
                    obs_for_plan,
                    intent=intent,
                    verify_draft=True,
                )
                if not can_confirm:
                    self._active_bid_intent = None
                    self._decision_gate.clear_pending()
                    self._log_sync(f"[终局防误点] {abort_confirm}", force=True)
                    return self.round_wait(
                        status=abort_confirm,
                        wait=_paced_wait(FINAL_BID_FAST_POLL_INTERVAL_SEC),
                    )
                confirmed_ok = self._click_ocr_or_area(
                    ("确认出价",),
                    fallback_area="终局-确认出价按钮",
                    reuse_ocr_map=self._last_final_action_ocr_map or self._last_ocr_map,
                    rect_1080=(1480, 940, 1825, 1055),
                    allow_full_ocr=False,
                )

            self._active_bid_intent = None
            if not confirmed_ok:
                # H18：确认点击返回 False 时严禁增加提交次数、严禁伪造 ACK 或锁死重试
                self._decision_gate.clear_pending()
                self._log_sync("[终局防误点] 点击「确认出价」返回 False，未计入提交次数", force=True)
                return self.round_wait(
                    status="确认出价点击失败，未计入提交",
                    wait=_paced_wait(FINAL_BID_FAST_POLL_INTERVAL_SEC),
                )

            self._decision_gate.mark_executed(bid_sig)
            self._bridge.record_action_overhead_ms((time.perf_counter() - t_click0) * 1000.0 + 180.0)
            self.last_bid_submit_ts = time.monotonic()
            self.bid_cooldown_sec = inst.cooldown_seconds
            self.match_final_bids += 1
            target_after_bid = (
                min(inst.wait_seconds, FINAL_BID_FAST_POLL_INTERVAL_SEC) if in_final_6s else inst.wait_seconds
            )
            return self.round_wait(
                status="已提交出价",
                wait=_paced_wait(target_after_bid),
            )

        self._decision_gate.clear_pending()
        self._log_sync(inst.reason)
        wait_sec = (
            min(inst.wait_seconds, FINAL_BID_FAST_POLL_INTERVAL_SEC)
            if (in_final_6s or (obs.countdown_sec is not None and obs.countdown_sec <= 0))
            else inst.wait_seconds
        )
        return self.round_wait(status="终局观望等待结算", wait=_paced_wait(wait_sec))

    # ------------------------------------------------------------------
    # 节点 10：结算归档返回（回传真值 + 12×10 复盘截屏给预测器闭环进化）
    # ------------------------------------------------------------------
    @node_from(from_name="检测当前画面", status="去结算归档")
    @node_from(from_name="终局跟拍决策", status="进入结算")
    @operation_node(name="结算归档返回", node_max_retry_times=40)
    def settlement_and_return(self) -> OperationRoundResult:
        obs = self._observe_frame()
        if obs.phase in ("REWARD_SELECT", "REWARD_CONFIRM_MODAL", "COIN_REWARD_POPUP"):
            self._reset_settlement_dwell_state()
            return self.round_success(status="去战利品选物")
        if obs.phase == "LOBBY":
            self._reset_settlement_dwell_state()
            if self._check_target_reached():
                return self.round_success(status="达到目标局数")
            return self.round_success(status="返回大厅")
        if obs.phase != "SETTLEMENT":
            self._reset_settlement_dwell_state()
            if self._check_target_reached():
                return self.round_success(status="达到目标局数")
            return self.round_success(status="回到检测")

        now_ts = time.monotonic()
        if self._settlement_entered_ts <= 0.0:
            self._settlement_entered_ts = now_ts
        elapsed_dwell = max(0.0, now_ts - self._settlement_entered_ts)
        predictor_locked = self._is_predictor_settlement_locked()

        # 追踪盲盒价值滚动计数器稳态：需连续 2 帧读到相同合理非零值，防止动画中段（2.6万/32.3万/34.8万）误锁
        st_pre = obs.settlement
        arena = self.config.effective_arena
        if st_pre is not None:
            cur_val = int(st_pre.actual_value)
            if is_plausible_settlement_value(cur_val, arena):
                if cur_val == self._settlement_last_actual_val:
                    self._settlement_stable_val_hits += 1
                else:
                    self._settlement_last_actual_val = cur_val
                    self._settlement_stable_val_hits = 1
                if cur_val > self._settlement_best_actual_val:
                    self._settlement_best_actual_val = cur_val
            else:
                self._settlement_last_actual_val = 0
                self._settlement_stable_val_hits = 0
            if int(st_pre.winner_cost) > self._settlement_best_winner_cost:
                self._settlement_best_winner_cost = int(st_pre.winner_cost)

        counter_stable = self._settlement_stable_val_hits >= 2
        max_dwell = max(self._settlement_dwell_sec, self._settlement_max_dwell_sec)
        need_min_dwell = elapsed_dwell < self._settlement_dwell_sec
        need_counter_stabilize = (not counter_stable) and (elapsed_dwell < max_dwell)

        # 进入结算页后停留至满盘展开且滚动计数稳定（最短 2.0s、滚动未稳时上限 4.5s，或收到预测器严格 verified 锁定信号）
        if self._settlement_dwell_sec > 0.0 and not predictor_locked and (need_min_dwell or need_counter_stabilize):
            if self.config.enable_predictor_bridge and st_pre is not None:
                push_val = st_pre.actual_value if is_plausible_settlement_value(st_pre.actual_value, arena) else None
                self._bridge.push_async(
                    {
                        "source": "onedragon_auction_afk",
                        "phase": "SETTLEMENT",
                        "round_num": 4,
                        "arena": arena,
                        "agent_id": self._effective_agent_id(),
                        "plugin_session_id": self._plugin_session_id,
                        "plugin_match_seq": self._match_seq,
                        "settlement_value": push_val,
                        "winner_cost": st_pre.winner_cost if st_pre.winner_cost > 0 else None,
                        "my_net_delta": st_pre.net_delta,
                        "my_won": st_pre.won,
                        "dividend_triggered": st_pre.dividend_triggered,
                        "settlement_stable": counter_stable,
                    },
                    screen_rgb=self.last_screenshot,
                    force=True,
                )
                self._settlement_frame_pushed_once = True
            target_wait_cap = self._settlement_dwell_sec if need_min_dwell else max_dwell
            rem_dwell = min(0.45, max(0.15, target_wait_cap - elapsed_dwell))
            if need_min_dwell:
                self._log_sync(
                    f"结算页满帧停留等待中（{elapsed_dwell:.1f}s / {self._settlement_dwell_sec:.1f}s）"
                )
                wait_status = f"等待结算盘面展开满帧({elapsed_dwell:.1f}s/{self._settlement_dwell_sec:.1f}s)"
            else:
                self._log_sync(
                    f"结算页盲盒价值滚动稳定等待中（当前={st_pre.actual_value if st_pre else 0:,}，"
                    f"稳定命中={self._settlement_stable_val_hits}/2，{elapsed_dwell:.1f}s / {max_dwell:.1f}s）"
                )
                wait_status = f"等待盲盒价值滚动稳定({elapsed_dwell:.1f}s/{max_dwell:.1f}s)"
            return self.round_wait(
                status=wait_status,
                wait=rem_dwell,
            )

        match_id = self._current_match_id()
        if not self.settlement_recorded_for_match and match_id not in self._match_ledger:
            # 若上一局未能经过大厅对账，先将其幂等落盘避免丢局
            if self._pending_reconcile_match_id and self._pending_reconcile_match_id != match_id:
                prev_entry = self._match_ledger.get(self._pending_reconcile_match_id)
                if prev_entry is not None and not prev_entry.get("stats_written"):
                    self._finalize_and_flush_match_entry(prev_entry, allow_interval_notify=True)
                self._pending_reconcile_match_id = None

            st = obs.settlement
            self._match_dirty = True
            self.settlement_recorded_for_match = True
            if st is not None:
                # 若本帧瞬时丢数，回补停留期间曾稳定观测到的合理实值与花费
                eff_st_actual = (
                    int(st.actual_value)
                    if is_plausible_settlement_value(st.actual_value, arena)
                    else (
                        self._settlement_best_actual_val
                        if is_plausible_settlement_value(self._settlement_best_actual_val, arena)
                        else int(st.actual_value)
                    )
                )
                eff_st_cost = int(st.winner_cost) if int(st.winner_cost) > 0 else self._settlement_best_winner_cost
                st_seed = replace(st, actual_value=eff_st_actual, winner_cost=eff_st_cost)
                auth = self._resolve_authoritative_settlement_fields(st_seed)
                eff_actual = int(auth["actual_value"])
                eff_cost = int(auth["winner_cost"])
                eff_won = bool(auth["won"])
                eff_delta = int(auth["net_delta"])
                # 3C.5 精确整数分红再核验：D = max(0, winner_cost - actual_value) // 4
                exact_div = compute_exact_dividend(eff_actual, eff_cost)
                eff_dividend = bool((not eff_won) and (bool(auth["dividend_triggered"]) or exact_div > 0))
                entry: dict[str, Any] = {
                    "match_id": match_id,
                    "plugin_session_id": self._plugin_session_id,
                    "plugin_match_seq": self._match_seq,
                    "strategy": self.config.strategy,
                    "arena": arena,
                    "won": eff_won,
                    "dividend_triggered": eff_dividend,
                    "actual_value": eff_actual,
                    "winner_cost": eff_cost,
                    "net_delta": eff_delta,
                    "reconciled": False,
                    "stats_written": False,
                    "notified": False,
                }
                self._match_ledger[match_id] = entry
                self._sync_session_stats_from_ledger()
                self._pending_reconcile_match_id = match_id
                self._pending_lobby_pnl_index = len(self._session_match_deltas) - 1
                self._pending_lobby_pnl_delta = eff_delta
                st_eff = SettlementSnapshot(
                    won=eff_won,
                    dividend_triggered=eff_dividend,
                    actual_value=eff_actual,
                    winner_cost=eff_cost,
                    net_delta=eff_delta,
                )

                self._log_sync(
                    f"第 {self.completed_matches} 局结算({match_id}) | 获拍={st_eff.won} | "
                    f"分红={st_eff.dividend_triggered} | 真值={st_eff.actual_value:,} | "
                    f"暂定盈亏={st_eff.net_delta:+,}",
                    force=True,
                )
                # 两阶段记账：有开局大厅余额基准时延后至大厅真实余额差核销后再写 stats/发战报；
                # 中途接管无大厅基准余额时直接落盘
                if self._match_lobby_balance_before is None or self._match_lobby_balance_before <= 0:
                    self._finalize_and_flush_match_entry(entry, allow_interval_notify=True)
                if self.config.enable_predictor_bridge and is_plausible_settlement_value(st_eff.actual_value, arena):
                    self._bridge.push_async(
                        {
                            "source": "onedragon_auction_afk",
                            "phase": "SETTLEMENT",
                            "round_num": 4,
                            "arena": arena,
                            "agent_id": self._effective_agent_id(),
                            "plugin_session_id": self._plugin_session_id,
                            "plugin_match_seq": self._match_seq,
                            "settlement_value": st_eff.actual_value,
                            "winner_cost": st_eff.winner_cost if st_eff.winner_cost > 0 else None,
                            "my_net_delta": st_eff.net_delta,
                            "my_won": st_eff.won,
                            "dividend_triggered": st_eff.dividend_triggered,
                            "settlement_stable": True,
                        },
                        screen_rgb=self.last_screenshot,
                        force=True,
                    )
                    self._settlement_frame_pushed_once = True
            else:
                self.completed_matches += 1

        self._click_ocr_or_area(
            ("下一步", "返回大厅", "确认"),
            fallback_area="结算-下一步按钮",
            reuse_ocr_map=self._last_ocr_map,
        )
        return self.round_wait(status="结算点击下一步", wait=1.5)

    # ------------------------------------------------------------------
    # 节点 11：战利品选物（选择物品放入研究站仓库 -> 点击「下一步」转硬币）
    # ------------------------------------------------------------------
    @node_from(from_name="检测当前画面", status="去战利品选物")
    @node_from(from_name="大厅选场匹配", status="去战利品选物")
    @node_from(from_name="终局跟拍决策", status="去战利品选物")
    @node_from(from_name="结算归档返回", status="去战利品选物")
    @operation_node(name="战利品选物", node_max_retry_times=30)
    def reward_select_next(self) -> OperationRoundResult:
        obs = self._observe_frame()
        if obs.phase == "LOBBY":
            if self._check_target_reached():
                return self.round_success(status="达到目标局数")
            return self.round_success(status="返回大厅")
        if obs.phase not in ("REWARD_SELECT", "REWARD_CONFIRM_MODAL", "COIN_REWARD_POPUP"):
            if self._check_target_reached():
                return self.round_success(status="达到目标局数")
            return self.round_success(status="回到检测")

        inst = plan_next_instruction(
            obs=obs,
            strategy=self.config.strategy,
            arena_key=self.config.effective_arena,
            base_cap=self.config.base_bid_cap,
            preferred_agent=self.config.preferred_agent,
            enable_asset_guard=self.config.enable_asset_guard,
            enable_ref_floor_boost=self.config.enable_ref_floor_boost,
            match_wait_seconds=5.0,
        )
        self._log_sync(f"[指令] {inst.reason}", force=True)

        if inst.command == CommandType.CONFIRM_COIN_REWARD:
            self._click_ocr_or_area(
                ("确认", "确定"),
                fallback_area="硬币结算-确认按钮",
                reuse_ocr_map=self._last_ocr_map,
                rect_1080=(790, 680, 1140, 790),
                press_time=0.20,
            )
            return self.round_wait(status="确认领取竞拍硬币", wait=1.2)

        if inst.command == CommandType.CONFIRM_REWARD_MODAL:
            self._click_ocr_or_area(
                ("确认", "确定"),
                reuse_ocr_map=self._last_ocr_map,
                press_time=0.20,
            )
            return self.round_wait(status="确认转化竞拍硬币", wait=1.2)

        # 精确限定在「下一步」按钮区域 [950, 770, 1280, 890]，避免误点左侧「前往仓库」
        self._click_ocr_or_area(
            ("下一步",),
            fallback_area="选物-下一步按钮",
            reuse_ocr_map=self._last_ocr_map,
            rect_1080=(950, 770, 1280, 890),
        )
        return self.round_wait(status="战利品选物点击下一步", wait=1.4)

    # ------------------------------------------------------------------
    # 节点 12：任务完成（触发运行完成通知）
    # ------------------------------------------------------------------
    @node_from(from_name="检测当前画面", status="达到目标局数")
    @node_from(from_name="大厅选场匹配", status="达到目标局数")
    @node_from(from_name="结算归档返回", status="达到目标局数")
    @node_from(from_name="战利品选物", status="达到目标局数")
    @node_notify(when=NotifyTiming.CURRENT_DONE, detail=True)
    @operation_node(name="任务完成")
    def finish_all(self) -> OperationRoundResult:
        if self._match_ledger:
            last_entry = list(self._match_ledger.values())[-1]
            if not is_plausible_settlement_value(
                int(last_entry.get("actual_value") or 0),
                self.config.effective_arena,
            ):
                self._backfill_ledger_entry_from_predictor(last_entry)
                self._sync_session_stats_from_ledger()
        self._flush_pending_match_entries(allow_interval_notify=False)
        last_settlement = self._latest_ledger_settlement_snapshot()
        self._push_profit_notify(trigger="finish", last_settlement=last_settlement)
        summary = self._format_compact_profit_summary()
        self._log_sync(f"已完成目标 {self.completed_matches} 局任务，自动结束 | {summary}", force=True)
        return self.round_success(status=summary)
