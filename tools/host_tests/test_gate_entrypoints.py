"""Real routing & CLI smoke tests for the reshaped daily/full quality gate entrypoints."""

from __future__ import annotations

import argparse
import ast
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Dict, Set, Tuple

import pytest

from scripts import build_test_inventory
from scripts import run_daily_quality_gate as daily_gate
from scripts import run_quality_gate as full_gate
from tools import check_full_test_debt as full_debt
from tools import daily_gate_scope as scope_mod
from tools import git_hook_checks as hook_checks
from tools import install_git_hooks as hook_install
from tools import run_solver_go_gate as go_gate
from tools.import_cycle_analysis import classify, resolve_targets
from tools.import_cycle_graph import current_package_parts, module_from_path
from tools.long_gate_paths import GateContext
from tools.path_roles import ROLES, iter_role_files
from tools.quality_gate_shared import (
    DAILY_FAST_RATCHET_CHECK_IDS,
    ENTRY_CSS_DISCIPLINE,
    ENTRY_DEAD_CODE_ISLANDS,
    ENTRY_FULL_TEST_DEBT,
    ENTRY_IMPORT_CYCLES_ALL_SCOPES,
    ENTRY_PYRIGHT_GATE_FULL,
    ENTRY_PYRIGHT_TOOLS_FULL,
    ENTRY_SOLVER_GO_GATE,
    ENTRY_TABLE_DOCS_SYNC,
    ENTRY_UI_COPY,
    ENTRY_WORKBENCH_TERMS_SYNC,
    FORMAL_FULL_TEST_PYTEST_ARGS,
    QUALITY_GATE_FULL_TEST_DEBT_SUMMARY_REL,
    QualityGateError,
    build_gate_env,
    daily_fast_ratchet_specs,
    extract_passed_test_count,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_validate_daily_gate_scope_rules_discovers_dual_roots_and_rejects_uncovered_sources(tmp_path):
    discovered = scope_mod.discover_test_files(str(REPO_ROOT))
    real_result = scope_mod.validate_daily_gate_scope_rules(str(REPO_ROOT))
    assert real_result["uncovered_sources"] == []
    assert real_result["discovered_test_count"] == len(discovered)
    assert any(path.startswith("tests/") for path in discovered)
    assert any(path.startswith("tools/host_tests/") for path in discovered)
    assert [row["file"] for row in build_test_inventory.collect_rows(REPO_ROOT)] == discovered

    with pytest.raises(ValueError, match="no test files discovered"):
        scope_mod.validate_daily_gate_scope_rules(str(tmp_path))

    covered = tmp_path / "core" / "covered.py"
    covered.parent.mkdir(parents=True)
    covered.write_text("VALUE = 1\n", encoding="utf-8")
    covered_rel = covered.relative_to(tmp_path).as_posix()
    test_file = tmp_path / "tests" / "test_core.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_ok():\n    assert True\n", encoding="utf-8")

    result = scope_mod.validate_daily_gate_scope_rules(str(tmp_path), covered_scopes=(covered_rel,))
    assert result == {"discovered_test_count": 1, "uncovered_sources": []}

    orphan = tmp_path / "core" / "uncovered_module.py"
    orphan.write_text("VALUE = 2\n", encoding="utf-8")
    orphan_rel = orphan.relative_to(tmp_path).as_posix()
    with pytest.raises(ValueError, match=f"uncovered_sources={orphan_rel}"):
        scope_mod.validate_daily_gate_scope_rules(str(tmp_path), covered_scopes=(covered_rel,))


def test_daily_scanner_specs_exclude_slow_dead_code_and_import_cycle_scans():
    specs = daily_fast_ratchet_specs()
    ids = tuple(spec.check_id for spec in specs)
    assert ids == DAILY_FAST_RATCHET_CHECK_IDS
    assert ENTRY_DEAD_CODE_ISLANDS not in ids
    assert ENTRY_IMPORT_CYCLES_ALL_SCOPES not in ids


def test_daily_gate_scope_zero_miss_for_all_direct_importing_tests(tmp_path):
    root = str(REPO_ROOT)
    specs = daily_fast_ratchet_specs()
    all_tests = scope_mod.discover_test_files(root)
    all_py = iter_role_files(root, ROLES, (".py",))
    mod_to_file = {module_from_path(path): path for path in all_py}

    direct_by_source: Dict[str, Set[str]] = {}
    for test_path in all_tests:
        source = (REPO_ROOT / test_path).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=test_path)
        pkg = current_package_parts(test_path, module_from_path(test_path))
        for stmt, _ctx in classify(tree):
            for target_mod in resolve_targets(stmt, pkg, mod_to_file):
                src_path = mod_to_file[target_mod]
                if not (os.path.basename(src_path).startswith("test_") and src_path.endswith(".py")):
                    direct_by_source.setdefault(src_path, set()).add(test_path)

    assert direct_by_source
    for source_path, direct_importing_tests in sorted(direct_by_source.items()):
        plan = scope_mod.plan_daily_gate_scope(
            root, scope_mod.ChangedPathSet([source_path], True, "direct-import-prop"), specs
        )
        assert direct_importing_tests - set(plan.impact_plan.target_paths) == set(), source_path

    # 已删除/重命名的非测试 .py 路径同样按模块名匹配直接导入它的测试。
    deleted_importer = tmp_path / "tests" / "unit" / "test_deleted_consumer.py"
    deleted_importer.parent.mkdir(parents=True)
    deleted_importer.write_text(
        "from core.services.workbench.material import removed_helper\n",
        encoding="utf-8",
    )
    deleted_importer_rel = deleted_importer.relative_to(tmp_path).as_posix()
    deleted_source_rel = (
        (tmp_path / "core" / "services" / "workbench" / "material" / "removed_helper.py")
        .relative_to(tmp_path)
        .as_posix()
    )
    deleted_plan = scope_mod.plan_daily_gate_scope(
        str(tmp_path),
        scope_mod.ChangedPathSet([deleted_source_rel], True, "deleted"),
        specs,
    )
    assert deleted_plan.impact_plan.all_required_groups is False
    assert "direct_import" in deleted_plan.impact_plan.selected_group_ids
    assert deleted_plan.impact_plan.target_paths == [deleted_importer_rel]


def test_daily_gate_scope_selects_function_body_lazy_direct_import(tmp_path):
    specs = daily_fast_ratchet_specs()
    lazy_source = tmp_path / "core" / "services" / "workbench" / "material" / "lazy_only_probe.py"
    lazy_source.parent.mkdir(parents=True)
    lazy_source.write_text("VALUE = 1\n", encoding="utf-8")
    lazy_importer = tmp_path / "tests" / "unit" / "test_lazy_only_probe_consumer.py"
    lazy_importer.parent.mkdir(parents=True)
    lazy_importer.write_text(
        "def test_x():\n"
        "    from core.services.workbench.material import lazy_only_probe\n"
        "    assert lazy_only_probe.VALUE == 1\n",
        encoding="utf-8",
    )
    lazy_source_rel = lazy_source.relative_to(tmp_path).as_posix()
    lazy_importer_rel = lazy_importer.relative_to(tmp_path).as_posix()
    lazy_plan = scope_mod.plan_daily_gate_scope(
        str(tmp_path),
        scope_mod.ChangedPathSet([lazy_source_rel], True, "lazy-only"),
        specs,
    )
    assert lazy_plan.impact_plan.all_required_groups is False
    assert "direct_import" in lazy_plan.impact_plan.selected_group_ids
    assert lazy_plan.impact_plan.target_paths == [lazy_importer_rel]


def test_daily_gate_scope_covers_all_14_counterexamples_and_zero_pytest_rules():
    root = str(REPO_ROOT)
    specs = daily_fast_ratchet_specs()
    all_discovered = scope_mod.discover_test_files(root)
    assert "tests/workbench/test_calibration_window_limits.py" in all_discovered
    assert "tools/host_tests/test_gate_entrypoints.py" in all_discovered

    # CE01: 校准模块命中 5 文件（含 calibration_window_limits、execution_ledger 与 duration_admission）
    ce01 = scope_mod.plan_daily_gate_scope(
        root, scope_mod.ChangedPathSet(["core/services/workbench/calibration/method.py"], True, "ce01"), specs
    )
    assert ce01.impact_plan.all_required_groups is False
    assert set(ce01.impact_plan.target_paths) == {
        "tests/workbench/test_calibration_adoption_transactions.py",
        "tests/workbench/test_calibration_window_limits.py",
        "tests/workbench/test_wb_suite_a_calibration_export.py",
        "tests/workbench/test_execution_ledger_commands.py",
        "tests/unit/test_duration_admission.py",
    }

    # CE02: 系统维护命中 4 文件（含归位后的 exit_backup_maintenance）
    ce02 = scope_mod.plan_daily_gate_scope(
        root, scope_mod.ChangedPathSet(["core/services/system/system_maintenance_service.py"], True, "ce02"), specs
    )
    assert set(ce02.impact_plan.target_paths) == {
        "tests/calendar_maintenance/test_exit_backup_maintenance.py",
        "tests/workbench/test_system_maintenance_restore.py",
        "tests/workbench/test_run_runtime.py",
        "tests/web_pages/test_system_health_route.py",
    }

    # CE03: generate_schema_sql 命中 schema_parity + 全部 host_tests
    ce03 = scope_mod.plan_daily_gate_scope(
        root, scope_mod.ChangedPathSet(["tools/generate_schema_sql.py"], True, "ce03"), specs
    )
    assert ce03.impact_plan.all_required_groups is False
    assert "tests/migration_db/test_schema_parity.py" in ce03.impact_plan.target_paths
    assert "tools/host_tests/test_gate_entrypoints.py" in ce03.impact_plan.target_paths

    # CE04 / CE05 / CE06: 双根单改测试文件只跑自己（不拖出聚焦冒烟与无关组）
    for test_path in (
        "tools/host_tests/test_scan_css_discipline.py",
        "tools/host_tests/test_gate_entrypoints.py",
        "tests/workbench/test_calibration_window_limits.py",
    ):
        plan = scope_mod.plan_daily_gate_scope(root, scope_mod.ChangedPathSet([test_path], True, "direct"), specs)
        assert plan.impact_plan.target_paths == [test_path]
        assert plan.impact_plan.selected_group_ids == ["direct_test"]
        _fast, seq = daily_gate._commands(plan, specs, use_xdist=True)
        assert len(seq) == 1
        label, cmd = seq[0]
        assert label == "direct pytest"
        assert "-n" not in cmd
        assert cmd[-1] == test_path
        assert not any("::" in arg for arg in cmd)

    # CE07: 纯文档改动（根部 AGENTS.md 与 开发文档/README.md）真正 0 pytest
    for doc_path in ("AGENTS.md", "开发文档/README.md", ".agents/skills/认知一致性/SKILL.md"):
        doc_plan = scope_mod.plan_daily_gate_scope(root, scope_mod.ChangedPathSet([doc_path], True, "docs"), specs)
        assert doc_plan.impact_plan.target_paths == []
        assert doc_plan.solver_go_gate is False
        _fast, seq = daily_gate._commands(doc_plan, specs, use_xdist=True)
        assert seq == []

    # CE08 / CE09: 前端组件与样式命中 2 文件（pure_js_contracts + offline_static_assets）
    for fe_path in ("frontend/workbench/app/ReportWorkspace.jsx", "frontend/workbench/app/styles/20-controls.css"):
        fe_plan = scope_mod.plan_daily_gate_scope(root, scope_mod.ChangedPathSet([fe_path], True, "fe"), specs)
        assert set(fe_plan.impact_plan.target_paths) == {
            "tests/workbench/test_pure_js_contracts.py",
            "tests/app_runtime/test_frontend_offline_static_assets.py",
        }

    # CE10: run_solver_go_gate.py 命中 gate_entrypoints + quality_ledger_content 且触发 Go 门禁
    ce10 = scope_mod.plan_daily_gate_scope(
        root, scope_mod.ChangedPathSet(["tools/run_solver_go_gate.py"], True, "ce10"), specs
    )
    assert ce10.solver_go_gate is True
    assert set(ce10.impact_plan.target_paths) == {
        "tools/host_tests/test_gate_entrypoints.py",
        "tools/host_tests/test_quality_ledger_content.py",
    }

    # CE11: solver_go/cmd/gatecheck/** 仅跑 Go --include-gatecheck-tests（0 Python）
    ce11 = scope_mod.plan_daily_gate_scope(
        root, scope_mod.ChangedPathSet(["solver_go/cmd/gatecheck/abi.go"], True, "ce11"), specs
    )
    assert ce11.solver_go_gate is True and ce11.solver_go_gatecheck_tests is True
    assert ce11.impact_plan.target_paths == []
    _fast11, seq11 = daily_gate._commands(ce11, specs, use_xdist=True)
    assert [label for label, _cmd in seq11] == [ENTRY_SOLVER_GO_GATE]
    assert "--include-gatecheck-tests" in seq11[0][1]

    # CE12: solver_go/**/*_test.go 仅跑 Go 日常门禁（0 Python）
    ce12 = scope_mod.plan_daily_gate_scope(
        root, scope_mod.ChangedPathSet(["solver_go/internal/search/ops_validity_test.go"], True, "ce12"), specs
    )
    assert ce12.solver_go_gate is True and ce12.solver_go_gatecheck_tests is False
    assert ce12.impact_plan.target_paths == []
    _fast12, seq12 = daily_gate._commands(ce12, specs, use_xdist=True)
    assert [label for label, _cmd in seq12] == [ENTRY_SOLVER_GO_GATE]
    assert "--include-gatecheck-tests" not in seq12[0][1]

    # CE13: solver_go 生产源码仅跑 Go 日常 + 4 个 wire/求解契约 Python 测试（合并 2 个聚焦冒烟）
    ce13 = scope_mod.plan_daily_gate_scope(
        root, scope_mod.ChangedPathSet(["solver_go/internal/decode/decode.go"], True, "ce13"), specs
    )
    assert ce13.solver_go_gate is True and ce13.solver_go_gatecheck_tests is False
    ce13_expected = {
        "tests/app_runtime/test_kernel_session_and_solver_go.py",
        "tests/app_runtime/test_solve_host.py",
        "tests/workbench/test_solve_wire_contract.py",
        "tests/workbench/test_run_solve_host_lifecycle.py",
    }
    assert set(ce13.impact_plan.target_paths) == ce13_expected
    _fast13, seq13 = daily_gate._commands(ce13, specs, use_xdist=True)
    assert [label for label, _cmd in seq13] == [ENTRY_SOLVER_GO_GATE, "impact and focused pytest"]
    pytest_cmd13 = seq13[1][1]
    assert ce13_expected.issubset(set(pytest_cmd13))
    assert "tests/app_runtime/test_runtime_delivery_contracts.py::test_app_create_app_smoke" in pytest_cmd13
    assert (
        "tests/app_runtime/test_frontend_offline_static_assets.py::test_frontend_static_assets_are_offline_local"
        in pytest_cmd13
    )

    # CE14: 共用底座回退全盘 81 个磁盘发现测试，且与直接修改的测试取并集
    ce14 = scope_mod.plan_daily_gate_scope(
        root,
        scope_mod.ChangedPathSet(
            ["core/infrastructure/database.py", "tools/host_tests/test_gate_entrypoints.py"], True, "ce14"
        ),
        specs,
    )
    assert ce14.impact_plan.all_required_groups is True
    assert set(ce14.impact_plan.target_paths) == set(all_discovered)


def test_daily_gate_scope_backup_recovery_narrow_rule():
    root = str(REPO_ROOT)
    specs = daily_fast_ratchet_specs()
    backup_flow_test = "tests/app_runtime/test_backup_import_and_restart_flow.py"

    for trigger_path in (
        "web/routes/workbench/system_actions.py",
        "web/routes/workbench/system_context.py",
        "web/routes/workbench/system_reads.py",
        "web/routes/workbench/system_routes.py",
        "web/routes/workbench/system_runtime.py",
        "core/services/workbench/system/files.py",
    ):
        plan = scope_mod.plan_daily_gate_scope(
            root, scope_mod.ChangedPathSet([trigger_path], True, "backup-recovery"), specs
        )
        assert plan.impact_plan.all_required_groups is False
        assert "workbench:system_backup_recovery" in plan.impact_plan.selected_group_ids
        assert backup_flow_test in plan.impact_plan.target_paths, trigger_path

    recovery_plan = scope_mod.plan_daily_gate_scope(
        root, scope_mod.ChangedPathSet(["templates/workbench/recovery.html"], True, "recovery-html"), specs
    )
    assert recovery_plan.impact_plan.all_required_groups is False
    assert set(recovery_plan.impact_plan.selected_group_ids) == {
        "workbench:frontend",
        "workbench:system_backup_recovery",
    }
    assert set(recovery_plan.impact_plan.target_paths) == {
        "tests/workbench/test_pure_js_contracts.py",
        "tests/app_runtime/test_frontend_offline_static_assets.py",
        backup_flow_test,
    }

    for unrelated_path in (
        "web/routes/workbench/system_log_snapshots.py",
        "templates/workbench/index.html",
    ):
        plan = scope_mod.plan_daily_gate_scope(
            root, scope_mod.ChangedPathSet([unrelated_path], True, "unrelated"), specs
        )
        assert "workbench:system_backup_recovery" not in plan.impact_plan.selected_group_ids
        assert backup_flow_test not in plan.impact_plan.target_paths, unrelated_path


def test_daily_gate_scope_narrows_workbench_subdomains_and_shared_facts_fallback():
    specs = daily_fast_ratchet_specs()

    material_scope = scope_mod.plan_daily_gate_scope(
        str(REPO_ROOT),
        scope_mod.ChangedPathSet(["core/services/workbench/material/service.py"], True, "material"),
        specs,
    )
    assert material_scope.impact_plan.all_required_groups is False
    assert "workbench:material" in material_scope.impact_plan.selected_group_ids
    assert 1 <= len(material_scope.impact_plan.target_paths) <= 10
    assert any("material" in path for path in material_scope.impact_plan.target_paths)

    shared_scope = scope_mod.plan_daily_gate_scope(
        str(REPO_ROOT),
        scope_mod.ChangedPathSet(["core/services/workbench/facts/calendar_days.py"], True, "shared"),
        specs,
    )
    assert "workbench" in shared_scope.impact_plan.selected_group_ids
    assert len(shared_scope.impact_plan.target_paths) >= 25


def test_daily_format_scope_and_production_build():
    specs = daily_fast_ratchet_specs()
    for source in (
        "scripts/workbench/compile.cjs",
        "biome.json",
        "scripts/workbench/package.json",
        "frontend/workbench/app/ReportWorkspace.jsx",
        "frontend/workbench/app/styles/34-run.css",
        "static/workbench/app/main.js",
    ):
        scope = scope_mod.plan_daily_gate_scope(
            str(REPO_ROOT), scope_mod.ChangedPathSet([source], True, "frontend"), specs
        )
        assert "tests/workbench/test_pure_js_contracts.py" in scope.impact_plan.target_paths
        if source.startswith("frontend/"):
            commands = dict(daily_gate.build_fast_static_commands(scope, specs))
            command = commands["source_format"]
            assert "check-format" in command
            assert command[-1] == source
            assert "over_defense" in commands
            assert ENTRY_CSS_DISCIPLINE in commands


def test_daily_gate_commands_use_parallel_fast_static_xdist_and_daily_go_mode():
    specs = daily_fast_ratchet_specs()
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
    assert pytest_label == "impact and focused pytest"
    assert "--color=no" in pytest_cmd
    assert ["-p", "xdist", "-n", "auto", "--dist", "loadscope"] == pytest_cmd[
        pytest_cmd.index("-p") : pytest_cmd.index("-p") + 6
    ]


def test_solver_go_gate_daily_and_full_step_plans():
    daily_steps = go_gate.build_steps("/usr/bin/go", mode="daily", include_gatecheck_tests=False)
    assert [label for label, _cmd in daily_steps] == ["wiregen --check", "gatecheck", "go test -short"]
    assert "-mutate" not in daily_steps[1][1]
    assert daily_steps[2][1] == [
        "/usr/bin/go",
        "test",
        "-json",
        "-count=1",
        "-short",
        "./cmd/aps-solver",
        "./cmd/wiregen",
        "./internal/...",
    ]

    daily_with_gc = go_gate.build_steps("/usr/bin/go", mode="daily", include_gatecheck_tests=True)
    assert [label for label, _cmd in daily_with_gc] == ["wiregen --check", "gatecheck", "go test -short"]
    assert daily_with_gc[2][1] == [*daily_steps[2][1], "./cmd/gatecheck"]

    full_steps = go_gate.build_steps("/usr/bin/go", mode="full")
    assert [label for label, _cmd in full_steps] == ["wiregen --check", "gatecheck -mutate", "go test"]
    assert "-mutate" in full_steps[1][1]
    assert full_steps[2][1] == ["/usr/bin/go", "test", "-json", "-count=1", "./..."]

    specs = daily_fast_ratchet_specs()
    fuzz_scope = scope_mod.plan_daily_gate_scope(
        str(REPO_ROOT),
        scope_mod.ChangedPathSet(["tools/run_solver_go_fuzz.py"], True, "fuzz_gate"),
        specs,
    )
    assert fuzz_scope.solver_go_gate is True


def test_daily_gate_selects_the_suites_that_exercise_each_route():
    root = str(REPO_ROOT)
    specs = daily_fast_ratchet_specs()
    for source, suite in (
        ("web/routes/workbench/actual_gantt.py", "test_wb_suite_b_plans_gantt.py"),
        ("web/routes/workbench/master_overview.py", "test_wb_suite_b_material_calendar.py"),
        ("core/services/workbench/master/overview.py", "test_wb_suite_b_material_calendar.py"),
        ("core/services/workbench/run/solve_selection.py", "test_multi_machine_e2e.py"),
    ):
        changed = scope_mod.ChangedPathSet([source], True, source)
        scope = scope_mod.plan_daily_gate_scope(root, changed, specs)
        assert f"tests/workbench/{suite}" in scope.impact_plan.target_paths, source


def test_full_quality_gate_preserves_all_checks_and_skip_pytest_proof_mode():
    root = str(REPO_ROOT)
    checks = full_gate.plan_gate_checks(root, allow_dirty_worktree=True)
    ids = [spec.check_id for spec in checks]
    assert set(ids) == {
        "sql_boundary",
        "private_imports",
        "dead_path_literals",
        "over_defense",
        "read_cache_boundary",
        ENTRY_UI_COPY,
        ENTRY_CSS_DISCIPLINE,
        ENTRY_TABLE_DOCS_SYNC,
        ENTRY_WORKBENCH_TERMS_SYNC,
        ENTRY_DEAD_CODE_ISLANDS,
        ENTRY_SOLVER_GO_GATE,
        ENTRY_PYRIGHT_GATE_FULL,
        ENTRY_PYRIGHT_TOOLS_FULL,
        ENTRY_IMPORT_CYCLES_ALL_SCOPES,
        ENTRY_FULL_TEST_DEBT,
        "source_format",
        "ruff_check_full",
        "py38_syntax_check",
        "debt_ledger_sync",
    }
    assert len(ids) == len(set(ids))
    assert ids.index(ENTRY_PYRIGHT_GATE_FULL) < ids.index(ENTRY_FULL_TEST_DEBT)
    cycles = next(spec for spec in checks if spec.check_id == ENTRY_IMPORT_CYCLES_ALL_SCOPES)
    assert "--all-scopes" in cycles.args
    tests = next(spec for spec in checks if spec.check_id == ENTRY_FULL_TEST_DEBT)
    assert "--allow-dirty-worktree-proof" in tests.args
    assert "--no-xdist" in full_gate._resolve_args(tests, no_xdist=True)
    assert [s.check_id for s in full_gate.plan_gate_checks(root, skip_pytest=True)] == [
        name for name in ids if name != ENTRY_FULL_TEST_DEBT
    ]
    assert full_gate._proof_mode(worktree_clean=True, skip_pytest=True) == "partial_no_pytest"
    assert full_gate._proof_mode(worktree_clean=False, skip_pytest=True) == "partial_no_pytest"
    assert full_gate._proof_mode(worktree_clean=True, skip_pytest=False) == "clean_worktree"
    assert full_gate._proof_mode(worktree_clean=False, skip_pytest=False) == "dirty_diagnostic"


def test_gate_env_strips_pytest_addopts_and_passed_count_blocks_empty_runs(monkeypatch, tmp_path):
    monkeypatch.setenv("APS_SKIP_QUALITY_GATE", "1")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k nonexistent --collect-only")
    monkeypatch.setenv("PYTEST_PLUGINS", "nonexistent_external_plugin")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / ".git"))

    default_env = build_gate_env()
    assert "APS_SKIP_QUALITY_GATE" not in default_env
    assert "PYTEST_ADDOPTS" not in default_env
    assert "PYTEST_PLUGINS" not in default_env
    assert default_env["GIT_DIR"] == str(tmp_path / ".git")

    stripped_env = build_gate_env(strip_git_local_env=True)
    assert "APS_SKIP_QUALITY_GATE" not in stripped_env
    assert "PYTEST_ADDOPTS" not in stripped_env
    assert "PYTEST_PLUGINS" not in stripped_env
    assert "GIT_DIR" not in stripped_env

    assert extract_passed_test_count("12 passed in 1.23s\n") == 12
    assert extract_passed_test_count("1129 passed, 2 skipped in 195.81s (0:03:15)\n") == 1129
    assert extract_passed_test_count("collected 10 items\n10 tests collected in 0.12s\n") == 0
    assert extract_passed_test_count("5 deselected in 0.01s\n") == 0
    assert extract_passed_test_count("no tests ran in 0.01s\n") == 0

    # 真实子进程实证：PY_COLORS=1 / FORCE_COLOR=1 / PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 下禁色且 -p xdist 生效。
    sample_test = tmp_path / "test_color_xfail_probe.py"
    sample_test.write_text(
        "import pytest\n\n"
        "def test_pass():\n"
        "    assert 1 == 1\n\n"
        "@pytest.mark.xfail(reason='probe')\n"
        "def test_expected_failure():\n"
        "    assert 1 == 2\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PY_COLORS", "1")
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")

    _label, daily_cmd = daily_gate.build_pytest_command([str(sample_test)], use_xdist=False, include_focused=False)
    daily_proc = subprocess.run(
        daily_cmd, cwd=str(tmp_path), env=build_gate_env(), capture_output=True, text=True, encoding="utf-8"
    )
    assert daily_proc.returncode == 0, daily_proc.stdout + daily_proc.stderr
    assert "\x1b[" not in daily_proc.stdout
    assert extract_passed_test_count(daily_proc.stdout) == 1

    full_flags = [arg for arg in FORMAL_FULL_TEST_PYTEST_ARGS if arg not in ("tests", "tools/host_tests")]
    full_cmd = [
        sys.executable,
        "-m",
        "pytest",
        *full_flags,
        "-p",
        "xdist",
        "-n",
        "2",
        "--dist",
        "loadscope",
        str(sample_test),
    ]
    full_proc = subprocess.run(
        full_cmd, cwd=str(tmp_path), env=build_gate_env(), capture_output=True, text=True, encoding="utf-8"
    )
    assert full_proc.returncode == 0, full_proc.stdout + full_proc.stderr
    assert "\x1b[" not in full_proc.stdout
    assert extract_passed_test_count(full_proc.stdout) == 1
    xfails = full_debt.detect_xfail_violations(full_proc.stdout)
    assert any(entry.startswith("XFAIL ") and "test_expected_failure" in entry for entry in xfails), full_proc.stdout

    stale = tmp_path / QUALITY_GATE_FULL_TEST_DEBT_SUMMARY_REL
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text(json.dumps({"status": "passed"}), encoding="utf-8")
    monkeypatch.setattr(full_debt, "_git_status_short", lambda _root: [" M dirty.py"])
    with pytest.raises(QualityGateError, match="工作区存在未提交改动"):
        full_debt.run_check(GateContext(str(tmp_path)), require_clean_worktree_proof=True)
    assert not stale.exists()


def _init_temp_git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Tuple[Path, str, str, Path, str]:
    for key in tuple(os.environ.keys() - build_gate_env(strip_git_local_env=True).keys()):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key, raising=False)

    repo = tmp_path / "repo"
    repo.mkdir()
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }

    def run_git(*args: str) -> str:
        proc = subprocess.run(
            ["git", *args], cwd=str(repo), env=git_env, capture_output=True, text=True, encoding="utf-8", check=True
        )
        return proc.stdout.strip()

    run_git("init")
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    run_git("add", "README.md")
    run_git("commit", "-m", "initial commit")
    first_sha = run_git("rev-parse", "HEAD")

    sample_file = repo / "core" / "sample.py"
    sample_file.parent.mkdir()
    sample_file.write_text("VALUE = 1\n", encoding="utf-8")
    sample_rel = sample_file.relative_to(repo).as_posix()
    run_git("add", sample_rel)
    run_git("commit", "-m", "add sample module")
    head_sha = run_git("rev-parse", "HEAD")

    # 造脏工作区与哨兵日常门禁脚本 + 指向当前 .venv python 的链接。
    (repo / "dirty_untracked.py").write_text("DIRTY = True\n", encoding="utf-8")
    venv_python = (
        repo / ".venv" / ("Scripts" if os.name == "nt" else "bin") / ("python.exe" if os.name == "nt" else "python")
    )
    venv_python.parent.mkdir(parents=True, exist_ok=True)
    venv_python.symlink_to(sys.executable)
    marker = tmp_path / "daily_gate_invoked.txt"
    sentinel = repo / "scripts" / "run_daily_quality_gate.py"
    sentinel.parent.mkdir(parents=True, exist_ok=True)
    sentinel.write_text(
        f"import pathlib, sys\npathlib.Path({str(marker)!r}).write_text(' '.join(sys.argv[1:]), encoding='utf-8')\n",
        encoding="utf-8",
    )
    return repo, first_sha, head_sha, marker, sample_rel


def test_pre_push_skip_escape_hatch_fail_closed_stdin_and_native_hook_install(monkeypatch, tmp_path):
    args = argparse.Namespace(remote_name="origin", remote_url="")
    for skip_value in ("aps-quality-gate", "staged-style,aps-quality-gate", "pre-push"):
        monkeypatch.setenv("SKIP", skip_value)
        assert hook_checks.run_quality_gate(REPO_ROOT, args) == 0

    monkeypatch.setenv("SKIP", "staged-style")
    assert hook_checks._is_hook_skipped("aps-quality-gate") is False
    assert hook_checks._is_hook_skipped("pre-push") is False

    class _BrokenStream(io.StringIO):
        def read(self, size: int = -1) -> str:
            raise OSError("broken pipe")

    with pytest.raises(RuntimeError, match="读取 Git pre-push 输入失败"):
        hook_checks._read_pre_push_refs(_BrokenStream())

    parsed = hook_checks._read_pre_push_refs(
        io.StringIO(
            f"refs/heads/main {'a' * 40} refs/heads/main {'b' * 40}\n"
            f"(delete) {scope_mod.ZERO_SHA} refs/heads/old {'c' * 40}\n"
        )
    )
    assert parsed == [hook_checks.PrePushRef("refs/heads/main", "a" * 40, "refs/heads/main", "b" * 40)]

    with pytest.raises(SystemExit):
        hook_checks.build_parser().parse_args(["run-quality-gate", "--remote-ref", "refs/heads/main"])

    outer_repo = tmp_path / "outer_repo"
    outer_repo.mkdir()
    outer_clean_env = {
        **build_gate_env(strip_git_local_env=True),
        "GIT_AUTHOR_NAME": "Outer User",
        "GIT_AUTHOR_EMAIL": "outer@example.invalid",
        "GIT_COMMITTER_NAME": "Outer User",
        "GIT_COMMITTER_EMAIL": "outer@example.invalid",
    }

    def run_outer_git(*git_args: str) -> str:
        proc = subprocess.run(
            ["git", *git_args],
            cwd=str(outer_repo),
            env=outer_clean_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        return proc.stdout.strip()

    run_outer_git("init")
    (outer_repo / "outer.txt").write_text("outer\n", encoding="utf-8")
    run_outer_git("add", "outer.txt")
    run_outer_git("commit", "-m", "outer initial commit")
    outer_head = run_outer_git("rev-parse", "HEAD")

    monkeypatch.setenv("GIT_DIR", str(outer_repo / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(outer_repo / ".git" / "index"))
    repo, first_sha, head_sha, marker, sample_rel = _init_temp_git_repo(tmp_path, monkeypatch)
    runner = (
        "import pathlib, sys; "
        "from tools import git_hook_checks as h; "
        "args = h.build_parser().parse_args(sys.argv[2:]); "
        "raise SystemExit(h.run_quality_gate(pathlib.Path(sys.argv[1]), args))"
    )
    sub_env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
    sub_env.pop("SKIP", None)

    # 1. Git pre-push 传 remote_name 且 stdin 为空 </dev/null：返回 0，绝不误跑脏工作区。
    empty_stdin = subprocess.run(
        [sys.executable, "-c", runner, str(repo), "run-quality-gate", "origin", "https://example.invalid/repo.git"],
        cwd=str(repo),
        env=sub_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert empty_stdin.returncode == 0, empty_stdin.stdout + empty_stdin.stderr
    assert not marker.exists()

    # 2. 仅删除远端分支：返回 0，不跑脏工作区。
    delete_only = subprocess.run(
        [sys.executable, "-c", runner, str(repo), "run-quality-gate", "origin", "https://example.invalid/repo.git"],
        cwd=str(repo),
        env=sub_env,
        input=f"(delete) {scope_mod.ZERO_SHA} refs/heads/old {head_sha}\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert delete_only.returncode == 0, delete_only.stdout + delete_only.stderr
    assert not marker.exists()

    # 3. 手动无参执行 run-quality-gate：不读 stdin，直接运行当前工作区门禁。
    manual_run = subprocess.run(
        [sys.executable, "-c", runner, str(repo), "run-quality-gate"],
        cwd=str(repo),
        env=sub_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert manual_run.returncode == 0, manual_run.stdout + manual_run.stderr
    assert marker.exists()
    marker.unlink()

    monkeypatch.setattr(sys, "stdin", _BrokenStream())
    monkeypatch.delenv("SKIP", raising=False)
    assert hook_checks.run_quality_gate(repo, argparse.Namespace(remote_name="", remote_url="")) == 0
    assert marker.exists()

    # 4. Git pre-push 带 remote_name 且 stdin 读异常：Fail-Closed 返回 1。
    assert hook_checks.run_quality_gate(repo, argparse.Namespace(remote_name="origin", remote_url="")) == 1

    # 5. 非零未知 from_ref 触发 scope_known=False 全量回退；有效 from_ref 正常 diff。
    missing_from = scope_mod.pre_push_diff_paths(str(repo), "f" * 40, head_sha, "origin")
    assert missing_from == scope_mod.ChangedPathSet([], False, "pre-push from-ref not found")
    valid_diff = scope_mod.pre_push_diff_paths(str(repo), first_sha, head_sha, "origin")
    assert valid_diff == scope_mod.ChangedPathSet([sample_rel], True, "pre-push ref diff")

    verify_env = build_gate_env(strip_git_local_env=True)
    outer_head_after = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(outer_repo),
        env=verify_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout.strip()
    outer_status_after = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(outer_repo),
        env=verify_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout.strip()
    assert outer_head_after == outer_head
    assert outer_status_after == ""

    content = hook_install._pre_push_hook_content(REPO_ROOT, "/venv/bin/python")
    assert hook_install.NATIVE_PRE_PUSH_MARKER in content
    assert "git_hook_checks.py" in content and 'run-quality-gate "$@"' in content
    assert "native_pre_push.py" not in content


def test_check_full_test_debt_detects_xfail_and_builds_xdist_command():
    cmd_xdist = full_debt.build_full_pytest_command(sys.executable, use_xdist=True)
    assert "--color=no" in cmd_xdist
    assert cmd_xdist[-6:] == ["-p", "xdist", "-n", "auto", "--dist", "loadscope"]
    cmd_serial = full_debt.build_full_pytest_command(sys.executable, use_xdist=False)
    assert "--color=no" in cmd_serial
    assert "-n" not in cmd_serial and "xdist" not in cmd_serial

    assert full_debt.detect_xfail_violations("10 passed in 1.23s\n") == []
    assert full_debt.detect_xfail_violations("XFAIL tests/test_a.py::test_x\n1 xfailed in 0.50s\n") == [
        "XFAIL tests/test_a.py::test_x"
    ]
    assert full_debt.detect_xfail_violations("9 passed, 1 xpassed in 0.50s\n") == ["1 xpassed"]


def test_quality_rule_files_follow_production_role_and_broad_except_primitives(tmp_path):
    from tools import path_roles
    from tools import quality_gate_scan_primitives as primitives
    from tools.quality_gate_shared import FORMAL_FULL_TEST_PYTEST_ARGS, collect_quality_rule_files

    assert "tools/host_tests" in FORMAL_FULL_TEST_PYTEST_ARGS
    prod_files = path_roles.iter_role_files(str(REPO_ROOT), (path_roles.PRODUCTION,), (".py",))
    assert collect_quality_rule_files(str(REPO_ROOT)) == prod_files
    assert "app.py" in prod_files and "web/read_cache.py" in prod_files

    sample = "web/bootstrap/entrypoint.py"
    sample_path = tmp_path / sample
    sample_path.parent.mkdir(parents=True, exist_ok=True)
    sample_path.write_text(
        "\n".join(
            [
                "def handler_mix():",
                "    try:",
                "        step_reraise()",
                "    except BaseException:",
                "        record()",
                "        raise",
                "    try:",
                "        step_base()",
                "    except BaseException:",
                "        logger.warning('base')",
                "    try:",
                "        step_tuple()",
                "    except (ValueError, BaseException):",
                "        logger.warning('tuple')",
                "    try:",
                "        step_bare()",
                "    except:",
                "        logger.warning('bare')",
            ]
        ),
        encoding="utf-8",
    )
    entries = primitives.scan_silent_fallback_entries(sample, context=primitives.ScanContext(str(tmp_path)))
    assert [(e["except_ordinal"], e["fallback_kind"]) for e in entries] == [
        (2, "observable_degrade"),
        (3, "observable_degrade"),
        (4, "observable_degrade"),
    ]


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
