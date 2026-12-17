@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Create the publisher virtual environment using the setup steps in README.md.
    pause
    exit /b 1
)
set "PYTHONUTF8=1"
".venv\Scripts\python.exe" main.py --browser existing %*
set "PUBLISHER_EXIT=%errorlevel%"
echo.
pause
exit /b %PUBLISHER_EXIT%
