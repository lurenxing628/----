"""日常门禁的范围计划：本次改了哪些路径，据此决定细粒度 pytest 影响组、ruff 范围、快棘轮列表，以及是否跑 solver_go 门禁与台账同步检查。

- 日常快档只调度 5 个快边界棘轮（`daily_fast_ratchet_specs`），不跑 `scan_dead_code_islands`（140s）
  与 `scan_import_cycles --all-scopes`（30.5s），两项重扫描留在 `scripts/run_quality_gate.py` 全量发版档。
- 工作台改动按子域选测，共享内核改动运行工作台整组测试。
"""

from __future__ import annotations

import fnmatch
import os
import subprocess
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple

from tools.long_gate_schema import decode_nul_paths
from tools.quality_gate_shared import (
    GateCheckSpec,
    daily_fast_ratchet_specs,
    debt_ledger_sync_spec,
    solver_go_gate_spec,
)
from tools.test_registry import (
    iter_required_regression_common_scope_policy,
    iter_required_regression_groups,
    scope_matches_path,
)

ZERO_SHA = "0" * 40
_GIT_DIFF_NAME_ONLY: Tuple[str, ...] = ("diff", "--no-renames", "--name-only", "-z")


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


class _SubdomainRule(NamedTuple):
    subdomain_id: str
    source_scopes: Tuple[str, ...]
    test_name_patterns: Tuple[str, ...]


# 工作台细粒度子域路由：改动命中明确子域时仅跑该子域测试，改动命中公共内核（如 facts/commands/read_cache）则回退完整 workbench 组。
_WORKBENCH_SUBDOMAIN_RULES: Tuple[_SubdomainRule, ...] = (
    _SubdomainRule(
        "workbench:trial",
        (
            "core/services/workbench/trial/**/*.py",
            "web/routes/workbench/trial*.py",
            "tests/workbench/test_trial_*.py",
            "tests/workbench/test_wb_suite_a_trial.py",
            "tests/test_workbench_trial_facts.py",
        ),
        (
            "test_trial_*.py",
            "test_workbench_trial_facts.py",
            "test_wb_suite_a_trial.py",
            "test_version_archive_plan_reads.py",
        ),
    ),
    _SubdomainRule(
        "workbench:batch",
        (
            "core/services/workbench/batch/**/*.py",
            "web/routes/workbench/batch*.py",
            "tests/workbench/test_wb_suite_b_batches.py",
        ),
        (
            "test_wb_suite_b_batches.py",
            "test_multi_machine_e2e.py",
        ),
    ),
    _SubdomainRule(
        "workbench:process",
        (
            "core/services/workbench/process/**/*.py",
            "web/routes/workbench/process*.py",
            "web/routes/workbench/relation_files.py",
            "tests/workbench/test_process_*.py",
            "tests/workbench/test_wb_suite_b_process_resource.py",
        ),
        (
            "test_process_*.py",
            "test_wb_suite_b_process_resource.py",
            "test_wb_suite_b_outsourcing_piece_files.py",
        ),
    ),
    _SubdomainRule(
        "workbench:material",
        (
            "core/services/workbench/material/**/*.py",
            "web/routes/workbench/material*.py",
            "tests/workbench/test_wb_suite_b_material_calendar.py",
        ),
        ("test_wb_suite_b_material_calendar.py",),
    ),
    _SubdomainRule(
        "workbench:resource",
        (
            "core/services/workbench/resource/**/*.py",
            "web/routes/workbench/resource*.py",
            "web/routes/workbench/calendar*.py",
            "web/routes/workbench/operator_*.py",
            "web/routes/workbench/downtimes.py",
            "tests/workbench/test_resource_*.py",
        ),
        (
            "test_resource_*.py",
            "test_multi_machine_e2e.py",
            "test_wb_suite_b_process_resource.py",
            "test_wb_suite_b_material_calendar.py",
        ),
    ),
    _SubdomainRule(
        "workbench:execution_field",
        (
            "core/services/workbench/execution/**/*.py",
            "core/services/workbench/report/**/*.py",
            "core/services/workbench/outsourcing/**/*.py",
            "web/routes/workbench/execution*.py",
            "web/routes/workbench/field_progress.py",
            "web/routes/workbench/outsourcing.py",
            "web/routes/workbench/reports*.py",
            "web/routes/workbench/actual_gantt.py",
            "tests/workbench/test_execution_*.py",
            "tests/workbench/test_report_*.py",
            "tests/workbench/test_outsourcing_*.py",
            "tests/workbench/test_piece_*.py",
            "tests/workbench/test_wb_suite_b_field_execution.py",
            "tests/workbench/test_wb_suite_b_outsourcing_piece_files.py",
        ),
        (
            "test_execution_*.py",
            "test_multi_machine_e2e.py",
            "test_wb_suite_b_plans_gantt.py",
            "test_report_*.py",
            "test_outsourcing_*.py",
            "test_piece_*.py",
            "test_wb_suite_b_field_execution.py",
            "test_wb_suite_b_outsourcing_piece_files.py",
        ),
    ),
    _SubdomainRule(
        "workbench:run_decision",
        (
            "core/services/workbench/run/**/*.py",
            "core/services/workbench/plan/**/*.py",
            "core/services/workbench/history/**/*.py",
            "core/services/workbench/history_entries/**/*.py",
            "core/services/workbench/calibration/**/*.py",
            "core/services/workbench/decision_file_export.py",
            "web/routes/workbench/run_*.py",
            "web/routes/workbench/plan_reads.py",
            "web/routes/workbench/decision_history.py",
            "web/routes/workbench/calibration*.py",
            "web/routes/workbench/scheduling_jobs.py",
            "web/routes/workbench/preflight.py",
            "tests/workbench/test_run_*.py",
            "tests/workbench/test_calibration_*.py",
            "tests/workbench/test_solve_wire_contract.py",
            "tests/workbench/test_version_archive_plan_reads.py",
            "tests/workbench/test_wb_suite_a_decision_run.py",
            "tests/workbench/test_wb_suite_a_preflight_diagnosis.py",
            "tests/workbench/test_wb_suite_a_calibration_export.py",
            "tests/workbench/test_wb_suite_b_plans_gantt.py",
        ),
        (
            "test_run_*.py",
            "test_multi_machine_e2e.py",
            "test_wb_suite_a_cache_concurrency.py",
            "test_calibration_*.py",
            "test_solve_wire_contract.py",
            "test_version_archive_plan_reads.py",
            "test_wb_suite_a_decision_run.py",
            "test_wb_suite_a_preflight_diagnosis.py",
            "test_wb_suite_a_calibration_export.py",
            "test_wb_suite_b_plans_gantt.py",
        ),
    ),
    _SubdomainRule(
        "workbench:dashboard_master_system",
        (
            "core/services/workbench/dashboard/**/*.py",
            "core/services/workbench/master/**/*.py",
            "core/services/workbench/system/**/*.py",
            "web/routes/workbench/dashboard*.py",
            "web/routes/workbench/master_overview.py",
            "web/routes/workbench/system_*.py",
            "tests/workbench/test_dashboard_*.py",
            "tests/workbench/test_system_*.py",
            "tests/workbench/test_wb_suite_b_dashboard.py",
            "tests/workbench/test_wb_suite_a_cache_concurrency.py",
        ),
        (
            "test_dashboard_*.py",
            "test_system_*.py",
            "test_wb_suite_b_dashboard.py",
            "test_wb_suite_b_material_calendar.py",
            "test_wb_suite_a_cache_concurrency.py",
        ),
    ),
    _SubdomainRule(
        "workbench:frontend",
        (
            "frontend/workbench/**/*",
            "templates/workbench/**/*.html",
            "static/workbench/**/*",
            "tests/**/*.cjs",
            "web/routes/workbench/pages.py",
            "web/routes/workbench/navigation_*.py",
            "web/routes/workbench/assets.py",
            "web/routes/workbench/manual_*.py",
            "tests/workbench/test_pure_js_*.py",
        ),
        (
            "test_pure_js_*.py",
            "test_wb_suite_b_plans_gantt.py",
        ),
    ),
)

_DOC_ONLY_EXTENSIONS: Tuple[str, ...] = (".md", ".rst", ".txt", ".adoc")
_CODESTABLE_CONTENT_EXTENSIONS: Tuple[str, ...] = (".md", ".yaml", ".yml", ".json", ".txt", ".rst")
_DOC_ONLY_PREFIXES: Tuple[str, ...] = ("docs/", "开发文档/", "audit/")
_RUFF_CONFIG_PATTERNS: Tuple[str, ...] = (
    "pyproject.toml",
    "ruff.toml",
    ".ruff.toml",
    "setup.cfg",
    "tox.ini",
)


def scanner_specs(_repo_root: str = "") -> Tuple[GateCheckSpec, ...]:
    """日常快档只返回 5 个快边界棘轮（不含 140s dead_code_islands 与 30.5s import_cycles）。"""
    return daily_fast_ratchet_specs()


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


def _filter_existing_targets(repo_root: str, targets: Sequence[str]) -> List[str]:
    if not repo_root:
        return _dedupe_paths(targets)
    existing: List[str] = []
    for target in _dedupe_paths(targets):
        file_part = target.split("::", 1)[0]
        if os.path.isfile(os.path.join(repo_root, file_part)):
            existing.append(target)
    return existing


def _git_name_only(repo_root: str, args: Sequence[str]) -> Optional[List[str]]:
    result = subprocess.run(["git", *args], cwd=repo_root, capture_output=True)
    if result.returncode != 0:
        return None
    return _dedupe_paths(decode_nul_paths(result.stdout))


def _git_stdout(repo_root: str, args: Sequence[str]) -> Optional[str]:
    result = subprocess.run(
        ["git", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def _git_ref_exists(repo_root: str, ref: str) -> bool:
    value = ref.strip()
    if not value or value == ZERO_SHA:
        return False
    result = subprocess.run(
        ["git", "cat-file", "-e", value + "^{commit}"],
        cwd=repo_root,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


def _git_lines(repo_root: str, args: Sequence[str]) -> Optional[List[str]]:
    output = _git_stdout(repo_root, args)
    if output is None:
        return None
    return [line.strip() for line in output.splitlines() if line.strip()]


def branch_diff_paths(repo_root: str) -> ChangedPathSet:
    upstream = _git_stdout(repo_root, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"])
    if not upstream:
        return ChangedPathSet([], False, "upstream not found")
    merge_base = _git_stdout(repo_root, ["merge-base", "HEAD", upstream])
    if not merge_base:
        return ChangedPathSet([], False, "merge-base not found")
    paths = _git_name_only(repo_root, [*_GIT_DIFF_NAME_ONLY, merge_base + "..HEAD"])
    if paths is None:
        return ChangedPathSet([], False, "branch diff failed")
    return ChangedPathSet(paths, True, "")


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
    first_ancestor = ancestors[0]
    roots = _git_lines(repo_root, ["rev-list", "--max-parents=0", to_ref])
    if roots is None:
        return ChangedPathSet([], False, "pre-push root commit detection failed")
    if first_ancestor in set(roots):
        paths = _git_name_only(repo_root, ["ls-tree", "-r", "--name-only", "-z", to_ref])
        if paths is None:
            return ChangedPathSet([], False, "pre-push root tree listing failed")
        return ChangedPathSet(paths, True, "pre-push new branch includes root commit")
    source = _git_stdout(repo_root, ["rev-parse", first_ancestor + "^"])
    if not source:
        return ChangedPathSet([], False, "pre-push new branch source detection failed")
    paths = _git_name_only(repo_root, [*_GIT_DIFF_NAME_ONLY, source + ".." + to_ref])
    if paths is None:
        return ChangedPathSet([], False, "pre-push new branch diff failed")
    return ChangedPathSet(paths, True, "pre-push new branch diff")


def pre_push_diff_paths(repo_root: str, from_ref: str, to_ref: str, remote_name: str) -> ChangedPathSet:
    to_value = to_ref.strip()
    from_value = from_ref.strip()
    if not to_value:
        return branch_diff_paths(repo_root)
    if to_value == ZERO_SHA:
        return ChangedPathSet([], True, "pre-push delete ref")
    if not _git_ref_exists(repo_root, to_value):
        return ChangedPathSet([], False, "pre-push to-ref not found")
    if _git_ref_exists(repo_root, from_value):
        paths = _git_name_only(repo_root, [*_GIT_DIFF_NAME_ONLY, from_value + ".." + to_value])
        if paths is None:
            return ChangedPathSet([], False, "pre-push ref diff failed")
        return ChangedPathSet(paths, True, "pre-push ref diff")
    return _new_branch_pre_push_paths(repo_root, to_value, remote_name)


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
            stderr = result.stderr.decode("utf-8", errors="replace").strip()
            stdout = result.stdout.decode("utf-8", errors="replace").strip()
            raise LocalChangedPathsError("git " + " ".join(args) + "：" + (stderr or stdout or "git command failed"))
        changed.extend(decode_nul_paths(result.stdout))
    return _dedupe_paths(changed)


def with_local_changes(repo_root: str, target: ChangedPathSet) -> ChangedPathSet:
    try:
        local_paths = local_changed_paths(repo_root)
    except LocalChangedPathsError:
        return ChangedPathSet([], False, "git changed path detection failed")
    return ChangedPathSet(_dedupe_paths([*local_paths, *target.paths]), target.scope_known, target.reason)


def _common_scope_patterns(common_policy: Dict[str, List[str]]) -> List[str]:
    patterns: List[str] = []
    for key in ("input_file_scopes", "config_file_scopes", "tool_file_scopes", "dependency_file_scopes"):
        patterns.extend(common_policy[key])
    return patterns


def _common_static_scope_patterns(common_policy: Dict[str, List[str]]) -> List[str]:
    patterns: List[str] = list(_RUFF_CONFIG_PATTERNS)
    for key in ("config_file_scopes", "tool_file_scopes", "dependency_file_scopes"):
        patterns.extend(common_policy[key])
    return patterns


def _group_scope_patterns(group: Dict[str, Any]) -> List[str]:
    patterns: List[str] = []
    for key in (
        "target_paths",
        "input_file_scopes",
        "config_file_scopes",
        "tool_file_scopes",
        "dependency_file_scopes",
    ):
        patterns.extend(group[key])
    return patterns


def _matches_any(path: str, scopes: Sequence[str]) -> bool:
    return any(scope_matches_path(path, scope) for scope in scopes)


def _is_readme_path(path: str) -> bool:
    return path.rsplit("/", 1)[-1].lower() == "readme.md"


def _is_docs_only_path(path: str) -> bool:
    lowered = path.lower()
    if _is_readme_path(path) or path == "DELIVERY_WIN7.md":
        return True
    if path.startswith(".codestable/"):
        return lowered.endswith(_CODESTABLE_CONTENT_EXTENSIONS)
    if path.startswith(_DOC_ONLY_PREFIXES):
        return lowered.endswith(_DOC_ONLY_EXTENSIONS)
    return False


def _is_direct_test_file(path: str) -> bool:
    return path.startswith("tests/") and os.path.basename(path).startswith("test_") and path.endswith(".py")


def _select_workbench_subdomain_targets(
    path: str, workbench_targets: Sequence[str]
) -> Optional[Tuple[List[str], List[str]]]:
    """按命中的工作台子域合并测试目标。"""
    matched_ids: List[str] = []
    matched_targets: List[str] = []
    for rule in _WORKBENCH_SUBDOMAIN_RULES:
        if not _matches_any(path, rule.source_scopes):
            continue
        matched_ids.append(rule.subdomain_id)
        for target in workbench_targets:
            basename = os.path.basename(target)
            if any(fnmatch.fnmatch(basename, pat) for pat in rule.test_name_patterns):
                matched_targets.append(target)
    if not matched_ids or not matched_targets:
        return None
    return matched_ids, _dedupe_paths(matched_targets)


def _build_impact_plan(repo_root: str, changed: ChangedPathSet) -> ImpactPlan:
    groups = iter_required_regression_groups()
    common_policy = iter_required_regression_common_scope_policy()
    all_targets = _filter_existing_targets(repo_root, [t for g in groups for t in g["target_paths"]])
    all_group_ids = [group["group_id"] for group in groups]

    if not changed.scope_known:
        return ImpactPlan(all_targets, all_group_ids, True, changed.reason)
    if not changed.paths:
        return ImpactPlan([], [], False, "no changed paths detected")
    if all(_is_docs_only_path(path) for path in changed.paths):
        return ImpactPlan([], [], False, "documentation-only changed paths")

    selected_group_ids: List[str] = []
    selected_targets: List[str] = []
    common_patterns = _common_scope_patterns(common_policy)
    group_scopes = [(group["group_id"], _group_scope_patterns(group), group["target_paths"]) for group in groups]

    for path in changed.paths:
        if _is_docs_only_path(path):
            continue
        if _matches_any(path, common_patterns):
            return ImpactPlan(all_targets, all_group_ids, True, "common quality gate scope changed: " + path)

        # 直接修改单个测试文件（且文件仍存在）只跑该测试文件本身，不再拖出整组。
        if _is_direct_test_file(path):
            if not repo_root or os.path.isfile(os.path.join(repo_root, path)):
                if "direct_test" not in selected_group_ids:
                    selected_group_ids.append("direct_test")
                selected_targets.append(path)
            continue

        matched_group = False
        for group_id, scope_patterns, group_targets in group_scopes:
            if not _matches_any(path, scope_patterns):
                continue
            matched_group = True
            if group_id == "workbench":
                narrowed = _select_workbench_subdomain_targets(path, group_targets)
                if narrowed is not None:
                    sub_ids, sub_targets = narrowed
                    for sub_id in sub_ids:
                        if sub_id not in selected_group_ids:
                            selected_group_ids.append(sub_id)
                    selected_targets.extend(sub_targets)
                    continue
            if group_id not in selected_group_ids:
                selected_group_ids.append(group_id)
            selected_targets.extend(group_targets)

        if not matched_group:
            return ImpactPlan(
                all_targets,
                all_group_ids,
                True,
                "changed path is outside known required regression scopes: " + path,
            )

    filtered_targets = _filter_existing_targets(repo_root, selected_targets)
    return ImpactPlan(filtered_targets, selected_group_ids, False, "matched changed paths")


def _build_ruff_plan(
    repo_root: str, changed: ChangedPathSet, impact_plan: ImpactPlan, specs: Sequence[GateCheckSpec]
) -> RuffPlan:
    all_scanner_ids = tuple(spec.check_id for spec in specs)
    if not changed.scope_known:
        return RuffPlan([], True, changed.reason, all_scanner_ids)
    if impact_plan.all_required_groups:
        return RuffPlan([], True, impact_plan.reason, all_scanner_ids)

    static_patterns = _common_static_scope_patterns(iter_required_regression_common_scope_policy())
    for path in changed.paths:
        if _matches_any(path, static_patterns):
            return RuffPlan([], True, "common static quality scope changed: " + path, all_scanner_ids)

    python_paths = [path for path in changed.paths if path.endswith((".py", ".pyi"))]
    if python_paths:
        target_paths = [path for path in python_paths if os.path.isfile(os.path.join(repo_root, path))]
        if target_paths:
            return RuffPlan(target_paths, False, "changed Python files", all_scanner_ids)
        return RuffPlan([], False, "changed Python files are all deleted: scanners only, ruff skipped", all_scanner_ids)

    scanners: List[str] = []
    scope_paths: List[str] = []
    for spec in specs:
        scopes = _spec_trigger_scopes(spec)
        matched = [path for path in changed.paths if _matches_any(path, scopes)]
        if matched:
            scanners.append(spec.check_id)
            scope_paths.extend(matched)
    if scanners:
        return RuffPlan([], False, "scanner scopes changed: " + ", ".join(_dedupe_paths(scope_paths)), tuple(scanners))
    return RuffPlan([], False, "no changed Python files")


def _spec_scope_changed(changed: ChangedPathSet, spec: GateCheckSpec) -> bool:
    if not changed.scope_known:
        return True
    scopes = _spec_trigger_scopes(spec)
    return any(_matches_any(path, scopes) for path in changed.paths)


def _gatecheck_self_tests_needed(changed: ChangedPathSet) -> bool:
    if not changed.scope_known:
        return True
    return any(path.startswith("solver_go/cmd/gatecheck/") for path in changed.paths)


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


def daily_gate_scope_payload(scope: DailyGateScope) -> Dict[str, Any]:
    changed, impact_plan, ruff_plan = scope.changed, scope.impact_plan, scope.ruff_plan
    return {
        "scope_known": changed.scope_known,
        "reason": changed.reason,
        "changed_paths": changed.paths,
        "impact_pytest": {
            "target_paths": impact_plan.target_paths,
            "selected_group_ids": impact_plan.selected_group_ids,
            "all_required_groups": impact_plan.all_required_groups,
            "reason": impact_plan.reason,
        },
        "ruff": {
            "target_paths": ruff_plan.target_paths,
            "all_files": ruff_plan.all_files,
            "reason": ruff_plan.reason,
            "boundary_scanners": list(ruff_plan.boundary_scanners),
        },
    }


__all__ = [
    "ZERO_SHA",
    "ChangedPathSet",
    "DailyGateScope",
    "ImpactPlan",
    "LocalChangedPathsError",
    "RuffPlan",
    "branch_diff_paths",
    "daily_gate_scope_payload",
    "local_changed_paths",
    "plan_daily_gate_scope",
    "pre_push_diff_paths",
    "scanner_specs",
    "with_local_changes",
]
