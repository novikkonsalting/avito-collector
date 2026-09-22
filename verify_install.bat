@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo NOT INSTALLED
  pause
  exit /b 1
)
echo Installed runtime:
".venv\Scripts\python.exe" -m avito_collector.cli version
echo.
".venv\Scripts\python.exe" -m avito_collector.cli db-check --config config.toml
echo.
pause
