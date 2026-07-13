"""Rules access layer for RPG Core V4.

This module reads configured rules, performs deterministic calculations, and
returns structured results. It does not roll dice, write story content, or
change world state.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any


PUBLIC = "public"
PLAYER = "player"
DM_HIDDEN = "dm_hidden"


@dataclass(frozen=True)
class RulesConfig:
    root: Path

    @property
    def path(self) -> Path:
        return self.root / "rules_config.json"

    def read(self) -> dict[str, Any]:
        if not self.path.exists():
            raise FileNotFoundError(f"rules config not found: {self.path}")
        return json.loads(self.path.read_text(encoding="utf-8"))


class RulesEngine:
    def __init__(self, rules_root: Path) -> None:
        self.rules_root = rules_root
        self.config_reader = RulesConfig(rules_root)
        self.config = self.config_reader.read()

    def read_rules(self) -> dict[str, Any]:
        return dict(self.config)

    def attributes(self) -> list[dict[str, Any]]:
        return list(self.config.get("attributes", []))

    def normalize_attribute(self, value: str) -> dict[str, Any]:
        raw = str(value or "").strip()
        for item in self.attributes():
            if raw in {str(item.get("code", "")), str(item.get("name", ""))}:
                return dict(item)
        valid = ", ".join(f"{item.get('name')}({item.get('code')})" for item in self.attributes())
        raise ValueError(f"unknown V4 attribute: {raw}; valid attributes: {valid}")

    def calculate_d100_threshold(
        self,
        attribute: str,
        attribute_value: int,
        situational_modifier: int = 0,
    ) -> dict[str, Any]:
        attr = self.normalize_attribute(attribute)
        rule = self.config.get("d100_check", {})
        base_threshold = int(rule.get("base_threshold", 20))
        raw_threshold = (
            base_threshold
            + int(attribute_value) * int(rule.get("attribute_multiplier", 10))
            + int(situational_modifier)
        )
        usual_max = int(rule.get("usual_max_threshold", 95))
        final_threshold = min(raw_threshold, usual_max)
        return {
            "schema_version": self.config.get("schema_version", "rpg_rules_v4"),
            "type": "d100_threshold",
            "attribute": attr,
            "attribute_value": int(attribute_value),
            "situational_modifier": int(situational_modifier),
            "formula": f"{base_threshold} + 属性×10 + 情境修正",
            "raw_threshold": raw_threshold,
            "final_threshold": final_threshold,
            "usual_max_threshold": usual_max,
            "visibility": rule.get("visibility", PLAYER),
        }

    def classify_d100_roll(self, roll: int, threshold: int) -> dict[str, Any]:
        value = int(roll)
        if value < 1 or value > 100:
            raise ValueError("D100 roll must be in 1..100")
        rule = self.config.get("d100_check", {})
        critical_success = int(rule.get("critical_success_min", 1)) <= value <= int(rule.get("critical_success_max", 5))
        critical_failure = int(rule.get("critical_failure_min", 96)) <= value <= int(rule.get("critical_failure_max", 100))
        success = value <= int(threshold)
        if critical_success:
            outcome = "critical_success"
        elif critical_failure:
            outcome = "critical_failure"
        elif success:
            outcome = "success"
        else:
            outcome = "failure"
        return {
            "schema_version": self.config.get("schema_version", "rpg_rules_v4"),
            "type": "d100_roll_classification",
            "roll": value,
            "threshold": int(threshold),
            "success": success,
            "critical_success": critical_success,
            "critical_failure": critical_failure,
            "outcome": outcome,
            "visibility": rule.get("visibility", PLAYER),
            "random_policy": "roll value must be supplied by the independent random module or DM",
        }

    def san_status(self, value: int) -> dict[str, Any]:
        san_rule = self.config.get("san", {})
        san = self.clamp_san(value)
        for band in san_rule.get("bands", []):
            if int(band.get("min", 0)) <= san <= int(band.get("max", 100)):
                return {
                    "schema_version": self.config.get("schema_version", "rpg_rules_v4"),
                    "type": "san_status",
                    "san": san,
                    "band": dict(band),
                    "visibility": band.get("visibility", PLAYER),
                }
        return {
            "schema_version": self.config.get("schema_version", "rpg_rules_v4"),
            "type": "san_status",
            "san": san,
            "band": {},
            "visibility": PLAYER,
        }

    def clamp_san(self, value: int) -> int:
        san_rule = self.config.get("san", {})
        return max(int(san_rule.get("min", 0)), min(int(value), int(san_rule.get("max", 100))))

    def apply_san_delta(self, current: int, delta: int) -> dict[str, Any]:
        before = self.clamp_san(current)
        after = self.clamp_san(before + int(delta))
        return {
            "schema_version": self.config.get("schema_version", "rpg_rules_v4"),
            "type": "san_delta",
            "before": before,
            "delta": int(delta),
            "after": after,
            "before_status": self.san_status(before),
            "after_status": self.san_status(after),
            "visibility": PLAYER,
            "state_policy": "rules layer returns calculated SAN only; caller decides whether to update character state",
        }

    def luck_interface(self, visible_to_dm: bool = False, supplied_value: int | None = None) -> dict[str, Any]:
        luck_rule = self.config.get("luck", {})
        result: dict[str, Any] = {
            "schema_version": self.config.get("schema_version", "rpg_rules_v4"),
            "type": "luck_interface",
            "hidden": bool(luck_rule.get("hidden", True)),
            "visibility": luck_rule.get("visibility", DM_HIDDEN),
            "range": {
                "min": int(luck_rule.get("range_min", 0)),
                "max": int(luck_rule.get("range_max", 100)),
            },
            "interface": luck_rule.get("interface", "dm_sets_or_random_module_supplies_value"),
            "random_policy": "rules layer does not generate luck values",
        }
        if supplied_value is not None:
            value = max(result["range"]["min"], min(int(supplied_value), result["range"]["max"]))
            result["value"] = value if visible_to_dm else None
            result["has_value"] = True
        else:
            result["has_value"] = False
        return result
