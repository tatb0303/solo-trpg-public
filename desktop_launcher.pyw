"""No-console Windows launcher for the Solo TRPG Lobby."""
from __future__ import annotations

import ctypes
import json
import os
import secrets
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import webbrowser
from pathlib import Path

from TRPG_System.api.server import SERVER_SERVICE_ID, make_server, project_fingerprint
from TRPG_System.api.local_admin import make_bootstrap_ticket, make_local_admin_server
from TRPG_System.app.storage import now_text, read_json, write_json
from TRPG_System.app.ops_log import log_event, redact_text
from TRPG_System.app.recovery import mark_clean_shutdown, mark_process_start
from TRPG_System.runtime_paths import data_root, initialize_data_root

def environment_port(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    value = int(raw)
    if not 1 <= value <= 65535:
        raise ValueError(f"{name} must be a valid TCP port")
    return value


PROJECT_ROOT = Path(__file__).resolve().parent
SYSTEM_ROOT = data_root()
RUNTIME_FILE = SYSTEM_ROOT / "runtime" / "desktop_server.json"
HOST = "127.0.0.1"
PORT = environment_port("SOLO_TRPG_PUBLIC_PORT", 8765)
ADMIN_PORT = environment_port("SOLO_TRPG_ADMIN_PORT", 8766)
BASE_URL = f"http://{HOST}:{PORT}"
ADMIN_BASE_URL = f"http://{HOST}:{ADMIN_PORT}"


def message(title: str, text: str, error: bool = False) -> None:
    if os.environ.get("SOLO_TRPG_NO_BROWSER", "").strip() == "1":
        write_self_test_report(f"{title}: {text}\n")
        return
    ctypes.windll.user32.MessageBoxW(None, text, title, 0x10 if error else 0x40)


def write_self_test_report(text: str) -> None:
    report = Path(tempfile.gettempdir()) / "SoloTRPG-self-test.log"
    report.write_text(text, encoding="utf-8")


def open_browser(url: str) -> None:
    if os.environ.get("SOLO_TRPG_NO_BROWSER", "").strip() != "1":
        webbrowser.open(url, new=2)


def fetch_status(timeout: float = 1.5) -> dict:
    with urllib.request.urlopen(f"{BASE_URL}/api/server/status", timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def fetch_admin_probe(timeout: float = 1.5) -> dict:
    with urllib.request.urlopen(f"{ADMIN_BASE_URL}/api/local-admin/probe", timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def port_is_open(port: int = PORT) -> bool:
    try:
        with socket.create_connection((HOST, port), timeout=0.5):
            return True
    except OSError:
        return False


def bootstrap_url(ticket: str) -> str:
    return f"{ADMIN_BASE_URL}/desktop-bootstrap/{ticket}"


def classify_status(status: dict) -> str:
    if status.get("service_id") != SERVER_SERVICE_ID or status.get("project_id") != project_fingerprint(SYSTEM_ROOT):
        return "foreign"
    return "desktop" if status.get("instance_id") else "manual"


def open_existing(status: dict) -> bool:
    classification = classify_status(status)
    if classification == "foreign":
        message("TRPG 无法启动", "端口 8765 已被其他服务或另一个 TRPG 项目占用。", True)
        return False
    if classification == "desktop":
        metadata = read_json(RUNTIME_FILE, {})
        launcher_secret = str(metadata.get("launcher_secret", ""))
        if launcher_secret and metadata.get("instance_id") == status.get("instance_id"):
            ticket = make_bootstrap_ticket(launcher_secret, str(status.get("instance_id", "")))
            open_browser(bootstrap_url(ticket))
            return True
    open_browser(f"{BASE_URL}/lobby")
    return True


def remove_own_runtime(instance_id: str) -> None:
    current = read_json(RUNTIME_FILE, {})
    if current.get("instance_id") == instance_id:
        try:
            RUNTIME_FILE.unlink(missing_ok=True)
        except OSError:
            pass


def start_desktop_server(*, force_safe_mode: bool = False) -> bool:
    launcher_secret = secrets.token_urlsafe(32)
    instance_id = str(uuid.uuid4())
    project_id = project_fingerprint(SYSTEM_ROOT)
    try:
        server = make_server(SYSTEM_ROOT, HOST, PORT, project_id=project_id, force_safe_mode=force_safe_mode)
    except OSError:
        message("TRPG 无法启动", "无法监听端口 8765。请确认该端口未被其他程序占用。", True)
        return False
    try:
        admin_server = make_local_admin_server(SYSTEM_ROOT, server, ADMIN_PORT, launcher_secret, instance_id, project_id)
    except OSError:
        server.server_close()
        message("TRPG 无法启动", "无法监听本机管理端口 8766；公网服务未启动。", True)
        return False
    write_json(RUNTIME_FILE, {"schema_version": "rpg_desktop_server_v22", "instance_id": instance_id, "pid": os.getpid(),
        "launcher_secret": launcher_secret, "project_id": project_id, "public_port":PORT, "admin_port":ADMIN_PORT, "started_at": now_text()})
    admin_thread = threading.Thread(target=admin_server.serve_forever, name="trpg-local-admin", daemon=True); admin_thread.start()
    ticket = make_bootstrap_ticket(launcher_secret, instance_id)
    threading.Timer(0.2, lambda: open_browser(bootstrap_url(ticket))).start()
    try:
        mark_process_start(SYSTEM_ROOT, "desktop_safe" if force_safe_mode else "desktop")
        server.serve_forever()
    finally:
        restart_requested = bool(admin_server.local_admin_state.restart_requested)
        if not admin_server.local_admin_state.shutting_down:
            admin_server.shutdown()
        admin_server.server_close(); admin_thread.join(timeout=5)
        server.server_close()
        remove_own_runtime(instance_id)
    if not restart_requested: mark_clean_shutdown(SYSTEM_ROOT)
    return restart_requested


def self_test() -> int:
    """Exercise bundled resources and both loopback servers without user data."""
    public_server = None
    admin_server = None
    threads: list[threading.Thread] = []
    try:
        with tempfile.TemporaryDirectory(prefix="SoloTRPG 自检 ") as temporary:
            root = initialize_data_root(Path(temporary) / "TRPG_System")
            project_id = project_fingerprint(root)
            instance_id = str(uuid.uuid4())
            launcher_secret = secrets.token_urlsafe(32)
            public_server = make_server(root, HOST, 0, project_id=project_id)
            public_port = int(public_server.server_address[1])
            admin_server = make_local_admin_server(
                root, public_server, 0, launcher_secret, instance_id, project_id
            )
            admin_port = int(admin_server.server_address[1])
            for name, server in (("public", public_server), ("admin", admin_server)):
                thread = threading.Thread(target=server.serve_forever, name=f"self-test-{name}", daemon=True)
                thread.start()
                threads.append(thread)
            with urllib.request.urlopen(f"http://{HOST}:{public_port}/api/server/status", timeout=5) as response:
                status = json.loads(response.read().decode("utf-8"))
            if status.get("schema_version") != "trpg_public_health_v1" or status.get("status") != "ok":
                raise RuntimeError("public service health mismatch")
            with urllib.request.urlopen(f"http://{HOST}:{public_port}/lobby", timeout=5) as response:
                if response.status != 200 or not response.read():
                    raise RuntimeError("Lobby resource check failed")
            with urllib.request.urlopen(f"http://{HOST}:{admin_port}/api/local-admin/probe", timeout=5) as response:
                probe = json.loads(response.read().decode("utf-8"))
            if probe.get("project_id") != project_id:
                raise RuntimeError("local admin identity mismatch")
            with urllib.request.urlopen(f"http://{HOST}:{admin_port}/local-admin", timeout=5) as response:
                if response.status != 200 or not response.read():
                    raise RuntimeError("local admin resource check failed")
        write_self_test_report("PASS: bundled resources, data seeding, public service and local admin\n")
        return 0
    except Exception as exc:
        write_self_test_report(f"FAIL: {exc.__class__.__name__}: {redact_text(exc)}\n")
        return 1
    finally:
        for server in (admin_server, public_server):
            if server is not None:
                server.shutdown()
                server.server_close()
        for thread in threads:
            thread.join(timeout=5)


def main() -> None:
    try:
        initialize_data_root(SYSTEM_ROOT)
    except Exception as exc:
        message("TRPG 无法初始化", f"无法准备程序资源或数据目录：\n{redact_text(exc)}", True)
        return
    public_open, admin_open = port_is_open(PORT), port_is_open(ADMIN_PORT)
    if public_open and admin_open:
        try:
            open_existing(fetch_admin_probe())
        except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError):
            message("TRPG 无法启动", "8765/8766 已被占用，但不是可识别的当前桌面实例。", True)
        return
    if public_open and not admin_open:
        try:
            status = fetch_status()
            if status.get("schema_version") == "trpg_public_health_v1": open_browser(f"{BASE_URL}/lobby")
            else: message("TRPG 无法启动", "端口 8765 已被其他服务占用。", True)
        except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError):
            message("TRPG 无法启动", "端口 8765 已被其他服务占用。", True)
        return
    if admin_open and not public_open:
        message("TRPG 无法启动", "检测到不完整的本机管理实例；请先结束占用 8766 的进程。", True)
        return
    delays = (1, 5, 15); attempt = 0
    while True:
        try:
            if start_desktop_server():
                attempt = 0; continue
            return
        except Exception as exc:
            attempt += 1
            log_event(SYSTEM_ROOT, "server.desktop_crashed", "critical", attempt=attempt,
                      error_type=exc.__class__.__name__, error=redact_text(exc), mode="desktop")
            if attempt > len(delays):
                message("TRPG safe mode", "The service repeatedly failed and will start in recovery-only safe mode.", True)
                start_desktop_server(force_safe_mode=True); return
            delay = delays[attempt - 1]
            log_event(SYSTEM_ROOT, "server.restart_scheduled", "warning", attempt=attempt, delay_seconds=delay)
            time.sleep(delay)


if __name__ == "__main__":
    if "--self-test" in sys.argv[1:]:
        raise SystemExit(self_test())
    main()
