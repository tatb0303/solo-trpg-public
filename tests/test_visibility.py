"""Regression coverage for narration, movement approval, and same-location action visibility."""

from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "TRPG_System"
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from TRPG_System.api.server import TRPGApi
from TRPG_System.app.case_manager import CaseManager
from TRPG_System.app.participants import ParticipantRegistry
from TRPG_System.app.repository import TRPGRepository
from TRPG_System.app.session_runtime import SessionRuntime


def require(value: bool, message: str) -> None:
    if not value:
        raise AssertionError(message)


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="trpg_location_visibility_") as temp_name:
        root = Path(temp_name) / "TRPG_System"
        shutil.copytree(SOURCE_ROOT, root, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "runtime_sessions.json", "*.jsonl", "backups"))
        repo = TRPGRepository(root)
        participants = ParticipantRegistry(root)
        participants.create("human_dm", "DM", "dm")
        character_ids = []
        for number in range(1, 4):
            character_id = repo.create_character(f"Hero {number}", {"stats": {"OBS": 3}})
            character_ids.append(character_id)
            participants.create("human_player", f"Player {number}", f"p{number}", controlled_character_ids=[character_id])

        cases = CaseManager(root)
        case = cases.create_case("Location Case", created_by="dm")
        cases.add_location(case["case_id"], "Archive", "Public archive")
        cases.add_location(case["case_id"], "Cellar", "Dark cellar")
        locations = cases.load_case(case["case_id"], "public")["locations"]
        archive, cellar = locations[0], locations[1]

        runtime = SessionRuntime(root)
        session = runtime.create_session("Location Session", case["case_id"], ["dm", "p1", "p2", "p3"])
        session_id = session["session_id"]
        runtime.set_active_dm(session_id, "dm")
        runtime.start_session(session_id)
        runtime.set_participant_location(session_id, "p1", archive["location_id"], archive["name"], "dm")
        runtime.set_participant_location(session_id, "p2", archive["location_id"], archive["name"], "dm")
        runtime.set_participant_location(session_id, "p3", cellar["location_id"], cellar["name"], "dm")
        api = TRPGApi(root)

        api.submit_dm_action({"session_id": session_id, "participant_id": "dm", "action_type": "public_narration", "content": "The clock strikes midnight."})
        api.submit_dm_action({"session_id": session_id, "participant_id": "dm", "action_type": "private_dm_note", "content": "Hidden truth."})
        p1_feed = [row["summary"] for row in api.dashboard("p1", session_id)["replay_readable"]]
        require(any("clock strikes midnight" in row for row in p1_feed), "player cannot see DM public narration")
        require(not any("Hidden truth" in row for row in p1_feed), "player can see DM private note")

        action = api.submit_action({"session_id": session_id, "participant_id": "p1", "actor_type": "character", "actor_id": character_ids[0], "action_type": "inspect", "intent": "Inspect the archive desk"})
        before = [row["summary"] for row in api.dashboard("p2", session_id)["replay_readable"]]
        require(not any("Inspect the archive desk" in row for row in before), "same-location player saw action before DM approval")
        api.review_action({"session_id": session_id, "queue_id": action["queued"]["queue_id"], "participant_id": "dm", "decision": "approve"})
        p2_feed = [row["summary"] for row in api.dashboard("p2", session_id)["replay_readable"]]
        p3_feed = [row["summary"] for row in api.dashboard("p3", session_id)["replay_readable"]]
        require(any("Inspect the archive desk" in row for row in p2_feed), "same-location player cannot see approved action")
        require(not any("Inspect the archive desk" in row for row in p3_feed), "different-location player saw approved action")

        checked_action = api.submit_action({"session_id": session_id, "participant_id": "p1", "actor_type": "character",
            "actor_id": character_ids[0], "action_type": "inspect", "intent": "Read the faded archive label",
            "requested_check": {"requested": True, "stat": "OBS"}})
        checked = api.review_action({"session_id": session_id, "queue_id": checked_action["queued"]["queue_id"],
            "participant_id": "dm", "decision": "check", "actor_id": character_ids[0], "stat": "OBS"})
        check_result = checked["resolution"]["check"]
        require(set(check_result["viewers"]) == {character_ids[0], character_ids[1]}, "check viewers did not use submission location snapshot")
        require(len(api.dashboard("p1", session_id)["recent_rolls"]) == 1, "rolling player cannot see check result")
        require(len(api.dashboard("p2", session_id)["recent_rolls"]) == 1, "same-location player cannot see check result")
        require(not api.dashboard("p3", session_id)["recent_rolls"], "different-location player saw check result")
        require(len(api.dashboard("dm", session_id)["recent_rolls"]) >= 1, "DM cannot see check result")
        require(any(row["type"] == "check_result" for row in api.dashboard("p2", session_id)["replay_readable"]), "same-location player timeline omitted check result")
        require(not any(row["type"] == "check_result" for row in api.dashboard("p3", session_id)["replay_readable"]), "different-location player timeline leaked check result")

        move = api.submit_action({"session_id": session_id, "participant_id": "p2", "actor_type": "character", "actor_id": character_ids[1], "action_type": "move_request", "intent": "Move to Cellar", "target_location": {"location_id": cellar["location_id"], "name": cellar["name"]}})
        require(runtime.participant_location(session_id, "p2")["location_id"] == archive["location_id"], "move took effect before approval")
        api.review_action({"session_id": session_id, "queue_id": move["queued"]["queue_id"], "participant_id": "dm", "decision": "approve"})
        require(runtime.participant_location(session_id, "p2")["location_id"] == cellar["location_id"], "approved move did not update location")
        require(len(api.dashboard("p2", session_id)["recent_rolls"]) == 1, "moving later changed historical check visibility")

        rejected = api.submit_action({"session_id": session_id, "participant_id": "p3", "actor_type": "character", "actor_id": character_ids[2], "action_type": "move_request", "intent": "Move to Archive", "target_location": {"location_id": archive["location_id"], "name": archive["name"]}})
        api.review_action({"session_id": session_id, "queue_id": rejected["queued"]["queue_id"], "participant_id": "dm", "decision": "reject", "reason": "The stairs are blocked."})
        require(runtime.participant_location(session_id, "p3")["location_id"] == cellar["location_id"], "rejected move changed location")
        print("PASS: narration, approved movement, location snapshots, and same-location action visibility")


if __name__ == "__main__":
    main()
