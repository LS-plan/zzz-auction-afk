"""Verify the OneDragon publisher without starting the game or creating persistent files."""
from types import SimpleNamespace
from unittest.mock import patch
import time

import numpy as np
import pytest

from auction_afk import frame_share as share


@pytest.mark.parametrize("session,url,licensed,token", [
    (8, 'http://127.0.0.1:8765', True, 'c'*32),
    (7, 'http://127.0.0.1:8765', True, 'bad'),
    (7, 'http://127.0.0.1:8765', False, 'c'*32),
    (7, 'http://192.168.0.9:8765', True, 'c'*32),
])
def test_no_frames_to_foreign_or_unlicensed_clients(session, url, licensed, token):
    info = dict(windows_session_id=session, licensed=licensed, local_frame_rgb1=token)
    with patch.object(share, "local_windows_session", return_value=7):
        assert share.FramePublisher.connect(info, url) is None


def test_publishes_client_rgb_only_and_stops_on_close():
    mem = share.mmap.mmap(-1, share._SIZE)
    pub = share.FramePublisher(mem)
    frame = np.full(share._SHAPE, 45, dtype='uint8')
    screen = SimpleNamespace(active_strategy_name='bitblt')
    ctrl = SimpleNamespace(screenshot_controller=screen, game_win=SimpleNamespace(get_hwnd=lambda: 789))
    assert not pub.publish(ctrl, frame, time.perf_counter_ns())
    screen.active_strategy_name = 'print_window'
    assert not pub.publish(ctrl, frame[:80], time.perf_counter_ns())
    assert not pub.publish(ctrl, frame, time.perf_counter_ns()-181_000_000)
    now = time.perf_counter_ns()
    assert pub.publish(ctrl, frame, now)
    frame[:] = 21
    assert share._HEADER.unpack_from(mem) == (b'ODFRAME1', now, 789)
    assert mem[share._HEADER.size] == 45 and pub.published == 1
    pub.close()
    assert not pub.publish(ctrl, frame, time.perf_counter_ns())
    assert mem.closed
