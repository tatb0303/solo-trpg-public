"""Provider transport and AI safety regression."""
from __future__ import annotations
import json, os, shutil, sys, tempfile, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path: sys.path.insert(0, str(PROJECT_ROOT))
from TRPG_System.app.ai_provider import MockProvider, OpenAICompatibleProvider, ProviderCatalog, json_system_instruction
from TRPG_System.app.ai_connections import ConnectionProvider
from TRPG_System.app.ai_runtime import AIRuntime, ResponseParser
from TRPG_System.app.lobby import LobbyService
from TRPG_System.app.participants import ParticipantRegistry
from TRPG_System.app.repository import TRPGRepository
from TRPG_System.app.storage import write_json
from TRPG_System.app.session_runtime import SessionRuntime

SOURCE = PROJECT_ROOT / "TRPG_System"
SECRET = "v20-test-secret-never-persist"

def check(value: bool, message: str) -> None:
    if not value: raise AssertionError(message)

class Handler(BaseHTTPRequestHandler):
    calls: list[dict] = []
    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode())
        self.calls.append({"path": self.path, "body": body, "auth": self.headers.get("Authorization", "")})
        output = json.dumps({"response_type": "player_action", "intent": "Observe", "action_type": "inspect", "visibility": "public"})
        response = {"output_text": output} if self.path.endswith("/responses") else {"choices": [{"message": {"content": output}}]}
        data = json.dumps(response).encode(); self.send_response(200); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
    def log_message(self, *args) -> None: return

class FixedProvider:
    def __init__(self, content: str, metadata: dict | None = None) -> None:
        self.content, self.metadata = content, metadata or {}
    def generate(self, _prompt: dict):
        content, metadata = self.content, self.metadata
        return type("FixedResult", (), {"to_dict": lambda self: {"content":content,"metadata":metadata}})()

def config(root: Path, url: str, allow: bool = True) -> None:
    write_json(root / "ai" / "provider_config.json", {"schema_version": "test", "default_provider": "responses", "providers": {
        "responses": {"provider_type": "openai_compatible", "transport_type": "openai_responses", "base_url": url, "model": "test-responses", "api_key_env": "TRPG_TEST_API_KEY", "allow_real_api": allow, "timeout_seconds": 2, "max_output_tokens": 77},
        "chat": {"provider_type": "openai_compatible", "transport_type": "openai_chat_completions", "base_url": url, "model": "test-chat", "api_key_env": "TRPG_TEST_API_KEY", "allow_real_api": True, "timeout_seconds": 2, "max_output_tokens": 88}}})

def main() -> None:
    with tempfile.TemporaryDirectory(prefix="trpg_v20_ai_") as name:
        root = Path(name) / "TRPG_System"; shutil.copytree(SOURCE, root, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "backups"))
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler); thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        url = f"http://127.0.0.1:{server.server_address[1]}/v1"; config(root, url, False)
        os.environ["TRPG_TEST_API_KEY"] = SECRET
        disabled = OpenAICompatibleProvider(root, "responses").generate({"runtime_role": "player"})
        check(disabled.metadata["error_code"] == "real_api_disabled" and not Handler.calls, "disabled provider sent request")
        config(root, url, True); del os.environ["TRPG_TEST_API_KEY"]
        missing = OpenAICompatibleProvider(root, "responses").generate({"runtime_role": "player"})
        check(missing.metadata["error_code"] == "provider_not_configured", "missing key error unclear")
        os.environ["TRPG_TEST_API_KEY"] = SECRET
        for profile, path in (("responses", "/v1/responses"), ("chat", "/v1/chat/completions")):
            result = OpenAICompatibleProvider(root, profile).generate({"runtime_role": "player", "test": profile})
            check(result.dry_run is False and Handler.calls[-1]["path"] == path, f"{profile} transport failed")
        check(Handler.calls[-2]["body"]["max_output_tokens"] == 77, "Responses token field wrong")
        check(Handler.calls[-1]["body"]["max_tokens"] == 88, "Chat token field wrong")
        check("Return exactly one valid JSON object" in Handler.calls[-2]["body"]["instructions"], "Responses system instruction missing")
        check(Handler.calls[-2]["body"]["text"]["format"]["type"] == "json_object", "Responses JSON mode missing")
        check(Handler.calls[-1]["body"]["messages"][0]["role"] == "system" and Handler.calls[-1]["body"]["response_format"]["type"] == "json_object", "Chat JSON protocol missing")
        generated_mock = json.loads(MockProvider().generate({"case_generation":True,"runtime_role":"dm","generation_brief":"雪山旅馆"}).content)
        check(generated_mock["response_type"] == "case_package" and generated_mock["title"] and generated_mock["public_intro"], "Mock case generation protocol missing")
        check(all(generated_mock[name] for name in ("dm_hidden","locations","npcs","events","initial_clues")), "Mock case generation content incomplete")
        common = {"connection_id":"shape","base_url":"http://127.0.0.1:1","model":"shape","max_output_tokens":50,"method":"POST","proxy_bypass":True}
        transport_bodies = {}
        for transport in ("anthropic_messages", "gemini_interactions", "ollama_chat"):
            _, _, body = ConnectionProvider({**common, "transport":transport}, "key")._request({"runtime_role":"dm"})
            transport_bodies[transport] = body
        check("Return exactly one valid JSON object" in transport_bodies["anthropic_messages"]["system"], "Anthropic system prompt missing")
        check("system_instruction" in transport_bodies["gemini_interactions"] and transport_bodies["gemini_interactions"]["generation_config"]["response_mime_type"] == "application/json", "Gemini JSON protocol missing")
        check(transport_bodies["ollama_chat"]["messages"][0]["role"] == "system" and transport_bodies["ollama_chat"]["format"] == "json", "Ollama JSON protocol missing")
        catalog_text = json.dumps(ProviderCatalog(root).list_providers())
        check(SECRET not in catalog_text and "api_key_env" not in catalog_text, "provider API exposed secret/key field")
        repo = TRPGRepository(root)
        while len(repo.list_characters()) < 2:
            index = len(repo.list_characters()) + 1
            repo.create_character(
                f"Public AI Test Investigator {index}",
                {
                    "basic_profile": {"identity": "public test investigator"},
                    "stats": {"STR": 2, "DEX": 2, "OBS": 2, "IDEA": 2, "WILL": 2, "SOC": 3, "TALENT": 3},
                },
            )
        ids = [str(x.get("id")) for x in repo.list_characters() if x.get("id")]
        old_context = AIRuntime(root, MockProvider()).context_builder.build_player_context(ids[0])
        check(old_context["own_character"]["personality_layer"] == {
            "personality_tendency":"", "values":"", "fears":"", "boundaries":""
        }, "legacy character personality compatibility failed")
        check(old_context["own_character"]["talent_ability"] == {"description":"", "linked_stat":"TALENT"},
              "legacy character talent compatibility failed")
        base = repo.load_character_base(ids[0])
        personality = {"personality_tendency":"calm", "values":"protect allies", "fears":"deep water", "boundaries":"never betray a friend"}
        base["profile"]["personality_layer"] = personality
        talent_description = "Hear truthful echoes left in old buildings"
        base["profile"]["talent_ability"] = {"description":talent_description, "linked_stat":"TALENT"}
        write_json(root / "characters" / "base" / f"{ids[0]}.json", base)
        registry = ParticipantRegistry(root); registry.create("ai_player", "AI", "ai_v20", controlled_character_ids=[ids[0]], metadata={"provider_profile_id": "responses"})
        personality_prompt = AIRuntime(root, MockProvider()).render_prompt_from_v6_context("ai_v20")
        check(personality_prompt["context"]["own_character"]["personality_layer"] == personality and
              personality_prompt["context"]["own_character"]["basic_profile"], "AI Player did not receive its base/personality profile")
        check(personality_prompt["context"]["own_character"]["talent_ability"]["description"] == talent_description,
              "AI Player did not receive its own talent ability")
        check(personality_prompt["context"]["character_roleplay_policy"]["reason_required"] and
              "reason" in personality_prompt["response_protocol"]["required_fields"], "personality reason protocol was not activated")
        check("binding roleplay constraints" in json_system_instruction(personality_prompt), "AI Player hard personality instruction missing")
        without_reason = MockProvider(response_override=json.dumps({"response_type":"player_action","intent":"Observe","action_type":"inspect","visibility":"public"}))
        rejected_personality = AIRuntime(root, without_reason).run_ai_player_turn("ai_v20")
        check(not rejected_personality["accepted"] and rejected_personality["parsed_response"]["error_code"] == "personality_reason_required" and
              rejected_personality["action_result"] is None, "personality action without reason reached ActionQueue")
        with_reason = MockProvider(response_override=json.dumps({"response_type":"player_action","intent":"Observe","action_type":"inspect",
            "visibility":"public","reason":"I stay calm and protect my allies without crossing my boundary."}))
        accepted_personality = AIRuntime(root, with_reason).run_ai_player_turn("ai_v20")
        check(accepted_personality["accepted"], "personality action with reason was rejected")
        talent_provider = MockProvider(response_override=json.dumps({"response_type":"player_action","intent":"Listen to the archive wall",
            "action_type":"inspect","visibility":"public","reason":"The ability applies to old buildings.","talent_use":True,
            "requested_check":{"requested":True,"stat":"OBS","situational_modifier":99}}))
        talent_action = AIRuntime(root, talent_provider).run_ai_player_turn("ai_v20")
        forced_check = talent_action["parsed_response"]["action_request"]["requested_check"]
        check(talent_action["accepted"] and forced_check["stat"] == "TALENT" and forced_check["situational_modifier"] == 0,
              "AI talent use was not forced through the TALENT check")
        invalid_talent_type = ResponseParser().parse(json.dumps({"response_type":"player_action","intent":"Listen","action_type":"inspect",
            "visibility":"public","talent_use":"yes"}), {"participant_type":"ai_player","controlled_character_ids":[ids[0]]})
        check(invalid_talent_type["error_code"] == "invalid_talent_use_type", "non-boolean AI talent declaration was accepted")
        if len(ids) > 1:
            registry.create("ai_player", "Blank Talent AI", "ai_blank_talent", controlled_character_ids=[ids[1]])
            blank_context = AIRuntime(root, MockProvider()).context_builder.build_player_context(ids[1])
            check(talent_description not in json.dumps(blank_context), "another AI Player received a different character's talent")
            blank_provider = MockProvider(response_override=json.dumps({"response_type":"player_action","intent":"Invent a talent",
                "action_type":"inspect","visibility":"public","talent_use":True}))
            rejected_blank = AIRuntime(root, blank_provider).run_ai_player_turn("ai_blank_talent")
            check(not rejected_blank["accepted"] and rejected_blank["parsed_response"]["error_code"] == "invalid_talent_use",
                  "blank talent character invoked a unique talent")
        invalid = AIRuntime(root, type("Bad", (), {"provider_id": "bad", "provider_type": "mock", "dry_run": True, "is_configured": lambda s: True, "generate": lambda s,p: type("R", (), {"content": "not json", "to_dict": lambda s: {"provider_id":"bad","provider_type":"mock","configured":True,"dry_run":True,"content":"not json","metadata":{}}})()})()).run_ai_player_turn("ai_v20")
        check(invalid["parsed_response"]["error_code"] == "invalid_json", "ResponseParser did not reject invalid JSON")
        fenced = ResponseParser().parse('```json\n{"response_type":"dm_narration","text":"ok","proposals":[]}\n```', {"participant_type":"ai_dm"})
        prefixed = ResponseParser().parse('Result:\n{"response_type":"dm_narration","text":"ok","proposals":[]}', {"participant_type":"ai_dm"})
        check(fenced["ok"] and prefixed["ok"], "ResponseParser did not recover wrapped JSON")
        missing_dm = ResponseParser().parse('{"response_type":"dm_narration","proposals":[]}', {"participant_type":"ai_dm"})
        missing_player = ResponseParser().parse('{"response_type":"player_action","intent":"Look","action_type":"inspect"}', {"participant_type":"ai_player","controlled_character_ids":["0001"]})
        check(missing_dm["error_code"] == "missing_dm_fields" and missing_player["error_code"] == "missing_action_fields", "required AI protocol fields were not enforced")
        registry.create("ai_dm", "AI DM", "ai_dm_v20", metadata={"provider_profile_id": "responses"})
        dm_talents = AIRuntime(root, MockProvider()).context_builder.build_dm_context()["player_character_states"]
        check(any(item.get("talent_ability", {}).get("description") == talent_description for item in dm_talents),
              "AI DM did not receive player talent descriptions")
        session_runtime = SessionRuntime(root); session = session_runtime.create_session("AI DM", "", ["ai_dm_v20", "ai_v20"]); session_id = session["session_id"]
        session_runtime.set_active_dm(session_id, "ai_dm_v20")
        forged = MockProvider(response_override=json.dumps({"response_type": "dm_narration", "text": "fake", "random_result": 20, "proposals": []}))
        rejected_dm = AIRuntime(root, forged).run_ai_dm_response("ai_dm_v20", session_id)
        check(not rejected_dm["accepted"] and rejected_dm["parsed_response"]["error_code"] == "ai_direct_write_forbidden", "AI DM forged random result")
        accepted_dm = AIRuntime(root, MockProvider()).run_ai_dm_response("ai_dm_v20", session_id)
        check(accepted_dm["accepted"] and accepted_dm["action_result"]["accepted"], "active AI DM did not pass through DM Runtime")
        lobby = LobbyService(root); case_user = lobby.create_user("Case Generator")
        case_identity = lobby.create_identity(case_user["user_id"], "dm"); case_dm_id = case_identity["participant"]["participant_id"]
        generated_case = lobby.generate_case({"user_id":case_user["user_id"],"participant_id":case_dm_id,
            "provider_profile_id":"mock","generation_brief":"雪山旅馆"})
        stored_case = lobby.cases.load_case(generated_case["case_id"])
        check(stored_case["source"] == "live_ai_dm" and stored_case["owner_user_id"] == case_user["user_id"] and
              stored_case["owner_participant_id"] == case_dm_id, "AI-generated Case ownership/source incorrect")
        before_cases = len(lobby.cases.list_cases())
        empty_title = {**generated_mock, "title":""}
        player_visible = json.loads(json.dumps(generated_mock)); player_visible["events"][0]["visibility"] = "player"
        forbidden_owner = {**generated_mock, "owner_user_id":"forged"}
        invalid_responses = [FixedProvider("not json"), FixedProvider(json.dumps(empty_title)),
            FixedProvider(json.dumps(player_visible)), FixedProvider(json.dumps(forbidden_owner)),
            FixedProvider(json.dumps({"error":"provider_timeout","message":"Provider timed out."}), {"error_code":"provider_timeout"})]
        for bad_provider in invalid_responses:
            with patch("TRPG_System.app.lobby.ProviderCatalog.get", return_value=bad_provider):
                try: lobby.generate_case({"user_id":case_user["user_id"],"participant_id":case_dm_id,"provider_profile_id":"mock"})
                except ValueError: pass
                else: raise AssertionError("invalid generated Case was accepted")
        check(len(lobby.cases.list_cases()) == before_cases, "invalid generated Case left a partial record")
        all_text = json.dumps(invalid) + (root / "ai" / "provider_config.json").read_text(encoding="utf-8")
        check(SECRET not in all_text, "secret leaked into result/config")
        server.shutdown(); server.server_close(); os.environ.pop("TRPG_TEST_API_KEY", None)
    print("PASS: AI provider transports, safety, and parser regression completed")

if __name__ == "__main__": main()
