"""v1.0.16 regression tests for hover yellow-lime false-leading guard, authoritative
`本轮已购 X/Y` quota parsing, and per-(round, slot) retry tracking for Fiona R1 (0/2 -> 1/2 -> 2/2).
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

PLUGIN_REPO = Path(__file__).resolve().parent.parent
if str(PLUGIN_REPO) not in sys.path:
    sys.path.insert(0, str(PLUGIN_REPO))

from auction_afk.state_parser import (
    FrameObservation,
    ShopClueCard,
    detect_bought_clue_this_round,
    parse_shop_quota_from_ocr,
)
from auction_afk.vision_scanner import (
    ROI_AUCTION_SLOT_CHECK_1080,
    _green_check_ratio,
    is_auction_slot_leading,
)
from tests.test_v1012_profit_notify_and_robustness import _install_od_stubs


def _rgb_from_hsv(h: int, s: int = 190, v: int = 220) -> tuple[int, int, int]:
    hsv_px = np.uint8([[[h, s, v]]])
    rgb_px = cv2.cvtColor(hsv_px, cv2.COLOR_HSV2RGB)[0, 0]
    return int(rgb_px[0]), int(rgb_px[1]), int(rgb_px[2])


@pytest.mark.parametrize("hue", [25, 30, 33, 36, 42, 48, 49, 86, 92])
def test_green_check_ratio_rejects_hovered_yellow_lime_buttons(hue: int) -> None:
    """Hovered [购买]/[竞价] buttons pulsing at H=30..36 MUST NOT false-fire is_auction_slot_leading."""
    canvas = np.full((1080, 1920, 3), 24, dtype=np.uint8)
    x0, y0, x1, y1 = ROI_AUCTION_SLOT_CHECK_1080[2]
    canvas[y0 + 10 : y1 - 10, x0 + 10 : x1 - 10] = _rgb_from_hsv(hue, s=200, v=220)
    assert _green_check_ratio(canvas, ROI_AUCTION_SLOT_CHECK_1080[2]) < 0.01
    assert is_auction_slot_leading(canvas, 2) is False


@pytest.mark.parametrize("hue", [52, 60, 63, 65, 78, 84])
def test_green_check_ratio_accepts_real_green_checkmarks(hue: int) -> None:
    """Real green checkmarks (H=63..65 inside [50..85]) MUST still be detected."""
    canvas = np.full((1080, 1920, 3), 24, dtype=np.uint8)
    x0, y0, x1, y1 = ROI_AUCTION_SLOT_CHECK_1080[1]
    canvas[y0 + 10 : y1 - 10, x0 + 10 : x1 - 10] = _rgb_from_hsv(hue, s=190, v=215)
    assert _green_check_ratio(canvas, ROI_AUCTION_SLOT_CHECK_1080[1]) >= 0.06
    assert is_auction_slot_leading(canvas, 1) is True


@pytest.mark.parametrize(
    "texts,expected_quota,expected_bought",
    [
        (["本轮已购 0/1", "购买"], (0, 1), False),
        (["本轮已购 0/1", "已购买"], (0, 1), False),
        (["本轮已购 1/1", "已达上限"], (1, 1), True),
        (["本轮已购 0/2", "购买"], (0, 2), False),
        (["本轮已购 1/2", "已购买", "购买"], (1, 2), False),
        (["本轮已购 2/2", "已购买", "已达上限"], (2, 2), True),
        (["本轮已购 O/1", "购买"], (0, 1), False),
        (["本轮已购 3/2"], None, False),
        (["本轮已购 0/0"], None, False),
        (["本轮已购 112"], None, False),
        (["已达上限"], None, True),
        (["已购买"], None, True),
    ],
)
def test_authoritative_quota_and_bought_detection(
    texts: list[str],
    expected_quota: tuple[int, int] | None,
    expected_bought: bool,
) -> None:
    assert parse_shop_quota_from_ocr(texts) == expected_quota
    assert detect_bought_clue_this_round(texts) is expected_bought


def test_fiona_r1_per_slot_retry_tracking_does_not_abort_after_slot_1(monkeypatch) -> None:
    """Fiona R1 (0/2 -> 1/2 -> 2/2) tracks attempts per (round_num, slot) so slot 2 keeps full retry headroom."""
    AuctionAfkApp, _, _, _ = _install_od_stubs(monkeypatch)
    app = AuctionAfkApp.__new__(AuctionAfkApp)
    app.clue_buy_attempts = {}
    app.match_agent_id = "fiona"
    app.config = SimpleNamespace(preferred_agent="fiona")
    app._effective_agent_id = lambda: "fiona"

    # After 2 attempts on slot 1, footer now reads 1/2 and predictor recommends slot 2
    app.clue_buy_attempts[(1, 1)] = 2
    obs_1_2 = FrameObservation(
        phase="CLUE_BUY",
        round_num=1,
        shop_clues=(
            ShopClueCard(slot=1, text="S级件数?", cost=5000, purchased=True),
            ShopClueCard(slot=2, text="A级总价?", cost=5000, purchased=False),
        ),
        bought_clue_this_round=False,
        shop_quota_used=1,
        shop_quota_max=2,
        predictor_decision={
            "ready": True,
            "clue_buy": {"action": "buy_slot", "slot": 2},
        },
    )
    assert app._expected_clue_quota_max(obs_1_2) == 2
    # Slot 2 has 0 attempts and quota is 1/2 -> MUST NOT abort!
    assert app._is_clue_buy_exhausted(obs_1_2) is False

    # Slot 2 first attempt -> still not exhausted
    app.clue_buy_attempts[(1, 2)] = 1
    assert app._is_clue_buy_exhausted(obs_1_2) is False

    # Slot 2 hits 2 attempts -> now exhausted for slot 2 / round total (4 == 2*2)
    app.clue_buy_attempts[(1, 2)] = 2
    assert app._is_clue_buy_exhausted(obs_1_2) is True

    # Explicit 2/2 footer immediately marks exhausted even with fewer clicks
    app.clue_buy_attempts = {(1, 1): 1, (1, 2): 1}
    obs_2_2 = FrameObservation(
        phase="CLUE_BUY",
        round_num=1,
        bought_clue_this_round=True,
        shop_quota_used=2,
        shop_quota_max=2,
    )
    assert app._is_clue_buy_exhausted(obs_2_2) is True

    # Normal 1-clue round (R2): 2 attempts on slot 1 exhausts the round
    app.clue_buy_attempts = {(2, 1): 2}
    obs_r2 = FrameObservation(
        phase="CLUE_BUY",
        round_num=2,
        bought_clue_this_round=False,
        shop_quota_used=0,
        shop_quota_max=1,
        predictor_decision={"ready": True, "clue_buy": {"action": "buy_slot", "slot": 1}},
    )
    assert app._expected_clue_quota_max(obs_r2) == 1
    assert app._is_clue_buy_exhausted(obs_r2) is True
