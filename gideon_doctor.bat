@echo off
setlocal
chcp 65001 >nul
set "GIDEON_NO_PAUSE=0"
for %%A in (%*) do (
    if /I "%%~A"=="--no-pause" set "GIDEON_NO_PAUSE=1"
    if /I "%%~A"=="--json" set "GIDEON_NO_PAUSE=1"
)
"%~dp0.venv\Scripts\python.exe" "%~dp0doctor_win.py" %*
set "EXIT_CODE=%ERRORLEVEL%"
if "%GIDEON_NO_PAUSE%"=="0" (
    echo.
    pause
)
exit /b %EXIT_CODE%
