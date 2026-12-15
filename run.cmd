@echo off
setlocal
if not exist "%~dp0runtime\" if exist "%~dp0run-dev.cmd" "%~dp0run-dev.cmd"
pushd "%~dp0"
for %%F in (runtime\app-files.txt runtime\pythonw.exe runtime\python.exe runtime\python311.dll runtime\python311._pth runtime\DLLs\_tkinter.pyd runtime\tcl\tk8.6\tk.tcl runtime\Lib\encodings\__init__.py runtime\Lib\site-packages\numpy\__init__.py assets\icon.ico) do if not exist "%%F" (
  echo Missing file: "%%F"
  goto incomplete
)
for /f "usebackq delims=" %%F in ("runtime\app-files.txt") do if not exist "%%F" (
  echo Missing file: "%%F"
  goto incomplete
)
set "TCL_LIBRARY=%~dp0runtime\tcl\tcl8.6"
set "TK_LIBRARY=%~dp0runtime\tcl\tk8.6"
start "" "%~dp0runtime\pythonw.exe" -B -X utf8 "%~dp0piano_ui.py"
if errorlevel 1 goto incomplete
popd
exit /b 0
:incomplete
echo Portable runtime missing or unavailable. Fully extract UnaCorda-Studio.zip and try again.
echo For a source checkout use run-dev.cmd.
pause
popd
exit /b 1
