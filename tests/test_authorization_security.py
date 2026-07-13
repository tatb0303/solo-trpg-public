"""DM, Player, AI ownership and delegation authorization regression."""
from __future__ import annotations

import hashlib, json, shutil, sys, tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))

from TRPG_System.api.server import TRPGApi
from TRPG_System.app.authorization import AIDelegationInvalid, AuthorizationService, CaseOwnerRequired, Principal, ResourceForbidden, RoleForbidden, SessionForbidden
from TRPG_System.app.lobby import LobbyService
from TRPG_System.app.storage import read_json, write_json


def check(value: bool, message: str) -> None:
    if not value: raise AssertionError(message)


def denied(call, error) -> None:
    try: call()
    except error: return
    raise AssertionError(f"expected {error.__name__}")


def digest(root: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(path for path in root.rglob("*.json") if path.is_file()):
        h.update(str(path.relative_to(root)).encode()); h.update(path.read_bytes())
    return h.hexdigest()


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="trpg_authorization_") as name:
        root = Path(name) / "TRPG_System"
        shutil.copytree(ROOT / "TRPG_System", root, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "backups"))
        lobby = LobbyService(root)
        user_a = lobby.create_user("DM A"); dm_a = lobby.create_identity(user_a["user_id"], "dm")["participant"]
        user_b = lobby.create_user("DM B"); dm_b = lobby.create_identity(user_b["user_id"], "dm")["participant"]
        player_user = lobby.create_user("Player"); player = lobby.create_identity(player_user["user_id"], "player")["participant"]
        api = TRPGApi(root); authz = api.authorization
        pa = Principal(user_a["user_id"], dm_a["participant_id"], "human_dm", "dm", ())
        pb = Principal(user_b["user_id"], dm_b["participant_id"], "human_dm", "dm", ())
        pp = Principal(player_user["user_id"], player["participant_id"], "human_player", "player", ())
        case = api.cases.create_case("Owned", created_by=pa.participant_id, owner_user_id=pa.user_id, owner_participant_id=pa.participant_id)
        check(authz.require_case_owner(pa, case["case_id"])["case_id"] == case["case_id"], "owner lost Case access")
        before = digest(root); denied(lambda: authz.require_case_owner(pb, case["case_id"]), CaseOwnerRequired)
        check(before == digest(root), "denied Case access mutated data")
        room = api.rooms.create_room(pa.user_id, pa.participant_id, "Owned Room", "", case["case_id"], 4, True)
        denied(lambda: authz.require_room_owner(pb, room["room_id"]), ResourceForbidden)
        runtime = read_json(root / "sessions" / "runtime_sessions.json", {"sessions": []})
        runtime.setdefault("sessions", []).append({"session_id":"session_authz", "participants":[pa.participant_id, pp.participant_id], "status":"running", "dm_mode":"human", "active_dm_id":pa.participant_id})
        write_json(root / "sessions" / "runtime_sessions.json", runtime)
        rooms = api.rooms._data(); stored = api.rooms._room(rooms, room["room_id"]); stored["session_id"] = "session_authz"; api.rooms._save(rooms)
        authz.require_session_member(pp, "session_authz"); authz.require_session_dm(pa, "session_authz")
        denied(lambda: authz.require_session_dm(pb, "session_authz"), SessionForbidden)
        runtime = read_json(root / "sessions" / "runtime_sessions.json", {"sessions": []})
        stored_session = next(item for item in runtime["sessions"] if item["session_id"] == "session_authz")
        stored_session["dm_mode"] = "ai"
        stored_session["participants"].append(pb.participant_id)
        write_json(root / "sessions" / "runtime_sessions.json", runtime)
        denied(lambda: authz.require_session_dm(pa, "session_authz", allow_ai_mode_inspect=False), SessionForbidden)
        check(authz.require_session_dm(pa, "session_authz", allow_ai_mode_inspect=True)["dm_mode"] == "ai",
              "owning Human DM could not use the explicit AI-host inspection/control exception")
        denied(lambda: authz.require_session_dm(pb, "session_authz", allow_ai_mode_inspect=True), SessionForbidden)
        denied(lambda: authz.require_session_dm(pp, "session_authz", allow_ai_mode_inspect=True), RoleForbidden)
        ai_a = api.participants.create("ai_player", "AI A", controlled_character_ids=[], metadata={"created_by_dm":pa.participant_id, "active":True})
        ai_id = str(ai_a.get("participant_id", ""))
        check(authz.require_ai_owner(pa, ai_id)["participant_id"] == ai_id, "AI owner rejected")
        denied(lambda: authz.require_ai_owner(pb, ai_id), AIDelegationInvalid)
        denied(lambda: authz.require_character_control(pp, "other_character"), ResourceForbidden)
        caps = authz.capabilities(pa)
        check("session:raw-own" in caps and "ai:delegate-own" in caps, "DM capabilities missing")
    print("PASS: DM/Player/AI ownership, Session scope, capabilities, and denied-write integrity")


if __name__ == "__main__": main()
