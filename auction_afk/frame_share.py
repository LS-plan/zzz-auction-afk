"""Publish the current OneDragon window capture to the local predictor, without a second grab."""
from __future__ import annotations

import mmap
import re
import struct
import sys
import time

import numpy as np

from .pilot.bridge import local_windows_session

# RGB8 client image, UID already masked by ControllerBase. One live frame only.
_SHAPE = (1080, 1920, 3)
_HEADER = struct.Struct("<8sQQ")
_SIZE = _HEADER.size + 1080 * 1920 * 3
_TAG = b"ODFRAME1"


class FramePublisher:
    def __init__(self, buffer):
        self.buffer = buffer
        self.published = 0
        self.write_ns = 0

    @classmethod
    def connect(cls, health, url):
        if (sys.platform != 'win32' or not isinstance(health, dict) or health.get('licensed') is not True
                or not isinstance(url, str) or not re.fullmatch(r'http://(?:127\.0\.0\.1|localhost|\[::1\]):\d{1,5}', url)):
            return None
        token = health.get('local_frame_rgb1')
        if (not isinstance(token, str) or not re.fullmatch(r'[a-f0-9]{32}', token)
                or type(health.get('windows_session_id')) is not int
                or local_windows_session() != health['windows_session_id']):
            return None
        try:
            return cls(mmap.mmap(-1, _SIZE, tagname='Local\\ZZZAuctionOD-' + token))
        except (OSError, ValueError, MemoryError):
            return None

    def close(self):
        if self.buffer is not None:
            self.buffer[:8] = bytes(8)
            self.buffer.close()
            self.buffer = None

    def publish(self, controller, frame, start_ns):
        if (self.buffer is None or not isinstance(frame, np.ndarray) or frame.shape != _SHAPE
                or frame.dtype != np.uint8 or not 0 <= time.perf_counter_ns() - start_ns < 180_000_000):
            return False
        # Desktop/monitor captures can contain a HUD, another app or another player.
        # Only export the game client from the host's window-only strategy.
        backend = getattr(getattr(controller, "screenshot_controller", None), "active_strategy_name", None)
        if backend != 'print_window':
            return False
        try:
            hwnd = controller.game_win.get_hwnd()
            if type(hwnd) is not int or hwnd <= 0:
                return False
            t0 = time.perf_counter_ns()
            # Invalidate before copying. Publish the unique stamp and window first,
            # the magic last. The reader compares both headers around its own copy.
            self.buffer[:8] = bytes(8)
            np.copyto(np.ndarray(_SHAPE, np.uint8, self.buffer, _HEADER.size), frame)
            _HEADER.pack_into(self.buffer, 0, b"", start_ns, hwnd)
            self.buffer[:8] = _TAG
            self.published += 1
            self.write_ns += time.perf_counter_ns() - t0
            return True
        except (AttributeError, TypeError, ValueError, OSError, BufferError, OverflowError, struct.error):
            self.close()
            return False
