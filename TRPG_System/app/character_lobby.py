"""V19 Character Selection / Creation lobby layer.

This module handles pre-session character creation, selection, assignment, and
NPC conversion. It is an outer workflow over TRPGRepository, ParticipantRegistry,
and SessionRuntime; it does not change those core systems or the existing
character archive layout.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .participants import PLAYER_TYPES, ParticipantRegistry
from .repository import DEFAULT_STATS, TRPGRepository
from .session_runtime import SessionRuntime
from .storage import now_text, read_json, write_json


CORE_CREATION_STATS = ["STR", "DEX", "OBS", "IDEA", "WILL", "SOC", "TALENT"]
STAT_ALIASES = {
    "str": "STR",
    "dex": "DEX",
    "con": "CON",
    "obs": "OBS",
    "idea": "IDEA",
    "will": "WILL",
    "soc": "SOC",
    "talent": "TALENT",
    "strength": "STR",
    "agility": "DEX",
    "constitution": "CON",
    "observation": "OBS",
    "inspiration": "IDEA",
    "social": "SOC",
    "gift": "TALENT",
    "力量": "STR",
    "敏捷": "DEX",
    "体质": "CON",
    "观察": "OBS",
    "灵感": "IDEA",
    "意志": "WILL",
    "社交": "SOC",
    "天赋": "TALENT",
}
REQUIRED_PROFILE_FIELDS = ["name", "gender", "age", "identity", "appearance"]


class CharacterManager:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.repo = TRPGRepository(root)
        self.participants = ParticipantRegistry(root)
        self.runtime = SessionRuntime(root)

    def create_player_character(
        self,
        data: dict[str, Any],
        participant_id: str = "",
        created_by: str = "",
        preset: bool = False,
    ) -> dict[str, Any]:
        actor_id = created_by or participant_id
        if preset:
            self._require_dm(actor_id)
        elif participant_id:
            self._require_player(participant_id)
        profile = self._profile_from_payload(data, participant_id, created_by=actor_id, preset=preset, source="player_created")
        char_id = self.repo.create_character(str(profile["basic_profile"]["name"]), profile)
        character = self.repo.load_character(char_id)
        self.repo.append_character_history(
            char_id,
            {
                "action": "v19_character_lobby_created",
                "created_by": actor_id,
                "participant_id": participant_id,
                "preset": preset,
            },
        )
        return {"character_id": char_id, "character": self._character_summary(character)}

    def list_available_characters(self, participant_id: str = "", session_id: str = "") -> dict[str, Any]:
        is_dm = bool(participant_id and self.participants.is_dm(participant_id))
        controlled = set(self.participants.get(participant_id).controlled_character_ids) if participant_id else set()
        occupied = self._occupied_character_ids(ignore_participant_id=participant_id if not is_dm else "")
        characters = []
        for current in self.repo.list_characters():
            summary = self._character_summary(current)
            char_id = str(summary.get("id", ""))
            base = self.repo.load_character_base(char_id)
            lobby = dict(base.get("profile", {}).get("character_lobby", {}))
            summary["lobby"] = lobby
            summary["occupied"] = char_id in occupied
            summary["controlled_by_requester"] = char_id in controlled
            if is_dm or self._player_can_see(summary, participant_id, controlled, occupied):
                characters.append(summary)
        assignments = self.assignment_status(session_id)
        return {
            "schema_version": "rpg_character_lobby_v19",
            "participant_id": participant_id,
            "session_id": session_id,
            "is_dm": is_dm,
            "my_characters": [item for item in characters if item.get("controlled_by_requester")],
            "available_characters": characters,
            "assignments": assignments,
        }

    def select_character(self, participant_id: str, character_id: str, session_id: str = "") -> dict[str, Any]:
        self._require_player(participant_id)
        character = self.repo.load_character(character_id)
        if not character or character.get("deleted"):
            raise ValueError(f"character not found: {character_id}")
        occupied_by = self._occupied_by(character_id, ignore_participant_id=participant_id)
        if occupied_by:
            raise PermissionError(f"character already occupied by participant: {occupied_by}")
        lobby = self._character_lobby(character_id)
        owner = str(lobby.get("owner_participant_id", ""))
        if owner and owner != participant_id:
            raise PermissionError("player cannot select another participant's character")
        return {
            "schema_version": "rpg_character_selection_v19",
            "selected": True,
            "participant_id": participant_id,
            "session_id": session_id,
            "character": self._character_summary(character),
        }

    def bind_character_to_participant(self, participant_id: str, character_id: str, session_id: str = "") -> dict[str, Any]:
        self.select_character(participant_id, character_id, session_id)
        participant = self.participants.bind_character(participant_id, character_id)
        session = {}
        if session_id:
            state = self.runtime._get_state(session_id)
            if participant_id not in state.get("participants", []):
                session = self.runtime.add_participant(session_id, participant_id)
            else:
                session = self.runtime.load_session(session_id)
        self.repo.append_character_history(
            character_id,
            {
                "action": "v19_character_bound",
                "participant_id": participant_id,
                "session_id": session_id,
            },
        )
        return {
            "schema_version": "rpg_character_binding_v19",
            "bound": True,
            "participant": participant,
            "character": self._character_summary(self.repo.load_character(character_id)),
            "session": session,
        }

    def convert_npc_to_character(self, npc_id: str, participant_id: str = "", created_by: str = "", data: dict[str, Any] | None = None) -> dict[str, Any]:
        actor_id = created_by or participant_id
        self._require_dm(actor_id)
        npc = self.repo.load_npc(npc_id, include_secret=True)
        if not npc.get("current"):
            raise ValueError(f"npc not found: {npc_id}")
        data = dict(data or {})
        base = dict(npc.get("base", {}))
        public = dict(base.get("public", {}))
        current = dict(npc.get("current", {}))
        merged = {
            "name": data.get("name") or base.get("name") or current.get("name") or f"NPC {npc_id}",
            "gender": data.get("gender", public.get("gender", "")),
            "age": data.get("age", public.get("age", 0)),
            "identity": data.get("identity", public.get("identity", "converted npc")),
            "appearance": data.get("appearance", public.get("appearance", "")),
            "family_background": data.get("family_background", public.get("family_background", "")),
            "talent_ability": data.get("talent_ability", {}),
            "stats": data.get("stats", public.get("stats", {})),
        }
        profile = self._profile_from_payload(merged, participant_id, created_by=actor_id, preset=False, source="npc_conversion")
        profile["source_npc_id"] = npc_id
        profile["origin_type"] = "npc_conversion"
        profile["npc_converted"] = True
        profile["tags"] = ["npc_conversion"]
        profile["character_lobby"]["owner_participant_id"] = str(data.get("owner_participant_id", ""))
        char_id = self.repo.create_character(str(profile["basic_profile"]["name"]), profile)
        self.repo.append_character_history(
            char_id,
            {"action": "v19_npc_converted_to_character", "npc_id": npc_id, "created_by": actor_id, "participant_id": participant_id},
        )
        return {
            "schema_version": "rpg_npc_character_conversion_v19",
            "character_id": char_id,
            "source_npc_id": npc_id,
            "character": self._character_summary(self.repo.load_character(char_id)),
        }

    def assignment_status(self, session_id: str = "") -> list[dict[str, Any]]:
        participant_ids = []
        if session_id:
            try:
                participant_ids = list(self.runtime._get_state(session_id).get("participants", []))
            except Exception:
                participant_ids = []
        result = []
        for item in self.participants.list_participants():
            if participant_ids and item.get("participant_id") not in participant_ids:
                continue
            result.append(
                {
                    "participant_id": item.get("participant_id", ""),
                    "display_name": item.get("display_name", ""),
                    "participant_type": item.get("participant_type", ""),
                    "controlled_character_ids": list(item.get("controlled_character_ids", [])),
                }
            )
        return result

    def _profile_from_payload(self, data: dict[str, Any], participant_id: str, created_by: str, preset: bool, source: str) -> dict[str, Any]:
        name = str(data.get("name", data.get("姓名", ""))).strip()
        if not name:
            raise ValueError("name is required")
        stats = self._validate_stats(dict(data.get("stats", data.get("attributes", {}))))
        basic_profile = {
            "name": name,
            "gender": str(data.get("gender", data.get("性别", ""))),
            "age": int(data.get("age", data.get("年龄", 0)) or 0),
            "identity": str(data.get("identity", data.get("身份", ""))),
            "appearance": str(data.get("appearance", data.get("外貌", ""))),
            "family_background": str(data.get("family_background", data.get("家庭背景", ""))),
        }
        raw_personality = data.get("personality_layer", {})
        if not isinstance(raw_personality, dict):
            raw_personality = {}
        personality_layer = {
            key: str(raw_personality.get(key, "") or "").strip()
            for key in ("personality_tendency", "values", "fears", "boundaries")
        }
        raw_talent = data.get("talent_ability", {})
        if isinstance(raw_talent, dict):
            talent_description = str(raw_talent.get("description", "") or "").strip()
        else:
            talent_description = str(raw_talent or "").strip()
        talent_ability = {"description": talent_description, "linked_stat": "TALENT"}
        missing = [key for key in REQUIRED_PROFILE_FIELDS if key != "age" and not str(basic_profile.get(key, "")).strip()]
        if missing:
            raise ValueError(f"missing character fields: {', '.join(missing)}")
        tags = ["dm_preset"] if preset else ["player_created"]
        return {
            "source": source,
            "basic_profile": basic_profile,
            "personality_layer": personality_layer,
            "talent_ability": talent_ability,
            "age": basic_profile["age"],
            "stats": {**DEFAULT_STATS, **stats},
            "tags": tags,
            "character_lobby": {
                "schema_version": "rpg_character_lobby_v19",
                "owner_participant_id": "" if preset else participant_id,
                "created_by": created_by,
                "preset": bool(preset),
                "available_for_selection": True,
                "created_at": now_text(),
            },
        }

    def _validate_stats(self, raw: dict[str, Any]) -> dict[str, int]:
        stats: dict[str, int] = {}
        for key, value in raw.items():
            code = STAT_ALIASES.get(str(key), STAT_ALIASES.get(str(key).lower(), str(key).upper()))
            if code in CORE_CREATION_STATS:
                stats[code] = int(value)
        missing = [key for key in CORE_CREATION_STATS if key not in stats]
        if missing:
            raise ValueError(f"missing stats: {', '.join(missing)}")
        for key, value in stats.items():
            if value < 0 or value > 7:
                raise ValueError(f"stat {key} must be between 0 and 7")
        total = sum(stats[key] for key in CORE_CREATION_STATS)
        if total != 16:
            raise ValueError("character creation stat total must be 16")
        return stats

    def _character_summary(self, current: dict[str, Any]) -> dict[str, Any]:
        char_id = str(current.get("id", ""))
        base = self.repo.load_character_base(char_id) if char_id else {}
        profile = dict(base.get("profile", {}))
        basic = dict(profile.get("basic_profile", {}))
        state = dict(current.get("current", {}))
        return {
            "id": char_id,
            "name": current.get("name", basic.get("name", "")),
            "gender": basic.get("gender", ""),
            "age": state.get("age", basic.get("age", 0)),
            "identity": basic.get("identity", ""),
            "appearance": basic.get("appearance", ""),
            "family_background": basic.get("family_background", ""),
            "stats": state.get("stats", {}),
            "tags": state.get("tags", []),
            "origin_type": profile.get("origin_type", ""),
            "npc_converted": bool(profile.get("npc_converted") or profile.get("origin_type") == "npc_conversion" or profile.get("source") == "npc_conversion"),
            "deleted": bool(current.get("deleted", False)),
        }

    def _character_lobby(self, character_id: str) -> dict[str, Any]:
        return dict(self.repo.load_character_base(character_id).get("profile", {}).get("character_lobby", {}))

    def _player_can_see(self, summary: dict[str, Any], participant_id: str, controlled: set[str], occupied: set[str]) -> bool:
        char_id = str(summary.get("id", ""))
        lobby = dict(summary.get("lobby", {}))
        if char_id in controlled:
            return True
        if char_id in occupied:
            return False
        owner = str(lobby.get("owner_participant_id", ""))
        if owner and owner != participant_id:
            return False
        if lobby.get("available_for_selection", True) is False:
            return False
        return True

    def _occupied_character_ids(self, ignore_participant_id: str = "") -> set[str]:
        result: set[str] = set()
        for participant in self.participants.list_participants():
            if ignore_participant_id and participant.get("participant_id") == ignore_participant_id:
                continue
            if participant.get("participant_type") in PLAYER_TYPES:
                result.update(str(item) for item in participant.get("controlled_character_ids", []) if str(item))
        return result

    def _occupied_by(self, character_id: str, ignore_participant_id: str = "") -> str:
        for participant in self.participants.list_participants():
            if ignore_participant_id and participant.get("participant_id") == ignore_participant_id:
                continue
            if participant.get("participant_type") in PLAYER_TYPES and character_id in participant.get("controlled_character_ids", []):
                return str(participant.get("participant_id", ""))
        return ""

    def _require_player(self, participant_id: str) -> None:
        participant = self.participants.get(participant_id)
        if participant.participant_type not in PLAYER_TYPES:
            raise PermissionError("only player participants can use player character selection")

    def _require_dm(self, participant_id: str) -> None:
        if not participant_id or not self.participants.is_dm(participant_id):
            raise PermissionError("only DM participants can manage preset or NPC-converted characters")
