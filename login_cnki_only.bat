@echo off
setlocal

set "SCRIPT_DIR=%~dp0"
set "PY_SCRIPT=%SCRIPT_DIR%cnki_browser_pipeline.py"
set "PYTHON_EXE=D:\Anaconda\python.exe"

echo.
echo === CNKI login-only mode ===
echo Script: %PY_SCRIPT%
echo Browser profile: %SCRIPT_DIR%browser_profile\cnki
echo Proxy mode: direct connection for this CNKI browser
echo.
echo A real browser will open. Log in to CNKI and complete any verification.
echo After login is confirmed in the browser, return here and press Enter.
echo This mode only saves the login profile and will not start batch retrieval.
echo.

if not exist "%PY_SCRIPT%" (
    echo ERROR: Python script not found.
    pause
    exit /b 1
)

if not exist "%PYTHON_EXE%" (
    echo ERROR: Python executable not found:
    echo %PYTHON_EXE%
    pause
    exit /b 1
)

"%PYTHON_EXE%" "%PY_SCRIPT%" --login-only --no-proxy

echo.
if errorlevel 1 (
    echo === Login-only mode failed. Check the messages above. ===
) else (
    echo === Login profile saved. You can now run run_kg_cnki_browser_retrieval.bat. ===
)
pause
