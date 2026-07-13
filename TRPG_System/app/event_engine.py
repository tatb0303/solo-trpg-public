"""Event runtime engine for RPG Core V5.

The engine stores event definitions, evaluates explicit trigger conditions, and
records active/resolved event state. It does not create story, call AI, roll
random values, or judge whether a plot is reasonable.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .permissions import AccessContext, PLAYER, PUBLIC, can_view, normalize_viewers, normalize_visibility
from .storage import append_jsonl, now_text, read_json, read_jsonl, write_json


ACTIVE = "active"
RESOLVED = "resolved"
VALID_EVENT_STATUSES = {ACTIVE, RESOLVED}


class EventEngine:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.events_dir = root / "events"
        self.runtime_path = self.events_dir / "event_runtime.json"
        self.effects_path = self.events_dir / "event_effects.jsonl"

    def ensure(self) -> None:
        self.events_dir.mkdir(parents=True, exist_ok=True)
        if not self.runtime_path.exists():
            write_json(
                self.runtime_path,
                {
                    "schema_version": "rpg_events_v5",
                    "definitions": [],
                    "states": [],
                    "created_at": now_text(),
                    "updated_at": now_text(),
                },
            )

    def _runtime(self) -> dict[str, Any]:
        self.ensure()
        data = read_json(self.runtime_path, {"schema_version": "rpg_events_v5", "definitions": [], "states": []})
        data.setdefault("schema_version", "rpg_events_v5")
        data.setdefault("definitions", [])
        data.setdefault("states", [])
        return data

    def _save_runtime(self, data: dict[str, Any]) -> None:
        data["updated_at"] = now_text()
        write_json(self.runtime_path, data)

    def next_event_id(self, data: dict[str, Any]) -> str:
        numbers = [int(str(item.get("id", "0"))) for item in data.get("definitions", []) if str(item.get("id", "")).isdigit()]
        return f"{(max(numbers) if numbers else 0) + 1:04d}"

    def define_event(
        self,
        name: str,
        scenario_id: str = "",
        description: str = "",
        trigger_conditions: list[dict[str, Any]] | None = None,
        event_id: str = "",
        visibility: str = PUBLIC,
        viewers: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        data = self._runtime()
        event_id = str(event_id or self.next_event_id(data))
        if any(str(item.get("id")) == event_id for item in data.get("definitions", [])):
            raise ValueError(f"event definition already exists: {event_id}")
        item = {
            "id": event_id,
            "scenario_id": str(scenario_id),
            "name": str(name),
            "description": str(description),
            "trigger_conditions": trigger_conditions or [],
            "visibility": normalize_visibility(visibility),
            "viewers": normalize_viewers(viewers),
            "created_at": now_text(),
            "updated_at": now_text(),
            "metadata": dict(metadata or {}),
        }
        data["definitions"].append(item)
        self._save_runtime(data)
        self.record_effect(event_id, "define_event", {"definition": item}, visibility=item["visibility"], viewers=item["viewers"])
        return item

    def mark_promoted(self, event_id: str, permanent_event_id: str, actor: str = "") -> dict[str, Any]:
        data = self._runtime()
        definition = next((item for item in data.get("definitions", []) if str(item.get("id")) == str(event_id)), None)
        if definition is None: raise ValueError(f"event definition not found: {event_id}")
        metadata = dict(definition.get("metadata", {}))
        metadata.update({"promotion_status": "promoted", "permanent_event_id": str(permanent_event_id),
            "promoted_by": actor, "promoted_at": now_text()})
        definition["metadata"] = metadata; definition["updated_at"] = now_text(); self._save_runtime(data)
        return dict(definition)

    def definitions(self, context: AccessContext | None = None) -> list[dict[str, Any]]:
        data = self._runtime()
        return [
            dict(item)
            for item in data.get("definitions", [])
            if can_view(item.get("visibility", PUBLIC), item.get("viewers", []), context)
        ]

    def get_definition(self, event_id: str) -> dict[str, Any]:
        data = self._runtime()
        for item in data.get("definitions", []):
            if str(item.get("id")) == str(event_id):
                return dict(item)
        raise ValueError(f"event definition not found: {event_id}")

    def update_definition(
        self, event_id: str, description: str, visibility: str, viewers: list[str] | None = None,
        name: str = "", actor: str = "",
    ) -> dict[str, Any]:
        data = self._runtime()
        definition = next((item for item in data.get("definitions", []) if str(item.get("id")) == str(event_id)), None)
        if definition is None:
            raise ValueError(f"event definition not found: {event_id}")
        definition["description"] = str(description)
        if name:
            definition["name"] = str(name)
        definition["visibility"] = normalize_visibility(visibility)
        definition["viewers"] = normalize_viewers(viewers) if definition["visibility"] == PLAYER else []
        definition["updated_at"] = now_text()
        state = self._find_state(data, event_id)
        if state is not None and state.get("status") != RESOLVED:
            state["visibility"] = definition["visibility"]
            state["viewers"] = list(definition["viewers"])
            state["updated_at"] = now_text()
        self._save_runtime(data)
        self.record_effect(event_id, "update_definition", {"definition": dict(definition)}, actor=actor,
            visibility=definition["visibility"], viewers=definition["viewers"])
        return dict(definition)

    def active_events(self, context: AccessContext | None = None) -> list[dict[str, Any]]:
        data = self._runtime()
        definitions = {str(item.get("id")): item for item in data.get("definitions", [])}
        result: list[dict[str, Any]] = []
        for state in data.get("states", []):
            if state.get("status") != ACTIVE:
                continue
            definition = definitions.get(str(state.get("definition_id")), {})
            visibility = state.get("visibility", definition.get("visibility", PUBLIC))
            viewers = state.get("viewers", definition.get("viewers", []))
            if can_view(visibility, viewers, context):
                result.append({"definition": dict(definition), "state": dict(state)})
        return result

    def event_states(self, context: AccessContext | None = None) -> list[dict[str, Any]]:
        data = self._runtime()
        definitions = {str(item.get("id")): item for item in data.get("definitions", [])}
        result: list[dict[str, Any]] = []
        for state in data.get("states", []):
            definition = definitions.get(str(state.get("definition_id")), {})
            visibility = state.get("visibility", definition.get("visibility", PUBLIC))
            viewers = state.get("viewers", definition.get("viewers", []))
            if can_view(visibility, viewers, context):
                result.append({"definition": dict(definition), "state": dict(state)})
        return result

    def trigger_event(
        self,
        event_id: str,
        source: str = "manual",
        facts: dict[str, Any] | None = None,
        effects: dict[str, Any] | None = None,
        actor: str = "",
        viewers_override: list[str] | None = None,
    ) -> dict[str, Any]:
        data = self._runtime()
        definition = self.get_definition(event_id)
        runtime_viewers = normalize_viewers(viewers_override) if definition.get("visibility") == PLAYER and viewers_override is not None else list(definition.get("viewers", []))
        if definition.get("visibility") == PLAYER and not runtime_viewers:
            raise ValueError("player-visible event requires runtime viewers")
        state = self._find_state(data, event_id)
        if state and state.get("status") == RESOLVED:
            raise ValueError(f"event already resolved: {event_id}")
        if state is None:
            state = {
                "id": str(event_id),
                "definition_id": str(event_id),
                "scenario_id": definition.get("scenario_id", ""),
                "status": ACTIVE,
                "triggered_at": now_text(),
                "resolved_at": "",
                "source": source,
                "facts": facts or {},
                "effects": [],
                "visibility": definition.get("visibility", PUBLIC),
                "viewers": runtime_viewers,
                "updated_at": now_text(),
            }
            data["states"].append(state)
        else:
            state["status"] = ACTIVE
            state["updated_at"] = now_text()
            state["facts"] = facts or state.get("facts", {})
            if definition.get("visibility") == PLAYER and viewers_override is not None:
                state["viewers"] = runtime_viewers
        if effects:
            effect_item = self._effect_item(event_id, "trigger_event", effects, actor)
            state.setdefault("effects", []).append(effect_item)
            self.record_effect(event_id, "trigger_event", effects, actor=actor, visibility=state.get("visibility", PUBLIC), viewers=state.get("viewers", []), facts=facts)
        else:
            self.record_effect(event_id, "trigger_event", {}, actor=actor, visibility=state.get("visibility", PUBLIC), viewers=state.get("viewers", []), facts=facts)
        self._save_runtime(data)
        return {"definition": definition, "state": dict(state)}

    def resolve_event(
        self,
        event_id: str,
        effects: dict[str, Any] | None = None,
        actor: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        data = self._runtime()
        definition = self.get_definition(event_id)
        state = self._find_state(data, event_id)
        if state is None:
            raise ValueError(f"event is not active: {event_id}")
        state["status"] = RESOLVED
        state["resolved_at"] = now_text()
        state["updated_at"] = now_text()
        effect_payload = dict(effects or {})
        if note:
            effect_payload["note"] = note
        effect_item = self._effect_item(event_id, "resolve_event", effect_payload, actor)
        state.setdefault("effects", []).append(effect_item)
        self.record_effect(event_id, "resolve_event", effect_payload, actor=actor, visibility=state.get("visibility", PUBLIC), viewers=state.get("viewers", []))
        self._save_runtime(data)
        return {"definition": definition, "state": dict(state)}

    def evaluate_triggers(self, facts: dict[str, Any], actor: str = "") -> list[dict[str, Any]]:
        triggered: list[dict[str, Any]] = []
        for definition in self._runtime().get("definitions", []):
            conditions = list(definition.get("trigger_conditions", []))
            if conditions and self._conditions_match(conditions, facts):
                triggered.append(self.trigger_event(str(definition.get("id")), source="condition", facts=facts, actor=actor))
        return triggered

    def effects_log(self, context: AccessContext | None = None) -> list[dict[str, Any]]:
        rows = read_jsonl(self.effects_path)
        return [
            item
            for item in rows
            if can_view(item.get("visibility", PUBLIC), item.get("viewers", []), context)
        ]

    def record_effect(
        self,
        event_id: str,
        effect_type: str,
        effect: dict[str, Any],
        actor: str = "",
        visibility: str = PUBLIC,
        viewers: list[str] | None = None,
        facts: dict[str, Any] | None = None,
    ) -> None:
        append_jsonl(
            self.effects_path,
            {
                "time": now_text(),
                "event_id": str(event_id),
                "effect_type": effect_type,
                "actor": actor,
                "visibility": normalize_visibility(visibility),
                "viewers": normalize_viewers(viewers),
                "facts": facts or {},
                "effect": effect,
            },
        )

    def _find_state(self, data: dict[str, Any], event_id: str) -> dict[str, Any] | None:
        for item in data.get("states", []):
            if str(item.get("definition_id")) == str(event_id):
                return item
        return None

    def _effect_item(self, event_id: str, effect_type: str, effect: dict[str, Any], actor: str) -> dict[str, Any]:
        return {
            "time": now_text(),
            "event_id": str(event_id),
            "effect_type": effect_type,
            "actor": actor,
            "effect": effect,
        }

    def _conditions_match(self, conditions: list[dict[str, Any]], facts: dict[str, Any]) -> bool:
        for condition in conditions:
            field = str(condition.get("field", ""))
            op = str(condition.get("op", "equals"))
            expected = condition.get("value")
            actual = facts.get(field)
            if op == "equals" and actual != expected:
                return False
            if op == "not_equals" and actual == expected:
                return False
            if op == "contains" and str(expected) not in str(actual or ""):
                return False
            if op == "in" and actual not in list(expected or []):
                return False
        return True
