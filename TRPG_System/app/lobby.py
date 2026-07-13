"""V21 Game Lobby application layer.

User and join-policy persistence are adapters. All game mutations continue
through ParticipantRegistry, CharacterManager, CaseManager, and SessionRuntime.
"""
from __future__ import annotations

import base64
import binascii
import json
import tempfile
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from .ai_connections import ConnectionCatalog
from .ai_provider import ProviderCatalog
from .case_manager import CaseManager
from .character_lobby import CharacterManager
from .participants import HUMAN_DM, HUMAN_PLAYER, ParticipantRegistry
from .repository import TRPGRepository
from .session_runtime import ENDED, PAUSED, RUNNING, SessionRuntime
from .storage import now_text, read_json, write_json
from .session_room import SessionRoomService
from .statuses import StatusDatabase
from .security import ArchiveLimitError

VALID_ROLES = {"player", "dm"}


class UserRepository(Protocol):
    def list_users(self) -> list[dict[str, Any]]: ...
    def get_user(self, user_id: str) -> dict[str, Any]: ...
    def create_user(self, display_name: str) -> dict[str, Any]: ...
    def add_identity(self, user_id: str, identity: dict[str, Any]) -> dict[str, Any]: ...
    def policies(self) -> dict[str, Any]: ...
    def set_policy(self, session_id: str, policy: dict[str, Any]) -> None: ...


class JsonUserRepository:
    def __init__(self, root: Path) -> None:
        self.users_path = root / "users" / "users.json"
        self.policies_path = root / "users" / "session_join_policies.json"

    def _data(self) -> dict[str, Any]:
        return read_json(self.users_path, {"schema_version": "rpg_users_v21", "users": []})

    def list_users(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self._data().get("users", [])]

    def get_user(self, user_id: str) -> dict[str, Any]:
        for item in self.list_users():
            if str(item.get("user_id")) == user_id:
                return item
        raise ValueError("本地用户不存在。")

    def create_user(self, display_name: str) -> dict[str, Any]:
        name = display_name.strip()
        if not name:
            raise ValueError("请输入用户名称。")
        data = self._data()
        stamp = now_text()
        user = {"user_id": str(uuid.uuid4()), "display_name": name, "identities": [], "created_at": stamp, "updated_at": stamp}
        data.setdefault("users", []).append(user)
        data["updated_at"] = stamp
        write_json(self.users_path, data)
        return dict(user)

    def add_identity(self, user_id: str, identity: dict[str, Any]) -> dict[str, Any]:
        data = self._data()
        for user in data.get("users", []):
            if str(user.get("user_id")) == user_id:
                user.setdefault("identities", []).append(dict(identity))
                user["updated_at"] = now_text()
                data["updated_at"] = user["updated_at"]
                write_json(self.users_path, data)
                return dict(user)
        raise ValueError("本地用户不存在。")

    def policies(self) -> dict[str, Any]:
        return read_json(self.policies_path, {"schema_version": "rpg_session_join_policies_v21", "sessions": {}})

    def set_policy(self, session_id: str, policy: dict[str, Any]) -> None:
        data = self.policies()
        data.setdefault("sessions", {})[session_id] = dict(policy)
        data["updated_at"] = now_text()
        write_json(self.policies_path, data)


class LobbyService:
    def __init__(self, root: Path, users: UserRepository | None = None) -> None:
        self.root = root
        self.users = users or JsonUserRepository(root)
        self.participants = ParticipantRegistry(root)
        self.characters = CharacterManager(root)
        self.cases = CaseManager(root)
        self.sessions = SessionRuntime(root)
        self.rooms = SessionRoomService(root)
        self.repository = TRPGRepository(root)
        self.statuses = StatusDatabase(root / "status" / "Buff_Debuff.json")

    def list_users(self) -> list[dict[str, Any]]:
        return [self._user_summary(item) for item in self.users.list_users()]

    def create_user(self, display_name: str) -> dict[str, Any]:
        return self._user_summary(self.users.create_user(display_name))

    def identity(self, user_id: str, role: str) -> dict[str, Any]:
        self._role(role)
        user = self.users.get_user(user_id)
        identity = self._find_identity(user, role)
        if not identity:
            raise ValueError("该身份尚未创建。")
        participant = self._owned_participant(user, str(identity.get("participant_id", "")), role)
        return {"user": self._user_summary(user), "identity": dict(identity), "participant": self._participant_summary(participant)}

    def create_identity(self, user_id: str, role: str) -> dict[str, Any]:
        self._role(role)
        user = self.users.get_user(user_id)
        existing = self._find_identity(user, role)
        if existing:
            raise ValueError("该身份已经存在。")
        identity_id = str(uuid.uuid4())
        participant = self.participants.create(
            HUMAN_PLAYER if role == "player" else HUMAN_DM,
            f"{user.get('display_name', '')} · {'玩家' if role == 'player' else '主持人'}",
            metadata={"local_user_id": user_id, "identity_id": identity_id, "lobby_role": role},
        )
        identity = {"identity_id": identity_id, "role": role, "participant_id": participant["participant_id"], "created_at": now_text()}
        saved = self.users.add_identity(user_id, identity)
        return {"user": self._user_summary(saved), "identity": identity, "participant": self._participant_summary(participant)}

    def player_view(self, user_id: str) -> dict[str, Any]:
        owned = self.identity(user_id, "player")
        self._reconcile_ended_rooms()
        participant_id = owned["participant"]["participant_id"]
        lobby = self.characters.list_available_characters(participant_id)
        memberships = self.rooms.my_memberships(user_id, participant_id)
        memberships = [item for item in memberships if not item.get("hidden_from_lobby")]
        sessions = []
        for membership in memberships:
            room = dict(membership.get("room", {}))
            session_id = str(room.get("session_id", ""))
            if membership.get("hidden_from_lobby") or not session_id:
                continue
            try:
                runtime = self.sessions.load_session(session_id)
            except ValueError:
                continue
            if membership.get("status") == "approved" and room.get("status") == "RUNNING" and runtime.get("status") in {RUNNING, PAUSED}:
                sessions.append(self._session_summary(runtime, {"join_policy": "closed"}))
        return {**owned, "characters": lobby.get("available_characters", []), "my_characters": lobby.get("my_characters", []),
                "rooms": self.rooms.list_public_rooms(),
                "memberships": memberships, "sessions": sessions}

    def create_character(self, payload: dict[str, Any]) -> dict[str, Any]:
        user_id = str(payload.get("user_id", ""))
        participant = self._validate_request_identity(user_id, str(payload.get("participant_id", "")), "player")
        data = dict(payload.get("character", payload))
        data.pop("user_id", None); data.pop("participant_id", None)
        return self.characters.create_player_character(data, participant_id=participant["participant_id"], created_by=participant["participant_id"], preset=False)

    def unbind_character(self, payload: dict[str, Any]) -> dict[str, Any]:
        user_id = str(payload.get("user_id", "")); participant_id = str(payload.get("participant_id", "")); character_id = str(payload.get("character_id", ""))
        self._validate_request_identity(user_id, participant_id, "player")
        data = self.rooms._data()
        for membership in data.get("memberships", []):
            if membership.get("participant_id") != participant_id or membership.get("character_id") != character_id or membership.get("status") != "approved": continue
            room = self.rooms._room(data, str(membership.get("room_id", "")))
            if room.get("status") == "RUNNING": raise PermissionError("Cannot unbind a Character used by a RUNNING Session.")
            membership["status"] = "left"; membership["updated_at"] = now_text()
        participant = self.participants.unbind_character(participant_id, character_id)
        self.rooms._save(data)
        return {"unbound": True, "character_id": character_id, "participant": self._participant_summary(participant)}

    def join_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        raise PermissionError("Direct Session joining is disabled; submit a Room join request.")
        user_id = str(payload.get("user_id", "")); participant_id = str(payload.get("participant_id", ""))
        self._validate_request_identity(user_id, participant_id, "player")
        session_id = str(payload.get("session_id", "")); character_id = str(payload.get("character_id", ""))
        state = self.sessions.load_session(session_id)
        if state.get("status") not in {RUNNING, PAUSED}:
            raise ValueError("当前 Session 不可加入。")
        policy = dict(self.users.policies().get("sessions", {}).get(session_id, {}))
        if policy.get("join_policy", "closed") != "open":
            raise PermissionError("当前 Session 未开放加入。")
        result = self.characters.bind_character_to_participant(participant_id, character_id, session_id)
        return {"joined": True, "participant": self._participant_summary(result["participant"]), "character": result["character"], "session": self._session_summary(result["session"], policy)}

    def dm_view(self, user_id: str) -> dict[str, Any]:
        owned = self.identity(user_id, "dm")
        self._reconcile_ended_rooms()
        identity_id = owned["identity"]["identity_id"]
        policies = self.users.policies().get("sessions", {})
        participant_id = str(owned["participant"]["participant_id"])
        sessions = [self._session_summary(item, policies.get(str(item.get("session_id", "")), {})) for item in self._runtime_sessions()
                    if item.get("status") in {RUNNING, PAUSED}
                    and participant_id not in item.get("hidden_for_participants", [])
                    and (policies.get(str(item.get("session_id", "")), {}).get("created_by_identity_id") == identity_id
                         or participant_id in item.get("participants", []))]
        cases = [{"case_id": item.get("case_id", ""), "title": item.get("title", ""), "source": item.get("source", ""), "status": item.get("status", ""), "linked_session_id": item.get("linked_session_id", "")}
                 for item in self.cases.list_cases() if item.get("owner_user_id") == user_id and item.get("owner_participant_id") == participant_id]
        rooms_data = self.rooms._data()
        rooms = [self.rooms.get_room(str(room.get("room_id")), user_id, owned["participant"]["participant_id"])
                 for room in rooms_data.get("rooms", []) if room.get("dm_user_id") == user_id
                 and participant_id not in room.get("hidden_for_participants", [])]
        known_session_ids = {str(item.get("session_id", "")) for item in sessions}
        for room in rooms:
            session_id = str(room.get("session_id", ""))
            if room.get("status") == "RUNNING" and participant_id not in room.get("hidden_for_participants", []) and session_id and session_id not in known_session_ids:
                runtime = self.sessions.load_session(session_id)
                if runtime.get("status") in {RUNNING, PAUSED}:
                    sessions.append(self._session_summary(runtime, {"join_policy": "closed"}))
        character_lobby = self.characters.list_available_characters(owned["participant"]["participant_id"])
        return {**owned, "cases": cases, "sessions": sessions, "rooms": rooms,
                "characters": character_lobby.get("available_characters", [])}

    def create_case(self, payload: dict[str, Any]) -> dict[str, Any]:
        participant = self._validate_request_identity(str(payload.get("user_id", "")), str(payload.get("participant_id", "")), "dm")
        case = self.cases.create_case(str(payload.get("title", "")), source="live_human_dm", created_by=participant["participant_id"],
            public_intro=str(payload.get("public_intro", "")), owner_user_id=str(payload.get("user_id", "")),
            owner_participant_id=participant["participant_id"])
        return self._case_summary(case)

    def generate_case(self, payload: dict[str, Any]) -> dict[str, Any]:
        user_id = str(payload.get("user_id", ""))
        participant = self._validate_request_identity(user_id, str(payload.get("participant_id", "")), "dm")
        provider_id = str(payload.get("provider_profile_id", "")).strip()
        if not provider_id:
            raise ValueError("请选择用于生成案件的模型连接。")
        if provider_id != "mock":
            connection = ConnectionCatalog(self.root).get(provider_id, user_id, allow_legacy=False)
            if connection.get("credential_status") != "active" and connection.get("transport") != "ollama_chat":
                raise PermissionError("模型连接不属于当前账号或尚未启用。")
        provider = ProviderCatalog(self.root).get(provider_id)
        result = provider.generate({
            "case_generation": True,
            "runtime_role": "dm",
            "generation_brief": str(payload.get("generation_brief", "")).strip(),
            "response_protocol": {
                "response_type": "case_package",
                "required": ["title", "public_intro", "dm_hidden", "locations", "npcs", "events", "initial_clues"],
                "allowed_visibility": ["public", "dm_hidden"],
            },
        }).to_dict()
        error_code = str(result.get("metadata", {}).get("error_code", ""))
        if error_code:
            try:
                error_data = json.loads(str(result.get("content", "{}")))
            except json.JSONDecodeError:
                error_data = {}
            raise ValueError(str(error_data.get("message", "AI 模型调用失败。")))
        try:
            generated = json.loads(str(result.get("content", "")))
        except json.JSONDecodeError as exc:
            raise ValueError("AI DM 返回的案件不是有效 JSON。") from exc
        case_package = self._validate_generated_case(generated)
        case = self.cases.create_generated_case(case_package, participant["participant_id"], user_id,
            participant["participant_id"])
        return self._case_summary(case)

    @staticmethod
    def _validate_generated_case(generated: Any) -> dict[str, Any]:
        if not isinstance(generated, dict) or generated.get("response_type") != "case_package":
            raise ValueError("AI DM 必须返回单个 case_package JSON 对象。")
        forbidden = {"case_id", "owner_user_id", "owner_participant_id", "created_by", "source", "status",
                     "session_id", "linked_session_id", "roll", "random_result", "state_update"}
        if forbidden.intersection(generated):
            raise ValueError("AI DM 案件包含禁止的所有权、运行状态或随机结果字段。")
        title = str(generated.get("title", "")).strip()
        public_intro = str(generated.get("public_intro", "")).strip()
        if not title or not public_intro:
            raise ValueError("AI DM 生成的案件必须包含标题和公开简介。")
        collections = ("dm_hidden", "locations", "npcs", "events", "initial_clues")
        for name in collections:
            value = generated.get(name)
            if not isinstance(value, list) or not value:
                raise ValueError(f"AI DM 生成的案件必须包含非空 {name} 数组。")
        for name in ("locations", "npcs", "events", "initial_clues"):
            for item in generated[name]:
                if not isinstance(item, dict):
                    raise ValueError(f"AI DM 生成的 {name} 条目必须是 JSON 对象。")
                if str(item.get("visibility", "public")) not in {"public", "dm_hidden"}:
                    raise ValueError("案件创建前的 AI 内容只允许 public 或 dm_hidden 可见性。")
        return {key: generated[key] for key in ("title", "public_intro", *collections)}

    def import_character_resource(self, payload: dict[str, Any]) -> dict[str, Any]:
        participant = self._resource_participant(payload, dm_only=False)
        with self._uploaded_docx(payload) as path:
            character_id = self.repository.import_character_docx(path)
        character = self.repository.load_character(character_id)
        name = str(character.get("current", {}).get("name", "") or character.get("base", {}).get("name", "") or character_id)
        return {"status": "imported", "id": character_id, "name": name, "message": f"人物已导入或刷新：{name}（{character_id}）", "imported_by": participant["participant_id"]}

    def import_npc_resources(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._resource_participant(payload, dm_only=True)
        with self._uploaded_docx(payload) as path:
            rows = self.repository.import_npc_docx(path)
        return {"status": "completed", "results": self._safe_import_rows(rows), "message": self._import_summary("NPC", rows)}

    def import_event_resources(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._resource_participant(payload, dm_only=True)
        participants = [str(item).strip() for item in payload.get("participants", []) if str(item).strip()]
        with self._uploaded_docx(payload) as path:
            rows = self.repository.import_events_from_docx(path, participants, source_label=Path(str(payload.get("filename", ""))).name)
        return {"status": "completed", "results": self._safe_import_rows(rows), "message": self._import_summary("事件", rows)}

    def create_status_resource(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._resource_participant(payload, dm_only=True)
        item = {
            "name": str(payload.get("name", "")).strip(), "type": str(payload.get("type", "")).strip(),
            "effect": str(payload.get("effect", "")).strip(), "description": str(payload.get("description", "")).strip(),
        }
        if not item["name"]:
            raise ValueError("请输入状态名称。")
        self.statuses.add(item)
        return {"status": "created", "item": item, "message": f"状态词条已创建：{item['name']}（{item['type']}）"}

    def _resource_participant(self, payload: dict[str, Any], dm_only: bool) -> dict[str, Any]:
        user_id = str(payload.get("user_id", "")); participant_id = str(payload.get("participant_id", ""))
        user = self.users.get_user(user_id)
        identity = next((dict(item) for item in user.get("identities", []) if str(item.get("participant_id", "")) == participant_id), None)
        if not identity:
            raise PermissionError("当前 Participant 不属于所选账号。")
        role = str(identity.get("role", ""))
        if role not in VALID_ROLES or (dm_only and role != "dm"):
            raise PermissionError("该资料操作仅允许当前账号的 DM 身份使用。" if dm_only else "请先创建 Player 或 DM 身份。")
        return self._owned_participant(user, participant_id, role)

    def _uploaded_docx(self, payload: dict[str, Any]):
        supplied_name = str(payload.get("filename", ""))
        filename = Path(supplied_name).name
        encoded = str(payload.get("content_base64", ""))
        if not filename.lower().endswith(".docx") or filename != supplied_name or not 1 <= len(filename) <= 255:
            raise ValueError("请选择 .docx Word 文档。")
        if not encoded or len(encoded) > 14_000_000:
            raise ValueError("DOCX 文件为空或超过 10 MB。")
        try:
            content = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("DOCX 上传内容不是有效 Base64。") from exc
        if len(content) > 10 * 1024 * 1024:
            raise ValueError("DOCX 文件不能超过 10 MB。")
        if not content.startswith(b"PK"):
            raise ValueError("文件不是有效的 DOCX 文档。")
        temp = tempfile.TemporaryDirectory(prefix="trpg_docx_import_")
        path = Path(temp.name) / filename
        path.write_bytes(content)
        try:
            with zipfile.ZipFile(path) as archive:
                infos = archive.infolist()
                if len(infos) > 2_000:
                    raise ArchiveLimitError("DOCX ZIP 条目不能超过 2,000。")
                total_size = 0
                for info in infos:
                    normalized = PurePosixPath(info.filename.replace("\\", "/"))
                    if normalized.is_absolute() or ".." in normalized.parts or (normalized.parts and normalized.parts[0].endswith(":")):
                        raise ArchiveLimitError("DOCX ZIP 包含不安全路径。")
                    if info.flag_bits & 0x1:
                        raise ArchiveLimitError("不接受加密 DOCX ZIP 条目。")
                    file_type = (info.external_attr >> 16) & 0o170000
                    if file_type not in {0, 0o040000, 0o100000}:
                        raise ArchiveLimitError("DOCX ZIP 包含不安全条目类型。")
                    if info.file_size > 20 * 1024 * 1024:
                        raise ArchiveLimitError("DOCX ZIP 单条目解压后不能超过 20 MB。")
                    if info.file_size and info.file_size / max(1, info.compress_size) > 100:
                        raise ArchiveLimitError("DOCX ZIP 压缩比超过安全限制。")
                    total_size += info.file_size
                    if total_size > 50 * 1024 * 1024:
                        raise ArchiveLimitError("DOCX ZIP 解压总量不能超过 50 MB。")
                document = archive.getinfo("word/document.xml") if "word/document.xml" in archive.namelist() else None
                if document is None:
                    raise ValueError("文件不是有效的 DOCX 文档。")
                if document.file_size > 10 * 1024 * 1024:
                    raise ArchiveLimitError("word/document.xml 不能超过 10 MB。")
                archive.read(document)
        except (zipfile.BadZipFile, OSError, KeyError) as exc:
            temp.cleanup()
            raise ValueError("文件不是有效的 DOCX 文档。") from exc
        except Exception:
            temp.cleanup()
            raise
        class UploadedDocx:
            def __enter__(self): return path
            def __exit__(self, *_args): temp.cleanup()
        return UploadedDocx()

    @staticmethod
    def _safe_import_rows(rows: list[dict[str, Any]]) -> list[dict[str, str]]:
        return [{key: str(item.get(key, "")) for key in ("status", "id", "name", "reason") if item.get(key, "") != ""} for item in rows]

    @staticmethod
    def _import_summary(label: str, rows: list[dict[str, Any]]) -> str:
        imported = len([item for item in rows if item.get("status") == "imported"])
        skipped = len([item for item in rows if item.get("status") == "skipped"])
        return f"{label}导入完成：新增 {imported}，重复跳过 {skipped}。"

    def import_case(self, payload: dict[str, Any]) -> dict[str, Any]:
        participant = self._validate_request_identity(str(payload.get("user_id", "")), str(payload.get("participant_id", "")), "dm")
        package = payload.get("case_package")
        if not isinstance(package, dict):
            raise ValueError("案件导入包必须是 JSON 对象。")
        with tempfile.TemporaryDirectory(prefix="trpg_case_import_") as temp:
            path = Path(temp) / "case_package.json"
            path.write_text(json.dumps(package, ensure_ascii=False), encoding="utf-8")
            case = self.cases.import_case_package(path, created_by=participant["participant_id"])
        case["owner_user_id"] = str(payload.get("user_id", "")); case["owner_participant_id"] = participant["participant_id"]
        case.pop("legacy_unowned", None); self.cases._save_case(case)
        return self._case_summary(case)

    def start_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        raise PermissionError("Direct Session creation is disabled; create and start a Room.")
        user_id = str(payload.get("user_id", "")); participant_id = str(payload.get("participant_id", ""))
        self._validate_request_identity(user_id, participant_id, "dm")
        identity = self.identity(user_id, "dm")["identity"]
        result = self.cases.start_case_session(str(payload.get("case_id", "")), str(payload.get("title", "")), [participant_id], actor=participant_id)
        session_id = str(result["session"]["session_id"])
        policy = {"join_policy": "open", "created_by_identity_id": identity["identity_id"], "dm_participant_id": participant_id, "created_at": now_text()}
        self.users.set_policy(session_id, policy)
        return {"case": self._case_summary(result["case"]), "session": self._session_summary(result["session"], policy)}

    def validate_entry(self, user_id: str, participant_id: str, role: str, session_id: str = "") -> dict[str, Any]:
        participant = self._validate_request_identity(user_id, participant_id, role)
        session = {}
        if session_id:
            session = self.sessions.load_session(session_id)
            if participant_id not in session.get("participants", []):
                raise PermissionError("当前身份不属于该 Session。")
            if session.get("status") not in {RUNNING, PAUSED}:
                raise PermissionError("该 Session 已结束，不能继续进入。")
            if participant_id in session.get("hidden_for_participants", []):
                raise PermissionError("该 Session 已从当前面板移除。")
        return {"valid": True, "participant": self._participant_summary(participant), "session": session}

    def archive_session(self, payload: dict[str, Any], role: str) -> dict[str, Any]:
        user_id = str(payload.get("user_id", "")); participant_id = str(payload.get("participant_id", "")); session_id = str(payload.get("session_id", ""))
        self._validate_request_identity(user_id, participant_id, role)
        state = self.sessions.load_session(session_id)
        if participant_id not in state.get("participants", []):
            raise PermissionError("当前身份不属于该 Session。")
        if state.get("status") != ENDED:
            raise PermissionError("只有已结束 Session 可以从面板移除。")
        runtime = self.sessions.archive_for_participant(session_id, participant_id)
        room = self.rooms.archive_session(session_id, participant_id)
        return {"archived": True, "session": runtime, "room": room}

    def delete_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        user_id = str(payload.get("user_id", "")); participant_id = str(payload.get("participant_id", "")); session_id = str(payload.get("session_id", ""))
        self._validate_request_identity(user_id, participant_id, "dm")
        state = self.sessions.load_session(session_id)
        if state.get("status") != ENDED:
            raise PermissionError("只有已结束 Session 可以永久删除。")
        room_data = self.rooms._data()
        room = next((item for item in room_data.get("rooms", []) if str(item.get("session_id", "")) == session_id), None)
        if room is None or room.get("dm_user_id") != user_id or room.get("dm_participant_id") != participant_id:
            raise PermissionError("只有创建该 Session 的 DM 可以永久删除。")
        room_result = self.rooms.delete_session(session_id)
        runtime_result = self.sessions.delete_session(session_id)
        return {"deleted": True, "session_id": session_id, "room": room_result, "runtime": runtime_result}

    def _runtime_sessions(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self.sessions._runtime().get("sessions", [])]

    def _reconcile_ended_rooms(self) -> None:
        runtime_by_id = {str(item.get("session_id", "")): str(item.get("status", "")) for item in self._runtime_sessions()}
        data = self.rooms._data()
        stale_ids = [str(room.get("session_id", "")) for room in data.get("rooms", [])
                     if room.get("status") == "RUNNING" and runtime_by_id.get(str(room.get("session_id", ""))) == ENDED]
        for session_id in stale_ids:
            self.rooms.finish_session(session_id)

    def _validate_request_identity(self, user_id: str, participant_id: str, role: str) -> dict[str, Any]:
        owned = self.identity(user_id, role)
        if str(owned["identity"].get("participant_id")) != participant_id:
            raise PermissionError("Participant 不属于当前用户身份。")
        return self.participants.get(participant_id).to_dict()

    def _owned_participant(self, user: dict[str, Any], participant_id: str, role: str) -> dict[str, Any]:
        participant = self.participants.get(participant_id).to_dict()
        expected = HUMAN_PLAYER if role == "player" else HUMAN_DM
        metadata = dict(participant.get("metadata", {}))
        if participant.get("participant_type") != expected or metadata.get("local_user_id") != user.get("user_id"):
            raise PermissionError("Participant 不属于当前用户身份。")
        return participant

    def _find_identity(self, user: dict[str, Any], role: str) -> dict[str, Any]:
        return next((dict(item) for item in user.get("identities", []) if item.get("role") == role), {})

    def _role(self, role: str) -> None:
        if role not in VALID_ROLES:
            raise ValueError("身份必须是 player 或 dm。")

    def _user_summary(self, user: dict[str, Any]) -> dict[str, Any]:
        return {"user_id": user.get("user_id", ""), "display_name": user.get("display_name", ""), "identities": [{"identity_id": item.get("identity_id", ""), "role": item.get("role", ""), "participant_id": item.get("participant_id", "")} for item in user.get("identities", [])], "created_at": user.get("created_at", ""), "updated_at": user.get("updated_at", "")}

    def _participant_summary(self, participant: dict[str, Any]) -> dict[str, Any]:
        return {"participant_id": participant.get("participant_id", ""), "participant_type": participant.get("participant_type", ""), "display_name": participant.get("display_name", ""), "controlled_character_ids": list(participant.get("controlled_character_ids", []))}

    def _session_summary(self, session: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
        return {"session_id": session.get("session_id", ""), "title": session.get("title", ""), "scenario_id": session.get("scenario_id", ""), "status": session.get("status", ""), "join_policy": policy.get("join_policy", "closed")}

    def _case_summary(self, case: dict[str, Any]) -> dict[str, Any]:
        return {"case_id": case.get("case_id", ""), "title": case.get("title", ""), "source": case.get("source", ""), "status": case.get("status", ""), "linked_session_id": case.get("linked_session_id", "")}
