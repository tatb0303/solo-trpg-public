"""HTTP security limits for the single-process TRPG server."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any


class SecurityError(Exception):
    status = 400
    code = "security_error"

    def __init__(self, message: str, *, headers: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.headers = headers or {}


class CsrfError(SecurityError):
    status, code = 403, "csrf_failed"


class OriginError(SecurityError):
    status, code = 403, "origin_denied"


class LengthRequiredError(SecurityError):
    status, code = 411, "length_required"


class PayloadTooLargeError(SecurityError):
    status, code = 413, "payload_too_large"


class ArchiveLimitError(SecurityError):
    status, code = 413, "archive_limit_exceeded"


class UnsupportedMediaTypeError(SecurityError):
    status, code = 415, "unsupported_media_type"


class StoragePressureError(SecurityError):
    status, code = 503, "storage_pressure"


class RateLimitError(SecurityError):
    status, code = 429, "rate_limited"

    def __init__(self, retry_after: int) -> None:
        seconds = max(1, int(retry_after))
        super().__init__(f"请求过于频繁，请在 {seconds} 秒后重试。",
                         headers={"Retry-After": str(seconds)})
        self.retry_after = seconds


@dataclass
class _FailureState:
    failures: int = 0
    last_failure: float = 0.0
    blocked_until: float = 0.0


class InMemorySecurityState:
    """Bounded, thread-safe request buckets and login failure state."""

    MAX_ENTRIES = 20_000
    LOGIN_DECAY = 30 * 60
    LOGIN_DELAYS = (30, 120, 600, 1800)

    def __init__(self, clock: Any = time.time) -> None:
        self.clock = clock
        self._lock = threading.RLock()
        self._buckets: dict[str, list[float]] = {}
        self._failures: dict[str, _FailureState] = {}

    def check(self, key: str, limit: int, window: int) -> None:
        now = float(self.clock())
        with self._lock:
            self._cleanup(now)
            recent = [stamp for stamp in self._buckets.get(key, []) if now - stamp < window]
            if len(recent) >= limit:
                retry = max(1, int(window - (now - recent[0]) + 0.999))
                self._buckets[key] = recent
                raise RateLimitError(retry)
            recent.append(now)
            self._buckets[key] = recent

    def refund(self, key: str) -> None:
        """Remove one reserved bucket entry after an operation fails safely."""
        with self._lock:
            recent = self._buckets.get(key, [])
            if recent:
                recent.pop()
            if not recent:
                self._buckets.pop(key, None)

    def require_login_allowed(self, username_key: str, client_ip: str) -> None:
        now = float(self.clock())
        with self._lock:
            self._cleanup(now)
            waits = [state.blocked_until - now for key in (f"login:user:{username_key}", f"login:ip:{client_ip}")
                     if (state := self._failures.get(key)) and state.blocked_until > now]
            if waits:
                raise RateLimitError(max(1, int(max(waits) + 0.999)))

    def record_login_failure(self, username_key: str, client_ip: str) -> None:
        now = float(self.clock())
        with self._lock:
            for key in (f"login:user:{username_key}", f"login:ip:{client_ip}"):
                state = self._failures.get(key, _FailureState())
                if now - state.last_failure >= self.LOGIN_DECAY:
                    state = _FailureState()
                state.failures += 1
                state.last_failure = now
                if state.failures >= 5:
                    index = min(state.failures - 5, len(self.LOGIN_DELAYS) - 1)
                    state.blocked_until = now + self.LOGIN_DELAYS[index]
                self._failures[key] = state
            self._trim()

    def record_login_success(self, username_key: str) -> None:
        with self._lock:
            self._failures.pop(f"login:user:{username_key}", None)

    def _cleanup(self, now: float) -> None:
        self._buckets = {key: values for key, values in self._buckets.items()
                         if values and now - values[-1] < 3600}
        self._failures = {key: state for key, state in self._failures.items()
                          if now - state.last_failure < self.LOGIN_DECAY or state.blocked_until > now}
        self._trim()

    def _trim(self) -> None:
        if len(self._buckets) > self.MAX_ENTRIES:
            oldest = sorted(self._buckets, key=lambda key: self._buckets[key][-1])
            for key in oldest[:len(self._buckets) - self.MAX_ENTRIES]:
                self._buckets.pop(key, None)
        if len(self._failures) > self.MAX_ENTRIES:
            oldest = sorted(self._failures, key=lambda key: self._failures[key].last_failure)
            for key in oldest[:len(self._failures) - self.MAX_ENTRIES]:
                self._failures.pop(key, None)
