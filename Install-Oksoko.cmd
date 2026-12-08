@echo off
rem Double-click to install Oksoko for this Windows user and open its panel.
rem Installs Python 3.11+ per user through WinGet only when none is found. No administrator rights are needed.
setlocal
echo Installing Oksoko for %USERNAME%...
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install.ps1" -InstallPython -OpenPanel
if errorlevel 1 (
    echo.
    echo Oksoko installation did not finish. Read the message above, then close this window.
    pause
    exit /b 1
)
echo.
echo Oksoko is installed and its panel is open in your browser. Open it later from the Start menu: Oksoko.
timeout /t 8 /nobreak >nul 2>&1
exit /b 0
