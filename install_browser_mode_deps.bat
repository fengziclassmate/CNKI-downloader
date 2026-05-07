@echo off
setlocal

echo === Installing browser mode dependencies ===
python -m pip install playwright
if errorlevel 1 (
    echo Failed to install the Python playwright package.
    pause
    exit /b 1
)

python -m playwright install chromium
if errorlevel 1 (
    echo Failed to install Playwright Chromium.
    pause
    exit /b 1
)

echo.
echo Finished. You can now run run_kg_cnki_browser_retrieval.bat.
pause
