@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "ERRORLEVEL="
set "APS_POWERSHELL=%SystemRoot%\Sysnative\WindowsPowerShell\v1.0\powershell.exe"
if not exist "%APS_POWERSHELL%" set "APS_POWERSHELL=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
cd /d "%~dp0"
"%APS_POWERSHELL%" -NoProfile -ExecutionPolicy Bypass -File "%~dp0Install.ps1"
set "APS_RESULT=%ERRORLEVEL%"
if not "%APS_RESULT%"=="0" echo Deployment failed. See the message above and README.txt.
pause
exit /b %APS_RESULT%
