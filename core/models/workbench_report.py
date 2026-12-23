"""Strict report cohorts; pagination never changes the export cohort."""

from __future__ import annotations

from dataclasses import InitVar, dataclass, field, fields
from datetime import date
from typing import Any, Callable, NoReturn, Optional, Tuple, TypeVar

from core.models.workbench_command import WorkbenchCommandRejected
from core.shared.pagination import page_count
from core.shared.refs import is_ref
from core.shared.stored_dates import stored_day

FOCUSES = ("all", "unreported", "unclosed", "late_open", "finish_late", "complete", "data_gaps")

_ScopeT = TypeVar("_ScopeT")


def copy_frozen_scope(scope: _ScopeT, **updates: Any) -> _ScopeT:
    clone = object.__new__(type(scope))
    for name, value in scope.__dict__.items():
        object.__setattr__(clone, name, updates[name] if name in updates else value)
    return clone


def reject(message) -> NoReturn:
    raise WorkbenchCommandRejected("invalid_input", message, 400)


def reference(value):
    if value is not None and not is_ref(value):
        reject("这条记录已失效，请刷新后重新选择。")


def validate_date_range(
    start: Optional[str], end: Optional[str], *, missing: str, invalid: str, order: str
) -> Optional[Tuple[date, date]]:
    """起止日期要么都不填（得到 None），要么都是 ``YYYY-MM-DD`` 且止日不早于起日（得到解析好的两天）。

    各入口给自己的提示：只填一头用 ``missing``，格式无效用 ``invalid``，止日早于起日用 ``order``。
    """
    if start is None and end is None:
        return None
    if start is None or end is None:
        reject(missing)
    sd, ed = stored_day(start), stored_day(end)
    if sd is None or ed is None:
        reject(invalid)
    if ed < sd:
        reject(order)
    return sd, ed


def validate_report_common(source: str, plan_ref: Optional[str], query: str) -> None:
    if source != "production":
        reject("此入口只读取真实数据，不以演示数据替代。")
    reference(plan_ref)
    if type(query) is not str or len(query) > 200:
        reject("分析范围或搜索文字无效。")


@dataclass(frozen=True)
class ReportScope:
    source: str = "production"
    plan_ref: Optional[str] = None
    plan_finish_date_from: Optional[str] = None
    plan_finish_date_to: Optional[str] = None
    batch_ref: Optional[str] = None
    resource_type: Optional[str] = None
    resource_ref: Optional[str] = None
    actual_machine_ref: Optional[str] = None
    actual_operator_ref: Optional[str] = None
    query: str = ""
    focus: str = "all"
    # 准入时解析好的计划完工起止日（含两端），下游直接用；不是请求参数，也不进公开范围。
    finish_days: Optional[Tuple[date, date]] = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        validate_report_common(self.source, self.plan_ref, self.query)
        reference(self.batch_ref)
        if self.resource_ref != "unassigned":
            reference(self.resource_ref)
        if self.resource_type not in (None, "machine", "operator"):
            reject("资源类型只能是设备或人员。")
        if self.resource_ref and not self.resource_type:
            reject("选了设备或人员，就要同时选类型。")
        if self.actual_machine_ref != "unassigned":
            reference(self.actual_machine_ref)
        if self.actual_operator_ref != "unassigned":
            reference(self.actual_operator_ref)
        if self.focus not in FOCUSES:
            reject("分析范围或搜索文字无效。")
        invalid = "计划完工日期无效或结束早于开始。"
        object.__setattr__(
            self,
            "finish_days",
            validate_date_range(
                self.plan_finish_date_from,
                self.plan_finish_date_to,
                missing="计划完工起止日期必须一起填写。",
                invalid=invalid,
                order=invalid,
            ),
        )

    def with_plan_ref(self, plan_ref: str) -> ReportScope:
        if self.plan_ref == plan_ref:
            return self
        return copy_frozen_scope(self, plan_ref=plan_ref)

    def scope(self):
        return {
            "kind": "execution_analysis",
            "source": self.source,
            "plan_ref": self.plan_ref,
            "plan_finish_date_from": self.plan_finish_date_from,
            "plan_finish_date_to": self.plan_finish_date_to,
            "batch_ref": self.batch_ref,
            "resource_type": self.resource_type,
            "resource_ref": self.resource_ref,
            "actual_machine_ref": self.actual_machine_ref,
            "actual_operator_ref": self.actual_operator_ref,
            "query": self.query,
            "focus": self.focus,
        }


# 现场分析范围的请求参数名；准入时派生的字段不是参数。
REPORT_SCOPE_KEYS = tuple(item.name for item in fields(ReportScope) if item.init)


@dataclass(frozen=True)
class ReportPage:
    number: int
    size: int
    sort: str
    direction: str
    allowed: InitVar[Tuple[str, ...]]

    def __post_init__(self, allowed: Tuple[str, ...]):
        if type(self.number) is not int or not 1 <= self.number <= 100000:
            reject("页码必须是正整数。")
        if type(self.size) is not int or self.size not in (10, 20, 50):
            reject("每页数量只能是 10、20 或 50。")
        if self.direction not in ("asc", "desc"):
            reject("排序方向无效。")
        if self.sort not in allowed:
            reject("这个报表不支持按这一列排序。")

    def _validate_pages(self, total: int) -> int:
        pages = page_count(total, self.size)
        if self.number > pages:
            reject("页码超出当前范围，请明确选择有效页码。")
        return pages

    def _sort_rows(self, rows, key_getter: Optional[Callable[[Any, str], Any]] = None):
        # 每一行都带着全部可排序列；缺值（None）排在最后。
        field = self.sort
        known = []
        unknown = []
        if key_getter is None:
            for row in rows:
                value = row[field]
                if value is None:
                    unknown.append(row)
                else:
                    known.append((value, row))
        else:
            for row in rows:
                value = key_getter(row, field)
                if value is None:
                    unknown.append(row)
                else:
                    known.append((value, row))
        known.sort(key=lambda pair: pair[0], reverse=self.direction == "desc")
        return [row for _, row in known] + unknown

    def order(self, rows):
        """校验页码有效并返回全量排序行，供导出直接消费，不切可见页、不组装分页信封。"""
        self._validate_pages(len(rows))
        return self._sort_rows(rows)

    def apply(self, rows, *, key_getter: Optional[Callable[[Any, str], Any]] = None):
        pages = self._validate_pages(len(rows))
        ordered = self._sort_rows(rows, key_getter=key_getter)
        start = (self.number - 1) * self.size
        return ordered[start : start + self.size], {
            "number": self.number,
            "size": self.size,
            "total": len(rows),
            "pages": pages,
            "sort": [{"field": self.sort, "direction": self.direction}],
        }
