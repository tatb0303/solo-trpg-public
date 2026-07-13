"""User-managed AI connections with OS-backed secrets and safe transports."""
from __future__ import annotations

import base64, ctypes, ipaddress, json, os, re, socket, stat, sys, threading, time, uuid
from collections import deque
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from typing import Any, Iterator, Protocol
from urllib import error, parse, request

try:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:  # Windows keeps using Credential Manager without this Linux-only dependency.
    AESGCM = None  # type: ignore[assignment]
    class InvalidTag(Exception):
        pass

from .ai_provider import ProviderResult, json_system_instruction
from .storage import now_text, read_json, transactional_json, write_json

PRESETS: dict[str, dict[str, Any]] = {
    "openai": {"label": "OpenAI", "transport": "openai_responses", "base_url": "https://api.openai.com/v1"},
    "anthropic": {"label": "Anthropic", "transport": "anthropic_messages", "base_url": "https://api.anthropic.com"},
    "gemini": {"label": "Google Gemini", "transport": "gemini_interactions", "base_url": "https://generativelanguage.googleapis.com"},
    "deepseek": {"label": "DeepSeek", "transport": "openai_chat_completions", "base_url": "https://api.deepseek.com"},
    "qwen": {"label": "通义千问", "transport": "openai_chat_completions", "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1"},
    "zhipu": {"label": "智谱", "transport": "openai_chat_completions", "base_url": "https://open.bigmodel.cn/api/paas/v4"},
    "moonshot": {"label": "Moonshot", "transport": "openai_chat_completions", "base_url": "https://api.moonshot.cn/v1"},
    "openrouter": {"label": "OpenRouter", "transport": "openai_chat_completions", "base_url": "https://openrouter.ai/api/v1"},
    "ollama": {"label": "Ollama / 本机模型", "transport": "ollama_chat", "base_url": "http://127.0.0.1:11434"},
    "custom": {"label": "自定义 / 第三方中转", "transport": "openai_chat_completions", "base_url": ""},
}
SUPPORTED = {"openai_responses", "openai_chat_completions", "anthropic_messages", "gemini_interactions", "ollama_chat", "custom_json"}


class SecretStore(Protocol):
    def set(self, connection_id: str, secret: str) -> None: ...
    def get(self, connection_id: str) -> str: ...
    def delete(self, connection_id: str) -> None: ...


class WindowsCredentialStore:
    CRED_TYPE_GENERIC = 1; CRED_PERSIST_LOCAL_MACHINE = 2
    class CREDENTIALW(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                    ("Comment", wintypes.LPWSTR), ("LastWritten", wintypes.FILETIME), ("CredentialBlobSize", wintypes.DWORD),
                    ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)), ("Persist", wintypes.DWORD),
                    ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
                    ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR)]
    def __init__(self) -> None:
        if sys.platform != "win32": raise RuntimeError("Windows Credential Manager is unavailable.")
        self.advapi = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
        self.advapi.CredWriteW.argtypes = [ctypes.POINTER(self.CREDENTIALW), wintypes.DWORD]
        self.advapi.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(self.CREDENTIALW))]
        self.advapi.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
        self.advapi.CredFree.argtypes = [ctypes.c_void_p]
    def _target(self, connection_id: str) -> str: return f"TRPG/AI/{connection_id}"
    def set(self, connection_id: str, secret: str) -> None:
        raw = secret.encode("utf-8"); blob = (ctypes.c_ubyte * len(raw)).from_buffer_copy(raw)
        cred = self.CREDENTIALW(Type=1, TargetName=self._target(connection_id), CredentialBlobSize=len(raw),
            CredentialBlob=ctypes.cast(blob, ctypes.POINTER(ctypes.c_ubyte)), Persist=2, UserName="TRPG")
        if not self.advapi.CredWriteW(ctypes.byref(cred), 0): raise OSError(ctypes.get_last_error(), "Credential Manager write failed")
    def get(self, connection_id: str) -> str:
        pointer = ctypes.POINTER(self.CREDENTIALW)()
        if not self.advapi.CredReadW(self._target(connection_id), 1, 0, ctypes.byref(pointer)): return ""
        try: return ctypes.string_at(pointer.contents.CredentialBlob, pointer.contents.CredentialBlobSize).decode("utf-8")
        finally: self.advapi.CredFree(pointer)
    def delete(self, connection_id: str) -> None:
        self.advapi.CredDeleteW(self._target(connection_id), 1, 0)


LINUX_VAULT_ENV = "TRPG_CREDENTIAL_VAULT"
LINUX_MASTER_KEY_ENV = "TRPG_CREDENTIAL_MASTER_KEY_FILE"
LINUX_VAULT_SCHEMA = "solo_trpg_linux_credentials_v1"
LINUX_VAULT_AAD = b"solo-trpg-linux-credential-v1"
_VAULT_LOCKS_LOCK = threading.Lock()
_VAULT_LOCKS: dict[str, threading.RLock] = {}


def _vault_thread_lock(path: Path) -> threading.RLock:
    key = os.path.normcase(str(path.resolve(strict=False)))
    with _VAULT_LOCKS_LOCK:
        return _VAULT_LOCKS.setdefault(key, threading.RLock())


class LinuxEncryptedFileSecretStore:
    """AES-256-GCM credential vault for a single-process Linux deployment.

    The master key and encrypted vault live outside TRPG_System so normal
    backups, replays, SQLite exports, and Git cannot include them accidentally.
    """

    def __init__(self, vault_path: Path, master_key_path: Path, *, forbidden_root: Path | None = None) -> None:
        if AESGCM is None:
            raise RuntimeError("Linux credential storage requires the pinned cryptography package.")
        self.vault_path = Path(vault_path).expanduser().resolve(strict=False)
        self.master_key_path = Path(master_key_path).expanduser().resolve(strict=False)
        if self.vault_path == self.master_key_path:
            raise RuntimeError("Credential vault and master key must be different files.")
        if forbidden_root is not None:
            root = Path(forbidden_root).resolve(strict=False)
            if any(path == root or root in path.parents for path in (self.vault_path, self.master_key_path)):
                raise RuntimeError("Credential vault and master key must live outside TRPG_System.")
        self.lock_path = self.vault_path.with_name(f".{self.vault_path.name}.lock")
        self._key = self._load_master_key()

    @classmethod
    def from_environment(cls, *, forbidden_root: Path | None = None) -> "LinuxEncryptedFileSecretStore":
        vault = os.environ.get(LINUX_VAULT_ENV, "").strip()
        key_file = os.environ.get(LINUX_MASTER_KEY_ENV, "").strip()
        if not vault or not key_file:
            raise RuntimeError(
                f"Linux credential storage requires {LINUX_VAULT_ENV} and {LINUX_MASTER_KEY_ENV}."
            )
        return cls(Path(vault), Path(key_file), forbidden_root=forbidden_root)

    def set(self, connection_id: str, secret: str) -> None:
        if not connection_id or not secret:
            raise ValueError("Credential reference and secret are required.")
        with self._locked():
            values = self._read_values_locked()
            values[str(connection_id)] = str(secret)
            self._write_values_locked(values)

    def get(self, connection_id: str) -> str:
        with self._locked():
            return self._read_values_locked().get(str(connection_id), "")

    def delete(self, connection_id: str) -> None:
        with self._locked():
            values = self._read_values_locked()
            if values.pop(str(connection_id), None) is not None:
                self._write_values_locked(values)

    def status(self) -> dict[str, Any]:
        with self._locked():
            values = self._read_values_locked()
            return {
                "backend": "linux_aes256_gcm_file",
                "available": True,
                "schema_version": LINUX_VAULT_SCHEMA,
                "entries": len(values),
                "vault_exists": self.vault_path.exists(),
            }

    def _load_master_key(self) -> bytes:
        path = self.master_key_path
        if path.is_symlink() or not path.is_file():
            raise RuntimeError("Linux credential master key must be an existing regular file, not a symlink.")
        self._check_permissions(path, master_key=True)
        raw = path.read_bytes().strip()
        if len(raw) == 32:
            return raw
        try:
            decoded = base64.urlsafe_b64decode(raw)
        except Exception as exc:
            raise RuntimeError("Linux credential master key must contain 32 raw bytes or URL-safe base64.") from exc
        if len(decoded) != 32:
            raise RuntimeError("Linux credential master key must decode to exactly 32 bytes.")
        return decoded

    def _read_values_locked(self) -> dict[str, str]:
        if not self.vault_path.exists():
            return {}
        if self.vault_path.is_symlink() or not self.vault_path.is_file():
            raise RuntimeError("Linux credential vault must be a regular file, not a symlink.")
        self._check_permissions(self.vault_path, master_key=False)
        try:
            envelope = json.loads(self.vault_path.read_text(encoding="utf-8"))
            if envelope.get("schema_version") != LINUX_VAULT_SCHEMA:
                raise RuntimeError("Linux credential vault schema is unsupported.")
            nonce = base64.b64decode(str(envelope["nonce"]), validate=True)
            ciphertext = base64.b64decode(str(envelope["ciphertext"]), validate=True)
            plaintext = AESGCM(self._key).decrypt(nonce, ciphertext, LINUX_VAULT_AAD)
            payload = json.loads(plaintext.decode("utf-8"))
            if payload.get("schema_version") != LINUX_VAULT_SCHEMA or not isinstance(payload.get("values"), dict):
                raise RuntimeError("Linux credential vault plaintext schema is invalid.")
            if not all(isinstance(key, str) and isinstance(value, str) for key, value in payload["values"].items()):
                raise RuntimeError("Linux credential vault contains invalid entries.")
            return dict(payload["values"])
        except (InvalidTag, UnicodeError, ValueError, KeyError, json.JSONDecodeError) as exc:
            raise RuntimeError("Linux credential vault authentication failed; do not overwrite it.") from exc

    def _write_values_locked(self, values: dict[str, str]) -> None:
        self.vault_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        nonce = os.urandom(12)
        plaintext = json.dumps(
            {"schema_version": LINUX_VAULT_SCHEMA, "values": values},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        ciphertext = AESGCM(self._key).encrypt(nonce, plaintext, LINUX_VAULT_AAD)
        envelope = {
            "schema_version": LINUX_VAULT_SCHEMA,
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
        }
        temporary = self.vault_path.with_name(
            f".{self.vault_path.name}.{os.getpid()}.{threading.get_ident()}.{os.urandom(4).hex()}.tmp"
        )
        descriptor = -1
        try:
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
                descriptor = -1
                handle.write(json.dumps(envelope, ensure_ascii=False, indent=2) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.vault_path)
            try: os.chmod(self.vault_path, 0o600)
            except OSError: pass
            self._fsync_directory(self.vault_path.parent)
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            if temporary.exists():
                temporary.unlink()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        with _vault_thread_lock(self.vault_path):
            self.lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            descriptor = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                if os.name == "posix":
                    import fcntl
                    fcntl.flock(descriptor, fcntl.LOCK_EX)
                yield
            finally:
                if os.name == "posix":
                    import fcntl
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                os.close(descriptor)

    @staticmethod
    def _check_permissions(path: Path, *, master_key: bool) -> None:
        if os.name != "posix":
            return
        mode = stat.S_IMODE(path.stat().st_mode)
        forbidden = stat.S_IWGRP | stat.S_IXGRP | stat.S_IRWXO
        if mode & forbidden:
            label = "master key" if master_key else "vault"
            raise RuntimeError(f"Linux credential {label} permissions are too broad; use 0640/0600 for the key and 0600 for the vault.")
        if not master_key and mode & stat.S_IRGRP:
            raise RuntimeError("Linux credential vault must not be group-readable; use mode 0600.")

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        if os.name != "posix":
            return
        descriptor = os.open(path, os.O_RDONLY)
        try: os.fsync(descriptor)
        finally: os.close(descriptor)


def default_secret_store(root: Path | None = None) -> SecretStore:
    if sys.platform == "win32":
        return WindowsCredentialStore()
    if os.name == "posix":
        return LinuxEncryptedFileSecretStore.from_environment(forbidden_root=root)
    raise RuntimeError("No persistent credential backend is available on this operating system.")


def credential_vault_status(root: Path | None = None) -> dict[str, Any]:
    store = default_secret_store(root)
    if isinstance(store, LinuxEncryptedFileSecretStore):
        return store.status()
    return {"backend": "windows_credential_manager", "available": True, "entries": None}


class MemorySecretStore:
    def __init__(self) -> None: self.values: dict[str, str] = {}
    def set(self, connection_id: str, secret: str) -> None: self.values[connection_id] = secret
    def get(self, connection_id: str) -> str: return self.values.get(connection_id, "")
    def delete(self, connection_id: str) -> None: self.values.pop(connection_id, None)


class ExpiringMemorySecretStore:
    """Process-only Secrets. Values disappear on expiry or process restart."""
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.values: dict[str, tuple[str, str, float]] = {}
    def set(self, connection_id: str, secret: str, owner_user_id: str, expires_at: float) -> None:
        with self._lock:
            self.values[connection_id] = (secret, owner_user_id, float(expires_at))
    def get(self, connection_id: str) -> str:
        with self._lock:
            self._purge_locked(time.time())
            return self.values.get(connection_id, ("", "", 0.0))[0]
    def delete(self, connection_id: str) -> None:
        with self._lock: self.values.pop(connection_id, None)
    def clear_owner(self, owner_user_id: str) -> None:
        with self._lock:
            self.values = {key:value for key,value in self.values.items() if value[1] != owner_user_id}
    def extend_owner(self, owner_user_id: str, expires_at: float) -> None:
        with self._lock:
            self._purge_locked(time.time())
            for key, (secret, owner, current) in list(self.values.items()):
                if owner == owner_user_id:
                    self.values[key] = (secret, owner, max(current, float(expires_at)))
    def purge(self) -> None:
        with self._lock: self._purge_locked(time.time())
    def _purge_locked(self, now: float) -> None:
        self.values = {key:value for key,value in self.values.items() if value[2] > now}


SESSION_SECRET_STORE = ExpiringMemorySecretStore()


class ConnectionBusyError(RuntimeError): pass
class ConnectionRateLimitError(RuntimeError):
    def __init__(self, retry_after: int) -> None:
        super().__init__("AI connection rate limit exceeded."); self.retry_after = retry_after


class ConnectionUsageGuard:
    """Single-process BYOK protection: one concurrent call and 30 calls / 5 minutes."""
    _lock = threading.RLock(); _active: set[str] = set(); _calls: dict[str, deque[float]] = {}
    @classmethod
    def enter(cls, key: str) -> None:
        now = time.monotonic()
        with cls._lock:
            calls = cls._calls.setdefault(key, deque())
            while calls and now - calls[0] >= 300: calls.popleft()
            if key in cls._active: raise ConnectionBusyError("AI connection already has an active request.")
            if len(calls) >= 30: raise ConnectionRateLimitError(max(1, int(300 - (now - calls[0]))))
            cls._active.add(key); calls.append(now)
    @classmethod
    def exit(cls, key: str) -> None:
        with cls._lock: cls._active.discard(key)


def redact_sensitive_text(value: Any) -> str:
    """Return a log/error-safe message without credential-shaped values."""
    text = str(value)
    patterns = (
        (r"(?i)(authorization\s*[:=]\s*)(?:bearer\s+)?[^\s,;\"']+", r"\1[REDACTED]"),
        (r"(?i)((?:x-api-key|api[_-]?key|cookie)\s*[:=]\s*)[^\s,;\"']+", r"\1[REDACTED]"),
        (r"(?i)\bbearer\s+[^\s,;\"']+", "Bearer [REDACTED]"),
        (r"\bsk-[A-Za-z0-9_-]{8,}\b", "[REDACTED]"),
    )
    for pattern, replacement in patterns:
        text = re.sub(pattern, replacement, text)
    return text


class ConnectionCatalog:
    def __init__(self, root: Path, secrets: SecretStore | None = None,
                 session_secrets: ExpiringMemorySecretStore | None = None) -> None:
        self.root = root; self.path = root / "ai" / "connections.json"
        self.secrets = secrets if secrets is not None else default_secret_store(root)
        self.session_secrets = session_secrets or SESSION_SECRET_STORE
    def presets(self) -> list[dict[str, Any]]: return [{"preset_id": key, **value} for key, value in PRESETS.items()]
    def _data(self) -> dict[str, Any]:
        data = read_json(self.path, {"schema_version": "rpg_ai_connections_v3", "connections": []})
        data["schema_version"] = "rpg_ai_connections_v3"
        for item in data.get("connections", []):
            if "owner_type" not in item:
                item.update({"owner_type":"server_legacy", "owner_user_id":"", "secret_source":"credential",
                             "credential_status":"active", "suspended_at":""})
        return data
    def list(self, owner_user_id: str | None = None, *, include_legacy: bool = True) -> list[dict[str, Any]]:
        rows = self._data().get("connections", [])
        if owner_user_id is not None:
            rows = [x for x in rows if x.get("owner_user_id") == owner_user_id or (include_legacy and x.get("owner_type") == "server_legacy")]
        return [self._public(item) for item in rows]
    def list_internal(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self._data().get("connections", [])]
    def list_server(self) -> list[dict[str, Any]]:
        """Return only server-owned metadata; never traverse user records for admin APIs."""
        return [self._server_public(item) for item in self._data().get("connections", [])
                if item.get("owner_type") in {"server", "server_legacy"}]
    @transactional_json("path")
    def reconcile_missing_credentials(self) -> list[dict[str, Any]]:
        """Fail closed when metadata claims a Secret exists but its backing store does not."""
        data = self._data(); stamp = now_text(); missing: list[dict[str, Any]] = []; changed = False
        for item in data.get("connections", []):
            if item.get("transport") == "ollama_chat" or item.get("credential_status") == "revoked":
                continue
            source = str(item.get("secret_source", "credential"))
            if source == "environment":
                present = bool(os.environ.get(str(item.get("api_key_env", ""))))
            elif source in {"credential", "session"}:
                present = bool(self._credential(item))
            else:
                present = False
            if present:
                continue
            was_changed = item.get("credential_status") != "missing" or not item.get("suspended_at")
            if was_changed:
                item["credential_status"] = "missing"; item["suspended_at"] = stamp; item["updated_at"] = stamp
                changed = True
            missing.append({"connection_id":str(item.get("connection_id", "")),
                            "owner_user_id":str(item.get("owner_user_id", "")), "changed":was_changed})
        if changed: self._save(data)
        return missing
    def get_server(self, connection_id: str) -> dict[str, Any]:
        item = next((dict(x) for x in self._data().get("connections", [])
                     if x.get("connection_id") == connection_id and x.get("owner_type") in {"server", "server_legacy"}), None)
        if item is None: raise ValueError("Server AI connection not found.")
        return item
    def get(self, connection_id: str, owner_user_id: str | None = None, *, allow_legacy: bool = True) -> dict[str, Any]:
        item = next((dict(x) for x in self._data().get("connections", []) if x.get("connection_id") == connection_id), None)
        if item is None: raise ValueError("AI connection not found.")
        if owner_user_id is not None and item.get("owner_user_id") != owner_user_id and not (allow_legacy and item.get("owner_type") == "server_legacy"):
            raise PermissionError("AI connection belongs to another account.")
        return item
    @transactional_json("path")
    def create(self, payload: dict[str, Any], owner_user_id: str = "", *, session_id: str = "",
               expires_at: float = 0.0) -> dict[str, Any]:
        self._reject_actor_fields(payload)
        data = self._data(); connection_id = f"conn_{uuid.uuid4().hex}"; item = self._validated({**payload, "owner_type":"user" if owner_user_id else "server_legacy"}, connection_id)
        persistence = str(payload.get("secret_persistence", "server")).strip().lower()
        if persistence not in {"session", "server"}: raise ValueError("Invalid API Key storage option.")
        if persistence == "session" and (not owner_user_id or not session_id or expires_at <= time.time()):
            raise ValueError("A valid login session is required for temporary API Key storage.")
        item.update({"owner_type":"user" if owner_user_id else "server_legacy", "owner_user_id":owner_user_id,
                     "secret_source":"session" if persistence == "session" else "credential",
                     "credential_status":"unverified" if owner_user_id else "active", "suspended_at":""})
        secret = str(payload.get("api_key", ""));
        if item["transport"] != "ollama_chat" and not secret: raise ValueError("API Key is required.")
        self._reject_embedded_secret(payload, secret)
        secret_ref = self._secret_ref(item)
        if secret: self._set_secret(item, secret, session_id=session_id, expires_at=expires_at)
        try:
            data.setdefault("connections", []).append(item); self._save(data)
        except Exception:
            if secret: self._delete_secret(item)
            raise
        return self._public(item)
    @transactional_json("path")
    def update(self, connection_id: str, payload: dict[str, Any], owner_user_id: str | None = None, *,
               session_id: str = "", expires_at: float = 0.0) -> dict[str, Any]:
        self._reject_actor_fields(payload)
        data = self._data(); old = self.get(connection_id, owner_user_id, allow_legacy=owner_user_id is None)
        payload = dict(payload)
        # The public GET deliberately omits advanced request/auth templates.  A
        # metadata-only browser edit must therefore not erase stored templates.
        for key in ("headers_template", "request_template", "response_path"):
            if old.get(key) and payload.get(key) in ({}, "", None): payload.pop(key, None)
        requested = str(payload.get("secret_persistence", "")).strip().lower()
        if requested and requested not in {"session", "server"}: raise ValueError("Invalid API Key storage option.")
        target_source = {"session":"session", "server":"credential"}.get(requested, str(old.get("secret_source", "credential")))
        secret = str(payload.get("api_key", ""))
        if target_source != old.get("secret_source") and not secret:
            raise ValueError("Re-enter the API Key when changing its storage option.")
        if target_source == "session" and (not owner_user_id or not session_id or expires_at <= time.time()):
            raise ValueError("A valid login session is required for temporary API Key storage.")
        merged = {**old, **payload}; item = self._validated(merged, connection_id, old.get("created_at", ""))
        for key in ("owner_type","owner_user_id","credential_status","suspended_at","api_key_env"): item[key] = old.get(key, "")
        item["secret_source"] = target_source
        for index, row in enumerate(data.get("connections", [])):
            if row.get("connection_id") == connection_id: data["connections"][index] = item; break
        self._reject_embedded_secret(payload, secret)
        previous_secret = self._credential(old) if secret else ""
        if secret:
            self._set_secret(item, secret, session_id=session_id, expires_at=expires_at)
            item["credential_status"] = "unverified"; item["suspended_at"] = now_text()
        try: self._save(data)
        except Exception:
            if secret:
                self._delete_secret(item)
                if previous_secret: self._set_secret(old, previous_secret, session_id=session_id, expires_at=expires_at)
            raise
        if secret and old.get("secret_source") != item.get("secret_source"): self._delete_secret(old)
        return self._public(item)
    @transactional_json("path")
    def delete(self, connection_id: str, participants: list[dict[str, Any]], owner_user_id: str | None = None) -> None:
        item = self.get(connection_id, owner_user_id, allow_legacy=owner_user_id is None)
        bound = [p.get("participant_id") for p in participants if dict(p.get("metadata", {})).get("provider_profile_id") == connection_id]
        if bound: raise ValueError("Connection is still bound to: " + ", ".join(str(x) for x in bound))
        data = self._data(); before = len(data.get("connections", [])); data["connections"] = [x for x in data.get("connections", []) if x.get("connection_id") != connection_id]
        if len(data["connections"]) == before: raise ValueError("AI connection not found.")
        previous_secret = self._credential(item)
        self._delete_secret(item)
        try: self._save(data)
        except Exception:
            if previous_secret and item.get("secret_source") == "credential": self.secrets.set(self._secret_ref(item), previous_secret)
            raise
    @transactional_json("path")
    def revoke(self, connection_id: str, owner_user_id: str) -> dict[str, Any]:
        data = self._data(); item = self.get(connection_id, owner_user_id, allow_legacy=False)
        previous_secret = self._credential(item)
        self._delete_secret(item); stamp = now_text()
        for row in data.get("connections", []):
            if row.get("connection_id") == connection_id: row["credential_status"] = "revoked"; row["suspended_at"] = stamp
        try: self._save(data)
        except Exception:
            if previous_secret and item.get("secret_source") == "credential": self.secrets.set(self._secret_ref(item), previous_secret)
            raise
        return self._public(self.get(connection_id, owner_user_id, allow_legacy=False))
    def provider(self, connection_id: str, model_override: str = "", *, allow_unverified: bool = False) -> "ConnectionProvider":
        item = self.get(connection_id)
        if not allow_unverified and item.get("credential_status") not in {"active", "server_active"} and item.get("transport") != "ollama_chat":
            return ConnectionProvider(item, "", model_override)
        secret = os.environ.get(str(item.get("api_key_env", "")), "") if item.get("secret_source") == "environment" else self._credential(item)
        callback = (lambda success, status: self.mark_test_result(connection_id, str(item.get("owner_user_id", "")), success, status)) if item.get("owner_user_id") else None
        return ConnectionProvider(item, secret, model_override, callback)
    @transactional_json("path")
    def clear_temporary_credentials(self, owner_user_id: str) -> list[str]:
        self.session_secrets.clear_owner(owner_user_id)
        data = self._data(); stamp = now_text(); affected: list[str] = []
        for item in data.get("connections", []):
            if item.get("owner_user_id") == owner_user_id and item.get("secret_source") == "session":
                item["credential_status"] = "missing"; item["suspended_at"] = stamp; item["updated_at"] = stamp
                affected.append(str(item.get("connection_id", "")))
        if affected: self._save(data)
        return affected
    def extend_temporary_credentials(self, owner_user_id: str, expires_at: float) -> None:
        self.session_secrets.extend_owner(owner_user_id, expires_at)
    @transactional_json("path")
    def mark_test_result(self, connection_id: str, owner_user_id: str, success: bool, http_status: int = 0) -> dict[str, Any]:
        data = self._data(); item = self.get(connection_id, owner_user_id, allow_legacy=False); stamp = now_text()
        status = "active" if success else ("invalid" if http_status in {401,403} else str(item.get("credential_status","unverified")))
        for row in data.get("connections", []):
            if row.get("connection_id") == connection_id:
                row["credential_status"] = status; row["suspended_at"] = "" if success else (stamp if status == "invalid" else row.get("suspended_at", "")); row["last_tested_at"] = stamp
        self._save(data); return self._public(self.get(connection_id, owner_user_id, allow_legacy=False))
    @transactional_json("path")
    def create_environment(self, payload: dict[str, Any], env_name: str) -> dict[str, Any]:
        if not env_name or not env_name.replace("_", "").isalnum() or not env_name.upper() == env_name: raise ValueError("Invalid environment variable name.")
        if "api_key" in payload: raise PermissionError("Local server connections accept environment references only.")
        data = self._data(); connection_id = f"conn_{uuid.uuid4().hex}"; item = self._validated(payload, connection_id)
        item.update({"owner_type":"server", "owner_user_id":"", "secret_source":"environment", "api_key_env":env_name,
                     "credential_status":"unverified", "suspended_at":now_text()})
        data.setdefault("connections", []).append(item); self._save(data); return self._server_public(item)
    @transactional_json("path")
    def update_server(self, connection_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        old = self.get_server(connection_id); payload = dict(payload)
        if "api_key" in payload: raise PermissionError("Local server connections accept environment references only.")
        self._reject_actor_fields({key:value for key,value in payload.items() if key != "env_name"})
        env_name = str(payload.pop("env_name", old.get("api_key_env", ""))).strip()
        if old.get("owner_type") == "server_legacy" and env_name != str(old.get("api_key_env", "")):
            raise PermissionError("Legacy connection Secret sources cannot be changed.")
        if old.get("owner_type") == "server" and (not env_name or not env_name.replace("_", "").isalnum() or env_name.upper() != env_name):
            raise ValueError("Invalid environment variable name.")
        merged = {**old, **payload}; item = self._validated(merged, connection_id, old.get("created_at", ""))
        for key in ("owner_type","owner_user_id","secret_source","credential_status","suspended_at"):
            item[key] = old.get(key, "")
        item["api_key_env"] = env_name
        if env_name != str(old.get("api_key_env", "")):
            item["credential_status"] = "unverified"; item["suspended_at"] = now_text()
        data = self._data()
        for index, row in enumerate(data.get("connections", [])):
            if row.get("connection_id") == connection_id: data["connections"][index] = item; break
        self._save(data); return self._server_public(item)
    @transactional_json("path")
    def mark_server_test_result(self, connection_id: str, success: bool, http_status: int = 0) -> dict[str, Any]:
        item = self.get_server(connection_id); data = self._data(); stamp = now_text()
        status = "server_active" if success else ("invalid" if http_status in {401,403} else str(item.get("credential_status", "unverified")))
        for row in data.get("connections", []):
            if row.get("connection_id") == connection_id:
                row["credential_status"] = status; row["last_tested_at"] = stamp
                row["suspended_at"] = "" if success else (stamp if status == "invalid" else row.get("suspended_at", ""))
        self._save(data); return self._server_public(self.get_server(connection_id))
    @transactional_json("path")
    def suspend_server(self, connection_id: str) -> dict[str, Any]:
        self.get_server(connection_id); data = self._data(); stamp = now_text()
        for row in data.get("connections", []):
            if row.get("connection_id") == connection_id:
                row["credential_status"] = "suspended"; row["suspended_at"] = stamp
        self._save(data); return self._server_public(self.get_server(connection_id))
    def delete_server(self, connection_id: str, participants: list[dict[str, Any]]) -> None:
        self.get_server(connection_id)
        self.delete(connection_id, participants, owner_user_id=None)
    def _save(self, data: dict[str, Any]) -> None: data["updated_at"] = now_text(); write_json(self.path, data)
    def _public(self, item: dict[str, Any]) -> dict[str, Any]:
        secret_present = bool(os.environ.get(str(item.get("api_key_env", "")))) if item.get("secret_source") == "environment" else bool(self._credential(item))
        keys = ("connection_id","name","preset_id","transport","model","base_url","method","auth_type","proxy_bypass",
                "owner_type","owner_user_id","secret_source","credential_status","suspended_at","created_at","updated_at","last_tested_at")
        return {**{key:item.get(key, "") for key in keys},
                "secret_persistence":"session" if item.get("secret_source") == "session" else "server",
                "configured": bool(secret_present or item.get("transport") == "ollama_chat"),
                "verified": item.get("credential_status") in {"active","server_active"}, "suspended": bool(item.get("suspended_at")),
                "advanced_configured": bool(item.get("headers_template") or item.get("request_template") or item.get("response_path"))}
    def _server_public(self, item: dict[str, Any]) -> dict[str, Any]:
        public = self._public(item)
        public.pop("owner_user_id", None)
        public["env_name"] = str(item.get("api_key_env", "")) if item.get("secret_source") == "environment" else ""
        public["legacy"] = item.get("owner_type") == "server_legacy"
        return public
    def _secret_ref(self, item: dict[str, Any]) -> str:
        owner = str(item.get("owner_user_id", "")); connection = str(item.get("connection_id", ""))
        return f"{owner}/{connection}" if owner else connection
    def _credential(self, item: dict[str, Any]) -> str:
        if item.get("secret_source") == "session": return self.session_secrets.get(self._secret_ref(item))
        value = self.secrets.get(self._secret_ref(item))
        if not value and item.get("owner_type") == "server_legacy": value = self.secrets.get(str(item.get("connection_id", "")))
        return value
    def _set_secret(self, item: dict[str, Any], secret: str, *, session_id: str = "", expires_at: float = 0.0) -> None:
        if item.get("secret_source") == "session":
            self.session_secrets.set(self._secret_ref(item), secret, str(item.get("owner_user_id", "")), expires_at)
        else: self.secrets.set(self._secret_ref(item), secret)
    def _delete_secret(self, item: dict[str, Any]) -> None:
        if item.get("secret_source") == "session": self.session_secrets.delete(self._secret_ref(item))
        elif item.get("secret_source") == "credential": self.secrets.delete(self._secret_ref(item))
    def _reject_actor_fields(self, payload: dict[str, Any]) -> None:
        if any(key in payload for key in ("owner_user_id","owner_type","secret_source","api_key_env","credential_status","suspended_at")):
            raise PermissionError("Connection ownership and Secret source are server-controlled.")
    def _reject_embedded_secret(self, payload: dict[str, Any], secret: str) -> None:
        serialized = json.dumps({k:v for k,v in payload.items() if k != "api_key"}, ensure_ascii=False)
        if secret and secret in serialized: raise ValueError("API Key must not be embedded in connection configuration.")
        templates = payload.get("headers_template", {})
        for key, value in dict(templates or {}).items():
            if str(key).lower() in {"authorization", "x-api-key", "api-key", "api_key"} and "{{api_key}}" not in str(value):
                raise ValueError("Authentication templates must use {{api_key}} and cannot contain fixed credentials.")
    def _validated(self, payload: dict[str, Any], connection_id: str, created_at: str = "") -> dict[str, Any]:
        preset_id = str(payload.get("preset_id", "custom")); preset = PRESETS.get(preset_id, PRESETS["custom"])
        transport = str(payload.get("transport") or preset["transport"]); base_url = str(payload.get("base_url") or preset["base_url"]).strip()
        if transport not in SUPPORTED: raise ValueError("Unsupported AI transport.")
        validate_url(base_url)
        name, model = str(payload.get("name", "")).strip(), str(payload.get("model", "")).strip()
        if not name or not model: raise ValueError("Connection name and model are required.")
        stamp = now_text()
        return {"connection_id": connection_id, "name": name, "preset_id": preset_id, "transport": transport,
            "base_url": base_url, "model": model, "method": str(payload.get("method", "POST")).upper(),
            "auth_type": str(payload.get("auth_type", "bearer")), "headers_template": dict(payload.get("headers_template", {})),
            "request_template": dict(payload.get("request_template", {})), "response_path": str(payload.get("response_path", "")),
            "proxy_bypass": bool(payload.get("proxy_bypass", True)),
            "shared": bool(payload.get("shared", True)),
            "timeout_seconds": max(1, min(int(payload.get("timeout_seconds", 30)), 30 if payload.get("owner_user_id") or payload.get("owner_type") == "user" else 120)),
            "max_output_tokens": max(1, min(int(payload.get("max_output_tokens", 1200)), 32000)),
            "created_at": created_at or stamp, "updated_at": stamp}


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl): raise error.HTTPError(req.full_url, code, "Redirects are disabled", headers, fp)


class ConnectionProvider:
    provider_type = "managed_connection"; dry_run = False
    def __init__(self, config: dict[str, Any], api_key: str, model_override: str = "", status_callback: Any = None) -> None:
        self.config = config; self.api_key = api_key; self.provider_id = str(config["connection_id"]); self.model = model_override or str(config["model"]); self.status_callback = status_callback
    def is_configured(self) -> bool: return bool(self.api_key or self.config.get("transport") == "ollama_chat")
    def generate(self, prompt: dict[str, Any]) -> ProviderResult:
        if not self.is_configured(): return self._error("provider_not_configured", "API Key is missing.")
        guard_key = str(self.config.get("owner_user_id", "")) + "/" + self.provider_id
        entered = False
        try:
            ConnectionUsageGuard.enter(guard_key)
            entered = True
            content = self._send(prompt, native_json=True)
            return ProviderResult(self.provider_id, self.provider_type, True, False, content, {"transport_type": self.config["transport"], "model": self.model, "status": "ok", "json_mode": "native"})
        except error.HTTPError as exc:
            if exc.code == 400 and self.config.get("transport") in {"openai_responses", "openai_chat_completions", "gemini_interactions", "ollama_chat"}:
                try:
                    content = self._send(prompt, native_json=False)
                    return ProviderResult(self.provider_id, self.provider_type, True, False, content, {"transport_type": self.config["transport"], "model": self.model, "status": "ok", "json_mode": "prompt_fallback"})
                except Exception:
                    pass
            if exc.code in {401,403} and self.status_callback: self.status_callback(False, exc.code)
            messages = {401:"Authentication failed.",402:"Balance or quota is insufficient.",403:"Authentication or account access failed.",404:"Endpoint or model was not found.",429:"Rate limit or quota exceeded."}
            return self._error("provider_http_error", messages.get(exc.code, f"Provider HTTP {exc.code}."), {"http_status": exc.code})
        except ConnectionBusyError: return self._error("provider_busy", "AI connection already has an active request.", {"http_status":429,"retry_after":1})
        except ConnectionRateLimitError as exc: return self._error("provider_rate_limited", "AI connection rate limit exceeded.", {"http_status":429,"retry_after":exc.retry_after})
        except (TimeoutError, socket.timeout): return self._error("provider_timeout", "Provider request timed out.")
        except error.URLError: return self._error("provider_network_error", "Provider network request failed.")
        except ValueError as exc: return self._error("invalid_provider_response", str(exc) or "Provider returned invalid JSON or no usable output.")
        except (KeyError, TypeError, json.JSONDecodeError): return self._error("invalid_provider_response", "Provider returned invalid JSON or no usable output.")
        finally:
            if entered: ConnectionUsageGuard.exit(guard_key)
    def _send(self, prompt: dict[str, Any], native_json: bool) -> str:
        url, headers, body = self._request(prompt, native_json=native_json); validate_url(url, resolve_dns=not self.config.get("proxy_bypass", True))
        req = request.Request(url, data=json.dumps(body, ensure_ascii=False).encode(), method=str(self.config.get("method", "POST")), headers=headers)
        opener = request.build_opener(request.ProxyHandler({}), NoRedirect()) if self.config.get("proxy_bypass", True) else request.build_opener(NoRedirect())
        with opener.open(req, timeout=float(self.config.get("timeout_seconds", 30))) as response:
            data = json.loads(response.read().decode())
        return self._extract(data)

    def _request(self, prompt: dict[str, Any], native_json: bool = True) -> tuple[str, dict[str, str], dict[str, Any]]:
        transport = self.config["transport"]; base = str(self.config["base_url"]).rstrip("/"); text = json.dumps(prompt, ensure_ascii=False); limit = int(self.config["max_output_tokens"]); system = json_system_instruction(prompt)
        headers = {"Content-Type":"application/json", "Accept":"application/json"}
        if transport == "openai_responses": url, body = base+"/responses", {"model":self.model,"instructions":system,"input":text,"max_output_tokens":limit}; headers["Authorization"]="Bearer "+self.api_key
        elif transport == "openai_chat_completions": url, body = base+"/chat/completions", {"model":self.model,"messages":[{"role":"system","content":system},{"role":"user","content":text}],"max_tokens":limit}; headers["Authorization"]="Bearer "+self.api_key
        elif transport == "anthropic_messages": url, body = base+"/v1/messages", {"model":self.model,"max_tokens":limit,"system":system,"messages":[{"role":"user","content":text}]}; headers.update({"x-api-key":self.api_key,"anthropic-version":"2023-06-01"})
        elif transport == "gemini_interactions": url, body = base+"/v1beta/interactions", {"model":self.model,"system_instruction":system,"input":text}; headers["x-goog-api-key"]=self.api_key
        elif transport == "ollama_chat": url, body = base+"/api/chat", {"model":self.model,"messages":[{"role":"system","content":system},{"role":"user","content":text}],"stream":False}
        else:
            url = base; values = {"model":self.model,"prompt":text,"max_output_tokens":limit,"api_key":self.api_key}
            template = self.config.get("request_template", {})
            if not template: raise ValueError("自定义 JSON 协议必须填写请求 JSON 模板；OpenAI 格式中转请选择 OpenAI Chat Completions 协议。")
            body = expand(template, values); headers.update(expand(self.config.get("headers_template", {}), values))
            auth_type = str(self.config.get("auth_type", "bearer")).lower()
            if auth_type == "bearer" and "Authorization" not in headers: headers["Authorization"] = "Bearer " + self.api_key
            elif auth_type == "x-api-key" and "x-api-key" not in headers: headers["x-api-key"] = self.api_key
        if native_json and transport == "openai_responses": body["text"] = {"format":{"type":"json_object"}}
        elif native_json and transport == "openai_chat_completions": body["response_format"] = {"type":"json_object"}
        elif native_json and transport == "gemini_interactions": body["generation_config"] = {"response_mime_type":"application/json"}
        elif native_json and transport == "ollama_chat": body["format"] = "json"
        return url, headers, body
    def _extract(self, data: dict[str, Any]) -> str:
        transport = self.config["transport"]
        if transport == "openai_responses":
            if isinstance(data.get("output_text"), str): return data["output_text"]
            return "".join(c["text"] for o in data.get("output",[]) for c in o.get("content",[]) if isinstance(c.get("text"),str))
        if transport == "openai_chat_completions": return data["choices"][0]["message"]["content"]
        if transport == "anthropic_messages": return "".join(x["text"] for x in data["content"] if x.get("type")=="text")
        if transport == "gemini_interactions": return data["output_text"]
        if transport == "ollama_chat": return data["message"]["content"]
        response_path = str(self.config.get("response_path", "")).strip(".")
        if not response_path:
            candidates = ("output_text", "choices.0.message.content", "message.content", "content.0.text", "candidates.0.content.parts.0.text")
            for candidate in candidates:
                try:
                    value: Any = data
                    for part in candidate.split("."): value = value[int(part)] if isinstance(value,list) else value[part]
                    if isinstance(value,str) and value: return value
                except (KeyError,IndexError,TypeError,ValueError): continue
            keys = ", ".join(str(x) for x in list(data.keys())[:8])
            raise ValueError("未找到文本响应；请填写响应文本路径。响应顶层字段：" + (keys or "无"))
        value: Any = data
        for part in response_path.split("."):
            if part: value = value[int(part)] if isinstance(value,list) else value[part]
        if not isinstance(value,str): raise ValueError("响应文本路径没有指向字符串：" + response_path)
        return value
    def _error(self, code: str, message: str, extra: dict[str, Any] | None = None) -> ProviderResult:
        meta={"error_code":code,"transport_type":self.config.get("transport","")}; meta.update(extra or {})
        return ProviderResult(self.provider_id,self.provider_type,self.is_configured(),True,
                              json.dumps({"error":code,"message":redact_sensitive_text(message)}),meta)


def expand(value: Any, values: dict[str, Any]) -> Any:
    if isinstance(value, dict): return {str(k):expand(v,values) for k,v in value.items()}
    if isinstance(value, list): return [expand(v,values) for v in value]
    if isinstance(value, str):
        if value in {"{{model}}","{{prompt}}","{{max_output_tokens}}","{{api_key}}"}: return values[value[2:-2]]
        result=value
        for key in ("model","prompt","api_key"): result=result.replace("{{"+key+"}}",str(values[key]))
        return result
    return value


def validate_url(value: str, resolve_dns: bool = False) -> None:
    parsed = parse.urlsplit(value)
    if parsed.username or parsed.password or parsed.scheme not in {"http","https"} or not parsed.hostname: raise ValueError("Invalid or unsafe Base URL.")
    host = parsed.hostname.lower()
    if host in {"localhost","127.0.0.1","::1"}:
        return
    if parsed.scheme != "https": raise ValueError("Cloud AI connections require HTTPS.")
    try:
        address = ipaddress.ip_address(host)
        if not address.is_global: raise ValueError("Private network AI endpoints are not allowed.")
    except ValueError as exc:
        if "not allowed" in str(exc): raise
    if resolve_dns:
        for result in socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM):
            address = ipaddress.ip_address(result[4][0])
            if not address.is_global: raise ValueError("AI endpoint resolved to a private network address.")
