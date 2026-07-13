"""Unified Action data structures for RPG Core V3/V7."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .permissions import PUBLIC, normalize_viewers, normalize_visibility


@dataclass(frozen=True)
class ActionCheck:
    stat: str = ""
    difficulty: int | None = None
    situational_modifier: int = 0
    reason: str = ""
    requested: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ActionCheck":
        item = data or {}
        return cls(
            stat=str(item.get("stat", "")),
            difficulty=item.get("difficulty"),
            situational_modifier=int(item.get("situational_modifier", item.get("modifier", 0)) or 0),
            reason=str(item.get("reason", "")),
            requested=bool(item.get("requested", False) or item.get("stat") or item.get("difficulty") is not None),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested": self.requested,
            "stat": self.stat,
            "difficulty": self.difficulty,
            "situational_modifier": self.situational_modifier,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ActionStateUpdate:
    tags_add: list[str] = field(default_factory=list)
    tags_remove: list[str] = field(default_factory=list)
    status_add: list[dict[str, Any]] = field(default_factory=list)
    status_remove: list[str] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)
    san: int | None = None
    relation_changes: dict[str, str] = field(default_factory=dict)
    note: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ActionStateUpdate":
        item = data or {}
        return cls(
            tags_add=[str(value) for value in item.get("tags_add", [])],
            tags_remove=[str(value) for value in item.get("tags_remove", [])],
            status_add=list(item.get("status_add", [])),
            status_remove=[str(value) for value in item.get("status_remove", [])],
            stats=dict(item.get("stats", {})),
            san=item.get("san"),
            relation_changes={str(key): str(value) for key, value in dict(item.get("relation_changes", {})).items()},
            note=str(item.get("note", "")),
        )

    def has_changes(self) -> bool:
        return bool(
            self.tags_add
            or self.tags_remove
            or self.status_add
            or self.status_remove
            or self.stats
            or self.san is not None
            or self.relation_changes
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "tags_add": self.tags_add,
            "tags_remove": self.tags_remove,
            "status_add": self.status_add,
            "status_remove": self.status_remove,
            "stats": self.stats,
            "san": self.san,
            "relation_changes": self.relation_changes,
            "note": self.note,
        }


@dataclass(frozen=True)
class GameAction:
    actor_type: str
    actor_id: str
    action_type: str
    intent: str
    session_id: str = ""
    target_type: str = ""
    target_id: str = ""
    details: dict[str, Any] = field(default_factory=dict)
    check: ActionCheck = field(default_factory=ActionCheck)
    state_update: ActionStateUpdate = field(default_factory=ActionStateUpdate)
    visibility: str = PUBLIC
    viewers: list[str] = field(default_factory=list)
    source: str = "human"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "GameAction":
        return cls(
            actor_type=str(data.get("actor_type", "character")),
            actor_id=str(data.get("actor_id", "")),
            action_type=str(data.get("action_type", "action")),
            intent=str(data.get("intent", "")),
            session_id=str(data.get("session_id", "")),
            target_type=str(data.get("target_type", "")),
            target_id=str(data.get("target_id", "")),
            details=dict(data.get("details", {})),
            check=ActionCheck.from_dict(data.get("check")),
            state_update=ActionStateUpdate.from_dict(data.get("state_update")),
            visibility=normalize_visibility(data.get("visibility", PUBLIC)),
            viewers=normalize_viewers(data.get("viewers", [])),
            source=str(data.get("source", "human")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "actor_type": self.actor_type,
            "actor_id": self.actor_id,
            "action_type": self.action_type,
            "intent": self.intent,
            "session_id": self.session_id,
            "target_type": self.target_type,
            "target_id": self.target_id,
            "details": self.details,
            "check": self.check.to_dict(),
            "state_update": self.state_update.to_dict(),
            "visibility": self.visibility,
            "viewers": self.viewers,
            "source": self.source,
        }


@dataclass(frozen=True)
class ActionRequest:
    participant_id: str
    actor_type: str
    actor_id: str
    action_type: str
    intent: str
    source: str = "human_player"
    requested_check: ActionCheck = field(default_factory=ActionCheck)
    visibility: str = PUBLIC
    viewers: list[str] = field(default_factory=list)
    session_id: str = ""
    target_type: str = ""
    target_id: str = ""
    details: dict[str, Any] = field(default_factory=dict)
    state_update: ActionStateUpdate = field(default_factory=ActionStateUpdate)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ActionRequest":
        return cls(
            participant_id=str(data.get("participant_id", "")),
            actor_type=str(data.get("actor_type", "character")),
            actor_id=str(data.get("actor_id", "")),
            action_type=str(data.get("action_type", "action")),
            intent=str(data.get("intent", "")),
            source=str(data.get("source", "")) or str(data.get("participant_type", "")) or "participant",
            requested_check=ActionCheck.from_dict(data.get("requested_check") or data.get("check")),
            visibility=normalize_visibility(data.get("visibility", PUBLIC)),
            viewers=normalize_viewers(data.get("viewers", [])),
            session_id=str(data.get("session_id", "")),
            target_type=str(data.get("target_type", "")),
            target_id=str(data.get("target_id", "")),
            details=dict(data.get("details", {})),
            state_update=ActionStateUpdate.from_dict(data.get("state_update")),
        )

    def to_game_action(self) -> GameAction:
        return GameAction(
            actor_type=self.actor_type,
            actor_id=self.actor_id,
            action_type=self.action_type,
            intent=self.intent,
            session_id=self.session_id,
            target_type=self.target_type,
            target_id=self.target_id,
            details=self.details,
            check=self.requested_check,
            state_update=self.state_update,
            visibility=self.visibility,
            viewers=self.viewers,
            source=self.source,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "participant_id": self.participant_id,
            "actor_type": self.actor_type,
            "actor_id": self.actor_id,
            "action_type": self.action_type,
            "intent": self.intent,
            "source": self.source,
            "requested_check": self.requested_check.to_dict(),
            "visibility": self.visibility,
            "viewers": self.viewers,
            "session_id": self.session_id,
            "target_type": self.target_type,
            "target_id": self.target_id,
            "details": self.details,
            "state_update": self.state_update.to_dict(),
        }
