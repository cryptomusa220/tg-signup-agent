@echo off
cd /d "%~dp0"
echo Bot is running. Keep this window open. Close it to stop the bot.
venv\Scripts\python bot.py
pause
