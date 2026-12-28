"""Shared constants, ledger primitives, and gate check specifications."""

from __future__ import annotations

import glob
import importlib.util
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Sequence, Tuple

from scripts.workbench.node_runtime import anchor_node_env
from tools import (
    scan_dead_path_literals,
    scan_import_cycles,
    scan_over_defense,
    scan_private_imports,
    scan_read_cache_boundary,
    scan_sql_boundary,
)
from tools.long_gate_paths import LEDGER_REL
from tools.path_roles import (
    PRODUCTION,
    ROLES,
    ROOT_FILE_SCOPE_PREFIX,
    iter_role_files,
    python_file_scopes,
    role_python_file_scopes,
    role_roots,
)

QUALITY_GATE_LEGACY_ROOT_REL = os.path.join("evidence", "QualityGate")
QUALITY_GATE_ROOT_REL = os.path.join(QUALITY_GATE_LEGACY_ROOT_REL, "v4")
QUALITY_GATE_SUMMARY_REL = os.path.join(QUALITY_GATE_ROOT_REL, "quality_gate_summary.json")
QUALITY_GATE_FULL_TEST_DEBT_SUMMARY_REL = os.path.join(
    QUALITY_GATE_ROOT_REL,
    "full_test_debt_summary.json",
)

ENTRY_RUFF_CHECK_FULL = "ruff_check_full"
ENTRY_PY38_SYNTAX_CHECK = "py38_syntax_check"
ENTRY_PYRIGHT_GATE_FULL = "pyright_gate_full"
ENTRY_PYRIGHT_TOOLS_FULL = "pyright_tools_full"
ENTRY_DEBT_LEDGER_SYNC = "debt_ledger_sync"
ENTRY_IMPORT_CYCLES_ALL_SCOPES = "import_cycles_all_scopes"
ENTRY_SQL_BOUNDARY = "sql_boundary"
ENTRY_PRIVATE_IMPORTS = "private_imports"
ENTRY_DEAD_PATH_LITERALS = "dead_path_literals"
ENTRY_OVER_DEFENSE = "over_defense"
ENTRY_DEAD_CODE_ISLANDS = "dead_code_islands"
ENTRY_READ_CACHE_BOUNDARY = "read_cache_boundary"
ENTRY_UI_COPY = "ui_copy"
ENTRY_CSS_DISCIPLINE = "css_discipline"
ENTRY_TABLE_DOCS_SYNC = "table_docs_sync"
ENTRY_WORKBENCH_TERMS_SYNC = "workbench_terms_sync"
ENTRY_SOLVER_GO_GATE = "solver_go_gate"
ENTRY_FULL_TEST_DEBT = "full_test_debt"

# 日常快档并发运行的边界棘轮。死代码和循环依赖在全量门禁执行。
DAILY_FAST_RATCHET_CHECK_IDS: Tuple[str, ...] = (
    ENTRY_SQL_BOUNDARY,
    ENTRY_PRIVATE_IMPORTS,
    ENTRY_DEAD_PATH_LITERALS,
    ENTRY_OVER_DEFENSE,
    ENTRY_READ_CACHE_BOUNDARY,
    ENTRY_UI_COPY,
    ENTRY_CSS_DISCIPLINE,
    ENTRY_TABLE_DOCS_SYNC,
    ENTRY_WORKBENCH_TERMS_SYNC,
)
# 全量发版档的全部边界棘轮（含 dead_code_islands）。
BOUNDARY_RATCHET_CHECK_IDS: Tuple[str, ...] = (
    *DAILY_FAST_RATCHET_CHECK_IDS,
    ENTRY_DEAD_CODE_ISLANDS,
)

FORMAL_FULL_TEST_PYTEST_ARGS = [
    "tests",
    "tools/host_tests",
    "-q",
    "--tb=short",
    "-ra",
    "--color=no",
    "-p",
    "no:cacheprovider",
]
PYTEST_XDIST_ARGS: Tuple[str, ...] = ("-p", "xdist", "-n", "auto", "--dist", "loadscope")
_GIT_REPOSITORY_LOCAL_ENV_KEYS: Tuple[str, ...] = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CONFIG",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_OBJECT_DIRECTORY",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_GRAFT_FILE",
    "GIT_INDEX_FILE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_REPLACE_REF_BASE",
    "GIT_PREFIX",
    "GIT_SHALLOW_FILE",
    "GIT_COMMON_DIR",
)
QUALITY_GATE_PYRIGHT_GATE_CONFIG = "pyrightconfig.gate.json"
QUALITY_GATE_PYRIGHT_TOOLS_CONFIG = "pyrightconfig.tools.json"

LEDGER_BEGIN = "<!-- APS-DEBT-LEDGER:BEGIN -->"
LEDGER_END = "<!-- APS-DEBT-LEDGER:END -->"
LEDGER_SCHEMA_VERSION = 3
FILE_SIZE_LIMIT = 500
COMPLEXITY_THRESHOLD = 15

STARTUP_SCOPE_PATTERNS = ["web/bootstrap/**/*.py"]

FALLBACK_KIND_VALUES = {
    "silent_swallow",
    "silent_default_fallback",
    "observable_degrade",
    "cleanup_best_effort",
    "broad_io_boundary",
}
ENTRY_STATUS_VALUES = {"open", "in_progress", "blocked", "fixed"}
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


_PASSED_SUMMARY_RE = re.compile(r"\b(\d+)\s+passed\b[^\n]*\bin\s+\d+(?:\.\d+)?s\b", re.IGNORECASE)


def xdist_available() -> bool:
    return importlib.util.find_spec("xdist") is not None


def build_gate_env(*, strip_git_local_env: bool = False) -> Dict[str, str]:
    env = anchor_node_env(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("APS_SKIP_QUALITY_GATE", None)
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("PYTEST_PLUGINS", None)
    if strip_git_local_env:
        for key in _GIT_REPOSITORY_LOCAL_ENV_KEYS:
            env.pop(key, None)
    return env


def extract_passed_test_count(output: str) -> int:
    """从 pytest 尾段汇总提取实际通过的用例数，杜绝 --collect-only 或 -k 空跑假绿。"""
    tail = "\n".join(str(output or "").splitlines()[-10:])
    matches = _PASSED_SUMMARY_RE.findall(tail)
    return int(matches[-1]) if matches else 0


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
    with open(abs_path, encoding="utf-8", errors="strict", newline="") as handle:
        return handle.read()


def write_text_file(abs_path: str, content: str) -> None:
    parent = os.path.dirname(abs_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(abs_path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(content)


def slugify(value: Any) -> str:
    text = str(value if value is not None else "").strip().replace("\\", "/")
    if text.endswith(".py"):
        text = text[:-3]
    text = text.replace(":", "-").replace("/", "-")
    text = re.sub(r"[^0-9A-Za-z_\-]+", "-", text)
    text = re.sub(r"-+", "-", text).strip("-").lower()
    return text or "item"


def collect_globbed_files(repo_root: str, patterns: Sequence[str]) -> List[str]:
    files: List[str] = []
    for pattern in patterns:
        for matched in glob.glob(repo_abs(repo_root, pattern), recursive=True):
            if os.path.isfile(matched):
                files.append(repo_rel(repo_root, matched))
    return sorted(set(files))


def collect_startup_scope_files(repo_root: str) -> List[str]:
    return collect_globbed_files(repo_root, STARTUP_SCOPE_PATTERNS)


def collect_quality_rule_files(repo_root: str) -> List[str]:
    return iter_role_files(repo_root, (PRODUCTION,), (".py",))


def is_startup_scope_path(path: str) -> bool:
    return str(path).replace("\\", "/").startswith("web/bootstrap/")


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


@dataclass(frozen=True)
class GateCheckSpec:
    check_id: str
    display: str
    args: Tuple[str, ...]
    input_file_scopes: Tuple[str, ...] = ()
    config_file_scopes: Tuple[str, ...] = ()
    tool_file_scopes: Tuple[str, ...] = ()
    dependency_file_scopes: Tuple[str, ...] = ()
    existence_file_scopes: Tuple[str, ...] = ()


_COMMON_DEPENDENCY_SCOPES: Tuple[str, ...] = (
    "requirements*.txt",
    "requirements-dev*.txt",
    "poetry.lock",
    "uv.lock",
    "Pipfile.lock",
)


def _dedupe_tuple(items: Sequence[str]) -> Tuple[str, ...]:
    return tuple(dict.fromkeys(items))


def _ratchet_spec(
    check_id: str,
    module_args: Tuple[str, ...],
    *,
    inputs: Sequence[str],
    baselines: Tuple[str, ...],
    tool_files: Tuple[str, ...],
    dependencies: Tuple[str, ...] = (),
    existence: Tuple[str, ...] = (),
) -> GateCheckSpec:
    args = ("python", "-m", *module_args, "--fail-on-new", "--quiet-when-clean")
    return GateCheckSpec(
        check_id=check_id,
        display=" ".join(args),
        args=args,
        input_file_scopes=_dedupe_tuple(inputs),
        config_file_scopes=baselines,
        tool_file_scopes=("tools/boundary_baseline.py", "tools/long_gate_paths.py", "tools/path_roles.py", *tool_files),
        dependency_file_scopes=dependencies,
        existence_file_scopes=existence,
    )


def solver_go_gate_spec(*, mode: str = "full", include_gatecheck_tests: bool = False) -> GateCheckSpec:
    args_list = ["python", "tools/run_solver_go_gate.py", "--mode", mode]
    if mode == "daily" and include_gatecheck_tests:
        args_list.append("--include-gatecheck-tests")
    args = tuple(args_list)
    return GateCheckSpec(
        check_id=ENTRY_SOLVER_GO_GATE,
        display=" ".join(args),
        args=args,
        input_file_scopes=(
            "solver_go/**/*.go",
            "solver_go/**/*.s",
            "solver_go/**/*.syso",
            "solver_go/go.mod",
            "solver_go/go.sum",
            "solver_go/**/testdata/**",
            "core/infrastructure/wire_codec.py",
            "core/models/wire_objectives_gen.py",
        ),
        tool_file_scopes=(
            "tools/run_solver_go_gate.py",
            "tools/run_solver_go_fuzz.py",
            "core/infrastructure/kernel_session.py",
        ),
    )


def debt_ledger_sync_spec() -> GateCheckSpec:
    return GateCheckSpec(
        check_id=ENTRY_DEBT_LEDGER_SYNC,
        display="python scripts/sync_debt_ledger.py check",
        args=("python", "scripts/sync_debt_ledger.py", "check"),
        input_file_scopes=(
            LEDGER_REL,
            "app.py",
            "core/**/*.py",
            "data/**/*.py",
            "web/**/*.py",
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
            "tools/long_gate_schema.py",
            "tools/long_gate_paths.py",
            "scripts/run_quality_gate.py",
        ),
        dependency_file_scopes=_COMMON_DEPENDENCY_SCOPES,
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
        _ratchet_spec(
            ENTRY_DEAD_PATH_LITERALS,
            ("tools.scan_dead_path_literals",),
            inputs=python_file_scopes(scan_dead_path_literals.SCAN_ROOTS),
            baselines=(".codestable/checkup/dead_path_literal_baseline.json",),
            tool_files=("tools/scan_dead_path_literals.py", "tools/git_hook_blocked_paths.py"),
            existence=scan_dead_path_literals.EXISTENCE_FILE_SCOPES,
        ),
        _ratchet_spec(
            ENTRY_OVER_DEFENSE,
            ("tools.scan_over_defense",),
            inputs=(*role_python_scopes, "typings/**/*.pyi", *over_defense_text_scopes),
            baselines=(".codestable/checkup/over_defense_baseline.json",),
            tool_files=(
                "tools/scan_over_defense.py",
                "tools/over_defense_comments.py",
                "tools/over_defense_findings.py",
                "tools/over_defense_tests.py",
            ),
        ),
        GateCheckSpec(
            check_id=ENTRY_READ_CACHE_BOUNDARY,
            display="python -m tools.scan_read_cache_boundary --quiet-when-clean",
            args=("python", "-m", "tools.scan_read_cache_boundary", "--quiet-when-clean"),
            input_file_scopes=_dedupe_tuple(python_file_scopes(scan_read_cache_boundary.SCAN_ROOTS)),
            tool_file_scopes=(
                "tools/long_gate_paths.py",
                "tools/path_roles.py",
                "tools/scan_read_cache_boundary.py",
            ),
        ),
        GateCheckSpec(
            check_id=ENTRY_UI_COPY,
            display="python -m tools.scan_ui_copy --quiet-when-clean",
            args=("python", "-m", "tools.scan_ui_copy", "--quiet-when-clean"),
            input_file_scopes=(
                "frontend/workbench/app/**/*.js",
                "frontend/workbench/app/**/*.jsx",
                "templates/workbench/**/*.html",
                "templates/error.html",
                "templates/error_base.html",
                "static/docs/scheduler_manual.md",
                "core/services/workbench/**/*.py",
                "core/services/execution/**/*.py",
                "core/services/common/excel_validators.py",
                "core/services/material/stage_availability.py",
                "core/services/process/template_source.py",
                "core/models/schedule_config_runtime_snapshot.py",
                "core/services/scheduler/template_lineage.py",
                "core/services/scheduler/template_lineage_query.py",
                "core/services/scheduler/execution/execution_ledger_adapter.py",
                "core/services/scheduler/execution/execution_ledger_guard.py",
                "core/services/system/workbench_overview.py",
                "web/routes/workbench/**/*.py",
                "core/models/workbench_*.py",
                "core/models/calendar_periods.py",
                "core/models/external_context.py",
                "core/models/objective.py",
                "core/models/operation_log_labels.py",
                "core/models/scheduler_public_errors.py",
                "core/shared/app_error_messages.py",
                "core/shared/field_labels.py",
                "web/error_boundary.py",
                "web/error_handlers.py",
                "web/bootstrap/workbench_*.py",
                "data/repositories/workbench_run_repo.py",
            ),
            config_file_scopes=("tools/ui_copy_glossary.json",),
            tool_file_scopes=(
                "tools/scan_ui_copy.py",
                "tools/over_defense_comments.py",
                "tools/long_gate_paths.py",
            ),
        ),
        GateCheckSpec(
            check_id=ENTRY_CSS_DISCIPLINE,
            display="python -m tools.scan_css_discipline --quiet-when-clean",
            args=("python", "-m", "tools.scan_css_discipline", "--quiet-when-clean"),
            input_file_scopes=(
                "frontend/workbench/app/styles/**/*.css",
                "frontend/workbench/app/**/*.js",
                "frontend/workbench/app/**/*.jsx",
            ),
            tool_file_scopes=(
                "tools/scan_css_discipline.py",
                "tools/over_defense_comments.py",
                "tools/long_gate_paths.py",
            ),
        ),
        GateCheckSpec(
            check_id=ENTRY_TABLE_DOCS_SYNC,
            display="python -m tools.generate_table_docs --check",
            args=("python", "-m", "tools.generate_table_docs", "--check"),
            input_file_scopes=(
                "static/docs/scheduler_manual.md",
                "core/models/workbench_table_catalog.py",
                "core/models/workbench_table_descriptor.py",
                "core/models/workbench_*_file.py",
            ),
            tool_file_scopes=("tools/generate_table_docs.py", "tools/long_gate_paths.py"),
        ),
        GateCheckSpec(
            check_id=ENTRY_WORKBENCH_TERMS_SYNC,
            display="python -m tools.generate_workbench_terms_js --check --quiet-when-clean",
            args=("python", "-m", "tools.generate_workbench_terms_js", "--check", "--quiet-when-clean"),
            input_file_scopes=(
                "frontend/workbench/app/shared/generated/workbench-terms.generated.js",
                "core/models/workbench_terms.py",
                "core/models/workbench_outsourcing.py",
                "core/models/objective.py",
                "core/models/enums.py",
                "core/services/workbench/facts/execution_projection.py",
                "core/services/workbench/history/export.py",
                "core/services/report/plan_labels.py",
                "core/services/workbench/report/columns.py",
            ),
            config_file_scopes=("biome.json", "scripts/workbench/package.json"),
            tool_file_scopes=(
                "tools/generate_workbench_terms_js.py",
                "tools/long_gate_paths.py",
                "scripts/workbench/node_runtime.py",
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
            dependencies=_COMMON_DEPENDENCY_SCOPES,
        ),
    ]


def daily_fast_ratchet_specs() -> Tuple[GateCheckSpec, ...]:
    """日常快档并发执行的快边界棘轮集合（按 DAILY_FAST_RATCHET_CHECK_IDS，不含 dead_code_islands 和 import_cycles）。"""
    by_id = {spec.check_id: spec for spec in _boundary_ratchet_specs()}
    return tuple(by_id[check_id] for check_id in DAILY_FAST_RATCHET_CHECK_IDS)


def build_quality_gate_check_specs(
    repo_root: str,
    *,
    allow_dirty_worktree: bool = False,
) -> List[GateCheckSpec]:
    """全量发版档的检查规格：静态、类型、Go 与全量零 xfail pytest 并发执行。"""
    import_cycle_tools = (
        "tools/import_cycle_analysis.py",
        "tools/import_cycle_baseline.py",
        "tools/import_cycle_graph.py",
        "tools/scan_import_cycles.py",
        "tools/long_gate_paths.py",
        "tools/path_roles.py",
    )
    full_test_args: Tuple[str, ...] = (
        ("python", "tools/check_full_test_debt.py", "--allow-dirty-worktree-proof")
        if allow_dirty_worktree
        else ("python", "tools/check_full_test_debt.py")
    )
    return [
        GateCheckSpec(
            check_id="source_format",
            display="python tools/git_hook_checks.py check-format",
            args=("python", "tools/git_hook_checks.py", "check-format"),
        ),
        GateCheckSpec(
            check_id=ENTRY_RUFF_CHECK_FULL,
            display="python -m ruff check",
            args=("python", "-m", "ruff", "check"),
        ),
        GateCheckSpec(
            check_id=ENTRY_PY38_SYNTAX_CHECK,
            display="python tools/scan_py38plus_syntax.py --fail-on-hit",
            args=("python", "tools/scan_py38plus_syntax.py", "--fail-on-hit"),
        ),
        GateCheckSpec(
            check_id=ENTRY_IMPORT_CYCLES_ALL_SCOPES,
            display="python -m tools.scan_import_cycles --all-scopes --fail-on-new-cycle --quiet-when-clean",
            args=(
                "python",
                "-m",
                "tools.scan_import_cycles",
                "--all-scopes",
                "--fail-on-new-cycle",
                "--quiet-when-clean",
            ),
            input_file_scopes=role_python_file_scopes(repo_root, scan_import_cycles.WITH_TESTS_SCOPE_ROLES),
            config_file_scopes=(
                ".codestable/checkup/import_cycles_production_baseline.json",
                ".codestable/checkup/import_cycles_with_tests_baseline.json",
            ),
            tool_file_scopes=import_cycle_tools,
        ),
        *_boundary_ratchet_specs(),
        debt_ledger_sync_spec(),
        GateCheckSpec(
            check_id=ENTRY_PYRIGHT_GATE_FULL,
            display=f"python -m pyright -p {QUALITY_GATE_PYRIGHT_GATE_CONFIG}",
            args=("python", "-m", "pyright", "-p", QUALITY_GATE_PYRIGHT_GATE_CONFIG),
        ),
        GateCheckSpec(
            check_id=ENTRY_PYRIGHT_TOOLS_FULL,
            display=f"python -m pyright -p {QUALITY_GATE_PYRIGHT_TOOLS_CONFIG}",
            args=("python", "-m", "pyright", "-p", QUALITY_GATE_PYRIGHT_TOOLS_CONFIG),
        ),
        solver_go_gate_spec(mode="full"),
        GateCheckSpec(
            check_id=ENTRY_FULL_TEST_DEBT,
            display=" ".join(full_test_args),
            args=full_test_args,
        ),
    ]
