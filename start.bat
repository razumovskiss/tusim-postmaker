@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo Virtual environment was not found.
  echo Run the installation steps from README.md first.
  pause
  exit /b 1
)

call .venv\Scripts\activate.bat
python -m app.main
set EXIT_CODE=%ERRORLEVEL%
echo.
echo The bot has stopped. Exit code: %EXIT_CODE%
pause
exit /b %EXIT_CODE%
