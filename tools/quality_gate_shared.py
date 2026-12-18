from __future__ import annotations

import glob
import json
import os
import re
import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from tools import (
    scan_dead_path_literals,
    scan_import_cycles,
    scan_over_defense,
    scan_private_imports,
    scan_sql_boundary,
)
from tools.long_gate_paths import LEDGER_REL
from tools.long_gate_schema import (
    PRIVATE_ENVIRONMENT_KEYS,
    PUBLIC_ENVIRONMENT_KEYS,
    RUNTIME_FINGERPRINT_KEYS,
    SensitiveSourceError,
    private_environment_value,
    read_file_content,
)
from tools.path_roles import (
    PRODUCTION,
    ROLES,
    ROOT_FILE_SCOPE_PREFIX,
    python_file_scopes,
    role_python_file_scopes,
    role_roots,
)
from tools.test_registry import (
    QUALITY_GATE_REQUIRED_TESTS,
    iter_required_regression_common_scope_policy,
    iter_required_regression_groups,
)
from tools.test_registry import (
    iter_required_tests as _registry_required_tests,
)
from tools.test_registry import (
    required_test_nodeid_matches as _registry_required_test_nodeid_matches,
)
from tools.test_registry_data import CODESTABLE_TOOL_FILES
from tools.test_registry_data import ESBUILD_SCOPES as _ESBUILD_GATE_SCOPES

QUALITY_GATE_LEGACY_ROOT_REL = os.path.join("evidence", "QualityGate")
QUALITY_GATE_ROOT_REL = os.path.join(QUALITY_GATE_LEGACY_ROOT_REL, "v4")
QUALITY_GATE_MANIFEST_REL = os.path.join(QUALITY_GATE_ROOT_REL, "quality_gate_manifest.json")
QUALITY_GATE_RECEIPTS_DIR_REL = os.path.join(QUALITY_GATE_ROOT_REL, "receipts")
QUALITY_GATE_LOGS_DIR_REL = os.path.join(QUALITY_GATE_ROOT_REL, "logs")
QUALITY_GATE_CURRENT_FULL_TEST_DEBT_REL = os.path.join(
    QUALITY_GATE_ROOT_REL,
    "current_full_test_debt.json",
)
# 失败后把 current 明细改名留存到此处供事后排错（单文件覆盖、不堆积、随 .gitignore 隐身）。
QUALITY_GATE_FAILED_FULL_TEST_DEBT_REL = os.path.join(
    QUALITY_GATE_ROOT_REL,
    "current_full_test_debt.failed.json",
)
QUALITY_GATE_FULL_TEST_DEBT_SUMMARY_REL = os.path.join(
    QUALITY_GATE_ROOT_REL,
    "full_test_debt_summary.json",
)
QUALITY_GATE_REQUIRED_REGRESSIONS_REL = os.path.join(
    QUALITY_GATE_ROOT_REL,
    "required_regressions.json",
)
QUALITY_GATE_DEBT_LEDGER_SYNC_REL = os.path.join(
    QUALITY_GATE_ROOT_REL,
    "debt_ledger_sync.json",
)
QUALITY_GATE_RUFF_CHECK_FULL_REL = os.path.join(
    QUALITY_GATE_ROOT_REL,
    "ruff_check_full.json",
)
QUALITY_GATE_PYRIGHT_GATE_FULL_REL = os.path.join(
    QUALITY_GATE_ROOT_REL,
    "pyright_gate_full.json",
)
QUALITY_GATE_PYRIGHT_TOOLS_FULL_REL = os.path.join(
    QUALITY_GATE_ROOT_REL,
    "pyright_tools_full.json",
)
QUALITY_GATE_QUICKREF_VS_ROUTES_REL = os.path.join(
    QUALITY_GATE_ROOT_REL,
    "quickref_vs_routes.md",
)
QUALITY_GATE_COLLECT_NODEIDS_REL = os.path.join(
    QUALITY_GATE_LEGACY_ROOT_REL,
    "collect_nodeids.v2.json",
).replace("\\", "/")

ENTRY_PYTEST_COLLECT_ALL = "pytest_collect_all"
ENTRY_FULL_TEST_DEBT = "full_test_debt"
ENTRY_RUFF_CHECK_FULL = "ruff_check_full"
ENTRY_PYRIGHT_GATE_FULL = "pyright_gate_full"
ENTRY_PYRIGHT_TOOLS_FULL = "pyright_tools_full"
ENTRY_REQUIRED_REGRESSIONS = "required_regressions"
ENTRY_DEBT_LEDGER_SYNC = "debt_ledger_sync"
ENTRY_QUICKREF_VS_ROUTES = "quickref_vs_routes"
ENTRY_IMPORT_CYCLES_PRODUCTION = "import_cycles_production"
ENTRY_IMPORT_CYCLES_WITH_TESTS = "import_cycles_with_tests"
ENTRY_SQL_BOUNDARY = "sql_boundary"
ENTRY_PRIVATE_IMPORTS = "private_imports"
ENTRY_DEAD_PATH_LITERALS = "dead_path_literals"
ENTRY_OVER_DEFENSE = "over_defense"
ENTRY_DEAD_CODE_ISLANDS = "dead_code_islands"
ENTRY_SOLVER_GO_GATE = "solver_go_gate"
# 全仓棘轮扫描器：只要判了 Python 源码就一起跑；它们与循环依赖扫描器的 config_file_scopes 恰好是各自的基线文件。
BOUNDARY_RATCHET_CHECK_IDS = (
    ENTRY_SQL_BOUNDARY,
    ENTRY_PRIVATE_IMPORTS,
    ENTRY_DEAD_PATH_LITERALS,
    ENTRY_OVER_DEFENSE,
    ENTRY_DEAD_CODE_ISLANDS,
)
IMPORT_CYCLE_CHECK_IDS = (ENTRY_IMPORT_CYCLES_PRODUCTION, ENTRY_IMPORT_CYCLES_WITH_TESTS)
ENTRY_VERSION_OR_ENV_PROBE = "version_or_env_probe"
ENTRY_ROADMAP_YAML_VALIDATION = "roadmap_yaml_validation"
ENTRY_PY38_SYNTAX_CHECK = "py38_syntax_check"
# The retained suite is the complete suite: no marker-based exclusions or browser lane.
FORMAL_FULL_TEST_PYTEST_ARGS = ["tests", "-q", "--tb=short", "-ra", "-p", "no:cacheprovider"]
REQUIRED_BROWSER_ENV_OVERLAY = {
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONUTF8": "1",
    "PYTHONIOENCODING": "utf-8",
}
QUALITY_GATE_PYRIGHT_GATE_CONFIG = "pyrightconfig.gate.json"
QUALITY_GATE_PYRIGHT_TOOLS_CONFIG = "pyrightconfig.tools.json"
QUALITY_GATE_PROOF_SCOPE = {
    "claim": "required_registry_bound_to_clean_worktree",
    "does_not_claim": "risk_coverage_complete",
}
# 形状变化时加 1，旧版本的 manifest 与 receipt 明确失效、不能续跑。receipt 绑定命令日志原文与自写产物摘要。
QUALITY_GATE_PROOF_SCHEMA_VERSION = 7
IMPORT_CYCLE_PRODUCTION_DISPLAY = (
    "python -m tools.scan_import_cycles --fail-on-new-cycle --quiet-when-clean"
)
IMPORT_CYCLE_WITH_TESTS_DISPLAY = (
    "python -m tools.scan_import_cycles --include-tests --fail-on-new-cycle --quiet-when-clean"
)
IMPORT_CYCLE_PRODUCTION_ARGS = (
    "-m",
    "tools.scan_import_cycles",
    "--fail-on-new-cycle",
    "--quiet-when-clean",
)
IMPORT_CYCLE_WITH_TESTS_ARGS = (
    "-m",
    "tools.scan_import_cycles",
    "--include-tests",
    "--fail-on-new-cycle",
    "--quiet-when-clean",
)
QUALITY_GATE_TOOL_PATHS = [
    "scripts/run_daily_quality_gate.py",
    "scripts/run_quality_gate.py",
    "scripts/sync_debt_ledger.py",
    "tools/fast_static_precheck.py",
    "tools/git_hook_blocked_paths.py",
    "tools/git_hook_cache.py",
    "tools/git_hook_checks.py",
    "tools/daily_gate_scope.py",
    "tools/check_full_test_debt.py",
    "tools/collect_full_test_debt.py",
    "tools/full_test_debt_shards.py",
    "tools/benchmark_full_test_debt_shards.py",
    "tools/verify_required_regressions_from_full_test_debt.py",
    "tools/architecture_scan_cache.py",
    "tools/long_gate_cache.py",
    "tools/long_gate_collect.py",
    "tools/long_gate_fingerprint.py",
    "tools/long_gate_manifest.py",
    "tools/long_gate_paths.py",
    "tools/long_gate_records.py",
    "tools/long_gate_schema.py",
    "tools/long_gate_summary.py",
    "tools/quality_gate_entries.py",
    "tools/quality_gate_ledger.py",
    "tools/quality_gate_operations.py",
    "tools/quality_gate_scan.py",
    "tools/quality_gate_scan_primitives.py",
    "tools/quality_gate_shared.py",
    "tools/scan_dead_code_islands.py",
    "tools/import_cycle_analysis.py",
    "tools/import_cycle_baseline.py",
    "tools/import_cycle_graph.py",
    "tools/scan_import_cycles.py",
    "tools/boundary_baseline.py",
    "tools/scan_sql_boundary.py",
    "tools/scan_private_imports.py",
    "tools/scan_dead_path_literals.py",
    "tools/scan_over_defense.py",
    "tools/over_defense_comments.py",
    "tools/over_defense_findings.py",
    "tools/over_defense_tests.py",
    "tools/path_roles.py",
    "tools/run_solver_go_gate.py",
    "tools/run_solver_go_fuzz.py",
    "tools/verify_dynamic_site_e2e.py",
    "tools/dynamic_site_e2e/__init__.py",
    "tools/dynamic_site_e2e/facts.py",
    "tools/dynamic_site_e2e/field_changes.py",
    "tools/dynamic_site_e2e/flow.py",
    "tools/dynamic_site_e2e/invariants.py",
    "tools/dynamic_site_e2e/ledger.py",
    "tools/dynamic_site_e2e/readouts.py",
    "tools/dynamic_site_e2e/replan.py",
    "tools/dynamic_site_e2e/report.py",
    "tools/dynamic_site_e2e/scheduling.py",
    "tools/dynamic_site_e2e/site.py",
    "tools/dynamic_site_e2e/site_targets.py",
    "tools/dynamic_site_e2e/trial_flow.py",
    ".codestable/checkup/scripts/callgraph_call_sites.py",
    ".codestable/checkup/scripts/callgraph_dataflow.py",
    ".codestable/checkup/scripts/callgraph_extract.py",
    ".codestable/checkup/scripts/callgraph_function_index.py",
    ".codestable/checkup/scripts/callgraph_type_resolver.py",
    "tools/dead_code_usage/__init__.py",
    "tools/dead_code_usage/ast_nodes.py",
    "tools/dead_code_usage/ast_usage.py",
    "tools/dead_code_usage/binder.py",
    "tools/dead_code_usage/calls.py",
    "tools/dead_code_usage/exprs.py",
    "tools/dead_code_usage/frames.py",
    "tools/dead_code_usage/imports.py",
    "tools/dead_code_usage/model.py",
    "tools/dead_code_usage/program.py",
    "tools/dead_code_usage/protocols.py",
    "tools/dead_code_usage/reference_index.py",
    "tools/dead_code_usage/scip_usage.py",
    "tools/dead_code_usage/scope.py",
    "tools/dead_code_usage/solver.py",
    "tools/dead_code_usage/stmts.py",
    "tools/dead_code_usage/type_hints.py",
    "tools/dead_code_usage/values.py",
    "tools/dead_code_usage/walker.py",
    "tools/scan_py38plus_syntax.py",
    "tools/full_test_debt_proof.py",
    "tools/test_registry.py",
    "tools/test_registry_data.py",
    "tests/conftest.py",
    *CODESTABLE_TOOL_FILES,
    ".limcode/skills/aps-full-selftest/scripts/run_full_selftest.py",
    "tests/app_runtime/test_frontend_offline_static_assets.py",
    "scripts/workbench/asset_sources.py",
    "scripts/workbench/entry_bundle.py",
    "scripts/workbench/vendor_react.py",
    "scripts/workbench/node_runtime.py",
    "scripts/workbench/build.py",
    ".limcode/skills/aps-start-and-rerun-route/scripts/run_start_and_rerun_route.py",
]
QUALITY_GATE_SOURCE_FILES = tuple(
    dict.fromkeys(
        (
            ".pre-commit-config.yaml",
            ".github/workflows/quality.yml",
            "pyproject.toml",
            LEDGER_REL,
            QUALITY_GATE_PYRIGHT_GATE_CONFIG,
            QUALITY_GATE_PYRIGHT_TOOLS_CONFIG,
            ".codestable/checkup/baseline.json",
            ".codestable/checkup/data_policy_baseline.json",
            ".codestable/checkup/dead_code_islands_baseline.json",
            ".codestable/checkup/dead_path_literal_baseline.json",
            ".codestable/checkup/import_cycles_production_baseline.json",
            ".codestable/checkup/import_cycles_with_tests_baseline.json",
            ".codestable/checkup/over_defense_baseline.json",
            ".codestable/checkup/private_import_baseline.json",
            ".codestable/checkup/sql_boundary_baseline.json",
            *QUALITY_GATE_TOOL_PATHS,
            *QUALITY_GATE_REQUIRED_TESTS,
            "tests/gate_meta/check_quickref_vs_routes.py",
        )
    )
)

LEDGER_BEGIN = "<!-- APS-DEBT-LEDGER:BEGIN -->"
LEDGER_END = "<!-- APS-DEBT-LEDGER:END -->"

LEDGER_SCHEMA_VERSION = 3
FILE_SIZE_LIMIT = 500
COMPLEXITY_THRESHOLD = 15

CORE_DIRS = [
    "web/routes",
    "core/services",
    "data/repositories",
    "core/models",
    "core/infrastructure",
    "web/viewmodels",
]
STARTUP_SCOPE_PATTERNS = ["web/bootstrap/**/*.py"]

FALLBACK_KIND_VALUES = {
    "silent_swallow",
    "silent_default_fallback",
    "observable_degrade",
    "cleanup_best_effort",
    "broad_io_boundary",
}
ENTRY_STATUS_VALUES = {"open", "in_progress", "blocked", "fixed"}
# These real Windows socket / process / batch delegation tests require Windows. Their existing
# skipif permits POSIX collection; the Windows gate must execute them and obtain passed reports.
REQUIRED_REGRESSION_ALLOWED_SKIPPED_PLATFORMS: Dict[str, Tuple[str, ...]] = {
    "tests/app_runtime/test_launcher_startup.py::test_direct_process_preserves_unicode_arguments_working_directory_and_environment": ("posix",),
    "tests/app_runtime/test_launcher_startup.py::test_cmd_entry_preserves_unicode_bang_path_without_path_search[entry_source0-aps-launcher.ps1]": ("posix",),
    "tests/app_runtime/test_launcher_startup.py::test_cmd_entry_preserves_unicode_bang_path_without_path_search[entry_source1-Start.ps1]": ("posix",),
    "tests/app_runtime/test_runtime_server_binding.py::test_listener_rejects_even_a_reusable_competing_bind": ("posix",),
    "tests/app_runtime/test_runtime_server_binding.py::test_competing_reusable_listener_is_not_stolen": ("posix",),
    "tests/app_runtime/test_runtime_server_binding.py::test_fallback_serves_on_the_same_reserved_socket": ("posix",),
    "tests/app_runtime/test_runtime_server_binding.py::test_failed_bind_does_not_leak_a_socket": ("posix",),
    "tests/app_runtime/test_runtime_server_binding.py::test_failed_listen_releases_the_bound_socket": ("posix",),
    "tests/app_runtime/test_win7_portable_build_contracts.py::test_build_entries_delegate_to_package_script_and_preserve_its_exit_code": ("posix",),
}
# These required tests execute real PowerShell scripts via APS_TEST_POWERSHELL / powershell / pwsh.
# On Windows (nt) or any POSIX host with PowerShell available, they MUST run and pass;
# only on POSIX hosts without PowerShell (powershell_available is False) may they be skipped.
REQUIRED_REGRESSION_POWERSHELL_RUNTIME_NODEIDS: Tuple[str, ...] = (
    "tests/app_runtime/test_win7_portable_build_contracts.py::test_package_script_uses_only_the_repository_build_venv",
    "tests/app_runtime/test_win7_portable_build_contracts.py::test_package_script_guards_version_before_anything_else",
    "tests/app_runtime/test_launcher_startup.py::test_unicode_log_and_pid_queries_stay_in_one_process",
    r"tests/app_runtime/test_launcher_startup.py::test_health_identity_and_readonly_recovery[200-patch0-LOCAL\\operator-0]",
    r"tests/app_runtime/test_launcher_startup.py::test_health_identity_and_readonly_recovery[503-patch1-LOCAL\\operator-3]",
    r"tests/app_runtime/test_launcher_startup.py::test_health_identity_and_readonly_recovery[503-patch2-LOCAL\\operator-2]",
    r"tests/app_runtime/test_launcher_startup.py::test_health_identity_and_readonly_recovery[200-patch3-LOCAL\\operator-2]",
    r"tests/app_runtime/test_launcher_startup.py::test_health_identity_and_readonly_recovery[200-patch4-LOCAL\\operator-2]",
    r"tests/app_runtime/test_launcher_startup.py::test_health_identity_and_readonly_recovery[200-patch5-LOCAL\\operator-2]",
    r"tests/app_runtime/test_launcher_startup.py::test_health_identity_and_readonly_recovery[200-patch6-OTHER\\operator-4]",
    "tests/app_runtime/test_launcher_startup.py::test_existing_owner_and_database_are_verified_before_reuse",
    "tests/app_runtime/test_launcher_startup.py::test_wait_counts_probe_time_and_preserves_concurrent_error",
    "tests/app_runtime/test_launcher_startup.py::test_restart_over_old_contract_reaches_new_instance_with_one_get_per_round",
    "tests/app_runtime/test_launcher_startup.py::test_wait_polls_through_publication_races_until_ready",
    "tests/app_runtime/test_launcher_startup.py::test_wait_stops_on_final_states_and_judges_spawned_child_by_exit_code",
    "tests/app_runtime/test_launcher_startup.py::test_first_launch_and_reopen_preserve_portable_paths_and_owner_files[False]",
    "tests/app_runtime/test_launcher_startup.py::test_first_launch_and_reopen_preserve_portable_paths_and_owner_files[True]",
    "tests/app_runtime/test_launcher_startup.py::test_first_launch_and_reopen_preserve_portable_paths_and_owner_files[publishing]",
    "tests/app_runtime/test_launcher_startup.py::test_static_probe_of_healthy_instance_without_owner_proof_stops_with_exit_9",
    "tests/app_runtime/test_launcher_startup.py::test_launcher_requires_portable_marker_before_creating_logs_or_spawning",
    "tests/app_runtime/test_launcher_startup.py::test_launcher_finds_outer_selection_root_for_split_package_only",
)


class PowerShellRuntimeError(RuntimeError):
    """APS_TEST_POWERSHELL 指向了缺失或不可执行的 PowerShell。"""

    def __init__(self, message: str, *, configured_powershell: str) -> None:
        super().__init__(message)
        self.configured_powershell = configured_powershell


def resolve_powershell_executable(
    env: Optional[Mapping[str, str]] = None,
    *,
    candidates: Sequence[str] = ("powershell", "pwsh"),
    allow_configured: bool = True,
) -> Optional[str]:
    """统一 PowerShell 可执行文件解析原语：支持显式 env['PATH'] 与 APS_TEST_POWERSHELL。

    若 ``allow_configured`` 为真且 ``APS_TEST_POWERSHELL`` 非空但无法解析为可执行文件，
    抛出 ``PowerShellRuntimeError``，不静默回退到默认 PATH。
    """
    mapping = os.environ if env is None else env
    path = "" if env is not None and "PATH" not in env else mapping.get("PATH")
    configured = mapping.get("APS_TEST_POWERSHELL") if allow_configured else None
    if configured:
        resolved = shutil.which(configured, path=path)
        if resolved:
            return os.path.realpath(resolved)
        if os.path.sep in configured or (os.path.altsep and os.path.altsep in configured):
            candidate = os.path.realpath(configured)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        raise PowerShellRuntimeError(
            f"APS_TEST_POWERSHELL is not executable: {configured}",
            configured_powershell=str(configured),
        )
    for name in candidates:
        resolved = shutil.which(name, path=path)
        if resolved:
            return os.path.realpath(resolved)
    return None


def powershell_runtime_available(env: Optional[Mapping[str, str]] = None) -> bool:
    """与 test_win7_portable_build_contracts / test_launcher_startup 一致的 PowerShell 运行时探测口径。"""
    return resolve_powershell_executable(env) is not None

ENTRY_MANUAL_FIELDS = ["status", "owner", "batch", "notes", "exit_condition"]
ENTRY_COMMON_FIELDS = ["id", "path", "symbol", "status", "owner", "batch", "exit_condition", "last_verified_at"]

LEDGER_IDENTITY_STRATEGY = (
    "silent_fallback.id 保留已有永久编号，新编号使用 path + symbol + except_ordinal；"
    "handler_signature / handler_context 保存完整原文用于当前内容比较；"
    "line_start/line_end 仅作证据坐标"
)

_SHANGHAI_TZ = timezone(timedelta(hours=8))
_LOG_METHODS = {"debug", "info", "warning", "error", "exception", "critical"}
_CLEANUP_KEYWORDS = {
    "cleanup",
    "clear",
    "close",
    "delete",
    "dispose",
    "kill",
    "purge",
    "release",
    "remove",
    "shutdown",
    "stop",
    "terminate",
    "unlink",
}
_OBSERVABLE_TARGET_KEYWORDS = {
    "degrad",
    "error",
    "logged",
    "missing_eps",
    "status",
    "telemetry",
    "warn",
    "warning",
    "ui_template_env_degraded",
}
# broad_io_boundary 判定名单：宽泛 except 的 try 体里，每个调用都按本模块导入解析到下面两类之一，
# 且至少有一个外部 I/O 调用，才归此类。外部 I/O = 标准库 I/O 调用 + 登记的项目 I/O 包装（完整限定名）；
# 纯取值转换 = 不触达外部、不进业务的内建调用与值方法。名单之外的调用一律不算，处理器保持原分类。
SILENT_FALLBACK_EXTERNAL_IO_CALLS = frozenset(
    {
        "print",
        "os.kill",
        "subprocess.run",
        "getpass.getuser",
        "urllib.request.urlopen",
        "core.infrastructure.safe_files.create_fixed_file_exclusive",
        "core.infrastructure.safe_files.read_fixed_text",
        "core.infrastructure.safe_files.remove_fixed_file",
        "core.infrastructure.safe_files.write_fixed_text",
    }
)
SILENT_FALLBACK_PURE_VALUE_CALLS = frozenset({"int", "isinstance", "len", "str"})
SILENT_FALLBACK_PURE_VALUE_METHODS = frozenset({"strip"})


class QualityGateError(RuntimeError):
    pass


@dataclass(frozen=True)
class SilentFallbackSample:
    path: str
    symbol: str
    except_ordinal: int
    fallback_kind: str


STARTUP_SAMPLE_EXPECTATIONS = [
    SilentFallbackSample(
        path="web/bootstrap/entrypoint.py",
        symbol="_acquire_runtime_lock_before_app",
        except_ordinal=1,
        fallback_kind="observable_degrade",
    ),
    SilentFallbackSample(
        path="web/bootstrap/launcher_shutdown.py",
        symbol="read_exit_backup_enabled",
        except_ordinal=1,
        fallback_kind="observable_degrade",
    ),
    SilentFallbackSample(
        path="web/bootstrap/factory.py",
        symbol="_shutdown",
        except_ordinal=1,
        fallback_kind="cleanup_best_effort",
    ),
    SilentFallbackSample(
        path="web/bootstrap/workbench_system_restore.py",
        symbol="execute",
        except_ordinal=1,
        fallback_kind="cleanup_best_effort",
    ),
]


def now_shanghai_iso() -> str:
    return datetime.now(_SHANGHAI_TZ).replace(microsecond=0).isoformat()


def repo_rel(repo_root: str, path: str) -> str:
    return os.path.relpath(path, repo_root).replace("\\", "/")


def repo_abs(repo_root: str, rel_path: str) -> str:
    return os.path.join(repo_root, str(rel_path).replace("/", os.sep))


def read_text_file(abs_path: str) -> str:
    with open(abs_path, encoding="utf-8", errors="strict", newline="") as f:
        return f.read()


def write_text_file(abs_path: str, content: str) -> None:
    parent = os.path.dirname(abs_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(abs_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)


def slugify(value: Any) -> str:
    text = str(value if value is not None else "").strip()
    text = text.replace("\\", "/")
    if text.endswith(".py"):
        text = text[:-3]
    text = text.replace(":", "-")
    text = text.replace("/", "-")
    text = re.sub(r"[^0-9A-Za-z_\-]+", "-", text)
    text = re.sub(r"-+", "-", text).strip("-").lower()
    return text or "item"


def collect_py_files(repo_root: str, *rel_dirs: str) -> List[str]:
    files = []
    for rel_dir in rel_dirs:
        base = repo_abs(repo_root, rel_dir)
        if not os.path.isdir(base):
            continue
        for dirpath, _, filenames in os.walk(base):
            for name in filenames:
                if not name.endswith(".py"):
                    continue
                if name != "__init__.py" and name.startswith("__"):
                    continue
                files.append(repo_rel(repo_root, os.path.join(dirpath, name)))
    return sorted(set(files))


def collect_globbed_files(repo_root: str, patterns: Sequence[str]) -> List[str]:
    files = []
    for pattern in patterns:
        for matched in glob.glob(repo_abs(repo_root, pattern), recursive=True):
            if os.path.isfile(matched):
                files.append(repo_rel(repo_root, matched))
    return sorted(set(files))


def collect_startup_scope_files(repo_root: str) -> List[str]:
    return collect_globbed_files(repo_root, STARTUP_SCOPE_PATTERNS)


_COMMAND_SPEC_METADATA_KEYS = (
    "check_id",
    "entry_type",
    "proof_kind",
    "reuse_policy",
    "runner_handler",
)
#: 规格生成的规范化命令身份的全部键（`normalize_quality_gate_command(spec.to_command_dict())`）。
QUALITY_GATE_COMMAND_KEYS = ("display", "args", "capture_output", "output_policy", "env_overlay", *_COMMAND_SPEC_METADATA_KEYS)


def normalize_quality_gate_command(command: Mapping[str, Any]) -> Dict[str, Any]:
    """One complete command identity for execution, receipts, resume and cache comparison."""
    normalized: Dict[str, Any] = {
        "display": str(command.get("display") or "").strip(),
        "args": [str(arg) for arg in list(command.get("args") or [])],
        "capture_output": bool(command.get("capture_output")),
        "output_policy": _command_output_policy(command),
        "env_overlay": _normalize_env_overlay(command.get("env_overlay")),
    }
    for key in _COMMAND_SPEC_METADATA_KEYS:
        if key not in command:
            continue
        value = command.get(key)
        normalized[key] = None if value is None else str(value).strip()
    return normalized


def _normalize_env_overlay(value: Any) -> Dict[str, str]:
    if not isinstance(value, dict):
        return {}
    normalized: Dict[str, str] = {}
    for key in sorted(value):
        key_text = str(key or "").strip()
        if not key_text:
            continue
        text = str(value.get(key) or "")
        if key_text in PRIVATE_ENVIRONMENT_KEYS:
            raise QualityGateError(f"Sensitive environment overlay key is not allowed: {key_text}")
        if key_text not in PUBLIC_ENVIRONMENT_KEYS:
            raise QualityGateError(f"Environment overlay keys require a public allowlist entry: {key_text}")
        normalized[key_text] = text
    return normalized


def sanitize_quality_gate_output(text: str) -> str:
    """Remove current-process credential values before logs or receipts are persisted."""
    output = str(text or "")
    values = {
        value
        for key in PRIVATE_ENVIRONMENT_KEYS
        for value in (private_environment_value(os.environ, key),)
        if value
    }
    for value in sorted(values, key=len, reverse=True):
        output = output.replace(value, "[REDACTED]")
    return output


def parse_pytest_collect_nodeids(output: str) -> List[str]:
    nodeids: List[str] = []
    seen = set()
    for raw_line in str(output or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("="):
            continue
        if not line.startswith("tests/") or line in seen:
            continue
        seen.add(line)
        nodeids.append(line)
    return nodeids


def _command_output_policy(command: Mapping[str, Any]) -> str:
    policy = str(command.get("output_policy") or "").strip().lower() or "exact"
    if policy not in {"exact", "normalized"}:
        raise ValueError(f"Unsupported quality gate output_policy: {policy!r}")
    return policy


def normalize_command_output_for_policy(text: str, *, policy: str) -> str:
    output = sanitize_quality_gate_output(text)
    if policy != "normalized":
        return output
    output = output.replace("\r\n", "\n").replace("\r", "\n")
    output = re.sub(r"in [0-9]+(?:\.[0-9]+)?s", "in <seconds>s", output)
    # Try a digit run only at its start; huge numeric pytest IDs otherwise cost O(n²).
    output = re.sub(r"(?<![0-9])[0-9]+(?:\.[0-9]+)? seconds", "<seconds> seconds", output)
    output = re.sub(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", "<iso-timestamp>", output)
    output = re.sub(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", "<log-timestamp>", output)
    output = re.sub(r"aps_quickref_check_[A-Za-z0-9_]+", "aps_quickref_check_<tmp>", output)
    output = re.sub(
        r"\n?WARNING: there is a new pyright version available \(v[^\n]+\)\.\n"
        r"Please install the new version or set PYRIGHT_PYTHON_FORCE_VERSION to `latest`\n*",
        "\n",
        output,
    )
    return "\n".join(line.rstrip() for line in output.splitlines()).strip() + ("\n" if output.strip() else "")


def iter_quality_gate_required_tests() -> List[str]:
    return _registry_required_tests()


def quality_gate_required_test_nodeid_matches(
    nodeid: str,
    required_tests: Sequence[str] = QUALITY_GATE_REQUIRED_TESTS,
) -> bool:
    return _registry_required_test_nodeid_matches(nodeid, required_tests)


def is_terminal_pytest_report(when: str, outcome: str) -> bool:
    return (
        (when == "call" and outcome in ("passed", "failed", "skipped"))
        or (when == "setup" and outcome in ("skipped", "failed"))
    )


def is_teardown_failure_report(when: str, outcome: str) -> bool:
    return when == "teardown" and outcome == "failed"


_XFAIL_SIGNAL_REPORT_KEYS = ("xfail_marker_present", "wasxfail_reason")


def is_xfail_signal_report(report: Mapping[str, Any]) -> bool:
    """收集器 report 行是否带任一 xfail 信号；report 必须已经准入或由收集器自产。"""
    return any(report[key] for key in _XFAIL_SIGNAL_REPORT_KEYS)


@dataclass(frozen=True)
class GateCheckSpec:
    check_id: str
    entry_type: str
    display: str
    args: Tuple[str, ...]
    capture_output: bool = False
    output_policy: str = "exact"
    env_overlay: Tuple[Tuple[str, str], ...] = ()
    input_file_scopes: Tuple[str, ...] = ()
    config_file_scopes: Tuple[str, ...] = ()
    tool_file_scopes: Tuple[str, ...] = ()
    dependency_file_scopes: Tuple[str, ...] = ()
    #: 只看路径是否存在、不读正文的输入：判定随这些路径的增删变化。指纹只记其中现存的路径清单，
    #: 日常门禁的规格范围触发规则与其余范围一样消费它。
    existence_file_scopes: Tuple[str, ...] = ()
    env_keys: Tuple[str, ...] = ()
    output_result_files: Tuple[str, ...] = ()
    proof_kind: Optional[str] = None
    reuse_policy: str = "success"
    runner_handler: str = "default"

    @property
    def reuse_allowed(self) -> bool:
        return self.reuse_policy != "none"

    def to_command_dict(self) -> Dict[str, Any]:
        command: Dict[str, Any] = {
            "check_id": self.check_id,
            "entry_type": self.entry_type,
            "display": self.display,
            "args": list(self.args),
            "capture_output": bool(self.capture_output),
            "output_policy": self.output_policy,
            "proof_kind": self.proof_kind,
            "reuse_policy": self.reuse_policy,
            "runner_handler": self.runner_handler,
        }
        if self.env_overlay:
            command["env_overlay"] = dict(self.env_overlay)
        return command


_COMMON_DEPENDENCY_SCOPES = (
    "requirements*.txt",
    "requirements-dev*.txt",
    "poetry.lock",
    "uv.lock",
    "Pipfile.lock",
)
#: 产品测试（tests/）导入的宿主工具源码：tools/ 根下模块与 tools/wufenchang_demo/ 子包，测试收集与全量 pytest
#: 的结果都随它变化；tools/host_tests/ 等其余子目录不被产品测试导入，不在其列。
_PRODUCT_TEST_TOOL_SCOPES = (ROOT_FILE_SCOPE_PREFIX + "tools/*.py", "tools/wufenchang_demo/**/*.py")


def _dedupe_tuple(items: Sequence[str]) -> Tuple[str, ...]:
    return tuple(dict.fromkeys(items))


def _load_pyright_config(repo_root: str, config_path: str) -> Dict[str, Any]:
    with open(repo_abs(repo_root, config_path), encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"Pyright config must be a JSON object: {config_path}")
    return payload


def _string_list(value: Any) -> List[str]:
    if not isinstance(value, list):
        return []
    return [str(item).replace("\\", "/").strip() for item in value if str(item).strip()]


def _pyright_path_scopes(path: str) -> List[str]:
    normalized = str(path or "").replace("\\", "/").strip().strip("/")
    if not normalized:
        return []
    if any(char in normalized for char in "*?["):
        return [normalized]
    if normalized in {".", "./"}:
        return []
    if normalized.endswith(".py"):
        return [normalized, normalized[:-3] + ".pyi"]
    if normalized.endswith(".pyi"):
        return [normalized]
    return [f"{normalized}/**/*.py", f"{normalized}/**/*.pyi", f"{normalized}/**/py.typed"]


def _pyright_extra_path_scopes(config: Mapping[str, Any]) -> List[str]:
    extras: List[str] = []
    extras.extend(_string_list(config.get("extraPaths")))
    for environment in list(config.get("executionEnvironments") or []):
        if isinstance(environment, dict):
            extras.extend(_string_list(environment.get("extraPaths")))
    scopes: List[str] = []
    for extra in extras:
        normalized = str(extra).replace("\\", "/").strip().strip("/")
        if not normalized or normalized in {".", "./"}:
            continue
        if normalized.startswith(".venv") or "/site-packages" in normalized:
            continue
        scopes.extend(_pyright_path_scopes(normalized))
    return scopes


def _pyright_gate_input_scopes(repo_root: str) -> Tuple[str, ...]:
    config = _load_pyright_config(repo_root, QUALITY_GATE_PYRIGHT_GATE_CONFIG)
    includes = _string_list(config.get("include"))
    if not includes:
        raise ValueError(f"Pyright config must declare non-empty include list: {QUALITY_GATE_PYRIGHT_GATE_CONFIG}")
    scopes: List[str] = []
    for include in includes:
        scopes.extend(_pyright_path_scopes(include))
    stub_path = str(config.get("stubPath") or "typings").replace("\\", "/").strip().strip("/")
    if stub_path:
        scopes.append(f"{stub_path}/**/*.pyi")
    scopes.append("py.typed")
    scopes.extend(_pyright_extra_path_scopes(config))
    return _dedupe_tuple(scopes)


def _registry_test_environment_keys() -> List[str]:
    return sorted(
        {
            key
            for group in iter_required_regression_groups()
            for key in group["env_keys"]
            if key not in RUNTIME_FINGERPRINT_KEYS
        }
    )


def _required_regression_scopes() -> Tuple[Tuple[str, ...], Tuple[str, ...], Tuple[str, ...], Tuple[str, ...], Tuple[str, ...]]:
    required_targets = iter_quality_gate_required_tests()
    common_scope_policy = iter_required_regression_common_scope_policy()
    group_rows = iter_required_regression_groups()
    input_scopes = list(required_targets)
    input_scopes.append(QUALITY_GATE_CURRENT_FULL_TEST_DEBT_REL.replace("\\", "/"))
    input_scopes.extend(common_scope_policy["input_file_scopes"])
    config_scopes = list(common_scope_policy["config_file_scopes"])
    tool_scopes = list(common_scope_policy["tool_file_scopes"])
    dependency_scopes = list(common_scope_policy["dependency_file_scopes"])
    env_keys = list(common_scope_policy["env_keys"])
    for group in group_rows:
        input_scopes.extend(group["input_file_scopes"])
        config_scopes.extend(group["config_file_scopes"])
        tool_scopes.extend(group["tool_file_scopes"])
        dependency_scopes.extend(group["dependency_file_scopes"])
        env_keys.extend(group["env_keys"])
    return (
        _dedupe_tuple(input_scopes),
        _dedupe_tuple(config_scopes),
        _dedupe_tuple(tool_scopes),
        _dedupe_tuple(dependency_scopes),
        _dedupe_tuple(env_keys),
    )


_SCANNER_ENV_KEYS = (
    "python_executable_realpath",
    "python_version",
    "platform",
    "PYTHONPATH",
    "PYTHONUTF8",
    "PYTHONIOENCODING",
)


def _ratchet_spec(
    check_id: str,
    module_args: Tuple[str, ...],
    *,
    inputs: Sequence[str],
    baselines: Tuple[str, ...],
    tool_files: Tuple[str, ...],
    dependencies: Tuple[str, ...] = (),
    existence: Tuple[str, ...] = (),
    env_keys: Tuple[str, ...] = _SCANNER_ENV_KEYS,
    reuse_policy: str = "success",
) -> GateCheckSpec:
    """全仓棘轮扫描器：新增/增加/失效即失败，基线是它唯一的配置；判定读取已安装库时登记依赖声明与环境键。"""
    args = ("python", "-m", *module_args, "--fail-on-new", "--quiet-when-clean")
    return GateCheckSpec(
        check_id=check_id,
        entry_type=check_id,
        display=" ".join(args),
        args=args,
        capture_output=True,
        output_policy="normalized",
        input_file_scopes=_dedupe_tuple(inputs),
        config_file_scopes=baselines,
        tool_file_scopes=("tools/boundary_baseline.py", "tools/long_gate_paths.py", "tools/path_roles.py", *tool_files),
        dependency_file_scopes=dependencies,
        existence_file_scopes=existence,
        env_keys=env_keys,
        reuse_policy=reuse_policy,
    )


def solver_go_gate_spec() -> GateCheckSpec:
    """solver_go 门禁：协议生成物核对、gatecheck（静态/链接/PE ABI/金丝雀/单点变异）与全部 Go 测试。

    完整门禁按它执行与复用；日常门禁按它声明的范围判断要不要跑。范围是决定结果的源码输入：Go 源码（含汇编与
    .syso 目标文件）与 go.mod/go.sum、Go 测试的 testdata（模糊测试语料）、与 Go 同出一张协议表的 Python 编解码器
    `core/infrastructure/wire_codec.py`，以及解析 Go 工具链的唯一入口 `core/infrastructure/kernel_session.py`；环境指纹
    带上选定工具链的 `APS_GO_WIN7_BIN`，换工具链即重跑。
    """
    return GateCheckSpec(
        check_id=ENTRY_SOLVER_GO_GATE,
        entry_type=ENTRY_SOLVER_GO_GATE,
        display="python tools/run_solver_go_gate.py",
        args=("python", "tools/run_solver_go_gate.py"),
        capture_output=True,
        output_policy="normalized",
        input_file_scopes=(
            "solver_go/**/*.go",
            "solver_go/**/*.s",
            "solver_go/**/*.syso",
            "solver_go/go.mod",
            "solver_go/go.sum",
            "solver_go/**/testdata/**",
            "core/infrastructure/wire_codec.py",
        ),
        tool_file_scopes=("tools/run_solver_go_gate.py", "core/infrastructure/kernel_session.py"),
        env_keys=(*_SCANNER_ENV_KEYS, "APS_GO_WIN7_BIN"),
        reuse_policy="success",
    )


def debt_ledger_sync_spec() -> GateCheckSpec:
    """治理台账同步检查：台账结构、引用完整性，以及与当前扫描逐条对账。

    完整门禁按它执行与复用；日常门禁按它声明的范围判断要不要跑。
    """
    return GateCheckSpec(
        check_id=ENTRY_DEBT_LEDGER_SYNC,
        entry_type=ENTRY_DEBT_LEDGER_SYNC,
        display="python scripts/sync_debt_ledger.py check",
        args=("python", "scripts/sync_debt_ledger.py", "check"),
        capture_output=False,
        output_policy="normalized",
        # check 只读台账与台账条目、启动链指向的 Python 源码（tools/quality_gate_operations.py
        # 的 validate_ledger_against_current_scan）。
        input_file_scopes=(
            LEDGER_REL,
            "app.py",
            "core/**/*.py",
            "data/**/*.py",
            "web/**/*.py",
            "desktop/**/*.py",
            "scripts/**/*.py",
            "tools/**/*.py",
            "tests/**/*.py",
        ),
        config_file_scopes=(
            "pyproject.toml",
            "setup.cfg",
            "pytest.ini",
            "tox.ini",
            ".pre-commit-config.yaml",
            ".gitignore",
            ".github/workflows/quality.yml",
            QUALITY_GATE_PYRIGHT_GATE_CONFIG,
            QUALITY_GATE_PYRIGHT_TOOLS_CONFIG,
            "pyrightconfig.json",
        ),
        tool_file_scopes=(
            "scripts/sync_debt_ledger.py",
            "tools/quality_gate_ledger.py",
            "tools/quality_gate_operations.py",
            "tools/quality_gate_scan.py",
            "tools/quality_gate_scan_primitives.py",
            "tools/quality_gate_entries.py",
            "tools/quality_gate_shared.py",
            "tools/architecture_scan_cache.py",
            "tools/test_registry.py",
            "tools/long_gate_manifest.py",
            "tools/long_gate_fingerprint.py",
            "tools/long_gate_cache.py",
            "tools/long_gate_schema.py",
            "tools/long_gate_paths.py",
            "tools/long_gate_records.py",
            "tools/long_gate_summary.py",
            "scripts/run_quality_gate.py",
        ),
        dependency_file_scopes=_COMMON_DEPENDENCY_SCOPES,
        env_keys=(
            "python_executable_realpath",
            "python_version",
            "platform",
            "architecture_scan_cache_metadata",
            "git_executable_realpath",
            "git_version",
            "VIRTUAL_ENV",
            "PYTHONHOME",
            "PYTHONPATH",
            "PYTHONDONTWRITEBYTECODE",
            "PYTHONUTF8",
            "PYTHONIOENCODING",
            "LANG",
            "CI",
        ),
        output_result_files=(QUALITY_GATE_DEBT_LEDGER_SYNC_REL.replace("\\", "/"),),
        proof_kind="debt_ledger_sync",
        reuse_policy="success",
    )


def _boundary_ratchet_specs() -> List[GateCheckSpec]:
    over_defense_text_scopes = (
        *(
            f"{root}/**/*{suffix}"
            for root in scan_over_defense.XLANG_ROOTS
            for suffix in scan_over_defense.XLANG_SUFFIXES
        ),
        *(f"{scan_over_defense.FRONTEND_ROOT}/**/*{suffix}" for suffix in scan_over_defense.FRONTEND_SUFFIXES),
        *(f"{ROOT_FILE_SCOPE_PREFIX}*{suffix}" for suffix in scan_over_defense.ROOT_XLANG_SUFFIXES),
    )
    role_python_scopes = python_file_scopes(role_roots(ROLES))
    return [
        _ratchet_spec(
            ENTRY_SQL_BOUNDARY,
            ("tools.scan_sql_boundary", "--rule", "all"),
            inputs=python_file_scopes(scan_sql_boundary.SQL_BOUNDARY_ROOTS + scan_sql_boundary.DATA_POLICY_ROOTS),
            baselines=(
                ".codestable/checkup/sql_boundary_baseline.json",
                ".codestable/checkup/data_policy_baseline.json",
            ),
            tool_files=("tools/scan_sql_boundary.py",),
        ),
        _ratchet_spec(
            ENTRY_PRIVATE_IMPORTS,
            ("tools.scan_private_imports",),
            inputs=python_file_scopes(scan_private_imports.SCAN_ROOTS),
            baselines=(".codestable/checkup/private_import_baseline.json",),
            tool_files=("tools/scan_private_imports.py",),
        ),
        # 判定还取决于源码里写到的路径是否存在：存在性范围取自扫描器自身的顶层目录 × 扩展名。
        # 完整门禁不复用它的成功结果，每次重跑。
        _ratchet_spec(
            ENTRY_DEAD_PATH_LITERALS,
            ("tools.scan_dead_path_literals",),
            inputs=python_file_scopes(scan_dead_path_literals.SCAN_ROOTS),
            baselines=(".codestable/checkup/dead_path_literal_baseline.json",),
            tool_files=("tools/scan_dead_path_literals.py", "tools/git_hook_blocked_paths.py"),
            existence=scan_dead_path_literals.EXISTENCE_FILE_SCOPES,
            reuse_policy="none",
        ),
        _ratchet_spec(
            ENTRY_OVER_DEFENSE,
            ("tools.scan_over_defense",),
            inputs=(*role_python_scopes, *over_defense_text_scopes),
            baselines=(".codestable/checkup/over_defense_baseline.json",),
            tool_files=(
                "tools/scan_over_defense.py",
                "tools/over_defense_comments.py",
                "tools/over_defense_findings.py",
                "tools/over_defense_tests.py",
            ),
        ),
        _ratchet_spec(
            ENTRY_DEAD_CODE_ISLANDS,
            ("tools.scan_dead_code_islands", "--mode", "quick"),
            inputs=role_python_scopes,
            baselines=(".codestable/checkup/dead_code_islands_baseline.json",),
            tool_files=(
                "tools/scan_dead_code_islands.py",
                "tools/dead_code_usage/*.py",
                ".codestable/checkup/scripts/callgraph_call_sites.py",
                ".codestable/checkup/scripts/callgraph_dataflow.py",
                ".codestable/checkup/scripts/callgraph_extract.py",
                ".codestable/checkup/scripts/callgraph_function_index.py",
                ".codestable/checkup/scripts/callgraph_type_resolver.py",
            ),
            # 外部基类的继承链与 pytest 钩子名从已安装的库读取（dead_code_usage.protocols），结果随依赖版本变化；
            # 与 pytest 类步骤同一口径：绑定依赖声明，已安装 pytest 的版本另由 pytest_version 记录。
            dependencies=_COMMON_DEPENDENCY_SCOPES,
            env_keys=(*_SCANNER_ENV_KEYS, "pytest_version"),
        ),
    ]


def build_quality_gate_check_specs(
    repo_root: str,
    *,
    allow_dirty_worktree: bool = False,
) -> List[GateCheckSpec]:
    req_input, req_config, req_tool, req_dep, req_env = _required_regression_scopes()
    full_debt_result_rel = QUALITY_GATE_CURRENT_FULL_TEST_DEBT_REL.replace("\\", "/")
    req_input_for_full_debt = tuple(item for item in req_input if item != full_debt_result_rel)
    browser_overlay = tuple(sorted(REQUIRED_BROWSER_ENV_OVERLAY.items()))
    full_debt_args: Tuple[str, ...] = (
        ("python", "tools/check_full_test_debt.py", "--allow-dirty-worktree-proof", "--sharded", "--shard-count", "3")
        if allow_dirty_worktree
        else ("python", "tools/check_full_test_debt.py", "--sharded", "--shard-count", "3")
    )
    full_debt_display = (
        "python tools/check_full_test_debt.py --sharded --shard-count 3 --allow-dirty-worktree-proof"
        if allow_dirty_worktree
        else "python tools/check_full_test_debt.py --sharded --shard-count 3"
    )
    import_cycle_tools = (
        "tools/import_cycle_analysis.py",
        "tools/import_cycle_baseline.py",
        "tools/import_cycle_graph.py",
        "tools/scan_import_cycles.py",
        "tools/long_gate_paths.py",
        "tools/path_roles.py",
    )
    pyright_env = (
        "python_executable_realpath",
        "python_version",
        "pyright_version",
        "platform",
        "PYTHONPATH",
        "PYTHONUTF8",
        "PYTHONIOENCODING",
    )
    tracked_roadmap_scopes = (
        ".codestable/roadmap/aps-architecture-consolidation/*.md",
        ".codestable/roadmap/aps-architecture-consolidation/*.yaml",
        ".codestable/roadmap/foundation-boundary-governance/*.md",
        ".codestable/roadmap/foundation-boundary-governance/*.yaml",
    )
    return [
        GateCheckSpec(
            check_id="ruff_version_probe",
            entry_type=ENTRY_VERSION_OR_ENV_PROBE,
            display="python -m ruff --version",
            args=("python", "-m", "ruff", "--version"),
            capture_output=True,
            output_policy="exact",
            reuse_policy="none",
            runner_handler="ruff_version",
        ),
        GateCheckSpec(
            check_id="pyright_version_probe",
            entry_type=ENTRY_VERSION_OR_ENV_PROBE,
            display="python -m pyright --version",
            args=("python", "-m", "pyright", "--version"),
            capture_output=True,
            output_policy="normalized",
            reuse_policy="none",
            runner_handler="pyright_version",
        ),
        GateCheckSpec(
            check_id="radon_import_probe",
            entry_type=ENTRY_VERSION_OR_ENV_PROBE,
            display='python -c "import radon"',
            args=("python", "-c", "import radon"),
            capture_output=False,
            output_policy="normalized",
            reuse_policy="none",
            runner_handler="default",
        ),
        GateCheckSpec(
            check_id=ENTRY_RUFF_CHECK_FULL,
            entry_type=ENTRY_RUFF_CHECK_FULL,
            display="python -m ruff check",
            args=("python", "-m", "ruff", "check"),
            capture_output=False,
            output_policy="normalized",
            input_file_scopes=(
                "*.py",
                ".codestable/tools/**/*.py",
                "core/**/*.py",
                "data/**/*.py",
                "desktop/**/*.py",
                "scripts/**/*.py",
                "tests/**/*.py",
                "tools/**/*.py",
                "web/**/*.py",
            ),
            config_file_scopes=(
                "pyproject.toml",
                "ruff.toml",
                ".ruff.toml",
                "setup.cfg",
                ".pre-commit-config.yaml",
                ".gitignore",
            ),
            dependency_file_scopes=_COMMON_DEPENDENCY_SCOPES,
            env_keys=(
                "python_executable_realpath",
                "python_version",
                "ruff_version",
                "platform",
                "PYTHONPATH",
                "PYTHONUTF8",
                "PYTHONIOENCODING",
            ),
            output_result_files=(QUALITY_GATE_RUFF_CHECK_FULL_REL.replace("\\", "/"),),
            proof_kind="static_check",
            reuse_policy="success",
            runner_handler="default",
        ),
        GateCheckSpec(
            check_id=ENTRY_IMPORT_CYCLES_PRODUCTION,
            entry_type=ENTRY_IMPORT_CYCLES_PRODUCTION,
            display=IMPORT_CYCLE_PRODUCTION_DISPLAY,
            args=("python", *IMPORT_CYCLE_PRODUCTION_ARGS),
            capture_output=True,
            output_policy="normalized",
            input_file_scopes=role_python_file_scopes(repo_root, scan_import_cycles.PRODUCTION_SCOPE_ROLES),
            config_file_scopes=(".codestable/checkup/import_cycles_production_baseline.json",),
            tool_file_scopes=import_cycle_tools,
            env_keys=_SCANNER_ENV_KEYS,
            reuse_policy="success",
            runner_handler="import_cycle_production",
        ),
        GateCheckSpec(
            check_id=ENTRY_IMPORT_CYCLES_WITH_TESTS,
            entry_type=ENTRY_IMPORT_CYCLES_WITH_TESTS,
            display=IMPORT_CYCLE_WITH_TESTS_DISPLAY,
            args=("python", *IMPORT_CYCLE_WITH_TESTS_ARGS),
            capture_output=True,
            output_policy="normalized",
            input_file_scopes=role_python_file_scopes(repo_root, scan_import_cycles.WITH_TESTS_SCOPE_ROLES),
            config_file_scopes=(".codestable/checkup/import_cycles_with_tests_baseline.json",),
            tool_file_scopes=import_cycle_tools,
            env_keys=_SCANNER_ENV_KEYS,
            reuse_policy="success",
            runner_handler="import_cycle_with_tests",
        ),
        *_boundary_ratchet_specs(),
        solver_go_gate_spec(),
        GateCheckSpec(
            check_id=ENTRY_PYTEST_COLLECT_ALL,
            entry_type=ENTRY_PYTEST_COLLECT_ALL,
            display="python -m pytest --collect-only -q tests",
            args=("python", "-m", "pytest", "--collect-only", "-q", "tests"),
            capture_output=True,
            output_policy="normalized",
            input_file_scopes=_dedupe_tuple(
                (
                    "tests/**/*.py",
                    "tests/**/conftest.py",
                    "core/**/*.py",
                    "web/**/*.py",
                    "data/**/*.py",
                    "scripts/**/*.py",
                    ROOT_FILE_SCOPE_PREFIX + "*.py",
                    *_PRODUCT_TEST_TOOL_SCOPES,
                    "schema.sql",
                )
            ),
            config_file_scopes=(
                "pytest.ini",
                "pyproject.toml",
                "setup.cfg",
                "tox.ini",
                "tools/quality_gate_shared.py",
                "tools/test_registry.py",
                "scripts/run_quality_gate.py",
            ),
            dependency_file_scopes=_COMMON_DEPENDENCY_SCOPES,
            env_keys=_dedupe_tuple(
                (
                    "python_executable_realpath",
                    "python_version",
                    "pytest_version",
                    "pytest_plugin_distribution_versions",
                    "platform",
                    "PYTHONPATH",
                    "PYTHONUTF8",
                    "PYTHONIOENCODING",
                    "PYTEST_ADDOPTS",
                    "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
                    "PYTEST_PLUGINS",
                    *_registry_test_environment_keys(),
                )
            ),
            output_result_files=(QUALITY_GATE_COLLECT_NODEIDS_REL,),
            proof_kind="collect_nodeids",
            reuse_policy="success",
            runner_handler="pytest_collect_all",
        ),
        GateCheckSpec(
            check_id=ENTRY_ROADMAP_YAML_VALIDATION,
            entry_type=ENTRY_ROADMAP_YAML_VALIDATION,
            display="python .codestable/tools/validate-yaml.py --file .codestable/roadmap/aps-architecture-consolidation/aps-architecture-consolidation-items.yaml --yaml-only --require roadmap --require created --require items",
            args=(
                "python",
                ".codestable/tools/validate-yaml.py",
                "--file",
                ".codestable/roadmap/aps-architecture-consolidation/aps-architecture-consolidation-items.yaml",
                "--yaml-only",
                "--require",
                "roadmap",
                "--require",
                "created",
                "--require",
                "items",
            ),
            capture_output=True,
            output_policy="normalized",
            reuse_policy="none",
            runner_handler="default",
        ),
        GateCheckSpec(
            check_id=ENTRY_PY38_SYNTAX_CHECK,
            entry_type=ENTRY_PY38_SYNTAX_CHECK,
            display="python tools/scan_py38plus_syntax.py --fail-on-hit",
            args=("python", "tools/scan_py38plus_syntax.py", "--fail-on-hit"),
            capture_output=True,
            output_policy="normalized",
            reuse_policy="none",
            runner_handler="default",
        ),
        GateCheckSpec(
            check_id=ENTRY_QUICKREF_VS_ROUTES,
            entry_type=ENTRY_QUICKREF_VS_ROUTES,
            display="python tests/gate_meta/check_quickref_vs_routes.py",
            args=("python", "tests/gate_meta/check_quickref_vs_routes.py"),
            capture_output=False,
            output_policy="normalized",
            input_file_scopes=(
                "开发文档/系统速查表.md",
                "app.py",
                "schema.sql",
                "core/**/*.py",
                "data/**/*.py",
                "web/**/*.py",
                "templates/**/*.html",
                "static/**/*",
            ),
            config_file_scopes=(
                "pytest.ini",
                "pyproject.toml",
                "setup.cfg",
                "tox.ini",
                ".pre-commit-config.yaml",
                ".gitignore",
                "tools/quality_gate_shared.py",
                "tools/long_gate_manifest.py",
                "tools/long_gate_fingerprint.py",
                "tools/long_gate_cache.py",
                "tools/long_gate_records.py",
                "tools/long_gate_schema.py",
                "scripts/run_quality_gate.py",
            ),
            tool_file_scopes=("tests/gate_meta/check_quickref_vs_routes.py",),
            dependency_file_scopes=_COMMON_DEPENDENCY_SCOPES,
            env_keys=(
                "python_executable_realpath",
                "python_version",
                "platform",
                "APS_ENV",
                "APS_DB_PATH",
                "APS_LOG_DIR",
                "APS_BACKUP_DIR",
                "APS_EXCEL_TEMPLATE_DIR",
                "PYTHONPATH",
                "PYTHONDONTWRITEBYTECODE",
                "PYTHONUTF8",
                "PYTHONIOENCODING",
            ),
            output_result_files=(QUALITY_GATE_QUICKREF_VS_ROUTES_REL.replace("\\", "/"),),
            reuse_policy="success",
            runner_handler="default",
        ),
        GateCheckSpec(
            check_id=ENTRY_PYRIGHT_GATE_FULL,
            entry_type=ENTRY_PYRIGHT_GATE_FULL,
            display=f"python -m pyright -p {QUALITY_GATE_PYRIGHT_GATE_CONFIG}",
            args=("python", "-m", "pyright", "-p", QUALITY_GATE_PYRIGHT_GATE_CONFIG),
            capture_output=False,
            output_policy="normalized",
            input_file_scopes=_pyright_gate_input_scopes(repo_root),
            config_file_scopes=(
                QUALITY_GATE_PYRIGHT_GATE_CONFIG,
                "pyrightconfig.json",
                "pyproject.toml",
                "setup.cfg",
            ),
            dependency_file_scopes=_COMMON_DEPENDENCY_SCOPES,
            env_keys=pyright_env,
            output_result_files=(QUALITY_GATE_PYRIGHT_GATE_FULL_REL.replace("\\", "/"),),
            proof_kind="static_check",
            reuse_policy="success",
            runner_handler="default",
        ),
        GateCheckSpec(
            check_id=ENTRY_PYRIGHT_TOOLS_FULL,
            entry_type=ENTRY_PYRIGHT_TOOLS_FULL,
            display=f"python -m pyright -p {QUALITY_GATE_PYRIGHT_TOOLS_CONFIG}",
            args=("python", "-m", "pyright", "-p", QUALITY_GATE_PYRIGHT_TOOLS_CONFIG),
            capture_output=False,
            output_policy="normalized",
            # pyright 的结论还取决于它顺着导入读进来的文件：包初始化、tests/conftest.py 用的测试支撑，以及
            # conftest 与启动器脚本经 web.bootstrap 牵进来的整棵生产代码；少列一个，缓存就可能复用过期的成功。
            input_file_scopes=_dedupe_tuple(
                (
                    *QUALITY_GATE_TOOL_PATHS,
                    "tools/__init__.py",
                    "scripts/__init__.py",
                    "tests/_support/**/*.py",
                    *python_file_scopes(role_roots((PRODUCTION,))),
                    "typings/**/*.pyi",
                    "py.typed",
                )
            ),
            config_file_scopes=(
                QUALITY_GATE_PYRIGHT_TOOLS_CONFIG,
                QUALITY_GATE_PYRIGHT_GATE_CONFIG,
                "pyrightconfig.json",
                "pyproject.toml",
                "setup.cfg",
            ),
            tool_file_scopes=_dedupe_tuple(QUALITY_GATE_TOOL_PATHS),
            dependency_file_scopes=_COMMON_DEPENDENCY_SCOPES,
            env_keys=pyright_env,
            output_result_files=(QUALITY_GATE_PYRIGHT_TOOLS_FULL_REL.replace("\\", "/"),),
            proof_kind="static_check",
            reuse_policy="success",
            runner_handler="pyright_tools",
        ),
        debt_ledger_sync_spec(),
        GateCheckSpec(
            check_id=ENTRY_FULL_TEST_DEBT,
            entry_type=ENTRY_FULL_TEST_DEBT,
            display=full_debt_display,
            args=full_debt_args,
            capture_output=True,
            output_policy="exact",
            env_overlay=browser_overlay,
            input_file_scopes=_dedupe_tuple(
                (
                    *req_input_for_full_debt,
                    "tests/**/*.py",
                    "tests/**/*.cjs",
                    "tests/**/fixtures/*.json",
                    "tests/**/conftest.py",
                    "core/**/*.py",
                    "web/**/*.py",
                    "data/**/*.py",
                    "scripts/**/*.py",
                    "scripts/workbench/*.cjs",
                    "desktop/**/*.py",
                    ROOT_FILE_SCOPE_PREFIX + "*.py",
                    *_PRODUCT_TEST_TOOL_SCOPES,
                    "schema.sql",
                    "assets/**/*",
                    "build_win7*.bat",
                    "templates/**/*.html",
                    "static/**/*",
                    "frontend/workbench/app/**/*.js",
                    "frontend/workbench/app/**/*.jsx",
                    "tests/portable_sample/*.ps1",
                    "packaging/win7/**/*",
                    "packaging/win7/*.ps1",
                    "packaging/win7/*.cmd",
                    ".codex/hooks/**/*.py",
                    ".codex/hooks.json",
                    ".codestable/architecture/**/*.md",
                    ".codestable/requirements/**/*.md",
                    *tracked_roadmap_scopes,
                    "evidence/README.md",
                    "evidence/current/README.md",
                    ".github/workflows/*.yml",
                    ".gitignore",
                    ".limcode/skills/**/*.md",
                    ".limcode/skills/**/*.py",
                    ".limcode/skills/**/*.ps1",
                    "开发文档/**/*.md",
                )
            ),
            config_file_scopes=(
                "pytest.ini",
                "pyproject.toml",
                "setup.cfg",
                "tox.ini",
                "tools/check_full_test_debt.py",
                "tools/collect_full_test_debt.py",
                "tools/full_test_debt_shards.py",
                "tools/full_test_debt_proof.py",
                "tools/quality_gate_shared.py",
                *CODESTABLE_TOOL_FILES,
                "scripts/run_quality_gate.py",
            ),
            tool_file_scopes=_ESBUILD_GATE_SCOPES,
            dependency_file_scopes=(
                *_COMMON_DEPENDENCY_SCOPES,
                *_ESBUILD_GATE_SCOPES,
            ),
            env_keys=_dedupe_tuple(
                (
                    "python_executable_realpath",
                    "python_version",
                    "pytest_version",
                    "pytest_plugin_distribution_versions",
                    "platform",
                    "git_executable_realpath",
                    "git_version",
                    "node_executable_realpath",
                    "node_version",
                    "powershell_executable_realpath",
                    "powershell_version",
                    "CI",
                    "NODE_OPTIONS",
                    "PYTHONPATH",
                    "PYTHONUTF8",
                    "PYTHONIOENCODING",
                    "PYTEST_ADDOPTS",
                    "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
                    "PYTEST_PLUGINS",
                    *_registry_test_environment_keys(),
                )
            ),
            output_result_files=(
                QUALITY_GATE_CURRENT_FULL_TEST_DEBT_REL.replace("\\", "/"),
                QUALITY_GATE_FULL_TEST_DEBT_SUMMARY_REL.replace("\\", "/"),
            ),
            proof_kind="full_test_debt",
            reuse_policy="success_or_failure",
        ),
        GateCheckSpec(
            check_id=ENTRY_REQUIRED_REGRESSIONS,
            entry_type=ENTRY_REQUIRED_REGRESSIONS,
            display="python tools/verify_required_regressions_from_full_test_debt.py",
            args=("python", "tools/verify_required_regressions_from_full_test_debt.py"),
            capture_output=True,
            output_policy="normalized",
            env_overlay=browser_overlay,
            input_file_scopes=req_input,
            config_file_scopes=req_config,
            tool_file_scopes=req_tool,
            dependency_file_scopes=req_dep,
            env_keys=req_env,
            output_result_files=(QUALITY_GATE_REQUIRED_REGRESSIONS_REL.replace("\\", "/"),),
            proof_kind="required_regressions",
            reuse_policy="success",
        ),
    ]


def build_quality_gate_receipt_rel_path(index: int, display: str) -> str:
    slug = slugify(display) or f"command-{int(index)}"
    short_slug = slug[:48].rstrip("-") or f"command-{int(index)}"
    return os.path.join(QUALITY_GATE_RECEIPTS_DIR_REL, f"{int(index):02d}_{short_slug}.json").replace("\\", "/")


def build_quality_gate_collection_proof(default_collect_nodeids: List[str]) -> Dict[str, Any]:
    """manifest collection proof 的唯一构造，只在 collect 步骤通过后调用一次；collect 尚未通过时 manifest 里记 None。

    nodeid 来自 `parse_pytest_collect_nodeids`（已去空、去重），这里不再清洗。required 文件清单由 manifest 顶层
    `required_tests` 记录；调用方已拒绝任何没被默认收集覆盖的 required 文件，这里不再逐个复述。
    """
    return {
        "collected_count": len(default_collect_nodeids),
        "default_collect_nodeids": default_collect_nodeids,
    }


def build_quality_gate_source_proof(repo_root: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for rel_path in QUALITY_GATE_SOURCE_FILES:
        abs_path = repo_abs(repo_root, rel_path)
        exists = os.path.isfile(abs_path)
        try:
            content_base64 = read_file_content(abs_path) if exists else ""
        except SensitiveSourceError as exc:
            raise QualityGateError(f"门禁来源文件包含敏感内容（{rel_path}）：{exc}") from exc
        rows.append({"path": rel_path.replace("\\", "/"), "exists": exists, "content_base64": content_base64})
    rows.sort(key=lambda item: item["path"])
    return rows


def collect_quality_rule_files(repo_root: str) -> List[str]:
    return sorted(set(collect_py_files(repo_root, *CORE_DIRS) + collect_startup_scope_files(repo_root)))


def is_startup_scope_path(path: str) -> bool:
    rel_path = str(path).replace("\\", "/")
    return rel_path.startswith("web/bootstrap/")


def ensure_single_marker(text: str, marker: str, label: str) -> None:
    count = text.count(marker)
    if count != 1:
        raise QualityGateError(f"{label} 标记 {marker} 出现次数非法：{count}")


def extract_marked_block(text: str, begin_marker: str, end_marker: str, label: str) -> str:
    ensure_single_marker(text, begin_marker, label)
    ensure_single_marker(text, end_marker, label)
    start = text.index(begin_marker) + len(begin_marker)
    end = text.index(end_marker)
    if end < start:
        raise QualityGateError(f"{label} 标记顺序非法")
    return text[start:end].strip()


def extract_json_code_block(text: str, begin_marker: str, end_marker: str, label: str) -> Dict[str, Any]:
    block = extract_marked_block(text, begin_marker, end_marker, label)
    match = re.search(r"```json\s*(.*?)\s*```", block, re.S)
    if not match:
        raise QualityGateError(f"{label} 缺少唯一 json 结构块")
    json_text = match.group(1).strip()
    try:
        payload = json.loads(json_text)
    except json.JSONDecodeError as exc:
        raise QualityGateError(f"{label} json 解析失败：{exc}") from exc
    if not isinstance(payload, dict):
        raise QualityGateError(f"{label} json 顶层必须是对象")
    return payload


def render_marked_json_block(begin_marker: str, end_marker: str, payload: Dict[str, Any]) -> str:
    json_text = json.dumps(payload, ensure_ascii=False, indent=2)
    return f"{begin_marker}\n```json\n{json_text}\n```\n{end_marker}"
