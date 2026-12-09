# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for WhatsApp Recall.
# Build: uv run pyinstaller whatsapp-recall.spec

from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

# The Claude plugin ships inside the app, so Settings can save it as the zip
# Claude Desktop uploads (core.plugin_dir finds it at _MEIPASS/cowork-plugin).
# Each file goes to its own folder; Python caches stay out.
plugin_files = [
    (str(p), str(Path("cowork-plugin") / p.parent.relative_to("cowork-plugin")))
    for p in Path("cowork-plugin").rglob("*")
    if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
]

a = Analysis(
    ["src/whatsapp_recall/cli.py"],
    pathex=["src"],
    binaries=[],
    datas=[
        ("installer/icon.ico", "."),
        *plugin_files,
    ],
    hiddenimports=[
        # crypto deps from iphone_backup_decrypt
        "Crypto",
        "Crypto.Cipher",
        "Crypto.Cipher.AES",
        "Crypto.Protocol",
        "Crypto.Protocol.KDF",
        "Crypto.Hash",
        "Crypto.Hash.SHA256",
        *collect_submodules("iphone_backup_decrypt"),
        # Time zone names -> rules for local message times (localtz.py).
        # Windows ships no tz database; tzdata's hook bundles its data files.
        "zoneinfo",
        "tzdata",
    ],
    # PySide6 ships PyInstaller hooks that pull in the needed Qt plugins
    # (platform, network for the single-instance local socket). Exclude the
    # heavy Qt modules the app never touches to keep the bundle smaller.
    hookspath=[],
    runtime_hooks=[],
    excludes=[
        "PySide6.QtQml", "PySide6.QtQuick", "PySide6.QtQuick3D",
        "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets",
        "PySide6.Qt3DCore", "PySide6.QtMultimedia", "PySide6.QtCharts",
        "PySide6.QtDataVisualization", "PySide6.QtPdf", "PySide6.QtSql",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="whatsapp-recall",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,        # no terminal window for end users
    icon="installer/icon.ico",
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    name="whatsapp-recall",
)
