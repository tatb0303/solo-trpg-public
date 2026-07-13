"""Current full-system product regression test.

This test uses a temporary TRPG_System copy and exercises the user-facing API
chain without changing the live project data.
"""

from __future__ import annotations

import http.client
import importlib.machinery
import importlib.util
import json
import shutil
import sys
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlencode


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_SYSTEM_ROOT = PROJECT_ROOT / "TRPG_System"
APP_JS = SOURCE_SYSTEM_ROOT / "api" / "web" / "app.js"
DM_HTML = SOURCE_SYSTEM_ROOT / "api" / "web" / "dm.html"
PLAYER_HTML = SOURCE_SYSTEM_ROOT / "api" / "web" / "player.html"
STYLE_CSS = SOURCE_SYSTEM_ROOT / "api" / "web" / "style.css"
LOBBY_HTML = SOURCE_SYSTEM_ROOT / "api" / "web" / "lobby.html"
LOBBY_JS = SOURCE_SYSTEM_ROOT / "api" / "web" / "lobby.js"
LOCAL_ADMIN_HTML = SOURCE_SYSTEM_ROOT / "api" / "web" / "local_admin.html"
LOCAL_ADMIN_JS = SOURCE_SYSTEM_ROOT / "api" / "web" / "local_admin.js"
LAUNCHER = PROJECT_ROOT / "launcher.py"
DESKTOP_LAUNCHER = PROJECT_ROOT / "desktop_launcher.pyw"
SHORTCUT_INSTALLER = PROJECT_ROOT / "install_desktop_shortcut.py"

if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from launcher import initialize_playtest_environment, system_status
from TRPG_System.api.server import TRPGApi, make_server
from TRPG_System.app.auth import AuthService
from TRPG_System.app.participants import ParticipantRegistry
from TRPG_System.app.repository import TRPGRepository
from TRPG_System.app.storage import read_json, write_json


DEMO = {
    "dm": "v20_human_dm",
    "player": "v20_player",
    "ai_player": "v20_ai_player",
}
VALID_STATS = {"STR": 2, "DEX": 2, "OBS": 2, "IDEA": 2, "WILL": 2, "SOC": 3, "TALENT": 3}
AUTH_BY_USER: dict[str, dict[str, str]] = {}
AUTH_BY_PARTICIPANT: dict[str, dict[str, str]] = {}
ACTIVE_AUTH: dict[str, str] = {}
AUTH_COUNTER = 0
ACTIVE_IDENTITY_BY_COOKIE: dict[str, str] = {}


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def pass_line(message: str) -> None:
    print(f"PASS: {message}")


def activate_test_identity(port: int, auth: dict[str, str]) -> None:
    identity_id = str(auth.get("identity_id", ""))
    cookie = str(auth.get("cookie", ""))
    if not identity_id or ACTIVE_IDENTITY_BY_COOKIE.get(cookie) == identity_id:
        return
    body = json.dumps({"identity_id": identity_id}).encode("utf-8")
    headers = {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}",
               "Cookie": auth["cookie"], "X-CSRF-Token": auth["csrf"]}
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("POST", "/api/auth/active-identity", body=body, headers=headers)
    response = conn.getresponse(); data = json.loads(response.read().decode("utf-8")); conn.close()
    check(response.status == 200, f"test identity activation failed: {data}")
    ACTIVE_IDENTITY_BY_COOKIE[cookie] = identity_id


def copy_system_to_temp(temp_dir: Path) -> Path:
    temp_system_root = temp_dir / "TRPG_System"
    shutil.copytree(SOURCE_SYSTEM_ROOT, temp_system_root, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "roll_records.jsonl", "users.json", "session_join_policies.json", "desktop_server.json", "backups"))
    return temp_system_root


def request(port: int, method: str, path: str, payload: dict | None = None, expect_ok: bool = True) -> dict:
    global ACTIVE_AUTH, AUTH_COUNTER
    if method == "POST" and path == "/api/lobby/users":
        AUTH_COUNTER += 1; name = str((payload or {}).get("display_name", "Test User")); username = f"test_user_{AUTH_COUNTER}"
        return request(port, "POST", "/api/auth/register", {"username": username, "display_name": name, "password": "SafePass_123"}, expect_ok)
    body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8") if payload is not None else None
    auth = ACTIVE_AUTH
    candidate_user = str((payload or {}).get("user_id", "")) if payload else ""
    target_paths = {"/api/characters/bind", "/api/ai/bind", "/api/ai/run", "/api/ai/dm-mode", "/api/ai/providers/test"}
    actor_keys = ("dm_participant_id", "from_participant_id") if path in target_paths else ("participant_id", "dm_participant_id", "from_participant_id")
    candidate_participant = next((str((payload or {}).get(key, "")) for key in actor_keys if (payload or {}).get(key)), "")
    query_values = {key: values[0] for key, values in __import__("urllib.parse").parse.parse_qs(__import__("urllib.parse").parse.urlparse(path).query).items()}
    candidate_user = candidate_user or str(query_values.get("user_id", "")); candidate_participant = candidate_participant or str(query_values.get("participant_id", ""))
    role_hint = "player" if path.startswith("/api/lobby/player") else "dm" if path.startswith("/api/lobby/dm") else ""
    if role_hint and f"{candidate_user}:{role_hint}" in AUTH_BY_USER: auth = AUTH_BY_USER[f"{candidate_user}:{role_hint}"]
    elif candidate_participant in AUTH_BY_PARTICIPANT: auth = AUTH_BY_PARTICIPANT[candidate_participant]
    elif candidate_user in AUTH_BY_USER: auth = AUTH_BY_USER[candidate_user]
    if auth.get("identity_id") and path != "/api/auth/active-identity": activate_test_identity(port, auth)
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    headers["Origin"] = f"http://127.0.0.1:{port}"
    if auth.get("cookie"): headers["Cookie"] = auth["cookie"]
    if method not in {"GET", "HEAD"} and auth.get("csrf"): headers["X-CSRF-Token"] = auth["csrf"]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request(method, path, body=body, headers=headers)
    response = conn.getresponse()
    set_cookie = response.getheader("Set-Cookie") or ""
    text = response.read().decode("utf-8")
    conn.close()
    parsed = json.loads(text)
    if path in {"/api/auth/register", "/api/auth/login"} and response.status < 400:
        auth = {"cookie": set_cookie.split(";", 1)[0], "csrf": str(parsed.get("csrf_token", ""))}; user_id = str(parsed.get("user", {}).get("user_id", "")); AUTH_BY_USER[user_id] = auth; ACTIVE_AUTH = auth
    if path == "/api/lobby/identity" and response.status < 400:
        participant_id = str(parsed.get("participant", {}).get("participant_id", "")); auth = {**auth, "identity_id": str(parsed.get("identity", {}).get("identity_id", ""))}; AUTH_BY_PARTICIPANT[participant_id] = auth; AUTH_BY_USER[f'{parsed.get("user",{}).get("user_id","")}:{parsed.get("identity",{}).get("role","")}'] = auth; ACTIVE_AUTH = auth; activate_test_identity(port, auth)
    if path == "/api/ai/participants" and response.status < 400:
        participant_id = str(parsed.get("participant", {}).get("participant_id", "")); AUTH_BY_PARTICIPANT[participant_id] = auth
    if expect_ok:
        check(response.status < 400, f"{method} {path} failed: {parsed}")
    else:
        check(response.status >= 400 or parsed.get("error"), f"{method} {path} unexpectedly succeeded: {parsed}")
    return parsed


def raw_request(port: int, method: str, path: str, *, headers: dict[str, str] | None = None) -> tuple[int, dict, dict[str, str]]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request(method, path, body=b"{}" if method == "POST" else None, headers=headers or {})
    response = conn.getresponse()
    body = response.read()
    response_headers = {key.lower(): value for key, value in response.getheaders()}
    conn.close()
    parsed = json.loads(body.decode("utf-8")) if body else {}
    return response.status, parsed, response_headers


def query(path: str, **params: str) -> str:
    return f"{path}?{urlencode(params)}"


def character_payload(name: str, participant_id: str) -> dict:
    return {
        "participant_id": participant_id,
        "created_by": participant_id,
        "name": name,
        "gender": "unknown",
        "age": 24,
        "identity": "investigator",
        "appearance": "dark coat",
        "family_background": "field office",
        "stats": dict(VALID_STATS),
    }


def seed_participants(root: Path) -> None:
    registry = ParticipantRegistry(root)
    registry.create("human_dm", "V20 Human DM", DEMO["dm"])
    registry.create("human_player", "V20 Player", DEMO["player"])
    registry.create("ai_player", "V20 AI Mock", DEMO["ai_player"], metadata={"created_by_dm": DEMO["dm"]})
    owner = AuthService(root).register("flow_owner", "Flow Owner", "SafePass_123")
    data = read_json(root / "users" / "users.json", {"users": []})
    target = next(item for item in data["users"] if item["user_id"] == owner["user_id"])
    target["identities"] = [{"identity_id": "flow-dm", "role": "dm", "participant_id": DEMO["dm"]},
                            {"identity_id": "flow-player", "role": "player", "participant_id": DEMO["player"]},
                            {"identity_id": "flow-ai", "role": "ai", "participant_id": DEMO["ai_player"]}]
    write_json(root / "users" / "users.json", data)


def login_flow_owner(port: int) -> None:
    request(port, "POST", "/api/auth/login", {"username": "flow_owner", "password": "SafePass_123"})
    dm_auth = {**ACTIVE_AUTH, "identity_id": "flow-dm"}; player_auth = {**ACTIVE_AUTH, "identity_id": "flow-player"}
    AUTH_BY_PARTICIPANT[DEMO["dm"]] = dm_auth; AUTH_BY_PARTICIPANT[DEMO["player"]] = player_auth
    AUTH_BY_PARTICIPANT[DEMO["ai_player"]] = dm_auth


def assert_frontend_and_launcher() -> None:
    app_js = APP_JS.read_text(encoding="utf-8")
    dm_html = DM_HTML.read_text(encoding="utf-8")
    player_html = PLAYER_HTML.read_text(encoding="utf-8")
    style_css = STYLE_CSS.read_text(encoding="utf-8")
    lobby_html = LOBBY_HTML.read_text(encoding="utf-8")
    lobby_js = LOBBY_JS.read_text(encoding="utf-8")
    launcher = LAUNCHER.read_text(encoding="utf-8")
    desktop_launcher = DESKTOP_LAUNCHER.read_text(encoding="utf-8")
    shortcut_installer = SHORTCUT_INSTALLER.read_text(encoding="utf-8")
    for marker in ["playerStatusBar", "characterStats", "story-timeline", "action-dock", "playerEmptyState", "characterModal"]:
        check(marker in player_html, f"player product component missing: {marker}")
    for marker in ["dm-console", "dm-context-column", "dm-feed-column", "dm-tools-column", "data-tab=", "dmEmptyState", "AI DM 自主主持"]:
        check(marker in dm_html, f"DM console component missing: {marker}")
    for marker in ["createLobbyAi", "lobbyAiMode", "lobbyAiExisting", "lobbyAiCharacter", "/api/ai/participants/available", "lobbyHostMode", "创建并接管当前 Session"]:
        check(marker in lobby_html + lobby_js, f"Pre-session AI Participant UI missing: {marker}")
    for removed in ["lobbyAdoptRoom", "lobbyAdoptAiDm", "adoptLobbyAiDm"]:
        check(removed not in lobby_html + lobby_js, f"obsolete AI DM handoff UI remains: {removed}")
    for marker in [".panel", ".tabs", ".badge", ".stat-bar", ".timeline", ".toast", ".modal", ".collapsible", "@media(max-width:900px)", "@media(max-width:640px)"]:
        check(marker in style_css, f"product CSS component missing: {marker}")
    check("humanError" in app_js and "not_found" in app_js and "provider_not_configured" in app_js and "timed out" in app_js, "human error mapper missing")
    check("api_key_env" not in dm_html + player_html + app_js, "frontend exposes API key environment field")
    check("dm_hidden" not in player_html, "Player HTML exposes dm_hidden controls")
    check("/api/system/status" in app_js, "frontend missing system status API")
    for marker in ["Game Lobby", "userStage", "roleStage", "playerLobby", "dmLobby", "lobbyCharacterModal"]:
        check(marker in lobby_html, f"Lobby component missing: {marker}")
    for marker in ["lobbyCharPersonalityTendency", "lobbyCharValues", "lobbyCharFears", "lobbyCharBoundaries", "personality_layer",
                   "lobbyCharTalentAbility", "talent_ability"]:
        check(marker in lobby_html + lobby_js, f"optional personality field missing: {marker}")
    for marker in ["newCharTalentAbility", "useTalentAbility", "talent_ability", "talent_use"]:
        check(marker in player_html + app_js, f"Player talent UI missing: {marker}")
    for marker in ["openAiConnections", "aiConnectionsModal", "aiConnectionKey", "testSaveAiConnection"]:
        check(marker in lobby_html + lobby_js, f"AI connection UI missing: {marker}")
    for marker in ["openPlayerTutorial", "playerTutorialModal", "playerTutorialNext", "trpg_player_tutorial_v1",
                   "选择“作为玩家”", "创建你的角色", "申请加入房间", "等待主持人接受", "进入游戏",
                   "普通玩家不需要配置模型连接或 API Key"]:
        check(marker in lobby_html + lobby_js, f"Player tutorial component missing: {marker}")
    check("maybeOpenPlayerTutorial()" in lobby_js and 'role==="player"' in lobby_js,
          "Player tutorial is not attached to first Player Lobby entry")
    for marker in ["openDmTutorial", "dmTutorialModal", "dmTutorialNext", "trpg_dm_tutorial_v1",
                   "选择“作为主持人”", "准备案件", "创建房间", "安排成员", "开始游戏",
                   "Human DM 手动主持时，不需要配置模型连接"]:
        check(marker in lobby_html + lobby_js, f"DM tutorial component missing: {marker}")
    check("maybeOpenDmTutorial()" in lobby_js and 'else{renderDm(data);renderDmResume(data);maybeOpenDmTutorial()}' in lobby_js,
          "DM tutorial is not attached to first DM Lobby entry")
    for marker in ["conclusionReviewSection", "conclusionSummaries", "conclusionProposals",
                   "/api/conclusion-approve-character-update", "/api/conclusion-approve-npc-update",
                   "/api/conclusion-approve-world-update", "/api/conclusion-archive-case"]:
        check(marker in lobby_html + lobby_js, f"AI conclusion Human DM review UI missing: {marker}")
    for marker in ["/api/auth/login", "/api/auth/register", "/api/lobby/identity", "/api/rooms/create", "/join-request", "r.description", "localStorage"]:
        check(marker in lobby_js, f"Lobby flow missing: {marker}")
    for marker in ["playerRunningSessions", "dmRunningSessions", "continuePlayerSession", "resumeDmSession"]:
        check(marker in lobby_js, f"running Session resume UI missing: {marker}")
    for marker in ["unbindPlayerCharacter", "/api/lobby/player/unbind-character", "解除角色绑定"]:
        check(marker in lobby_js, f"Player character unbind UI missing: {marker}")
    for marker in ["dmRooms", "data-recruit-room", "data-start-room", "reviewRoom"]:
        check(marker in lobby_js, f"DM Session resume flow missing: {marker}")
    check("shutdownServer" not in lobby_html + lobby_js and "serverModeBadge" not in lobby_html + lobby_js,
          "public Lobby still contains local operations controls")
    local_admin = LOCAL_ADMIN_HTML.read_text(encoding="utf-8") + LOCAL_ADMIN_JS.read_text(encoding="utf-8")
    for marker in ["/api/local-admin/connections", "/api/local-admin/shutdown", "环境变量名称"]:
        check(marker in local_admin, f"local operations UI missing: {marker}")
    check("API Key" not in LOCAL_ADMIN_HTML.read_text(encoding="utf-8"), "local operations UI accepts raw Key input")
    check("shutdown_token" not in lobby_html + lobby_js, "shutdown token exposed to frontend")
    for marker in ["pythonw", "desktop_server.json", "project_fingerprint", "desktop-bootstrap", "port_is_open"]:
        check(marker in desktop_launcher + shortcut_installer, f"desktop entry marker missing: {marker}")
    check("validateLobbyEntry" in app_js and "/api/lobby/entry" in app_js, "Player/DM entry guard missing")
    check("quick-session" in launcher and "playtest-init" in launcher and "serve" in launcher and "status" in launcher, "launcher commands missing")
    loader = importlib.machinery.SourceFileLoader("trpg_desktop_launcher_smoke", str(DESKTOP_LAUNCHER))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    check(spec is not None, "desktop launcher could not be loaded")
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    project_id = module.project_fingerprint(module.SYSTEM_ROOT)
    check(module.classify_status({"service_id": module.SERVER_SERVICE_ID, "project_id": project_id, "instance_id":"desktop"}) == "desktop", "desktop server classification failed")
    check(module.classify_status({"service_id": module.SERVER_SERVICE_ID, "project_id": project_id}) == "manual", "manual server classification failed")
    check(module.classify_status({"service_id": "other", "project_id": project_id}) == "foreign", "foreign port classification failed")
    pass_line("V21 Lobby, launcher, and unified status panels are present.")


def assert_server_shutdown_security(root: Path) -> None:
    manual = make_server(root, "127.0.0.1", 0)
    manual_port = int(manual.server_address[1])
    manual_thread = threading.Thread(target=manual.serve_forever, daemon=True)
    manual_thread.start()
    try:
        status = request(manual_port, "GET", "/api/server/status")
        check(status == {"schema_version":"trpg_public_health_v1", "status":"ok"}, "public health exposed operations state")
        denied_status, _, _ = raw_request(manual_port, "POST", "/api/server/shutdown", headers={"Content-Type":"application/json"})
        check(denied_status == 404, "public listener registered shutdown")
        bootstrap_status, _, _ = raw_request(manual_port, "GET", "/desktop-bootstrap/forged")
        check(bootstrap_status == 404, "public listener registered desktop bootstrap")
    finally:
        manual.shutdown()
        manual.server_close()
        manual_thread.join(timeout=5)
    pass_line("Public health exposes no local operations capability and local routes are absent.")


def assert_lobby_flow(port: int, root: Path) -> None:
    users_path = root / "users" / "users.json"
    check(request(port, "GET", "/api/lobby/users", expect_ok=False).get("error") == "AuthenticationError", "anonymous Lobby users query was not rejected")
    denied_status, denied_body, _ = raw_request(port, "POST", "/api/lobby/dm/generate-case",
        headers={"Content-Type":"application/json", "Origin":f"http://127.0.0.1:{port}"})
    check(denied_status == 401 and denied_body.get("error") == "AuthenticationError", "anonymous AI Case generation was not rejected")
    user = request(port, "POST", "/api/lobby/users", {"display_name": "Lobby User"})["user"]
    player_identity = request(port, "POST", "/api/lobby/identity", {"user_id": user["user_id"], "role": "player"})
    dm_identity = request(port, "POST", "/api/lobby/identity", {"user_id": user["user_id"], "role": "dm"})
    player_id = player_identity["participant"]["participant_id"]
    dm_id = dm_identity["participant"]["participant_id"]
    player_auth = AUTH_BY_PARTICIPANT[player_id]; activate_test_identity(port, player_auth)
    player_status, player_denied, _ = raw_request(port, "POST", "/api/lobby/dm/generate-case", headers={
        "Content-Type":"application/json", "Origin":f"http://127.0.0.1:{port}",
        "Cookie":player_auth["cookie"], "X-CSRF-Token":player_auth["csrf"]})
    check(player_status == 403 and player_denied.get("error") == "role_forbidden", "Player AI Case generation was not rejected")
    listed = request(port, "GET", "/api/lobby/users")["users"]
    check({item["role"] for item in listed[0]["identities"]} == {"player", "dm"}, "dual Lobby identity missing")
    check(all(item["participant_id"] != DEMO["ai_player"] for item in listed[0]["identities"]), "AI Participant entered local users")
    case = request(port, "POST", "/api/lobby/dm/create-case", {"user_id": user["user_id"], "participant_id": dm_id, "title": "Lobby Case", "public_intro": "Lobby flow"})["case"]
    dm_case_view = request(port, "GET", query("/api/lobby/dm", user_id=user["user_id"]))
    check(any(item["case_id"] == case["case_id"] for item in dm_case_view["cases"]),
          "newly created owned Case missing from DM Lobby")
    generated_free = request(port, "POST", "/api/lobby/dm/generate-case", {"user_id": user["user_id"], "participant_id": dm_id,
        "provider_profile_id": "mock", "generation_brief": ""})["case"]
    generated_themed = request(port, "POST", "/api/lobby/dm/generate-case", {"user_id": user["user_id"], "participant_id": dm_id,
        "provider_profile_id": "mock", "generation_brief": "雪山旅馆"})["case"]
    generated_data = read_json(root / "cases" / "case_runtime" / f"{generated_themed['case_id']}.json", {})
    check(generated_free["title"] and generated_themed["title"] and generated_data["public_intro"], "AI DM did not generate title/public intro")
    check(generated_data["source"] == "live_ai_dm" and generated_data["owner_user_id"] == user["user_id"] and
          generated_data["owner_participant_id"] == dm_id, "generated Case ownership/source incorrect")
    check(all(generated_data[name] for name in ("dm_hidden", "locations", "npcs", "events", "initial_clues")), "generated Case content incomplete")
    imported = request(port, "POST", "/api/lobby/dm/import-case", {"user_id": user["user_id"], "participant_id": dm_id, "case_package": {"title": "Imported Lobby Case", "public_intro": "Imported"}})["case"]
    check(imported["source"] == "imported_package", "Lobby case package import failed")
    personality = {"personality_tendency":"谨慎而好奇", "values":"保护无辜者", "fears":"被同伴抛弃", "boundaries":"绝不伤害儿童"}
    talent = {"description":"能听见古老建筑残留的回声", "linked_stat":"TALENT"}
    character = request(port, "POST", "/api/lobby/player/create-character", {"user_id": user["user_id"], "participant_id": player_id,
        **character_payload("Lobby Investigator", player_id), "personality_layer": personality,
        "talent_ability":{"description":talent["description"], "linked_stat":"FORGED"}})["character"]
    character_base = read_json(root / "characters" / "base" / f"{character['id']}.json", {})
    check(character_base["profile"]["personality_layer"] == personality, "personality layer was not stored in base profile")
    check(character_base["profile"]["talent_ability"] == talent, "talent ability was not stored or server-linked to TALENT")
    room = request(port, "POST", "/api/rooms/create", {"user_id": user["user_id"], "participant_id": dm_id,
        "case_id": generated_themed["case_id"], "title": "Lobby Room", "description": "Room flow", "max_players": 4, "public_recruiting": True})["room"]
    request(port, "POST", f"/api/rooms/{room['room_id']}/recruit", {"user_id": user["user_id"], "participant_id": dm_id})
    available_ai = request(port, "GET", query("/api/ai/participants/available", room_id=room["room_id"]))
    check(available_ai.get("participants") == [], "session-derived DM identity did not authorize available AI query")
    browser_ai = request(port, "POST", "/api/ai/participants", {
        "mode": "create", "room_id": room["room_id"], "participant_type": "ai_dm",
        "display_name": "Browser AI DM", "provider_profile_id": "mock", "operation_id": "browser-no-actor-fields",
    })
    check(browser_ai["participant"]["participant_type"] == "ai_dm", "session-derived DM identity did not create AI Participant")
    player_view = request(port, "GET", query("/api/lobby/player", user_id=user["user_id"]))
    check(any(item["room_id"] == room["room_id"] for item in player_view["rooms"]), "public Room missing")
    request(port, "POST", f"/api/rooms/{room['room_id']}/join-request", {"user_id": user["user_id"], "participant_id": player_id, "character_id": character["id"]})
    request(port, "POST", f"/api/rooms/{room['room_id']}/approve", {"user_id": user["user_id"], "participant_id": dm_id, "player_participant_id": player_id})
    session = request(port, "POST", f"/api/rooms/{room['room_id']}/start", {"user_id": user["user_id"], "participant_id": dm_id})["session"]
    dm_view = request(port, "GET", query("/api/lobby/dm", user_id=user["user_id"]))
    check(any(item["session_id"] == session["session_id"] and item["status"] == "running" for item in dm_view["sessions"]), "DM Lobby cannot resume its running Session")
    entry = request(port, "GET", query("/api/lobby/entry", user_id=user["user_id"], participant_id=player_id, role="player", session_id=session["session_id"]))
    check(entry["valid"] is True, "Lobby recovery validation failed")
    forged = request(port, "GET", query("/api/lobby/entry", user_id=user["user_id"], participant_id=dm_id, role="player", session_id=session["session_id"]), expect_ok=False)
    check(forged.get("error"), "forged localStorage identity was trusted")
    legacy = TRPGApi(root).runtime.create_session("Legacy Closed", "", [dm_id])
    refreshed = request(port, "GET", query("/api/lobby/player", user_id=user["user_id"]))
    check(all(item["session_id"] != legacy["session_id"] for item in refreshed["sessions"]), "legacy Session without policy was joinable")
    action = request(port, "POST", "/api/actions", {"session_id": session["session_id"], "participant_id": player_id, "actor_type": "character", "actor_id": character["id"], "action_type": "inspect", "intent": "Lobby action"})
    reviewed = request(port, "POST", "/api/actions/review", {"session_id": session["session_id"], "participant_id": dm_id, "queue_id": action["queued"]["queue_id"], "decision": "approve"})
    check(reviewed["review"]["result"]["accepted"] is True, "Lobby action path failed")
    ai_dm_id = browser_ai["participant"]["participant_id"]
    TRPGApi(root).runtime.set_active_dm(session["session_id"], ai_dm_id)
    legacy_control_denied = request(port, "POST", "/api/session/control", {
        "session_id": session["session_id"], "participant_id": dm_id, "command": "status",
    }, expect_ok=False)
    check(legacy_control_denied.get("error"),
          "legacy /api/session/control bypassed the AI-host boundary")
    denied_player_control = request(port, "POST", "/api/dm/actions", {
        "session_id": session["session_id"], "participant_id": player_id,
        "action_type": "session_control", "command": "end",
    }, expect_ok=False)
    check(denied_player_control.get("error") == "role_forbidden",
          "Player identity controlled an AI-hosted Session")
    status_result = request(port, "POST", "/api/dm/actions", {
        "session_id": session["session_id"], "participant_id": dm_id,
        "action_type": "session_control", "command": "status",
    })
    check(status_result["result"]["session"]["status"] == "running",
          "owning Human DM could not inspect an AI-hosted Session")
    paused = request(port, "POST", "/api/dm/actions", {
        "session_id": session["session_id"], "participant_id": dm_id,
        "action_type": "session_control", "command": "pause",
    })
    check(paused["result"]["session"]["status"] == "paused",
          "owning Human DM could not pause an AI-hosted Session")
    resumed = request(port, "POST", "/api/dm/actions", {
        "session_id": session["session_id"], "participant_id": dm_id,
        "action_type": "session_control", "command": "start",
    })
    check(resumed["result"]["session"]["status"] == "running",
          "owning Human DM could not restart an AI-hosted Session")
    ended = request(port, "POST", "/api/dm/actions", {
        "session_id": session["session_id"], "participant_id": dm_id,
        "action_type": "session_control", "command": "end",
    })
    check(ended["result"]["session"]["status"] == "ended",
          "owning Human DM could not end an AI-hosted Session")
    lifecycle = ended["lifecycle"]
    check(lifecycle["room"]["status"] == "ENDED" and
          lifecycle["memberships"] and all(item["status"] == "ended" for item in lifecycle["memberships"]),
          "Human DM end did not close Room memberships")
    check(character["id"] not in ParticipantRegistry(root).get(player_id).controlled_character_ids,
          "Human DM end did not release the player Character binding")
    conclusion = TRPGApi(root).aftermath.generate_conclusion(session["session_id"], browser_ai["participant"]["participant_id"], {
        "public_summary": "AI-hosted Session ended for Human DM review.",
        "dm_hidden_summary": "Permanent updates remain pending.",
        "character_updates": [{"character_id": character["id"], "tags_added": ["human_reviewed"]}],
    })
    proposal_id = conclusion["character_update_proposals"][0]["proposal_id"]
    outsider_user = request(port, "POST", "/api/lobby/users", {"display_name": "Outside DM"})["user"]
    outsider_dm = request(port, "POST", "/api/lobby/identity", {
        "user_id": outsider_user["user_id"], "role": "dm",
    })["participant"]["participant_id"]
    outsider_denied = request(port, "POST", "/api/conclusion-approve-character-update", {
        "session_id": session["session_id"], "participant_id": outsider_dm, "proposal_id": proposal_id,
    }, expect_ok=False)
    check(outsider_denied.get("error") == "session_forbidden",
          "non-owner DM approved an ended AI-hosted Session proposal")
    approved = request(port, "POST", "/api/conclusion-approve-character-update", {
        "session_id": session["session_id"], "participant_id": dm_id, "proposal_id": proposal_id,
    })
    check(approved["proposal"]["status"] == "approved" and
          "human_reviewed" in TRPGRepository(root).load_character(character["id"])["current"].get("tags", []),
          "owning Human DM could not approve an ended AI-hosted Session proposal")
    archived = request(port, "POST", "/api/conclusion-archive-case", {
        "session_id": session["session_id"], "participant_id": dm_id,
    })
    check(archived["archived"] is True,
          "owning Human DM could not archive the Case after AI-hosted conclusion review")
    pass_line("V21 Lobby user, identity, case, character, open-session, recovery, and ownership flow completed.")


def assert_full_flow(port: int, root: Path) -> None:
    player_char = request(port, "POST", "/api/characters/create", character_payload("V20 Investigator", DEMO["player"]))["character"]
    player_base = read_json(root / "characters" / "base" / f"{player_char['id']}.json", {})
    check(player_base["profile"]["personality_layer"] == {
        "personality_tendency":"", "values":"", "fears":"", "boundaries":""
    }, "blank optional personality fields did not normalize to empty strings")
    check(player_base["profile"]["talent_ability"] == {"description":"", "linked_stat":"TALENT"},
          "blank optional talent did not normalize correctly")
    ai_payload = character_payload("V20 AI Investigator", DEMO["dm"]); ai_payload["preset"] = True
    ai_payload["personality_layer"] = {"values":"seek the truth"}
    ai_char = request(port, "POST", "/api/characters/create", ai_payload)["character"]
    ai_base = read_json(root / "characters" / "base" / f"{ai_char['id']}.json", {})
    check(ai_base["profile"]["personality_layer"] == {
        "personality_tendency":"", "values":"seek the truth", "fears":"", "boundaries":""
    }, "partial personality layer was not normalized correctly")
    pass_line("Role creation completed.")

    case = request(port, "POST", "/api/cases", {"title": "V20 Full System Case", "participant_id": DEMO["dm"], "public_intro": "Release smoke case."})["case"]
    event_case = request(port, "POST", f"/api/cases/{case['case_id']}/events", {"participant_id": DEMO["dm"], "name": "V20 Door Opens", "description": "Release event."})["case"]
    event_id = event_case["events"][-1]["event_id"]
    started = request(port, "POST", f"/api/cases/{case['case_id']}/start", {"participant_id": DEMO["dm"], "participants": [DEMO["dm"]], "title": "V20 Release Session"})
    session_id = started["session"]["session_id"]
    check(started["session"]["status"] == "running", "session did not start")
    pass_line("Case creation and Session startup completed.")

    request(port, "POST", "/api/characters/bind", {"session_id": session_id, "participant_id": DEMO["player"], "dm_participant_id": DEMO["dm"], "character_id": player_char["id"]})
    request(port, "POST", "/api/characters/bind", {"session_id": session_id, "participant_id": DEMO["ai_player"], "dm_participant_id": DEMO["dm"], "character_id": ai_char["id"]})
    lobby = request(port, "GET", query("/api/characters/lobby", participant_id=DEMO["dm"], session_id=session_id))
    check(any(item["participant_id"] == DEMO["player"] for item in lobby["assignments"]), "player assignment missing")
    pass_line("Participant/character binding completed.")

    player_action = request(
        port,
        "POST",
        "/api/actions",
        {
            "session_id": session_id,
            "participant_id": DEMO["player"],
            "actor_type": "character",
            "actor_id": player_char["id"],
            "action_type": "inspect",
            "intent": "Inspect the sealed door.",
            "requested_check": {"requested": True, "stat": "OBS", "reason": "inspect door"},
            "visibility": "public",
        },
    )
    player_review = request(port, "POST", "/api/actions/review", {"session_id": session_id, "participant_id": DEMO["dm"], "queue_id": player_action["queued"]["queue_id"], "decision": "approve"})
    check(player_review["review"]["result"]["accepted"] is True, "player action rejected")
    ai_action = TRPGApi(root).submit_action({
            "session_id": session_id,
            "participant_id": DEMO["ai_player"],
            "actor_type": "character",
            "actor_id": ai_char["id"],
            "action_type": "assist",
            "intent": "AI mock reviews the old notes.",
            "visibility": "public",
        })
    ai_review = request(port, "POST", "/api/actions/review", {"session_id": session_id, "participant_id": DEMO["dm"], "queue_id": ai_action["queued"]["queue_id"], "decision": "approve"})
    check(ai_review["review"]["result"]["accepted"] is True, "AI mock action rejected")
    pass_line("Player and AI mock actions completed through Participant/SessionRuntime.")

    check_result = request(
        port,
        "POST",
        "/api/checks/perform",
        {
            "session_id": session_id,
            "participant_id": DEMO["dm"],
            "actor_id": player_char["id"],
            "stat": "OBS",
            "purpose": "Release smoke observation check",
            "visibility": "player",
        },
    )["check"]
    check(check_result["random_source"] == "TRPG_System.random.random_core.roll_d100", "check did not use random_core")
    recent_rolls = request(port, "GET", query("/api/rolls/recent", participant_id=DEMO["dm"], session_id=session_id))["rolls"]
    check(any(item.get("record_type") == "check_result" for item in recent_rolls), "random record missing check_result")
    pass_line("DM Roll/Check and random record completed.")

    triggered = request(
        port,
        "POST",
        "/api/dm/actions",
        {
            "session_id": session_id,
            "participant_id": DEMO["dm"],
            "action_type": "trigger_event",
            "event_id": event_id,
            "content": "Release smoke triggers event.",
            "payload": {"facts": {"release": True}},
        },
    )
    check(triggered["accepted"] is True and triggered["result"]["event"]["state"]["status"] == "active", "event trigger failed")
    pass_line("Event trigger completed through DM Runtime.")

    conclusion = request(
        port,
        "POST",
        "/api/conclusion-generate",
        {
            "session_id": session_id,
            "participant_id": DEMO["dm"],
            "draft": {
                "public_summary": "Release smoke session concluded.",
                "dm_hidden_summary": "Release hidden note.",
                "character_updates": [
                    {"character_id": player_char["id"], "tags_added": ["release_checked"], "note": "release smoke proposal"}
                ],
            },
        },
    )["conclusion"]
    check(conclusion["character_update_proposals"][0]["status"] == "pending_dm_approval", "character update proposal missing")
    pass_line("Aftermath conclusion and character update proposal completed.")

    status = request(port, "GET", query("/api/system/status", participant_id=DEMO["dm"], session_id=session_id))
    check(status["current_case"]["case_id"] == case["case_id"], "system status missing current case")
    check(status["runtime_status"] == "running", "system status missing runtime state")
    providers = request(port, "GET", "/api/ai/providers")
    check("api_key_env" not in json.dumps(providers) and "Authorization" not in json.dumps(providers), "provider status exposed key material")
    provider_id = next((item["provider_id"] for item in providers["providers"] if item.get("provider_type") == "openai_compatible" and item.get("transport_type") != "legacy_alias"), "")
    tested = request(port, "POST", "/api/ai/providers/test", {"participant_id": DEMO["dm"], "provider_profile_id": provider_id})
    check(set(tested).issuperset({"provider_id", "configured", "success", "elapsed_ms", "message"}), "provider test result is not user-facing")
    check("content" not in tested and "api_key_env" not in tested, "provider test exposed raw content")
    local_status = system_status(root)
    check(local_status["schema_version"] == "rpg_system_status_v20", "launcher status helper failed")
    pass_line("Unified system status completed.")


def main() -> None:
    assert_frontend_and_launcher()
    with tempfile.TemporaryDirectory(prefix="trpg_v20_full_system_") as temp_name:
        playtest_root = Path(temp_name) / "playtest" / "TRPG_System"
        initialized = initialize_playtest_environment(playtest_root)
        check(initialized["participants"] == 0, "playtest bootstrap participant registry is not empty")
        check(initialized["characters"] == 0, "playtest bootstrap character lobby is not empty")
        check(initialized["sessions"] == 0, "playtest bootstrap session environment is not empty")
        check(initialized["cases"] == 0, "playtest bootstrap case environment is not empty")
        check((playtest_root / "rules" / "rules_config.json").exists(), "playtest bootstrap omitted rules configuration")
        check((playtest_root / "status" / "Buff_Debuff.json").exists(), "playtest bootstrap omitted status configuration")
        participant_file = playtest_root / "participants" / "participants.json"
        participant_before = participant_file.read_text(encoding="utf-8")
        check(TRPGApi(playtest_root).participants_list()["participants"] == [], "participant read injected demo identities")
        check(participant_file.read_text(encoding="utf-8") == participant_before, "participant read mutated the registry")
        try:
            initialize_playtest_environment(playtest_root)
        except ValueError:
            pass
        else:
            raise AssertionError("playtest bootstrap overwrote an existing environment")
        pass_line("Playtest bootstrap creates an isolated empty environment and refuses overwrite.")
        root = copy_system_to_temp(Path(temp_name))
        seed_participants(root)
        assert_server_shutdown_security(root)
        server = make_server(root, "127.0.0.1", 0)
        port = int(server.server_address[1])
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            assert_lobby_flow(port, root)
            login_flow_owner(port)
            assert_full_flow(port, root)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
    print("CHAIN: V21 Lobby -> User/Identity -> Character Lobby -> CaseManager -> SessionRuntime -> Participant/API -> RollCheck -> Event -> Aftermath")
    print("PASS: full product flow regression completed")


if __name__ == "__main__":
    main()
