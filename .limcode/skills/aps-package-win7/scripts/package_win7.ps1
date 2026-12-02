# APS Win7 portable packaging pipeline:
# Builds the self-contained portable ZIP (dist\APS_Portable_Win7_x64.zip).
#
# Run:
#   powershell -NoProfile -ExecutionPolicy Bypass -File .limcode/skills/aps-package-win7/scripts/package_win7.ps1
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
[Console]::InputEncoding = $utf8NoBom
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom
$env:PYTHONIOENCODING = "utf-8"
$script:AppName = -join ([char[]](25490, 20135, 31995, 32479))
$script:AppExeName = $script:AppName + ".exe"

function Resolve-RepoRoot {
    # This script lives in: <repo>/.limcode/skills/aps-package-win7/scripts/package_win7.ps1
    # So repo root is 4 levels up from $PSScriptRoot.
    return (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "../../../..")).Path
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

function Get-FreePort([int[]]$candidates) {
    foreach ($p in $candidates) {
        $l = New-Object System.Net.Sockets.TcpListener([Net.IPAddress]::Loopback, $p)
        try {
            $l.Start()
            $l.Stop()
            return $p
        } catch {
            try { $l.Stop() } catch {}
        }
    }
    return $null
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

function Wait-HttpReady([string]$url, [int]$timeoutSeconds) {
    $deadline = (Get-Date).AddSeconds([Math]::Max($timeoutSeconds, 1))
    while ((Get-Date) -lt $deadline) {
        try {
            $req = [System.Net.HttpWebRequest]::Create($url)
            $req.Proxy = $null
            $req.Timeout = 1000
            $req.ReadWriteTimeout = 1000
            $resp = $req.GetResponse()
            $resp.Close()
            return $true
        } catch {
            Start-Sleep -Milliseconds 300
        }
    }

    return $false
}

function Get-ChromeIdsByMarker([string]$marker) {
    $markerLower = $marker.ToLowerInvariant()
    $items = $null
    $prefix = "--user-data-dir="

    if (Get-Command Get-CimInstance -ErrorAction SilentlyContinue) {
        try {
            $items = @(Get-CimInstance Win32_Process -Filter "Name='chrome.exe'" -ErrorAction Stop)
        } catch {
            $items = $null
        }
    }

    if ($null -eq $items) {
        if (-not (Get-Command Get-WmiObject -ErrorAction SilentlyContinue)) {
            throw "Process enumeration unavailable for chrome smoke."
        }

        try {
            $items = @(Get-WmiObject Win32_Process -Filter "Name='chrome.exe'" -ErrorAction Stop)
        } catch {
            throw "Chrome process enumeration failed: $($_.Exception.Message)"
        }
    }

    $targetIds = New-Object System.Collections.Generic.List[int]
    foreach ($item in @($items)) {
        $cmdLine = [string]$item.CommandLine
        $matchedProfile = $false
        foreach ($arg in @(Split-CommandLineArgs $cmdLine)) {
            $argLower = $arg.ToLowerInvariant()
            if ($argLower.StartsWith($prefix) -and $argLower.Substring($prefix.Length) -eq $markerLower) {
                $matchedProfile = $true
            }
        }
        if ($matchedProfile) {
            $targetIds.Add($item.ProcessId)
        }
    }

    return $targetIds.ToArray()
}

function Split-CommandLineArgs([string]$cmdLine) {
    $tokens = @()
    if ($null -eq $cmdLine -or $cmdLine.Trim().Length -eq 0) {
        return $tokens
    }

    $buf = New-Object System.Text.StringBuilder
    $inQuotes = $false
    for ($i = 0; $i -lt $cmdLine.Length; $i++) {
        $ch = $cmdLine[$i]
        if ($ch -eq [char]34) {
            $slashCount = 0
            $j = $i - 1
            while ($j -ge 0 -and $cmdLine[$j] -eq [char]92) {
                $slashCount++
                $j--
            }
            if (($slashCount % 2) -eq 0) {
                $inQuotes = -not $inQuotes
                continue
            }
        }
        if (-not $inQuotes -and [char]::IsWhiteSpace($ch)) {
            if ($buf.Length -gt 0) {
                $tokens += $buf.ToString()
                $null = $buf.Remove(0, $buf.Length)
            }
            continue
        }
        [void]$buf.Append($ch)
    }

    if ($buf.Length -gt 0) {
        $tokens += $buf.ToString()
    }
    return $tokens
}

function Stop-ProcessTreeByIds([int[]]$targetIds) {
    foreach ($targetId in @($targetIds)) {
        try {
            & taskkill /PID $targetId /F /T | Out-Null
            if ($LASTEXITCODE -ne 0) {
                [Console]::Error.WriteLine("[package_win7] WARN: taskkill failed for process id=$targetId (exit=$LASTEXITCODE)")
            }
        } catch {
            [Console]::Error.WriteLine("[package_win7] WARN: taskkill threw for process id=$targetId ($($_.Exception.Message))")
        }
    }
}

function Invoke-ChromeRuntimeSmoke([string]$chromeExe) {
    Test-PathOrThrow $chromeExe "Missing Chrome executable for smoke: $chromeExe"

    # Exercise non-ASCII paths and spaces in every real Windows browser smoke.
    $unicodeProbe = -join ([char[]](25490, 20135))
    $smokeRoot = Join-Path $env:TEMP ("aps chrome smoke " + $unicodeProbe + " " + [guid]::NewGuid().ToString("N"))
    $siteDir = Join-Path $smokeRoot "site"
    $profileDir = Join-Path $smokeRoot "profile"
    $serverProc = $null
    $marker = ""
    $port = Get-FreePort @(51380..51420)
    if (-not $port) {
        throw "No free port available for chrome smoke."
    }

    $url = "http://127.0.0.1:$port/"
    try {
        New-Item -ItemType Directory -Path $siteDir -Force | Out-Null
        New-Item -ItemType Directory -Path $profileDir -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $siteDir "index.html") -Value "<html><body>aps chrome smoke</body></html>" -Encoding ASCII

        $marker = (Resolve-Path -LiteralPath $profileDir).Path
        $serverArgs = '-m http.server {0} --bind 127.0.0.1 --directory "{1}"' -f $port, $siteDir
        $serverProc = Start-Process -FilePath $pythonExe -ArgumentList $serverArgs -WorkingDirectory $siteDir -PassThru -WindowStyle Hidden
        if (-not (Wait-HttpReady $url 15)) {
            throw "Local smoke HTTP server did not become ready."
        }

        # Start-Process joins arrays with spaces; quote path arguments explicitly.
        $chromeArgs = '--user-data-dir="{0}" --app="{1}" --no-first-run --disable-default-apps --no-default-browser-check --disable-background-networking' -f $marker, $url
        $null = Start-Process -FilePath $chromeExe -ArgumentList $chromeArgs -WorkingDirectory (Split-Path $chromeExe -Parent) -PassThru

        $deadline = (Get-Date).AddSeconds(15)
        $matchedChromeIds = @()
        while ((Get-Date) -lt $deadline) {
            $matchedChromeIds = @(Get-ChromeIdsByMarker $marker)
            if ($matchedChromeIds.Count -gt 0) {
                break
            }

            Start-Sleep -Milliseconds 500
        }

        if ($matchedChromeIds.Count -eq 0) {
            throw "Chrome smoke did not create a running chrome.exe process."
        }

        Start-Sleep -Seconds 2
        $stillRunning = @(Get-ChromeIdsByMarker $marker)
        if ($stillRunning.Count -eq 0) {
            throw "Chrome smoke chrome.exe did not stay alive."
        }

        Write-Host ("BROWSER SMOKE OK: " + $chromeExe)
    } finally {
        if ($marker) {
            try {
                $cleanupChromeIds = @(Get-ChromeIdsByMarker $marker)
                if ($cleanupChromeIds.Count -gt 0) {
                    Stop-ProcessTreeByIds $cleanupChromeIds
                }
            } catch {
                [Console]::Error.WriteLine("[package_win7] WARN: Chrome smoke cleanup failed: " + $_.Exception.Message)
            }
        }

        try {
            if ($serverProc -and -not $serverProc.HasExited) {
                Stop-Process -Id $serverProc.Id -Force -ErrorAction Stop
            }
        } catch {
            [Console]::Error.WriteLine("[package_win7] WARN: Smoke HTTP server cleanup failed: " + $_.Exception.Message)
        }

        try {
            Remove-PathWithRetry $smokeRoot
        } catch {
            [Console]::Error.WriteLine("[package_win7] WARN: Smoke temp directory cleanup failed: " + $_.Exception.Message)
        }
    }
}

function Initialize-OfflineChrome109([string]$chromeExe) {
    if (Test-Path -LiteralPath $chromeExe -PathType Leaf) {
        return
    }

    $zip = Get-ChildItem -Path "tools" -Filter "ungoogled-chromium_109*.zip" -File -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending |
        Select-Object -First 1

    if (-not $zip) {
        throw "Missing offline Chrome109. Provide $chromeExe or tools\\ungoogled-chromium_109*.zip"
    }

    $tmp = "tools\\_tmp_chrome109"
    Remove-PathWithRetry $tmp
    New-Item -ItemType Directory -Path $tmp | Out-Null

    Expand-Archive -LiteralPath $zip.FullName -DestinationPath $tmp -Force

    $found = Get-ChildItem -LiteralPath $tmp -Recurse -Filter "chrome.exe" -File -ErrorAction SilentlyContinue |
        Select-Object -First 1

    if (-not $found) {
        throw "chrome.exe not found inside zip: $($zip.FullName)"
    }

    $srcDir = $found.Directory.FullName
    $dstDir = Split-Path $chromeExe -Parent
    Remove-PathWithRetry $dstDir
    Copy-Item -LiteralPath $srcDir -Destination $dstDir -Recurse -Force

    if (-not (Test-Path -LiteralPath $chromeExe -PathType Leaf)) {
        throw "Failed to prepare offline Chrome109 at: $chromeExe"
    }

    try {
        Remove-PathWithRetry $tmp
    } catch {
        [Console]::Error.WriteLine("[package_win7] WARN: Chrome staging directory cleanup failed: " + $_.Exception.Message)
    }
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
    $PSNativeCommandUseErrorActionPreference = $false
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
    $chrome = "tools\Chrome.109.0.5414.120.x64\chrome.exe"
    Initialize-OfflineChrome109 $chrome

    Invoke-CmdBat "build_win7_onedir.bat"
    $distDir = Join-Path "dist" $script:AppName
    Test-PathOrThrow $distDir "dist output directory not found: $distDir"
    $browserDir = Join-Path $distDir "tools\chrome109"
    New-Item -ItemType Directory -Path (Split-Path $browserDir -Parent) -Force | Out-Null
    New-ChromeRuntimePayload (Split-Path $chrome -Parent) $browserDir
    & $pythonExe scripts/portable_release.py prepare "$distDir"
    if ($LASTEXITCODE -ne 0) { throw "Portable payload preparation failed." }

    Test-DistExeStartup $distDir
    Invoke-ChromeRuntimeSmoke (Join-Path $browserDir "chrome.exe")
    # validate_dist_exe cleans its own probe. The archive rejects any subsequent user data.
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
