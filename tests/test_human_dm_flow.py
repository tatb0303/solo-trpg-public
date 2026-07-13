"""Regression coverage for the Human DM action review workflow."""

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
from TRPG_System.app.participants import ParticipantRegistry
from TRPG_System.app.repository import TRPGRepository
from TRPG_System.app.session_runtime import SessionRuntime


def require(value: bool, message: str) -> None:
    if not value:
        raise AssertionError(message)


def setup(root: Path) -> tuple[TRPGApi, str, str]:
    character_id = TRPGRepository(root).create_character("Review Hero", {"stats": {"STR": 2, "DEX": 2, "OBS": 6, "IDEA": 1, "WILL": 2, "SOC": 1, "TALENT": 2},
        "talent_ability":{"description":"Read the recent history of a touched object", "linked_stat":"TALENT"}})
    participants = ParticipantRegistry(root)
    participants.create("human_dm", "Review DM", "review_dm")
    participants.create("human_player", "Review Player", "review_player", controlled_character_ids=[character_id])
    runtime = SessionRuntime(root)
    session = runtime.create_session("Human DM Review", "", ["review_dm", "review_player"])
    runtime.set_active_dm(session["session_id"], "review_dm")
    runtime.start_session(session["session_id"])
    return TRPGApi(root), session["session_id"], character_id


def submit(api: TRPGApi, session_id: str, character_id: str, intent: str, stat: str = "", talent_use: bool = False) -> dict:
    return api.submit_action({
        "session_id": session_id, "participant_id": "review_player", "actor_type": "character",
        "actor_id": character_id, "action_type": "inspect", "intent": intent,
        "requested_check": {"requested": bool(stat), "stat": stat, "situational_modifier": 99 if talent_use else 0, "reason": intent},
        "details":{"talent_use":talent_use}, "visibility": "public",
    })


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="trpg_human_dm_review_") as temp_name:
        root = Path(temp_name) / "TRPG_System"
        shutil.copytree(SOURCE_ROOT, root, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "runtime_sessions.json", "*.jsonl", "backups"))
        api, session_id, character_id = setup(root)
        dm_context = api.dashboard("review_dm", session_id)["context"]["visible_state"]["characters"]
        require(any(item.get("talent_ability", {}).get("description") for item in dm_context),
                "Human DM context omitted player talent ability")

        first = submit(api, session_id, character_id, "open the unlocked drawer")
        require(first["queued"]["status"] == "awaiting_dm_review", "human-hosted action was not held for review")
        require(first["processed"]["processed"] is False, "human-hosted action was processed automatically")
        state = api.runtime.load_session(session_id)
        require(state["current_turn"] == "review_dm", "queued action advanced the turn")
        approved = api.review_action({"session_id": session_id, "queue_id": first["queued"]["queue_id"], "participant_id": "review_dm", "decision": "approve"})
        require(approved["review"]["result"]["accepted"] is True, "approved action did not reach GameEngine")

        second = submit(api, session_id, character_id, "run across the hall", "DEX")
        review = api.review_action({
            "session_id": session_id, "queue_id": second["queued"]["queue_id"], "participant_id": "review_dm",
            "decision": "check", "actor_id": character_id, "stat": "DEX", "situational_modifier": 0,
            "purpose": "run across the hall", "visibility": "player",
        })
        check = review["resolution"]["check"]
        require(check["threshold"]["attribute_value"] == 2 and check["threshold"]["final_threshold"] == 40 and
                check["threshold"]["formula"] == "20 + 属性×10 + 情境修正", "character stats or base threshold were not imported correctly")
        require(1 <= check["roll"]["result"] <= 100, "D100 result is missing")
        duplicate = api.review_action({"session_id": session_id, "queue_id": second["queued"]["queue_id"], "participant_id": "review_dm", "decision": "check", "actor_id": character_id, "stat": "DEX"})
        require(duplicate["idempotent"] is True, "duplicate review was not idempotent")
        recent = api.rolls.recent(session_id)
        require(len([row for row in recent if row.get("record_type") == "check_result" and row.get("queue_id") == second["queued"]["queue_id"]]) == 1, "check was rolled more than once")
        require(not any(row.get("record_type") == "d100" and row.get("purpose") == "run across the hall" for row in recent), "embedded D100 was rendered as a duplicate raw roll")

        talent = submit(api, session_id, character_id, "read the drawer's recent history", "OBS", talent_use=True)
        talent_request = talent["queued"]["action_request"]["requested_check"]
        require(talent_request["stat"] == "TALENT" and talent_request["situational_modifier"] == 0,
                "Human Player talent declaration was not normalized before queueing")
        try:
            api.review_action({"session_id":session_id,"queue_id":talent["queued"]["queue_id"],"participant_id":"review_dm","decision":"approve"})
        except ValueError as exc:
            require("TALENT check" in str(exc), "talent approval rejection was unclear")
        else:
            raise AssertionError("Human DM approved talent use without a check")
        talent_review = api.review_action({"session_id":session_id,"queue_id":talent["queued"]["queue_id"],"participant_id":"review_dm",
            "decision":"check","actor_id":character_id,"stat":"STR","situational_modifier":99})
        talent_check = talent_review["resolution"]["check"]
        require(talent_check["stat"] == "TALENT" and talent_check["situational_modifier"] == 0 and
                talent_check["threshold"]["attribute_value"] == 2, "DM talent resolution bypassed the bound TALENT attribute")

        third = submit(api, session_id, character_id, "jump through a closed wall")
        rejected = api.review_action({"session_id": session_id, "queue_id": third["queued"]["queue_id"], "participant_id": "review_dm", "decision": "reject", "reason": "Please describe a physically possible route."})
        require(rejected["review"]["rejected"] is True, "DM rejection was not stored")
        dashboard = api.dashboard("review_dm", session_id)
        require(not dashboard["pending_action_reviews"], "reviewed actions remained pending")
        require(all(dashboard["replay_readable"][index]["time"] <= dashboard["replay_readable"][index + 1]["time"] for index in range(len(dashboard["replay_readable"]) - 1)), "semantic timeline is not chronological")
        print("PASS: Human DM review, character stat import, one-roll idempotency, rejection, and timeline")


if __name__ == "__main__":
    main()
