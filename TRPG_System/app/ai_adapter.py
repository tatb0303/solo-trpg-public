"""AI context adapter for RPG Core V6.

This layer prepares read-only context and prompt payloads for a future AI API.
It never calls an AI provider and never mutates GameState.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .experiences import ExperienceManager
from .game_state import GameStateService
from .permissions import AccessContext, DM_HIDDEN, PLAYER, PUBLIC
from .repository import TRPGRepository
from .storage import now_text, read_json


class PromptTemplateStore:
    def __init__(self, template_path: Path) -> None:
        self.template_path = template_path

    def read_all(self) -> dict[str, Any]:
        if not self.template_path.exists():
            return {"schema_version": "rpg_ai_templates_v6", "templates": {}}
        return read_json(self.template_path, {"schema_version": "rpg_ai_templates_v6", "templates": {}})

    def get(self, name: str) -> dict[str, Any]:
        data = self.read_all()
        template = data.get("templates", {}).get(name)
        if not template:
            raise ValueError(f"prompt template not found: {name}")
        return dict(template)


class AIContextBuilder:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.repo = TRPGRepository(root)
        self.game_state = GameStateService(root, self.repo)
        self.templates = PromptTemplateStore(root / "ai" / "prompt_templates.json")
        self.experiences = ExperienceManager(root)

    def build_dm_context(self, include_hidden: bool = True) -> dict[str, Any]:
        role = DM_HIDDEN if include_hidden else PUBLIC
        access = AccessContext(role=role)
        state = self.game_state.build(access)
        scenario_id = str(state.get("current_scenario", {}).get("scenario_id", "") or state.get("current_scenario", {}).get("id", ""))
        event_states = {str(item.get("definition", {}).get("id", item.get("state", {}).get("definition_id", ""))): item.get("state", {}).get("status", "defined") for item in self.game_state.events_runtime.event_states(access)}
        available_events = []
        for item in self.game_state.events_runtime.definitions(access):
            if scenario_id and str(item.get("scenario_id", "")) not in {"", scenario_id}:
                continue
            copied = dict(item)
            copied["status"] = event_states.get(str(item.get("id", "")), "defined")
            available_events.append(copied)
        return {
            "schema_version": "rpg_ai_context_v6",
            "context_type": "dm",
            "generated_at": now_text(),
            "permissions": {
                "role": role,
                "can_read_dm_hidden": include_hidden,
                "can_modify_game_state": False,
            },
            "current_scenario": state.get("current_scenario", {}),
            "current_events": state.get("active_events", []),
            "available_events": available_events,
            "player_character_states": [self._with_talent_ability(item) for item in state.get("characters", [])],
            "known_clues": self._known_clues(state),
            "character_experiences": self.experiences.ai_dm_context(),
            "dm_hidden_information": self._dm_hidden_information(state) if include_hidden else {},
            "write_policy": "AI adapter is read-only; GameState changes must go through human/engine commands.",
        }

    def build_player_context(self, character_id: str) -> dict[str, Any]:
        if not character_id:
            raise ValueError("player context requires character_id")
        access = AccessContext(role=PLAYER, character_id=character_id, controlled_character_ids=(character_id,))
        state = self.game_state.build(access)
        own_character = self._own_character(state.get("characters", []), character_id)
        base = self.repo.load_character_base(character_id)
        profile = dict(base.get("profile", {}))
        personality_layer = self._personality_layer(profile.get("personality_layer", {}))
        talent_ability = self._talent_ability(profile.get("talent_ability", {}))
        own_character = dict(own_character)
        own_character["basic_profile"] = dict(profile.get("basic_profile", {}))
        own_character["personality_layer"] = personality_layer
        own_character["talent_ability"] = talent_ability
        personality_active = any(personality_layer.values())
        return {
            "schema_version": "rpg_ai_context_v6",
            "context_type": "player",
            "generated_at": now_text(),
            "permissions": {
                "role": PLAYER,
                "character_id": character_id,
                "can_read_dm_hidden": False,
                "can_modify_game_state": False,
            },
            "own_character": own_character,
            "character_roleplay_policy": {
                "active": personality_active,
                "reason_required": personality_active,
                "rule": "Non-empty personality fields are binding roleplay constraints; empty fields impose no constraint.",
            },
            "current_public_scenario": state.get("current_scenario", {}),
            "known_clues": self._known_clues(state),
            "character_memory": self.experiences.ai_player_memory(character_id),
            "current_events": state.get("active_events", []),
            "write_policy": "AI adapter is read-only; player output is text only.",
        }

    @staticmethod
    def _personality_layer(raw: Any) -> dict[str, str]:
        data = raw if isinstance(raw, dict) else {}
        return {
            key: str(data.get(key, "") or "").strip()
            for key in ("personality_tendency", "values", "fears", "boundaries")
        }

    @staticmethod
    def _talent_ability(raw: Any) -> dict[str, str]:
        description = str(raw.get("description", "") or "").strip() if isinstance(raw, dict) else str(raw or "").strip()
        return {"description": description, "linked_stat": "TALENT"}

    def _with_talent_ability(self, character: dict[str, Any]) -> dict[str, Any]:
        item = dict(character)
        base = self.repo.load_character_base(str(item.get("id", "")))
        profile = dict(base.get("profile", {}))
        item["talent_ability"] = self._talent_ability(profile.get("talent_ability", {}))
        return item

    def render_prompt(self, template_name: str, context: dict[str, Any]) -> dict[str, Any]:
        template = self.templates.get(template_name)
        system = str(template.get("system", ""))
        instruction = str(template.get("instruction", ""))
        context_json = json.dumps(context, ensure_ascii=False, indent=2)
        user = str(template.get("user", "{context_json}")).replace("{context_json}", context_json)
        return {
            "schema_version": "rpg_ai_prompt_v6",
            "template_name": template_name,
            "provider": "not_configured",
            "api_call_allowed": False,
            "can_modify_game_state": False,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": f"{instruction}\n\n{user}".strip()},
            ],
            "context": context,
        }

    def available_templates(self) -> dict[str, Any]:
        return self.templates.read_all()

    def _known_clues(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        clues: list[dict[str, Any]] = []
        for event in state.get("events", []):
            for clue in event.get("clues", []) or []:
                clues.append(
                    {
                        "source": "event_history",
                        "event_id": event.get("id", ""),
                        "event_name": event.get("name", ""),
                        "clue": clue,
                        "visibility": event.get("visibility", PUBLIC),
                    }
                )
        for item in state.get("active_events", []):
            definition = item.get("definition", {})
            event_state = item.get("state", {})
            for effect in event_state.get("effects", []) or []:
                effect_data = effect.get("effect", {})
                if "clue" in effect_data:
                    clues.append(
                        {
                            "source": "active_event_effect",
                            "event_id": event_state.get("definition_id", ""),
                            "event_name": definition.get("name", ""),
                            "clue": effect_data.get("clue"),
                            "visibility": event_state.get("visibility", definition.get("visibility", PUBLIC)),
                        }
                    )
                for clue in effect_data.get("clues", []) or []:
                    clues.append(
                        {
                            "source": "active_event_effect",
                            "event_id": event_state.get("definition_id", ""),
                            "event_name": definition.get("name", ""),
                            "clue": clue,
                            "visibility": event_state.get("visibility", definition.get("visibility", PUBLIC)),
                        }
                    )
        return clues

    def _dm_hidden_information(self, state: dict[str, Any]) -> dict[str, Any]:
        return {
            "npcs": state.get("npcs", []),
            "world": state.get("world", []),
            "all_visible_events_for_dm": state.get("events", []),
            "active_events": state.get("active_events", []),
        }

    def _own_character(self, characters: list[dict[str, Any]], character_id: str) -> dict[str, Any]:
        for character in characters:
            if str(character.get("id", "")) == str(character_id):
                return character
        return {}
