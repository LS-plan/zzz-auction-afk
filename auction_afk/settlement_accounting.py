"""拍卖大亨挂机助手：结算权威回填、两阶段幂等记账、大厅余额差校准与战报推送模块。

从 `app.py` 渐进式抽离，保留全部原方法签名与 re-export，支持独立单测。
"""

from __future__ import annotations

from typing import Any

from .const import ARENA_BID_STEPS, get_arena_bid_step
from .state_parser import (
    ARENA_DISPLAY_NAMES,
    SettlementSnapshot,
    compute_exact_dividend,
    is_plausible_settlement_value,
)

STRATEGY_DISPLAY_NAMES: dict[str, str] = {
    "predictor_smart_play": "预测器智能联动",
    "public_snipe_20w": "大众场跟拍收手",
    "pure_afk_dividend": "纯挂机吃分红",
    "smart_floor_arbitrage": "智能保底捡漏",
    "nicole_pressure_310w": "富豪场妮可压分",
}

# 结算页满帧展开最短停留时间（秒），避免未展开完就点下一步导致丢帧或动画期误读
SETTLEMENT_FULL_BOARD_DWELL_SEC: float = 2.0
# 结算页盲盒价值滚动计数器等待稳态上限（秒）：富豪场 800w+ 滚动动画超过 5.5s，放宽至 10.0s
SETTLEMENT_MAX_DWELL_SEC: float = 10.0
# 滚动计数器提前结束等待所需的最少连续完全一致读数帧数
SETTLEMENT_STABLE_CONSECUTIVE_HITS: int = 3


def evaluate_winner_pnl_label(
    *,
    won: bool,
    winner_pnl: int,
    arena: str = "tycoon",
) -> str:
    """按场次比例缩放阈值，输出获拍者盈亏的定性评价标签（富豪场基准：+50w/-30w/-100w/+150w）。"""
    scale = float(get_arena_bid_step(arena)) / float(ARENA_BID_STEPS["tycoon"])
    pnl = int(winner_pnl)
    if won:
        big_win = round(500_000 * scale)
        big_loss = -round(300_000 * scale)
        if pnl >= big_win:
            return "漂亮拿下（大赚）"
        if pnl > 0:
            return "稳健成交"
        if pnl <= big_loss:
            return "买贵亏多了（需复盘高估）"
        return "小幅买贵"

    opp_big_loss = -round(1_000_000 * scale)
    opp_big_win = round(1_500_000 * scale)
    if pnl <= opp_big_loss:
        return "避坑成功（对手接盘大亏）"
    if pnl < 0:
        return "成功止损"
    if pnl >= opp_big_win:
        return "踏空可惜（让对手大赚）"
    return "正常让拍"


def _compute_strict_dividend(
    *,
    won: bool,
    actual_value: int,
    winner_cost: int,
    value_verified: bool,
    arena: str,
    net_delta: int,
    pred_dividend: bool | None = None,
) -> bool:
    """严格判定败方分红：仅在未获拍且实际获得 >0 分红（或已校验真值满足 exact_div > 0）时返回 True。

    未校验/未稳定的滚动中段读数严禁传入 compute_exact_dividend。
    """
    if won:
        return False
    if (
        value_verified
        and is_plausible_settlement_value(actual_value, arena)
        and int(winner_cost) > 0
    ):
        return compute_exact_dividend(int(actual_value), int(winner_cost)) > 0
    if pred_dividend is True:
        return True
    return int(net_delta) > 0


def _resolve_logger(logger: Any = None) -> Any:
    if logger is not None:
        return logger
    from one_dragon.utils.log_utils import log

    return log


def format_wan(value: int, *, signed: bool = False) -> str:
    """将金额格式化为易读中文万位表示（如 269.7万 / +32.5万 / -15.3万）。"""
    sign = ("+" if value >= 0 else "-") if signed else ("-" if value < 0 else "")
    abs_val = abs(int(value))
    if abs_val >= 10_000:
        return f"{sign}{abs_val / 10_000.0:.1f}万"
    return f"{sign}{abs_val:,}"


def format_millions(value: int, *, signed: bool = False) -> str:
    """将持币余额格式化为 M/万 缩写（如 4.45M / +1.18M）。"""
    sign = ("+" if value >= 0 else "-") if signed else ("-" if value < 0 else "")
    abs_val = abs(int(value))
    if abs_val >= 1_000_000:
        return f"{sign}{abs_val / 1_000_000.0:.2f}M"
    return format_wan(value, signed=signed)


def format_profit_report(
    app: Any,
    *,
    last_settlement: SettlementSnapshot | None = None,
    strategy_display_names: dict[str, str] | None = None,
) -> str:
    """生成清晰可读的中文收益战报正文。"""
    names_map = strategy_display_names or STRATEGY_DISPLAY_NAMES
    arena_cn = ARENA_DISPLAY_NAMES.get(app.config.effective_arena, app.config.effective_arena)
    strategy_cn = names_map.get(app.config.strategy, app.config.strategy)
    lines = [
        f"【千王之王 · 收益战报】{arena_cn} · {strategy_cn}",
        (
            f"已完成：{app.completed_matches} 局"
            f"（获拍 {app.session_won_matches} 局 / 分红 {app.session_dividend_matches} 局）"
        ),
    ]
    if last_settlement is not None:
        arena = app.config.effective_arena
        val_verified = bool(getattr(last_settlement, "value_verified", True)) and is_plausible_settlement_value(
            last_settlement.actual_value,
            arena,
        )
        val_str = format_wan(last_settlement.actual_value) if val_verified else "待核对"
        match_line = (
            f"本局实值：{val_str} | "
            f"本局盈亏：{format_wan(last_settlement.net_delta, signed=True)}"
        )
        if last_settlement.won and last_settlement.winner_cost > 0:
            match_line += f" | 获拍花费：{format_wan(last_settlement.winner_cost)}"
        elif last_settlement.dividend_triggered:
            match_line += "（分红）"
        lines.append(match_line)

        winner_label = "我方" if last_settlement.won else "对手"
        if val_verified and last_settlement.winner_cost > 0:
            winner_pnl = int(last_settlement.actual_value) - int(last_settlement.winner_cost)
            eval_label = evaluate_winner_pnl_label(
                won=last_settlement.won,
                winner_pnl=winner_pnl,
                arena=arena,
            )
            lines.append(
                f"获拍者：{winner_label} | "
                f"花费：{format_wan(last_settlement.winner_cost)} | "
                f"获拍者盈亏：{format_wan(winner_pnl, signed=True)} | "
                f"评价：{eval_label}"
            )
        else:
            cost_str = (
                format_wan(last_settlement.winner_cost)
                if last_settlement.winner_cost > 0
                else "待核对"
            )
            lines.append(
                f"获拍者：{winner_label} | 花费：{cost_str} | 获拍者盈亏：待核对 | 评价：待核对"
            )
    lines.append(
        f"累计净盈亏：{format_wan(app.session_net_delta, signed=True)}"
        f"（最高 {format_wan(app.session_best_delta, signed=True)} / "
        f"最低 {format_wan(app.session_worst_delta, signed=True)}）"
    )
    if app.session_start_coins is not None and app.session_latest_coins is not None:
        coin_diff = app.session_latest_coins - app.session_start_coins
        lines.append(
            f"持有硬币：{format_millions(app.session_start_coins)} → "
            f"{format_millions(app.session_latest_coins)}"
            f"（净变动 {format_millions(coin_diff, signed=True)}）"
        )
    elif app.session_latest_coins is not None:
        lines.append(f"持有硬币：{format_millions(app.session_latest_coins)}")
    return "\n".join(lines)


def format_compact_profit_summary(app: Any) -> str:
    """生成紧凑单行收益摘要（拼入 finish_all 状态文本，供 @node_notify detail 携带）。"""
    parts = [
        f"已完成 {app.completed_matches} 局",
        f"获拍 {app.session_won_matches} / 分红 {app.session_dividend_matches}",
        f"净盈亏 {format_wan(app.session_net_delta, signed=True)}",
    ]
    if app.session_start_coins is not None and app.session_latest_coins is not None:
        coin_diff = app.session_latest_coins - app.session_start_coins
        parts.append(
            f"硬币 {format_millions(app.session_start_coins)}→"
            f"{format_millions(app.session_latest_coins)}"
            f"({format_millions(coin_diff, signed=True)})"
        )
    return " | ".join(parts)


def push_profit_notify(
    app: Any,
    *,
    trigger: str,
    last_settlement: SettlementSnapshot | None = None,
    logger: Any = None,
) -> bool:
    """通过 OneDragon 原生 push_service 推送会期收益战报；关闭或不可用时静默跳过。"""
    interval = int(getattr(app.config, "profit_notify_interval", 5))
    if interval < 0:
        return False
    if trigger == "finish":
        if bool(getattr(app, "_finish_notify_sent", False)):
            return False
    elif trigger == "interval":
        # 达到目标局数时由 finish_all 统一发送唯一一份完整终局战报，避免末尾连发两条冲突推送
        if app._check_target_reached():
            return False
        if interval <= 0 or app.completed_matches <= 0 or (app.completed_matches % interval) != 0:
            return False
        sent_intervals = getattr(app, "_notified_interval_counts", None)
        if isinstance(sent_intervals, set) and int(app.completed_matches) in sent_intervals:
            return False

    notify_config = getattr(app.ctx, "notify_config", None)
    if not bool(getattr(notify_config, "enable_notify", False)):
        return False

    push_service = getattr(app.ctx, "push_service", None)
    if push_service is None or not callable(getattr(push_service, "push_async", None)):
        return False

    push_cfg = getattr(push_service, "push_config", None)
    send_img = bool(getattr(push_cfg, "send_image", False))
    title = str(getattr(notify_config, "title", None) or "千王之王 · 收益战报")
    content = app._format_profit_report(last_settlement=last_settlement)

    try:
        push_service.push_async(
            title=title,
            content=content,
            image=app.last_screenshot if send_img else None,
        )
        if trigger == "finish":
            app._finish_notify_sent = True
        elif trigger == "interval":
            sent_intervals = getattr(app, "_notified_interval_counts", None)
            if isinstance(sent_intervals, set):
                sent_intervals.add(int(app.completed_matches))
        return True
    except Exception as exc:
        _resolve_logger(logger).warning(f"[拍卖挂机][通知] 推送收益战报失败（已忽略）: {exc}")
        return False


def settlement_info_matches_current_match(
    app: Any,
    st_info: dict[str, Any] | None,
    *,
    target_match_seq: int | None = None,
) -> bool:
    """严格校验预测器结算信息归属目标局（3C：严禁接受 seq == 0 或跨 session/跨局记录）。"""
    expected_seq = app._match_seq if target_match_seq is None else int(target_match_seq)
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
    return not (remote_sid and remote_sid != app._plugin_session_id)


def is_predictor_settlement_locked(app: Any) -> bool:
    """判断本地预测器是否已严格验证当前局结算（3C：拒绝 seq==0 与 hold_ms==0 快捷放行）。"""
    if not app.config.enable_predictor_bridge or not app._bridge.is_online:
        return False
    st_info = app._bridge.last_settlement_info
    if not app._settlement_info_matches_current_match(st_info):
        return False
    assert isinstance(st_info, dict)
    return str(st_info.get("verify_state") or "") == "verified" or bool(st_info.get("reconciled_exact"))


def resolve_authoritative_settlement_fields(
    app: Any,
    st: SettlementSnapshot,
    *,
    target_match_seq: int | None = None,
) -> dict[str, Any]:
    """结合当前局严格绑定的预测器结算记录与 /api/telemetry/summary，回填权威真值/花费/胜负/盈亏。"""
    arena = app.config.effective_arena
    out_actual = int(st.actual_value)
    out_cost = int(st.winner_cost)
    out_won = bool(st.won)
    out_delta = int(st.net_delta)
    out_value_verified = bool(getattr(st, "value_verified", True)) and is_plausible_settlement_value(
        out_actual,
        arena,
    )

    if not (app.config.enable_predictor_bridge and app._bridge.is_online):
        out_dividend = _compute_strict_dividend(
            won=out_won,
            actual_value=out_actual,
            winner_cost=out_cost,
            value_verified=out_value_verified,
            arena=arena,
            net_delta=out_delta,
        )
        return {
            "actual_value": out_actual,
            "winner_cost": out_cost,
            "won": out_won,
            "dividend_triggered": out_dividend,
            "net_delta": out_delta,
            "value_verified": out_value_verified,
            "pred_dividend": None,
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
            if isinstance(v, int | float) and not isinstance(v, bool):
                return round(v)
        return None

    def _ingest_source(src: dict[str, Any], *, summary_top: dict[str, Any] | None = None) -> None:
        nonlocal predictor_matched, pred_actual, pred_cost, pred_won, pred_dividend, pred_profit
        predictor_matched = True
        cand_actual = _extract_int(src, ("settled_total", "actual_total", "actual_value", "truth_value"))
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

    st_info = app._bridge.last_settlement_info
    if app._settlement_info_matches_current_match(st_info, target_match_seq=target_match_seq):
        assert isinstance(st_info, dict)
        _ingest_source(st_info)

    if pred_actual is None or pred_cost is None or pred_profit is None:
        summary = app._bridge.fetch_telemetry_summary(timeout_sec=0.5)
        if isinstance(summary, dict):
            expected_seq = app._match_seq if target_match_seq is None else int(target_match_seq)
            candidates: list[dict[str, Any]] = []
            for map_key in ("settlements_by_seq", "by_match_seq", "matches_by_seq"):
                seq_map = summary.get(map_key)
                if isinstance(seq_map, dict) and expected_seq > 0:
                    hit = seq_map.get(str(expected_seq)) or seq_map.get(expected_seq)
                    if isinstance(hit, dict):
                        candidates.append(hit)
            for list_key in ("recent_matches", "matches", "recent_settlements"):
                seq_list = summary.get(list_key)
                if isinstance(seq_list, list):
                    for item in seq_list:
                        if isinstance(item, dict):
                            candidates.append(item)
            for sub_key in ("last_match", "last_match_summary"):
                sub = summary.get(sub_key)
                if isinstance(sub, dict):
                    candidates.append(sub)
            if not candidates:
                candidates.append(summary)
            for cand_src in candidates:
                if app._settlement_info_matches_current_match(
                    cand_src,
                    target_match_seq=target_match_seq,
                ):
                    _ingest_source(cand_src, summary_top=summary)
                    break

    if pred_actual is not None and is_plausible_settlement_value(pred_actual, arena):
        out_actual = pred_actual
        out_value_verified = True
    if pred_cost is not None and pred_cost > 0:
        out_cost = pred_cost
    if pred_won is not None:
        out_won = pred_won
    if pred_profit is not None:
        out_delta = pred_profit
    out_dividend = _compute_strict_dividend(
        won=out_won,
        actual_value=out_actual,
        winner_cost=out_cost,
        value_verified=out_value_verified,
        arena=arena,
        net_delta=out_delta,
        pred_dividend=pred_dividend,
    )
    return {
        "actual_value": out_actual,
        "winner_cost": out_cost,
        "won": out_won,
        "dividend_triggered": out_dividend,
        "net_delta": out_delta,
        "value_verified": out_value_verified,
        "pred_dividend": pred_dividend,
        "predictor_matched": predictor_matched,
    }


def sync_session_stats_from_ledger(app: Any) -> None:
    """按幂等对局账本确定性重算全部会期统计，杜绝重复计数或漂移。"""
    entries = list(app._match_ledger.values())
    app.completed_matches = len(entries)
    app.session_won_matches = sum(1 for e in entries if e["won"])
    app.session_dividend_matches = sum(1 for e in entries if e["dividend_triggered"])
    app._session_match_deltas = [int(e["net_delta"]) for e in entries]
    if app._session_match_deltas:
        app.session_net_delta = sum(app._session_match_deltas)
        app.session_best_delta = max(app._session_match_deltas)
        app.session_worst_delta = min(app._session_match_deltas)
        app._session_delta_recorded = True
    else:
        app.session_net_delta = 0
        app.session_best_delta = 0
        app.session_worst_delta = 0
        app._session_delta_recorded = False


def finalize_and_flush_match_entry(
    app: Any,
    entry: dict[str, Any],
    *,
    allow_interval_notify: bool = True,
) -> None:
    """两阶段记账 Phase 2：对指定 match_id 幂等写入 stats_writer 并发送至多一次周期通知。"""
    if app.stats_writer is not None and not entry.get("stats_written"):
        app.stats_writer(
            str(entry["strategy"]),
            str(entry["arena"]),
            bool(entry["won"]),
            bool(entry["dividend_triggered"]),
            int(entry["net_delta"]),
        )
        entry["stats_written"] = True
    if allow_interval_notify and not entry.get("notified"):
        if app._check_target_reached():
            return
        entry["notified"] = True
        interval = int(getattr(app.config, "profit_notify_interval", 5))
        if interval > 0 and app.completed_matches > 0 and app.completed_matches % interval == 0:
            st_final = SettlementSnapshot(
                won=bool(entry["won"]),
                dividend_triggered=bool(entry["dividend_triggered"]),
                actual_value=int(entry["actual_value"]),
                winner_cost=int(entry["winner_cost"]),
                net_delta=int(entry["net_delta"]),
                value_verified=bool(entry.get("value_verified", True)),
            )
            app._push_profit_notify(trigger="interval", last_settlement=st_final)


def latest_ledger_settlement_snapshot(app: Any) -> SettlementSnapshot | None:
    """从幂等对局账本提取最后一局的已对账快照，供 finish_all 战报附带本局实值与盈亏。"""
    if not app._match_ledger:
        return None
    entry = list(app._match_ledger.values())[-1]
    return SettlementSnapshot(
        won=bool(entry["won"]),
        dividend_triggered=bool(entry["dividend_triggered"]),
        actual_value=int(entry["actual_value"]),
        winner_cost=int(entry["winner_cost"]),
        net_delta=int(entry["net_delta"]),
        value_verified=bool(entry.get("value_verified", True)),
    )


def backfill_ledger_entry_from_predictor(app: Any, entry: dict[str, Any]) -> None:
    """在不破坏权威余额差 net_delta 的前提下，回填预测器归档完成的 settled_total / winner_cost / won。"""
    if not (app.config.enable_predictor_bridge and app._bridge.is_online):
        return
    cur_st = SettlementSnapshot(
        won=bool(entry["won"]),
        dividend_triggered=bool(entry["dividend_triggered"]),
        actual_value=int(entry["actual_value"]),
        winner_cost=int(entry["winner_cost"]),
        net_delta=int(entry["net_delta"]),
        value_verified=bool(entry.get("value_verified", True)),
    )
    auth = app._resolve_authoritative_settlement_fields(
        cur_st,
        target_match_seq=int(entry.get("plugin_match_seq") or 0),
    )
    if not auth.get("predictor_matched"):
        return
    arena = app.config.effective_arena
    cand_actual = int(auth["actual_value"])
    if bool(auth.get("value_verified", False)) and is_plausible_settlement_value(cand_actual, arena):
        entry["actual_value"] = cand_actual
        entry["value_verified"] = True
    cand_cost = int(auth["winner_cost"])
    if cand_cost > 0:
        entry["winner_cost"] = cand_cost
    entry["won"] = bool(auth["won"])
    if auth.get("pred_dividend") is not None:
        entry["pred_dividend"] = auth["pred_dividend"]
    entry["dividend_triggered"] = _compute_strict_dividend(
        won=bool(entry["won"]),
        actual_value=int(entry["actual_value"]),
        winner_cost=int(entry["winner_cost"]),
        value_verified=bool(entry.get("value_verified", True)),
        arena=arena,
        net_delta=int(entry["net_delta"]),
        pred_dividend=entry.get("pred_dividend"),
    )


def flush_pending_match_entries(app: Any, *, allow_interval_notify: bool = False) -> None:
    """退出任务或跨局前将未落盘的待对账局幂等刷入 stats_writer，避免数据丢失。"""
    for entry in app._match_ledger.values():
        if not entry.get("stats_written"):
            app._finalize_and_flush_match_entry(entry, allow_interval_notify=allow_interval_notify)


def reconcile_lobby_balance_pnl(
    app: Any,
    lobby_balance_after: int,
    *,
    logger: Any = None,
) -> None:
    """两阶段记账 Phase 2：回到大厅读到稳定余额后，以真实余额差 (after - before) 校准上一局 PnL 与分红，再幂等落盘统计与通知。"""
    if lobby_balance_after <= 0:
        return
    log_obj = _resolve_logger(logger)
    pending_id = app._pending_reconcile_match_id
    entry = app._match_ledger.get(pending_id) if pending_id else None
    if (
        entry is not None
        and not entry.get("reconciled")
        and app._match_lobby_balance_before is not None
        and app._match_lobby_balance_before > 0
    ):
        real_delta = int(lobby_balance_after) - int(app._match_lobby_balance_before)
        old_delta = int(entry["net_delta"])
        app._backfill_ledger_entry_from_predictor(entry)
        entry["net_delta"] = real_delta
        entry["dividend_triggered"] = _compute_strict_dividend(
            won=bool(entry["won"]),
            actual_value=int(entry["actual_value"]),
            winner_cost=int(entry["winner_cost"]),
            value_verified=bool(entry.get("value_verified", True)),
            arena=app.config.effective_arena,
            net_delta=real_delta,
            pred_dividend=entry.get("pred_dividend"),
        )
        entry["reconciled"] = True
        app._sync_session_stats_from_ledger()
        if real_delta != old_delta:
            log_obj.info(
                f"[拍卖挂机][战报校准] 大厅真实余额差校准本局盈亏({pending_id}): {old_delta:+,} -> {real_delta:+,} "
                f"({app._match_lobby_balance_before:,} -> {lobby_balance_after:,})"
            )
        app._finalize_and_flush_match_entry(entry, allow_interval_notify=True)
        app._pending_reconcile_match_id = None
        app._pending_lobby_pnl_index = None
        app._pending_lobby_pnl_delta = None
    elif (
        app._pending_lobby_pnl_index is not None
        and app._match_lobby_balance_before is not None
        and app._match_lobby_balance_before > 0
    ):
        real_delta = int(lobby_balance_after) - int(app._match_lobby_balance_before)
        idx = app._pending_lobby_pnl_index
        old_delta = (
            app._session_match_deltas[idx]
            if 0 <= idx < len(app._session_match_deltas)
            else int(app._pending_lobby_pnl_delta or 0)
        )
        if 0 <= idx < len(app._session_match_deltas):
            app._session_match_deltas[idx] = real_delta
        else:
            app._session_match_deltas.append(real_delta)
        app.session_net_delta = sum(app._session_match_deltas)
        app.session_best_delta = max(app._session_match_deltas)
        app.session_worst_delta = min(app._session_match_deltas)
        app._session_delta_recorded = True
        if real_delta != old_delta:
            log_obj.info(
                f"[拍卖挂机][战报校准] 大厅真实余额差校准本局盈亏: {old_delta:+,} -> {real_delta:+,} "
                f"({app._match_lobby_balance_before:,} -> {lobby_balance_after:,})"
            )
        app._pending_lobby_pnl_index = None
        app._pending_lobby_pnl_delta = None
    app._match_lobby_balance_before = int(lobby_balance_after)
