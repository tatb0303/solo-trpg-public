"""GameEngine runtime layer for RPG Core V5.

The engine coordinates the existing repository, GameState, permission, and
Session services. It does not call AI and does not change random-roll logic.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .actions import GameAction
from .core import RPGCoreV2
from .permissions import AccessContext, DM_HIDDEN


class GameEngine:
    def __init__(self, root: Path, core: RPGCoreV2 | None = None) -> None:
        self.root = root
        self.core = core or RPGCoreV2(root)

    def ensure(self) -> None:
        self.core.ensure()

    def process_action(
        self,
        action_data: dict[str, Any],
        context: AccessContext | None = None,
        authorized_participant_id: str = "",
        allow_any_actor: bool = True,
        allowed_actor_ids: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        self.ensure()
        action = GameAction.from_dict(action_data)
        access = context or AccessContext(role=DM_HIDDEN)
        self._authorize_action_actor(action, authorized_participant_id, allow_any_actor, allowed_actor_ids)
        character = self._load_actor_character(action)
        session_id = action.session_id or self.core.start_session(
            title=f"Action session: {action.actor_id}",
            participants=[action.actor_id] if action.actor_type == "character" and action.actor_id else [],
            note="Created by GameEngine.process_action",
        )

        self.core.record_session_entry(
            session_id,
            "action_received",
            {
                "action": action.to_dict(),
                "actor_snapshot": character,
            },
            visibility=action.visibility,
            viewers=action.viewers,
            actor=action.actor_id,
        )

        check_request = self._request_check(action)
        if check_request:
            self.core.record_session_entry(
                session_id,
                "check_requested",
                check_request,
                visibility=action.visibility,
                viewers=action.viewers,
                actor=action.actor_id,
            )

        event_triggers = self._evaluate_events(action)
        for event_trigger in event_triggers:
            self.core.record_session_entry(
                session_id,
                "event_triggered",
                event_trigger,
                visibility=action.visibility,
                viewers=action.viewers,
                actor="EventEngine",
            )

        state_update = self._apply_state_update(action)
        if state_update:
            self.core.record_session_entry(
                session_id,
                "state_updated",
                state_update,
                visibility=DM_HIDDEN,
                actor="GameEngine",
            )

        state = self.core.snapshot(access.role, access.character_id)
        result = {
            "schema_version": "rpg_engine_v5",
            "session_id": session_id,
            "action": action.to_dict(),
            "actor": character,
            "check_request": check_request,
            "event_triggers": event_triggers,
            "state_update": state_update,
            "visible_state": state,
        }
        self.core.record_session_entry(
            session_id,
            "action_completed",
            {
                "actor_id": action.actor_id,
                "action_type": action.action_type,
                "check_requested": bool(check_request),
                "events_triggered": len(event_triggers),
                "state_updated": bool(state_update),
            },
            visibility=action.visibility,
            viewers=action.viewers,
            actor="GameEngine",
        )
        return result

    def _authorize_action_actor(
        self,
        action: GameAction,
        authorized_participant_id: str = "",
        allow_any_actor: bool = True,
        allowed_actor_ids: list[str] | tuple[str, ...] | None = None,
    ) -> None:
        if not authorized_participant_id or allow_any_actor or action.actor_type != "character":
            return
        allowed = {str(item) for item in allowed_actor_ids or []}
        if action.actor_id not in allowed:
            raise PermissionError(
                f"participant {authorized_participant_id} is not allowed to control character {action.actor_id}"
            )

    def _load_actor_character(self, action: GameAction) -> dict[str, Any]:
        if action.actor_type != "character":
            return {}
        if not action.actor_id:
            raise ValueError("character action requires actor_id")
        character = self.core.repository.load_character(action.actor_id)
        if not character:
            raise ValueError(f"character not found: {action.actor_id}")
        return character

    def _request_check(self, action: GameAction) -> dict[str, Any] | None:
        if not action.check.requested:
            return None
        rules_result: dict[str, Any] | None = None
        if action.check.stat and action.actor_type == "character" and action.actor_id:
            character = self.core.repository.load_character(action.actor_id)
            stats = character.get("current", {}).get("stats", {}) if character else {}
            attribute = self.core.rules.normalize_attribute(action.check.stat)
            attribute_value = int(stats.get(attribute["code"], 0) or 0)
            rules_result = self.core.calculate_check(
                attribute["code"],
                attribute_value,
                action.check.situational_modifier,
            )
        return {
            "status": "requested",
            "actor_id": action.actor_id,
            "action_type": action.action_type,
            "stat": action.check.stat,
            "difficulty": action.check.difficulty,
            "situational_modifier": action.check.situational_modifier,
            "rules_result": rules_result,
            "reason": action.check.reason,
            "random_policy": "external_random_module_or_manual_result",
            "note": "GameEngine does not roll dice or alter random fairness logic.",
        }

    def _evaluate_events(self, action: GameAction) -> list[dict[str, Any]]:
        facts = {
            "actor_type": action.actor_type,
            "actor_id": action.actor_id,
            "action_type": action.action_type,
            "intent": action.intent,
            "target_type": action.target_type,
            "target_id": action.target_id,
            "source": action.source,
        }
        scenario = self.core.scenarios.current(AccessContext(role=DM_HIDDEN))
        if scenario:
            facts["scenario_id"] = scenario.get("case_id", "")
            facts["current_location"] = scenario.get("current_location", "")
            facts["current_objective"] = scenario.get("current_objective", "")
        for key, value in action.details.items():
            facts[f"details.{key}"] = value
        return self.core.evaluate_event_triggers(facts, actor=action.actor_id)

    def _apply_state_update(self, action: GameAction) -> dict[str, Any] | None:
        update = action.state_update
        if action.actor_type != "character" or not update.has_changes():
            return None
        self.core.repository.update_character_current(
            action.actor_id,
            stats=update.stats,
            san=update.san,
            tags_add=update.tags_add,
            tags_remove=update.tags_remove,
            relation_changes=update.relation_changes,
            status_add=update.status_add,
            status_remove=update.status_remove,
            note=update.note or f"GameEngine action: {action.action_type}",
        )
        return {
            "actor_id": action.actor_id,
            "changes": update.to_dict(),
        }
