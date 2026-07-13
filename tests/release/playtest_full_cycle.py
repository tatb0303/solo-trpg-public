"""Isolated ten-round release playtest through the current HTTP API."""
from __future__ import annotations

import hashlib, http.client, json, sys, tempfile, threading
from pathlib import Path
from urllib.parse import urlencode

PROJECT_ROOT = Path(__file__).resolve().parents[2]
FORMAL_ROOT = PROJECT_ROOT / "TRPG_System"
PLAYER_HTML = FORMAL_ROOT / "api" / "web" / "player.html"
DM_HTML = FORMAL_ROOT / "api" / "web" / "dm.html"
sys.path.insert(0, str(PROJECT_ROOT))

from launcher import initialize_playtest_environment
from TRPG_System.api.server import make_server
from TRPG_System.app.participants import ParticipantRegistry
from TRPG_System.app.repository import TRPGRepository
from TRPG_System.app.storage import read_json, write_json

DM, PLAYER, OBSERVER = "release_dm", "release_player", "release_observer"
STATS = {"STR": 2, "DEX": 2, "OBS": 3, "IDEA": 2, "WILL": 3, "SOC": 2, "TALENT": 2}
AUTH_BY_USER, AUTH_BY_PARTICIPANT = {}, {}
ACTIVE_AUTH = {}
AUTH_COUNTER = 0
ACTIVE_IDENTITY_BY_COOKIE = {}


def check(value, message):
    if not value:
        raise AssertionError(message)


def activate_test_identity(port, auth):
    identity_id = str(auth.get("identity_id", "")); cookie=str(auth.get("cookie", ""))
    if not identity_id or ACTIVE_IDENTITY_BY_COOKIE.get(cookie)==identity_id: return
    body = json.dumps({"identity_id": identity_id}).encode()
    headers = {"Content-Type":"application/json","Origin":f"http://127.0.0.1:{port}","Cookie":auth["cookie"],"X-CSRF-Token":auth["csrf"]}
    conn=http.client.HTTPConnection("127.0.0.1",port,timeout=15);conn.request("POST","/api/auth/active-identity",body,headers);response=conn.getresponse();result=json.loads(response.read().decode());conn.close();check(response.status==200,f"identity activation failed: {result}");ACTIVE_IDENTITY_BY_COOKIE[cookie]=identity_id


def request(port, method, path, payload=None, ok=True):
    global ACTIVE_AUTH, AUTH_COUNTER
    if method == "POST" and path == "/api/lobby/users":
        AUTH_COUNTER += 1
        return request(port, "POST", "/api/auth/register", {"username": f"release_user_{AUTH_COUNTER}", "display_name": str((payload or {}).get("display_name", "Release User")), "password": "SafePass_123"}, ok)
    body = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
    auth = ACTIVE_AUTH
    candidate_user = str((payload or {}).get("user_id", "")) if payload else ""
    target_paths={"/api/characters/bind","/api/ai/bind","/api/ai/run","/api/ai/dm-mode","/api/ai/providers/test"};actor_keys=("dm_participant_id","from_participant_id") if path in target_paths else ("participant_id","dm_participant_id","from_participant_id")
    candidate_participant = next((str((payload or {}).get(key, "")) for key in actor_keys if (payload or {}).get(key)), "")
    parsed_url = __import__("urllib.parse").parse.urlparse(path); query_values = __import__("urllib.parse").parse.parse_qs(parsed_url.query)
    candidate_user = candidate_user or str(query_values.get("user_id", [""])[0]); candidate_participant = candidate_participant or str(query_values.get("participant_id", [""])[0])
    role_hint="player" if path.startswith("/api/lobby/player") else "dm" if path.startswith("/api/lobby/dm") else ""
    if role_hint and f"{candidate_user}:{role_hint}" in AUTH_BY_USER: auth=AUTH_BY_USER[f"{candidate_user}:{role_hint}"]
    elif candidate_participant in AUTH_BY_PARTICIPANT: auth = AUTH_BY_PARTICIPANT[candidate_participant]
    elif candidate_user in AUTH_BY_USER: auth = AUTH_BY_USER[candidate_user]
    if auth.get("identity_id") and path != "/api/auth/active-identity": activate_test_identity(port,auth)
    headers = {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"} if body else {"Origin": f"http://127.0.0.1:{port}"}
    if auth.get("cookie"): headers["Cookie"] = auth["cookie"]
    if method not in {"GET", "HEAD"} and auth.get("csrf"): headers["X-CSRF-Token"] = auth["csrf"]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    conn.request(method, path, body=body, headers=headers)
    response = conn.getresponse()
    set_cookie = response.getheader("Set-Cookie") or ""
    result = json.loads(response.read().decode())
    conn.close()
    if path in {"/api/auth/register", "/api/auth/login"} and response.status < 400:
        auth = {"cookie": set_cookie.split(";", 1)[0], "csrf": str(result.get("csrf_token", ""))}; user_id = str(result.get("user", {}).get("user_id", "")); AUTH_BY_USER[user_id] = auth; ACTIVE_AUTH = auth
    if path == "/api/lobby/identity" and response.status < 400:
        auth={**auth,"identity_id":str(result.get("identity",{}).get("identity_id",""))};AUTH_BY_PARTICIPANT[str(result.get("participant", {}).get("participant_id", ""))] = auth;AUTH_BY_USER[f'{result.get("user",{}).get("user_id","")}:{result.get("identity",{}).get("role","")}']=auth;ACTIVE_AUTH=auth;activate_test_identity(port,auth)
    if path == "/api/ai/participants" and response.status < 400:
        AUTH_BY_PARTICIPANT[str(result.get("participant", {}).get("participant_id", ""))] = auth
    check(response.status < 400 if ok else response.status >= 400, f"{method} {path}: {result}")
    return result


def query(path, **values):
    return f"{path}?{urlencode(values)}"


def snapshot(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file() and "__pycache__" not in p.parts}


def create_case(port, dm_id):
    case = request(port, "POST", "/api/cases", {
        "participant_id": dm_id, "title": "The Silent Signal",
        "public_intro": "Trace the signal and close its source before dawn.",
    })["case"]
    case_id = case["case_id"]
    for name, public, hidden in [
        ("Relay Hall", "A relay hall with a stopped clock.", "The clock masks the signal."),
        ("Lower Archive", "A flooded archive below.", "The source is behind cabinet seven."),
    ]:
        request(port, "POST", f"/api/cases/{case_id}/locations", {
            "participant_id": dm_id, "name": name, "public_description": public, "hidden_note": hidden})
    for clue in ["The clock stopped at 03:17.", "Cabinet seven carries fresh copper dust."]:
        request(port, "POST", f"/api/cases/{case_id}/clues", {
            "participant_id": dm_id, "text": clue, "visibility": "public"})
    for secret in ["The signal is a recorded memory.", "Breaking the relay releases a final pulse."]:
        request(port, "POST", f"/api/cases/{case_id}/hidden", {"participant_id": dm_id, "text": secret})
    event_ids = []
    for name in ["Relay Wakes", "Signal Ends"]:
        changed = request(port, "POST", f"/api/cases/{case_id}/events", {
            "participant_id": dm_id, "name": name, "description": f"{name} event."})["case"]
        event_ids.append(changed["events"][-1]["event_id"])
    return case_id, event_ids


def ten_rounds(port, session_id, character_id, event_id, dm_id, player_id):
    plans = [
        ("enter", "Enter the hall and note obvious exits.", False, "OBS", 0),
        ("inspect", "Inspect the stopped clock.", True, "OBS", 25),
        ("listen", "Listen for a pattern in the static.", False, "IDEA", 0),
        ("trace", "Trace the copper dust.", True, "OBS", -29),
        ("descend", "Descend into the lower archive.", False, "DEX", 0),
        ("resist", "Hold steady during a memory pulse.", True, "WILL", 25),
        ("question", "Question the archive custodian.", True, "SOC", -29),
        ("open", "Open cabinet seven carefully.", True, "DEX", 25),
        ("deduce", "Connect the clock time to the signal.", True, "IDEA", -29),
        ("close", "Disconnect the relay.", True, "WILL", 25),
    ]
    audit = []
    for number, (kind, intent, asks, stat, modifier) in enumerate(plans, 1):
        action = request(port, "POST", "/api/actions", {
            "session_id": session_id, "participant_id": player_id, "actor_type": "character",
            "actor_id": character_id, "action_type": kind, "intent": intent,
            "purpose": f"round {number}", "visibility": "public",
            "requested_check": {"requested": True, "stat": stat, "reason": intent} if asks else {},
        })
        check(action["queued"]["status"] == "awaiting_dm_review", f"round {number} was not held for DM review")
        review_payload = {
            "session_id": session_id, "queue_id": action["queued"]["queue_id"],
            "participant_id": dm_id, "decision": "check" if asks else "approve",
        }
        if asks:
            review_payload.update({"actor_id": character_id, "stat": stat,
                                   "situational_modifier": modifier, "purpose": intent,
                                   "visibility": "player"})
        reviewed = request(port, "POST", "/api/actions/review", review_payload)
        check(reviewed["review"]["result"]["accepted"], f"round {number} rejected")
        request(port, "POST", "/api/dm/actions", {"session_id": session_id, "participant_id": dm_id,
                "action_type": "public_narration", "content": f"Round {number}: the world responds."})
        rolled = None
        if asks:
            rolled = reviewed["resolution"]["check"]
            check(rolled["random_source"] == "TRPG_System.random.random_core.roll_d100", "non-core roll")
        operation = ""
        if number == 4:
            request(port, "POST", "/api/dm/actions", {"session_id": session_id, "participant_id": dm_id,
                    "action_type": "trigger_event", "event_id": event_id, "content": "The relay wakes.",
                    "payload": {"facts": {"copper_trace_found": True}}})
            operation = "trigger"
        if number == 6:
            request(port, "POST", "/api/dm/actions", {"session_id": session_id, "participant_id": dm_id,
                    "action_type": "private_dm_note", "content": "The pulse carries a hidden personal memory."})
        if number == 7:
            request(port, "POST", "/api/feedback", {"session_id": session_id, "participant_id": dm_id,
                    "to_participant_id": player_id, "message": "You recognize the custodian's hesitation."})
        if number == 10:
            request(port, "POST", "/api/dm/actions", {"session_id": session_id, "participant_id": dm_id,
                    "action_type": "resolve_event", "event_id": event_id, "content": "The relay falls silent.",
                    "payload": {"effects": {"relay_closed": True}}})
            operation = "resolve"
        audit.append({"round": number, "player_action": kind, "intent": intent,
                      "requested_check": asks, "dm_decision": "accepted", "stat": stat if asks else "",
                      "modifier": modifier if asks else 0, "roll": (rolled or {}).get("roll", {}).get("result"),
                      "classification": (rolled or {}).get("classification", {}).get("outcome", ""),
                      "event_operation": operation})
    return audit


def run():
    player_html = PLAYER_HTML.read_text(encoding="utf-8")
    dm_html = DM_HTML.read_text(encoding="utf-8")
    check("playerStatusBar" in player_html and "action-dock" in player_html and "characterModal" in player_html, "product Player UI missing")
    check("dm-console" in dm_html and "data-tab=\"roll\"" in dm_html and "data-tab=\"ai\"" in dm_html, "product DM console missing")
    check("dm_hidden" not in player_html and "api_key_env" not in player_html + dm_html, "frontend exposed protected fields")
    formal_before = snapshot(FORMAL_ROOT)
    with tempfile.TemporaryDirectory(prefix="trpg_release_") as temp:
        root = Path(temp) / "TRPG_System"
        initialized = initialize_playtest_environment(root)
        check(all(initialized[k] == 0 for k in ["participants", "characters", "sessions", "cases"]), "dirty bootstrap")
        registry = ParticipantRegistry(root)
        registry.create("observer", "Release Observer", OBSERVER)
        npc_id = TRPGRepository(root).create_npc(
            "Archive Custodian",
            {"role": "witness", "current_relation": "guarded"},
            {"secret": "The custodian heard the relay before the clock stopped."},
        )
        server = make_server(root, "127.0.0.1", 0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            dm_user = request(port, "POST", "/api/lobby/users", {"display_name": "Release DM User"})["user"]
            dm_identity = request(port, "POST", "/api/lobby/identity", {"user_id": dm_user["user_id"], "role": "dm"})
            dm_id = dm_identity["participant"]["participant_id"]
            participants_data = read_json(root / "participants" / "participants.json", {"participants": []})
            observer_row = next(item for item in participants_data["participants"] if item["participant_id"] == OBSERVER)
            observer_row.setdefault("metadata", {})["created_by_dm"] = dm_id; write_json(root / "participants" / "participants.json", participants_data)
            AUTH_BY_PARTICIPANT[OBSERVER] = AUTH_BY_USER[dm_user["user_id"]]
            player_user = request(port, "POST", "/api/lobby/users", {"display_name": "Release Player User"})["user"]
            player_identity = request(port, "POST", "/api/lobby/identity", {"user_id": player_user["user_id"], "role": "player"})
            player_id = player_identity["participant"]["participant_id"]
            character = request(port, "POST", "/api/lobby/player/create-character", {
                "user_id": player_user["user_id"], "participant_id": player_id, "name": "Mira Vale", "gender": "female",
                "age": 31, "identity": "signal investigator", "appearance": "grey field coat",
                "family_background": "", "stats": STATS})["character"]
            character_id = character["id"]
            spare = request(port, "POST", "/api/lobby/player/create-character", {
                "user_id": player_user["user_id"], "participant_id": player_id, "name": "Spare Vale", "gender": "female",
                "age": 29, "identity": "reserve investigator", "appearance": "dark coat", "family_background": "", "stats": STATS})["character"]
            ParticipantRegistry(root).bind_character(player_id, spare["id"])
            unbound = request(port, "POST", "/api/lobby/player/unbind-character", {"user_id": player_user["user_id"],
                "participant_id": player_id, "character_id": spare["id"]})
            check(unbound["unbound"] and spare["id"] not in ParticipantRegistry(root).get(player_id).controlled_character_ids, "Player character unbind failed")
            case_id, events = create_case(port, dm_id)
            room = request(port, "POST", "/api/rooms/create", {"user_id": dm_user["user_id"],
                "participant_id": dm_id, "case_id": case_id, "title": "Ten-Round Playtest",
                "description": "Release room", "max_players": 2, "public_recruiting": True})["room"]
            room_id = room["room_id"]
            check(room["status"] == "DRAFT", "Room did not start in DRAFT")
            request(port, "POST", f"/api/rooms/{room_id}/recruit", {"user_id": dm_user["user_id"], "participant_id": dm_id})
            public_rooms = request(port, "GET", "/api/rooms")["rooms"]
            listed_room = next(item for item in public_rooms if item["room_id"] == room_id)
            check(listed_room["description"] == "Release room", "Room description missing from Player API")
            ai_created = request(port, "POST", "/api/ai/participants", {"user_id": dm_user["user_id"],
                "dm_participant_id": dm_id, "room_id": room_id, "participant_type": "ai_dm",
                "display_name": "Release AI DM", "provider_profile_id": "mock"})
            ai_dm_id = ai_created["participant"]["participant_id"]
            check(not ai_created["session"] and ai_created["membership"]["status"] == "approved", "Pre-session AI membership failed")
            ai_player_created = request(port, "POST", "/api/ai/participants", {"user_id": dm_user["user_id"],
                "dm_participant_id": dm_id, "room_id": room_id, "participant_type": "ai_player",
                "display_name": "Release AI Player", "provider_profile_id": "mock", "character_id": spare["id"]})
            ai_player_id = ai_player_created["participant"]["participant_id"]
            request(port, "POST", f"/api/rooms/{room_id}/join-request", {"user_id": player_user["user_id"],
                "participant_id": player_id, "character_id": character_id})
            direct_join = request(port, "POST", "/api/lobby/player/join-session", {"user_id": player_user["user_id"],
                "participant_id": player_id, "session_id": "not-running", "character_id": character_id}, ok=False)
            self_approve = request(port, "POST", f"/api/rooms/{room_id}/approve", {"user_id": player_user["user_id"],
                "participant_id": player_id, "player_participant_id": player_id}, ok=False)
            other_dm_user = request(port, "POST", "/api/lobby/users", {"display_name": "Other DM"})["user"]
            other_dm_id = request(port, "POST", "/api/lobby/identity", {"user_id": other_dm_user["user_id"], "role": "dm"})["participant"]["participant_id"]
            other_dm_manage = request(port, "POST", f"/api/rooms/{room_id}/reject", {"user_id": other_dm_user["user_id"],
                "participant_id": other_dm_id, "player_participant_id": player_id}, ok=False)
            player_view = request(port, "GET", query("/api/rooms/mine", user_id=player_user["user_id"], participant_id=player_id))
            check(len(player_view["memberships"]) == 1 and "memberships" not in player_view["memberships"][0]["room"], "Player saw other requests")
            request(port, "POST", f"/api/rooms/{room_id}/approve", {"user_id": dm_user["user_id"],
                "participant_id": dm_id, "player_participant_id": player_id})
            started = request(port, "POST", f"/api/rooms/{room_id}/start", {"user_id": dm_user["user_id"], "participant_id": dm_id})
            session_id = started["session"]["session_id"]
            check(started["room"]["status"] == "RUNNING", "Room did not enter RUNNING")
            check(player_id in started["session"]["participants"] and dm_id in started["session"]["participants"], "Session membership incorrect")
            check(character_id in ParticipantRegistry(root).get(player_id).controlled_character_ids, "Character binding incorrect")
            check(ai_dm_id in started["session"]["participants"], "Prepared AI DM did not enter Session")
            check(ai_player_id in started["session"]["participants"], "Prepared AI Player did not enter Session")
            ai_feedback = request(port, "POST", "/api/dm/actions", {"session_id": session_id, "participant_id": dm_id,
                "controller_type": "human_dm_controller", "action_type": "player_feedback",
                "target_participant_id": ai_player_id, "content": "Inspect the room and report what you notice."})
            ai_rows = ai_feedback.get("ai_round", {}).get("results", [])
            check(any(row.get("participant_id") == ai_player_id and row.get("status") == "completed" for row in ai_rows), "DM message did not trigger AI Player")
            repeated = server.RequestHandlerClass.api.ai_scheduler.run_round(session_id, {"event_id": ai_feedback["ai_round"]["source_event_id"], "event_type": "dm_player_feedback", "actor": dm_id, "payload": {}})
            check(sum(1 for row in repeated["results"] if row.get("participant_id") == ai_player_id) == 1, "AI trigger idempotency failed")
            running_join = request(port, "POST", f"/api/rooms/{room_id}/join-request", {"user_id": player_user["user_id"],
                "participant_id": player_id, "character_id": character_id}, ok=False)
            running_unbind = request(port, "POST", "/api/lobby/player/unbind-character", {"user_id": player_user["user_id"],
                "participant_id": player_id, "character_id": character_id}, ok=False)
            check(running_unbind.get("error") == "PermissionError", "RUNNING Session character was unbound")
            server.RequestHandlerClass.api.runtime.add_participant(session_id, OBSERVER)
            restored_player = request(port, "GET", query("/api/lobby/player", user_id=player_user["user_id"]))
            check(restored_player["identity"]["participant_id"] == player_id and any(item["session_id"] == session_id for item in restored_player["sessions"]), "Lobby recovery failed")
            forged = request(port, "GET", query("/api/lobby/entry", user_id=player_user["user_id"], participant_id=dm_id, role="player", session_id=session_id), ok=False)
            check(forged.get("error"), "User used another Participant")
            luck = request(port, "POST", "/api/luck/session", {"session_id": session_id, "participant_id": dm_id})["luck"]
            rounds = ten_rounds(port, session_id, character_id, events[0], dm_id, player_id)
            luck_check = request(port, "POST", "/api/luck/check", {"session_id": session_id,
                "participant_id": dm_id, "actor_id": character_id, "purpose": "Preserve the final tape.",
                "visibility": "player"})["check"]
            check("threshold" not in json.dumps(luck_check.get("public_result", {})), "luck threshold leaked")
            observer_error = request(port, "POST", "/api/actions", {"session_id": session_id,
                "participant_id": OBSERVER, "actor_type": "character", "actor_id": character_id,
                "action_type": "inspect", "intent": "Observer action."}, ok=False)
            control_error = request(port, "POST", "/api/actions", {"session_id": session_id,
                "participant_id": player_id, "actor_type": "character", "actor_id": "not_owned",
                "action_type": "inspect", "intent": "Other character."}, ok=False)
            check(observer_error.get("error") == "actor_mismatch", "observer was accepted as a browser actor")
            check(control_error.get("error") == "resource_forbidden", f"player controlled another character: {control_error}")
            before_context = request(port, "GET", query("/api/context", participant_id=player_id))
            before_current = before_context["context"]["visible_state"]["characters"][0]["current"]
            conclusion = request(port, "POST", "/api/conclusion-generate", {"session_id": session_id,
                "participant_id": dm_id, "draft": {"public_summary": "Mira silenced the relay.",
                "dm_hidden_summary": "The pulse copied part of Mira's memory.",
                "character_updates": [{"character_id": character_id, "san": 57,
                    "tags_added": ["heard_the_silent_signal"], "note": "Relay case aftermath."}],
                "case_archive": {"archive_note": "Relay source closed."}}})["conclusion"]
            proposal = conclusion["character_update_proposals"][0]
            check(proposal["status"] == "pending_dm_approval", "proposal bypassed approval")
            proposed_context = request(port, "GET", query("/api/context", participant_id=player_id))
            proposed_current = proposed_context["context"]["visible_state"]["characters"][0]["current"]
            check(before_current == proposed_current, "proposal mutated character current")
            request(port, "POST", "/api/conclusion-approve-character-update", {"session_id": session_id,
                "participant_id": dm_id, "proposal_id": proposal["proposal_id"]})
            request(port, "POST", "/api/session/control", {"session_id": session_id,
                "participant_id": dm_id, "command": "end"})
            archived = request(port, "POST", "/api/conclusion-archive-case", {"session_id": session_id, "participant_id": dm_id})
            replay = request(port, "GET", query("/api/replay", session_id=session_id, participant_id=dm_id))["replay"]
            player = request(port, "GET", query("/api/dashboard", participant_id=player_id, session_id=session_id))
            dm_log = request(port, "GET", query("/api/dm/log", session_id=session_id, participant_id=dm_id))["dm_log"]
            check("hidden personal memory" not in json.dumps(player), "hidden note leaked")
            check("dm_hidden_summary" not in json.dumps(player), "Player dashboard exposed DM conclusion data")
            dm_replay = request(port, "GET", query("/api/replay", session_id=session_id, participant_id=dm_id))["replay"]
            check("hidden personal memory" in json.dumps(dm_replay), "DM hidden note missing from replay")
            player_replay = request(port, "GET", query("/api/replay", session_id=session_id, participant_id=player_id))["replay"]
            check("hidden personal memory" not in json.dumps(player_replay), "hidden note leaked through player replay")
            anonymous_replay = request(port, "GET", query("/api/replay", session_id=session_id), ok=False)
            stored_character = TRPGRepository(root).load_character(character_id)
            current = dict(stored_character.get("current", stored_character))
            check(current.get("SAN") == 57 and "heard_the_silent_signal" in current.get("tags", []), "approved state missing")
            check(character_id not in ParticipantRegistry(root).get(player_id).controlled_character_ids, "ended Session did not release character binding")
            classes = {r["classification"] for r in rounds if r["classification"]}
            check(any("success" in x for x in classes) and any("failure" in x for x in classes), f"roll coverage {classes}")
            check(len(rounds) == 10 and len(replay["records"]) >= 20, "round/replay incomplete")
            check(archived["case"]["status"] == "archived", "case not archived")
            other_delete = request(port, "POST", "/api/lobby/dm/delete-session", {"user_id": other_dm_user["user_id"],
                "participant_id": other_dm_id, "session_id": session_id}, ok=False)
            check(other_delete.get("error") == "PermissionError", "another DM deleted the Session")
            removed = request(port, "POST", "/api/lobby/player/archive-session", {"user_id": player_user["user_id"],
                "participant_id": player_id, "session_id": session_id})
            check(removed["archived"], "player could not remove ended Session from lobby")
            deleted = request(port, "POST", "/api/lobby/dm/delete-session", {"user_id": dm_user["user_id"],
                "participant_id": dm_id, "session_id": session_id})
            check(deleted["deleted"] and not (root / "sessions" / f"{session_id}.jsonl").exists(), "DM hard delete left Session replay")
            return {"case_id": case_id, "session_id": session_id, "character_id": character_id, "npc_id": npc_id,
                    "rounds": rounds, "classifications": sorted(classes), "replay_records": len(replay["records"]),
                "luck_random_source": luck["random_source"], "observer_denied": observer_error["error"],
                "other_control_denied": control_error.get("error"), "anonymous_replay_denied": anonymous_replay.get("error"),
                    "direct_join_denied": direct_join.get("error"), "self_approve_denied": self_approve.get("error"),
                    "other_dm_denied": other_dm_manage.get("error"), "running_join_denied": running_join.get("error"),
                    "formal_data_unchanged": formal_before == snapshot(FORMAL_ROOT)}
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=5)


if __name__ == "__main__":
    report = run()
    check(report["formal_data_unchanged"], "formal data changed")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print("PASS: isolated ten-round release playtest completed")
