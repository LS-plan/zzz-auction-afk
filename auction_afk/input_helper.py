"""拍卖大亨挂机助手：免抢焦点前后台自适应输入控制器。

关键底层事实（绝区零 Unity 引擎）：
- Unity 处理后台 WM_LBUTTONDOWN 时不读取 lparam 坐标，而是读取收到消息瞬间的 GetCursorPos()。
- 因此后台点击采用：保存用户当前鼠标位置 -> ClientToScreen 定位 -> WM_ACTIVATE(WA_ACTIVE)（不调用 SetForegroundWindow，绝不抢前台窗口焦点）-> PostMessage(WM_LBUTTONDOWN/UP) -> 30ms 内立刻把物理鼠标归位到用户原位置。
- 前台时直接调用 OneDragon 标准控制器。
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


def _make_lparam(x: int, y: int) -> int:
    return ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF)


def is_game_foreground(ctx: ZContext) -> bool:
    """判断游戏窗口当前是否处于系统前台。"""
    if not _WIN32_AVAILABLE:
        return True
    try:
        hwnd = ctx.controller.game_win.get_hwnd()
        if not hwnd:
            return False
        return win32gui.GetForegroundWindow() == hwnd
    except Exception:
        return True


def _post_virtual_click(ctx: ZContext, game_pos: Point, press_time: float = 0.03) -> bool:
    """后台不抢焦点点击：瞬移定位 + WM_ACTIVATE + PostMessage + 立刻归还用户光标。"""
    if not _WIN32_AVAILABLE:
        return False
    old_pos: tuple[int, int] | None = None
    try:
        game_win = ctx.controller.game_win
        hwnd = game_win.get_hwnd()
        if not hwnd:
            return False
        scaled = game_win.get_scaled_game_pos(game_pos)
        if scaled is None:
            log.warning(f"[拍卖挂机] 后台点击坐标越界: {game_pos}")
            return False

        cx, cy = int(scaled.x), int(scaled.y)
        lparam = _make_lparam(cx, cy)
        screen_x, screen_y = win32gui.ClientToScreen(hwnd, (cx, cy))

        old_pos = win32api.GetCursorPos()
        win32api.SetCursorPos((screen_x, screen_y))
        time.sleep(0.01)

        # 发送逻辑激活消息，不调用 SetForegroundWindow，绝不把游戏弹到前台抢焦点
        win32gui.SendMessage(hwnd, win32con.WM_ACTIVATE, win32con.WA_ACTIVE, 0)
        time.sleep(0.01)
        win32gui.PostMessage(hwnd, win32con.WM_MOUSEMOVE, 0, lparam)
        win32gui.PostMessage(hwnd, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, lparam)
        time.sleep(max(0.02, press_time))
        win32gui.PostMessage(hwnd, win32con.WM_LBUTTONUP, 0, lparam)
        time.sleep(0.01)
        return True
    except Exception:
        log.error("[拍卖挂机] 后台免抢焦点点击失败", exc_info=True)
        return False
    finally:
        if old_pos is not None:
            with contextlib.suppress(Exception):
                win32api.SetCursorPos(old_pos)


def _post_virtual_key(ctx: ZContext, key_name: str, press_time: float = 0.05) -> bool:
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
        time.sleep(0.01)
        win32gui.PostMessage(hwnd, win32con.WM_KEYDOWN, vk, 0)
        time.sleep(max(0.03, press_time))
        win32gui.PostMessage(hwnd, win32con.WM_KEYUP, vk, 0)
        return True
    except Exception:
        log.error(f"[拍卖挂机] 后台虚拟按键 {key_name} 失败", exc_info=True)
        return False


def smart_click_point(
    ctx: ZContext,
    game_pos: Point,
    *,
    prefer_bg_virtual: bool = True,
    press_time: float = 0.03,
) -> bool:
    """前后台自适应点击：前台走标准点击，后台不抢焦点且自动归位用户鼠标。"""
    if not is_game_foreground(ctx):
        if getattr(ctx.controller, "background_mode", False):
            old_pos = win32api.GetCursorPos() if _WIN32_AVAILABLE else None
            try:
                return bool(ctx.controller.click(game_pos, press_time=press_time))
            finally:
                if old_pos is not None:
                    with contextlib.suppress(Exception):
                        win32api.SetCursorPos(old_pos)
        if prefer_bg_virtual:
            return _post_virtual_click(ctx, game_pos, press_time=press_time)
        log.warning("[拍卖挂机] 游戏处于后台且未启用后台点击，跳过本次点击以防误点前台窗口")
        return False
    return bool(ctx.controller.click(game_pos, press_time=press_time))


def smart_tap_key(
    ctx: ZContext,
    key_name: str,
    *,
    prefer_bg_virtual: bool = True,
) -> bool:
    """前后台自适应按键：后台时优先走系统后台模式或 WM_KEYDOWN/UP 不抢焦点。"""
    if not is_game_foreground(ctx):
        if getattr(ctx.controller, "background_mode", False):
            ctx.controller.btn_tap(key_name)
            return True
        if prefer_bg_virtual and _post_virtual_key(ctx, key_name):
            return True
        log.warning(f"[拍卖挂机] 游戏处于后台，跳过前台按键 {key_name} 以防干扰前台窗口")
        return False
    ctx.controller.btn_tap(key_name)
    return True
