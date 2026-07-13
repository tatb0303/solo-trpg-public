"""Participant interaction layer for RPG Core V7.

Participants are operators around the table: players, DMs, future AI agents,
and observers. This module does not read raw GameState directly and does not
mutate game data except for the participant registry JSON file.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .actions import ActionRequest
from .ai_adapter import AIContextBuilder
from .engine import GameEngine
from .game_state import GameStateService
from .permissions import AccessContext, DM_HIDDEN, PLAYER, PUBLIC
from .repository import TRPGRepository
from .storage import json_transaction, now_text, read_json, write_json


HUMAN_PLAYER = "human_player"
AI_PLAYER = "ai_player"
HUMAN_DM = "human_dm"
AI_DM = "ai_dm"
OBSERVER = "observer"
VALID_PARTICIPANT_TYPES = {HUMAN_PLAYER, AI_PLAYER, HUMAN_DM, AI_DM, OBSERVER}
DM_TYPES = {HUMAN_DM, AI_DM}
PLAYER_TYPES = {HUMAN_PLAYER, AI_PLAYER}


def _default_role_type(participant_type: str) -> str:
    if participant_type in PLAYER_TYPES:
        return "player"
    if participant_type in DM_TYPES:
        return "dm"
    return "observer"


def _default_permission_level(participant_type: str) -> str:
    if participant_type in PLAYER_TYPES:
        return PLAYER
    if participant_type in DM_TYPES:
        return DM_HIDDEN
    return PUBLIC


@dataclass(frozen=True)
class Participant:
    participant_id: str
    participant_type: str
    role_type: str
    display_name: str
    controlled_character_ids: list[str] = field(default_factory=list)
    permission_level: str = PUBLIC
    active: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Participant":
        participant_type = str(data.get("participant_type", "")).strip()
        if participant_type not in VALID_PARTICIPANT_TYPES:
            raise ValueError(f"invalid participant_type: {participant_type}")
        return cls(
            participant_id=str(data.get("participant_id", "")).strip(),
            participant_type=participant_type,
            role_type=str(data.get("role_type", "")).strip() or _default_role_type(participant_type),
            display_name=str(data.get("display_name", "")).strip(),
            controlled_character_ids=[str(item).strip() for item in data.get("controlled_character_ids", []) if str(item).strip()],
            permission_level=str(data.get("permission_level", "")).strip() or _default_permission_level(participant_type),
            active=bool(data.get("active", True)),
            metadata=dict(data.get("metadata", {})),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "participant_id": self.participant_id,
            "participant_type": self.participant_type,
            "role_type": self.role_type,
            "display_name": self.display_name,
            "controlled_character_ids": self.controlled_character_ids,
            "permission_level": self.permission_level,
            "active": self.active,
            "metadata": self.metadata,
        }


class ParticipantRegistry:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.path = root / "participants" / "participants.json"
        self.repo = TRPGRepository(root)
        self.game_state = GameStateService(root, self.repo)
        self.ai_context = AIContextBuilder(root)

    def ensure(self) -> None:
        if not self.path.exists():
            write_json(
                self.path,
                {
                    "schema_version": "rpg_participants_v7",
                    "updated_at": now_text(),
                    "participants": [],
                },
            )

    def all(self) -> list[Participant]:
        self.ensure()
        data = read_json(self.path, {"participants": []})
        return [Participant.from_dict(item) for item in data.get("participants", [])]

    def list_participants(self) -> list[dict[str, Any]]:
        return [item.to_dict() for item in self.all()]

    def get(self, participant_id: str) -> Participant:
        for participant in self.all():
            if participant.participant_id == participant_id:
                return participant
        raise ValueError(f"participant not found: {participant_id}")

    def create(
        self,
        participant_type: str,
        display_name: str,
        participant_id: str = "",
        role_type: str = "",
        permission_level: str = "",
        controlled_character_ids: list[str] | None = None,
        active: bool = True,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with json_transaction(self.path):
            participant_type = participant_type.strip()
            if participant_type not in VALID_PARTICIPANT_TYPES:
                raise ValueError(f"participant_type must be one of: {', '.join(sorted(VALID_PARTICIPANT_TYPES))}")
            participants = self.all()
            new_id = participant_id.strip() or self._next_id(participants)
            if any(item.participant_id == new_id for item in participants):
                raise ValueError(f"participant already exists: {new_id}")
            participant = Participant(
                participant_id=new_id,
                participant_type=participant_type,
                role_type=role_type.strip() or _default_role_type(participant_type),
                display_name=display_name.strip() or new_id,
                controlled_character_ids=[str(item).strip() for item in controlled_character_ids or [] if str(item).strip()],
                permission_level=permission_level.strip() or _default_permission_level(participant_type),
                active=active,
                metadata=metadata or {},
            )
            participants.append(participant)
            self._write(participants)
            return participant.to_dict()

    def bind_character(self, participant_id: str, character_id: str) -> dict[str, Any]:
        with json_transaction(self.path):
            return self._bind_character_locked(participant_id, character_id)

    def _bind_character_locked(self, participant_id: str, character_id: str) -> dict[str, Any]:
        participant = self.get(participant_id)
        if participant.participant_type not in PLAYER_TYPES:
            raise ValueError("only player participants bind controlled characters")
        if not self.repo.load_character(character_id):
            raise ValueError(f"character not found: {character_id}")
        updated: list[Participant] = []
        for item in self.all():
            if item.participant_id == participant_id:
                controlled = list(item.controlled_character_ids)
                if character_id not in controlled:
                    controlled.append(character_id)
                item = Participant(
                    participant_id=item.participant_id,
                    participant_type=item.participant_type,
                    role_type=item.role_type,
                    display_name=item.display_name,
                    controlled_character_ids=controlled,
                    permission_level=item.permission_level,
                    active=item.active,
                    metadata=item.metadata,
                )
            updated.append(item)
        self._write(updated)
        return self.get(participant_id).to_dict()

    def unbind_character(self, participant_id: str, character_id: str) -> dict[str, Any]:
        with json_transaction(self.path):
            return self._unbind_character_locked(participant_id, character_id)

    def _unbind_character_locked(self, participant_id: str, character_id: str) -> dict[str, Any]:
        participant = self.get(participant_id)
        if participant.participant_type not in PLAYER_TYPES:
            raise ValueError("only player participants unbind controlled characters")
        if character_id not in participant.controlled_character_ids:
            raise ValueError("character is not bound to this Participant")
        updated: list[Participant] = []
        for item in self.all():
            if item.participant_id == participant_id:
                item = Participant(item.participant_id, item.participant_type, item.role_type, item.display_name,
                    [value for value in item.controlled_character_ids if value != character_id],
                    item.permission_level, item.active, item.metadata)
            updated.append(item)
        self._write(updated)
        return self.get(participant_id).to_dict()

    def set_ai_binding(self, participant_id: str, provider_profile_id: str, model_override: str = "") -> dict[str, Any]:
        with json_transaction(self.path):
            return self._set_ai_binding_locked(participant_id, provider_profile_id, model_override)

    def _set_ai_binding_locked(self, participant_id: str, provider_profile_id: str, model_override: str = "") -> dict[str, Any]:
        participant = self.get(participant_id)
        if participant.participant_type not in {AI_PLAYER, AI_DM}:
            raise ValueError("only ai_player or ai_dm can bind an AI provider")
        from .ai_provider import ProviderCatalog
        ProviderCatalog(self.root).get(provider_profile_id, model_override=model_override)
        updated: list[Participant] = []
        for item in self.all():
            if item.participant_id == participant_id:
                metadata = dict(item.metadata)
                metadata["provider_profile_id"] = provider_profile_id
                if model_override.strip(): metadata["model_override"] = model_override.strip()
                else: metadata.pop("model_override", None)
                item = Participant(item.participant_id, item.participant_type, item.role_type, item.display_name,
                                   item.controlled_character_ids, item.permission_level, item.active, metadata)
            updated.append(item)
        self._write(updated)
        return self.get(participant_id).to_dict()

    def can_control(self, participant_id: str, character_id: str) -> bool:
        participant = self.get(participant_id)
        if not participant.active or self.is_observer(participant_id):
            return False
        if self.is_dm(participant_id):
            return True
        return character_id in participant.controlled_character_ids

    def set_connection_suspension(self, connection_id: str, reason: str = "") -> list[dict[str, Any]]:
        with json_transaction(self.path):
            updated: list[Participant] = []; changed: list[dict[str, Any]] = []
            for item in self.all():
                if item.participant_type in {AI_PLAYER, AI_DM} and dict(item.metadata).get("provider_profile_id") == connection_id:
                    metadata = dict(item.metadata)
                    if reason: metadata["ai_suspended_reason"] = reason
                    else: metadata.pop("ai_suspended_reason", None)
                    item = Participant(item.participant_id,item.participant_type,item.role_type,item.display_name,
                        item.controlled_character_ids,item.permission_level,item.active,metadata)
                    changed.append(item.to_dict())
                updated.append(item)
            self._write(updated); return changed

    def is_dm(self, participant_id: str) -> bool:
        return self.get(participant_id).participant_type in DM_TYPES

    def is_observer(self, participant_id: str) -> bool:
        return self.get(participant_id).participant_type == OBSERVER

    def access_context_for(self, participant_id: str, character_id: str = "") -> AccessContext:
        participant = self.get(participant_id)
        if not participant.active:
            raise ValueError(f"participant is inactive: {participant_id}")
        if participant.participant_type in DM_TYPES:
            return AccessContext(role=DM_HIDDEN, player_id=participant_id, controlled_character_ids=tuple(participant.controlled_character_ids))
        if participant.participant_type in PLAYER_TYPES:
            selected = character_id or (participant.controlled_character_ids[0] if participant.controlled_character_ids else "")
            return AccessContext(
                role=PLAYER,
                character_id=selected,
                player_id=participant_id,
                controlled_character_ids=tuple(participant.controlled_character_ids),
            )
        return AccessContext(role=PUBLIC, player_id=participant_id)

    def build_context(self, participant_id: str, character_id: str = "", include_hidden: bool = True) -> dict[str, Any]:
        participant = self.get(participant_id)
        access = self.access_context_for(participant_id, character_id)
        if participant.participant_type == AI_PLAYER:
            if not access.character_id:
                raise ValueError("AI player context requires a bound or supplied character_id")
            context = self.ai_context.build_player_context(access.character_id)
        elif participant.participant_type == AI_DM:
            context = self.ai_context.build_dm_context(include_hidden)
        else:
            visible_state = self.game_state.build(access)
            visible_state["characters"] = [
                self._with_talent_ability(item) for item in visible_state.get("characters", [])
            ]
            context = {
                "schema_version": "rpg_participant_context_v7",
                "context_type": participant.role_type,
                "generated_at": now_text(),
                "participant": participant.to_dict(),
                "access_context": {
                    "role": access.role,
                    "character_id": access.character_id,
                    "player_id": access.player_id,
                    "controlled_character_ids": list(access.controlled_character_ids),
                },
                "visible_state": visible_state,
                "write_policy": "Participant context is read-only; state changes must go through participant-submit-action or GameEngine.",
            }
        return {
            "schema_version": "rpg_participant_context_wrapper_v7",
            "participant": participant.to_dict(),
            "access_context": {
                "role": access.role,
                "character_id": access.character_id,
                "player_id": access.player_id,
                "controlled_character_ids": list(access.controlled_character_ids),
            },
            "context": context,
        }

    def submit_action(self, request_data: dict[str, Any], engine: GameEngine | None = None) -> dict[str, Any]:
        request = ActionRequest.from_dict(self.normalize_talent_use(request_data))
        participant = self.get(request.participant_id)
        if not participant.active:
            return self._rejected(request, "participant_inactive", f"participant is inactive: {participant.participant_id}")
        if self.is_observer(participant.participant_id):
            return self._rejected(request, "observer_cannot_submit_action", "observer cannot submit actions")
        if request.actor_type == "character" and not self.can_control(participant.participant_id, request.actor_id):
            return self._rejected(
                request,
                "participant_cannot_control_actor",
                f"participant {participant.participant_id} cannot control character {request.actor_id}",
            )
        access = self.access_context_for(participant.participant_id, request.actor_id if request.actor_type == "character" else "")
        action = request.to_game_action()
        runner = engine or GameEngine(self.root)
        result = runner.process_action(
            action.to_dict(),
            access,
            authorized_participant_id=participant.participant_id,
            allow_any_actor=self.is_dm(participant.participant_id),
            allowed_actor_ids=participant.controlled_character_ids,
        )
        return {
            "schema_version": "rpg_participant_action_result_v7",
            "accepted": True,
            "participant": participant.to_dict(),
            "request": request.to_dict(),
            "engine_result": result,
        }

    def normalize_talent_use(self, request_data: dict[str, Any]) -> dict[str, Any]:
        data = dict(request_data)
        details = dict(data.get("details", {}))
        if not bool(details.get("talent_use", False)):
            return data
        participant_id = str(data.get("participant_id", ""))
        actor_id = str(data.get("actor_id", ""))
        participant = self.get(participant_id)
        if participant.participant_type not in PLAYER_TYPES:
            raise PermissionError("only player participants can declare talent use")
        if not actor_id or not self.can_control(participant_id, actor_id):
            raise PermissionError("participant cannot use another character's talent")
        talent = self._talent_ability(actor_id)
        if not talent["description"]:
            raise ValueError("character has no configured talent ability")
        details["talent_use"] = True
        data["details"] = details
        existing_check = dict(data.get("requested_check", {}) or data.get("check", {}))
        data["requested_check"] = {
            "requested": True,
            "stat": "TALENT",
            "difficulty": existing_check.get("difficulty"),
            "situational_modifier": 0,
            "reason": str(existing_check.get("reason", "") or data.get("intent", "")),
        }
        data.pop("check", None)
        return data

    def _with_talent_ability(self, character: dict[str, Any]) -> dict[str, Any]:
        item = dict(character)
        character_id = str(item.get("id", ""))
        item["talent_ability"] = self._talent_ability(character_id)
        return item

    def _talent_ability(self, character_id: str) -> dict[str, str]:
        base = self.repo.load_character_base(character_id) if character_id else {}
        profile = dict(base.get("profile", {}))
        raw = profile.get("talent_ability", {})
        description = str(raw.get("description", "") or "").strip() if isinstance(raw, dict) else str(raw or "").strip()
        return {"description": description, "linked_stat": "TALENT"}

    def _rejected(self, request: ActionRequest, reason_code: str, message: str) -> dict[str, Any]:
        return {
            "schema_version": "rpg_participant_action_result_v7",
            "accepted": False,
            "reason_code": reason_code,
            "message": message,
            "request": request.to_dict(),
            "engine_result": None,
        }

    def _write(self, participants: list[Participant]) -> None:
        write_json(
            self.path,
            {
                "schema_version": "rpg_participants_v7",
                "updated_at": now_text(),
                "participants": [item.to_dict() for item in participants],
            },
        )

    def _next_id(self, participants: list[Participant]) -> str:
        used = {item.participant_id for item in participants}
        index = 1
        while True:
            candidate = f"participant_{index:04d}"
            if candidate not in used:
                return candidate
            index += 1


class MockHumanController:
    def __init__(self, participant_id: str) -> None:
        self.participant_id = participant_id

    def action_request(
        self,
        actor_id: str,
        action_type: str,
        intent: str,
        actor_type: str = "character",
        requested_check: dict[str, Any] | None = None,
        visibility: str = PUBLIC,
        viewers: list[str] | None = None,
    ) -> ActionRequest:
        return ActionRequest.from_dict(
            {
                "participant_id": self.participant_id,
                "actor_type": actor_type,
                "actor_id": actor_id,
                "action_type": action_type,
                "intent": intent,
                "source": HUMAN_PLAYER,
                "requested_check": requested_check or {},
                "visibility": visibility,
                "viewers": viewers or [],
            }
        )


class MockAIController(MockHumanController):
    def action_request(
        self,
        actor_id: str,
        action_type: str,
        intent: str,
        actor_type: str = "character",
        requested_check: dict[str, Any] | None = None,
        visibility: str = PUBLIC,
        viewers: list[str] | None = None,
    ) -> ActionRequest:
        request = super().action_request(actor_id, action_type, intent, actor_type, requested_check, visibility, viewers)
        return ActionRequest.from_dict({**request.to_dict(), "source": AI_PLAYER})


class MockDMController(MockHumanController):
    def action_request(
        self,
        actor_id: str,
        action_type: str,
        intent: str,
        actor_type: str = "character",
        requested_check: dict[str, Any] | None = None,
        visibility: str = PUBLIC,
        viewers: list[str] | None = None,
    ) -> ActionRequest:
        request = super().action_request(actor_id, action_type, intent, actor_type, requested_check, visibility, viewers)
        return ActionRequest.from_dict({**request.to_dict(), "source": HUMAN_DM})
