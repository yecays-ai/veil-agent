@echo off
setlocal
cd /d "%~dp0"
where node >nul 2>nul
if errorlevel 1 (
  echo Please install Node.js 24 or newer first.
  goto failed
)
call npm ci --prefix desktop --no-audit --no-fund
if errorlevel 1 goto failed
node desktop/node_modules/electron/install.js
if errorlevel 1 goto failed
if /i "%~1"=="--update" exit /b 0
call npm run build:frontend --prefix desktop
if errorlevel 1 goto failed
echo Ready. Double-click start-desktop.vbs in the Agent folder.
pause
exit /b 0
:failed
if /i not "%~1"=="--update" pause
exit /b 1
