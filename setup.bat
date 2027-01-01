@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
if not exist ".local-tmp" mkdir ".local-tmp"
set "TEMP=%CD%\.local-tmp"
set "TMP=%TEMP%"
if exist ".venv\Scripts\python.exe" goto check_existing_python
for %%V in (3.12 3.11) do (
    py -%%V -c "import sys; assert (3, 11) <= sys.version_info[:2] < (3, 13)" >nul 2>&1
    if not errorlevel 1 (
        py -%%V -m venv .venv
        if errorlevel 1 goto failed
        goto install
    )
)
goto no_python
:check_existing_python
".venv\Scripts\python.exe" -c "import sys; assert (3, 11) <= sys.version_info[:2] < (3, 13)" >nul 2>&1
if errorlevel 1 goto no_python
:install
".venv\Scripts\python.exe" -m ensurepip --upgrade
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -m pip install --no-cache-dir -r requirements.lock.txt
if errorlevel 1 goto failed
echo Installing the pinned Nowhere runtime in an isolated Python environment...
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install-nowhere.ps1" -RepositoryPath "%CD%" -BootstrapPythonPath "%CD%\.venv\Scripts\python.exe"
if errorlevel 1 echo Warning: Nowhere is unavailable; the rest of VEIL setup will continue. Run setup.bat again after resolving the Nowhere installation error.
".venv\Scripts\python.exe" -m playwright install chromium
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -m veil.integrations.setup_fetch
if errorlevel 1 goto failed
if /i "%~1"=="--update" exit /b 0
echo Installed. Follow README.md to add your local persona and .env, then open start.bat.
pause
exit /b 0
:no_python
echo Python 3.11 or 3.12 is required. See README.md; install Python on your preferred drive.
if /i not "%~1"=="--update" pause
exit /b 1
:failed
echo Setup failed. Your local persona and chat data have not been replaced.
if /i not "%~1"=="--update" pause
exit /b 1
