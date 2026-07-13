"""Linux encrypted credential vault regression coverage."""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from TRPG_System.app.ai_connections import (
    LINUX_MASTER_KEY_ENV,
    LINUX_VAULT_ENV,
    LinuxEncryptedFileSecretStore,
    credential_vault_status,
)
from TRPG_System.api.server import upload_writes_paused


def check(value: object, message: str) -> None:
    if not value:
        raise AssertionError(message)


def expect_runtime(action, message: str) -> None:
    try:
        action()
    except RuntimeError:
        return
    raise AssertionError(message)


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="trpg_linux_vault_") as temp:
        base = Path(temp)
        vault = base / "secrets" / "credentials.v1"
        key_file = base / "config" / "credential-master.key"
        key_file.parent.mkdir()
        key_file.write_bytes(base64.urlsafe_b64encode(os.urandom(32)) + b"\n")
        if os.name == "posix":
            key_file.chmod(0o640)

        store = LinuxEncryptedFileSecretStore(vault, key_file)
        project_root = base / "TRPG_System"
        project_root.mkdir()
        expect_runtime(
            lambda: LinuxEncryptedFileSecretStore(project_root / "credentials.v1", key_file, forbidden_root=project_root),
            "credential vault was allowed inside TRPG_System",
        )
        pause_file = base / "write-paused"
        old_pause = os.environ.get("TRPG_WRITE_PAUSE_FILE")
        os.environ["TRPG_WRITE_PAUSE_FILE"] = str(pause_file)
        try:
            check(not upload_writes_paused("/api/lobby/resources/import-character"), "uploads paused without a flag")
            pause_file.touch()
            check(upload_writes_paused("/api/lobby/resources/import-character"), "upload pause flag was ignored")
            check(not upload_writes_paused("/api/auth/login"), "disk pressure blocked an essential non-upload request")
        finally:
            if old_pause is None: os.environ.pop("TRPG_WRITE_PAUSE_FILE", None)
            else: os.environ["TRPG_WRITE_PAUSE_FILE"] = old_pause
        secret = "linux-vault-canary-never-plaintext"
        store.set("connection-a", secret)
        check(store.get("connection-a") == secret, "encrypted vault round-trip failed")
        check(secret.encode() not in vault.read_bytes(), "secret was stored in plaintext")
        check(store.status()["entries"] == 1, "vault status returned the wrong entry count")
        check(not list(vault.parent.glob("*.tmp")), "atomic vault write left a temporary file")
        if os.name == "posix":
            check(stat.S_IMODE(vault.stat().st_mode) == 0o600, "vault mode is not 0600")

        def write_item(index: int) -> None:
            store.set(f"connection-{index}", f"secret-{index}")

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(write_item, range(16)))
        check(store.status()["entries"] == 17, "concurrent vault writes lost entries")

        original = vault.read_bytes()
        envelope = json.loads(original.decode("utf-8"))
        ciphertext = bytearray(base64.b64decode(envelope["ciphertext"]))
        ciphertext[-1] ^= 1
        envelope["ciphertext"] = base64.b64encode(ciphertext).decode("ascii")
        vault.write_text(json.dumps(envelope), encoding="utf-8")
        if os.name == "posix":
            vault.chmod(0o600)
        expect_runtime(lambda: store.get("connection-a"), "tampered vault did not fail closed")
        vault.write_bytes(original)
        if os.name == "posix":
            vault.chmod(0o600)

        wrong_key = base / "config" / "wrong.key"
        wrong_key.write_bytes(os.urandom(32))
        if os.name == "posix":
            wrong_key.chmod(0o600)
        wrong_store = LinuxEncryptedFileSecretStore(vault, wrong_key)
        expect_runtime(lambda: wrong_store.get("connection-a"), "wrong master key did not fail closed")

        store.delete("connection-a")
        check(store.get("connection-a") == "", "credential deletion failed")

        if os.name == "posix":
            old_vault = os.environ.get(LINUX_VAULT_ENV)
            old_key = os.environ.get(LINUX_MASTER_KEY_ENV)
            os.environ[LINUX_VAULT_ENV] = str(vault)
            os.environ[LINUX_MASTER_KEY_ENV] = str(key_file)
            try:
                status = credential_vault_status(project_root)
                check(status["backend"] == "linux_aes256_gcm_file", "Linux default credential backend was not selected")
                check("connection" not in json.dumps(status), "vault status exposed credential references")
            finally:
                if old_vault is None: os.environ.pop(LINUX_VAULT_ENV, None)
                else: os.environ[LINUX_VAULT_ENV] = old_vault
                if old_key is None: os.environ.pop(LINUX_MASTER_KEY_ENV, None)
                else: os.environ[LINUX_MASTER_KEY_ENV] = old_key

    print("PASS: Linux AES-256-GCM credential vault is atomic, authenticated, and secret-safe")


if __name__ == "__main__":
    main()
