@echo off
rem Chrome multi-session console launcher
cd /d "%~dp0"

where pythonw >nul 2>nul
if not errorlevel 1 (
  start "" pythonw "%~dp0server.py"
  exit /b 0
)

where python >nul 2>nul
if not errorlevel 1 (
  start "" python "%~dp0server.py"
  exit /b 0
)

where py >nul 2>nul
if not errorlevel 1 (
  start "" py -3 "%~dp0server.py"
  exit /b 0
)

echo Python 3 not found. Please install Python 3 and try again.
pause
