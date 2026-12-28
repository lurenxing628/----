@echo off
rem Win7 build script (onedir)
rem Requirements:
rem - Python 3.8.x x64 in the isolated build venv created by setup_win7_build.bat
rem - PyInstaller 4.10
rem - Win7-compatible Go 1.27 toolchain: APS_GO_WIN7_BIN, or go.exe on PATH

setlocal EnableExtensions DisableDelayedExpansion
set "ERRORLEVEL="
pushd "%~dp0" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Failed to switch to repository root: "%~dp0"
    exit /b 1
)

rem Keep UTF-8 console for non-ASCII app name/path
chcp 65001 >nul 2>&1

echo [build] repo: "%CD%"

rem 1) The isolated build venv is the only build interpreter; preflight and PyInstaller both use it by absolute path
set "APS_BUILD_PYTHON=%CD%\.venv-win7-build\Scripts\python.exe"
if not exist "%APS_BUILD_PYTHON%" (
  echo [build] .venv-win7-build\Scripts\python.exe not found. Run setup_win7_build.bat first.
  popd >nul 2>&1
  endlocal & exit /b 2
)
set "VIRTUAL_ENV=%CD%\.venv-win7-build"
set "PATH=%CD%\.venv-win7-build\Scripts;%PATH%"
set "PYTHONHOME="
echo [build] python: "%APS_BUILD_PYTHON%"

rem 2) Check Python, offline dependencies and SQLite JSON1 before deleting build artifacts
"%APS_BUILD_PYTHON%" scripts\check_win7_build.py
if not %errorlevel%==0 (
  echo [build] Win7 build preflight failed. Run setup_win7_build.bat first.
  popd >nul 2>&1
  endlocal & exit /b 2
)

rem 3) Resolve, verify and pre-build the Win7 Go 1.27 computation kernel before deleting build/dist
set "APS_GO=%APS_GO_WIN7_BIN%"
if not defined APS_GO for %%G in (go.exe) do set "APS_GO=%%~$PATH:G"
if not defined APS_GO (
  echo [build] Go toolchain not found. Set APS_GO_WIN7_BIN to go.exe of the Win7-compatible Go 1.27 toolchain.
  set "RC=10"
  goto :report
)
set "GOTOOLCHAIN=local"
set "GOFLAGS="
set "GOENV=off"
set "GOWORK=off"
"%APS_GO%" version | findstr /c:"go version go1.27" >nul 2>&1
if errorlevel 1 (
  echo [build] "%APS_GO%" is not the Win7-compatible Go 1.27 toolchain. Set APS_GO_WIN7_BIN.
  set "RC=10"
  goto :report
)
echo [build] go: "%APS_GO%"
set "APS_SOLVER_STAGE=%TEMP%\aps-solver-stage-%RANDOM%-%RANDOM%.exe"
if exist "%APS_SOLVER_STAGE%" del /f /q "%APS_SOLVER_STAGE%" >nul 2>&1
set "GOOS=windows"
set "GOARCH=amd64"
set "GOAMD64=v1"
set "CGO_ENABLED=0"
"%APS_GO%" -C solver_go build -o "%APS_SOLVER_STAGE%" ./cmd/aps-solver
if not "%ERRORLEVEL%"=="0" (
  set "RC=11"
  goto :report
)
"%APS_GO%" -C solver_go run ./cmd/gatecheck -check-pe "%APS_SOLVER_STAGE%"
if not "%ERRORLEVEL%"=="0" (
  set "RC=11"
  goto :report
)

rem 4) Clean old artifacts
if exist build rmdir /s /q build >nul 2>&1
if exist build (
  echo [build] Failed to remove the build directory.
  set "RC=3"
  goto :report
)
if exist dist rmdir /s /q dist >nul 2>&1
if exist dist (
  echo [build] Failed to remove the dist directory.
  set "RC=4"
  goto :report
)

rem 5) Build PyInstaller bundle and place the pre-built Go computation kernel
echo [build] Run PyInstaller (onedir)...
"%APS_BUILD_PYTHON%" -m PyInstaller --noconfirm --clean --onedir --windowed ^
  --add-data "templates;templates" ^
  --add-data "static;static" ^
  --add-data "schema.sql;." ^
  --name "排产系统" ^
  app.py
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" goto :report
"%APS_BUILD_PYTHON%" scripts\portable_release.py check-sqlite "dist\排产系统"
if not "%ERRORLEVEL%"=="0" set "RC=9"
if not "%RC%"=="0" goto :report
if not exist "%CD%\dist\排产系统\tools\solver" mkdir "%CD%\dist\排产系统\tools\solver"
copy /y "%APS_SOLVER_STAGE%" "%CD%\dist\排产系统\tools\solver\aps-solver.exe" >nul
if not "%ERRORLEVEL%"=="0" set "RC=11"

:report
if defined APS_SOLVER_STAGE if exist "%APS_SOLVER_STAGE%" del /f /q "%APS_SOLVER_STAGE%" >nul 2>&1
echo.
if %RC%==0 (
  echo [build] PASS. dist folder created.
  echo [build] Next: "%APS_BUILD_PYTHON%" validate_dist_exe.py "dist\排产系统\排产系统.exe"
) else (
  echo [build] FAIL ^(exit=%RC%^)
)

popd >nul 2>&1
endlocal & exit /b %RC%
