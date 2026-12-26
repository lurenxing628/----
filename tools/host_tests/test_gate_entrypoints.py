"""Real routing & CLI smoke tests for the reshaped daily/full quality gate entrypoints."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Tuple

import pytest

from scripts import run_daily_quality_gate as daily_gate
from scripts import run_quality_gate as full_gate
from tools import check_full_test_debt as full_debt
from tools import daily_gate_scope as scope_mod
from tools import git_hook_checks as hook_checks
from tools import run_solver_go_gate as go_gate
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
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_regression_groups_reject_uncovered_product_sources(tmp_path):
    from tools.test_registry import validate_test_registry
    from tools.test_registry_data import RegistryGroup

    covered = tmp_path / "core" / "covered.py"
    covered.parent.mkdir(parents=True)
    covered.write_text("VALUE = 1\n", encoding="utf-8")
    target = tmp_path / "tests" / "test_core.py"
    target_rel = target.relative_to(tmp_path).as_posix()
    covered_rel = covered.relative_to(tmp_path).as_posix()
    groups: Tuple[RegistryGroup, ...] = (
        {
            "group_id": "core_only",
            "label": "Core only",
            "target_paths": (target_rel,),
            "input_file_scopes": (covered_rel,),
            "config_file_scopes": (),
            "tool_file_scopes": (),
            "dependency_file_scopes": (),
            "env_keys": (),
        },
    )
    required = (target_rel,)
    assert validate_test_registry(str(tmp_path), required_paths=required, groups=groups)["uncovered_sources"] == []

    orphan = tmp_path / "core" / "uncovered_module.py"
    orphan.write_text("VALUE = 2\n", encoding="utf-8")
    orphan_rel = orphan.relative_to(tmp_path).as_posix()
    with pytest.raises(ValueError, match=f"uncovered_sources={orphan_rel}"):
        validate_test_registry(str(tmp_path), required_paths=required, groups=groups)


def test_daily_scanner_specs_exclude_slow_dead_code_and_import_cycle_scans():
    specs = scope_mod.scanner_specs(str(REPO_ROOT))
    ids = tuple(spec.check_id for spec in specs)
    assert ids == DAILY_FAST_RATCHET_CHECK_IDS
    assert ENTRY_DEAD_CODE_ISLANDS not in ids
    assert ENTRY_IMPORT_CYCLES_ALL_SCOPES not in ids


def test_daily_gate_scope_narrows_workbench_subdomains_and_skips_docs():
    specs = scope_mod.scanner_specs(str(REPO_ROOT))

    # 文档改动只跑两个冒烟用例
    doc_scope = scope_mod.plan_daily_gate_scope(
        str(REPO_ROOT),
        scope_mod.ChangedPathSet(["开发文档/README.md"], True, "docs"),
        specs,
    )
    assert doc_scope.impact_plan.target_paths == []
    assert doc_scope.solver_go_gate is False
    _, smoke = daily_gate.build_pytest_command(doc_scope.impact_plan.target_paths, use_xdist=True)
    assert "-n" not in smoke and all(node in smoke for node in daily_gate.FOCUSED_PYTEST_NODEIDS)

    # 物料改动只带相关工作台测试
    material_scope = scope_mod.plan_daily_gate_scope(
        str(REPO_ROOT),
        scope_mod.ChangedPathSet(["core/services/workbench/material/service.py"], True, "material"),
        specs,
    )
    assert material_scope.impact_plan.all_required_groups is False
    assert "workbench:material" in material_scope.impact_plan.selected_group_ids
    assert 1 <= len(material_scope.impact_plan.target_paths) <= 20
    assert any("material" in path for path in material_scope.impact_plan.target_paths)

    # 修改前端工作台只跑 frontend 子域，不拖出全部后端 workbench 测试
    fe_scope = scope_mod.plan_daily_gate_scope(
        str(REPO_ROOT),
        scope_mod.ChangedPathSet(["frontend/workbench/app/shell/main.jsx"], True, "frontend"),
        specs,
    )
    assert fe_scope.impact_plan.all_required_groups is False
    assert "workbench:frontend" in fe_scope.impact_plan.selected_group_ids
    assert 1 <= len(fe_scope.impact_plan.target_paths) <= 15
    assert "tests/workbench/test_pure_js_contracts.py" in fe_scope.impact_plan.target_paths

    # 修改共享 facts 内核回退完整 workbench 组，避免漏测
    shared_scope = scope_mod.plan_daily_gate_scope(
        str(REPO_ROOT),
        scope_mod.ChangedPathSet(["core/services/workbench/facts/calendar_days.py"], True, "shared"),
        specs,
    )
    assert "workbench" in shared_scope.impact_plan.selected_group_ids
    assert len(shared_scope.impact_plan.target_paths) >= 25


def test_daily_format_scope_and_production_build():
    specs = scope_mod.scanner_specs(str(REPO_ROOT))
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

    # 改了 tools/run_solver_go_fuzz.py 时也必须触发 solver_go_gate
    specs = scope_mod.scanner_specs(str(REPO_ROOT))
    fuzz_scope = scope_mod.plan_daily_gate_scope(
        str(REPO_ROOT),
        scope_mod.ChangedPathSet(["tools/run_solver_go_fuzz.py"], True, "fuzz_gate"),
        specs,
    )
    assert fuzz_scope.solver_go_gate is True


def test_daily_gate_selects_the_suites_that_exercise_each_route():
    root = str(REPO_ROOT)
    for source, suite in (
        ("web/routes/workbench/actual_gantt.py", "test_wb_suite_b_plans_gantt.py"),
        ("web/routes/workbench/master_overview.py", "test_wb_suite_b_material_calendar.py"),
        ("core/services/workbench/master/overview.py", "test_wb_suite_b_material_calendar.py"),
        ("core/services/workbench/run/solve_selection.py", "test_multi_machine_e2e.py"),
    ):
        changed = scope_mod.ChangedPathSet([source], True, source)
        scope = scope_mod.plan_daily_gate_scope(root, changed, scope_mod.scanner_specs(root))
        assert f"tests/workbench/{suite}" in scope.impact_plan.target_paths, source


def test_full_quality_gate_preserves_all_checks_and_merged_import_cycles():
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
