"""AI provider profiles and safe OpenAI-compatible HTTP transports."""
from __future__ import annotations
import json, os, socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib import error, request
from .storage import read_json

SUPPORTED_TRANSPORTS = {"openai_responses", "openai_chat_completions"}


def json_system_instruction(prompt: dict[str, Any]) -> str:
    role = str(prompt.get("runtime_role", "player"))
    if prompt.get("case_generation"):
        return (
            "You are an AI Dungeon Master creating a new TRPG case before any Room or Session exists. "
            "Return exactly one valid JSON object with response_type case_package and these fields: title, "
            "public_intro, dm_hidden, locations, npcs, events, and initial_clues. All five collections must "
            "be non-empty arrays. Every visibility must be public or dm_hidden because no players exist yet. "
            "Do not return markdown, explanations, case_id, owner fields, created_by, source, status, session_id, "
            "linked_session_id, rolls, random results, or runtime state changes."
        )
    if prompt.get("autonomous_dm"):
        return (
            "You are the sole autonomous Dungeon Master for this TRPG Session. The human DM is only an administrator. "
            "Obey the supplied DM and player rule snapshots, preserve established hidden truth, never accommodate a "
            "player guess by rewriting facts, and use backend decisions for every roll or random outcome. Return exactly "
            "one valid JSON object with response_type dm_decision and one decision object containing type, payload, and "
            "next. next must be continue or wait_for_players. Never return an array, markdown, explanatory text, roll, "
            "random_result, state_update, or direct world writes. Valid example: "
            "{\"response_type\":\"dm_decision\",\"decision\":{\"type\":\"public_narration\","
            "\"payload\":{\"text\":\"The archive door opens.\"},\"next\":\"wait_for_players\"}}."
        )
    if role == "dm":
        return (
            "You are the AI Dungeon Master adapter for a TRPG runtime. Return exactly one valid JSON object, "
            "with no markdown fences, preface, or explanation. response_type must be dm_narration, dm_note, or "
            "decision_request. text must be a string and proposals must be an array. Never emit state_update, "
            "event_update, trigger_event, resolve_event, character_update, world_update, san, or random_result. "
            "Valid example: {\"response_type\":\"dm_narration\",\"text\":\"Short narration\",\"proposals\":[]}."
        )
    return (
        "You are an AI player adapter for a TRPG runtime. Return exactly one valid JSON object, with no markdown "
        "fences, preface, or explanation. response_type must equal player_action. intent, action_type, and visibility "
        "are required strings. Treat context.own_character.basic_profile and every non-empty field in "
        "context.own_character.personality_layer as binding roleplay constraints. Never knowingly contradict the "
        "character's personality tendency, values, fears, or boundaries. Empty personality fields impose no "
        "constraint. When context.character_roleplay_policy.reason_required is true, reason is required and must "
        "explain how the action follows those constraints. Otherwise target, reason, and requested_check are optional. "
        "The optional talent_use field must be a boolean. Set talent_use=true only when the action genuinely invokes "
        "the non-empty context.own_character.talent_ability.description. Talent use never succeeds automatically, "
        "never changes state directly, and is always resolved by a server-enforced TALENT check. "
        "Never emit direct state or random "
        "result fields. Valid example: {\"response_type\":\"player_action\",\"intent\":\"Inspect the room\","
        "\"action_type\":\"inspect\",\"visibility\":\"public\"}."
    )

@dataclass(frozen=True)
class ProviderResult:
    provider_id: str; provider_type: str; configured: bool; dry_run: bool; content: str
    metadata: dict[str, Any] = field(default_factory=dict)
    def to_dict(self) -> dict[str, Any]:
        return {"provider_id": self.provider_id, "provider_type": self.provider_type, "configured": self.configured, "dry_run": self.dry_run, "content": self.content, "metadata": self.metadata}

class AIProvider(Protocol):
    provider_id: str; provider_type: str; dry_run: bool
    def is_configured(self) -> bool: ...
    def generate(self, prompt_payload: dict[str, Any]) -> ProviderResult: ...

class MockProvider:
    provider_id = "mock"; provider_type = "mock"
    def __init__(self, dry_run: bool = True, response_override: str = "") -> None: self.dry_run, self.response_override = dry_run, response_override
    def is_configured(self) -> bool: return True
    def generate(self, prompt_payload: dict[str, Any]) -> ProviderResult:
        return ProviderResult("mock", "mock", True, self.dry_run, self.response_override or self._default_response(prompt_payload), {"mode": "mock"})
    def _default_response(self, prompt: dict[str, Any]) -> str:
        if prompt.get("case_generation"):
            brief = str(prompt.get("generation_brief", "")).strip()
            theme = brief[:40] if brief else "雾港失踪案"
            return json.dumps({
                "response_type": "case_package",
                "title": f"{theme}：无声灯塔" if brief else theme,
                "public_intro": "调查员受邀前往一座停摆的灯塔，查明守塔人失踪与夜间怪声的来源。",
                "dm_hidden": [{"text": "守塔人发现了地下密室，并主动切断灯光躲避追踪。"}],
                "locations": [{"name": "旧灯塔", "public_description": "海雾包围着已经停摆的灯塔。",
                    "hidden_note": "地下入口藏在锈蚀的配电箱后。", "visibility": "public"}],
                "npcs": [{"name": "港务员林赛", "description": "最后见过守塔人的港务员。",
                    "hidden_note": "隐瞒了一封警告信。", "visibility": "public"}],
                "events": [{"name": "午夜钟声", "description": "午夜时灯塔内部传出三声钟响。",
                    "visibility": "public", "trigger_conditions": []}],
                "initial_clues": [{"text": "灯塔门口留下了朝向海岸的湿脚印。", "visibility": "public"}],
            }, ensure_ascii=False)
        if prompt.get("autonomous_dm"):
            return json.dumps({"response_type":"dm_decision","decision":{"type":"public_narration",
                "payload":{"text":"The scene advances according to the established world state."},"next":"wait_for_players"}}, ensure_ascii=False)
        if str(prompt.get("runtime_role", "player")) == "dm":
            return json.dumps({"response_type": "dm_narration", "text": "The scene remains stable. No state change is applied by the AI runtime.", "proposals": []}, ensure_ascii=False)
        return json.dumps({"response_type": "player_action", "intent": "Inspect the nearest visible clue", "action_type": "inspect", "target": "nearest visible clue", "reason": "Mock AI player selects a safe observation action.", "requested_check": {"requested": True, "stat": "OBS", "reason": "Look for visible details."}, "visibility": "public"}, ensure_ascii=False)

class OpenAICompatibleProvider:
    provider_type = "openai_compatible"
    def __init__(self, root: Path, provider_id: str = "", model_override: str = "", dry_run: bool = False) -> None:
        self.root = root; catalog = ProviderCatalog(root); self.provider_id = provider_id or catalog.default_provider_id()
        self.config = catalog.profile(self.provider_id); self.model = model_override.strip() or str(self.config.get("model", "")).strip(); self.dry_run = dry_run
    def is_configured(self) -> bool:
        env = str(self.config.get("api_key_env", "")).strip()
        return bool(self.config.get("base_url") and self.model and env and os.environ.get(env))
    def generate(self, prompt: dict[str, Any]) -> ProviderResult:
        if self.dry_run or not bool(self.config.get("allow_real_api", False)): return self._error("real_api_disabled", "Real API calls are disabled for this provider profile.")
        if not self.is_configured(): return self._error("provider_not_configured", "Provider is not configured. Set its API key environment variable and verify base_url/model.")
        transport = str(self.config.get("transport_type", "openai_responses"))
        if transport not in SUPPORTED_TRANSPORTS: return self._error("unsupported_transport", f"Unsupported transport_type: {transport}")
        try:
            content = self._send(prompt, transport, native_json=True)
            return ProviderResult(self.provider_id, self.provider_type, True, False, content, {"transport_type": transport, "model": self.model, "status": "ok", "json_mode": "native"})
        except error.HTTPError as exc:
            if exc.code == 400:
                try:
                    content = self._send(prompt, transport, native_json=False)
                    return ProviderResult(self.provider_id, self.provider_type, True, False, content, {"transport_type": transport, "model": self.model, "status": "ok", "json_mode": "prompt_fallback"})
                except Exception:
                    pass
            messages = {401: "Provider authentication failed.", 402: "Provider balance or quota is insufficient.", 404: "Provider endpoint or model was not found.", 429: "Provider rate limit or quota was exceeded."}
            return self._error("provider_http_error", messages.get(exc.code, f"Provider request failed with HTTP {exc.code}."), {"http_status": exc.code})
        except (TimeoutError, socket.timeout): return self._error("provider_timeout", "Provider request timed out.")
        except error.URLError as exc:
            timed_out = isinstance(exc.reason, (TimeoutError, socket.timeout))
            return self._error("provider_timeout" if timed_out else "provider_network_error", "Provider request timed out." if timed_out else "Provider network request failed.")
        except (json.JSONDecodeError, KeyError, TypeError, ValueError): return self._error("invalid_provider_response", "Provider returned invalid JSON or no usable model output.")
    def _endpoint(self, transport: str) -> str:
        return str(self.config.get("base_url", "")).rstrip("/") + ("/responses" if transport == "openai_responses" else "/chat/completions")
    def _send(self, prompt: dict[str, Any], transport: str, native_json: bool) -> str:
        body = json.dumps(self._request_payload(prompt, transport, native_json=native_json), ensure_ascii=False).encode("utf-8")
        key = os.environ[str(self.config["api_key_env"])]
        req = request.Request(self._endpoint(transport), data=body, method="POST", headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "Accept": "application/json"})
        with request.build_opener(request.ProxyHandler({})).open(req, timeout=float(self.config.get("timeout_seconds", 30))) as response:
            data = json.loads(response.read().decode("utf-8"))
        return self._extract_content(data, transport)

    def _request_payload(self, prompt: dict[str, Any], transport: str, native_json: bool = True) -> dict[str, Any]:
        text, limit = json.dumps(prompt, ensure_ascii=False), int(self.config.get("max_output_tokens", 1200))
        system = json_system_instruction(prompt)
        if transport == "openai_responses":
            payload = {"model": self.model, "instructions": system, "input": text, "max_output_tokens": limit}
            if native_json: payload["text"] = {"format": {"type": "json_object"}}
            return payload
        payload = {"model": self.model, "messages": [{"role": "system", "content": system}, {"role": "user", "content": text}], "max_tokens": limit}
        if native_json: payload["response_format"] = {"type": "json_object"}
        return payload
    def _extract_content(self, data: dict[str, Any], transport: str) -> str:
        if transport == "openai_responses":
            if isinstance(data.get("output_text"), str) and data["output_text"]: return data["output_text"]
            chunks = [i["text"] for o in data.get("output", []) for i in o.get("content", []) if i.get("type") in {"output_text", "text"} and isinstance(i.get("text"), str)]
            if chunks: return "".join(chunks)
            raise ValueError("missing output text")
        content = data["choices"][0]["message"]["content"]
        if not isinstance(content, str): raise ValueError("missing chat content")
        return content
    def _error(self, code: str, message: str, extra: dict[str, Any] | None = None) -> ProviderResult:
        meta = {"error_code": code, "transport_type": self.config.get("transport_type", "")}; meta.update(extra or {})
        return ProviderResult(self.provider_id, self.provider_type, self.is_configured(), True, json.dumps({"error": code, "message": message}, ensure_ascii=False), meta)

class ProviderCatalog:
    def __init__(self, root: Path) -> None: self.root, self.path = root, root / "ai" / "provider_config.json"
    def _config(self) -> dict[str, Any]:
        raw = read_json(self.path, {}) if self.path.exists() else {}
        if "providers" not in raw: raw = {"default_provider": raw.get("default_provider", "mock"), "providers": {"openai_compatible": {"provider_type": "openai_compatible", **dict(raw.get("openai_compatible", {}))}}}
        return raw
    def default_provider_id(self) -> str: return str(self._config().get("default_provider", "mock"))
    def profile(self, provider_id: str) -> dict[str, Any]:
        profile = dict(self._config().get("providers", {}).get(provider_id, {}))
        if not profile:
            from .ai_connections import ConnectionCatalog
            connection = ConnectionCatalog(self.root).get(provider_id)
            return {"provider_type": "managed_connection", **connection}
        for key, value in {"provider_type": "openai_compatible", "transport_type": "openai_responses", "timeout_seconds": 30, "max_output_tokens": 1200, "allow_real_api": False}.items(): profile.setdefault(key, value)
        return profile
    def list_providers(self) -> list[dict[str, Any]]:
        rows = [{"provider_id": "mock", "provider_type": "mock", "configured": True, "allow_real_api": False, "transport_type": "mock", "model": ""}]
        for provider_id in self._config().get("providers", {}):
            p = OpenAICompatibleProvider(self.root, str(provider_id)); rows.append({"provider_id": p.provider_id, "provider_type": p.provider_type, "configured": p.is_configured(), "allow_real_api": bool(p.config.get("allow_real_api")), "transport_type": p.config.get("transport_type", ""), "base_url": p.config.get("base_url", ""), "model": p.model})
        if not any(row["provider_id"] == "openai_compatible" for row in rows):
            rows.append({"provider_id": "openai_compatible", "provider_type": "openai_compatible", "configured": False, "allow_real_api": False, "transport_type": "legacy_alias", "model": ""})
        from .ai_connections import ConnectionCatalog
        for item in ConnectionCatalog(self.root).list_internal():
            rows.append({"provider_id": item["connection_id"], "provider_type": "managed_connection",
                "configured": ConnectionCatalog(self.root).provider(item["connection_id"]).is_configured(), "allow_real_api": True, "transport_type": item["transport"],
                "base_url": item["base_url"], "model": item["model"], "name": item["name"]})
        return rows
    def get(self, provider_id: str = "", response_override: str = "", model_override: str = "") -> AIProvider:
        selected = provider_id or self.default_provider_id()
        if selected == "openai_compatible":
            selected = next(iter(self._config().get("providers", {})), "openai_compatible")
        if selected == "mock": return MockProvider(response_override=response_override)
        if selected in self._config().get("providers", {}): return OpenAICompatibleProvider(self.root, selected, model_override=model_override)
        from .ai_connections import ConnectionCatalog
        return ConnectionCatalog(self.root).provider(selected, model_override=model_override)
