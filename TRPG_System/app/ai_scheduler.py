"""Session-scoped, idempotent AI response scheduling.

One human-originated event may produce one ordered AI response round. AI output
never recursively starts another round and all player actions still pass through
SessionRuntime -> ActionQueue -> ParticipantRegistry.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .ai_runtime import AIRuntime
from .participants import AI_DM, AI_PLAYER, ParticipantRegistry
from .session_runtime import RUNNING, SessionRuntime
from .storage import now_text, read_json, write_json


class AISessionScheduler:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.runtime = SessionRuntime(root)
        self.participants = ParticipantRegistry(root)
        self.ai = AIRuntime(root)
        self.path = root / "ai" / "trigger_records.json"

    def run_round(self, session_id: str, source_event: dict[str, Any]) -> dict[str, Any]:
        state = self.runtime._get_state(session_id)
        if state.get("status") != RUNNING:
            return {"scheduled": False, "reason": "session_not_running", "results": []}
        source = self._source(source_event)
        ai_ids = []
        for participant_id in state.get("participants", []):
            participant = self.participants.get(str(participant_id))
            if participant.participant_type in {AI_PLAYER, AI_DM}:
                ai_ids.append(participant.participant_id)
        prior: list[dict[str, Any]] = []
        results = []
        for participant_id in ai_ids:
            key = f"{session_id}:{source['event_id']}:{participant_id}"
            existing = self._find(key)
            if existing and existing.get("status") in {"completed", "blocked", "skipped"}:
                results.append(dict(existing)); continue
            participant = self.participants.get(participant_id)
            if participant.participant_type == AI_PLAYER and not participant.controlled_character_ids:
                results.append(self._save(key, source, participant_id, "skipped", {"reason": "ai_player_has_no_character"})); continue
            if participant.participant_type == AI_DM and (state.get("active_dm_id") != participant_id or state.get("dm_mode") != "ai"):
                results.append(self._save(key, source, participant_id, "skipped", {"reason": "ai_dm_not_active"})); continue
            event_context = {**source, "prior_ai_results": prior}
            self._save(key, source, participant_id, "running", {"attempts": int((existing or {}).get("attempts", 0)) + 1})
            try:
                if participant.participant_type == AI_PLAYER:
                    result = self.ai.run_ai_player_turn(participant_id, session_id=session_id, runtime_event=event_context)
                else:
                    result = self.ai.run_ai_dm_response(participant_id, session_id=session_id, runtime_event=event_context)
                status = "completed" if result.get("accepted") else "blocked"
                parsed = dict(result.get("parsed_response", {}))
                summary = {
                    "accepted": bool(result.get("accepted")),
                    "response_type": parsed.get("response_type", ""),
                    "text": str(parsed.get("text", parsed.get("parsed", {}).get("intent", "")))[:500],
                    "error_code": parsed.get("error_code", ""),
                    "message": parsed.get("message", result.get("message", "")),
                    "raw_preview": str(result.get("provider_result", {}).get("content", ""))[:1000],
                }
                row = self._save(key, source, participant_id, status, summary)
                prior.append({"participant_id": participant_id, **summary})
                results.append(row)
                self.runtime.sessions.record(session_id, "ai_trigger_result", row, visibility="dm_hidden", actor=participant_id)
            except Exception as exc:
                row = self._save(key, source, participant_id, "blocked", {"error_code": exc.__class__.__name__, "message": str(exc)})
                results.append(row)
                self.runtime.sessions.record(session_id, "ai_trigger_result", row, visibility="dm_hidden", actor=participant_id)
        return {"scheduled": bool(ai_ids), "source_event_id": source["event_id"], "results": results}

    def records(self, session_id: str) -> list[dict[str, Any]]:
        return [dict(item) for item in self._data().get("records", []) if str(item.get("session_id")) == str(session_id)]

    def delete_session(self, session_id: str) -> None:
        data = self._data()
        data["records"] = [item for item in data.get("records", []) if str(item.get("session_id")) != str(session_id)]
        self._write(data)

    def _source(self, event: dict[str, Any]) -> dict[str, Any]:
        normalized = json.dumps(event, ensure_ascii=False, sort_keys=True, default=str)
        event_id = str(event.get("event_id", "")) or hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]
        return {"event_id": event_id, "event_type": str(event.get("event_type", "human_event")), "actor": str(event.get("actor", "")), "payload": dict(event.get("payload", {}))}

    def _data(self) -> dict[str, Any]:
        return read_json(self.path, {"schema_version": "rpg_ai_trigger_records_v1", "records": []})

    def _find(self, key: str) -> dict[str, Any] | None:
        return next((dict(item) for item in self._data().get("records", []) if item.get("trigger_key") == key), None)

    def _save(self, key: str, source: dict[str, Any], participant_id: str, status: str, detail: dict[str, Any]) -> dict[str, Any]:
        data = self._data(); stamp = now_text()
        row = next((item for item in data.get("records", []) if item.get("trigger_key") == key), None)
        if row is None:
            row = {"trigger_key": key, "session_id": key.split(":", 1)[0], "source_event_id": source["event_id"], "participant_id": participant_id, "created_at": stamp}
            data.setdefault("records", []).append(row)
        row.update({"status": status, "updated_at": stamp, **detail})
        self._write(data)
        return dict(row)

    def _write(self, data: dict[str, Any]) -> None:
        data["updated_at"] = now_text(); write_json(self.path, data)
