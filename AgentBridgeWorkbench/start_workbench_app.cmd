@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
where pythonw.exe >nul 2>&1
if %ERRORLEVEL%==0 (
  start "" pythonw.exe -B "%SCRIPT_DIR%launch_workbench_app.py" %*
) else (
  python.exe -B "%SCRIPT_DIR%launch_workbench_app.py" %*
)
endlocal
