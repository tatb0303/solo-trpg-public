"""Repository for TRPG archive data."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from .docx_importer import import_character_docx as read_character_docx
from .docx_importer import import_events_docx, import_world_docx as read_world_docx, import_npc_docx as read_npc_docx
from .storage import append_jsonl, list_json_files, now_text, read_json, read_jsonl, write_json


DEFAULT_STATS = {
    "STR": 0,
    "DEX": 0,
    "CON": 0,
    "OBS": 0,
    "IDEA": 0,
    "WILL": 0,
    "SOC": 0,
    "TALENT": 0,
    "SAN": 0,
    "LUCK": 0,
}

CORE_STATS = ["STR", "DEX", "CON", "OBS", "IDEA", "WILL", "SOC", "TALENT"]


def text_signature(value: str) -> str:
    normalized = "".join(value.split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


class TRPGRepository:
    def __init__(self, root: Path) -> None:
        self.root = root

    def ensure(self) -> None:
        for relative in [
            "random",
            "characters/base",
            "characters/current",
            "characters/history",
            "npcs/base",
            "npcs/current",
            "npcs/history",
            "world",
            "events",
            "status",
            "sessions",
            "state",
        ]:
            (self.root / relative).mkdir(parents=True, exist_ok=True)
        world_path = self.root / "world" / "world_state.json"
        if not world_path.exists():
            write_json(world_path, {"created_at": now_text(), "updated_at": now_text(), "entries": [], "history": [], "raw_imports": []})

    def next_numeric_id(self, folder: Path) -> str:
        numbers = [int(path.stem) for path in list_json_files(folder) if path.stem.isdigit()]
        return f"{(max(numbers) if numbers else 0) + 1:04d}"

    def next_event_id(self) -> str:
        numbers = [int(item["id"]) for item in self.list_events() if str(item.get("id", "")).isdigit()]
        return f"{(max(numbers) if numbers else 0) + 1:04d}"

    def create_character(self, name: str, profile: dict[str, Any] | None = None) -> str:
        self.ensure()
        char_id = self.next_numeric_id(self.root / "characters" / "base")
        self.write_character_pair(char_id, name, profile or {}, action="create_character")
        return char_id

    def character_profile_from_import(self, docx_path: Path, imported: dict[str, Any], parsed: dict[str, Any]) -> dict[str, Any]:
        raw_text = str(imported.get("raw_text", ""))
        npc_converted = any(marker in raw_text for marker in ("NPC转化角色卡", "NPC转人物卡", "npc转化角色卡", "npc转人物卡"))
        profile = {
            "source": "docx",
            "source_file": str(docx_path),
            "source_name": docx_path.name,
            "raw_import_signature": text_signature(str(imported.get("raw_text", ""))),
            "raw_import": imported,
            "basic_profile": parsed.get("basic_profile", {}),
            "record_text": imported.get("sections", {}).get("事件总结", "") or imported.get("sections", {}).get("跑团记录", ""),
            "age": parsed.get("age", 0),
            "stats": parsed.get("stats", {}),
            "tags": parsed.get("tags", []),
        }
        if npc_converted:
            profile.update({"origin_type": "npc_conversion", "npc_converted": True, "source_npc_id": ""})
        return profile

    def write_character_pair(self, char_id: str, name: str, profile: dict[str, Any], action: str, force_current: bool = False) -> None:
        stats = {**DEFAULT_STATS, **profile.get("stats", {})}
        age = profile.get("age", 0)
        tags = profile.get("tags", [])
        base = {
            "id": char_id,
            "name": name,
            "created_at": read_json(self.root / "characters" / "base" / f"{char_id}.json", {}).get("created_at", now_text()),
            "refreshed_at": now_text(),
            "immutable": True,
            "profile": profile,
            "initial": {
                "age": age,
                "stats": stats,
                "tags": tags,
                "relationships": profile.get("relationships", {}),
            },
        }
        current = read_json(self.root / "characters" / "current" / f"{char_id}.json", {})
        preserve_current = (
            not force_current
            and current
            and not current.get("deleted")
            and self.has_meaningful_core_stats(current.get("current", {}).get("stats", {}))
        )
        if preserve_current:
            current["name"] = name
            current["updated_at"] = now_text()
        else:
            current = {
                "id": char_id,
                "name": name,
                "updated_at": now_text(),
                "deleted": False,
                "current": {
                    "age": age,
                    "stats": stats,
                    "SAN": stats.get("SAN", 0),
                    "luck": stats.get("LUCK", 0),
                    "tags": tags,
                    "buffs_debuffs": [],
                    "npc_relationships": profile.get("relationships", {}),
                },
            }
        write_json(self.root / "characters" / "base" / f"{char_id}.json", base)
        write_json(self.root / "characters" / "current" / f"{char_id}.json", current)
        self.append_character_history(char_id, {"action": action, "name": name})

    def has_meaningful_core_stats(self, stats: dict[str, Any]) -> bool:
        return any(int(stats.get(key, 0) or 0) != 0 for key in CORE_STATS)

    def find_imported_character(self, source_file: str, source_name: str, signature: str, character_name: str) -> str | None:
        for path in list_json_files(self.root / "characters" / "base"):
            item = read_json(path, {})
            profile = item.get("profile", {})
            if profile.get("raw_import_signature") == signature:
                return str(item.get("id"))
            if profile.get("source") == "docx" and profile.get("source_name") == source_name:
                return str(item.get("id"))
            if profile.get("source") == "docx" and item.get("name") == character_name and profile.get("source_file") == source_file:
                return str(item.get("id"))
        return None

    def import_character_docx(self, docx_path: Path, name: str | None = None) -> str:
        imported = read_character_docx(docx_path, name)
        parsed = dict(imported.get("parsed", {}))
        char_name = name or str(parsed.get("name") or docx_path.stem)
        profile = self.character_profile_from_import(docx_path, imported, parsed)
        signature = str(profile["raw_import_signature"])
        existing = self.find_imported_character(str(docx_path), docx_path.name, signature, char_name)
        if existing:
            self.write_character_pair(existing, char_name, profile, action="refresh_character_import")
            return existing
        return self.create_character(char_name, profile)

    def refresh_character_docx(self, char_id: str, docx_path: Path, name: str | None = None) -> str:
        imported = read_character_docx(docx_path, name)
        parsed = dict(imported.get("parsed", {}))
        char_name = name or str(parsed.get("name") or docx_path.stem)
        profile = self.character_profile_from_import(docx_path, imported, parsed)
        base_path = self.root / "characters" / "base" / f"{char_id}.json"
        if not base_path.exists():
            raise ValueError(f"未找到角色初始档案：{char_id}")
        self.write_character_pair(char_id, char_name, profile, action="refresh_character_docx_explicit", force_current=True)
        return char_id

    def list_characters(self, include_deleted: bool = False) -> list[dict[str, Any]]:
        characters = [read_json(path, {}) for path in list_json_files(self.root / "characters" / "current")]
        if include_deleted:
            return characters
        return [item for item in characters if not item.get("deleted")]

    def load_character(self, char_id: str) -> dict[str, Any]:
        return read_json(self.root / "characters" / "current" / f"{char_id}.json", {})

    def load_character_base(self, char_id: str) -> dict[str, Any]:
        return read_json(self.root / "characters" / "base" / f"{char_id}.json", {})

    def update_character_current(
        self,
        char_id: str,
        age: int | None = None,
        stats: dict[str, Any] | None = None,
        san: int | None = None,
        tags_add: list[str] | None = None,
        tags_remove: list[str] | None = None,
        relation_changes: dict[str, str] | None = None,
        status_add: list[dict[str, Any]] | None = None,
        status_remove: list[str] | None = None,
        note: str = "",
    ) -> None:
        current_path = self.root / "characters" / "current" / f"{char_id}.json"
        current = read_json(current_path, {})
        if not current:
            raise ValueError(f"未找到角色当前状态：{char_id}")
        state = current.setdefault("current", {})
        if age is not None:
            state["age"] = age
        if stats:
            state.setdefault("stats", {}).update(stats)
        if san is not None:
            state["SAN"] = san
            state.setdefault("stats", {})["SAN"] = san
        tags = list(state.setdefault("tags", []))
        for tag in tags_add or []:
            if tag not in tags:
                tags.append(tag)
        for tag in tags_remove or []:
            if tag in tags:
                tags.remove(tag)
        state["tags"] = tags
        state.setdefault("npc_relationships", {}).update(relation_changes or {})
        statuses = list(state.setdefault("buffs_debuffs", []))
        statuses.extend(status_add or [])
        remove_names = set(status_remove or [])
        if remove_names:
            statuses = [item for item in statuses if item.get("name") not in remove_names]
        state["buffs_debuffs"] = statuses
        current["updated_at"] = now_text()
        write_json(current_path, current)
        self.append_character_history(
            char_id,
            {
                "action": "update_current",
                "note": note,
                "changes": {
                    "age": age,
                    "stats": stats or {},
                    "SAN": san,
                    "tags_added": tags_add or [],
                    "tags_removed": tags_remove or [],
                    "relationship_changed": relation_changes or {},
                    "status_added": status_add or [],
                    "status_removed": status_remove or [],
                },
            },
        )

    def mark_character_deleted(self, char_id: str, reason: str = "") -> None:
        current_path = self.root / "characters" / "current" / f"{char_id}.json"
        current = read_json(current_path, {})
        if not current:
            raise ValueError(f"未找到角色：{char_id}")
        current["deleted"] = True
        current["deleted_at"] = now_text()
        current["delete_reason"] = reason
        write_json(current_path, current)
        self.append_character_history(char_id, {"action": "delete_character", "reason": reason})

    def append_character_history(self, char_id: str, item: dict[str, Any]) -> None:
        append_jsonl(self.root / "characters" / "history" / f"{char_id}.jsonl", {"time": now_text(), **item})

    def character_history(self, char_id: str) -> list[dict[str, Any]]:
        return read_jsonl(self.root / "characters" / "history" / f"{char_id}.jsonl")

    def create_npc(self, name: str, public: dict[str, Any], secret: dict[str, Any] | None = None) -> str:
        self.ensure()
        npc_id = self.next_numeric_id(self.root / "npcs" / "base")
        write_json(
            self.root / "npcs" / "base" / f"{npc_id}.json",
            {"id": npc_id, "name": name, "created_at": now_text(), "public": public, "secret": secret or {}},
        )
        write_json(
            self.root / "npcs" / "current" / f"{npc_id}.json",
            {
                "id": npc_id,
                "name": name,
                "updated_at": now_text(),
                "deleted": False,
                "current_relation": public.get("current_relation", "陌生人"),
                "current_status": public.get("current_status", ""),
            },
        )
        self.append_npc_history(npc_id, {"action": "create_npc", "name": name})
        return npc_id

    def find_duplicate_npc(self, name: str, signature: str) -> str | None:
        for path in list_json_files(self.root / "npcs" / "base"):
            item = read_json(path, {})
            public = item.get("public", {})
            if item.get("name") == name and public.get("raw_import_signature") == signature:
                return str(item.get("id"))
        return None

    def import_npc_docx(self, docx_path: Path, name: str | None = None) -> list[dict[str, Any]]:
        imported = read_npc_docx(docx_path)
        results: list[dict[str, Any]] = []
        for npc in imported.get("npcs", []):
            npc_name = name or str(npc.get("name") or docx_path.stem)
            signature = text_signature(str(npc.get("raw_text", "")))
            existing = self.find_duplicate_npc(npc_name, signature)
            if existing:
                results.append({"status": "skipped", "id": existing, "name": npc_name, "reason": "重复NPC条目"})
                continue
            public = dict(npc.get("public", {}))
            public.update({"source": "docx", "source_file": str(docx_path), "source_name": docx_path.name, "raw_import_signature": signature, "raw_text": npc.get("raw_text", "")})
            npc_id = self.create_npc(npc_name, public, secret=dict(npc.get("secret", {})))
            results.append({"status": "imported", "id": npc_id, "name": npc_name})
        return results

    def load_npc(self, npc_id: str, include_secret: bool = False) -> dict[str, Any]:
        base = read_json(self.root / "npcs" / "base" / f"{npc_id}.json", {})
        current = read_json(self.root / "npcs" / "current" / f"{npc_id}.json", {})
        if not include_secret and "secret" in base:
            base = {key: value for key, value in base.items() if key != "secret"}
        return {"base": base, "current": current}

    def list_npcs(self, include_deleted: bool = False) -> list[dict[str, Any]]:
        npcs = [read_json(path, {}) for path in list_json_files(self.root / "npcs" / "current")]
        if include_deleted:
            return npcs
        return [item for item in npcs if not item.get("deleted")]

    def update_npc_relation(self, npc_id: str, relation: str, note: str = "") -> None:
        current_path = self.root / "npcs" / "current" / f"{npc_id}.json"
        current = read_json(current_path, {})
        if not current:
            raise ValueError(f"未找到 NPC：{npc_id}")
        old = current.get("current_relation", "")
        current["current_relation"] = relation
        current["updated_at"] = now_text()
        write_json(current_path, current)
        self.append_npc_history(npc_id, {"action": "update_relation", "from": old, "to": relation, "note": note})

    def mark_npc_deleted(self, npc_id: str, reason: str = "") -> None:
        current_path = self.root / "npcs" / "current" / f"{npc_id}.json"
        current = read_json(current_path, {})
        if not current:
            raise ValueError(f"未找到 NPC：{npc_id}")
        current["deleted"] = True
        current["deleted_at"] = now_text()
        current["delete_reason"] = reason
        write_json(current_path, current)
        self.append_npc_history(npc_id, {"action": "delete_npc", "reason": reason})

    def append_npc_history(self, npc_id: str, item: dict[str, Any]) -> None:
        append_jsonl(self.root / "npcs" / "history" / f"{npc_id}.jsonl", {"time": now_text(), **item})

    def add_event(self, event: dict[str, Any]) -> str:
        self.ensure()
        event_id = self.next_event_id()
        summary = event.get("summary", "")
        item = {
            "id": event_id,
            "created_at": now_text(),
            "name": event.get("name", ""),
            "date": event.get("date", ""),
            "location": event.get("location", ""),
            "participants": event.get("participants", []),
            "summary": summary,
            "what_happened": event.get("what_happened", summary[:160] if isinstance(summary, str) else ""),
            "ending": event.get("ending", ""),
            "clues": event.get("clues", []),
            "attribute_changes": event.get("attribute_changes", {}),
            "tag_changes": event.get("tag_changes", {}),
            "npc_relationship_changes": event.get("npc_relationship_changes", {}),
            "source_file": event.get("source_file", ""),
            "raw_import_signature": event.get("raw_import_signature", ""),
        }
        append_jsonl(self.root / "events" / "events.jsonl", item)
        for char_id in item["participants"]:
            self.append_character_history(char_id, {"action": "event_recorded", "event_id": event_id, "event_name": item["name"]})
        return event_id

    def list_events(self) -> list[dict[str, Any]]:
        return read_jsonl(self.root / "events" / "events.jsonl")

    def find_duplicate_event(self, source_file: str, signature: str) -> str | None:
        for item in self.list_events():
            if item.get("source_file") == source_file and item.get("raw_import_signature") == signature:
                return str(item.get("id"))
        return None

    def import_events_from_docx(self, docx_path: Path, participants: list[str] | None = None, source_label: str = "") -> list[dict[str, Any]]:
        imported = import_events_docx(docx_path, participants)
        results: list[dict[str, Any]] = []
        source_file = source_label or str(docx_path)
        for event in imported.get("events", []):
            signature = text_signature(str(event.get("summary", "")))
            existing = self.find_duplicate_event(source_file, signature)
            if existing:
                results.append({"status": "skipped", "id": existing, "name": event.get("name"), "reason": "重复事件"})
                continue
            event["source_file"] = source_file
            event["raw_import_signature"] = signature
            event_id = self.add_event(event)
            results.append({"status": "imported", "id": event_id, "name": event.get("name")})
        return results

    def normalize_world(self) -> dict[str, Any]:
        world_path = self.root / "world" / "world_state.json"
        world = read_json(world_path, {"created_at": now_text(), "updated_at": now_text(), "entries": [], "history": [], "raw_imports": []})
        world.setdefault("created_at", now_text())
        world.setdefault("updated_at", now_text())
        world.setdefault("entries", [])
        world.setdefault("history", [])
        world.setdefault("raw_imports", [])
        return world

    def next_world_id(self, world: dict[str, Any]) -> str:
        numbers = [int(str(item.get("id", "0"))) for item in world.get("entries", []) if str(item.get("id", "")).isdigit()]
        return f"{(max(numbers) if numbers else 0) + 1:04d}"

    def save_world(self, world: dict[str, Any]) -> None:
        world["updated_at"] = now_text()
        write_json(self.root / "world" / "world_state.json", world)

    def find_duplicate_world_entry(self, world: dict[str, Any], source_file: str, signature: str) -> str | None:
        for item in world.get("entries", []):
            if item.get("source_file") == source_file and item.get("raw_import_signature") == signature:
                return str(item.get("id"))
        return None

    def add_world_entry(self, title: str, content: str, category: str = "", source_file: str = "", signature: str = "") -> str:
        self.ensure()
        world = self.normalize_world()
        entry_id = self.next_world_id(world)
        entry = {
            "id": entry_id,
            "title": title,
            "category": category,
            "content": content,
            "created_at": now_text(),
            "updated_at": now_text(),
            "deleted": False,
            "source_file": source_file,
            "raw_import_signature": signature,
        }
        world["entries"].append(entry)
        world["history"].append({"time": now_text(), "action": "add_world_entry", "id": entry_id, "title": title})
        self.save_world(world)
        return entry_id

    def update_world_entry(self, entry_id: str, title: str, content: str, category: str = "", note: str = "") -> None:
        world = self.normalize_world()
        for item in world.get("entries", []):
            if str(item.get("id")) == entry_id:
                old = {"title": item.get("title", ""), "category": item.get("category", ""), "content": item.get("content", "")}
                item.update({"title": title, "category": category, "content": content, "updated_at": now_text()})
                world["history"].append({"time": now_text(), "action": "update_world_entry", "id": entry_id, "note": note, "old": old})
                self.save_world(world)
                return
        raise ValueError(f"未找到世界条目：{entry_id}")

    def mark_world_entry_deleted(self, entry_id: str, reason: str = "") -> None:
        world = self.normalize_world()
        for item in world.get("entries", []):
            if str(item.get("id")) == entry_id:
                item["deleted"] = True
                item["deleted_at"] = now_text()
                item["delete_reason"] = reason
                world["history"].append({"time": now_text(), "action": "delete_world_entry", "id": entry_id, "reason": reason})
                self.save_world(world)
                return
        raise ValueError(f"未找到世界条目：{entry_id}")

    def list_world_entries(self, include_deleted: bool = False) -> list[dict[str, Any]]:
        entries = list(self.normalize_world().get("entries", []))
        if include_deleted:
            return entries
        return [item for item in entries if not item.get("deleted")]

    def load_world_entry(self, entry_id: str) -> dict[str, Any]:
        for item in self.normalize_world().get("entries", []):
            if str(item.get("id")) == entry_id:
                return item
        return {}

    def world_history(self) -> list[dict[str, Any]]:
        return list(self.normalize_world().get("history", []))

    def import_world_docx(self, docx_path: Path) -> list[dict[str, Any]]:
        imported = read_world_docx(docx_path)
        world = self.normalize_world()
        results: list[dict[str, Any]] = []
        for entry in imported.get("world_entries", []):
            title = str(entry.get("title") or docx_path.stem)
            content = str(entry.get("content") or "")
            category = str(entry.get("category") or "")
            signature = text_signature(str(entry.get("raw_text", "")))
            existing = self.find_duplicate_world_entry(world, str(docx_path), signature)
            if existing:
                results.append({"status": "skipped", "id": existing, "title": title, "reason": "重复世界条目"})
                continue
            entry_id = self.next_world_id(world)
            world["entries"].append(
                {
                    "id": entry_id,
                    "title": title,
                    "category": category,
                    "content": content,
                    "created_at": now_text(),
                    "updated_at": now_text(),
                    "deleted": False,
                    "source_file": str(docx_path),
                    "source_name": docx_path.name,
                    "raw_import_signature": signature,
                }
            )
            world["history"].append({"time": now_text(), "action": "import_world_docx", "id": entry_id, "title": title, "source_file": str(docx_path)})
            results.append({"status": "imported", "id": entry_id, "title": title})
        if any(item.get("status") == "imported" for item in results):
            world.setdefault("raw_imports", []).append(
                {
                    "time": now_text(),
                    "source_file": str(docx_path),
                    "source_name": docx_path.name,
                    "raw_import_signature": text_signature(str(imported.get("raw_text", ""))),
                }
            )
            self.save_world(world)
        return results

    def load_world(self) -> dict[str, Any]:
        return self.normalize_world()
