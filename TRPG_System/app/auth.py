"""Password authentication, server sessions, CSRF, and legacy account claiming."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import threading
import time
import unicodedata
import uuid
from pathlib import Path
from typing import Any

from .storage import now_text, read_json, write_json
from .security import CsrfError


SESSION_LIFETIME = 7 * 24 * 60 * 60
TOUCH_INTERVAL = 5 * 60
CLAIM_TOKEN_LIFETIME = 10 * 60
SCRYPT_N, SCRYPT_R, SCRYPT_P, SCRYPT_DKLEN = 1 << 14, 8, 1, 32
USERNAME_PATTERN = re.compile(r"^[\w-]+$", re.UNICODE)


class AuthenticationError(PermissionError):
    pass


class IdentityRequiredError(PermissionError):
    pass


class ActorMismatchError(PermissionError):
    pass


class AuthService:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.users_path = root / "users" / "users.json"
        self.sessions_path = root / "users" / "auth_sessions.json"
        self.config_path = root / "users" / "auth_config.json"
        self._lock = threading.RLock()
        self._legacy_claims: dict[str, dict[str, Any]] = {}
        self._dummy_password_hash = self.hash_password("dummy-pass")

    @staticmethod
    def normalize_username(value: str) -> str:
        normalized = unicodedata.normalize("NFKC", value).strip()
        if not 3 <= len(normalized) <= 32 or not USERNAME_PATTERN.fullmatch(normalized):
            raise ValueError("用户名须为 3–32 个字母、数字、下划线或连字符。")
        return normalized

    @staticmethod
    def _username_key(value: str) -> str:
        return unicodedata.normalize("NFKC", value).casefold()

    @staticmethod
    def validate_password(password: str) -> None:
        if not 6 <= len(password) <= 12:
            raise ValueError("密码长度须为 6–12 个字符。")

    @staticmethod
    def hash_password(password: str) -> dict[str, Any]:
        AuthService.validate_password(password)
        salt = secrets.token_bytes(16)
        digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=SCRYPT_DKLEN)
        return {
            "algorithm": "scrypt", "version": 1, "n": SCRYPT_N, "r": SCRYPT_R,
            "p": SCRYPT_P, "dklen": SCRYPT_DKLEN,
            "salt": base64.b64encode(salt).decode("ascii"),
            "digest": base64.b64encode(digest).decode("ascii"),
        }

    @staticmethod
    def verify_password(password: str, record: dict[str, Any]) -> bool:
        try:
            if record.get("algorithm") != "scrypt":
                return False
            salt = base64.b64decode(str(record["salt"]), validate=True)
            expected = base64.b64decode(str(record["digest"]), validate=True)
            actual = hashlib.scrypt(password.encode("utf-8"), salt=salt,
                n=int(record["n"]), r=int(record["r"]), p=int(record["p"]), dklen=int(record["dklen"]))
            return hmac.compare_digest(actual, expected)
        except (KeyError, ValueError, TypeError):
            return False

    def config(self) -> dict[str, Any]:
        defaults = {
            "schema_version": "trpg_auth_config_v2", "registration_enabled": True,
            "public_origin": "", "trusted_proxy_ips": [],
            "limits": {"anonymous_per_minute": 120, "account_per_minute": 240,
                       "writes_per_minute": 60, "uploads_per_10_minutes": 5,
                       "register_per_hour": 20, "register_attempts_per_hour": 30,
                       "legacy_claim_per_hour": 5,
                       "json_body_bytes": 2 * 1024 * 1024,
                       "upload_body_bytes": 14 * 1024 * 1024},
        }
        configured = read_json(self.config_path, defaults)
        return {**defaults, **configured, "limits": {**defaults["limits"], **dict(configured.get("limits", {}))}}

    def _users(self) -> dict[str, Any]:
        data = read_json(self.users_path, {"schema_version": "rpg_users_v22_auth", "users": []})
        data.setdefault("users", [])
        return data

    def public_user(self, user: dict[str, Any]) -> dict[str, Any]:
        return {key: user.get(key) for key in ("user_id", "username", "display_name", "identities", "created_at", "updated_at")}

    def register(self, username: str, display_name: str, password: str) -> dict[str, Any]:
        if not bool(self.config().get("registration_enabled", True)):
            raise PermissionError("当前服务器未开放注册。")
        normalized = self.normalize_username(username)
        name = display_name.strip()
        if not 1 <= len(name) <= 40:
            raise ValueError("显示名称须为 1–40 个字符。")
        password_hash = self.hash_password(password)
        with self._lock:
            data = self._users()
            if any(self._username_key(str(item.get("username", ""))) == self._username_key(normalized) for item in data["users"] if item.get("username")):
                raise ValueError("用户名已经存在。")
            stamp = now_text()
            user = {"user_id": str(uuid.uuid4()), "username": normalized, "display_name": name,
                    "password_hash": password_hash, "password_changed_at": stamp,
                    "identities": [], "created_at": stamp, "updated_at": stamp}
            data["schema_version"] = "rpg_users_v22_auth"
            data["users"].append(user); data["updated_at"] = stamp; write_json(self.users_path, data)
            return self.public_user(user)

    def login(self, username: str, password: str) -> tuple[dict[str, Any], str, str]:
        try:
            key = self._username_key(self.normalize_username(username))
        except ValueError as exc:
            self.verify_password(password, self._dummy_password_hash)
            raise AuthenticationError("用户名或密码错误。") from exc
        user = next((item for item in self._users()["users"] if item.get("username") and self._username_key(str(item["username"])) == key), None)
        verified = self.verify_password(password, dict(user.get("password_hash", {})) if user else self._dummy_password_hash)
        if not user or not verified:
            raise AuthenticationError("用户名或密码错误。")
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        now = time.time()
        with self._lock:
            sessions = self._session_data()
            self._purge(sessions, now)
            sessions["sessions"].append({"session_id": str(uuid.uuid4()), "token_hash": self._token_hash(token),
                "user_id": user["user_id"], "csrf_token": csrf, "created_at": now,
                "last_activity": now, "expires_at": now + SESSION_LIFETIME, "revoked": False,
                "active_identity_id": "", "active_participant_id": ""})
            write_json(self.sessions_path, sessions)
        return self.public_user(user), token, csrf

    def authenticate(self, token: str, *, touch: bool = True) -> dict[str, Any]:
        if not token:
            raise AuthenticationError("请先登录。")
        hashed, now = self._token_hash(token), time.time()
        with self._lock:
            sessions = self._session_data(); target = next((item for item in sessions["sessions"] if hmac.compare_digest(str(item.get("token_hash", "")), hashed)), None)
            if not target or target.get("revoked") or float(target.get("expires_at", 0)) <= now:
                raise AuthenticationError("登录已失效，请重新登录。")
            if touch and now - float(target.get("last_activity", 0)) >= TOUCH_INTERVAL:
                target["last_activity"] = now; target["expires_at"] = now + SESSION_LIFETIME; write_json(self.sessions_path, sessions)
            user = next((item for item in self._users()["users"] if str(item.get("user_id")) == str(target.get("user_id"))), None)
            if not user:
                raise AuthenticationError("账号不存在。")
            active_identity, active_participant = self._active_identity(user, target)
            return {"user": self.public_user(user), "session_id": target["session_id"],
                    "csrf_token": target["csrf_token"], "expires_at": target["expires_at"],
                    "active_identity": active_identity, "active_participant": active_participant,
                    "identities": list(user.get("identities", []))}

    def set_active_identity(self, token: str, identity_id: str) -> dict[str, Any]:
        context = self.authenticate(token, touch=False)
        identity = next((dict(item) for item in context["user"].get("identities", [])
                         if str(item.get("identity_id", "")) == identity_id), None)
        if not identity:
            raise PermissionError("该身份不属于当前登录账号。")
        participant = self._direct_participant(identity)
        hashed = self._token_hash(token)
        with self._lock:
            sessions = self._session_data()
            target = next((item for item in sessions["sessions"]
                           if hmac.compare_digest(str(item.get("token_hash", "")), hashed)), None)
            if not target or target.get("revoked"):
                raise AuthenticationError("登录已失效，请重新登录。")
            target["active_identity_id"] = identity_id
            target["active_participant_id"] = str(participant["participant_id"])
            write_json(self.sessions_path, sessions)
        return self.authenticate(token, touch=False)

    def require_actor(self, context: dict[str, Any]) -> dict[str, Any]:
        identity = context.get("active_identity")
        participant = context.get("active_participant")
        if not identity or not participant:
            raise IdentityRequiredError("请先选择当前 Player 或 DM 身份。")
        return {
            "user_id": str(context["user"]["user_id"]),
            "identity_id": str(identity["identity_id"]),
            "participant_id": str(participant["participant_id"]),
            "role": str(identity["role"]),
            "participant_type": str(participant["participant_type"]),
            "controlled_character_ids": list(participant.get("controlled_character_ids", [])),
        }

    def verify_csrf(self, context: dict[str, Any], supplied: str) -> None:
        if not supplied or not hmac.compare_digest(str(context.get("csrf_token", "")), supplied):
            raise CsrfError("CSRF 校验失败。")

    def logout(self, token: str, *, all_devices: bool = False) -> None:
        context = self.authenticate(token, touch=False)
        hashed = self._token_hash(token)
        with self._lock:
            sessions = self._session_data()
            for item in sessions["sessions"]:
                if (all_devices and item.get("user_id") == context["user"]["user_id"]) or hmac.compare_digest(str(item.get("token_hash", "")), hashed):
                    item["revoked"] = True
            write_json(self.sessions_path, sessions)

    def legacy_users(self) -> list[dict[str, Any]]:
        now = time.time()
        with self._lock:
            self._legacy_claims = {key: value for key, value in self._legacy_claims.items()
                                   if float(value.get("expires_at", 0)) > now}
            result = []
            for item in self._users()["users"]:
                if item.get("password_hash"):
                    continue
                token = secrets.token_urlsafe(32)
                self._legacy_claims[self._token_hash(token)] = {
                    "user_id": str(item.get("user_id", "")), "expires_at": now + CLAIM_TOKEN_LIFETIME}
                result.append({"claim_token": token, "display_name": item.get("display_name", ""),
                               "expires_in": CLAIM_TOKEN_LIFETIME})
            return result

    def claim_legacy(self, claim_token: str, username: str, password: str) -> dict[str, Any]:
        normalized, password_hash = self.normalize_username(username), self.hash_password(password)
        with self._lock:
            claim = self._legacy_claims.pop(self._token_hash(claim_token), None) if claim_token else None
            if not claim or float(claim.get("expires_at", 0)) <= time.time():
                raise PermissionError("旧账号认领凭证无效或已过期。")
            user_id = str(claim["user_id"])
            data = self._users()
            if any(self._username_key(str(item.get("username", ""))) == self._username_key(normalized) for item in data["users"] if item.get("username")):
                raise ValueError("用户名已经存在。")
            target = next((item for item in data["users"] if str(item.get("user_id")) == user_id), None)
            if not target or target.get("password_hash"):
                raise ValueError("该旧账号不存在或已经认领。")
            stamp = now_text(); target.update({"username": normalized, "password_hash": password_hash, "password_changed_at": stamp, "updated_at": stamp})
            data["schema_version"] = "rpg_users_v22_auth"; data["updated_at"] = stamp; write_json(self.users_path, data)
            return self.public_user(target)

    def _active_identity(self, user: dict[str, Any], session: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        identity_id = str(session.get("active_identity_id", ""))
        participant_id = str(session.get("active_participant_id", ""))
        identity = next((dict(item) for item in user.get("identities", [])
                         if str(item.get("identity_id", "")) == identity_id), None)
        if not identity or str(identity.get("participant_id", "")) != participant_id:
            return None, None
        try:
            participant = self._direct_participant(identity)
        except PermissionError:
            return None, None
        return identity, participant

    def _direct_participant(self, identity: dict[str, Any]) -> dict[str, Any]:
        participant_id = str(identity.get("participant_id", ""))
        registry = read_json(self.root / "participants" / "participants.json", {"participants": []})
        participant = next((dict(item) for item in registry.get("participants", [])
                            if str(item.get("participant_id", "")) == participant_id), None)
        expected = {"player": "human_player", "dm": "human_dm"}.get(str(identity.get("role", "")))
        if not participant or not participant.get("active", True) or participant.get("participant_type") != expected:
            raise PermissionError("身份对应的 Participant 不存在、已停用或角色不匹配。")
        return participant

    def reset_password(self, username: str, password: str) -> None:
        normalized, password_hash = self.normalize_username(username), self.hash_password(password)
        with self._lock:
            data = self._users(); target = next((item for item in data["users"] if self._username_key(str(item.get("username", ""))) == self._username_key(normalized)), None)
            if not target: raise ValueError("账号不存在。")
            stamp = now_text(); target.update({"password_hash": password_hash, "password_changed_at": stamp, "updated_at": stamp}); write_json(self.users_path, data)
            self._revoke_user(str(target["user_id"]))

    def owns_participant(self, user_id: str, participant_id: str) -> bool:
        if not participant_id: return True
        user = next((item for item in self._users()["users"] if str(item.get("user_id")) == user_id), {})
        owned = {str(item.get("participant_id", "")) for item in user.get("identities", [])}
        if participant_id in owned: return True
        registry = read_json(self.root / "participants" / "participants.json", {"participants": []})
        target = next((item for item in registry.get("participants", []) if str(item.get("participant_id")) == participant_id), {})
        metadata = dict(target.get("metadata", {}))
        return str(metadata.get("created_by_dm", "")) in owned or str(metadata.get("owner_user_id", "")) == user_id

    def _revoke_user(self, user_id: str) -> None:
        sessions = self._session_data()
        for item in sessions["sessions"]:
            if str(item.get("user_id")) == user_id: item["revoked"] = True
        write_json(self.sessions_path, sessions)

    def _session_data(self) -> dict[str, Any]:
        data = read_json(self.sessions_path, {"schema_version": "trpg_auth_sessions_v1", "sessions": []}); data.setdefault("sessions", []); return data

    @staticmethod
    def _purge(data: dict[str, Any], now: float) -> None:
        data["sessions"] = [item for item in data.get("sessions", []) if not item.get("revoked") and float(item.get("expires_at", 0)) > now]

    @staticmethod
    def _token_hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()
