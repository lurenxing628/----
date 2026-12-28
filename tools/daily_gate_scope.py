"""日常快门禁选测器：双根磁盘实时发现 + 修改测试/直接导入并集 + 精简跨域映射 + 纯文档/Go测试/gatecheck 零 pytest。"""

from __future__ import annotations

import ast
import os
import re
import subprocess
from typing import AbstractSet, Any, Dict, List, NamedTuple, Optional, Sequence, Tuple

from tools.import_cycle_analysis import classify, resolve_targets
from tools.import_cycle_graph import current_package_parts, module_from_path
from tools.long_gate_schema import decode_nul_paths
from tools.path_roles import PRODUCTION, TEST, iter_role_files, role_of, role_roots, scope_matches_path
from tools.quality_gate_shared import (
    GateCheckSpec,
    debt_ledger_sync_spec,
    solver_go_gate_spec,
)

ZERO_SHA = "0" * 40
_GIT_DIFF_NAME_ONLY: Tuple[str, ...] = ("diff", "--no-renames", "--name-only", "-z")
_PRODUCTION_SOURCE_ROOTS: Tuple[str, ...] = (
    *role_roots((PRODUCTION,)),
    "frontend/workbench/app",
    "templates",
    "static",
    "schema.sql",
)
_PRODUCTION_SOURCE_EXTENSIONS: Tuple[str, ...] = (".py", ".js", ".jsx", ".cjs", ".css", ".html", ".sql", ".go")
_SKIP_DIR_NAMES = frozenset({"__pycache__", "node_modules", ".git"})

_DOC_ONLY_EXTENSIONS: Tuple[str, ...] = (".md", ".rst", ".txt", ".adoc")
_CODESTABLE_DOC_EXTENSIONS: Tuple[str, ...] = (".md", ".yaml", ".yml", ".json", ".txt", ".rst")
_DOC_ONLY_PREFIXES: Tuple[str, ...] = ("docs/", "开发文档/", "audit/", ".agents/")

_RUFF_CONFIG_PATTERNS: Tuple[str, ...] = ("pyproject.toml", "ruff.toml", ".ruff.toml", "setup.cfg", "tox.ini")
_COMMON_SCOPES: Tuple[str, ...] = (
    "tests/conftest.py",
    "tests/_support/**/*.py",
    "schema.sql",
    "app.py",
    "core/__init__.py",
    "core/errors.py",
    "core/infrastructure/**/*.py",
    "core/services/common/**/*.py",
    "core/shared/**/*.py",
    "web/bootstrap/**/*.py",
    *_RUFF_CONFIG_PATTERNS,
    "pytest.ini",
    "pyrightconfig*.json",
    ".pre-commit-config.yaml",
    ".github/workflows/*.yml",
    "requirements*.txt",
    "poetry.lock",
    "uv.lock",
    "Pipfile.lock",
)
_REL_IMPORT_RE = re.compile(r"\bfrom(?:\s|\\\r?\n)+\.")
_SOLVER_GO_PYTHON_TESTS: Tuple[str, ...] = (
    "tests/app_runtime/test_kernel_session_and_solver_go.py",
    "tests/app_runtime/test_solve_host.py",
    "tests/workbench/test_solve_wire_contract.py",
    "tests/workbench/test_run_solve_host_lifecycle.py",
)


class ChangedPathSet(NamedTuple):
    paths: List[str]
    scope_known: bool
    reason: str


class ImpactPlan(NamedTuple):
    target_paths: List[str]
    selected_group_ids: List[str]
    all_required_groups: bool
    reason: str


class RuffPlan(NamedTuple):
    target_paths: List[str]
    all_files: bool
    reason: str
    boundary_scanners: Tuple[str, ...] = ()


class DailyGateScope(NamedTuple):
    changed: ChangedPathSet
    impact_plan: ImpactPlan
    ruff_plan: RuffPlan
    solver_go_gate: bool
    debt_ledger_sync: bool
    solver_go_gatecheck_tests: bool = False


class _ScopeRule(NamedTuple):
    rule_id: str
    source_scopes: Tuple[str, ...]
    test_globs: Tuple[str, ...]


# 精确规则（Tier 1）：命中一条或多条时取并集，不落入宽域回退。
_SPECIFIC_RULES: Tuple[_ScopeRule, ...] = (
    _ScopeRule(
        "workbench:frontend",
        (
            "frontend/workbench/**/*",
            "templates/workbench/**/*.html",
            "static/workbench/**/*",
            "scripts/workbench/**/*",
            "biome.json",
            "tests/**/*.cjs",
            "vendor/node_modules/esbuild/**/*",
            "vendor/node_modules/@esbuild/**/*",
            "web/routes/workbench/pages.py",
            "web/routes/workbench/navigation_*.py",
            "web/routes/workbench/assets.py",
            "web/routes/workbench/manual_*.py",
        ),
        ("tests/workbench/test_pure_js_contracts.py", "tests/app_runtime/test_frontend_offline_static_assets.py"),
    ),
    _ScopeRule(
        "workbench:calibration",
        ("core/services/workbench/calibration/**/*.py", "web/routes/workbench/calibration*.py"),
        (
            "tests/workbench/test_calibration_*.py",
            "tests/workbench/test_wb_suite_a_calibration_export.py",
            "tests/workbench/test_execution_ledger_commands.py",
            "tests/unit/test_duration_admission.py",
        ),
    ),
    _ScopeRule(
        "workbench:system",
        ("core/services/system/**/*.py", "core/services/workbench/system/**/*.py", "web/routes/workbench/system_*.py"),
        (
            "tests/calendar_maintenance/test_exit_backup_maintenance.py",
            "tests/workbench/test_system_*.py",
            "tests/workbench/test_run_runtime.py",
            "tests/web_pages/test_system_health_route.py",
        ),
    ),
    _ScopeRule(
        "workbench:system_backup_recovery",
        (
            "web/routes/workbench/system_actions.py",
            "web/routes/workbench/system_context.py",
            "web/routes/workbench/system_reads.py",
            "web/routes/workbench/system_routes.py",
            "web/routes/workbench/system_runtime.py",
            "core/services/workbench/system/files.py",
            "templates/workbench/recovery.html",
        ),
        ("tests/app_runtime/test_backup_import_and_restart_flow.py",),
    ),
    _ScopeRule(
        "workbench:trial",
        ("core/services/workbench/trial/**/*.py", "web/routes/workbench/trial*.py"),
        (
            "tests/workbench/test_trial_*.py",
            "tests/test_workbench_trial_facts.py",
            "tests/workbench/test_wb_suite_a_trial.py",
            "tests/workbench/test_version_archive_plan_reads.py",
        ),
    ),
    _ScopeRule(
        "workbench:batch",
        ("core/services/workbench/batch/**/*.py", "web/routes/workbench/batch*.py"),
        ("tests/workbench/test_wb_suite_b_batches.py", "tests/workbench/test_multi_machine_e2e.py"),
    ),
    _ScopeRule(
        "workbench:process",
        (
            "core/services/workbench/process/**/*.py",
            "core/services/process/**/*.py",
            "web/routes/workbench/process*.py",
            "web/routes/workbench/relation_files.py",
        ),
        (
            "tests/workbench/test_process_*.py",
            "tests/workbench/test_wb_suite_b_process_resource.py",
            "tests/workbench/test_wb_suite_b_outsourcing_piece_files.py",
            "tests/models_domain/test_process_workflow_settlement.py",
        ),
    ),
    _ScopeRule(
        "workbench:material",
        (
            "core/services/workbench/material/**/*.py",
            "core/services/material/**/*.py",
            "web/routes/workbench/material*.py",
        ),
        ("tests/workbench/test_wb_suite_b_material_calendar.py", "tests/material/test_*.py"),
    ),
    _ScopeRule(
        "workbench:resource",
        (
            "core/services/workbench/resource/**/*.py",
            "core/services/personnel/**/*.py",
            "web/routes/workbench/resource*.py",
            "web/routes/workbench/calendar*.py",
            "web/routes/workbench/operator_*.py",
            "web/routes/workbench/downtimes.py",
        ),
        (
            "tests/workbench/test_resource_*.py",
            "tests/workbench/test_multi_machine_e2e.py",
            "tests/workbench/test_wb_suite_b_process_resource.py",
            "tests/workbench/test_wb_suite_b_material_calendar.py",
            "tests/calendar_maintenance/test_calendar_periods.py",
        ),
    ),
    _ScopeRule(
        "workbench:execution_field",
        (
            "core/services/workbench/execution/**/*.py",
            "core/services/workbench/report/**/*.py",
            "core/services/workbench/outsourcing/**/*.py",
            "core/services/execution/**/*.py",
            "core/services/report/**/*.py",
            "web/routes/workbench/execution*.py",
            "web/routes/workbench/field_progress.py",
            "web/routes/workbench/outsourcing.py",
            "web/routes/workbench/reports*.py",
            "web/routes/workbench/actual_gantt.py",
        ),
        (
            "tests/workbench/test_execution_*.py",
            "tests/workbench/test_multi_machine_e2e.py",
            "tests/workbench/test_wb_suite_b_plans_gantt.py",
            "tests/workbench/test_report_*.py",
            "tests/workbench/test_outsourcing_*.py",
            "tests/workbench/test_wb_suite_b_field_execution.py",
            "tests/workbench/test_wb_suite_b_outsourcing_piece_files.py",
            "tests/operation_execution/test_*.py",
        ),
    ),
    _ScopeRule(
        "workbench:run_decision",
        (
            "core/services/workbench/run/**/*.py",
            "core/services/workbench/plan/**/*.py",
            "core/services/workbench/history/**/*.py",
            "core/services/workbench/history_entries/**/*.py",
            "web/routes/workbench/run_*.py",
            "web/routes/workbench/plan_reads.py",
            "web/routes/workbench/decision_history.py",
            "web/routes/workbench/scheduling_jobs.py",
            "web/routes/workbench/preflight.py",
        ),
        (
            "tests/workbench/test_run_*.py",
            "tests/workbench/test_multi_machine_e2e.py",
            "tests/workbench/test_wb_suite_a_cache_concurrency.py",
            "tests/workbench/test_solve_wire_contract.py",
            "tests/workbench/test_version_archive_plan_reads.py",
            "tests/workbench/test_wb_suite_a_decision_run.py",
            "tests/workbench/test_wb_suite_a_preflight_diagnosis.py",
            "tests/workbench/test_wb_suite_b_plans_gantt.py",
        ),
    ),
    _ScopeRule(
        "workbench:dashboard_master",
        (
            "core/services/workbench/dashboard/**/*.py",
            "core/services/workbench/master/**/*.py",
            "web/routes/workbench/dashboard*.py",
            "web/routes/workbench/master_overview.py",
        ),
        (
            "tests/workbench/test_dashboard_*.py",
            "tests/workbench/test_wb_suite_b_dashboard.py",
            "tests/workbench/test_wb_suite_b_material_calendar.py",
            "tests/workbench/test_wb_suite_a_cache_concurrency.py",
        ),
    ),
    _ScopeRule(
        "file_protocol",
        (
            "core/models/workbench_table_catalog.py",
            "core/models/workbench_table_descriptor.py",
            "core/models/workbench_*_file.py",
            "core/services/workbench/facts/file_*.py",
            "core/services/workbench/material/file*.py",
            "core/services/workbench/process/file*.py",
            "core/services/workbench/resource/file*.py",
            "core/services/workbench/resource/calendar_files/**/*.py",
            "core/services/workbench/resource/relation_files/**/*.py",
            "core/services/workbench/execution/field_report_files*.py",
            "core/services/workbench/batch/file*.py",
        ),
        ("tests/workbench/test_workbench_file_clear_protocol.py",),
    ),
    _ScopeRule(
        "ui_copy",
        (
            "tools/ui_copy_glossary.json",
            "tools/scan_ui_copy.py",
            "tools/over_defense_comments.py",
            "tools/generate_table_docs.py",
            "static/docs/scheduler_manual.md",
            "core/models/workbench_table_catalog.py",
            "core/models/workbench_table_descriptor.py",
            "core/models/workbench_*_file.py",
        ),
        ("tools/host_tests/test_scan_ui_copy.py",),
    ),
    _ScopeRule(
        "tools:schema",
        ("tools/generate_schema_sql.py",),
        ("tests/migration_db/test_schema_parity.py", "tools/host_tests/test_*.py"),
    ),
    _ScopeRule(
        "tools:gate",
        (
            "tools/run_solver_go_gate.py",
            "tools/run_solver_go_fuzz.py",
            "tools/daily_gate_scope.py",
            "tools/check_full_test_debt.py",
            "tools/git_hook_checks.py",
            "tools/git_hook_blocked_paths.py",
            "tools/install_git_hooks.py",
            "tools/long_gate_*.py",
            "tools/quality_gate_*.py",
            "tools/architecture_scan_cache.py",
            "tools/fast_static_precheck.py",
            "scripts/run_daily_quality_gate.py",
            "scripts/run_quality_gate.py",
            "scripts/sync_debt_ledger.py",
        ),
        ("tools/host_tests/test_gate_entrypoints.py", "tools/host_tests/test_quality_ledger_content.py"),
    ),
    _ScopeRule(
        "tools:terms",
        ("tools/generate_workbench_terms_js.py",),
        ("tests/workbench/test_pure_js_contracts.py", "tools/host_tests/test_gate_entrypoints.py"),
    ),
    _ScopeRule(
        "tools:demo",
        ("tools/wufenchang_demo/**/*",),
        ("tests/config/test_*.py", "tests/workbench/test_wb_suite_a_decision_run.py"),
    ),
    _ScopeRule(
        "scripts:delivery",
        ("scripts/portable_*.py",),
        ("tests/app_runtime/test_runtime_delivery_contracts.py",),
    ),
)

# 宽域回退规则（Tier 2）：仅当单文件未命中任何 Tier 1 精确规则时使用。
_BROAD_RULES: Tuple[_ScopeRule, ...] = (
    _ScopeRule(
        "workbench",
        (
            "core/services/workbench/**/*.py",
            "web/routes/workbench/**/*.py",
            "web/api_responses.py",
            "web/read_cache.py",
            "web/runtime_host.py",
            "web/sample_suite/**/*.py",
        ),
        ("tests/workbench/test_*.py", "tests/test_workbench_trial_facts.py"),
    ),
    _ScopeRule(
        "scheduler",
        ("core/services/scheduler/**/*.py",),
        (
            "tests/gantt/test_*.py",
            "tests/schedule/**/test_*.py",
            "tests/scheduler_analysis/test_*.py",
            "tests/workbench/test_multi_machine_e2e.py",
            "tests/workbench/test_wb_suite_a_*.py",
            "tests/workbench/test_wb_suite_b_plans_gantt.py",
        ),
    ),
    _ScopeRule(
        "data_domain",
        ("core/models/**/*.py", "core/services/**/*.py", "data/**/*.py"),
        (
            "tests/config/test_*.py",
            "tests/excel_data_io/test_*.py",
            "tests/material/test_*.py",
            "tests/migration_db/test_*.py",
            "tests/models_domain/test_*.py",
            "tests/operation_execution/test_*.py",
            "tests/unit/test_*.py",
            "tests/calendar_maintenance/test_*.py",
            "tests/sample/test_*.py",
        ),
    ),
    _ScopeRule(
        "runtime",
        (
            "web/**/*.py",
            "templates/**/*.html",
            "static/**/*",
            "assets/**/*",
            "packaging/win7/**/*",
            "build_win7*.bat",
            "setup_win7_build.bat",
            "validate_dist_exe.py",
            ".codex/hooks/**/*.py",
            ".codex/hooks.json",
        ),
        ("tests/app_runtime/test_*.py", "tests/portable_sample/test_*.py", "tests/web_pages/test_*.py"),
    ),
    _ScopeRule("tools:other", ("tools/**/*.py",), ("tools/host_tests/test_*.py",)),
    _ScopeRule("scripts:other", ("scripts/**/*.py",), ("tools/host_tests/test_gate_entrypoints.py",)),
)


def discover_test_files(repo_root: str) -> List[str]:
    """实时发现双根（tests/ 与 tools/host_tests/）下的全部 test_*.py 文件。"""
    if not repo_root:
        return []
    return [
        path for path in iter_role_files(repo_root, (TEST,), (".py",)) if os.path.basename(path).startswith("test_")
    ]


def _spec_trigger_scopes(spec: GateCheckSpec) -> Tuple[str, ...]:
    return (
        *spec.input_file_scopes,
        *spec.config_file_scopes,
        *spec.tool_file_scopes,
        *spec.dependency_file_scopes,
        *spec.existence_file_scopes,
    )


def _dedupe_paths(paths: Sequence[str]) -> List[str]:
    return list(dict.fromkeys(path for path in paths if path))


def _matches_any(path: str, scopes: Sequence[str]) -> bool:
    return any(scope_matches_path(path, scope) for scope in scopes)


def _expand_test_globs(all_tests: Sequence[str], test_globs: Sequence[str]) -> List[str]:
    return [path for path in all_tests if _matches_any(path, test_globs)]


def _git_name_only(repo_root: str, args: Sequence[str]) -> Optional[List[str]]:
    result = subprocess.run(["git", *args], cwd=repo_root, capture_output=True)
    return None if result.returncode != 0 else _dedupe_paths(decode_nul_paths(result.stdout))


def _git_stdout(repo_root: str, args: Sequence[str]) -> Optional[str]:
    result = subprocess.run(
        ["git", *args], cwd=repo_root, capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    return None if result.returncode != 0 else result.stdout.strip()


def _git_ref_exists(repo_root: str, ref: str) -> bool:
    value = ref.strip()
    if not value or value == ZERO_SHA:
        return False
    return (
        subprocess.run(
            ["git", "cat-file", "-e", value + "^{commit}"],
            cwd=repo_root,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
        == 0
    )


def _git_lines(repo_root: str, args: Sequence[str]) -> Optional[List[str]]:
    output = _git_stdout(repo_root, args)
    return None if output is None else [line.strip() for line in output.splitlines() if line.strip()]


def branch_diff_paths(repo_root: str) -> ChangedPathSet:
    upstream = _git_stdout(repo_root, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"])
    if not upstream:
        return ChangedPathSet([], False, "upstream not found")
    merge_base = _git_stdout(repo_root, ["merge-base", "HEAD", upstream])
    if not merge_base:
        return ChangedPathSet([], False, "merge-base not found")
    paths = _git_name_only(repo_root, [*_GIT_DIFF_NAME_ONLY, merge_base + "..HEAD"])
    return ChangedPathSet([], False, "branch diff failed") if paths is None else ChangedPathSet(paths, True, "")


def _new_branch_pre_push_paths(repo_root: str, to_ref: str, remote_name: str) -> ChangedPathSet:
    if not _git_ref_exists(repo_root, to_ref):
        return ChangedPathSet([], False, "pre-push to-ref not found")
    if not remote_name.strip():
        return ChangedPathSet([], False, "pre-push remote name not found")
    ancestors = _git_lines(
        repo_root, ["rev-list", to_ref, "--topo-order", "--reverse", "--not", "--remotes=" + remote_name]
    )
    if ancestors is None:
        return ChangedPathSet([], False, "pre-push new branch ancestry detection failed")
    if not ancestors:
        return ChangedPathSet([], True, "pre-push has no new commits against remote")
    roots = _git_lines(repo_root, ["rev-list", "--max-parents=0", to_ref])
    if roots is None:
        return ChangedPathSet([], False, "pre-push root commit detection failed")
    if ancestors[0] in set(roots):
        paths = _git_name_only(repo_root, ["ls-tree", "-r", "--name-only", "-z", to_ref])
        if paths is None:
            return ChangedPathSet([], False, "pre-push root tree listing failed")
        return ChangedPathSet(paths, True, "pre-push new branch includes root commit")
    source = _git_stdout(repo_root, ["rev-parse", ancestors[0] + "^"])
    if not source:
        return ChangedPathSet([], False, "pre-push new branch source detection failed")
    paths = _git_name_only(repo_root, [*_GIT_DIFF_NAME_ONLY, source + ".." + to_ref])
    if paths is None:
        return ChangedPathSet([], False, "pre-push new branch diff failed")
    return ChangedPathSet(paths, True, "pre-push new branch diff")


def pre_push_diff_paths(repo_root: str, from_ref: str, to_ref: str, remote_name: str) -> ChangedPathSet:
    to_value, from_value = to_ref.strip(), from_ref.strip()
    if not to_value:
        return branch_diff_paths(repo_root)
    if to_value == ZERO_SHA:
        return ChangedPathSet([], True, "pre-push delete ref")
    if not _git_ref_exists(repo_root, to_value):
        return ChangedPathSet([], False, "pre-push to-ref not found")
    if from_value == ZERO_SHA:
        return _new_branch_pre_push_paths(repo_root, to_value, remote_name)
    if not _git_ref_exists(repo_root, from_value):
        return ChangedPathSet([], False, "pre-push from-ref not found")
    paths = _git_name_only(repo_root, [*_GIT_DIFF_NAME_ONLY, from_value + ".." + to_value])
    if paths is None:
        return ChangedPathSet([], False, "pre-push ref diff failed")
    return ChangedPathSet(paths, True, "pre-push ref diff")


class LocalChangedPathsError(Exception):
    """取本地变更路径的 git 命令失败。"""


def local_changed_paths(repo_root: str) -> List[str]:
    changed: List[str] = []
    for args in (
        _GIT_DIFF_NAME_ONLY,
        (*_GIT_DIFF_NAME_ONLY, "--cached"),
        ("ls-files", "--others", "--exclude-standard", "-z"),
    ):
        result = subprocess.run(["git", *args], cwd=repo_root, capture_output=True)
        if result.returncode != 0:
            msg = (result.stderr or result.stdout).decode("utf-8", errors="replace").strip() or "git command failed"
            raise LocalChangedPathsError("git " + " ".join(args) + "：" + msg)
        changed.extend(decode_nul_paths(result.stdout))
    return _dedupe_paths(changed)


def with_local_changes(repo_root: str, target: ChangedPathSet) -> ChangedPathSet:
    try:
        local_paths = local_changed_paths(repo_root)
    except LocalChangedPathsError:
        return ChangedPathSet([], False, "git changed path detection failed")
    return ChangedPathSet(_dedupe_paths([*local_paths, *target.paths]), target.scope_known, target.reason)


def _is_docs_only_path(path: str) -> bool:
    lowered = path.lower()
    if path == ".gitignore" or path.rsplit("/", 1)[-1].lower() == "readme.md":
        return True
    if "/" not in path and lowered.endswith(".md"):
        return True
    if path.startswith(".codestable/"):
        return lowered.endswith(_CODESTABLE_DOC_EXTENSIONS)
    return path.startswith(_DOC_ONLY_PREFIXES) and lowered.endswith(_DOC_ONLY_EXTENSIONS)


def _is_direct_test_file(path: str) -> bool:
    if not (os.path.basename(path).startswith("test_") and path.endswith(".py")):
        return False
    try:
        return role_of(path) == TEST
    except ValueError:
        return False


def _match_tool_host_test(path: str, all_tests: Sequence[str]) -> Optional[str]:
    """约定路由：tools/<name>.py 或 tools/<pkg>/*.py 命中同名宿主测试则精准单跑。"""
    if not path.startswith("tools/") or not path.endswith(".py"):
        return None
    rel = path[len("tools/") :]
    stem = rel.split("/", 1)[0] if "/" in rel else os.path.splitext(rel)[0]
    for candidate in (f"tools/host_tests/test_{stem}.py", f"tools/host_tests/test_verify_{stem}.py"):
        if candidate in all_tests:
            return candidate
    return None


def _direct_importing_tests(
    repo_root: str,
    all_tests: Sequence[str],
    changed_py_paths: Sequence[str],
    *,
    already_selected: AbstractSet[str],
) -> List[str]:
    changed_mod_to_file = {mod: path for path in changed_py_paths for mod in (module_from_path(path),) if mod}
    if not changed_mod_to_file:
        return []
    leaves = tuple(dict.fromkeys(mod.rsplit(".", 1)[-1] for mod in changed_mod_to_file))
    matched: List[str] = []
    for test_path in all_tests:
        if test_path in already_selected:
            continue
        abs_path = os.path.join(repo_root, test_path)
        with open(abs_path, encoding="utf-8") as handle:
            source = handle.read()
        if not any(leaf in source for leaf in leaves) and not _REL_IMPORT_RE.search(source):
            continue
        try:
            tree = ast.parse(source, filename=test_path)
        except SyntaxError:
            matched.append(test_path)
            continue
        pkg = current_package_parts(test_path, module_from_path(test_path))
        if any(resolve_targets(stmt, pkg, changed_mod_to_file) for stmt, _ctx in classify(tree)):
            matched.append(test_path)
    return matched


def _build_impact_plan(repo_root: str, changed: ChangedPathSet) -> ImpactPlan:
    all_tests = discover_test_files(repo_root)
    if not changed.scope_known:
        return ImpactPlan(all_tests, ["all_discovered"], True, changed.reason)
    if not changed.paths:
        return ImpactPlan([], [], False, "no changed paths detected")
    if all(_is_docs_only_path(path) for path in changed.paths):
        return ImpactPlan([], [], False, "documentation-only changed paths")

    # 双根直接修改的测试文件最先收集，后续无论窄选还是全量回退都取并集，永不漏跑所改测试。
    direct_targets: List[str] = []
    non_test_paths: List[str] = []
    for path in changed.paths:
        if _is_docs_only_path(path):
            continue
        if _is_direct_test_file(path):
            if os.path.isfile(os.path.join(repo_root, path)):
                direct_targets.append(path)
            continue
        non_test_paths.append(path)

    selected_groups: List[str] = ["direct_test"] if direct_targets else []
    selected_targets: List[str] = list(direct_targets)

    for path in non_test_paths:
        if _matches_any(path, _COMMON_SCOPES):
            return ImpactPlan(
                _dedupe_paths([*direct_targets, *all_tests]),
                ["all_discovered"],
                True,
                "common quality gate scope changed: " + path,
            )
        if path.startswith("solver_go/"):
            if path.startswith("solver_go/cmd/gatecheck/"):
                rule_id, test_globs = "solver_go:gatecheck", ()
            elif path.endswith("_test.go"):
                rule_id, test_globs = "solver_go:test", ()
            else:
                rule_id, test_globs = "solver_go:kernel", _SOLVER_GO_PYTHON_TESTS
            if rule_id not in selected_groups:
                selected_groups.append(rule_id)
            selected_targets.extend(_expand_test_globs(all_tests, test_globs))
            continue

        matched_rules = [rule for rule in _SPECIFIC_RULES if _matches_any(path, rule.source_scopes)]
        if not matched_rules:
            matched_tool_test = _match_tool_host_test(path, all_tests)
            if matched_tool_test is not None:
                if "tools:direct" not in selected_groups:
                    selected_groups.append("tools:direct")
                selected_targets.append(matched_tool_test)
                continue
            matched_rules = [rule for rule in _BROAD_RULES if _matches_any(path, rule.source_scopes)]
        if not matched_rules:
            return ImpactPlan(
                _dedupe_paths([*direct_targets, *all_tests]),
                ["all_discovered"],
                True,
                "changed path is outside known regression scopes: " + path,
            )
        for rule in matched_rules:
            if rule.rule_id not in selected_groups:
                selected_groups.append(rule.rule_id)
            selected_targets.extend(_expand_test_globs(all_tests, rule.test_globs))

    changed_py_paths = [path for path in non_test_paths if path.endswith(".py")]
    if changed_py_paths:
        extra_direct_imports = _direct_importing_tests(
            repo_root, all_tests, changed_py_paths, already_selected=set(selected_targets)
        )
        if extra_direct_imports:
            selected_groups.append("direct_import")
            selected_targets.extend(extra_direct_imports)

    return ImpactPlan(_dedupe_paths(selected_targets), selected_groups, False, "matched changed paths")


def _build_ruff_plan(
    repo_root: str, changed: ChangedPathSet, impact_plan: ImpactPlan, specs: Sequence[GateCheckSpec]
) -> RuffPlan:
    all_scanner_ids = tuple(spec.check_id for spec in specs)
    if not changed.scope_known:
        return RuffPlan([], True, changed.reason, all_scanner_ids)
    if impact_plan.all_required_groups:
        return RuffPlan([], True, impact_plan.reason, all_scanner_ids)
    python_paths = [path for path in changed.paths if path.endswith((".py", ".pyi"))]
    if python_paths:
        target_paths = [path for path in python_paths if os.path.isfile(os.path.join(repo_root, path))]
        if target_paths:
            return RuffPlan(target_paths, False, "changed Python files", all_scanner_ids)
        return RuffPlan([], False, "changed Python files are all deleted: scanners only, ruff skipped", all_scanner_ids)
    scanners: List[str] = []
    scope_paths: List[str] = []
    for spec in specs:
        matched = [path for path in changed.paths if _matches_any(path, _spec_trigger_scopes(spec))]
        if matched:
            scanners.append(spec.check_id)
            scope_paths.extend(matched)
    if scanners:
        return RuffPlan([], False, "scanner scopes changed: " + ", ".join(_dedupe_paths(scope_paths)), tuple(scanners))
    return RuffPlan([], False, "no changed Python files")


def _spec_scope_changed(changed: ChangedPathSet, spec: GateCheckSpec) -> bool:
    return True if not changed.scope_known else any(_matches_any(p, _spec_trigger_scopes(spec)) for p in changed.paths)


def _gatecheck_self_tests_needed(changed: ChangedPathSet) -> bool:
    return True if not changed.scope_known else any(p.startswith("solver_go/cmd/gatecheck/") for p in changed.paths)


def plan_daily_gate_scope(repo_root: str, changed: ChangedPathSet, specs: Sequence[GateCheckSpec]) -> DailyGateScope:
    """同一份变更路径得到的唯一日常门禁计划。"""
    impact_plan = _build_impact_plan(repo_root, changed)
    run_go_gate = _spec_scope_changed(changed, solver_go_gate_spec(mode="daily"))
    return DailyGateScope(
        changed,
        impact_plan,
        _build_ruff_plan(repo_root, changed, impact_plan, specs),
        run_go_gate,
        _spec_scope_changed(changed, debt_ledger_sync_spec()),
        run_go_gate and _gatecheck_self_tests_needed(changed),
    )


def _collect_production_sources(repo_root: str) -> List[str]:
    files: List[str] = []
    for rel_root in _PRODUCTION_SOURCE_ROOTS:
        abs_root = os.path.join(repo_root, rel_root.replace("/", os.sep))
        if os.path.isfile(abs_root):
            files.append(rel_root)
        elif os.path.isdir(abs_root):
            for dirpath, dirnames, filenames in os.walk(abs_root):
                dirnames[:] = [name for name in dirnames if name not in _SKIP_DIR_NAMES]
                files.extend(
                    os.path.relpath(os.path.join(dirpath, name), repo_root).replace("\\", "/")
                    for name in filenames
                    if name.endswith(_PRODUCTION_SOURCE_EXTENSIONS)
                )
    return sorted(dict.fromkeys(files))


def validate_daily_gate_scope_rules(
    repo_root: str,
    *,
    covered_scopes: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """核验双根磁盘测试非空且所有生产源码均被日常选测规则覆盖。"""
    discovered = discover_test_files(repo_root)
    if not discovered:
        raise ValueError("daily_gate_scope validation failed: no test files discovered")
    scopes: Tuple[str, ...] = (
        tuple(covered_scopes)
        if covered_scopes is not None
        else (
            *_COMMON_SCOPES,
            "solver_go/**/*",
            *(scope for rule in (*_SPECIFIC_RULES, *_BROAD_RULES) for scope in rule.source_scopes),
        )
    )
    uncovered = [path for path in _collect_production_sources(repo_root) if not _matches_any(path, scopes)]
    if uncovered:
        raise ValueError("daily_gate_scope validation failed: uncovered_sources=" + ", ".join(uncovered))
    return {"discovered_test_count": len(discovered), "uncovered_sources": []}


__all__ = [
    "ZERO_SHA",
    "ChangedPathSet",
    "DailyGateScope",
    "ImpactPlan",
    "LocalChangedPathsError",
    "RuffPlan",
    "branch_diff_paths",
    "discover_test_files",
    "local_changed_paths",
    "plan_daily_gate_scope",
    "pre_push_diff_paths",
    "validate_daily_gate_scope_rules",
    "with_local_changes",
]
