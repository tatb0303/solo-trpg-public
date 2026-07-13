"""Crash-safe single-process JSON storage helpers."""

from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import re
import threading
from typing import Any, Callable, Iterable, Iterator, TypeVar


T = TypeVar("T")
_SNAPSHOT_LOCK = threading.RLock()
_LOCKS_LOCK = threading.Lock()
_PATH_LOCKS: dict[str, threading.RLock] = {}


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def slugify(value: str) -> str:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", value.strip(), flags=re.UNICODE).strip("_")
    return cleaned or datetime.now().strftime("item_%Y%m%d_%H%M%S")


def _lock(path: Path) -> threading.RLock:
    key = os.path.normcase(str(Path(path).resolve(strict=False)))
    with _LOCKS_LOCK:
        return _PATH_LOCKS.setdefault(key, threading.RLock())


@contextmanager
def json_transaction(path: Path) -> Iterator[None]:
    """Serialize a complete read/modify/write transaction for one path."""
    with _SNAPSHOT_LOCK, _lock(path):
        yield


def transactional_json(attribute: str) -> Callable[[Callable[..., T]], Callable[..., T]]:
    """Lock a service method around its complete JSON read/modify/write flow."""
    def decorate(function: Callable[..., T]) -> Callable[..., T]:
        @wraps(function)
        def wrapped(self: Any, *args: Any, **kwargs: Any) -> T:
            with json_transaction(Path(getattr(self, attribute))):
                return function(self, *args, **kwargs)
        return wrapped
    return decorate


def read_json(path: Path, default: T) -> Any | T:
    path = Path(path)
    with _lock(path):
        if not path.exists():
            return deepcopy(default)
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"JSON storage is damaged; restore a verified backup: {path}") from exc


def update_json(path: Path, default: T, mutator: Callable[[Any | T], Any | None]) -> Any:
    """Read, mutate and atomically save one JSON document under the same lock."""
    with json_transaction(path):
        data = read_json(path, default)
        result = mutator(data)
        output = data if result is None else result
        write_json(path, output)
        return output


def write_json(path: Path, data: Any) -> None:
    path = Path(path)
    with _SNAPSHOT_LOCK, _lock(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            read_json(path, None)
        from .storage_backup import prepare_write_backup
        prepare_write_backup(path)
        temporary = path.with_name(
            f".{path.name}.{os.getpid()}.{threading.get_ident()}.{os.urandom(4).hex()}.tmp"
        )
        try:
            with temporary.open("x", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            json.loads(temporary.read_text(encoding="utf-8"))
            os.replace(temporary, path)
            _fsync_directory(path.parent)
        finally:
            if temporary.exists():
                temporary.unlink()


def append_jsonl(path: Path, item: dict[str, Any]) -> None:
    path = Path(path)
    with _SNAPSHOT_LOCK, _lock(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            read_jsonl(path)
        from .storage_backup import prepare_write_backup
        prepare_write_backup(path)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(item, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    path = Path(path)
    with _lock(path):
        if not path.exists():
            return []
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        rows: list[dict[str, Any]] = []
        for index, line in enumerate(lines):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError as exc:
                if index == len(lines) - 1 and not text.endswith(("\n", "\r")):
                    break
                raise RuntimeError(f"JSONL storage is damaged at line {index + 1}: {path}") from exc
            if not isinstance(value, dict):
                raise RuntimeError(f"JSONL row {index + 1} is not an object: {path}")
            rows.append(value)
        return rows


def list_json_files(path: Path) -> list[Path]:
    return sorted(item for item in Path(path).glob("*.json") if item.is_file()) if Path(path).exists() else []


def split_csv(value: str | None) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()] if value else []


def parse_key_values(values: Iterable[str] | None) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for item in values or []:
        if "=" not in item:
            raise ValueError(f"需要 key=value 格式：{item}")
        key, value = item.split("=", 1)
        try:
            result[key.strip()] = int(value.strip())
        except ValueError:
            result[key.strip()] = value.strip()
    return result


def snapshot_lock() -> threading.RLock:
    return _SNAPSHOT_LOCK


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _fsync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    try:
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError:
        pass
