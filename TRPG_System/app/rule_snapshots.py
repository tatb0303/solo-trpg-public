"""Versioned, read-only snapshots of the authoritative Player and DM DOCX rules."""
from __future__ import annotations

import hashlib
import re
import zipfile
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from .storage import now_text, read_json, write_json

PLAYER_RULES = Path(r"C:\MY\game\ECHO WORLD\规则\玩家守则.docx")
DM_RULES = Path(r"C:\MY\game\ECHO WORLD\规则\跑团DM通用主持规则..docx")
WORD_NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
HEADING = re.compile(r"^(?:[一二三四五六七八九十]+[、.]|\d+[、.]|第.+[章节])")


class RuleSnapshotStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.path = root / "rules" / "ai_rule_snapshots.json"

    def import_defaults(self) -> dict[str, Any]:
        return self.import_files(PLAYER_RULES, DM_RULES)

    def import_files(self, player_path: Path, dm_path: Path) -> dict[str, Any]:
        snapshots = {
            "player": self._snapshot("player", player_path),
            "dm": self._snapshot("dm", dm_path),
        }
        version_material = "|".join(item["sha256"] for item in snapshots.values())
        version_id = "rules_" + hashlib.sha256(version_material.encode("ascii")).hexdigest()[:16]
        data = self._data()
        existing = next((item for item in data.get("versions", []) if item.get("version_id") == version_id), None)
        if existing is None:
            existing = {"version_id": version_id, "imported_at": now_text(), "snapshots": snapshots}
            data.setdefault("versions", []).append(existing)
        data["active_version_id"] = version_id
        data["updated_at"] = now_text()
        write_json(self.path, data)
        return dict(existing)

    def active(self) -> dict[str, Any]:
        data = self._data()
        version_id = str(data.get("active_version_id", ""))
        version = next((dict(item) for item in data.get("versions", []) if item.get("version_id") == version_id), None)
        if version is None:
            raise ValueError("AI rule snapshot has not been imported")
        return version

    def prompt_rules(self, role: str) -> dict[str, Any]:
        version = self.active()
        snapshots = dict(version.get("snapshots", {}))
        def prompt_view(item: dict[str, Any]) -> dict[str, Any]:
            view = {key:item.get(key, "") for key in ("title", "sha256", "full_text")}
            view["full_text"] = str(view["full_text"]).replace(
                "最终阈值 = 30 + 属性 × 10 + 情境修正",
                "最终阈值 = 20 + 属性 × 10 + 情境修正",
            )
            return view
        selected = {"player": prompt_view(dict(snapshots.get("player", {})))}
        if role == "dm":
            selected["dm"] = prompt_view(dict(snapshots.get("dm", {})))
        return {"version_id": version.get("version_id", ""), "rules": selected,
            "runtime_rule_overrides": {"d100_threshold": "20 + 属性×10 + 情境修正"}}

    def summary(self) -> dict[str, Any]:
        data = self._data(); active_id = str(data.get("active_version_id", ""))
        versions = []
        for version in data.get("versions", []):
            versions.append({"version_id": version.get("version_id", ""), "imported_at": version.get("imported_at", ""),
                "active": version.get("version_id") == active_id,
                "sources": {key: {k: value.get(k, "") for k in ("source_path", "sha256", "title")}
                    for key, value in dict(version.get("snapshots", {})).items()}})
        return {"schema_version": data.get("schema_version"), "active_version_id": active_id, "versions": versions}

    def _snapshot(self, role: str, path: Path) -> dict[str, Any]:
        if not path.exists():
            raise FileNotFoundError(str(path))
        raw = path.read_bytes(); paragraphs = self._paragraphs(path)
        sections: list[dict[str, Any]] = []
        current = {"heading": "前言", "paragraphs": []}
        for text in paragraphs:
            if HEADING.match(text) and current["paragraphs"]:
                sections.append(current); current = {"heading": text, "paragraphs": []}
            else:
                current["paragraphs"].append(text)
        if current["heading"] != "前言" or current["paragraphs"]:
            sections.append(current)
        return {"role": role, "title": paragraphs[0] if paragraphs else path.stem, "source_path": str(path),
            "sha256": hashlib.sha256(raw).hexdigest(), "source_size": len(raw), "paragraph_count": len(paragraphs),
            "sections": sections, "full_text": "\n".join(paragraphs)}

    def _paragraphs(self, path: Path) -> list[str]:
        with zipfile.ZipFile(path) as archive:
            root = ElementTree.fromstring(archive.read("word/document.xml"))
        rows = []
        for paragraph in root.findall(".//w:body/w:p", WORD_NS):
            text = "".join(node.text or "" for node in paragraph.findall(".//w:t", WORD_NS)).strip()
            if text:
                rows.append(text)
        return rows

    def _data(self) -> dict[str, Any]:
        return read_json(self.path, {"schema_version": "rpg_ai_rule_snapshots_v1", "active_version_id": "", "versions": []})
