"""Unified source revision table and triggers for workbench snapshot bindings."""

from __future__ import annotations

from typing import Dict, List, Tuple

from .schema_structure import SchemaStructure, contract_issues_for, declared_objects
from .workbench_metadata_schema import canonical_sql

SOURCE_REVISIONS_TABLE = "WorkbenchSourceRevisions"

# (来源键, 表, AFTER UPDATE 监听的列)：插入无条件推进来源修订，更新只在所列的列变化时推进，删除在表可删时无条件推进
# （见 ``_NO_DELETE_TABLES``）。表有列级 BEFORE UPDATE ... RAISE(ABORT) 不可变触发器时只列其余可改的列（改不动的列
# 不必监听）；表级 BEFORE UPDATE 无条件 RAISE(ABORT) 的只追加表一列也改不了，列为空、不建 AFTER UPDATE；否则列出全部列。
_ORDINARY_SOURCE_TABLES: Tuple[Tuple[str, str, Tuple[str, ...]], ...] = (
    # 基础与主数据
    (
        "parts",
        "Parts",
        (
            "part_no",
            "part_name",
            "route_raw",
            "route_parsed",
            "remark",
            "route_confirmed_at",
            "source_confirmed_at",
            "hours_confirmed_at",
            "created_at",
            "updated_at",
        ),
    ),
    (
        "part_operations",
        "PartOperations",
        (
            "id",
            "part_no",
            "seq",
            "op_type_id",
            "op_type_name",
            "source",
            "supplier_id",
            "ext_us",
            "ext_group_id",
            "setup_us",
            "unit_us",
            "status",
            "source_confirmed_at",
            "hours_confirmed_at",
            "created_at",
        ),
    ),
    (
        "external_groups",
        "ExternalGroups",
        (
            "group_id",
            "part_no",
            "start_seq",
            "end_seq",
            "merge_mode",
            "total_us",
            "supplier_id",
            "remark",
            "created_at",
        ),
    ),
    ("op_types", "OpTypes", ("op_type_id", "name", "category", "remark", "created_at")),
    ("machines", "Machines", ("machine_id", "name", "category", "status", "remark", "created_at", "updated_at")),
    ("machine_op_types", "MachineOpTypes", ("machine_id", "op_type_id")),
    (
        "machine_downtimes",
        "MachineDowntimes",
        (
            "id",
            "downtime_ref",
            "machine_id",
            "start_time",
            "end_time",
            "start_us",
            "end_us",
            "reason_code",
            "reason_detail",
            "status",
            "revision",
            "created_at",
            "updated_at",
        ),
    ),
    (
        "operators",
        "Operators",
        ("operator_id", "name", "status", "max_concurrent_machines", "remark", "created_at", "updated_at"),
    ),
    (
        "operator_skills",
        "OperatorSkill",
        ("id", "operator_id", "op_type_id", "skill_level", "is_primary", "created_at"),
    ),
    (
        "operator_machines",
        "OperatorMachine",
        ("id", "operator_id", "machine_id", "skill_level", "is_primary", "created_at"),
    ),
    ("materials", "Materials", ("material_id", "name", "spec", "unit", "stock_qty", "status", "remark", "created_at")),
    (
        "suppliers",
        "Suppliers",
        ("supplier_id", "name", "default_ext_us", "status", "inactive_reason", "remark", "created_at"),
    ),
    (
        "work_calendar",
        "WorkCalendar",
        ("date", "day_type", "efficiency_bp", "allow_normal", "allow_urgent", "remark", "periods_json"),
    ),
    (
        "operator_calendar",
        "OperatorCalendar",
        ("operator_id", "date", "day_type", "efficiency_bp", "allow_normal", "allow_urgent", "remark", "periods_json"),
    ),
    # 工作台扩展主数据
    (
        "workbench_operator_profiles",
        "WorkbenchOperatorProfiles",
        ("operator_id", "shift_profile_id", "skills_declared", "inactive_reason"),
    ),
    ("workbench_supplier_op_types", "WorkbenchSupplierOpTypes", ("supplier_id", "op_type_id")),
    ("workbench_machine_groups", "WorkbenchMachineGroups", ("group_id", "name", "status", "remark", "created_at")),
    ("workbench_machine_group_members", "WorkbenchMachineGroupMembers", ("machine_id", "group_id")),
    (
        "workbench_shift_profiles",
        "WorkbenchShiftProfiles",
        ("profile_id", "name", "anchor_date", "cycle_days", "status", "remark", "created_at"),
    ),
    (
        "workbench_shift_pattern_days",
        "WorkbenchShiftPatternDays",
        ("profile_id", "day_offset", "is_rest", "periods_json"),
    ),
    (
        "workbench_calendar_defaults",
        "WorkbenchCalendarDefaults",
        ("singleton", "revision", "periods_json"),
    ),
    ("workbench_op_type_policies", "WorkbenchOpTypePolicies", ("op_type_id", "default_merge_mode")),
    (
        "workbench_entity_refs",
        "WorkbenchEntityRefs",
        ("ref", "kind", "entity_key", "revision", "active", "created_at_utc"),
    ),
    # 批次与工艺确认
    (
        "batches",
        "Batches",
        (
            "batch_id",
            "part_no",
            "part_name",
            "quantity",
            "due_date",
            "priority",
            "ready_status",
            "ready_date",
            "remark",
            "created_at",
            "updated_at",
            "plan_code",
            "pinned",
        ),
    ),
    (
        "batch_operations",
        "BatchOperations",
        (
            "id",
            "op_code",
            "batch_id",
            "seq",
            "op_type_id",
            "op_type_name",
            "source",
            "machine_id",
            "operator_id",
            "supplier_id",
            "setup_us",
            "unit_us",
            "ext_us",
            "created_at",
        ),
    ),
    (
        "batch_external_contexts",
        "BatchExternalContexts",
        (
            "operation_id",
            "part_no",
            "sequence",
            "template_operation_id",
            "template_status",
            "group_id",
            "start_sequence",
            "end_sequence",
            "merge_mode",
            "total_us",
            "supplier_id",
            "group_ref",
            "template_operation_ref",
            "origin",
            "captured_at",
        ),
    ),
    (
        "batch_materials",
        "BatchMaterials",
        (
            "id",
            "batch_id",
            "material_id",
            "required_micro",
            "required_rem",
            "required_den",
            "available_micro",
            "available_rem",
            "available_den",
            "ready_status",
            "reviewed_batch_quantity",
            "quantity_review_required",
        ),
    ),
    ("batch_material_stages", "BatchMaterialStages", ("requirement_id", "operation_id")),
    (
        "batch_material_arrivals",
        "BatchMaterialArrivals",
        ("id", "requirement_id", "arrival_date", "qty_micro", "qty_rem", "qty_den", "origin_id"),
    ),
    (
        "batch_quantity_splits",
        "BatchQuantitySplits",
        (
            "id",
            "source_batch_id",
            "child_batch_id",
            "original_quantity",
            "split_quantity",
            "allocation_date",
            "created_at",
        ),
    ),
    # 渊源身份列建后不可改，唯一可改的是 instance_modified 由 0 单向置 1（wb_lineage_origin_no_update）。
    ("workbench_template_lineage", "WorkbenchTemplateLineageOrigins", ("instance_modified",)),
    # 正式计划归档由 ScheduleHistory 插入事件一次推进 schedule_history + schedule_references（见 _schedule_history_triggers）；
    # 撤出批次是独立事件，仅推进 schedule_history。
    ("schedule_history", "ScheduleBatchWithdrawals", ()),
    # 执行、外协、看板、校准、运行、试调
    # 报工身份列（编号、工序、所报任务与计划、来源、登记时刻）建后不可改（wb_execution_reports_identity_immutable），
    # 只监听当前修订带出的可变列。
    (
        "execution_ledger",
        "WorkbenchProductionReports",
        (
            "current_revision_ref",
            "revision_count",
            "voided",
            "actual_start",
            "actual_end",
            "completed_quantity",
            "effective_processing_hours",
            "actual_machine_ref",
            "actual_operator_ref",
            "remark",
            "current_local_operator",
            "current_declared_operator",
            "temporary_cover",
        ),
    ),
    ("execution_ledger", "WorkbenchProductionReportRevisions", ()),
    ("execution_ledger", "WorkbenchProductionReportVoids", ()),
    (
        "execution_ledger",
        "OperationExecutionStates",
        (
            "operation_ref",
            "active_report_count",
            "known_completed_quantity",
            "unknown_quantity_count",
            "internal_complete_flag",
            "external_complete_flag",
            "any_actual_end",
            "first_actual_start",
            "max_actual_end",
            "known_effective_hours_text",
            "unknown_hour_count",
        ),
    ),
    # 暂停记录只有关闭时刻与关闭方式可改（wb_op_exec_pauses_identity_immutable）。
    ("execution_ledger", "OperationExecutionPauses", ("closed_at", "closed_kind")),
    (
        "execution_ledger",
        "OperationFinishEstimates",
        ("operation_ref", "estimated_finish_at", "updated_at", "local_operator", "declared_operator", "request_key"),
    ),
    ("outsourcing", "WorkbenchOutsourcingMembers", ()),
    # 外协回执的对象、批次、供应商、来源与建立时刻建后不可改（wb_outsourcing_receipts_identity_immutable），
    # 只监听随最新事实更新的列。
    (
        "outsourcing",
        "WorkbenchOutsourcingReceipts",
        (
            "latest_fact_ref",
            "history_count",
            "sent",
            "planned",
            "returned",
            "confirmed_state",
            "declared_operator",
            "local_operator",
            "reason",
            "recorded_at",
            "returned_quantity",
            "last_arrival_at",
        ),
    ),
    ("outsourcing", "WorkbenchOutsourcingFacts", ()),
    # 处置状态的条目与来源建后不可改（wb_dashboard_state_identity），只监听处置修订、内容与更新时刻。
    ("dashboard_handling", "WorkbenchDashboardStates", ("revision", "handling_json", "updated_at")),
    ("dashboard_handling", "WorkbenchDashboardHistory", ()),
    # 运行子表与试调子表只在写各自父头（WorkbenchRunJobs / WorkbenchTrialDrafts / WorkbenchTrialScenarios）的同一事务里同步写入，
    # 由父头事件推进对应来源修订；不可变大 JSON 列不进入 AFTER UPDATE 监听。
    ("run_jobs", "WorkbenchRunJobs", ()),
    ("trial_records", "WorkbenchTrialDrafts", ("revision", "status", "updated_at")),
    ("trial_records", "WorkbenchTrialScenarios", ()),
)

SOURCE_REVISION_KEYS: Tuple[str, ...] = tuple(
    dict.fromkeys(
        [source_key for source_key, _table, _cols in _ORDINARY_SOURCE_TABLES]
        + [
            "schedule_history",
            "schedule_references",
        ]
    )
)


def _changed_predicate(columns: Tuple[str, ...]) -> str:
    return " OR ".join(f'OLD."{col}" IS NOT NEW."{col}"' for col in columns)


def _bump_sql(source_key: str) -> str:
    return f"UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = '{source_key}';"


# 表级 BEFORE DELETE 无条件 RAISE(ABORT) 的表（含只追加表）：永远不可能走到 AFTER DELETE。
_NO_DELETE_TABLES = frozenset(
    {
        "WorkbenchProductionReportRevisions",
        "WorkbenchProductionReportVoids",
        "WorkbenchOutsourcingMembers",
        "WorkbenchOutsourcingFacts",
        "WorkbenchDashboardHistory",
        "WorkbenchTrialScenarios",
        "ScheduleBatchWithdrawals",
        "WorkbenchTemplateLineageOrigins",
        "WorkbenchProductionReports",
        "WorkbenchOutsourcingReceipts",
        "WorkbenchDashboardStates",
        "WorkbenchRunJobs",
        "WorkbenchTrialDrafts",
        "OperationExecutionPauses",
    }
)


def _ordinary_triggers(source_key: str, table: str, columns: Tuple[str, ...]) -> Dict[str, str]:
    stem = "wb_src_rev_" + table.lower()
    bump = _bump_sql(source_key)
    triggers = {
        stem + "_insert": f'CREATE TRIGGER {stem}_insert AFTER INSERT ON "{table}" BEGIN {bump} END',
    }
    if columns:
        changed = _changed_predicate(columns)
        triggers[stem + "_update"] = (
            f'CREATE TRIGGER {stem}_update AFTER UPDATE ON "{table}" WHEN {changed} BEGIN {bump} END'
        )
    if table not in _NO_DELETE_TABLES:
        triggers[stem + "_delete"] = f'CREATE TRIGGER {stem}_delete AFTER DELETE ON "{table}" BEGIN {bump} END'
    return triggers


def _schedule_history_triggers() -> Dict[str, str]:
    bump = (
        "UPDATE WorkbenchSourceRevisions SET revision = revision + 1 "
        "WHERE source_key IN ('schedule_history', 'schedule_references');"
    )
    return {
        "wb_src_rev_schedulehistory_insert": f'CREATE TRIGGER wb_src_rev_schedulehistory_insert AFTER INSERT ON "ScheduleHistory" BEGIN {bump} END',
    }


def source_revisions_objects() -> Dict[str, str]:
    objects: Dict[str, str] = {
        SOURCE_REVISIONS_TABLE: """CREATE TABLE WorkbenchSourceRevisions (
        source_key TEXT PRIMARY KEY NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1 CHECK(typeof(revision) = 'integer' AND revision >= 1)
    )""",
    }
    for source_key, table, columns in _ORDINARY_SOURCE_TABLES:
        objects.update(_ordinary_triggers(source_key, table, columns))
    objects.update(_schedule_history_triggers())
    return objects


def source_revisions_initialization_sql() -> str:
    values = ", ".join(f"('{key}', 1)" for key in SOURCE_REVISION_KEYS)
    return "INSERT INTO WorkbenchSourceRevisions(source_key, revision) VALUES " + values + ";"


def select_source_revisions(conn, keys: Tuple[str, ...]) -> Dict[str, int]:
    """Stored revisions of these distinct source keys; keys without a row are absent from the result."""
    placeholders = ",".join("?" for _ in keys)
    rows = conn.execute(
        "SELECT source_key, revision FROM WorkbenchSourceRevisions WHERE source_key IN (" + placeholders + ")",
        keys,
    ).fetchall()
    return {row[0]: row[1] for row in rows}


def source_revisions_contract_issues(structure: SchemaStructure) -> List[str]:
    issues = contract_issues_for(
        structure,
        declared_objects(source_revisions_objects, canonical_sql),
        canonical=canonical_sql,
        missing_prefix="missing_workbench_source_revisions: ",
        invalid_prefix="bad_workbench_source_revisions: ",
    )
    if not issues:
        existing = {
            row[0] for row in structure.conn.execute("SELECT source_key FROM WorkbenchSourceRevisions").fetchall()
        }
        if any(key not in existing for key in SOURCE_REVISION_KEYS):
            issues.append("missing_workbench_source_revisions_seed")
    return issues
