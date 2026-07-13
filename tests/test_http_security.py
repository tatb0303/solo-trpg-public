"""CSRF, proxy, throttling, request-body, and DOCX archive security regression."""

from __future__ import annotations

import base64
import http.client
import json
import shutil
import sys
import tempfile
import threading
import zipfile
from io import BytesIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))

from TRPG_System.api.server import make_server
from TRPG_System.app.lobby import LobbyService
from TRPG_System.app.security import ArchiveLimitError, InMemorySecurityState, RateLimitError
from TRPG_System.app.storage import write_json


PASSWORD = "SafePass_123"


def check(value: bool, message: str) -> None:
    if not value: raise AssertionError(message)


def request(port: int, method: str, path: str, payload: dict | None = None, *, headers: dict[str, str] | None = None) -> tuple[int, dict, dict[str, str]]:
    raw = json.dumps(payload).encode() if payload is not None else None
    sent = dict(headers or {})
    if raw is not None: sent.setdefault("Content-Type", "application/json")
    if method not in {"GET", "HEAD"}: sent.setdefault("Origin", f"http://127.0.0.1:{port}")
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    connection.request(method, path, body=raw, headers=sent)
    response = connection.getresponse(); body = response.read(); response_headers = {k.lower(): v for k, v in response.getheaders()}; connection.close()
    return response.status, json.loads(body.decode()) if body else {}, response_headers


def no_length_request(port: int) -> tuple[int, dict]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    connection.putrequest("POST", "/api/auth/login")
    connection.putheader("Host", f"127.0.0.1:{port}")
    connection.putheader("Origin", f"http://127.0.0.1:{port}")
    connection.putheader("Content-Type", "application/json")
    connection.endheaders()
    response = connection.getresponse(); data = json.loads(response.read().decode()); connection.close()
    return response.status, data


def docx_payload(xml: bytes, extras: dict[str, bytes] | None = None, compression: int = zipfile.ZIP_STORED) -> dict[str, str]:
    output = BytesIO()
    with zipfile.ZipFile(output, "w", compression=compression) as archive:
        archive.writestr("word/document.xml", xml)
        for name, content in (extras or {}).items(): archive.writestr(name, content)
    return {"filename": "safe.docx", "content_base64": base64.b64encode(output.getvalue()).decode("ascii")}


def temp_root(name: str) -> tuple[tempfile.TemporaryDirectory, Path]:
    temp = tempfile.TemporaryDirectory(prefix=name)
    root = Path(temp.name) / "TRPG_System"
    shutil.copytree(ROOT / "TRPG_System", root, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "users.json", "auth_sessions.json", "backups"))
    return temp, root


def server_for(root: Path):
    server = make_server(root, "127.0.0.1", 0); thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    return server, thread, int(server.server_address[1])


def test_rate_state() -> None:
    now = [1000.0]; state = InMemorySecurityState(clock=lambda: now[0])
    for _ in range(4): state.record_login_failure("alice", "203.0.113.8")
    state.require_login_allowed("alice", "203.0.113.8")
    state.record_login_failure("alice", "203.0.113.8")
    try: state.require_login_allowed("alice", "203.0.113.8")
    except RateLimitError as exc: check(exc.retry_after == 30, "first login cooldown is not 30 seconds")
    else: raise AssertionError("fifth login failure did not block")
    now[0] += 31; state.record_login_failure("alice", "203.0.113.8")
    try: state.require_login_allowed("alice", "203.0.113.8")
    except RateLimitError as exc: check(exc.retry_after == 120, "second login cooldown is not 2 minutes")
    else: raise AssertionError("sixth login failure did not escalate")
    state.record_login_success("alice"); now[0] += 121
    state.require_login_allowed("alice", "198.51.100.2")
    state.check("bucket", 2, 60); state.check("bucket", 2, 60)
    try: state.check("bucket", 2, 60)
    except RateLimitError as exc: check(exc.retry_after == 60, "Retry-After is incorrect")
    else: raise AssertionError("sliding-window rate limit failed")
    state.refund("bucket")
    state.check("bucket", 2, 60)


def test_registration_limits() -> None:
    temp, root = temp_root("trpg_registration_limits_")
    config = {"schema_version":"trpg_auth_config_v2","registration_enabled":True,
              "limits":{"register_per_hour":1,"register_attempts_per_hour":3}}
    write_json(root / "users" / "auth_config.json", config)
    server, thread, port = server_for(root)
    try:
        status, _, _ = request(port, "POST", "/api/auth/register",
            {"username":"invalid_first","display_name":"","password":PASSWORD})
        check(status == 400, "invalid registration was not rejected")
        status, data, _ = request(port, "POST", "/api/auth/register",
            {"username":"valid_after_failure","display_name":"Valid","password":PASSWORD})
        check(status == 201 and data.get("csrf_token"), "failed registration consumed the success quota")
        status, body, headers = request(port, "POST", "/api/auth/register",
            {"username":"second_success","display_name":"Second","password":PASSWORD})
        check(status == 429 and body.get("error") == "rate_limited" and headers.get("retry-after"),
              "successful registration quota was not enforced")
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=5); temp.cleanup()


def test_http_boundaries() -> None:
    temp, root = temp_root("trpg_http_security_"); server, thread, port = server_for(root)
    try:
        status, data = no_length_request(port); check(status == 411 and data["error"] == "length_required", "missing Content-Length was accepted")
        status, data, _ = request(port, "POST", "/api/auth/login", None, headers={"Content-Type": "text/plain"})
        check(status == 415 and data["error"] == "unsupported_media_type", "wrong media type was accepted")
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10); connection.putrequest("POST", "/api/auth/login")
        connection.putheader("Host", f"127.0.0.1:{port}"); connection.putheader("Origin", f"http://127.0.0.1:{port}"); connection.putheader("Content-Type", "application/json"); connection.putheader("Content-Length", str(3 * 1024 * 1024)); connection.endheaders()
        response = connection.getresponse(); oversized = json.loads(response.read().decode()); connection.close()
        check(response.status == 413 and oversized["error"] == "payload_too_large", "oversized body was not rejected before reading")
        status, _, _ = request(port, "POST", "/api/auth/register", {"username":"crosssite","display_name":"Cross","password":PASSWORD}, headers={"Sec-Fetch-Site":"cross-site"})
        check(status == 403, "cross-site Fetch Metadata was accepted")
        status, _, _ = request(port, "POST", "/api/auth/register", {"username":"proxyfake","display_name":"Proxy","password":PASSWORD}, headers={"Origin":"https://game.example","X-Forwarded-Proto":"https","X-Forwarded-Host":"game.example"})
        check(status == 403, "untrusted forwarding headers changed the accepted Origin")
        for _ in range(5):
            status, body, _ = request(port, "POST", "/api/auth/login", {"username":"unknown_user","password":PASSWORD})
            check(status == 401 and body["message"] == "用户名或密码错误。", "login failure response leaked account state")
        status, body, headers = request(port, "POST", "/api/auth/login", {"username":"unknown_user","password":PASSWORD})
        check(status == 429 and body["error"] == "rate_limited" and headers.get("retry-after") == "30", "login cooldown did not return 429/Retry-After")
        nested: dict = {}; cursor = nested
        for _ in range(21): cursor["child"] = {}; cursor = cursor["child"]
        status, body, _ = request(port, "POST", "/api/auth/login", nested)
        check(status == 400 and "20" in body.get("message", ""), "deep JSON nesting was accepted")
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=5); temp.cleanup()


def test_trusted_proxy() -> None:
    temp, root = temp_root("trpg_proxy_security_")
    config = {"schema_version":"trpg_auth_config_v2","registration_enabled":True,"public_origin":"https://game.example","trusted_proxy_ips":["127.0.0.1/32"]}
    write_json(root / "users" / "auth_config.json", config)
    server, thread, port = server_for(root)
    try:
        status, data, headers = request(port, "POST", "/api/auth/register", {"username":"proxy_user","display_name":"Proxy User","password":PASSWORD}, headers={"Origin":"https://game.example","X-Forwarded-Proto":"https","X-Forwarded-Host":"game.example","X-Forwarded-For":"203.0.113.9"})
        check(status == 201 and data.get("csrf_token"), "trusted proxy request failed")
        check("Secure" in headers.get("set-cookie", ""), "trusted HTTPS proxy did not set Secure Cookie")
        check("max-age=31536000" in headers.get("strict-transport-security", "") and
              "default-src 'self'" in headers.get("content-security-policy", "") and headers.get("x-request-id"),
              "trusted HTTPS response omitted production security headers")
        cookie = headers["set-cookie"].split(";", 1)[0]
        forwarded = {"Origin":"https://game.example","X-Forwarded-Proto":"https","X-Forwarded-Host":"game.example","X-Forwarded-For":"203.0.113.9","Cookie":cookie,"Content-Type":"application/json"}
        status, body, _ = request(port, "PUT", "/api/ai/connections/missing", {}, headers=forwarded)
        check(status == 403 and body["error"] == "csrf_failed", "PUT without CSRF did not return csrf_failed")
        status, body, _ = request(port, "DELETE", "/api/ai/connections/missing", None, headers=forwarded)
        check(status == 403 and body["error"] == "csrf_failed", "DELETE without CSRF did not return csrf_failed")
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=5); temp.cleanup()


def test_global_ip_limit() -> None:
    temp, root = temp_root("trpg_global_limit_")
    config = {"schema_version":"trpg_auth_config_v2","registration_enabled":True,"limits":{"anonymous_per_minute":2}}
    write_json(root / "users" / "auth_config.json", config)
    server, thread, port = server_for(root)
    try:
        status, body, _ = request(port, "GET", "/api/auth/legacy-claim", headers={"X-Forwarded-For":"198.51.100.1"})
        check(status == 403 and body["error"] == "origin_denied", "untrusted proxy header was not rejected")
        for _ in range(2):
            status, _, _ = request(port, "GET", "/api/auth/legacy-claim")
            check(status == 200, "anonymous request was limited too early")
        status, body, headers = request(port, "GET", "/api/auth/legacy-claim")
        check(status == 429 and body["error"] == "rate_limited" and headers.get("retry-after"), "global direct-IP limit failed")
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=5); temp.cleanup()


def test_docx_limits() -> None:
    temp, root = temp_root("trpg_docx_security_")
    try:
        lobby = LobbyService(root); user = lobby.create_user("Upload Owner"); identity = lobby.create_identity(user["user_id"], "player")
        base = {"user_id":user["user_id"],"participant_id":identity["participant"]["participant_id"]}
        normal_xml = b'<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Safe</w:t></w:r></w:p></w:body></w:document>'
        result = lobby.import_character_resource({**base, **docx_payload(normal_xml)})
        check(result.get("id"), "normal DOCX was rejected")
        unsafe = docx_payload(normal_xml, {"../escape.txt": b"bad"})
        try: lobby.import_character_resource({**base, **unsafe})
        except ArchiveLimitError: pass
        else: raise AssertionError("ZIP path traversal was accepted")
        bomb = docx_payload(b"A" * (2 * 1024 * 1024), compression=zipfile.ZIP_DEFLATED)
        try: lobby.import_character_resource({**base, **bomb})
        except ArchiveLimitError: pass
        else: raise AssertionError("high-compression ZIP was accepted")
        entity_xml = b'<!DOCTYPE x [<!ENTITY e "boom">]><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>&e;</w:t></w:r></w:p></w:body></w:document>'
        try: lobby.import_character_resource({**base, **docx_payload(entity_xml)})
        except ValueError: pass
        else: raise AssertionError("XML entity declaration was accepted")
    finally: temp.cleanup()


def main() -> None:
    test_rate_state(); test_registration_limits(); test_http_boundaries(); test_trusted_proxy(); test_global_ip_limit(); test_docx_limits()
    print("PASS: CSRF/proxy, brute-force, rate-limit, request-body, and DOCX archive security")


if __name__ == "__main__": main()
