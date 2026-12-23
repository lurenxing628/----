"""Pure query values for archived history; no database or metric calculation."""

import re
from datetime import date
from typing import Any, Dict, NoReturn, Optional, Tuple

from core.models.enums import RUN_STATE_VALUES
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_plan_scope import request_window
from core.shared.key_sets import keys_conform
from core.shared.local_datetime import LocalWindow
from core.shared.refs import is_ref

HISTORY_VERSION = "decision-history-v1"
# 导出条目时按本次筛选出的条数设的上限；页面只读 SQL 一页，不受历史目录总量限制。
MAX_HISTORY_EXPORT_ROWS = 100000
DEFAULT_METRIC_KEYS = ("overdue_count", "total_tardiness_hours", "makespan_hours", "elapsed_seconds")
HISTORY_STATES = ("all",) + RUN_STATE_VALUES + ("committed",)
QUERY_FIELDS = (
    "timeline",
    "date_from",
    "date_to",
    "metric_keys",
    "comparison",
    "reference_run_ref",
    "selected_entry_ref",
    "range_start",
    "range_end",
    "resource_window_days",
    "state",
    "sort",
    "order",
    "page",
    "size",
    "condition_page",
    "condition_size",
    "snapshot_ref",
)
_ENTRY = re.compile(r"(?:run:[0-9a-f]{48}|adoption:[0-9a-f]{32})\Z")


def reject_history(message, code="invalid_input", status=422) -> NoReturn:
    raise WorkbenchCommandRejected(code, message, status)


def validate_history_entry_ref(value):
    if type(value) is not str or len(value) > 128 or _ENTRY.fullmatch(value) is None:
        reject_history("历史条目编号无效，请从历史清单重新选择。")
    return value


def _integer(value, name, *, strict_json: bool, allowed=None, maximum=1000000):
    if not strict_json and type(value) is str and re.fullmatch(r"[1-9][0-9]{0,6}", value):
        value = int(value)
    if type(value) is not int or not 1 <= value <= maximum or allowed is not None and value not in allowed:
        reject_history(name + "无效，请重新选择。")
    return value


def _date_range(values):
    start, end = values.get("date_from"), values.get("date_to")
    if start is None and end is None:
        return None, None
    if (
        type(start) is not str
        or type(end) is not str
        or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", start) is None
        or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", end) is None
    ):
        reject_history("时间线起止日期须一起填写，开始日期须早于或等于结束日期。")
    try:
        parsed_start, parsed_end = date.fromisoformat(start), date.fromisoformat(end)
    except ValueError:
        reject_history("时间线起止日期须一起填写，开始日期须早于或等于结束日期。")
    if parsed_start > parsed_end:
        reject_history("时间线起止日期须一起填写，开始日期须早于或等于结束日期。")
    return start, end


_HISTORY_WINDOW_MESSAGE = "资源共同窗口须同时填写有效工厂本地起止时间，结束时间须晚于开始时间。"


def _resource_range(raw_start: object, raw_end: object) -> Optional[LocalWindow]:
    return request_window(
        raw_start,
        raw_end,
        status=422,
        missing_message=_HISTORY_WINDOW_MESSAGE,
        order_message=_HISTORY_WINDOW_MESSAGE,
        format_message=_HISTORY_WINDOW_MESSAGE,
        nonexistent_message=_HISTORY_WINDOW_MESSAGE,
    )


def _metric_keys(value):
    values = value.split(",") if type(value) is str else value
    if (
        type(values) not in (list, tuple)
        or not 1 <= len(values) <= 100
        or any(type(key) is not str or re.fullmatch(r"[a-z][a-z0-9_]{0,79}", key) is None for key in values)
        or len(set(values)) != len(values)
    ):
        reject_history("指标列表无效，请从指标目录重新选择。")
    return list(values)


def admit_history_query(values, *, strict_json: bool) -> Tuple[Dict[str, Any], Optional[LocalWindow]]:
    """Accept API strings or strict JSON navigation values, returning a pure-JSON query dict and parsed LocalWindow."""
    if not keys_conform(values, (), QUERY_FIELDS):
        reject_history("历史筛选含不支持的字段，请重新选择。")
    timeline, comparison = values.get("timeline", "run"), values.get("comparison", "observed")
    state, sort, order = values.get("state", "all"), values.get("sort", "occurred_at"), values.get("order", "desc")
    if (
        timeline not in ("run", "official")
        or comparison not in ("observed", "same_conditions")
        or state not in HISTORY_STATES
        or sort != "occurred_at"
        or order not in ("asc", "desc")
    ):
        reject_history("历史时间线、比较方式、状态或排序条件无效。")
    reference = values.get("reference_run_ref")
    if reference is not None and not is_ref(reference):
        reject_history("基准运行编号无效，请从运行记录重新选择。")
    selected = values.get("selected_entry_ref")
    if selected is not None:
        validate_history_entry_ref(selected)
    snapshot = values.get("snapshot_ref")
    if snapshot is not None and (type(snapshot) is not str or not snapshot or len(snapshot) > 512):
        reject_history("历史读取编号无效，请刷新历史。")
    date_from, date_to = _date_range(values)
    raw_start, raw_end = values.get("range_start"), values.get("range_end")
    window = _resource_range(raw_start, raw_end)
    range_start, range_end = (None, None) if window is None else (raw_start, raw_end)
    query = {
        "timeline": timeline,
        "date_from": date_from,
        "date_to": date_to,
        "metric_keys": _metric_keys(values.get("metric_keys", DEFAULT_METRIC_KEYS)),
        "comparison": comparison,
        "reference_run_ref": reference,
        "selected_entry_ref": selected,
        "range_start": range_start,
        "range_end": range_end,
        "resource_window_days": _integer(
            values.get("resource_window_days", 7), "资源窗口天数", strict_json=strict_json, maximum=366
        ),
        "state": state,
        "sort": sort,
        "order": order,
        "page": _integer(values.get("page", 1), "历史页码", strict_json=strict_json),
        "size": _integer(values.get("size", 20), "每页条数", strict_json=strict_json, allowed=(20, 50)),
        "condition_page": _integer(values.get("condition_page", 1), "条件页码", strict_json=strict_json),
        "condition_size": _integer(
            values.get("condition_size", 20), "每页条件数", strict_json=strict_json, allowed=(20, 50)
        ),
        "snapshot_ref": snapshot,
    }
    return query, window


def history_snapshot_scope(query):
    """Pagination changes the view; the selected source and filters bind the read."""
    excluded = ("page", "size", "condition_page", "condition_size", "snapshot_ref")
    return {
        "source": "production",
        "kind": "decision-history",
        **{key: value for key, value in query.items() if key not in excluded},
    }
