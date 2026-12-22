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
    next_legal_bid: int,
    user_hard_cap: int,
    allowed_risk_profiles: set[str],
) -> bool:
    """Validate AFK single-execution contract: next_legal_bid <= target_bid <= min(W, hard_cap)."""
    action = str(final_bid.get("action") or "").strip().lower()
    rp = str(final_bid.get("risk_profile") or "").strip().lower()
    if rp not in allowed_risk_profiles:
        return False

    walk_away = final_bid.get("walk_away_bid")
    eff_walk_away = final_bid.get("effective_walk_away_bid")
    target = final_bid.get("target_bid")

    # Explicit zero stop invariant: never bid when walk_away_bid == 0.
    if walk_away == 0 or eff_walk_away == 0:
        return False

    # Missing ceiling invariant: never revive bidding when walk_away_bid is None.
    if walk_away is None or eff_walk_away is None or target is None:
        return False

    if action != "bid":
        return False

    w_int = int(eff_walk_away)
    t_int = int(target)
    if w_int <= 0 or t_int <= 0 or t_int > w_int:
        return False

    ceiling = min(w_int, int(user_hard_cap))
    return int(next_legal_bid) <= t_int <= ceiling


def test_shared_bridge_contract_version_and_venues() -> None:
    contract = _load_contract()
    assert contract["contract_version"] == "1.1.0"
    assert contract["algo_epoch"] == 110
    assert contract["endpoint"] == {"method": "POST", "path": "/api/bridge/onedragon"}

    venues = contract["venues"]
    assert set(venues.keys()) == {"dazhong", "xingui", "fuhao"}

    venue_to_afk = {
        "dazhong": "public",
        "xingui": "upstart",
        "fuhao": "tycoon",
    }
    for v_key, afk_key in venue_to_afk.items():
        v_cfg = venues[v_key]
        assert v_cfg["entry_fee"] == const.ARENA_ENTRY_FEES[afk_key]
        assert v_cfg["opening_bid"] > 0
        assert v_cfg["bid_step"] > 0
        assert const.canonical_arena_key(v_key) == afk_key
        assert const.canonical_arena_key(afk_key) == afk_key
        assert {v_key, afk_key}.issubset(set(v_cfg["aliases"]))


def test_shared_bridge_contract_risk_profiles_and_final_bid_schema() -> None:
    contract = _load_contract()
    rp = contract["risk_profiles"]
    assert rp["allowed"] == ["conservative", "balanced", "aggressive"]
    assert rp["default"] == "balanced"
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
            next_legal_bid=int(case["next_legal_bid"]),
            user_hard_cap=int(case["user_hard_cap"]),
            allowed_risk_profiles=allowed_rp,
        )
        assert actual is bool(case["expected_executable"]), f"Failed valid case {case['id']}"

    for case in vectors["invalid_final_bid_cases"]:
        actual = _verify_single_execution_contract(
            case["final_bid"],
            next_legal_bid=600_000,
            user_hard_cap=5_000_000,
            allowed_risk_profiles=allowed_rp,
        )
        assert actual is False, f"Invalid case {case['id']} must not be executable"
