"""Operational redaction, safe mode, strict backup verification and mirror coverage."""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))

from launcher import _validate_production, initialize_playtest_environment
import TRPG_System.app.storage_backup as backup_module
from TRPG_System.api.server import make_server
from TRPG_System.app.ops_log import log_event
from TRPG_System.app.recovery import validate_storage
from TRPG_System.app.storage import read_json, write_json
from TRPG_System.app.storage_backup import create_backup, mirror_backup, restore_backup, verify_backup


def check(value: object, message: str) -> None:
    if not value: raise AssertionError(message)


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="trpg_ops_") as temp:
        base = Path(temp); root = base / "TRPG_System"; initialize_playtest_environment(root)
        secret = "sk-live-secret-canary-123456789"
        log_event(root, "security.canary", details={"api_key":secret, "nested":{"Authorization":f"Bearer {secret}"}},
                  error=f"https://provider.invalid/call?api_key={secret}", unknown_field=secret)
        logs = b"".join(path.read_bytes() for path in (root / "runtime" / "logs").glob("*.jsonl"))
        check(secret.encode() not in logs and b"Bearer" not in logs and b"unknown_field" not in logs,
              "operational log leaked a secret or non-allow-listed field")

        mirror = base / "mirror"; os.environ["TRPG_BACKUP_MIRROR_DIR"] = str(mirror)
        backup = create_backup(root, kind="daily", force=True); backup_path = Path(backup["path"])
        check((mirror / backup_path.name).is_dir(), "verified backup was not mirrored")
        check(len(list(mirror.glob("monthly-*"))) == 1, "first daily backup did not create monthly retention point")
        check(mirror_backup(root, backup_path)["status"] == "ok", "idempotent mirror failed")

        mutable = root / "state" / "restore_fault.json"; write_json(mutable, {"value":1})
        fault_backup = Path(create_backup(root, kind="fault", force=True)["path"]); write_json(mutable, {"value":2})
        real_replace = backup_module.os.replace; installs = {"count":0}
        def injected_replace(source, target):
            if "staging" in str(source) and str(target).startswith(str(root)):
                installs["count"] += 1
                if installs["count"] == 2: raise OSError("injected restore failure")
            return real_replace(source, target)
        backup_module.os.replace = injected_replace
        try:
            try: restore_backup(fault_backup, root, in_place=True, allow_running_safe_mode=True); raise AssertionError("restore fault was ignored")
            except OSError: pass
        finally: backup_module.os.replace = real_replace
        check(read_json(mutable, {})["value"] == 2, "failed restore did not roll back the previous data")
        check(not (root / "runtime" / "restore_journal.json").exists(), "restore rollback left a pending journal")

        extra = backup_path / "data" / "unlisted.json"; extra.write_text("{}", encoding="utf-8")
        try: verify_backup(backup_path); raise AssertionError("unlisted backup file was accepted")
        except RuntimeError: pass
        extra.unlink()
        manifest_path = backup_path / "manifest.json"; manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        original = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
        manifest["files"][0]["path"] = "../escape.json"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        try: verify_backup(backup_path); raise AssertionError("manifest path traversal was accepted")
        except RuntimeError: pass
        manifest_path.write_text(original, encoding="utf-8")
        check(verify_backup(backup_path)["valid"], "valid backup did not recover after attack samples")

        damaged = root / "state" / "damaged.json"; damaged.parent.mkdir(parents=True, exist_ok=True)
        damaged.write_text("{broken", encoding="utf-8")
        check(validate_storage(root)["status"] == "degraded", "damaged JSON did not trigger degraded preflight")
        server = make_server(root, "127.0.0.1", 0); port = int(server.server_address[1])
        check(getattr(server, "safe_mode", False), "damaged storage did not start safe mode")
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        connection.request("GET", "/api/server/status"); response = connection.getresponse(); body = json.loads(response.read())
        connection.close()
        check(response.status == 503 and body == {"schema_version":"trpg_public_health_v1", "status":"degraded"},
              "safe mode leaked details or returned the wrong status")
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        connection.request("GET", "/api/local-admin/recovery"); hidden = connection.getresponse(); hidden.read(); connection.close()
        check(hidden.status == 404, "safe-mode public listener exposed a local-admin route")
        server.shutdown(); server.server_close(); thread.join(timeout=5)

        restore_backup(backup_path, root, in_place=True, allow_running_safe_mode=True)
        check(validate_storage(root)["status"] == "ok", "verified restore did not clear degraded storage")
        quarantine = list((root / "backups").glob("quarantine-*"))
        check(quarantine and verify_backup(quarantine[-1])["valid"], "pre-recovery raw quarantine snapshot missing")
        operations = read_json(root / "runtime" / "operations_state.json", {})
        check(operations.get("mirror_status") == "ok", "mirror success was not persisted")
        auth_config = root / "users" / "auth_config.json"
        write_json(auth_config, {"schema_version":"trpg_auth_config_v2", "public_origin":"https://game.example",
                                 "trusted_proxy_ips":["127.0.0.1/32", "::1/128"]})
        _validate_production(root, "127.0.0.1")
        try: _validate_production(root, "0.0.0.0"); raise AssertionError("production accepted a public application bind")
        except SystemExit: pass
        os.environ.pop("TRPG_BACKUP_MIRROR_DIR", None)

    caddy = (ROOT / "Caddyfile.example").read_text(encoding="utf-8")
    check("reverse_proxy 127.0.0.1:8765" in caddy and "reverse_proxy 127.0.0.1:8766" not in caddy,
          "Caddy template does not preserve listener isolation")
    print("PASS: operations logging, strict backups, mirror retention, safe mode and verified recovery")


if __name__ == "__main__": main()
