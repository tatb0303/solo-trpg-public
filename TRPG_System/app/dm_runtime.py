"""DM Runtime controller layer for RPG Core V13.

This layer makes DM operations explicit and auditable while staying outside
the V1-V12 core systems. It delegates to existing SessionRuntime, EventEngine,
SessionRecorder, and ParticipantRegistry APIs instead of changing their rules.
AI DM support is intentionally proposal-only and never mutates runtime state.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .event_engine import EventEngine
from .participants import ParticipantRegistry
from .permissions import DM_HIDDEN, PLAYER, PUBLIC, normalize_viewers, normalize_visibility
from .roll_check import RollCheckService
from .session_runtime import SessionRuntime
from .storage import append_jsonl, now_text


HUMAN_DM_CONTROLLER = "human_dm_controller"
AI_DM_CONTROLLER = "ai_dm_controller"

PUBLIC_NARRATION = "public_narration"
PRIVATE_DM_NOTE = "private_dm_note"
REQUEST_CHECK = "request_check"
CHECK_RESULT = "check_result"
PERFORM_CHECK = "perform_check"
LUCK_CHECK = "luck_check"
RANDOM_BUFF = "random_buff"
RANDOM_DEBUFF = "random_debuff"
PLAYER_FEEDBACK = "player_feedback"
GROUP_FEEDBACK = "group_feedback"
REQUEST_PLAYER_ACTION = "request_player_action"
EVENT_PROPOSAL = "event_proposal"
TRIGGER_EVENT = "trigger_event"
RESOLVE_EVENT = "resolve_event"
SESSION_CONTROL = "session_control"

VALID_DM_ACTION_TYPES = {
    PUBLIC_NARRATION,
    PRIVATE_DM_NOTE,
    REQUEST_CHECK,
    CHECK_RESULT,
    PERFORM_CHECK,
    LUCK_CHECK,
    RANDOM_BUFF,
    RANDOM_DEBUFF,
    PLAYER_FEEDBACK,
    GROUP_FEEDBACK,
    REQUEST_PLAYER_ACTION,
    EVENT_PROPOSAL,
    TRIGGER_EVENT,
    RESOLVE_EVENT,
    SESSION_CONTROL,
}


@dataclass(frozen=True)
class DMAction:
    participant_id: str
    session_id: str
    action_type: str
    content: str = ""
    controller_type: str = HUMAN_DM_CONTROLLER
    target_participant_id: str = ""
    target_participant_ids: list[str] = field(default_factory=list)
    target_actor_id: str = ""
    event_id: str = ""
    command: str = ""
    visibility: str = PUBLIC
    viewers: list[str] = field(default_factory=list)
    payload: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DMAction":
        action_type = str(data.get("action_type", "")).strip()
        if action_type not in VALID_DM_ACTION_TYPES:
            raise ValueError(f"invalid dm action_type: {action_type}")
        controller_type = str(data.get("controller_type", HUMAN_DM_CONTROLLER)).strip() or HUMAN_DM_CONTROLLER
        if controller_type not in {HUMAN_DM_CONTROLLER, AI_DM_CONTROLLER}:
            raise ValueError(f"invalid controller_type: {controller_type}")
        return cls(
            participant_id=str(data.get("participant_id", "")).strip(),
            session_id=str(data.get("session_id", "")).strip(),
            action_type=action_type,
            content=str(data.get("content", data.get("message", ""))).strip(),
            controller_type=controller_type,
            target_participant_id=str(data.get("target_participant_id", data.get("to_participant_id", ""))).strip(),
            target_participant_ids=[str(item).strip() for item in data.get("target_participant_ids", data.get("to_participant_ids", [])) if str(item).strip()],
            target_actor_id=str(data.get("target_actor_id", data.get("to_actor_id", ""))).strip(),
            event_id=str(data.get("event_id", "")).strip(),
            command=str(data.get("command", "")).strip(),
            visibility=normalize_visibility(data.get("visibility", PUBLIC)),
            viewers=normalize_viewers(data.get("viewers", [])),
            payload=dict(data.get("payload", {})),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "participant_id": self.participant_id,
            "session_id": self.session_id,
            "action_type": self.action_type,
            "content": self.content,
            "controller_type": self.controller_type,
            "target_participant_id": self.target_participant_id,
            "target_participant_ids": self.target_participant_ids,
            "target_actor_id": self.target_actor_id,
            "event_id": self.event_id,
            "command": self.command,
            "visibility": self.visibility,
            "viewers": self.viewers,
            "payload": self.payload,
        }


class HumanDMController:
    controller_type = HUMAN_DM_CONTROLLER

    def __init__(self, participant_id: str) -> None:
        self.participant_id = participant_id

    def action(self, session_id: str, action_type: str, content: str = "", **kwargs: Any) -> DMAction:
        return DMAction.from_dict(
            {
                "participant_id": self.participant_id,
                "session_id": session_id,
                "action_type": action_type,
                "content": content,
                "controller_type": self.controller_type,
                **kwargs,
            }
        )


class MockAIDMController(HumanDMController):
    controller_type = AI_DM_CONTROLLER

    def propose(self, session_id: str, content: str, payload: dict[str, Any] | None = None) -> DMAction:
        return self.action(session_id, EVENT_PROPOSAL, content, payload=payload or {})


class DMRuntime:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.participants = ParticipantRegistry(root)
        self.runtime = SessionRuntime(root)
        self.events = EventEngine(root)
        self.rolls = RollCheckService(root)
        self.log_path = root / "sessions" / "dm_runtime_log.jsonl"

    def execute(self, action_data: dict[str, Any]) -> dict[str, Any]:
        action = DMAction.from_dict(action_data)
        self._validate_dm(action)
        if action.controller_type == AI_DM_CONTROLLER and action.action_type != EVENT_PROPOSAL:
            state = self.runtime._get_state(action.session_id)
            if state.get("dm_mode", "human") != "ai" or state.get("active_dm_id", "") != action.participant_id:
                raise PermissionError("AI DM can execute DM Runtime only when it is the active DM in ai mode")
        result = self._execute(action)
        self._log(action, result)
        return {
            "schema_version": "rpg_dm_runtime_v13",
            "accepted": True,
            "action": action.to_dict(),
            "result": result,
        }

    def propose_ai(self, participant_id: str, session_id: str, content: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        controller = MockAIDMController(participant_id)
        return self.execute(controller.propose(session_id, content, payload).to_dict())

    def log(self, session_id: str = "") -> list[dict[str, Any]]:
        rows = []
        if self.log_path.exists():
            from .storage import read_jsonl

            rows = read_jsonl(self.log_path)
        if session_id:
            rows = [item for item in rows if str(item.get("session_id", "")) == str(session_id)]
        return rows

    def _validate_dm(self, action: DMAction) -> None:
        if not action.session_id:
            raise ValueError("session_id is required")
        if not action.participant_id:
            raise ValueError("participant_id is required")
        if not self.participants.is_dm(action.participant_id):
            raise PermissionError("only DM participants can use DM Runtime")
        state = self.runtime._get_state(action.session_id)
        if action.participant_id not in state.get("participants", []):
            raise ValueError(f"DM participant is not in session: {action.participant_id}")
        if state.get("status") == "ended":
            raise ValueError(f"session is ended: {action.session_id}")

    def _execute(self, action: DMAction) -> dict[str, Any]:
        if action.action_type == PUBLIC_NARRATION:
            return self._record_session(action, "dm_public_narration", PUBLIC, [], {"message": action.content})
        if action.action_type == PRIVATE_DM_NOTE:
            return self._record_session(action, "dm_private_note", DM_HIDDEN, [], {"note": action.content})
        if action.action_type == REQUEST_CHECK:
            payload = {"message": action.content, "requested_check": dict(action.payload.get("requested_check", action.payload))}
            return self._record_session(action, "dm_check_request", PLAYER, self._target_viewers(action), payload)
        if action.action_type == CHECK_RESULT:
            payload = {"message": action.content, "check_result": dict(action.payload)}
            return self._record_session(action, "dm_check_result", PLAYER, self._target_viewers(action), payload)
        if action.action_type == PERFORM_CHECK:
            return self.rolls.perform_check(
                session_id=action.session_id,
                actor_id=str(action.payload.get("actor_id", action.target_actor_id)),
                stat=str(action.payload.get("stat", "")),
                situational_modifier=int(action.payload.get("situational_modifier", 0) or 0),
                purpose=action.content,
                visibility=action.visibility or PLAYER,
                dm_participant_id=action.participant_id,
                queue_id=str(action.payload.get("queue_id", "")),
            )
        if action.action_type == LUCK_CHECK:
            return self.rolls.luck_check(
                session_id=action.session_id,
                actor_id=str(action.payload.get("actor_id", action.target_actor_id)),
                purpose=action.content,
                dm_participant_id=action.participant_id,
                visibility=action.visibility or PLAYER,
                queue_id=str(action.payload.get("queue_id", "")),
            )
        if action.action_type == RANDOM_BUFF:
            return self.rolls.random_status("Buff", action.session_id, action.participant_id, action.visibility or DM_HIDDEN)
        if action.action_type == RANDOM_DEBUFF:
            return self.rolls.random_status("Debuff", action.session_id, action.participant_id, action.visibility or DM_HIDDEN)
        if action.action_type == PLAYER_FEEDBACK:
            return self._record_session(action, "dm_feedback", PLAYER, self._target_viewers(action), self._target_payload(action, "single"))
        if action.action_type == GROUP_FEEDBACK:
            return self._record_session(action, "dm_feedback", PLAYER, self._group_viewers(action), self._target_payload(action, "group"))
        if action.action_type == REQUEST_PLAYER_ACTION:
            payload = self._target_payload(action, "single")
            payload["request"] = action.payload
            return self._record_session(action, "dm_player_action_request", PLAYER, self._target_viewers(action), payload)
        if action.action_type == EVENT_PROPOSAL:
            return self._record_session(action, "dm_event_proposal", DM_HIDDEN, [], {"proposal": action.content, "payload": action.payload})
        if action.action_type == TRIGGER_EVENT:
            event = self.events.trigger_event(action.event_id, source="dm_runtime", facts=action.payload.get("facts", {}), effects=action.payload.get("effects", {}), actor=action.participant_id, viewers_override=action.payload.get("viewers"))
            audit = self._record_session(action, "dm_event_triggered", DM_HIDDEN, [], {"event_id": action.event_id, "message": action.content})
            return {**audit, "operation": TRIGGER_EVENT, "event": event}
        if action.action_type == RESOLVE_EVENT:
            event = self.events.resolve_event(action.event_id, effects=action.payload.get("effects", {}), actor=action.participant_id, note=action.content)
            audit = self._record_session(action, "dm_event_resolved", DM_HIDDEN, [], {"event_id": action.event_id, "message": action.content})
            return {**audit, "operation": RESOLVE_EVENT, "event": event}
        if action.action_type == SESSION_CONTROL:
            session = self._session_control(action)
            audit = self._record_session(action, "dm_session_control", DM_HIDDEN, [], {"command": action.command, "message": action.content})
            return {**audit, "operation": SESSION_CONTROL, "session": session}
        raise ValueError(f"unsupported dm action_type: {action.action_type}")

    def _record_session(self, action: DMAction, entry_type: str, visibility: str, viewers: list[str], payload: dict[str, Any]) -> dict[str, Any]:
        full_payload = {
            **payload,
            "dm_action_type": action.action_type,
            "controller_type": action.controller_type,
            "target_participant_id": action.target_participant_id,
            "target_participant_ids": action.target_participant_ids,
            "target_actor_id": action.target_actor_id,
        }
        self.runtime.sessions.record(
            action.session_id,
            entry_type,
            full_payload,
            visibility=visibility,
            viewers=viewers,
            actor=action.participant_id,
        )
        return {"operation": entry_type, "visibility": visibility, "viewers": viewers, "payload": full_payload}

    def _session_control(self, action: DMAction) -> dict[str, Any]:
        if action.command == "start":
            return self.runtime.start_session(action.session_id)
        if action.command == "pause":
            return self.runtime.pause_session(action.session_id)
        if action.command == "end":
            return self.runtime.end_session(action.session_id)
        if action.command == "next_turn":
            return self.runtime.next_turn(action.session_id)
        if action.command == "status":
            return self.runtime.load_session(action.session_id)
        raise ValueError("session control command must be start, pause, end, next_turn, or status")

    def _target_payload(self, action: DMAction, delivery: str) -> dict[str, Any]:
        return {
            "to_participant_id": action.target_participant_id,
            "to_participant_ids": action.target_participant_ids,
            "to_actor_id": action.target_actor_id,
            "message": action.content,
            "delivery": delivery,
        }

    def _target_viewers(self, action: DMAction) -> list[str]:
        if action.target_actor_id:
            return [action.target_actor_id]
        if action.target_participant_id:
            target = self.participants.get(action.target_participant_id)
            return list(target.controlled_character_ids[:1])
        return normalize_viewers(action.viewers)

    def _group_viewers(self, action: DMAction) -> list[str]:
        viewers: list[str] = []
        target_ids = action.target_participant_ids or [
            item
            for item in self.runtime._get_state(action.session_id).get("participants", [])
            if self.participants.get(str(item)).participant_type == "human_player"
        ]
        for participant_id in target_ids:
            target = self.participants.get(str(participant_id))
            viewers.extend(target.controlled_character_ids[:1])
        return list(dict.fromkeys(viewers))

    def _log(self, action: DMAction, result: dict[str, Any]) -> None:
        visibility = str(result.get("visibility", action.visibility))
        append_jsonl(
            self.log_path,
            {
                "time": now_text(),
                "session_id": action.session_id,
                "participant_id": action.participant_id,
                "controller_type": action.controller_type,
                "dm_action_type": action.action_type,
                "scope": {
                    "target_participant_id": action.target_participant_id,
                    "target_participant_ids": action.target_participant_ids,
                    "target_actor_id": action.target_actor_id,
                    "event_id": action.event_id,
                    "command": action.command,
                },
                "visibility": visibility,
                "public": visibility == PUBLIC,
                "result_operation": result.get("operation", ""),
            },
        )
