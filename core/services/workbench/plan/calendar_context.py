"""The selected plan range that calendar and occupancy projections share, and public resource identities.

``PlanReadContext.calendar_selection`` builds the range once per read scope from admitted endpoints."""

from dataclasses import dataclass
from typing import Any, Dict, List

from core.shared.local_datetime import LocalWindow


@dataclass(frozen=True)
class SelectedPlanContext:
    """``window`` 是请求时间窗，没给时是计划完整跨度；日历读取跨度由 ``calendar_read_span(window)`` 给出。"""

    rows: List[Dict[str, Any]]
    window: LocalWindow
    time_scope: Dict[str, Any]


def public_resource(kind, key, identities, raw):
    identity = identities[kind][key]
    return {"kind": kind, "resource_ref": identity.ref, "label": raw["name"] if raw is not None else None}
