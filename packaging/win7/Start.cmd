@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "ERRORLEVEL="
set "APS_START_CMD_LOCAL_TIME=%DATE% %TIME%"
set "APS_POWERSHELL=%SystemRoot%\Sysnative\WindowsPowerShell\v1.0\powershell.exe"
if not exist "%APS_POWERSHELL%" set "APS_POWERSHELL=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
"%APS_POWERSHELL%" -NoProfile -ExecutionPolicy Bypass -File "%~dp0Start.ps1" -Mode Start
set "APS_RESULT=%ERRORLEVEL%"
if not "%APS_RESULT%"=="0" pause
exit /b %APS_RESULT%
