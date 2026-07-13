"""Participant-shared Session archives and idempotent case-finalization memory."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from .event_engine import EventEngine
from .experiences import ExperienceManager
from .participants import ParticipantRegistry
from .repository import TRPGRepository
from .storage import now_text, read_json, read_jsonl, write_json


ENDED = "ended"
DM_HIDDEN = "dm_hidden"
STRUCTURED_NPC_TYPES = {"event_triggered", "event_resolved", "dm_event_triggered", "dm_event_resolved", "conclusion_npc_update_approved"}


class SessionArchiveService:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.archives_dir = root / "sessions" / "archives"
        self.runtime_path = root / "sessions" / "runtime_sessions.json"
        self.rooms_path = root / "rooms" / "session_rooms.json"
        self.users_path = root / "users" / "users.json"
        self.participants = ParticipantRegistry(root)
        self.repo = TRPGRepository(root)
        self.events = EventEngine(root)
        self.experiences = ExperienceManager(root)

    def archive_path(self, session_id: str) -> Path:
        return self.archives_dir / f"{session_id}.json"

    def create_archive(self, session_id: str) -> dict[str, Any]:
        path = self.archive_path(session_id)
        state = self._state(session_id)
        if path.exists():
            existing = read_json(path, {})
            if self._matches_state(existing, state):
                self._mark_runtime(session_id, "available", str(existing.get("archive_created_at", "")))
                return existing
            self._preserve_conflicting_archive(path, existing)
        if state.get("status") != ENDED:
            raise ValueError("Session must be ended before it can be archived.")
        records = read_jsonl(self.root / "sessions" / f"{session_id}.jsonl")
        indexed = list(enumerate(records)); indexed.sort(key=lambda pair: (str(pair[1].get("time", "")), pair[0]))
        ordered = [dict(item) for _, item in indexed]
        archive = {
            "schema_version": "rpg_session_shared_archive_v1", "session_id": session_id,
            "case_id": str(state.get("scenario_id", "")), "title": str(state.get("title", "") or f"Session {session_id}"),
            "created_at": str(state.get("created_at", "")), "ended_at": str(state.get("ended_at", "")),
            "archive_created_at": now_text(), "participants": [str(item) for item in state.get("participants", [])],
            "character_bindings": [dict(item) for item in state.get("released_character_bindings", [])],
            "shared_records": [item for item in ordered if str(item.get("visibility", "public")) != DM_HIDDEN],
            "dm_hidden_records": [item for item in ordered if str(item.get("visibility", "public")) == DM_HIDDEN],
            "finalization": {"status": "pending_case_archive"},
        }
        self.archives_dir.mkdir(parents=True, exist_ok=True); write_json(path, archive)
        self._mark_runtime(session_id, "available", archive["archive_created_at"])
        return archive

    @staticmethod
    def _matches_state(archive: dict[str, Any], state: dict[str, Any]) -> bool:
        return bool(
            str(archive.get("session_id", "")) == str(state.get("session_id", ""))
            and str(archive.get("created_at", ""))
            and str(archive.get("created_at", "")) == str(state.get("created_at", ""))
        )

    def _preserve_conflicting_archive(self, path: Path, archive: dict[str, Any]) -> Path:
        identity = str(archive.get("created_at", "") or archive.get("archive_created_at", "") or "unknown")
        identity = re.sub(r"[^0-9A-Za-z_-]+", "-", identity).strip("-") or "unknown"
        candidate = path.with_name(f"{path.stem}.conflict-{identity}{path.suffix}")
        counter = 2
        while candidate.exists():
            candidate = path.with_name(f"{path.stem}.conflict-{identity}-{counter}{path.suffix}")
            counter += 1
        path.replace(candidate)
        return candidate

    def view_archive(self, user_id: str, participant_id: str, session_id: str) -> dict[str, Any]:
        participant = self._authorize(user_id, participant_id, session_id)
        archive = self.create_archive(session_id)
        result = {key: value for key, value in archive.items() if key != "dm_hidden_records"}
        conclusion = self._conclusion(session_id)
        if conclusion:
            result["conclusion"] = conclusion if participant.get("participant_type") in {"human_dm", "ai_dm"} else {key: conclusion.get(key) for key in ("session_id", "case_id", "title", "final_status", "public_summary", "luck_summary", "archived_at")}
            if conclusion.get("public_summary"):
                result.setdefault("shared_records", []).append({"time": conclusion.get("archived_at", ""), "entry_type": "conclusion_public_summary", "actor": "Aftermath", "visibility": "public", "viewers": [], "payload": {"message": conclusion.get("public_summary", "")}})
        if participant.get("participant_type") in {"human_dm", "ai_dm"}:
            result["dm_hidden_records"] = archive.get("dm_hidden_records", [])
        return result

    def finalize_case(self, case_id: str, actor: str = "") -> list[dict[str, Any]]:
        states = [item for item in read_json(self.runtime_path, {"sessions": []}).get("sessions", []) if str(item.get("scenario_id", "")) == str(case_id) and item.get("status") == ENDED]
        return [self.finalize_session(str(item.get("session_id", "")), actor) for item in states]

    def finalize_session(self, session_id: str, actor: str = "") -> dict[str, Any]:
        archive = self.create_archive(session_id); finalization = dict(archive.get("finalization", {}))
        if finalization.get("status") == "finalized":
            return finalization
        event_id = f"session_archive_{session_id}"
        try:
            self.events.get_definition(event_id)
        except ValueError:
            self.events.define_event(archive.get("title", event_id), archive.get("case_id", ""), self._public_summary(archive), event_id=event_id)
        links = self._character_links(archive, event_id, actor)
        world_entry_id = self._world_entry(archive, event_id)
        npc_updates = self._npc_history(archive, event_id, actor)
        finalization = {"status": "finalized", "finalized_at": now_text(), "event_id": event_id, "experience_links": links, "world_entry_id": world_entry_id, "npc_history": npc_updates}
        archive["finalization"] = finalization; write_json(self.archive_path(session_id), archive)
        self._mark_runtime(session_id, "finalized", str(archive.get("archive_created_at", "")))
        return finalization

    def _character_links(self, archive: dict[str, Any], event_id: str, actor: str) -> list[dict[str, str]]:
        existing = self.experiences._link_data().get("links", [])
        results = []
        for binding in archive.get("character_bindings", []):
            participant_id = str(binding.get("participant_id", "")); character_id = str(binding.get("character_id", ""))
            if not character_id: continue
            old = next((item for item in existing if item.get("target_type") == "character" and str(item.get("target_id")) == character_id and str(item.get("session_id")) == archive.get("session_id")), None)
            link = old or self.experiences.attach_event_to_character(character_id, event_id, "participant", self._character_summary(archive, participant_id, character_id), "", {}, archive.get("session_id", ""), archive.get("case_id", ""), actor, "session_archive")
            results.append({"character_id": character_id, "link_id": str(link.get("link_id", ""))})
        return results

    def _world_entry(self, archive: dict[str, Any], event_id: str) -> str:
        source = f"session:{archive.get('session_id', '')}"
        old = next((item for item in self.repo.list_world_entries(include_deleted=True) if item.get("source_file") == source and item.get("category") == "session_archive"), None)
        if old: return str(old.get("id", ""))
        characters = [str(item.get("character_id", "")) for item in archive.get("character_bindings", []) if item.get("character_id")]
        content = f"案件：{archive.get('case_id', '')}\nSession：{archive.get('session_id', '')}\n参与角色：{', '.join(characters)}\n归档事件：{event_id}\n{self._public_summary(archive)}"
        return self.repo.add_world_entry(str(archive.get("title", "")), content, "session_archive", source_file=source, signature=f"session_archive:{archive.get('session_id', '')}")

    def _npc_history(self, archive: dict[str, Any], event_id: str, actor: str) -> list[dict[str, str]]:
        npc_ids: set[str] = set()
        for record in archive.get("shared_records", []) + archive.get("dm_hidden_records", []):
            if str(record.get("entry_type", "")) not in STRUCTURED_NPC_TYPES: continue
            payload = dict(record.get("payload", {}));
            if payload.get("npc_id"): npc_ids.add(str(payload["npc_id"]))
            npc_ids.update(str(item) for item in payload.get("npc_ids", []) if str(item))
        results = []
        existing_links = self.experiences._link_data().get("links", [])
        for npc_id in sorted(npc_ids):
            if not self.repo.load_npc(npc_id, include_secret=True).get("current"): continue
            history = read_jsonl(self.root / "npcs" / "history" / f"{npc_id}.jsonl")
            if not any(item.get("action") == "session_archive" and str(item.get("session_id")) == archive.get("session_id") for item in history):
                self.repo.append_npc_history(npc_id, {"action": "session_archive", "session_id": archive.get("session_id", ""), "event_id": event_id, "case_id": archive.get("case_id", ""), "actor": actor})
            old = next((item for item in existing_links if item.get("target_type") == "npc" and str(item.get("target_id")) == npc_id and str(item.get("session_id")) == archive.get("session_id")), None)
            link = old or self.experiences.attach_event_to_npc(npc_id, event_id, "involved", "本 NPC 在结构化 Session 记录中被明确关联。", "", {}, archive.get("session_id", ""), archive.get("case_id", ""), actor, "session_archive")
            results.append({"npc_id": npc_id, "event_id": event_id, "link_id": str(link.get("link_id", ""))})
        return results

    def _authorize(self, user_id: str, participant_id: str, session_id: str) -> dict[str, Any]:
        user = next((item for item in read_json(self.users_path, {"users": []}).get("users", []) if str(item.get("user_id")) == user_id), None)
        if not user or not any(str(item.get("participant_id")) == participant_id for item in user.get("identities", [])):
            raise PermissionError("Participant 不属于当前账号。")
        state = self._state(session_id); rooms = read_json(self.rooms_path, {"rooms": [], "memberships": []})
        room = next((item for item in rooms.get("rooms", []) if str(item.get("session_id")) == session_id), {})
        member = any(str(item.get("participant_id")) == participant_id and item.get("room_id") == room.get("room_id") for item in rooms.get("memberships", []))
        if participant_id not in state.get("participants", []) and not member and not (room.get("dm_user_id") == user_id and room.get("dm_participant_id") == participant_id):
            raise PermissionError("当前身份没有参与该 Session。")
        return self.participants.get(participant_id).to_dict()

    def _state(self, session_id: str) -> dict[str, Any]:
        for item in read_json(self.runtime_path, {"sessions": []}).get("sessions", []):
            if str(item.get("session_id")) == str(session_id): return dict(item)
        raise ValueError(f"runtime session not found: {session_id}")

    def _mark_runtime(self, session_id: str, status: str, created_at: str) -> None:
        data = read_json(self.runtime_path, {"schema_version": "rpg_session_runtime_v10", "sessions": []})
        for item in data.get("sessions", []):
            if str(item.get("session_id")) == str(session_id): item.update({"archive_status": status, "archive_created_at": created_at}); break
        write_json(self.runtime_path, data)

    def _public_summary(self, archive: dict[str, Any]) -> str:
        conclusion = self._conclusion(str(archive.get("session_id", "")))
        if str(conclusion.get("public_summary", "")).strip():
            return str(conclusion.get("public_summary", "")).strip()
        records = archive.get("shared_records", []); narrations = [str(item.get("payload", {}).get("message", "")) for item in records if item.get("entry_type") == "dm_public_narration" and item.get("payload", {}).get("message")]
        return "\n".join(narrations[-8:]) or f"{archive.get('title', '')} 已结束，共保存 {len(records)} 条共享记录。"

    def _conclusion(self, session_id: str) -> dict[str, Any]:
        data = read_json(self.root / "aftermath" / "conclusions.json", {"conclusions": []})
        return next((dict(item) for item in data.get("conclusions", []) if str(item.get("session_id", "")) == str(session_id)), {})

    def _character_summary(self, archive: dict[str, Any], participant_id: str, character_id: str) -> str:
        rows = []
        for item in archive.get("shared_records", []):
            payload = dict(item.get("payload", {})); action = dict(payload.get("action", payload.get("action_request", {})))
            if str(item.get("actor", "")) in {participant_id, character_id} or str(action.get("actor_id", "")) == character_id or str(payload.get("participant_id", "")) == participant_id:
                text = str(action.get("intent", "") or payload.get("message", "") or item.get("entry_type", ""))
                if text: rows.append(text)
        details = "\n".join(dict.fromkeys(rows[-20:])) or "本局无单独行动摘要。"
        return f"{archive.get('title', '')}\n时间：{archive.get('created_at', '')} - {archive.get('ended_at', '')}\n{details}\n结案：{self._public_summary(archive)}"
