"""Core permissions, context, state, rules, random, and event regression test.

This script copies TRPG_System into a temporary directory before running
write-path checks, so participant and session test data do not touch the
working project data.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_SYSTEM_ROOT = PROJECT_ROOT / "TRPG_System"

if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from TRPG_System.app.core import RPGCoreV2
from TRPG_System.app.participants import ParticipantRegistry
from TRPG_System.app.repository import TRPGRepository
from TRPG_System.random import random_core
from TRPG_System.rules.engine import RulesEngine
from TRPG_System.app.event_engine import EventEngine


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def pass_line(message: str) -> None:
    print(f"PASS: {message}")


def copy_system_to_temp(temp_dir: Path) -> Path:
    temp_system_root = temp_dir / "TRPG_System"
    shutil.copytree(
        SOURCE_SYSTEM_ROOT,
        temp_system_root,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "backups"),
    )
    return temp_system_root


def character_ids(root: Path) -> tuple[str, str]:
    repository = TRPGRepository(root)
    characters = repository.list_characters()
    while len(characters) < 2:
        index = len(characters) + 1
        repository.create_character(
            f"Public Test Investigator {index}",
            {"stats": {"STR": 2, "DEX": 2, "OBS": 2, "IDEA": 2, "WILL": 2, "SOC": 3, "TALENT": 3}},
        )
        characters = repository.list_characters()
    ids = [str(item.get("id", "")) for item in characters if str(item.get("id", ""))]
    check(len(ids) >= 2, "smoke test requires at least two characters")
    return ids[0], ids[1]


def test_v6_context(root: Path, own_character_id: str) -> None:
    core = RPGCoreV2(root)
    dm_context = core.build_ai_dm_context(include_hidden=True)
    player_context = core.build_ai_player_context(own_character_id)
    check(dm_context.get("schema_version") == "rpg_ai_context_v6", "V6 DM context schema mismatch")
    check(player_context.get("schema_version") == "rpg_ai_context_v6", "V6 player context schema mismatch")
    check(player_context.get("permissions", {}).get("can_read_dm_hidden") is False, "player context can read dm_hidden")
    pass_line("V6 AI context builder still works")


def test_v7_participants(root: Path, own_character_id: str, other_character_id: str) -> None:
    registry = ParticipantRegistry(root)
    registry.create("human_player", "Smoke Human", "smoke_human")
    registry.bind_character("smoke_human", own_character_id)
    registry.create("human_dm", "Smoke DM", "smoke_dm")
    registry.create("observer", "Smoke Observer", "smoke_observer")

    own_result = registry.submit_action(
        {
            "participant_id": "smoke_human",
            "actor_type": "character",
            "actor_id": own_character_id,
            "action_type": "inspect",
            "intent": "smoke own action",
            "source": "human_player",
            "visibility": "public",
        }
    )
    check(own_result.get("accepted") is True, "human player could not submit own character action")

    other_result = registry.submit_action(
        {
            "participant_id": "smoke_human",
            "actor_type": "character",
            "actor_id": other_character_id,
            "action_type": "inspect",
            "intent": "smoke forbidden action",
            "source": "human_player",
            "visibility": "public",
        }
    )
    check(other_result.get("accepted") is False, "human player submitted another character action")
    check(other_result.get("reason_code") == "participant_cannot_control_actor", "wrong player rejection reason")

    dm_result = registry.submit_action(
        {
            "participant_id": "smoke_dm",
            "actor_type": "character",
            "actor_id": other_character_id,
            "action_type": "inspect",
            "intent": "smoke dm action",
            "source": "human_dm",
            "visibility": "public",
        }
    )
    check(dm_result.get("accepted") is True, "DM could not submit arbitrary character action")

    observer_result = registry.submit_action(
        {
            "participant_id": "smoke_observer",
            "actor_type": "character",
            "actor_id": own_character_id,
            "action_type": "inspect",
            "intent": "smoke observer action",
            "source": "observer",
            "visibility": "public",
        }
    )
    check(observer_result.get("accepted") is False, "observer submitted an action")
    check(observer_result.get("reason_code") == "observer_cannot_submit_action", "wrong observer rejection reason")
    pass_line("V7 participants can be created, bound, and permission-checked")


def test_game_state(root: Path) -> None:
    state = RPGCoreV2(root).snapshot("dm_hidden")
    check(state.get("schema_version") in {"rpg_core_v5", "rpg_core_v6"}, "GameState schema mismatch")
    check(isinstance(state.get("characters"), list), "GameState characters missing")
    pass_line("GameState output still works")


def test_module_imports(root: Path) -> None:
    roll = random_core.roll_d100()
    check(1 <= int(roll.get("result", 0)) <= 100, "random module D100 result out of range")
    rules = RulesEngine(root / "rules").read_rules()
    check(isinstance(rules, dict), "rules module did not return rules dict")
    engine = EventEngine(root)
    check(engine.definitions() is not None, "event module definitions failed")
    pass_line("random, rules, and event modules import and initialize")


def main() -> None:
    check(SOURCE_SYSTEM_ROOT.exists(), f"missing system root: {SOURCE_SYSTEM_ROOT}")
    with tempfile.TemporaryDirectory(prefix="trpg_v7_smoke_") as temp_name:
        temp_root = copy_system_to_temp(Path(temp_name))
        own_character_id, other_character_id = character_ids(temp_root)
        test_v6_context(temp_root, own_character_id)
        test_v7_participants(temp_root, own_character_id, other_character_id)
        test_game_state(temp_root)
        test_module_imports(temp_root)
    print("PASS: core security regression completed")


if __name__ == "__main__":
    main()
