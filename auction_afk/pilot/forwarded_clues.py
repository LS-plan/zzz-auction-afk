"""仅转发已确认的结构化线索，不传候选文案和玩家信息。"""

from math import isfinite

from .venue_model import VENUES

_SOURCES = {
    "CLUE_PURCHASE": "personal",
    "PUBLIC_CLUE": "public",
    "CLUE_AUCTION": "auction",
    "EARLY_STAGE": "auction",
}
_UNITS = {
    "count": "item",
    "total_cells": "cell",
    "total_value": "coin",
    "avg_per_item": "coin/item",
    "avg_per_cell": "coin/cell",
    "highest_quality": "quality",
    "item_value": "coin",
}


class ConfirmedClues:
    def __init__(self) -> None:
        self.match: tuple | None = None
        self.previous: dict[str, tuple] = {}
        self.accepted: dict[str, dict] = {}
        self.conflicts: set[str] = set()
        self.captured: float = 0.0

    def observe(self, snapshot: dict, raw: dict, captured: float) -> dict:
        """连续两张不同原始帧确认，同局有冲突则撤销，不能用记忆中的同一条线索自证。"""
        venue = snapshot.get("venue")
        match = snapshot.get("match_id"), venue
        if match != self.match:
            self.match = match
            self.previous.clear()
            self.accepted.clear()
            self.conflicts.clear()
        phase, round_no = snapshot.get("phase"), snapshot.get("round")
        source = _SOURCES.get(phase)
        if (
            not match[0]
            or venue not in VENUES
            or snapshot.get("venue_confirmed") is not True
            or snapshot.get("venue_conflict")
            or snapshot.get("panel")
            or raw.get("panel")
            or raw.get("transition_hint")
            or raw.get("phase") != phase
            or raw.get("round") != round_no
            or not (source or phase == "FINAL_AUCTION")
            or type(round_no) is not int
            or not 1 <= round_no <= 4
            or captured <= self.captured
        ):
            self.previous.clear()
            return {}
        self.captured = captured
        current: dict[str, tuple] = {}
        for fact in raw.get("new_clues") or ():
            metric, value = fact.get("metric"), fact.get("value")
            key = fact.get("id")
            if (
                not source
                or fact.get("source") != source
                or not key
                or key in self.conflicts
                or metric not in _UNITS
                or fact.get("unit") != _UNITS[metric]
                or type(value) not in (int, float)
                or not isfinite(value)
                or not 0 <= value <= 1_000_000_000
            ):
                continue
            if metric == "item_value" and (
                fact.get("scope") != "extreme"
                or type(value) is not int
                or value < 300
                or fact.get("qualifier") != "highest_quality"
            ):
                continue
            if key != f"{fact.get('scope')}:{fact.get('qualifier')}:{metric}":
                continue
            clean = {
                k: fact[k]
                for k in (
                    "id",
                    "source",
                    "scope",
                    "qualifier",
                    "metric",
                    "unit",
                    "value",
                    "error",
                )
                if k in fact
            }
            reading = round_no, clean
            if (key in self.accepted and self.accepted[key]["value"] != value) or (
                key in current and current[key] != reading
            ):
                self.conflicts.add(key)
                self.accepted.pop(key, None)
                continue
            current[key] = reading
            if self.previous.get(key) == reading and len(self.accepted) < 32:
                self.accepted[key] = clean
        self.previous = current
        known = {
            fact["id"]: fact["value"] for fact in snapshot.get("confirmed_clues", ())
        }
        clues = [
            v for k, v in sorted(self.accepted.items()) if known.get(k) == v["value"]
        ]
        reference = snapshot.get("ui_reference") or {}
        low, high = reference.get("low"), reference.get("high")
        if (
            not clues
            or type(low) is not int
            or type(high) is not int
            or not 0 < low <= high <= 1_000_000_000
        ):
            return {}
        return {"regional_clues": clues, "ref_min": low, "ref_max": high}
