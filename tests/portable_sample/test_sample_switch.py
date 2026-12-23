"""Exercise the real selector with controlled process entry points on the host.

These checks protect folder selection and original data; they are not Win7 VM
acceptance of the launcher, executable or business sample injection.
"""

from __future__ import annotations

import csv
import json
import subprocess
from pathlib import Path

import pytest

from tools.quality_gate_shared import resolve_powershell_executable

REPO = Path(__file__).resolve().parents[2]
SELECTOR = REPO / "packaging/win7/Start.ps1"
HARNESS = Path(__file__).with_name("switch_harness.ps1")
POWERSHELL = resolve_powershell_executable(candidates=("pwsh.exe", "pwsh"), allow_configured=False)

pytestmark = pytest.mark.skipif(not POWERSHELL, reason="Host PowerShell 7 is unavailable")


@pytest.fixture
def application(tmp_path):
    root = tmp_path / "APS 中文 空格 !" / "Application"
    formal = root / "APS_Portable"
    formal.mkdir(parents=True)
    files = {
        "APS.exe": b"controlled test executable; never run",
        "aps-portable.txt": b"portable\r\n",
        "assets/local.txt": b"offline asset",
        "aps-launcher.ps1": (REPO / "assets/aps-launcher.ps1").read_bytes(),
    }
    for name, content in files.items():
        target = formal / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    data = formal / "user-data/db/aps.db"
    data.parent.mkdir(parents=True)
    data.write_bytes(b"original business data must survive every selector case")
    (formal / "user-data/private-export.xlsx").write_bytes(b"original private export")
    write_manifest(root, files)
    return root, formal, files


def write_manifest(root, files):
    with (root / "files.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=["Path", "Bytes"])
        writer.writeheader()
        writer.writerows({"Path": name, "Bytes": len(content)} for name, content in files.items())


def run_case(application, scenario):
    root, formal, _ = application
    before = {str(path.relative_to(formal)): path.read_bytes() for path in formal.rglob("*") if path.is_file()}
    completed = subprocess.run(
        [
            POWERSHELL,
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(HARNESS),
            "-Launcher",
            str(SELECTOR),
            "-Root",
            str(root),
            "-Scenario",
            scenario,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=45,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    result = json.loads(completed.stdout.strip().splitlines()[-1])
    after = {str(path.relative_to(formal)): path.read_bytes() for path in formal.rglob("*") if path.is_file()}
    assert after == before, "Switching must never alter the original program or user data"
    return result


def actions(result):
    return [event.split("|", 1)[0] for event in result["events"]]


def test_default_start_uses_original_context_without_creating_sample(application):
    root, formal, _ = application
    result = run_case(application, "default")
    assert result["codes"] == [0]
    assert result["events"] == ["start|" + str(formal)]
    assert result["enabled"] is False
    assert not (root / "sample-context").exists()


def test_enable_reopen_disable_preserves_data_and_reuses_completed_sample(application):
    root, formal, files = application
    result = run_case(application, "enable-reopen-disable")
    sample = root / "sample-context/APS_Portable"
    assert result["codes"] == [0, 0, 0]
    assert actions(result) == ["stop", "start", "inject", "start", "stop", "start"]
    assert result["events"][0] == "stop|" + str(formal)
    assert result["events"][1] == "start|" + str(sample)
    assert result["events"][2] == "inject|" + str(sample) + "|--sample-inject"
    assert result["events"][-2:] == ["stop|" + str(sample), "start|" + str(formal)]
    assert result["enabled"] is False
    assert (sample / "aps-complex-sample.txt").is_file()
    assert (
        json.loads((sample / "user-data/sample-acceptance.json").read_text(encoding="utf-8-sig"))["state"] == "complete"
    )
    assert not (sample / "user-data/db/aps.db").exists()
    assert not (sample / "user-data/private-export.xlsx").exists()
    for name, content in files.items():
        assert (sample / name).read_bytes() == content


def test_enabling_completed_sample_again_does_not_reinject(application):
    result = run_case(application, "enable-twice")
    assert result["codes"] == [0, 0]
    assert actions(result) == ["stop", "start", "inject", "start"]
    assert result["enabled"] is True


def test_disabling_when_already_off_only_reopens_original_context(application):
    root, formal, _ = application
    result = run_case(application, "disable-when-off")
    assert result["codes"] == [0]
    assert result["events"] == ["start|" + str(formal)]
    assert not (root / "sample-context").exists()


def test_enabling_pending_sample_does_not_stop_reinject_or_copy_again(application):
    root, _, _ = application
    result = run_case(application, "pending-on")
    assert result["codes"] == [1]
    assert result["events"] == []
    assert result["enabled"] is True
    assert not (root / "sample-context/APS_Portable/assets/local.txt").exists()


def test_stop_failure_keeps_original_context_selected(application):
    root, _, _ = application
    result = run_case(application, "stop-failed-on")
    assert result["codes"] == [1]
    assert actions(result) == ["stop"]
    assert result["enabled"] is False
    assert not (root / "sample-context").exists()


def test_stop_failure_keeps_sample_selected_without_starting_original(application):
    result = run_case(application, "stop-failed-off")
    assert result["codes"] == [0, 1]
    assert actions(result) == ["stop", "start", "inject", "stop"]
    assert result["enabled"] is True


def test_partial_injection_is_preserved_not_replayed_and_can_be_disabled(application):
    root, formal, _ = application
    result = run_case(application, "inject-failed-restore")
    assert result["codes"] == [1, 1, 1, 0]
    assert actions(result) == ["stop", "start", "inject", "stop", "start"]
    assert result["events"][-1] == "start|" + str(formal)
    assert result["enabled"] is False
    report = root / "sample-context/APS_Portable/user-data/sample-acceptance.json"
    assert json.loads(report.read_text(encoding="utf-8-sig")) == {"state": "failed", "committed": True}


def test_zero_exit_without_completion_report_is_not_accepted(application):
    result = run_case(application, "inject-no-result-restore")
    assert result["codes"] == [1, 0]
    assert result["enabled"] is False


def test_existing_report_without_state_is_not_automatically_reinjected(application):
    result = run_case(application, "invalid-result")
    assert result["codes"] == [1]
    assert result["events"] == []
    assert result["enabled"] is True


def test_original_launcher_failure_prevents_injection(application):
    result = run_case(application, "start-failed")
    assert result["codes"] == [9]
    assert actions(result) == ["stop", "start"]


def test_selector_loads_launcher_in_selection_scope_without_preloading(application):
    """Start.ps1 must dot-source aps-launcher.ps1 directly inside Invoke-ApsSelection so Invoke-ApsLauncher,
    Find-ApsExecutable, Read-ApsJson and Get-ApsValue stay visible to every child call."""
    root, formal, _ = application
    completed = subprocess.run(
        [
            POWERSHELL,
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(HARNESS),
            "-Launcher",
            str(SELECTOR),
            "-Root",
            str(root),
            "-Scenario",
            "real-launcher-scope",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=45,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    result = json.loads(completed.stdout.strip().splitlines()[-1])
    # First call hits real Invoke-ApsLauncher -> Find-ApsExecutable -> missing chrome.exe (exit 2);
    # second call hits real Read-ApsSampleState -> Read-ApsJson/Get-ApsValue -> pending state error (exit 1).
    assert result["codes"] == [2, 1]
    assert "Sample state: pending." in completed.stdout
    log = (formal / "user-data/logs/launcher.log").read_text(encoding="utf-8")
    assert "launcher_begin" in log and "Portable browser is missing." in log


def test_selection_lock_blocks_concurrent_caller_and_releases_in_finally(application):
    """M9: sample-selection.lock 独占互斥锁阻止并发切换并在 finally 释放句柄。"""
    root, formal, _ = application
    result = run_case(application, "selection-lock-contention")
    assert result["codes"] == [0]
    assert any(event.startswith("lock_blocked|Another APS start or sample switch") for event in result["events"])
    assert "start|" + str(formal) in result["events"]
    assert result["events"][-1] == "lock_released"
    assert (root / "sample-selection.lock").is_file()


def test_inner_launcher_delegates_to_outer_selector_and_acquires_selection_lock(application):
    """MAJOR 6: 分包内层 APS_Portable 与 sample-context/APS_Portable 直接启动时统一转交外层 Start.ps1 抢占选择锁。"""
    root, formal, files = application
    sample = root / "sample-context/APS_Portable"
    sample.mkdir(parents=True)
    for name, content in files.items():
        target = sample / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    # 在外层放一份记录被调参数并占用验证 Start.ps1，确认内层直跑时不会绕过外层选择器。
    record_file = root / "outer-invoked.txt"
    (root / "Start.ps1").write_text(
        "param([string]$Mode='Start')\n"
        "function Invoke-ApsSelection([string]$Root,[string]$Selection,[bool]$LauncherLoaded=$false){\n"
        " [IO.File]::AppendAllText((Join-Path $Root 'outer-invoked.txt'), ($Selection + '|' + $Root + '|' + $LauncherLoaded + \"`n\"))\n"
        " return 0\n"
        "}\n"
        "if($MyInvocation.InvocationName -ne '.'){\n"
        " exit (Invoke-ApsSelection ([IO.Path]::GetDirectoryName($MyInvocation.MyCommand.Path)) $Mode)\n"
        "}\n",
        encoding="ascii",
    )

    assert POWERSHELL is not None
    for launcher_script in (formal / "aps-launcher.ps1", sample / "aps-launcher.ps1"):
        completed = subprocess.run(
            [POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(launcher_script)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr

    lines = record_file.read_text(encoding="utf-8").splitlines()
    assert lines == [f"Start|{root}|True", f"Start|{root}|True"]


def test_selection_lock_fails_immediately_on_missing_directory_without_waiting(tmp_path):
    """MAJOR 6: 目录不存在等普通 I/O 错误必须立即原样抛出，绝不空等 30 秒谎报锁竞争。"""
    import os

    assert POWERSHELL is not None
    missing_lock = tmp_path / "missing-dir" / "sample-selection.lock"
    driver = tmp_path / "check-missing-lock.ps1"
    driver.write_text(
        "$ErrorActionPreference='Stop'\n"
        ". $env:APS_TEST_SELECTOR\n"
        "$sw=[Diagnostics.Stopwatch]::StartNew()\n"
        "try{\n"
        " $null=Enter-ApsSelectionLock $env:APS_TEST_MISSING_LOCK 30000\n"
        " throw 'Expected DirectoryNotFoundException'\n"
        "}catch [IO.DirectoryNotFoundException]{\n"
        " Write-Output ('FAST_FAIL|' + $sw.ElapsedMilliseconds)\n"
        "}\n",
        encoding="utf-8-sig",
    )
    completed = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(driver)],
        env=dict(os.environ, APS_TEST_SELECTOR=str(SELECTOR), APS_TEST_MISSING_LOCK=str(missing_lock)),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    marker, elapsed_ms = completed.stdout.strip().splitlines()[-1].split("|", 1)
    assert marker == "FAST_FAIL"
    assert int(elapsed_ms) < 5000
