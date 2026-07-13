"""Loopback-only desktop operations, isolated from the public TRPG HTTP surface."""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import secrets
import threading
import time
from dataclasses import dataclass, field
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from TRPG_System.app.ai_connections import ConnectionCatalog, redact_sensitive_text
from TRPG_System.app.participants import ParticipantRegistry
from TRPG_System.app.storage import read_json
from TRPG_System.app.ops_log import identifier_tag, log_event, redact_text, safe_exception_details
from TRPG_System.app.recovery import read_ops_state, validate_storage
from TRPG_System.app.storage_backup import list_backups, restore_backup, verify_backup
from TRPG_System.api.server import SERVER_SERVICE_ID, project_fingerprint
from TRPG_System.runtime_paths import resource_path


WEB_ROOT = resource_path("TRPG_System/api/web")
TICKET_LIFETIME_SECONDS = 60
ADMIN_IDLE_SECONDS = 8 * 60 * 60


def make_bootstrap_ticket(secret: str, instance_id: str, *, now: int | None = None, nonce: str | None = None) -> str:
    timestamp = int(time.time()) if now is None else int(now)
    nonce = nonce or secrets.token_urlsafe(18)
    message = f"{instance_id}:{timestamp}:{nonce}".encode("utf-8")
    signature = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    raw = f"{timestamp}:{nonce}:{signature}".encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


@dataclass
class LocalAdminState:
    root: Path
    public_server: ThreadingHTTPServer
    launcher_secret: str
    instance_id: str
    project_id: str
    sessions: dict[str, dict[str, Any]] = field(default_factory=dict)
    used_nonces: dict[str, float] = field(default_factory=dict)
    lock: threading.RLock = field(default_factory=threading.RLock)
    admin_server: ThreadingHTTPServer | None = None
    shutting_down: bool = False
    restart_requested: bool = False

    def consume_ticket(self, ticket: str) -> bool:
        try:
            decoded = base64.urlsafe_b64decode(ticket + "=" * (-len(ticket) % 4))
            canonical = base64.urlsafe_b64encode(decoded).decode("ascii").rstrip("=")
            if not hmac.compare_digest(ticket, canonical):
                return False
            raw = decoded.decode("utf-8")
            stamp_text, nonce, supplied = raw.split(":", 2); stamp = int(stamp_text)
        except (ValueError, UnicodeDecodeError):
            return False
        now = int(time.time())
        if abs(now - stamp) > TICKET_LIFETIME_SECONDS: return False
        expected = hmac.new(self.launcher_secret.encode("utf-8"),
            f"{self.instance_id}:{stamp}:{nonce}".encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(supplied, expected): return False
        with self.lock:
            self.used_nonces = {key:value for key,value in self.used_nonces.items() if now - value <= TICKET_LIFETIME_SECONDS}
            if nonce in self.used_nonces: return False
            self.used_nonces[nonce] = float(now)
        return True

    def create_session(self) -> tuple[str, str]:
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        with self.lock:
            self.sessions[hashlib.sha256(token.encode()).hexdigest()] = {"csrf":csrf, "last_seen":time.monotonic()}
        return token, csrf

    def session(self, token: str) -> dict[str, Any] | None:
        digest = hashlib.sha256(token.encode()).hexdigest() if token else ""
        now = time.monotonic()
        with self.lock:
            self.sessions = {key:value for key,value in self.sessions.items() if now - float(value["last_seen"]) <= ADMIN_IDLE_SECONDS}
            session = self.sessions.get(digest)
            if session: session["last_seen"] = now
            return dict(session) if session else None

    def shutdown(self) -> None:
        with self.lock:
            if self.shutting_down: return
            self.shutting_down = True; self.sessions.clear()
        def stop() -> None:
            self.public_server.shutdown()
            if self.admin_server: self.admin_server.shutdown()
            runtime = self.root / "runtime" / "desktop_server.json"
            data = read_json(runtime, {}) if runtime.exists() else {}
            if data.get("instance_id") == self.instance_id:
                try: runtime.unlink(missing_ok=True)
                except OSError: pass
        threading.Thread(target=stop, name="trpg-local-admin-shutdown", daemon=True).start()

    def restart(self) -> None:
        self.restart_requested = True
        self.shutdown()


class LocalAdminHandler(BaseHTTPRequestHandler):
    state: LocalAdminState

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        try:
            self._require_direct_loopback()
            if path == "/api/local-admin/probe":
                self._json({"schema_version":"trpg_local_admin_probe_v1", "service_id":SERVER_SERVICE_ID,
                            "project_id":self.state.project_id, "instance_id":self.state.instance_id})
            elif path.startswith("/desktop-bootstrap/"):
                ticket = path.removeprefix("/desktop-bootstrap/")
                if not self.state.consume_ticket(ticket):
                    self._json({"error":"desktop_bootstrap_denied", "message":"本机桌面授权无效或已使用。"}, status=403); return
                token, _ = self.state.create_session()
                self.send_response(302); self.send_header("Location", "/local-admin")
                self.send_header("Set-Cookie", f"trpg_local_admin={token}; HttpOnly; SameSite=Strict; Path=/api/local-admin")
                self.send_header("Cache-Control", "no-store"); self.end_headers()
            elif path == "/local-admin": self._static("local_admin.html", "text/html; charset=utf-8")
            elif path == "/local-admin.js": self._static("local_admin.js", "application/javascript; charset=utf-8")
            elif path == "/local-admin.css": self._static("local_admin.css", "text/css; charset=utf-8")
            elif path == "/api/local-admin/session":
                session = self._require_session()
                self._json({"schema_version":"trpg_local_admin_session_v1", "csrf_token":session["csrf"],
                            "instance_id":self.state.instance_id, "public_url":"http://127.0.0.1:8765/lobby", "can_shutdown":True,
                            "recovery":validate_storage(self.state.root), "operations":read_ops_state(self.state.root)})
            elif path == "/api/local-admin/presets":
                self._require_session(); self._json({"presets":ConnectionCatalog(self.state.root).presets()})
            elif path == "/api/local-admin/connections":
                self._require_session(); self._json({"schema_version":"trpg_server_connections_v1",
                    "connections":ConnectionCatalog(self.state.root).list_server()})
            elif path == "/api/local-admin/recovery":
                self._require_session(); self._json({"recovery":validate_storage(self.state.root),
                    "operations":read_ops_state(self.state.root)})
            elif path == "/api/local-admin/backups":
                self._require_session(); self._json({"backups":[self._public_backup(item) for item in list_backups(self.state.root)]})
            else: self._not_found()
        except Exception as exc: self._error(exc)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            session = self._require_write(); payload = self._read_json()
            catalog = ConnectionCatalog(self.state.root)
            if path == "/api/local-admin/connections":
                env_name = str(payload.pop("env_name", "")); connection = catalog.create_environment(payload, env_name)
                log_event(self.state.root, "local_admin.ai_connection_created", connection_tag=identifier_tag(self.state.root, connection["connection_id"]))
                self._json({"connection":connection}, status=201)
            elif path.startswith("/api/local-admin/connections/") and path.endswith("/test"):
                connection_id = self._connection_id(path); catalog.get_server(connection_id)
                started = time.perf_counter(); result = catalog.provider(connection_id, allow_unverified=True).generate({
                    "runtime_role":"server_admin", "request_type":"connection_test", "instruction":"Return a short JSON object."})
                code = str(result.metadata.get("error_code", "")); http_status = int(result.metadata.get("http_status") or 0)
                connection = catalog.mark_server_test_result(connection_id, not code, http_status)
                log_event(self.state.root, "local_admin.ai_connection_tested", "warning" if code else "info",
                          connection_tag=identifier_tag(self.state.root, connection_id), http_status=http_status,
                          result="failed" if code else "success")
                response = {"connection":connection, "success":not code, "error_code":code, "http_status":http_status or None,
                            "retry_after":result.metadata.get("retry_after"), "elapsed_ms":round((time.perf_counter()-started)*1000),
                            "message":"连接测试成功。" if not code else "连接测试失败。"}
                self._json(response, status=429 if http_status == 429 else 200,
                           headers={"Retry-After":str(result.metadata.get("retry_after") or 1)} if http_status == 429 else None)
            elif path.startswith("/api/local-admin/connections/") and path.endswith("/suspend"):
                connection_id = self._connection_id(path); connection = catalog.suspend_server(connection_id)
                log_event(self.state.root, "local_admin.ai_connection_suspended", "warning",
                          connection_tag=identifier_tag(self.state.root, connection_id))
                self._json({"connection":connection, "suspended":True})
            elif path == "/api/local-admin/shutdown":
                accepted = not self.state.shutting_down
                self._json({"schema_version":"trpg_local_admin_shutdown_v1", "accepted":True, "already_stopping":not accepted})
                self.state.shutdown()
            elif path.startswith("/api/local-admin/backups/") and path.endswith("/verify"):
                backup = self._backup_path(self._backup_id(path)); result = verify_backup(backup)
                log_event(self.state.root, "local_admin.backup_verified", backup_id=backup.name, files=result["files"])
                self._json({"backup":self._public_backup(result)})
            elif path == "/api/local-admin/recovery/restore":
                if not getattr(self.state.public_server, "safe_mode", False):
                    raise PermissionError("Restore is allowed only while the public service is in safe mode.")
                backup = self._backup_path(str(payload.get("backup_id", "")))
                result = restore_backup(backup, self.state.root, in_place=True, allow_running_safe_mode=True)
                self.state.public_server.recovery_status = validate_storage(self.state.root)
                self._json({"restored":True, "backup":self._public_backup(result)})
            elif path == "/api/local-admin/recovery/restart":
                status = validate_storage(self.state.root)
                if status["status"] != "ok": raise PermissionError("Storage validation must pass before restart.")
                self._json({"accepted":True}); self.state.restart()
            else: self._not_found()
        except Exception as exc: self._error(exc)

    def do_PUT(self) -> None:
        path = urlparse(self.path).path
        try:
            self._require_write(); payload = self._read_json()
            if not path.startswith("/api/local-admin/connections/"): self._not_found(); return
            connection_id = self._connection_id(path)
            self._json({"connection":ConnectionCatalog(self.state.root).update_server(connection_id, payload)})
        except Exception as exc: self._error(exc)

    def do_DELETE(self) -> None:
        path = urlparse(self.path).path
        try:
            self._require_write()
            if not path.startswith("/api/local-admin/connections/"): self._not_found(); return
            connection_id = self._connection_id(path); catalog = ConnectionCatalog(self.state.root)
            catalog.delete_server(connection_id, [item.to_dict() for item in ParticipantRegistry(self.state.root).all()])
            log_event(self.state.root, "local_admin.ai_connection_deleted", "warning",
                      connection_tag=identifier_tag(self.state.root, connection_id))
            self._json({"deleted":True, "connection_id":connection_id})
        except Exception as exc: self._error(exc)

    def _require_direct_loopback(self) -> None:
        try:
            if not ipaddress.ip_address(str(self.client_address[0])).is_loopback: raise PermissionError("Local admin requires loopback.")
        except ValueError as exc: raise PermissionError("Local admin requires loopback.") from exc
        expected = f"127.0.0.1:{self.server.server_address[1]}"
        if self.headers.get("Host", "") != expected: raise PermissionError("Local admin Host is invalid.")
        if any(self.headers.get(name) for name in ("Forwarded","X-Forwarded-For","X-Forwarded-Host","X-Forwarded-Proto")):
            raise PermissionError("Proxy headers are forbidden on local admin.")

    def _require_session(self) -> dict[str, Any]:
        cookie = SimpleCookie()
        try: cookie.load(self.headers.get("Cookie", ""))
        except Exception: pass
        token = cookie.get("trpg_local_admin")
        session = self.state.session(token.value if token else "")
        if not session: raise PermissionError("Local admin capability is missing or expired.")
        return session

    def _require_write(self) -> dict[str, Any]:
        self._require_direct_loopback()
        if self.headers.get("Origin", "") != f"http://127.0.0.1:{self.server.server_address[1]}":
            raise PermissionError("Local admin Origin is invalid.")
        if self.headers.get("Sec-Fetch-Site", "").lower() not in {"", "same-origin"}:
            raise PermissionError("Cross-site local admin request denied.")
        session = self._require_session()
        if not secrets.compare_digest(str(session["csrf"]), self.headers.get("X-Local-Admin-CSRF", "")):
            raise PermissionError("Local admin CSRF validation failed.")
        return session

    def _read_json(self) -> dict[str, Any]:
        if self.headers.get("Content-Type", "").split(";",1)[0].strip().lower() != "application/json":
            raise ValueError("Local admin requests require application/json.")
        raw = self.headers.get("Content-Length")
        if raw is None: raise ValueError("Content-Length is required.")
        length = int(raw)
        if length < 0 or length > 128 * 1024: raise ValueError("Local admin request body is too large.")
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(payload, dict): raise ValueError("JSON body must be an object.")
        return payload

    @staticmethod
    def _connection_id(path: str) -> str:
        parts = [part for part in path.split("/") if part]
        if len(parts) < 4: raise ValueError("Connection ID is required.")
        return parts[3]

    @staticmethod
    def _backup_id(path: str) -> str:
        parts = [part for part in path.split("/") if part]
        if len(parts) != 5: raise ValueError("Backup ID is required.")
        return parts[3]

    def _backup_path(self, backup_id: str) -> Path:
        if not backup_id or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_." for char in backup_id):
            raise ValueError("Invalid backup ID.")
        root = (self.state.root / "backups").resolve(); path = (root / backup_id).resolve()
        if path.parent != root or not path.is_dir() or path.name.startswith(".") or path.name == "prewrite":
            raise ValueError("Backup not found.")
        return path

    @staticmethod
    def _public_backup(item: dict[str, Any]) -> dict[str, Any]:
        path = Path(str(item.get("path", "")))
        return {"backup_id":path.name, "valid":bool(item.get("valid")), "kind":item.get("kind", ""),
                "created_at":item.get("created_at", ""), "files":int(item.get("files", 0)),
                **({"error_type":"backup_invalid"} if not item.get("valid") else {})}

    def _static(self, name: str, content_type: str) -> None:
        body = (WEB_ROOT / name).read_bytes(); self.send_response(200)
        self.send_header("Content-Type", content_type); self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store"); self._security_headers(); self.end_headers(); self.wfile.write(body)

    def _json(self, payload: dict[str, Any], status: int = 200, headers: dict[str,str] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8"); self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8"); self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._security_headers()
        for key,value in (headers or {}).items(): self.send_header(key, value)
        self.end_headers(); self.wfile.write(body)

    def _not_found(self) -> None: self._json({"error":"not_found"}, status=404)
    def _error(self, exc: Exception) -> None:
        expected = isinstance(exc, (PermissionError, ValueError, json.JSONDecodeError))
        status = 403 if isinstance(exc, PermissionError) else 404 if isinstance(exc, ValueError) and "not found" in str(exc).lower() else 400 if expected else 500
        log_event(self.state.root, "local_admin.request_failed", "warning" if expected else "error",
                  method=self.command, route=urlparse(self.path).path, status=status, error_type=exc.__class__.__name__,
                  error=redact_text(exc), details=safe_exception_details(exc))
        self._json({"error":exc.__class__.__name__ if expected else "internal_error",
                    "message":redact_sensitive_text(exc) if expected else "The local operation failed."}, status=status)
    def _security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff"); self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
    def log_message(self, format: str, *args: Any) -> None: return


def make_local_admin_server(root: Path, public_server: ThreadingHTTPServer, port: int, launcher_secret: str,
                            instance_id: str, project_id: str = "") -> ThreadingHTTPServer:
    state = LocalAdminState(root, public_server, launcher_secret, instance_id, project_id or project_fingerprint(root))
    class BoundLocalAdminHandler(LocalAdminHandler): pass
    BoundLocalAdminHandler.state = state
    server = ThreadingHTTPServer(("127.0.0.1", port), BoundLocalAdminHandler); server.daemon_threads = True
    state.admin_server = server; server.local_admin_state = state
    return server
