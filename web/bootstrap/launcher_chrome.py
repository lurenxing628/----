from __future__ import annotations

import os
from dataclasses import dataclass
from typing import List, Optional

from core.shared.strict_parse import WIN32_DWORD_MAX, parse_bounded_positive_int

from .launcher_observability import launcher_log_warning
from .launcher_processes import kill_runtime_pid, run_powershell_text


@dataclass(frozen=True)
class StopChromeResult:
    ok: bool
    status: str
    profile_dir: str
    pids: List[int]
    remaining_pids: List[int]
    failed_pids: List[int]
    reason: str = ""


def _chrome_pid_query_script(profile_dir: str) -> str:
    marker = profile_dir.replace("'", "''").lower()
    return (
        "$ErrorActionPreference='Stop';"
        f"$marker='{marker}';"
        "$items = $null;"
        "if (Get-Command Get-CimInstance -ErrorAction SilentlyContinue) {"
        "  try { $items = @(Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" -ErrorAction Stop) }"
        "  catch { $items = $null }"
        "}"
        "if ($null -eq $items -and (Get-Command Get-WmiObject -ErrorAction SilentlyContinue)) {"
        "  try { $items = @(Get-WmiObject Win32_Process -Filter \"Name='chrome.exe'\" -ErrorAction Stop) }"
        "  catch { exit 1 }"
        "}"
        "if ($null -eq $items) { exit 1 }"
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8;"
        "$prefix='--user-data-dir=';"
        "function Split-CommandLineArgs([string]$cmd) {"
        "  $tokens = @();"
        "  if ($null -eq $cmd -or $cmd.Trim().Length -eq 0) { return $tokens };"
        "  $buf = New-Object System.Text.StringBuilder;"
        "  $inQuotes = $false;"
        "  for ($i = 0; $i -lt $cmd.Length; $i++) {"
        "    $ch = $cmd[$i];"
        "    if ($ch -eq [char]34) {"
        "      $slashCount = 0;"
        "      $j = $i - 1;"
        "      while ($j -ge 0 -and $cmd[$j] -eq [char]92) { $slashCount++; $j-- };"
        "      if (($slashCount % 2) -eq 0) { $inQuotes = -not $inQuotes; continue }"
        "    };"
        "    if (-not $inQuotes -and [char]::IsWhiteSpace($ch)) {"
        "      if ($buf.Length -gt 0) { $tokens += $buf.ToString(); $null = $buf.Remove(0, $buf.Length) };"
        "      continue"
        "    };"
        "    [void]$buf.Append($ch)"
        "  };"
        "  if ($buf.Length -gt 0) { $tokens += $buf.ToString() };"
        "  return $tokens"
        "}"
        "function Test-ApsChromeCommandLine([string]$cmd) {"
        "  foreach ($arg in @(Split-CommandLineArgs $cmd)) {"
        "    $argLower = $arg.ToLowerInvariant();"
        "    if ($argLower.StartsWith($prefix)) {"
        "      if ($argLower.Substring($prefix.Length) -eq $marker) { return $true }"
        "    }"
        "  };"
        "  return $false"
        "}"
        "foreach ($item in $items) {"
        "  $cmd = [string]$item.CommandLine;"
        "  if (Test-ApsChromeCommandLine $cmd) {"
        "    Write-Output ([string][int]$item.ProcessId)"
        "  }"
        "}"
        "exit 0"
    )


def _parse_chrome_pid_output(output: str) -> List[int]:
    pids: List[int] = []
    text = output
    # Win7 PowerShell 2 emits a UTF-8 BOM before the first PID. Only the
    # stream-leading marker is encoding metadata; never strip markers in rows.
    if text.startswith("\ufeff"):
        text = text[1:]
    for line in text.splitlines():
        value = line.strip()
        if not value:
            continue
        if value.startswith("ProcessId="):
            value = value.split("=", 1)[1].strip()
        pid_i = parse_bounded_positive_int(value, max_value=WIN32_DWORD_MAX, allow_str=True)
        if pid_i is not None and pid_i not in pids:
            pids.append(pid_i)
    return pids


def _list_aps_chrome_pids(profile_dir: str, *, state_dir: str) -> Optional[List[int]]:
    if os.name != "nt":
        return []
    rc, output = run_powershell_text(_chrome_pid_query_script(os.path.abspath(profile_dir)), state_dir=state_dir)
    if rc is None or rc != 0:
        return None
    return _parse_chrome_pid_output(output)


def stop_aps_chrome_with_result(target_profile: str, *, state_dir: str) -> StopChromeResult:
    pids = _list_aps_chrome_pids(target_profile, state_dir=state_dir)
    if pids is None:
        return StopChromeResult(False, "process_list_unavailable", target_profile, [], [], [], "list_failed")
    failed_pids = [pid for pid in pids if not kill_runtime_pid(pid, state_dir=state_dir)]
    remaining_pids = _list_aps_chrome_pids(target_profile, state_dir=state_dir)
    if remaining_pids is None:
        return StopChromeResult(
            False, "final_recheck_unavailable", target_profile, pids, [], failed_pids, "recheck_failed"
        )
    if remaining_pids:
        return StopChromeResult(
            False, "profile_processes_still_running", target_profile, pids, remaining_pids, failed_pids
        )
    return StopChromeResult(True, "stopped", target_profile, pids, [], failed_pids)


def log_chrome_stop_failure(result: StopChromeResult, *, state_dir: str) -> None:
    message = (
        f"chrome_stop_failed status={result.status} profile={result.profile_dir} "
        f"pids={result.pids} failed_pids={result.failed_pids} remaining_pids={result.remaining_pids}"
    )
    launcher_log_warning(None, message, state_dir=state_dir)
