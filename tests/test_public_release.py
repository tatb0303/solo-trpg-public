"""Clean public-release bootstrap regression using temporary data only."""

from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from launcher import initialize_playtest_environment
from TRPG_System.api.server import make_server
from TRPG_System.app.auth import AuthService
from TRPG_System.app.lobby import LobbyService


SAMPLE_CASE = PROJECT_ROOT / "TRPG_System" / "cases" / "case_packages" / "sample_museum_case.json"
STATS = {"STR": 2, "DEX": 2, "OBS": 2, "IDEA": 2, "WILL": 2, "SOC": 3, "TALENT": 3}


def check(value: bool, message: str) -> None:
    if not value:
        raise AssertionError(message)


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="trpg_public_release_") as temp_name:
        root = Path(temp_name) / "TRPG_System"
        initialized = initialize_playtest_environment(root)
        check(initialized["status"] == "ready", "clean data initialization failed")

        server = make_server(root, "127.0.0.1", 0)
        try:
            check(int(server.server_address[1]) > 0 and not getattr(server, "safe_mode", False), "clean server startup failed")
        finally:
            server.server_close()
            time.sleep(0.1)

        auth = AuthService(root)
        registered = auth.register("public_test", "Public Test User", "Safe123")
        logged_in, token, csrf = auth.login("public_test", "Safe123")
        check(logged_in["user_id"] == registered["user_id"] and token and csrf, "register/login flow failed")

        lobby = LobbyService(root)
        player = lobby.create_identity(registered["user_id"], "player")
        dm = lobby.create_identity(registered["user_id"], "dm")
        character = lobby.create_character(
            {
                "user_id": registered["user_id"],
                "participant_id": player["participant"]["participant_id"],
                "character": {
                    "name": "Public Release Investigator",
                    "gender": "unknown",
                    "age": 24,
                    "identity": "investigator",
                    "appearance": "plain coat",
                    "family_background": "",
                    "stats": STATS,
                },
            }
        )
        package = json.loads(SAMPLE_CASE.read_text(encoding="utf-8"))
        imported_case = lobby.import_case(
            {
                "user_id": registered["user_id"],
                "participant_id": dm["participant"]["participant_id"],
                "case_package": package,
            }
        )
        player_view = lobby.player_view(registered["user_id"])
        available_ids = {str(item.get("id", "")) for item in player_view.get("characters", [])}
        check(character.get("character_id") in available_ids, "clean character creation failed")
        check(imported_case.get("title") == package.get("title"), "official sample Case import failed")

    print("PASS: clean public release starts, registers, logs in, creates identities/character, and imports sample Case")


if __name__ == "__main__":
    main()
