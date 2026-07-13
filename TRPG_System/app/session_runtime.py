"""Session Runtime layer for RPG Core V10.

This module adds runnable session state, turn management, action queueing, and
replay views around the existing append-only SessionRecorder. It does not alter
GameEngine, ParticipantRegistry, rules, events, AI runtime, or retrieval logic.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .participants import ParticipantRegistry
from .sessions import SessionRecorder
from .storage import now_text, read_json, transactional_json, write_json


RUNNING = "running"
PAUSED = "paused"
ENDED = "ended"
VALID_SESSION_STATUS = {RUNNING, PAUSED, ENDED}
WAITING_QUEUE_STATUSES = {"queued", "awaiting_dm_review"}


class SessionRuntime:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.sessions = SessionRecorder(root)
        self.participants = ParticipantRegistry(root)
        self.runtime_path = root / "sessions" / "runtime_sessions.json"

    def ensure(self) -> None:
        self.sessions.ensure()
        if not self.runtime_path.exists():
            write_json(
                self.runtime_path,
                {
                    "schema_version": "rpg_session_runtime_v10",
                    "sessions": [],
                    "created_at": now_text(),
                    "updated_at": now_text(),
                },
            )

    @transactional_json("runtime_path")
    def create_session(self, title: str = "", scenario_id: str = "", participants: list[str] | None = None) -> dict[str, Any]:
        self.ensure()
        participant_ids = [str(item).strip() for item in participants or [] if str(item).strip()]
        for participant_id in participant_ids:
            self.participants.get(participant_id)
        session_id = self.sessions.start_session(title, participant_ids, "Created by SessionRuntime V10")
        state = {
            "session_id": session_id,
            "title": title or f"Session {session_id}",
            "scenario_id": scenario_id,
            "participants": participant_ids,
            "status": PAUSED,
            "current_round": 1,
            "current_turn": participant_ids[0] if participant_ids else "",
            "created_at": now_text(),
            "updated_at": now_text(),
            "turn_history": [],
            "action_queue": [],
            "participant_locations": {},
        }
        data = self._runtime()
        data["sessions"].append(state)
        self._save_runtime(data)
        self.sessions.record(session_id, "runtime_session_created", {"runtime_state": self._public_state(state)}, actor="SessionRuntime")
        return self._public_state(state)

    def load_session(self, session_id: str) -> dict[str, Any]:
        return self._public_state(self._get_state(session_id))

    @transactional_json("runtime_path")
    def start_session(self, session_id: str) -> dict[str, Any]:
        state = self._get_state(session_id)
        if state.get("status") == ENDED:
            raise ValueError(f"session is ended: {session_id}")
        state["status"] = RUNNING
        state["updated_at"] = now_text()
        self._replace_state(state)
        self.sessions.record(session_id, "runtime_session_started", {"status": RUNNING}, actor="SessionRuntime")
        return self._public_state(state)

    @transactional_json("runtime_path")
    def pause_session(self, session_id: str) -> dict[str, Any]:
        state = self._get_state(session_id)
        if state.get("status") == ENDED:
            raise ValueError(f"session is ended: {session_id}")
        state["status"] = PAUSED
        state["updated_at"] = now_text()
        self._replace_state(state)
        self.sessions.record(session_id, "runtime_session_paused", {"status": PAUSED}, actor="SessionRuntime")
        return self._public_state(state)

    @transactional_json("runtime_path")
    def end_session(self, session_id: str) -> dict[str, Any]:
        state = self._get_state(session_id)
        if state.get("status") == ENDED:
            return self._public_state(state)
        released_bindings: list[dict[str, str]] = []
        for participant_id in state.get("participants", []):
            participant = self.participants.get(str(participant_id))
            if participant.participant_type not in {"human_player", "ai_player"}:
                continue
            for character_id in list(participant.controlled_character_ids):
                self.participants.unbind_character(participant.participant_id, character_id)
                released_bindings.append({"participant_id": participant.participant_id, "character_id": character_id})
        state["status"] = ENDED
        state["ended_at"] = now_text()
        state["released_character_bindings"] = released_bindings
        state["updated_at"] = now_text()
        self._replace_state(state)
        self.sessions.record(session_id, "runtime_session_ended", {"status": ENDED}, actor="SessionRuntime")
        self.sessions.close_session(session_id, "Ended by SessionRuntime")
        from .session_archive import SessionArchiveService
        SessionArchiveService(self.root).create_archive(session_id)
        return self._public_state(self._get_state(session_id))

    def archive_for_participant(self, session_id: str, participant_id: str) -> dict[str, Any]:
        state = self._get_state(session_id)
        if participant_id not in state.get("participants", []):
            raise PermissionError("participant is not a member of this session")
        hidden = [str(value) for value in state.get("hidden_for_participants", []) if str(value)]
        if participant_id not in hidden:
            hidden.append(participant_id)
        state["hidden_for_participants"] = hidden
        state["updated_at"] = now_text()
        self._replace_state(state)
        self.sessions.archive_session(session_id, participant_id)
        return self._public_state(state)

    @transactional_json("runtime_path")
    def delete_session(self, session_id: str) -> dict[str, Any]:
        state = self._get_state(session_id)
        data = self._runtime()
        data["sessions"] = [item for item in data.get("sessions", []) if str(item.get("session_id")) != str(session_id)]
        self._save_runtime(data)
        record = self.sessions.delete_session(session_id)
        return {"session": self._public_state(state), "record": record, "deleted": True}

    @transactional_json("runtime_path")
    def add_participant(self, session_id: str, participant_id: str) -> dict[str, Any]:
        self.participants.get(participant_id)
        state = self._get_state(session_id)
        if participant_id not in state.setdefault("participants", []):
            state["participants"].append(participant_id)
        if not state.get("current_turn"):
            state["current_turn"] = participant_id
        state["updated_at"] = now_text()
        self._replace_state(state)
        self.sessions.record(session_id, "runtime_participant_added", {"participant_id": participant_id}, actor="SessionRuntime")
        return self._public_state(state)

    @transactional_json("runtime_path")
    def remove_inactive_ai_dm(self, session_id: str, participant_id: str, replacement_id: str) -> dict[str, Any]:
        participant = self.participants.get(participant_id)
        if participant.participant_type != "ai_dm":
            raise ValueError("only an inactive ai_dm can be retired from a Session")
        state = self._get_state(session_id)
        if str(state.get("active_dm_id", "")) == participant_id:
            raise ValueError("active AI DM must be replaced before retirement")
        state["participants"] = [item for item in state.get("participants", []) if str(item) != participant_id]
        state.setdefault("participant_locations", {}).pop(participant_id, None)
        if state.get("current_turn") == participant_id:
            state["current_turn"] = next((str(item) for item in state.get("participants", [])
                if self.participants.get(str(item)).participant_type in {"human_player", "ai_player"}), replacement_id)
        state["updated_at"] = now_text()
        self._replace_state(state)
        self.sessions.record(session_id, "runtime_ai_dm_replaced", {
            "previous_ai_dm_id": participant_id, "replacement_ai_dm_id": replacement_id,
        }, visibility="dm_hidden", actor=replacement_id)
        return self._public_state(state)

    def participant_location(self, session_id: str, participant_id: str) -> dict[str, str]:
        state = self._get_state(session_id)
        raw = dict(state.get("participant_locations", {})).get(participant_id, {})
        if not isinstance(raw, dict):
            return {"location_id": "", "name": ""}
        return {"location_id": str(raw.get("location_id", "")), "name": str(raw.get("name", ""))}

    def location_snapshot(self, session_id: str, participant_id: str) -> dict[str, Any]:
        state = self._get_state(session_id)
        location = self.participant_location(session_id, participant_id)
        colocated: list[str] = []
        if location.get("location_id"):
            for other_id in state.get("participants", []):
                other_id = str(other_id)
                if self.participant_location(session_id, other_id).get("location_id") == location["location_id"]:
                    colocated.append(other_id)
        return {**location, "participant_ids": colocated}

    @transactional_json("runtime_path")
    def set_participant_location(
        self, session_id: str, participant_id: str, location_id: str, name: str, dm_participant_id: str,
    ) -> dict[str, Any]:
        state = self._get_state(session_id)
        if participant_id not in state.get("participants", []):
            raise ValueError(f"participant is not in session: {participant_id}")
        previous = self.participant_location(session_id, participant_id)
        location = {"location_id": str(location_id).strip(), "name": str(name).strip()}
        if not location["location_id"] or not location["name"]:
            raise ValueError("location_id and location name are required")
        state.setdefault("participant_locations", {})[participant_id] = location
        state["updated_at"] = now_text()
        self._replace_state(state)
        participant = self.participants.get(participant_id)
        viewers = list(participant.controlled_character_ids)
        self.sessions.record(session_id, "player_location_changed", {
            "participant_id": participant_id, "previous_location": previous, "location": location,
        }, visibility="player", viewers=viewers, actor=dm_participant_id)
        return location

    @transactional_json("runtime_path")
    def set_active_dm(self, session_id: str, participant_id: str) -> dict[str, Any]:
        participant = self.participants.get(participant_id)
        if participant.participant_type not in {"human_dm", "ai_dm"}:
            raise ValueError("active DM must be a human_dm or ai_dm participant")
        state = self._get_state(session_id)
        if participant_id not in state.get("participants", []):
            raise ValueError(f"DM participant is not in session: {participant_id}")
        state["active_dm_id"] = participant_id
        state["dm_mode"] = "ai" if participant.participant_type == "ai_dm" else "human"
        state["updated_at"] = now_text()
        self._replace_state(state)
        self.sessions.record(session_id, "runtime_active_dm_changed", {"active_dm_id": participant_id, "dm_mode": state["dm_mode"]}, visibility="dm_hidden", actor=participant_id)
        return self._public_state(state)

    @transactional_json("runtime_path")
    def set_current_actor(self, session_id: str, participant_id: str) -> dict[str, Any]:
        state = self._get_state(session_id)
        if participant_id not in state.get("participants", []):
            raise ValueError(f"participant is not in session: {participant_id}")
        state["current_turn"] = participant_id
        state["updated_at"] = now_text()
        self._replace_state(state)
        self.sessions.record(session_id, "runtime_turn_set", {"current_turn": participant_id}, actor="SessionRuntime")
        return self._public_state(state)

    @transactional_json("runtime_path")
    def next_turn(self, session_id: str) -> dict[str, Any]:
        state = self._get_state(session_id)
        participants = list(state.get("participants", []))
        if not participants:
            state["current_turn"] = ""
        else:
            current = str(state.get("current_turn", ""))
            index = participants.index(current) if current in participants else -1
            next_index = (index + 1) % len(participants)
            if index >= 0 and next_index == 0:
                state["current_round"] = int(state.get("current_round", 1) or 1) + 1
            state["current_turn"] = participants[next_index]
        state["updated_at"] = now_text()
        self._replace_state(state)
        self.sessions.record(
            session_id,
            "runtime_turn_advanced",
            {"current_round": state.get("current_round"), "current_turn": state.get("current_turn")},
            actor="SessionRuntime",
        )
        return self._public_state(state)

    @transactional_json("runtime_path")
    def complete_action(self, session_id: str, participant_id: str = "") -> dict[str, Any]:
        state = self._get_state(session_id)
        actor = participant_id or str(state.get("current_turn", ""))
        state.setdefault("turn_history", []).append({"time": now_text(), "participant_id": actor, "round": state.get("current_round")})
        self._replace_state(state)
        self.sessions.record(session_id, "runtime_action_completed", {"participant_id": actor}, actor="SessionRuntime")
        return self.next_turn(session_id)

    def waiting_actions(self, session_id: str) -> list[dict[str, Any]]:
        state = self._get_state(session_id)
        return [dict(item) for item in state.get("action_queue", []) if item.get("status") in WAITING_QUEUE_STATUSES]

    @transactional_json("runtime_path")
    def enqueue_action(self, session_id: str, action_request: dict[str, Any], initial_status: str = "queued") -> dict[str, Any]:
        state = self._get_state(session_id)
        if state.get("status") != RUNNING:
            raise ValueError(f"session is not running: {session_id}")
        participant_id = str(action_request.get("participant_id", ""))
        if participant_id not in state.get("participants", []):
            raise ValueError(f"participant is not in session: {participant_id}")
        queue = state.setdefault("action_queue", [])
        queue_id = f"q{len(queue) + 1:04d}"
        queued = {
            "queue_id": queue_id,
            "session_id": session_id,
            "participant_id": participant_id,
            "status": initial_status if initial_status in WAITING_QUEUE_STATUSES else "queued",
            "created_at": now_text(),
            "processed_at": "",
            "action_request": dict(action_request),
            "result": None,
        }
        queued["action_request"]["session_id"] = session_id
        queue.append(queued)
        state["updated_at"] = now_text()
        self._replace_state(state)
        participant = self.participants.get(participant_id)
        self.sessions.record(
            session_id, "runtime_action_queued", {"queue_id": queue_id, "participant_id": participant_id},
            visibility="player", viewers=list(participant.controlled_character_ids), actor="SessionRuntime",
        )
        return dict(queued)

    def queue_item(self, session_id: str, queue_id: str) -> dict[str, Any]:
        state = self._get_state(session_id)
        for item in state.get("action_queue", []):
            if str(item.get("queue_id", "")) == str(queue_id):
                return dict(item)
        raise ValueError(f"queue item not found: {queue_id}")

    @transactional_json("runtime_path")
    def process_action(self, session_id: str, queue_id: str, resolution: dict[str, Any] | None = None) -> dict[str, Any]:
        state = self._get_state(session_id)
        if state.get("status") == ENDED:
            raise ValueError(f"session is ended: {session_id}")
        target = next((item for item in state.setdefault("action_queue", []) if str(item.get("queue_id", "")) == str(queue_id)), None)
        if target is None:
            raise ValueError(f"queue item not found: {queue_id}")
        if target.get("status") in {"processed", "rejected"}:
            return {"processed": target.get("status") == "processed", "idempotent": True, "queue_item": dict(target), "result": target.get("result") or {}}
        if target.get("status") not in WAITING_QUEUE_STATUSES | {"resolving"}:
            raise ValueError(f"queue item cannot be processed from status: {target.get('status')}")
        request = dict(target.get("action_request", {}))
        request["session_id"] = session_id
        result = self.participants.submit_action(request)
        target["status"] = "processed" if result.get("accepted") else "rejected"
        target["processed_at"] = now_text()
        target["result"] = result
        target["resolution"] = dict(resolution or {})
        state["updated_at"] = now_text()
        self._replace_state(state)
        participant = self.participants.get(str(request.get("participant_id", "")))
        self.sessions.record(session_id, "runtime_action_processed", {
            "queue_id": queue_id,
            "accepted": bool(result.get("accepted")),
            "reason_code": result.get("reason_code", ""),
            "resolution": dict(resolution or {}),
        }, visibility="player", viewers=list(participant.controlled_character_ids), actor="SessionRuntime")
        if result.get("accepted"):
            self.complete_action(session_id, str(request.get("participant_id", "")))
        return {"processed": True, "idempotent": False, "queue_item": dict(target), "result": result}

    @transactional_json("runtime_path")
    def reject_action(self, session_id: str, queue_id: str, reason: str, dm_participant_id: str) -> dict[str, Any]:
        state = self._get_state(session_id)
        target = next((item for item in state.setdefault("action_queue", []) if str(item.get("queue_id", "")) == str(queue_id)), None)
        if target is None:
            raise ValueError(f"queue item not found: {queue_id}")
        if target.get("status") in {"processed", "rejected"}:
            return {"rejected": target.get("status") == "rejected", "idempotent": True, "queue_item": dict(target)}
        target["status"] = "rejected"
        target["processed_at"] = now_text()
        target["result"] = {"accepted": False, "reason_code": "dm_rejected", "message": reason}
        target["resolution"] = {"type": "reject", "reason": reason, "dm_participant_id": dm_participant_id}
        state["updated_at"] = now_text()
        self._replace_state(state)
        participant = self.participants.get(str(target.get("participant_id", "")))
        self.sessions.record(session_id, "runtime_action_rejected", {
            "queue_id": queue_id, "participant_id": target.get("participant_id", ""), "reason": reason,
        }, visibility="player", viewers=list(participant.controlled_character_ids), actor=dm_participant_id)
        return {"rejected": True, "idempotent": False, "queue_item": dict(target)}

    @transactional_json("runtime_path")
    def process_next_action(self, session_id: str) -> dict[str, Any]:
        state = self._get_state(session_id)
        if state.get("status") == ENDED:
            raise ValueError(f"session is ended: {session_id}")
        queue = state.setdefault("action_queue", [])
        target: dict[str, Any] | None = None
        for item in queue:
            if item.get("status") == "queued":
                target = item
                break
        if target is None:
            return {"processed": False, "message": "no queued actions", "session": self._public_state(state)}
        return self.process_action(session_id, str(target.get("queue_id", "")))

    def replay(self, session_id: str) -> dict[str, Any]:
        entries = self.sessions.read_session(session_id)
        replay_types = {
            "action_received",
            "action_completed",
            "check_requested",
            "event_triggered",
            "runtime_action_queued",
            "runtime_action_processed",
            "runtime_turn_advanced",
            "runtime_session_started",
            "runtime_session_created",
            "narration",
            "dm_narration",
            "player_location_changed",
            "player_action_shared",
        }
        records = [
            {
                "time": item.get("time", ""),
                "type": item.get("entry_type", ""),
                "actor": item.get("actor", ""),
                "visibility": item.get("visibility", ""),
                "viewers": item.get("viewers", []),
                "payload": item.get("payload", {}),
            }
            for item in entries
            if item.get("entry_type") in replay_types or "action" in str(item.get("entry_type", ""))
        ]
        return {"schema_version": "rpg_session_replay_v10", "session_id": session_id, "records": records}

    def _runtime(self) -> dict[str, Any]:
        self.ensure()
        data = read_json(self.runtime_path, {"schema_version": "rpg_session_runtime_v10", "sessions": []})
        data.setdefault("schema_version", "rpg_session_runtime_v10")
        data.setdefault("sessions", [])
        return data

    def _save_runtime(self, data: dict[str, Any]) -> None:
        data["updated_at"] = now_text()
        write_json(self.runtime_path, data)

    def _get_state(self, session_id: str) -> dict[str, Any]:
        for state in self._runtime().get("sessions", []):
            if str(state.get("session_id")) == str(session_id):
                return dict(state)
        raise ValueError(f"runtime session not found: {session_id}")

    def _replace_state(self, state: dict[str, Any]) -> None:
        data = self._runtime()
        replaced = False
        for index, item in enumerate(data.get("sessions", [])):
            if str(item.get("session_id")) == str(state.get("session_id")):
                data["sessions"][index] = state
                replaced = True
                break
        if not replaced:
            data.setdefault("sessions", []).append(state)
        self._save_runtime(data)

    def _public_state(self, state: dict[str, Any]) -> dict[str, Any]:
        copied = dict(state)
        copied["queued_actions"] = len([item for item in copied.get("action_queue", []) if item.get("status") == "queued"])
        return copied


class TurnManager:
    def __init__(self, runtime: SessionRuntime) -> None:
        self.runtime = runtime

    def set_current_actor(self, session_id: str, participant_id: str) -> dict[str, Any]:
        return self.runtime.set_current_actor(session_id, participant_id)

    def start_next_round(self, session_id: str) -> dict[str, Any]:
        state = self.runtime._get_state(session_id)
        state["current_round"] = int(state.get("current_round", 1) or 1) + 1
        participants = list(state.get("participants", []))
        state["current_turn"] = participants[0] if participants else ""
        state["updated_at"] = now_text()
        self.runtime._replace_state(state)
        self.runtime.sessions.record(
            session_id,
            "runtime_round_started",
            {"current_round": state.get("current_round"), "current_turn": state.get("current_turn")},
            actor="TurnManager",
        )
        return self.runtime._public_state(state)

    def complete_action(self, session_id: str, participant_id: str = "") -> dict[str, Any]:
        return self.runtime.complete_action(session_id, participant_id)

    def waiting_actions(self, session_id: str) -> list[dict[str, Any]]:
        return self.runtime.waiting_actions(session_id)


class ActionQueue:
    def __init__(self, runtime: SessionRuntime) -> None:
        self.runtime = runtime

    def enqueue(self, session_id: str, action_request: dict[str, Any], initial_status: str = "queued") -> dict[str, Any]:
        return self.runtime.enqueue_action(session_id, action_request, initial_status)

    def process_next(self, session_id: str) -> dict[str, Any]:
        return self.runtime.process_next_action(session_id)

    def waiting(self, session_id: str) -> list[dict[str, Any]]:
        return self.runtime.waiting_actions(session_id)
