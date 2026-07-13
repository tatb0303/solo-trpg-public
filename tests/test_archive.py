"""Smoke coverage for shared Session archives and case-finalization memory."""

from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "TRPG_System"
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from TRPG_System.app.case_manager import CaseManager
from TRPG_System.app.aftermath import AftermathManager
from TRPG_System.app.lobby import LobbyService
from TRPG_System.app.repository import TRPGRepository
from TRPG_System.app.session_archive import SessionArchiveService
from TRPG_System.app.session_runtime import SessionRuntime
from TRPG_System.app.storage import read_jsonl, write_json


def require(value: bool, message: str) -> None:
    if not value:
        raise AssertionError(message)


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="trpg_session_archive_") as temp_name:
        root = Path(temp_name) / "TRPG_System"
        shutil.copytree(SOURCE_ROOT, root, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "runtime_sessions.json", "*.jsonl", "users.json", "session_rooms.json", "experience_links.json", "experience_proposals.json", "backups"))
        lobby = LobbyService(root)
        dm_user = lobby.create_user("Archive DM"); dm = lobby.create_identity(dm_user["user_id"], "dm")
        player_user = lobby.create_user("Archive Player"); player = lobby.create_identity(player_user["user_id"], "player")
        outsider_user = lobby.create_user("Outsider"); outsider = lobby.create_identity(outsider_user["user_id"], "player")
        dm_id = dm["participant"]["participant_id"]; player_id = player["participant"]["participant_id"]

        repo = TRPGRepository(root)
        character_id = repo.create_character("Archive Hero", {"stats": {"OBS": 3}})
        lobby.participants.bind_character(player_id, character_id)
        npc_id = repo.create_npc("Archive NPC", {"identity": "Witness"}, {"secret": "kept hidden"})
        case = CaseManager(root).create_case("Archive Case", created_by=dm_id)
        runtime = SessionRuntime(root)
        write_json(
            root / "sessions" / "archives" / "0001.json",
            {"session_id": "0001", "created_at": "2000-01-01 00:00:00", "title": "Fixture archive"},
        )
        session = runtime.create_session("Archive Session", case["case_id"], [dm_id, player_id])
        session_id = session["session_id"]
        require(int(session_id) > 1, "Session ID reused an existing archive identifier")
        runtime.start_session(session_id)
        runtime.sessions.record(session_id, "dm_public_narration", {"message": "The group enters the archive."}, visibility="public", actor=dm_id)
        runtime.sessions.record(session_id, "dm_feedback", {"message": "Player-only feedback"}, visibility="player", viewers=[character_id], actor=dm_id)
        runtime.sessions.record(session_id, "dm_private_note", {"note": "The witness is lying."}, visibility="dm_hidden", actor=dm_id)
        runtime.sessions.record(session_id, "event_triggered", {"event_id": "case_event", "npc_id": npc_id}, visibility="public", actor=dm_id)
        stale_archive = root / "sessions" / "archives" / f"{session_id}.json"
        write_json(stale_archive, {"session_id": session_id, "created_at": "2000-01-01 00:00:00", "title": "Preserved stale archive"})
        ended = runtime.end_session(session_id)
        require(ended.get("archive_status") == "available", "ending Session did not create archive")
        require(not lobby.participants.get(player_id).controlled_character_ids, "ending Session did not release character")
        conflicts = list((root / "sessions" / "archives").glob(f"{session_id}.conflict-*.json"))
        require(len(conflicts) == 1, "conflicting historical archive was not preserved")

        archives = SessionArchiveService(root)
        repeated = archives.create_archive(session_id)
        require(repeated.get("created_at") == session.get("created_at"), "archive creation is not idempotent")
        player_view = archives.view_archive(player_user["user_id"], player_id, session_id)
        dm_view = archives.view_archive(dm_user["user_id"], dm_id, session_id)
        require(any(row.get("entry_type") == "dm_feedback" for row in player_view["shared_records"]), "player-level record was not shared with participant")
        require("dm_hidden_records" not in player_view, "player received DM hidden records")
        require(any(row.get("entry_type") == "dm_private_note" for row in dm_view["dm_hidden_records"]), "DM cannot view hidden archive appendix")
        try:
            archives.view_archive(outsider_user["user_id"], outsider["participant"]["participant_id"], session_id)
        except PermissionError:
            pass
        else:
            raise AssertionError("non-participant viewed Session archive")

        aftermath = AftermathManager(root)
        aftermath.generate_conclusion(session_id, dm_id, {"public_summary": "The archive investigation concluded."})
        archived_case = aftermath.archive_case(session_id, dm_id)
        first = archived_case["finalized_sessions"]
        second = archives.finalize_case(case["case_id"], dm_id)
        require(first and first[0]["status"] == "finalized", "case finalization failed")
        require(first == second, "case finalization is not idempotent")
        links = archives.experiences._link_data()["links"]
        require(len([row for row in links if row.get("session_id") == session_id and row.get("target_type") == "character"]) == 1, "character experience link missing or duplicated")
        require(len([row for row in links if row.get("session_id") == session_id and row.get("target_type") == "npc"]) == 1, "NPC experience link missing or duplicated")
        world = [row for row in repo.list_world_entries() if row.get("source_file") == f"session:{session_id}"]
        require(len(world) == 1 and world[0].get("category") == "session_archive", "world archive index missing or duplicated")
        npc_history = [row for row in read_jsonl(root / "npcs" / "history" / f"{npc_id}.jsonl") if row.get("action") == "session_archive" and row.get("session_id") == session_id]
        require(len(npc_history) == 1, "NPC archive history missing or duplicated")
        current = repo.load_character(character_id).get("current", {})
        require(current.get("stats", {}).get("OBS") == 3, "finalization changed character stats")
        print("PASS: shared archive visibility, historical access, finalization memory, and idempotency")


if __name__ == "__main__":
    main()
