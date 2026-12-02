"""The selected plan range that calendar and occupancy projections share, and public resource identities.

``PlanReadContext.calendar_selection`` builds the range once per read scope from admitted endpoints."""

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Dict, List, Tuple

from core.shared.local_datetime import LocalWindow


@dataclass(frozen=True)
class SelectedPlanContext:
    """``window`` 是请求时间窗，没给时是计划完整跨度。"""

    rows: List[Dict[str, Any]]
    window: LocalWindow
    time_scope: Dict[str, Any]

    @property
    def calendar_days(self) -> Tuple[date, date, int]:
        """起点前一天（夜班可能从前一天延续进来）到范围最后一刻所在日；计划跨度止于点事件时含终点那一天。"""
        first = self.window.start.date() - timedelta(days=1)
        last = self.window.last_date
        return first, last, (last - first).days + 1


def public_resource(kind, key, identities, raw):
    identity = identities[kind][key]
    return {"kind": kind, "resource_ref": identity.ref, "label": raw["name"] if raw is not None else None}
