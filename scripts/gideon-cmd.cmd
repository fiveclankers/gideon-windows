@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
for %%I in ("%SCRIPT_DIR%..") do set "REPO_ROOT=%%~fI"
set "VENV_PY=%REPO_ROOT%\.venv\Scripts\python.exe"
if exist "%VENV_PY%" (
    "%VENV_PY%" "%REPO_ROOT%\scripts\gideon_flux_cmd.py" %*
    exit /b %ERRORLEVEL%
)
python "%REPO_ROOT%\scripts\gideon_flux_cmd.py" %*
exit /b %ERRORLEVEL%
