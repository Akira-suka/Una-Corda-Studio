@echo off
setlocal
pushd "%~dp0"
if not exist native\unacorda.dll (
  powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0build.ps1"
  if errorlevel 1 goto :failed
)
where pythonw.exe >nul 2>nul
if not errorlevel 1 (
  start "" pythonw.exe -X utf8 "%~dp0piano_ui.py"
  if errorlevel 1 goto :failed
  popd
  exit /b 0
)
python -X utf8 "%~dp0piano_ui.py"
if errorlevel 1 goto :failed
popd
exit /b 0
:failed
pause
popd
exit /b 1
