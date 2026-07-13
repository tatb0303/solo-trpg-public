"""Scenario runtime state for RPG Core V5.

Scenario state is current runtime context. History is append-only and stored
separately so later event logs do not overwrite the current case/chapter view.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .permissions import AccessContext, PUBLIC, can_view, normalize_viewers, normalize_visibility
from .storage import append_jsonl, now_text, read_json, read_jsonl, write_json


class ScenarioManager:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.scenarios_dir = root / "scenarios"
        self.current_path = self.scenarios_dir / "current_scenario.json"
        self.history_path = self.scenarios_dir / "scenario_history.jsonl"

    def ensure(self) -> None:
        self.scenarios_dir.mkdir(parents=True, exist_ok=True)
        if not self.current_path.exists():
            write_json(
                self.current_path,
                {
                    "schema_version": "rpg_scenario_v5",
                    "active": False,
                    "case_id": "",
                    "title": "",
                    "current_location": "",
                    "current_objective": "",
                    "status": "inactive",
                    "scene_state": {},
                    "visibility": PUBLIC,
                    "viewers": [],
                    "created_at": now_text(),
                    "updated_at": now_text(),
                },
            )

    def current(self, context: AccessContext | None = None) -> dict[str, Any]:
        self.ensure()
        item = read_json(self.current_path, {})
        if not can_view(item.get("visibility", PUBLIC), item.get("viewers", []), context):
            return {}
        return item

    def set_current(
        self,
        case_id: str,
        title: str,
        current_location: str = "",
        current_objective: str = "",
        status: str = "active",
        scene_state: dict[str, Any] | None = None,
        visibility: str = PUBLIC,
        viewers: list[str] | None = None,
        actor: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        self.ensure()
        previous = read_json(self.current_path, {})
        item = {
            "schema_version": "rpg_scenario_v5",
            "active": True,
            "case_id": str(case_id),
            "title": str(title),
            "current_location": str(current_location),
            "current_objective": str(current_objective),
            "status": str(status or "active"),
            "scene_state": scene_state or {},
            "visibility": normalize_visibility(visibility),
            "viewers": normalize_viewers(viewers),
            "created_at": previous.get("created_at", now_text()) if previous.get("case_id") == str(case_id) else now_text(),
            "updated_at": now_text(),
        }
        write_json(self.current_path, item)
        self.record_history("set_current_scenario", item, actor=actor, note=note)
        return item

    def update_current(
        self,
        current_location: str | None = None,
        current_objective: str | None = None,
        status: str | None = None,
        scene_state: dict[str, Any] | None = None,
        actor: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        self.ensure()
        item = read_json(self.current_path, {})
        if not item or not item.get("active"):
            raise ValueError("no active scenario to update")
        before = dict(item)
        if current_location is not None:
            item["current_location"] = current_location
        if current_objective is not None:
            item["current_objective"] = current_objective
        if status is not None:
            item["status"] = status
        if scene_state:
            merged = dict(item.get("scene_state", {}))
            merged.update(scene_state)
            item["scene_state"] = merged
        item["updated_at"] = now_text()
        write_json(self.current_path, item)
        self.record_history("update_current_scenario", {"before": before, "after": item}, actor=actor, note=note)
        return item

    def close_current(self, status: str = "resolved", actor: str = "", note: str = "") -> dict[str, Any]:
        self.ensure()
        item = read_json(self.current_path, {})
        if not item or not item.get("active"):
            raise ValueError("no active scenario to close")
        item["active"] = False
        item["status"] = status
        item["closed_at"] = now_text()
        item["updated_at"] = now_text()
        write_json(self.current_path, item)
        self.record_history("close_current_scenario", item, actor=actor, note=note)
        return item

    def record_history(self, action: str, payload: dict[str, Any], actor: str = "", note: str = "") -> None:
        append_jsonl(
            self.history_path,
            {
                "time": now_text(),
                "action": action,
                "actor": actor,
                "note": note,
                "payload": payload,
            },
        )

    def history(self) -> list[dict[str, Any]]:
        return read_jsonl(self.history_path)

