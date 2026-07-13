"""Windows package path and first-run seed regression."""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from TRPG_System.runtime_paths import SEED_FILES, data_root, initialize_data_root


def check(value: bool, message: str) -> None:
    if not value:
        raise AssertionError(message)


def main() -> None:
    previous = os.environ.get("SOLO_TRPG_DATA_ROOT")
    try:
        with tempfile.TemporaryDirectory(prefix="SoloTRPG package paths ") as temp:
            os.environ["SOLO_TRPG_DATA_ROOT"] = temp
            root = data_root()
            check(root == (Path(temp) / "TRPG_System").resolve(), "data root override mismatch")
            initialize_data_root(root)
            for relative in SEED_FILES:
                check((root / relative).is_file(), f"missing seeded file: {relative}")
            protected = root / SEED_FILES[0]
            protected.write_text('{"preserved": true}\n', encoding="utf-8")
            initialize_data_root(root)
            check(protected.read_text(encoding="utf-8") == '{"preserved": true}\n', "seed overwrote user data")
            check(not (root / "users" / "users.json").exists(), "runtime account data was pre-created")
            check(not (root / "participants" / "participants.json").exists(), "runtime participant data was pre-created")
    finally:
        if previous is None:
            os.environ.pop("SOLO_TRPG_DATA_ROOT", None)
        else:
            os.environ["SOLO_TRPG_DATA_ROOT"] = previous
    print("PASS: package data path and non-destructive first-run seed")


if __name__ == "__main__":
    main()
