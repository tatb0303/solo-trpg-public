"""Unified command-line launcher for Solo TRPG.

This is an integration entrypoint only. It starts the existing web API, prints
status, and can seed a small test session through public manager APIs.
"""

from __future__ import annotations

import argparse
import getpass
import ipaddress
import json
import os
from pathlib import Path
import shutil
import time
from typing import Any
from urllib.parse import urlparse

from TRPG_System.api.server import make_server
from TRPG_System.app.case_manager import CaseManager
from TRPG_System.app.auth import AuthService
from TRPG_System.app.ai_connections import ConnectionCatalog, PRESETS, credential_vault_status
from TRPG_System.app.character_lobby import CharacterManager
from TRPG_System.app.participants import ParticipantRegistry
from TRPG_System.app.repository import TRPGRepository
from TRPG_System.app.session_runtime import SessionRuntime
from TRPG_System.app.storage_backup import create_backup, export_sqlite, list_backups, mirror_backup, restore_backup, verify_backup
from TRPG_System.app.ops_log import log_event, redact_text
from TRPG_System.app.recovery import mark_clean_shutdown, mark_process_start, validate_storage


PROJECT_ROOT = Path(__file__).resolve().parent
SYSTEM_ROOT = PROJECT_ROOT / "TRPG_System"
PLAYTEST_ROOT = PROJECT_ROOT / "playtest" / "TRPG_System"
DEMO_ROOT = PROJECT_ROOT / "demo" / "TRPG_System"
DEFAULT_STATS = {"STR": 2, "DEX": 2, "OBS": 2, "IDEA": 2, "WILL": 2, "SOC": 3, "TALENT": 3}


def initialize_playtest_environment(target: Path = PLAYTEST_ROOT) -> dict[str, Any]:
    target = Path(target)
    if target.exists() and any(target.iterdir()):
        raise ValueError(f"playtest target already contains data: {target}")

    repository = TRPGRepository(target)
    repository.ensure()
    for relative in [
        Path("rules/rules_config.json"),
        Path("status/Buff_Debuff.json"),
        Path("ai/prompt_templates.json"),
        Path("ai/provider_config.json"),
    ]:
        source = SYSTEM_ROOT / relative
        destination = target / relative
        if source.exists():
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
    participants = ParticipantRegistry(target)
    participants.ensure()
    runtime = SessionRuntime(target)
    runtime.ensure()
    cases = CaseManager(target)
    cases.ensure()

    return {
        "schema_version": "rpg_playtest_bootstrap_v20",
        "system_root": str(target),
        "participants": len(participants.list_participants()),
        "characters": len(repository.list_characters()),
        "sessions": len(runtime.sessions.list_sessions()),
        "cases": len(cases.list_cases()),
        "status": "ready",
    }


def system_status(root: Path = SYSTEM_ROOT) -> dict[str, Any]:
    runtime = SessionRuntime(root)
    participants = ParticipantRegistry(root)
    cases = CaseManager(root)
    sessions = runtime._runtime().get("sessions", [])
    active_session = next((item for item in reversed(sessions) if item.get("status") != "ended"), sessions[-1] if sessions else {})
    session_participant_ids = set(active_session.get("participants", []))
    participant_rows = [
        item for item in participants.list_participants()
        if not session_participant_ids or item.get("participant_id") in session_participant_ids
    ]
    current_dm = next((item for item in participant_rows if item.get("role_type") == "dm" or item.get("participant_type") in {"human_dm", "ai_dm"}), {})
    return {
        "schema_version": "rpg_system_status_v20",
        "system_root": str(root),
        "current_case": _current_case_summary(cases, str(active_session.get("scenario_id", ""))),
        "current_session": active_session,
        "participants": participant_rows,
        "current_dm": current_dm,
        "current_characters": _current_characters(root, participant_rows),
        "runtime_status": active_session.get("status", "no_session"),
        "dm_url": "/dm",
        "player_url": "/player",
    }


def quick_session(root: Path = DEMO_ROOT) -> dict[str, Any]:
    participants = ParticipantRegistry(root)
    lobby = CharacterManager(root)
    cases = CaseManager(root)
    _ensure_participant(participants, "human_dm", "Demo DM", "v20_demo_dm")
    _ensure_participant(participants, "human_player", "Demo Player", "v20_demo_player")
    case = cases.create_case("V20 Demo Case", created_by="v20_demo_dm", public_intro="A ready-to-run integration session.")
    char = lobby.create_player_character(
        {
            "participant_id": "v20_demo_player",
            "name": "V20 Demo Investigator",
            "gender": "unknown",
            "age": 21,
            "identity": "investigator",
            "appearance": "travel coat",
            "family_background": "records office",
            "stats": dict(DEFAULT_STATS),
        },
        participant_id="v20_demo_player",
        created_by="v20_demo_player",
    )
    started = cases.start_case_session(case["case_id"], title="V20 Demo Session", participants=["v20_demo_dm"], actor="launcher")
    bound = lobby.bind_character_to_participant("v20_demo_player", char["character_id"], started["session"]["session_id"])
    return {"case": case, "session": started["session"], "character": char, "binding": bound}


def serve(root: Path, host: str, port: int, *, production: bool = False, supervise: bool = False) -> None:
    root = Path(root).resolve()
    if production: _validate_production(root, host)
    delays = (1, 5, 15) if supervise else ()
    attempt = 0
    while True:
        server = None
        try:
            mark_process_start(root, "production" if production else "manual")
            server = make_server(root, host, port)
            public_origin = str(AuthService(root).config().get("public_origin", "")) if production else f"http://{host}:{port}"
            print(f"Solo TRPG Lobby: {public_origin.rstrip('/')}/lobby")
            server.serve_forever()
            mark_clean_shutdown(root)
            return
        except KeyboardInterrupt:
            mark_clean_shutdown(root); return
        except Exception as exc:
            log_event(root, "server.crashed", "critical", attempt=attempt + 1,
                      error_type=exc.__class__.__name__, error=redact_text(exc), mode="production" if production else "manual")
            if attempt >= len(delays):
                if supervise:
                    if server is not None:
                        server.server_close(); server = None
                    safe_server = make_server(root, host, port, force_safe_mode=True)
                    log_event(root, "recovery.safe_mode_entered", "critical", reason="restart_limit_exceeded", mode="production")
                    try: safe_server.serve_forever()
                    finally: safe_server.server_close()
                    return
                raise
            delay = delays[attempt]; attempt += 1
            log_event(root, "server.restart_scheduled", "warning", attempt=attempt, delay_seconds=delay)
            time.sleep(delay)
        finally:
            if server is not None: server.server_close()


def _validate_production(root: Path, host: str) -> None:
    try: loopback = ipaddress.ip_address(host).is_loopback
    except ValueError: loopback = host.lower() == "localhost"
    if not loopback: raise SystemExit("production mode must bind the application to loopback")
    config = AuthService(root).config(); origin = urlparse(str(config.get("public_origin", "")).strip())
    if origin.scheme != "https" or not origin.hostname:
        raise SystemExit("production mode requires users/auth_config.json public_origin with an https URL")
    proxies = list(config.get("trusted_proxy_ips", []))
    if not proxies: raise SystemExit("production mode requires a loopback trusted_proxy_ips entry for Caddy")
    for value in proxies:
        network = ipaddress.ip_network(str(value), strict=False)
        if not network.network_address.is_loopback:
            raise SystemExit("production trusted_proxy_ips may contain loopback networks only")


def _current_case_summary(cases: CaseManager, case_id: str) -> dict[str, Any]:
    if not case_id:
        return {}
    try:
        case = cases.load_case(case_id, "dm_hidden")
        return {"case_id": case.get("case_id", ""), "title": case.get("title", ""), "status": case.get("status", "")}
    except Exception:
        return {"case_id": case_id, "status": "unknown"}


def _current_characters(root: Path, participants: list[dict[str, Any]]) -> list[dict[str, Any]]:
    repo = TRPGRepository(root)
    rows = []
    for participant in participants:
        for character_id in participant.get("controlled_character_ids", []):
            character = repo.load_character(str(character_id))
            if character:
                rows.append({"participant_id": participant.get("participant_id", ""), "character_id": character_id, "name": character.get("name", "")})
    return rows


def _ensure_participant(registry: ParticipantRegistry, participant_type: str, display_name: str, participant_id: str) -> None:
    try:
        registry.get(participant_id)
    except Exception:
        registry.create(participant_type, display_name, participant_id)


def main() -> None:
    parser = argparse.ArgumentParser(description="Solo TRPG unified launcher.")
    parser.add_argument("--root", default=str(SYSTEM_ROOT), help="TRPG_System root")
    sub = parser.add_subparsers(dest="command")
    serve_parser = sub.add_parser("serve", help="Start the web server")
    serve_parser.add_argument("--host", default="127.0.0.1")
    serve_parser.add_argument("--port", type=int, default=8765)
    serve_parser.add_argument("--production", action="store_true", help="Require loopback Caddy/HTTPS deployment settings")
    serve_parser.add_argument("--supervise", action="store_true", help="Restart unexpected crashes with bounded backoff")
    sub.add_parser("status", help="Print current platform status")
    quick_parser = sub.add_parser("quick-session", help="Create a small isolated demo case/session/character binding")
    quick_parser.add_argument("--target", default=str(DEMO_ROOT), help="demo TRPG_System data root")
    playtest_parser = sub.add_parser("playtest-init", help="Create a separate empty Playtest data environment")
    playtest_parser.add_argument("--target", default=str(PLAYTEST_ROOT), help="new or empty TRPG_System data root")
    participant_parser = sub.add_parser("participant-create", help="Register a Participant")
    participant_parser.add_argument("--type", required=True, choices=["human_player", "ai_player", "human_dm", "ai_dm", "observer"])
    participant_parser.add_argument("--display-name", required=True)
    participant_parser.add_argument("--id", default="")
    reset_parser = sub.add_parser("auth-reset", help="Reset an account password locally and revoke its sessions")
    reset_parser.add_argument("--username", required=True)
    sub.add_parser("backup-create", help="Create and verify a full data backup")
    sub.add_parser("backup-list", help="List backups and verification state")
    mirror_parser = sub.add_parser("backup-mirror", help="Copy a verified backup to TRPG_BACKUP_MIRROR_DIR")
    mirror_parser.add_argument("backup", nargs="?", default="")
    sub.add_parser("recovery-check", help="Validate all managed JSON and JSONL data")
    verify_parser = sub.add_parser("backup-verify", help="Verify one backup manifest and file hashes")
    verify_parser.add_argument("backup")
    restore_parser = sub.add_parser("backup-restore", help="Restore a verified backup")
    restore_parser.add_argument("backup")
    restore_parser.add_argument("target")
    restore_parser.add_argument("--in-place", action="store_true", help="Restore over a stopped TRPG_System after taking a pre-restore backup")
    sqlite_parser = sub.add_parser("sqlite-export", help="Build an idempotent WAL-enabled JSON migration database")
    sqlite_parser.add_argument("destination")
    env_ai_parser = sub.add_parser("ai-env-add", help="Add a server-owned AI connection backed by an environment variable")
    env_ai_parser.add_argument("--name", required=True); env_ai_parser.add_argument("--preset", required=True, choices=sorted(PRESETS))
    env_ai_parser.add_argument("--model", required=True); env_ai_parser.add_argument("--key-env", required=True)
    env_ai_parser.add_argument("--base-url", default="")
    sub.add_parser("credential-vault-check", help="Validate the active persistent credential backend without revealing secrets")
    sub.add_parser("urls", help="Print DM and Player URLs")
    args = parser.parse_args()
    root = Path(args.root)
    if args.command == "serve" or not args.command:
        serve(root, args.host if hasattr(args, "host") else "127.0.0.1", args.port if hasattr(args, "port") else 8765,
              production=bool(getattr(args, "production", False)), supervise=bool(getattr(args, "supervise", False)))
    elif args.command == "status":
        import json

        print(json.dumps(system_status(root), ensure_ascii=False, indent=2))
    elif args.command == "quick-session":
        import json

        print(json.dumps(quick_session(Path(args.target)), ensure_ascii=False, indent=2))
    elif args.command == "playtest-init":
        import json

        print(json.dumps(initialize_playtest_environment(Path(args.target)), ensure_ascii=False, indent=2))
    elif args.command == "participant-create":
        import json

        participant = ParticipantRegistry(root).create(args.type, args.display_name, args.id)
        print(json.dumps(participant, ensure_ascii=False, indent=2))
    elif args.command == "auth-reset":
        first = getpass.getpass("New password: ")
        second = getpass.getpass("Confirm password: ")
        if first != second:
            raise SystemExit("Passwords do not match.")
        AuthService(root).reset_password(args.username, first)
        print("Password reset; all existing login sessions were revoked.")
    elif args.command == "backup-create":
        import json
        print(json.dumps(create_backup(root, kind="manual", force=True), ensure_ascii=False, indent=2))
    elif args.command == "backup-list":
        import json
        print(json.dumps(list_backups(root), ensure_ascii=False, indent=2))
    elif args.command == "backup-mirror":
        import json
        backups = list_backups(root)
        selected = Path(args.backup) if args.backup else (Path(backups[0]["path"]) if backups else None)
        if selected is None: raise SystemExit("No full backup is available to mirror.")
        print(json.dumps(mirror_backup(root, selected), ensure_ascii=False, indent=2))
    elif args.command == "recovery-check":
        import json
        print(json.dumps(validate_storage(root), ensure_ascii=False, indent=2))
    elif args.command == "backup-verify":
        import json
        print(json.dumps(verify_backup(Path(args.backup)), ensure_ascii=False, indent=2))
    elif args.command == "backup-restore":
        import json
        print(json.dumps(restore_backup(Path(args.backup), Path(args.target), in_place=args.in_place), ensure_ascii=False, indent=2))
    elif args.command == "sqlite-export":
        import json
        print(json.dumps(export_sqlite(root, Path(args.destination)), ensure_ascii=False, indent=2))
    elif args.command == "ai-env-add":
        import json
        preset = PRESETS[args.preset]
        payload = {"name":args.name,"preset_id":args.preset,"model":args.model,
                   "transport":preset["transport"],"base_url":args.base_url or preset["base_url"]}
        print(json.dumps(ConnectionCatalog(root).create_environment(payload, args.key_env), ensure_ascii=False, indent=2))
    elif args.command == "credential-vault-check":
        import json
        print(json.dumps(credential_vault_status(root), ensure_ascii=False, indent=2))
    elif args.command == "urls":
        print("DM: http://127.0.0.1:8765/dm")
        print("Player: http://127.0.0.1:8765/player")


if __name__ == "__main__":
    main()
