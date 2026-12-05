@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Run install.ps1 first.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" "start-public.py" %*
if errorlevel 1 (
    pause
    exit /b 1
)
