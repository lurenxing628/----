# APS Win7 portable packaging pipeline:
# Builds the self-contained portable ZIP (dist\APS_Portable_Win7_x64.zip).
#
# Run:
#   powershell -NoProfile -ExecutionPolicy Bypass -File packaging/win7/package_win7.ps1
#
# NOTE (Windows PowerShell 5.1):
# Keep this script ASCII-only with LF line endings to avoid ParserError when saved as UTF-8 without BOM.
# The version guard below is the first statement and must keep parsing under PowerShell 2.0,
# so an older host reports a readable error and exit code 2 instead of a silent success.

if ($PSVersionTable.PSVersion -lt [Version]"5.1") {
    [Console]::Error.WriteLine("[package_win7] ERROR: Windows PowerShell 5.1 or newer is required; this host runs " + $PSVersionTable.PSVersion + ".")
    exit 2
}

if ($args.Count -gt 0) {
    [Console]::Error.WriteLine("[package_win7] ERROR: package_win7.ps1 takes no arguments; only the portable ZIP build is supported.")
    exit 2
}

$ErrorActionPreference = "Stop"
# Console/native-process encoding is separate from the .ps1 source encoding.
chcp 65001 | Out-Null
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom
$env:PYTHONIOENCODING = "utf-8"
$script:AppName = -join ([char[]](25490, 20135, 31995, 32479))
$script:AppExeName = $script:AppName + ".exe"

function Resolve-RepoRoot {
    # This script lives in: <repo>/packaging/win7/package_win7.ps1
    # So repo root is 2 levels up from $PSScriptRoot.
    return (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "../..")).Path
}

function Test-PathOrThrow([string]$path, [string]$message) {
    if (-not (Test-Path -LiteralPath $path)) {
        throw $message
    }
}

function Invoke-CmdBat([string]$bat) {
    & $env:ComSpec /d /e:on /v:off /c $bat
    if ($LASTEXITCODE -ne 0) {
        throw "$bat failed (exit=$LASTEXITCODE)"
    }
}

function Remove-PathWithRetry([string]$path) {
    if (-not (Test-Path -LiteralPath $path)) {
        return
    }

    for ($i = 0; $i -lt 3; $i++) {
        try {
            Remove-Item -LiteralPath $path -Recurse -Force
            return
        } catch {
            if ($i -ge 2) {
                throw
            }
            Start-Sleep -Seconds 2
        }
    }
}

function Test-DistExeStartup([string]$distDir) {
    $exe = Join-Path $distDir $script:AppExeName
    Test-PathOrThrow $exe "Main exe not found: $exe"

    & $pythonExe validate_dist_exe.py "$exe"
    if ($LASTEXITCODE -ne 0) {
        throw "validate_dist_exe.py failed (exit=$LASTEXITCODE)."
    }
}

function Resolve-PythonExe([string]$repoRoot) {
    # The isolated build venv carries the staged JSON1 SQLite and is the only build interpreter.
    $venvPython = Join-Path $repoRoot ".venv-win7-build\Scripts\python.exe"
    if (-not (Test-Path -LiteralPath $venvPython -PathType Leaf)) {
        throw "Build venv python not found: $venvPython. Run setup_win7_build.bat first."
    }
    return $venvPython
}

function Initialize-OfflineChrome109([string]$stagingRoot) {
    $manifestPath = "packaging\win7\offline-manifest.json"
    Test-PathOrThrow $manifestPath "Missing offline manifest: $manifestPath"
    $manifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $entries = @($manifest.files | Where-Object { $_.name -eq "ungoogled-chromium" })
    if ($entries.Count -ne 1) {
        throw "Offline manifest must contain exactly one ungoogled-chromium entry."
    }
    $entry = $entries[0]
    $relPath = ([string]$entry.path) -replace '/', '\'
    $expectedSize = [int64]$entry.size
    if (-not $relPath -or $expectedSize -le 0) {
        throw "Invalid ungoogled-chromium entry in offline manifest."
    }

    $candidates = @(
        (Join-Path "offline\win7" $relPath),
        $relPath
    )
    $zipPath = $null
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            $zipPath = $candidate
            break
        }
    }
    if (-not $zipPath) {
        throw ("Missing locked offline Chrome 109 archive. Expected one of: " + ($candidates -join ", "))
    }
    $actualSize = (Get-Item -LiteralPath $zipPath).Length
    if ($actualSize -ne $expectedSize) {
        throw ("Offline Chrome 109 archive size mismatch for " + $zipPath + ": expected " + $expectedSize + ", got " + $actualSize)
    }

    Remove-PathWithRetry $stagingRoot
    New-Item -ItemType Directory -Path $stagingRoot | Out-Null

    Expand-Archive -LiteralPath $zipPath -DestinationPath $stagingRoot -Force

    $found = @(Get-ChildItem -LiteralPath $stagingRoot -Recurse -Filter "chrome.exe" -File -ErrorAction SilentlyContinue)
    if ($found.Count -ne 1) {
        throw ("Expected exactly one chrome.exe inside zip " + $zipPath + ", found " + $found.Count)
    }
    return $found[0].Directory.FullName
}

function New-ChromeRuntimePayload([string]$sourceDir, [string]$payloadDir) {
    $keptLocales = @("zh-CN.pak", "en-US.pak")
    $removedHelpers = @(
        "chrome_proxy.exe",
        "chrome_pwa_launcher.exe",
        "notification_helper.exe",
        "elevation_service.exe"
    )

    Remove-PathWithRetry $payloadDir
    New-Item -ItemType Directory -Path $payloadDir | Out-Null

    $sourceLocales = Join-Path $sourceDir "locales"
    $robocopyArgs = @(
        $sourceDir,
        $payloadDir,
        "/E",
        "/R:1",
        "/W:1",
        "/NFL",
        "/NDL",
        "/NJH",
        "/NJS",
        "/NP",
        "/XD",
        $sourceLocales,
        "/XF"
    ) + $removedHelpers

    # Robocopy reports successful copies as 1-7. Interpret its native exit code here.
    & robocopy @robocopyArgs | Out-Null
    if ($LASTEXITCODE -lt 0 -or $LASTEXITCODE -gt 7) {
        throw "robocopy chrome runtime payload failed (exit=$LASTEXITCODE)."
    }

    $payloadLocales = Join-Path $payloadDir "locales"
    Remove-PathWithRetry $payloadLocales
    New-Item -ItemType Directory -Path $payloadLocales -Force | Out-Null

    foreach ($locale in $keptLocales) {
        $localeSource = Join-Path $sourceLocales $locale
        Test-PathOrThrow $localeSource "Missing locale file: $localeSource"
        Copy-Item -Force -LiteralPath $localeSource -Destination (Join-Path $payloadLocales $locale)
    }

    Test-PathOrThrow (Join-Path $payloadDir "chrome.exe") "Trimmed chrome runtime payload is missing chrome.exe."
    $payloadBytes = (Get-ChildItem -LiteralPath $payloadDir -Recurse -File | Measure-Object Length -Sum).Sum
    Write-Host ("Prepared trimmed Chrome runtime payload: " + $payloadDir + " (" + $payloadBytes + " bytes)")
}

function Invoke-PortablePackageBuild {
    $chromeStaging = Join-Path ([IO.Path]::GetTempPath()) ("aps-chrome109-stage-" + [Guid]::NewGuid().ToString("N"))
    $distDir = Join-Path "dist" $script:AppName
    try {
        $chromeSourceDir = Initialize-OfflineChrome109 $chromeStaging

        Invoke-CmdBat "build_win7_onedir.bat"
        Test-PathOrThrow $distDir "dist output directory not found: $distDir"
        $browserDir = Join-Path $distDir "tools\chrome109"
        New-Item -ItemType Directory -Path (Split-Path $browserDir -Parent) -Force | Out-Null
        New-ChromeRuntimePayload $chromeSourceDir $browserDir
    } finally {
        try {
            Remove-PathWithRetry $chromeStaging
        } catch {
            [Console]::Error.WriteLine("[package_win7] WARN: Chrome staging directory cleanup failed: " + $_.Exception.Message)
        }
    }
    & $pythonExe scripts/portable_release.py prepare "$distDir"
    if ($LASTEXITCODE -ne 0) { throw "Portable payload preparation failed." }

    Test-DistExeStartup $distDir
    # validate_dist_exe verifies the same APS instance with bundled Chrome 109 and cleans its own probe.
    $output = "dist\APS_Portable_Win7_x64.zip"
    & $pythonExe scripts/portable_release.py archive "$distDir" "$output"
    if ($LASTEXITCODE -ne 0) { throw "Portable archive validation failed." }
    Write-Host ("DONE: " + $output)
}

try {
    $repoRoot = Resolve-RepoRoot
    $pythonExe = Resolve-PythonExe $repoRoot
    $originalPath = $env:PATH
    $originalPythonHome = $env:PYTHONHOME
    Push-Location -LiteralPath $repoRoot
    try {
        $env:PATH = (Split-Path $pythonExe -Parent) + [IO.Path]::PathSeparator + $originalPath
        $env:PYTHONHOME = $null
        Invoke-PortablePackageBuild
    } finally {
        $env:PYTHONHOME = $originalPythonHome
        $env:PATH = $originalPath
        Pop-Location
    }
    $global:LASTEXITCODE = 0
    exit 0
} catch {
    [Console]::Error.WriteLine("[package_win7] ERROR: " + $_.Exception.Message)
    $global:LASTEXITCODE = 1
    exit 1
}
