"""Append-only session recording for RPG Core V2."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .permissions import PUBLIC, normalize_viewers, normalize_visibility
from .storage import append_jsonl, now_text, read_json, read_jsonl, write_json


class SessionRecorder:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.sessions_dir = root / "sessions"
        self.index_path = self.sessions_dir / "index.json"

    def ensure(self) -> None:
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        if not self.index_path.exists():
            write_json(self.index_path, {"created_at": now_text(), "sessions": []})

    def _index(self) -> dict[str, Any]:
        self.ensure()
        index = read_json(self.index_path, {"created_at": now_text(), "sessions": []})
        index.setdefault("created_at", now_text())
        index.setdefault("sessions", [])
        return index

    def _save_index(self, index: dict[str, Any]) -> None:
        index["updated_at"] = now_text()
        write_json(self.index_path, index)

    def next_session_id(self) -> str:
        values: set[str] = {
            str(item.get("id", ""))
            for item in self._index().get("sessions", [])
            if str(item.get("id", "")).isdigit()
        }
        runtime = read_json(self.sessions_dir / "runtime_sessions.json", {"sessions": []})
        values.update(
            str(item.get("session_id", ""))
            for item in runtime.get("sessions", [])
            if str(item.get("session_id", "")).isdigit()
        )
        for path in self.sessions_dir.glob("*.jsonl"):
            if path.stem.isdigit():
                values.add(path.stem)
        archives_dir = self.sessions_dir / "archives"
        if archives_dir.exists():
            for path in archives_dir.glob("*.json"):
                archive_id = path.stem.split(".", 1)[0]
                if archive_id.isdigit():
                    values.add(archive_id)
        numbers = [int(value) for value in values]
        return f"{(max(numbers) if numbers else 0) + 1:04d}"

    def start_session(self, title: str = "", participants: list[str] | None = None, note: str = "") -> str:
        self.ensure()
        index = self._index()
        session_id = self.next_session_id()
        item = {
            "id": session_id,
            "title": title or f"Session {session_id}",
            "participants": participants or [],
            "note": note,
            "created_at": now_text(),
            "updated_at": now_text(),
            "closed": False,
        }
        index["sessions"].append(item)
        self._save_index(index)
        self.record(session_id, "session_started", {"title": item["title"], "participants": item["participants"], "note": note})
        return session_id

    def list_sessions(self) -> list[dict[str, Any]]:
        return list(self._index().get("sessions", []))

    def session_path(self, session_id: str) -> Path:
        return self.sessions_dir / f"{session_id}.jsonl"

    def record(
        self,
        session_id: str,
        entry_type: str,
        payload: dict[str, Any] | None = None,
        visibility: str = PUBLIC,
        viewers: list[str] | None = None,
        actor: str = "",
    ) -> None:
        self.ensure()
        entry = {
            "time": now_text(),
            "session_id": session_id,
            "entry_type": entry_type,
            "actor": actor,
            "visibility": normalize_visibility(visibility),
            "viewers": normalize_viewers(viewers),
            "payload": payload or {},
        }
        append_jsonl(self.session_path(session_id), entry)
        index = self._index()
        for item in index.get("sessions", []):
            if str(item.get("id")) == session_id:
                item["updated_at"] = now_text()
                item["last_entry_type"] = entry_type
                break
        self._save_index(index)

    def read_session(self, session_id: str) -> list[dict[str, Any]]:
        return read_jsonl(self.session_path(session_id))

    def close_session(self, session_id: str, note: str = "") -> None:
        index = self._index()
        for item in index.get("sessions", []):
            if str(item.get("id")) == session_id:
                item["closed"] = True
                item["closed_at"] = now_text()
                item["close_note"] = note
                break
        self._save_index(index)
        self.record(session_id, "session_closed", {"note": note})

    def archive_session(self, session_id: str, participant_id: str) -> dict[str, Any]:
        index = self._index()
        target: dict[str, Any] | None = None
        for item in index.get("sessions", []):
            if str(item.get("id")) == str(session_id):
                target = item
                hidden = [str(value) for value in item.get("hidden_for_participants", []) if str(value)]
                if participant_id and participant_id not in hidden:
                    hidden.append(participant_id)
                item["hidden_for_participants"] = hidden
                item["archived_at"] = now_text()
                break
        if target is None:
            raise ValueError(f"session not found: {session_id}")
        self._save_index(index)
        return dict(target)

    def delete_session(self, session_id: str) -> dict[str, Any]:
        index = self._index()
        removed = next((dict(item) for item in index.get("sessions", []) if str(item.get("id")) == str(session_id)), None)
        if removed is None:
            raise ValueError(f"session not found: {session_id}")
        index["sessions"] = [item for item in index.get("sessions", []) if str(item.get("id")) != str(session_id)]
        self._save_index(index)
        path = self.session_path(session_id)
        if path.exists():
            path.unlink()
        return removed
