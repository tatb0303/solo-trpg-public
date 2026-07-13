"""Smoke coverage for account-level Lobby resource management."""

from __future__ import annotations

import base64
import shutil
import sys
import tempfile
import zipfile
from io import BytesIO
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "TRPG_System"
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from TRPG_System.app.lobby import LobbyService


def require(value: bool, message: str) -> None:
    if not value:
        raise AssertionError(message)


def docx_payload(filename: str, lines: list[str]) -> dict[str, str]:
    paragraphs = "".join(f'<w:p><w:r><w:t>{line}</w:t></w:r></w:p>' for line in lines)
    xml = f'<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>{paragraphs}</w:body></w:document>'
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", xml)
    return {"filename": filename, "content_base64": base64.b64encode(buffer.getvalue()).decode("ascii")}


def denied(callable_, message: str) -> None:
    try:
        callable_()
    except PermissionError:
        return
    raise AssertionError(message)


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="trpg_lobby_resources_") as temp_name:
        root = Path(temp_name) / "TRPG_System"
        shutil.copytree(SOURCE_ROOT, root, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "runtime_sessions.json", "*.jsonl", "users.json", "backups"))
        lobby = LobbyService(root)
        empty_user = lobby.create_user("No Identity")
        invalid = {"user_id": empty_user["user_id"], "participant_id": "missing", **docx_payload("hero.docx", ["姓名：无身份"])}
        denied(lambda: lobby.import_character_resource(invalid), "identity-free account imported a character")

        user = lobby.create_user("Resource Owner")
        player = lobby.create_identity(user["user_id"], "player")
        player_id = player["participant"]["participant_id"]
        character_payload = {"user_id": user["user_id"], "participant_id": player_id, **docx_payload("hero.docx", ["姓名：林默", "身份：调查员", "力量：2", "敏捷：3", "观察：4"])}
        character = lobby.import_character_resource(character_payload)
        require(character["id"], "player identity did not import character")
        require(not lobby.participants.get(player_id).controlled_character_ids, "imported character was bound automatically")
        denied(lambda: lobby.import_npc_resources({"user_id": user["user_id"], "participant_id": player_id, **docx_payload("npcs.docx", ["NPC档案", "1. 陈医生：法医"])}), "player imported NPC data")

        dm = lobby.create_identity(user["user_id"], "dm")
        dm_id = dm["participant"]["participant_id"]
        npc_payload = {"user_id": user["user_id"], "participant_id": dm_id, **docx_payload("npcs.docx", ["NPC档案", "1. 陈医生：法医", "2. 周警官：刑警"])}
        first_npcs = lobby.import_npc_resources(npc_payload)
        second_npcs = lobby.import_npc_resources(npc_payload)
        require(len(first_npcs["results"]) == 2 and all(row["status"] == "imported" for row in first_npcs["results"]), "multi-NPC import failed")
        require(all(row["status"] == "skipped" for row in second_npcs["results"]), "duplicate NPCs were not skipped")

        event_payload = {"user_id": user["user_id"], "participant_id": dm_id, "participants": ["林默"], **docx_payload("events.docx", ["（1.档案室失窃，2026年）", "调查员发现档案被替换。"])}
        first_events = lobby.import_event_resources(event_payload)
        second_events = lobby.import_event_resources(event_payload)
        require(first_events["results"][0]["status"] == "imported", "event import failed")
        require(second_events["results"][0]["status"] == "skipped", "web event duplicate was not skipped")
        event = lobby.repository.list_events()[0]
        require(event.get("what_happened"), "event what_happened was not preserved")

        created = lobby.create_status_resource({"user_id": user["user_id"], "participant_id": dm_id, "name": "专注", "type": "Buff", "effect": "观察增强", "description": "短暂集中精神"})
        require(created["item"]["name"] == "专注", "status entry was not created")
        try:
            lobby.create_status_resource({"user_id": user["user_id"], "participant_id": dm_id, "name": "专注", "type": "Buff"})
        except ValueError:
            pass
        else:
            raise AssertionError("duplicate status was accepted")

        try:
            lobby.import_character_resource({"user_id": user["user_id"], "participant_id": player_id, "filename": "bad.docx", "content_base64": "not-base64"})
        except ValueError:
            pass
        else:
            raise AssertionError("invalid Base64 was accepted")
        print("PASS: Lobby resource identities, DOCX imports, duplicates, status creation, and validation")


if __name__ == "__main__":
    main()
