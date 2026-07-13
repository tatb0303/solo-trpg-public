"""Account-owned BYOK secret isolation and AI Player flow regression."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import TRPG_System.app.ai_connections as connection_module
from TRPG_System.api.server import TRPGApi
from TRPG_System.app.ai_connections import (
    ConnectionBusyError,
    ConnectionCatalog,
    ConnectionRateLimitError,
    ConnectionUsageGuard,
    MemorySecretStore,
    redact_sensitive_text,
)
from TRPG_System.app.storage_backup import create_backup, export_sqlite
from launcher import initialize_playtest_environment


STATS = {"STR": 2, "DEX": 2, "OBS": 3, "IDEA": 2, "WILL": 3, "SOC": 2, "TALENT": 2}
SECRET_A = "sk-account-A-never-persist-9f43"


def check(value: object, message: str) -> None:
    if not value:
        raise AssertionError(message)


def expect(exc_type: type[BaseException], action, message: str) -> None:
    try:
        action()
    except exc_type:
        return
    raise AssertionError(message)


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="trpg_byok_") as temp:
        root = Path(temp) / "TRPG_System"
        initialize_playtest_environment(root)
        (root / "ai" / "connections.json").write_text(
            '{"schema_version":"rpg_ai_connections_v3","connections":[]}', encoding="utf-8"
        )
        secrets = MemorySecretStore()
        original_store = connection_module.WindowsCredentialStore
        connection_module.WindowsCredentialStore = lambda: secrets
        try:
            api = TRPGApi(root)
            owner = api.lobby_create_user({"display_name": "Owner"})["user"]
            owner_id = owner["user_id"]
            player = api.lobby_create_identity({"user_id": owner_id, "role": "player"})
            player_id = player["participant"]["participant_id"]
            other = api.lobby_create_user({"display_name": "Other"})["user"]
            other_id = other["user_id"]
            api.lobby_create_identity({"user_id": other_id, "role": "player"})

            catalog = ConnectionCatalog(root)
            created = catalog.create({
                "name": "Owner private model", "preset_id": "openai", "model": "test-model",
                "api_key": SECRET_A, "timeout_seconds": 99,
                "headers_template": {"Authorization": "Bearer {{api_key}}"},
            }, owner_id)
            connection_id = created["connection_id"]
            check(created["credential_status"] == "unverified", "new BYOK connection became active without a test")
            check(catalog.get(connection_id)["timeout_seconds"] == 30, "private timeout exceeded 30 seconds")
            check(catalog.list(other_id, include_legacy=False) == [], "account B listed account A connection")
            expect(PermissionError, lambda: catalog.get(connection_id, other_id, allow_legacy=False), "cross-account get succeeded")
            expect(PermissionError, lambda: catalog.update(connection_id, {"name": "stolen"}, other_id), "cross-account update succeeded")
            expect(PermissionError, lambda: catalog.delete(connection_id, [], other_id), "cross-account delete succeeded")
            expect(PermissionError, lambda: catalog.create({"owner_user_id": other_id}, owner_id), "forged owner field was accepted")
            expect(ValueError, lambda: catalog.update(connection_id, {"headers_template": {"x-api-key": "fixed-value"}}, owner_id), "fixed auth value was accepted")

            disk = (root / "ai" / "connections.json").read_text(encoding="utf-8")
            public = json.dumps(catalog.list(owner_id, include_legacy=False), ensure_ascii=False)
            check(SECRET_A not in disk + public and '"api_key"' not in disk, "secret escaped into JSON or a GET-shaped result")
            check("headers_template" not in public and "request_template" not in public, "sensitive templates escaped through public metadata")

            # A public metadata round-trip cannot erase omitted advanced templates.
            catalog.update(connection_id, {"name": "Renamed", "headers_template": {}}, owner_id)
            check(catalog.get(connection_id)["headers_template"]["Authorization"] == "Bearer {{api_key}}", "safe edit erased hidden template")
            catalog.mark_test_result(connection_id, owner_id, True)

            character = api.lobby_player_create_character({
                "user_id": owner_id, "participant_id": player_id, "name": "Mira", "gender": "female",
                "age": 30, "identity": "investigator", "appearance": "coat", "stats": STATS,
            })["character"]
            api.participants.bind_character(player_id, character["id"])
            expect(PermissionError, lambda: api.create_owned_ai_player(owner_id, {
                "display_name": "Mira AI", "connection_id": connection_id, "character_id": character["id"],
                "owner_user_id": other_id,
            }), "forged AI Player owner was accepted")
            owned_ai = api.create_owned_ai_player(owner_id, {
                "display_name": "Mira AI", "connection_id": connection_id, "character_id": character["id"],
            })["ai_player"]
            check("connection_id" not in owned_ai and owned_ai["connection_status"] == "active", "AI Player response leaked connection metadata")
            expect(PermissionError, lambda: api.request_owned_ai_join("missing", other_id, {"ai_participant_id": owned_ai["participant_id"]}), "account B controlled account A AI Player")

            dm_user = api.lobby_create_user({"display_name": "DM"})["user"]
            dm_id = api.lobby_create_identity({"user_id": dm_user["user_id"], "role": "dm"})["participant"]["participant_id"]
            case = api.lobby_dm_create_case({"user_id": dm_user["user_id"], "participant_id": dm_id, "title": "BYOK Case"})["case"]
            room = api.room_create({"user_id": dm_user["user_id"], "participant_id": dm_id, "title": "BYOK Room",
                "description": "test", "case_id": case["case_id"], "max_players": 2, "public_recruiting": True})["room"]
            api.room_recruit(room["room_id"], {"user_id": dm_user["user_id"], "participant_id": dm_id})
            membership = api.request_owned_ai_join(room["room_id"], owner_id, {"ai_participant_id": owned_ai["participant_id"]})["membership"]
            check(membership["status"] == "pending" and "connection_id" not in membership, "AI room request exposed its private connection")
            dm_request = api.room_requests(room["room_id"], dm_user["user_id"], dm_id)["requests"][0]
            check(dm_request["ai_member"] == {"participant_type": "ai_player", "model_type": "openai", "available": True}, "DM did not receive safe AI availability metadata")
            check(connection_id not in json.dumps(dm_request), "DM room approval view leaked connection ID")
            approved = api.room_approve(room["room_id"], {"user_id": dm_user["user_id"], "participant_id": dm_id,
                "player_participant_id": owned_ai["participant_id"]})["membership"]
            check(approved["status"] == "approved", "DM could not approve account-owned AI Player")

            catalog.revoke(connection_id, owner_id)
            api.participants.set_connection_suspension(connection_id, "credential_revoked")
            status = api.owned_ai_players(owner_id)["ai_players"][0]
            check(status["connection_status"] == "suspended", "revoked connection did not pause bound AI")
            check(api.participants.get(owned_ai["participant_id"]).participant_id == owned_ai["participant_id"], "revocation deleted AI history object")

            os.environ["TRPG_TEST_SERVER_AI_KEY"] = "environment-secret-never-persist"
            env_connection = catalog.create_environment({"name": "Server env", "preset_id": "openai", "model": "server-model"}, "TRPG_TEST_SERVER_AI_KEY")
            check(not env_connection["verified"] and "api_key_env" not in env_connection and os.environ["TRPG_TEST_SERVER_AI_KEY"] not in json.dumps(env_connection),
                  "new server environment connection bypassed testing or leaked its value")
            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(lambda index: catalog.create({"name": f"local-{index}", "preset_id": "ollama", "model": "local"}, owner_id), range(20)))
            check(len([item for item in catalog.list(owner_id, include_legacy=False) if item["name"].startswith("local-")]) == 20,
                  "concurrent connection creation lost an update")
            create_backup(root, kind="byok-test", force=True)
            export_sqlite(root, root / "byok-migration.sqlite3")
            all_bytes = b"".join(path.read_bytes() for path in root.rglob("*") if path.is_file())
            check(SECRET_A.encode() not in all_bytes and os.environ["TRPG_TEST_SERVER_AI_KEY"].encode() not in all_bytes, "secret entered persisted project data")
        finally:
            connection_module.WindowsCredentialStore = original_store
            os.environ.pop("TRPG_TEST_SERVER_AI_KEY", None)

    key = "rate-test"
    ConnectionUsageGuard._active.discard(key); ConnectionUsageGuard._calls.pop(key, None)
    ConnectionUsageGuard.enter(key)
    expect(ConnectionBusyError, lambda: ConnectionUsageGuard.enter(key), "concurrent call limit failed")
    ConnectionUsageGuard.exit(key)
    for _ in range(29):
        ConnectionUsageGuard.enter(key); ConnectionUsageGuard.exit(key)
    expect(ConnectionRateLimitError, lambda: ConnectionUsageGuard.enter(key), "30 calls / 5 minutes limit failed")
    safe = redact_sensitive_text("Authorization: Bearer sk-secret-value-123456 x-api-key=abc123 Cookie=session")
    check("sk-secret" not in safe and "abc123" not in safe and "session" not in safe, "recursive error/log redaction failed")
    print("PASS: account-owned BYOK secrets, limits, revocation, and AI Player room flow completed")


if __name__ == "__main__":
    main()
