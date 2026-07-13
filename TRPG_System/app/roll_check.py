"""Roll and check orchestration for V17.

This layer combines the existing random module with the V4 RulesEngine. It
does not implement random generation or change rule formulas.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from TRPG_System.random import random_core
from TRPG_System.rules.engine import RulesEngine

from .permissions import DM_HIDDEN, PLAYER, PUBLIC, normalize_visibility
from .repository import TRPGRepository
from .session_runtime import SessionRuntime
from .statuses import StatusDatabase
from .storage import append_jsonl, now_text, read_jsonl


STAT_ALIASES = {
    "力量": "STR",
    "敏捷": "DEX",
    "观察": "OBS",
    "灵感": "IDEA",
    "意志": "WILL",
    "社交": "SOC",
    "天赋": "TALENT",
    "幸运": "LUCK",
    "luck": "LUCK",
}


class RollCheckService:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.rules = RulesEngine(root / "rules")
        self.repo = TRPGRepository(root)
        self.runtime = SessionRuntime(root)
        self.statuses = StatusDatabase(root / "status" / "Buff_Debuff.json")
        self.records_path = root / "random" / "roll_records.jsonl"

    def roll_d100(self, purpose: str = "", actor: str = "", session_id: str = "", visibility: str = DM_HIDDEN) -> dict[str, Any]:
        random_result = random_core.roll_d100()
        record = {
            "schema_version": "rpg_roll_record_v17",
            "record_type": "d100",
            "time": str(random_result.get("time", now_text())),
            "random_type": str(random_result.get("type", "D100")),
            "result": int(random_result.get("result", 0)),
            "purpose": str(purpose),
            "session_id": str(session_id),
            "actor": str(actor),
            "visibility": normalize_visibility(visibility),
            "random_source": "TRPG_System.random.random_core.roll_d100",
        }
        self._record_random(record)
        if session_id:
            self._record_session(session_id, "roll_d100", record, record["visibility"], actor)
        return record

    def generate_session_luck(self, session_id: str, actor: str = "") -> dict[str, Any]:
        existing = self._session_luck(session_id)
        if existing:
            return existing
        random_result = random_core.session_luck()
        record = {
            "schema_version": "rpg_roll_record_v17",
            "record_type": "session_luck",
            "time": str(random_result.get("time", now_text())),
            "random_type": str(random_result.get("type", "session_luck")),
            "result": int(random_result.get("result", 0)),
            "purpose": "session_luck",
            "session_id": str(session_id),
            "actor": str(actor),
            "visibility": DM_HIDDEN,
            "random_source": "TRPG_System.random.random_core.session_luck",
        }
        self._record_random(record)
        self._record_session(session_id, "session_luck_generated", {**record, "player_visible": False}, DM_HIDDEN, actor)
        return record

    def calculate_threshold(self, actor_id: str, stat: str, situational_modifier: int = 0) -> dict[str, Any]:
        stat_code = self._normalize_stat(stat)
        if stat_code == "LUCK":
            raise ValueError("luck threshold comes from session luck, not character stats")
        character = self.repo.load_character(actor_id)
        if not character:
            raise ValueError(f"character not found: {actor_id}")
        stats = character.get("current", {}).get("stats", {})
        attribute_value = int(stats.get(stat_code, 0) or 0)
        return self.rules.calculate_d100_threshold(stat_code, attribute_value, int(situational_modifier))

    def classify_roll(self, roll: int, threshold: int) -> dict[str, Any]:
        return self.rules.classify_d100_roll(int(roll), int(threshold))

    def perform_check(
        self,
        session_id: str,
        actor_id: str,
        stat: str,
        situational_modifier: int = 0,
        purpose: str = "",
        visibility: str = PLAYER,
        dm_participant_id: str = "",
        queue_id: str = "",
        viewers: list[str] | None = None,
        location_snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        visible_actor_ids = sorted({str(item) for item in (viewers or [actor_id]) if str(item)})
        snapshot = dict(location_snapshot or {})
        stat_code = self._normalize_stat(stat)
        if stat_code == "LUCK":
            return self.luck_check(session_id, actor_id, purpose, dm_participant_id, visibility, queue_id,
                visible_actor_ids, snapshot)
        threshold = self.calculate_threshold(actor_id, stat_code, situational_modifier)
        roll = self.roll_d100(purpose or f"{actor_id}:{stat_code}", dm_participant_id, session_id, visibility)
        classification = self.classify_roll(int(roll["result"]), int(threshold["final_threshold"]))
        result = {
            "schema_version": "rpg_check_result_v17",
            "check_type": "attribute",
            "session_id": session_id,
            "actor_id": actor_id,
            "stat": stat_code,
            "purpose": purpose,
            "situational_modifier": int(situational_modifier),
            "threshold": threshold,
            "roll": roll,
            "classification": classification,
            "visibility": normalize_visibility(visibility),
            "queue_id": queue_id,
            "check_id": f"{session_id}:{queue_id}:check" if queue_id else "",
            "random_source": roll["random_source"],
            "viewers": visible_actor_ids,
            "location_snapshot": snapshot,
        }
        self._record_random({**result, "record_type": "check_result", "time": now_text()})
        self._record_session(session_id, "check_result", result, result["visibility"], dm_participant_id, visible_actor_ids)
        self._record_dm_log(session_id, dm_participant_id, "perform_check", result["visibility"], result)
        return result

    def luck_check(
        self,
        session_id: str,
        actor_id: str = "",
        purpose: str = "",
        dm_participant_id: str = "",
        visibility: str = PLAYER,
        queue_id: str = "",
        viewers: list[str] | None = None,
        location_snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        visible_actor_ids = sorted({str(item) for item in (viewers or [actor_id]) if str(item)})
        snapshot = dict(location_snapshot or {})
        luck = self.generate_session_luck(session_id, dm_participant_id)
        roll = self.roll_d100(purpose or "luck_check", dm_participant_id, session_id, DM_HIDDEN)
        classification = self.classify_roll(int(roll["result"]), int(luck["result"]))
        private_result = {
            "schema_version": "rpg_check_result_v17",
            "check_type": "luck",
            "session_id": session_id,
            "actor_id": actor_id,
            "stat": "LUCK",
            "purpose": purpose,
            "luck": luck,
            "roll": roll,
            "classification": classification,
            "visibility": DM_HIDDEN,
            "queue_id": queue_id,
            "random_source": roll["random_source"],
            "viewers": visible_actor_ids,
            "location_snapshot": snapshot,
        }
        player_result = {
            "schema_version": "rpg_check_result_v17",
            "check_type": "luck",
            "session_id": session_id,
            "actor_id": actor_id,
            "stat": "LUCK",
            "purpose": purpose,
            "classification": {
                key: classification[key]
                for key in ("success", "critical_success", "critical_failure", "outcome")
            },
            "visibility": normalize_visibility(visibility),
            "queue_id": queue_id,
            "hidden_note": "Luck threshold and raw luck value are DM-hidden.",
            "viewers": visible_actor_ids,
            "location_snapshot": snapshot,
        }
        self._record_random({**private_result, "record_type": "luck_check_result", "time": now_text()})
        self._record_session(session_id, "luck_check_result", private_result, DM_HIDDEN, dm_participant_id)
        self._record_session(session_id, "luck_check_summary", player_result, normalize_visibility(visibility), dm_participant_id, visible_actor_ids)
        self._record_dm_log(session_id, dm_participant_id, "luck_check", DM_HIDDEN, private_result)
        return private_result

    def request_check(self, session_id: str, target_participant_id: str, actor_id: str, stat: str, purpose: str, visibility: str, dm_participant_id: str) -> dict[str, Any]:
        payload = {
            "schema_version": "rpg_check_request_v17",
            "status": "requested_by_dm",
            "session_id": session_id,
            "target_participant_id": target_participant_id,
            "actor_id": actor_id,
            "stat": self._normalize_stat(stat),
            "purpose": purpose,
            "visibility": normalize_visibility(visibility),
        }
        self._record_session(session_id, "dm_check_request", payload, payload["visibility"], dm_participant_id, [actor_id])
        self._record_dm_log(session_id, dm_participant_id, "request_check", payload["visibility"], payload)
        return payload

    def pending_checks(self, session_id: str) -> list[dict[str, Any]]:
        state = self.runtime._get_state(session_id)
        rows: list[dict[str, Any]] = []
        for item in state.get("action_queue", []):
            request = dict(item.get("action_request", {}))
            check = dict(request.get("requested_check", {}) or request.get("check", {}))
            if item.get("status") in {"queued", "awaiting_dm_review"} and (check.get("requested") or check.get("stat") or check.get("difficulty") is not None):
                rows.append({
                    "queue_id": item.get("queue_id", ""),
                    "status": item.get("status", ""),
                    "participant_id": item.get("participant_id", ""),
                    "actor_id": request.get("actor_id", ""),
                    "intent": request.get("intent", ""),
                    "requested_check": check,
                    "created_at": item.get("created_at", ""),
                })
        return rows

    def recent(self, session_id: str = "", include_hidden: bool = True, limit: int = 20,
               viewer_actor_ids: list[str] | None = None) -> list[dict[str, Any]]:
        rows = read_jsonl(self.records_path)
        if session_id:
            rows = [item for item in rows if str(item.get("session_id", "")) == str(session_id)]
        if not include_hidden:
            rows = [self._public_roll_view(item) for item in rows if item.get("visibility") != DM_HIDDEN]
            if viewer_actor_ids is not None:
                controlled = {str(item) for item in viewer_actor_ids if str(item)}
                rows = [item for item in rows if self._visible_to_player(item, controlled)]
        embedded_rolls = {
            (
                str(item.get("roll", {}).get("time", "")),
                str(item.get("roll", {}).get("result", "")),
                str(item.get("roll", {}).get("purpose", "")),
                str(item.get("roll", {}).get("actor", "")),
            )
            for item in rows
            if item.get("record_type") in {"check_result", "luck_check_result"} and isinstance(item.get("roll"), dict)
        }
        canonical = []
        for item in rows:
            raw_key = (str(item.get("time", "")), str(item.get("result", "")), str(item.get("purpose", "")), str(item.get("actor", "")))
            if item.get("record_type") == "d100" and raw_key in embedded_rolls:
                continue
            canonical.append(item)
        return canonical[-int(limit):]

    @staticmethod
    def _visible_to_player(item: dict[str, Any], controlled: set[str]) -> bool:
        if item.get("visibility") == PUBLIC:
            return True
        viewers = {str(value) for value in item.get("viewers", []) if str(value)}
        if viewers:
            return bool(viewers & controlled)
        actor_id = str(item.get("actor_id", ""))
        return bool(actor_id and actor_id in controlled)

    def random_status(self, status_type: str, session_id: str, actor: str = "", visibility: str = DM_HIDDEN) -> dict[str, Any]:
        item = self.statuses.random_by_type(status_type)
        record = {
            "schema_version": "rpg_roll_record_v17",
            "record_type": f"random_{status_type.lower()}",
            "time": now_text(),
            "status": item,
            "session_id": session_id,
            "actor": actor,
            "visibility": normalize_visibility(visibility),
            "random_source": "StatusDatabase.random_by_type",
        }
        self._record_random(record)
        self._record_session(session_id, record["record_type"], record, record["visibility"], actor)
        return record

    def _normalize_stat(self, stat: str) -> str:
        raw = str(stat or "").strip()
        mapped = STAT_ALIASES.get(raw, STAT_ALIASES.get(raw.lower(), raw.upper()))
        if mapped == "LUCK":
            return mapped
        return str(self.rules.normalize_attribute(mapped)["code"])

    def _session_luck(self, session_id: str) -> dict[str, Any]:
        for item in reversed(read_jsonl(self.records_path)):
            if item.get("record_type") == "session_luck" and str(item.get("session_id", "")) == str(session_id):
                return dict(item)
        return {}

    def _record_random(self, record: dict[str, Any]) -> None:
        append_jsonl(self.records_path, record)

    def _record_session(self, session_id: str, entry_type: str, payload: dict[str, Any], visibility: str, actor: str, viewers: list[str] | None = None) -> None:
        self.runtime.sessions.record(session_id, entry_type, payload, visibility=visibility, viewers=viewers or [], actor=actor)

    def _record_dm_log(self, session_id: str, participant_id: str, action_type: str, visibility: str, result: dict[str, Any]) -> None:
        append_jsonl(
            self.root / "sessions" / "dm_runtime_log.jsonl",
            {
                "time": now_text(),
                "session_id": session_id,
                "participant_id": participant_id,
                "controller_type": "roll_check_service",
                "dm_action_type": action_type,
                "scope": {
                    "actor_id": result.get("actor_id", ""),
                    "stat": result.get("stat", ""),
                    "queue_id": result.get("queue_id", ""),
                },
                "visibility": normalize_visibility(visibility),
                "public": normalize_visibility(visibility) == PUBLIC,
                "result_operation": action_type,
            },
        )

    def _public_roll_view(self, item: dict[str, Any]) -> dict[str, Any]:
        copied = dict(item)
        if copied.get("check_type") == "luck" or copied.get("record_type") in {"session_luck", "luck_check_result"}:
            copied.pop("luck", None)
            if isinstance(copied.get("roll"), dict):
                copied["roll"] = {"hidden": True}
            copied.pop("result", None)
        return copied
