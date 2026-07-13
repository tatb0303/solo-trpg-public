from pathlib import Path


root = Path(SPECPATH).resolve().parents[1]
datas = [
    (str(root / "TRPG_System" / "api" / "web"), "TRPG_System/api/web"),
    (str(root / "TRPG_System" / "ai" / "prompt_templates.json"), "TRPG_System/ai"),
    (str(root / "TRPG_System" / "ai" / "provider_config.json"), "TRPG_System/ai"),
    (str(root / "TRPG_System" / "cases" / "case_packages" / "sample_museum_case.json"), "TRPG_System/cases/case_packages"),
    (str(root / "TRPG_System" / "rules" / "rules_config.json"), "TRPG_System/rules"),
    (str(root / "TRPG_System" / "status" / "Buff_Debuff.json"), "TRPG_System/status"),
    (str(root / "TRPG_System" / "users" / "auth_config.json"), "TRPG_System/users"),
]

a = Analysis(
    [str(root / "desktop_launcher.pyw")],
    pathex=[str(root)],
    binaries=[],
    datas=datas,
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["cryptography"],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="SoloTRPG",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="SoloTRPG",
)
