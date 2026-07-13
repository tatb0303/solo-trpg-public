"""Visibility rules for RPG Core V2 data."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


PUBLIC = "public"
PLAYER = "player"
DM_HIDDEN = "dm_hidden"
VALID_VISIBILITIES = {PUBLIC, PLAYER, DM_HIDDEN}


@dataclass(frozen=True)
class AccessContext:
    role: str = PUBLIC
    character_id: str = ""
    player_id: str = ""
    controlled_character_ids: tuple[str, ...] = ()

    @property
    def is_dm(self) -> bool:
        return self.role == DM_HIDDEN

    def controls_character(self, character_id: str) -> bool:
        return bool(
            character_id
            and (
                self.character_id == character_id
                or character_id in self.controlled_character_ids
            )
        )


def normalize_visibility(value: str | None) -> str:
    visibility = (value or PUBLIC).strip()
    if visibility not in VALID_VISIBILITIES:
        raise ValueError(f"visibility must be one of: {', '.join(sorted(VALID_VISIBILITIES))}")
    return visibility


def normalize_viewers(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return [str(value).strip()] if str(value).strip() else []


def can_view(visibility: str | None, viewers: Any = None, context: AccessContext | None = None) -> bool:
    access = context or AccessContext()
    level = normalize_visibility(visibility)
    if access.is_dm:
        return True
    if level == PUBLIC:
        return True
    if level == DM_HIDDEN:
        return False
    allowed = normalize_viewers(viewers)
    if access.player_id and access.player_id in allowed:
        return True
    if access.character_id and access.character_id in allowed:
        return True
    return any(character_id in allowed for character_id in access.controlled_character_ids)


def visible_copy(item: dict[str, Any], context: AccessContext | None = None) -> dict[str, Any] | None:
    if can_view(str(item.get("visibility", PUBLIC)), item.get("viewers", []), context):
        return dict(item)
    return None


def filter_visible(items: list[dict[str, Any]], context: AccessContext | None = None) -> list[dict[str, Any]]:
    visible: list[dict[str, Any]] = []
    for item in items:
        copied = visible_copy(item, context)
        if copied is not None:
            visible.append(copied)
    return visible
