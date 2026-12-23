"""Read-only calibration contracts; lineage is evidence, never a join heuristic."""

from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_execution import ExecutionProjection
from core.models.workbench_execution_input import public_ref
from core.models.workbench_resource_table_query import normalize_table_column_filters

METHOD_VERSION = "d05-median-effective-hours-v2"
SUGGESTION_BELOW_PRECISION_CODE = "calibration_suggestion_below_precision"
MIN_SAMPLES = 5
MAX_SAMPLES = 20
MAX_TEMPLATES = 10000
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_EXPORT_BYTES = 16 * 1024 * 1024
# 完整导出超过 MAX_EXPORT_BYTES 时，读取上限和编码上限给出同一句拒绝。
EXPORT_TOO_LARGE_MESSAGE = "完整导出超过 16 MB，请缩小范围后重试；系统没有截断内容。"
TABLE_COLUMNS = (
    "part_no",
    "operation_label",
    "old_unit_hours",
    "suggested_unit_hours",
    "sample_count",
    "absolute_deviation_percent",
    "status",
)
CALIBRATION_STATUSES = ("all", "suggested", "collecting", "has_samples", "insufficient_data")
# The list and facet routes decode their JSON arguments strictly and share this duplicate-key text.
DUPLICATE_FILTER_MESSAGE = "筛选条件里有重复的列，请重新选择。"


def normalize_calibration_filters(value):
    return normalize_table_column_filters(
        value, TABLE_COLUMNS, invalid_column_message="校准列表的筛选列不正确，请重新选择筛选条件。"
    )


def issue(code, message):
    return {"code": code, "message": message}


@dataclass(frozen=True)
class CalibrationQuery:
    query: str = ""
    part_ref: Optional[str] = None
    source: Optional[str] = None
    status: str = "all"
    deviation: str = "all"
    number: int = 1
    size: int = 20
    sort: str = "part_no"
    direction: str = "asc"
    column_filters: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        if type(self.query) is not str or len(self.query) > 200 or "\x00" in self.query:
            raise WorkbenchCommandRejected("invalid_input", "搜索内容最多200字，不能含空字符。", 400)
        object.__setattr__(self, "query", self.query.strip())
        if self.part_ref is not None:
            public_ref(self.part_ref)
        if self.source not in (None, "internal", "external", "unknown"):
            raise WorkbenchCommandRejected("invalid_input", "工序来源筛选无效。", 400)
        if self.status not in CALIBRATION_STATUSES or self.deviation not in ("all", "over_20_percent"):
            raise WorkbenchCommandRejected("invalid_input", "建议状态或偏差筛选无效。", 400)
        if (
            type(self.number) is not int
            or not 1 <= self.number <= 1000000
            or type(self.size) is not int
            or not 1 <= self.size <= 200
        ):
            raise WorkbenchCommandRejected("invalid_input", "页码须为1至1000000，每页须为1至200条。", 400)
        if self.sort not in TABLE_COLUMNS or self.direction not in ("asc", "desc"):
            raise WorkbenchCommandRejected("invalid_input", "排序列或排序方向无效。", 400)
        object.__setattr__(self, "column_filters", normalize_calibration_filters(self.column_filters))

    def scope(self):
        return {
            "kind": "calibration",
            "method_version": METHOD_VERSION,
            **{
                key: value
                for key, value in vars(self).items()
                if key != "number" and (key != "column_filters" or value)
            },
        }


@dataclass(frozen=True)
class CalibrationTemplate:
    operation_ref: str
    revision: int
    part_ref: str
    part_no: str
    part_name: str
    sequence: int
    operation_label: str
    source: str
    old_unit_us: Optional[int]


@dataclass(frozen=True)
class CalibrationLineage:
    """Verified template origin bound to an execution operation from stored lineage evidence."""

    template_operation_ref: str
    template_revision: int
    evidence_ref: str
    source_eligible: bool
    instance_modified: bool


@dataclass(frozen=True)
class CalibrationCandidate:
    execution: ExecutionProjection
    batch_code: str
    operation_code: str
    operation_source: str
    lineage: Optional[CalibrationLineage]
