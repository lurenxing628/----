"""Explicit retained regression inventory, grouped by the behavior each group owns."""

from __future__ import annotations

from typing import Tuple, TypedDict

QUALITY_GATE_STARTUP_REGRESSION_ARGS = (
    'tests/app_runtime/test_frontend_offline_static_assets.py',
    'tests/app_runtime/test_launcher_startup.py',
    'tests/app_runtime/test_portable_runtime_paths.py',
    'tests/app_runtime/test_runtime_db_scope_lock.py',
    'tests/app_runtime/test_runtime_server_binding.py',
)

_SCHEDULER_TESTS = (
    'tests/algorithm/test_auto_assign_fixed_operator_respects_op_type.py',
    'tests/algorithm/test_decode_checkpoint_content_evidence.py',
    'tests/algorithm/test_dispatch_blocking_consistency.py',
    'tests/algorithm/test_due_exclusive_consistency.py',
    'tests/algorithm/test_efficiency_greater_than_one_shortens_hours.py',
    'tests/algorithm/test_graph_repair_real_decode.py',
    'tests/algorithm/test_greedy_scheduler_base_date.py',
    'tests/algorithm/test_incomplete_batch_objective_completed_subset_contract.py',
    'tests/algorithm/test_optimizer_end_to_end_matrix_contract.py',
    'tests/algorithm/test_optional_ready_constraint.py',
    'tests/algorithm/test_operation_effort.py',
    'tests/algorithm/test_schedule_persistence_auto_assign_contract.py',
    'tests/algorithm/test_sgs_internal_scoring_matches_execution.py',
    'tests/algorithm/test_sgs_priority_pruning.py',
    'tests/algorithm/test_sgs_working_hour_slack_dispatch.py',
    'tests/algorithm/test_weighted_tardiness_objective.py',
    'tests/candidate/test_graph_ready_capacity_facts.py',
    'tests/candidate/test_optimizer_process_evidence.py',
    'tests/candidate/test_scheduler_candidate_rule_pool_end_to_end.py',
    'tests/candidate/test_scheduler_selection_evidence.py',
    'tests/candidate/test_shared_schedule_archive.py',
    'tests/gantt/test_gantt_adapter_contract.py',
    'tests/gantt/test_gantt_explicit_dependencies.py',
    'tests/gantt/test_gantt_graph_rendering.py',
    'tests/schedule/route_view/test_scheduler_plan_identity_evidence_contract.py',
    'tests/schedule/service/test_frozen_external_seed_metadata_integration.py',
    'tests/schedule/service/test_operation_effort_input.py',
    'tests/scheduler_analysis/test_plan_vs_actual_review.py',
    'tests/scheduler_analysis/test_scheduler_delay_diagnosis_contract.py',
    'tests/scheduler_graph/test_scheduler_graph_preparation_contract.py',
    'tests/scheduler_graph/test_scheduler_graph_report_mode_service_contract.py',
)

_WORKBENCH_TESTS = (
    'tests/workbench/test_archived_calendar.py',
    'tests/workbench/test_batch_actions.py',
    'tests/workbench/test_batch_list_summary.py',
    'tests/workbench/test_batch_material_row_keys.py',
    'tests/workbench/test_bulk_copy_allocation.py',
    'tests/workbench/test_calendar_file_api.py',
    'tests/workbench/test_calendar_period_defaults.py',
    'tests/workbench/test_candidate_comparison_baseline.py',
    'tests/workbench/test_changeover_projection.py',
    'tests/workbench/test_calibration_adoption_transactions.py',
    'tests/workbench/test_calibration_adoption_reuse.py',
    'tests/workbench/test_quota_continuous_revision.py',
    'tests/workbench/test_commands.py',
    'tests/workbench/test_completion_scope.py',
    'tests/workbench/test_dashboard_api.py',
    'tests/workbench/test_dashboard_external_handling_atomic.py',
    'tests/workbench/test_decision_baseline.py',
    'tests/workbench/test_decision_delivery_storage.py',
    'tests/workbench/test_decision_export_budget.py',
    'tests/workbench/test_decision_export_process.py',
    'tests/workbench/test_decision_history_api.py',
    'tests/workbench/test_decision_read_models.py',
    'tests/workbench/test_delivery_projection.py',
    'tests/workbench/test_display_keys.py',
    'tests/workbench/test_delivery_trial_projection.py',
    'tests/workbench/test_direct_page_snapshot.py',
    'tests/workbench/test_execution_ledger_commands.py',
    'tests/workbench/test_execution_dependency_prefetch.py',
    'tests/workbench/test_execution_plan_read_scope.py',
    'tests/workbench/test_field_report_void_api.py',
    'tests/workbench/test_field_workspace_api.py',
    'tests/workbench/test_file_source_cell_values.py',
    'tests/workbench/test_gantt_graph.py',
    'tests/workbench/test_import_source_content.py',
    'tests/workbench/test_legacy_plan_range.py',
    'tests/workbench/test_legacy_resource_projection.py',
    'tests/workbench/test_master_material_readiness.py',
    'tests/workbench/test_material_api.py',
    'tests/workbench/test_material_stage_release.py',
    'tests/workbench/test_operator_calendar_api.py',
    'tests/workbench/test_operator_calendar_bulk_reads.py',
    'tests/workbench/test_operator_machine_changes.py',
    'tests/workbench/test_official_scope_coverage.py',
    'tests/workbench/test_outsourcing_atomic.py',
    'tests/workbench/test_outsourcing_command_capture.py',
    'tests/workbench/test_piece_chain_boundaries.py',
    'tests/workbench/test_piece_chain_end_to_end.py',
    'tests/workbench/test_piece_downstream_api.py',
    'tests/workbench/test_plan_adoption_baseline_api.py',
    'tests/workbench/test_plan_metadata_reads.py',
    'tests/workbench/test_plan_query_api.py',
    'tests/workbench/test_point_downstream_api.py',
    'tests/workbench/test_preflight_api.py',
    'tests/workbench/test_process_collection_api.py',
    'tests/workbench/test_process_default_group_reads.py',
    'tests/workbench/test_process_file_api_transactions.py',
    'tests/workbench/test_process_file_closure_binding.py',
    'tests/workbench/test_process_group_api.py',
    'tests/workbench/test_process_route_confirm.py',
    'tests/workbench/test_read_budget.py',
    'tests/workbench/test_read_projection_cpu_equivalence.py',
    'tests/workbench/test_relation_import_grouping.py',
    'tests/workbench/test_request_lifecycle_http.py',
    'tests/workbench/test_report_downtime_index.py',
    'tests/workbench/test_resource_api.py',
    'tests/workbench/test_resource_file_api.py',
    'tests/workbench/test_resource_file_captured_projection.py',
    'tests/workbench/test_resource_projection.py',
    'tests/workbench/test_resource_summary.py',
    'tests/workbench/test_resource_write_capture.py',
    'tests/workbench/test_run_candidate_adoption_atomic.py',
    'tests/workbench/test_run_candidate_api.py',
    'tests/workbench/test_run_compute_integration.py',
    'tests/workbench/test_run_decision_api.py',
    'tests/workbench/test_run_decision_completion_api.py',
    'tests/workbench/test_run_decision_impact_api.py',
    'tests/workbench/test_run_decision_metrics.py',
    'tests/workbench/test_run_decision_preparation_api.py',
    'tests/workbench/test_run_decision_process_api.py',
    'tests/workbench/test_run_decision_resource_api.py',
    'tests/workbench/test_run_decision_recommendation.py',
    'tests/workbench/test_run_history_api.py',
    'tests/workbench/test_run_jobs_atomic.py',
    'tests/workbench/test_run_runtime.py',
    'tests/workbench/test_scheduler_execution_ledger_guards.py',
    'tests/workbench/test_source_revision_read_coverage.py',
    'tests/workbench/test_subsecond_candidate_flow.py',
    'tests/workbench/test_system_maintenance_restore.py',
    'tests/workbench/test_transport.py',
    'tests/workbench/test_trial_adoption_api.py',
    'tests/workbench/test_trial_adoption_atomic.py',
    'tests/workbench/test_trial_effort_projection.py',
    'tests/workbench/test_trial_history_receipts.py',
    'tests/workbench/test_trial_lifecycle.py',
    'tests/workbench/test_trial_resource_overlap.py',
    'tests/workbench/test_trial_validation.py',
    'tests/workbench/test_ui_refinement_node_contracts.py',
    'tests/workbench/test_workbench_editor_lifecycle_contract.py',
    'tests/workbench/test_workbench_read_cache.py',
)

_RUNTIME_TESTS = (
    *QUALITY_GATE_STARTUP_REGRESSION_ARGS,
    'tests/app_runtime/test_codex_hook_authorization.py',
    'tests/app_runtime/test_win7_installer_contracts.py',
    'tests/web_pages/test_system_health_route.py',
    'tests/web_pages/test_system_runtime_logs_page.py',
)

_DATA_IO_TESTS = (
    'tests/config/test_config_field_spec_contract.py',
    'tests/config/test_config_snapshot_strict_numeric.py',
    'tests/config/test_schedule_config_startup.py',
    'tests/excel_data_io/test_excel_import_hardening.py',
)

_DOMAIN_TESTS = (
    'tests/material/test_material_finite_quantity_contract.py',
    'tests/migration_db/test_efficiency_indexes.py',
    'tests/migration_db/test_schema_parity.py',
    'tests/migration_db/test_single_pass_v43.py',
    'tests/migration_db/test_transaction_savepoint_nested.py',
    'tests/models_domain/test_query_services.py',
    'tests/operation_execution/test_operation_execution_state_flow.py',
)

_CALENDAR_TESTS = (
    'tests/calendar_maintenance/test_calendar_effective_segments.py',
    'tests/calendar_maintenance/test_calendar_periods.py',
    'tests/calendar_maintenance/test_exit_backup_maintenance.py',
    'tests/calendar_maintenance/test_freeze_window_bounds.py',
)

QUALITY_GATE_REQUIRED_TESTS = (
    *_SCHEDULER_TESTS,
    *_WORKBENCH_TESTS,
    *_RUNTIME_TESTS,
    *_DATA_IO_TESTS,
    *_DOMAIN_TESTS,
    *_CALENDAR_TESTS,
)

_TEST_ENV_KEYS = ("APS_ENV", "APS_DB_PATH", "APS_LOG_DIR", "APS_BACKUP_DIR", "APS_EXCEL_TEMPLATE_DIR", "SECRET_KEY")


ESBUILD_SCOPES = (
    'scripts/workbench/esbuild-manifest.json',
    'scripts/workbench/*.cjs',
    'scripts/workbench/*.py',
    'vendor/node_modules/esbuild/package.json',
    'vendor/node_modules/esbuild/lib/main.js',
    'vendor/node_modules/esbuild/bin/esbuild',
    'vendor/node_modules/@esbuild/*/package.json',
    'vendor/node_modules/@esbuild/*/bin/esbuild*',
    'vendor/node_modules/@esbuild/*/esbuild.exe',
)


#: `.codestable/tools/` 下受 git 跟踪的 CodeStable 检索/校验工具；同目录其余文件是本机忽略产物，不进门禁范围。
CODESTABLE_TOOL_FILES = (
    ".codestable/tools/_yaml_frontmatter.py",
    ".codestable/tools/search-yaml.py",
    ".codestable/tools/validate-yaml.py",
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
        'scheduler', 'Scheduling, candidates, dispatch, and analysis', _SCHEDULER_TESTS,
        (
            'tests/algorithm/**/*.py',
            'tests/candidate/**/*.py',
            'tests/gantt/**/*.py',
            'tests/schedule/**/*.py',
            'tests/scheduler_analysis/**/*.py',
            'tests/scheduler_graph/**/*.py',
            'core/algorithm_contracts/**/*.py',
            'core/algorithm_runtime/**/*.py',
            'core/algorithms/**/*.py',
            'core/shared/local_datetime.py',
            'core/services/scheduler/**/*.py',
        ),
    ),
    _group(
        'workbench', 'Workbench API, commands, adoption, and UI Node contracts', _WORKBENCH_TESTS,
        (
            'tests/workbench/**/*.py',
            'tests/**/*.cjs',
            'core/services/workbench/**/*.py',
            'core/shared/local_datetime.py',
            'web/api_responses.py',
            'web/read_cache.py',
            'web/runtime_host.py',
            'web/routes/workbench/**/*.py',
            'frontend/workbench/**/*',
            'templates/workbench/**/*.html',
            'static/workbench/**/*',
        ),
        env_keys=('WORKBENCH_NODE', 'NODE_PATH', 'NODE_OPTIONS', 'node_executable_realpath', 'node_version'),
        tool_file_scopes=ESBUILD_SCOPES,
        dependency_file_scopes=ESBUILD_SCOPES,
    ),
    _group(
        'runtime', 'Application startup, runtime identity, system pages, and host hooks', _RUNTIME_TESTS,
        (
            'tests/app_runtime/**/*.py',
            '.codex/hooks/**/*.py',
            '.codex/hooks.json',
            'tests/web_pages/**/*.py',
            'app.py',
            'web/**/*.py',
            'desktop/**/*.py',
            'assets/**/*',
            'installer/**/*',
            'packaging/win7/**/*',
            'build_win7*.bat',
            'setup_win7_build.bat',
            'stage_chrome109_to_dist.bat',
            'validate_dist_exe.py',
            'templates/**/*.html',
            'static/**/*',
        ),
        env_keys=('APS_HOST', 'APS_PORT', 'APS_SHARED_DATA_ROOT', 'APS_STATIC_VERSION', 'WERKZEUG_RUN_MAIN', 'APS_TEST_POWERSHELL', 'PATH', 'powershell_executable_realpath', 'powershell_version'),
        tool_file_scopes=('.limcode/skills/aps-package-win7/scripts/package_win7.ps1',),
        dependency_file_scopes=('vendor/wheels/*.whl',),
    ),
    _group(
        'data_io', 'Configuration and atomic Excel imports', _DATA_IO_TESTS,
        (
            'tests/config/**/*.py',
            'tests/excel_data_io/**/*.py',
            'core/models/schedule_config_runtime_*.py',
            'core/services/scheduler/config/**/*.py',
            'core/services/process/**/*.py',
            'core/services/personnel/**/*.py',
            'web/bootstrap/schedule_config.py',
            'data/**/*.py',
            'web/routes/**/*.py',
        ),
        tool_file_scopes=('tools/wufenchang_demo/**/*.py',),
    ),
    _group(
        'domain', 'Models, migration, and execution transactions', _DOMAIN_TESTS,
        (
            'tests/material/**/*.py',
            'tests/migration_db/**/*.py',
            'tests/models_domain/**/*.py',
            'tests/operation_execution/**/*.py',
            'schema.sql',
            'core/__init__.py',
            'core/errors.py',
            'core/shared/**/*.py',
            'core/services/**/*.py',
            'core/models/**/*.py',
            'core/infrastructure/**/*.py',
            'data/**/*.py',
            'web/routes/**/*.py',
        ),
        tool_file_scopes=('tools/generate_schema_sql.py',),
    ),
    _group(
        'calendar', 'Calendar, freeze windows, and exit backup', _CALENDAR_TESTS,
        (
            'tests/calendar_maintenance/**/*.py',
            'core/services/scheduler/calendar/**/*.py',
            'core/services/system/maintenance/**/*.py',
            'core/services/common/**/*.py',
            'core/infrastructure/**/*.py',
            'data/**/*.py',
        ),
    ),
)

REQUIRED_REGRESSION_COMMON_SCOPES = {
    "input_file_scopes": (
        "tests/conftest.py", "tests/_support/**/*.py",
        "schema.sql", "app.py", "core/__init__.py", "core/errors.py",
        "core/infrastructure/**/*.py", "core/services/common/**/*.py", "core/shared/**/*.py",
        "web/bootstrap/**/*.py",
    ),
    "config_file_scopes": (
        "pyproject.toml", "pytest.ini", "setup.cfg", "tox.ini", ".gitignore",
        "pyrightconfig*.json", ".pre-commit-config.yaml", ".github/workflows/*.yml",
    ),
    "tool_file_scopes": ("tools/**/*.py", "scripts/**/*.py", *CODESTABLE_TOOL_FILES),
    "dependency_file_scopes": ("requirements*.txt", "poetry.lock", "uv.lock", "Pipfile.lock", "vendor/wheels/*.whl"),
    "env_keys": (
        "python_executable_realpath", "python_version", "pytest_version",
        "pytest_plugin_distribution_versions", "platform", "git_executable_realpath", "git_version",
        "PYTHONPATH", "PYTHONUTF8", "PYTHONIOENCODING",
        "PYTEST_ADDOPTS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD", "PYTEST_PLUGINS",
    ),
}
