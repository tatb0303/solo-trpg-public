"""Public/business and loopback/operations listeners must be capability-isolated."""
from __future__ import annotations

import http.client
import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))

import TRPG_System.app.ai_connections as connection_module
from launcher import initialize_playtest_environment
from TRPG_System.api.local_admin import make_bootstrap_ticket, make_local_admin_server
from TRPG_System.api.server import make_server, project_fingerprint
from TRPG_System.app.ai_connections import ConnectionCatalog, MemorySecretStore
from TRPG_System.app.participants import ParticipantRegistry
from TRPG_System.app.storage_backup import create_backup


ENV_NAME = "TRPG_LOCAL_ADMIN_TEST_KEY"
ENV_SECRET = "server-environment-secret-never-persist"


def check(value: object, message: str) -> None:
    if not value: raise AssertionError(message)


class ProviderHandler(BaseHTTPRequestHandler):
    status = 200
    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        raw = json.dumps({"choices":[{"message":{"content":"ok"}}]}).encode()
        self.send_response(self.status); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)
    def log_message(self, *args): return


def call(port: int, method: str, path: str, payload: dict | None = None, *, cookie: str = "",
         csrf: str = "", origin: str | None = None, extra: dict[str,str] | None = None) -> tuple[int, dict, dict[str,str]]:
    headers = dict(extra or {})
    if payload is not None:
        raw = json.dumps(payload).encode(); headers.update({"Content-Type":"application/json", "Content-Length":str(len(raw))})
    else: raw = None
    if cookie: headers["Cookie"] = cookie
    if csrf: headers["X-Local-Admin-CSRF"] = csrf
    if origin is not None: headers["Origin"] = origin
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    connection.request(method, path, body=raw, headers=headers); response = connection.getresponse()
    response_headers = {key:value for key,value in response.getheaders()}; body = response.read(); connection.close()
    try: data = json.loads(body or b"{}")
    except json.JSONDecodeError: data = {}
    return response.status, data, response_headers


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="trpg_local_admin_") as temp:
        root = Path(temp) / "TRPG_System"; initialize_playtest_environment(root)
        secrets_store = MemorySecretStore(); original_store = connection_module.WindowsCredentialStore
        connection_module.WindowsCredentialStore = lambda: secrets_store; os.environ[ENV_NAME] = ENV_SECRET
        provider = ThreadingHTTPServer(("127.0.0.1", 0), ProviderHandler)
        provider_thread = threading.Thread(target=provider.serve_forever, daemon=True); provider_thread.start()
        public = make_server(root, "127.0.0.1", 0); public_port = int(public.server_address[1])
        launcher_secret, instance_id = "launcher-secret-for-test", "instance-local-admin-test"
        admin = make_local_admin_server(root, public, 0, launcher_secret, instance_id, project_fingerprint(root)); admin_port = int(admin.server_address[1])
        public_thread = threading.Thread(target=public.serve_forever, daemon=True); admin_thread = threading.Thread(target=admin.serve_forever, daemon=True)
        public_thread.start(); admin_thread.start()
        try:
            status, health, _ = call(public_port, "GET", "/api/server/status")
            check(status == 200 and health == {"schema_version":"trpg_public_health_v1", "status":"ok"}, "public health leaked desktop state")
            for method, path in (("GET","/local-admin"),("GET","/desktop-bootstrap/nope"),("GET","/api/local-admin/session"),("POST","/api/server/shutdown")):
                code, _, _ = call(public_port, method, path, {} if method == "POST" else None)
                check(code == 404, f"public listener exposed local route: {path}")
            for path in ("/lobby", "/api/auth/me", "/api/ai/connections"):
                code, _, _ = call(admin_port, "GET", path)
                check(code == 404, f"local listener exposed business route: {path}")
            code, _, _ = call(admin_port, "GET", "/api/local-admin/probe", extra={"X-Forwarded-For":"127.0.0.1"})
            check(code == 403, "proxy headers reached local operations")

            expired = make_bootstrap_ticket(launcher_secret, instance_id, now=int(time.time()) - 61)
            check(call(admin_port, "GET", f"/desktop-bootstrap/{expired}")[0] == 403, "expired bootstrap ticket accepted")
            wrong = make_bootstrap_ticket(launcher_secret, "wrong-instance")
            check(call(admin_port, "GET", f"/desktop-bootstrap/{wrong}")[0] == 403, "wrong-instance ticket accepted")
            ticket = make_bootstrap_ticket(launcher_secret, instance_id)
            replacement = "x" if ticket[-1] != "x" else "y"
            check(call(admin_port, "GET", f"/desktop-bootstrap/{ticket[:-1]}{replacement}")[0] == 403, "tampered bootstrap ticket accepted")
            code, _, headers = call(admin_port, "GET", f"/desktop-bootstrap/{ticket}")
            check(code == 302 and "trpg_local_admin=" in headers.get("Set-Cookie", ""), "valid bootstrap did not issue capability")
            cookie = headers["Set-Cookie"].split(";",1)[0]
            check(call(admin_port, "GET", f"/desktop-bootstrap/{ticket}")[0] == 403, "bootstrap ticket replay succeeded")
            check(call(admin_port, "GET", "/api/local-admin/session", cookie="trpg_session=fake-login")[0] == 403, "login cookie became local capability")
            code, session, _ = call(admin_port, "GET", "/api/local-admin/session", cookie=cookie)
            check(code == 200 and session.get("csrf_token"), "local capability session failed"); csrf = session["csrf_token"]
            check(session.get("recovery", {}).get("status") == "ok", "local session omitted recovery status")
            recovery_backup = create_backup(root, kind="admin-test", force=True)
            code, backups, _ = call(admin_port, "GET", "/api/local-admin/backups", cookie=cookie)
            check(code == 200 and any(item["backup_id"] == Path(recovery_backup["path"]).name for item in backups["backups"]), "local backup catalog missing")
            backup_id = Path(recovery_backup["path"]).name
            check(call(admin_port, "POST", f"/api/local-admin/backups/{backup_id}/verify", {}, cookie=cookie, csrf=csrf, origin=f"http://127.0.0.1:{admin_port}")[0] == 200, "local backup verification failed")
            check(call(admin_port, "POST", "/api/local-admin/recovery/restore", {"backup_id":backup_id}, cookie=cookie, csrf=csrf, origin=f"http://127.0.0.1:{admin_port}")[0] == 403, "normal-mode local restore was allowed")
            check(call(public_port, "GET", "/api/auth/me", cookie=cookie)[0] == 401, "local capability became a business login")
            origin = f"http://127.0.0.1:{admin_port}"
            check(call(admin_port, "POST", "/api/local-admin/connections", {}, cookie=cookie, origin=origin)[0] == 403, "local write without CSRF succeeded")
            check(call(admin_port, "POST", "/api/local-admin/connections", {}, cookie=cookie, csrf=csrf, origin="https://public.example")[0] == 403, "public Origin reached local write")

            catalog = ConnectionCatalog(root)
            private = catalog.create({"name":"private", "preset_id":"ollama", "model":"private-model"}, "user-private")
            code, listed, _ = call(admin_port, "GET", "/api/local-admin/connections", cookie=cookie)
            check(code == 200 and listed["connections"] == [], "local operator saw private BYOK metadata")
            code, _, _ = call(admin_port, "PUT", f"/api/local-admin/connections/{private['connection_id']}", {"name":"probe"}, cookie=cookie, csrf=csrf, origin=origin)
            check(code == 404, "known private connection ID was exposed to local operator")

            payload = {"name":"server-env", "preset_id":"custom", "model":"test-model", "env_name":ENV_NAME,
                       "transport":"openai_chat_completions", "base_url":f"http://127.0.0.1:{provider.server_address[1]}/v1"}
            code, created, _ = call(admin_port, "POST", "/api/local-admin/connections", payload, cookie=cookie, csrf=csrf, origin=origin)
            check(code == 201, "local environment connection creation failed"); server_id = created["connection"]["connection_id"]
            check(ENV_SECRET not in json.dumps(created) and created["connection"]["env_name"] == ENV_NAME, "environment value leaked or reference missing")
            try: catalog.get(server_id, "user-private", allow_legacy=False); raise AssertionError("public account resolved server connection")
            except PermissionError: pass
            code, tested, _ = call(admin_port, "POST", f"/api/local-admin/connections/{server_id}/test", {}, cookie=cookie, csrf=csrf, origin=origin)
            check(code == 200 and tested["success"] and tested["connection"]["verified"], "successful test did not activate server connection")
            code, suspended, _ = call(admin_port, "POST", f"/api/local-admin/connections/{server_id}/suspend", {}, cookie=cookie, csrf=csrf, origin=origin)
            check(code == 200 and suspended["connection"]["suspended"], "manual suspension failed")
            ProviderHandler.status = 401
            code, invalid, _ = call(admin_port, "POST", f"/api/local-admin/connections/{server_id}/test", {}, cookie=cookie, csrf=csrf, origin=origin)
            check(code == 200 and invalid["connection"]["credential_status"] == "invalid", "401 did not invalidate server connection")

            ParticipantRegistry(root).create("ai_player", "bound-server-ai", metadata={"provider_profile_id":server_id})
            code, _, _ = call(admin_port, "DELETE", f"/api/local-admin/connections/{server_id}", {}, cookie=cookie, csrf=csrf, origin=origin)
            check(code == 400, "bound server connection was deleted")
            disk = b"".join(path.read_bytes() for path in root.rglob("*") if path.is_file())
            check(ENV_SECRET.encode() not in disk, "environment value entered persisted data")

            public_html = (ROOT/"TRPG_System"/"api"/"web"/"lobby.html").read_text(encoding="utf-8")
            admin_html = (ROOT/"TRPG_System"/"api"/"web"/"local_admin.html").read_text(encoding="utf-8")
            check("shutdownServer" not in public_html and "serverModeBadge" not in public_html, "public Lobby retained operations DOM")
            check("API Key" not in admin_html and 'type="password"' not in admin_html, "local admin page accepts a raw Key")

            code, shutdown, _ = call(admin_port, "POST", "/api/local-admin/shutdown", {}, cookie=cookie, csrf=csrf, origin=origin)
            check(code == 200 and shutdown["accepted"], "dual-listener shutdown was rejected")
            public_thread.join(timeout=5); admin_thread.join(timeout=5)
            check(not public_thread.is_alive() and not admin_thread.is_alive(), "shutdown did not stop both listeners")
        finally:
            public.shutdown(); admin.shutdown(); public.server_close(); admin.server_close()
            provider.shutdown(); provider.server_close(); provider_thread.join(timeout=5)
            connection_module.WindowsCredentialStore = original_store; os.environ.pop(ENV_NAME, None); ProviderHandler.status = 200
    print("PASS: public business and loopback operations listeners are capability-isolated")


if __name__ == "__main__": main()
