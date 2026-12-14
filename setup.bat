@echo off
cd /d "%~dp0"
echo ==== Signup bot setup ====
where python >nul 2>nul
if errorlevel 1 (
  echo Python was not found. Install Python 3.12 from python.org and tick "Add python.exe to PATH".
  pause
  exit /b 1
)
if not exist venv (
  echo Creating virtual environment...
  python -m venv venv
)
echo Installing packages...
venv\Scripts\python -m pip install --upgrade pip
venv\Scripts\python -m pip install -r requirements.txt
if errorlevel 1 (
  echo Package install failed. Check your internet and run setup.bat again.
  pause
  exit /b 1
)
echo Downloading the browser (Chromium)...
venv\Scripts\python -m playwright install chromium
if not exist .env copy .env.example .env >nul
echo.
echo Done. Now put your BOT_TOKEN in the .env file (Notepad is opening).
notepad .env
pause
