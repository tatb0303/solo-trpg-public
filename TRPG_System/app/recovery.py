"""Storage preflight and durable recovery state."""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
from typing import Any

from .storage import read_json, read_jsonl, write_json


EXCLUDED_DIRS = {"backups", "runtime", "__pycache__", ".git"}


def managed_files(root: Path) -> list[Path]:
    root = Path(root).resolve()
    return sorted(
        path for path in root.rglob("*")
        if path.is_file() and path.suffix in {".json", ".jsonl"}
        and not EXCLUDED_DIRS.intersection(path.relative_to(root).parts)
        and not path.name.startswith(".")
    )


def validate_storage(root: Path) -> dict[str, Any]:
    root = Path(root).resolve()
    errors: list[dict[str, str]] = []
    checked = 0
    for path in managed_files(root):
        checked += 1
        try:
            read_jsonl(path) if path.suffix == ".jsonl" else read_json(path, None)
        except Exception as exc:
            errors.append({"path": path.relative_to(root).as_posix(), "error_type": exc.__class__.__name__})
    journal = root / "runtime" / "restore_journal.json"
    return {
        "schema_version": "trpg_recovery_status_v1",
        "status": "degraded" if errors or journal.exists() else "ok",
        "checked_files": checked,
        "errors": errors,
        "pending_restore": journal.exists(),
        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def read_ops_state(root: Path) -> dict[str, Any]:
    return read_json(Path(root) / "runtime" / "operations_state.json", {})


def update_ops_state(root: Path, **values: Any) -> dict[str, Any]:
    path = Path(root) / "runtime" / "operations_state.json"
    current = read_json(path, {})
    current.update(values)
    current["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    write_json(path, current)
    return current


def mark_process_start(root: Path, mode: str) -> None:
    update_ops_state(root, process_state="running", start_mode=mode, pid=os.getpid())


def mark_clean_shutdown(root: Path) -> None:
    update_ops_state(root, process_state="clean_shutdown", pid=os.getpid())
    from .ops_log import log_event
    log_event(root, "server.clean_shutdown", component="process")
