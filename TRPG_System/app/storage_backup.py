"""Automatic backup, restore and SQLite migration utilities."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
from typing import Any

from .storage import file_sha256, read_json, read_jsonl, snapshot_lock
from .ops_log import log_event


_STATE_LOCK = threading.RLock()
_DAILY_DONE: set[tuple[str, str]] = set()
_PREWRITE_DONE: set[tuple[str, str]] = set()
_EXCLUDED_DIRS = {"backups", "__pycache__", ".git", "runtime"}


def _root_for(path: Path) -> Path | None:
    resolved = Path(path).resolve(strict=False)
    for candidate in [resolved, *resolved.parents]:
        if candidate.name == "TRPG_System":
            return candidate
    return None


def _sources(root: Path) -> list[Path]:
    return sorted(
        path for path in root.rglob("*")
        if path.is_file()
        and path.suffix in {".json", ".jsonl"}
        and not _EXCLUDED_DIRS.intersection(path.relative_to(root).parts)
        and not path.name.startswith(".")
    )


def prepare_write_backup(path: Path) -> None:
    root = _root_for(path)
    if root is None or {"backups", "runtime"}.intersection(Path(path).relative_to(root).parts):
        return
    day = datetime.now().strftime("%Y-%m-%d")
    root_key = (os.path.normcase(str(root)), day)
    if root_key not in _DAILY_DONE:
        create_backup(root, kind="daily")
        _DAILY_DONE.add(root_key)
    file_key = (os.path.normcase(str(Path(path).resolve(strict=False))), day)
    with _STATE_LOCK:
        if Path(path).exists() and file_key not in _PREWRITE_DONE:
            directory = root / "backups" / "prewrite" / Path(path).relative_to(root).parent / Path(path).name
            directory.mkdir(parents=True, exist_ok=True)
            if any(directory.glob(f"{day}-*.bak")):
                _PREWRITE_DONE.add(file_key)
                return
            target = directory / f"{datetime.now().strftime('%Y-%m-%d-%H%M%S-%f')}.bak"
            shutil.copy2(path, target)
            for old in sorted(directory.glob("*.bak"), reverse=True)[10:]:
                old.unlink()
            _PREWRITE_DONE.add(file_key)


def create_backup(root: Path, *, kind: str = "daily", force: bool = False) -> dict[str, Any]:
    root = Path(root).resolve()
    backup_root = root / "backups"
    day = datetime.now().strftime("%Y-%m-%d")
    with snapshot_lock(), _STATE_LOCK:
        existing = sorted(backup_root.glob(f"{kind}-{day}-*")) if backup_root.exists() else []
        if existing and not force:
            verified = verify_backup(existing[-1])
            _record_backup_state(root, local_status="ok", local_error="", last_local_backup=existing[-1].name)
            try: mirror_backup(root, existing[-1])
            except Exception as exc:
                _record_backup_state(root, mirror_status="degraded", mirror_error=exc.__class__.__name__)
                log_event(root, "backup.mirror_failed", "error", kind=kind, backup_id=existing[-1].name,
                          error_type=exc.__class__.__name__)
            return verified
        backup_root.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d-%H%M%S-%f")
        temporary = backup_root / f".{kind}-{stamp}.tmp"
        final = backup_root / f"{kind}-{stamp}"
        temporary.mkdir()
        rows: list[dict[str, Any]] = []
        try:
            for source in _sources(root):
                if _is_link_or_reparse(source) or any(_is_link_or_reparse(parent) for parent in source.parents if parent != root and root in parent.parents):
                    raise RuntimeError(f"refusing to back up a link or reparse point: {source.relative_to(root)}")
                if source.suffix == ".jsonl":
                    read_jsonl(source)
                else:
                    read_json(source, None)
                relative = source.relative_to(root)
                target = temporary / "data" / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
                rows.append({"path": relative.as_posix(), "size": target.stat().st_size, "sha256": file_sha256(target)})
            _write_manifest(temporary / "manifest.json", {
                "schema_version": "solo_trpg_backup_v1", "kind": kind,
                "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "source_root": str(root), "files": rows,
            })
            _fsync_tree(temporary)
            verify_backup(temporary)
            os.replace(temporary, final)
            _fsync_directory(backup_root)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
        if kind == "daily":
            _prune_daily(backup_root)
        verified = verify_backup(final)
        _record_backup_state(root, local_status="ok", local_error="", last_local_backup=final.name)
        log_event(root, "backup.local_completed", kind=kind, backup_id=final.name, files=verified["files"])
        try:
            mirror_backup(root, final)
        except Exception as exc:
            _record_backup_state(root, mirror_status="degraded", mirror_error=exc.__class__.__name__)
            log_event(root, "backup.mirror_failed", "error", kind=kind, backup_id=final.name,
                      error_type=exc.__class__.__name__)
        return verified


def list_backups(root: Path) -> list[dict[str, Any]]:
    backup_root = Path(root).resolve() / "backups"
    results = []
    for path in sorted(backup_root.iterdir(), reverse=True) if backup_root.exists() else []:
        if not path.is_dir() or path.name.startswith(".") or path.name == "prewrite":
            continue
        try:
            results.append(verify_backup(path))
        except RuntimeError as exc:
            results.append({"path": str(path), "valid": False, "error": str(exc)})
    return results


def verify_backup(path: Path) -> dict[str, Any]:
    supplied = Path(path)
    if _is_link_or_reparse(supplied): raise RuntimeError(f"invalid backup: {supplied}")
    path = supplied.resolve()
    try:
        manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
        if manifest.get("schema_version") != "solo_trpg_backup_v1" or not isinstance(manifest.get("files"), list):
            raise ValueError("unsupported backup manifest schema")
        raw_data_root = path / "data"
        if _is_link_or_reparse(raw_data_root):
            raise ValueError("backup root is a link or reparse point")
        data_root = raw_data_root.resolve()
        listed: set[str] = set()
        for row in manifest["files"]:
            if not isinstance(row, dict) or not isinstance(row.get("path"), str):
                raise ValueError("invalid manifest row")
            relative = Path(row["path"])
            if relative.is_absolute() or not relative.parts or ".." in relative.parts:
                raise ValueError("unsafe manifest path")
            normalized = relative.as_posix()
            if normalized in listed:
                raise ValueError("duplicate manifest path")
            listed.add(normalized)
            raw_target = data_root / relative; target = raw_target.resolve()
            if data_root not in target.parents or _is_link_or_reparse(raw_target):
                raise ValueError("unsafe backup file")
            if not target.is_file() or target.stat().st_size != int(row["size"]) or file_sha256(target) != row["sha256"]:
                raise RuntimeError(f"backup file mismatch: {row['path']}")
        actual_files = [item for item in data_root.rglob("*") if item.is_file()]
        if any(_is_link_or_reparse(item) for item in actual_files): raise ValueError("backup contains a link")
        actual = {item.relative_to(data_root).as_posix() for item in actual_files}
        if actual != listed:
            raise ValueError("backup contains missing or unlisted files")
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"invalid backup: {path}") from exc
    return {"path": str(path), "valid": True, "kind": manifest.get("kind", ""), "created_at": manifest.get("created_at", ""), "files": len(manifest["files"])}


def restore_backup(backup: Path, target: Path, *, in_place: bool = False, allow_running_safe_mode: bool = False) -> dict[str, Any]:
    backup, target = Path(backup).resolve(), Path(target).resolve()
    verified = verify_backup(backup)
    if in_place:
        if target.name != "TRPG_System":
            raise ValueError("in-place restore target must be a TRPG_System directory")
        if not allow_running_safe_mode:
            _require_stopped(target)
        _raw_snapshot(target)
    elif target.exists() and any(target.iterdir()):
        raise ValueError(f"restore target is not empty: {target}")
    with snapshot_lock():
        if in_place:
            _transactional_restore(backup, target)
        else:
            target.mkdir(parents=True, exist_ok=True)
            for source in (backup / "data").rglob("*"):
                if source.is_file():
                    destination = target / source.relative_to(backup / "data")
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, destination)
    from .recovery import validate_storage
    status = validate_storage(target)
    if status["status"] != "ok":
        raise RuntimeError("restored data failed full validation")
    log_event(target, "recovery.restore_completed", backup_id=backup.name, files=verified["files"])
    return {**verified, "restored_to": str(target), "in_place": in_place}


def mirror_backup(root: Path, backup: Path) -> dict[str, Any]:
    root, backup = Path(root).resolve(), Path(backup).resolve()
    configured = os.environ.get("TRPG_BACKUP_MIRROR_DIR", "").strip()
    if not configured:
        _record_backup_state(root, mirror_status="not_configured")
        return {"configured": False, "status": "not_configured"}
    mirror_root = Path(configured).expanduser().resolve()
    if mirror_root == root or root in mirror_root.parents or mirror_root in root.parents:
        raise ValueError("backup mirror must be outside TRPG_System")
    verify_backup(backup)
    mirror_root.mkdir(parents=True, exist_ok=True)
    final = mirror_root / backup.name
    if final.exists():
        result = verify_backup(final)
    else:
        temporary = mirror_root / f".{backup.name}.{os.getpid()}.tmp"
        try:
            shutil.copytree(backup, temporary)
            _fsync_tree(temporary)
            verify_backup(temporary)
            os.replace(temporary, final)
            _fsync_directory(mirror_root)
        finally:
            if temporary.exists(): shutil.rmtree(temporary)
        result = verify_backup(final)
    if backup.name.startswith("daily-"):
        month = backup.name[6:13]
        monthly = sorted(mirror_root.glob(f"monthly-{month}-*"))
        if not monthly:
            monthly_target = mirror_root / backup.name.replace("daily-", "monthly-", 1)
            temporary = mirror_root / f".{monthly_target.name}.{os.getpid()}.tmp"
            try:
                shutil.copytree(backup, temporary); _fsync_tree(temporary); verify_backup(temporary); os.replace(temporary, monthly_target)
                _fsync_directory(mirror_root)
            finally:
                if temporary.exists(): shutil.rmtree(temporary)
    _prune_mirror(mirror_root)
    _record_backup_state(root, mirror_status="ok", mirror_error="", last_mirror_backup=backup.name)
    log_event(root, "backup.mirror_completed", backup_id=backup.name, files=result["files"])
    return {"configured": True, "status": "ok", **result}


def recover_pending_restore(root: Path) -> dict[str, Any]:
    root = Path(root).resolve(); journal = root / "runtime" / "restore_journal.json"
    if not journal.exists(): return {"recovered": False}
    data = json.loads(journal.read_text(encoding="utf-8")); rollback = Path(data["rollback"])
    for relative in reversed(data.get("installed", [])):
        target = root / relative
        if target.exists(): target.unlink()
        previous = rollback / relative
        if previous.exists():
            target.parent.mkdir(parents=True, exist_ok=True); os.replace(previous, target)
    journal.unlink(missing_ok=True)
    work = Path(str(data.get("work", "")))
    if work.name.startswith("restore-") and work.parent == root / "runtime":
        shutil.rmtree(work, ignore_errors=True)
    return {"recovered": True, "files": len(data.get("installed", []))}


def export_sqlite(root: Path, destination: Path) -> dict[str, Any]:
    root, destination = Path(root).resolve(), Path(destination).resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with snapshot_lock():
        db = sqlite3.connect(destination)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA busy_timeout=5000")
            db.execute("CREATE TABLE IF NOT EXISTS source_documents(path TEXT PRIMARY KEY, format TEXT NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL, imported_at TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS records(path TEXT NOT NULL, ordinal INTEGER NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(path, ordinal), FOREIGN KEY(path) REFERENCES source_documents(path) ON DELETE CASCADE)")
            for source in _sources(root):
                relative = source.relative_to(root).as_posix()
                fmt = "jsonl" if source.suffix == ".jsonl" else "json"
                values = read_jsonl(source) if fmt == "jsonl" else [read_json(source, None)]
                db.execute("DELETE FROM source_documents WHERE path=?", (relative,))
                db.execute("INSERT INTO source_documents VALUES(?,?,?,?,datetime('now'))", (relative, fmt, file_sha256(source), source.stat().st_size))
                db.executemany("INSERT INTO records VALUES(?,?,?)", [(relative, index, json.dumps(value, ensure_ascii=False, sort_keys=True)) for index, value in enumerate(values)])
            db.commit()
            result = {"database": str(destination), "integrity": db.execute("PRAGMA integrity_check").fetchone()[0], "documents": db.execute("SELECT COUNT(*) FROM source_documents").fetchone()[0], "records": db.execute("SELECT COUNT(*) FROM records").fetchone()[0]}
        finally:
            db.close()
        return result


def scan_stale_temporary_files(root: Path) -> list[str]:
    root = Path(root).resolve()
    return [str(path.relative_to(root)) for path in root.rglob("*.tmp") if path.name.startswith(".")]


def _require_stopped(root: Path) -> None:
    metadata_path = root / "runtime" / "desktop_server.json"
    if not metadata_path.exists():
        return
    try:
        pid = int(json.loads(metadata_path.read_text(encoding="utf-8")).get("pid", 0))
        if pid > 0:
            os.kill(pid, 0)
    except (OSError, ValueError, json.JSONDecodeError):
        return
    raise RuntimeError("in-place restore refused while the desktop server process is running")


def _write_manifest(path: Path, data: dict[str, Any]) -> None:
    fd, name = tempfile.mkstemp(prefix=".manifest.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n"); handle.flush(); os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _transactional_restore(backup: Path, target: Path) -> None:
    runtime = target / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="restore-", dir=runtime))
    staging, rollback = work / "staging", work / "rollback"
    journal = runtime / "restore_journal.json"
    installed: list[str] = []
    try:
        for source in (backup / "data").rglob("*"):
            if source.is_file():
                relative = source.relative_to(backup / "data")
                staged = staging / relative
                staged.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, staged)
        _fsync_tree(staging)
        _write_manifest(journal, {"schema_version":"trpg_restore_journal_v1", "rollback":str(rollback),
                                  "work":str(work), "installed":installed})
        staged_paths = {item.relative_to(staging).as_posix() for item in staging.rglob("*") if item.is_file()}
        for current in _sources(target):
            relative = current.relative_to(target)
            if relative.as_posix() in staged_paths: continue
            installed.append(relative.as_posix())
            _write_manifest(journal, {"schema_version":"trpg_restore_journal_v1", "rollback":str(rollback),
                                      "work":str(work), "installed":installed})
            previous = rollback / relative; previous.parent.mkdir(parents=True, exist_ok=True)
            os.replace(current, previous)
        for staged in sorted(item for item in staging.rglob("*") if item.is_file()):
            relative = staged.relative_to(staging); destination = target / relative
            previous = rollback / relative
            installed.append(relative.as_posix())
            _write_manifest(journal, {"schema_version":"trpg_restore_journal_v1", "rollback":str(rollback),
                                      "work":str(work), "installed":installed})
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                previous.parent.mkdir(parents=True, exist_ok=True)
                os.replace(destination, previous)
            os.replace(staged, destination)
        journal.unlink(missing_ok=True)
        shutil.rmtree(work, ignore_errors=True)
    except Exception:
        try: recover_pending_restore(target)
        finally: shutil.rmtree(work, ignore_errors=True)
        raise


def _raw_snapshot(root: Path) -> Path:
    backup_root = root / "backups"; backup_root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d-%H%M%S-%f")
    temporary = backup_root / f".quarantine-{stamp}.tmp"; final = backup_root / f"quarantine-{stamp}"
    temporary.mkdir(); rows: list[dict[str, Any]] = []
    try:
        for source in _sources(root):
            relative = source.relative_to(root); destination = temporary / "data" / relative
            destination.parent.mkdir(parents=True, exist_ok=True); shutil.copy2(source, destination)
            rows.append({"path":relative.as_posix(), "size":destination.stat().st_size, "sha256":file_sha256(destination)})
        _write_manifest(temporary / "manifest.json", {"schema_version":"solo_trpg_backup_v1", "kind":"quarantine",
            "created_at":datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "source_root":str(root), "files":rows})
        _fsync_tree(temporary); verify_backup(temporary); os.replace(temporary, final); _fsync_directory(backup_root)
        return final
    finally:
        if temporary.exists(): shutil.rmtree(temporary)


def _is_link_or_reparse(path: Path) -> bool:
    try:
        if path.is_symlink(): return True
        return bool(getattr(path.stat(follow_symlinks=False), "st_file_attributes", 0) & 0x400)
    except OSError:
        return False


def _fsync_tree(root: Path) -> None:
    for path in Path(root).rglob("*"):
        if path.is_file():
            try:
                with path.open("r+b") as handle: os.fsync(handle.fileno())
            except PermissionError:
                # Read-only copied files cannot be opened writable on Windows; verification still follows.
                continue
    _fsync_directory(Path(root))


def _fsync_directory(path: Path) -> None:
    if os.name == "nt": return
    try:
        descriptor = os.open(path, os.O_RDONLY)
        try: os.fsync(descriptor)
        finally: os.close(descriptor)
    except OSError:
        pass


def _record_backup_state(root: Path, **values: Any) -> None:
    try:
        from .recovery import update_ops_state
        update_ops_state(root, **values)
    except Exception:
        return


def _prune_mirror(root: Path) -> None:
    groups = (("daily-*", 30), ("monthly-*", 12), ("manual-*", 10), ("pre-restore-*", 10))
    for pattern, keep in groups:
        for path in sorted((item for item in root.glob(pattern) if item.is_dir()), reverse=True)[keep:]:
            shutil.rmtree(path)


def _prune_daily(backup_root: Path) -> None:
    cutoff = datetime.now() - timedelta(days=30)
    for path in backup_root.glob("daily-*"):
        try:
            created = datetime.strptime(path.name[6:16], "%Y-%m-%d")
        except ValueError:
            continue
        if created < cutoff:
            shutil.rmtree(path)
