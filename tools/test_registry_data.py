"""Explicit retained regression inventory, grouped by the behavior each group owns."""

from __future__ import annotations

from typing import Tuple, TypedDict

_SCHEDULER_TESTS = (
    "tests/gantt/test_gantt_explicit_dependencies.py",
    "tests/schedule/route_view/test_scheduler_plan_identity_evidence_contract.py",
    "tests/schedule/service/test_frozen_external_seed_metadata_integration.py",
    "tests/schedule/service/test_operation_effort_input.py",
    "tests/schedule/unit/test_strict_parse_scheduler_boundaries.py",
    "tests/scheduler_analysis/test_plan_vs_actual_review.py",
    "tests/scheduler_analysis/test_scheduler_delay_diagnosis_contract.py",
)

_WORKBENCH_TESTS = (
    "tests/test_workbench_trial_facts.py",
    "tests/workbench/test_calibration_adoption_transactions.py",
    "tests/workbench/test_dashboard_external_handling_atomic.py",
    "tests/workbench/test_execution_ledger_commands.py",
    "tests/workbench/test_facts_kernel_import_allowlist.py",
    "tests/workbench/test_multi_machine_e2e.py",
    "tests/workbench/test_outsourcing_atomic.py",
    "tests/workbench/test_piece_chain_end_to_end.py",
    "tests/workbench/test_process_file_api_transactions.py",
    "tests/workbench/test_pure_js_contracts.py",
    "tests/workbench/test_report_interval_overlap.py",
    "tests/workbench/test_resource_cohort_equivalence.py",
    "tests/workbench/test_run_candidate_adoption_atomic.py",
    "tests/workbench/test_run_jobs_atomic.py",
    "tests/workbench/test_run_real_compute_lifecycle.py",
    "tests/workbench/test_run_runtime.py",
    "tests/workbench/test_run_solve_host_lifecycle.py",
    "tests/workbench/test_solve_wire_contract.py",
    "tests/workbench/test_system_maintenance_restore.py",
    "tests/workbench/test_trial_adoption_atomic.py",
    "tests/workbench/test_version_archive_plan_reads.py",
    "tests/workbench/test_wb_suite_a_cache_concurrency.py",
    "tests/workbench/test_wb_suite_a_calibration_export.py",
    "tests/workbench/test_wb_suite_a_decision_run.py",
    "tests/workbench/test_wb_suite_a_preflight_diagnosis.py",
    "tests/workbench/test_wb_suite_a_trial.py",
    "tests/workbench/test_wb_suite_b_batches.py",
    "tests/workbench/test_wb_suite_b_dashboard.py",
    "tests/workbench/test_wb_suite_b_field_execution.py",
    "tests/workbench/test_wb_suite_b_material_calendar.py",
    "tests/workbench/test_wb_suite_b_outsourcing_piece_files.py",
    "tests/workbench/test_wb_suite_b_plans_gantt.py",
    "tests/workbench/test_wb_suite_b_process_resource.py",
)

_RUNTIME_TESTS = (
    "tests/app_runtime/test_frontend_offline_static_assets.py",
    "tests/app_runtime/test_portable_runtime_paths.py",
    "tests/app_runtime/test_runtime_delivery_contracts.py",
    "tests/app_runtime/test_runtime_server_binding.py",
    "tests/app_runtime/test_kernel_session_and_solver_go.py",
    "tests/app_runtime/test_solve_host.py",
    "tests/portable_sample/test_sample_switch.py",
    "tests/web_pages/test_system_health_route.py",
)

_DATA_IO_TESTS = (
    "tests/config/test_config_field_spec_contract.py",
    "tests/config/test_config_snapshot_strict_numeric.py",
    "tests/config/test_schedule_config_startup.py",
    "tests/excel_data_io/test_excel_import_hardening.py",
    "tests/sample/test_sample_constraint_checks.py",
)

_DOMAIN_TESTS = (
    "tests/material/test_material_finite_quantity_contract.py",
    "tests/migration_db/test_database_connection_paths.py",
    "tests/migration_db/test_efficiency_indexes.py",
    "tests/migration_db/test_schema_parity.py",
    "tests/migration_db/test_single_pass_v43.py",
    "tests/migration_db/test_transaction_savepoint_nested.py",
    "tests/models_domain/test_process_workflow_settlement.py",
    "tests/operation_execution/test_operation_execution_state_flow.py",
    "tests/unit/test_duration_admission.py",
)

_CALENDAR_TESTS = (
    "tests/calendar_maintenance/test_calendar_periods.py",
    "tests/calendar_maintenance/test_exit_backup_maintenance.py",
    "tests/calendar_maintenance/test_freeze_window_bounds.py",
)

_FILE_PROTOCOL_TESTS = ("tests/workbench/test_workbench_file_clear_protocol.py",)

_UI_COPY_TESTS = ("tools/host_tests/test_scan_ui_copy.py",)

_QUALITY_LEDGER_TESTS = ("tools/host_tests/test_quality_ledger_content.py",)

QUALITY_GATE_REQUIRED_TESTS = (
    *_SCHEDULER_TESTS,
    *_WORKBENCH_TESTS,
    *_RUNTIME_TESTS,
    *_DATA_IO_TESTS,
    *_DOMAIN_TESTS,
    *_CALENDAR_TESTS,
    *_FILE_PROTOCOL_TESTS,
    *_UI_COPY_TESTS,
    *_QUALITY_LEDGER_TESTS,
)

#: 五分厂样板库的建库数据：workbench 组的 CMD_SOLVE 黄金快照与 data_io 组的配置契约都按它建库。
_WUFENCHANG_DEMO_DATA = "tools/wufenchang_demo/data/*.json"

_TEST_ENV_KEYS = ("APS_ENV", "APS_DB_PATH", "APS_LOG_DIR", "APS_BACKUP_DIR", "APS_EXCEL_TEMPLATE_DIR", "SECRET_KEY")


ESBUILD_SCOPES = (
    "biome.json",
    "scripts/workbench/package.json",
    "scripts/workbench/esbuild-manifest.json",
    "scripts/workbench/*.cjs",
    "scripts/workbench/*.py",
    "vendor/node_modules/esbuild/package.json",
    "vendor/node_modules/esbuild/lib/main.js",
    "vendor/node_modules/esbuild/bin/esbuild",
    "vendor/node_modules/@esbuild/*/package.json",
    "vendor/node_modules/@esbuild/*/bin/esbuild*",
    "vendor/node_modules/@esbuild/*/esbuild.exe",
)


class RegistryGroup(TypedDict):
    group_id: str
    label: str
    target_paths: Tuple[str, ...]
    input_file_scopes: Tuple[str, ...]
    config_file_scopes: Tuple[str, ...]
    tool_file_scopes: Tuple[str, ...]
    dependency_file_scopes: Tuple[str, ...]
    env_keys: Tuple[str, ...]


def _group(
    group_id: str,
    label: str,
    targets: Tuple[str, ...],
    scopes: Tuple[str, ...],
    env_keys: Tuple[str, ...] = (),
    tool_file_scopes: Tuple[str, ...] = (),
    dependency_file_scopes: Tuple[str, ...] = (),
) -> RegistryGroup:
    return {
        "group_id": group_id,
        "label": label,
        "target_paths": targets,
        "input_file_scopes": (*targets, *scopes),
        "config_file_scopes": (),
        "tool_file_scopes": tool_file_scopes,
        "dependency_file_scopes": dependency_file_scopes,
        "env_keys": (*_TEST_ENV_KEYS, *env_keys),
    }


REQUIRED_REGRESSION_GROUPS: Tuple[RegistryGroup, ...] = (
    _group(
        "scheduler",
        "Scheduling inputs, Gantt, and analysis",
        _SCHEDULER_TESTS,
        (
            "tests/gantt/**/*.py",
            "tests/schedule/**/*.py",
            "tests/scheduler_analysis/**/*.py",
            "core/shared/local_datetime.py",
            "core/services/scheduler/**/*.py",
            "core/services/workbench/run/input*.py",
            "core/services/workbench/facts/calendar_inputs.py",
            "core/services/workbench/facts/calendar_days.py",
            "core/services/workbench/facts/piece_scope.py",
            "solver_go/**/*.go",
            "solver_go/**/*.s",
            "solver_go/**/*.syso",
            "solver_go/go.mod",
            "solver_go/go.sum",
        ),
        env_keys=("APS_GO_WIN7_BIN", "APS_SOLVER_BIN"),
    ),
    _group(
        "workbench",
        "Workbench API, commands, adoption, and pure JS contracts",
        _WORKBENCH_TESTS,
        (
            "tests/workbench/**/*.py",
            "tests/**/*.cjs",
            "core/services/workbench/**/*.py",
            "core/services/scheduler/**/*.py",
            "core/services/report/report_engine.py",
            "core/services/execution/plan_identity.py",
            "core/models/external_context.py",
            "core/shared/local_datetime.py",
            "web/api_responses.py",
            "web/read_cache.py",
            "web/runtime_host.py",
            "web/routes/workbench/**/*.py",
            "web/sample_suite/**/*.py",
            "frontend/workbench/**/*",
            "templates/workbench/**/*.html",
            "static/workbench/**/*",
            _WUFENCHANG_DEMO_DATA,
            "solver_go/**/*.go",
            "solver_go/**/*.s",
            "solver_go/**/*.syso",
            "solver_go/go.mod",
            "solver_go/go.sum",
        ),
        env_keys=(
            "WORKBENCH_NODE",
            "NODE_PATH",
            "NODE_OPTIONS",
            "node_executable_realpath",
            "node_version",
            "APS_GO_WIN7_BIN",
            "APS_SOLVER_BIN",
        ),
        tool_file_scopes=ESBUILD_SCOPES,
        dependency_file_scopes=ESBUILD_SCOPES,
    ),
    _group(
        "runtime",
        "Application startup, runtime identity, portable delivery, and system pages",
        _RUNTIME_TESTS,
        (
            "tests/app_runtime/**/*.py",
            "tests/portable_sample/**/*.py",
            ".codex/hooks/**/*.py",
            ".codex/hooks.json",
            "tests/web_pages/**/*.py",
            "app.py",
            "web/**/*.py",
            "assets/**/*",
            "packaging/win7/**/*",
            "build_win7*.bat",
            "setup_win7_build.bat",
            "validate_dist_exe.py",
            "templates/**/*.html",
            "static/**/*",
            "solver_go/**/*.go",
            "solver_go/**/*.s",
            "solver_go/**/*.syso",
            "solver_go/go.mod",
            "solver_go/go.sum",
        ),
        env_keys=(
            "APS_HOST",
            "APS_PORT",
            "APS_SHARED_DATA_ROOT",
            "APS_STATIC_VERSION",
            "WERKZEUG_RUN_MAIN",
            "PATH",
            "APS_GO_WIN7_BIN",
            "APS_SOLVER_BIN",
        ),
    ),
    _group(
        "data_io",
        "Configuration and atomic Excel imports",
        _DATA_IO_TESTS,
        (
            "tests/config/**/*.py",
            "tests/excel_data_io/**/*.py",
            "tests/sample/**/*.py",
            "core/models/schedule_config_runtime_snapshot.py",
            "core/services/process/**/*.py",
            "core/services/personnel/**/*.py",
            "data/**/*.py",
            "web/routes/**/*.py",
            "web/sample_suite/**/*.py",
            _WUFENCHANG_DEMO_DATA,
        ),
        tool_file_scopes=("tools/wufenchang_demo/**/*.py",),
    ),
    _group(
        "domain",
        "Models, migration, and execution transactions",
        _DOMAIN_TESTS,
        (
            "tests/material/**/*.py",
            "tests/migration_db/**/*.py",
            "tests/models_domain/**/*.py",
            "tests/operation_execution/**/*.py",
            "tests/unit/**/*.py",
            "schema.sql",
            "core/__init__.py",
            "core/errors.py",
            "core/shared/**/*.py",
            "core/services/**/*.py",
            "core/models/**/*.py",
            "core/infrastructure/**/*.py",
            "data/**/*.py",
            "web/routes/**/*.py",
        ),
        tool_file_scopes=("tools/generate_schema_sql.py",),
    ),
    _group(
        "calendar",
        "Calendar, freeze windows, and exit backup",
        _CALENDAR_TESTS,
        (
            "tests/calendar_maintenance/**/*.py",
            "core/services/workbench/resource/calendar_admin.py",
            "core/services/system/maintenance/**/*.py",
            "core/services/common/**/*.py",
            "core/infrastructure/**/*.py",
            "data/**/*.py",
        ),
    ),
    _group(
        "file_protocol",
        "Workbench file clear/import/export protocol and table descriptors",
        _FILE_PROTOCOL_TESTS,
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
    ),
    _group(
        "ui_copy",
        "UI copy glossary scanner and table documentation sync",
        _UI_COPY_TESTS,
        (
            "tools/ui_copy_glossary.json",
            "static/docs/scheduler_manual.md",
            "core/models/workbench_table_catalog.py",
            "core/models/workbench_table_descriptor.py",
            "core/models/workbench_*_file.py",
        ),
        tool_file_scopes=(
            "tools/scan_ui_copy.py",
            "tools/over_defense_comments.py",
            "tools/generate_table_docs.py",
        ),
    ),
    _group(
        "quality_ledger",
        "Debt ledger sync, startup freeze validation, and silent-fallback scanning",
        _QUALITY_LEDGER_TESTS,
        (),
        tool_file_scopes=(
            "tools/quality_gate_*.py",
            "tools/architecture_scan_cache.py",
            "scripts/sync_debt_ledger.py",
        ),
    ),
)

REQUIRED_REGRESSION_COMMON_SCOPES = {
    "input_file_scopes": (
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
    ),
    "config_file_scopes": (
        "pyproject.toml",
        "pytest.ini",
        "setup.cfg",
        "tox.ini",
        ".gitignore",
        "pyrightconfig*.json",
        ".pre-commit-config.yaml",
        ".github/workflows/*.yml",
    ),
    "tool_file_scopes": ("tools/**/*.py", "scripts/**/*.py"),
    "dependency_file_scopes": ("requirements*.txt", "poetry.lock", "uv.lock", "Pipfile.lock"),
    "env_keys": (
        "python_executable_realpath",
        "python_version",
        "pytest_version",
        "pytest_plugin_distribution_versions",
        "platform",
        "git_executable_realpath",
        "git_version",
        "PYTHONPATH",
        "PYTHONUTF8",
        "PYTHONIOENCODING",
        "PYTEST_ADDOPTS",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
        "PYTEST_PLUGINS",
    ),
}
