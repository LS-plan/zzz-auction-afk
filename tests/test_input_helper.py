from __future__ import annotations

import sys
import types
from types import SimpleNamespace

import pytest


class _Point:
    def __init__(self, x: int, y: int) -> None:
        self.x = x
        self.y = y


def _load_input_helper(monkeypatch: pytest.MonkeyPatch):
    """Stub minimal one_dragon modules and import auction_afk.input_helper cleanly."""
    fake_point_mod = types.ModuleType("one_dragon.base.geometry.point")
    fake_point_mod.Point = _Point

    fake_log_mod = types.ModuleType("one_dragon.utils.log_utils")
    fake_log_mod.log = SimpleNamespace(
        info=lambda *a, **kw: None,
        warning=lambda *a, **kw: None,
        error=lambda *a, **kw: None,
    )

    for name, mod in [
        ("one_dragon", types.ModuleType("one_dragon")),
        ("one_dragon.base", types.ModuleType("one_dragon.base")),
        ("one_dragon.base.geometry", types.ModuleType("one_dragon.base.geometry")),
        ("one_dragon.base.geometry.point", fake_point_mod),
        ("one_dragon.utils", types.ModuleType("one_dragon.utils")),
        ("one_dragon.utils.log_utils", fake_log_mod),
    ]:
        monkeypatch.setitem(sys.modules, name, mod)

    sys.modules.pop("auction_afk.input_helper", None)
    import auction_afk.input_helper as ih

    return ih


def _make_fake_env(
    monkeypatch: pytest.MonkeyPatch,
    ih,
    *,
    cursor_pos: tuple[int, int] = (50, 50),
    get_cursor_fn=None,
    get_async_key_state_fn=None,
    on_set_cursor_fn=None,
    on_sleep_fn=None,
):
    """Wire deterministic Win32 + time mocks with zero real OS cursor interaction."""
    state = {"cursor": cursor_pos, "sleeps": [], "events": [], "clock": 0.0}

    def _get_cursor():
        if get_cursor_fn is not None:
            return get_cursor_fn(state)
        return state["cursor"]

    def _set_cursor(pos: tuple[int, int]):
        state["cursor"] = pos
        state["events"].append(("SetCursorPos", pos))
        if on_set_cursor_fn is not None:
            on_set_cursor_fn(state, pos)

    def _get_key_state(vk: int) -> int:
        if get_async_key_state_fn is not None:
            return get_async_key_state_fn(state, vk)
        return 0

    def _sleep(sec: float) -> None:
        state["sleeps"].append(sec)
        state["clock"] += float(sec)
        state["events"].append(("sleep", sec))
        if on_sleep_fn is not None:
            on_sleep_fn(state, sec)

    fake_win32con = SimpleNamespace(
        WM_MOUSEMOVE=0x0200,
        WM_ACTIVATE=0x0006,
        WA_ACTIVE=1,
        WM_LBUTTONDOWN=0x0201,
        MK_LBUTTON=0x0001,
        WM_LBUTTONUP=0x0202,
        GA_ROOT=2,
    )
    fake_win32api = SimpleNamespace(
        GetCursorPos=_get_cursor,
        SetCursorPos=_set_cursor,
        GetAsyncKeyState=_get_key_state,
    )
    fake_win32gui = SimpleNamespace(
        GetForegroundWindow=lambda: 99999,
        GetAncestor=lambda fg, flag: fg,
        GetClientRect=lambda hwnd: (0, 0, 1920, 1080),
        ClientToScreen=lambda hwnd, pt: (pt[0] + 100, pt[1] + 50),
        SendMessage=lambda hwnd, msg, w, lp: state["events"].append(("SendMessage", msg)),
        PostMessage=lambda hwnd, msg, w, lp: state["events"].append(("PostMessage", msg, lp)),
    )

    monkeypatch.setattr(ih, "_WIN32_AVAILABLE", True)
    monkeypatch.setattr(ih, "win32con", fake_win32con, raising=False)
    monkeypatch.setattr(ih, "win32api", fake_win32api, raising=False)
    monkeypatch.setattr(ih, "win32gui", fake_win32gui, raising=False)
    monkeypatch.setattr(ih.time, "sleep", _sleep)
    monkeypatch.setattr(ih.time, "monotonic", lambda: state["clock"])

    for env_key in (
        "ZZZ_AFK_CLICK_PRE_MS",
        "ZZZ_AFK_CLICK_HOLD_MS",
        "ZZZ_AFK_CLICK_POST_MS",
        "ZZZ_AFK_CLICK_YIELD_MAX_MS",
    ):
        monkeypatch.delenv(env_key, raising=False)

    fake_ctx = SimpleNamespace(
        controller=SimpleNamespace(
            background_mode=True,
            game_win=SimpleNamespace(
                get_hwnd=lambda: 12345,
                get_scaled_game_pos=lambda p: _Point(p.x, p.y),
            ),
            click=lambda *a, **kw: True,
        )
    )
    return fake_ctx, state, fake_win32con


@pytest.mark.parametrize("held_vk", [0x01, 0x02])
def test_virtual_click_yields_while_mouse_button_held_then_clicks(
    monkeypatch: pytest.MonkeyPatch, held_vk: int
) -> None:
    ih = _load_input_helper(monkeypatch)
    remaining_held = {"count": 3}

    def _key_state(_state, vk: int) -> int:
        if vk == held_vk and remaining_held["count"] > 0:
            remaining_held["count"] -= 1
            return 0x8000
        return 0

    ctx, state, win32con = _make_fake_env(
        monkeypatch, ih, cursor_pos=(80, 90), get_async_key_state_fn=_key_state
    )

    ok = ih._post_virtual_click(ctx, _Point(500, 400), target_label="bid_btn")
    assert ok is True

    first_set_idx = next(
        i for i, e in enumerate(state["events"]) if e[0] == "SetCursorPos"
    )
    yield_sleeps = [e[1] for e in state["events"][:first_set_idx] if e[0] == "sleep"]
    # 3 polls while button held + 1 idle sample before taking cursor control
    assert len(yield_sleeps) == 4
    assert all(pytest.approx(0.05) == s for s in yield_sleeps)
    assert any(
        e[0] == "PostMessage" and e[1] == win32con.WM_LBUTTONDOWN for e in state["events"]
    )
    assert state["events"][-1] == ("SetCursorPos", (80, 90))


def test_virtual_click_yields_on_active_cursor_movement_and_uses_fresh_old_pos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ih = _load_input_helper(monkeypatch)
    # Simulate cursor moving >10px across 2 samples, then settling at (260, 180)
    positions = iter(
        [
            (100, 100),  # sample 1 pos1
            (140, 100),  # sample 1 pos2 (dx=40 > 10 -> active)
            (180, 140),  # sample 2 pos1
            (260, 180),  # sample 2 pos2 (dist>10 -> active)
            (260, 180),  # sample 3 pos1
            (263, 182),  # sample 3 pos2 (dist~3.6 <= 10 -> idle!)
        ]
    )

    def _get_cursor(state):
        try:
            pos = next(positions)
            state["cursor"] = pos
            return pos
        except StopIteration:
            return state["cursor"]

    ctx, state, _ = _make_fake_env(
        monkeypatch, ih, cursor_pos=(100, 100), get_cursor_fn=_get_cursor
    )

    ok = ih._post_virtual_click(ctx, _Point(600, 500), target_label="clue_card")
    assert ok is True

    first_set_idx = next(
        i for i, e in enumerate(state["events"]) if e[0] == "SetCursorPos"
    )
    yield_sleeps = [e[1] for e in state["events"][:first_set_idx] if e[0] == "sleep"]
    assert len(yield_sleeps) == 3
    # Restored to the user's latest settled position (263, 182), NOT stale (100, 100)
    assert state["events"][-1] == ("SetCursorPos", (263, 182))


def test_virtual_click_urgent_skips_yield_even_when_button_held_or_moving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ih = _load_input_helper(monkeypatch)
    step = {"n": 0}

    def _moving_cursor(state):
        step["n"] += 1
        pos = (step["n"] * 50, step["n"] * 50)
        state["cursor"] = pos
        return pos

    ctx, state, win32con = _make_fake_env(
        monkeypatch,
        ih,
        get_cursor_fn=_moving_cursor,
        get_async_key_state_fn=lambda _s, _vk: 0x8000,
    )

    ok = ih._post_virtual_click(
        ctx, _Point(400, 300), target_label="urgent_bid", urgent=True
    )
    assert ok is True

    first_set_idx = next(
        i for i, e in enumerate(state["events"]) if e[0] == "SetCursorPos"
    )
    yield_sleeps = [e[1] for e in state["events"][:first_set_idx] if e[0] == "sleep"]
    assert yield_sleeps == []
    assert any(
        e[0] == "PostMessage" and e[1] == win32con.WM_LBUTTONUP for e in state["events"]
    )


def test_virtual_click_yield_respects_bounded_max_wait_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ih = _load_input_helper(monkeypatch)
    ctx, state, win32con = _make_fake_env(
        monkeypatch,
        ih,
        cursor_pos=(50, 50),
        get_async_key_state_fn=lambda _s, _vk: 0x8000,  # Held forever
    )
    monkeypatch.setenv("ZZZ_AFK_CLICK_YIELD_MAX_MS", "200")

    ok = ih._post_virtual_click(ctx, _Point(500, 500), target_label="bounded")
    assert ok is True

    first_set_idx = next(
        i for i, e in enumerate(state["events"]) if e[0] == "SetCursorPos"
    )
    yield_sleeps = [e[1] for e in state["events"][:first_set_idx] if e[0] == "sleep"]
    assert pytest.approx(0.20, abs=1e-6) == sum(yield_sleeps)
    assert any(
        e[0] == "PostMessage" and e[1] == win32con.WM_LBUTTONDOWN for e in state["events"]
    )


def test_virtual_click_compact_default_timings_and_safe_unity_floor_clamps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ih = _load_input_helper(monkeypatch)
    ctx, state, _ = _make_fake_env(monkeypatch, ih)

    # 1. Default compact timings (no env vars, urgent=True to isolate click window)
    ok = ih._post_virtual_click(ctx, _Point(500, 500), urgent=True)
    assert ok is True
    # pre(25ms) + activate(10ms) + hold(90ms) + post(40ms) = 165ms (well below legacy ~345ms)
    assert state["sleeps"] == [
        pytest.approx(0.025),
        pytest.approx(0.010),
        pytest.approx(0.090),
        pytest.approx(0.040),
    ]
    assert sum(state["sleeps"]) < 0.20

    # 2. Sub-floor env values are clamped up to safe Unity minimums
    ctx2, state2, _ = _make_fake_env(monkeypatch, ih)
    monkeypatch.setenv("ZZZ_AFK_CLICK_PRE_MS", "1")
    monkeypatch.setenv("ZZZ_AFK_CLICK_HOLD_MS", "5")
    monkeypatch.setenv("ZZZ_AFK_CLICK_POST_MS", "0")
    monkeypatch.setenv("ZZZ_AFK_CLICK_YIELD_MAX_MS", "-50")

    ok2 = ih._post_virtual_click(ctx2, _Point(500, 500), urgent=False)
    assert ok2 is True
    # yield_max clamped to 0ms -> zero yield sleeps; click sleeps clamped to 15/10/50/25ms
    assert state2["sleeps"] == [
        pytest.approx(0.015),
        pytest.approx(0.010),
        pytest.approx(0.050),
        pytest.approx(0.025),
    ]

    # 3. Custom valid env values apply cleanly; invalid values fall back to defaults
    ctx3, state3, _ = _make_fake_env(monkeypatch, ih)
    monkeypatch.setenv("ZZZ_AFK_CLICK_PRE_MS", "35")
    monkeypatch.setenv("ZZZ_AFK_CLICK_HOLD_MS", "120")
    monkeypatch.setenv("ZZZ_AFK_CLICK_POST_MS", "not-a-number")

    ok3 = ih._post_virtual_click(ctx3, _Point(500, 500), urgent=True)
    assert ok3 is True
    assert state3["sleeps"] == [
        pytest.approx(0.035),
        pytest.approx(0.010),
        pytest.approx(0.120),
        pytest.approx(0.040),
    ]


def test_smart_cursor_restore_restores_when_untouched_and_skips_when_user_moved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ih = _load_input_helper(monkeypatch)

    # Case A: cursor stays at target (within small sensor jitter <= 12px) -> restores old_pos
    def _small_jitter_during_post(state, sec: float) -> None:
        if pytest.approx(0.040) == sec:
            x, y = state["cursor"]
            state["cursor"] = (x + 3, y - 4)  # 5px jitter

    ctx_a, state_a, _ = _make_fake_env(
        monkeypatch, ih, cursor_pos=(40, 60), on_sleep_fn=_small_jitter_during_post
    )
    assert ih._post_virtual_click(ctx_a, _Point(500, 500), urgent=True) is True
    assert state_a["events"][-1] == ("SetCursorPos", (40, 60))

    # Case B: user actively moves cursor away from target during post-settle -> NO yank back!
    def _user_moves_away_during_post(state, sec: float) -> None:
        if pytest.approx(0.040) == sec:
            state["cursor"] = (1450, 720)

    ctx_b, state_b, _ = _make_fake_env(
        monkeypatch, ih, cursor_pos=(40, 60), on_sleep_fn=_user_moves_away_during_post
    )
    assert ih._post_virtual_click(ctx_b, _Point(500, 500), urgent=True) is True
    set_cursor_calls = [e[1] for e in state_b["events"] if e[0] == "SetCursorPos"]
    assert (40, 60) not in set_cursor_calls
    assert state_b["cursor"] == (1450, 720)


def test_smart_click_point_forwards_urgent_to_virtual_click(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ih = _load_input_helper(monkeypatch)
    ctx, state, _ = _make_fake_env(
        monkeypatch,
        ih,
        cursor_pos=(70, 80),
        get_async_key_state_fn=lambda _s, _vk: 0x8000,
    )
    ok = ih.smart_click_point(
        ctx,
        _Point(300, 200),
        prefer_bg_virtual=True,
        target_label="countdown_bid",
        urgent=True,
    )
    assert ok is True
    first_set_idx = next(
        i for i, e in enumerate(state["events"]) if e[0] == "SetCursorPos"
    )
    yield_sleeps = [e[1] for e in state["events"][:first_set_idx] if e[0] == "sleep"]
    assert yield_sleeps == []
