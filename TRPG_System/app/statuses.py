"""Buff/Debuff status database for TRPG System V2."""

from __future__ import annotations

import secrets
from pathlib import Path
from typing import Any

from .storage import read_json, write_json


VALID_TYPES = {"Buff", "Debuff"}


class StatusDatabase:
    def __init__(self, path: Path) -> None:
        self.path = path

    def list_all(self) -> list[dict[str, Any]]:
        data = read_json(self.path, [])
        if not isinstance(data, list):
            raise ValueError("状态数据库必须是 JSON 数组。")
        return data

    def list_by_type(self, status_type: str) -> list[dict[str, Any]]:
        return [item for item in self.list_all() if item.get("type") == status_type]

    def random_by_type(self, status_type: str) -> dict[str, Any]:
        items = self.list_by_type(status_type)
        if not items:
            raise ValueError(f"没有可随机的 {status_type} 词条。")
        return items[secrets.randbelow(len(items))]

    def add(self, item: dict[str, Any]) -> None:
        status_type = item.get("type")
        if status_type not in VALID_TYPES:
            raise ValueError("状态类型只能是 Buff 或 Debuff。")
        items = self.list_all()
        if any(old.get("name") == item.get("name") and old.get("type") == status_type for old in items):
            raise ValueError("同名同类型状态已存在。")
        items.append(item)
        write_json(self.path, items)

