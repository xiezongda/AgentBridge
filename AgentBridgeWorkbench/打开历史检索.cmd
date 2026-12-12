@echo off
setlocal
set "VIEWER=%~dp0scripts\history_viewer.py"
set "HISTORY=%~dp0data\antigravity_history\history.sqlite3"
where pythonw.exe >nul 2>&1
if errorlevel 1 (
    python.exe -B "%VIEWER%" --db "%HISTORY%"
    if errorlevel 1 pause
) else (
    start "" pythonw.exe -B "%VIEWER%" --db "%HISTORY%"
)
endlocal
