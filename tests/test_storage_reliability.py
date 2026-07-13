from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import tempfile

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from TRPG_System.app.case_manager import CaseManager
from TRPG_System.app.participants import ParticipantRegistry
from TRPG_System.app.session_runtime import SessionRuntime
from TRPG_System.app import storage
from TRPG_System.app.storage import append_jsonl, read_json, read_jsonl, update_json, write_json
from TRPG_System.app.storage_backup import create_backup, export_sqlite, restore_backup, verify_backup


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="trpg-storage-") as temporary:
        root = Path(temporary) / "TRPG_System"
        registry = ParticipantRegistry(root)
        registry.ensure()
        with ThreadPoolExecutor(max_workers=12) as executor:
            rows = list(executor.map(lambda index: registry.create("human_player", f"Player {index}"), range(40)))
        ids = {row["participant_id"] for row in rows}
        assert len(ids) == 40
        assert len(registry.list_participants()) == 40

        cases = CaseManager(root)
        with ThreadPoolExecutor(max_workers=8) as executor:
            created_cases = list(executor.map(lambda index: cases.create_case(f"Case {index}"), range(20)))
        assert len({row["case_id"] for row in created_cases}) == 20
        assert len(cases.list_cases()) == 20

        runtime = SessionRuntime(root)
        with ThreadPoolExecutor(max_workers=8) as executor:
            created_sessions = list(executor.map(lambda index: runtime.create_session(f"Session {index}"), range(20)))
        assert len({row["session_id"] for row in created_sessions}) == 20
        assert len(read_json(runtime.runtime_path, {"sessions": []})["sessions"]) == 20

        counter = root / "state" / "counter.json"
        write_json(counter, {"value": 0})
        def increment(_: int) -> None:
            update_json(counter, {"value": 0}, lambda data: data.update(value=data["value"] + 1))
        with ThreadPoolExecutor(max_workers=12) as executor:
            list(executor.map(increment, range(100)))
        assert read_json(counter, {})["value"] == 100
        previous = counter.read_bytes()
        real_replace = storage.os.replace
        storage.os.replace = lambda source, target: (_ for _ in ()).throw(OSError("injected replace failure"))
        try:
            try:
                write_json(counter, {"value": -1})
                raise AssertionError("injected atomic replace failure was ignored")
            except OSError:
                pass
        finally:
            storage.os.replace = real_replace
        assert counter.read_bytes() == previous
        assert not list(counter.parent.glob(f".{counter.name}.*.tmp"))

        log = root / "sessions" / "concurrent.jsonl"
        with ThreadPoolExecutor(max_workers=12) as executor:
            list(executor.map(lambda index: append_jsonl(log, {"index": index, "text": "并发"}), range(100)))
        assert len(read_jsonl(log)) == 100
        backup = create_backup(root, kind="test", force=True)
        assert verify_backup(Path(backup["path"]))["valid"]
        restore_target = Path(temporary) / "restored" / "TRPG_System"
        restore_backup(Path(backup["path"]), restore_target)
        assert read_json(restore_target / "state" / "counter.json", {})["value"] == 100
        runtime_metadata = root / "runtime" / "desktop_server.json"
        runtime_metadata.parent.mkdir(parents=True, exist_ok=True)
        runtime_metadata.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
        try:
            restore_backup(Path(backup["path"]), root, in_place=True)
            raise AssertionError("in-place restore was allowed while server PID was live")
        except RuntimeError:
            pass

        sqlite_result = export_sqlite(root, Path(temporary) / "migration.sqlite3")
        assert sqlite_result["integrity"] == "ok"
        assert sqlite_result["documents"] > 0 and sqlite_result["records"] >= sqlite_result["documents"]

        torn = root / "sessions" / "torn.jsonl"
        torn.write_text('{"ok": 1}\n{"unfinished":', encoding="utf-8")
        assert read_jsonl(torn) == [{"ok": 1}]
        broken = root / "sessions" / "broken.jsonl"
        broken.write_text('{bad}\n{"ok": 1}\n', encoding="utf-8")
        try:
            read_jsonl(broken)
            raise AssertionError("middle JSONL corruption was accepted")
        except RuntimeError:
            pass
        try:
            create_backup(root, kind="corrupt", force=True)
            raise AssertionError("corrupt data was accepted into a backup")
        except RuntimeError:
            pass

        json.loads((root / "participants" / "participants.json").read_text(encoding="utf-8"))
        print(json.dumps({"status": "PASS", "participants": 40, "cases": 20, "sessions": 20, "counter": 100,
                          "jsonl": 100, "backup": backup, "sqlite": sqlite_result}, ensure_ascii=False))


if __name__ == "__main__":
    main()
