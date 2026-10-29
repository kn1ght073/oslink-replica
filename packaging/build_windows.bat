@echo off
REM ─────────────────────────────────────────────────────────────────────────
REM build_windows.bat — package the controlled-side agent as dist\agent.exe
REM
REM Run from the REPO ROOT on the Windows machine:
REM     packaging\build_windows.bat
REM
REM Requires: Windows 10/11, Python 3.10+ on PATH (py launcher works too —
REM edit the PY var below if needed). Everything else is installed into a
REM throwaway .venv-build — your system Python stays untouched.
REM
REM The exe bundles mss + aiortc + PyAV + websockets and the private modules
REM (rcpb, h265, roi, gamepad, ldplayer). Usage is identical to agent.py:
REM     agent.exe --server wss://your-server:8443 --room demo --token ...
REM     agent.exe --server ... --ldplayer          (LDPlayer accurate mode)
REM     agent.exe --server ... --codec h265        (HEVC when supported)
REM
REM NOTE: no ViGEmBus driver is needed — the replica maps gamepads to keys
REM (desktop) or ADB button events (LDPlayer mode). See packaging/agent.spec.
REM ─────────────────────────────────────────────────────────────────────────
setlocal
cd /d "%~dp0.."
set "PY=python"
where %PY% >nul 2>nul || set "PY=py -3"

echo [1/4] creating build venv (.venv-build)...
%PY% -m venv .venv-build || goto :fail
call .venv-build\Scripts\activate.bat

echo [2/4] installing dependencies (aiortc/av first run downloads wheels)...
python -m pip install --upgrade pip >nul
python -m pip install aiortc mss numpy av websockets pyinstaller || goto :fail

echo [3/4] running PyInstaller (agent.spec)...
python -m PyInstaller --noconfirm --clean packaging\agent.spec || goto :fail

echo [4/4] done.
echo.
echo     dist\agent.exe  —  copy anywhere on Windows and run, e.g.
echo     agent.exe --server wss://your-server:8443 --room demo --token changeme-dev-token
echo.
echo (build artifacts: build\, .venv-build\, agent.spec is under packaging\)
goto :eof

:fail
echo BUILD FAILED — see the output above.
exit /b 1
