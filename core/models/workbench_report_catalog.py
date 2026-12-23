"""Catalog windows deliberately differ from the analysis finish-date cohort."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Optional, Tuple

from .workbench_report import copy_frozen_scope, reject, validate_date_range, validate_report_common


@dataclass(frozen=True)
class ReportCatalogScope:
    kind: str
    source: str = "production"
    plan_ref: Optional[str] = None
    window_date_from: Optional[str] = None
    window_date_to: Optional[str] = None
    query: str = ""
    # 准入时解析好的统计起止日（含两端），下游直接用；不是请求参数，也不进公开范围。
    window_days: Optional[Tuple[date, date]] = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        if self.kind not in ("overdue", "utilization", "downtime"):
            reject("没有这个报表。")
        validate_report_common(self.source, self.plan_ref, self.query)
        if self.kind == "overdue" and (self.window_date_from is not None or self.window_date_to is not None):
            reject("超期清单按正式计划的全部批次统计，不能用日期范围当批次范围。")
        invalid = "统计范围的日期无效或起日晚于止日，报表没有变化。请重新选择统计起日和止日。"
        object.__setattr__(
            self,
            "window_days",
            validate_date_range(
                self.window_date_from,
                self.window_date_to,
                missing="统计范围的起日和止日必须同时填写，起日不得晚于止日。请补全日期，或两个都清除后按整份正式计划统计。",
                invalid=invalid,
                order=invalid,
            ),
        )

    def with_resolved(
        self,
        *,
        plan_ref: str,
        window_days: Optional[Tuple[date, date]] = None,
    ) -> ReportCatalogScope:
        """换上解析好的计划编号；给了 ``window_days``（没手填统计起止日时的默认统计起止日）就一并换上这两天和它们的
        ``YYYY-MM-DD`` 写法。"""
        if window_days is None:
            return self if self.plan_ref == plan_ref else copy_frozen_scope(self, plan_ref=plan_ref)
        return copy_frozen_scope(
            self,
            plan_ref=plan_ref,
            window_date_from=window_days[0].isoformat(),
            window_date_to=window_days[1].isoformat(),
            window_days=window_days,
        )

    def scope(self):
        return {
            "selection": "all_plan_batches" if self.kind == "overdue" else "schedule_window_overlap",
            "kind": self.kind,
            "source": self.source,
            "plan_ref": self.plan_ref,
            "window_date_from": self.window_date_from,
            "window_date_to": self.window_date_to,
            "query": self.query,
        }
