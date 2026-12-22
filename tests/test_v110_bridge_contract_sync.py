"""Lightweight shared bridge contract conformance test for zzz-auction-afk.

Verifies that `contracts/bridge_contract.json` synced from `zzz-auction-predictor`
matches v1.1.0 contract version, venue rules, risk profiles, and final_bid
execution invariants (`action`, `walk_away_bid`, `effective_walk_away_bid`, `target_bid`).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

PLUGIN_REPO = Path(__file__).resolve().parent.parent
if str(PLUGIN_REPO) not in sys.path:
    sys.path.insert(0, str(PLUGIN_REPO))

from auction_afk import const
from auction_afk.state_parser import normalize_risk_profile

CONTRACT_PATH = PLUGIN_REPO / "contracts" / "bridge_contract.json"


def _load_contract() -> dict[str, Any]:
    assert CONTRACT_PATH.is_file(), f"Missing shared contract file: {CONTRACT_PATH}"
    return json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))


def _verify_single_execution_contract(
    final_bid: dict[str, Any],
    *,
    venue: str,
    current_highest_bid: int,
    next_legal_bid: int,
    user_hard_cap: int,
    allowed_risk_profiles: set[str],
) -> bool:
    """Validate AFK single-execution contract: action=='bid', W>0, eff_W>0, next_legal <= target <= min(W, eff_W, hard_cap), target_on_grid."""
    action = str(final_bid.get("action") or "").strip().lower()
    rp = str(final_bid.get("risk_profile") or "").strip().lower()
    if rp not in allowed_risk_profiles:
        return False

    walk_away = final_bid.get("walk_away_bid")
    eff_walk_away = final_bid.get("effective_walk_away_bid")
    target = final_bid.get("target_bid")

    # Explicit zero stop invariant: never bid when walk_away_bid == 0 or effective_walk_away_bid == 0.
    if walk_away == 0 or eff_walk_away == 0:
        return False

    # Missing ceiling invariant: never revive bidding when walk_away_bid or effective_walk_away_bid is None.
    if walk_away is None or eff_walk_away is None or target is None:
        return False

    if action != "bid":
        return False

    w_raw = int(walk_away)
    w_eff = int(eff_walk_away)
    t_int = int(target)
    if w_raw <= 0 or w_eff <= 0 or t_int <= 0:
        return False

    ceiling = min(w_raw, w_eff, int(user_hard_cap))
    if not (int(next_legal_bid) <= t_int <= ceiling):
        return False

    return const.is_legal_bid_on_grid(
        t_int,
        venue,
        current_highest_bid=int(current_highest_bid),
    )


def test_shared_bridge_contract_version_and_venues() -> None:
    contract = _load_contract()
    assert contract["contract_version"] == "1.1.0"
    assert contract["algo_epoch"] == 110
    assert contract["endpoint"] == {"method": "POST", "path": "/api/bridge/onedragon"}

    venues = contract["venues"]
    assert set(venues.keys()) == {"dazhong", "xingui", "fuhao"}

    expected_venues: dict[str, tuple[str, int, int, int]] = {
        "dazhong": ("public", 0, 30_000, 20_000),
        "xingui": ("upstart", 50_000, 250_000, 250_000),
        "fuhao": ("tycoon", 100_000, 600_000, 500_000),
    }
    for v_key, (afk_key, exp_entry_fee, exp_opening_bid, exp_bid_step) in expected_venues.items():
        v_cfg = venues[v_key]
        assert v_cfg["entry_fee"] == exp_entry_fee
        assert const.ARENA_ENTRY_FEES[afk_key] == exp_entry_fee
        assert v_cfg["opening_bid"] == exp_opening_bid
        assert const.ARENA_MIN_START_BIDS[afk_key] == exp_opening_bid
        assert const.get_arena_min_start_bid(v_key) == exp_opening_bid
        assert v_cfg["bid_step"] == exp_bid_step
        assert const.ARENA_BID_STEPS[afk_key] == exp_bid_step
        assert const.get_arena_bid_step(v_key) == exp_bid_step
        assert const.compute_next_legal_bid(0, v_key) == exp_opening_bid
        assert const.compute_next_legal_bid(exp_opening_bid, v_key) == exp_opening_bid + exp_bid_step
        assert const.canonical_arena_key(v_key) == afk_key
        assert const.canonical_arena_key(afk_key) == afk_key
        assert {v_key, afk_key}.issubset(set(v_cfg["aliases"]))


def test_shared_bridge_contract_risk_profiles_and_final_bid_schema() -> None:
    contract = _load_contract()
    rp = contract["risk_profiles"]
    assert rp["allowed"] == ["conservative", "balanced", "aggressive"]
    assert rp["default"] == "balanced"
    assert rp["cvar_lambda"] == {
        "conservative": 0.35,
        "balanced": 0.18,
        "aggressive": 0.06,
    }
    for profile in rp["allowed"]:
        assert normalize_risk_profile(profile) == profile

    fb_schema = contract["response_schema"]["final_bid"]
    required_fields = set(fb_schema["required"])
    assert {
        "action",
        "walk_away_bid",
        "effective_walk_away_bid",
        "recommended_cap",
        "target_bid",
        "risk_profile",
    }.issubset(required_fields)
    assert fb_schema["action_enum"] == ["bid", "hold", "stop"]
    assert fb_schema["single_execution_contract"]["forbid_recommended_cap_clamp"] is True


def test_shared_bridge_contract_conformance_vectors() -> None:
    contract = _load_contract()
    allowed_rp = set(contract["risk_profiles"]["allowed"])
    vectors = contract["conformance_vectors"]

    for case in vectors["valid_final_bid_cases"]:
        actual = _verify_single_execution_contract(
            case["final_bid"],
            venue=str(case["venue"]),
            current_highest_bid=int(case["current_highest_bid"]),
            next_legal_bid=int(case["next_legal_bid"]),
            user_hard_cap=int(case["user_hard_cap"]),
            allowed_risk_profiles=allowed_rp,
        )
        assert actual is bool(case["expected_executable"]), f"Failed valid case {case['id']}"

    for case in vectors["invalid_final_bid_cases"]:
        actual = _verify_single_execution_contract(
            case["final_bid"],
            venue="fuhao",
            current_highest_bid=0,
            next_legal_bid=600_000,
            user_hard_cap=5_000_000,
            allowed_risk_profiles=allowed_rp,
        )
        assert actual is False, f"Invalid case {case['id']} must not be executable"
