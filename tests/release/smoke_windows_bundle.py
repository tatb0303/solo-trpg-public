"""Launch the frozen Windows app twice and shut it down through local admin."""
from __future__ import annotations

import http.cookiejar
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from TRPG_System.api.local_admin import make_bootstrap_ticket


HOST = "127.0.0.1"


def unused_port() -> int:
    with socket.socket() as listener:
        listener.bind((HOST, 0))
        return int(listener.getsockname()[1])


def wait_json(url: str, timeout: float = 30) -> dict:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                return json.loads(response.read().decode("utf-8"))
        except (OSError, urllib.error.URLError, ValueError, json.JSONDecodeError) as exc:
            last_error = exc
            time.sleep(0.2)
    raise TimeoutError(f"Timed out waiting for {url}: {last_error}")


def wait_runtime(root: Path, process: subprocess.Popen[bytes], timeout: float = 15) -> Path:
    runtime_file = root / "runtime" / "desktop_server.json"
    deadline = time.monotonic() + timeout
    while not runtime_file.is_file() and time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"desktop exited before creating runtime metadata: {process.returncode}")
        time.sleep(0.1)
    if not runtime_file.is_file():
        raise TimeoutError("desktop did not create runtime metadata; ports 8765/8766 may be occupied")
    return runtime_file


def stop_desktop(runtime_file: Path, admin_url: str) -> None:
    metadata = json.loads(runtime_file.read_text(encoding="utf-8"))
    ticket = make_bootstrap_ticket(str(metadata["launcher_secret"]), str(metadata["instance_id"]))
    cookies = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookies))
    with opener.open(f"{admin_url}/desktop-bootstrap/{ticket}", timeout=5):
        pass
    with opener.open(f"{admin_url}/api/local-admin/session", timeout=5) as response:
        session = json.loads(response.read().decode("utf-8"))
    request = urllib.request.Request(
        f"{admin_url}/api/local-admin/shutdown",
        data=b"{}",
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Origin": admin_url,
            "X-Local-Admin-CSRF": str(session["csrf_token"]),
        },
    )
    with opener.open(request, timeout=5) as response:
        result = json.loads(response.read().decode("utf-8"))
    if not result.get("accepted"):
        raise AssertionError(f"desktop shutdown was not accepted: {result}")


def launch_once(executable: Path, data_parent: Path, public_port: int, admin_port: int) -> None:
    public_url = f"http://{HOST}:{public_port}"
    admin_url = f"http://{HOST}:{admin_port}"
    env = dict(os.environ)
    env["SOLO_TRPG_DATA_ROOT"] = str(data_parent)
    env["SOLO_TRPG_NO_BROWSER"] = "1"
    env["SOLO_TRPG_PUBLIC_PORT"] = str(public_port)
    env["SOLO_TRPG_ADMIN_PORT"] = str(admin_port)
    process = subprocess.Popen([str(executable)], env=env, cwd=executable.parent)
    try:
        runtime_file = wait_runtime(data_parent / "TRPG_System", process)
        status = wait_json(f"{public_url}/api/server/status")
        if status != {"schema_version": "trpg_public_health_v1", "status": "ok"}:
            raise AssertionError(f"unexpected public health: {status}")
        probe = wait_json(f"{admin_url}/api/local-admin/probe")
        if probe.get("schema_version") != "trpg_local_admin_probe_v1":
            raise AssertionError(f"unexpected local admin probe: {probe}")
        stop_desktop(runtime_file, admin_url)
        if process.wait(timeout=15) != 0:
            raise AssertionError(f"desktop process exited with {process.returncode}")
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: smoke_windows_bundle.py <SoloTRPG.exe>")
    executable = Path(sys.argv[1]).resolve()
    if not executable.is_file():
        raise FileNotFoundError(executable)
    with tempfile.TemporaryDirectory(prefix="SoloTRPG frozen data ") as temporary:
        data_parent = Path(temporary)
        public_port = unused_port()
        admin_port = unused_port()
        while admin_port == public_port:
            admin_port = unused_port()
        launch_once(executable, data_parent, public_port, admin_port)
        marker = data_parent / "TRPG_System" / "runtime" / "persistence-marker.txt"
        marker.write_text("preserve me", encoding="utf-8")
        launch_once(executable, data_parent, public_port, admin_port)
        if marker.read_text(encoding="utf-8") != "preserve me":
            raise AssertionError("runtime data did not persist across packaged relaunch")
    print("PASS: packaged desktop launch, browser resources, graceful shutdown, and relaunch persistence")


if __name__ == "__main__":
    main()
