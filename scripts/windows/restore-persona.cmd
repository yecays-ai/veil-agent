@echo off
rem Ticket 214: double-click to pick an earlier saved persona and put it back.
cd /d "%~dp0..\.."
set PYTHONUTF8=1
".venv\Scripts\python.exe" -m scripts.windows.restore_persona %*
echo.
pause
