"""拍卖大亨挂机助手：高可靠前后台自适应输入控制器（附全量点击诊断日志）。

关键底层事实（绝区零 Unity 引擎）：
1. 游戏处于前台（`fg=True`）时：即使 OneDragon 开启了后台模式（`background_mode=True`），
   也必须走真实前台点击（`_foreground_click` / `win_click`），绝不走 `PostMessage(lparam=0)`；
   否则 Unity 会忽略后台消息，表现为光标移到按钮但无点击音效、不触发按钮。
2. 游戏处于后台（`fg=False`）且开启后台模式或虚拟后台点击时：
   Unity 的 UI 命中检测依赖系统光标位置（`GetCursorPos`），因此发送消息前会短暂移动光标，
   同时携带准确客户区坐标 `lparam=(cy<<16)|cx`、`WM_MOUSEMOVE` 悬停 45ms、按压 200ms、
   抬起后停留 80ms，并在 `finally` 中把物理光标立即归位到 `old_pos`，避免长期抢占鼠标。
"""

from __future__ import annotations

import contextlib
import math
import os
import time
from dataclasses import dataclass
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

_VK_LBUTTON = 0x01
_VK_RBUTTON = 0x02

# 后台虚拟点击紧凑时序配置（可通过环境变量覆盖，受 Unity 安全下限钳制）
_ENV_CLICK_PRE_MS = "ZZZ_AFK_CLICK_PRE_MS"
_ENV_CLICK_HOLD_MS = "ZZZ_AFK_CLICK_HOLD_MS"
_ENV_CLICK_POST_MS = "ZZZ_AFK_CLICK_POST_MS"
_ENV_CLICK_YIELD_MAX_MS = "ZZZ_AFK_CLICK_YIELD_MAX_MS"

_DEFAULT_CLICK_PRE_MS = 25.0
_MIN_CLICK_PRE_MS = 15.0
_MAX_CLICK_PRE_MS = 500.0

_DEFAULT_CLICK_ACTIVATE_MS = 10.0

_DEFAULT_CLICK_HOLD_MS = 90.0
_MIN_CLICK_HOLD_MS = 50.0
_MAX_CLICK_HOLD_MS = 1000.0

_DEFAULT_CLICK_POST_MS = 40.0
_MIN_CLICK_POST_MS = 25.0
_MAX_CLICK_POST_MS = 500.0

_DEFAULT_CLICK_YIELD_MAX_MS = 600.0
_MIN_CLICK_YIELD_MAX_MS = 0.0
_MAX_CLICK_YIELD_MAX_MS = 5000.0

_USER_ACTIVITY_SAMPLE_SEC = 0.05  # 50ms 采样窗口（40-60ms）
_USER_ACTIVITY_JITTER_PX = 10.0  # 采样期内位移超过 10px 视为用户主动移动鼠标
_CURSOR_RESTORE_TOLERANCE_PX = 12.0  # 归位前若光标已离开点击目标超过 12px 则不强拉回旧位置


@dataclass(frozen=True)
class _VirtualClickTimings:
    pre_sec: float
    activate_sec: float
    hold_sec: float
    post_sec: float
    yield_max_sec: float


def _read_env_ms(
    env_name: str,
    default_ms: float,
    min_ms: float,
    max_ms: float,
) -> float:
    """读取毫秒级环境变量配置并钳制到安全区间；缺失或非法时回退默认值。"""
    raw = os.environ.get(env_name)
    if raw is None or not str(raw).strip():
        val = default_ms
    else:
        try:
            val = float(raw)
        except ValueError:
            val = default_ms
    return max(min_ms, min(max_ms, val))


def _resolve_virtual_click_timings(
    press_time: float | None = None,
) -> _VirtualClickTimings:
    """解析后台虚拟点击的紧凑时序参数，同时保证 Unity 最小可靠识别下限。"""
    pre_ms = _read_env_ms(
        _ENV_CLICK_PRE_MS,
        _DEFAULT_CLICK_PRE_MS,
        _MIN_CLICK_PRE_MS,
        _MAX_CLICK_PRE_MS,
    )
    post_ms = _read_env_ms(
        _ENV_CLICK_POST_MS,
        _DEFAULT_CLICK_POST_MS,
        _MIN_CLICK_POST_MS,
        _MAX_CLICK_POST_MS,
    )
    yield_max_ms = _read_env_ms(
        _ENV_CLICK_YIELD_MAX_MS,
        _DEFAULT_CLICK_YIELD_MAX_MS,
        _MIN_CLICK_YIELD_MAX_MS,
        _MAX_CLICK_YIELD_MAX_MS,
    )

    hold_env_raw = os.environ.get(_ENV_CLICK_HOLD_MS)
    if hold_env_raw is not None and str(hold_env_raw).strip():
        hold_ms = _read_env_ms(
            _ENV_CLICK_HOLD_MS,
            _DEFAULT_CLICK_HOLD_MS,
            _MIN_CLICK_HOLD_MS,
            _MAX_CLICK_HOLD_MS,
        )
    elif press_time is not None:
        hold_ms = max(
            _MIN_CLICK_HOLD_MS,
            min(_MAX_CLICK_HOLD_MS, float(press_time) * 1000.0),
        )
    else:
        hold_ms = _DEFAULT_CLICK_HOLD_MS

    return _VirtualClickTimings(
        pre_sec=pre_ms / 1000.0,
        activate_sec=_DEFAULT_CLICK_ACTIVATE_MS / 1000.0,
        hold_sec=hold_ms / 1000.0,
        post_sec=post_ms / 1000.0,
        yield_max_sec=yield_max_ms / 1000.0,
    )


def _is_mouse_button_pressed() -> bool:
    """检查物理鼠标左/右键当前是否处于按下状态。"""
    get_key_state = getattr(win32api, "GetAsyncKeyState", None)
    if not callable(get_key_state):
        return False
    try:
        return bool(get_key_state(_VK_LBUTTON) & 0x8000) or bool(
            get_key_state(_VK_RBUTTON) & 0x8000
        )
    except Exception:
        return False


def _yield_for_user_activity(
    max_wait_sec: float,
    *,
    sample_sec: float = _USER_ACTIVITY_SAMPLE_SEC,
    jitter_px: float = _USER_ACTIVITY_JITTER_PX,
    target_label: str = "",
) -> bool:
    """若检测到用户正在按住鼠标键或主动移动鼠标，则短暂让行等待至空闲或达到上限。"""
    if max_wait_sec <= 0:
        return False

    step_sec = max(0.01, min(float(sample_sec), float(max_wait_sec)))
    waited_sec = 0.0
    start_ts = time.monotonic()
    yielded = False

    while True:
        elapsed = max(waited_sec, time.monotonic() - start_ts)
        if elapsed >= max_wait_sec:
            if yielded:
                log.info(
                    f"[拍卖挂机][CLICK] 用户活动让行达到上限({max_wait_sec * 1000:.0f}ms)，"
                    f"继续执行虚拟点击 target={target_label or '-'}"
                )
            return yielded

        if _is_mouse_button_pressed():
            yielded = True
            sleep_dur = min(step_sec, max(0.0, max_wait_sec - elapsed))
            if sleep_dur > 0:
                time.sleep(sleep_dur)
                waited_sec += sleep_dur
            continue

        try:
            pos1 = win32api.GetCursorPos()
        except Exception:
            return yielded

        sleep_dur = min(step_sec, max(0.0, max_wait_sec - elapsed))
        if sleep_dur > 0:
            time.sleep(sleep_dur)
            waited_sec += sleep_dur

        if _is_mouse_button_pressed():
            yielded = True
            continue

        try:
            pos2 = win32api.GetCursorPos()
        except Exception:
            return yielded

        disp = math.hypot(pos2[0] - pos1[0], pos2[1] - pos1[1])
        if disp <= jitter_px:
            if yielded:
                log.info(
                    f"[拍卖挂机][CLICK] 用户鼠标已空闲(让行 {waited_sec * 1000:.0f}ms)，"
                    f"继续执行虚拟点击 target={target_label or '-'}"
                )
            return yielded

        yielded = True


def _should_restore_cursor(
    old_pos: tuple[int, int],
    target_screen: tuple[int, int] | None,
    *,
    tolerance_px: float = _CURSOR_RESTORE_TOLERANCE_PX,
) -> bool:
    """判断点击结束后是否应归位光标；若用户在点击窗口内主动移走了光标则不强行拉回。"""
    if target_screen is None:
        return True
    try:
        cur_pos = win32api.GetCursorPos()
    except Exception:
        return True
    if cur_pos == old_pos:
        return True
    return (
        math.hypot(cur_pos[0] - target_screen[0], cur_pos[1] - target_screen[1])
        <= tolerance_px
    )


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


def _resolve_verified_client_pos(
    hwnd: int,
    game_pos: Point,
    scaled: Point,
    target_label: str = "",
) -> tuple[int, int, int, int] | None:
    """校验客户区尺寸与 DPI 缩放一致性，返回准确的 (cx, cy, client_w, client_h)。"""
    cx, cy = int(scaled.x), int(scaled.y)
    client_w, client_h = 0, 0
    try:
        rect = win32gui.GetClientRect(hwnd)
        if isinstance(rect, tuple | list) and len(rect) == 4:
            client_w = int(rect[2]) - int(rect[0])
            client_h = int(rect[3]) - int(rect[1])
    except Exception:
        client_w, client_h = 0, 0

    if client_w <= 0 or client_h <= 0:
        # 兼容部分测试桩未返回 GetClientRect；仅当显式返回 (0,0,0,0) 且非负越界时才拦截
        if client_w == 0 and client_h == 0:
            try:
                rect = win32gui.GetClientRect(hwnd)
                if isinstance(rect, tuple | list) and len(rect) == 4 and (int(rect[2]) - int(rect[0]) <= 0 or int(rect[3]) - int(rect[1]) <= 0):
                    log.warning(
                        f"[拍卖挂机][CLICK] 客户区尺寸无效({client_w}x{client_h})，取消虚拟点击 target={target_label}"
                    )
                    return None
            except Exception:
                pass
        return cx, cy, client_w, client_h

    exp_x = max(0, min(client_w - 1, int(round(float(game_pos.x) * client_w / 1920.0))))
    exp_y = max(0, min(client_h - 1, int(round(float(game_pos.y) * client_h / 1080.0))))
    tol_x = max(8, int(client_w * 0.02))
    tol_y = max(8, int(client_h * 0.02))
    if (
        cx < 0
        or cx >= client_w
        or cy < 0
        or cy >= client_h
        or abs(cx - exp_x) > tol_x
        or abs(cy - exp_y) > tol_y
    ):
        log.warning(
            f"[拍卖挂机][CLICK] DPI/客户区坐标偏差校正 target={target_label or '-'} "
            f"scaled=({cx},{cy}) -> expected=({exp_x},{exp_y}) client_rect=({client_w}x{client_h})"
        )
        cx, cy = exp_x, exp_y
    return cx, cy, client_w, client_h


def _post_virtual_click(
    ctx: ZContext,
    game_pos: Point,
    press_time: float | None = None,
    target_label: str = "",
    *,
    urgent: bool = False,
) -> bool:
    """后台不抢焦点点击：用户活动让行 + DPI/客户区校验 + 紧凑悬停/按压 + 双重锚定 + 智能光标归位。"""
    if not _WIN32_AVAILABLE:
        return False
    old_pos: tuple[int, int] | None = None
    target_screen: tuple[int, int] | None = None
    moved_cursor = False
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

        resolved = _resolve_verified_client_pos(hwnd, game_pos, scaled, target_label=target_label)
        if resolved is None:
            return False
        cx, cy, client_w, client_h = resolved
        lparam = ((cy & 0xFFFF) << 16) | (cx & 0xFFFF)
        screen_x, screen_y = win32gui.ClientToScreen(hwnd, (cx, cy))

        timings = _resolve_virtual_click_timings(press_time=press_time)
        if not urgent:
            _yield_for_user_activity(
                timings.yield_max_sec,
                target_label=target_label,
            )

        old_pos = win32api.GetCursorPos()
        target_screen = (screen_x, screen_y)
        win32api.SetCursorPos(target_screen)
        moved_cursor = True
        win32gui.PostMessage(hwnd, win32con.WM_MOUSEMOVE, 0, lparam)
        time.sleep(timings.pre_sec)

        win32gui.SendMessage(hwnd, win32con.WM_ACTIVATE, win32con.WA_ACTIVE, 0)
        time.sleep(timings.activate_sec)
        # 关键防漂移 1：WM_LBUTTONDOWN 前重新锚定光标，防止悬停期间物理鼠标移动导致 Unity GetCursorPos 偏移
        win32api.SetCursorPos(target_screen)
        win32gui.PostMessage(hwnd, win32con.WM_MOUSEMOVE, 0, lparam)
        win32gui.PostMessage(hwnd, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, lparam)
        time.sleep(timings.hold_sec)
        # 关键防漂移 2：WM_LBUTTONUP 前再次锚定光标，防止按压窗口内物理鼠标移动误点左侧头像弹出「玩家详情」
        win32api.SetCursorPos(target_screen)
        win32gui.PostMessage(hwnd, win32con.WM_MOUSEMOVE, 0, lparam)
        win32gui.PostMessage(hwnd, win32con.WM_LBUTTONUP, 0, lparam)
        # 关键：抬起后短暂停留，保证 Unity 主循环处理 WM_LBUTTONUP 时光标仍在按钮内
        time.sleep(timings.post_sec)
        log.info(
            f"[拍卖挂机][CLICK] mode=BG_VIRTUAL target={target_label or '-'} "
            f"pos1080=({game_pos.x},{game_pos.y}) client=({cx},{cy}) rect=({client_w}x{client_h}) "
            f"screen=({screen_x},{screen_y}) press={timings.hold_sec:.3f}s urgent={urgent} ok=True"
        )
        return True
    except Exception:
        log.error(f"[拍卖挂机][CLICK] 虚拟点击异常 target={target_label}", exc_info=True)
        return False
    finally:
        if moved_cursor and old_pos is not None:
            with contextlib.suppress(Exception):
                if _should_restore_cursor(old_pos, target_screen):
                    win32api.SetCursorPos(old_pos)
                else:
                    log.info(
                        f"[拍卖挂机][CLICK] 检测到点击窗口内用户移动鼠标，跳过光标归位 "
                        f"target={target_label or '-'}"
                    )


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


def _run_foreground_click(
    ctx: ZContext,
    game_pos: Point,
    *,
    press_time: float,
    od_bg: bool,
    fg: bool,
    target_label: str,
) -> bool:
    """执行真实前台点击（含 45ms 悬停与 40ms 抬起滞留），即使 od_bg=True 也强制走硬件前台点击。"""
    if od_bg:
        ensure_mouse = getattr(ctx.controller, "_ensure_mouse_mode", None)
        if callable(ensure_mouse):
            with contextlib.suppress(Exception):
                ensure_mouse()

    _pre_hover_target(ctx, game_pos, send_wm_move=False, settle_sec=0.045)
    fg_click = getattr(ctx.controller, "_foreground_click", None)
    if callable(fg_click):
        ok = bool(fg_click(game_pos, press_time=press_time))
    else:
        ok = bool(ctx.controller.click(game_pos, press_time=press_time))
    if ok:
        time.sleep(0.04)
    mode_tag = "OD_FG(bg_on)" if od_bg else "OD_FG"
    log.info(
        f"[拍卖挂机][CLICK] mode={mode_tag} target={target_label or '-'} "
        f"pos1080=({game_pos.x},{game_pos.y}) fg={fg} press={press_time:.2f}s ok={ok}"
    )
    return ok


def smart_click_point(
    ctx: ZContext,
    game_pos: Point,
    *,
    prefer_bg_virtual: bool = False,
    press_time: float | None = None,
    target_label: str = "",
    urgent: bool = False,
) -> bool:
    """高可靠前后台自适应点击：
    - 游戏在前台（fg=True）：无条件走真实前台硬件点击（即使 od_bg=True），避免 Unity 忽略 PostMessage。
    - 游戏在后台（fg=False）且开启 od_bg 或 prefer_bg_virtual：走带准确 lparam 的虚拟后台点击并在 finally 智能归位光标。
    - 游戏在后台且未开启后台点击：先激活游戏窗口再执行前台点击。
    """
    od_bg = bool(getattr(ctx.controller, "background_mode", False))
    fg = is_game_foreground(ctx)
    fg_press = max(0.18, float(press_time)) if press_time is not None else 0.20

    # 1. 游戏已在前台：直接走真实前台点击（跳过 PostMessage，100% 触发 Unity UI 与点击音效）
    if fg:
        return _run_foreground_click(
            ctx,
            game_pos,
            press_time=fg_press,
            od_bg=od_bg,
            fg=True,
            target_label=target_label,
        )

    # 2. 游戏在后台且允许后台点击（OneDragon 原生后台或插件虚拟后台）：
    #    使用带准确 client lparam 的消息投递，并在 finally 智能还原物理光标位置，避免光标被长期抢走
    if od_bg or prefer_bg_virtual:
        if od_bg:
            ensure_mouse = getattr(ctx.controller, "_ensure_mouse_mode", None)
            if callable(ensure_mouse):
                with contextlib.suppress(Exception):
                    ensure_mouse()
        ok = _post_virtual_click(
            ctx,
            game_pos,
            press_time=press_time,
            target_label=target_label,
            urgent=urgent,
        )
        if ok:
            return True
        # 若无法走 win32 虚拟点击（例如测试桩无 hwnd），回退至控制器默认 click
        fallback_ok = bool(ctx.controller.click(game_pos, press_time=fg_press))
        log.info(
            f"[拍卖挂机][CLICK] mode=OD_BG_FALLBACK target={target_label or '-'} "
            f"pos1080=({game_pos.x},{game_pos.y}) fg=False press={fg_press:.2f}s ok={fallback_ok}"
        )
        return fallback_ok

    # 3. 纯前台模式且游戏不在前台：先激活游戏窗口再执行标准前台点击
    with contextlib.suppress(Exception):
        ctx.controller.active_window()
        time.sleep(0.08)
    fg = is_game_foreground(ctx)
    if not fg:
        log.warning(
            f"[拍卖挂机][CLICK] 游戏窗口未能置前(fg=False)，尝试标准点击 "
            f"target={target_label or '-'} pos1080=({game_pos.x},{game_pos.y})"
        )
    return _run_foreground_click(
        ctx,
        game_pos,
        press_time=fg_press,
        od_bg=False,
        fg=fg,
        target_label=target_label,
    )


def smart_tap_key(
    ctx: ZContext,
    key_name: str,
    *,
    prefer_bg_virtual: bool = False,
    press_time: float = 0.08,
) -> bool:
    """前后台自适应按键（兼容 OneDragon 原生后台虚拟手柄模式，避免 KeyError 与 Unity 短按丢键）。"""
    od_bg = bool(getattr(ctx.controller, "background_mode", False))
    fg = is_game_foreground(ctx)
    key_lower = key_name.lower()
    eff_press = max(0.05, float(press_time))

    if od_bg:
        # OneDragon 后台模式启用的是虚拟手柄（Xbox/DS4），直接调用 btn_press('f2') 会触发 KeyError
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
        if _post_virtual_key(ctx, key_name, press_time=eff_press):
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
        if prefer_bg_virtual and _post_virtual_key(ctx, key_name, press_time=eff_press):
            return True
        with contextlib.suppress(Exception):
            ctx.controller.active_window()
            time.sleep(0.08)

    try:
        # Issue #1 修复：使用带 80ms 按压时长的 btn_press 防止 Unity 丢弃 0ms btn_tap（如 F2 快捷键）
        btn_press = getattr(ctx.controller, "btn_press", None)
        if callable(btn_press):
            try:
                btn_press(key_name, press_time=eff_press)
            except TypeError:
                btn_press(key_name)
        else:
            ctx.controller.btn_tap(key_name)
        log.info(
            f"[拍卖挂机][KEY] mode=OD_FG key={key_name} press={eff_press:.2f}s "
            f"fg={is_game_foreground(ctx)} ok=True"
        )
        return True
    except KeyError:
        # 前台模式下若用户启用了手柄控制器，btn_press 不认键盘键名，自动回退至键盘控制器或虚拟按键
        kb = getattr(ctx.controller, "keyboard_controller", None)
        if kb is not None:
            try:
                kb.tap(key_name)
                log.info(f"[拍卖挂机][KEY] mode=OD_FG_KB key={key_name} fg={is_game_foreground(ctx)} ok=True")
                return True
            except Exception:
                log.warning(f"[拍卖挂机][KEY] OD_FG 键盘回退失败 key={key_name}", exc_info=True)
        return _post_virtual_key(ctx, key_name, press_time=eff_press)
