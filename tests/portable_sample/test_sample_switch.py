"""Exercise the real selector with controlled process entry points on the host.

These checks protect folder selection and original data; they are not Win7 VM
acceptance of the launcher, executable or business sample injection.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SELECTOR = REPO / "packaging/win7/Start.ps1"
HARNESS = Path(__file__).with_name("switch_harness.ps1")
POWERSHELL = shutil.which("pwsh.exe") or shutil.which("pwsh")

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
    for name in ("Start.cmd", "SampleOn.cmd", "SampleOff.cmd"):
        (root / name).write_bytes(b"@echo off\r\nexit /b 0\r\n")
    return root, formal, files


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
    formal_data = formal / "user-data"
    result = run_case(application, "default")
    assert result["codes"] == [0]
    assert result["events"] == [f"start|{formal}|{formal_data}|False"]
    assert result["enabled"] is False
    assert not (root / "sample-context").exists()


def test_enable_reopen_disable_preserves_data_and_reuses_completed_sample(application):
    root, formal, _ = application
    formal_data = formal / "user-data"
    sample_data = root / "sample-context/user-data"
    result = run_case(application, "enable-reopen-disable")
    assert result["codes"] == [0, 0, 0]
    assert actions(result) == ["stop", "start", "inject", "start", "stop", "start"]
    assert result["events"] == [
        f"stop|{formal}|{formal_data}",
        f"start|{formal}|{sample_data}|True",
        f'inject|{formal}|--sample-inject --data-root "{sample_data}" --sample-mode',
        f"start|{formal}|{sample_data}|True",
        f"stop|{formal}|{sample_data}",
        f"start|{formal}|{formal_data}|False",
    ]
    assert result["enabled"] is False
    assert not (root / "sample-context/APS_Portable").exists()
    assert json.loads((sample_data / "sample-acceptance.json").read_text(encoding="utf-8-sig"))["state"] == "complete"
    assert not (sample_data / "db/aps.db").exists()
    assert not (sample_data / "private-export.xlsx").exists()


def test_enabling_completed_sample_again_does_not_reinject(application):
    result = run_case(application, "enable-twice")
    assert result["codes"] == [0, 0]
    assert actions(result) == ["stop", "start", "inject", "start"]
    assert result["enabled"] is True


def test_disabling_when_already_off_only_reopens_original_context(application):
    root, formal, _ = application
    formal_data = formal / "user-data"
    result = run_case(application, "disable-when-off")
    assert result["codes"] == [0]
    assert result["events"] == [f"start|{formal}|{formal_data}|False"]
    assert not (root / "sample-context").exists()


def test_enabling_pending_sample_does_not_stop_reinject_or_copy_again(application):
    root, _, _ = application
    result = run_case(application, "pending-on")
    assert result["codes"] == [1]
    assert result["events"] == []
    assert result["enabled"] is True
    assert not (root / "sample-context/APS_Portable").exists()


@pytest.mark.parametrize("scenario", ["failed-on-from-formal", "pending-on-from-formal"])
def test_enabling_failed_or_pending_sample_from_formal_rejects_before_stopping_formal(application, scenario):
    """Y01: 正式态切样例若旧样例处于 failed/pending，必须先拒启，绝不先杀健康的正式服务或写开关文件。"""
    result = run_case(application, scenario)
    assert result["codes"] == [1]
    assert result["events"] == []
    assert result["enabled"] is False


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
    formal_data = formal / "user-data"
    result = run_case(application, "inject-failed-restore")
    assert result["codes"] == [1, 1, 1, 0]
    assert actions(result) == ["stop", "start", "inject", "stop", "start"]
    assert result["events"][-1] == f"start|{formal}|{formal_data}|False"
    assert result["enabled"] is False
    report = root / "sample-context/user-data/sample-acceptance.json"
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
    formal_data = formal / "user-data"
    result = run_case(application, "selection-lock-contention")
    assert result["codes"] == [0]
    assert any(event.startswith("lock_blocked|Another APS start or sample switch") for event in result["events"])
    assert f"start|{formal}|{formal_data}|False" in result["events"]
    assert result["events"][-1] == "lock_released"
    assert (root / "sample-selection.lock").is_file()


def test_inner_launcher_delegates_to_outer_selector_and_acquires_selection_lock(application, tmp_path):
    """R2-#12: 外层无 files.csv 时，内层 APS_Portable/aps-launcher.ps1 仍经 Find-ApsSelectionRoot 委托外层 Start.ps1。"""
    root, formal, _ = application
    assert not (root / "files.csv").exists()

    # 在外层放一份记录被调参数的 Start.ps1（搭配 fixture 已有的 SampleOn.cmd / SampleOff.cmd），
    # 确认内层直跑时不绕过外层选择器。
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
    completed = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(formal / "aps-launcher.ps1")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert record_file.read_text(encoding="utf-8").splitlines() == [f"Start|{root}|True"]

    # 负例：无外层套件的独立 APS_Portable 目录不应命中外层选择器。
    standalone = tmp_path / "standalone" / "APS_Portable"
    standalone.mkdir(parents=True)
    probe = tmp_path / "probe-selection-root.ps1"
    probe.write_text(
        "$ErrorActionPreference='Stop'\n"
        ". $env:APS_TEST_LAUNCHER\n"
        "Write-Output ('ROOT|' + (Find-ApsSelectionRoot $env:APS_TEST_STANDALONE))\n",
        encoding="ascii",
    )

    negative = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(probe)],
        env=dict(
            os.environ,
            APS_TEST_LAUNCHER=str(formal / "aps-launcher.ps1"),
            APS_TEST_STANDALONE=str(standalone),
        ),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert negative.returncode == 0, negative.stdout + negative.stderr
    assert negative.stdout.strip().splitlines()[-1] == "ROOT|"


def test_selection_lock_fails_immediately_on_missing_directory_without_waiting(tmp_path):
    """MAJOR 6: 目录不存在等普通 I/O 错误必须立即原样抛出，绝不空等 30 秒谎报锁竞争。"""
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
