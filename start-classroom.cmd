@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Follow the setup instructions in CLASSROOM.md first.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -X utf8 -m classroom --open
if errorlevel 1 pause
