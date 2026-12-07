"""拍卖大亨挂机助手：高可靠前后台自适应输入控制器（附全量点击诊断日志）。

关键底层事实（绝区零 Unity 引擎）：
1. 前台模式（OneDragon 默认）：优先调用 OneDragon 标准 `ctx.controller.click(pos, press_time=0.1)`；
   若游戏暂未在前台且未启用虚拟后台模式，则先调用 `ctx.controller.active_window()` 激活后再点，
   彻底避免光标移动到按钮却未触发点击的问题。
2. OneDragon 原生后台模式（`ctx.controller.background_mode=True`）：直接交由 OneDragon 原生
   `_background_click` 执行，绝不在 `WM_LBUTTONUP` 后立刻把光标拉走（原 10ms 拉回会导致 Unity
   在下一帧处理抬起消息时判定鼠标已移出按钮而取消点击）。
3. 虚拟后台消息兜底（用户主动开启 `enable_bg_virtual_click` 时）：使用 `lparam=0`、按下 80ms、
   抬起后额外保留光标 80ms 再归位，确保 Unity 60fps 主循环完整捕获按下与抬起事件。
"""

from __future__ import annotations

import contextlib
import time
from typing import TYPE_CHECKING

from one_dragon.base.geometry.point import Point
from one_dragon.utils.log_utils import log

try:
    import win32api
    import win32con
    import win32gui

    _WIN32_AVAILABLE = True
except Exception:
    _WIN32_AVAILABLE = False

if TYPE_CHECKING:
    from zzz_od.context.zzz_context import ZContext

_VK_MAP: dict[str, int] = {
    "f2": 0x71,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "enter": 0x0D,
}

# OneDragon 后台模式使用虚拟手柄，键盘键名需先映射为 GamepadAction 动作名
# 注意：esc 不映射到 menu（大世界按 menu 会打开菜单），直接走 Win32 VK_ESCAPE 逐级返回
_OD_BG_GAMEPAD_ACTION_MAP: dict[str, str] = {
    "f2": "compendium",
}


def is_game_foreground(ctx: ZContext) -> bool:
    """判断游戏窗口当前是否处于系统前台。"""
    if not _WIN32_AVAILABLE:
        return True
    try:
        hwnd = ctx.controller.game_win.get_hwnd()
        if not hwnd:
            return False
        fg = win32gui.GetForegroundWindow()
        if fg == hwnd:
            return True
        # 兼容子窗口/父窗口归属同一游戏进程窗口
        return win32gui.GetAncestor(fg, win32con.GA_ROOT) == hwnd
    except Exception:
        return True


def _pre_hover_target(
    ctx: ZContext,
    game_pos: Point,
    *,
    send_wm_move: bool = False,
    settle_sec: float = 0.045,
) -> bool:
    """点击前先将光标移入目标按钮并悬停 ~3 帧，确保 Unity UGUI 先触发 PointerEnter 再按下。"""
    if not _WIN32_AVAILABLE:
        return False
    try:
        game_win = ctx.controller.game_win
        hwnd = game_win.get_hwnd()
        if not hwnd:
            return False
        scaled = game_win.get_scaled_game_pos(game_pos)
        if scaled is None:
            return False
        cx, cy = int(scaled.x), int(scaled.y)
        screen_x, screen_y = win32gui.ClientToScreen(hwnd, (cx, cy))
        win32api.SetCursorPos((screen_x, screen_y))
        if send_wm_move:
            lparam = ((cy & 0xFFFF) << 16) | (cx & 0xFFFF)
            win32gui.PostMessage(hwnd, win32con.WM_MOUSEMOVE, 0, lparam)
        if settle_sec > 0:
            time.sleep(settle_sec)
        return True
    except Exception:
        return False


def _post_virtual_click(
    ctx: ZContext,
    game_pos: Point,
    press_time: float = 0.20,
    target_label: str = "",
) -> bool:
    """后台不抢焦点点击：定位 + WM_MOUSEMOVE + 悬停 45ms + WM_ACTIVATE + 按压 200ms + 抬起滞留 80ms。"""
    if not _WIN32_AVAILABLE:
        return False
    old_pos: tuple[int, int] | None = None
    try:
        game_win = ctx.controller.game_win
        hwnd = game_win.get_hwnd()
        if not hwnd:
            log.warning(f"[拍卖挂机][CLICK] 虚拟点击失败(未获取hwnd) target={target_label} pos1080=({game_pos.x},{game_pos.y})")
            return False
        scaled = game_win.get_scaled_game_pos(game_pos)
        if scaled is None:
            log.warning(f"[拍卖挂机][CLICK] 虚拟点击坐标越界 target={target_label} pos1080=({game_pos.x},{game_pos.y})")
            return False

        cx, cy = int(scaled.x), int(scaled.y)
        lparam = ((cy & 0xFFFF) << 16) | (cx & 0xFFFF)
        screen_x, screen_y = win32gui.ClientToScreen(hwnd, (cx, cy))
        eff_press = max(0.20, float(press_time))

        old_pos = win32api.GetCursorPos()
        win32api.SetCursorPos((screen_x, screen_y))
        win32gui.PostMessage(hwnd, win32con.WM_MOUSEMOVE, 0, lparam)
        time.sleep(0.045)

        win32gui.SendMessage(hwnd, win32con.WM_ACTIVATE, win32con.WA_ACTIVE, 0)
        time.sleep(0.02)
        win32gui.PostMessage(hwnd, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, lparam)
        time.sleep(eff_press)
        win32gui.PostMessage(hwnd, win32con.WM_LBUTTONUP, 0, lparam)
        # 关键：抬起后停留 80ms (~5帧)，保证 Unity 主循环处理 WM_LBUTTONUP 时光标仍在按钮内
        time.sleep(0.08)
        log.info(
            f"[拍卖挂机][CLICK] mode=BG_VIRTUAL target={target_label or '-'} "
            f"pos1080=({game_pos.x},{game_pos.y}) client=({cx},{cy}) screen=({screen_x},{screen_y}) "
            f"press={eff_press:.2f}s ok=True"
        )
        return True
    except Exception:
        log.error(f"[拍卖挂机][CLICK] 虚拟点击异常 target={target_label}", exc_info=True)
        return False
    finally:
        if old_pos is not None:
            with contextlib.suppress(Exception):
                win32api.SetCursorPos(old_pos)


def _post_virtual_key(ctx: ZContext, key_name: str, press_time: float = 0.08) -> bool:
    """向后台游戏窗口投递虚拟按键消息（不抢焦点）。"""
    if not _WIN32_AVAILABLE:
        return False
    vk = _VK_MAP.get(key_name.lower())
    if vk is None:
        return False
    try:
        hwnd = ctx.controller.game_win.get_hwnd()
        if not hwnd:
            return False
        win32gui.SendMessage(hwnd, win32con.WM_ACTIVATE, win32con.WA_ACTIVE, 0)
        time.sleep(0.02)
        win32gui.PostMessage(hwnd, win32con.WM_KEYDOWN, vk, 0)
        time.sleep(max(0.05, press_time))
        win32gui.PostMessage(hwnd, win32con.WM_KEYUP, vk, 0)
        log.info(f"[拍卖挂机][KEY] mode=BG_VIRTUAL key={key_name} ok=True")
        return True
    except Exception:
        log.error(f"[拍卖挂机][KEY] 后台虚拟按键 {key_name} 失败", exc_info=True)
        return False


def smart_click_point(
    ctx: ZContext,
    game_pos: Point,
    *,
    prefer_bg_virtual: bool = False,
    press_time: float = 0.20,
    target_label: str = "",
) -> bool:
    """高可靠前后台自适应点击：悬停 45ms -> 按压 >=180ms -> 抬起滞留 40ms，确保 Unity UI 稳定触发。"""
    od_bg = bool(getattr(ctx.controller, "background_mode", False))
    fg = is_game_foreground(ctx)
    eff_press = max(0.18, float(press_time))

    # 1. OneDragon 原生后台模式：先悬停 45ms（含 WM_MOUSEMOVE）再交由原生控制器长按点击
    if od_bg:
        _pre_hover_target(ctx, game_pos, send_wm_move=True, settle_sec=0.045)
        ok = bool(ctx.controller.click(game_pos, press_time=eff_press))
        if ok:
            time.sleep(0.04)
        log.info(
            f"[拍卖挂机][CLICK] mode=OD_BG target={target_label or '-'} "
            f"pos1080=({game_pos.x},{game_pos.y}) fg={fg} press={eff_press:.2f}s ok={ok}"
        )
        return ok

    # 2. 游戏当前不在前台
    if not fg:
        if prefer_bg_virtual:
            return _post_virtual_click(
                ctx,
                game_pos,
                press_time=eff_press,
                target_label=target_label,
            )
        # 默认前台模式：先前置激活游戏窗口再执行标准点击，避免只移动光标或点偏到其他窗口
        with contextlib.suppress(Exception):
            ctx.controller.active_window()
            time.sleep(0.08)
        fg = is_game_foreground(ctx)
        if not fg:
            log.warning(
                f"[拍卖挂机][CLICK] 游戏窗口未能置前(fg=False)，尝试标准点击 "
                f"target={target_label or '-'} pos1080=({game_pos.x},{game_pos.y})"
            )

    # 3. 前台标准点击：先移动悬停 45ms 让 Unity 触发 PointerEnter，再按下 >=180ms 抬起并滞留 40ms
    _pre_hover_target(ctx, game_pos, send_wm_move=False, settle_sec=0.045)
    ok = bool(ctx.controller.click(game_pos, press_time=eff_press))
    if ok:
        time.sleep(0.04)
    log.info(
        f"[拍卖挂机][CLICK] mode=OD_FG target={target_label or '-'} "
        f"pos1080=({game_pos.x},{game_pos.y}) fg={fg} press={eff_press:.2f}s ok={ok}"
    )
    return ok


def smart_tap_key(
    ctx: ZContext,
    key_name: str,
    *,
    prefer_bg_virtual: bool = False,
) -> bool:
    """前后台自适应按键（兼容 OneDragon 原生后台虚拟手柄模式，避免 KeyError）。"""
    od_bg = bool(getattr(ctx.controller, "background_mode", False))
    fg = is_game_foreground(ctx)
    key_lower = key_name.lower()

    if od_bg:
        # OneDragon 后台模式启用的是虚拟手柄（Xbox/DS4），直接调用 btn_tap('f2') 会触发 KeyError
        gamepad_action = _OD_BG_GAMEPAD_ACTION_MAP.get(key_lower)
        action_keys = getattr(ctx.controller, "gamepad_action_keys", None) or {}
        if gamepad_action and gamepad_action in action_keys:
            ok = bool(ctx.controller.click(gamepad_key=gamepad_action))
            log.info(
                f"[拍卖挂机][KEY] mode=OD_BG_GAMEPAD key={key_name} "
                f"action={gamepad_action} fg={fg} ok={ok}"
            )
            if ok:
                return True
        if _post_virtual_key(ctx, key_name):
            return True
        kb = getattr(ctx.controller, "keyboard_controller", None)
        if kb is not None:
            try:
                kb.tap(key_name)
                log.info(f"[拍卖挂机][KEY] mode=OD_BG_KB key={key_name} fg={fg} ok=True")
                return True
            except Exception:
                log.warning(f"[拍卖挂机][KEY] OD_BG 键盘兜底失败 key={key_name}", exc_info=True)
        return False

    if not fg:
        if prefer_bg_virtual and _post_virtual_key(ctx, key_name):
            return True
        with contextlib.suppress(Exception):
            ctx.controller.active_window()
            time.sleep(0.08)

    try:
        ctx.controller.btn_tap(key_name)
        log.info(f"[拍卖挂机][KEY] mode=OD_FG key={key_name} fg={is_game_foreground(ctx)} ok=True")
        return True
    except KeyError:
        # 前台模式下若用户启用了手柄控制器，btn_tap 不认键盘键名，自动回退至键盘控制器或虚拟按键
        kb = getattr(ctx.controller, "keyboard_controller", None)
        if kb is not None:
            try:
                kb.tap(key_name)
                log.info(f"[拍卖挂机][KEY] mode=OD_FG_KB key={key_name} fg={is_game_foreground(ctx)} ok=True")
                return True
            except Exception:
                log.warning(f"[拍卖挂机][KEY] OD_FG 键盘回退失败 key={key_name}", exc_info=True)
        return _post_virtual_key(ctx, key_name)
