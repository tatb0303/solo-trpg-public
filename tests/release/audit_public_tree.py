"""Audit the public source tree for runtime data and obvious secret material."""

from __future__ import annotations

import re
from pathlib import Path
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[2]
SYSTEM = ROOT / "TRPG_System"
ALLOWED_DATA_FILES = {
    "ai/prompt_templates.json",
    "ai/provider_config.json",
    "cases/case_packages/sample_museum_case.json",
    "rules/rules_config.json",
    "status/Buff_Debuff.json",
    "users/auth_config.json",
}
SECRET_PATTERNS = {
    "OpenAI-style key": re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    "GitHub token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    "AWS access key": re.compile(r"\bAKIA[A-Z0-9]{16}\b"),
    "private key block": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
}
KNOWN_TEST_PLACEHOLDERS = {
    "sk-account-A-never-persist-9f43",
    "sk-live-secret-canary-123456789",
}
IGNORED_ROOT_DIRS = {".git", ".venv-build", "build", "dist"}


def ignored(path: Path) -> bool:
    return bool(IGNORED_ROOT_DIRS.intersection(path.relative_to(ROOT).parts))


def readable_text(path: Path) -> str:
    if path.suffix.lower() == ".docx":
        with ZipFile(path) as archive:
            return "\n".join(
                archive.read(name).decode("utf-8", errors="ignore")
                for name in archive.namelist()
                if name.endswith(".xml")
            )
    if path.suffix.lower() in {".py", ".pyw", ".ps1", ".spec", ".js", ".html", ".css", ".md", ".txt", ".json", ".jsonl", ".example", ".service", ".timer", ".sh"} or path.name in {"Caddyfile.example", ".gitignore", "LICENSE"}:
        return path.read_text(encoding="utf-8", errors="ignore")
    return ""


def main() -> None:
    actual_data = {
        path.relative_to(SYSTEM).as_posix()
        for path in SYSTEM.rglob("*")
        if path.is_file() and path.suffix.lower() in {".json", ".jsonl"}
    }
    if actual_data != ALLOWED_DATA_FILES:
        unexpected = sorted(actual_data - ALLOWED_DATA_FILES)
        missing = sorted(ALLOWED_DATA_FILES - actual_data)
        raise AssertionError(f"public data allowlist mismatch; unexpected={unexpected}, missing={missing}")

    forbidden_names = [path for path in ROOT.rglob("*") if path.is_file() and not ignored(path) and ("pre-owner-fix" in path.name or path.name == "AUDIT_2026-07-12.md")]
    if forbidden_names:
        raise AssertionError(f"private/temporary files remain: {[path.relative_to(ROOT).as_posix() for path in forbidden_names]}")

    findings: list[str] = []
    for path in ROOT.rglob("*"):
        if not path.is_file() or ignored(path):
            continue
        text = readable_text(path)
        if not text:
            continue
        for placeholder in KNOWN_TEST_PLACEHOLDERS:
            text = text.replace(placeholder, "[known-test-placeholder]")
        if "C:\\Users\\xin" in text or "C:\\MY\\study_work" in text:
            findings.append(f"machine-specific path: {path.relative_to(ROOT).as_posix()}")
        for label, pattern in SECRET_PATTERNS.items():
            if pattern.search(text):
                findings.append(f"{label}: {path.relative_to(ROOT).as_posix()}")
    if findings:
        raise AssertionError(f"public tree secret audit failed: {findings}")

    print(f"PASS: public tree contains only {len(ALLOWED_DATA_FILES)} approved data/config files and no obvious secrets")


if __name__ == "__main__":
    main()
