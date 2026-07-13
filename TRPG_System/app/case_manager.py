"""V15 Case Management layer.

Cases are authoring/runtime preparation objects. They can seed existing
Scenario/Event/Session runtime modules, but they do not replace those modules
or bypass Participant permissions.
"""

from __future__ import annotations

from pathlib import Path
import re
import shutil
from typing import Any

from .event_engine import EventEngine
from .permissions import AccessContext, DM_HIDDEN, PLAYER, PUBLIC, can_view, normalize_viewers, normalize_visibility
from .scenarios import ScenarioManager
from .session_runtime import SessionRuntime
from .storage import now_text, read_json, transactional_json, write_json


VALID_SOURCES = {"imported_package", "live_human_dm", "live_ai_dm", "mixed", "future_frontend"}
VALID_STATUSES = {"draft", "running", "archived"}
VALID_VISIBILITIES = {PUBLIC, PLAYER, DM_HIDDEN}


def _clean_id(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+", "_", value.strip())
    return cleaned.strip("_")


class CaseManager:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.cases_dir = root / "cases"
        self.index_path = self.cases_dir / "cases_index.json"
        self.runtime_dir = self.cases_dir / "case_runtime"
        self.package_dir = self.cases_dir / "case_packages"
        self.scenarios = ScenarioManager(root)
        self.events = EventEngine(root)
        self.sessions = SessionRuntime(root)

    def ensure(self) -> None:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.package_dir.mkdir(parents=True, exist_ok=True)
        if not self.index_path.exists():
            write_json(
                self.index_path,
                {
                    "schema_version": "rpg_cases_v15_index",
                    "cases": [],
                    "created_at": now_text(),
                    "updated_at": now_text(),
                },
            )

    @transactional_json("index_path")
    def create_case(
        self,
        title: str,
        source: str = "live_human_dm",
        created_by: str = "",
        public_intro: str = "",
        owner_user_id: str = "",
        owner_participant_id: str = "",
    ) -> dict[str, Any]:
        self.ensure()
        data = self._normalize_case(
            {
                "title": title,
                "source": source,
                "created_by": created_by,
                "public_intro": public_intro,
                "owner_user_id": owner_user_id,
                "owner_participant_id": owner_participant_id,
            }
        )
        self._save_case(data)
        return data

    @transactional_json("index_path")
    def create_generated_case(
        self,
        case_package: dict[str, Any],
        created_by: str,
        owner_user_id: str,
        owner_participant_id: str,
    ) -> dict[str, Any]:
        """Atomically persist a validated, server-owned AI-generated Case."""
        self.ensure()
        data = self._normalize_case({
            **case_package,
            "source": "live_ai_dm",
            "status": "draft",
            "created_by": created_by,
            "owner_user_id": owner_user_id,
            "owner_participant_id": owner_participant_id,
        })
        validation = self.validate_case(data)
        if not validation.get("valid"):
            raise ValueError("; ".join(validation.get("errors", [])))
        self._save_case(validation["case"])
        return validation["case"]

    def load_case(self, case_id: str, role: str | AccessContext = DM_HIDDEN) -> dict[str, Any]:
        data = self._read_case(case_id)
        return self._visible_case(data, role)

    def validate_case(self, data: dict[str, Any]) -> dict[str, Any]:
        errors: list[str] = []
        try:
            normalized = self._normalize_case(data, preserve_id=True)
        except ValueError as exc:
            return {"valid": False, "errors": [str(exc)]}
        if not normalized.get("title"):
            errors.append("title is required")
        if normalized.get("source") not in VALID_SOURCES:
            errors.append(f"source must be one of: {', '.join(sorted(VALID_SOURCES))}")
        if normalized.get("status") not in VALID_STATUSES:
            errors.append(f"status must be one of: {', '.join(sorted(VALID_STATUSES))}")
        for collection_name in ("locations", "npcs", "events", "initial_clues"):
            for index, item in enumerate(normalized.get(collection_name, [])):
                visibility = str(item.get("visibility", PUBLIC))
                if visibility not in VALID_VISIBILITIES:
                    errors.append(f"{collection_name}[{index}].visibility is invalid: {visibility}")
        for index, item in enumerate(normalized.get("ai_proposals", [])):
            visibility = str(item.get("visibility", DM_HIDDEN))
            if visibility not in VALID_VISIBILITIES:
                errors.append(f"ai_proposals[{index}].visibility is invalid: {visibility}")
            if str(item.get("proposal_type", "")) != "case_update":
                errors.append(f"ai_proposals[{index}].proposal_type must be case_update")
        return {"valid": not errors, "errors": errors, "case": normalized}

    @transactional_json("index_path")
    def import_case_package(self, file_path: Path, created_by: str = "case-import") -> dict[str, Any]:
        self.ensure()
        package_path = Path(file_path)
        data = read_json(package_path, {})
        data["source"] = data.get("source") or "imported_package"
        data["created_by"] = data.get("created_by") or created_by
        validation = self.validate_case(data)
        if not validation.get("valid"):
            raise ValueError("; ".join(validation.get("errors", [])))
        case_data = validation["case"]
        if any(item.get("case_id") == case_data["case_id"] for item in self._index().get("cases", [])):
            case_data["case_id"] = self._next_case_id()
        case_data["imported_from"] = str(package_path)
        case_data["updated_at"] = now_text()
        self._save_case(case_data)
        target = self.package_dir / package_path.name
        if package_path.resolve() != target.resolve():
            shutil.copyfile(package_path, target)
        return case_data

    @transactional_json("index_path")
    def update_case(self, case_id: str, updates: dict[str, Any], actor: str = "") -> dict[str, Any]:
        data = self._read_case(case_id)
        allowed = {
            "title",
            "source",
            "status",
            "public_intro",
            "dm_hidden",
            "locations",
            "npcs",
            "events",
            "initial_clues",
            "linked_world_entries",
        }
        for key, value in updates.items():
            if key in allowed:
                data[key] = value
        if actor:
            data["updated_by"] = actor
        data["updated_at"] = now_text()
        validation = self.validate_case(data)
        if not validation.get("valid"):
            raise ValueError("; ".join(validation.get("errors", [])))
        self._save_case(validation["case"])
        return validation["case"]

    @transactional_json("index_path")
    def archive_case(self, case_id: str, actor: str = "") -> dict[str, Any]:
        data = self._read_case(case_id)
        data["status"] = "archived"
        data["archived_at"] = now_text()
        if actor:
            data["updated_by"] = actor
        data["updated_at"] = now_text()
        self._save_case(data)
        return data

    def start_case_session(
        self,
        case_id: str,
        title: str = "",
        participants: list[str] | None = None,
        actor: str = "CaseManager",
    ) -> dict[str, Any]:
        data = self._read_case(case_id)
        locations = list(data.get("locations", []))
        current_location = str(locations[0].get("name", "")) if locations else ""
        scene_state = {
            "case_id": data.get("case_id", ""),
            "public_intro": data.get("public_intro", ""),
            "locations": [
                {
                    "name": item.get("name", ""),
                    "public_description": item.get("public_description", ""),
                    "visibility": item.get("visibility", PUBLIC),
                }
                for item in locations
                if item.get("visibility", PUBLIC) == PUBLIC
            ],
            "initial_clues": [
                dict(item) for item in data.get("initial_clues", []) if item.get("visibility", PUBLIC) == PUBLIC
            ],
        }
        scenario = self.scenarios.set_current(
            case_id,
            title or data.get("title", ""),
            current_location=current_location,
            current_objective=data.get("public_intro", ""),
            scene_state=scene_state,
            visibility=PUBLIC,
            actor=actor,
            note="Started from V15 CaseManager",
        )
        defined_events = self.sync_events(case_id)
        session = self.sessions.create_session(title or data.get("title", ""), case_id, participants or [])
        session = self.sessions.start_session(session["session_id"])
        data["status"] = "running"
        data["linked_session_id"] = session["session_id"]
        data["updated_at"] = now_text()
        self._save_case(data)
        return {"case": data, "scenario": scenario, "events": defined_events, "session": session}

    def sync_events(self, case_id: str) -> list[dict[str, Any]]:
        data = self._read_case(case_id)
        defined_events: list[dict[str, Any]] = []
        for index, event in enumerate(data.get("events", []), start=1):
            event_id = str(event.get("event_id") or event.get("id") or f"{case_id}_event_{index:02d}")
            try:
                defined_events.append(self.events.get_definition(event_id))
            except ValueError:
                defined_events.append(
                    self.events.define_event(
                        name=str(event.get("name", event_id)),
                        scenario_id=case_id,
                        description=str(event.get("description", "")),
                        trigger_conditions=list(event.get("trigger_conditions", [])),
                        event_id=event_id,
                        visibility=str(event.get("visibility", PUBLIC)),
                        viewers=list(event.get("viewers", [])),
                    )
                )
        return defined_events

    def list_cases(self) -> list[dict[str, Any]]:
        self.ensure()
        return [dict(item) for item in self._index().get("cases", [])]

    def add_location(
        self,
        case_id: str,
        name: str,
        public_description: str,
        hidden_note: str = "",
        visibility: str = PUBLIC,
    ) -> dict[str, Any]:
        data = self._read_case(case_id)
        data.setdefault("locations", []).append(
            {
                "location_id": _clean_id(name) or f"location_{len(data.get('locations', [])) + 1:04d}",
                "name": name,
                "public_description": public_description,
                "hidden_note": hidden_note,
                "visibility": visibility,
            }
        )
        data["updated_at"] = now_text()
        self._save_case(data)
        return data

    def add_event(self, case_id: str, name: str, visibility: str = PUBLIC, description: str = "",
                  viewers: list[str] | None = None, actor: str = "") -> dict[str, Any]:
        data = self._read_case(case_id)
        visibility = normalize_visibility(visibility)
        viewers = normalize_viewers(viewers) if visibility == PLAYER else []
        if visibility == PLAYER and not viewers:
            raise ValueError("player-visible event requires at least one viewer")
        event_id = f"{case_id}_event_{len(data.get('events', [])) + 1:02d}"
        data.setdefault("events", []).append(
            {
                "event_id": event_id,
                "name": name,
                "description": description,
                "visibility": visibility,
                "viewers": viewers,
                "trigger_conditions": [],
            }
        )
        data["updated_at"] = now_text()
        self._save_case(data)
        if data.get("linked_session_id"):
            try:
                session = self.sessions.load_session(str(data.get("linked_session_id")))
                if session.get("status") in {"running", "paused"}:
                    self.events.define_event(name, case_id, description, event_id=event_id,
                        visibility=visibility, viewers=viewers)
                    self.sessions.sessions.record(str(data.get("linked_session_id")), "case_event_added",
                        {"case_id": case_id, "event_id": event_id, "visibility": visibility, "viewers": viewers},
                        visibility=DM_HIDDEN, actor=actor)
            except ValueError:
                pass
        return data

    def update_event(self, case_id: str, event_id: str, description: str, visibility: str,
                     viewers: list[str] | None = None, actor: str = "") -> dict[str, Any]:
        data = self._read_case(case_id)
        event = next((item for item in data.get("events", []) if str(item.get("event_id", item.get("id", ""))) == str(event_id)), None)
        if event is None:
            raise ValueError(f"case event not found: {event_id}")
        visibility = normalize_visibility(visibility)
        viewers = normalize_viewers(viewers) if visibility == PLAYER else []
        if visibility == PLAYER and not viewers:
            raise ValueError("player-visible event requires at least one viewer")
        event.update({"description": str(description), "visibility": visibility, "viewers": viewers})
        data["updated_at"] = now_text()
        self._save_case(data)
        try:
            self.events.update_definition(event_id, str(description), visibility, viewers,
                name=str(event.get("name", "")), actor=actor)
        except ValueError:
            pass
        session_id = str(data.get("linked_session_id", ""))
        if session_id:
            try:
                self.sessions.sessions.record(session_id, "case_event_permissions_updated",
                    {"case_id": case_id, "event_id": event_id, "visibility": visibility, "viewers": viewers},
                    visibility=DM_HIDDEN, actor=actor)
            except ValueError:
                pass
        return data

    def add_hidden(self, case_id: str, text: str, created_by: str = "") -> dict[str, Any]:
        data = self._read_case(case_id)
        data.setdefault("dm_hidden", []).append({"text": text, "created_by": created_by, "created_at": now_text()})
        data["updated_at"] = now_text()
        self._save_case(data)
        return data

    def add_clue(self, case_id: str, text: str, visibility: str = PUBLIC) -> dict[str, Any]:
        data = self._read_case(case_id)
        data.setdefault("initial_clues", []).append(
            {
                "clue_id": f"clue_{len(data.get('initial_clues', [])) + 1:04d}",
                "text": text,
                "visibility": visibility,
            }
        )
        data["updated_at"] = now_text()
        self._save_case(data)
        return data

    def save_ai_proposal(self, proposal: dict[str, Any], created_by: str = "ai_dm") -> dict[str, Any]:
        if str(proposal.get("proposal_type", "")) != "case_update":
            raise ValueError("proposal_type must be case_update")
        case_id = str(proposal.get("case_id", ""))
        data = self._read_case(case_id)
        item = {
            "proposal_id": f"proposal_{len(data.get('ai_proposals', [])) + 1:04d}",
            "proposal_type": "case_update",
            "case_id": case_id,
            "suggested_change": str(proposal.get("suggested_change", "")),
            "visibility": str(proposal.get("visibility", DM_HIDDEN) or DM_HIDDEN),
            "created_by": created_by,
            "created_at": now_text(),
            "status": "pending_dm_approval",
        }
        if item["visibility"] not in VALID_VISIBILITIES:
            raise ValueError(f"visibility must be one of: {', '.join(sorted(VALID_VISIBILITIES))}")
        data.setdefault("ai_proposals", []).append(item)
        data["updated_at"] = now_text()
        self._save_case(data)
        return item

    def _normalize_case(self, data: dict[str, Any], preserve_id: bool = False) -> dict[str, Any]:
        self.ensure()
        source = str(data.get("source", "live_human_dm") or "live_human_dm")
        if source not in VALID_SOURCES:
            raise ValueError(f"invalid source: {source}")
        status = str(data.get("status", "draft") or "draft")
        if status not in VALID_STATUSES:
            raise ValueError(f"invalid status: {status}")
        case_id = str(data.get("case_id", "")).strip()
        if not case_id and not preserve_id:
            case_id = self._next_case_id()
        if not case_id:
            case_id = _clean_id(str(data.get("title", ""))) or self._next_case_id()
        now = now_text()
        normalized = {
            "schema_version": "rpg_case_v15",
            "case_id": case_id,
            "title": str(data.get("title", "")).strip(),
            "source": source,
            "status": status,
            "public_intro": str(data.get("public_intro", "")),
            "dm_hidden": self._normalize_hidden(data.get("dm_hidden", [])),
            "locations": self._normalize_visibility_items(data.get("locations", [])),
            "npcs": self._normalize_visibility_items(data.get("npcs", [])),
            "events": self._normalize_visibility_items(data.get("events", [])),
            "initial_clues": self._normalize_visibility_items(data.get("initial_clues", [])),
            "linked_world_entries": list(data.get("linked_world_entries", [])),
            "ai_proposals": list(data.get("ai_proposals", [])),
            "created_by": str(data.get("created_by", "")),
            "owner_user_id": str(data.get("owner_user_id", "")),
            "owner_participant_id": str(data.get("owner_participant_id", "")),
            "legacy_unowned": bool(data.get("legacy_unowned", False)),
            "created_at": str(data.get("created_at", now)),
            "updated_at": str(data.get("updated_at", now)),
        }
        for key in ("imported_from", "linked_session_id", "archived_at", "updated_by", "copied_from_case_id"):
            if key in data:
                normalized[key] = data[key]
        return normalized

    def _normalize_hidden(self, value: Any) -> list[dict[str, Any]]:
        if isinstance(value, str):
            return [{"text": value, "created_at": now_text()}] if value else []
        result: list[dict[str, Any]] = []
        for item in value or []:
            if isinstance(item, str):
                result.append({"text": item, "created_at": now_text()})
            else:
                result.append(dict(item))
        return result

    def _normalize_visibility_items(self, value: Any) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for item in value or []:
            if not isinstance(item, dict):
                continue
            copied = dict(item)
            copied["visibility"] = normalize_visibility(str(copied.get("visibility", PUBLIC) or PUBLIC))
            copied["viewers"] = normalize_viewers(copied.get("viewers", [])) if copied["visibility"] == PLAYER else []
            result.append(copied)
        return result

    def _visible_case(self, data: dict[str, Any], role: str | AccessContext) -> dict[str, Any]:
        access = role if isinstance(role, AccessContext) else AccessContext(role=role if role in VALID_VISIBILITIES else PUBLIC)
        if access.is_dm:
            return dict(data)
        visible = {
            "schema_version": data.get("schema_version", "rpg_case_v15"),
            "case_id": data.get("case_id", ""),
            "title": data.get("title", ""),
            "source": data.get("source", ""),
            "status": data.get("status", ""),
            "public_intro": data.get("public_intro", ""),
            "locations": [
                {key: value for key, value in item.items() if key != "hidden_note"}
                for item in data.get("locations", [])
                if can_view(item.get("visibility", PUBLIC), item.get("viewers", []), access)
            ],
            "npcs": [dict(item) for item in data.get("npcs", []) if can_view(item.get("visibility", PUBLIC), item.get("viewers", []), access)],
            "events": [dict(item) for item in data.get("events", []) if can_view(item.get("visibility", PUBLIC), item.get("viewers", []), access)],
            "initial_clues": [dict(item) for item in data.get("initial_clues", []) if can_view(item.get("visibility", PUBLIC), item.get("viewers", []), access)],
            "linked_world_entries": list(data.get("linked_world_entries", [])),
            "created_by": data.get("created_by", ""),
            "owner_user_id": data.get("owner_user_id", ""),
            "owner_participant_id": data.get("owner_participant_id", ""),
            "legacy_unowned": bool(data.get("legacy_unowned", False)),
            "updated_at": data.get("updated_at", ""),
        }
        return visible

    def _read_case(self, case_id: str) -> dict[str, Any]:
        self.ensure()
        path = self.runtime_dir / f"{case_id}.json"
        if not path.exists():
            raise ValueError(f"case not found: {case_id}")
        return self._normalize_case(read_json(path, {}), preserve_id=True)

    def _save_case(self, data: dict[str, Any]) -> None:
        self.ensure()
        write_json(self.runtime_dir / f"{data['case_id']}.json", data)
        index = self._index()
        summary = {
            "case_id": data.get("case_id", ""),
            "title": data.get("title", ""),
            "source": data.get("source", ""),
            "status": data.get("status", ""),
            "created_by": data.get("created_by", ""),
            "owner_user_id": data.get("owner_user_id", ""),
            "owner_participant_id": data.get("owner_participant_id", ""),
            "updated_at": data.get("updated_at", ""),
        }
        replaced = False
        for pos, item in enumerate(index.get("cases", [])):
            if item.get("case_id") == summary["case_id"]:
                index["cases"][pos] = summary
                replaced = True
                break
        if not replaced:
            index.setdefault("cases", []).append(summary)
        index["updated_at"] = now_text()
        write_json(self.index_path, index)

    def _index(self) -> dict[str, Any]:
        self.ensure()
        data = read_json(self.index_path, {"schema_version": "rpg_cases_v15_index", "cases": []})
        data.setdefault("schema_version", "rpg_cases_v15_index")
        data.setdefault("cases", [])
        return data

    def _next_case_id(self) -> str:
        index = self._index()
        numbers = []
        for item in index.get("cases", []):
            value = str(item.get("case_id", ""))
            if value.startswith("case_") and value[5:].isdigit():
                numbers.append(int(value[5:]))
        return f"case_{(max(numbers) if numbers else 0) + 1:04d}"
