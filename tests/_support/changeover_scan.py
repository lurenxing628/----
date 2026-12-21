"""Arranged rows and their changeover scans for tests that read changeovers the way a decision source does.

``task`` builds one arranged row on ``MACHINE``; ``saved_side`` stores the rows' compact occupancy as a decision read
decodes it, and ``scan`` / ``changeovers`` scan one window of that saved side through ``ChangeoverScans``.
"""

from datetime import datetime

from core.models.content import read_stored_json
from core.services.workbench.facts.arrangement_segments import HistorySegment, arrangement_segments
from core.services.workbench.facts.changeover_scans import ChangeoverScans
from core.services.workbench.facts.changeovers import EMPTY_ACTUAL_BACKGROUND, SideOccupancy, encode_side_occupancy
from core.services.workbench.facts.decision_read_models import expand_resource_tasks
from core.shared.strict_json import canonical_json

DAY = "2026-09-09"
MACHINE = {"ref": "machine:one", "label": "归档设备"}


def at(hour):
    return DAY + "T" + hour


def instant(value):
    return datetime.fromisoformat(value)


# Every row of these cases starts on DAY: its whole day covers each row's machine time.
WHOLE_DAY = {"start": instant(at("00:00:00")), "end": instant("2026-09-10T00:00:00")}


def task(ref, type_ref, label, start, end, **values):
    return {"row_ref": "row:" + ref, "operation_ref": "operation:" + ref, "batch_ref": "batch:" + ref,
            "batch_label": "B-" + ref, "process_label": "工序 " + ref, "source": "internal", "machine": MACHINE,
            "operator": None, "process_type_ref": type_ref, "process_type_label": label, "start": start, "end": end,
            "retention_reason": "none", **values}


def intervals_of(rows):
    return {row["row_ref"]: (instant(row["start"]), instant(row["end"])) for row in rows}


def occupancy_of(rows, actual=None):
    """The rows' resource occupancy rows and intervals, as every changeover reader builds them."""
    actual_map = actual or {}
    intervals_by_row = intervals_of(rows)
    segments_by_row = {
        row["row_ref"]: arrangement_segments(
            source=row["source"],
            retention_reason=row["retention_reason"],
            interval=intervals_by_row[row["row_ref"]],
            machine=row["machine"],
            operator=row["operator"],
            history=tuple(HistorySegment(s, e, m, o) for s, e, m, o in actual_map.get(row["row_ref"], ())),
        )
        for row in rows
    }
    occupancy, intervals, _ = expand_resource_tasks(rows, segments_by_row)
    return occupancy, intervals


def stored(value):
    """``value`` as the read model stores and reads it back."""
    return read_stored_json(canonical_json(value), dict)


def saved_side(rows, actual=None, entries=()):
    """The rows' saved compact occupancy (``encode_side_occupancy``) as a decision read decodes it; ``entries`` of the
    run's background follow its segments."""
    occupancy, intervals = occupancy_of(rows, actual)
    return SideOccupancy(stored(encode_side_occupancy(occupancy, intervals, intervals_of(rows), entries)))


def scan(rows, actual=None, *, start, end, next_operation_refs=None):
    """The rows' changeover scan from their saved side, as a decision source registers and reads it: its members are
    the side's operations in scope (every row's operation unless a case names its own ``next_operation_refs``)."""
    side = saved_side(rows, actual)
    subjects = {row["operation_ref"] for row in rows} if next_operation_refs is None else next_operation_refs
    scans = ChangeoverScans()
    handle = scans.register("candidate", lambda: side.changeover_input(EMPTY_ACTUAL_BACKGROUND),
                            scope=side.operation_refs & subjects, window=(start, end))
    return scans.scan(handle)


def changeovers(rows, actual=None, **values):
    """The scan's details, as event details show them and the decision read model archives them."""
    return scan(rows, actual, **values).details()
