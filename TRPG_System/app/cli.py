"""Command line interface for TRPG System and RPG Core V4."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from .case_manager import CaseManager
from .core import RPGCoreV2
from .ai_provider import ProviderCatalog
from .ai_runtime import AIRuntime
from .participants import ParticipantRegistry
from .permissions import AccessContext
from .retriever import KnowledgeRetriever
from .repository import TRPGRepository
from .session_runtime import SessionRuntime
from .statuses import StatusDatabase
from .storage import parse_key_values, split_csv


def system_root() -> Path:
    return Path(__file__).resolve().parents[1]


def print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def parse_status_items(items: list[str] | None) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []
    for item in items or []:
        parts = [part.strip() for part in item.split("|")]
        while len(parts) < 4:
            parts.append("")
        result.append({"name": parts[0], "type": parts[1], "duration": parts[2], "note": parts[3]})
    return result


def parse_trigger_conditions(items: list[str] | None) -> list[dict[str, Any]]:
    conditions: list[dict[str, Any]] = []
    for item in items or []:
        if "::" in item:
            field, op, value = item.split("::", 2)
        elif "=" in item:
            field, value = item.split("=", 1)
            op = "equals"
        else:
            raise ValueError(f"condition must be field=value or field::op::value: {item}")
        conditions.append({"field": field.strip(), "op": op.strip(), "value": value.strip()})
    return conditions


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="TRPG System / RPG Core V6")
    sub = parser.add_subparsers(dest="command")
    parser.set_defaults(command="gui")

    sub.add_parser("init", help="initialize data folders")
    sub.add_parser("gui", help="open existing GUI")

    add_char = sub.add_parser("add-character", help="add character")
    add_char.add_argument("--name", required=True)
    add_char.add_argument("--age", type=int, default=0)
    add_char.add_argument("--gender", default="")
    add_char.add_argument("--identity", default="")
    add_char.add_argument("--field", default="")
    add_char.add_argument("--appearance", default="")
    add_char.add_argument("--family", default="")
    add_char.add_argument("--tags", default="")
    add_char.add_argument("--stat", action="append")

    import_char = sub.add_parser("import-character-docx", help="import character DOCX")
    import_char.add_argument("path")
    import_char.add_argument("--name")
    refresh_char = sub.add_parser("refresh-character-docx", help="refresh existing character from DOCX")
    refresh_char.add_argument("id")
    refresh_char.add_argument("path")
    refresh_char.add_argument("--name")
    sub.add_parser("list-characters", help="list characters")
    show_char = sub.add_parser("show-character", help="show character")
    show_char.add_argument("id")
    hist_char = sub.add_parser("character-history", help="show character history")
    hist_char.add_argument("id")
    delete_char = sub.add_parser("delete-character", help="mark character deleted")
    delete_char.add_argument("id")
    delete_char.add_argument("--reason", default="")

    update_char = sub.add_parser("update-character", help="update current character state")
    update_char.add_argument("id")
    update_char.add_argument("--age", type=int)
    update_char.add_argument("--san", type=int)
    update_char.add_argument("--stat", action="append")
    update_char.add_argument("--add-tag", action="append")
    update_char.add_argument("--remove-tag", action="append")
    update_char.add_argument("--relation", action="append")
    update_char.add_argument("--add-status", action="append")
    update_char.add_argument("--remove-status", action="append")
    update_char.add_argument("--note", default="")

    add_npc = sub.add_parser("add-npc", help="add NPC")
    add_npc.add_argument("--name", required=True)
    add_npc.add_argument("--identity", default="")
    add_npc.add_argument("--appearance", default="")
    add_npc.add_argument("--known-background", default="")
    add_npc.add_argument("--secret", default="")
    import_npc = sub.add_parser("import-npc-docx", help="import NPC DOCX")
    import_npc.add_argument("path")
    sub.add_parser("list-npcs", help="list NPCs")
    show_npc = sub.add_parser("show-npc", help="show NPC")
    show_npc.add_argument("id")
    show_npc.add_argument("--include-secret", action="store_true")
    delete_npc = sub.add_parser("delete-npc", help="mark NPC deleted")
    delete_npc.add_argument("id")
    delete_npc.add_argument("--reason", default="")
    rel_npc = sub.add_parser("update-npc-relation", help="update NPC relation")
    rel_npc.add_argument("id")
    rel_npc.add_argument("--relation", required=True)
    rel_npc.add_argument("--note", default="")

    add_event = sub.add_parser("add-event", help="append event")
    add_event.add_argument("--name", required=True)
    add_event.add_argument("--date", required=True)
    add_event.add_argument("--location", default="")
    add_event.add_argument("--participants", default="")
    add_event.add_argument("--summary", default="")
    add_event.add_argument("--what-happened", default="")
    add_event.add_argument("--ending", default="")
    add_event.add_argument("--clues", default="")
    add_event.add_argument("--attribute-change", action="append")
    add_event.add_argument("--tag-change", action="append")
    add_event.add_argument("--npc-relation-change", action="append")
    import_events = sub.add_parser("import-events-docx", help="import events DOCX")
    import_events.add_argument("path")
    import_events.add_argument("--participants", default="")
    sub.add_parser("list-events", help="list events")

    import_world = sub.add_parser("import-world-docx", help="import world DOCX")
    import_world.add_argument("path")
    sub.add_parser("show-world", help="show world")

    snapshot = sub.add_parser("game-state", help="output unified GameState")
    snapshot.add_argument("--role", default="dm_hidden", choices=("public", "player", "dm_hidden"))
    snapshot.add_argument("--character-id", default="")
    snapshot.add_argument("--save", action="store_true")

    action = sub.add_parser("process-action", help="process one RPG Core V5 action")
    action.add_argument("--json", default="")
    action.add_argument("--file", default="")
    action.add_argument("--role", default="dm_hidden", choices=("public", "player", "dm_hidden"))
    action.add_argument("--character-id", default="")

    sub.add_parser("rules", help="show structured V4 rules")
    calc_check = sub.add_parser("calculate-check", help="calculate D100 threshold without rolling")
    calc_check.add_argument("--stat", required=True)
    calc_check.add_argument("--value", type=int, required=True)
    calc_check.add_argument("--modifier", type=int, default=0)
    classify_roll = sub.add_parser("classify-roll", help="classify a supplied D100 roll")
    classify_roll.add_argument("--roll", type=int, required=True)
    classify_roll.add_argument("--threshold", type=int, required=True)
    san_status = sub.add_parser("san-status", help="classify SAN value")
    san_status.add_argument("--value", type=int, required=True)
    san_delta = sub.add_parser("san-delta", help="calculate SAN change without writing state")
    san_delta.add_argument("--current", type=int, required=True)
    san_delta.add_argument("--delta", type=int, required=True)
    luck = sub.add_parser("luck-interface", help="show hidden luck rule interface")
    luck.add_argument("--dm", action="store_true")
    luck.add_argument("--value", type=int)

    scenario_set = sub.add_parser("scenario-set", help="set current V5 scenario")
    scenario_set.add_argument("--case-id", required=True)
    scenario_set.add_argument("--title", required=True)
    scenario_set.add_argument("--location", default="")
    scenario_set.add_argument("--objective", default="")
    scenario_set.add_argument("--status", default="active")
    scenario_set.add_argument("--state", action="append")
    scenario_set.add_argument("--visibility", default="public", choices=("public", "player", "dm_hidden"))
    scenario_set.add_argument("--viewers", default="")
    scenario_set.add_argument("--actor", default="")
    scenario_set.add_argument("--note", default="")
    scenario_update = sub.add_parser("scenario-update", help="update current V5 scenario")
    scenario_update.add_argument("--location")
    scenario_update.add_argument("--objective")
    scenario_update.add_argument("--status")
    scenario_update.add_argument("--state", action="append")
    scenario_update.add_argument("--actor", default="")
    scenario_update.add_argument("--note", default="")
    scenario_current = sub.add_parser("scenario-current", help="show current V5 scenario")
    scenario_current.add_argument("--role", default="dm_hidden", choices=("public", "player", "dm_hidden"))
    scenario_current.add_argument("--character-id", default="")
    sub.add_parser("scenario-history", help="show scenario history")

    define_event = sub.add_parser("define-event", help="define V5 runtime event")
    define_event.add_argument("--id", default="")
    define_event.add_argument("--scenario-id", default="")
    define_event.add_argument("--name", required=True)
    define_event.add_argument("--description", default="")
    define_event.add_argument("--condition", action="append")
    define_event.add_argument("--visibility", default="public", choices=("public", "player", "dm_hidden"))
    define_event.add_argument("--viewers", default="")
    event_defs = sub.add_parser("event-definitions", help="list V5 event definitions")
    event_defs.add_argument("--role", default="dm_hidden", choices=("public", "player", "dm_hidden"))
    event_defs.add_argument("--character-id", default="")
    trigger_event = sub.add_parser("trigger-event", help="manually activate a V5 event")
    trigger_event.add_argument("id")
    trigger_event.add_argument("--fact", action="append")
    trigger_event.add_argument("--effect", action="append")
    trigger_event.add_argument("--actor", default="")
    resolve_event = sub.add_parser("resolve-event", help="resolve a V5 event")
    resolve_event.add_argument("id")
    resolve_event.add_argument("--effect", action="append")
    resolve_event.add_argument("--actor", default="")
    resolve_event.add_argument("--note", default="")
    active_events = sub.add_parser("active-events", help="list active V5 events")
    active_events.add_argument("--role", default="dm_hidden", choices=("public", "player", "dm_hidden"))
    active_events.add_argument("--character-id", default="")
    event_states = sub.add_parser("event-states", help="list V5 event states")
    event_states.add_argument("--role", default="dm_hidden", choices=("public", "player", "dm_hidden"))
    event_states.add_argument("--character-id", default="")
    event_effects = sub.add_parser("event-effects", help="show V5 event effect history")
    event_effects.add_argument("--role", default="dm_hidden", choices=("public", "player", "dm_hidden"))
    event_effects.add_argument("--character-id", default="")
    evaluate_events = sub.add_parser("evaluate-events", help="evaluate V5 event triggers from supplied facts")
    evaluate_events.add_argument("--fact", action="append", required=True)
    evaluate_events.add_argument("--actor", default="")

    ai_dm_context = sub.add_parser("ai-dm-context", help="build read-only V6 AI DM context")
    ai_dm_context.add_argument("--public-only", action="store_true")
    ai_player_context = sub.add_parser("ai-player-context", help="build read-only V6 AI player context")
    ai_player_context.add_argument("--character-id", required=True)
    sub.add_parser("ai-templates", help="list V6 prompt templates")
    ai_prompt = sub.add_parser("ai-prompt", help="render V6 prompt payload without calling an AI API")
    ai_prompt.add_argument("--template", required=True)
    ai_prompt.add_argument("--context-type", default="dm", choices=("dm", "player"))
    ai_prompt.add_argument("--character-id", default="")
    ai_prompt.add_argument("--public-only", action="store_true")

    participant_create = sub.add_parser("participant-create", help="create V7 participant")
    participant_create.add_argument("--type", required=True, choices=("human_player", "ai_player", "human_dm", "ai_dm", "observer"))
    participant_create.add_argument("--display-name", required=True)
    participant_create.add_argument("--id", default="")
    participant_create.add_argument("--role-type", default="")
    participant_create.add_argument("--permission-level", default="")
    participant_create.add_argument("--controlled-character-ids", default="")
    participant_create.add_argument("--metadata-json", default="")
    participant_bind = sub.add_parser("participant-bind-character", help="bind character to a V7 player participant")
    participant_bind.add_argument("--participant-id", required=True)
    participant_bind.add_argument("--character-id", required=True)
    sub.add_parser("participant-list", help="list V7 participants")
    participant_context = sub.add_parser("participant-context", help="build V7 participant context through V6 visibility")
    participant_context.add_argument("--participant-id", required=True)
    participant_context.add_argument("--character-id", default="")
    participant_context.add_argument("--public-only", action="store_true")
    participant_action = sub.add_parser("participant-submit-action", help="submit V7 ActionRequest through permission gate")
    participant_action.add_argument("--json", default="")
    participant_action.add_argument("--file", default="")
    participant_action.add_argument("--participant-id", default="")
    participant_action.add_argument("--actor-type", default="character")
    participant_action.add_argument("--actor-id", default="")
    participant_action.add_argument("--action-type", default="action")
    participant_action.add_argument("--intent", default="")
    participant_action.add_argument("--source", default="")
    participant_action.add_argument("--check-stat", default="")
    participant_action.add_argument("--check-difficulty", type=int)
    participant_action.add_argument("--check-modifier", type=int, default=0)
    participant_action.add_argument("--check-reason", default="")
    participant_action.add_argument("--visibility", default="public", choices=("public", "player", "dm_hidden"))
    participant_action.add_argument("--viewers", default="")
    participant_action.add_argument("--target-type", default="")
    participant_action.add_argument("--target-id", default="")
    participant_action.add_argument("--detail", action="append")
    participant_action.add_argument("--state-update-json", default="")

    sub.add_parser("ai-provider-list", help="list V8 AI providers")
    ai_player_turn = sub.add_parser("ai-runtime-player-turn", help="run V8 AI player turn through V7 Participant")
    ai_player_turn.add_argument("--participant-id", required=True)
    ai_player_turn.add_argument("--provider", default="mock")
    ai_player_turn.add_argument("--mock-response", default="")
    ai_dm_response = sub.add_parser("ai-runtime-dm-response", help="run V8 AI DM response without mutating GameState")
    ai_dm_response.add_argument("--participant-id", required=True)
    ai_dm_response.add_argument("--provider", default="mock")
    ai_dm_response.add_argument("--mock-response", default="")
    ai_dry_run = sub.add_parser("ai-runtime-dry-run", help="run V8 AI runtime dry-run for ai_player or ai_dm")
    ai_dry_run.add_argument("--participant-id", required=True)
    ai_dry_run.add_argument("--provider", default="mock")
    ai_dry_run.add_argument("--mock-response", default="")

    retrieval_search = sub.add_parser("retrieval-search", help="search V9 structured knowledge from existing archive data")
    retrieval_search.add_argument("--query", required=True)
    retrieval_search.add_argument("--type", default="", choices=("", "character", "npc", "world", "event", "session"))
    retrieval_search.add_argument("--role", default="public", choices=("public", "player", "dm_hidden"))
    retrieval_search.add_argument("--character-id", default="")
    retrieval_search.add_argument("--participant-id", default="")
    retrieval_search.add_argument("--limit", type=int, default=10)

    case_validate = sub.add_parser("case-validate", help="validate V15 case package JSON")
    case_validate.add_argument("--file", required=True)
    case_import = sub.add_parser("case-import", help="import V15 case package JSON")
    case_import.add_argument("--file", required=True)
    case_import.add_argument("--created-by", default="case-import")
    sub.add_parser("case-list", help="list V15 cases")
    case_show = sub.add_parser("case-show", help="show V15 case with role visibility")
    case_show.add_argument("--case-id", required=True)
    case_show.add_argument("--role", default="public", choices=("public", "player", "dm_hidden"))
    case_create = sub.add_parser("case-create", help="create V15 live case")
    case_create.add_argument("--title", required=True)
    case_create.add_argument("--source", default="live_human_dm", choices=("imported_package", "live_human_dm", "live_ai_dm", "mixed", "future_frontend"))
    case_create.add_argument("--created-by", default="")
    case_create.add_argument("--public-intro", default="")
    case_add_location = sub.add_parser("case-add-location", help="add location to V15 case")
    case_add_location.add_argument("--case-id", required=True)
    case_add_location.add_argument("--name", required=True)
    case_add_location.add_argument("--public-description", required=True)
    case_add_location.add_argument("--hidden-note", default="")
    case_add_location.add_argument("--visibility", default="public", choices=("public", "player", "dm_hidden"))
    case_add_event = sub.add_parser("case-add-event", help="add event definition draft to V15 case")
    case_add_event.add_argument("--case-id", required=True)
    case_add_event.add_argument("--name", required=True)
    case_add_event.add_argument("--visibility", default="public", choices=("public", "player", "dm_hidden"))
    case_add_event.add_argument("--description", default="")
    case_add_hidden = sub.add_parser("case-add-hidden", help="add DM hidden note to V15 case")
    case_add_hidden.add_argument("--case-id", required=True)
    case_add_hidden.add_argument("--text", required=True)
    case_add_hidden.add_argument("--created-by", default="")
    case_add_clue = sub.add_parser("case-add-clue", help="add initial clue to V15 case")
    case_add_clue.add_argument("--case-id", required=True)
    case_add_clue.add_argument("--text", required=True)
    case_add_clue.add_argument("--visibility", default="public", choices=("public", "player", "dm_hidden"))
    case_start = sub.add_parser("case-start", help="start runnable session from V15 case")
    case_start.add_argument("--case-id", required=True)
    case_start.add_argument("--title", default="")
    case_start.add_argument("--participants", default="")
    case_start.add_argument("--actor", default="CaseManager")
    case_ai_proposal = sub.add_parser("case-ai-proposal", help="save AI DM case proposal without applying it")
    case_ai_proposal.add_argument("--case-id", required=True)
    case_ai_proposal.add_argument("--suggested-change", required=True)
    case_ai_proposal.add_argument("--visibility", default="dm_hidden", choices=("public", "player", "dm_hidden"))
    case_ai_proposal.add_argument("--created-by", default="ai_dm")

    session_create_runtime = sub.add_parser("session-create", help="create V10 runnable session")
    session_create_runtime.add_argument("--title", default="")
    session_create_runtime.add_argument("--scenario-id", default="")
    session_create_runtime.add_argument("--participants", default="")
    session_start_runtime = sub.add_parser("session-start", help="start V10 runnable session")
    session_start_runtime.add_argument("session_id")
    session_status_runtime = sub.add_parser("session-status", help="show V10 session status")
    session_status_runtime.add_argument("session_id")
    session_add_participant = sub.add_parser("session-add-participant", help="add participant to V10 session")
    session_add_participant.add_argument("session_id")
    session_add_participant.add_argument("participant_id")
    session_next_turn = sub.add_parser("session-next-turn", help="advance V10 session turn")
    session_next_turn.add_argument("session_id")
    session_queue = sub.add_parser("session-action-queue", help="manage V10 session action queue")
    session_queue.add_argument("session_id")
    session_queue.add_argument("--json", default="")
    session_queue.add_argument("--file", default="")
    session_queue.add_argument("--process-next", action="store_true")
    session_queue.add_argument("--list", action="store_true")
    session_replay = sub.add_parser("session-replay", help="show V10 session replay records")
    session_replay.add_argument("session_id")

    start_session = sub.add_parser("start-session", help="create a game session")
    start_session.add_argument("--title", default="")
    start_session.add_argument("--participants", default="")
    start_session.add_argument("--note", default="")
    log_session = sub.add_parser("log-session", help="append a session record")
    log_session.add_argument("id")
    log_session.add_argument("--type", default="note")
    log_session.add_argument("--text", default="")
    log_session.add_argument("--actor", default="")
    log_session.add_argument("--visibility", default="public", choices=("public", "player", "dm_hidden"))
    log_session.add_argument("--viewers", default="")
    sub.add_parser("list-sessions", help="list sessions")
    show_session = sub.add_parser("show-session", help="show session records")
    show_session.add_argument("id")

    sub.add_parser("list-buffs", help="list Buff")
    sub.add_parser("list-debuffs", help="list Debuff")
    sub.add_parser("random-buff", help="random Buff")
    sub.add_parser("random-debuff", help="random Debuff")
    add_status = sub.add_parser("add-status", help="add Buff/Debuff entry")
    add_status.add_argument("--name", required=True)
    add_status.add_argument("--type", required=True, choices=("Buff", "Debuff"))
    add_status.add_argument("--effect", required=True)
    add_status.add_argument("--description", required=True)
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    root = system_root()
    repo = TRPGRepository(root)
    statuses = StatusDatabase(root / "status" / "Buff_Debuff.json")
    core = RPGCoreV2(root)
    participants = ParticipantRegistry(root)
    providers = ProviderCatalog(root)
    retriever = KnowledgeRetriever(root)
    session_runtime = SessionRuntime(root)
    case_manager = CaseManager(root)

    if args.command == "gui":
        from .gui import run_gui

        run_gui(root)
    elif args.command == "init":
        core.ensure()
        print("TRPG_System initialized.")
    elif args.command == "add-character":
        profile = {
            "basic_profile": {
                "name": args.name,
                "gender": args.gender,
                "age": args.age,
                "identity": args.identity,
                "field": args.field,
                "appearance": args.appearance,
                "family": args.family,
            },
            "age": args.age,
            "stats": parse_key_values(args.stat),
            "tags": split_csv(args.tags),
        }
        print(repo.create_character(args.name, profile))
    elif args.command == "import-character-docx":
        print(repo.import_character_docx(Path(args.path), args.name))
    elif args.command == "refresh-character-docx":
        print(repo.refresh_character_docx(args.id, Path(args.path), args.name))
    elif args.command == "list-characters":
        print_json(repo.list_characters())
    elif args.command == "show-character":
        print_json(repo.load_character(args.id))
    elif args.command == "character-history":
        print_json(repo.character_history(args.id))
    elif args.command == "delete-character":
        repo.mark_character_deleted(args.id, args.reason)
        print("Character marked deleted; history preserved.")
    elif args.command == "update-character":
        repo.update_character_current(
            args.id,
            age=args.age,
            stats=parse_key_values(args.stat),
            san=args.san,
            tags_add=args.add_tag or [],
            tags_remove=args.remove_tag or [],
            relation_changes=parse_key_values(args.relation),
            status_add=parse_status_items(args.add_status),
            status_remove=args.remove_status or [],
            note=args.note,
        )
        print("Character current state updated.")
    elif args.command == "add-npc":
        print(repo.create_npc(args.name, {"identity": args.identity, "appearance": args.appearance, "known_background": args.known_background}, {"secret": args.secret} if args.secret else {}))
    elif args.command == "import-npc-docx":
        print_json(repo.import_npc_docx(Path(args.path)))
    elif args.command == "list-npcs":
        print_json(repo.list_npcs())
    elif args.command == "show-npc":
        print_json(repo.load_npc(args.id, args.include_secret))
    elif args.command == "delete-npc":
        repo.mark_npc_deleted(args.id, args.reason)
        print("NPC marked deleted; history preserved.")
    elif args.command == "update-npc-relation":
        repo.update_npc_relation(args.id, args.relation, args.note)
        print("NPC relation updated.")
    elif args.command == "add-event":
        print(
            repo.add_event(
                {
                    "name": args.name,
                    "date": args.date,
                    "location": args.location,
                    "participants": split_csv(args.participants),
                    "summary": args.summary,
                    "what_happened": args.what_happened or args.summary[:160],
                    "ending": args.ending,
                    "clues": split_csv(args.clues),
                    "attribute_changes": parse_key_values(args.attribute_change),
                    "tag_changes": parse_key_values(args.tag_change),
                    "npc_relationship_changes": parse_key_values(args.npc_relation_change),
                }
            )
        )
    elif args.command == "import-events-docx":
        print_json(repo.import_events_from_docx(Path(args.path), split_csv(args.participants)))
    elif args.command == "list-events":
        print_json(repo.list_events())
    elif args.command == "import-world-docx":
        print_json(repo.import_world_docx(Path(args.path)))
    elif args.command == "show-world":
        print_json(repo.load_world())
    elif args.command == "game-state":
        print_json(core.save_snapshot(args.role, args.character_id) if args.save else core.snapshot(args.role, args.character_id))
    elif args.command == "process-action":
        if args.file:
            action_data = json.loads(Path(args.file).read_text(encoding="utf-8"))
        elif args.json:
            action_data = json.loads(args.json)
        else:
            raise ValueError("process-action requires --json or --file")
        print_json(core.process_action(action_data, args.role, args.character_id))
    elif args.command == "rules":
        print_json(core.rules_config())
    elif args.command == "calculate-check":
        print_json(core.calculate_check(args.stat, args.value, args.modifier))
    elif args.command == "classify-roll":
        print_json(core.classify_roll(args.roll, args.threshold))
    elif args.command == "san-status":
        print_json(core.san_status(args.value))
    elif args.command == "san-delta":
        print_json(core.san_delta(args.current, args.delta))
    elif args.command == "luck-interface":
        print_json(core.luck_interface(args.dm, args.value))
    elif args.command == "scenario-set":
        print_json(
            core.set_scenario(
                args.case_id,
                args.title,
                args.location,
                args.objective,
                args.status,
                parse_key_values(args.state),
                args.visibility,
                split_csv(args.viewers),
                args.actor,
                args.note,
            )
        )
    elif args.command == "scenario-update":
        print_json(core.update_scenario(args.location, args.objective, args.status, parse_key_values(args.state), args.actor, args.note))
    elif args.command == "scenario-current":
        print_json(core.current_scenario(args.role, args.character_id))
    elif args.command == "scenario-history":
        print_json(core.scenario_history())
    elif args.command == "define-event":
        print_json(
            core.define_event(
                args.name,
                args.scenario_id,
                args.description,
                parse_trigger_conditions(args.condition),
                args.id,
                args.visibility,
                split_csv(args.viewers),
            )
        )
    elif args.command == "event-definitions":
        print_json(core.event_definitions(args.role, args.character_id))
    elif args.command == "trigger-event":
        print_json(core.trigger_event(args.id, "manual", parse_key_values(args.fact), parse_key_values(args.effect), args.actor))
    elif args.command == "resolve-event":
        print_json(core.resolve_event(args.id, parse_key_values(args.effect), args.actor, args.note))
    elif args.command == "active-events":
        print_json(core.active_events(args.role, args.character_id))
    elif args.command == "event-states":
        print_json(core.event_states(args.role, args.character_id))
    elif args.command == "event-effects":
        print_json(core.event_effects(args.role, args.character_id))
    elif args.command == "evaluate-events":
        print_json(core.evaluate_event_triggers(parse_key_values(args.fact), args.actor))
    elif args.command == "ai-dm-context":
        print_json(core.build_ai_dm_context(not args.public_only))
    elif args.command == "ai-player-context":
        print_json(core.build_ai_player_context(args.character_id))
    elif args.command == "ai-templates":
        print_json(core.ai_prompt_templates())
    elif args.command == "ai-prompt":
        print_json(core.render_ai_prompt(args.template, args.context_type, args.character_id, not args.public_only))
    elif args.command == "participant-create":
        metadata = json.loads(args.metadata_json) if args.metadata_json else {}
        print_json(
            participants.create(
                args.type,
                args.display_name,
                args.id,
                args.role_type,
                args.permission_level,
                split_csv(args.controlled_character_ids),
                True,
                metadata,
            )
        )
    elif args.command == "participant-bind-character":
        print_json(participants.bind_character(args.participant_id, args.character_id))
    elif args.command == "participant-list":
        print_json(participants.list_participants())
    elif args.command == "participant-context":
        print_json(participants.build_context(args.participant_id, args.character_id, not args.public_only))
    elif args.command == "participant-submit-action":
        if args.file:
            request_data = json.loads(Path(args.file).read_text(encoding="utf-8"))
        elif args.json:
            request_data = json.loads(args.json)
        else:
            requested_check = {
                "requested": bool(args.check_stat or args.check_difficulty is not None),
                "stat": args.check_stat,
                "difficulty": args.check_difficulty,
                "situational_modifier": args.check_modifier,
                "reason": args.check_reason,
            }
            request_data = {
                "participant_id": args.participant_id,
                "actor_type": args.actor_type,
                "actor_id": args.actor_id,
                "action_type": args.action_type,
                "intent": args.intent,
                "source": args.source,
                "requested_check": requested_check,
                "visibility": args.visibility,
                "viewers": split_csv(args.viewers),
                "target_type": args.target_type,
                "target_id": args.target_id,
                "details": parse_key_values(args.detail),
                "state_update": json.loads(args.state_update_json) if args.state_update_json else {},
            }
        print_json(participants.submit_action(request_data))
    elif args.command == "ai-provider-list":
        print_json(providers.list_providers())
    elif args.command == "ai-runtime-player-turn":
        provider = providers.get(args.provider, args.mock_response)
        print_json(AIRuntime(root, provider).run_ai_player_turn(args.participant_id))
    elif args.command == "ai-runtime-dm-response":
        provider = providers.get(args.provider, args.mock_response)
        print_json(AIRuntime(root, provider).run_ai_dm_response(args.participant_id))
    elif args.command == "ai-runtime-dry-run":
        provider = providers.get(args.provider, args.mock_response)
        print_json(AIRuntime(root, provider).dry_run(args.participant_id))
    elif args.command == "retrieval-search":
        if args.participant_id:
            participant_context = participants.build_context(args.participant_id)
            result = retriever.search_for_ai_context(args.query, participant_context, args.limit)
            if args.type:
                access = result.get("access_context", {})
                context = AccessContext(
                    role=str(access.get("role", args.role)),
                    character_id=str(access.get("character_id", "")),
                    player_id=str(access.get("player_id", "")),
                    controlled_character_ids=tuple(str(item) for item in access.get("controlled_character_ids", []) if str(item)),
                )
                result = retriever.search_by_type(args.query, args.type, context, args.limit)
        else:
            context = AccessContext(role=args.role, character_id=args.character_id, controlled_character_ids=(args.character_id,) if args.character_id else ())
            result = retriever.search_by_type(args.query, args.type, context, args.limit) if args.type else retriever.search(args.query, context, args.limit)
        print_json(result)
    elif args.command == "case-validate":
        print_json(case_manager.validate_case(json.loads(Path(args.file).read_text(encoding="utf-8"))))
    elif args.command == "case-import":
        print_json(case_manager.import_case_package(Path(args.file), args.created_by))
    elif args.command == "case-list":
        print_json(case_manager.list_cases())
    elif args.command == "case-show":
        print_json(case_manager.load_case(args.case_id, args.role))
    elif args.command == "case-create":
        print_json(case_manager.create_case(args.title, args.source, args.created_by, args.public_intro))
    elif args.command == "case-add-location":
        print_json(case_manager.add_location(args.case_id, args.name, args.public_description, args.hidden_note, args.visibility))
    elif args.command == "case-add-event":
        print_json(case_manager.add_event(args.case_id, args.name, args.visibility, args.description))
    elif args.command == "case-add-hidden":
        print_json(case_manager.add_hidden(args.case_id, args.text, args.created_by))
    elif args.command == "case-add-clue":
        print_json(case_manager.add_clue(args.case_id, args.text, args.visibility))
    elif args.command == "case-start":
        print_json(case_manager.start_case_session(args.case_id, args.title, split_csv(args.participants), args.actor))
    elif args.command == "case-ai-proposal":
        print_json(
            case_manager.save_ai_proposal(
                {
                    "proposal_type": "case_update",
                    "case_id": args.case_id,
                    "suggested_change": args.suggested_change,
                    "visibility": args.visibility,
                },
                args.created_by,
            )
        )
    elif args.command == "session-create":
        print_json(session_runtime.create_session(args.title, args.scenario_id, split_csv(args.participants)))
    elif args.command == "session-start":
        print_json(session_runtime.start_session(args.session_id))
    elif args.command == "session-status":
        print_json(session_runtime.load_session(args.session_id))
    elif args.command == "session-add-participant":
        print_json(session_runtime.add_participant(args.session_id, args.participant_id))
    elif args.command == "session-next-turn":
        print_json(session_runtime.next_turn(args.session_id))
    elif args.command == "session-action-queue":
        if args.process_next:
            print_json(session_runtime.process_next_action(args.session_id))
        elif args.list:
            print_json(session_runtime.waiting_actions(args.session_id))
        elif args.file:
            request_data = json.loads(Path(args.file).read_text(encoding="utf-8"))
            print_json(session_runtime.enqueue_action(args.session_id, request_data))
        elif args.json:
            print_json(session_runtime.enqueue_action(args.session_id, json.loads(args.json)))
        else:
            print_json(session_runtime.waiting_actions(args.session_id))
    elif args.command == "session-replay":
        print_json(session_runtime.replay(args.session_id))
    elif args.command == "start-session":
        print(core.start_session(args.title, split_csv(args.participants), args.note))
    elif args.command == "log-session":
        core.record_session_entry(args.id, args.type, {"text": args.text}, visibility=args.visibility, viewers=split_csv(args.viewers), actor=args.actor)
        print("Session entry recorded.")
    elif args.command == "list-sessions":
        print_json(core.list_sessions())
    elif args.command == "show-session":
        print_json(core.read_session(args.id))
    elif args.command == "list-buffs":
        print_json(statuses.list_by_type("Buff"))
    elif args.command == "list-debuffs":
        print_json(statuses.list_by_type("Debuff"))
    elif args.command == "random-buff":
        print_json(statuses.random_by_type("Buff"))
    elif args.command == "random-debuff":
        print_json(statuses.random_by_type("Debuff"))
    elif args.command == "add-status":
        statuses.add({"name": args.name, "type": args.type, "effect": args.effect, "description": args.description})
        print("Status entry added.")
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
