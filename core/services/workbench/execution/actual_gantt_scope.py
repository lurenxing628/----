"""Exact actual-Gantt cohort and independent local-view export filters."""

from dataclasses import dataclass, field
from typing import Any, Mapping, NoReturn, Optional, Tuple

from core.models.resource_identity import resource_search_text
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_WINDOW_BATCHES, too_many_batches
from core.models.workbench_plan_scope import plan_reference, request_window
from core.models.workbench_report import validate_date_range
from core.shared.local_datetime import LocalWindow, plan_finish_bounds_us

COHORT_KEYS = (
    "plan_ref",
    "source",
    "range_start",
    "range_end",
    "plan_finish_date_from",
    "plan_finish_date_to",
    "resource_type",
    "resource_ref",
    "batch_ids",
    "task_ref",
)
VIEW_KEYS = ("local_query", "late_filter", "feedback_filter", "selected_task_ref")
LATE_FILTERS = ("all", "finishLate", "unclosed")
FEEDBACK_FILTERS = ("all", "reported", "unreported")
_LATE_KEYS = {"finishLate": "finish_late", "unclosed": "unclosed"}


def invalid(message: str) -> NoReturn:
    raise WorkbenchCommandRejected("invalid_input", message, 400)


_FINISH_DATES_MESSAGE = "计划完工日期必须同时提供，开始日不得晚于结束日。"


def _validate_resource(kind, ref):
    if (kind is None) != (ref is None):
        invalid("资源类型和具体资源要一起选，只选一个不行。")
    if kind is not None:
        if kind not in ("machine", "operator"):
            invalid("资源条件只接受设备或人员；批次使用批次范围。")
        plan_reference(ref)


def _validate_batches(values):
    if type(values) is tuple and len(values) > MAX_WINDOW_BATCHES:
        invalid(too_many_batches(MAX_WINDOW_BATCHES))
    if (
        type(values) is not tuple
        or any(type(value) is not str or not value.strip() or len(value) > 200 or "\x00" in value for value in values)
        or len(set(values)) != len(values)
    ):
        invalid("批次范围不能有空项或重复批次号。")


@dataclass(frozen=True)
class ActualGanttScope:
    plan_ref: str
    source: str = "production"
    range_start: Optional[str] = None
    range_end: Optional[str] = None
    plan_finish_date_from: Optional[str] = None
    plan_finish_date_to: Optional[str] = None
    resource_type: Optional[str] = None
    resource_ref: Optional[str] = None
    # 准入后按编号排好序：缓存键、读取条件和公开范围都直接用这一份。
    batch_ids: Tuple[str, ...] = ()
    task_ref: Optional[str] = None
    # 准入时解析好的请求时间窗，计划基准行读取直接按它下推，不再二次解析字符串。
    window: Optional[LocalWindow] = field(init=False, repr=False, compare=False)
    # 准入时算好的计划完工日闭区间（含两端的微秒上下界），SQL 条件和已读整版行的就地筛选都直接用它。
    finish_bounds_us: Optional[Tuple[int, int]] = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        plan_reference(self.plan_ref)
        object.__setattr__(self, "window", request_window(self.range_start, self.range_end))
        if self.source != "production":
            invalid("数据来源无效，请重新打开现场实际甘特。")
        days = validate_date_range(
            self.plan_finish_date_from,
            self.plan_finish_date_to,
            missing=_FINISH_DATES_MESSAGE,
            invalid=_FINISH_DATES_MESSAGE,
            order=_FINISH_DATES_MESSAGE,
        )
        object.__setattr__(self, "finish_bounds_us", None if days is None else plan_finish_bounds_us(*days))
        _validate_resource(self.resource_type, self.resource_ref)
        _validate_batches(self.batch_ids)
        if self.task_ref is not None:
            plan_reference(self.task_ref)
        object.__setattr__(self, "batch_ids", tuple(sorted(self.batch_ids)))

    def scope(self):
        return dict(
            source=self.source,
            kind="actual_gantt",
            plan_ref=self.plan_ref,
            range_start=self.range_start,
            range_end=self.range_end,
            plan_finish_date_from=self.plan_finish_date_from,
            plan_finish_date_to=self.plan_finish_date_to,
            resource_type=self.resource_type,
            resource_ref=self.resource_ref,
            batch_ids=list(self.batch_ids),
            task_ref=self.task_ref,
        )

    @classmethod
    def parse(cls, values):
        """``values`` is the cohort part of the POST body: only ``COHORT_KEYS``, each as JSON decoded it."""
        args = dict(values)
        if "batch_ids" in args:
            if type(args["batch_ids"]) is not list:
                invalid("批次范围必须是数组。")
            args["batch_ids"] = tuple(args["batch_ids"])
        if "plan_ref" not in args:
            invalid("请先选择计划。")
        return cls(**args)


def planned_identity(
    task: Mapping[str, Any],
    kind: str,
    directory: Mapping[str, Mapping[str, Any]],
) -> Optional[Tuple[Optional[str], Optional[str]]]:
    """计划设备/人员唯一身份：``(directory[ref].business_code, task[kind + "_label"])``，不借实际目录名补计划历史。"""
    ref = task[kind + "_ref"]
    if ref is None:
        return None
    return directory[ref]["business_code"], task[kind + "_label"]


def _planned_search_name(task, kind: str, directory: Mapping[str, Mapping[str, Any]]) -> str:
    identity = planned_identity(task, kind, directory)
    return "" if identity is None else resource_search_text(*identity)


def _actual_search_name(ref: Optional[str], directory: Mapping[str, Mapping[str, Any]]) -> str:
    if ref is None:
        return ""
    resource = directory[ref]
    return resource_search_text(resource["business_code"], resource["label"])


def search_text(item, directory: Mapping[str, Mapping[str, Any]]) -> str:
    """与前端 ActualGanttModel 同一组搜索词：外协只取冻结供应商名；自制计划侧仅取本行冻结名配业务编码（不拼目录实际名）；
    报工侧取报工单号与实际资源目录的业务编码配实际名称。"""
    task, execution = item["task"], item["execution"]
    if task["source"] == "external":
        executor = [task["supplier_label"] or ""]
    else:
        executor = [
            _planned_search_name(task, "machine", directory),
            _planned_search_name(task, "operator", directory),
        ]
    terms = [task["batch_id"], str(task["sequence"]), task["process_label"], *executor]
    for report in execution["reports"]:
        terms.extend(
            [
                report["report_no"],
                _actual_search_name(report["actual_machine_ref"], directory),
                _actual_search_name(report["actual_operator_ref"], directory),
            ]
        )
    return " ".join(terms).lower()


@dataclass(frozen=True)
class AdmittedActualGanttView:
    #: 去掉首尾空白的搜索词原文（保留大小写，导出照原文写）；匹配时不分大小写。
    query: str
    late: str
    selected_task_ref: Optional[str]
    feedback: str = "all"


def admit_actual_gantt_view(values) -> AdmittedActualGanttView:
    query = values.get("local_query", "")
    late = values.get("late_filter", "all")
    feedback = values.get("feedback_filter", "all")
    selected = values.get("selected_task_ref")
    if type(query) is not str or len(query) > 200 or late not in LATE_FILTERS or feedback not in FEEDBACK_FILTERS:
        invalid("搜索条件、报工状态或超期筛选无效。")
    if selected is not None:
        plan_reference(selected)
    return AdmittedActualGanttView(query=query.strip(), late=late, selected_task_ref=selected, feedback=feedback)


def view_items(data, view: AdmittedActualGanttView, directory: Mapping[str, Mapping[str, Any]]):
    selected = view.selected_task_ref
    if selected is not None:
        matched = next((item for item in data["items"] if item["task"]["task_ref"] == selected), None)
        if matched is None:
            invalid("所选工序不在当前范围，请刷新后重选。")
        candidates = [matched]
    else:
        candidates = data["items"]
    query, late, feedback = view.query.lower(), view.late, view.feedback
    return [
        item
        for item in candidates
        if (late == "all" or item["deviation"][_LATE_KEYS[late]])
        and (
            feedback == "all"
            or (
                item["execution"]["execution_state"] != "unreported"
                if feedback == "reported"
                else item["execution"]["execution_state"] == "unreported"
            )
        )
        and (not query or query in search_text(item, directory))
    ]
