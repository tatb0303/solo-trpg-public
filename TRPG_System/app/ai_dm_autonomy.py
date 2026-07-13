"""Autonomous AI DM loop with strict decisions and validated tool execution."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .aftermath import AftermathManager
from .ai_runtime import AIRuntime
from .case_manager import CaseManager
from .event_engine import EventEngine
from .dm_runtime import (AI_DM_CONTROLLER, EVENT_PROPOSAL, GROUP_FEEDBACK, PERFORM_CHECK,
    PLAYER_FEEDBACK, PUBLIC_NARRATION, RANDOM_BUFF, RANDOM_DEBUFF, REQUEST_PLAYER_ACTION,
    RESOLVE_EVENT, SESSION_CONTROL, TRIGGER_EVENT, DMRuntime)
from .participants import AI_DM, ParticipantRegistry
from .permissions import AccessContext, DM_HIDDEN
from .repository import TRPGRepository
from .roll_check import RollCheckService
from .rule_snapshots import RuleSnapshotStore
from .session_runtime import ENDED, PAUSED, RUNNING, SessionRuntime
from .session_room import SessionRoomService
from .storage import now_text, read_json, read_jsonl, write_json

MAX_STEPS = 3
ALLOWED_DECISIONS = {"public_narration", "private_feedback", "group_feedback", "request_player_action",
    "perform_check", "random_status", "create_event", "trigger_event", "resolve_event", "apply_character_change",
    "apply_world_change", "conclude_session", "wait_for_players"}
ALLOWED_STATS = {"STR", "DEX", "OBS", "IDEA", "WILL", "SOC", "TALENT"}
OUTCOME_INFORMATION_POLICY = {
    "critical_success": {"allowed_effects": ["truth", "extra_truth"], "rule": "Reveal truthful information obtainable by the action and optionally an extra truthful clue or benefit; never contradict established hidden truth."},
    "success": {"allowed_effects": ["truth"], "rule": "Reveal truthful information normally obtainable by this action, limited by the action, character ability, and scene; do not expose unreached core truth."},
    "failure": {"allowed_effects": ["no_result", "ambiguous", "cost"], "rule": "Do not reveal success-only key truth and do not disguise failure as success. Give no finding, insufficient or ambiguous observations, or a logical cost; never invent a definite false clue."},
    "critical_failure": {"allowed_effects": ["misinformation", "severe_cost", "no_result"], "rule": "A logical false lead, serious cost, or no result is allowed, but established world truth must not be rewritten."},
}


class AutonomousDM:
    def __init__(self, root: Path, ai_runtime: AIRuntime | None = None) -> None:
        self.root = root; self.runtime = SessionRuntime(root); self.participants = ParticipantRegistry(root)
        self.ai = ai_runtime or AIRuntime(root); self.dm = DMRuntime(root); self.rolls = RollCheckService(root)
        self.events = EventEngine(root)
        self.cases = CaseManager(root)
        self.rooms = SessionRoomService(root)
        self.repo = TRPGRepository(root); self.aftermath = AftermathManager(root); self.rules = RuleSnapshotStore(root)
        self.path = root / "ai" / "dm_autonomy.json"

    def run(self, session_id: str, source_event: dict[str, Any]) -> dict[str, Any]:
        state = self.runtime._get_state(session_id)
        if state.get("status") != RUNNING:
            return {"accepted": False, "reason": "session_not_running", "steps": []}
        ai_dm_id = str(state.get("active_dm_id", ""))
        if state.get("dm_mode") != "ai" or not ai_dm_id:
            return {"accepted": False, "reason": "autonomous_ai_dm_not_active", "steps": []}
        participant = self.participants.get(ai_dm_id)
        if participant.participant_type != AI_DM or ai_dm_id not in state.get("participants", []):
            return {"accepted": False, "reason": "active_ai_dm_not_in_session", "steps": []}
        if state.get("scenario_id"):
            try: self.cases.sync_events(str(state.get("scenario_id")))
            except ValueError: pass
        source = self._source(source_event); trigger_key = f"{session_id}:{source['event_id']}:{ai_dm_id}"
        existing = self._find(trigger_key)
        if existing and existing.get("status") in {"completed", "blocked", "forced_wait"}:
            return dict(existing)
        required_check = self._required_check(source)
        existing_check = self._existing_check(session_id, required_check.get("queue_id", "")) if required_check else None
        if existing_check:
            required_check["status"] = "completed"
            required_check["check_result_ref"] = self._check_result_ref(existing_check)
        row = {"trigger_key": trigger_key, "session_id": session_id, "source": source, "ai_dm_id": ai_dm_id,
            "status": "running", "created_at": now_text(), "updated_at": now_text(), "steps": [],
            "required_check": required_check, "check_result_ref": required_check.get("check_result_ref", {}) if required_check else {},
            "gate_rejections": []}
        self._save(row)
        tool_result: dict[str, Any] = {}
        for step_number in range(1, MAX_STEPS + 1):
            resolution_state = {"required_check": required_check, "check_completed": bool(existing_check),
                "check_result": existing_check or {}, "outcome_information_policy": OUTCOME_INFORMATION_POLICY,
                "gate_rejections": list(row.get("gate_rejections", []))}
            prompt = self.ai.render_prompt_from_v6_context(ai_dm_id, runtime_event={**source,
                "previous_tool_result": tool_result, "resolution_state": resolution_state})
            prompt.pop("messages", None)
            prompt["context"] = self._compact_context(session_id, dict(prompt.get("context", {})))
            prompt["context"]["session_continuity"] = self._session_continuity(session_id)
            prompt.update({"autonomous_dm": True, "session_id": session_id, "rules_snapshot": self.rules.prompt_rules("dm"),
                "response_protocol": self._protocol(), "step_number": step_number, "max_steps": MAX_STEPS})
            provider = self.ai._provider_for(participant.to_dict()); provider_result = provider.generate(prompt)
            provider_error = self.ai._provider_error(provider_result.to_dict())
            if provider_error:
                return self._finish(row, "blocked", {"step": step_number, "error": provider_error,
                    "raw_preview": str(provider_result.content)[:1000]})
            parsed = self._parse(provider_result.content)
            if not parsed.get("ok"):
                return self._finish(row, "blocked", {"step": step_number, "error": parsed,
                    "raw_preview": str(provider_result.content)[:1000]})
            decision = parsed["decision"]
            rejection = self._check_gate(decision, required_check, existing_check)
            if not rejection:
                rejection = self._event_visibility_gate(decision, tool_result)
            if not rejection:
                rejection = self._conclusion_gate(
                    decision, source, required_check, existing_check, session_id, tool_result,
                )
            if rejection:
                gate = {"step": step_number, "decision": decision, "error": rejection, "time": now_text()}
                row["steps"].append(gate); row["gate_rejections"].append(gate)
                row["updated_at"] = now_text(); self._save(row)
                self.runtime.sessions.record(session_id, "ai_dm_check_gate_rejected", gate,
                    visibility="dm_hidden", actor=ai_dm_id)
                tool_result = {"operation": "decision_rejected", **rejection,
                    "required_check": required_check}
                continue
            try:
                tool_result = self._execute(session_id, ai_dm_id, decision,
                    required_check.get("queue_id", "") if required_check else "")
                completed_required_check = bool(required_check and decision.get("type") == "perform_check")
                if completed_required_check:
                    existing_check = tool_result
                    required_check["status"] = "completed"
                    required_check["check_result_ref"] = self._check_result_ref(tool_result)
                    row["required_check"] = required_check
                    row["check_result_ref"] = required_check["check_result_ref"]
                step = {"step": step_number, "decision": decision, "tool_result": tool_result,
                    "raw_preview": str(provider_result.content)[:1000], "time": now_text()}
                row["steps"].append(step); row["updated_at"] = now_text(); self._save(row)
                self.runtime.sessions.record(session_id, "ai_dm_autonomy_step", step, visibility="dm_hidden", actor=ai_dm_id)
            except Exception as exc:
                return self._finish(row, "blocked", {"step": step_number,
                    "error": {"error_code": exc.__class__.__name__, "message": str(exc)},
                    "decision": decision, "raw_preview": str(provider_result.content)[:1000]})
            if completed_required_check:
                continue
            if decision.get("type") == "wait_for_players" or decision.get("next") == "wait_for_players" or self.runtime._get_state(session_id).get("status") == ENDED:
                return self._finish(row, "completed", {})
        forced = {"step": MAX_STEPS, "error": {"error_code": "step_budget_exhausted",
            "message": "AI DM reached the three-step limit and was forced to wait for players."}}
        return self._finish(row, "forced_wait", forced)

    def records(self, session_id: str = "") -> list[dict[str, Any]]:
        rows = [dict(item) for item in self._data().get("records", [])]
        return [item for item in rows if str(item.get("session_id")) == str(session_id)] if session_id else rows

    def _parse(self, content: str) -> dict[str, Any]:
        try:
            data = self.ai.parser._decode_object(content)
        except json.JSONDecodeError as exc:
            return {"ok": False, "error_code": "invalid_json", "message": f"AI DM output is not valid JSON: {exc.msg}"}
        if not isinstance(data, dict):
            return {"ok": False, "error_code": "invalid_json_shape", "message": "AI DM output JSON must be one object, not an array."}
        if data.get("response_type") != "dm_decision":
            return {"ok": False, "error_code": "unexpected_response_type", "message": "AI DM response_type must be dm_decision.", "parsed": data}
        decision = data.get("decision")
        if not isinstance(decision, dict):
            return {"ok": False, "error_code": "missing_decision", "message": "AI DM output requires a decision object.", "parsed": data}
        kind = str(decision.get("type", "")); next_step = str(decision.get("next", "wait_for_players"))
        if kind not in ALLOWED_DECISIONS:
            return {"ok": False, "error_code": "unsupported_dm_decision", "message": f"Unsupported AI DM decision: {kind}", "parsed": data}
        if next_step not in {"continue", "wait_for_players"}:
            return {"ok": False, "error_code": "invalid_next", "message": "decision.next must be continue or wait_for_players.", "parsed": data}
        payload = decision.get("payload", {})
        if not isinstance(payload, dict):
            return {"ok": False, "error_code": "invalid_decision_payload", "message": "decision.payload must be an object.", "parsed": data}
        return {"ok": True, "decision": {"type": kind, "payload": payload, "next": next_step}}

    def _execute(self, session_id: str, ai_dm_id: str, decision: dict[str, Any], queue_id: str = "") -> dict[str, Any]:
        kind = decision["type"]; payload = dict(decision.get("payload", {}))
        if kind == "wait_for_players":
            return {"operation": "wait_for_players"}
        if kind == "public_narration":
            return self.dm.execute(self._dm_action(session_id, ai_dm_id, PUBLIC_NARRATION, payload))
        if kind == "private_feedback":
            return self.dm.execute(self._dm_action(session_id, ai_dm_id, PLAYER_FEEDBACK, payload))
        if kind == "group_feedback":
            return self.dm.execute(self._dm_action(session_id, ai_dm_id, GROUP_FEEDBACK, payload))
        if kind == "request_player_action":
            recorded = self.dm.execute(self._dm_action(session_id, ai_dm_id, REQUEST_PLAYER_ACTION, payload))
            requested = [str(x) for x in payload.get("target_participant_ids", []) if str(x)]
            if payload.get("target_participant_id"): requested.append(str(payload.get("target_participant_id")))
            if not requested:
                requested = [str(x) for x in self.runtime._get_state(session_id).get("participants", [])]
            ai_results = []
            for participant_id in dict.fromkeys(requested):
                participant = self.participants.get(participant_id)
                if participant.participant_type == "ai_player":
                    ai_results.append(self.ai.run_ai_player_turn(participant_id, session_id=session_id,
                        runtime_event={"event_type":"ai_dm_action_request","payload":payload}))
            return {"operation":"request_player_action","recorded":recorded,"ai_player_results":ai_results}
        if kind == "perform_check":
            actor_id = self._session_actor(session_id, str(payload.get("actor_id", "")))
            stat = str(payload.get("stat", "")).upper()
            if stat not in ALLOWED_STATS | {"LUCK"}: raise ValueError(f"unsupported check stat: {stat}")
            modifier = int(payload.get("situational_modifier", 0) or 0)
            if modifier < -50 or modifier > 50: raise ValueError("situational_modifier must be between -50 and 50")
            viewers, snapshot = self._check_visibility(session_id, queue_id, actor_id)
            return self.rolls.perform_check(session_id, actor_id, stat, modifier,
                str(payload.get("purpose", "")), str(payload.get("visibility", "player")), ai_dm_id, queue_id,
                viewers, snapshot)
        if kind == "random_status":
            status_type = str(payload.get("status_type", ""))
            if status_type not in {"Buff", "Debuff"}: raise ValueError("status_type must be Buff or Debuff")
            return self.rolls.random_status(status_type, session_id, ai_dm_id, str(payload.get("visibility", "dm_hidden")))
        if kind == "create_event":
            return self._create_temporary_event(session_id, ai_dm_id, payload)
        if kind in {"trigger_event", "resolve_event"}:
            event_id = str(payload.get("event_id", ""))
            if not event_id: raise ValueError("event_id is required")
            scenario_id = str(self.runtime._get_state(session_id).get("scenario_id", ""))
            try: definition = self.events.get_definition(event_id)
            except ValueError:
                self.cases.sync_events(scenario_id)
                definition = self.events.get_definition(event_id)
            if str(definition.get("scenario_id", "")) not in {"", scenario_id}:
                raise PermissionError("event does not belong to the current Session case")
            statuses = {str(item.get("definition", {}).get("id", item.get("state", {}).get("definition_id", ""))): item.get("state", {}).get("status", "defined") for item in self.events.event_states(AccessContext(role=DM_HIDDEN))}
            status = statuses.get(event_id, "defined")
            if kind == "trigger_event" and status != "defined": raise ValueError("AI DM can only trigger a defined event")
            if kind == "resolve_event" and status != "active": raise ValueError("AI DM can only resolve an active event")
            if kind == "trigger_event" and definition.get("visibility") == "player":
                session_players = self._session_player_ids(session_id)
                chosen = [str(item) for item in payload.get("viewers", payload.get("target_participant_ids", [])) if str(item)]
                if not chosen: raise ValueError("AI DM must choose at least one player viewer for this event")
                if not set(chosen).issubset(session_players): raise PermissionError("event viewers must be current Session players")
                allowed = {str(item) for item in definition.get("viewers", [])}
                if allowed and not set(chosen).issubset(allowed): raise PermissionError("AI DM selected a player outside the event viewer scope")
                payload["viewers"] = sorted(set(chosen))
            return self.dm.execute(self._dm_action(session_id, ai_dm_id, TRIGGER_EVENT if kind == "trigger_event" else RESOLVE_EVENT, payload))
        if kind == "apply_character_change":
            return self._apply_character_change(session_id, ai_dm_id, payload)
        if kind == "apply_world_change":
            return self._apply_world_change(session_id, ai_dm_id, payload)
        if kind == "conclude_session":
            return self._conclude(session_id, ai_dm_id, payload)
        raise ValueError(f"unsupported decision: {kind}")

    def _create_temporary_event(self, session_id: str, ai_dm_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        state = self.runtime._get_state(session_id); case_id = str(state.get("scenario_id", ""))
        if not case_id: raise ValueError("temporary event requires the current Session case")
        name = str(payload.get("name", "")).strip(); description = str(payload.get("description", "")).strip()
        visibility = str(payload.get("visibility", "")).strip()
        if not name or not description: raise ValueError("temporary event requires name and description")
        if visibility not in {"public", "player", "dm_hidden"}: raise ValueError("temporary event requires a valid visibility")
        viewers = [str(item) for item in payload.get("viewers", []) if str(item)] if visibility == "player" else []
        if visibility == "player":
            if not viewers: raise ValueError("player-visible temporary event requires viewers")
            if not set(viewers).issubset(self._session_player_ids(session_id)):
                raise PermissionError("temporary event viewers must be current Session players")
        existing = [item for item in self.events.definitions(AccessContext(role=DM_HIDDEN))
            if dict(item.get("metadata", {})).get("temporary") and str(dict(item.get("metadata", {})).get("session_id", "")) == session_id]
        event_id = f"{session_id}_ai_event_{len(existing)+1:02d}"
        definition = self.events.define_event(name, case_id, description, event_id=event_id,
            visibility=visibility, viewers=viewers, metadata={"temporary": True, "session_id": session_id,
                "case_id": case_id, "created_by": ai_dm_id, "promotion_status": "pending_human_dm"})
        audit = {"operation": "create_event", "event": definition, "session_id": session_id, "case_id": case_id}
        self.runtime.sessions.record(session_id, "ai_dm_temporary_event_created", audit,
            visibility=DM_HIDDEN, actor=ai_dm_id)
        return audit

    def _dm_action(self, session_id: str, ai_dm_id: str, action_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"session_id": session_id, "participant_id": ai_dm_id, "controller_type": AI_DM_CONTROLLER,
            "action_type": action_type, "content": str(payload.get("message", payload.get("text", ""))),
            "target_participant_id": str(payload.get("target_participant_id", "")),
            "target_participant_ids": list(payload.get("target_participant_ids", [])),
            "target_actor_id": str(payload.get("target_actor_id", "")), "event_id": str(payload.get("event_id", "")),
            "visibility": str(payload.get("visibility", "")), "command": str(payload.get("command", "")), "payload": payload}

    def _apply_character_change(self, session_id: str, ai_dm_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        character_id = self._session_actor(session_id, str(payload.get("character_id", "")))
        before = self.repo.load_character(character_id); current = dict(before.get("current", {})); stats = dict(payload.get("stats", {}))
        for key, value in stats.items():
            code = str(key).upper()
            if code not in ALLOWED_STATS or not 0 <= int(value) <= 7: raise ValueError(f"invalid character stat update: {key}={value}")
        san = payload.get("san")
        if san is not None and not 0 <= int(san) <= 100: raise ValueError("SAN must be between 0 and 100")
        self.repo.update_character_current(character_id, stats={str(k).upper(): int(v) for k,v in stats.items()},
            san=int(san) if san is not None else None, tags_add=[str(x) for x in payload.get("tags_add", [])][:20],
            tags_remove=[str(x) for x in payload.get("tags_remove", [])][:20],
            relation_changes={str(k):str(v) for k,v in dict(payload.get("relation_changes", {})).items()},
            status_add=[dict(x) for x in payload.get("status_add", []) if isinstance(x, dict)][:10],
            status_remove=[str(x) for x in payload.get("status_remove", [])][:10],
            note=f"Autonomous AI DM {ai_dm_id} session {session_id}: {str(payload.get('reason',''))[:300]}")
        after = self.repo.load_character(character_id)
        audit = {"operation": "apply_character_change", "character_id": character_id, "before": before, "after": after, "source": "autonomous_ai_dm"}
        self.runtime.sessions.record(session_id, "ai_dm_character_change", audit, visibility="dm_hidden", actor=ai_dm_id)
        return audit

    def _conclude(self, session_id: str, ai_dm_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        draft = dict(payload.get("draft", payload)); conclusion = self.aftermath.generate_conclusion(session_id, ai_dm_id, draft)
        ended = self.runtime.end_session(session_id)
        lifecycle = self.rooms.finish_session(session_id)
        return {"operation": "conclude_session", "reason": str(payload.get("reason", "")).strip(),
            "conclusion": conclusion, "approvals": [], "archive": {}, "session": ended,
            "lifecycle": lifecycle, "requires_human_review": True}

    def _apply_world_change(self, session_id: str, ai_dm_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        entry_id = str(payload.get("entry_id", "")); title = str(payload.get("title", "")).strip(); content = str(payload.get("content", "")).strip()
        if not title or not content: raise ValueError("world change requires title and content")
        if len(title) > 200 or len(content) > 10000: raise ValueError("world change is too large")
        before = self.repo.load_world_entry(entry_id) if entry_id else {}
        if entry_id:
            if not before: raise ValueError(f"world entry not found: {entry_id}")
            self.repo.update_world_entry(entry_id, title, content, str(payload.get("category", "")), f"Autonomous AI DM {ai_dm_id} session {session_id}")
        else:
            entry_id = self.repo.add_world_entry(title, content, str(payload.get("category", "")), source_file=f"session:{session_id}", signature=f"ai-dm:{session_id}:{hashlib.sha256(content.encode()).hexdigest()[:12]}")
        after = self.repo.load_world_entry(entry_id)
        audit = {"operation":"apply_world_change","entry_id":entry_id,"before":before,"after":after,"source":"autonomous_ai_dm"}
        self.runtime.sessions.record(session_id,"ai_dm_world_change",audit,visibility="dm_hidden",actor=ai_dm_id)
        return audit

    def _session_actor(self, session_id: str, character_id: str) -> str:
        if not character_id: raise ValueError("character/actor id is required")
        ids = set()
        for participant_id in self.runtime._get_state(session_id).get("participants", []):
            ids.update(self.participants.get(str(participant_id)).controlled_character_ids)
        if character_id not in ids: raise PermissionError(f"character is not controlled in this Session: {character_id}")
        return character_id

    def _protocol(self) -> dict[str, Any]:
        return {"output_instruction": "Return exactly one JSON object and no markdown or explanation.",
            "response_type": "dm_decision", "decision_types": sorted(ALLOWED_DECISIONS),
            "required": ["response_type", "decision.type", "decision.payload", "decision.next"],
            "forbidden": ["roll", "random_result", "state_update", "world_update"],
            "check_flow_rules": [
                "If runtime_event.resolution_state.required_check is pending, the only valid decision is perform_check.",
                "Use the required actor_id, stat, situational_modifier and queue_id context; never invent a roll.",
                "After check_completed is true, narrate consistently with the supplied real check_result.",
                "Outcome-bearing narration after a check must include payload.outcome equal to check_result.classification.outcome and payload.information_effect allowed by outcome_information_policy."],
            "handoff_rules": [
                "If runtime_event.event_type is ai_dm_handoff, continue the existing Session from context.session_continuity.",
                "Do not introduce the case again, repeat an opening, reset the scene, erase prior choices, or contradict prior rolls.",
                "Publish one concise continuation that follows the latest semantic records, then wait_for_players."],
            "event_rules": [
                "Use only event IDs from context.available_events for the current Session case.",
                "You may create a temporary current-Session event with create_event payload.name, payload.description, payload.visibility, and payload.viewers when visibility=player.",
                "A temporary event never changes world state, characters, checks, or random results and remains pending Human DM promotion after the Session.",
                "Trigger only status=defined events and resolve only status=active events; never repeat resolved events.",
                "For a player-visible trigger_event, choose one or more IDs from eligible_viewers and return them in payload.viewers.",
                "Never disclose dm_hidden events. Disclose player events only to their viewers through targeted feedback."],
            "conclusion_rules": [
                "Use conclude_session only when the central conflict is resolved, player choices create a natural ending, or the narrative has irreversibly reached its conclusion.",
                "Never conclude because of inactivity, elapsed turns, session opening, or AI DM handoff.",
                "Never conclude while a required check or queued player action remains unresolved.",
                "conclude_session payload requires a specific non-empty reason and draft.public_summary. Permanent character, NPC, world, and case changes remain pending Human DM review."],
            "outcome_information_policy": OUTCOME_INFORMATION_POLICY,
            "examples": [
                {"response_type":"dm_decision","decision":{"type":"perform_check",
                    "payload":{"actor_id":"0001","stat":"OBS","situational_modifier":0,"purpose":"Observe the visitor"},"next":"continue"}},
                {"response_type":"dm_decision","decision":{"type":"public_narration",
                    "payload":{"text":"Based on the completed check, describe only what the investigator can discern.",
                        "outcome":"success","information_effect":"truth"},"next":"wait_for_players"}},
                {"response_type":"dm_decision","decision":{"type":"conclude_session",
                    "payload":{"reason":"The central conflict is resolved and the players have chosen the final outcome.",
                        "draft":{"public_summary":"The investigation reaches its final resolution.",
                            "dm_hidden_summary":"Unresolved secrets remain available for Human DM review."}},
                    "next":"wait_for_players"}}]}

    def _conclusion_gate(self, decision: dict[str, Any], source: dict[str, Any], required: dict[str, Any],
                         check_result: dict[str, Any] | None, session_id: str,
                         previous_tool_result: dict[str, Any] | None = None) -> dict[str, Any]:
        if decision.get("type") != "conclude_session":
            return {}
        if source.get("event_type") in {"session_opening", "ai_dm_handoff"}:
            return {"error_code": "conclusion_trigger_forbidden",
                "message": "AI DM cannot conclude during Session opening or host handoff."}
        if required and not check_result:
            return {"error_code": "conclusion_required_check_pending",
                "message": "AI DM cannot conclude while a required check is pending."}
        state = self.runtime._get_state(session_id)
        pending = [item for item in state.get("action_queue", [])
            if item.get("status") in {"queued", "awaiting_dm_review"}]
        if pending:
            return {"error_code": "conclusion_actions_pending",
                "message": "AI DM cannot conclude while player actions are pending.",
                "queue_ids": [str(item.get("queue_id", "")) for item in pending]}
        previous_tool_result = dict(previous_tool_result or {})
        previous_status = str(previous_tool_result.get("status", ""))
        previous_operation = str(previous_tool_result.get("operation", ""))
        if (previous_status in {"pending", "queued", "awaiting_dm_review", "resolving"}
                or previous_operation == "dm_player_action_request"):
            return {"error_code": "conclusion_tool_step_pending",
                "message": "AI DM cannot conclude while a prior tool step still requires completion.",
                "operation": previous_operation, "status": previous_status}
        payload = dict(decision.get("payload", {})); draft = dict(payload.get("draft", {}))
        if not str(payload.get("reason", "")).strip():
            return {"error_code": "conclusion_reason_required",
                "message": "conclude_session requires a specific narrative reason."}
        if not str(draft.get("public_summary", "")).strip():
            return {"error_code": "conclusion_public_summary_required",
                "message": "conclude_session requires draft.public_summary."}
        return {}

    def _required_check(self, source: dict[str, Any]) -> dict[str, Any]:
        if source.get("event_type") != "player_action":
            return {}
        payload = dict(source.get("payload", {}))
        request = dict(payload.get("action_request", {}))
        if not request:
            request = dict(payload.get("processed", {}).get("queue_item", {}).get("action_request", {}))
        check = dict(request.get("requested_check", {}) or request.get("check", {}))
        if not check.get("requested"):
            return {}
        return {"status": "pending", "queue_id": str(payload.get("queue_id", "") or
                payload.get("processed", {}).get("queue_item", {}).get("queue_id", "")),
            "actor_id": str(request.get("actor_id", "")), "stat": str(check.get("stat", "")).upper(),
            "situational_modifier": int(check.get("situational_modifier", 0) or 0),
            "purpose": str(check.get("reason", "") or request.get("purpose", "") or request.get("intent", "")),
            "visibility": str(request.get("visibility", "player"))}

    def _check_gate(self, decision: dict[str, Any], required: dict[str, Any], check_result: dict[str, Any] | None) -> dict[str, Any]:
        if not required:
            return {}
        completed = bool(check_result)
        if completed:
            if decision.get("type") not in {"public_narration", "private_feedback", "group_feedback"}:
                return {}
            payload = dict(decision.get("payload", {}))
            actual = str(dict(check_result.get("classification", {})).get("outcome", ""))
            declared = str(payload.get("outcome", ""))
            effect = str(payload.get("information_effect", ""))
            if declared != actual:
                return {"error_code": "check_outcome_mismatch",
                    "message": "Post-check narration must declare the exact real check outcome.",
                    "expected_outcome": actual}
            allowed = set(OUTCOME_INFORMATION_POLICY.get(actual, {}).get("allowed_effects", []))
            if effect not in allowed:
                return {"error_code": "check_information_effect_forbidden",
                    "message": "Post-check narration information_effect is not allowed for the real outcome.",
                    "outcome": actual, "allowed_effects": sorted(allowed)}
            return {}
        if decision.get("type") != "perform_check":
            return {"error_code": "required_check_pending",
                "message": "The explicit player check must be completed before narration or any outcome-bearing decision."}
        payload = dict(decision.get("payload", {}))
        if str(payload.get("actor_id", "")) != required.get("actor_id") or str(payload.get("stat", "")).upper() != required.get("stat"):
            return {"error_code": "required_check_mismatch",
                "message": "perform_check must use the actor and stat from the explicit player check request."}
        payload["situational_modifier"] = required.get("situational_modifier", 0)
        payload["purpose"] = str(payload.get("purpose", "") or required.get("purpose", ""))
        payload["visibility"] = required.get("visibility", "player")
        decision["payload"] = payload
        return {}

    def _event_visibility_gate(self, decision: dict[str, Any], previous_result: dict[str, Any]) -> dict[str, Any]:
        result = dict(previous_result.get("result", previous_result))
        event = dict(result.get("event", {}))
        definition = dict(event.get("definition", {}))
        state = dict(event.get("state", {}))
        if not definition or result.get("operation") not in {"trigger_event", "resolve_event"}:
            return {}
        visibility = str(definition.get("visibility", "public"))
        if visibility == "public" or decision.get("type") == "wait_for_players":
            return {}
        if decision.get("type") == "public_narration":
            return {"error_code": "event_visibility_leak", "message": "Non-public event cannot be disclosed through public narration."}
        if visibility == "dm_hidden" and decision.get("type") in {"private_feedback", "group_feedback", "request_player_action"}:
            return {"error_code": "event_visibility_leak", "message": "DM-only event cannot be disclosed to players."}
        if visibility == "player" and decision.get("type") in {"private_feedback", "group_feedback"}:
            payload = dict(decision.get("payload", {}))
            targets = [str(item) for item in payload.get("target_participant_ids", []) if str(item)]
            if payload.get("target_participant_id"):
                targets.append(str(payload.get("target_participant_id")))
            allowed = {str(item) for item in state.get("viewers", definition.get("viewers", []))}
            if not targets or not set(targets).issubset(allowed):
                return {"error_code": "event_viewer_mismatch", "message": "Targeted event feedback must stay within the event viewers."}
        return {}

    def _session_player_ids(self, session_id: str) -> set[str]:
        result: set[str] = set()
        for participant_id in self.runtime._get_state(session_id).get("participants", []):
            participant = self.participants.get(str(participant_id))
            if participant.participant_type in {"human_player", "ai_player"}:
                result.add(str(participant_id))
        return result

    def _check_visibility(self, session_id: str, queue_id: str, actor_id: str) -> tuple[list[str], dict[str, Any]]:
        snapshot: dict[str, Any] = {}
        if queue_id:
            try:
                request = dict(self.runtime.queue_item(session_id, queue_id).get("action_request", {}))
                snapshot = dict(request.get("location_snapshot", {}))
            except ValueError:
                snapshot = {}
        viewers: list[str] = []
        for participant_id in snapshot.get("participant_ids", []):
            try:
                participant = self.participants.get(str(participant_id))
            except ValueError:
                continue
            if participant.participant_type in {"human_player", "ai_player"}:
                viewers.extend(participant.controlled_character_ids)
        if not viewers:
            viewers = [actor_id]
        return sorted({str(item) for item in viewers if str(item)}), snapshot

    def _existing_check(self, session_id: str, queue_id: str) -> dict[str, Any] | None:
        if not queue_id:
            return None
        for item in reversed(read_jsonl(self.rolls.records_path)):
            if (str(item.get("session_id", "")) == str(session_id)
                    and str(item.get("queue_id", "")) == str(queue_id)
                    and item.get("record_type") in {"check_result", "luck_check_result"}):
                return dict(item)
        return None

    @staticmethod
    def _check_result_ref(result: dict[str, Any]) -> dict[str, Any]:
        return {"check_id": str(result.get("check_id", "")), "queue_id": str(result.get("queue_id", "")),
            "stat": str(result.get("stat", "")), "outcome": str(result.get("classification", {}).get("outcome", "")),
            "random_source": str(result.get("random_source", ""))}

    def _compact_context(self, session_id: str, context: dict[str, Any]) -> dict[str, Any]:
        character_ids = set()
        for participant_id in self.runtime._get_state(session_id).get("participants", []):
            character_ids.update(self.participants.get(str(participant_id)).controlled_character_ids)
        context["player_character_states"] = [item for item in context.get("player_character_states", []) if str(item.get("id", "")) in character_ids]
        context["known_clues"] = list(context.get("known_clues", []))[-50:]
        experiences = context.get("character_experiences", {})
        if isinstance(experiences, dict):
            context["character_experiences"] = {key: (value[-20:] if isinstance(value, list) else value) for key, value in experiences.items()}
        hidden = dict(context.get("dm_hidden_information", {}))
        for key in ("npcs", "world", "all_visible_events_for_dm", "active_events"):
            if isinstance(hidden.get(key), list): hidden[key] = hidden[key][-100:]
        context["dm_hidden_information"] = hidden
        scenario_id = str(self.runtime._get_state(session_id).get("scenario_id", ""))
        statuses = {str(item.get("definition", {}).get("id", item.get("state", {}).get("definition_id", ""))): item.get("state", {}).get("status", "defined") for item in self.events.event_states(AccessContext(role=DM_HIDDEN))}
        try:
            case_events = self.cases.load_case(scenario_id).get("events", [])
        except ValueError:
            case_events = []
        case_ids = {str(item.get("event_id", item.get("id", ""))) for item in case_events}
        for definition in self.events.definitions(AccessContext(role=DM_HIDDEN)):
            metadata = dict(definition.get("metadata", {}))
            if metadata.get("temporary") and str(metadata.get("session_id", "")) == session_id and str(definition.get("id", "")) not in case_ids:
                case_events.append({"event_id": definition.get("id", ""), "name": definition.get("name", ""),
                    "description": definition.get("description", ""), "visibility": definition.get("visibility", "public"),
                    "viewers": list(definition.get("viewers", [])), "metadata": metadata})
        player_options = [{"participant_id": item, "display_name": self.participants.get(item).display_name}
            for item in sorted(self._session_player_ids(session_id))]
        context["available_events"] = []
        for item in case_events:
            configured = {str(value) for value in item.get("viewers", [])}
            eligible = [option for option in player_options if not configured or option["participant_id"] in configured]
            context["available_events"].append({"id": str(item.get("event_id", item.get("id", ""))),
                "scenario_id": scenario_id, "name": item.get("name", ""), "description": item.get("description", ""),
                "visibility": item.get("visibility", "public"), "viewers": list(item.get("viewers", [])),
                "eligible_viewers": eligible if item.get("visibility") == "player" else [],
                "status": statuses.get(str(item.get("event_id", item.get("id", ""))), "defined")})
        return context

    def _session_continuity(self, session_id: str) -> dict[str, Any]:
        state = self.runtime._get_state(session_id)
        semantic = {"runtime_session_started", "runtime_turn_advanced", "runtime_turn_set", "runtime_round_started",
            "runtime_action_queued", "runtime_action_processed", "runtime_action_rejected", "player_action_shared",
            "dm_public_narration", "dm_feedback", "check_result", "luck_check_summary", "event_triggered",
            "dm_event_triggered", "dm_event_resolved", "player_location_changed", "ai_dm_handoff"}
        records = []
        for item in self.runtime.sessions.read_session(session_id):
            if str(item.get("entry_type", "")) not in semantic:
                continue
            records.append(self._continuity_record(item))
        pending = []
        for item in state.get("action_queue", []):
            if item.get("status") not in {"queued", "awaiting_dm_review"}:
                continue
            request = dict(item.get("action_request", {}))
            pending.append({"queue_id":item.get("queue_id", ""), "status":item.get("status", ""),
                "participant_id":item.get("participant_id", ""), "actor_id":request.get("actor_id", ""),
                "intent":request.get("intent", ""), "requested_check":request.get("requested_check", {})})
        return {"continuation":True, "session_id":session_id, "title":state.get("title", ""),
            "scenario_id":state.get("scenario_id", ""), "status":state.get("status", ""),
            "current_round":state.get("current_round", 1), "current_turn":state.get("current_turn", ""),
            "active_dm_id":state.get("active_dm_id", ""), "participant_locations":state.get("participant_locations", {}),
            "pending_actions":pending, "recent_semantic_records":records[-40:],
            "last_semantic_record":records[-1] if records else {}}

    @staticmethod
    def _continuity_record(item: dict[str, Any]) -> dict[str, Any]:
        payload = dict(item.get("payload", {})); entry_type = str(item.get("entry_type", ""))
        allowed = {"message", "intent", "purpose", "queue_id", "participant_id", "actor_id", "stat",
            "classification", "threshold", "roll", "event_id", "definition_id", "location", "previous_location",
            "current_round", "current_turn", "status", "reason", "previous_ai_dm_id", "new_ai_dm_id"}
        compact = {key:value for key,value in payload.items() if key in allowed}
        request = payload.get("action_request", {})
        if isinstance(request, dict):
            compact["action_request"] = {key:request.get(key) for key in
                ("participant_id", "actor_id", "action_type", "intent", "purpose", "requested_check") if key in request}
        return {"time":item.get("time", ""), "entry_type":entry_type, "actor":item.get("actor", ""),
            "visibility":item.get("visibility", ""), "payload":compact}

    def _source(self, event: dict[str, Any]) -> dict[str, Any]:
        text = json.dumps(event, ensure_ascii=False, sort_keys=True, default=str)
        return {"event_id": str(event.get("event_id", "")) or hashlib.sha256(text.encode()).hexdigest()[:24],
            "event_type": str(event.get("event_type", "event")), "actor": str(event.get("actor", "")),
            "payload": dict(event.get("payload", {}))}

    def _data(self) -> dict[str, Any]:
        return read_json(self.path, {"schema_version":"rpg_ai_dm_autonomy_v1","records":[]})

    def _find(self, key: str) -> dict[str, Any] | None:
        return next((dict(x) for x in self._data().get("records", []) if x.get("trigger_key") == key), None)

    def _save(self, row: dict[str, Any]) -> None:
        data = self._data(); rows = [x for x in data.get("records", []) if x.get("trigger_key") != row.get("trigger_key")]
        rows.append(row); data["records"] = rows; data["updated_at"] = now_text(); write_json(self.path, data)

    def _finish(self, row: dict[str, Any], status: str, detail: dict[str, Any]) -> dict[str, Any]:
        if detail: row.setdefault("steps", []).append({**detail, "time": now_text()})
        row["status"] = status; row["updated_at"] = now_text(); self._save(row)
        self.runtime.sessions.record(row["session_id"], "ai_dm_autonomy_finished", {"status": status, "trigger_key": row["trigger_key"], "detail": detail}, visibility="dm_hidden", actor=row["ai_dm_id"])
        return dict(row)
