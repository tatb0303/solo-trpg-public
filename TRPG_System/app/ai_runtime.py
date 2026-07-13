"""AI Runtime layer for RPG Core V8.

The runtime connects V7 Participants, V6 context building, prompt rendering,
provider output, and V7 action submission. It never writes GameState directly.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .actions import ActionRequest
from .ai_adapter import AIContextBuilder
from .ai_provider import AIProvider, MockProvider, ProviderCatalog
from .dm_runtime import AI_DM_CONTROLLER, DMRuntime, PRIVATE_DM_NOTE, PUBLIC_NARRATION
from .participants import AI_DM, AI_PLAYER, ParticipantRegistry
from .retriever import KnowledgeRetriever
from .rule_snapshots import RuleSnapshotStore
from .session_runtime import ActionQueue, SessionRuntime


PLAYER_TEMPLATE = "player_context_brief"
DM_TEMPLATE = "dm_context_brief"
FORBIDDEN_AI_WRITE_KEYS = {
    "state_update",
    "event_update",
    "trigger_event",
    "resolve_event",
    "character_update",
    "world_update",
    "san",
    "random_result",
}


class ResponseParser:
    def parse(self, content: str, participant: dict[str, Any]) -> dict[str, Any]:
        try:
            data = self._decode_object(content)
        except json.JSONDecodeError as exc:
            return {
                "ok": False,
                "error_code": "invalid_json",
                "message": f"AI output is not valid JSON: {exc.msg}",
                "raw_content": content,
            }
        if not isinstance(data, dict):
            return {
                "ok": False,
                "error_code": "invalid_json_shape",
                "message": "AI output JSON must be an object.",
                "raw_content": content,
            }
        response_type = str(data.get("response_type", ""))
        participant_type = str(participant.get("participant_type", ""))
        if participant_type == AI_PLAYER:
            return self._parse_player_action(data, participant)
        if participant_type == AI_DM:
            return self._parse_dm_response(data)
        return {
            "ok": False,
            "error_code": "unsupported_participant_type",
            "message": f"AI runtime only supports ai_player or ai_dm, got: {participant_type}",
            "parsed": data,
        }

    def _decode_object(self, content: str) -> dict[str, Any]:
        text = str(content or "").strip()
        if text.startswith("```"):
            lines = text.splitlines(); text = "\n".join(lines[1:-1] if len(lines) > 2 and lines[-1].strip().startswith("```") else lines[1:])
        try:
            value = json.loads(text)
            if isinstance(value, dict): return value
            return value
        except json.JSONDecodeError as original:
            decoder = json.JSONDecoder()
            for index, char in enumerate(text):
                if char != "{": continue
                try:
                    value, _ = decoder.raw_decode(text[index:])
                    if isinstance(value, dict): return value
                except json.JSONDecodeError: continue
            raise original

    def _parse_player_action(self, data: dict[str, Any], participant: dict[str, Any]) -> dict[str, Any]:
        if data.get("response_type") != "player_action":
            return {
                "ok": False,
                "error_code": "unexpected_response_type",
                "message": "AI player output must use response_type=player_action.",
                "parsed": data,
            }
        forbidden = sorted(key for key in FORBIDDEN_AI_WRITE_KEYS if key in data)
        if forbidden:
            return {
                "ok": False,
                "error_code": "ai_direct_write_forbidden",
                "message": "AI player output cannot request direct state writes.",
                "forbidden_keys": forbidden,
                "parsed": data,
            }
        controlled = [str(item) for item in participant.get("controlled_character_ids", []) if str(item)]
        actor_id = str(data.get("actor_id", "") or (controlled[0] if controlled else ""))
        if not actor_id:
            return {
                "ok": False,
                "error_code": "missing_actor_id",
                "message": "AI player has no controlled character for ActionRequest.",
                "parsed": data,
            }
        intent = str(data.get("intent", "")).strip()
        action_type = str(data.get("action_type", "")).strip()
        visibility = data.get("visibility")
        if not intent or not action_type or not isinstance(visibility, str) or not visibility.strip():
            return {
                "ok": False,
                "error_code": "missing_action_fields",
                "message": "AI player action requires string fields: intent, action_type, and visibility.",
                "parsed": data,
            }
        if "talent_use" in data and not isinstance(data.get("talent_use"), bool):
            return {
                "ok": False,
                "error_code": "invalid_talent_use_type",
                "message": "AI player talent_use must be a boolean.",
                "parsed": data,
            }
        request = ActionRequest.from_dict(
            {
                "participant_id": participant.get("participant_id", ""),
                "actor_type": "character",
                "actor_id": actor_id,
                "action_type": action_type,
                "intent": intent,
                "source": AI_PLAYER,
                "requested_check": data.get("requested_check", {}),
                "visibility": data.get("visibility", "public"),
                "viewers": data.get("viewers", []),
                "target_type": "text" if data.get("target") else "",
                "target_id": str(data.get("target_id", "")),
                "details": {
                    "target": data.get("target", ""),
                    "reason": data.get("reason", ""),
                    "talent_use": bool(data.get("talent_use", False)),
                    "ai_response_type": data.get("response_type", ""),
                },
            }
        )
        return {
            "ok": True,
            "response_type": "player_action",
            "parsed": data,
            "action_request": request.to_dict(),
        }

    def _parse_dm_response(self, data: dict[str, Any]) -> dict[str, Any]:
        response_type = str(data.get("response_type", ""))
        if response_type not in {"dm_narration", "dm_note", "decision_request"}:
            return {
                "ok": False,
                "error_code": "unexpected_response_type",
                "message": "AI DM output must be dm_narration, dm_note, or decision_request.",
                "parsed": data,
            }
        forbidden = sorted(key for key in FORBIDDEN_AI_WRITE_KEYS if key in data)
        if forbidden:
            return {
                "ok": False,
                "error_code": "ai_direct_write_forbidden",
                "message": "AI DM output cannot directly modify game state, events, characters, world, SAN, or random results.",
                "forbidden_keys": forbidden,
                "parsed": data,
            }
        proposals = data.get("proposals", [])
        if proposals is None:
            proposals = []
        if not isinstance(proposals, list):
            return {
                "ok": False,
                "error_code": "invalid_proposals",
                "message": "AI DM proposals must be a list.",
                "parsed": data,
            }
        if "text" not in data or not isinstance(data.get("text"), str):
            return {
                "ok": False,
                "error_code": "missing_dm_fields",
                "message": "AI DM output requires text as a string and proposals as an array.",
                "parsed": data,
            }
        return {
            "ok": True,
            "response_type": response_type,
            "text": str(data.get("text", "")),
            "proposals": proposals,
            "parsed": data,
            "write_policy": "AI DM output is advisory only and does not modify GameState.",
        }


class AIRuntime:
    def __init__(self, root: Path, provider: AIProvider | None = None) -> None:
        self.root = root
        self.registry = ParticipantRegistry(root)
        self.context_builder = AIContextBuilder(root)
        self.provider = provider
        self.parser = ResponseParser()
        self.retriever = KnowledgeRetriever(root)

    def render_prompt_from_v6_context(self, participant_id: str, template_name: str = "", runtime_event: dict[str, Any] | None = None) -> dict[str, Any]:
        participant = self.registry.get(participant_id)
        if participant.participant_type == AI_PLAYER:
            wrapper = self.registry.build_context(participant_id)
            context = wrapper.get("context", {})
            template = template_name or PLAYER_TEMPLATE
            runtime_role = "player"
        elif participant.participant_type == AI_DM:
            wrapper = self.registry.build_context(participant_id, include_hidden=True)
            context = wrapper.get("context", {})
            template = template_name or DM_TEMPLATE
            runtime_role = "dm"
        else:
            raise ValueError(f"AI runtime requires ai_player or ai_dm participant: {participant.participant_type}")
        prompt = self.context_builder.render_prompt(template, context)
        prompt["schema_version"] = "rpg_ai_runtime_prompt_v8"
        prompt["runtime_role"] = runtime_role
        prompt["participant"] = participant.to_dict()
        prompt["response_protocol"] = self._response_protocol(runtime_role)
        if runtime_role == "player" and bool(context.get("character_roleplay_policy", {}).get("reason_required")):
            prompt["response_protocol"]["required_fields"].append("reason")
        provider = self._provider_for(participant.to_dict())
        prompt["provider"] = provider.provider_id
        prompt["api_call_allowed"] = bool(getattr(provider, "config", {}).get("allow_real_api", False)) and provider.is_configured()
        prompt["can_modify_game_state"] = False
        try:
            prompt["rules_snapshot"] = RuleSnapshotStore(self.root).prompt_rules("dm" if runtime_role == "dm" else "player")
        except ValueError:
            prompt["rules_snapshot"] = {"version_id": "", "rules": {}}
        if runtime_event:
            prompt["runtime_event"] = dict(runtime_event)
        return prompt

    def run_ai_player_turn(self, participant_id: str, session_id: str = "", runtime_event: dict[str, Any] | None = None) -> dict[str, Any]:
        prompt = self.render_prompt_from_v6_context(participant_id, runtime_event=runtime_event)
        participant = self.registry.get(participant_id)
        provider_result = self._provider_for(participant.to_dict()).generate(prompt)
        provider_error = self._provider_error(provider_result.to_dict())
        if provider_error:
            return self._blocked_result("player_turn", participant_id, prompt, provider_result.to_dict(), provider_error)
        parsed = self.parser.parse(provider_result.content, participant.to_dict())
        if not parsed.get("ok"):
            return self._blocked_result("player_turn", participant_id, prompt, provider_result.to_dict(), parsed)
        policy = dict(prompt.get("context", {}).get("character_roleplay_policy", {}))
        if policy.get("reason_required") and not str(parsed.get("parsed", {}).get("reason", "")).strip():
            return self._blocked_result(
                "player_turn",
                participant_id,
                prompt,
                provider_result.to_dict(),
                {
                    "ok": False,
                    "error_code": "personality_reason_required",
                    "message": "AI player output requires a non-empty reason when personality constraints are active.",
                    "parsed": parsed.get("parsed", {}),
                },
            )
        try:
            parsed["action_request"] = self.registry.normalize_talent_use(parsed["action_request"])
        except (PermissionError, ValueError) as exc:
            return self._blocked_result(
                "player_turn",
                participant_id,
                prompt,
                provider_result.to_dict(),
                {"ok": False, "error_code": "invalid_talent_use", "message": str(exc), "parsed": parsed.get("parsed", {})},
            )
        if session_id:
            runtime = SessionRuntime(self.root)
            queued = ActionQueue(runtime).enqueue(session_id, parsed["action_request"])
            processed = ActionQueue(runtime).process_next(session_id)
            action_result = {"accepted": bool(processed.get("result", {}).get("accepted")), "queued": queued, "processed": processed}
        else:
            action_result = self.registry.submit_action(parsed["action_request"])
        return {
            "schema_version": "rpg_ai_runtime_result_v8",
            "runtime_type": "player_turn",
            "accepted": bool(action_result.get("accepted")),
            "participant": participant.to_dict(),
            "prompt": prompt,
            "provider_result": provider_result.to_dict(),
            "parsed_response": parsed,
            "action_result": action_result,
        }

    def run_ai_dm_response(self, participant_id: str, session_id: str = "", runtime_event: dict[str, Any] | None = None) -> dict[str, Any]:
        prompt = self.render_prompt_from_v6_context(participant_id, runtime_event=runtime_event)
        participant = self.registry.get(participant_id)
        provider_result = self._provider_for(participant.to_dict()).generate(prompt)
        provider_error = self._provider_error(provider_result.to_dict())
        if provider_error:
            return self._blocked_result("dm_response", participant_id, prompt, provider_result.to_dict(), provider_error)
        parsed = self.parser.parse(provider_result.content, participant.to_dict())
        if not parsed.get("ok"):
            return self._blocked_result("dm_response", participant_id, prompt, provider_result.to_dict(), parsed)
        dm_result = None
        if session_id:
            action_type = PRIVATE_DM_NOTE if parsed["response_type"] in {"dm_note", "decision_request"} else PUBLIC_NARRATION
            dm_result = DMRuntime(self.root).execute({"participant_id": participant_id, "session_id": session_id,
                "action_type": action_type, "content": parsed.get("text", ""), "controller_type": AI_DM_CONTROLLER,
                "payload": {"proposals": parsed.get("proposals", [])}})
        return {
            "schema_version": "rpg_ai_runtime_result_v8",
            "runtime_type": "dm_response",
            "accepted": True,
            "participant": participant.to_dict(),
            "prompt": prompt,
            "provider_result": provider_result.to_dict(),
            "parsed_response": parsed,
            "action_result": dm_result,
            "write_policy": "AI DM output can only enter a Session through DM Runtime permission and active-DM checks.",
        }

    def dry_run(self, participant_id: str) -> dict[str, Any]:
        participant = self.registry.get(participant_id)
        if participant.participant_type == AI_PLAYER:
            return self.run_ai_player_turn(participant_id)
        if participant.participant_type == AI_DM:
            return self.run_ai_dm_response(participant_id)
        raise ValueError(f"AI dry-run requires ai_player or ai_dm participant: {participant.participant_type}")

    def parse_ai_response(self, participant_id: str, content: str) -> dict[str, Any]:
        participant = self.registry.get(participant_id)
        return self.parser.parse(content, participant.to_dict())

    def retrieve_context(self, query: str, participant_id: str, limit: int = 10) -> dict[str, Any]:
        participant_context = self.registry.build_context(participant_id)
        result = self.retriever.search_for_ai_context(query, participant_context, limit)
        result["runtime_schema_version"] = "rpg_ai_runtime_retrieval_v9"
        result["participant_id"] = participant_id
        return result

    def _blocked_result(
        self,
        runtime_type: str,
        participant_id: str,
        prompt: dict[str, Any],
        provider_result: dict[str, Any],
        parsed: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "schema_version": "rpg_ai_runtime_result_v8",
            "runtime_type": runtime_type,
            "accepted": False,
            "participant_id": participant_id,
            "prompt": prompt,
            "provider_result": provider_result,
            "parsed_response": parsed,
            "action_result": None,
            "message": "AI output was rejected before GameEngine.",
        }

    def _response_protocol(self, runtime_role: str) -> dict[str, Any]:
        if runtime_role == "dm":
            return {
                "allowed_response_types": ["dm_narration", "dm_note", "decision_request"],
                "forbidden": sorted(FORBIDDEN_AI_WRITE_KEYS),
                "note": "DM output is advisory only; state-changing suggestions must stay in proposals.",
                "output_instruction": "Return exactly one JSON object and no markdown or explanation.",
                "example": {"response_type":"dm_narration","text":"Short narration","proposals":[]},
            }
        return {
            "allowed_response_types": ["player_action"],
            "required_fields": ["response_type", "intent", "action_type", "visibility"],
            "optional_fields": ["target", "reason", "requested_check", "talent_use"],
            "forbidden": sorted(FORBIDDEN_AI_WRITE_KEYS),
            "note": "Player action output will be converted to ActionRequest and submitted through ParticipantRegistry.",
            "output_instruction": "Return exactly one JSON object and no markdown or explanation.",
            "example": {"response_type":"player_action","intent":"Inspect the room","action_type":"inspect","visibility":"public"},
        }

    def _provider_for(self, participant: dict[str, Any]) -> AIProvider:
        if self.provider is not None:
            return self.provider
        metadata = dict(participant.get("metadata", {}))
        return ProviderCatalog(self.root).get(str(metadata.get("provider_profile_id", "")), model_override=str(metadata.get("model_override", "")))

    def _provider_error(self, result: dict[str, Any]) -> dict[str, Any] | None:
        code = str(result.get("metadata", {}).get("error_code", ""))
        if not code: return None
        try: data = json.loads(str(result.get("content", "{}")))
        except json.JSONDecodeError: data = {}
        return {"ok": False, "error_code": code, "message": str(data.get("message", "AI provider request failed."))}


def provider_catalog(root: Path) -> ProviderCatalog:
    return ProviderCatalog(root)
