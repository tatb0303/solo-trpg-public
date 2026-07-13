"""Character experience links for V21.

Experience links keep character/NPC memory separate from EventEngine facts. The
link stores only a reference to an existing event plus role, memory, and impact
metadata. Applying links is proposal-first when they come from conclusion flow.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
import unicodedata

from .event_engine import EventEngine
from .permissions import AccessContext, DM_HIDDEN
from .repository import TRPGRepository
from .storage import now_text, read_json, write_json


PENDING = "pending_dm_approval"
APPROVED = "approved"
NPC_CONVERSION_MARKERS = ("NPC转化角色卡", "NPC转人物卡", "npc转化角色卡", "npc转人物卡")
EVENT_VISIBLE_FIELDS = ("name", "participants", "summary", "what_happened", "ending", "clues", "npc_relationship_changes")


class ExperienceManager:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.repo = TRPGRepository(root)
        self.events = EventEngine(root)
        self.experiences_dir = root / "experiences"
        self.links_path = self.experiences_dir / "experience_links.json"
        self.proposals_path = self.experiences_dir / "experience_proposals.json"

    def ensure(self) -> None:
        self.experiences_dir.mkdir(parents=True, exist_ok=True)
        if not self.links_path.exists():
            write_json(
                self.links_path,
                {
                    "schema_version": "rpg_experience_links_v21",
                    "links": [],
                    "created_at": now_text(),
                    "updated_at": now_text(),
                },
            )
        if not self.proposals_path.exists():
            write_json(
                self.proposals_path,
                {
                    "schema_version": "rpg_experience_proposals_v21",
                    "proposals": [],
                    "created_at": now_text(),
                    "updated_at": now_text(),
                },
            )

    def attach_event_to_character(
        self,
        character_id: str,
        event_id: str,
        role: str = "participant",
        visible_memory: str = "",
        hidden_memory: str = "",
        impact: dict[str, Any] | None = None,
        session_id: str = "",
        case_id: str = "",
        created_by: str = "",
        source: str = "manual",
    ) -> dict[str, Any]:
        character_id = str(character_id)
        if not self.repo.load_character(character_id):
            raise ValueError(f"character not found: {character_id}")
        return self._attach_link(
            "character",
            character_id,
            event_id,
            role,
            visible_memory,
            hidden_memory,
            impact,
            session_id,
            case_id,
            created_by,
            source,
        )

    def attach_event_to_npc(
        self,
        npc_id: str,
        event_id: str,
        role: str = "participant",
        visible_memory: str = "",
        hidden_memory: str = "",
        impact: dict[str, Any] | None = None,
        session_id: str = "",
        case_id: str = "",
        created_by: str = "",
        source: str = "manual",
    ) -> dict[str, Any]:
        npc_id = str(npc_id)
        if not self.repo.load_npc(npc_id, include_secret=True).get("current"):
            raise ValueError(f"npc not found: {npc_id}")
        return self._attach_link(
            "npc",
            npc_id,
            event_id,
            role,
            visible_memory,
            hidden_memory,
            impact,
            session_id,
            case_id,
            created_by,
            source,
        )

    def list_character_experiences(self, character_id: str, include_hidden: bool = False) -> list[dict[str, Any]]:
        linked = self._list_links("character", str(character_id), include_hidden)
        linked_event_ids = {str(item.get("event_id", "")) for item in linked if str(item.get("event_id", ""))}
        derived = [item for item in self._event_name_matches(str(character_id)) if str(item.get("event_id", "")) not in linked_event_ids]
        return linked + derived

    def list_npc_experiences(self, npc_id: str, include_hidden: bool = False) -> list[dict[str, Any]]:
        return self._list_links("npc", str(npc_id), include_hidden)

    def create_experience_proposals(
        self,
        session_id: str,
        case_id: str,
        proposals: list[dict[str, Any]],
        created_by: str = "",
    ) -> list[dict[str, Any]]:
        self.ensure()
        data = self._proposal_data()
        created: list[dict[str, Any]] = []
        for item in proposals or []:
            event_id = str(item.get("event_id", ""))
            target_type = str(item.get("target_type", item.get("type", "character")) or "character")
            target_id = str(item.get("target_id", item.get("character_id", item.get("npc_id", ""))))
            if not event_id or not target_id:
                continue
            self._event_definition(event_id)
            proposal = {
                "proposal_id": self._next_id(data.get("proposals", []), "experience_proposal"),
                "status": PENDING,
                "session_id": str(session_id),
                "case_id": str(case_id),
                "target_type": "npc" if target_type == "npc" else "character",
                "target_id": target_id,
                "character_id": target_id if target_type != "npc" else "",
                "npc_id": target_id if target_type == "npc" else "",
                "event_id": event_id,
                "role": str(item.get("role", "participant")),
                "visible_memory": str(item.get("visible_memory", "")),
                "hidden_memory": str(item.get("hidden_memory", "")),
                "impact": dict(item.get("impact", {})),
                "created_by": str(created_by),
                "created_at": now_text(),
                "approved_at": "",
                "approved_by": "",
                "link_id": "",
            }
            data["proposals"].append(proposal)
            created.append(dict(proposal))
        self._save_proposals(data)
        return created

    def list_experience_proposals(self, session_id: str = "", include_approved: bool = True) -> list[dict[str, Any]]:
        data = self._proposal_data()
        result = []
        for item in data.get("proposals", []):
            if session_id and str(item.get("session_id", "")) != str(session_id):
                continue
            if not include_approved and item.get("status") != PENDING:
                continue
            result.append(dict(item))
        return result

    def approve_experience_proposal(self, proposal_id: str, approved_by: str = "") -> dict[str, Any]:
        data = self._proposal_data()
        for index, item in enumerate(data.get("proposals", [])):
            if str(item.get("proposal_id", "")) != str(proposal_id):
                continue
            if item.get("status") == APPROVED and item.get("link_id"):
                return {"approved": True, "proposal": dict(item), "link": self._link_by_id(str(item.get("link_id", "")))}
            target_type = str(item.get("target_type", "character"))
            if target_type == "npc":
                link = self.attach_event_to_npc(
                    str(item.get("npc_id") or item.get("target_id", "")),
                    str(item.get("event_id", "")),
                    str(item.get("role", "")),
                    str(item.get("visible_memory", "")),
                    str(item.get("hidden_memory", "")),
                    dict(item.get("impact", {})),
                    str(item.get("session_id", "")),
                    str(item.get("case_id", "")),
                    approved_by,
                    "aftermath_proposal",
                )
            else:
                link = self.attach_event_to_character(
                    str(item.get("character_id") or item.get("target_id", "")),
                    str(item.get("event_id", "")),
                    str(item.get("role", "")),
                    str(item.get("visible_memory", "")),
                    str(item.get("hidden_memory", "")),
                    dict(item.get("impact", {})),
                    str(item.get("session_id", "")),
                    str(item.get("case_id", "")),
                    approved_by,
                    "aftermath_proposal",
                )
            item = dict(item)
            item.update({"status": APPROVED, "approved_at": now_text(), "approved_by": str(approved_by), "link_id": link["link_id"]})
            data["proposals"][index] = item
            self._save_proposals(data)
            return {"approved": True, "proposal": item, "link": link}
        raise ValueError(f"experience proposal not found: {proposal_id}")

    def ai_player_memory(self, character_id: str) -> list[dict[str, Any]]:
        return self.list_character_experiences(character_id, include_hidden=False)

    def ai_dm_context(self) -> dict[str, Any]:
        links = [self._view_link(item, include_hidden=True) for item in self._link_data().get("links", [])]
        return {"links": links, "proposals": self.list_experience_proposals()}

    def _attach_link(
        self,
        target_type: str,
        target_id: str,
        event_id: str,
        role: str,
        visible_memory: str,
        hidden_memory: str,
        impact: dict[str, Any] | None,
        session_id: str,
        case_id: str,
        created_by: str,
        source: str,
    ) -> dict[str, Any]:
        self.ensure()
        self._event_definition(event_id)
        data = self._link_data()
        link = {
            "link_id": self._next_id(data.get("links", []), "experience"),
            "target_type": target_type,
            "target_id": str(target_id),
            "character_id": str(target_id) if target_type == "character" else "",
            "npc_id": str(target_id) if target_type == "npc" else "",
            "event_id": str(event_id),
            "role": str(role or "participant"),
            "visible_memory": str(visible_memory or "pending"),
            "hidden_memory": str(hidden_memory or ""),
            "impact": dict(impact or {}),
            "session_id": str(session_id),
            "case_id": str(case_id),
            "source": str(source),
            "created_by": str(created_by),
            "created_at": now_text(),
        }
        data["links"].append(link)
        self._save_links(data)
        return self._view_link(link, include_hidden=True)

    def _list_links(self, target_type: str, target_id: str, include_hidden: bool) -> list[dict[str, Any]]:
        data = self._link_data()
        return [
            self._view_link(item, include_hidden)
            for item in data.get("links", [])
            if item.get("target_type") == target_type and str(item.get("target_id", "")) == str(target_id)
        ]

    def _event_name_matches(self, character_id: str) -> list[dict[str, Any]]:
        current = self.repo.load_character(character_id)
        base = self.repo.load_character_base(character_id)
        name = str(current.get("name") or base.get("name", "")).strip()
        name_tokens = self._person_name_tokens(name)
        if not name_tokens:
            return []
        normalized_name = name_tokens[0]
        converted = self._is_npc_converted(base)
        events = self.repo.list_events()
        active_tokens = [normalized_name] if any(self._name_count(self._event_visible_text(event), normalized_name) for event in events) else name_tokens
        grouped: dict[str, list[tuple[int, dict[str, Any], int, int, int]]] = {}
        for index, event in enumerate(events):
            visible_text = self._event_visible_text(event)
            count = self._best_name_count(visible_text, active_tokens)
            if count < 1:
                continue
            summary_count = self._best_name_count(str(event.get("summary", "")), active_tokens)
            source_match = int(normalized_name in self._normalize_person_name(Path(str(event.get("source_file", ""))).stem))
            title_key = self._normalize_case_name(str(event.get("name", ""))) or f"__event_{index}"
            grouped.setdefault(title_key, []).append((index, event, count, source_match, summary_count))
        selected: list[tuple[int, dict[str, Any]]] = []
        for candidates in grouped.values():
            if converted:
                winner = max(candidates, key=lambda item: (item[2], item[3], item[4], -item[0]))
            else:
                winner = min(candidates, key=lambda item: item[0])
            selected.append((winner[0], winner[1]))
        selected.sort(key=lambda item: item[0])
        return [self._event_experience_view(event, converted) for _, event in selected]

    def _is_npc_converted(self, base: dict[str, Any]) -> bool:
        profile = dict(base.get("profile", {}))
        if profile.get("npc_converted") is True or profile.get("origin_type") == "npc_conversion" or profile.get("source") == "npc_conversion":
            return True
        if "npc_conversion" in [str(item) for item in profile.get("tags", [])]:
            return True
        imported = profile.get("raw_import", {})
        raw_text = str(imported.get("raw_text", "")) if isinstance(imported, dict) else ""
        return any(marker in raw_text for marker in NPC_CONVERSION_MARKERS)

    def _event_visible_text(self, event: dict[str, Any]) -> str:
        return "\n".join(self._flatten_text(event.get(field)) for field in EVENT_VISIBLE_FIELDS)

    def _flatten_text(self, value: Any) -> str:
        if isinstance(value, dict):
            return "\n".join(f"{key}\n{self._flatten_text(item)}" for key, item in value.items())
        if isinstance(value, list):
            return "\n".join(self._flatten_text(item) for item in value)
        return "" if value is None else str(value)

    def _normalize_person_name(self, value: str) -> str:
        normalized = unicodedata.normalize("NFKC", str(value)).casefold()
        return "".join(char for char in normalized if not char.isspace() and char not in {"·", ".", "•", "・", "‧", "∙"})

    def _person_name_tokens(self, value: str) -> list[str]:
        raw = unicodedata.normalize("NFKC", str(value)).strip()
        full = self._normalize_person_name(raw)
        parts = [self._normalize_person_name(item) for item in raw.replace("．", ".").replace("•", "·").replace("・", "·").replace("‧", "·").replace("∙", "·").replace(".", "·").split("·")]
        primary = next((item for item in parts if len(item) >= 2), "")
        return list(dict.fromkeys(item for item in (full, primary) if item))

    def _normalize_case_name(self, value: str) -> str:
        normalized = unicodedata.normalize("NFKC", str(value)).casefold().strip()
        return "".join(char for char in normalized if not char.isspace())

    def _name_count(self, text: str, normalized_name: str) -> int:
        return self._normalize_person_name(text).count(normalized_name)

    def _best_name_count(self, text: str, name_tokens: list[str]) -> int:
        return max((self._name_count(text, token) for token in name_tokens), default=0)

    def _event_experience_view(self, event: dict[str, Any], converted: bool) -> dict[str, Any]:
        return {
            "source": "event_name_match",
            "event_id": str(event.get("id", "")),
            "title": str(event.get("name", "") or "未命名案件"),
            "date": str(event.get("date", "")),
            "location": str(event.get("location", "")),
            "summary": str(event.get("summary", "")),
            "what_happened": str(event.get("what_happened", "")),
            "ending": str(event.get("ending", "")),
            "npc_conversion_selected": bool(converted),
        }

    def _view_link(self, item: dict[str, Any], include_hidden: bool) -> dict[str, Any]:
        event_id = str(item.get("event_id", ""))
        raw_impact = dict(item.get("impact", {}))
        impact = raw_impact if include_hidden else {key: value for key, value in raw_impact.items() if key not in {"hidden", "dm_hidden", "hidden_impact"}}
        view = {
            "link_id": item.get("link_id", ""),
            "target_type": item.get("target_type", ""),
            "target_id": item.get("target_id", ""),
            "character_id": item.get("character_id", ""),
            "npc_id": item.get("npc_id", ""),
            "event_id": event_id,
            "role": item.get("role", ""),
            "visible_memory": item.get("visible_memory", ""),
            "impact": impact,
            "tags_added": impact.get("tags_added", []),
            "session_id": item.get("session_id", ""),
            "case_id": item.get("case_id", ""),
            "created_at": item.get("created_at", ""),
        }
        if include_hidden:
            view["hidden_memory"] = item.get("hidden_memory", "")
            view["hidden_impact"] = raw_impact.get("hidden", {})
            view["event"] = self._safe_event_view(event_id)
        else:
            view["event"] = {"event_id": event_id}
        return view

    def _event_definition(self, event_id: str) -> dict[str, Any]:
        return self.events.get_definition(str(event_id))

    def _safe_event_view(self, event_id: str) -> dict[str, Any]:
        try:
            definition = self._event_definition(event_id)
        except Exception:
            definition = {"id": event_id, "missing": True}
        states = [
            item
            for item in self.events.event_states(AccessContext(role=DM_HIDDEN))
            if str(item.get("state", {}).get("definition_id", "")) == str(event_id)
        ]
        return {"definition": definition, "states": states}

    def _link_by_id(self, link_id: str) -> dict[str, Any]:
        for item in self._link_data().get("links", []):
            if str(item.get("link_id", "")) == str(link_id):
                return self._view_link(item, include_hidden=True)
        return {}

    def _link_data(self) -> dict[str, Any]:
        self.ensure()
        data = read_json(self.links_path, {"schema_version": "rpg_experience_links_v21", "links": []})
        data.setdefault("links", [])
        return data

    def _proposal_data(self) -> dict[str, Any]:
        self.ensure()
        data = read_json(self.proposals_path, {"schema_version": "rpg_experience_proposals_v21", "proposals": []})
        data.setdefault("proposals", [])
        return data

    def _save_links(self, data: dict[str, Any]) -> None:
        data["updated_at"] = now_text()
        write_json(self.links_path, data)

    def _save_proposals(self, data: dict[str, Any]) -> None:
        data["updated_at"] = now_text()
        write_json(self.proposals_path, data)

    def _next_id(self, items: list[dict[str, Any]], prefix: str) -> str:
        numbers = []
        for item in items:
            raw = str(item.get("link_id") or item.get("proposal_id") or "")
            tail = raw.rsplit("_", 1)[-1]
            if tail.isdigit():
                numbers.append(int(tail))
        return f"{prefix}_{(max(numbers) if numbers else 0) + 1:04d}"
