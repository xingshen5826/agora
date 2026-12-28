@echo off
chcp 65001 >nul
cd /d "%~dp0"

if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" "agora_updater.py"
    exit /b 0
)
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" "agora_updater.py"
    exit /b %ERRORLEVEL%
)

where pythonw >nul 2>nul
if %ERRORLEVEL%==0 (
    start "" pythonw "agora_updater.py"
    exit /b 0
)

python "agora_updater.py"
if %ERRORLEVEL% neq 0 pause
