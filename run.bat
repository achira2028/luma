@echo off
cd /d "%~dp0"

if not exist "venv\Scripts\pythonw.exe" (
    echo First-time setup: installing dependencies...
    python -m venv venv
    if errorlevel 1 (
        echo [ERROR] Python not found. Please install Python 3.10+ with "Add python.exe to PATH".
        pause
        exit /b 1
    )
    venv\Scripts\python.exe -m pip install --upgrade pip
    venv\Scripts\python.exe -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Failed to install dependencies.
        pause
        exit /b 1
    )
)

start "" "venv\Scripts\pythonw.exe" "main.py"
