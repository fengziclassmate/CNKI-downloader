@echo off
setlocal

set "SCRIPT_DIR=%~dp0"
set "PY_SCRIPT=%SCRIPT_DIR%cnki_browser_pipeline.py"
set "PYTHON_EXE=D:\Anaconda\python.exe"

set "JOBS=Gov,Market,Citizen"
REM 0 means all result pages for every query.
set "LIMIT=0"
REM 0 means all query terms in every agent group.
set "MAX_QUERIES=0"
set "FILE_TYPE=pdf"
REM Keep this low. 1 is safest for CNKI slider verification; raise to 2-3 only if stable.
set "DIRECT_CONCURRENCY=1"
REM When slider verification appears, the script checks every N seconds after you solve it manually.
set "VERIFICATION_POLL_SECONDS=5"
REM Wait a little after manual verification to reduce repeated verification.
set "VERIFICATION_COOLDOWN_SECONDS=20"
REM Avoid blocking forever if verification detection is wrong or the page does not recover.
set "VERIFICATION_MAX_WAIT_SECONDS=600"
REM One-time migration only. Set to 1 if you are sure old download_state.json queries were already fully scanned.
set "ASSUME_EXISTING_STATES_COMPLETE=0"
REM Set to 1 only when you want completed queries with failed saved items to reopen result pages.
set "REOPEN_COMPLETE_QUERIES=0"
REM Set to 1 to make this CNKI browser ignore system HTTP/SOCKS proxy.
set "NO_PROXY_FOR_CNKI=1"
set "EXTRA_ARGS="
if "%ASSUME_EXISTING_STATES_COMPLETE%"=="1" set "EXTRA_ARGS=%EXTRA_ARGS% --assume-existing-states-complete"
if "%REOPEN_COMPLETE_QUERIES%"=="1" set "EXTRA_ARGS=%EXTRA_ARGS% --reopen-complete-queries"
if "%NO_PROXY_FOR_CNKI%"=="1" set "EXTRA_ARGS=%EXTRA_ARGS% --no-proxy"

echo.
echo === CNKI browser-mode KG retrieval ===
echo Script: %PY_SCRIPT%
echo Jobs: %JOBS%
echo Limit per query: %LIMIT%
echo Max queries per job: %MAX_QUERIES%
echo Preferred file type: %FILE_TYPE%
echo Direct download concurrency: %DIRECT_CONCURRENCY%
echo Verification poll seconds: %VERIFICATION_POLL_SECONDS%
echo Verification cooldown seconds: %VERIFICATION_COOLDOWN_SECONDS%
echo Verification max wait seconds: %VERIFICATION_MAX_WAIT_SECONDS%
echo Assume existing states complete: %ASSUME_EXISTING_STATES_COMPLETE%
echo Reopen complete queries: %REOPEN_COMPLETE_QUERIES%
echo No proxy for CNKI browser: %NO_PROXY_FOR_CNKI%
echo Output root: C:\Users\25371\Desktop\multiAgents\data\CNKI_AKG
echo.
echo A real browser will open. Log in to CNKI and complete verification there.
echo Then return to this window and press Enter when prompted.
echo During retrieval, inspect or complete suspected verification pages in the browser, then press Enter here to continue.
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

"%PYTHON_EXE%" "%PY_SCRIPT%" --jobs "%JOBS%" --limit %LIMIT% --max-queries %MAX_QUERIES% --file-type %FILE_TYPE% --direct-concurrency %DIRECT_CONCURRENCY% --verification-poll-seconds %VERIFICATION_POLL_SECONDS% --verification-cooldown-seconds %VERIFICATION_COOLDOWN_SECONDS% --verification-max-wait-seconds %VERIFICATION_MAX_WAIT_SECONDS% %EXTRA_ARGS%

echo.
if errorlevel 1 (
    echo === Failed. Check the messages above. ===
) else (
    echo === Finished. PDFs have been copied to the agent knowledge folders. ===
)
pause
