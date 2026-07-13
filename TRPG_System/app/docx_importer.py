"""DOCX original-text importer for TRPG System V2.

This module only reads and structurally extracts original text. It does not
summarize, infer, generate story content, or modify hidden information.
"""

from __future__ import annotations

from pathlib import Path
import re
import zipfile
import xml.etree.ElementTree as ET


WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

STAT_PATTERNS = {
    "STR": [r"力量\s*(?:STR)?"],
    "DEX": [r"敏捷\s*(?:DEX)?"],
    "CON": [r"体质\s*(?:CON)?"],
    "OBS": [r"观察\s*(?:OBS)?"],
    "IDEA": [r"灵感\s*(?:INT|IDEA)?"],
    "WILL": [r"意志\s*(?:WILL)?"],
    "SOC": [r"社交\s*(?:CHA|SOC)?"],
    "TALENT": [r"天赋\s*(?:TAL|TALENT)?"],
}


def extract_docx_text(path: Path) -> str:
    with zipfile.ZipFile(path) as archive:
        xml = archive.read("word/document.xml")

    upper = xml.upper()
    if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
        raise ValueError("DOCX XML 包含不允许的实体声明。")
    root = ET.fromstring(xml)
    lines: list[str] = []
    for paragraph in root.iter(f"{WORD_NS}p"):
        line = "".join(node.text or "" for node in paragraph.iter(f"{WORD_NS}t")).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def extract_sections(text: str) -> dict[str, str]:
    sections: dict[str, list[str]] = {"原文": []}
    current = "原文"
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("【") and stripped.endswith("】"):
            current = stripped.strip("【】").strip()
            sections.setdefault(current, [])
        elif re.match(r"^[一二三四五六七八九十]+、", stripped):
            current = re.sub(r"^[一二三四五六七八九十]+、", "", stripped).strip()
            sections.setdefault(current, [])
        else:
            sections.setdefault(current, []).append(stripped)
    return {key: "\n".join(value) for key, value in sections.items() if value}


def first_match(text: str, pattern: str, default: str = "") -> str:
    match = re.search(pattern, text, flags=re.S)
    return match.group(1).strip() if match else default


def parse_int(value: str) -> int:
    match = re.search(r"\d+", value)
    return int(match.group(0)) if match else 0


def field_until(text: str, label: str, stop_labels: list[str]) -> str:
    stops = "|".join(re.escape(item) for item in stop_labels)
    pattern = rf"{re.escape(label)}(?:（[^）]*）)?[:：]\s*(.*?)(?=(?:{stops})(?:（[^）]*）)?[:：]|\n|$)"
    return first_match(text, pattern)


def parse_stats(text: str) -> dict[str, int]:
    stats: dict[str, int] = {}
    for key, patterns in STAT_PATTERNS.items():
        for label_pattern in patterns:
            match = re.search(label_pattern + r"\s*[:：]\s*(-?\d+)", text)
            if match:
                stats[key] = int(match.group(1))
                break
    san_match = re.search(r"SAN\s*值?\s*[:：]\s*(-?\d+)", text, flags=re.I)
    if san_match:
        stats["SAN"] = int(san_match.group(1))
    return stats


def parse_tags(text: str) -> list[str]:
    tags_text = first_match(text, r"初始标签[:：]\s*([^\n]+)")
    if not tags_text or tags_text.strip() in {"无", "なし"}:
        return []
    bracketed = re.findall(r"【([^】]+)】", tags_text)
    if bracketed:
        return [item.strip() for item in bracketed if item.strip()]
    return [item.strip() for item in re.split(r"[、,，]", tags_text) if item.strip()]


def parse_character_text(text: str, fallback_name: str) -> dict[str, object]:
    stop_labels = ["姓名", "性别", "年龄", "外貌", "身份", "专业领域", "家庭背景", "初始属性", "跑团记录", "事件总结"]
    name = field_until(text, "姓名", stop_labels) or fallback_name
    gender = field_until(text, "性别", stop_labels)
    age_text = field_until(text, "年龄", stop_labels)
    appearance = field_until(text, "外貌", stop_labels)
    identity = field_until(text, "身份", stop_labels)
    field = field_until(text, "专业领域", stop_labels)
    family = first_match(text, r"家庭背景[:：]\s*(.*?)(?:\n(?:二、|跑团记录|事件总结)|\n初始属性|\Z)")

    stats = parse_stats(text)
    tags = parse_tags(text)

    return {
        "name": name,
        "age": parse_int(age_text),
        "stats": stats,
        "tags": tags,
        "basic_profile": {
            "姓名": name,
            "性别": gender,
            "年龄": age_text,
            "身份": identity,
            "专业领域": field,
            "外貌": appearance,
            "家庭背景": family,
        },
    }


def split_event_chunks(text: str) -> list[str]:
    chunks = [chunk.strip() for chunk in re.split(r"(?=（\d+[.．])", text) if chunk.strip()]
    return [chunk for chunk in chunks if re.match(r"^（\d+[.．]", chunk)]


def event_excerpt(summary: str, max_len: int = 160) -> str:
    lines = [line.strip() for line in summary.splitlines() if line.strip()]
    for line in lines[1:] or lines:
        if not re.match(r"^（\d+[.．]", line):
            return line[:max_len]
    return (lines[0] if lines else "")[:max_len]


def parse_event_chunk(chunk: str, participants: list[str] | None = None) -> dict[str, object]:
    header = first_match(chunk, r"^（(.+?)）")
    parts = [part.strip() for part in re.split(r"[，,]", header) if part.strip()]
    name = re.sub(r"^\d+[.．]", "", parts[0]).strip() if parts else header
    date = ""
    for part in parts[1:]:
        if re.search(r"\d{4}年|\d{4}-\d{1,2}-\d{1,2}", part):
            date = part
            break
    ending = first_match(chunk, r"(?:结局记录|最终记录|最终结局)\s*(.*?)(?:\nDM备注|\n事件结束后|\n本次事件|\Z)")
    attribute_changes = first_match(chunk, r"本次事件属性变化[:：]\s*([^\n]+)")
    tag_changes = first_match(chunk, r"本次(?:事件)?标签变化[:：]\s*([^\n]+)")
    relation_text = first_match(chunk, r"事件结束后.*?关系.*?记录[:：]?\s*(.*?)(?:\n本次事件属性变化|\n本次标签变化|\Z)")
    return {
        "name": name,
        "date": date,
        "location": "",
        "participants": participants or [],
        "summary": chunk,
        "what_happened": event_excerpt(chunk),
        "ending": ending,
        "clues": [],
        "attribute_changes": {"原文": attribute_changes} if attribute_changes else {},
        "tag_changes": {"原文": tag_changes} if tag_changes else {},
        "npc_relationship_changes": {"原文": relation_text} if relation_text else {},
    }


def parse_events_from_docx_text(text: str, participants: list[str] | None = None) -> list[dict[str, object]]:
    return [parse_event_chunk(chunk, participants) for chunk in split_event_chunks(text)]


def split_npc_entries(text: str) -> list[str]:
    body = re.sub(r"^\s*NPC档案\s*", "", text.strip())
    chunks = re.split(r"(?m)(?=^\d+[.．、])", body)
    return [chunk.strip() for chunk in chunks if chunk.strip()]


def parse_npc_entry(entry: str) -> dict[str, object]:
    first_line = entry.splitlines()[0]
    match = re.match(r"^\d+[.．、]\s*([^：:]+)[:：]\s*(.*)", first_line)
    if match:
        raw_name = match.group(1).strip()
        lead = match.group(2).strip()
    else:
        raw_name = first_line[:30].strip()
        lead = ""
    name = re.sub(r"[（(].*?[）)]", "", raw_name).strip() or raw_name
    return {
        "name": name,
        "public": {
            "identity": lead,
            "appearance": "",
            "known_background": entry,
            "source_entry_title": raw_name,
        },
        "secret": {},
        "raw_text": entry,
    }


def parse_npcs_from_docx_text(text: str) -> list[dict[str, object]]:
    return [parse_npc_entry(entry) for entry in split_npc_entries(text)]


def import_docx(path: Path, doc_type: str) -> dict[str, object]:
    raw_text = extract_docx_text(path)
    return {
        "doc_type": doc_type,
        "source_file": str(path),
        "raw_text": raw_text,
        "sections": extract_sections(raw_text),
    }


def import_character_docx(path: Path, fallback_name: str | None = None) -> dict[str, object]:
    imported = import_docx(path, "character")
    imported["parsed"] = parse_character_text(str(imported["raw_text"]), fallback_name or path.stem)
    return imported


def import_npc_docx(path: Path) -> dict[str, object]:
    imported = import_docx(path, "npc")
    imported["npcs"] = parse_npcs_from_docx_text(str(imported["raw_text"]))
    return imported


def import_events_docx(path: Path, participants: list[str] | None = None) -> dict[str, object]:
    imported = import_docx(path, "events")
    imported["events"] = parse_events_from_docx_text(str(imported["raw_text"]), participants)
    return imported


def clean_world_heading(value: str) -> str:
    return re.sub(r"^\s*\d+\s*[.、．]\s*", "", value).strip()


def is_world_heading(line: str) -> bool:
    stripped = line.strip()
    if not stripped or len(stripped) > 48:
        return False
    if stripped.endswith(("。", "，", "；", "：", "、", ".", ",", ";", ":")):
        return False
    if re.match(r"^\d+\s*[.、．]\s*\S+", stripped):
        return True
    return bool(re.match(r"^[A-Za-z0-9 \-]+$|^[\u4e00-\u9fffA-Za-z0-9（）()《》·\- ]+$", stripped))


def parse_world_entries_from_docx_text(text: str) -> list[dict[str, object]]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return []

    world_title = lines[0]
    entries: list[dict[str, object]] = []
    current_title = world_title
    current_lines: list[str] = []

    for line in lines[1:]:
        if is_world_heading(line):
            if current_lines:
                content = "\n".join(current_lines).strip()
                entries.append(
                    {
                        "title": clean_world_heading(current_title),
                        "category": world_title,
                        "content": content,
                        "raw_text": f"{current_title}\n{content}",
                    }
                )
            current_title = line
            current_lines = []
        else:
            current_lines.append(line)

    if current_lines:
        content = "\n".join(current_lines).strip()
        entries.append(
            {
                "title": clean_world_heading(current_title),
                "category": world_title,
                "content": content,
                "raw_text": f"{current_title}\n{content}",
            }
        )

    if not entries:
        entries.append({"title": world_title, "category": "世界", "content": text, "raw_text": text})
    return entries


def import_world_docx(path: Path) -> dict[str, object]:
    imported = import_docx(path, "world")
    imported["world_entries"] = parse_world_entries_from_docx_text(str(imported["raw_text"]))
    return imported
