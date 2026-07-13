"""Minimal HTTP API and web prototype for RPG Core V11.

This layer is intentionally thin: browser requests are translated into the
existing Participant -> SessionRuntime -> ActionQueue -> GameEngine path.
"""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import mimetypes
import os
import secrets
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from TRPG_System.app.aftermath import AftermathManager
from TRPG_System.app.auth import (
    ActorMismatchError,
    AuthService,
    AuthenticationError,
    IdentityRequiredError,
)
from TRPG_System.app.authorization import (
    AIDelegationInvalid, AuthorizationError, AuthorizationService, CaseOwnerRequired,
    Principal, ResourceForbidden, RoleForbidden, SessionForbidden,
)
from TRPG_System.app.ai_provider import ProviderCatalog
from TRPG_System.app.ai_connections import ConnectionCatalog, redact_sensitive_text
from TRPG_System.app.ai_runtime import AIRuntime
from TRPG_System.app.ai_scheduler import AISessionScheduler
from TRPG_System.app.ai_dm_autonomy import AutonomousDM
from TRPG_System.app.case_manager import CaseManager
from TRPG_System.app.character_lobby import CharacterManager
from TRPG_System.app.dm_runtime import DMRuntime
from TRPG_System.app.experiences import ExperienceManager
from TRPG_System.app.game_state import GameStateService
from TRPG_System.app.lobby import LobbyService
from TRPG_System.app.session_room import SessionRoomService
from TRPG_System.app.participants import ParticipantRegistry
from TRPG_System.app.permissions import AccessContext, DM_HIDDEN, PLAYER, PUBLIC, filter_visible
from TRPG_System.app.roll_check import RollCheckService
from TRPG_System.app.rule_snapshots import RuleSnapshotStore
from TRPG_System.app.scenarios import ScenarioManager
from TRPG_System.app.session_runtime import ActionQueue, SessionRuntime
from TRPG_System.app.session_archive import SessionArchiveService
from TRPG_System.app.storage import now_text
from TRPG_System.app.ops_log import identifier_tag, log_event, redact_text, safe_exception_details
from TRPG_System.app.security import (
    InMemorySecurityState,
    LengthRequiredError,
    PayloadTooLargeError,
    RateLimitError,
    SecurityError,
    StoragePressureError,
    UnsupportedMediaTypeError,
    OriginError,
)
from TRPG_System.runtime_paths import data_root, resource_path


DEFAULT_ROOT = data_root()
WEB_ROOT = resource_path("TRPG_System/api/web")
SERVER_SERVICE_ID = "trpg-v21"
UPLOAD_PATHS = {
    "/api/lobby/resources/import-character",
    "/api/lobby/resources/import-npcs",
    "/api/lobby/resources/import-events",
}


def upload_writes_paused(path: str) -> bool:
    flag = os.environ.get("TRPG_WRITE_PAUSE_FILE", "").strip()
    return bool(flag and path in UPLOAD_PATHS and Path(flag).is_file())


def project_fingerprint(root: Path) -> str:
    return hashlib.sha256(str(root.resolve()).lower().encode("utf-8")).hexdigest()[:20]


class TRPGApi:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.auth = AuthService(root)
        self.authorization = AuthorizationService(root)
        self.authorization.migrate_ownership()
        self.runtime = SessionRuntime(root)
        self.queue = ActionQueue(self.runtime)
        self.participants = ParticipantRegistry(root)
        for missing in ConnectionCatalog(root).reconcile_missing_credentials():
            self.participants.set_connection_suspension(str(missing.get("connection_id", "")), "credential_missing")
            if missing.get("changed"):
                log_event(root, "ai.credential_missing", "warning",
                          connection_tag=identifier_tag(root, missing.get("connection_id", "")))
        self.game_state = GameStateService(root)
        self.scenarios = ScenarioManager(root)
        self.dm_runtime = DMRuntime(root)
        self.cases = CaseManager(root)
        self.rolls = RollCheckService(root)
        self.aftermath = AftermathManager(root)
        self.character_lobby = CharacterManager(root)
        self.experiences = ExperienceManager(root)
        self.lobby = LobbyService(root)
        self.rooms = SessionRoomService(root)
        self.ai_scheduler = AISessionScheduler(root)
        self.autonomous_dm = AutonomousDM(root)
        self.rule_snapshots = RuleSnapshotStore(root)
        self.action_review_lock = threading.Lock()
        self.ai_participant_lock = threading.Lock()

    def rooms_list(self) -> dict[str, Any]:
        return {"schema_version": "rpg_api_rooms_v1", "rooms": self.rooms.list_public_rooms()}

    def room_create(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {"room": self.rooms.create_room(str(payload.get("user_id", "")), str(payload.get("participant_id", "")),
            str(payload.get("title", "")), str(payload.get("description", "")), str(payload.get("case_id", "")),
            int(payload.get("max_players", 4)), bool(payload.get("public_recruiting", True)),
            str(payload.get("host_mode", "human")), str(payload.get("primary_ai_dm_id", "")))}

    def room_recruit(self, room_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"room": self.rooms.recruit(room_id, str(payload.get("user_id", "")), str(payload.get("participant_id", "")))}

    def room_visibility(self, room_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"room": self.rooms.set_public_recruiting(room_id, str(payload.get("user_id", "")),
            str(payload.get("participant_id", "")), bool(payload.get("public_recruiting", True)))}

    def room_join(self, room_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"membership": self.rooms.request_join(room_id, str(payload.get("user_id", "")), str(payload.get("participant_id", "")), str(payload.get("character_id", "")))}

    def room_requests(self, room_id: str, user_id: str, participant_id: str) -> dict[str, Any]:
        rows = self.rooms.requests(room_id, user_id, participant_id)
        connections = {str(item.get("connection_id", "")):item for item in ConnectionCatalog(self.root).list_internal()}
        safe_rows = []
        for row in rows:
            item = dict(row)
            try:
                ai = self.participants.get(str(item.get("participant_id", "")))
                if ai.participant_type == "ai_player":
                    connection = connections.get(str(dict(ai.metadata).get("provider_profile_id", "")), {})
                    item["ai_member"] = {"participant_type":"ai_player", "model_type":connection.get("preset_id", "custom"),
                                         "available":connection.get("credential_status") in {"active", "server_active"}}
            except ValueError:
                pass
            safe_rows.append(item)
        return {"requests": safe_rows}

    def room_approve(self, room_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"membership": self.rooms.approve_join(room_id, str(payload.get("user_id", "")), str(payload.get("participant_id", "")), str(payload.get("player_participant_id", "")))}

    def room_reject(self, room_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"membership": self.rooms.reject_join(room_id, str(payload.get("user_id", "")), str(payload.get("participant_id", "")), str(payload.get("player_participant_id", "")))}

    def room_start(self, room_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        result = self.rooms.start_ready_session(room_id, str(payload.get("user_id", "")), str(payload.get("participant_id", "")))
        room = dict(result.get("room", {})); session_id = str(result.get("session", {}).get("session_id", ""))
        if room.get("host_mode") == "ai":
            ai_dm_id = str(room.get("primary_ai_dm_id", "")); result["session"] = self.runtime.set_active_dm(session_id, ai_dm_id)
            self.cases.sync_events(str(room.get("case_id", "")))
            result["opening"] = self.autonomous_dm.run(session_id, {"event_id": f"opening:{session_id}", "event_type":"session_opening", "actor":ai_dm_id, "payload":{"room_id":room_id}})
            self.cases.sync_events(str(room.get("case_id", "")))
            if self.runtime._get_state(session_id).get("status") == "ended": result["lifecycle"] = self.rooms.finish_session(session_id)
        return result

    def room_adopt_ai_dm(self, room_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        user_id = str(payload.get("user_id", "")); dm_id = str(payload.get("participant_id", "")); ai_dm_id = str(payload.get("ai_dm_id", ""))
        with self.ai_participant_lock:
            activated = self._activate_ai_dm(room_id, user_id, dm_id, ai_dm_id,
                str(payload.get("operation_id", "") or f"legacy:{room_id}:{ai_dm_id}"))
        return {"schema_version":"rpg_api_ai_dm_adopt_v1", **activated, "opening":activated.get("handoff", {})}

    def rules_summary(self) -> dict[str, Any]:
        return {"schema_version":"rpg_api_rule_snapshots_v1", **self.rule_snapshots.summary()}

    def rules_import(self) -> dict[str, Any]:
        return {"schema_version":"rpg_api_rule_snapshot_import_v1", "version":self.rule_snapshots.import_defaults()}

    def ai_dm_audit(self, session_id: str, participant_id: str) -> dict[str, Any]:
        if not participant_id or not self.participants.is_dm(participant_id): raise PermissionError("DM access required")
        if participant_id not in self.runtime._get_state(session_id).get("participants", []): raise PermissionError("DM is not in Session")
        return {"schema_version":"rpg_api_ai_dm_audit_v1","records":self.autonomous_dm.records(session_id)}

    def enforce_ai_host_boundary(self, path: str, payload: dict[str, Any]) -> None:
        session_id = str(payload.get("session_id", "")); participant_id = str(payload.get("participant_id", payload.get("dm_participant_id", "")))
        if not session_id or not participant_id: return
        try: participant = self.participants.get(participant_id); state = self.runtime._get_state(session_id)
        except ValueError: return
        if participant.participant_type != "human_dm" or state.get("dm_mode") != "ai": return
        aftermath_review_paths = {
            "/api/conclusion-approve-character-update", "/api/conclusion-approve-npc-update",
            "/api/conclusion-approve-world-update", "/api/conclusion-approve-temporary-event",
            "/api/conclusion-archive-case",
        }
        if path in aftermath_review_paths and state.get("status") == "ended": return
        if path == "/api/dm/actions" and str(payload.get("action_type", "")) == "session_control" and str(payload.get("command", "")) in {"start", "pause", "end", "status"}: return
        restricted = ("/api/session/control", "/api/dm/", "/api/feedback", "/api/rolls/", "/api/checks/", "/api/luck/", "/api/conclusion")
        if path.startswith(restricted):
            raise PermissionError("AI DM is the sole host; human DM may only pause, resume, end, or inspect the Session")

    def room_mine(self, user_id: str, participant_id: str) -> dict[str, Any]:
        return {"memberships": self.rooms.my_memberships(user_id, participant_id)}

    def lobby_users(self) -> dict[str, Any]:
        return {"schema_version": "rpg_api_lobby_users_v21", "users": self.lobby.list_users()}

    def lobby_create_user(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {"schema_version": "rpg_api_lobby_user_v21", "user": self.lobby.create_user(str(payload.get("display_name", "")))}

    def lobby_identity(self, user_id: str, role: str) -> dict[str, Any]:
        return {"schema_version": "rpg_api_lobby_identity_v21", **self.lobby.identity(user_id, role)}

    def lobby_create_identity(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {"schema_version": "rpg_api_lobby_identity_v21", **self.lobby.create_identity(str(payload.get("user_id", "")), str(payload.get("role", "")))}

    def lobby_player(self, user_id: str) -> dict[str, Any]:
        return {"schema_version": "rpg_api_lobby_player_v21", **self.lobby.player_view(user_id)}

    def lobby_player_create_character(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {"schema_version": "rpg_api_lobby_player_character_v21", **self.lobby.create_character(payload)}

    def lobby_player_unbind_character(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {"schema_version": "rpg_api_lobby_player_unbind_v1", **self.lobby.unbind_character(payload)}

    def lobby_archive_session(self, payload: dict[str, Any], role: str) -> dict[str, Any]:
        return {"schema_version": "rpg_api_session_archive_v1", **self.lobby.archive_session(payload, role)}

    def lobby_delete_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        session_id = str(payload.get("session_id", ""))
        result = self.lobby.delete_session(payload)
        self.ai_scheduler.delete_session(session_id)
        return {"schema_version": "rpg_api_session_delete_v1", **result}

    def lobby_player_join_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {"schema_version": "rpg_api_lobby_player_join_v21", **self.lobby.join_session(payload)}

    def lobby_dm(self, user_id: str) -> dict[str, Any]:
        return {"schema_version": "rpg_api_lobby_dm_v21", **self.lobby.dm_view(user_id)}

    def lobby_dm_create_case(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {"schema_version": "rpg_api_lobby_dm_case_v21", "case": self.lobby.create_case(payload)}

    def lobby_dm_generate_case(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {"schema_version": "rpg_api_lobby_dm_case_generate_v1", "case": self.lobby.generate_case(payload)}

    def lobby_dm_import_case(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {"schema_version": "rpg_api_lobby_dm_case_import_v21", "case": self.lobby.import_case(payload)}

    def lobby_import_character_resource(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {"schema_version": "rpg_api_lobby_resource_v1", **self.lobby.import_character_resource(payload)}

    def lobby_import_npc_resources(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {"schema_version": "rpg_api_lobby_resource_v1", **self.lobby.import_npc_resources(payload)}

    def lobby_import_event_resources(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {"schema_version": "rpg_api_lobby_resource_v1", **self.lobby.import_event_resources(payload)}

    def lobby_create_status_resource(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {"schema_version": "rpg_api_lobby_resource_v1", **self.lobby.create_status_resource(payload)}

    def lobby_dm_start_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {"schema_version": "rpg_api_lobby_dm_session_v21", **self.lobby.start_session(payload)}

    def lobby_entry(self, user_id: str, participant_id: str, role: str, session_id: str = "") -> dict[str, Any]:
        return {"schema_version": "rpg_api_lobby_entry_v21", **self.lobby.validate_entry(user_id, participant_id, role, session_id)}

    def lobby_session_archive(self, user_id: str, participant_id: str, session_id: str) -> dict[str, Any]:
        return {"schema_version": "rpg_api_session_shared_archive_v1", "archive": SessionArchiveService(self.root).view_archive(user_id, participant_id, session_id)}

    def sessions(self) -> dict[str, Any]:
        runtime_data = self.runtime._runtime()
        runtime_by_id = {str(item.get("session_id")): item for item in runtime_data.get("sessions", [])}
        records = []
        for item in self.runtime.sessions.list_sessions():
            session_id = str(item.get("id", ""))
            runtime_state = runtime_by_id.get(session_id, {})
            records.append({**item, "runtime": self.runtime._public_state(runtime_state) if runtime_state else {}})
        return {"schema_version": "rpg_api_sessions_v11", "sessions": records}

    def session(self, session_id: str) -> dict[str, Any]:
        return {"schema_version": "rpg_api_session_v11", "session": self.runtime.load_session(session_id)}

    def control_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        session_id = str(payload.get("session_id", ""))
        command = str(payload.get("command", "status"))
        participant_id = str(payload.get("participant_id", ""))
        if command != "status":
            if not participant_id or not self.participants.is_dm(participant_id):
                raise PermissionError("only DM participants can control a Session")
            if participant_id not in self.runtime._get_state(session_id).get("participants", []):
                raise PermissionError("DM participant is not a member of this Session")
        if command == "start":
            session = self.runtime.start_session(session_id)
        elif command == "pause":
            session = self.runtime.pause_session(session_id)
        elif command == "end":
            session = self.runtime.end_session(session_id)
            self.rooms.finish_session(session_id)
        elif command == "next_turn":
            session = self.runtime.next_turn(session_id)
        else:
            session = self.runtime.load_session(session_id)
        return {"schema_version": "rpg_api_session_control_v11", "session": session}

    def participants_list(self) -> dict[str, Any]:
        participants = self.participants.list_participants()
        return {"schema_version": "rpg_api_participants_v11", "participants": participants}

    def ai_providers(self, user_id: str = "") -> dict[str, Any]:
        catalog = ProviderCatalog(self.root); connections = ConnectionCatalog(self.root).list(user_id, include_legacy=False)
        counts: dict[str, int] = {}
        for participant in self.participants.all():
            provider_id = str(dict(participant.metadata).get("provider_profile_id", ""))
            if provider_id: counts[provider_id] = counts.get(provider_id, 0) + 1
        providers = [{"provider_id":"mock","provider_type":"mock","configured":True,"model":"","name":"Mock","shared_connection":True,"bound_participant_count":counts.get("mock",0)}]
        providers.extend({"provider_id":item["connection_id"],"provider_type":"managed_connection","configured":item["verified"] and not item["suspended"],
            "model":item["model"],"name":item["name"],"shared_connection":False,"bound_participant_count":counts.get(item["connection_id"],0)} for item in connections)
        return {"schema_version": "rpg_api_ai_providers_v22", "default_provider":"mock", "providers": providers}

    def ai_available_participants(self, user_id: str, dm_participant_id: str, room_id: str) -> dict[str, Any]:
        data = self.rooms._data(); room = self.rooms._owned_room(data, room_id, user_id, dm_participant_id)
        providers = {"mock":{"provider_id":"mock","name":"Mock"}}
        for item in ConnectionCatalog(self.root).list_internal():
            if item.get("owner_user_id") == user_id or item.get("owner_type") == "server_legacy":
                providers[str(item.get("connection_id", ""))] = {"provider_id":item.get("connection_id"),"name":item.get("name","")}
        rows = []
        for participant in self.participants.all():
            metadata = dict(participant.metadata)
            if participant.participant_type not in {"ai_player", "ai_dm"} or metadata.get("created_by_dm") != dm_participant_id:
                continue
            provider_id = str(metadata.get("provider_profile_id", "")); reasons: list[str] = []
            if provider_id not in providers: reasons.append("模型连接不存在或已失效")
            conflict = self._running_ai_room(data, participant.participant_id, room_id)
            if conflict: reasons.append(f"正在运行中房间「{conflict.get('title', conflict.get('room_id', ''))}」使用")
            character_ids = list(participant.controlled_character_ids)
            if participant.participant_type == "ai_player":
                if not character_ids: reasons.append("AI Player 没有绑定角色")
                elif self._target_character_conflict(data, room_id, participant.participant_id, character_ids[0]):
                    reasons.append("绑定角色已被目标房间其他成员占用")
            memberships = []
            for membership in data.get("memberships", []):
                if membership.get("participant_id") != participant.participant_id: continue
                member_room = next((item for item in data.get("rooms", []) if item.get("room_id") == membership.get("room_id")), {})
                memberships.append({"room_id":membership.get("room_id", ""), "room_title":member_room.get("title", ""),
                    "room_status":member_room.get("status", ""), "membership_status":membership.get("status", "")})
            rows.append({"participant_id":participant.participant_id, "display_name":participant.display_name,
                "participant_type":participant.participant_type, "provider_profile_id":provider_id,
                "provider_name":providers.get(provider_id, {}).get("name", provider_id), "controlled_character_ids":character_ids,
                "memberships":memberships, "eligible":not reasons, "reason":"；".join(reasons)})
        return {"schema_version":"rpg_api_ai_available_v1", "room_id":room_id, "room_status":room.get("status", ""), "participants":rows}

    def _running_ai_room(self, data: dict[str, Any], participant_id: str, exclude_room_id: str = "") -> dict[str, Any]:
        return next((room for room in data.get("rooms", []) if room.get("room_id") != exclude_room_id
            and room.get("status") == "RUNNING" and any(m.get("room_id") == room.get("room_id")
                and m.get("participant_id") == participant_id and m.get("status") == "approved"
                for m in data.get("memberships", []))), {})

    @staticmethod
    def _target_character_conflict(data: dict[str, Any], room_id: str, participant_id: str, character_id: str) -> bool:
        return any(m.get("room_id") == room_id and m.get("participant_id") != participant_id
            and m.get("character_id") == character_id and m.get("status") == "approved" for m in data.get("memberships", []))

    def ai_presets(self) -> dict[str, Any]:
        return {"schema_version": "rpg_ai_presets_v1", "presets": ConnectionCatalog(self.root).presets()}

    def ai_connections(self) -> dict[str, Any]:
        return {"schema_version": "rpg_ai_connections_v1", "connections": ConnectionCatalog(self.root).list()}

    def owned_ai_connections(self, user_id: str) -> dict[str, Any]:
        return {"schema_version":"rpg_ai_connections_v3", "connections":ConnectionCatalog(self.root).list(user_id, include_legacy=False)}

    def copy_legacy_room_case(self, room_id: str, principal: Principal) -> dict[str, Any]:
        room = self.authorization.require_room_owner(principal, room_id, writable=False)
        if not room.get("legacy_cross_owner_read_only"):
            raise ValueError("Room does not require a legacy Case copy.")
        if room.get("case_copy_migration_id"):
            raise ResourceForbidden("Legacy Case copy has already been completed for this Room.")
        source = self.authorization.case(str(room.get("case_id", "")))
        copied = dict(source); copied.pop("case_id", None); copied.pop("legacy_unowned", None)
        copied.update({"title":f"{source.get('title', '')} (copy)", "source":"mixed",
                       "created_by":principal.participant_id, "owner_user_id":principal.user_id,
                       "owner_participant_id":principal.participant_id, "copied_from_case_id":source.get("case_id", "")})
        validation = self.cases.validate_case(copied)
        if not validation.get("valid"): raise ValueError("; ".join(validation.get("errors", [])))
        copied = validation["case"]; self.cases._save_case(copied)
        rooms = self.rooms._data(); stored = self.rooms._room(rooms, room_id)
        stored["case_copy_migration_id"] = copied["case_id"]; stored["case_copy_migrated_at"] = now_text()
        rooms.setdefault("migration_audit", []).append({"type":"legacy_case_copied", "room_id":room_id,
            "source_case_id":source.get("case_id", ""), "copied_case_id":copied["case_id"],
            "actor_participant_id":principal.participant_id, "time":now_text()})
        self.rooms._save(rooms)
        return {"schema_version":"rpg_case_copy_migration_v1", "case":copied, "room_id":room_id}

    def create_ai_connection(self, payload: dict[str, Any], user_id: str = "", *, session_id: str = "",
                             expires_at: float = 0.0) -> dict[str, Any]:
        return {"connection": ConnectionCatalog(self.root).create(payload, user_id, session_id=session_id, expires_at=expires_at)}

    def update_ai_connection(self, connection_id: str, payload: dict[str, Any], user_id: str | None = None, *,
                             session_id: str = "", expires_at: float = 0.0) -> dict[str, Any]:
        return {"connection": ConnectionCatalog(self.root).update(connection_id, payload, user_id, session_id=session_id, expires_at=expires_at)}

    def delete_ai_connection(self, connection_id: str, user_id: str | None = None) -> dict[str, Any]:
        ConnectionCatalog(self.root).delete(connection_id, [x.to_dict() for x in self.participants.all()], user_id)
        return {"deleted": True, "connection_id": connection_id}

    def clear_temporary_ai_credentials(self, user_id: str) -> int:
        affected = ConnectionCatalog(self.root).clear_temporary_credentials(user_id)
        for connection_id in affected:
            self.participants.set_connection_suspension(connection_id, "credential_missing")
        return len(affected)

    def test_ai_connection(self, connection_id: str, user_id: str = "") -> dict[str, Any]:
        import time
        catalog = ConnectionCatalog(self.root); catalog.get(connection_id, user_id or None, allow_legacy=not bool(user_id))
        started = time.perf_counter(); result = catalog.provider(connection_id, allow_unverified=True).generate({"runtime_role":"dm","request_type":"connection_test","instruction":"Return a short JSON object."})
        code = str(result.metadata.get("error_code", "")); messages = {"provider_not_configured":"API Key 未配置。","provider_timeout":"连接超时。","provider_network_error":"无法连接供应商。","provider_http_error":"供应商拒绝请求。","provider_busy":"该连接已有一个调用正在进行。","provider_rate_limited":"该连接已达到调用频率上限。","invalid_provider_response":"响应格式无法识别。"}
        detail = ""
        if code:
            try: detail = str(json.loads(result.content).get("message", ""))
            except Exception: detail = ""
        if user_id:
            http_status = int(result.metadata.get("http_status") or 0)
            catalog.mark_test_result(connection_id, user_id, not code, http_status)
            if not code: self.participants.set_connection_suspension(connection_id, "")
            elif http_status in {401,403}: self.participants.set_connection_suspension(connection_id, "credential_invalid")
        return {"connection_id": connection_id, "success": not code, "error_code": code,
            "http_status": result.metadata.get("http_status"), "elapsed_ms": round((time.perf_counter()-started)*1000),
            "retry_after":result.metadata.get("retry_after") if int(result.metadata.get("http_status") or 0) == 429 else None,
            "message": messages.get(code, "连接测试成功。" if not code else "连接测试失败。"), "detail": detail}

    def owned_ai_players(self, user_id: str) -> dict[str, Any]:
        rows = [item.to_dict() for item in self.participants.all()
                if item.participant_type == "ai_player" and dict(item.metadata).get("owner_user_id") == user_id]
        return {"schema_version":"rpg_owned_ai_players_v1", "ai_players":[self._safe_owned_ai_player(item) for item in rows]}

    def create_owned_ai_player(self, user_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        if any(key in payload for key in ("owner_user_id", "owner_type", "created_by_user", "created_by_dm")):
            raise PermissionError("AI Player ownership is derived from the authenticated Session.")
        human = self.lobby.identity(user_id, "player")["participant"]
        connection_id = str(payload.get("connection_id", ""))
        connection = ConnectionCatalog(self.root).get(connection_id, user_id, allow_legacy=False)
        if connection.get("credential_status") != "active": raise ValueError("AI connection must be tested successfully before use.")
        character_id = str(payload.get("character_id", ""))
        if character_id not in {str(x) for x in human.get("controlled_character_ids", [])}:
            raise PermissionError("Character is not controlled by this account's Player identity.")
        name = str(payload.get("display_name", "")).strip()
        if not name: raise ValueError("AI Player name is required.")
        participant = self.participants.create("ai_player", name, controlled_character_ids=[character_id], metadata={
            "provider_profile_id":connection_id,"owner_user_id":user_id,"created_by_user":user_id,"byok":True})
        return {"schema_version":"rpg_owned_ai_player_v1", "ai_player":self._safe_owned_ai_player(participant)}

    def _safe_owned_ai_player(self, item: dict[str, Any]) -> dict[str, Any]:
        metadata = dict(item.get("metadata", {}))
        connection_status = "suspended"
        try:
            connection = ConnectionCatalog(self.root).get(str(metadata.get("provider_profile_id", "")),
                                                          str(metadata.get("owner_user_id", "")), allow_legacy=False)
            if connection.get("credential_status") == "active" and not metadata.get("ai_suspended_reason"):
                connection_status = "active"
        except (ValueError, PermissionError):
            pass
        return {"participant_id":item.get("participant_id",""),"display_name":item.get("display_name",""),
            "controlled_character_ids":list(item.get("controlled_character_ids",[])),"active":bool(item.get("active",True)),
            "connection_status":connection_status}

    def request_owned_ai_join(self, room_id: str, user_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        participant_id = str(payload.get("ai_participant_id", "")); participant = self.participants.get(participant_id)
        connection_id = str(dict(participant.metadata).get("provider_profile_id", ""))
        connection = ConnectionCatalog(self.root).get(connection_id, user_id, allow_legacy=False)
        if connection.get("credential_status") != "active": raise ValueError("AI connection is not active.")
        return {"membership":self.rooms.request_ai_join(room_id, user_id, participant_id)}

    def bind_ai_provider(self, payload: dict[str, Any]) -> dict[str, Any]:
        participant = self.participants.set_ai_binding(str(payload.get("participant_id", "")), str(payload.get("provider_profile_id", "")), str(payload.get("model_override", "")))
        return {"schema_version": "rpg_api_ai_binding_v20", "participant": participant}

    def create_ai_participant(self, payload: dict[str, Any]) -> dict[str, Any]:
        user_id = str(payload.get("user_id", "")); dm_id = str(payload.get("participant_id", payload.get("dm_participant_id", ""))); room_id = str(payload.get("room_id", ""))
        operation_id = str(payload.get("operation_id", "")).strip() or secrets.token_hex(16)
        self.lobby.validate_entry(user_id, dm_id, "dm", "")
        mode = str(payload.get("mode", "create") or "create")
        if mode not in {"create", "existing"}: raise ValueError("mode must be create or existing")
        participant_type = str(payload.get("participant_type", ""))
        if participant_type not in {"ai_player", "ai_dm"}: raise ValueError("participant_type must be ai_player or ai_dm")
        name = str(payload.get("display_name", "")).strip(); provider_id = str(payload.get("provider_profile_id", "")); character_id = str(payload.get("character_id", ""))
        if mode == "create":
            if not name: raise ValueError("AI Participant name is required.")
            if provider_id != "mock":
                connection = ConnectionCatalog(self.root).get(provider_id, user_id, allow_legacy=False)
                if connection.get("credential_status") != "active": raise ValueError("AI connection must be verified and active.")
            else: ProviderCatalog(self.root).get(provider_id)
            if participant_type == "ai_player" and not character_id: raise ValueError("AI Player requires a Character.")
        with self.ai_participant_lock:
            rooms_data = self.rooms._data(); room = self.rooms._owned_room(rooms_data, room_id, user_id, dm_id)
            if room.get("status") not in {"DRAFT", "RECRUITING", "RUNNING"}: raise ValueError("AI Participant cannot join this Room state.")
            if mode == "existing":
                return self._attach_existing_ai(payload, rooms_data, room, user_id, dm_id, room_id,
                    participant_type, operation_id)
            existing = next((item.to_dict() for item in self.participants.all()
                if dict(item.metadata).get("ai_operation_id") == operation_id and dict(item.metadata).get("room_id") == room_id), None)
            if existing:
                membership = next((dict(item) for item in self.rooms._data().get("memberships", [])
                    if item.get("room_id") == room_id and item.get("participant_id") == existing.get("participant_id")), None)
                return {"schema_version":"rpg_api_ai_participant_v2", "idempotent":True, "participant":existing,
                    "session":self.runtime.load_session(str(room.get("session_id", ""))) if room.get("session_id") else {},
                    "membership":membership, "room":self.rooms.get_room(room_id, user_id, dm_id), "room_id":room_id, "handoff":{}}
            participant = self.participants.create(participant_type, name, metadata={"provider_profile_id": provider_id,
                "created_by_dm": dm_id, "owner_user_id":user_id, "ai_operation_id": operation_id, "room_id": room_id})
            participant_id = str(participant["participant_id"])
            if participant_type == "ai_player": self.participants.bind_character(participant_id, character_id)
            membership = self.rooms.add_ai_membership(room_id, user_id, dm_id, participant_id, character_id)
            session_id = str(room.get("session_id", "")); session = self.runtime.add_participant(session_id, participant_id) if session_id else {}
            handoff: dict[str, Any] = {}; room_view = self.rooms.get_room(room_id, user_id, dm_id)
            if participant_type == "ai_dm" and room.get("status") == "RUNNING":
                activated = self._activate_ai_dm(room_id, user_id, dm_id, participant_id, operation_id)
                room_view = activated["room"]; session = activated["session"]; handoff = activated["handoff"]
            elif participant_type == "ai_dm" and room.get("host_mode") == "ai" and not room.get("primary_ai_dm_id"):
                room_view = self.rooms.configure_ai_host(room_id, user_id, dm_id, participant_id)
            return {"schema_version":"rpg_api_ai_participant_v2", "idempotent":False,
                "participant":self.participants.get(participant_id).to_dict(), "session":session,
                "membership":membership, "room":room_view, "room_id":room_id, "handoff":handoff}

    def _attach_existing_ai(self, payload: dict[str, Any], data: dict[str, Any], room: dict[str, Any],
                            user_id: str, dm_id: str, room_id: str, participant_type: str,
                            operation_id: str) -> dict[str, Any]:
        participant_id = str(payload.get("existing_participant_id", ""))
        participant = self.participants.get(participant_id)
        metadata = dict(participant.metadata)
        if participant.participant_type != participant_type: raise ValueError("existing AI Participant type does not match")
        if metadata.get("created_by_dm") != dm_id: raise PermissionError("AI Participant was not created by this DM")
        ProviderCatalog(self.root).get(str(metadata.get("provider_profile_id", "")))
        conflict = self._running_ai_room(data, participant_id, room_id)
        if conflict: raise ValueError(f"AI Participant is already active in RUNNING Room: {conflict.get('title', conflict.get('room_id', ''))}")
        character_id = ""
        if participant_type == "ai_player":
            character_ids = list(participant.controlled_character_ids)
            if not character_ids: raise ValueError("existing AI Player has no controlled Character")
            character_id = str(character_ids[0])
            if self._target_character_conflict(data, room_id, participant_id, character_id):
                raise ValueError("existing AI Player Character is occupied in the target Room")
        approved = next((dict(item) for item in data.get("memberships", []) if item.get("room_id") == room_id
            and item.get("participant_id") == participant_id and item.get("status") == "approved"), None)
        session_id = str(room.get("session_id", "")); state = self.runtime._get_state(session_id) if session_id else {}
        already_active = participant_id in state.get("participants", []) if state else False
        already_host = participant_type == "ai_dm" and str(state.get("active_dm_id", "")) == participant_id
        if approved and (room.get("status") != "RUNNING" or participant_type == "ai_player" and already_active or already_host):
            return {"schema_version":"rpg_api_ai_participant_v2", "idempotent":True,
                "participant":participant.to_dict(), "session":self.runtime.load_session(session_id) if session_id else {},
                "membership":approved, "room":self.rooms.get_room(room_id, user_id, dm_id), "room_id":room_id, "handoff":{}}
        membership = approved or self.rooms.add_ai_membership(room_id, user_id, dm_id, participant_id, character_id)
        session = self.runtime.add_participant(session_id, participant_id) if session_id and not already_active else (self.runtime.load_session(session_id) if session_id else {})
        handoff: dict[str, Any] = {}; room_view = self.rooms.get_room(room_id, user_id, dm_id)
        if participant_type == "ai_dm" and room.get("status") == "RUNNING":
            activated = self._activate_ai_dm(room_id, user_id, dm_id, participant_id, operation_id)
            room_view = activated["room"]; session = activated["session"]; handoff = activated["handoff"]
        elif participant_type == "ai_dm" and room.get("host_mode") == "ai" and not room.get("primary_ai_dm_id"):
            room_view = self.rooms.configure_ai_host(room_id, user_id, dm_id, participant_id)
        return {"schema_version":"rpg_api_ai_participant_v2", "idempotent":False,
            "participant":participant.to_dict(), "session":session, "membership":membership,
            "room":room_view, "room_id":room_id, "handoff":handoff}

    def _activate_ai_dm(self, room_id: str, user_id: str, dm_id: str, ai_dm_id: str, operation_id: str) -> dict[str, Any]:
        data = self.rooms._data(); original = dict(self.rooms._owned_room(data, room_id, user_id, dm_id))
        ai_dm = self.participants.get(ai_dm_id)
        if ai_dm.participant_type != "ai_dm": raise ValueError("primary AI DM must be an ai_dm Participant")
        room = self.rooms.configure_ai_host(room_id, user_id, dm_id, ai_dm_id)
        session_id = str(room.get("session_id", ""))
        if not session_id: return {"room":room, "session":{}, "handoff":{}}
        state = self.runtime._get_state(session_id); previous_dm_id = str(state.get("active_dm_id", ""))
        if ai_dm_id not in state.get("participants", []): self.runtime.add_participant(session_id, ai_dm_id)
        session = self.runtime.set_active_dm(session_id, ai_dm_id)
        if previous_dm_id and previous_dm_id != ai_dm_id:
            try:
                previous = self.participants.get(previous_dm_id)
                if previous.participant_type == "ai_dm":
                    room = self.rooms.replace_ai_dm_membership(room_id, user_id, dm_id, previous_dm_id, ai_dm_id)
                    session = self.runtime.remove_inactive_ai_dm(session_id, previous_dm_id, ai_dm_id)
            except ValueError:
                pass
        event_id = f"handoff:{session_id}:{operation_id}"
        continuity_marker = {"continuation":True, "room_id":room_id, "previous_ai_dm_id":previous_dm_id,
            "new_ai_dm_id":ai_dm_id, "handoff_at":now_text(), "operation_id":operation_id}
        self.runtime.sessions.record(session_id, "ai_dm_handoff", continuity_marker, visibility="dm_hidden", actor=ai_dm_id)
        handoff = self.autonomous_dm.run(session_id, {"event_id":event_id, "event_type":"ai_dm_handoff",
            "actor":ai_dm_id, "payload":continuity_marker})
        if self.runtime._get_state(session_id).get("status") == "ended": self.rooms.finish_session(session_id)
        return {"room":room, "session":session, "handoff":handoff}

    def run_ai(self, payload: dict[str, Any]) -> dict[str, Any]:
        participant_id = str(payload.get("participant_id", ""))
        participant = self.participants.get(participant_id)
        runtime = AIRuntime(self.root)
        if participant.participant_type == "ai_player": return runtime.run_ai_player_turn(participant_id, str(payload.get("session_id", "")))
        if participant.participant_type == "ai_dm": return runtime.run_ai_dm_response(participant_id, str(payload.get("session_id", "")))
        raise ValueError("AI runtime only supports ai_player or ai_dm")

    def set_ai_dm_mode(self, payload: dict[str, Any]) -> dict[str, Any]:
        session = self.runtime.set_active_dm(str(payload.get("session_id", "")), str(payload.get("participant_id", "")))
        return {"schema_version": "rpg_api_ai_dm_mode_v20", "session": session}

    def test_ai_provider(self, payload: dict[str, Any]) -> dict[str, Any]:
        participant_id = str(payload.get("participant_id", ""))
        if not participant_id or not self.participants.is_dm(participant_id):
            raise PermissionError("only DM participants can test AI providers")
        provider_id = str(payload.get("provider_profile_id", ""))
        provider = ProviderCatalog(self.root).get(provider_id)
        started = time.monotonic()
        result = provider.generate({
            "schema_version": "rpg_ai_connection_test_v20",
            "runtime_role": "dm",
            "instruction": "Return a minimal valid JSON object confirming availability.",
        })
        elapsed_ms = round((time.monotonic() - started) * 1000)
        safe = result.to_dict()
        error_code = str(safe.get("metadata", {}).get("error_code", ""))
        messages = {
            "real_api_disabled": "真实 API 调用尚未启用。",
            "provider_not_configured": "AI Provider 尚未配置。",
            "provider_timeout": "网络请求超时。",
            "provider_network_error": "无法连接 AI Provider。",
            "provider_http_error": "AI Provider 拒绝了连接测试。",
            "invalid_provider_response": "模型响应格式无效。",
        }
        success = (result.provider_type == "mock") or (not bool(error_code) and not result.dry_run)
        return {
            "schema_version": "rpg_api_ai_provider_test_v20",
            "provider_id": result.provider_id,
            "configured": result.configured,
            "success": success,
            "elapsed_ms": elapsed_ms,
            "error_code": error_code,
            "message": "MockProvider 可用。" if result.provider_type == "mock" else messages.get(error_code, "连接测试成功。" if not error_code else "AI Provider 连接测试失败。"),
        }

    def system_status(self, participant_id: str = "", session_id: str = "") -> dict[str, Any]:
        sessions = self.sessions()["sessions"]
        selected_session_id = session_id or _first_runtime_session_id(sessions)
        session = self.runtime.load_session(selected_session_id) if selected_session_id else {}
        is_dm_view = bool(participant_id and self.participants.is_dm(participant_id))
        all_participants = self._session_participants(selected_session_id, "") if selected_session_id else self.participants.list_participants()
        participants = all_participants if is_dm_view else self._session_participants(selected_session_id, participant_id)
        dm = next(
            (
                item for item in all_participants
                if item.get("role_type") == "dm" or item.get("participant_type") in {"human_dm", "ai_dm"}
            ),
            {},
        )
        characters = []
        for item in participants:
            for character_id in item.get("controlled_character_ids", []):
                character = self.character_lobby.repo.load_character(str(character_id))
                if character:
                    characters.append({"participant_id": item.get("participant_id", ""), "character_id": character_id, "name": character.get("name", "")})
        case_id = str(session.get("scenario_id", ""))
        case = {}
        if case_id:
            try:
                case = self.cases.load_case(case_id, self.participants.access_context_for(participant_id) if participant_id else AccessContext())
            except Exception:
                case = {"case_id": case_id, "status": "unknown"}
        return {
            "schema_version": "rpg_api_system_status_v20",
            "current_case": {"case_id": case.get("case_id", case_id), "title": case.get("title", ""), "status": case.get("status", "")},
            "current_session": session if is_dm_view else self.runtime._public_state(session),
            "participants": participants if is_dm_view else [self._public_participant_status(item) for item in participants],
            "current_dm": dm if is_dm_view else self._public_participant_status(dm),
            "current_characters": characters,
            "runtime_status": session.get("status", "no_session"),
        }

    def context(self, participant_id: str, character_id: str = "") -> dict[str, Any]:
        return {"schema_version": "rpg_api_context_v11", **self.participants.build_context(participant_id, character_id)}

    def character_lobby_view(self, participant_id: str = "", session_id: str = "") -> dict[str, Any]:
        return {
            "schema_version": "rpg_api_character_lobby_v19",
            **self.character_lobby.list_available_characters(participant_id, session_id),
        }

    def create_player_character(self, payload: dict[str, Any]) -> dict[str, Any]:
        participant_id = str(payload.get("participant_id", ""))
        created_by = str(payload.get("created_by", "") or participant_id)
        preset = bool(payload.get("preset", False))
        character = self.character_lobby.create_player_character(payload, participant_id=participant_id, created_by=created_by, preset=preset)
        return {"schema_version": "rpg_api_character_create_v19", **character}

    def select_character(self, payload: dict[str, Any]) -> dict[str, Any]:
        result = self.character_lobby.select_character(
            str(payload.get("participant_id", "")),
            str(payload.get("character_id", "")),
            str(payload.get("session_id", "")),
        )
        return {"schema_version": "rpg_api_character_select_v19", **result}

    def bind_character(self, payload: dict[str, Any]) -> dict[str, Any]:
        result = self.character_lobby.bind_character_to_participant(
            str(payload.get("participant_id", "")),
            str(payload.get("character_id", "")),
            str(payload.get("session_id", "")),
        )
        return {"schema_version": "rpg_api_character_bind_v19", **result}

    def convert_npc_to_character(self, payload: dict[str, Any]) -> dict[str, Any]:
        result = self.character_lobby.convert_npc_to_character(
            str(payload.get("npc_id", "")),
            participant_id=str(payload.get("participant_id", "")),
            created_by=str(payload.get("created_by", "") or payload.get("participant_id", "")),
            data=dict(payload.get("character", payload)),
        )
        return {"schema_version": "rpg_api_character_convert_npc_v19", **result}

    def replay(self, session_id: str, participant_id: str) -> dict[str, Any]:
        replay = self._visible_replay(session_id, participant_id)
        return {
            "schema_version": "rpg_api_replay_v11",
            "replay": replay,
            "replay_readable": self._replay_readable(replay),
        }

    def submit_action(self, payload: dict[str, Any]) -> dict[str, Any]:
        session_id = str(payload.get("session_id", ""))
        if not session_id:
            raise ValueError("session_id is required")
        action = dict(payload.get("action") or payload)
        action["session_id"] = session_id
        action = self.participants.normalize_talent_use(action)
        state = self.runtime._get_state(session_id)
        participant_id = str(action.get("participant_id", ""))
        submitting_participant = self.participants.get(participant_id)
        if submitting_participant.participant_type in {"human_player", "ai_player"}:
            action["visibility"] = PLAYER
            action["viewers"] = list(submitting_participant.controlled_character_ids)
        action["location_snapshot"] = self.runtime.location_snapshot(session_id, participant_id)
        if str(action.get("action_type", "")) == "move_request":
            target = dict(action.get("target_location", {}) or dict(action.get("details", {})).get("target_location", {}))
            allowed = {item["location_id"]: item for item in self._session_locations(session_id, participant_id)}
            location_id = str(target.get("location_id", ""))
            if location_id not in allowed:
                raise ValueError("target location is not available in this case")
            action["target_location"] = allowed[location_id]
        human_hosted = state.get("dm_mode", "human") != "ai"
        queued = self.queue.enqueue(session_id, action, "awaiting_dm_review" if human_hosted else "queued")
        processed = {"processed": False, "message": "awaiting human DM review"} if human_hosted else self.queue.process_next(session_id)
        if not human_hosted and processed.get("result", {}).get("accepted"):
            processed_item = dict(processed.get("queue_item", {}))
            if str(action.get("action_type", "")) == "move_request":
                target = dict(action.get("target_location", {}))
                active_dm_id = str(state.get("active_dm_id", "") or "SessionRuntime")
                self.runtime.set_participant_location(
                    session_id, participant_id, str(target.get("location_id", "")),
                    str(target.get("name", "")), active_dm_id,
                )
            else:
                self._share_processed_action(session_id, processed_item)
        ai_round = {}
        participant_type = self.participants.get(participant_id).participant_type if participant_id else ""
        event = {"event_id": str(queued.get("queue_id", "")), "event_type": "player_action", "actor": participant_id,
            "payload": {"queue_id": str(queued.get("queue_id", "")), "participant_id": participant_id,
                "actor_id": str(action.get("actor_id", "")), "intent": action.get("intent", ""),
                "action_type": action.get("action_type", ""), "requested_check": dict(action.get("requested_check", {}) or action.get("check", {})),
                "location_snapshot": dict(action.get("location_snapshot", {})), "action_request": dict(action), "processed": processed}}
        if participant_type in {"human_player", "ai_player"} and state.get("dm_mode") == "ai":
            ai_round = self.autonomous_dm.run(session_id, event)
        if self.runtime._get_state(session_id).get("status") == "ended": self.rooms.finish_session(session_id)
        return {"schema_version": "rpg_api_action_submit_v11", "queued": queued, "processed": processed, "ai_round": ai_round}

    def review_action(self, payload: dict[str, Any]) -> dict[str, Any]:
        session_id = str(payload.get("session_id", ""))
        queue_id = str(payload.get("queue_id", ""))
        participant_id = str(payload.get("participant_id", ""))
        decision = str(payload.get("decision", ""))
        if not session_id or not queue_id:
            raise ValueError("session_id and queue_id are required")
        participant = self.participants.get(participant_id)
        if participant.participant_type != "human_dm":
            raise PermissionError("only a human DM can review actions")
        state = self.runtime._get_state(session_id)
        if state.get("dm_mode", "human") == "ai":
            raise PermissionError("human DM cannot review actions in AI DM mode")
        if participant_id not in state.get("participants", []):
            raise PermissionError("DM participant is not in this session")
        active_dm_id = str(state.get("active_dm_id", ""))
        if active_dm_id and active_dm_id != participant_id:
            raise PermissionError("only the active human DM can review actions")
        if decision not in {"approve", "check", "reject"}:
            raise ValueError("decision must be approve, check, or reject")
        with self.action_review_lock:
            item = self.runtime.queue_item(session_id, queue_id)
            if item.get("status") in {"processed", "rejected"}:
                return {"schema_version": "rpg_api_action_review_v22", "idempotent": True, "review": item}
            request = dict(item.get("action_request", {}))
            actor_id = str(payload.get("actor_id", "") or request.get("actor_id", ""))
            if decision == "reject":
                reason = str(payload.get("reason", "")).strip()
                if not reason:
                    raise ValueError("rejection reason is required")
                result = self.runtime.reject_action(session_id, queue_id, reason, participant_id)
                self.runtime.sessions.record(session_id, "dm_feedback", {
                    "to_participant_id": item.get("participant_id", ""), "to_actor_id": actor_id,
                    "message": reason, "related_queue_id": queue_id, "delivery": "single",
                }, visibility=PLAYER, viewers=[actor_id] if actor_id else [], actor=participant_id)
                return {"schema_version": "rpg_api_action_review_v22", "idempotent": False, "review": result}
            talent_use = bool(dict(request.get("details", {})).get("talent_use", False))
            if talent_use and decision != "check":
                raise ValueError("talent use must be resolved with a TALENT check or rejected")
            resolution: dict[str, Any] = {"type": decision, "dm_participant_id": participant_id}
            if decision == "check":
                stat = "TALENT" if talent_use else str(payload.get("stat", ""))
                if not actor_id or not stat:
                    raise ValueError("actor_id and stat are required for a check")
                check_viewers, check_location = self._check_visibility(request, actor_id)
                check = self.rolls.perform_check(
                    session_id=session_id, actor_id=actor_id, stat=stat,
                    situational_modifier=0 if talent_use else int(payload.get("situational_modifier", 0) or 0),
                    purpose=str(payload.get("purpose", "") or request.get("intent", "")),
                    visibility=str(payload.get("visibility", PLAYER) or PLAYER),
                    dm_participant_id=participant_id, queue_id=queue_id,
                    viewers=check_viewers, location_snapshot=check_location,
                )
                resolution["check"] = check
            result = self.runtime.process_action(session_id, queue_id, resolution)
            source_participant = str(item.get("participant_id", ""))
            processed_item = dict(result.get("queue_item", {}))
            processed_request = dict(processed_item.get("action_request", request))
            if result.get("result", {}).get("accepted"):
                if str(processed_request.get("action_type", "")) == "move_request":
                    target = dict(processed_request.get("target_location", {}))
                    self.runtime.set_participant_location(
                        session_id, source_participant, str(target.get("location_id", "")),
                        str(target.get("name", "")), participant_id,
                    )
                else:
                    self._share_processed_action(session_id, processed_item)
            ai_round = self.ai_scheduler.run_round(session_id, {
                "event_id": queue_id, "event_type": "reviewed_player_action", "actor": source_participant,
                "payload": {"decision": decision, "result": result.get("result", {}), "resolution": resolution},
            }) if self.participants.get(source_participant).participant_type == "human_player" else {}
            return {"schema_version": "rpg_api_action_review_v22", "idempotent": False, "review": result, "resolution": resolution, "ai_round": ai_round}

    def submit_feedback(self, payload: dict[str, Any]) -> dict[str, Any]:
        session_id = str(payload.get("session_id", ""))
        dm_participant_id = str(payload.get("participant_id", ""))
        to_participant_id = str(payload.get("to_participant_id", ""))
        to_participant_ids = [str(item) for item in payload.get("to_participant_ids", []) if str(item)]
        message = str(payload.get("message", "")).strip()
        related_queue_id = str(payload.get("related_queue_id", ""))
        if not session_id:
            raise ValueError("session_id is required")
        if not message:
            raise ValueError("feedback message is required")
        if not self.participants.is_dm(dm_participant_id):
            raise PermissionError("only DM participants can send feedback")
        state = self.runtime._get_state(session_id)
        if dm_participant_id not in state.get("participants", []):
            raise ValueError(f"DM participant is not in session: {dm_participant_id}")
        targets = self._feedback_targets(session_id, to_participant_id, to_participant_ids)
        feedback_rows = []
        for target_id in targets:
            target = self.participants.get(target_id)
            to_actor_id = str(payload.get("to_actor_id", "")) if len(targets) == 1 else ""
            to_actor_id = to_actor_id or (target.controlled_character_ids[0] if target.controlled_character_ids else "")
            self.runtime.sessions.record(
                session_id,
                "dm_feedback",
                {
                    "to_participant_id": target_id,
                    "to_actor_id": to_actor_id,
                    "message": message,
                    "related_queue_id": related_queue_id,
                    "delivery": "group" if len(targets) > 1 else "single",
                },
                visibility=PLAYER,
                viewers=[to_actor_id] if to_actor_id else [],
                actor=dm_participant_id,
            )
            feedback_rows.append(
                {
                    "session_id": session_id,
                    "from_participant_id": dm_participant_id,
                    "to_participant_id": target_id,
                    "to_actor_id": to_actor_id,
                    "message": message,
                    "related_queue_id": related_queue_id,
                }
            )
        return {
            "schema_version": "rpg_api_feedback_v11",
            "accepted": True,
            "feedback": feedback_rows,
            "ai_round": self.ai_scheduler.run_round(session_id, {"event_id": secrets.token_hex(12), "event_type": "dm_feedback", "actor": dm_participant_id, "payload": {"targets": targets, "message": message}}),
        }

    def submit_message(self, payload: dict[str, Any]) -> dict[str, Any]:
        session_id = str(payload.get("session_id", ""))
        from_participant_id = str(payload.get("participant_id", ""))
        to_participant_id = str(payload.get("to_participant_id", ""))
        message = str(payload.get("message", "")).strip()
        if not session_id:
            raise ValueError("session_id is required")
        if not message:
            raise ValueError("message is required")
        state = self.runtime._get_state(session_id)
        if from_participant_id not in state.get("participants", []):
            raise ValueError(f"sender participant is not in session: {from_participant_id}")
        if to_participant_id not in state.get("participants", []):
            raise ValueError(f"target participant is not in session: {to_participant_id}")
        sender = self.participants.get(from_participant_id)
        target = self.participants.get(to_participant_id)
        if sender.role_type != "player" or target.role_type != "player":
            raise PermissionError("player messages require player participants")
        from_actor_id = sender.controlled_character_ids[0] if sender.controlled_character_ids else ""
        to_actor_id = target.controlled_character_ids[0] if target.controlled_character_ids else ""
        viewers = [item for item in [from_actor_id, to_actor_id] if item]
        self.runtime.sessions.record(
            session_id,
            "player_message",
            {
                "from_participant_id": from_participant_id,
                "from_actor_id": from_actor_id,
                "to_participant_id": to_participant_id,
                "to_actor_id": to_actor_id,
                "message": message,
            },
            visibility=PLAYER,
            viewers=viewers,
            actor=from_participant_id,
        )
        return {
            "schema_version": "rpg_api_player_message_v11",
            "accepted": True,
            "message": {
                "session_id": session_id,
                "from_participant_id": from_participant_id,
                "from_actor_id": from_actor_id,
                "to_participant_id": to_participant_id,
                "to_actor_id": to_actor_id,
                "message": message,
            },
            "ai_round": (self.autonomous_dm.run(session_id, {"event_id": secrets.token_hex(12), "event_type": "player_message", "actor": from_participant_id, "payload": {"to_participant_id": to_participant_id, "message": message}})
                if sender.participant_type == "human_player" and state.get("dm_mode") == "ai" else
                self.ai_scheduler.run_round(session_id, {"event_id": secrets.token_hex(12), "event_type": "player_message", "actor": from_participant_id, "payload": {"to_participant_id": to_participant_id, "message": message}}) if sender.participant_type == "human_player" else {}),
        }

    def submit_dm_action(self, payload: dict[str, Any]) -> dict[str, Any]:
        session_id = str(payload.get("session_id", "")); action_type = str(payload.get("action_type", "")); participant_id = str(payload.get("participant_id", ""))
        state = self.runtime._get_state(session_id)
        participant = self.participants.get(participant_id)
        if state.get("dm_mode") == "ai" and participant.participant_type == "human_dm":
            command = str(payload.get("command", ""))
            if action_type != "session_control" or command not in {"start", "pause", "end", "status"}:
                raise PermissionError("AI DM is the sole host; human DM may only pause, resume, end, or inspect the Session")
        result = self.dm_runtime.execute(payload)
        if action_type == "session_control" and str(payload.get("command", "")) == "end":
            result["lifecycle"] = self.rooms.finish_session(session_id)
        trigger_types = {"public_narration", "player_feedback", "group_feedback", "request_player_action", "request_check"}
        ai_round = self.ai_scheduler.run_round(session_id, {"event_id": secrets.token_hex(12), "event_type": f"dm_{action_type}", "actor": participant_id, "payload": {"target_participant_id": payload.get("target_participant_id", ""), "message": payload.get("content", "")}}) if action_type in trigger_types and self.participants.get(participant_id).participant_type == "human_dm" else {}
        return {"schema_version": "rpg_api_dm_runtime_v13", **result, "ai_round": ai_round}

    def _require_dm(self, participant_id: str) -> None:
        if not participant_id or not self.participants.is_dm(participant_id):
            raise PermissionError("only DM participants can use roll/check APIs")

    def roll_d100(self, payload: dict[str, Any]) -> dict[str, Any]:
        participant_id = str(payload.get("participant_id", ""))
        self._require_dm(participant_id)
        result = self.rolls.roll_d100(
            purpose=str(payload.get("purpose", "")),
            actor=participant_id,
            session_id=str(payload.get("session_id", "")),
            visibility=str(payload.get("visibility", DM_HIDDEN) or DM_HIDDEN),
        )
        return {"schema_version": "rpg_api_roll_d100_v17", "roll": result}

    def random_status(self, payload: dict[str, Any]) -> dict[str, Any]:
        participant_id = str(payload.get("participant_id", ""))
        self._require_dm(participant_id)
        status_type = str(payload.get("status_type", ""))
        if status_type not in {"Buff", "Debuff"}:
            raise ValueError("status_type must be Buff or Debuff")
        session_id = str(payload.get("session_id", ""))
        visibility = str(payload.get("visibility", DM_HIDDEN) or DM_HIDDEN)
        if session_id:
            result = self.rolls.random_status(status_type, session_id, participant_id, visibility)
        else:
            item = self.rolls.statuses.random_by_type(status_type)
            result = {
                "schema_version": "rpg_roll_record_v17",
                "record_type": f"random_{status_type.lower()}",
                "time": now_text(),
                "status": item,
                "session_id": "",
                "actor": participant_id,
                "visibility": DM_HIDDEN,
                "random_source": "StatusDatabase.random_by_type",
            }
            self.rolls._record_random(result)
        return {"schema_version": "rpg_api_random_status_v17", "roll": result}

    def perform_check(self, payload: dict[str, Any]) -> dict[str, Any]:
        participant_id = str(payload.get("participant_id", ""))
        self._require_dm(participant_id)
        result = self.rolls.perform_check(
            session_id=str(payload.get("session_id", "")),
            actor_id=str(payload.get("actor_id", "")),
            stat=str(payload.get("stat", "")),
            situational_modifier=int(payload.get("situational_modifier", 0) or 0),
            purpose=str(payload.get("purpose", "")),
            visibility=str(payload.get("visibility", PLAYER) or PLAYER),
            dm_participant_id=participant_id,
            queue_id=str(payload.get("queue_id", "")),
        )
        return {"schema_version": "rpg_api_check_perform_v17", "check": result}

    def request_check(self, payload: dict[str, Any]) -> dict[str, Any]:
        participant_id = str(payload.get("participant_id", ""))
        self._require_dm(participant_id)
        result = self.rolls.request_check(
            session_id=str(payload.get("session_id", "")),
            target_participant_id=str(payload.get("target_participant_id", "")),
            actor_id=str(payload.get("actor_id", "")),
            stat=str(payload.get("stat", "")),
            purpose=str(payload.get("purpose", "")),
            visibility=str(payload.get("visibility", PLAYER) or PLAYER),
            dm_participant_id=participant_id,
        )
        return {"schema_version": "rpg_api_check_request_v17", "request": result}

    def pending_checks(self, participant_id: str = "", session_id: str = "") -> dict[str, Any]:
        self._require_dm(participant_id)
        return {
            "schema_version": "rpg_api_check_pending_v17",
            "pending_checks": self.rolls.pending_checks(session_id),
        }

    def _pending_action_reviews(self, session_id: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        state = self.runtime._get_state(session_id)
        for item in state.get("action_queue", []):
            if item.get("status") not in {"queued", "awaiting_dm_review"}:
                continue
            request = dict(item.get("action_request", {}))
            participant_id = str(item.get("participant_id", request.get("participant_id", "")))
            participant = self.participants.get(participant_id)
            character_ids = list(participant.controlled_character_ids)
            requested_actor = str(request.get("actor_id", ""))
            if requested_actor and requested_actor not in character_ids:
                character_ids.insert(0, requested_actor)
            characters = []
            for character_id in character_ids:
                character = self.character_lobby.repo.load_character(character_id)
                if not character:
                    continue
                stats = dict(character.get("current", {}).get("stats", {}))
                characters.append({"character_id": character_id, "name": character.get("name", ""), "stats": stats})
            rows.append({
                "queue_id": item.get("queue_id", ""), "status": "awaiting_dm_review",
                "participant_id": participant_id, "participant_name": participant.display_name,
                "actor_id": requested_actor, "intent": request.get("intent", ""),
                "action_type": request.get("action_type", ""),
                "target_location": request.get("target_location", {}),
                "requested_check": request.get("requested_check", {}) or request.get("check", {}),
                "created_at": item.get("created_at", ""), "characters": characters,
            })
        return rows

    def _session_locations(self, session_id: str, participant_id: str = "") -> list[dict[str, str]]:
        state = self.runtime._get_state(session_id)
        case_id = str(state.get("scenario_id", ""))
        if not case_id:
            return []
        try:
            case = self.cases.load_case(case_id, self.participants.access_context_for(participant_id) if participant_id else AccessContext())
        except ValueError:
            return []
        rows: list[dict[str, str]] = []
        for item in case.get("locations", []):
            location_id = str(item.get("location_id", "") or item.get("name", "")).strip()
            name = str(item.get("name", "")).strip()
            if location_id and name:
                rows.append({"location_id": location_id, "name": name})
        return rows

    def _participant_locations(self, session_id: str) -> dict[str, dict[str, str]]:
        state = self.runtime._get_state(session_id)
        return {
            str(participant_id): self.runtime.participant_location(session_id, str(participant_id))
            for participant_id in state.get("participants", [])
        }

    def _share_processed_action(self, session_id: str, queue_item: dict[str, Any]) -> None:
        request = dict(queue_item.get("action_request", {}))
        snapshot = dict(request.get("location_snapshot", {}))
        if not str(snapshot.get("location_id", "")):
            return
        viewer_actor_ids: list[str] = []
        for participant_id in snapshot.get("participant_ids", []):
            try:
                viewer_actor_ids.extend(self.participants.get(str(participant_id)).controlled_character_ids)
            except ValueError:
                continue
        self.runtime.sessions.record(session_id, "player_action_shared", {
            "queue_id": queue_item.get("queue_id", ""),
            "participant_id": queue_item.get("participant_id", request.get("participant_id", "")),
            "actor_id": request.get("actor_id", ""), "intent": request.get("intent", ""),
            "action_type": request.get("action_type", ""),
            "location": {"location_id": snapshot.get("location_id", ""), "name": snapshot.get("name", "")},
        }, visibility=PLAYER, viewers=sorted(set(viewer_actor_ids)), actor=str(queue_item.get("participant_id", "")))

    def _check_visibility(self, request: dict[str, Any], actor_id: str) -> tuple[list[str], dict[str, Any]]:
        snapshot = dict(request.get("location_snapshot", {}))
        viewer_actor_ids: list[str] = []
        for participant_id in snapshot.get("participant_ids", []):
            try:
                participant = self.participants.get(str(participant_id))
            except ValueError:
                continue
            if participant.participant_type in {"human_player", "ai_player"}:
                viewer_actor_ids.extend(participant.controlled_character_ids)
        if not viewer_actor_ids:
            viewer_actor_ids = [actor_id]
        return sorted({str(item) for item in viewer_actor_ids if str(item)}), snapshot

    def recent_rolls(self, participant_id: str = "", session_id: str = "") -> dict[str, Any]:
        include_hidden = bool(participant_id and self.participants.is_dm(participant_id))
        controlled = None if include_hidden else list(self.participants.get(participant_id).controlled_character_ids)
        return {
            "schema_version": "rpg_api_roll_recent_v17",
            "rolls": self.rolls.recent(session_id, include_hidden=include_hidden, viewer_actor_ids=controlled),
        }

    def session_luck(self, payload: dict[str, Any]) -> dict[str, Any]:
        participant_id = str(payload.get("participant_id", ""))
        self._require_dm(participant_id)
        return {
            "schema_version": "rpg_api_session_luck_v17",
            "luck": self.rolls.generate_session_luck(str(payload.get("session_id", "")), participant_id),
        }

    def luck_check(self, payload: dict[str, Any]) -> dict[str, Any]:
        participant_id = str(payload.get("participant_id", ""))
        self._require_dm(participant_id)
        return {
            "schema_version": "rpg_api_luck_check_v17",
            "check": self.rolls.luck_check(
                session_id=str(payload.get("session_id", "")),
                actor_id=str(payload.get("actor_id", "")),
                purpose=str(payload.get("purpose", "")),
                dm_participant_id=participant_id,
                visibility=str(payload.get("visibility", PLAYER) or PLAYER),
                queue_id=str(payload.get("queue_id", "")),
            ),
        }

    def dm_log(self, session_id: str = "") -> dict[str, Any]:
        return {
            "schema_version": "rpg_api_dm_log_v13",
            "dm_log": self.dm_runtime.log(session_id),
        }

    def event_runtime(self, participant_id: str = "", session_id: str = "") -> dict[str, Any]:
        if not participant_id or not self.participants.is_dm(participant_id):
            raise PermissionError("only DM participants can view event runtime data")
        access = self.participants.access_context_for(participant_id)
        session = self.runtime.load_session(session_id) if session_id else {}
        scenario_id = str(session.get("scenario_id", ""))
        definitions = self.game_state.events_runtime.definitions(access)
        if scenario_id:
            definitions = [
                item for item in definitions
                if not str(item.get("scenario_id", "")) or str(item.get("scenario_id", "")) == scenario_id
            ]
        states = self.game_state.events_runtime.event_states(access)
        active = self.game_state.events_runtime.active_events(access)
        definition_ids = {str(item.get("id", "")) for item in definitions}
        if definition_ids:
            states = [item for item in states if str(item.get("definition", {}).get("id", "")) in definition_ids]
            active = [item for item in active if str(item.get("definition", {}).get("id", "")) in definition_ids]
        return {
            "schema_version": "rpg_api_event_runtime_v16_5",
            "session_id": session_id,
            "scenario_id": scenario_id,
            "definitions": definitions,
            "active_events": active,
            "event_states": states,
            "event_effects": self.game_state.events_runtime.effects_log(access)[-20:],
        }

    def preplay_hidden_info(self, participant_id: str = "") -> dict[str, Any]:
        if not participant_id or not self.participants.is_dm(participant_id):
            raise PermissionError("only DM participants can view preplay hidden info")
        access = self.participants.access_context_for(participant_id)
        state = self.game_state.build(access)
        cases = [self.cases.load_case(str(item.get("case_id", "")), DM_HIDDEN) for item in self.cases.list_cases()]
        case_events = [event for case in cases for event in case.get("events", [])]
        case_npcs = [npc for case in cases for npc in case.get("npcs", [])]
        case_locations = [location for case in cases for location in case.get("locations", [])]
        return {
            "schema_version": "rpg_api_preplay_hidden_v21",
            "world": state.get("world", []),
            "npcs": state.get("npcs", []),
            "case_npcs": case_npcs,
            "case_locations": case_locations,
            "cases": cases,
            "events": state.get("events", []),
            "case_events": case_events,
            "event_definitions": self.game_state.events_runtime.definitions(access),
            "active_events": state.get("active_events", []),
            "event_states": self.game_state.events_runtime.event_states(access),
            "event_effects": self.game_state.events_runtime.effects_log(access)[-20:],
            "sessions": state.get("sessions", []),
            "current_scene": state.get("current_scenario", {}),
            "visibility_context": state.get("visibility_context", {}),
        }

    def cases_list(self) -> dict[str, Any]:
        keys = ("case_id", "title", "source", "status", "updated_at")
        return {"schema_version": "rpg_api_cases_v16", "cases": [{key:item.get(key, "") for key in keys} for item in self.cases.list_cases()]}

    def case_detail(self, case_id: str, participant_id: str = "", role: str = "") -> dict[str, Any]:
        visible_role = self._case_role(participant_id, role)
        access = self.participants.access_context_for(participant_id) if participant_id else AccessContext(role=visible_role)
        return {
            "schema_version": "rpg_api_case_detail_v16",
            "case": self.cases.load_case(case_id, access),
            "role": visible_role,
        }

    def create_case(self, payload: dict[str, Any]) -> dict[str, Any]:
        case = self.cases.create_case(
            title=str(payload.get("title", "")).strip(),
            source="live_human_dm",
            created_by=str(payload.get("created_by", "") or payload.get("participant_id", "") or "web_human_dm"),
            public_intro=str(payload.get("public_intro", "")),
            owner_user_id=str(payload.get("user_id", "")),
            owner_participant_id=str(payload.get("participant_id", "")),
        )
        return {"schema_version": "rpg_api_case_create_v16", "case": case}

    def import_sample_case(self, payload: dict[str, Any]) -> dict[str, Any]:
        sample = self.root / "cases" / "case_packages" / "sample_museum_case.json"
        case = self.cases.import_case_package(
            sample,
            created_by=str(payload.get("created_by", "") or payload.get("participant_id", "") or "web_human_dm"),
        )
        case["owner_user_id"] = str(payload.get("user_id", "")); case["owner_participant_id"] = str(payload.get("participant_id", ""))
        case.pop("legacy_unowned", None); self.cases._save_case(case)
        return {"schema_version": "rpg_api_case_import_sample_v16", "case": case}

    def add_case_location(self, case_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        case = self.cases.add_location(
            case_id,
            name=str(payload.get("name", "")).strip(),
            public_description=str(payload.get("public_description", "")),
            hidden_note=str(payload.get("hidden_note", "")),
            visibility=str(payload.get("visibility", PUBLIC) or PUBLIC),
        )
        return {"schema_version": "rpg_api_case_location_v16", "case": case}

    def add_case_clue(self, case_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        case = self.cases.add_clue(
            case_id,
            text=str(payload.get("text", "")).strip(),
            visibility=str(payload.get("visibility", PUBLIC) or PUBLIC),
        )
        return {"schema_version": "rpg_api_case_clue_v16", "case": case}

    def add_case_hidden(self, case_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        case = self.cases.add_hidden(
            case_id,
            text=str(payload.get("text", "")).strip(),
            created_by=str(payload.get("created_by", "") or payload.get("participant_id", "") or "web_human_dm"),
        )
        return {"schema_version": "rpg_api_case_hidden_v16", "case": case}

    def add_case_event(self, case_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        participant_id = str(payload.get("participant_id", ""))
        self._require_case_event_editor(case_id, participant_id)
        case = self.cases.add_event(
            case_id,
            name=str(payload.get("name", "")).strip(),
            visibility=str(payload.get("visibility", PUBLIC) or PUBLIC),
            description=str(payload.get("description", "")),
            viewers=[str(item) for item in payload.get("viewers", []) if str(item)],
            actor=participant_id,
        )
        return {"schema_version": "rpg_api_case_event_v16", "case": case}

    def update_case_event(self, case_id: str, event_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        participant_id = str(payload.get("participant_id", ""))
        self._require_case_event_editor(case_id, participant_id)
        case = self.cases.update_event(case_id, event_id, str(payload.get("description", "")),
            str(payload.get("visibility", PUBLIC) or PUBLIC),
            [str(item) for item in payload.get("viewers", []) if str(item)], actor=participant_id)
        return {"schema_version": "rpg_api_case_event_update_v22", "case": case}

    def _require_case_event_editor(self, case_id: str, participant_id: str) -> None:
        if not participant_id:
            raise PermissionError("Human DM participant_id is required")
        participant = self.participants.get(participant_id)
        if participant.participant_type != "human_dm":
            raise PermissionError("only Human DM can edit case events")
        case = self.cases.load_case(case_id, DM_HIDDEN)
        if str(case.get("created_by", "")) == participant_id:
            return
        session_id = str(case.get("linked_session_id", ""))
        if session_id and participant_id in self.runtime.load_session(session_id).get("participants", []):
            return
        raise PermissionError("Human DM does not own or host this case")

    def start_case(self, case_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        result = self.cases.start_case_session(
            case_id,
            title=str(payload.get("title", "")),
            participants=[str(item) for item in payload.get("participants", []) if str(item)],
            actor=str(payload.get("actor", "") or payload.get("participant_id", "") or "web_human_dm"),
        )
        return {"schema_version": "rpg_api_case_start_v16", **result}

    def case_proposals(self, case_id: str, participant_id: str = "") -> dict[str, Any]:
        if not participant_id or not self.participants.is_dm(participant_id):
            raise PermissionError("only DM participants can view AI proposals")
        case = self.cases.load_case(case_id, DM_HIDDEN)
        return {
            "schema_version": "rpg_api_case_proposals_v16",
            "case_id": case_id,
            "proposals": list(case.get("ai_proposals", [])),
        }

    def conclusion_generate(self, payload: dict[str, Any]) -> dict[str, Any]:
        session_id = str(payload.get("session_id", ""))
        participant_id = str(payload.get("participant_id", ""))
        draft = dict(payload.get("draft", payload))
        conclusion = self.aftermath.generate_conclusion(session_id, participant_id, draft)
        experience_proposals = self.experiences.create_experience_proposals(
            session_id,
            str(conclusion.get("case_id", "")),
            list(draft.get("experience_updates", draft.get("experience_proposals", [])) or []),
            participant_id,
        )
        if experience_proposals:
            conclusion["experience_proposals"] = experience_proposals
        return {"schema_version": "rpg_api_conclusion_generate_v18", "conclusion": conclusion}

    def conclusion_show(self, session_id: str, participant_id: str = "") -> dict[str, Any]:
        conclusion = self.aftermath.show_conclusion(session_id, participant_id)
        return {"schema_version": "rpg_api_conclusion_show_v18", "conclusion": conclusion}

    def conclusion_approve_character_update(self, payload: dict[str, Any]) -> dict[str, Any]:
        result = self.aftermath.approve_character_update(
            str(payload.get("session_id", "")),
            str(payload.get("proposal_id", "")),
            str(payload.get("participant_id", "")),
        )
        return {"schema_version": "rpg_api_conclusion_approve_character_v18", **result}

    def conclusion_approve_npc_update(self, payload: dict[str, Any]) -> dict[str, Any]:
        result = self.aftermath.approve_npc_update(
            str(payload.get("session_id", "")),
            str(payload.get("proposal_id", "")),
            str(payload.get("participant_id", "")),
        )
        return {"schema_version": "rpg_api_conclusion_approve_npc_v18", **result}

    def conclusion_approve_world_update(self, payload: dict[str, Any]) -> dict[str, Any]:
        result = self.aftermath.approve_world_update(
            str(payload.get("session_id", "")),
            str(payload.get("proposal_id", "")),
            str(payload.get("participant_id", "")),
        )
        return {"schema_version": "rpg_api_conclusion_approve_world_v18", **result}

    def conclusion_approve_temporary_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        result = self.aftermath.approve_temporary_event(str(payload.get("session_id", "")),
            str(payload.get("proposal_id", "")), str(payload.get("participant_id", "")))
        return {"schema_version": "rpg_api_conclusion_approve_temporary_event_v22", **result}

    def conclusion_archive_case(self, payload: dict[str, Any]) -> dict[str, Any]:
        result = self.aftermath.archive_case(str(payload.get("session_id", "")), str(payload.get("participant_id", "")))
        return {"schema_version": "rpg_api_conclusion_archive_case_v18", **result}

    def character_experiences(self, participant_id: str, character_id: str) -> dict[str, Any]:
        include_hidden = bool(participant_id and self.participants.is_dm(participant_id))
        if not include_hidden:
            participant = self.participants.get(participant_id)
            if character_id not in participant.controlled_character_ids:
                raise PermissionError("player cannot view another character's experiences")
        return {
            "schema_version": "rpg_api_character_experiences_v21",
            "character_id": character_id,
            "experiences": self.experiences.list_character_experiences(character_id, include_hidden=include_hidden),
        }

    def experience_proposals(self, participant_id: str = "", session_id: str = "") -> dict[str, Any]:
        if not participant_id or not self.participants.is_dm(participant_id):
            raise PermissionError("only DM participants can view experience proposals")
        return {
            "schema_version": "rpg_api_experience_proposals_v21",
            "session_id": session_id,
            "proposals": self.experiences.list_experience_proposals(session_id),
        }

    def experience_attach_character(self, payload: dict[str, Any]) -> dict[str, Any]:
        participant_id = str(payload.get("participant_id", ""))
        if not participant_id or not self.participants.is_dm(participant_id):
            raise PermissionError("only DM participants can attach experiences")
        link = self.experiences.attach_event_to_character(
            str(payload.get("character_id", "")),
            str(payload.get("event_id", "")),
            str(payload.get("role", "participant")),
            str(payload.get("visible_memory", "")),
            str(payload.get("hidden_memory", "")),
            dict(payload.get("impact", {})),
            str(payload.get("session_id", "")),
            str(payload.get("case_id", "")),
            participant_id,
        )
        return {"schema_version": "rpg_api_experience_attach_character_v21", "link": link}

    def experience_attach_npc(self, payload: dict[str, Any]) -> dict[str, Any]:
        participant_id = str(payload.get("participant_id", ""))
        if not participant_id or not self.participants.is_dm(participant_id):
            raise PermissionError("only DM participants can attach experiences")
        link = self.experiences.attach_event_to_npc(
            str(payload.get("npc_id", "")),
            str(payload.get("event_id", "")),
            str(payload.get("role", "participant")),
            str(payload.get("visible_memory", "")),
            str(payload.get("hidden_memory", "")),
            dict(payload.get("impact", {})),
            str(payload.get("session_id", "")),
            str(payload.get("case_id", "")),
            participant_id,
        )
        return {"schema_version": "rpg_api_experience_attach_npc_v21", "link": link}

    def experience_approve(self, payload: dict[str, Any]) -> dict[str, Any]:
        participant_id = str(payload.get("participant_id", ""))
        if not participant_id or not self.participants.is_dm(participant_id):
            raise PermissionError("only DM participants can approve experience proposals")
        result = self.experiences.approve_experience_proposal(str(payload.get("proposal_id", "")), participant_id)
        return {"schema_version": "rpg_api_experience_approve_v21", **result}

    def dashboard(self, participant_id: str = "", session_id: str = "", character_id: str = "") -> dict[str, Any]:
        participants = self.participants.list_participants()
        sessions = self.sessions()["sessions"]
        selected_session_id = session_id or _first_runtime_session_id(sessions)
        selected_participant_id = participant_id or _first_participant_id(participants)
        participant = self.participants.get(selected_participant_id) if selected_participant_id else None
        if participant and character_id and not self.participants.is_dm(selected_participant_id) and character_id not in participant.controlled_character_ids:
            raise PermissionError("player cannot select another participant's character")
        access = self.participants.access_context_for(selected_participant_id, character_id) if selected_participant_id else None
        session = self.runtime.load_session(selected_session_id) if selected_session_id else {}
        context = self.participants.build_context(selected_participant_id, character_id) if selected_participant_id else {}
        replay = self._visible_replay(selected_session_id, selected_participant_id) if selected_session_id else {"records": []}
        context = self._scoped_context(context, selected_session_id, selected_participant_id) if selected_session_id else context
        dm_state = self._scoped_state(self.game_state.build(access), selected_session_id, selected_participant_id) if access else {}
        hidden = dm_state if access and access.role == DM_HIDDEN else {}
        conclusion = self._safe_conclusion(selected_session_id, selected_participant_id) if selected_session_id else {}
        character_lobby = self.character_lobby.list_available_characters(selected_participant_id, selected_session_id) if selected_participant_id else {}
        system_status = self.system_status(selected_participant_id, selected_session_id) if selected_participant_id else {}
        experience_view = self._dashboard_experiences(selected_participant_id, selected_session_id, character_id) if selected_participant_id else {}
        return {
            "schema_version": "rpg_api_dashboard_v11",
            "session": session,
            "participant": context.get("participant", {}),
            "participants": self._session_participants(selected_session_id, selected_participant_id) if selected_session_id else participants,
            "sessions": sessions,
            "current_scene": self.scenarios.current(access) if access else {},
            "context": context.get("context", {}),
            "replay": replay,
            "replay_readable": self._replay_readable(replay) if selected_session_id else [],
            "action_history": self._action_history(selected_session_id, selected_participant_id) if selected_session_id else [],
            "action_history_readable": self._action_history_readable(selected_session_id, selected_participant_id) if selected_session_id else [],
            "feedback": self._feedback_messages(selected_session_id, selected_participant_id) if selected_session_id else [],
            "feedback_targets": self._feedback_target_options(selected_session_id, selected_participant_id) if selected_session_id else [],
            "ai_trigger_records": self.ai_scheduler.records(selected_session_id) if selected_session_id and self.participants.is_dm(selected_participant_id) else [],
            "ai_dm_autonomy": self.autonomous_dm.records(selected_session_id) if selected_session_id and self.participants.is_dm(selected_participant_id) else [],
            "player_messages": self._player_messages(selected_session_id, selected_participant_id) if selected_session_id else [],
            "message_targets": self._message_targets(selected_session_id, selected_participant_id) if selected_session_id else [],
            "dm_log": self.dm_runtime.log(selected_session_id) if selected_session_id and access and access.role == DM_HIDDEN else [],
            "pending_checks": self.rolls.pending_checks(selected_session_id) if selected_session_id and access and access.role == DM_HIDDEN else [],
            "pending_action_reviews": self._pending_action_reviews(selected_session_id) if selected_session_id and access and access.role == DM_HIDDEN else [],
            "recent_rolls": self.rolls.recent(selected_session_id,
                include_hidden=bool(access and access.role == DM_HIDDEN),
                viewer_actor_ids=None if access and access.role == DM_HIDDEN else list(context.get("participant", {}).get("controlled_character_ids", []))) if selected_session_id else [],
            "conclusion": conclusion,
            "character_lobby": character_lobby,
            "experiences": experience_view,
            "system_status": system_status,
            "hidden": hidden,
            "participant_location": self.runtime.participant_location(selected_session_id, selected_participant_id) if selected_session_id else {},
            "participant_locations": self._participant_locations(selected_session_id) if selected_session_id and access and access.role == DM_HIDDEN else {},
            "available_locations": self._session_locations(selected_session_id, selected_participant_id) if selected_session_id else [],
        }

    def _case_role(self, participant_id: str = "", role: str = "") -> str:
        if role in {PUBLIC, PLAYER, DM_HIDDEN}:
            if role == DM_HIDDEN and (not participant_id or not self.participants.is_dm(participant_id)):
                raise PermissionError("only DM participants can view dm_hidden case data")
            return role
        if participant_id:
            return DM_HIDDEN if self.participants.is_dm(participant_id) else PLAYER
        return PUBLIC

    def _safe_conclusion(self, session_id: str, participant_id: str) -> dict[str, Any]:
        try:
            return self.aftermath.show_conclusion(session_id, participant_id)
        except Exception:
            return {}

    def _public_participant_status(self, item: dict[str, Any]) -> dict[str, Any]:
        if not item:
            return {}
        return {
            "participant_id": item.get("participant_id", ""),
            "participant_type": item.get("participant_type", ""),
            "role_type": item.get("role_type", ""),
            "display_name": item.get("display_name", ""),
            "active": bool(item.get("active", True)),
        }

    def _dashboard_experiences(self, participant_id: str, session_id: str, selected_character_id: str = "") -> dict[str, Any]:
        try:
            is_dm = self.participants.is_dm(participant_id)
            if is_dm:
                return {
                    "is_dm": True,
                    "proposals": self.experiences.list_experience_proposals(session_id),
                    "dm_context": self.experiences.ai_dm_context(),
                }
            participant = self.participants.get(participant_id)
            character_id = selected_character_id or (participant.controlled_character_ids[0] if participant.controlled_character_ids else "")
            return {
                "is_dm": False,
                "character_id": character_id,
                "experiences": self.experiences.list_character_experiences(character_id, include_hidden=False) if character_id else [],
            }
        except Exception as exc:
            return {"error": str(exc)}

    def _replay_with_actions(self, session_id: str) -> dict[str, Any]:
        replay = self.runtime.replay(session_id)
        existing = {
            (str(item.get("time", "")), str(item.get("type", "")), str(item.get("actor", "")))
            for item in replay.get("records", [])
        }
        dm_replay_types = {
            "dm_public_narration",
            "dm_private_note",
            "dm_check_request",
            "dm_check_result",
            "dm_player_action_request",
            "dm_event_proposal",
            "dm_event_triggered",
            "dm_event_resolved",
            "dm_session_control",
            "roll_d100",
            "check_result",
            "luck_check_result",
            "luck_check_summary",
            "session_luck_generated",
            "random_buff",
            "random_debuff",
        }
        for item in self.runtime.sessions.read_session(session_id):
            key = (str(item.get("time", "")), str(item.get("entry_type", "")), str(item.get("actor", "")))
            if item.get("entry_type") in dm_replay_types and key not in existing:
                replay.setdefault("records", []).append(
                    {
                        "time": item.get("time", ""),
                        "type": item.get("entry_type", ""),
                        "actor": item.get("actor", ""),
                        "visibility": item.get("visibility", ""),
                        "viewers": item.get("viewers", []),
                        "payload": item.get("payload", {}),
                    }
                )
        action_by_queue_id = {
            str(item.get("queue_id", "")): item
            for item in self.runtime._get_state(session_id).get("action_queue", [])
            if item.get("queue_id")
        }
        for record in replay.get("records", []):
            payload = record.get("payload", {})
            queue_id = str(payload.get("queue_id", ""))
            queue_item = action_by_queue_id.get(queue_id)
            if queue_item and "action_request" not in payload:
                payload["action_request"] = queue_item.get("action_request", {})
                payload["queue_status"] = queue_item.get("status", "")
                payload["result"] = queue_item.get("result")
        return replay

    def _visible_replay(self, session_id: str, participant_id: str) -> dict[str, Any]:
        if not participant_id:
            raise ValueError("participant_id is required")
        state = self.runtime._get_state(session_id)
        if participant_id not in state.get("participants", []):
            raise PermissionError(f"participant is not in session: {participant_id}")
        replay = self._replay_with_actions(session_id)
        access = self.participants.access_context_for(participant_id)
        return {**replay, "records": filter_visible(replay.get("records", []), access)}

    def _action_history(self, session_id: str, participant_id: str = "") -> list[dict[str, Any]]:
        state = self.runtime._get_state(session_id)
        is_dm = bool(participant_id and self.participants.is_dm(participant_id))
        rows: list[dict[str, Any]] = []
        for item in state.get("action_queue", []):
            request = dict(item.get("action_request", {}))
            if participant_id and not is_dm and str(request.get("participant_id", "")) != participant_id:
                continue
            result = item.get("result") or {}
            rows.append(
                {
                    "queue_id": item.get("queue_id", ""),
                    "status": item.get("status", ""),
                    "participant_id": item.get("participant_id", request.get("participant_id", "")),
                    "actor_id": request.get("actor_id", ""),
                    "action_type": request.get("action_type", ""),
                    "intent": request.get("intent", ""),
                    "purpose": request.get("purpose", "") or dict(request.get("details", {})).get("purpose", ""),
                    "requested_check": request.get("requested_check", {}) or request.get("check", {}),
                    "created_at": item.get("created_at", ""),
                    "processed_at": item.get("processed_at", ""),
                    "accepted": result.get("accepted") if isinstance(result, dict) else None,
                    "reason_code": result.get("reason_code", "") if isinstance(result, dict) else "",
                }
            )
        return rows

    def _action_history_readable(self, session_id: str, participant_id: str = "") -> list[dict[str, str]]:
        return [
            {
                "time": item.get("processed_at") or item.get("created_at", ""),
                "summary": self._action_summary(item),
            }
            for item in self._action_history(session_id, participant_id)
        ]

    def _replay_readable(self, replay: dict[str, Any]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        semantic_types = {
            "runtime_session_created", "runtime_session_started", "runtime_session_paused", "runtime_session_ended",
            "runtime_action_queued", "runtime_action_rejected", "runtime_turn_advanced",
            "dm_public_narration", "dm_feedback", "dm_event_triggered", "dm_event_resolved",
            "event_triggered", "check_result", "luck_check_result", "luck_check_summary",
            "random_buff", "random_debuff", "session_luck_generated",
            "player_location_changed", "player_action_shared",
        }
        indexed = list(enumerate(replay.get("records", [])))
        indexed.sort(key=lambda pair: (str(pair[1].get("time", "")), pair[0]))
        for source_index, record in indexed:
            if str(record.get("type", "")) not in semantic_types:
                continue
            rows.append({
                "time": str(record.get("time", "")), "summary": self._record_summary(record),
                "type": str(record.get("type", "")), "source_index": source_index, "audit": record,
            })
        return rows

    def _record_summary(self, record: dict[str, Any]) -> str:
        record_type = str(record.get("type", ""))
        actor = str(record.get("actor", ""))
        payload = dict(record.get("payload", {}))
        if record_type == "runtime_action_rejected":
            return f"DM 驳回行动：{payload.get('reason', '')}"
        if record_type in {"check_result", "luck_check_result", "luck_check_summary"}:
            threshold = payload.get("threshold", {}) if isinstance(payload.get("threshold"), dict) else {}
            roll = payload.get("roll", {}) if isinstance(payload.get("roll"), dict) else {}
            classification = payload.get("classification", {}) if isinstance(payload.get("classification"), dict) else {}
            return f"判定 {payload.get('actor_id', '')} {payload.get('stat', '')}：D100={roll.get('result', '—')} / 阈值={threshold.get('final_threshold', '隐藏')} / {classification.get('outcome', '')}"
        action = dict(payload.get("action_request", {}))
        intent = str(action.get("intent", "") or payload.get("intent", ""))
        participant_id = str(action.get("participant_id", "") or payload.get("participant_id", "") or actor)
        participant_name = self._participant_label(participant_id)
        if record_type == "dm_public_narration":
            return f"DM：公开叙事：{payload.get('message', '')}"
        if record_type == "player_location_changed":
            location = dict(payload.get("location", {}))
            return f"{self._participant_label(str(payload.get('participant_id', '')))} 移动到：{location.get('name', '')}"
        if record_type == "player_action_shared":
            return f"{self._participant_label(str(payload.get('participant_id', '')))} 行动：{payload.get('intent', '')}"
        if record_type == "dm_check_request":
            requested = payload.get("requested_check", {})
            stat = requested.get("stat", "") if isinstance(requested, dict) else ""
            return f"DM：请求判定{f'：{stat}' if stat else ''} {payload.get('message', '')}".strip()
        if record_type == "dm_check_result":
            return f"DM：提交判定结果：{payload.get('message', '')}"
        if record_type == "dm_player_action_request":
            return f"DM：请求玩家行动：{payload.get('message', '')}"
        if record_type == "dm_event_proposal":
            return f"AI DM Proposal：{payload.get('proposal', '')}"
        if record_type == "dm_event_triggered":
            return f"DM：触发事件 {payload.get('event_id', '')}"
        if record_type == "dm_event_resolved":
            return f"DM：结束事件 {payload.get('event_id', '')}"
        if record_type == "dm_session_control":
            return f"DM：Session 控制 {payload.get('command', '')}"
        if record_type == "runtime_action_queued":
            suffix = f"：{intent}" if intent else ""
            return f"{participant_name} 提交行动{suffix}；系统：行动进入队列"
        if record_type == "runtime_action_processed":
            status = "行动已处理" if payload.get("accepted") else "行动被拒绝"
            reason = str(payload.get("reason_code", ""))
            return f"GameEngine：{status}{f'（{reason}）' if reason else ''}"
        if record_type == "action_received":
            suffix = f"：{intent}" if intent else ""
            return f"GameEngine：收到行动{suffix}"
        if record_type == "action_completed":
            return "GameEngine：行动已完成"
        if record_type == "event_triggered":
            event_name = self._event_name(payload)
            return f"EventEngine：事件 {event_name} 被触发"
        if record_type == "runtime_turn_advanced":
            current_turn = self._participant_label(str(payload.get("current_turn", "")))
            return f"系统：回合推进到 {current_turn}"
        if record_type == "runtime_session_started":
            return "系统：Session 已启动"
        if record_type == "runtime_session_created":
            return "系统：Session 已创建"
        return f"{actor or '系统'}：{record_type}"

    def _action_summary(self, item: dict[str, Any]) -> str:
        participant = self._participant_label(str(item.get("participant_id", "")))
        intent = str(item.get("intent", "")) or "未填写行动"
        purpose = str(item.get("purpose", ""))
        check_text = self._check_text(dict(item.get("requested_check", {}) or {}))
        status = "已处理" if item.get("accepted") is True else item.get("status", "")
        if item.get("accepted") is False:
            status = f"被拒绝 {item.get('reason_code', '')}".strip()
        extras = [text for text in [f"目的：{purpose}" if purpose else "", check_text] if text]
        extra_text = f"（{'；'.join(extras)}）" if extras else ""
        return f"{participant} 提交行动：{intent}{extra_text} - {status}"

    def _check_text(self, check: dict[str, Any]) -> str:
        stat = str(check.get("stat", ""))
        requested = bool(check.get("requested") or stat)
        if not requested:
            return "请求判定：无"
        return f"请求判定：{stat or '未指定'}"

    def _event_name(self, payload: dict[str, Any]) -> str:
        definition = payload.get("definition", {}) if isinstance(payload.get("definition"), dict) else {}
        return str(definition.get("name") or definition.get("title") or definition.get("id") or payload.get("event_id") or "Unknown Event")

    def _participant_label(self, participant_id: str) -> str:
        if not participant_id:
            return "系统"
        try:
            participant = self.participants.get(participant_id)
            return participant.display_name or participant.participant_id
        except Exception:
            return participant_id

    def _feedback_messages(self, session_id: str, participant_id: str) -> list[dict[str, Any]]:
        if not participant_id:
            return []
        is_dm = self.participants.is_dm(participant_id)
        participant = self.participants.get(participant_id)
        controlled = set(participant.controlled_character_ids)
        rows: list[dict[str, Any]] = []
        for item in self.runtime.sessions.read_session(session_id):
            if item.get("entry_type") != "dm_feedback":
                continue
            payload = dict(item.get("payload", {}))
            if not is_dm:
                visible = (
                    payload.get("to_participant_id") == participant_id
                    or payload.get("to_actor_id") in controlled
                    or any(viewer in controlled for viewer in item.get("viewers", []))
                )
                if not visible:
                    continue
            rows.append(
                {
                    "time": item.get("time", ""),
                    "from_participant_id": item.get("actor", ""),
                    "to_participant_id": payload.get("to_participant_id", ""),
                    "to_actor_id": payload.get("to_actor_id", ""),
                    "message": payload.get("message", ""),
                    "related_queue_id": payload.get("related_queue_id", ""),
                }
            )
        return rows

    def _feedback_targets(self, session_id: str, to_participant_id: str, to_participant_ids: list[str]) -> list[str]:
        session_participant_ids = {str(item) for item in self.runtime._get_state(session_id).get("participants", [])}
        if to_participant_id in {"__all__", "all", "*", "__all_with_ai__"}:
            allowed_types = {"human_player", "ai_player"} if to_participant_id == "__all_with_ai__" else {"human_player"}
            targets = [
                item.get("participant_id", "")
                for item in self._session_participants(session_id, "")
                if item.get("participant_type") in allowed_types
            ]
        else:
            targets = list(to_participant_ids or ([to_participant_id] if to_participant_id else []))
        normalized = []
        for target_id in targets:
            if target_id not in session_participant_ids:
                raise ValueError(f"target participant is not in session: {target_id}")
            if self.participants.get(target_id).participant_type not in {"human_player", "ai_player"}:
                raise PermissionError(f"DM feedback target must be a player participant: {target_id}")
            if target_id not in normalized:
                normalized.append(target_id)
        if not normalized:
            raise ValueError("at least one target player is required")
        return normalized

    def _feedback_target_options(self, session_id: str, viewer_participant_id: str = "") -> list[dict[str, Any]]:
        if not viewer_participant_id or not self.participants.is_dm(viewer_participant_id):
            return []
        return [
            item
            for item in self._session_participants(session_id, "")
            if item.get("participant_type") in {"human_player", "ai_player"}
        ]

    def _player_messages(self, session_id: str, participant_id: str) -> list[dict[str, Any]]:
        if not participant_id:
            return []
        is_dm = self.participants.is_dm(participant_id)
        participant = self.participants.get(participant_id)
        controlled = set(participant.controlled_character_ids)
        rows: list[dict[str, Any]] = []
        for item in self.runtime.sessions.read_session(session_id):
            if item.get("entry_type") != "player_message":
                continue
            payload = dict(item.get("payload", {}))
            if not is_dm:
                visible = (
                    payload.get("from_participant_id") == participant_id
                    or payload.get("to_participant_id") == participant_id
                    or payload.get("from_actor_id") in controlled
                    or payload.get("to_actor_id") in controlled
                )
                if not visible:
                    continue
            rows.append(
                {
                    "time": item.get("time", ""),
                    "from_participant_id": payload.get("from_participant_id", ""),
                    "from_actor_id": payload.get("from_actor_id", ""),
                    "to_participant_id": payload.get("to_participant_id", ""),
                    "to_actor_id": payload.get("to_actor_id", ""),
                    "message": payload.get("message", ""),
                }
            )
        return rows

    def _message_targets(self, session_id: str, participant_id: str) -> list[dict[str, Any]]:
        if not participant_id or self.participants.is_dm(participant_id):
            return []
        targets = []
        for item in self._session_participants(session_id, ""):
            if item.get("participant_id") == participant_id:
                continue
            if item.get("participant_type") == "human_player":
                targets.append(item)
        return targets

    def _session_participants(self, session_id: str, viewer_participant_id: str = "") -> list[dict[str, Any]]:
        if not session_id:
            return []
        state = self.runtime._get_state(session_id)
        ids = set(state.get("participants", []))
        if viewer_participant_id and not self.participants.is_dm(viewer_participant_id):
            ids = {viewer_participant_id}
        return [item for item in self.participants.list_participants() if item.get("participant_id") in ids]

    def _session_character_ids(self, session_id: str, viewer_participant_id: str = "") -> set[str]:
        ids: set[str] = set()
        for participant in self._session_participants(session_id, viewer_participant_id):
            ids.update(str(item) for item in participant.get("controlled_character_ids", []) if str(item))
        return ids

    def _scoped_context(self, context: dict[str, Any], session_id: str, participant_id: str) -> dict[str, Any]:
        wrapped = dict(context)
        inner = dict(wrapped.get("context", {}))
        if "visible_state" in inner:
            inner["visible_state"] = self._scoped_state(dict(inner.get("visible_state", {})), session_id, participant_id)
        wrapped["context"] = inner
        return wrapped

    def _scoped_state(self, state: dict[str, Any], session_id: str, participant_id: str) -> dict[str, Any]:
        scoped = dict(state)
        access = self.participants.access_context_for(participant_id) if participant_id else None
        allowed_character_ids = self._session_character_ids(session_id, participant_id)
        if allowed_character_ids and isinstance(scoped.get("characters"), list):
            scoped["characters"] = [
                item for item in scoped.get("characters", [])
                if str(item.get("id", "")) in allowed_character_ids
            ]
        if isinstance(scoped.get("npcs"), list):
            if not (access and access.role == DM_HIDDEN):
                allowed_npc_ids = self._session_npc_ids(session_id, dm=False)
                scoped["npcs"] = [
                    item for item in scoped.get("npcs", [])
                    if str(item.get("id", "")) in allowed_npc_ids
                ]
        if isinstance(scoped.get("sessions"), list):
            scoped["sessions"] = [
                item for item in scoped.get("sessions", [])
                if str(item.get("id", "")) == str(session_id)
            ]
        return scoped

    def _session_npc_ids(self, session_id: str, dm: bool = False) -> set[str]:
        state = self.runtime._get_state(session_id)
        scenario_id = str(state.get("scenario_id", ""))
        current = self.scenarios.current()
        scene_state = current.get("scene_state", {}) if str(current.get("case_id", "")) == scenario_id else {}
        keys = ["known_npc_ids", "visible_npc_ids"]
        if dm:
            keys.extend(["dm_npc_ids", "hidden_npc_ids"])
        result: set[str] = set()
        for key in keys:
                result.update(str(item) for item in scene_state.get(key, []) if str(item))
        return result

class TRPGRequestHandler(BaseHTTPRequestHandler):
    api: TRPGApi
    security_state: InMemorySecurityState

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        try:
            self._limit_request(parsed.path, "GET")
            if _is_local_admin_path(parsed.path):
                self._json({"error":"not_found"}, status=404)
            elif parsed.path == "/":
                self._redirect("/lobby")
            elif parsed.path == "/lobby":
                self._static(f"{parsed.path.strip('/')}.html")
            elif parsed.path.startswith("/static/"):
                self._static(parsed.path.removeprefix("/static/"))
            elif parsed.path == "/api/server/status":
                self._json(self._server_status())
            elif parsed.path == "/api/auth/me":
                context = self._require_auth()
                if context.get("active_participant"):
                    principal = self.api.authorization.principal(self.api.auth.require_actor(context))
                    context["capabilities"] = self.api.authorization.capabilities(principal)
                self._json({"schema_version": "trpg_auth_me_v1", **context})
            elif parsed.path == "/api/auth/legacy-claim":
                self._require_localhost()
                users = self.api.auth.legacy_users()
                self._json({"schema_version": "trpg_legacy_claim_v1", "users": users, "enabled": bool(users)})
            elif parsed.path in {"/player", "/dm"}:
                try: self._require_auth()
                except AuthenticationError: self._redirect("/lobby"); return
                self._static(f"{parsed.path.strip('/')}.html")
            else:
                context = self._require_auth()
                if parsed.path != "/api/lobby/identity":
                    actor = self.api.auth.require_actor(context)
                    self._normalize_query_actor(query, actor)
                    self._require_get_role(parsed.path, actor)
                self._authenticated_get(parsed, query, context)
        except Exception as exc:
            self._error(exc)

    def _authenticated_get(self, parsed: Any, query: dict[str, list[str]], context: dict[str, Any]) -> None:
        self._authorize_read(parsed.path, query, self._principal(context))
        if parsed.path == "/api/sessions":
            self._json(self._visible_sessions(context))
        elif parsed.path == "/api/session":
            session_id = _query(query, "session_id"); principal = self._principal(context)
            self.api.authorization.require_session_dm(principal, session_id); self._json(self.api.session(session_id))
        elif parsed.path == "/api/participants":
            self._json(self._visible_participants(context))
        elif parsed.path == "/api/rules/snapshots":
            self._json(self.api.rules_summary())
        elif parsed.path == "/api/ai/dm-audit":
            self._json(self.api.ai_dm_audit(_query(query, "session_id"), _query(query, "participant_id")))
        elif parsed.path == "/api/lobby/users":
            self._json({"schema_version": "rpg_api_lobby_users_auth_v1", "users": [context["user"]]})
        elif parsed.path == "/api/lobby/identity":
            self._json(self.api.lobby_identity(context["user"]["user_id"], _query(query, "role")))
        elif parsed.path == "/api/lobby/player":
            self._json(self.api.lobby_player(context["user"]["user_id"]))
        elif parsed.path == "/api/lobby/dm":
            self._json(self.api.lobby_dm(context["user"]["user_id"]))
        elif parsed.path == "/api/lobby/entry":
            self._json(self.api.lobby_entry(context["user"]["user_id"], _query(query, "participant_id"), _query(query, "role"), _query(query, "session_id", "")))
        elif parsed.path == "/api/lobby/session-archive":
            self._json(self.api.lobby_session_archive(context["user"]["user_id"], _query(query, "participant_id"), _query(query, "session_id")))
        elif parsed.path == "/api/rooms": self._json(self.api.rooms_list())
        elif parsed.path == "/api/rooms/mine": self._json(self.api.room_mine(context["user"]["user_id"], _query(query, "participant_id")))
        elif parsed.path.startswith("/api/rooms/") and parsed.path.endswith("/requests"):
            parts = _path_parts(parsed.path); self._json(self.api.room_requests(parts[2], context["user"]["user_id"], _query(query, "participant_id")))
        elif parsed.path == "/api/ai/providers": self._require_dm_context(context); self._json(self.api.ai_providers(str(context["user"]["user_id"])))
        elif parsed.path == "/api/ai/participants/available": self._json(self.api.ai_available_participants(context["user"]["user_id"], _query(query, "participant_id"), _query(query, "room_id")))
        elif parsed.path == "/api/ai/presets": self._json(self.api.ai_presets())
        elif parsed.path == "/api/ai/connections": self._json(self.api.owned_ai_connections(str(context["user"]["user_id"])))
        elif parsed.path == "/api/ai/players": self._json(self.api.owned_ai_players(str(context["user"]["user_id"])))
        elif parsed.path == "/api/system/status": self._json(self.api.system_status(_query(query, "participant_id", ""), _query(query, "session_id", "")))
        elif parsed.path == "/api/context": self._json(self.api.context(_query(query, "participant_id"), _query(query, "character_id", "")))
        elif parsed.path == "/api/characters/lobby": self._json(self.api.character_lobby_view(_query(query, "participant_id", ""), _query(query, "session_id", "")))
        elif parsed.path == "/api/experiences/character": self._json(self.api.character_experiences(_query(query, "participant_id", ""), _query(query, "character_id", "")))
        elif parsed.path == "/api/experiences/proposals": self._json(self.api.experience_proposals(_query(query, "participant_id", ""), _query(query, "session_id", "")))
        elif parsed.path == "/api/replay": self._json(self.api.replay(_query(query, "session_id"), _query(query, "participant_id")))
        elif parsed.path == "/api/dashboard": self._json(self.api.dashboard(_query(query, "participant_id", ""), _query(query, "session_id", ""), _query(query, "character_id", "")))
        elif parsed.path == "/api/conclusion-show": self._json(self.api.conclusion_show(_query(query, "session_id"), _query(query, "participant_id", "")))
        elif parsed.path == "/api/dm/log":
            participant_id = _query(query, "participant_id"); self._require_owned_dm(context, participant_id); self._json(self.api.dm_log(_query(query, "session_id", "")))
        elif parsed.path == "/api/events/runtime": self._json(self.api.event_runtime(_query(query, "participant_id", ""), _query(query, "session_id", "")))
        elif parsed.path == "/api/preplay/hidden": self._json(self.api.preplay_hidden_info(_query(query, "participant_id", "")))
        elif parsed.path == "/api/rolls/recent": self._json(self.api.recent_rolls(_query(query, "participant_id", ""), _query(query, "session_id", "")))
        elif parsed.path == "/api/checks/pending": self._json(self.api.pending_checks(_query(query, "participant_id", ""), _query(query, "session_id", "")))
        elif parsed.path == "/api/cases": self._json(self.api.cases_list())
        elif parsed.path.startswith("/api/cases/"):
            parts = _path_parts(parsed.path)
            principal = self._principal(context)
            if len(parts) == 3:
                if principal.is_human_dm: self.api.authorization.require_case_owner(principal, parts[2])
                self._json(self.api.case_detail(parts[2], _query(query, "participant_id", ""), _query(query, "role", "")))
            elif len(parts) == 4 and parts[3] == "proposals":
                self.api.authorization.require_case_owner(principal, parts[2]); self._json(self.api.case_proposals(parts[2], _query(query, "participant_id", "")))
            else: self._json({"error": "not_found", "path": parsed.path}, status=404)
        else: self._json({"error": "not_found", "path": parsed.path}, status=404)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        try:
            self._limit_request(parsed.path, "POST")
            if _is_local_admin_path(parsed.path):
                self._json({"error":"not_found"}, status=404); return
            self._require_same_origin()
            payload = self._read_json(parsed.path)
            if parsed.path in {"/api/auth/register", "/api/auth/login", "/api/auth/legacy-claim"}:
                if parsed.path == "/api/auth/register":
                    client_ip = self._client_ip()
                    self.security_state.check(f"register-attempt:{client_ip}", self._limit("register_attempts_per_hour"), 3600)
                    registration_key = f"register:{client_ip}"
                    self.security_state.check(registration_key, self._limit("register_per_hour"), 3600)
                    try:
                        user = self.api.auth.register(str(payload.get("username", "")), str(payload.get("display_name", "")), str(payload.get("password", "")))
                    except Exception:
                        self.security_state.refund(registration_key)
                        raise
                    authenticated, token, csrf = self.api.auth.login(str(user.get("username", "")), str(payload.get("password", "")))
                    self.security_state.record_login_success(self._login_key(str(user.get("username", ""))))
                    self._auth_response(authenticated, token, csrf, status=201)
                elif parsed.path == "/api/auth/login":
                    username = str(payload.get("username", "")); username_key = self._login_key(username); client_ip = self._client_ip()
                    self.security_state.require_login_allowed(username_key, client_ip)
                    try:
                        user, token, csrf = self.api.auth.login(username, str(payload.get("password", "")))
                    except AuthenticationError:
                        self.security_state.record_login_failure(username_key, client_ip)
                        raise
                    self.security_state.record_login_success(username_key)
                    self._auth_response(user, token, csrf)
                else:
                    self.security_state.check(f"legacy-claim:{self._client_ip()}", self._limit("legacy_claim_per_hour"), 3600)
                    self._require_localhost()
                    user = self.api.auth.claim_legacy(str(payload.get("claim_token", "")), str(payload.get("username", "")), str(payload.get("password", "")))
                    authenticated, token, csrf = self.api.auth.login(str(user.get("username", "")), str(payload.get("password", "")))
                    self.security_state.record_login_success(self._login_key(str(user.get("username", ""))))
                    self._auth_response(authenticated, token, csrf)
                return
            context = self._require_auth(); self.api.auth.verify_csrf(context, self.headers.get("X-CSRF-Token", ""))
            if parsed.path in {"/api/lobby/resources/import-character", "/api/lobby/resources/import-npcs", "/api/lobby/resources/import-events"}:
                self.security_state.check(f"upload:{context['user']['user_id']}", self._limit("uploads_per_10_minutes"), 600)
            if parsed.path == "/api/auth/active-identity":
                self._json({"schema_version": "trpg_auth_active_identity_v1",
                            **self.api.auth.set_active_identity(self._auth_token(), str(payload.get("identity_id", "")))})
                return
            supplied_user_id = str(payload.get("user_id", ""))
            if supplied_user_id and supplied_user_id != str(context["user"]["user_id"]):
                raise ActorMismatchError("user_id 与服务器会话中的当前账号不一致。")
            actor = None
            if parsed.path not in {"/api/auth/logout", "/api/auth/logout-all", "/api/lobby/identity"}:
                actor = self.api.auth.require_actor(context)
                self._normalize_payload_actor(parsed.path, payload, actor)
            else:
                payload["user_id"] = context["user"]["user_id"]
            self.api.enforce_ai_host_boundary(parsed.path, payload)
            principal = self.api.authorization.principal(actor) if actor else None
            if principal: self._authorize_write(parsed.path, payload, principal)
            if parsed.path == "/api/auth/logout":
                cleared = self.api.clear_temporary_ai_credentials(str(context["user"]["user_id"]))
                self.api.auth.logout(self._auth_token()); self._clear_auth_cookie(); self._json({"logged_out": True, "temporary_connections_cleared":cleared})
            elif parsed.path == "/api/auth/logout-all":
                cleared = self.api.clear_temporary_ai_credentials(str(context["user"]["user_id"]))
                self.api.auth.logout(self._auth_token(), all_devices=True); self._clear_auth_cookie(); self._json({"logged_out": True, "all_devices": True, "temporary_connections_cleared":cleared})
            elif parsed.path == "/api/actions":
                self._json(self.api.submit_action(payload))
            elif parsed.path == "/api/actions/review":
                self._json(self.api.review_action(payload))
            elif parsed.path == "/api/lobby/identity":
                self._json(self.api.lobby_create_identity(payload))
            elif parsed.path == "/api/lobby/player/create-character":
                self._json(self.api.lobby_player_create_character(payload))
            elif parsed.path == "/api/lobby/player/unbind-character":
                self._json(self.api.lobby_player_unbind_character(payload))
            elif parsed.path == "/api/lobby/player/archive-session":
                self._json(self.api.lobby_archive_session(payload, "player"))
            elif parsed.path == "/api/lobby/player/join-session":
                self._json(self.api.lobby_player_join_session(payload))
            elif parsed.path == "/api/lobby/dm/create-case":
                self._json(self.api.lobby_dm_create_case(payload))
            elif parsed.path == "/api/lobby/dm/generate-case":
                self._json(self.api.lobby_dm_generate_case(payload))
            elif parsed.path == "/api/lobby/dm/import-case":
                self._json(self.api.lobby_dm_import_case(payload))
            elif parsed.path == "/api/lobby/resources/import-character":
                self._json(self.api.lobby_import_character_resource(payload))
            elif parsed.path == "/api/lobby/resources/import-npcs":
                self._json(self.api.lobby_import_npc_resources(payload))
            elif parsed.path == "/api/lobby/resources/import-events":
                self._json(self.api.lobby_import_event_resources(payload))
            elif parsed.path == "/api/lobby/resources/statuses":
                self._json(self.api.lobby_create_status_resource(payload))
            elif parsed.path == "/api/lobby/dm/start-session":
                self._json(self.api.lobby_dm_start_session(payload))
            elif parsed.path == "/api/lobby/dm/archive-session":
                self._json(self.api.lobby_archive_session(payload, "dm"))
            elif parsed.path == "/api/lobby/dm/delete-session":
                self._json(self.api.lobby_delete_session(payload))
            elif parsed.path == "/api/rooms/create":
                self._json(self.api.room_create(payload))
            elif parsed.path.startswith("/api/rooms/"):
                parts = _path_parts(parsed.path)
                if len(parts) == 4 and parts[3] == "recruit": self._json(self.api.room_recruit(parts[2], payload))
                elif len(parts) == 4 and parts[3] == "visibility": self._json(self.api.room_visibility(parts[2], payload))
                elif len(parts) == 4 and parts[3] == "join-request": self._json(self.api.room_join(parts[2], payload))
                elif len(parts) == 4 and parts[3] == "ai-join-request": self._json(self.api.request_owned_ai_join(parts[2], str(context["user"]["user_id"]), payload))
                elif len(parts) == 4 and parts[3] == "approve": self._json(self.api.room_approve(parts[2], payload))
                elif len(parts) == 4 and parts[3] == "reject": self._json(self.api.room_reject(parts[2], payload))
                elif len(parts) == 4 and parts[3] == "start": self._json(self.api.room_start(parts[2], payload))
                elif len(parts) == 4 and parts[3] == "adopt-ai-dm": self._json(self.api.room_adopt_ai_dm(parts[2], payload))
                elif len(parts) == 4 and parts[3] == "copy-case": self._json(self.api.copy_legacy_room_case(parts[2], principal))
                else: self._json({"error": "not_found", "path": parsed.path}, status=404)
            elif parsed.path == "/api/ai/bind":
                self._json(self.api.bind_ai_provider(payload))
            elif parsed.path == "/api/ai/participants":
                self._json(self.api.create_ai_participant(payload))
            elif parsed.path == "/api/ai/players":
                self._json(self.api.create_owned_ai_player(str(context["user"]["user_id"]), payload))
            elif parsed.path == "/api/ai/run":
                self._json(self.api.run_ai(payload))
            elif parsed.path == "/api/ai/dm-mode":
                self._json(self.api.set_ai_dm_mode(payload))
            elif parsed.path == "/api/rules/import":
                self._require_actor_dm(actor)
                if not self._require_ai_admin(): return
                self._json(self.api.rules_import())
            elif parsed.path == "/api/ai/providers/test":
                self._json(self.api.test_ai_provider(payload))
            elif parsed.path == "/api/ai/connections":
                self._require_secret_transport()
                result = self.api.create_ai_connection(payload, str(context["user"]["user_id"]),
                    session_id=str(context.get("session_id", "")), expires_at=float(context.get("expires_at", 0)))
                connection = result.get("connection", result)
                log_event(self.api.root, "ai.connection_created", actor_tag=identifier_tag(self.api.root, context["user"]["user_id"]),
                          connection_tag=identifier_tag(self.api.root, connection.get("connection_id", "")))
                self._json(result)
            elif parsed.path.startswith("/api/ai/connections/") and parsed.path.endswith("/test"):
                parts = _path_parts(parsed.path); result = self.api.test_ai_connection(parts[3], str(context["user"]["user_id"]))
                status = 429 if int(result.get("http_status") or 0) == 429 else 200
                headers = {"Retry-After":str(max(1, int(result.get("retry_after") or 1)))} if status == 429 else None
                log_event(self.api.root, "ai.connection_tested", "warning" if status == 429 or not result.get("success") else "info",
                          actor_tag=identifier_tag(self.api.root, context["user"]["user_id"]),
                          connection_tag=identifier_tag(self.api.root, parts[3]), http_status=int(result.get("http_status") or 0),
                          result="success" if result.get("success") else "failed")
                self._json(result, status=status, headers=headers)
            elif parsed.path.startswith("/api/ai/connections/") and parsed.path.endswith("/revoke"):
                parts = _path_parts(parsed.path); connection = ConnectionCatalog(self.api.root).revoke(parts[3], str(context["user"]["user_id"]))
                affected = self.api.participants.set_connection_suspension(parts[3], "credential_revoked")
                log_event(self.api.root, "ai.connection_revoked", "warning",
                          actor_tag=identifier_tag(self.api.root, context["user"]["user_id"]),
                          connection_tag=identifier_tag(self.api.root, parts[3]), files=len(affected))
                self._json({"connection":connection, "revoked":True, "suspended_ai_players":len(affected)})
            elif parsed.path == "/api/feedback":
                self._json(self.api.submit_feedback(payload))
            elif parsed.path == "/api/messages":
                self._json(self.api.submit_message(payload))
            elif parsed.path == "/api/characters/create":
                self._json(self.api.create_player_character(payload))
            elif parsed.path == "/api/characters/select":
                self._json(self.api.select_character(payload))
            elif parsed.path == "/api/characters/bind":
                self._json(self.api.bind_character(payload))
            elif parsed.path == "/api/characters/convert-npc":
                self._json(self.api.convert_npc_to_character(payload))
            elif parsed.path == "/api/experiences/attach-character":
                self._json(self.api.experience_attach_character(payload))
            elif parsed.path == "/api/experiences/attach-npc":
                self._json(self.api.experience_attach_npc(payload))
            elif parsed.path == "/api/experiences/approve":
                self._json(self.api.experience_approve(payload))
            elif parsed.path == "/api/session/control":
                self._json(self.api.control_session(payload))
            elif parsed.path == "/api/dm/actions":
                self._json(self.api.submit_dm_action(payload))
            elif parsed.path == "/api/rolls/d100":
                self._json(self.api.roll_d100(payload))
            elif parsed.path == "/api/rolls/random-status":
                self._json(self.api.random_status(payload))
            elif parsed.path == "/api/checks/perform":
                self._json(self.api.perform_check(payload))
            elif parsed.path == "/api/checks/request":
                self._json(self.api.request_check(payload))
            elif parsed.path == "/api/luck/session":
                self._json(self.api.session_luck(payload))
            elif parsed.path == "/api/luck/check":
                self._json(self.api.luck_check(payload))
            elif parsed.path == "/api/conclusion-generate":
                self._json(self.api.conclusion_generate(payload))
            elif parsed.path == "/api/conclusion-approve-character-update":
                self._json(self.api.conclusion_approve_character_update(payload))
            elif parsed.path == "/api/conclusion-approve-npc-update":
                self._json(self.api.conclusion_approve_npc_update(payload))
            elif parsed.path == "/api/conclusion-approve-world-update":
                self._json(self.api.conclusion_approve_world_update(payload))
            elif parsed.path == "/api/conclusion-approve-temporary-event":
                self._json(self.api.conclusion_approve_temporary_event(payload))
            elif parsed.path == "/api/conclusion-archive-case":
                self._json(self.api.conclusion_archive_case(payload))
            elif parsed.path == "/api/cases":
                self._json(self.api.create_case(payload))
            elif parsed.path == "/api/cases/import-sample":
                self._json(self.api.import_sample_case(payload))
            elif parsed.path.startswith("/api/cases/"):
                parts = _path_parts(parsed.path)
                if len(parts) == 4 and parts[3] == "locations":
                    self._json(self.api.add_case_location(parts[2], payload))
                elif len(parts) == 4 and parts[3] == "clues":
                    self._json(self.api.add_case_clue(parts[2], payload))
                elif len(parts) == 4 and parts[3] == "hidden":
                    self._json(self.api.add_case_hidden(parts[2], payload))
                elif len(parts) == 4 and parts[3] == "events":
                    self._json(self.api.add_case_event(parts[2], payload))
                elif len(parts) == 5 and parts[3] == "events":
                    self._json(self.api.update_case_event(parts[2], parts[4], payload))
                elif len(parts) == 4 and parts[3] == "start":
                    self._json(self.api.start_case(parts[2], payload))
                else:
                    self._json({"error": "not_found", "path": parsed.path}, status=404)
            else:
                self._json({"error": "not_found", "path": parsed.path}, status=404)
        except Exception as exc:
            self._error(exc)

    def do_PUT(self) -> None:
        parsed = urlparse(self.path)
        try:
            self._limit_request(parsed.path, "PUT")
            if _is_local_admin_path(parsed.path): self._json({"error":"not_found"}, status=404); return
            self._require_same_origin()
            context = self._require_auth(); self.api.auth.verify_csrf(context, self.headers.get("X-CSRF-Token", ""))
            self.api.auth.require_actor(context); self._require_secret_transport()
            if not parsed.path.startswith("/api/ai/connections/"): self._json({"error":"not_found"}, status=404); return
            parts = _path_parts(parsed.path); result = self.api.update_ai_connection(
                parts[3], self._read_json(parsed.path), str(context["user"]["user_id"]),
                session_id=str(context.get("session_id", "")), expires_at=float(context.get("expires_at", 0)))
            log_event(self.api.root, "ai.connection_updated", actor_tag=identifier_tag(self.api.root, context["user"]["user_id"]),
                      connection_tag=identifier_tag(self.api.root, parts[3])); self._json(result)
        except Exception as exc: self._error(exc)

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        try:
            self._limit_request(parsed.path, "DELETE")
            if _is_local_admin_path(parsed.path): self._json({"error":"not_found"}, status=404); return
            self._require_same_origin()
            context = self._require_auth(); self.api.auth.verify_csrf(context, self.headers.get("X-CSRF-Token", ""))
            self.api.auth.require_actor(context)
            if not parsed.path.startswith("/api/ai/connections/"): self._json({"error":"not_found"}, status=404); return
            parts = _path_parts(parsed.path); result = self.api.delete_ai_connection(parts[3], str(context["user"]["user_id"]))
            log_event(self.api.root, "ai.connection_deleted", "warning", actor_tag=identifier_tag(self.api.root, context["user"]["user_id"]),
                      connection_tag=identifier_tag(self.api.root, parts[3])); self._json(result)
        except Exception as exc: self._error(exc)

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _auth_token(self) -> str:
        cookie = SimpleCookie()
        try: cookie.load(self.headers.get("Cookie", ""))
        except Exception: return ""
        value = cookie.get("trpg_session")
        return value.value if value else ""

    def _require_auth(self) -> dict[str, Any]:
        cached = getattr(self, "_cached_auth_context", None)
        context = cached if cached is not None else self.api.auth.authenticate(self._auth_token())
        ConnectionCatalog(self.api.root).extend_temporary_credentials(
            str(context["user"]["user_id"]), float(context.get("expires_at", 0)))
        return context

    def _auth_response(self, user: dict[str, Any], token: str, csrf: str, status: int = 200) -> None:
        secure = self._effective_scheme() == "https"
        cookie = f"trpg_session={token}; HttpOnly; SameSite=Lax; Path=/; Max-Age={7 * 24 * 60 * 60}"
        if secure: cookie += "; Secure"
        self._json({"schema_version": "trpg_auth_login_v1", "user": user, "csrf_token": csrf}, status=status,
                   headers={"Set-Cookie": cookie, "Cache-Control": "no-store"})

    def _clear_auth_cookie(self) -> None:
        self._pending_headers = {"Set-Cookie": "trpg_session=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0"}

    def _require_localhost(self) -> None:
        if not ipaddress.ip_address(self._client_ip()).is_loopback:
            raise PermissionError("旧账号认领仅允许在服务器本机进行。")

    def _require_secret_transport(self) -> None:
        if self._effective_scheme() == "https": return
        try:
            if ipaddress.ip_address(self._client_ip()).is_loopback: return
        except ValueError: pass
        raise PermissionError("API Key 只能通过 HTTPS 或服务器本机提交。")

    def _require_same_origin(self) -> None:
        if self.headers.get("Sec-Fetch-Site", "").lower() == "cross-site":
            raise OriginError("拒绝跨站请求。")
        expected = self._expected_origin()
        supplied = self.headers.get("Origin", "").rstrip("/")
        if not supplied:
            referer = urlparse(self.headers.get("Referer", ""))
            supplied = f"{referer.scheme}://{referer.netloc}" if referer.scheme and referer.netloc else ""
        if not expected or supplied != expected:
            raise OriginError("请求来源无效。")

    def _config(self) -> dict[str, Any]:
        return self.api.auth.config()

    def _limit(self, name: str) -> int:
        return max(1, int(dict(self._config().get("limits", {})).get(name, 1)))

    def _trusted_proxy(self, value: str | None = None) -> bool:
        try:
            address = ipaddress.ip_address(value or self.client_address[0])
        except ValueError:
            return False
        for configured in self._config().get("trusted_proxy_ips", []):
            try:
                if address in ipaddress.ip_network(str(configured), strict=False):
                    return True
            except ValueError:
                continue
        return False

    def _client_ip(self) -> str:
        direct = str(self.client_address[0])
        if not self._trusted_proxy(direct):
            return direct
        chain = [item.strip() for item in self.headers.get("X-Forwarded-For", "").split(",") if item.strip()]
        valid: list[str] = []
        for item in chain:
            try: valid.append(str(ipaddress.ip_address(item)))
            except ValueError: continue
        valid.append(direct)
        for item in reversed(valid):
            if not self._trusted_proxy(item):
                return item
        return valid[0]

    def _effective_scheme(self) -> str:
        if self._trusted_proxy():
            forwarded = self.headers.get("X-Forwarded-Proto", "").split(",")[-1].strip().lower()
            if forwarded in {"http", "https"}:
                return forwarded
        return "http"

    def _effective_host(self) -> str:
        if self._trusted_proxy():
            forwarded = self.headers.get("X-Forwarded-Host", "").split(",")[-1].strip()
            if forwarded:
                return forwarded
        return self.headers.get("Host", "").strip()

    def _expected_origin(self) -> str:
        configured = str(self._config().get("public_origin", "")).strip().rstrip("/")
        if configured:
            parsed = urlparse(configured)
            return configured if parsed.scheme in {"http", "https"} and parsed.netloc else ""
        host = self._effective_host()
        try:
            hostname = urlparse(f"//{host}").hostname or ""
            if not ipaddress.ip_address(hostname).is_loopback:
                return ""
        except ValueError:
            if hostname.lower() != "localhost":
                return ""
        return f"{self._effective_scheme()}://{host}" if host else ""

    def _limit_request(self, path: str, method: str) -> None:
        if not getattr(self, "request_id", ""):
            self.request_id = secrets.token_hex(12)
        forwarded_names = ("Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto")
        if any(self.headers.get(name) for name in forwarded_names) and not self._trusted_proxy(str(self.client_address[0])):
            raise OriginError("Forwarded headers are accepted only from a trusted proxy.")
        client_ip = self._client_ip()
        if path.startswith("/static/") or path in {"/", "/lobby", "/player", "/dm", "/api/server/status"}:
            self.security_state.check(f"public:{client_ip}", 600, 60)
            return
        context = None
        token = self._auth_token()
        if token:
            try: context = self.api.auth.authenticate(token, touch=False)
            except AuthenticationError: context = None
        self._cached_auth_context = context
        if context:
            user_id = str(context["user"]["user_id"])
            self.security_state.check(f"account:{user_id}", self._limit("account_per_minute"), 60)
            if method not in {"GET", "HEAD"}:
                self.security_state.check(f"write:{user_id}", self._limit("writes_per_minute"), 60)
        else:
            self.security_state.check(f"anonymous:{client_ip}", self._limit("anonymous_per_minute"), 60)

    @staticmethod
    def _login_key(username: str) -> str:
        try: return AuthService._username_key(AuthService.normalize_username(username))
        except ValueError: return username.strip().casefold()[:64]

    def _normalize_query_actor(self, query: dict[str, list[str]], actor: dict[str, Any]) -> None:
        supplied = {key: _query(query, key, "") for key in ("user_id", "participant_id", "dm_participant_id")}
        self._check_legacy_actor_fields(supplied, actor)
        query["user_id"] = [actor["user_id"]]
        query["participant_id"] = [actor["participant_id"]]
        if "dm_participant_id" in query:
            query["dm_participant_id"] = [actor["participant_id"]]

    def _normalize_payload_actor(self, path: str, payload: dict[str, Any], actor: dict[str, Any]) -> None:
        participant_is_target = path in {
            "/api/ai/bind", "/api/ai/run", "/api/ai/dm-mode", "/api/ai/providers/test",
            "/api/characters/bind",
        }
        actor_fields = {"user_id": str(payload.get("user_id", "")),
                        "dm_participant_id": str(payload.get("dm_participant_id", "")),
                        "from_participant_id": str(payload.get("from_participant_id", ""))}
        if not participant_is_target:
            actor_fields["participant_id"] = str(payload.get("participant_id", ""))
        self._check_legacy_actor_fields(actor_fields, actor)
        payload["user_id"] = actor["user_id"]
        if not participant_is_target:
            payload["participant_id"] = actor["participant_id"]
        if "dm_participant_id" in payload:
            payload["dm_participant_id"] = actor["participant_id"]
        if "from_participant_id" in payload:
            payload["from_participant_id"] = actor["participant_id"]
        if participant_is_target:
            self._require_actor_dm(actor)
            target = str(payload.get("participant_id", ""))
            if target and not self.api.auth.owns_participant(actor["user_id"], target):
                raise PermissionError("目标 Participant 不受当前 DM 管理。")

    def _check_legacy_actor_fields(self, supplied: dict[str, str], actor: dict[str, Any]) -> None:
        expected = {"user_id": actor["user_id"], "participant_id": actor["participant_id"],
                    "dm_participant_id": actor["participant_id"], "from_participant_id": actor["participant_id"]}
        used = []
        for key, value in supplied.items():
            if not value:
                continue
            used.append(key)
            if value != expected[key]:
                raise ActorMismatchError(f"{key} 与服务器会话中的当前身份不一致。")
        if used:
            self._pending_headers = {**getattr(self, "_pending_headers", {}),
                                     "Deprecation": "true", "Sunset": "next-major",
                                     "X-TRPG-Deprecated-Actor-Fields": ",".join(sorted(used))}

    @staticmethod
    def _require_actor_dm(actor: dict[str, Any]) -> None:
        if actor.get("role") != "dm" or actor.get("participant_type") != "human_dm":
            raise PermissionError("当前登录身份没有 Human DM 权限。")

    def _owned_participant_ids(self, context: dict[str, Any]) -> set[str]:
        user_id = context["user"]["user_id"]
        return {str(item.get("participant_id", "")) for item in self.api.participants.list_participants()
                if self.api.auth.owns_participant(user_id, str(item.get("participant_id", "")))}

    def _principal(self, context: dict[str, Any]) -> Principal:
        return self.api.authorization.principal(self.api.auth.require_actor(context))

    def _authorize_write(self, path: str, payload: dict[str, Any], principal: Principal) -> None:
        """Central deny-first checks before any business mutation runs."""
        session_id = str(payload.get("session_id", ""))
        dm_only = ("/api/session/control", "/api/dm/", "/api/feedback", "/api/rolls/", "/api/luck/", "/api/conclusion",
                   "/api/events/", "/api/cases/", "/api/experiences/approve", "/api/actions/review",
                   "/api/checks/perform", "/api/characters/convert-npc")
        if path.startswith(dm_only):
            self.api.authorization.require_dm(principal)
            session_control = (path == "/api/dm/actions"
                and str(payload.get("action_type", "")) == "session_control"
                and str(payload.get("command", "")) in {"start", "pause", "end", "status"})
            aftermath_review_paths = {
                "/api/conclusion-approve-character-update", "/api/conclusion-approve-npc-update",
                "/api/conclusion-approve-world-update", "/api/conclusion-approve-temporary-event",
                "/api/conclusion-archive-case",
            }
            ended_aftermath_review = False
            if session_id and path in aftermath_review_paths:
                ended_aftermath_review = self.api.authorization.session_state(session_id).get("status") == "ended"
            if session_id:
                self.api.authorization.require_session_dm(
                    principal, session_id,
                    allow_ai_mode_inspect=session_control or ended_aftermath_review,
                )
        if path == "/api/actions":
            self.api.authorization.require_session_member(principal, session_id)
            self.api.authorization.require_character_control(principal, str(payload.get("actor_id", "")))
        elif path == "/api/messages":
            self.api.authorization.require_player(principal)
            state = self.api.authorization.require_session_member(principal, session_id)
            target = str(payload.get("to_participant_id", ""))
            if target not in {str(x) for x in state.get("participants", [])}:
                raise SessionForbidden("Message recipient is not in the same Session.")
            if self.api.participants.get(target).participant_type != "human_player":
                raise ResourceForbidden("Players may message only Human Players in the same Session.")
        elif path == "/api/characters/create":
            if not (principal.is_human_player or principal.is_human_dm):
                raise RoleForbidden("Human Player or Human DM role is required.")
        elif path == "/api/characters/select":
            self.api.authorization.require_player(principal)
        elif path == "/api/characters/bind":
            target = str(payload.get("participant_id", ""))
            if target != principal.participant_id and not principal.is_human_dm:
                raise ResourceForbidden("Player cannot bind another Participant's character.")
        elif path.startswith("/api/lobby/dm/") or path in {"/api/rooms/create", "/api/ai/participants", "/api/ai/bind", "/api/ai/run", "/api/ai/dm-mode"}:
            self.api.authorization.require_dm(principal)
        elif path.startswith("/api/lobby/player/") or path.startswith("/api/rooms/") and path.endswith("/join-request"):
            self.api.authorization.require_player(principal)
        if path.startswith("/api/rooms/") and path != "/api/rooms/create" and not path.endswith("/join-request"):
            parts = _path_parts(path)
            if len(parts) >= 3: self.api.authorization.require_room_owner(principal, parts[2], writable=not path.endswith("/copy-case"))
        if path.startswith("/api/cases/"):
            parts = _path_parts(path)
            if len(parts) >= 3: self.api.authorization.require_case_owner(principal, parts[2])
        case_id = str(payload.get("case_id", ""))
        if case_id and (path.startswith("/api/cases/") or path in {"/api/rooms/create", "/api/lobby/dm/start-session"}):
            self.api.authorization.require_case_owner(principal, case_id)
        if path in {"/api/ai/bind", "/api/ai/run", "/api/ai/dm-mode"}:
            ai = self.api.authorization.require_ai_owner(principal, str(payload.get("participant_id", "")))
            if path == "/api/ai/run":
                state = self.api.authorization.require_session_dm(principal, session_id)
                if str(ai.get("participant_id", "")) not in {str(x) for x in state.get("participants", [])}:
                    raise AIDelegationInvalid("AI Participant is not approved in this Session.")
                if ai.get("participant_type") == "ai_player" and len(ai.get("controlled_character_ids", [])) != 1:
                    raise AIDelegationInvalid("AI Player must control exactly one character.")
                if ai.get("participant_type") == "ai_dm" and (state.get("dm_mode") != "ai" or state.get("active_dm_id") != ai.get("participant_id")):
                    raise AIDelegationInvalid("AI DM is not the active host for this Session.")
        if path == "/api/rooms/create":
            self.api.authorization.require_case_owner(principal, str(payload.get("case_id", "")))

    def _authorize_read(self, path: str, query: dict[str, list[str]], principal: Principal) -> None:
        dm_only = {"/api/ai/dm-audit", "/api/ai/providers",
                   "/api/ai/participants/available", "/api/experiences/proposals", "/api/dm/log",
                   "/api/preplay/hidden", "/api/checks/pending"}
        if path in dm_only or path.endswith("/proposals"):
            self.api.authorization.require_dm(principal)
        session_scoped = {"/api/system/status", "/api/replay", "/api/dashboard", "/api/conclusion-show",
                          "/api/events/runtime", "/api/rolls/recent", "/api/checks/pending", "/api/dm/log",
                          "/api/ai/dm-audit"}
        session_id = _query(query, "session_id", "") if path in session_scoped else ""
        if session_id:
            if path in {"/api/dm/log", "/api/ai/dm-audit", "/api/checks/pending"}:
                self.api.authorization.require_session_dm(principal, session_id)
            else:
                self.api.authorization.require_session_member(principal, session_id)

    def _visible_sessions(self, context: dict[str, Any]) -> dict[str, Any]:
        current = self.api.auth.require_actor(context)["participant_id"]; data = self.api.sessions()
        data["sessions"] = [item for item in data["sessions"] if current in {str(value) for value in item.get("runtime", {}).get("participants", [])}]
        return data

    def _require_session_access(self, context: dict[str, Any], session_id: str) -> None:
        state = self.api.runtime._get_state(session_id)
        current = self.api.auth.require_actor(context)["participant_id"]
        if current not in {str(value) for value in state.get("participants", [])}:
            raise PermissionError("当前账号不属于该 Session。")

    def _visible_participants(self, context: dict[str, Any]) -> dict[str, Any]:
        actor = self.api.auth.require_actor(context); current = actor["participant_id"]; visible = {current}
        for state in self.api.runtime._runtime().get("sessions", []):
            members = {str(value) for value in state.get("participants", [])}
            if current in members and actor["role"] == "dm": visible.update(members)
        return {"schema_version": "rpg_api_participants_auth_v1", "participants": [item for item in self.api.participants.list_participants() if str(item.get("participant_id")) in visible]}

    def _require_owned_dm(self, context: dict[str, Any], participant_id: str) -> None:
        if not self.api.auth.owns_participant(context["user"]["user_id"], participant_id) or not self.api.participants.is_dm(participant_id):
            raise PermissionError("当前登录账号没有 DM 权限。")

    def _require_dm_context(self, context: dict[str, Any]) -> None:
        self._require_actor_dm(self.api.auth.require_actor(context))

    @staticmethod
    def _require_get_role(path: str, actor: dict[str, Any]) -> None:
        if path == "/api/lobby/player" and actor.get("role") != "player":
            raise PermissionError("当前会话未选择 Player 身份。")
        if path == "/api/lobby/dm" and actor.get("role") != "dm":
            raise PermissionError("当前会话未选择 DM 身份。")

    def _error(self, exc: Exception) -> None:
        route = self._log_route(urlparse(self.path).path)
        client_tag = identifier_tag(self.api.root, self._client_ip())
        if isinstance(exc, SecurityError):
            log_event(self.api.root, "http.security_denied", "warning", request_id=getattr(self, "request_id", ""),
                      method=self.command, route=route, status=exc.status, client_tag=client_tag,
                      error_type=exc.__class__.__name__)
            self._json({"error": exc.code, "message": redact_sensitive_text(exc)}, status=exc.status, headers=exc.headers)
            return
        status = 401 if isinstance(exc, AuthenticationError) else 409 if isinstance(exc, IdentityRequiredError) else 403 if isinstance(exc, PermissionError) else 400
        error = (exc.code if isinstance(exc, AuthorizationError) else
                 "actor_mismatch" if isinstance(exc, ActorMismatchError) else
                 "identity_required" if isinstance(exc, IdentityRequiredError) else exc.__class__.__name__)
        expected = isinstance(exc, (AuthenticationError, IdentityRequiredError, PermissionError, AuthorizationError,
                                    ActorMismatchError, ValueError, json.JSONDecodeError))
        if not expected:
            status, error = 500, "internal_error"
            message = "The server could not complete the request."
            log_event(self.api.root, "http.unhandled_exception", "error", request_id=getattr(self, "request_id", ""),
                      method=self.command, route=route, status=status, client_tag=client_tag,
                      error_type=exc.__class__.__name__, error=redact_text(exc), details=safe_exception_details(exc))
        else:
            message = redact_sensitive_text(exc)
            if status in {401, 403, 409}:
                log_event(self.api.root, "http.access_denied", "warning", request_id=getattr(self, "request_id", ""),
                          method=self.command, route=route, status=status, client_tag=client_tag,
                          error_type=exc.__class__.__name__)
        self._json({"error": error, "message": message}, status=status)

    def _server_status(self) -> dict[str, Any]:
        return {"schema_version":"trpg_public_health_v1", "status":"ok"}

    @staticmethod
    def _log_route(path: str) -> str:
        parts = []
        for part in path.split("/"):
            parts.append("{id}" if len(part) >= 16 or part.isdigit() else part[:80])
        return "/".join(parts)[:300]

    def _send_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.send_header("X-Frame-Options", "DENY")
        if self._effective_scheme() == "https":
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        self.send_header("X-Request-ID", getattr(self, "request_id", "") or secrets.token_hex(12))

    def _desktop_bootstrap(self, supplied_token: str) -> None:
        expected = str(getattr(self.server, "shutdown_token", ""))
        if not getattr(self.server, "desktop_managed", False) or not expected or not secrets.compare_digest(supplied_token, expected):
            self._json({"error": "desktop_bootstrap_denied", "message": "桌面启动授权无效。"}, status=403)
            return
        self.send_response(302)
        self.send_header("Location", "/lobby")
        self.send_header("Set-Cookie", f"trpg_shutdown={expected}; HttpOnly; SameSite=Strict; Path=/api")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _has_shutdown_cookie(self) -> bool:
        expected = str(getattr(self.server, "shutdown_token", ""))
        if not expected:
            return False
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except Exception:
            return False
        supplied = cookie.get("trpg_shutdown")
        return bool(supplied and secrets.compare_digest(supplied.value, expected))

    def _shutdown_server(self) -> None:
        if not getattr(self.server, "desktop_managed", False):
            self._json({"error": "shutdown_disabled", "message": "此实例需在启动终端关闭。"}, status=403)
            return
        host = self.headers.get("Host", "")
        hostname = host.rsplit(":", 1)[0].strip("[]").lower()
        origin = self.headers.get("Origin", "")
        if hostname not in {"127.0.0.1", "localhost", "::1"} or origin != f"http://{host}":
            self._json({"error": "shutdown_origin_denied", "message": "关闭请求来源无效。"}, status=403)
            return
        if not self._has_shutdown_cookie():
            self._json({"error": "shutdown_not_authorized", "message": "当前页面没有关闭服务器的授权。"}, status=403)
            return
        self._json({"schema_version": "rpg_server_shutdown_v21", "accepted": True, "message": "服务器正在关闭。"})
        threading.Thread(target=self.server.shutdown, name="trpg-safe-shutdown", daemon=True).start()

    def _require_ai_admin(self) -> bool:
        host = self.headers.get("Host", ""); hostname = host.rsplit(":", 1)[0].strip("[]").lower(); origin = self.headers.get("Origin", "")
        allowed = bool(getattr(self.server, "desktop_managed", False) and hostname in {"127.0.0.1","localhost","::1"}
                       and origin == f"http://{host}" and self._has_shutdown_cookie())
        if not allowed: self._json({"error":"ai_admin_denied","message":"模型连接只能从桌面托管 Lobby 配置。"}, status=403)
        return allowed

    def _read_json(self, path: str = "") -> dict[str, Any]:
        if upload_writes_paused(path):
            raise StoragePressureError("服务器磁盘空间不足，资料上传暂时停用。")
        if self.headers.get("Transfer-Encoding", "").strip():
            raise UnsupportedMediaTypeError("当前服务不支持 chunked 请求体。")
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise UnsupportedMediaTypeError("请求体必须使用 application/json。")
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise LengthRequiredError("请求必须提供 Content-Length。")
        try: length = int(raw_length)
        except ValueError as exc: raise ValueError("Content-Length 无效。") from exc
        if length < 0:
            raise ValueError("Content-Length 无效。")
        maximum = self._limit("upload_body_bytes" if path in UPLOAD_PATHS else "json_body_bytes")
        if length > maximum:
            raise PayloadTooLargeError("请求体超过允许大小。")
        if not length:
            return {}
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ValueError("请求体长度与 Content-Length 不一致。")
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("JSON 请求体必须是对象。")
        self._validate_json_shape(payload)
        return payload

    @staticmethod
    def _validate_json_shape(payload: dict[str, Any]) -> None:
        items = 0
        stack: list[tuple[Any, int, str]] = [(payload, 1, "")]
        while stack:
            value, depth, key = stack.pop()
            if depth > 20:
                raise ValueError("JSON 嵌套层级不能超过 20。")
            if isinstance(value, dict):
                items += len(value)
                stack.extend((child, depth + 1, str(child_key)) for child_key, child in value.items())
            elif isinstance(value, list):
                items += len(value)
                stack.extend((child, depth + 1, key) for child in value)
            elif isinstance(value, str) and key != "content_base64" and len(value.encode("utf-8")) > 1024 * 1024:
                raise PayloadTooLargeError("JSON 字符串字段超过 1 MB。")
            if items > 10_000:
                raise PayloadTooLargeError("JSON 容器项目超过 10,000。")

    def _json(self, payload: dict[str, Any], status: int = 200, headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._send_security_headers()
        combined = {**getattr(self, "_pending_headers", {}), **(headers or {})}
        self._pending_headers = {}
        for key, value in combined.items(): self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _static(self, name: str) -> None:
        path = (WEB_ROOT / name).resolve()
        if not str(path).startswith(str(WEB_ROOT.resolve())) or not path.exists():
            self._json({"error": "static_not_found", "path": name}, status=404)
            return
        body = path.read_bytes()
        content_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        if path.suffix in {".html", ".css", ".js"}:
            content_type += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, target: str) -> None:
        self.send_response(302)
        self.send_header("Location", target)
        self._send_security_headers()
        self.end_headers()


def make_server(
    root: Path = DEFAULT_ROOT,
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    desktop_managed: bool = False,
    shutdown_token: str = "",
    instance_id: str = "",
    project_id: str = "",
    force_safe_mode: bool = False,
) -> ThreadingHTTPServer:
    from TRPG_System.app.storage_backup import create_backup, recover_pending_restore, scan_stale_temporary_files
    from TRPG_System.app.recovery import validate_storage
    root = Path(root).resolve()
    recovered = recover_pending_restore(root)
    recovery_status = validate_storage(root)
    if recovered.get("recovered"):
        recovery_status = validate_storage(root)
        log_event(root, "recovery.interrupted_restore_rolled_back", "warning", files=recovered.get("files", 0))
    if force_safe_mode:
        recovery_status = {**recovery_status, "status":"degraded", "forced":True}
    if recovery_status["status"] != "ok":
        log_event(root, "recovery.safe_mode_entered", "critical", reason="storage_preflight_failed",
                  files=len(recovery_status.get("errors", [])))
        class RecoveryOnlyHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                path = urlparse(self.path).path
                not_found = _is_local_admin_path(path)
                payload = {"error":"not_found"} if not_found else {"schema_version":"trpg_public_health_v1", "status":"degraded"}
                body = json.dumps(payload).encode("utf-8")
                self.send_response(404 if not_found else 503); self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body))); self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff"); self.send_header("X-Frame-Options", "DENY")
                self.end_headers(); self.wfile.write(body)
            do_POST = do_GET; do_PUT = do_GET; do_DELETE = do_GET
            def log_message(self, format: str, *args: Any) -> None: return
        safe_server = ThreadingHTTPServer((host, port), RecoveryOnlyHandler); safe_server.daemon_threads = True
        safe_server.recovery_status = recovery_status; safe_server.safe_mode = True
        safe_server.instance_id = instance_id if desktop_managed else ""; safe_server.project_id = project_id or project_fingerprint(root)
        return safe_server
    stale_files = scan_stale_temporary_files(root)
    if stale_files:
        print("WARNING: stale storage temporary files found; they were not restored automatically:")
        for stale in stale_files:
            print(f"  - {stale}")
    def daily_backup() -> None:
        try: create_backup(root, kind="daily")
        except Exception as exc:
            from TRPG_System.app.recovery import update_ops_state
            update_ops_state(root, local_status="degraded", local_error=exc.__class__.__name__)
            log_event(root, "backup.daily_failed", "error", error_type=exc.__class__.__name__, error=redact_text(exc))
    threading.Thread(target=daily_backup, daemon=True, name="trpg-daily-backup").start()
    api = TRPGApi(root)
    api.runtime.ensure()
    try: nonlocal_bind = not ipaddress.ip_address(host).is_loopback
    except ValueError: nonlocal_bind = host.lower() != "localhost"
    if nonlocal_bind and not str(api.auth.config().get("public_origin", "")).strip():
        print("WARNING: non-local bind without users/auth_config.json public_origin; unsafe browser mutations will be rejected.")

    class BoundHandler(TRPGRequestHandler):
        pass

    BoundHandler.api = api
    BoundHandler.security_state = InMemorySecurityState()
    server = ThreadingHTTPServer((host, port), BoundHandler)
    server.daemon_threads = True
    server.desktop_managed = bool(desktop_managed)
    server.shutdown_token = shutdown_token if desktop_managed else ""
    server.instance_id = instance_id if desktop_managed else ""
    server.project_id = project_id or project_fingerprint(root)
    server.recovery_status = recovery_status
    server.safe_mode = False
    log_event(root, "server.started", mode="desktop" if desktop_managed else "manual", component="public")
    return server


def _query(query: dict[str, list[str]], key: str, default: str | None = None) -> str:
    value = query.get(key, [default])[0]
    if value is None:
        raise ValueError(f"missing query parameter: {key}")
    return str(value)


def _path_parts(path: str) -> list[str]:
    return [part for part in path.split("/") if part]


def _is_local_admin_path(path: str) -> bool:
    return (path == "/local-admin" or path.startswith("/local-admin.")
            or path == "/desktop-bootstrap" or path.startswith("/desktop-bootstrap/") or path == "/api/server/shutdown"
            or path.startswith("/api/local-admin"))


def _first_runtime_session_id(sessions: list[dict[str, Any]]) -> str:
    for item in sessions:
        runtime = item.get("runtime", {})
        session_id = str(runtime.get("session_id", ""))
        if session_id:
            return session_id
    return ""


def _first_participant_id(participants: list[dict[str, Any]]) -> str:
    return str(participants[0].get("participant_id", "")) if participants else ""


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the RPG Core V11 prototype web server.")
    parser.add_argument("--root", default=str(DEFAULT_ROOT), help="TRPG_System root")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    server = make_server(Path(args.root), args.host, args.port)
    print(f"RPG Core V11 prototype: http://{args.host}:{args.port}/player")
    server.serve_forever()


if __name__ == "__main__":
    main()
