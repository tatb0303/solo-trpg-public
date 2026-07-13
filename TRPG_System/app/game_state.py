"""Unified GameState snapshot for RPG Core V2."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .permissions import AccessContext, DM_HIDDEN, PLAYER, PUBLIC, can_view, filter_visible
from .repository import TRPGRepository
from .event_engine import EventEngine
from .scenarios import ScenarioManager
from .sessions import SessionRecorder
from .statuses import StatusDatabase
from .storage import now_text, write_json


class GameStateService:
    def __init__(self, root: Path, repository: TRPGRepository | None = None) -> None:
        self.root = root
        self.repo = repository or TRPGRepository(root)
        self.statuses = StatusDatabase(root / "status" / "Buff_Debuff.json")
        self.sessions = SessionRecorder(root)
        self.scenarios = ScenarioManager(root)
        self.events_runtime = EventEngine(root)

    def ensure(self) -> None:
        self.repo.ensure()
        (self.root / "state").mkdir(parents=True, exist_ok=True)
        self.sessions.ensure()
        self.scenarios.ensure()
        self.events_runtime.ensure()

    def build(self, context: AccessContext | None = None) -> dict[str, Any]:
        self.ensure()
        access = context or AccessContext(role=DM_HIDDEN)
        return {
            "schema_version": "rpg_core_v5",
            "generated_at": now_text(),
            "visibility_context": {
                "role": access.role,
                "character_id": access.character_id,
                "player_id": access.player_id,
                "controlled_character_ids": list(access.controlled_character_ids),
            },
            "characters": self._characters(access),
            "npcs": self._npcs(access),
            "world": self._world(access),
            "events": self._events(access),
            "current_scenario": self.scenarios.current(access),
            "active_events": self.events_runtime.active_events(access),
            "statuses": self._statuses(access),
            "sessions": self.sessions.list_sessions(),
        }

    def save_snapshot(self, context: AccessContext | None = None) -> dict[str, Any]:
        state = self.build(context)
        write_json(self.root / "state" / "game_state.json", state)
        return state

    def _characters(self, access: AccessContext) -> list[dict[str, Any]]:
        characters = self.repo.list_characters()
        if access.is_dm:
            return characters
        visible: list[dict[str, Any]] = []
        for item in characters:
            char_id = str(item.get("id", ""))
            state = item.get("current", {})
            public_item = {
                "id": char_id,
                "name": item.get("name", ""),
                "tags": state.get("tags", []),
                "visibility": PUBLIC,
            }
            if access.role == PLAYER and access.controls_character(char_id):
                own = dict(item)
                own["visibility"] = PLAYER
                visible.append(own)
            else:
                visible.append(public_item)
        return visible

    def _npcs(self, access: AccessContext) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for item in self.repo.list_npcs():
            npc_id = str(item.get("id", ""))
            loaded = self.repo.load_npc(npc_id, include_secret=access.is_dm)
            if access.is_dm:
                result.append({"id": npc_id, "visibility": DM_HIDDEN, **loaded})
            else:
                base = loaded.get("base", {})
                public = base.get("public", {}) if isinstance(base, dict) else {}
                result.append({"id": npc_id, "name": item.get("name", ""), "public": public, "current": loaded.get("current", {}), "visibility": PUBLIC})
        return result

    def _world(self, access: AccessContext) -> list[dict[str, Any]]:
        entries = self.repo.list_world_entries()
        normalized = []
        for item in entries:
            copied = dict(item)
            copied.setdefault("visibility", PUBLIC)
            copied.setdefault("viewers", [])
            normalized.append(copied)
        return filter_visible(normalized, access)

    def _events(self, access: AccessContext) -> list[dict[str, Any]]:
        events = []
        for item in self.repo.list_events():
            copied = dict(item)
            copied.setdefault("visibility", PUBLIC)
            copied.setdefault("viewers", copied.get("participants", []))
            if can_view(str(copied.get("visibility", PUBLIC)), copied.get("viewers", []), access):
                events.append(copied)
        return events

    def _statuses(self, access: AccessContext) -> list[dict[str, Any]]:
        statuses = []
        for item in self.statuses.list_all():
            copied = dict(item)
            copied.setdefault("visibility", PUBLIC)
            statuses.append(copied)
        return filter_visible(statuses, access)
