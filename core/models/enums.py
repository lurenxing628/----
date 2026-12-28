"""存储枚举的唯一事实源：值域、中文叫法、业务顺序，以及 DDL 引用的 CHECK 片段。

DDL 模块用 ``enum_check`` / ``nullable_enum_check`` 生成值域约束，写入口准入、排序和显示都从这里取值，
不在别处另写一份值域元组或标签表。导入文件的表头和填写叫法由各文件模块定义（多数直接取这里的叫法），这里不收别名。
存储微秒、存储计数与存储正整数序号这三类整数列的 CHECK 片段（``time_us_check`` / ``nullable_time_us_check`` / ``count_check`` /
``nullable_count_check`` / ``positive_count_check`` / ``nullable_positive_count_check``），以及工时与外协周期微秒、带符号时长微秒和日历
万分比效率的值域与 CHECK 片段（``demand_us_check`` / ``external_cycle_us_check`` / ``nullable_signed_span_us_check`` /
``efficiency_bp_check`` 等）也在这里生成。
"""

from __future__ import annotations

from enum import Enum
from typing import Iterable

from core.models.exact_qty import DEN_MAX, MICRO_MAX
from core.shared.strict_parse import EXTERNAL_DAYS_MAX, JS_SAFE_INT_MAX, TIME_US_MAX, TIME_US_MIN


class YesNo(str, Enum):
    YES = "yes"
    NO = "no"


class SortStrategy(Enum):
    """排产配置 ``sort_strategy`` 的取值。不混入 str：公开出口必须显式写 ``.value``，漏写时序列化直接报错。"""

    PRIORITY_FIRST = "priority_first"
    DUE_DATE_FIRST = "due_date_first"
    WEIGHTED = "weighted"
    FIFO = "fifo"


class OperatorStatus(str, Enum):
    ACTIVE = "active"
    INACTIVE = "inactive"


class MachineStatus(str, Enum):
    ACTIVE = "active"
    INACTIVE = "inactive"
    MAINTAIN = "maintain"


class SupplierStatus(str, Enum):
    ACTIVE = "active"
    INACTIVE = "inactive"


class MaterialStatus(str, Enum):
    ACTIVE = "active"
    INACTIVE = "inactive"


class MachineGroupStatus(str, Enum):
    ACTIVE = "active"
    INACTIVE = "inactive"


class ShiftProfileStatus(str, Enum):
    ACTIVE = "active"
    INACTIVE = "inactive"


class OperatorInactiveReason(str, Enum):
    LEAVE = "leave"
    DISABLED = "disabled"


class SupplierInactiveReason(str, Enum):
    PENDING_REVIEW = "pending_review"
    DISABLED = "disabled"


class SourceType(str, Enum):
    INTERNAL = "internal"
    EXTERNAL = "external"


class OperationSetupState(str, Enum):
    PENDING = "pending"
    RETAINED_IN_EXECUTION = "retained_in_execution"
    ALREADY_COMPLETED = "already_completed"
    EXTERNAL = "external"
    UNKNOWN = "unknown"


class OperationRequirementRole(str, Enum):
    NEW_SCHEDULE = "new_schedule"
    RETAINED = "retained"
    EXECUTION = "execution"
    COMPLETED = "completed"
    NOT_SCHEDULED = "not_scheduled"


class OperationQuantityBasis(str, Enum):
    BATCH = "batch"
    UNKNOWN = "unknown"


class OpTypeCategory(str, Enum):
    INTERNAL = "internal"
    EXTERNAL = "external"
    BOTH = "both"


class BatchStatus(str, Enum):
    """批次执行进度：只由报工台账归约，不存库。"""

    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"


class BatchPriority(str, Enum):
    NORMAL = "normal"
    URGENT = "urgent"
    CRITICAL = "critical"


class DueState(str, Enum):
    SPECIFIED = "specified"
    UNSPECIFIED = "unspecified"
    INVALID = "invalid"


class DeliveryRisk(str, Enum):
    OVERDUE = "overdue"
    ON_TIME = "on_time"
    UNKNOWN = "unknown"
    NOT_APPLICABLE = "not_applicable"


class DeliveryCompletionState(str, Enum):
    COMPLETE = "complete"
    DEFERRED = "deferred"
    INCOMPLETE = "incomplete"
    UNKNOWN = "unknown"


class ReadyStatus(str, Enum):
    YES = "yes"
    NO = "no"
    PARTIAL = "partial"


class CalendarDayType(str, Enum):
    WORKDAY = "workday"
    WEEKEND = "weekend"
    HOLIDAY = "holiday"


class MergeMode(str, Enum):
    SEPARATE = "separate"
    MERGED = "merged"


class BatchExternalContextOrigin(str, Enum):
    TEMPLATE_COPY = "template_copy"
    INSTANCE_COPY = "instance_copy"


class PartOperationStatus(str, Enum):
    ACTIVE = "active"
    DELETED = "deleted"


class MachineDowntimeStatus(str, Enum):
    ACTIVE = "active"
    CANCELLED = "cancelled"


class MachineDowntimeReason(str, Enum):
    MAINTENANCE = "maintenance"
    BREAKDOWN = "breakdown"
    POWER = "power"
    TOOLING = "tooling"
    OTHER = "other"


class SkillLevel(str, Enum):
    BEGINNER = "beginner"
    NORMAL = "normal"
    EXPERT = "expert"


# ============================================================
# 存储值域：DDL 的 CHECK 片段与写入口准入共用这一份
# ============================================================

YESNO_VALUES = tuple(m.value for m in YesNo)

OPERATOR_STATUS_VALUES = tuple(m.value for m in OperatorStatus)
MACHINE_STATUS_VALUES = tuple(m.value for m in MachineStatus)

SUPPLIER_STATUS_VALUES = tuple(m.value for m in SupplierStatus)
MATERIAL_STATUS_VALUES = tuple(m.value for m in MaterialStatus)
MACHINE_GROUP_STATUS_VALUES = tuple(m.value for m in MachineGroupStatus)
SHIFT_PROFILE_STATUS_VALUES = tuple(m.value for m in ShiftProfileStatus)
OPERATOR_INACTIVE_REASON_VALUES = tuple(m.value for m in OperatorInactiveReason)
SUPPLIER_INACTIVE_REASON_VALUES = tuple(m.value for m in SupplierInactiveReason)
SOURCE_TYPE_VALUES = tuple(m.value for m in SourceType)
OP_TYPE_CATEGORY_VALUES = tuple(m.value for m in OpTypeCategory)
SKILL_LEVEL_VALUES = tuple(m.value for m in SkillLevel)

BATCH_STATUS_VALUES = tuple(m.value for m in BatchStatus)
BATCH_PRIORITY_VALUES = tuple(m.value for m in BatchPriority)
READY_STATUS_VALUES = tuple(m.value for m in ReadyStatus)

#: 日历只存工作日和假期；周末按假期存。
CALENDAR_DAY_TYPE_STORED_VALUES = (CalendarDayType.WORKDAY.value, CalendarDayType.HOLIDAY.value)
MERGE_MODE_VALUES = tuple(m.value for m in MergeMode)
BATCH_EXTERNAL_CONTEXT_ORIGIN_VALUES = tuple(m.value for m in BatchExternalContextOrigin)

PART_OPERATION_STATUS_VALUES = tuple(m.value for m in PartOperationStatus)
MACHINE_DOWNTIME_STATUS_VALUES = tuple(m.value for m in MachineDowntimeStatus)
MACHINE_DOWNTIME_REASON_VALUES = tuple(m.value for m in MachineDowntimeReason)


# ============================================================
# 中文叫法：后端出口与导出文件只用这一份
# ============================================================

#: 资源公开状态（存储 status 加停用原因推出）的叫法；“可用”在各页另有叫法，见 RESOURCE_ACTIVE_LABELS。
RESOURCE_STATUS_LABELS = {
    "active": "可用",
    "maintain": "停机",
    "leave": "请假",
    "pending_review": "待复核",
    "inactive": "停用",
}
RESOURCE_ACTIVE_LABELS = {
    "machine": "可用",
    "operator": "在岗",
    "supplier": "启用",
    "material": "启用",
    "machine_group": "启用",
    "shift_profile": "启用",
}
SOURCE_TYPE_LABELS = {SourceType.INTERNAL.value: "自制", SourceType.EXTERNAL.value: "外协"}
OP_TYPE_CATEGORY_LABELS = {
    OpTypeCategory.INTERNAL.value: "自制",
    OpTypeCategory.EXTERNAL.value: "外协",
    OpTypeCategory.BOTH.value: "自制和外协都可",
}
MERGE_MODE_LABELS = {MergeMode.SEPARATE.value: "分别设置", MergeMode.MERGED.value: "合并设置"}
BATCH_PRIORITY_LABELS = {
    BatchPriority.NORMAL.value: "普通",
    BatchPriority.URGENT.value: "急件",
    BatchPriority.CRITICAL.value: "特急",
}
READY_STATUS_LABELS = {
    ReadyStatus.YES.value: "齐套",
    ReadyStatus.PARTIAL.value: "部分齐套",
    ReadyStatus.NO.value: "未齐套",
}
BATCH_STATUS_LABELS = {
    BatchStatus.PENDING.value: "未开工",
    BatchStatus.PROCESSING.value: "加工中",
    BatchStatus.COMPLETED.value: "已完成",
}
SKILL_LEVEL_LABELS = {
    SkillLevel.BEGINNER.value: "初级",
    SkillLevel.NORMAL.value: "普通",
    SkillLevel.EXPERT.value: "熟练",
}
YES_NO_LABELS = {YesNo.YES.value: "是", YesNo.NO.value: "否"}
MACHINE_DOWNTIME_REASON_LABELS = {
    MachineDowntimeReason.MAINTENANCE.value: "计划维护",
    MachineDowntimeReason.BREAKDOWN.value: "故障停机",
    MachineDowntimeReason.POWER.value: "停电/能耗",
    MachineDowntimeReason.TOOLING.value: "换刀/工装",
    MachineDowntimeReason.OTHER.value: "其他",
}


# ============================================================
# 业务顺序：SQL 排序与 Python 排序都按同一份序号，序号小的在前
# ============================================================

#: 能用的在前，停机、请假、待复核这类暂时用不了的并列居中，停用在后。
RESOURCE_STATUS_RANKS = {"active": 0, "maintain": 1, "leave": 1, "pending_review": 1, "inactive": 2}
#: 越急越靠前；排产规则与列表排序共用。
BATCH_PRIORITY_RANKS = {BatchPriority.CRITICAL.value: 0, BatchPriority.URGENT.value: 1, BatchPriority.NORMAL.value: 2}
#: 齐套的在前，未齐套在后。
READY_STATUS_RANKS = {ReadyStatus.YES.value: 0, ReadyStatus.PARTIAL.value: 1, ReadyStatus.NO.value: 2}
#: 按执行进度先后：未开工、加工中、已完成。
BATCH_STATUS_RANKS = {status.value: rank for rank, status in enumerate(BatchStatus)}
#: 熟练的在前；排产挑人与列表排序共用。
SKILL_LEVEL_RANKS = {SkillLevel.EXPERT.value: 0, SkillLevel.NORMAL.value: 1, SkillLevel.BEGINNER.value: 2}


# ============================================================
# DDL 值域约束片段
# ============================================================


def _sql_literals(values: Iterable[str]) -> str:
    return ", ".join("'" + value + "'" for value in values)


def enum_check(column: str, values: Iterable[str]) -> str:
    """必填枚举列的约束：``CHECK(column IN (...))``，列本身另写 ``NOT NULL``。"""
    return "CHECK(" + column + " IN (" + _sql_literals(values) + "))"


def nullable_enum_check(column: str, values: Iterable[str]) -> str:
    """合法可空枚举列的约束：``CHECK(column IS NULL OR column IN (...))``。"""
    return "CHECK(" + column + " IS NULL OR " + column + " IN (" + _sql_literals(values) + "))"


# 存储整数列的值域：INTEGER 亲和存得下 REAL、非数字文本和超出 int64 的数，只有 typeof 加范围才把列定型。
# 范围取 strict_parse 的同一规则：时间微秒（local_datetime.datetime_to_us 写入）是 datetime 能表示的范围，
# 负数、零、超过 2**53-1 都是正常时刻；单条计数是 0..2**53-1。读侧因此直接用库里的值。


def _integer_between(column: str, low: int, high: int) -> str:
    return "typeof(" + column + ") = 'integer' AND " + column + " BETWEEN " + str(low) + " AND " + str(high)


def time_us_check(column: str) -> str:
    """必填时间微秒列的约束，列本身另写 ``NOT NULL``。"""
    return "CHECK(" + _integer_between(column, TIME_US_MIN, TIME_US_MAX) + ")"


def nullable_time_us_check(column: str) -> str:
    """合法可空时间微秒列的约束：``NULL`` 或同一值域。"""
    return "CHECK(" + column + " IS NULL OR (" + _integer_between(column, TIME_US_MIN, TIME_US_MAX) + "))"


def count_check(column: str) -> str:
    """必填单条计数列的约束，列本身另写 ``NOT NULL``。"""
    return "CHECK(" + _integer_between(column, 0, JS_SAFE_INT_MAX) + ")"


# 工时、外协周期与带符号时长都存整数微秒，日历效率存万分比整数；值域在这里定一份，DDL 片段与 core.models.duration 的
# 准入共用。单字段工时与单道工序总需求不超过 DEMAND_US_MAX（250,000 小时），使 W_us × 10000 ≤ 9e18 < 2**63-1，
# 日历推进按 W_us × EFFICIENCY_BP 的整数积不会溢出 int64；外协周期 1 微秒到 36500 天；效率 1..20000（0.01%..200%）。
DEMAND_US_MAX = 900_000_000_000_000
EXTERNAL_CYCLE_US_MAX = EXTERNAL_DAYS_MAX * 86_400_000_000
EFFICIENCY_BP_MIN = 1
EFFICIENCY_BP_MAX = 20000
SIGNED_SPAN_US_MAX = TIME_US_MAX - TIME_US_MIN


def demand_us_check(column: str) -> str:
    """必填工时微秒列的约束（``0..DEMAND_US_MAX``），列本身另写 ``NOT NULL``。"""
    return "CHECK(" + _integer_between(column, 0, DEMAND_US_MAX) + ")"


def nullable_demand_us_check(column: str) -> str:
    """可空工时微秒列（换型/单件工时、所需工时）的约束：``NULL`` 或同一值域。"""
    return "CHECK(" + column + " IS NULL OR (" + _integer_between(column, 0, DEMAND_US_MAX) + "))"


def external_cycle_us_check(column: str) -> str:
    """必填外协周期微秒列的约束（``1..EXTERNAL_CYCLE_US_MAX``），列本身另写 ``NOT NULL``。"""
    return "CHECK(" + _integer_between(column, 1, EXTERNAL_CYCLE_US_MAX) + ")"


def nullable_external_cycle_us_check(column: str) -> str:
    """可空外协周期微秒列的约束：``NULL``（还没设周期）或同一值域。"""
    return "CHECK(" + column + " IS NULL OR (" + _integer_between(column, 1, EXTERNAL_CYCLE_US_MAX) + "))"


def nullable_signed_span_us_check(column: str) -> str:
    """可空带符号时长微秒列（影响账单的推移量与余量）的约束：``NULL`` 或两个合法时刻之差的范围。"""
    return (
        "CHECK(" + column + " IS NULL OR (" + _integer_between(column, -SIGNED_SPAN_US_MAX, SIGNED_SPAN_US_MAX) + "))"
    )


def efficiency_bp_check(column: str) -> str:
    """必填日历效率万分比列的约束（``1..20000``），列本身另写 ``NOT NULL``。"""
    return "CHECK(" + _integer_between(column, EFFICIENCY_BP_MIN, EFFICIENCY_BP_MAX) + ")"


# ============================================================
# 0/1 标志、业务编号、班次轮换区间与物料数量：DDL 片段与归档准入共用这一份
# ============================================================

#: 存储 0/1 标志（是否有效、是否休息日、是否已登记技能这类）的值域。
FLAG_VALUES = (0, 1)

#: Python 3.8 ``str.isspace()`` 的精确 29 个空白码点，供业务编号首尾禁空白与必填非空白文本约束共用。
PYTHON38_ISSPACE_CODEPOINTS = (
    9,
    10,
    11,
    12,
    13,
    28,
    29,
    30,
    31,
    32,
    133,
    160,
    5760,
    8192,
    8193,
    8194,
    8195,
    8196,
    8197,
    8198,
    8199,
    8200,
    8201,
    8202,
    8232,
    8233,
    8239,
    8287,
    12288,
)
_ISSPACE_CHAR_SQL = "char(" + ", ".join(str(cp) for cp in PYTHON38_ISSPACE_CODEPOINTS) + ")"

#: 班次轮换周期 1..SHIFT_CYCLE_DAYS_MAX 天；轮换日偏移是周期内第几天，从 0 起。
SHIFT_CYCLE_DAYS_MAX = 366
SHIFT_DAY_OFFSET_MAX = SHIFT_CYCLE_DAYS_MAX - 1
#: 人员同时看机上限 1..OPERATOR_MAX_CONCURRENT_MACHINES_MAX 台；默认 1。
OPERATOR_MAX_CONCURRENT_MACHINES_MAX = 16


def _business_code_predicate(column: str) -> str:
    return (
        "typeof(" + column + ") = 'text' AND length(" + column + ") > 0 AND "
        "instr(" + column + ", char(0)) = 0 AND trim(" + column + ", " + _ISSPACE_CHAR_SQL + ") = " + column
    )


def business_code_check(column: str) -> str:
    """必填业务主键与工序编码列的约束：非空文本、无 NUL 字节、首尾无 Python 3.8 空白字符，列本身另写 ``NOT NULL``。"""
    return "CHECK(" + _business_code_predicate(column) + ")"


def _nonblank_text_predicate(column: str) -> str:
    return (
        "typeof(" + column + ") = 'text' AND instr(" + column + ", char(0)) = 0 AND "
        "length(trim(" + column + ", " + _ISSPACE_CHAR_SQL + ")) > 0"
    )


def nonblank_text_check(column: str) -> str:
    """必填非空白文本列（工序名称、经办人、原因这类）的约束：无 NUL 字节、非空且不全是 Python 3.8 空白字符，保留首尾空格原文，列本身另写 ``NOT NULL``。"""
    return "CHECK(" + _nonblank_text_predicate(column) + ")"


def nullable_nonblank_text_check(column: str) -> str:
    """可空非空白文本列（计划号 ``plan_code``）的约束：``NULL`` 或 ``nonblank_text_check`` 的同一值域。"""
    return "CHECK(" + column + " IS NULL OR (" + _nonblank_text_predicate(column) + "))"


def _nonnegative_amount_predicate(column: str) -> str:
    return (
        "typeof("
        + column
        + ") IN ('integer', 'real') AND "
        + column
        + " >= 0 AND "
        + column
        + " <= "
        + str(JS_SAFE_INT_MAX)
    )


def nullable_nonnegative_amount_check(column: str) -> str:
    """可空非负数值列（物料库存数量，NULL 表示未知库存）的约束：``NULL`` 或 ``0..2**53-1`` 的有限非负数。"""
    return "CHECK(" + column + " IS NULL OR (" + _nonnegative_amount_predicate(column) + "))"


def _calendar_date_predicate(column: str) -> str:
    return column + " >= '0001-01-01' AND date(" + column + ", '+0 days') IS " + column


def calendar_date_check(column: str) -> str:
    """必填真实公历日期列（``YYYY-MM-DD``，拒绝 2026-02-30/2026-9-9/0000-01-01）的约束，列本身另写 ``NOT NULL``。"""
    return "CHECK(" + _calendar_date_predicate(column) + ")"


def nullable_calendar_date_check(column: str) -> str:
    """可空真实公历日期列的约束：``NULL`` 或真实公历 ``YYYY-MM-DD``。"""
    return "CHECK(" + column + " IS NULL OR (" + _calendar_date_predicate(column) + "))"


def flag_check(column: str) -> str:
    """必填 0/1 标志列的约束：``CHECK(column IN (0, 1))``，列本身另写 ``NOT NULL``。"""
    return "CHECK(" + column + " IN (" + ", ".join(str(value) for value in FLAG_VALUES) + "))"


def integer_range_check(column: str, low: int, high: int) -> str:
    """必填整数区间列（班次周期、轮换日偏移、人员同时看机上限）的约束：typeof 加区间把列定型，列本身另写 ``NOT NULL``。"""
    return "CHECK(" + _integer_between(column, low, high) + ")"


def exact_qty_columns_sql(prefix: str, *, positive: bool, default_zero: bool = False) -> str:
    """精确三整数数量列（``{prefix}micro``/``rem``/``den``）及物理规范化 CHECK 片段。"""
    micro_default = " DEFAULT 0" if default_zero else ""
    cross_terms = [
        f"{prefix}rem < {prefix}den",
        f"({prefix}rem > 0 OR {prefix}den = 1)",
    ]
    if positive:
        cross_terms.append(f"({prefix}micro > 0 OR {prefix}rem > 0)")
    cross_check = "CHECK(" + " AND ".join(cross_terms) + ")"
    return (
        f"{prefix}micro INTEGER NOT NULL{micro_default} "
        f"CHECK(typeof({prefix}micro) = 'integer' AND {prefix}micro >= 0 AND {prefix}micro < {MICRO_MAX}),\n"
        f"    {prefix}rem INTEGER NOT NULL DEFAULT 0 "
        f"CHECK(typeof({prefix}rem) = 'integer' AND {prefix}rem >= 0),\n"
        f"    {prefix}den INTEGER NOT NULL DEFAULT 1 "
        f"CHECK(typeof({prefix}den) = 'integer' AND {prefix}den BETWEEN 1 AND {DEN_MAX}) {cross_check}"
    )


# ============================================================
# 正式版本采纳来源、排程数量依据与基准类别、报工来源与修订动作，以及可空单条计数
# ============================================================


class AdoptionSourceKind(str, Enum):
    CANDIDATE_ADOPTION = "candidate_adoption"
    TRIAL_ADOPTION = "trial_adoption"


class ScheduleQuantityBasis(str, Enum):
    RUN_ADMISSION = "run_admission"
    TRIAL_CREATION = "trial_creation"


class ScheduleBasisKind(str, Enum):
    PLANNED = "planned"
    EXECUTION_SEED = "execution_seed"
    GROUP_ACTUAL_DERIVED = "group_actual_derived"


class RetentionReason(str, Enum):
    """一条安排为什么原样保留：与区间来源 ``ScheduleBasisKind`` 正交分列。"""

    NONE = "none"
    REPORT_PROTECTED = "report_protected"
    GROUP_DERIVED = "group_derived"
    WIP_CONTINUATION = "wip_continuation"
    HOLD_WINDOW = "hold_window"
    BATCH_PINNED = "batch_pinned"
    BASELINE_FILL = "baseline_fill"


class DeferredOperationReason(str, Enum):
    """正式版本里因等料延后、没有排进计划的工序的延后原因。"""

    MATERIAL_NOT_READY = "material_not_ready"
    MATERIAL_AFTER_WINDOW = "material_after_window"


class ReportSource(str, Enum):
    MANUAL = "manual"
    EXCEL = "excel"


class ReportRevisionAction(str, Enum):
    CREATE = "create"
    SUPPLEMENT = "supplement"
    CORRECT = "correct"


#: 正式计划版本由候选采纳还是试调采纳写入。
ADOPTION_SOURCE_KIND_VALUES = tuple(m.value for m in AdoptionSourceKind)
#: 正式排程行的数量取自运行受理时还是试调创建时。
SCHEDULE_QUANTITY_BASIS_VALUES = tuple(m.value for m in ScheduleQuantityBasis)
#: 正式排程行的基准类别：计划行（planned）、执行种子（execution_seed）、组实际推导（group_actual_derived）；
#: 写入时显式必填（NOT NULL）。
SCHEDULE_BASIS_KIND_VALUES = tuple(m.value for m in ScheduleBasisKind)
#: 安排的保留原因；执行种子行（execution_seed）恰好是报工保护（report_protected）行，由表级约束钉住。
RETENTION_REASON_VALUES = tuple(m.value for m in RetentionReason)
#: 待料工序的延后原因。
DEFERRED_OPERATION_REASON_VALUES = tuple(m.value for m in DeferredOperationReason)
#: 报工来源与报工修订动作。
REPORT_SOURCE_VALUES = tuple(m.value for m in ReportSource)
REPORT_REVISION_ACTION_VALUES = tuple(m.value for m in ReportRevisionAction)


def nullable_count_check(column: str) -> str:
    """可空单条计数列（报工完成数量）的约束：``NULL`` 或 ``count_check`` 的同一值域，
    取 ``strict_parse.is_stored_number(integer=True)`` 同一规则。"""
    return "CHECK(" + column + " IS NULL OR (" + _integer_between(column, 0, JS_SAFE_INT_MAX) + "))"


# ============================================================
# 值班台条目、外协登记、排产运行与读模型、试调草稿的存储值域，以及正整数计数与整数合计
# ============================================================


class DashboardItemCategory(str, Enum):
    DELIVERY = "delivery"
    ACTUAL = "actual"
    EXTERNAL = "external"
    DOWNTIME = "downtime"
    MATERIAL = "material"


class DashboardHandlingAction(str, Enum):
    TRANSITION = "transition"
    REOPEN = "reopen"


class OutsourcingTargetKind(str, Enum):
    SINGLE = "single"
    MERGED = "merged"


class OutsourcingConfirmedState(str, Enum):
    IN_TRANSIT = "in_transit"
    PARTIALLY_RETURNED = "partially_returned"
    RETURNED = "returned"
    AWAITING_CONFIRMATION = "awaiting_confirmation"


class RunState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETE = "complete"
    PARTIAL = "partial"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


class RunResourceView(str, Enum):
    SELECTED_BATCHES = "selected_batches"
    FULL_CANDIDATE = "full_candidate"


class RunCandidateStrategyRole(str, Enum):
    """有正式基线时三张策略卡的角色；首次无基线排产不填。"""

    INSERT_ONLY = "insert_only"
    RUSH_MINIMAL_SHIFT = "rush_minimal_shift"
    GLOBAL_REOPTIMIZE = "global_reoptimize"


class ObjectiveScope(str, Enum):
    """候选评分覆盖的范围：全部批次、只算工序已排齐的批次，或无法说明缺口时的未知。"""

    ALL = "all_batches"
    COMPLETED = "completed_batches_only"
    UNKNOWN = "unknown"


class OperationEffortBasis(str, Enum):
    """一次运行保存工序工时需求的依据；运行与试调落档都只写这一种。"""

    RUNTIME_REQUIREMENT_V1 = "runtime_requirement_v1"


class PlanImpactTargetKind(str, Enum):
    RUN_CANDIDATE = "run_candidate"
    TRIAL_SCENARIO = "trial_scenario"


class PlanImpactReferenceKind(str, Enum):
    OFFICIAL_PLAN = "official_plan"
    RUN_CANDIDATE = "run_candidate"
    TRIAL_SCENARIO = "trial_scenario"
    NONE = "none"


class PlanImpactColorTier(str, Enum):
    RED = "red"
    ORANGE = "orange"
    YELLOW = "yellow"
    GREEN = "green"
    NEUTRAL = "neutral"


class ExecutionPauseClosedKind(str, Enum):
    RESUMED = "resumed"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class TrialBaseKind(str, Enum):
    PLAN_REF = "plan_ref"
    CANDIDATE_REF = "candidate_ref"
    TRIAL_SCENARIO = "trial_scenario"


class TrialDraftStatus(str, Enum):
    EDITING = "editing"
    DISCARDED = "discarded"


#: 值班台处置条目的种类（库里登记的那些）与处置动作。
DASHBOARD_ITEM_CATEGORY_VALUES = tuple(m.value for m in DashboardItemCategory)
DASHBOARD_HANDLING_ACTION_VALUES = tuple(m.value for m in DashboardHandlingAction)
#: 外协单发出方式（单工序或合并）与确认状态。
OUTSOURCING_TARGET_KIND_VALUES = tuple(m.value for m in OutsourcingTargetKind)
OUTSOURCING_CONFIRMED_STATE_VALUES = tuple(m.value for m in OutsourcingConfirmedState)
#: 排产运行的状态；后四种状态是终态，运行结束后不再变。
RUN_STATE_VALUES = tuple(m.value for m in RunState)
RUN_TERMINAL_STATE_VALUES = tuple(
    m.value for m in (RunState.COMPLETE, RunState.PARTIAL, RunState.FAILED, RunState.INTERRUPTED)
)
RUN_TERMINAL_STATES = frozenset(RUN_TERMINAL_STATE_VALUES)
#: 决策读模型的资源视角：本次所选批次，或方案全部安排。
RUN_RESOURCE_VIEW_VALUES = tuple(m.value for m in RunResourceView)
#: 运行候选的策略卡角色。
RUN_CANDIDATE_STRATEGY_ROLE_VALUES = tuple(m.value for m in RunCandidateStrategyRole)
#: 候选评分范围；候选工件准入按它精确核对已存的评分范围。
OBJECTIVE_SCOPE_VALUES = tuple(m.value for m in ObjectiveScope)
#: 批次级影响账单的对象种类、对照种类与颜色档。
PLAN_IMPACT_TARGET_KIND_VALUES = tuple(m.value for m in PlanImpactTargetKind)
PLAN_IMPACT_REFERENCE_KIND_VALUES = tuple(m.value for m in PlanImpactReferenceKind)
PLAN_IMPACT_COLOR_TIER_VALUES = tuple(m.value for m in PlanImpactColorTier)
#: 在制工序暂停让机记录的关闭方式。
EXECUTION_PAUSE_CLOSED_KIND_VALUES = tuple(m.value for m in ExecutionPauseClosedKind)
#: 试调草稿的来源种类与状态。
TRIAL_BASE_KIND_VALUES = tuple(m.value for m in TrialBaseKind)
TRIAL_DRAFT_STATUS_VALUES = tuple(m.value for m in TrialDraftStatus)


def enum_predicate(column: str, values: Iterable[str]) -> str:
    """``column IN (...)`` 的 SQL 判断（不带 CHECK），给跨列约束与触发器引用同一份值域。"""
    return column + " IN (" + _sql_literals(values) + ")"


def positive_count_check(column: str) -> str:
    """必填正整数计数与工序号列（批次数量、修订次数与序号、工序号、外协组起止序）的约束，取
    ``strict_parse.is_stored_number(integer=True, positive=True)`` 同一规则：整数、1..2**53-1。列本身另写 ``NOT NULL``。"""
    return "CHECK(" + _integer_between(column, 1, JS_SAFE_INT_MAX) + ")"


def nullable_positive_count_check(column: str) -> str:
    """合法可空正整数序号列（冻结外协组起止序）的约束：``NULL`` 或 ``positive_count_check`` 的同一值域。"""
    return "CHECK(" + column + " IS NULL OR (" + _integer_between(column, 1, JS_SAFE_INT_MAX) + "))"


def material_review_state_check(reviewed_column: str, required_column: str) -> str:
    """批次物料复核三态互斥约束：未复核 ``(NULL, 0)``、改量待复核 ``(NULL, 1)``、已按正整数 N 复核 ``(N, 0)``。"""
    return (
        "CHECK(typeof("
        + required_column
        + ") = 'integer' AND "
        + required_column
        + " IN (0, 1) AND ("
        + reviewed_column
        + " IS NULL OR ("
        + _integer_between(reviewed_column, 1, JS_SAFE_INT_MAX)
        + " AND "
        + required_column
        + " = 0)))"
    )


def integer_sum_check(column: str) -> str:
    """必填非负整数合计列（已知完成数量这类按条累加的量）的约束：整数且不小于 0。单条计数才有 2**53-1 的上限，
    合计只要求精确非负（见 ``strict_parse.is_stored_number``）。列本身另写 ``NOT NULL``。"""
    return "CHECK(typeof(" + column + ") = 'integer' AND " + column + " >= 0)"


#: 还没结束的运行状态（排队中、计算中），与终态互补。
RUN_UNFINISHED_STATE_VALUES = (RunState.QUEUED.value, RunState.RUNNING.value)
#: 运行结束并留下了候选结果的状态（完成、部分完成）。
RUN_RESULT_STATE_VALUES = (RunState.COMPLETE.value, RunState.PARTIAL.value)


class PlanImpactAttributionKind(str, Enum):
    """批次影响账单的差值归因：A 相对正式版是现场偏差，其余对照是方案差。"""

    SITE_DEVIATION = "site_deviation"
    PLAN_DIFFERENCE = "plan_difference"


class PlanImpactReasonCode(str, Enum):
    """批次影响账单的受控调整原因码；无特殊原因时库列存 NULL。"""

    ORIGINAL_INFEASIBLE = "original_infeasible"
