"""Unified source revision sets and single-query reader for workbench snapshots."""

from __future__ import annotations

from typing import TYPE_CHECKING, Dict, Iterable, List, Tuple

from core.infrastructure.workbench_source_revisions_schema import select_source_revisions
from data.repositories.workbench_resource_table_repo import select_resource_source_revisions

if TYPE_CHECKING:
    import sqlite3


def _unique_keys(*groups: Iterable[str]) -> Tuple[str, ...]:
    merged: List[str] = []
    for group in groups:
        merged.extend(group)
    return tuple(dict.fromkeys(merged))


# 批次领域：依赖 schedule_references 与 schedule_history（正式发布推进两者，撤批仅推进 schedule_history）；
# 读到的身份（批次、零件、模板工序、外协组、设备、人员、供应商、工种、物料及批次工序）均由
# 对应主表触发器同语句维护，不绑全域身份表、命令回执与未读的设备组/班次/工种政策表。
BATCH_SOURCE_KEYS: Tuple[str, ...] = (
    "batches",
    "batch_operations",
    "batch_external_contexts",
    "batch_materials",
    "batch_material_stages",
    "batch_material_arrivals",
    "batch_quantity_splits",
    "parts",
    "part_operations",
    "external_groups",
    "materials",
    "machines",
    "machine_op_types",
    "operators",
    "operator_machines",
    "operator_skills",
    "op_types",
    "suppliers",
    "workbench_supplier_op_types",
    "workbench_operator_profiles",
    "workbench_template_lineage",
    "outsourcing",
    "execution_ledger",
    "schedule_references",
    "schedule_history",
)

# 工艺共享字典：只绑工艺实际读取的目录——工种、供应商及其可做工种、工种政策（工种、供应商的身份变化也推进这两项）。
# 工艺不读设备、人员、班次，这些变化不让工艺读快照过期。单零件作用域时与目标零件闭包组合，
# 不含 parts/part_operations/external_groups/workbench_entity_refs，以免被无关零件修改污染。
PROCESS_SHARED_DICTIONARY_KEYS: Tuple[str, ...] = (
    "op_types",
    "suppliers",
    "workbench_supplier_op_types",
    "workbench_op_type_policies",
)

# 工艺全量作用域：共享字典加模板与批次引用。工艺读到的身份（零件、模板工序、外协组、工种、供应商、批次）都由各自
# 主表的触发器维护，增删改同时推进对应主表的修订，所以不绑全域身份表：设备、人员改名不让工艺读快照过期。
PROCESS_SOURCE_KEYS: Tuple[str, ...] = _unique_keys(
    PROCESS_SHARED_DICTIONARY_KEYS,
    (
        "parts",
        "part_operations",
        "external_groups",
        "batches",
        "batch_operations",
        "batch_external_contexts",
        "workbench_template_lineage",
    ),
)

# 工艺空选工种批量匹配（refs=[]）：仅绑模板与工种/供应商目录修订，不绑批次侧表与工种合并政策原行；
# 修改无关批次交期/备注或未改变实际合并段的默认策略不会使批量补绑确认报 409 stale_write，
# 实际成组段变化则由确认重算后的补绑依据（basis）对比拦截。
PROCESS_OP_TYPE_MATCH_SOURCE_KEYS: Tuple[str, ...] = (
    "parts",
    "part_operations",
    "external_groups",
    "op_types",
    "suppliers",
    "workbench_supplier_op_types",
)

# 工种批量匹配确认的内部域修订：在预览全选指纹之上补入工种默认合并策略，防止确认读后策略变更导致按过时策略落库；
# 预览票全选指纹仍用 PROCESS_OP_TYPE_MATCH_SOURCE_KEYS，保孤立外协策略变更不误拒。
PROCESS_OP_TYPE_MATCH_CONFIRM_SOURCE_KEYS: Tuple[str, ...] = PROCESS_OP_TYPE_MATCH_SOURCE_KEYS + (
    "workbench_op_type_policies",
)

# 物料领域：只绑物料列表、明细、列筛选、批删预检与文件导出实际读取的物料主表与批次物料需求表；
# 物料身份由物料主表触发器同语句维护，不绑全域身份表与未读的批次、零件、分期、到料记录。
MATERIAL_SOURCE_KEYS: Tuple[str, ...] = (
    "materials",
    "batch_materials",
)

# 资源领域：按资源子类精确绑定各自列表、明细、列筛选、批删预检与文件导出实际读取的表；
# 各资源读到的身份均由对应主表触发器同语句维护，不绑全域身份表。设备与人员列表/详情仅统计停机与个人日历条数，
# 在单次查询中按资源前导索引聚合非零计数，修改停机备注或个人日历备注/时段不使对应列表读票失效。
RESOURCE_SOURCE_KEYS_BY_KIND: Dict[str, Tuple[str, ...]] = {
    "machine": (
        "machines",
        "machine_op_types",
        "op_types",
        "workbench_machine_groups",
        "workbench_machine_group_members",
        "operator_machines",
        "batch_operations",
        "schedule_references",
        "execution_ledger",
    ),
    "operator": (
        "operators",
        "workbench_operator_profiles",
        "operator_skills",
        "operator_machines",
        "machines",
        "op_types",
        "workbench_shift_profiles",
        "workbench_shift_pattern_days",
        "batch_operations",
        "schedule_references",
        "execution_ledger",
    ),
    "supplier": (
        "suppliers",
        "workbench_supplier_op_types",
        "op_types",
        "part_operations",
        "batch_operations",
        "external_groups",
    ),
    "op_type": (
        "op_types",
        "workbench_op_type_policies",
        "machines",
        "machine_op_types",
        "operators",
        "workbench_operator_profiles",
        "operator_skills",
        "operator_machines",
        "suppliers",
        "workbench_supplier_op_types",
        "part_operations",
        "batch_operations",
    ),
    "machine_group": (
        "workbench_machine_groups",
        "workbench_machine_group_members",
    ),
    "shift_profile": (
        "workbench_shift_profiles",
        "workbench_shift_pattern_days",
        "workbench_operator_profiles",
    ),
}

# 工种关联查询：按 relation 精确绑定该关联实际读取的资料表；读到的资源身份都由各自主表的触发器维护并同步推进主表修订，
# 不绑全域身份表，也不绑其他关联类型的表、工种外协政策、默认工作时段、个人日历、停机、设备组、班次模板、批次与计划。
RESOURCE_RELATION_SOURCE_KEYS_BY_RELATION: Dict[str, Tuple[str, ...]] = {
    "machines": ("op_types", "machines", "machine_op_types"),
    "operators": (
        "op_types",
        "machines",
        "machine_op_types",
        "operators",
        "operator_skills",
        "operator_machines",
        "workbench_operator_profiles",
    ),
    "suppliers": ("op_types", "suppliers", "workbench_supplier_op_types"),
}

# 日历与人员日历领域：全局日历只读 WorkCalendar 与默认工作时段；个人日历读快照单独绑定该人员自身的 identity+record，
# 来源修订仅绑 OperatorCalendar 与默认工作时段，不因无关人员增改或无关全局工作日改动导致月历读票误过期。
CALENDAR_SOURCE_KEYS: Tuple[str, ...] = (
    "work_calendar",
    "workbench_calendar_defaults",
)

# 全局工作日历写入确认（单日、范围、全局文件）：假期默认效率为静态常量（8000bp），与月历读取同源。
CALENDAR_WRITE_SOURCE_KEYS: Tuple[str, ...] = CALENDAR_SOURCE_KEYS

OPERATOR_CALENDAR_SOURCE_KEYS: Tuple[str, ...] = (
    "operator_calendar",
    "workbench_calendar_defaults",
)

# 个人日历文件导入确认：覆盖个人日历、人员主表与推动人员身份修订的档案/技能/设备授权三表；
# 个人文件不读全局默认工作时段，不强行绑定 workbench_calendar_defaults。
OPERATOR_CALENDAR_IMPORT_SOURCE_KEYS: Tuple[str, ...] = (
    "operator_calendar",
    "operators",
    "workbench_operator_profiles",
    "operator_skills",
    "operator_machines",
)

# 日历文件导出：全局日历导出只读 WorkCalendar，个人日历导出只读 OperatorCalendar 与 Operators。
CALENDAR_EXPORT_SOURCE_KEYS: Tuple[str, ...] = ("work_calendar",)

OPERATOR_CALENDAR_EXPORT_SOURCE_KEYS: Tuple[str, ...] = (
    "operator_calendar",
    "operators",
)

# 主数据总览领域：只绑总览整表读取的资料表（workbench_master_query_repo.MASTER_OVERVIEW_TABLES）。它读到的身份
# 都由这些主表的触发器维护，身份变化同时推进主表修订，所以不绑全域身份表；个人日历、班次逐日规则、日历默认值、
# 物料工序关联与数量拆分总览不读，它们的变化不让总览读快照过期。
MASTER_OVERVIEW_SOURCE_KEYS: Tuple[str, ...] = (
    "parts",
    "part_operations",
    "external_groups",
    "op_types",
    "machines",
    "machine_op_types",
    "operators",
    "operator_skills",
    "operator_machines",
    "materials",
    "suppliers",
    "work_calendar",
    "workbench_operator_profiles",
    "workbench_supplier_op_types",
    "workbench_machine_groups",
    "workbench_machine_group_members",
    "workbench_shift_profiles",
    "workbench_op_type_policies",
    "batches",
    "batch_materials",
    "batch_material_arrivals",
)

# 外协领域：只绑外协目标、回执列表、详情与历史实际读取的外协台账、批次、批次工序、零件与供应商主表；
# 关联身份与计划工序源引用分别由对应主表及 BatchOperations 触发器维护。
OUTSOURCING_SOURCE_KEYS: Tuple[str, ...] = (
    "outsourcing",
    "batches",
    "batch_operations",
    "parts",
    "suppliers",
)
# 外协目标查询额外读取批次冻结外协上下文（BatchExternalContexts），以同源交付合并段有效工艺周期。
OUTSOURCING_TARGET_SOURCE_KEYS: Tuple[str, ...] = OUTSOURCING_SOURCE_KEYS + ("batch_external_contexts",)
# 外协详情与历史另外并列读各成员在执行台账里的已报合格数量。
OUTSOURCING_DETAIL_SOURCE_KEYS: Tuple[str, ...] = OUTSOURCING_SOURCE_KEYS + ("execution_ledger",)

# 预检领域（覆盖 ProductionFactsCapture 读取的全部生产输入表；
# 严格不含 outsourcing、SystemConfig、run_jobs、trial_records、dashboard_handling）
PREFLIGHT_SOURCE_KEYS: Tuple[str, ...] = (
    "parts",
    "part_operations",
    "external_groups",
    "op_types",
    "machines",
    "machine_op_types",
    "machine_downtimes",
    "operators",
    "operator_skills",
    "operator_machines",
    "materials",
    "suppliers",
    "work_calendar",
    "operator_calendar",
    "workbench_operator_profiles",
    "workbench_supplier_op_types",
    "workbench_machine_groups",
    "workbench_machine_group_members",
    "workbench_shift_profiles",
    "workbench_shift_pattern_days",
    "workbench_calendar_defaults",
    "workbench_op_type_policies",
    "workbench_entity_refs",
    "batches",
    "batch_operations",
    "batch_external_contexts",
    "batch_materials",
    "batch_material_stages",
    "batch_material_arrivals",
    "batch_quantity_splits",
    "workbench_template_lineage",
    "schedule_history",
    "execution_ledger",
)

# 试调领域（PREFLIGHT_SOURCE_KEYS + trial_records + run_jobs）
TRIAL_SOURCE_KEYS: Tuple[str, ...] = _unique_keys(
    PREFLIGHT_SOURCE_KEYS,
    (
        "trial_records",
        "run_jobs",
    ),
)

# 试调目录：只读草稿与方案的头行，另带出草稿来源的计划版本号、候选序号与运行受理时间。来源在草稿准入前已写入，
# 之后不改不删（计划历史没有改删路径，候选与运行受理列由触发器锁定），所以只绑试调记录：正式计划发布、主数据与
# 现场改动都不让目录读票过期。
TRIAL_CATALOG_SOURCE_KEYS: Tuple[str, ...] = ("trial_records",)

# 计划目录：只读正式计划头行，只绑计划头行修订。
PLAN_CATALOG_SOURCE_KEYS: Tuple[str, ...] = ("schedule_history",)

# 计划领域（精确覆盖 /plans/<plan_ref>/{workspace,tasks,gantt-graph,capacity,baseline,export} 实际读取的表；
# 回看已发布版本只读这一版自有的排程行、冻结甘特分段、版本批头与待料工序（随 schedule_history 推进），不读活表批次、批次工序与报工台账；
# 读到的设备、人员与工种身份均由各自主表触发器同语句维护，不绑全域身份表，也不绑计划不读的物料、数量拆分、外协、报工台账、值班台与运行/试调表）
PLAN_SOURCE_KEYS: Tuple[str, ...] = (
    "schedule_history",
    "machines",
    "machine_op_types",
    "machine_downtimes",
    "operators",
    "operator_machines",
    "operator_skills",
    "op_types",
    "work_calendar",
    "operator_calendar",
    "workbench_operator_profiles",
    "workbench_shift_profiles",
    "workbench_shift_pattern_days",
    "workbench_calendar_defaults",
)

# 看板首屏领域（由 PREFLIGHT_SOURCE_KEYS 派生，显式补入看板在途外协所需的 outsourcing、
# 候选目录 run_jobs 与处置状态 dashboard_handling，不含试调记录与试调采用回执）
DASHBOARD_SOURCE_KEYS: Tuple[str, ...] = _unique_keys(
    PREFLIGHT_SOURCE_KEYS,
    (
        "outsourcing",
        "run_jobs",
        "dashboard_handling",
    ),
)

# 值班台独立分析领域：非 material 7 个分区只绑 17 个基础键，material 分区额外绑定待排物料需求、到料记录与物料档案；
# 读到的批次、物料、设备、人员身份均由各自主表触发器同语句维护，不绑全域身份表，也不绑候选目录 run_jobs、
# 处置状态 dashboard_handling、试调记录、工艺模板/工种政策/供应商/设备组/外协/校准表。
_DASHBOARD_ANALYSIS_BASE_SOURCE_KEYS: Tuple[str, ...] = (
    "schedule_history",
    "batches",
    "batch_operations",
    "machines",
    "machine_op_types",
    "machine_downtimes",
    "operators",
    "operator_machines",
    "operator_skills",
    "op_types",
    "work_calendar",
    "operator_calendar",
    "workbench_operator_profiles",
    "workbench_shift_profiles",
    "workbench_shift_pattern_days",
    "workbench_calendar_defaults",
    "execution_ledger",
)

_DASHBOARD_ANALYSIS_MATERIAL_SOURCE_KEYS: Tuple[str, ...] = _unique_keys(
    _DASHBOARD_ANALYSIS_BASE_SOURCE_KEYS,
    (
        "batch_materials",
        "batch_material_arrivals",
        "materials",
    ),
)


def dashboard_analysis_source_keys(section: str) -> Tuple[str, ...]:
    if section == "material":
        return _DASHBOARD_ANALYSIS_MATERIAL_SOURCE_KEYS
    return _DASHBOARD_ANALYSIS_BASE_SOURCE_KEYS


# 现场执行领域：只绑现场任务列表/详情/报工文件预检与导出真实读取的表（计划头行与归档行、批次与工序及
# 外协上下文、零件名称、设备及工种绑定、人员及技能/授权/档案、报工台账）；读到的批次、批次工序、设备、人员身份及报工回执各由
# 对应主表与台账修订覆盖，不绑运行任务、试调草稿、日历、停机、物料、供应商、外协与值班台。
EXECUTION_SOURCE_KEYS: Tuple[str, ...] = (
    "schedule_history",
    "batches",
    "batch_operations",
    "batch_external_contexts",
    "parts",
    "machines",
    "machine_op_types",
    "operators",
    "operator_skills",
    "operator_machines",
    "workbench_operator_profiles",
    "execution_ledger",
)

# 实际甘特与 CSV 导出领域：只绑实际甘特工作区与导出真实读取的表（计划头行与归档行、工序身份（由批次工序触发器维护，
# 随 batch_operations 推进）、设备、人员与报工台账）；批次号、零件、数量与工作量都取这一版排程行冻结的列，不读活表批次，
# 也不读零件名称、外协上下文与设备/人员技能档案，这些改动不让实际甘特与导出读票过期。
ACTUAL_GANTT_SOURCE_KEYS: Tuple[str, ...] = (
    "schedule_history",
    "batch_operations",
    "machines",
    "operators",
    "execution_ledger",
)

# 现场回看历史正式版本的页面票：列表、详情、普通导出与分次模板都按页面范围与这组键核对来票。那一版的任务、批次号、
# 零件与工作量都取版本归档冻结的列，页面另读的只有工序身份、设备人员名称与报工台账，正好是实际甘特那五组来源，
# 所以直接用同一组键。页面票只证明页面所见仍新鲜：同一读事务里另读的活表事实（归档详情为结案维护读的活工序行、
# 模板读的在用任务）不归页面票管，由各自的写票或一次性产物负责。查看当前正式计划仍绑 EXECUTION_SOURCE_KEYS。
ARCHIVED_FIELD_SOURCE_KEYS: Tuple[str, ...] = ACTUAL_GANTT_SOURCE_KEYS

# 各类报表共用的正式计划来源（正式发布与撤批均推进 schedule_history）；读到的设备、人员、批次身份都由各自主表的触发器维护，
# 身份变化同时推进主表修订，所以不绑全域身份表。
# 下面每类报表在此之上只加它实际读到的资料，不读的资料改动不让它的读快照过期。
_REPORT_PLAN_SOURCE_KEYS: Tuple[str, ...] = ("schedule_history",)
# 计划行与停机记录带出的设备、人员名称。
_REPORT_RESOURCE_NAME_KEYS: Tuple[str, ...] = ("machines", "operators")

# 现场分析与正式执行复盘：计划来源加批次、在用批次工序、设备人员名称与报工台账；不读日历、停机与其他资料。
REPORT_SOURCE_KEYS: Tuple[str, ...] = _unique_keys(
    _REPORT_PLAN_SOURCE_KEYS, ("batches", "batch_operations"), _REPORT_RESOURCE_NAME_KEYS, ("execution_ledger",)
)

# 超期清单：计划来源加批次（交期）、在用批次工序（同步维护工序永久编号与在用状态）与报工台账；不读设备人员名称、日历与停机。
OVERDUE_CATALOG_SOURCE_KEYS: Tuple[str, ...] = _unique_keys(
    _REPORT_PLAN_SOURCE_KEYS, ("batches", "batch_operations", "execution_ledger")
)

# 停机影响：计划来源（在用批次须先撤出推进 schedule_history 才能删除，无需再绑 batch_operations），
# 加有效停机与它带出的设备名称；不读人员、批次、日历与报工台账。
DOWNTIME_CATALOG_SOURCE_KEYS: Tuple[str, ...] = _unique_keys(
    _REPORT_PLAN_SOURCE_KEYS, ("machines", "machine_downtimes")
)

# 整窗占用率：只绑计划来源、设备人员名称、有效停机与逐资源日历；不读批次、批次工序与报工台账。
UTILIZATION_CATALOG_SOURCE_KEYS: Tuple[str, ...] = _unique_keys(
    _REPORT_PLAN_SOURCE_KEYS,
    _REPORT_RESOURCE_NAME_KEYS,
    (
        "machine_downtimes",
        "work_calendar",
        "operator_calendar",
        "workbench_operator_profiles",
        "workbench_shift_profiles",
        "workbench_shift_pattern_days",
        "workbench_calendar_defaults",
    ),
)

# 校准领域：只绑校准列表、明细与导出实际读取的表——模板（零件、模板工序）、批次与批次工序、模板来源，以及报工台账
# （报工、更正、撤销与执行状态）。读到的零件、模板工序与工序身份都由各自主表（零件、模板工序、批次工序）的触发器维护，
# 身份变化同时推进主表修订，所以不绑全域身份表；校准不读计划、工种、外协组与
# 采用记录，正式计划发布和设备、人员、物料的改动都不让校准读快照过期。
CALIBRATION_SOURCE_KEYS: Tuple[str, ...] = (
    "parts",
    "part_operations",
    "batches",
    "batch_operations",
    "workbench_template_lineage",
    "execution_ledger",
)


def read_source_revisions(conn: sqlite3.Connection, keys: Tuple[str, ...]) -> Dict[str, int]:
    return select_source_revisions(conn, keys)


def read_resource_source_revisions(conn: sqlite3.Connection, kind: str) -> Dict[str, int]:
    keys = RESOURCE_SOURCE_KEYS_BY_KIND[kind]
    if kind in ("machine", "operator"):
        return select_resource_source_revisions(conn, keys, kind)
    return read_source_revisions(conn, keys)
