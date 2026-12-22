"""拍卖大亨挂机助手：导航入口、局内弹窗兜底、顶号/断线与房间异常弹窗安全恢复模块。

从 `app.py` 渐进式抽离，保持 OneDragon 节点名与状态图零变更，并支持独立单测。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .const import ROOM_ERROR_MODAL_BTN_RECT_1080
from .state_parser import FrameObservation
from .vision_scanner import REF_H, REF_W

ROOM_ERROR_MAX_RETRIES: int = 3


def _resolve_logger(logger: Any = None) -> Any:
    if logger is not None:
        return logger
    from one_dragon.utils.log_utils import log

    return log


def _resolve_point_cls() -> Any:
    from one_dragon.base.geometry.point import Point

    return Point


def _resolve_click_fn(click_fn: Callable[..., bool] | None = None) -> Callable[..., bool]:
    if click_fn is not None:
        return click_fn
    from .input_helper import smart_click_point

    return smart_click_point


def _resolve_tap_key_fn(tap_key_fn: Callable[..., bool] | None = None) -> Callable[..., bool]:
    if tap_key_fn is not None:
        return tap_key_fn
    from .input_helper import smart_tap_key

    return smart_tap_key


def handle_in_match_overlay(
    app: Any,
    obs: FrameObservation,
    *,
    click_fn: Callable[..., bool] | None = None,
) -> Any | None:
    """统一处理局内弹窗/误点头像玩家详情/提前抢拍横幅，保持在局内绝不误退。"""
    if obs.phase == "TRANSITION":
        app.unknown_streak = 0
        app._log_sync(f"[局内过渡] 第{obs.round_num or '?'}回合三段式横幅过渡中，原地静默等待")
        return app.round_wait(status="回合横幅过渡等待", wait=0.4)

    if obs.phase == "IN_MATCH_CONFIRM_POPUP":
        app.unknown_streak = 0
        app._log_sync("[局内弹窗] 检测到「当前已是最高出价/已达出价上限」弹窗，点击「确定」关闭", force=True)
        app._click_ocr_or_area(
            ("确定", "确认"),
            reuse_ocr_map=app._last_ocr_map,
            press_time=0.20,
        )
        return app.round_wait(status="已关闭局内提示弹窗", wait=0.8)

    if obs.phase == "PLAYER_DETAIL_POPUP":
        app.unknown_streak = 0
        app._log_sync("[局内弹窗] 检测到「玩家详情」弹窗，点击关闭/空白区域返回对局", force=True)
        closed = app._click_ocr_or_area(
            ("关闭",),
            reuse_ocr_map=app._last_ocr_map,
            press_time=0.20,
        )
        if not closed:
            # 右上角安全空白区域（远离左侧 1P~4P 头像与底部按钮）
            point_cls = _resolve_point_cls()
            _resolve_click_fn(click_fn)(
                app.ctx,
                point_cls(1780, 120),
                prefer_bg_virtual=app.config.enable_bg_virtual_click,
                press_time=0.18,
                target_label="safe_blank:close_player_detail",
            )
        return app.round_wait(status="已关闭玩家详情弹窗", wait=0.8)

    if obs.phase == "EARLY_RUSH_BANNER":
        app.unknown_streak = 0
        app.early_bid_triggered = True
        app._log_sync("[局内过渡] 检测到提前抢拍横幅（即将进入终拍），原地等待过渡完成", force=True)
        return app.round_wait(status="提前抢拍过渡等待终拍", wait=0.8)

    if obs.phase == "EARLY_RUSH_CONFIRM_MODAL":
        app.unknown_streak = 0
        app._log_sync("[指令] 提前竞拍二次确认弹窗：点击「确认」", force=True)
        ok = app._click_ocr_or_area(
            ("确认", "确定"),
            reuse_ocr_map=app._last_ocr_map,
            press_time=0.20,
        )
        if ok:
            app.early_bid_triggered = True
        return app.round_wait(status="已确认提前竞拍", wait=1.0)

    return None


def find_kicked_return_button(app: Any, ocr_map: dict[str, Any]) -> tuple[str, Any] | None:
    """从顶号/断线弹窗 OCR 框中安全定位「返回」/「确认」按钮，避开左上角导航返回键与正文长句。"""
    if not ocr_map:
        return None
    img = app.last_screenshot
    h, w = (img.shape[:2] if img is not None and img.size > 0 else (REF_H, REF_W))
    sx, sy = REF_W / float(w), REF_H / float(h)
    point_cls = _resolve_point_cls()

    exact_targets = ("返回", "返回登录", "确认", "确定")
    sub_targets = ("返回", "确认", "确定")

    for exact_only, targets in ((True, exact_targets), (False, sub_targets)):
        for kw in targets:
            for text, mrl in ocr_map.items():
                s = str(text).strip()
                if not s:
                    continue
                matched = (s == kw) if exact_only else (len(s) <= 6 and kw in s)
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
                    px, py = round(c.x * sx), round(c.y * sy)
                    # 避开左上角常规导航「返回」图标区域，防止误点无关返回键
                    if px < 260 and py < 150:
                        continue
                    label = "返回" if "返回" in s else ("确认" if "确认" in s else "确定")
                    return label, point_cls(px, py)
    return None


def handle_kicked_return_popup(
    app: Any,
    obs: FrameObservation,
    *,
    click_fn: Callable[..., bool] | None = None,
) -> Any | None:
    """安全处理双端顶号 / 断线 / 返回登录提示弹窗（保留既有行为不重写，局内锚点存在时绝不误触）。"""
    if obs.phase != "KICKED_RETURN_POPUP":
        return None
    if app._has_in_match_anchors(app._last_full_texts):
        return None
    found = app._find_kicked_return_button(app._last_ocr_map)
    if found is None:
        app._log_sync("检测到顶号/断线提示弹窗，但未定位到安全弹窗按钮，等待画面刷新")
        return app.round_wait(status="等待顶号/断线弹窗按钮就绪", wait=1.0)
    btn_label, pt = found
    clicked = _resolve_click_fn(click_fn)(
        app.ctx,
        pt,
        prefer_bg_virtual=app.config.enable_bg_virtual_click,
        press_time=0.20,
        target_label=f"ocr:kicked_return:{btn_label}",
    )
    if not clicked:
        return app.round_wait(status="顶号/断线弹窗按钮点击重试", wait=1.0)
    app.unknown_streak = 0
    app.in_match = False
    app._active_round = 0
    app.nav_non_world_streak = 0
    app.nav_esc_steps = 0
    app.saw_match_popup = False
    app.match_ready_clicked = False
    app.match_click_ts = 0.0
    app._log_sync(f"检测到顶号/断线提示弹窗，已自动点击「{btn_label}」", force=True)
    return app.round_wait(status=f"已自动点击顶号/断线弹窗「{btn_label}」", wait=1.5)


def find_room_error_popup_button(
    app: Any,
    ocr_map: dict[str, Any],
    *,
    modal_rect_1080: tuple[int, int, int, int] = ROOM_ERROR_MODAL_BTN_RECT_1080,
) -> tuple[str, Any] | None:
    """在中央弹窗安全区域内定位「返回/确定/确认」按钮，严格排除左上导航与右侧局内按钮（Issue #10）。"""
    if not ocr_map:
        return None
    img = app.last_screenshot
    h, w = (img.shape[:2] if img is not None and img.size > 0 else (REF_H, REF_W))
    sx, sy = REF_W / float(w), REF_H / float(h)
    x0, y0, x1, y1 = modal_rect_1080
    point_cls = _resolve_point_cls()

    exact_targets = ("返回", "返回大厅", "确定", "确认")
    sub_targets = ("返回", "确定", "确认")

    for exact_only, targets in ((True, exact_targets), (False, sub_targets)):
        for kw in targets:
            for text, mrl in ocr_map.items():
                s = str(text).strip()
                if not s:
                    continue
                matched = (s == kw) if exact_only else (len(s) <= 6 and kw in s)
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
                    px, py = round(c.x * sx), round(c.y * sy)
                    if not (x0 <= px <= x1 and y0 <= py <= y1):
                        continue
                    label = "返回" if "返回" in s else ("确定" if "确定" in s else "确认")
                    return label, point_cls(px, py)
    return None


def handle_room_error_popup(
    app: Any,
    obs: FrameObservation,
    *,
    click_fn: Callable[..., bool] | None = None,
    logger: Any = None,
) -> Any | None:
    """安全处理「房间出现问题 / 双端不一致」弹窗：限定弹窗区点击、清匹配态重排、超限停机提示（Issue #10）。"""
    if obs.phase != "ROOM_ERROR_POPUP":
        return None
    if app._has_in_match_anchors(app._last_full_texts):
        return None

    log_obj = _resolve_logger(logger)
    max_retries = max(1, int(getattr(app, "_room_error_max_retries", ROOM_ERROR_MAX_RETRIES)))
    cur_retries = int(getattr(app, "room_error_retry_count", 0))
    if cur_retries >= max_retries:
        msg = (
            f"检测到房间异常/双端不一致弹窗已连续触发 {cur_retries}/{max_retries} 次，"
            "为防止无限重排已停机保护，请检查游戏网络或手动重新进入房间"
        )
        log_obj.warning(f"[拍卖挂机][房间异常] {msg}")
        app._log_sync(msg, force=True)
        return app.round_fail(status=msg)

    found = app._find_room_error_popup_button(app._last_ocr_map)
    if found is None:
        app._log_sync("检测到房间异常/双端不一致弹窗，但未在弹窗安全区定位到「返回/确定/确认」，等待画面刷新")
        return app.round_wait(status="等待房间异常弹窗按钮就绪", wait=1.0)

    btn_label, pt = found
    clicked = _resolve_click_fn(click_fn)(
        app.ctx,
        pt,
        prefer_bg_virtual=app.config.enable_bg_virtual_click,
        press_time=0.20,
        target_label=f"ocr:room_error:{btn_label}",
    )
    if not clicked:
        return app.round_wait(status="房间异常弹窗按钮点击重试", wait=1.0)

    app.room_error_retry_count = cur_retries + 1
    app._reset_match_state()
    app.unknown_streak = 0
    app.nav_non_world_streak = 0
    app.nav_esc_steps = 0
    app.saw_match_popup = False
    app.match_ready_clicked = False
    app.match_click_ts = 0.0
    info_msg = (
        f"检测到房间异常/双端不一致弹窗，已点击弹窗区「{btn_label}」并清理匹配态重排"
        f"（第 {app.room_error_retry_count}/{max_retries} 次恢复）"
    )
    log_obj.warning(f"[拍卖挂机][房间异常] {info_msg}")
    app._log_sync(info_msg, force=True)
    return app.round_wait(status=f"已处理房间异常弹窗「{btn_label}」准备重排", wait=1.5)


def execute_enter_auction_lobby(
    app: Any,
    *,
    tap_key_fn: Callable[..., bool] | None = None,
    click_fn: Callable[..., bool] | None = None,
    back_to_world_cls: Any = None,
    logger: Any = None,
) -> Any:
    """执行进入拍卖大厅导航流程（F2 -> 作战 -> 周期征讨 -> 迷宫诡域前往 -> 拍卖大亨，含丽都城募误入退回）。"""
    log_obj = _resolve_logger(logger)
    tap_fn = _resolve_tap_key_fn(tap_key_fn)
    obs = app._observe_frame()
    room_err_res = handle_room_error_popup(app, obs, click_fn=click_fn, logger=log_obj)
    if room_err_res is not None:
        return room_err_res
    kicked_res = handle_kicked_return_popup(app, obs, click_fn=click_fn)
    if kicked_res is not None:
        return kicked_res
    if obs.phase == "LOBBY":
        app.nav_non_world_streak = 0
        app._log_sync("已进入拍卖大亨大厅", force=True)
        return app.round_success(status="已到达大厅", wait=0.6)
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
        app.nav_non_world_streak = 0
        app.nav_esc_steps = 0
        return app.round_success(status="回到检测")

    joined = " ".join(str(k) for k in app._last_ocr_map)

    if obs.phase == "MAZE_HUB":
        app.nav_non_world_streak = 0
        app._click_ocr_or_area(
            ("拍卖大亨",),
            fallback_area="迷宫诡域-拍卖大亨入口",
            reuse_ocr_map=app._last_ocr_map,
            rect_1080=(1260, 600, 1890, 830),
        )
        app._log_sync("迷宫诡域主界面：点击「拍卖大亨」入口", force=True)
        return app.round_wait(status="正在进入拍卖大亨大厅", wait=1.5)

    if obs.phase == "LIDU_CITY_FUND" or ("丽都城募" in joined and obs.phase != "QUICK_MANUAL"):
        app.nav_non_world_streak = 0
        app._lidu_misclick_count += 1
        log_obj.warning(
            f"[拍卖挂机][导航] 检测到误入「丽都城募」（第 {app._lidu_misclick_count} 次），"
            "立即按 ESC 退出并改用 F2 重试打开快捷手册"
        )
        tap_fn(
            app.ctx,
            "esc",
            prefer_bg_virtual=app.config.enable_bg_virtual_click,
        )
        return app.round_wait(status="退出丽都城募重试快捷手册", wait=1.0)

    if obs.phase == "QUICK_MANUAL":
        app.nav_non_world_streak = 0
        app._lidu_misclick_count = 0
        if "迷宫诡域" in joined or "暗狱求生" in joined:
            app._click_ocr_or_area(
                ("前往",),
                fallback_area="手册-迷宫诡域前往",
                reuse_ocr_map=app._last_ocr_map,
                rect_1080=(1250, 540, 1700, 730),
            )
            app._log_sync("快捷手册：点击「迷宫诡域：暗狱求生」右侧「前往」", force=True)
            return app.round_wait(status="正在进入迷宫诡域", wait=1.8)

        if "周期征讨" in joined:
            app._click_ocr_or_area(
                ("周期征讨",),
                fallback_area="手册-周期征讨页签",
                reuse_ocr_map=app._last_ocr_map,
            )
            app._log_sync("快捷手册·作战：点击左侧「周期征讨」", force=True)
            return app.round_wait(status="切换到周期征讨", wait=1.2)

        app._click_ocr_or_area(
            ("作战",),
            fallback_area="手册-作战页签",
            reuse_ocr_map=app._last_ocr_map,
        )
        app._log_sync("快捷手册：点击顶部「作战」页签", force=True)
        return app.round_wait(status="切换到作战页签", wait=1.2)

    if obs.phase == "ACTIVITY_HUB":
        app.nav_non_world_streak = 0
        if app._click_ocr_or_area(
            ("拍卖大亨", "迷宫诡域"),
            reuse_ocr_map=app._last_ocr_map,
        ):
            app._log_sync("活动页：点击「拍卖大亨 / 迷宫诡域」入口", force=True)
            return app.round_wait(status="进入目标活动页", wait=1.5)
        if app._click_ocr_or_area(
            ("前往参与", "开始游戏", "进入活动", "立即参与", "前往"),
            reuse_ocr_map=app._last_ocr_map,
        ):
            app._log_sync("活动页：点击「前往/进入」", force=True)
            return app.round_wait(status="正在进入活动", wait=1.5)
        return app.round_wait(status="等待活动页面加载", wait=1.2)

    current_screen = app.check_and_update_current_screen()
    if current_screen in ("大世界-普通", "大世界-勘域"):
        app.nav_non_world_streak = 0
        app.nav_esc_steps = 0
        goto_fn = getattr(app, "round_by_goto_screen", None)
        if app._lidu_misclick_count == 0 and callable(goto_fn):
            app._log_sync(
                f"检测到当前位于 {current_screen}，优先使用原生导航跳转「快捷手册-作战」",
                force=True,
            )
            goto_res = goto_fn(screen=app.last_screenshot, screen_name="快捷手册-作战")
            if goto_res is not None and (
                getattr(goto_res, "is_success", False) or getattr(goto_res, "is_wait", False)
            ):
                return app.round_wait(status="原生导航打开快捷手册", wait=1.2)
        app._log_sync(
            f"检测到当前位于 {current_screen}，按 F2 快捷键打开快捷手册（防误点丽都城募）",
            force=True,
        )
        tap_fn(
            app.ctx,
            "f2",
            prefer_bg_virtual=app.config.enable_bg_virtual_click,
        )
        return app.round_wait(status="已按F2打开快捷手册等待展开", wait=1.5)

    # 执行前校验画面：先尝试通用返回/关闭按钮，再逐步按 ESC 退回大世界，多步未回则走 BackToNormalWorld
    app.nav_non_world_streak += 1
    back_res = app.round_by_find_and_click_area(app.last_screenshot, "画面-通用", "返回")
    if back_res.is_success:
        app._log_sync(f"当前位于 {current_screen or '其他界面'}，点击返回按钮逐步退回大世界", force=True)
        return app.round_wait(status="点击返回退回大世界", wait=1.1)
    close_res = app.round_by_find_and_click_area(app.last_screenshot, "画面-通用", "关闭")
    if close_res.is_success:
        app._log_sync(f"当前位于 {current_screen or '其他界面'}，点击关闭按钮逐步退回大世界", force=True)
        return app.round_wait(status="点击关闭退回大世界", wait=1.1)

    if app.nav_esc_steps < 4:
        app.nav_esc_steps += 1
        app._log_sync(
            f"当前位于 {current_screen or '其他界面'}，执行第 {app.nav_esc_steps}/4 步 ESC 返回大世界",
            force=True,
        )
        tap_fn(
            app.ctx,
            "esc",
            prefer_bg_virtual=app.config.enable_bg_virtual_click,
        )
        return app.round_wait(status=f"已按ESC({app.nav_esc_steps}/4)等待回大世界", wait=1.2)

    app.nav_esc_steps = 0
    app.nav_non_world_streak = 0
    app._log_sync("连续 ESC 尚未回到大世界，调用原生 BackToNormalWorld 兜底返回大世界", force=True)
    if back_to_world_cls is None:
        from zzz_od.operation.back_to_normal_world import BackToNormalWorld

        back_to_world_cls = BackToNormalWorld
    op = back_to_world_cls(app.ctx, timeout_seconds=20)
    op.execute()
    return app.round_wait(status="已尝试返回大世界", wait=1.0)
