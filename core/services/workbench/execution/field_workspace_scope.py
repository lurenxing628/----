"""Field-only scope normalization and the read scopes a field read runs in. Pagination never changes the selected
cohort."""

from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_WINDOW_BATCHES, too_many_batches
from core.models.workbench_plan_scope import request_window
from core.models.workbench_report import validate_date_range
from core.services.execution.ledger_reader import ExecutionLedgerReadScope
from core.services.workbench.plan.read_context import PlanReadContext
from core.shared.local_datetime import plan_finish_bounds_us
from core.shared.refs import is_ref
from core.shared.strict_parse import parse_bounded_positive_int

STATES = ("unreported", "started", "partial", "complete")
FILTERS = (
    "plan_ref",
    "query",
    "state",
    "plan_finish_date_from",
    "plan_finish_date_to",
    "resource_type",
    "resource_ref",
    "range_start",
    "range_end",
    "batch_ids",
)
_STRICT_EMPTY_FILTERS = frozenset(
    (
        "plan_ref",
        "resource_ref",
        "batch_ids",
        "range_start",
        "range_end",
        "plan_finish_date_from",
        "plan_finish_date_to",
    )
)
PARAMETERS = FILTERS + ("page", "size", "snapshot_ref", "source", "task_ref", "operation_ref")
LIST_PARAMETERS = PARAMETERS + ("check_task_ref",)


def invalid(message):
    raise WorkbenchCommandRejected("invalid_input", message, 400)


@dataclass(frozen=True)
class FieldScope:
    """An admitted field scope. ``filters`` are the normalized request filters, which are also the public scope.
    The planned finish dates and the time range were parsed once on admission: ``finish_bounds_us`` are the closed
    microsecond bounds of the planned finish, ``range_bounds_us`` the half-open microsecond range the plan rows
    overlap; every query filters by them."""

    filters: Dict[str, Any]
    finish_bounds_us: Optional[Tuple[int, int]]
    range_bounds_us: Optional[Tuple[int, int]]

    def with_plan(self, plan_ref: str) -> "FieldScope":
        """This scope pinned to the plan it resolved to."""
        return FieldScope(dict(self.filters, plan_ref=plan_ref), self.finish_bounds_us, self.range_bounds_us)


@dataclass(frozen=True)
class FieldWorkspaceReadScope:
    """One field read's plan and ledger snapshots, opened together (``FieldWorkspaceService.read_snapshot``)."""

    plan_context: PlanReadContext
    ledger_scope: ExecutionLedgerReadScope


@dataclass(frozen=True)
class FieldReadState:
    """``scope`` is the effective admitted scope: the request's, pinned to the plan it resolved to."""

    plan_ref: Optional[str]
    scope: FieldScope
    state: str


def _references(result):
    for key in ("plan_ref", "resource_ref"):
        if key in result and not is_ref(result[key]):
            invalid("计划或资源的编号不对，请刷新后重新选择。")
    if result.get("resource_type") not in (None, "machine", "operator"):
        invalid("现场资源类型只能为设备或人员。")
    if "resource_ref" in result and "resource_type" not in result:
        invalid("选了具体设备或人员，就要同时选资源类型。")


def _search(result):
    if result.get("state", "all") not in ("all",) + STATES:
        invalid("报工状态筛选无效。")
    if result.get("state") == "all":
        del result["state"]
    if "query" in result:
        if type(result["query"]) is not str or len(result["query"]) > 200 or "\x00" in result["query"]:
            invalid("搜索内容无效。")
        result["query"] = result["query"].strip()


_MISSING_BOUND = "计划日期或时间范围起止须同时提供。"
_INVALID_BOUND = "计划日期或时间范围无效。"
_ORDER_BOUND = "计划范围起止顺序无效。"


def _finish_bounds(result):
    days = validate_date_range(
        result.get("plan_finish_date_from"),
        result.get("plan_finish_date_to"),
        missing=_MISSING_BOUND,
        invalid=_INVALID_BOUND,
        order=_ORDER_BOUND,
    )
    return None if days is None else plan_finish_bounds_us(*days)


def _time_range(result):
    window = request_window(
        result.get("range_start"),
        result.get("range_end"),
        missing_message=_MISSING_BOUND,
        order_message=_ORDER_BOUND,
    )
    return None if window is None else window.bounds_us


def _batches(result):
    if "batch_ids" not in result:
        return
    ids = result["batch_ids"]
    if type(ids) is list and len(ids) > MAX_WINDOW_BATCHES:
        invalid(too_many_batches(MAX_WINDOW_BATCHES))
    if (
        type(ids) is not list
        or not ids
        or any(type(item) is not str or not item or len(item) > 200 or "\x00" in item for item in ids)
    ):
        invalid("批次范围须为明确的非空批次号列表。")
    result["batch_ids"] = sorted(set(ids))


def normalize_scope(value, *, allow_check_task_ref: bool = False) -> FieldScope:
    """The JSON-decoded read body or file-preview scope: only ``PARAMETERS`` (plus ``check_task_ref`` on the list
    endpoint); ``FILTERS`` are admitted normalized."""
    allowed = LIST_PARAMETERS if allow_check_task_ref else PARAMETERS
    if type(value) is not dict or set(value) - set(allowed):
        invalid("查询条件无效，请清除筛选后重试。")
    if value.get("source", "production") != "production":
        invalid("现场记录仅接受真实生产来源。")
    # 定位用的任务、工序编号可以只给其一：外协回执只知道工序，按它找当前正式任务。
    if any(
        value.get(key) is not None and not is_ref(value[key]) for key in ("task_ref", "operation_ref", "check_task_ref")
    ):
        invalid("要核对的任务或工序编号不对，请刷新后重新选择。")
    if value.get("check_task_ref") is not None and (
        value.get("task_ref") is not None or value.get("operation_ref") is not None
    ):
        invalid("核对任务在界状态不能与任务或工序定位同时使用。")
    # 省略或 None 的筛选键表示不筛；空串只对文字或枚举筛选键表示不筛，引用、批次与日期/时间边界的空串照样进入校验被拒。
    result = {
        key: item
        for key, item in value.items()
        if key in FILTERS and item is not None and (key in _STRICT_EMPTY_FILTERS or item != "")
    }
    _references(result)
    _search(result)
    finish_bounds_us = _finish_bounds(result)
    range_bounds_us = _time_range(result)
    _batches(result)
    return FieldScope(result, finish_bounds_us, range_bounds_us)


def page_input(value):
    result = []
    for key, default, upper in [("page", 1, 100000), ("size", 20, 100)]:
        parsed = parse_bounded_positive_int(value.get(key, default), max_value=upper, allow_str=False)
        if parsed is None:
            invalid("页码或每页数量无效。")
        result.append(parsed)
    return tuple(result)
