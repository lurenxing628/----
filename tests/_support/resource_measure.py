"""Resource occupancy rows and saved calendars for tests that measure resources through the kernel.

``saved_calendar`` builds the archived calendar tables a decision read keeps (``ArchivedCalendar``); ``measure``
puts arranged rows over a window in a ``ResourceTaskIndex`` and ``resource_calendar`` projects one resource's
natural days of that window, the two inputs every index read takes.
"""

import json
from datetime import datetime

from core.infrastructure.migration_state import CURRENT_SCHEMA_VERSION
from core.services.workbench.facts.archived_calendar import ArchivedCalendar
from core.services.workbench.facts.resource_calendar import ResourceCalendar
from core.services.workbench.facts.resource_projection import ResourceTaskIndex

MACHINE = {"ref": "m:lathe", "kind": "machine", "label": "归档设备", "saved_id": "M1"}
OPERATOR = {"ref": "o:worker", "kind": "operator", "label": "归档人员", "saved_id": "O1"}
DAY = "2026-09-09"


def at(hour, day=DAY):
    return day + "T" + hour


def task(row, operation, start, end, **values):
    """One resource occupancy row (``resource_intervals``): a whole arranged row unless ``segment_index`` is given."""
    return {
        "row_ref": row,
        "segment_index": None,
        "operation_ref": operation,
        "batch_ref": "b:one",
        "batch_label": "批次",
        "process_label": operation,
        "source": "internal",
        "machine": MACHINE,
        "operator": OPERATOR,
        "start": start,
        "end": end,
        "retention_reason": "none",
        **values,
    }


def task_interval_map(tasks):
    return {
        (row["row_ref"], row["segment_index"]): (
            datetime.fromisoformat(row["start"]),
            datetime.fromisoformat(row["end"]),
        )
        for row in tasks
    }


def _day_row(date, periods, **owner):
    """One saved calendar day: its shift periods ``(start, end)`` as ``HH:MM`` (an end before its start runs past
    midnight); no period is a known day without work time."""
    return {
        **owner,
        "date": date,
        "day_type": "workday" if periods else "holiday",
        "efficiency_bp": 10000,
        "allow_normal": "yes",
        "allow_urgent": "no",
        "remark": None,
        "periods_json": json.dumps([{"start": start, "end": end, "day_offset": 0} for start, end in periods]),
    }


def saved_calendar(machine_days=None, operator_days=None):
    """The archived calendar of ``MACHINE`` and ``OPERATOR``: the machine works the global days ``machine_days``
    (``{date: [(start, end), ...]}``), every other date known without work time; the operator is bound to a shift
    profile the archive no longer holds, so only its personal ``operator_days`` are known and every other day is
    unknown."""
    return ArchivedCalendar(
        {
            "SchemaVersion": [{"id": 1, "version": CURRENT_SCHEMA_VERSION}],
            "WorkbenchEntityRefs": [
                {"kind": resource["kind"], "ref": resource["ref"], "entity_key": resource["saved_id"], "active": 1}
                for resource in (MACHINE, OPERATOR)
            ],
            "Machines": [{"machine_id": MACHINE["saved_id"], "name": MACHINE["label"], "status": "active"}],
            "Operators": [
                {
                    "operator_id": OPERATOR["saved_id"],
                    "name": OPERATOR["label"],
                    "status": "active",
                    "max_concurrent_machines": 1,
                }
            ],
            "WorkCalendar": [_day_row(date, periods) for date, periods in sorted((machine_days or {}).items())],
            "OperatorCalendar": [
                _day_row(date, periods, operator_id=OPERATOR["saved_id"])
                for date, periods in sorted((operator_days or {}).items())
            ],
            "MachineDowntimes": [],
            "WorkbenchOperatorProfiles": [
                {"operator_id": OPERATOR["saved_id"], "shift_profile_id": "retired-shift", "skills_declared": 0}
            ],
            "WorkbenchShiftProfiles": [],
            "WorkbenchShiftPatternDays": [],
            "WorkbenchCalendarDefaults": [{"singleton": 1, "periods_json": "[]"}],
        }
    )


def measure(rows, start, end, calendar, *, cross_window=False, **options):
    """An index of ``rows`` over ``[start, end]`` (local time texts) measured against ``calendar``."""
    return ResourceTaskIndex(
        rows,
        datetime.fromisoformat(start),
        datetime.fromisoformat(end),
        calendar=calendar,
        cross_window=cross_window,
        task_intervals=task_interval_map(rows),
        **options,
    )


def resource_calendar(calendar, resource, start, end):
    """``resource``'s natural days of ``[start, end]`` (local time texts) in ``calendar``."""
    ((_resource, projected),) = calendar.project(
        [resource], datetime.fromisoformat(start), datetime.fromisoformat(end)
    ).resources
    return ResourceCalendar(projected["days"])
