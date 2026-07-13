"""Privacy-preserving operational and security event logging."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import threading
import traceback
from typing import Any
from urllib.parse import urlsplit, urlunsplit


_LOCK = threading.RLock()
_MAX_BYTES = 10 * 1024 * 1024
_RETENTION_DAYS = 30
_ALLOWED_FIELDS = {
    "request_id", "method", "route", "status", "duration_ms", "actor_tag",
    "client_tag", "error_type", "error", "result", "reason", "kind",
    "backup_id", "files", "attempt", "delay_seconds", "mode", "component",
    "connection_tag", "http_status", "retry_after", "details",
}
_SENSITIVE_KEY = re.compile(
    r"(?:api[_-]?key|authorization|bearer|cookie|secret|password|token|credential|x-api-key|auth_template)",
    re.IGNORECASE,
)
_SECRET_VALUE = re.compile(
    r"(?i)(?:bearer\s+\S+|(?:sk|rk|pk)-[A-Za-z0-9_-]{8,}|"
    r"(?:api[_-]?key|authorization|cookie|secret|password|token)\s*[:=]\s*[^\s,;]+)"
)


def redact_text(value: Any) -> str:
    text = str(value)
    text = _SECRET_VALUE.sub("[REDACTED]", text)
    try:
        parsed = urlsplit(text)
        if parsed.scheme and parsed.netloc and parsed.query:
            text = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "[REDACTED]", parsed.fragment))
    except ValueError:
        pass
    return text[:4096]


def redact_value(value: Any, *, key: str = "", depth: int = 0) -> Any:
    if depth > 12:
        return "[TRUNCATED]"
    if _SENSITIVE_KEY.search(key):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {str(k)[:128]: redact_value(v, key=str(k), depth=depth + 1) for k, v in list(value.items())[:200]}
    if isinstance(value, (list, tuple, set)):
        return [redact_value(item, key=key, depth=depth + 1) for item in list(value)[:200]]
    if isinstance(value, str):
        return redact_text(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_text(value)


def identifier_tag(root: Path, value: Any) -> str:
    if not value:
        return ""
    salt = _load_salt(Path(root))
    return hmac.new(salt, str(value).encode("utf-8", "replace"), hashlib.sha256).hexdigest()[:20]


def safe_exception_details(exc: BaseException) -> list[dict[str, Any]]:
    """Return stack locations without source lines, local variables or raw exception arguments."""
    return [{"file":Path(frame.filename).name, "function":frame.name[:120], "line":frame.lineno}
            for frame in traceback.extract_tb(exc.__traceback__)[-20:]]


def log_event(root: Path, event: str, severity: str = "info", **fields: Any) -> None:
    """Append one allow-listed, recursively redacted event. Logging never breaks service work."""
    try:
        root = Path(root).resolve()
        now = datetime.now(timezone.utc)
        row: dict[str, Any] = {
            "schema_version": "trpg_ops_event_v1",
            "timestamp": now.isoformat(timespec="milliseconds"),
            "event": re.sub(r"[^a-z0-9_.-]", "_", str(event).lower())[:80],
            "severity": severity if severity in {"debug", "info", "warning", "error", "critical"} else "info",
        }
        for key, value in fields.items():
            if key in _ALLOWED_FIELDS:
                row[key] = redact_value(value, key=key)
        data = (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with _LOCK:
            directory = root / "runtime" / "logs"
            directory.mkdir(parents=True, exist_ok=True)
            path = _log_path(directory, now, len(data))
            with path.open("ab") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            _prune(directory, now)
    except Exception:
        return


def _load_salt(root: Path) -> bytes:
    path = root / "runtime" / "ops_log_salt"
    with _LOCK:
        try:
            raw = path.read_bytes()
            if len(raw) >= 32:
                return raw[:64]
        except OSError:
            pass
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = secrets.token_bytes(32)
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(raw); handle.flush(); os.fsync(handle.fileno())
        except FileExistsError:
            return path.read_bytes()[:64]
        return raw


def _log_path(directory: Path, now: datetime, incoming: int) -> Path:
    prefix = f"security-{now.strftime('%Y-%m-%d')}"
    for index in range(1000):
        path = directory / f"{prefix}-{index:03d}.jsonl"
        if not path.exists() or path.stat().st_size + incoming <= _MAX_BYTES:
            return path
    raise RuntimeError("operational log segment limit exceeded")


def _prune(directory: Path, now: datetime) -> None:
    cutoff = now - timedelta(days=_RETENTION_DAYS)
    for path in directory.glob("security-*.jsonl"):
        try:
            stamp = datetime.strptime(path.name[9:19], "%Y-%m-%d").replace(tzinfo=timezone.utc)
            if stamp < cutoff:
                path.unlink()
        except (OSError, ValueError):
            continue
