"""Runtime paths shared by source and frozen Windows builds."""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path


APP_NAME = "SoloTRPG"
SYSTEM_DIR_NAME = "TRPG_System"
SEED_FILES = (
    "ai/prompt_templates.json",
    "ai/provider_config.json",
    "cases/case_packages/sample_museum_case.json",
    "rules/rules_config.json",
    "status/Buff_Debuff.json",
    "users/auth_config.json",
)


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"))


def resource_root() -> Path:
    """Return the read-only project-shaped resource root."""
    if is_frozen():
        return Path(getattr(sys, "_MEIPASS")).resolve()
    return Path(__file__).resolve().parents[1]


def resource_path(relative: str | Path) -> Path:
    return resource_root() / Path(relative)


def data_root() -> Path:
    """Return the writable TRPG_System root for this execution mode."""
    override = os.environ.get("SOLO_TRPG_DATA_ROOT", "").strip()
    if override:
        candidate = Path(os.path.expandvars(os.path.expanduser(override)))
        if candidate.name.lower() != SYSTEM_DIR_NAME.lower():
            candidate /= SYSTEM_DIR_NAME
        return candidate.resolve()
    if not is_frozen():
        return resource_root() / SYSTEM_DIR_NAME
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if not local_app_data:
        local_app_data = str(Path.home() / "AppData" / "Local")
    return (Path(local_app_data) / APP_NAME / SYSTEM_DIR_NAME).resolve()


def initialize_data_root(root: Path | None = None) -> Path:
    """Create writable directories and seed missing public defaults only."""
    target_root = (root or data_root()).resolve()
    source_root = resource_path(SYSTEM_DIR_NAME)
    missing_sources: list[str] = []
    for relative in SEED_FILES:
        source = source_root / relative
        destination = target_root / relative
        if not source.is_file():
            missing_sources.append(relative)
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        if not destination.exists():
            shutil.copy2(source, destination)
    if missing_sources:
        raise FileNotFoundError("Missing bundled resources: " + ", ".join(missing_sources))
    (target_root / "runtime").mkdir(parents=True, exist_ok=True)
    return target_root
