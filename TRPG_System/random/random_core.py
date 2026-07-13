"""True random helpers for TRPG System V2."""

from __future__ import annotations

from datetime import datetime
import secrets


def roll_d100() -> dict[str, object]:
    return {
        "type": "D100",
        "result": secrets.randbelow(100) + 1,
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def session_luck() -> dict[str, object]:
    return {
        "type": "本局幸运值",
        "result": secrets.randbelow(100) + 1,
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }

