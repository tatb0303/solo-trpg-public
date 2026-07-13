"""Install the single Windows desktop shortcut for TRPG."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
DESKTOP = Path.home() / "Desktop"
SHORTCUT = DESKTOP / "打开 TRPG.lnk"
OLD_STOP_SHORTCUT = DESKTOP / "关闭 TRPG.lnk"


def vbs_escape(value: str) -> str:
    return value.replace('"', '""')


def install(pythonw: Path | None = None, desktop: Path | None = None) -> Path:
    executable = pythonw or Path(sys.executable).with_name("pythonw.exe")
    if not executable.exists():
        raise FileNotFoundError(f"pythonw.exe not found: {executable}")
    launcher = PROJECT_ROOT / "desktop_launcher.pyw"
    shortcut = (desktop or DESKTOP) / SHORTCUT.name
    old_stop_shortcut = (desktop or DESKTOP) / OLD_STOP_SHORTCUT.name
    script = f'''Set shell = CreateObject("WScript.Shell")
Set shortcut = shell.CreateShortcut("{vbs_escape(str(shortcut))}")
shortcut.TargetPath = "{vbs_escape(str(executable))}"
shortcut.Arguments = """{vbs_escape(str(launcher))}"""
shortcut.WorkingDirectory = "{vbs_escape(str(PROJECT_ROOT))}"
shortcut.IconLocation = "{vbs_escape(str(executable))},0"
shortcut.Description = "打开 TRPG Game Lobby"
shortcut.Save
'''
    with tempfile.TemporaryDirectory(prefix="trpg_shortcut_") as temp:
        path = Path(temp) / "install.vbs"
        path.write_text(script, encoding="utf-16")
        subprocess.run([str(Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "cscript.exe"), "//NoLogo", str(path)], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if old_stop_shortcut.exists():
        old_stop_shortcut.unlink()
    return shortcut


if __name__ == "__main__":
    print(install())
