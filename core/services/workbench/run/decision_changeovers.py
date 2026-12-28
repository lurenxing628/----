"""The shared actual-type events under the decision's fixed next-start window."""

from core.models.workbench_run_candidate import local_time
from core.services.workbench.facts.changeover_scans import ChangeoverScan
from core.services.workbench.facts.decision_metrics import (
    COVERAGE_MEMBER_FIELDS,
    METRIC_DEFINITIONS_BY_KEY,
    metric_delta,
)
from core.services.workbench.facts.decision_read_models import build_changeover_metrics

from .decision_impact import drill_target


def _segment_text(segment_index):
    return "" if segment_index is None else str(segment_index)


def changeover_event_ref(side, event):
    """One changeover's identity on its side: the machine and both occupied rows with their segment indexes, so one
    pair of operations changing over on several machines keeps one identity per machine and segment pair. A
    predecessor no row holds (completed work, ``unarranged_actual_arrangements``) is named by its operation."""
    previous = event["previous_row_ref"]
    if previous is None:
        previous = "actual:" + event["previous_operation_ref"]
    return ":".join(
        (
            side,
            event["machine_ref"],
            previous,
            _segment_text(event["previous_segment_index"]),
            event["next_row_ref"],
            _segment_text(event["next_segment_index"]),
        )
    )


def changeover_event_drill(
    source,
    event,
    *,
    prefix: str,
    side: str,
    candidate_ref: str,
    batch_ref: str,
    operation_ref: str,
    row_ref: str,
    window_bounds,
    task_bounds,
    comparison_tab=None,
):
    before = side == "reference"
    drill = drill_target(
        source,
        batch_ref=batch_ref,
        operation_ref=operation_ref,
        before=before,
        window_bounds=window_bounds,
        task_bounds=task_bounds,
    )
    if drill is None:
        return None
    if not before or source.comparison_mode == "admission_official":
        drill["candidate_ref"] = candidate_ref
    view = "full_candidate" if operation_ref not in source.operation_refs else source.resource_view
    drill.update(
        resource_ref=event["machine_ref"],
        resource_kind="machine",
        resource_view=view,
        selected_row_ref=row_ref,
    )
    if comparison_tab is not None:
        drill["comparison_tab"] = comparison_tab
    segment_index = event[prefix + "_display_segment_index"]
    if segment_index is not None:
        drill["selected_segment_index"] = segment_index
    return drill


def _sort_changeover_rows(rows, filters, *, tie_key):
    sort_key = filters["sort"]
    ordered, unknown = [], []
    for row in sorted(rows, key=tie_key):
        (unknown if row[sort_key] is None else ordered).append(row)
    ordered.sort(key=lambda item: item[sort_key], reverse=filters["order"] == "desc")
    return ordered + unknown


class DecisionChangeovers:
    def __init__(self, source):
        self.source = source
        self._events, self._metrics = {}, {}

    def scan(self, key) -> ChangeoverScan:
        """This side's changeovers under the decision's fixed window (``DecisionSource.changeover_scan``): the
        request's changeover batch scans each side and window once."""
        return self.source.changeover_scan(self.source.computation_key(key))

    def events(self, key):
        key = self.source.computation_key(key)
        if key not in self._events:
            self._events[key] = self.scan(key).events()
        return self._events[key]

    def metrics(self, key):
        key = self.source.computation_key(key)
        if key not in self._metrics:
            self._metrics[key] = build_changeover_metrics(self.scan(key).summary())
        return self._metrics[key]

    def _endpoint_task(self, comp_key, operation_ref, row_ref):
        return (
            self.source.actual_background.labels(operation_ref)
            if row_ref is None
            else self.source.side_occupancy(comp_key).row(operation_ref)
        )

    @staticmethod
    def _endpoint_payload(task):
        return {
            "operation_ref": task["operation_ref"],
            "batch_ref": task["batch_ref"],
            "batch_label": task["batch_label"],
            "process_label": task["process_label"],
            "type_ref": task["process_type_ref"],
            "type_label": task["process_type_label"],
        }

    def _raw_events(self, key, side, *, machine_ref=None, sort_key: str = "next_start"):
        comp = self.source.computation_key(key)
        scan = self.scan(comp)
        raw_events = scan.raw_events()
        if not raw_events:
            return []
        result = []
        if sort_key == "next_start":
            for event in raw_events:
                m_ref = scan.event_machine_ref(event)
                if machine_ref is not None and m_ref != machine_ref:
                    continue
                result.append(
                    {
                        sort_key: scan.event_next_start_us(event),
                        "event_side": side,
                        "_tie_key": (side, m_ref or "", event.sequence, event.previous_idx, event.current_idx),
                        "_event": event,
                        "_scan": scan,
                        "_key": comp,
                    }
                )
        elif sort_key == "machine_label":
            for event in raw_events:
                m_ref = scan.event_machine_ref(event)
                if machine_ref is not None and m_ref != machine_ref:
                    continue
                result.append(
                    {
                        sort_key: scan.event_machine_label(event),
                        "event_side": side,
                        "_tie_key": (side, m_ref or "", event.sequence, event.previous_idx, event.current_idx),
                        "_event": event,
                        "_scan": scan,
                        "_key": comp,
                    }
                )
        else:
            occupancy = self.source.side_occupancy(comp)
            for event in raw_events:
                m_ref = scan.event_machine_ref(event)
                if machine_ref is not None and m_ref != machine_ref:
                    continue
                result.append(
                    {
                        sort_key: occupancy.row(scan.event_next_operation_ref(event))["batch_label"],
                        "event_side": side,
                        "_tie_key": (side, m_ref or "", event.sequence, event.previous_idx, event.current_idx),
                        "_event": event,
                        "_scan": scan,
                        "_key": comp,
                    }
                )
        return result

    def _raw_overlaps(self, key, side, *, machine_ref):
        comp = self.source.computation_key(key)
        overlaps = [
            issue
            for issue in self.scan(comp).issues()
            if issue["code"] == "arrangement_conflict" and (machine_ref is None or issue["machine_ref"] == machine_ref)
        ]
        result = []
        for issue in overlaps:
            current = self._endpoint_task(comp, issue["next_operation_ref"], issue["next_row_ref"])
            result.append(
                {
                    "event_side": side,
                    "machine_label": issue["machine_label"],
                    "next_start": issue["next_start"],
                    "next_batch_id": current["batch_label"],
                    "_tie_key": (
                        side,
                        issue["machine_ref"],
                        issue["previous_operation_ref"],
                        issue["previous_row_ref"] or "",
                        issue["previous_start"],
                        issue["previous_end"],
                        issue["next_operation_ref"],
                        issue["next_row_ref"] or "",
                        issue["next_start"],
                        issue["next_end"],
                    ),
                    "_value": issue,
                    "_next": current,
                    "_key": comp,
                }
            )
        return result

    def _materialize_event(self, raw_event, *, window_bounds, include_drill: bool):
        source = self.source
        comp = raw_event["_key"]
        side = raw_event["event_side"]
        value = raw_event["_scan"].materialize_event(raw_event["_event"])
        current = source.side_occupancy(comp).row(value["next_operation_ref"])
        # A predecessor no row holds is archived historical work (closed-out or unscheduled paused/WIP): show the
        # labels the run saved with it and leave its Gantt drill unset.
        unarranged = value["previous_row_ref"] is None
        previous = self._endpoint_task(comp, value["previous_operation_ref"], value["previous_row_ref"])
        row = {
            **value,
            "event_ref": changeover_event_ref(side, value),
            "event_side": side,
            "predecessor_outside_window": local_time(value["previous_start"]) < window_bounds[0],
            "data_gaps": []
            if value["state"] == "complete"
            else [{"code": "arrangement_conflict", "message": "此设备的实际安排存在重叠。"}],
            "previous": self._endpoint_payload(previous),
            "next": self._endpoint_payload(current),
        }
        if include_drill:
            located = (("next", current),) if unarranged else (("previous", previous), ("next", current))
            row["drill"] = {
                "previous": None,
                **{
                    name: changeover_event_drill(
                        source,
                        value,
                        prefix=name,
                        side=side,
                        candidate_ref=source.selected_ref,
                        batch_ref=task["batch_ref"],
                        operation_ref=task["operation_ref"],
                        row_ref=task["row_ref"],
                        window_bounds=window_bounds,
                        task_bounds=task["bounds"],
                        comparison_tab="changeovers",
                    )
                    for name, task in located
                },
            }
        return row

    def _materialize_overlap(self, raw_overlap, *, window_bounds):
        value = raw_overlap["_value"]
        previous = self._endpoint_task(raw_overlap["_key"], value["previous_operation_ref"], value["previous_row_ref"])
        current = raw_overlap["_next"]
        return {
            **value,
            "record_kind": "arrangement_conflict",
            "event_ref": None,
            "event_side": raw_overlap["event_side"],
            "sequence": None,
            "predecessor_outside_window": local_time(value["previous_start"]) < window_bounds[0],
            "overlap": True,
            "conflict": True,
            "state": "partial",
            "data_gaps": [{"code": value["code"], "message": value["message"]}],
            "previous": self._endpoint_payload(previous),
            "next": self._endpoint_payload(current),
        }

    def _filtered_sides(self, filters):
        side_filter = filters["event_side"]
        sides = []
        if side_filter in ("all", "reference"):
            sides.append(("reference", "reference"))
        if side_filter in ("all", "selected"):
            sides.append((self.source.selected_ref, "selected"))
        return sides

    def _sorted_events(self, filters):
        machine_ref = filters["machine_ref"]
        sort_key = filters["sort"]
        raw_rows = [
            row
            for key, side in self._filtered_sides(filters)
            for row in self._raw_events(key, side, machine_ref=machine_ref, sort_key=sort_key)
        ]
        return _sort_changeover_rows(raw_rows, filters, tie_key=lambda item: item["_tie_key"])

    def _materialized(self, rows, *, include_drill: bool):
        window_bounds = self.source.window_bounds
        return [self._materialize_event(row, window_bounds=window_bounds, include_drill=include_drill) for row in rows]

    def paged_impacts(self, filters, *, offset, size):
        """One page of the type events in ``filters``, in their order, and their total."""
        rows = self._sorted_events(filters)
        return self._materialized(rows[offset : offset + size], include_drill=True), len(rows)

    def impacts(self, filters):
        """Every type event in ``filters``, in their order (without UI drill targets)."""
        return self._materialized(self._sorted_events(filters), include_drill=False)

    def overlap_diagnostics(self, filters):
        """Every arrangement overlap diagnostic in ``filters``, filtered by side and machine and materialized."""
        machine_ref = filters["machine_ref"]
        raw_rows = [
            row
            for key, side in self._filtered_sides(filters)
            for row in self._raw_overlaps(key, side, machine_ref=machine_ref)
        ]
        sorted_rows = _sort_changeover_rows(raw_rows, filters, tie_key=lambda item: item["_tie_key"])
        window_bounds = self.source.window_bounds
        return [self._materialize_overlap(row, window_bounds=window_bounds) for row in sorted_rows]

    def materialize_export(self, filters) -> None:
        """Register the changeover scan of each side ``filters`` names, the only scans ``export_items`` reads."""
        for key, _side in self._filtered_sides(filters):
            self.source.materialize_changeovers(key)

    def export_items(self, filters):
        """Every type event followed by every filtered arrangement overlap diagnostic for unified CSV/XLSX export."""
        events = [{"record_kind": "changeover", **row} for row in self.impacts(filters)]
        return events + self.overlap_diagnostics(filters)

    def public_summary(self):
        before, after = (self.metrics(key) for key in ("reference", self.source.selected_ref))
        deltas = {key: metric_delta(METRIC_DEFINITIONS_BY_KEY[key], after[key], before[key]) for key in after}
        sides = {}
        for side, key, metrics in (("before", "reference", before), ("after", self.source.selected_ref, after)):
            scan = self.scan(key)
            sides[side] = {
                **{
                    name: {field: value for field, value in item.items() if field not in COVERAGE_MEMBER_FIELDS}
                    for name, item in metrics.items()
                },
                "state": scan.state,
                "conflict": scan.conflict,
                "conflict_count": scan.conflict_count,
                "unknown_count": scan.unknown_count,
                "issues": scan.issues(),
            }
        return {"scope": "fixed_changeover_window", **sides, "deltas": deltas}
