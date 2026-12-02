"""Saved workbench tasks adapt to the same actual-type sequence as evaluation."""

from datetime import datetime

from core.algorithm_contracts.changeover_events import ChangeoverArrangement, project_changeover_events

from .resource_intervals import occupancy_key


def changeover_projection(occupancy, *, start: datetime, end: datetime, work_available: bool, next_operation_refs,
                          task_intervals):
    """The actual-type changeover events of one side's resource occupancy rows (``resource_intervals``) over its
    whole arrangement, ``task_intervals`` keyed by ``occupancy_key``: each occupied segment counts on its own machine,
    and the window ``[start, end)`` selects the members among ``next_operation_refs``, the operations in scope. A
    predecessor outside the window still decides a member's changeover; a side without saved arrangements
    (``work_available`` false) stays unknown, never zero. A trial counts its whole sequence through the shared
    ``project_changeover_events`` without a window."""
    arrangements = []
    if work_available:
        for task in occupancy:
            interval = task_intervals[occupancy_key(task)]
            machine, segment_index = task["machine"], task["segment_index"]
            arrangements.append(ChangeoverArrangement(
                machine_ref=machine["ref"] if machine is not None else None,
                machine_label=machine["label"] if machine is not None else None,
                operation_ref=task["operation_ref"], row_ref=task["row_ref"], segment_index=segment_index,
                type_ref=task["process_type_ref"], type_label=task["process_type_label"],
                start=interval[0], end=interval[1], source=task["source"],
                sort_key=(task["operation_ref"], task["row_ref"], -1 if segment_index is None else segment_index)))
    return project_changeover_events(
        arrangements, start=start, end=end, work_available=work_available, next_operation_refs=next_operation_refs)
