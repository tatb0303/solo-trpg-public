"""RPG Core service facade.

This module intentionally contains no AI, UI, or random-roll implementation.
It coordinates the existing archive modules into a stable backend interface.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .ai_adapter import AIContextBuilder
from .game_state import GameStateService
from .permissions import AccessContext, PUBLIC
from .repository import TRPGRepository
from .event_engine import EventEngine
from .scenarios import ScenarioManager
from .sessions import SessionRecorder
from .statuses import StatusDatabase
from TRPG_System.rules.engine import RulesEngine


class RPGCoreV2:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.repository = TRPGRepository(root)
        self.statuses = StatusDatabase(root / "status" / "Buff_Debuff.json")
        self.sessions = SessionRecorder(root)
        self.game_state = GameStateService(root, self.repository)
        self.rules = RulesEngine(root / "rules")
        self.scenarios = ScenarioManager(root)
        self.events_runtime = EventEngine(root)
        self.ai_context = AIContextBuilder(root)

    def ensure(self) -> None:
        self.repository.ensure()
        self.sessions.ensure()
        self.scenarios.ensure()
        self.events_runtime.ensure()
        (self.root / "state").mkdir(parents=True, exist_ok=True)

    def snapshot(self, role: str = "dm_hidden", character_id: str = "") -> dict[str, Any]:
        return self.game_state.build(AccessContext(role=role, character_id=character_id))

    def save_snapshot(self, role: str = "dm_hidden", character_id: str = "") -> dict[str, Any]:
        return self.game_state.save_snapshot(AccessContext(role=role, character_id=character_id))

    def start_session(self, title: str = "", participants: list[str] | None = None, note: str = "") -> str:
        self.ensure()
        return self.sessions.start_session(title, participants, note)

    def record_session_entry(
        self,
        session_id: str,
        entry_type: str,
        payload: dict[str, Any] | None = None,
        visibility: str = PUBLIC,
        viewers: list[str] | None = None,
        actor: str = "",
    ) -> None:
        self.ensure()
        self.sessions.record(session_id, entry_type, payload, visibility, viewers, actor)

    def list_sessions(self) -> list[dict[str, Any]]:
        self.ensure()
        return self.sessions.list_sessions()

    def read_session(self, session_id: str) -> list[dict[str, Any]]:
        self.ensure()
        return self.sessions.read_session(session_id)

    def process_action(self, action: dict[str, Any], role: str = "dm_hidden", character_id: str = "") -> dict[str, Any]:
        from .engine import GameEngine

        engine = GameEngine(self.root, self)
        return engine.process_action(action, AccessContext(role=role, character_id=character_id))

    def rules_config(self) -> dict[str, Any]:
        return self.rules.read_rules()

    def calculate_check(self, stat: str, attribute_value: int, situational_modifier: int = 0) -> dict[str, Any]:
        return self.rules.calculate_d100_threshold(stat, attribute_value, situational_modifier)

    def classify_roll(self, roll: int, threshold: int) -> dict[str, Any]:
        return self.rules.classify_d100_roll(roll, threshold)

    def san_status(self, value: int) -> dict[str, Any]:
        return self.rules.san_status(value)

    def san_delta(self, current: int, delta: int) -> dict[str, Any]:
        return self.rules.apply_san_delta(current, delta)

    def luck_interface(self, visible_to_dm: bool = False, supplied_value: int | None = None) -> dict[str, Any]:
        return self.rules.luck_interface(visible_to_dm, supplied_value)

    def set_scenario(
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
        return self.scenarios.set_current(case_id, title, current_location, current_objective, status, scene_state, visibility, viewers, actor, note)

    def update_scenario(
        self,
        current_location: str | None = None,
        current_objective: str | None = None,
        status: str | None = None,
        scene_state: dict[str, Any] | None = None,
        actor: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        return self.scenarios.update_current(current_location, current_objective, status, scene_state, actor, note)

    def current_scenario(self, role: str = "dm_hidden", character_id: str = "") -> dict[str, Any]:
        return self.scenarios.current(AccessContext(role=role, character_id=character_id))

    def scenario_history(self) -> list[dict[str, Any]]:
        return self.scenarios.history()

    def define_event(
        self,
        name: str,
        scenario_id: str = "",
        description: str = "",
        trigger_conditions: list[dict[str, Any]] | None = None,
        event_id: str = "",
        visibility: str = PUBLIC,
        viewers: list[str] | None = None,
    ) -> dict[str, Any]:
        return self.events_runtime.define_event(name, scenario_id, description, trigger_conditions, event_id, visibility, viewers)

    def trigger_event(
        self,
        event_id: str,
        source: str = "manual",
        facts: dict[str, Any] | None = None,
        effects: dict[str, Any] | None = None,
        actor: str = "",
    ) -> dict[str, Any]:
        return self.events_runtime.trigger_event(event_id, source, facts, effects, actor)

    def resolve_event(self, event_id: str, effects: dict[str, Any] | None = None, actor: str = "", note: str = "") -> dict[str, Any]:
        return self.events_runtime.resolve_event(event_id, effects, actor, note)

    def evaluate_event_triggers(self, facts: dict[str, Any], actor: str = "") -> list[dict[str, Any]]:
        return self.events_runtime.evaluate_triggers(facts, actor)

    def event_definitions(self, role: str = "dm_hidden", character_id: str = "") -> list[dict[str, Any]]:
        return self.events_runtime.definitions(AccessContext(role=role, character_id=character_id))

    def active_events(self, role: str = "dm_hidden", character_id: str = "") -> list[dict[str, Any]]:
        return self.events_runtime.active_events(AccessContext(role=role, character_id=character_id))

    def event_states(self, role: str = "dm_hidden", character_id: str = "") -> list[dict[str, Any]]:
        return self.events_runtime.event_states(AccessContext(role=role, character_id=character_id))

    def event_effects(self, role: str = "dm_hidden", character_id: str = "") -> list[dict[str, Any]]:
        return self.events_runtime.effects_log(AccessContext(role=role, character_id=character_id))

    def build_ai_dm_context(self, include_hidden: bool = True) -> dict[str, Any]:
        return self.ai_context.build_dm_context(include_hidden)

    def build_ai_player_context(self, character_id: str) -> dict[str, Any]:
        return self.ai_context.build_player_context(character_id)

    def ai_prompt_templates(self) -> dict[str, Any]:
        return self.ai_context.available_templates()

    def render_ai_prompt(self, template_name: str, context_type: str = "dm", character_id: str = "", include_hidden: bool = True) -> dict[str, Any]:
        if context_type == "dm":
            context = self.build_ai_dm_context(include_hidden)
        elif context_type == "player":
            context = self.build_ai_player_context(character_id)
        else:
            raise ValueError("context_type must be dm or player")
        return self.ai_context.render_prompt(template_name, context)
