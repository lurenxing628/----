@echo off
REM Keep the CMD entry ASCII; all Unicode paths and logs stay in PowerShell.
setlocal EnableExtensions DisableDelayedExpansion
set "ERRORLEVEL="
set "APS_START_CMD_LOCAL_TIME=%DATE% %TIME%"
set "APS_POWERSHELL=%SystemRoot%\Sysnative\WindowsPowerShell\v1.0\powershell.exe"
if not exist "%APS_POWERSHELL%" set "APS_POWERSHELL=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
if not exist "%APS_POWERSHELL%" (
  echo [launcher] Windows PowerShell is required to start APS.
  pause
  exit /b 12
)
if not exist "%~dp0aps-launcher.ps1" (
  echo [launcher] aps-launcher.ps1 is missing. Extract the complete APS package.
  pause
  exit /b 12
)
"%APS_POWERSHELL%" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%~dp0aps-launcher.ps1"
set "LAUNCH_RC=%ERRORLEVEL%"
if not "%LAUNCH_RC%"=="0" pause
exit /b %LAUNCH_RC%
