@echo off
cd /d "%~dp0"
set "STARTUP=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
> "%STARTUP%\signup-bot.vbs" echo CreateObject("WScript.Shell").Run """%~dp0start_hidden.vbs""", 0, False
echo The bot will now start by itself, hidden, every time Windows starts.
echo Starting it now as well...
wscript "%~dp0start_hidden.vbs"
pause
