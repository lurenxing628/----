"""The shared actual-type events under the decision's fixed next-start window."""

from core.models.workbench_run_candidate import local_time
from core.services.workbench.facts.changeovers import changeover_projection
from core.services.workbench.facts.decision_metrics import (
    COVERAGE_MEMBER_FIELDS,
    metric_definitions,
    metric_delta,
)
from core.services.workbench.facts.decision_read_models import build_changeover_metrics

from .decision_impact import drill_target


def _segment_text(segment_index):
    return "" if segment_index is None else str(segment_index)


def changeover_event_ref(side, event):
    """One changeover's identity on its side: the machine and both occupied rows with their segment indexes, so one
    pair of operations changing over on several machines keeps one identity per machine and segment pair."""
    return ":".join((side, event["machine_ref"], event["previous_row_ref"], _segment_text(event["previous_segment_index"]),
                     event["next_row_ref"], _segment_text(event["next_segment_index"])))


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
    segment_index = event[prefix + "_segment_index"]
    if segment_index is not None:
        drill["selected_segment_index"] = segment_index
    return drill


class DecisionChangeovers:
    def __init__(self, source):
        self.source = source
        self._summaries, self._events, self._metrics = {}, {}, {}

    def _compute(self, key):
        occupancy, intervals, _ = self.source.occupancy(key)
        start, end = self.source.window_bounds
        projected = changeover_projection(
            occupancy, start=start, end=end, work_available=self.source.arrangement_available(key),
            next_operation_refs=self.source.operation_refs, task_intervals=intervals,
        )
        self._summaries[key] = projected
        self._events[key] = projected["events"]

    def _summary(self, key):
        key = self.source.computation_key(key)
        if key not in self._summaries:
            data = self.source.precomputed_changeovers(key)
            if data is not None:
                self._summaries[key] = data
            else:
                self._compute(key)
        return self._summaries[key]

    def events(self, key):
        key = self.source.computation_key(key)
        if key not in self._events:
            data = self.source.precomputed_changeover_events(key)
            if data is not None:
                self._events[key] = data
            else:
                self._compute(key)
        return self._events[key]

    def metrics(self, key):
        key = self.source.computation_key(key)
        if key not in self._metrics:
            self._metrics[key] = build_changeover_metrics(self._summary(key))
        return self._metrics[key]

    def _raw_events(self, key, side, *, machine_ref=None):
        events = self.events(key)
        if machine_ref is not None:
            events = [value for value in events if value["machine_ref"] == machine_ref]
        if not events:
            return []
        # One arranged task per operation and side, indexed once per computation and shared by a self-comparison.
        arranged = self.source.operation_arrangements(key)
        result = []
        for value in events:
            previous, current = arranged[value["previous_operation_ref"]], arranged[value["next_operation_ref"]]
            result.append({
                "event_ref": changeover_event_ref(side, value),
                "event_side": side,
                "machine_ref": value["machine_ref"],
                "machine_label": value["machine_label"],
                "next_start": value["next_start"],
                "next_batch_id": current["batch_label"],
                "_value": value,
                "_previous": previous,
                "_next": current,
                "_key": key,
            })
        return result

    def _materialize_event(self, raw_event, *, window_bounds, include_drill: bool):
        source = self.source
        value = raw_event["_value"]
        side = raw_event["event_side"]
        key = raw_event["_key"]
        previous, current = raw_event["_previous"], raw_event["_next"]
        row = {
            **value,
            "event_ref": raw_event["event_ref"],
            "event_side": side,
            "predecessor_outside_window": local_time(value["previous_start"]) < window_bounds[0],
            "data_gaps": [] if value["state"] == "complete" else [{"code": "arrangement_conflict", "message": "此设备的实际安排存在重叠。"}],
            **{
                name: {
                    "operation_ref": task["operation_ref"],
                    "batch_ref": task["batch_ref"],
                    "batch_label": task["batch_label"],
                    "process_label": task["process_label"],
                    "type_ref": task["process_type_ref"],
                    "type_label": task["process_type_label"],
                }
                for name, task in (("previous", previous), ("next", current))
            },
        }
        if include_drill:
            intervals = source.task_intervals(key)
            row["drill"] = {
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
                    task_bounds=intervals[task["row_ref"]],
                    comparison_tab="changeovers",
                )
                for name, task in (("previous", previous), ("next", current))
            }
        return row

    def _sorted_events(self, filters):
        side_filter = filters["event_side"]
        machine_ref = filters["machine_ref"]
        raw_rows = []
        if side_filter in ("all", "reference"):
            raw_rows.extend(self._raw_events("reference", "reference", machine_ref=machine_ref))
        if side_filter in ("all", "selected"):
            raw_rows.extend(self._raw_events(self.source.selected_ref, "selected", machine_ref=machine_ref))
        sort_key = filters["sort"]
        ordered, unknown = [], []
        for row in sorted(raw_rows, key=lambda item: item["event_ref"]):
            (unknown if row[sort_key] is None else ordered).append(row)
        ordered.sort(key=lambda item: item[sort_key], reverse=filters["order"] == "desc")
        return ordered + unknown

    def _materialized(self, rows, *, include_drill: bool):
        window_bounds = self.source.window_bounds
        return [
            self._materialize_event(row, window_bounds=window_bounds, include_drill=include_drill)
            for row in rows
        ]

    def paged_impacts(self, filters, *, offset, size):
        """One page of the type events in ``filters``, in their order, and their total."""
        rows = self._sorted_events(filters)
        return self._materialized(rows[offset:offset + size], include_drill=True), len(rows)

    def impacts(self, filters):
        """Every type event in ``filters``, in their order: what an export writes (without UI drill targets)."""
        return self._materialized(self._sorted_events(filters), include_drill=False)

    def public_summary(self):
        before, after = (self.metrics(key) for key in ("reference", self.source.selected_ref))
        definitions = {item["key"]: item for item in metric_definitions()}
        deltas = {key: metric_delta(definitions[key], after[key], before[key]) for key in after}
        sides = {}
        for side, key, metrics in (("before", "reference", before), ("after", self.source.selected_ref, after)):
            projected = self._summary(key)
            sides[side] = {
                **{name: {field: value for field, value in item.items() if field not in COVERAGE_MEMBER_FIELDS} for name, item in metrics.items()},
                **{name: projected[name] for name in ("state", "conflict", "conflict_count", "unknown_count", "issues")},
            }
        return {"scope": "fixed_changeover_window", **sides, "deltas": deltas}
