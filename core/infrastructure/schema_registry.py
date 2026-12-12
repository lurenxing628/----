"""当前 Schema 的唯一登记处：每个 DDL 模块按建库顺序在这里登记一次。

一条登记是一个 DDL 模块的两半：``objects`` 交出它拥有的对象 DDL，``contract_issues`` 核对现库里这些对象是否与声明
一致。schema.sql 生成（``tools.generate_schema_sql``）按登记顺序建库、执行种子行，启动与恢复校验
（``migration_state.ensure_current_schema_contract``）按同一张表核对结构；新增 DDL 模块只在这里登记一行。
"""

from __future__ import annotations

from typing import Callable, Dict, List, NamedTuple, Optional, Set, Tuple

from .batch_external_context_schema import objects as batch_external_context_objects
from .calendar_periods_schema import objects as calendar_periods_objects
from .core_schema import core_objects
from .efficiency_indexes_schema import objects as efficiency_index_objects
from .machine_capabilities_schema import objects as machine_capabilities_objects
from .material_stages_schema import objects as material_stages_objects
from .schedule_version_archive_schema import schedule_version_archive_objects
from .schema_structure import SchemaStructure, contract_issues_for, declared_objects
from .single_pass_indexes_schema import objects as single_pass_index_objects
from .workbench_calibration_adoption_schema import objects as calibration_adoption_objects
from .workbench_dashboard_schema import workbench_dashboard_objects
from .workbench_execution_ledger_schema import (
    execution_ledger_contract_issues,
    execution_ledger_initialization_sql,
    execution_ledger_objects,
)
from .workbench_execution_progress_schema import execution_progress_objects
from .workbench_execution_void_schema import execution_void_objects
from .workbench_history_schema import workbench_history_objects
from .workbench_metadata_schema import canonical_sql, metadata_objects
from .workbench_outsourcing_schema import workbench_outsourcing_objects
from .workbench_plan_identity_schema import plan_identity_objects
from .workbench_plan_impacts_schema import plan_impacts_objects
from .workbench_process_schema import process_objects
from .workbench_resource_schema import resource_objects
from .workbench_run_read_model_schema import objects as run_read_model_objects
from .workbench_run_schema import workbench_run_objects
from .workbench_source_revisions_schema import (
    source_revisions_contract_issues,
    source_revisions_initialization_sql,
    source_revisions_objects,
)
from .workbench_template_lineage_schema import template_lineage_objects
from .workbench_trial_schema import workbench_trial_objects


class SchemaModule(NamedTuple):
    """一个 DDL 模块的登记：它拥有的对象 DDL、对现库这些对象的结构核对，以及可选的新库种子语句。"""

    objects: Callable[[], Dict[str, str]]
    contract_issues: Callable[[SchemaStructure], List[str]]
    seed_sql: Optional[Callable[[], str]] = None


SCHEMA_VERSION_DDL = """CREATE TABLE SchemaVersion (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    version     INTEGER NOT NULL,
    updated_at  DATETIME DEFAULT CURRENT_TIMESTAMP
)"""


def schema_version_objects() -> Dict[str, str]:
    return {"SchemaVersion": SCHEMA_VERSION_DDL}


def _ddl_module(
    objects_fn: Callable[[], Dict[str, str]],
    missing_prefix: str,
    invalid_prefix: str,
) -> SchemaModule:
    def check(structure: SchemaStructure) -> List[str]:
        return contract_issues_for(
            structure,
            declared_objects(objects_fn, canonical_sql),
            canonical=canonical_sql,
            missing_prefix=missing_prefix,
            invalid_prefix=invalid_prefix,
        )

    return SchemaModule(objects_fn, check)


# 顺序即建库顺序：SchemaVersion 与核心被引用表先建，性能索引建在全部表之后。
_MODULES: Tuple[SchemaModule, ...] = (
    _ddl_module(schema_version_objects, "missing_schema_version: ", "bad_schema_version: "),
    _ddl_module(core_objects, "missing_core_schema: ", "bad_core_schema: "),
    _ddl_module(metadata_objects, "missing_workbench_metadata: ", "bad_workbench_metadata: "),
    _ddl_module(resource_objects, "missing_workbench_resource: ", "bad_workbench_resource: "),
    _ddl_module(process_objects, "missing_workbench_process: ", "bad_workbench_process: "),
    _ddl_module(plan_identity_objects, "missing_workbench_plan_identity: ", "bad_workbench_plan_identity: "),
    _ddl_module(schedule_version_archive_objects, "missing_schedule_version_archive:", "invalid_schedule_version_archive:"),
    # 执行台账与来源修订的核对还读各自的时钟或种子行。
    SchemaModule(execution_ledger_objects, execution_ledger_contract_issues, execution_ledger_initialization_sql),
    _ddl_module(execution_void_objects, "missing_execution_void:", "invalid_execution_void:"),
    _ddl_module(execution_progress_objects, "missing_execution_progress:", "invalid_execution_progress:"),
    _ddl_module(workbench_run_objects, "missing_run_schema:", "invalid_run_schema:"),
    _ddl_module(run_read_model_objects, "missing_run_read_model:", "invalid_run_read_model:"),
    _ddl_module(plan_impacts_objects, "missing_plan_impacts:", "invalid_plan_impacts:"),
    _ddl_module(template_lineage_objects, "missing_template_lineage:", "invalid_template_lineage:"),
    _ddl_module(workbench_trial_objects, "missing_trial_schema:", "invalid_trial_schema:"),
    _ddl_module(workbench_history_objects, "missing_history_schema:", "invalid_history_schema:"),
    _ddl_module(calibration_adoption_objects, "missing_calibration_adoption:", "invalid_calibration_adoption:"),
    _ddl_module(workbench_outsourcing_objects, "missing_outsourcing_schema:", "invalid_outsourcing_schema:"),
    _ddl_module(workbench_dashboard_objects, "missing_dashboard_schema:", "invalid_dashboard_schema:"),
    _ddl_module(batch_external_context_objects, "missing_batch_external_context:", "invalid_batch_external_context:"),
    _ddl_module(calendar_periods_objects, "missing_calendar_periods:", "invalid_calendar_periods:"),
    _ddl_module(machine_capabilities_objects, "missing_machine_capabilities:", "invalid_machine_capabilities:"),
    _ddl_module(material_stages_objects, "missing_material_stages:", "invalid_material_stages:"),
    SchemaModule(source_revisions_objects, source_revisions_contract_issues, source_revisions_initialization_sql),
    _ddl_module(single_pass_index_objects, "bad_index: ", "bad_index: "),
    _ddl_module(efficiency_index_objects, "bad_index: ", "bad_index: "),
)

DDL_SOURCES: Tuple[Callable[[], Dict[str, str]], ...] = tuple(module.objects for module in _MODULES)
# 新库种子行：直接从 _MODULES 派生，放在全部 DDL 之后执行（引用的表此时都已存在；时钟表仅保留 UPDATE 触发器，无 INSERT 触发器，种子 INSERT 不触发推进）。
SEED_STATEMENT_SOURCES: Tuple[Callable[[], str], ...] = tuple(
    module.seed_sql for module in _MODULES if module.seed_sql is not None
)


def schema_contract_issues(structure: SchemaStructure) -> List[str]:
    """``structure`` 所在库是否满足当前版本的结构契约：每个登记模块按 ``(type, name)`` 核对自己的对象，并共用同一份
    缓存声明反向核查是否存在未声明的多余表、索引、触发器或视图。生产里只在启动校验与恢复前的备份源准入这两个边界调用，
    日常事务不核 DDL。"""
    issues: List[str] = []
    declared: Set[Tuple[str, str]] = set()
    for module in _MODULES:
        issues.extend(module.contract_issues(structure))
        declared.update(
            (obj_type, name)
            for obj_type, name, _sql in declared_objects(module.objects, canonical_sql)
        )
    unexpected = sorted(structure.user_object_keys() - declared)
    issues.extend(f"unexpected_schema_object: {obj_type}:{name}" for obj_type, name in unexpected)
    return issues
