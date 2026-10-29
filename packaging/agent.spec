# agent.spec — PyInstaller spec: the controlled-side agent as ONE Windows exe.
#
# Build (from the repo root, on Windows, with the build venv active):
#     pyinstaller --noconfirm --clean packaging\agent.spec
# Result:
#     dist\agent.exe          (self-contained; mss/aiortc/av are bundled)
#
# Why a spec instead of plain `pyinstaller agent.py`:
#   * same-directory private modules (rcpb, h265, roi, gamepad, ldplayer)
#     are imported through a try/except + sys.path dance — the spec pins
#     them as hiddenimports so the frozen exe really contains them;
#   * aiortc lazily imports its codec modules and pylibsrtp/cryptography
#     load native code that static analysis can miss;
#   * console stays ON: the agent is a service-style tool, its log IS the
#     user interface (like the original's console output).
#
# NOTE (ViGEmBus — deliberately NOT required): the original OSLink agent
# installs the ViGEmBus driver and creates a virtual Xbox controller so the
# Windows machine "sees" real gamepad hardware. The replica instead maps
# gamepad snapshots to keyboard events (desktop profile) or ADB
# KEYCODE_BUTTON_* events into the LDPlayer guest (android profile) — no
# kernel driver, no code-signing headaches. If you ever want true
# virtual-gamepad passthrough, that is the vXbox/ViGEmBus route and it is
# documented in docs/OSLINK_WINDOWS_ANALYSIS.md, not shipped here.

# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path

root = Path(SPECPATH).parent          # repo root (packaging/..)

a = Analysis(
    [str(root / "controlled" / "agent.py")],
    pathex=[str(root / "controlled")],
    binaries=[],
    datas=[],
    hiddenimports=[
        # same-dir companions of agent.py (sys.path dance hides them)
        "rcpb", "h265", "roi", "gamepad", "ldplayer",
        # aiortc's lazily-resolved codec plane + native deps
        "aiortc.codecs.h264", "aiortc.codecs.vp8",
        "aiortc.contrib.media",
        "pylibsrtp", "cryptography", "google_crc32c", "pyee",
        "aioice", "websockets", "mss",
        # av (PyAV) binaries are collected as package data automatically,
        # but name it so a stripped environment still works
        "av",
    ],
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "pytest"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="agent",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,            # UPX breaks some PyAV/aiortc native libs — leave off
    console=True,          # the agent's console IS its UI
    disable_windowed_traceback=False,
)
