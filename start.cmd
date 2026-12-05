@echo off
setlocal
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src"
if exist "%~dp0.state\playwright" set "PLAYWRIGHT_BROWSERS_PATH=%~dp0.state\playwright"
if not exist ".venv\Scripts\python.exe" (
    echo Run install.ps1 first.
    exit /b 1
)
".venv\Scripts\python.exe" -m gemini_computer_use serve
