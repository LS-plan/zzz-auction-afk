"""Release hover after the plugin's own click, using game-client coordinates."""
from __future__ import annotations

import win32api
import pywintypes
from one_dragon.base.geometry.point import Point


# Blank right margin in the supported 1920×1080 game client. It is outside
# the card borders, grid, scoreboard, side-panel tabs, footer and top toolbar.
PARK_POINT = Point(1880, 150)
PARK_PHASES = {'LOBBY', 'MATCH_READY', 'CLUE_PURCHASE', 'PUBLIC_CLUE', 'CLUE_AUCTION',
               'EARLY_STAGE', 'FINAL_AUCTION', 'SETTLEMENT'}


def release_hover(controller, point: Point, state: dict, foreground) -> bool:
    if (state.get('phase') not in PARK_PHASES or state.get('panel') not in (None, 'RECORD', 'TABLE')
            or not foreground()):
        return False
    expected = controller.game_win.game2win_pos(point)
    parked = controller.game_win.game2win_pos(PARK_POINT)
    if expected is None or parked is None:
        return False
    try:
        actual = win32api.GetCursorPos()
        if (max(abs(actual[0] - expected.x), abs(actual[1] - expected.y)) > 2
                or any(win32api.GetAsyncKeyState(button) & 0x8000 for button in (1, 2, 4))
                or not foreground()):
            return False
        # Only move the pointer. The host mouse_move adds a fixed 100 ms wait.
        win32api.SetCursorPos((parked.x,parked.y))
    except (OSError, pywintypes.error):
        return False
    return True


def session_active() -> bool:
    """连接状态正常时，锁屏或远程窗口最小化仍可能导致输入桌面不可用。"""
    import win32gui
    try:
        import win32ts
        state = win32ts.WTSQuerySessionInformation(None, win32ts.WTS_CURRENT_SESSION, win32ts.WTSConnectState)
        if state != win32ts.WTSActive:
            return False
    except Exception:
        if win32api.GetSystemMetrics(0x1000):  # SM_REMOTESESSION
            return False
    try:
        win32api.GetCursorPos()
        return bool(win32gui.GetForegroundWindow())
    except Exception:
        return False
