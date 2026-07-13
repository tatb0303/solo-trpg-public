"""Central HTTP authorization policy for Human and delegated AI principals."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .participants import ParticipantRegistry
from .storage import now_text, read_json, write_json


class AuthorizationError(PermissionError):
    code = "resource_forbidden"


class RoleForbidden(AuthorizationError):
    code = "role_forbidden"


class ResourceForbidden(AuthorizationError):
    code = "resource_forbidden"


class SessionForbidden(AuthorizationError):
    code = "session_forbidden"


class CaseOwnerRequired(AuthorizationError):
    code = "case_owner_required"


class AIDelegationInvalid(AuthorizationError):
    code = "ai_delegation_invalid"


@dataclass(frozen=True)
class Principal:
    user_id: str
    participant_id: str
    participant_type: str
    role: str
    controlled_character_ids: tuple[str, ...]
    kind: str = "human"

    @property
    def is_human_dm(self) -> bool:
        return self.kind == "human" and self.participant_type == "human_dm" and self.role == "dm"

    @property
    def is_human_player(self) -> bool:
        return self.kind == "human" and self.participant_type == "human_player" and self.role == "player"


class AuthorizationService:
    """Policy queries only; business methods remain responsible for mutations."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.participants = ParticipantRegistry(root)

    def migrate_ownership(self) -> None:
        """Idempotently attach legacy Cases/Rooms to their accountable Human DM."""
        users = read_json(self.root / "users" / "users.json", {"users": []}).get("users", [])
        owners: dict[str, tuple[str, str]] = {}
        for user in users:
            for identity in user.get("identities", []):
                if identity.get("role") == "dm":
                    owners[str(identity.get("participant_id", ""))] = (str(user.get("user_id", "")), str(identity.get("participant_id", "")))
        case_dir = self.root / "cases" / "case_runtime"
        index_path = self.root / "cases" / "cases_index.json"
        index = read_json(index_path, {"cases": []}); changed_index = False
        cases: dict[str, dict[str, Any]] = {}
        for summary in index.get("cases", []):
            case_id = str(summary.get("case_id", "")); path = case_dir / f"{case_id}.json"
            data = read_json(path, {})
            if not data: continue
            if not data.get("owner_participant_id"):
                owner = owners.get(str(data.get("created_by", "")))
                if owner: data["owner_user_id"], data["owner_participant_id"] = owner
                else: data["legacy_unowned"] = True
                write_json(path, data)
            cases[case_id] = data
            for key in ("owner_user_id", "owner_participant_id", "legacy_unowned"):
                if summary.get(key) != data.get(key): summary[key] = data.get(key); changed_index = True
        if changed_index: write_json(index_path, index)
        rooms_path = self.root / "rooms" / "session_rooms.json"
        rooms = read_json(rooms_path, {"rooms": []}); changed_rooms = False
        for room in rooms.get("rooms", []):
            case = cases.get(str(room.get("case_id", "")), {})
            cross = bool(case and (case.get("legacy_unowned") or case.get("owner_user_id") != room.get("dm_user_id")
                         or case.get("owner_participant_id") != room.get("dm_participant_id")))
            if bool(room.get("legacy_cross_owner_read_only")) != cross:
                room["legacy_cross_owner_read_only"] = cross; changed_rooms = True
        if changed_rooms: write_json(rooms_path, rooms)

    def principal(self, actor: dict[str, Any]) -> Principal:
        participant = self.participants.get(str(actor.get("participant_id", "")))
        if participant.participant_type not in {"human_dm", "human_player"}:
            raise RoleForbidden("HTTP sessions may only act as Human DM or Human Player.")
        return Principal(str(actor.get("user_id", "")), participant.participant_id,
                         participant.participant_type, str(actor.get("role", "")),
                         tuple(participant.controlled_character_ids))

    def capabilities(self, principal: Principal) -> list[str]:
        if principal.is_human_dm:
            return ["case:manage-own", "room:manage-own", "session:host-own", "ai:delegate-own",
                    "session:raw-own", "connection:view-shared"]
        if principal.is_human_player:
            return ["room:join", "character:manage-own", "action:submit-own", "session:view-filtered",
                    "message:send-session"]
        return ["public:read"]

    def require_dm(self, principal: Principal) -> None:
        if not principal.is_human_dm:
            raise RoleForbidden("Human DM role is required.")

    def require_player(self, principal: Principal) -> None:
        if not principal.is_human_player:
            raise RoleForbidden("Human Player role is required.")

    def session_state(self, session_id: str) -> dict[str, Any]:
        data = read_json(self.root / "sessions" / "runtime_sessions.json", {"sessions": []})
        state = next((x for x in data.get("sessions", []) if str(x.get("session_id")) == session_id), None)
        if state is None:
            raise ValueError(f"session not found: {session_id}")
        return state

    def require_session_member(self, principal: Principal, session_id: str) -> dict[str, Any]:
        state = self.session_state(session_id)
        if principal.participant_id not in {str(x) for x in state.get("participants", [])}:
            raise SessionForbidden("Current identity is not a member of this Session.")
        return state

    def require_session_dm(self, principal: Principal, session_id: str, *, allow_ai_mode_inspect: bool = True) -> dict[str, Any]:
        self.require_dm(principal)
        state = self.require_session_member(principal, session_id)
        room = self.room_for_session(session_id)
        if room and (room.get("dm_user_id") != principal.user_id or room.get("dm_participant_id") != principal.participant_id):
            raise SessionForbidden("Only the owning Human DM may host this Session.")
        if state.get("dm_mode") == "ai" and not allow_ai_mode_inspect:
            raise SessionForbidden("AI DM is the active host for this Session.")
        return state

    def room_for_session(self, session_id: str) -> dict[str, Any] | None:
        data = read_json(self.root / "rooms" / "session_rooms.json", {"rooms": []})
        return next((x for x in data.get("rooms", []) if str(x.get("session_id", "")) == session_id), None)

    def require_room_owner(self, principal: Principal, room_id: str, *, writable: bool = True) -> dict[str, Any]:
        self.require_dm(principal)
        data = read_json(self.root / "rooms" / "session_rooms.json", {"rooms": []})
        room = next((x for x in data.get("rooms", []) if str(x.get("room_id")) == room_id), None)
        if room is None:
            raise ValueError("Room not found.")
        if room.get("dm_user_id") != principal.user_id or room.get("dm_participant_id") != principal.participant_id:
            raise ResourceForbidden("DM cannot manage another DM's Room.")
        if writable and room.get("legacy_cross_owner_read_only"):
            raise CaseOwnerRequired("This legacy cross-owner Room is read-only; copy its Case first.")
        return room

    def case(self, case_id: str) -> dict[str, Any]:
        path = self.root / "cases" / "case_runtime" / f"{case_id}.json"
        data = read_json(path, {})
        if not data:
            raise ValueError(f"case not found: {case_id}")
        return data

    def require_case_owner(self, principal: Principal, case_id: str) -> dict[str, Any]:
        self.require_dm(principal)
        case = self.case(case_id)
        if case.get("legacy_unowned") or case.get("owner_user_id") != principal.user_id or case.get("owner_participant_id") != principal.participant_id:
            raise CaseOwnerRequired("Only the owning Human DM may access this Case resource.")
        return case

    def require_character_control(self, principal: Principal, character_id: str) -> None:
        if principal.is_human_player and character_id not in principal.controlled_character_ids:
            raise ResourceForbidden("Player may only control their bound character.")

    def require_ai_owner(self, principal: Principal, ai_id: str, expected: set[str] | None = None) -> dict[str, Any]:
        self.require_dm(principal)
        ai = self.participants.get(ai_id).to_dict()
        if ai.get("participant_type") not in (expected or {"ai_player", "ai_dm"}):
            raise AIDelegationInvalid("AI Participant type is not allowed for this operation.")
        metadata = dict(ai.get("metadata", {}))
        if metadata.get("created_by_dm") != principal.participant_id or metadata.get("active", True) is False:
            raise AIDelegationInvalid("AI Participant is inactive or owned by another DM.")
        return ai
