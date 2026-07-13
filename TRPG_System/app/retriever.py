"""Structured knowledge retrieval for RPG Core V9.

This layer searches existing V2 archive data. It does not create a new
knowledge database, call AI, or mutate any game data.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .permissions import AccessContext, DM_HIDDEN, PLAYER, PUBLIC, can_view, normalize_visibility
from .repository import TRPGRepository
from .sessions import SessionRecorder


VALID_SOURCE_TYPES = {"character", "npc", "world", "event", "session"}


@dataclass(frozen=True)
class RetrievalItem:
    source_type: str
    source_id: str
    title: str
    content: str
    visibility: str
    viewers: list[str]
    tags: list[str]
    score: int = 0

    def to_result(self) -> dict[str, Any]:
        return {
            "source_type": self.source_type,
            "source_id": self.source_id,
            "title": self.title,
            "content": self.content,
            "visibility": self.visibility,
            "score": self.score,
        }


class KnowledgeRetriever:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.repo = TRPGRepository(root)
        self.sessions = SessionRecorder(root)

    def search(self, query: str, context: AccessContext | None = None, limit: int = 10) -> dict[str, Any]:
        return self._search(query, "", context or AccessContext(role=PUBLIC), limit)

    def search_by_type(self, query: str, source_type: str, context: AccessContext | None = None, limit: int = 10) -> dict[str, Any]:
        if source_type and source_type not in VALID_SOURCE_TYPES:
            raise ValueError(f"type must be one of: {', '.join(sorted(VALID_SOURCE_TYPES))}")
        return self._search(query, source_type, context or AccessContext(role=PUBLIC), limit)

    def search_for_ai_context(self, query: str, participant_context: dict[str, Any], limit: int = 10) -> dict[str, Any]:
        access_data = participant_context.get("access_context", participant_context.get("visibility_context", {}))
        access = AccessContext(
            role=str(access_data.get("role", PUBLIC)),
            character_id=str(access_data.get("character_id", "")),
            player_id=str(access_data.get("player_id", "")),
            controlled_character_ids=tuple(str(item) for item in access_data.get("controlled_character_ids", []) if str(item)),
        )
        result = self.search(query, access, limit)
        result["participant_context_role"] = access.role
        return result

    def _search(self, query: str, source_type: str, access: AccessContext, limit: int) -> dict[str, Any]:
        self.repo.ensure()
        terms = self._terms(query)
        candidates = [item for item in self._candidates(access) if not source_type or item.source_type == source_type]
        scored: list[RetrievalItem] = []
        for item in candidates:
            if not can_view(item.visibility, item.viewers, access):
                continue
            score = self._score(item, terms)
            if score > 0 or not terms:
                scored.append(
                    RetrievalItem(
                        source_type=item.source_type,
                        source_id=item.source_id,
                        title=item.title,
                        content=self._snippet(item.content, terms),
                        visibility=item.visibility,
                        viewers=item.viewers,
                        tags=item.tags,
                        score=score,
                    )
                )
        scored.sort(key=lambda item: (-item.score, item.source_type, item.source_id))
        return {
            "schema_version": "rpg_retrieval_v9",
            "query": query,
            "access_context": {
                "role": access.role,
                "character_id": access.character_id,
                "player_id": access.player_id,
                "controlled_character_ids": list(access.controlled_character_ids),
            },
            "type": source_type,
            "results": [item.to_result() for item in scored[:limit]],
        }

    def _candidates(self, access: AccessContext) -> list[RetrievalItem]:
        candidates: list[RetrievalItem] = []
        candidates.extend(self._character_candidates(access))
        candidates.extend(self._npc_candidates(access))
        candidates.extend(self._world_candidates(access))
        candidates.extend(self._event_candidates(access))
        candidates.extend(self._session_candidates(access))
        return candidates

    def _character_candidates(self, access: AccessContext) -> list[RetrievalItem]:
        items: list[RetrievalItem] = []
        for current in self.repo.list_characters():
            char_id = str(current.get("id", ""))
            name = str(current.get("name", ""))
            state = dict(current.get("current", {}))
            tags = [str(item) for item in state.get("tags", [])]
            if access.is_dm or access.controls_character(char_id):
                base = self.repo.load_character_base(char_id)
                history = self.repo.character_history(char_id)
                content = self._compact_text(
                    {
                        "name": name,
                        "base_profile": base.get("profile", {}),
                        "initial": base.get("initial", {}),
                        "current": state,
                        "history": history,
                    }
                )
                visibility = DM_HIDDEN if access.is_dm else PLAYER
                viewers = [] if access.is_dm else [char_id, *access.controlled_character_ids]
            else:
                content = self._compact_text({"name": name, "tags": tags})
                visibility = PUBLIC
                viewers = []
            items.append(
                RetrievalItem(
                    source_type="character",
                    source_id=char_id,
                    title=f"{name} character profile",
                    content=content,
                    visibility=visibility,
                    viewers=list(dict.fromkeys(str(item) for item in viewers if str(item))),
                    tags=tags,
                )
            )
        return items

    def _npc_candidates(self, access: AccessContext) -> list[RetrievalItem]:
        items: list[RetrievalItem] = []
        for npc in self.repo.list_npcs():
            npc_id = str(npc.get("id", ""))
            loaded = self.repo.load_npc(npc_id, include_secret=access.is_dm)
            base = dict(loaded.get("base", {}))
            current = dict(loaded.get("current", {}))
            public = dict(base.get("public", {})) if isinstance(base.get("public", {}), dict) else {}
            public_content = self._compact_text({"name": base.get("name", npc.get("name", "")), "public": public, "current": current})
            items.append(
                RetrievalItem(
                    source_type="npc",
                    source_id=npc_id,
                    title=f"{base.get('name', npc.get('name', 'NPC'))} NPC public profile",
                    content=public_content,
                    visibility=PUBLIC,
                    viewers=[],
                    tags=[str(current.get("current_status", "")), str(current.get("current_relation", ""))],
                )
            )
            secret = base.get("secret", {})
            if access.is_dm and secret:
                items.append(
                    RetrievalItem(
                        source_type="npc",
                        source_id=npc_id,
                        title=f"{base.get('name', npc.get('name', 'NPC'))} NPC hidden profile",
                        content=self._compact_text({"name": base.get("name", ""), "secret": secret}),
                        visibility=DM_HIDDEN,
                        viewers=[],
                        tags=["secret", "hidden"],
                    )
                )
        return items

    def _world_candidates(self, access: AccessContext) -> list[RetrievalItem]:
        items: list[RetrievalItem] = []
        for entry in self.repo.list_world_entries():
            visibility = normalize_visibility(entry.get("visibility") or PUBLIC)
            viewers = [str(item) for item in entry.get("viewers", []) if str(item)]
            if not can_view(visibility, viewers, access):
                continue
            items.append(
                RetrievalItem(
                    source_type="world",
                    source_id=str(entry.get("id", "")),
                    title=str(entry.get("title", "")) or "world entry",
                    content=self._compact_text({"title": entry.get("title", ""), "category": entry.get("category", ""), "content": entry.get("content", "")}),
                    visibility=visibility,
                    viewers=viewers,
                    tags=[str(entry.get("category", ""))],
                )
            )
        return items

    def _event_candidates(self, access: AccessContext) -> list[RetrievalItem]:
        items: list[RetrievalItem] = []
        for event in self.repo.list_events():
            visibility = normalize_visibility(event.get("visibility") or PUBLIC)
            viewers = [str(item) for item in event.get("viewers", event.get("participants", [])) if str(item)]
            if not can_view(visibility, viewers, access):
                continue
            items.append(
                RetrievalItem(
                    source_type="event",
                    source_id=str(event.get("id", "")),
                    title=str(event.get("name", "")) or "event",
                    content=self._compact_text(
                        {
                            "name": event.get("name", ""),
                            "date": event.get("date", ""),
                            "location": event.get("location", ""),
                            "participants": event.get("participants", []),
                            "summary": event.get("summary", ""),
                            "what_happened": event.get("what_happened", ""),
                            "ending": event.get("ending", ""),
                            "clues": event.get("clues", []),
                            "tag_changes": event.get("tag_changes", {}),
                            "npc_relationship_changes": event.get("npc_relationship_changes", {}),
                        }
                    ),
                    visibility=visibility,
                    viewers=viewers,
                    tags=[str(item) for item in event.get("participants", [])],
                )
            )
        return items

    def _session_candidates(self, access: AccessContext) -> list[RetrievalItem]:
        items: list[RetrievalItem] = []
        for session in self.sessions.list_sessions():
            session_id = str(session.get("id", ""))
            visible_entries = []
            for entry in self.sessions.read_session(session_id):
                if can_view(entry.get("visibility", PUBLIC), entry.get("viewers", []), access):
                    visible_entries.append(entry)
            if not visible_entries and not access.is_dm:
                continue
            items.append(
                RetrievalItem(
                    source_type="session",
                    source_id=session_id,
                    title=str(session.get("title", "")) or f"Session {session_id}",
                    content=self._compact_text({"session": session, "entries": visible_entries}),
                    visibility=DM_HIDDEN if access.is_dm else PUBLIC,
                    viewers=[],
                    tags=[str(item) for item in session.get("participants", [])],
                )
            )
        return items

    def _score(self, item: RetrievalItem, terms: list[str]) -> int:
        haystack_title = item.title.lower()
        haystack_tags = " ".join(item.tags).lower()
        haystack_content = item.content.lower()
        score = 0
        for term in terms:
            lowered = term.lower()
            if lowered in haystack_title:
                score += 8
            if lowered in haystack_tags:
                score += 5
            if lowered in haystack_content:
                score += 2
        if item.source_type == "character" and score:
            score += 1
        if item.source_type == "event" and score:
            score += 1
        return score

    def _terms(self, query: str) -> list[str]:
        text = str(query or "").strip()
        if not text:
            return []
        parts = [item for item in re.split(r"[\s,，。；;：:、/\\|]+", text) if item]
        if len(parts) <= 1 and len(text) > 2:
            parts.extend(self._cjk_windows(text))
        return list(dict.fromkeys(parts))

    def _cjk_windows(self, text: str) -> list[str]:
        windows: list[str] = []
        for size in (4, 3, 2):
            for index in range(0, max(len(text) - size + 1, 0)):
                token = text[index : index + size]
                if not token.isspace():
                    windows.append(token)
        return windows

    def _snippet(self, content: str, terms: list[str], size: int = 600) -> str:
        normalized = " ".join(str(content).split())
        if len(normalized) <= size:
            return normalized
        lowered = normalized.lower()
        positions = [lowered.find(term.lower()) for term in terms if term and lowered.find(term.lower()) >= 0]
        start = max(min(positions) - 120, 0) if positions else 0
        return normalized[start : start + size].strip()

    def _compact_text(self, value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
