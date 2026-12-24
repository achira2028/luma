@echo off
cd /d "%~dp0"

echo ==================================================
echo  Building Luma.exe (Windows 11)
echo ==================================================

python --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python not found! Please install Python 3.10+ from https://www.python.org/downloads/
    echo         Make sure to check "Add python.exe to PATH" during installation.
    pause
    exit /b 1
)

if not exist "venv\Scripts\python.exe" (
    echo [1/4] Creating Virtual Environment...
    python -m venv venv
    if errorlevel 1 (
        echo [ERROR] Failed to create venv.
        pause
        exit /b 1
    )
)

echo [2/4] Installing dependencies from requirements.txt...
venv\Scripts\python.exe -m pip install --upgrade pip
venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 (
    echo [ERROR] Failed to install dependencies.
    pause
    exit /b 1
)

echo [3/4] Installing PyInstaller...
venv\Scripts\python.exe -m pip install pyinstaller
if errorlevel 1 (
    echo [ERROR] Failed to install PyInstaller.
    pause
    exit /b 1
)

echo [4/4] Packaging Luma.exe...
venv\Scripts\pyinstaller.exe --noconfirm --clean --onefile --windowed --name "Luma" --icon "app.ico" --add-data "app.ico;." --collect-all winocr --collect-data certifi main.py
if errorlevel 1 (
    echo [ERROR] PyInstaller build failed.
    pause
    exit /b 1
)

if exist ".env" (
    copy /Y ".env" "dist\.env" >nul
) else if exist ".env.example" (
    copy /Y ".env.example" "dist\.env.example" >nul
)

echo.
echo ==================================================
echo  Build Complete!
echo  Your app is ready at: dist\Luma.exe
echo ==================================================
pause
