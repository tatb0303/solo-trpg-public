"""Session Room and Membership outer management layer.

Rooms own pre-session admission. SessionRuntime remains responsible only for
running sessions after an approved room is started.
"""
from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from .case_manager import CaseManager
from .participants import AI_PLAYER, HUMAN_DM, HUMAN_PLAYER, ParticipantRegistry
from .storage import now_text, read_json, transactional_json, write_json

DRAFT = "DRAFT"
RECRUITING = "RECRUITING"
READY = "READY"
RUNNING = "RUNNING"
ENDED = "ENDED"
PENDING = "pending"
APPROVED = "approved"
REJECTED = "rejected"
LEFT = "left"
MEMBERSHIP_ENDED = "ended"
REPLACED = "replaced"


class SessionRoomService:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.path = root / "rooms" / "session_rooms.json"
        self.participants = ParticipantRegistry(root)
        self.cases = CaseManager(root)

    def _data(self) -> dict[str, Any]:
        return read_json(self.path, {"schema_version": "rpg_session_rooms_v1", "rooms": [], "memberships": []})

    def _save(self, data: dict[str, Any]) -> None:
        data["updated_at"] = now_text()
        write_json(self.path, data)

    def _room(self, data: dict[str, Any], room_id: str) -> dict[str, Any]:
        room = next((item for item in data.get("rooms", []) if item.get("room_id") == room_id), None)
        if room is None:
            raise ValueError("Room not found.")
        return room

    def _participant(self, user_id: str, participant_id: str, role: str) -> dict[str, Any]:
        participant = self.participants.get(participant_id).to_dict()
        expected = HUMAN_DM if role == "dm" else HUMAN_PLAYER
        metadata = dict(participant.get("metadata", {}))
        if participant.get("participant_type") != expected or metadata.get("local_user_id") != user_id:
            raise PermissionError("Participant does not belong to this User/role.")
        return participant

    def _owned_room(self, data: dict[str, Any], room_id: str, user_id: str, participant_id: str) -> dict[str, Any]:
        self._participant(user_id, participant_id, "dm")
        room = self._room(data, room_id)
        if room.get("dm_user_id") != user_id or room.get("dm_participant_id") != participant_id:
            raise PermissionError("DM cannot manage another DM's Room.")
        return room

    def _case(self, case_id: str) -> dict[str, Any]:
        case = next((item for item in self.cases.list_cases() if str(item.get("case_id")) == case_id), None)
        if case is None:
            raise ValueError("Case not found.")
        return case

    @transactional_json("path")
    def create_room(self, user_id: str, participant_id: str, title: str, description: str,
                    case_id: str, max_players: int, public_recruiting: bool, host_mode: str = "human",
                    primary_ai_dm_id: str = "") -> dict[str, Any]:
        dm = self._participant(user_id, participant_id, "dm")
        case = self._case(case_id)
        if not title.strip():
            raise ValueError("Room title is required.")
        if int(max_players) < 1:
            raise ValueError("max_players must be at least 1.")
        if host_mode not in {"human", "ai"}: raise ValueError("host_mode must be human or ai")
        data = self._data(); stamp = now_text(); room_id = f"room_{uuid.uuid4().hex[:12]}"
        room = {"room_id": room_id, "title": title.strip(), "description": description.strip(),
                "case_id": case_id, "case_title": case.get("title", ""),
                "case_public_intro": case.get("public_intro", ""), "max_players": int(max_players),
                "public_recruiting": bool(public_recruiting), "status": DRAFT,
                "host_mode": host_mode, "primary_ai_dm_id": primary_ai_dm_id,
                "dm_user_id": user_id, "dm_participant_id": participant_id,
                "dm_name": dm.get("display_name", ""), "session_id": "", "created_at": stamp, "updated_at": stamp}
        data.setdefault("rooms", []).append(room)
        data.setdefault("memberships", []).append({"room_id": room_id, "user_id": user_id,
            "participant_id": participant_id, "character_id": "", "role": "dm", "status": APPROVED,
            "requested_at": stamp, "updated_at": stamp})
        self._save(data)
        return self._room_view(room, data, include_members=True)

    @transactional_json("path")
    def recruit(self, room_id: str, user_id: str, participant_id: str) -> dict[str, Any]:
        data = self._data(); room = self._owned_room(data, room_id, user_id, participant_id)
        if room.get("status") != DRAFT:
            raise ValueError("Only a DRAFT Room can start recruiting.")
        room["status"] = RECRUITING; room["updated_at"] = now_text(); self._save(data)
        return self._room_view(room, data, include_members=True)

    @transactional_json("path")
    def set_public_recruiting(self, room_id: str, user_id: str, participant_id: str, enabled: bool) -> dict[str, Any]:
        data = self._data(); room = self._owned_room(data, room_id, user_id, participant_id)
        if room.get("status") not in {DRAFT, RECRUITING}:
            raise ValueError("Only DRAFT or RECRUITING Rooms can change recruitment visibility.")
        room["public_recruiting"] = bool(enabled); room["updated_at"] = now_text(); self._save(data)
        return self._room_view(room, data, include_members=True)

    def list_public_rooms(self) -> list[dict[str, Any]]:
        data = self._data()
        return [self._room_view(room, data) for room in data.get("rooms", [])
                if room.get("status") == RECRUITING and room.get("public_recruiting") is True]

    def get_room(self, room_id: str, user_id: str = "", participant_id: str = "") -> dict[str, Any]:
        data = self._data(); room = self._room(data, room_id)
        is_dm = bool(user_id and room.get("dm_user_id") == user_id and room.get("dm_participant_id") == participant_id)
        return self._room_view(room, data, include_members=is_dm)

    @transactional_json("path")
    def request_join(self, room_id: str, user_id: str, participant_id: str, character_id: str) -> dict[str, Any]:
        player = self._participant(user_id, participant_id, "player")
        character = self.participants.repo.load_character(character_id)
        data = self._data(); room = self._room(data, room_id)
        if room.get("status") != RECRUITING:
            raise ValueError("Players may only apply to a RECRUITING Room.")
        active = [m for m in data.get("memberships", []) if m.get("room_id") == room_id and m.get("role") == "player" and m.get("status") in {PENDING, APPROVED}]
        if any(m.get("user_id") == user_id for m in active):
            raise ValueError("This User already has an active request for the Room.")
        if len([m for m in active if m.get("status") == APPROVED]) >= int(room.get("max_players", 1)):
            raise ValueError("Room is full.")
        stamp = now_text(); membership = {"room_id": room_id, "user_id": user_id, "participant_id": participant_id,
            "player_name": player.get("display_name", ""), "character_id": character_id,
            "character_name": character.get("name", character_id), "role": "player", "status": PENDING,
            "requested_at": stamp, "updated_at": stamp}
        data.setdefault("memberships", []).append(membership); self._save(data)
        return dict(membership)

    @transactional_json("path")
    def request_ai_join(self, room_id: str, user_id: str, ai_participant_id: str) -> dict[str, Any]:
        participant = self.participants.get(ai_participant_id)
        metadata = dict(participant.metadata)
        if participant.participant_type != AI_PLAYER or metadata.get("owner_user_id") != user_id:
            raise PermissionError("AI Player does not belong to this account.")
        if metadata.get("ai_suspended_reason"):
            raise ValueError("AI Player is suspended until its connection is verified.")
        character_ids = list(participant.controlled_character_ids)
        if len(character_ids) != 1: raise ValueError("AI Player must control exactly one Character.")
        data = self._data(); room = self._room(data, room_id)
        if room.get("status") != RECRUITING: raise ValueError("AI Players may only apply to a RECRUITING Room.")
        active = [m for m in data.get("memberships", []) if m.get("room_id") == room_id and m.get("role") == "player" and m.get("status") in {PENDING, APPROVED}]
        if any(m.get("participant_id") == ai_participant_id for m in active): raise ValueError("AI Player already has an active request for the Room.")
        if len([m for m in active if m.get("status") == APPROVED]) >= int(room.get("max_players", 1)): raise ValueError("Room is full.")
        character_id = str(character_ids[0]); character = self.participants.repo.load_character(character_id)
        if any(m.get("character_id") == character_id and m.get("status") in {PENDING,APPROVED} for m in active): raise ValueError("Character is already requested in this Room.")
        stamp = now_text(); membership = {"room_id":room_id,"user_id":user_id,"participant_id":ai_participant_id,
            "player_name":participant.display_name,"character_id":character_id,"character_name":character.get("name",character_id),
            "role":"player","status":PENDING,"source":"user_byok","requested_at":stamp,"updated_at":stamp}
        data.setdefault("memberships", []).append(membership); self._save(data); return dict(membership)

    def requests(self, room_id: str, user_id: str, participant_id: str) -> list[dict[str, Any]]:
        data = self._data(); self._owned_room(data, room_id, user_id, participant_id)
        return [dict(m) for m in data.get("memberships", []) if m.get("room_id") == room_id and m.get("role") == "player"]

    def my_memberships(self, user_id: str, participant_id: str) -> list[dict[str, Any]]:
        self._participant(user_id, participant_id, "player"); data = self._data()
        result = []
        for membership in data.get("memberships", []):
            if membership.get("user_id") == user_id and membership.get("participant_id") == participant_id:
                item = dict(membership); item["room"] = self._room_view(self._room(data, str(item.get("room_id"))), data)
                result.append(item)
        return result

    @transactional_json("path")
    def approve_join(self, room_id: str, user_id: str, dm_participant_id: str, player_participant_id: str) -> dict[str, Any]:
        data = self._data(); room = self._owned_room(data, room_id, user_id, dm_participant_id)
        if room.get("status") != RECRUITING:
            raise ValueError("Join requests can only be approved while recruiting.")
        membership = self._pending(data, room_id, player_participant_id)
        approved = [m for m in data.get("memberships", []) if m.get("room_id") == room_id and m.get("role") == "player" and m.get("status") == APPROVED]
        if len(approved) >= int(room.get("max_players", 1)):
            raise ValueError("Room is full.")
        self.participants.bind_character(player_participant_id, str(membership.get("character_id")))
        membership["status"] = APPROVED; membership["updated_at"] = now_text(); membership["reviewed_by"] = dm_participant_id
        self._save(data); return dict(membership)

    @transactional_json("path")
    def reject_join(self, room_id: str, user_id: str, dm_participant_id: str, player_participant_id: str) -> dict[str, Any]:
        data = self._data(); self._owned_room(data, room_id, user_id, dm_participant_id)
        membership = self._pending(data, room_id, player_participant_id)
        membership["status"] = REJECTED; membership["updated_at"] = now_text(); membership["reviewed_by"] = dm_participant_id
        self._save(data); return dict(membership)

    @transactional_json("path")
    def leave_room(self, room_id: str, user_id: str, participant_id: str) -> dict[str, Any]:
        self._participant(user_id, participant_id, "player"); data = self._data(); room = self._room(data, room_id)
        if room.get("status") == RUNNING:
            raise ValueError("A RUNNING Session cannot be left through Room admission.")
        membership = next((m for m in reversed(data.get("memberships", [])) if m.get("room_id") == room_id and m.get("participant_id") == participant_id and m.get("status") in {PENDING, APPROVED}), None)
        if membership is None: raise ValueError("Active membership not found.")
        membership["status"] = LEFT; membership["updated_at"] = now_text(); self._save(data); return dict(membership)

    @transactional_json("path")
    def add_ai_membership(self, room_id: str, dm_user_id: str, dm_participant_id: str, ai_participant_id: str, character_id: str = "") -> dict[str, Any]:
        data = self._data(); room = self._owned_room(data, room_id, dm_user_id, dm_participant_id)
        ai = self.participants.get(ai_participant_id)
        if ai.participant_type not in {AI_PLAYER, "ai_dm"}: raise ValueError("AI membership requires an AI Participant.")
        role = "dm" if ai.participant_type == "ai_dm" else "player"
        if any(m.get("room_id") == room_id and m.get("participant_id") == ai_participant_id and m.get("status") == APPROVED for m in data.get("memberships", [])):
            raise ValueError("AI Participant already belongs to this Room.")
        if role == "player" and not character_id: raise ValueError("AI Player requires a Character.")
        if role == "player": self.participants.bind_character(ai_participant_id, character_id)
        stamp = now_text(); membership = {"room_id": room_id, "user_id": "", "participant_id": ai_participant_id,
            "character_id": character_id, "role": role, "status": APPROVED, "requested_at": stamp,
            "updated_at": stamp, "source": "ai_runtime"}
        data.setdefault("memberships", []).append(membership); self._save(data); return dict(membership)

    @transactional_json("path")
    def configure_ai_host(self, room_id: str, user_id: str, dm_participant_id: str, ai_dm_id: str) -> dict[str, Any]:
        data = self._data(); room = self._owned_room(data, room_id, user_id, dm_participant_id)
        ai_dm = self.participants.get(ai_dm_id)
        if ai_dm.participant_type != "ai_dm": raise ValueError("primary AI DM must be an ai_dm Participant")
        membership = next((m for m in data.get("memberships", []) if m.get("room_id") == room_id and m.get("participant_id") == ai_dm_id and m.get("status") == APPROVED), None)
        if membership is None:
            membership = self.add_ai_membership(room_id, user_id, dm_participant_id, ai_dm_id)
            data = self._data(); room = self._owned_room(data, room_id, user_id, dm_participant_id)
        room["host_mode"] = "ai"; room["primary_ai_dm_id"] = ai_dm_id; room["updated_at"] = now_text()
        self._save(data)
        return self._room_view(room, data, include_members=True)

    @transactional_json("path")
    def replace_ai_dm_membership(self, room_id: str, user_id: str, dm_participant_id: str,
                                 previous_ai_dm_id: str, replacement_ai_dm_id: str) -> dict[str, Any]:
        data = self._data(); room = self._owned_room(data, room_id, user_id, dm_participant_id)
        stamp = now_text()
        for membership in data.get("memberships", []):
            if (membership.get("room_id") == room_id and membership.get("participant_id") == previous_ai_dm_id
                    and membership.get("role") == "dm" and membership.get("status") == APPROVED):
                membership["status"] = REPLACED
                membership["replaced_by"] = replacement_ai_dm_id
                membership["updated_at"] = stamp
        room["host_mode"] = "ai"; room["primary_ai_dm_id"] = replacement_ai_dm_id; room["updated_at"] = stamp
        self._save(data)
        return self._room_view(room, data, include_members=True)

    @transactional_json("path")
    def start_ready_session(self, room_id: str, user_id: str, participant_id: str) -> dict[str, Any]:
        data = self._data(); room = self._owned_room(data, room_id, user_id, participant_id)
        if room.get("status") != RECRUITING: raise ValueError("Only a RECRUITING Room can start.")
        self._case(str(room.get("case_id", "")))
        approved = [m for m in data.get("memberships", []) if m.get("room_id") == room_id and m.get("role") == "player" and m.get("status") == APPROVED]
        reasons = []
        if not room.get("dm_participant_id"): reasons.append("DM is missing")
        if room.get("host_mode") == "ai":
            primary = str(room.get("primary_ai_dm_id", ""))
            if not primary: reasons.append("primary AI DM is missing")
            elif not any(m.get("participant_id") == primary and m.get("role") == "dm" and m.get("status") == APPROVED for m in data.get("memberships", []) if m.get("room_id") == room_id):
                reasons.append("primary AI DM is not an approved Room member")
        if not approved: reasons.append("at least one approved Player is required")
        if any(not m.get("character_id") for m in approved): reasons.append("all Players must have a Character")
        approved_ai = [m for m in data.get("memberships", []) if m.get("room_id") == room_id
            and m.get("status") == APPROVED and m.get("source") == "ai_runtime"]
        for membership in approved_ai:
            participant_id = str(membership.get("participant_id", ""))
            conflict = next((other for other in data.get("rooms", []) if other.get("room_id") != room_id
                and other.get("status") == RUNNING and any(m.get("room_id") == other.get("room_id")
                    and m.get("participant_id") == participant_id and m.get("status") == APPROVED
                    for m in data.get("memberships", []))), None)
            if conflict:
                reasons.append(f"AI Participant {participant_id} is already active in RUNNING Room {conflict.get('title', conflict.get('room_id', ''))}")
        if reasons: raise ValueError("Cannot start Room: " + "; ".join(reasons))
        room["status"] = READY; room["updated_at"] = now_text(); self._save(data)
        all_approved = [m for m in data.get("memberships", []) if m.get("room_id") == room_id and m.get("status") == APPROVED]
        participant_ids = [participant_id] + [str(m["participant_id"]) for m in all_approved if str(m.get("participant_id")) != participant_id]
        result = self.cases.start_case_session(str(room["case_id"]), str(room["title"]), participant_ids, actor=participant_id)
        room["status"] = RUNNING; room["session_id"] = result["session"]["session_id"]; room["updated_at"] = now_text(); self._save(data)
        return {"room": self._room_view(room, data, include_members=True), **result}

    @transactional_json("path")
    def finish_session(self, session_id: str) -> dict[str, Any]:
        data = self._data()
        room = next((item for item in data.get("rooms", []) if str(item.get("session_id")) == str(session_id)), None)
        if room is None:
            return {"session_id": session_id, "room": {}, "memberships": []}
        stamp = now_text()
        room["status"] = ENDED
        room["ended_at"] = stamp
        room["public_recruiting"] = False
        room["updated_at"] = stamp
        ended_memberships = []
        for membership in data.get("memberships", []):
            if membership.get("room_id") != room.get("room_id") or membership.get("status") != APPROVED:
                continue
            membership["status"] = MEMBERSHIP_ENDED
            membership["ended_at"] = stamp
            membership["updated_at"] = stamp
            ended_memberships.append(dict(membership))
            character_id = str(membership.get("character_id", ""))
            if character_id:
                participant_id = str(membership.get("participant_id", ""))
                participant = self.participants.get(participant_id)
                if character_id in participant.controlled_character_ids:
                    self.participants.unbind_character(participant_id, character_id)
        self._save(data)
        return {"session_id": session_id, "room": self._room_view(room, data, include_members=True), "memberships": ended_memberships}

    @transactional_json("path")
    def archive_session(self, session_id: str, participant_id: str) -> dict[str, Any]:
        data = self._data()
        room = next((item for item in data.get("rooms", []) if str(item.get("session_id")) == str(session_id)), None)
        if room is None:
            return {"session_id": session_id, "archived": True}
        member = next((item for item in data.get("memberships", []) if item.get("room_id") == room.get("room_id") and item.get("participant_id") == participant_id), None)
        if member is None:
            raise PermissionError("participant is not a member of this room")
        hidden = [str(value) for value in room.get("hidden_for_participants", []) if str(value)]
        if participant_id not in hidden:
            hidden.append(participant_id)
        room["hidden_for_participants"] = hidden
        room["updated_at"] = now_text()
        member["hidden_from_lobby"] = True
        member["updated_at"] = now_text()
        self._save(data)
        return {"session_id": session_id, "archived": True, "room_id": room.get("room_id", "")}

    @transactional_json("path")
    def delete_session(self, session_id: str) -> dict[str, Any]:
        data = self._data()
        room = next((item for item in data.get("rooms", []) if str(item.get("session_id")) == str(session_id)), None)
        if room is None:
            return {"session_id": session_id, "room_deleted": False}
        room_id = str(room.get("room_id", ""))
        data["rooms"] = [item for item in data.get("rooms", []) if str(item.get("room_id")) != room_id]
        data["memberships"] = [item for item in data.get("memberships", []) if str(item.get("room_id")) != room_id]
        self._save(data)
        return {"session_id": session_id, "room_id": room_id, "room_deleted": True}

    def _pending(self, data: dict[str, Any], room_id: str, participant_id: str) -> dict[str, Any]:
        item = next((m for m in data.get("memberships", []) if m.get("room_id") == room_id and m.get("participant_id") == participant_id and m.get("status") == PENDING), None)
        if item is None: raise ValueError("Pending join request not found.")
        return item

    def _room_view(self, room: dict[str, Any], data: dict[str, Any], include_members: bool = False) -> dict[str, Any]:
        memberships = [m for m in data.get("memberships", []) if m.get("room_id") == room.get("room_id")]
        private_keys = {"dm_user_id"} if include_members else {"dm_user_id", "dm_participant_id"}
        view = {k: v for k, v in room.items() if k not in private_keys}
        view["current_players"] = len([m for m in memberships if m.get("role") == "player" and m.get("status") == APPROVED])
        if include_members: view["memberships"] = [dict(m) for m in memberships]
        return view
