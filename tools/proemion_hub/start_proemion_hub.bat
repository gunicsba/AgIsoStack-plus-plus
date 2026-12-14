@echo off
rem Starts the Proemion CANlink hub on ports 30000-30004.
rem Extra options are passed on, for example: start_proemion_hub.bat -v
title Proemion hub
cd /d "%~dp0"

where py >nul 2>nul
if %errorlevel%==0 (
    py -3 proemion_hub.py %*
) else (
    python proemion_hub.py %*
)

echo.
echo The hub has stopped.
pause
