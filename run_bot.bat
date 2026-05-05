@echo off
title Wheel Strategy Bot
echo ============================================================
echo   Wheel Strategy Bot - Starting...
echo   Time: %DATE% %TIME%
echo ============================================================
echo.

cd /d "%~dp0"

:: Run the bot (restarts automatically if it crashes)
:loop
echo [%TIME%] Starting wheel_bot.py...
python wheel_bot.py
echo.
echo [%TIME%] Bot exited. Restarting in 60 seconds... (Ctrl+C to stop)
timeout /t 60 /nobreak
goto loop
