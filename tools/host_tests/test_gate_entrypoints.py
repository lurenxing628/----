"""Real routing & CLI smoke tests for the reshaped daily/full quality gate entrypoints."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from scripts import run_daily_quality_gate as daily_gate
from scripts import run_quality_gate as full_gate
from tools import check_full_test_debt as full_debt
from tools import daily_gate_scope as scope_mod
from tools import full_test_debt_shards as shards
from tools import git_hook_checks as hook_checks
from tools import run_solver_go_gate as go_gate
from tools.quality_gate_shared import (
    DAILY_FAST_RATCHET_CHECK_IDS,
    ENTRY_DEAD_CODE_ISLANDS,
    ENTRY_FULL_TEST_DEBT,
    ENTRY_IMPORT_CYCLES_ALL_SCOPES,
    ENTRY_PYRIGHT_GATE_FULL,
    ENTRY_PYRIGHT_TOOLS_FULL,
    ENTRY_SOLVER_GO_GATE,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_daily_scanner_specs_exclude_slow_dead_code_and_import_cycle_scans():
    specs = scope_mod.scanner_specs(str(REPO_ROOT))
    ids = tuple(spec.check_id for spec in specs)
    assert ids == DAILY_FAST_RATCHET_CHECK_IDS
    assert ENTRY_DEAD_CODE_ISLANDS not in ids
    assert ENTRY_IMPORT_CYCLES_ALL_SCOPES not in ids


def test_daily_gate_scope_narrows_workbench_subdomains_and_skips_docs():
    specs = scope_mod.scanner_specs(str(REPO_ROOT))

    # 1) 文档改动跳过 pytest
    doc_scope = scope_mod.plan_daily_gate_scope(
        str(REPO_ROOT),
        scope_mod.ChangedPathSet(["开发文档/README.md"], True, "docs"),
        specs,
    )
    assert doc_scope.impact_plan.target_paths == []
    assert doc_scope.solver_go_gate is False

    # 2) 修改物料子域只跑 material 子域，不拖出全部 196 个 workbench 测试
    material_scope = scope_mod.plan_daily_gate_scope(
        str(REPO_ROOT),
        scope_mod.ChangedPathSet(["core/services/workbench/material/service.py"], True, "material"),
        specs,
    )
    assert material_scope.impact_plan.all_required_groups is False
    assert "workbench:material" in material_scope.impact_plan.selected_group_ids
    assert 1 <= len(material_scope.impact_plan.target_paths) <= 20
    assert any("material" in path for path in material_scope.impact_plan.target_paths)

    # 3) 修改前端工作台只跑 frontend 子域，不拖出全部后端 workbench 测试
    fe_scope = scope_mod.plan_daily_gate_scope(
        str(REPO_ROOT),
        scope_mod.ChangedPathSet(["frontend/workbench/app/shell/main.jsx"], True, "frontend"),
        specs,
    )
    assert fe_scope.impact_plan.all_required_groups is False
    assert "workbench:frontend" in fe_scope.impact_plan.selected_group_ids
    assert 1 <= len(fe_scope.impact_plan.target_paths) <= 15
    assert "tests/workbench/test_pure_js_contracts.py" in fe_scope.impact_plan.target_paths

    # 4) 修改共享 facts 内核回退完整 workbench 组，避免漏测
    shared_scope = scope_mod.plan_daily_gate_scope(
        str(REPO_ROOT),
        scope_mod.ChangedPathSet(["core/services/workbench/facts/calendar_days.py"], True, "shared"),
        specs,
    )
    assert "workbench" in shared_scope.impact_plan.selected_group_ids
    assert len(shared_scope.impact_plan.target_paths) >= 25


def test_daily_gate_commands_use_parallel_fast_static_xdist_and_daily_go_mode():
    specs = scope_mod.scanner_specs(str(REPO_ROOT))
    go_scope = scope_mod.plan_daily_gate_scope(
        str(REPO_ROOT),
        scope_mod.ChangedPathSet(["solver_go/internal/search/budget.go"], True, "go"),
        specs,
    )
    assert go_scope.solver_go_gate is True
    assert go_scope.solver_go_gatecheck_tests is False

    fast_static, sequential = daily_gate._commands(go_scope, specs, use_xdist=True)
    assert any(label == "block staged runtime artifacts" for label, _cmd in fast_static)
    go_cmd = next(cmd for label, cmd in sequential if label == ENTRY_SOLVER_GO_GATE)
    assert "--mode" in go_cmd and "daily" in go_cmd
    assert "--include-gatecheck-tests" not in go_cmd

    pytest_label, pytest_cmd = sequential[-1]
    assert "pytest" in pytest_label
    assert ["-n", "auto", "--dist", "loadscope"] == pytest_cmd[pytest_cmd.index("-n") : pytest_cmd.index("-n") + 4]

    # 改了 solver_go/cmd/gatecheck/ 时自动带上 --include-gatecheck-tests
    gatecheck_scope = scope_mod.plan_daily_gate_scope(
        str(REPO_ROOT),
        scope_mod.ChangedPathSet(["solver_go/cmd/gatecheck/main.go"], True, "gatecheck"),
        specs,
    )
    assert gatecheck_scope.solver_go_gatecheck_tests is True
    _fast2, seq2 = daily_gate._commands(gatecheck_scope, specs, use_xdist=False)
    go_cmd2 = next(cmd for label, cmd in seq2 if label == ENTRY_SOLVER_GO_GATE)
    assert "--include-gatecheck-tests" in go_cmd2
    assert "-n" not in seq2[-1][1]


def test_solver_go_gate_daily_and_full_step_plans():
    daily_steps = go_gate.build_steps("/usr/bin/go", mode="daily", include_gatecheck_tests=False)
    assert [label for label, _cmd in daily_steps] == ["wiregen --check", "gatecheck", "go test -short"]
    assert "-mutate" not in daily_steps[1][1]
    assert "./cmd/gatecheck" not in daily_steps[2][1]
    assert "./internal/..." in daily_steps[2][1]

    daily_with_gc = go_gate.build_steps("/usr/bin/go", mode="daily", include_gatecheck_tests=True)
    assert "./cmd/gatecheck" in daily_with_gc[2][1]

    full_steps = go_gate.build_steps("/usr/bin/go", mode="full")
    assert [label for label, _cmd in full_steps] == ["wiregen --check", "gatecheck -mutate", "go test"]
    assert "-mutate" in full_steps[1][1]
    assert "./..." in full_steps[2][1]


def test_serial_classification_does_not_misfire_on_report_or_export_files():
    assert shards.classify_nodeid("tests/app_runtime/test_runtime_server_binding.py::test_bind") == "serial"
    assert shards.classify_nodeid("tests/app_runtime/test_runtime_delivery_contracts.py::test_app_create_app_smoke") == "serial"
    assert shards.classify_nodeid("tests/workbench/test_wb_suite_b_field_execution.py::test_report_file_overwrite") == "parallel"
    assert shards.classify_nodeid("tests/workbench/test_wb_suite_b_process_resource.py::test_export_file_is_written") == "parallel"
    assert shards.classify_nodeid("tests/workbench/test_run_runtime.py::test_runtime_state") == "parallel"
    assert (
        shards.classify_nodeid(
            "tests/schedule/route_view/test_scheduler_plan_identity_evidence_contract.py::test_identity"
        )
        == "parallel"
    )


def test_full_quality_gate_waves_keep_heavy_scans_and_single_merged_import_cycles():
    wave1, wave2 = full_gate.plan_gate_waves(str(REPO_ROOT), allow_dirty_worktree=True)
    wave1_ids = [spec.check_id for spec in wave1]
    assert ENTRY_DEAD_CODE_ISLANDS in wave1_ids
    assert ENTRY_IMPORT_CYCLES_ALL_SCOPES in wave1_ids
    assert ENTRY_PYRIGHT_GATE_FULL in wave1_ids
    assert ENTRY_PYRIGHT_TOOLS_FULL in wave1_ids
    assert ENTRY_SOLVER_GO_GATE in wave1_ids
    cycle_specs = [spec for spec in wave1 if "import_cycles" in spec.check_id]
    assert len(cycle_specs) == 1
    assert "--all-scopes" in cycle_specs[0].args
    assert wave2 is not None and wave2.check_id == ENTRY_FULL_TEST_DEBT


def test_check_full_test_debt_detects_xfail_and_builds_xdist_command():
    cmd_xdist = full_debt.build_full_pytest_command(sys.executable, use_xdist=True)
    assert "-n" in cmd_xdist and "--dist" in cmd_xdist
    cmd_serial = full_debt.build_full_pytest_command(sys.executable, use_xdist=False)
    assert "-n" not in cmd_serial

    assert full_debt.detect_xfail_violations("10 passed in 1.23s\n") == []
    assert full_debt.detect_xfail_violations("XFAIL tests/test_a.py::test_x\n1 xfailed in 0.50s\n") == [
        "XFAIL tests/test_a.py::test_x"
    ]
    assert full_debt.detect_xfail_violations("9 passed, 1 xpassed in 0.50s\n") == ["1 xpassed"]


def test_cli_entrypoints_smoke_help_and_commit_msg(tmp_path):
    for script in (
        "scripts/run_daily_quality_gate.py",
        "scripts/run_quality_gate.py",
        "tools/run_solver_go_gate.py",
        "tools/check_full_test_debt.py",
        "tools/git_hook_checks.py",
    ):
        proc = subprocess.run(
            [sys.executable, script, "--help"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert proc.returncode == 0, f"{script} --help failed: {proc.stderr}"

    bad_msg = tmp_path / "bad_msg.txt"
    bad_msg.write_text("fix\n", encoding="utf-8")
    assert hook_checks.main(["check-commit-msg", str(bad_msg)]) == 1

    good_msg = tmp_path / "good_msg.txt"
    good_msg.write_text("重构门禁并发调度并卸载冗余缓存元设施\n\n已实测验证。\n", encoding="utf-8")
    assert hook_checks.main(["check-commit-msg", str(good_msg)]) == 0
