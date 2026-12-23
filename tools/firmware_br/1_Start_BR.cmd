@echo off
setlocal
set "PSModulePath="
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_br.ps1" %*
set "BR_EXIT=%ERRORLEVEL%"
echo.
pause
exit /b %BR_EXIT%
