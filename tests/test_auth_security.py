"""Authentication, password hashing, server Session, CSRF, and ownership regression."""

from __future__ import annotations

import http.client
import json
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))

from TRPG_System.api.server import make_server
from TRPG_System.app.auth import AuthService
from TRPG_System.app.lobby import LobbyService
from TRPG_System.app.storage import read_json, write_json


PASSWORD = "SafePass_123"


def check(value: bool, message: str) -> None:
    if not value: raise AssertionError(message)


def call(port: int, method: str, path: str, payload: dict | None = None, *, cookie: str = "", csrf: str = "", origin: str | None = None) -> tuple[int, dict, dict[str, str]]:
    raw = json.dumps(payload or {}).encode() if payload is not None else None
    headers: dict[str, str] = {}
    if raw is not None: headers["Content-Type"] = "application/json"
    if cookie: headers["Cookie"] = cookie
    if csrf: headers["X-CSRF-Token"] = csrf
    if method not in {"GET", "HEAD"}: headers["Origin"] = origin or f"http://127.0.0.1:{port}"
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    connection.request(method, path, body=raw, headers=headers)
    response = connection.getresponse(); body = response.read(); response_headers = {k.lower(): v for k, v in response.getheaders()}; connection.close()
    return response.status, json.loads(body.decode()) if body else {}, response_headers


def register(port: int, username: str, display_name: str) -> tuple[dict, str, str, str]:
    status, data, headers = call(port, "POST", "/api/auth/register", {"username": username, "display_name": display_name, "password": PASSWORD})
    check(status == 201, f"registration failed: {data}")
    full_cookie = headers.get("set-cookie", ""); cookie = full_cookie.split(";", 1)[0]
    check("HttpOnly" in full_cookie and "SameSite=Lax" in full_cookie and "Path=/" in full_cookie, "auth Cookie flags missing")
    return data["user"], cookie, data["csrf_token"], full_cookie


def activate(port: int, cookie: str, csrf: str, identity_id: str) -> dict:
    status, data, _ = call(port, "POST", "/api/auth/active-identity", {"identity_id": identity_id}, cookie=cookie, csrf=csrf)
    check(status == 200, f"active identity selection failed: {data}")
    return data


def main() -> None:
    for accepted in ("123456", "123456789012"):
        AuthService.validate_password(accepted)
    for rejected in ("12345", "1234567890123"):
        try:
            AuthService.validate_password(rejected)
        except ValueError:
            pass
        else:
            raise AssertionError(f"invalid password length accepted: {len(rejected)}")

    with tempfile.TemporaryDirectory(prefix="trpg_auth_") as name:
        root = Path(name) / "TRPG_System"
        shutil.copytree(ROOT / "TRPG_System", root, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "users.json", "auth_sessions.json", "backups"))
        legacy = LobbyService(root).create_user("Legacy Keeper")
        server = make_server(root, "127.0.0.1", 0); port = int(server.server_address[1]); thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            status, _, _ = call(port, "GET", "/api/participants")
            check(status == 401, "unauthenticated business API was accepted")
            connection = http.client.HTTPConnection("127.0.0.1", port); connection.request("GET", "/player"); redirect = connection.getresponse(); redirect.read(); connection.close()
            check(redirect.status == 302 and redirect.getheader("Location") == "/lobby", "unauthenticated Player page did not redirect to login")
            status, legacy_data, _ = call(port, "GET", "/api/auth/legacy-claim")
            check(status == 200 and legacy_data["users"][0].get("claim_token") and "user_id" not in legacy_data["users"][0], "legacy claim list exposed user_id")
            legacy_claim_token = legacy_data["users"][0]["claim_token"]

            alice, alice_cookie, alice_csrf, _ = register(port, "Alice_One", "Alice")
            check(call(port, "POST", "/api/auth/register", {"username": "Ａlice_One", "display_name": "Duplicate", "password": PASSWORD})[0] == 400, "NFKC/casefold duplicate username was accepted")
            check(call(port, "POST", "/api/auth/login", {"username": "Alice_One", "password": "wrong password value"})[0] == 401, "wrong password was accepted")
            status, me, _ = call(port, "GET", "/api/auth/me", cookie=alice_cookie)
            check(status == 200 and me["user"]["user_id"] == alice["user_id"], "authenticated /me failed")
            status, _, _ = call(port, "POST", "/api/lobby/identity", {"role": "player"}, cookie=alice_cookie)
            check(status == 403, "mutation without CSRF succeeded")
            status, _, _ = call(port, "POST", "/api/lobby/identity", {"user_id": "forged", "role": "player"}, cookie=alice_cookie, csrf=alice_csrf)
            check(status == 403, "forged user_id was silently accepted")
            status, identity, _ = call(port, "POST", "/api/lobby/identity", {"role": "player"}, cookie=alice_cookie, csrf=alice_csrf)
            check(status == 200 and identity["user"]["user_id"] == alice["user_id"], "server did not derive user from Cookie")
            alice_player = identity["participant"]["participant_id"]
            check(call(port, "GET", "/api/context", cookie=alice_cookie)[0] == 409, "business API worked before active identity selection")
            active = activate(port, alice_cookie, alice_csrf, identity["identity"]["identity_id"])
            check(active["active_participant"]["participant_id"] == alice_player, "active Participant was not derived by server")
            status, _, matching_headers = call(port, "GET", f"/api/context?participant_id={alice_player}", cookie=alice_cookie)
            check(status == 200 and matching_headers.get("deprecation") == "true", "matching legacy actor field lacked deprecation response")
            status, alice_dm_identity, _ = call(port, "POST", "/api/lobby/identity", {"role": "dm"}, cookie=alice_cookie, csrf=alice_csrf)
            check(status == 200, "same-account DM identity creation failed")
            activate(port, alice_cookie, alice_csrf, alice_dm_identity["identity"]["identity_id"])
            check(call(port, "GET", "/api/lobby/player", cookie=alice_cookie)[0] == 403, "DM active identity opened Player lobby")
            check(call(port, "GET", "/api/lobby/dm", cookie=alice_cookie)[0] == 200, "DM active identity could not open DM lobby")
            activate(port, alice_cookie, alice_csrf, identity["identity"]["identity_id"])

            bob, bob_cookie, bob_csrf, _ = register(port, "bob-two", "Bob")
            status, bob_identity, _ = call(port, "POST", "/api/lobby/identity", {"role": "player"}, cookie=bob_cookie, csrf=bob_csrf)
            check(status == 200, "Bob identity creation failed")
            activate(port, bob_cookie, bob_csrf, bob_identity["identity"]["identity_id"])
            status, forged, _ = call(port, "GET", f"/api/context?participant_id={alice_player}", cookie=bob_cookie)
            check(status == 403 and forged.get("error") == "actor_mismatch", "another account used Alice Participant")
            status, forged_post, _ = call(port, "POST", "/api/actions", {"participant_id": alice_player}, cookie=bob_cookie, csrf=bob_csrf)
            check(status == 403 and forged_post.get("error") == "actor_mismatch", "forged POST Participant was accepted")
            check(call(port, "POST", "/api/auth/active-identity", {"identity_id": alice_player}, cookie=bob_cookie, csrf=bob_csrf)[0] == 403,
                  "non-owned or managed Participant was selectable as login identity")
            status, _, _ = call(port, "POST", "/api/auth/logout", {}, cookie=bob_cookie, csrf="wrong")
            check(status == 403, "wrong CSRF token succeeded")
            status, _, _ = call(port, "POST", "/api/auth/logout", {}, cookie=bob_cookie, csrf=bob_csrf, origin="http://evil.invalid")
            check(status == 403, "cross-origin mutation succeeded")

            status, login2, headers2 = call(port, "POST", "/api/auth/login", {"username": "Alice_One", "password": PASSWORD})
            check(status == 200, "second-device login failed"); alice_cookie2 = headers2["set-cookie"].split(";", 1)[0]
            status, _, _ = call(port, "POST", "/api/auth/logout", {}, cookie=alice_cookie, csrf=alice_csrf)
            check(status == 200 and call(port, "GET", "/api/auth/me", cookie=alice_cookie)[0] == 401, "current-device logout failed")
            check(call(port, "GET", "/api/auth/me", cookie=alice_cookie2)[0] == 200, "logout revoked another device")
            status, _, _ = call(port, "POST", "/api/auth/logout-all", {}, cookie=alice_cookie2, csrf=login2["csrf_token"])
            check(status == 200 and call(port, "GET", "/api/auth/me", cookie=alice_cookie2)[0] == 401, "logout-all failed")

            status, expiring, expiring_headers = call(port, "POST", "/api/auth/login", {"username": "Alice_One", "password": PASSWORD})
            expiring_cookie = expiring_headers["set-cookie"].split(";", 1)[0]
            session_data = read_json(root / "users" / "auth_sessions.json", {"sessions": []})
            session_data["sessions"][-1]["expires_at"] = time.time() - 1; write_json(root / "users" / "auth_sessions.json", session_data)
            check(call(port, "GET", "/api/auth/me", cookie=expiring_cookie)[0] == 401, "expired Session Cookie was accepted")

            status, claimed, _ = call(port, "POST", "/api/auth/legacy-claim", {"claim_token": legacy_claim_token, "username": "legacy_keeper", "password": PASSWORD})
            check(status == 200 and claimed["user"]["user_id"] == legacy["user_id"], "legacy claim changed user identity")
            check(call(port, "POST", "/api/auth/legacy-claim", {"claim_token": legacy_claim_token, "username": "legacy_again", "password": PASSWORD})[0] == 403,
                  "legacy claim token was reusable")
            check(call(port, "GET", "/api/auth/legacy-claim")[1]["enabled"] is False, "legacy claim endpoint stayed enabled")

            users_text = (root / "users" / "users.json").read_text(encoding="utf-8")
            sessions_text = (root / "users" / "auth_sessions.json").read_text(encoding="utf-8")
            check(PASSWORD not in users_text + sessions_text and "trpg_session=" not in sessions_text, "plaintext password or Cookie persisted")
            hashes = [u.get("password_hash", {}) for u in read_json(root / "users" / "users.json", {})["users"]]
            check(len({item.get("salt") for item in hashes}) == len(hashes), "password salts were reused")
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=5)
    print("PASS: account login, scrypt, Session Cookie, CSRF, ownership, logout, and legacy claim")


if __name__ == "__main__": main()
