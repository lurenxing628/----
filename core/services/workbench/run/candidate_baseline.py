"""Compare a candidate with its admission baseline directly from self-contained Schedule rows."""

from collections import Counter

from core.models.workbench_run_baseline import RunBaselineComparison, baseline_reason
from core.models.workbench_run_candidate import reject
from core.models.workbench_run_receipt import PersistedReceipt
from core.services.workbench.facts.candidate_baseline import AdmissionBaseline, invalid_baseline
from core.services.workbench.facts.candidate_projection import (
    baseline_capture,
    candidate_summary,
    validate_single_candidate_receipt,
)
from core.services.workbench.facts.candidate_read_source import (
    CandidateReadSource,
    SavedRun,
    candidate_snapshot_identity,
)
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.candidate_tasks import (
    operation_labels,
    operation_sequence_order,
    validate_candidate_tasks,
)
from core.services.workbench.facts.candidate_values import corrupt
from core.services.workbench.facts.zero_duration import overlaps, point_event_dto


def candidate_interval(task, interval):
    """One arranged task as a comparison side (``RunBaselineComparison``), whichever side it is on."""
    fields = (
        "row_ref", "start", "end", "source", "machine", "operator", "supplier",
        "locked", "data_gaps", "occupied_segments",
    )
    hours = (interval[1] - interval[0]).total_seconds() / 3600
    result = {
        **{key: task[key] for key in fields},
        "elapsed_hours": hours,
        "effective_processing_hours": None,
    }
    if task.get("event_kind") == "point":
        result.update(point_event_dto())
    return result


def _check_raw_task_window(raw_tasks, admission, disposition, *, task_intervals):
    dates = admission.run_input.dates
    start, end = dates.start, dates.end_exclusive
    for row in raw_tasks:
        protected = disposition[row["operation_ref"]]["status"] == "protected" or row["locked"]
        if not protected:
            task_start, task_end = task_intervals[row["row_ref"]]
            if task_start < start or task_end > end:
                invalid_baseline()


def _pair_in_time(row_ref, segment, start, end, *, task_intervals, baseline_intervals):
    cand_start, cand_end = task_intervals[row_ref]
    if overlaps(cand_start, cand_end, start, end):
        return True
    if segment is None:
        return False
    first, last = baseline_intervals[segment["row_ref"]]
    return overlaps(first, last, start, end)


def comparison_row_in_time(row, start, end, *, task_intervals, baseline_intervals):
    cand = row["candidate"]
    if cand is None:
        return True
    return _pair_in_time(
        cand["row_ref"],
        row["baseline_segment"],
        start,
        end,
        task_intervals=task_intervals,
        baseline_intervals=baseline_intervals,
    )


def _raw_in_time(raw_task, baseline_row, start, end, start_us, end_us, *, task_intervals):
    if raw_task is None:
        return True
    cand_start, cand_end = task_intervals[raw_task["row_ref"]]
    if overlaps(cand_start, cand_end, start, end):
        return True
    if baseline_row is None:
        return False
    return overlaps(baseline_row["start_us"], baseline_row["end_us"], start_us, end_us)


def _comparison_labels(facts, ref):
    labels, _ = operation_labels(facts, ref)
    execution = facts.execution[ref]
    return {
        **labels,
        "execution_at_generation": {
            **labels["execution_at_generation"],
            **{
                key: execution[key]
                for key in (
                    "first_actual_start",
                    "confirmed_finish",
                    "unknown_record_count",
                    "records_complete",
                    "quantity_complete",
                    "completion_basis",
                )
            },
            "report_count": len(execution["reports"]),
        },
    }


def _comparison_row(ref, task, segment, admission, disposition, *, task_intervals, closed_out_ids):
    labels = _comparison_labels(admission.facts, ref)
    cand_span = task_intervals[task["row_ref"]] if task is not None else None
    base_span = admission.segment_intervals[segment["row_ref"]] if segment is not None else None
    if task:
        status = "scheduled"
    elif ref not in admission.selected or disposition[ref]["op_id"] in closed_out_ids:
        # An official-plan operation outside the admitted batches, or closed out before this run's window,
        # has no candidate arrangement to schedule.
        status = None
    else:
        status = "skipped" if disposition[ref]["status"] == "skipped" else "unscheduled"
    # Both sides carry the occupied resource refs: the baseline segment from the admission baseline, the candidate
    # side from its projected task, so a resource focus matches either side by the same rule.
    candidate = None
    if task:
        candidate = candidate_interval(task, cand_span)
        candidate["occupied_machine_refs"] = task["occupied_machine_refs"]
        candidate["occupied_operator_refs"] = task["occupied_operator_refs"]
    return RunBaselineComparison(
        ref,
        task["row_ref"] if task else None,
        labels,
        candidate,
        segment,
        ref in admission.selected,
        status,
        candidate_interval=cand_span,
        baseline_interval=base_span,
    ).to_dict()


class WorkbenchRunCandidateBaselineQueryService:
    def __init__(self, conn):
        self.store = CandidateStore(conn)

    def baseline(self, scope, *, bind_snapshot):
        store = self.store
        with store.snapshot():
            run_ref = store.candidate_run(scope.candidate_ref)
            run = store.run(run_ref)
            receipt = store.receipt(run)
            if not isinstance(receipt, PersistedReceipt) or scope.candidate_ref not in receipt.candidates_by_ref:
                corrupt()
            capture = store.capture(run_ref)
            saved = SavedRun(run, receipt, capture, store.generation_facts(capture), store)
            baseline = saved.facts.baseline
            source_state = {
                "plan_ref": baseline["plan_ref"],
                "version": baseline["version"],
                "available": baseline["version"] is not None,
            }
            snapshot = bind_snapshot(
                scope.scope(),
                {**candidate_snapshot_identity(run_ref, scope.candidate_ref), "baseline_source": source_state},
            )
            candidate = store.candidate(scope.candidate_ref)
            validate_single_candidate_receipt(candidate, receipt)
            source = CandidateReadSource.of(saved, candidate, validate_candidate_tasks(store, candidate, saved.facts))
            admission, refs, raw_by_ref = self._source(source)
            return self._baseline(source, admission, refs, raw_by_ref, scope), snapshot

    @staticmethod
    def _source(source):
        admission = AdmissionBaseline(source.capture, source.facts, source.disposition)
        # ``validate_candidate_tasks`` already bound each saved row's ``op_id`` to its ``operation_ref``.
        raw_by_ref = {row["operation_ref"]: row for row in source.raw_tasks}
        refs = sorted(admission.selected | set(admission.by_operation))
        if not set(raw_by_ref) <= admission.selected:
            invalid_baseline()
        _check_raw_task_window(source.raw_tasks, admission, source.disposition, task_intervals=source.task_intervals)
        return admission, refs, raw_by_ref

    def _baseline(self, source, admission, refs, raw_by_ref, scope):
        target_refs = refs
        if scope.batch_ref is not None:
            known_batches = {admission.facts.operation_batch_ref(ref) for ref in refs}
            if scope.batch_ref not in known_batches:
                reject("entity_not_found", "该批次不在排产时的对照范围内，请重新选择。", 404)
            target_refs = [ref for ref in target_refs if admission.facts.operation_batch_ref(ref) == scope.batch_ref]
        if scope.window is not None:
            start, end = scope.window.start, scope.window.end
            start_us, end_us = scope.window.bounds_us
            target_refs = [
                ref
                for ref in target_refs
                if _raw_in_time(
                    raw_by_ref.get(ref),
                    admission.by_operation.get(ref),
                    start,
                    end,
                    start_us,
                    end_us,
                    task_intervals=source.task_intervals,
                )
            ]
        segment_by_ref = {ref: admission.operation_segment(ref) for ref in target_refs}
        target_raw_tasks = [raw_by_ref[ref] for ref in target_refs if ref in raw_by_ref]
        task_by_ref = {task["operation_ref"]: task for task in source.project_tasks(target_raw_tasks)}
        closed_out_ids = source.closed_out_op_ids
        rows = [
            _comparison_row(
                ref,
                task_by_ref.get(ref),
                segment_by_ref[ref],
                admission,
                source.disposition,
                task_intervals=source.task_intervals,
                closed_out_ids=closed_out_ids,
            )
            for ref in target_refs
        ]

        def key(row):
            if scope.sort == "sequence":
                return operation_sequence_order(row)
            side = row["candidate"] or row["baseline_segment"]
            return side is None, side[scope.sort] if side is not None else "", row["operation_ref"]

        rows = sorted(rows, key=key, reverse=scope.order == "desc")
        return self._dto(
            source.run,
            candidate_summary(
                source.candidate,
                source.disposition,
                scheduled_op_ids=source.scheduled_op_ids,
                closed_out_ids=closed_out_ids,
            ),
            admission,
            rows,
            len(refs),
            scope,
        )

    @staticmethod
    def _dto(run, candidate, admission, rows, count, scope):
        available = any(row["comparison_available"] for row in rows)
        captured = admission.baseline["version"] is not None
        reason = None if available else baseline_reason("no_comparable_operations" if captured else "no_admission_baseline")
        return {
            "candidate": candidate,
            "generation": {
                "run_ref": run["run_ref"],
                "accepted_at": run["accepted_at"],
                "finished_at": run["finished_at"],
                "metadata_basis": "captured_at_run_admission",
                "execution_basis": "captured_at_run_admission",
                "input": admission.run_input.settings,
            },
            "baseline": {
                **baseline_capture(admission.baseline, run["accepted_at"]),
                "available": captured,
                "comparison_available": available,
                "reason": reason,
            },
            "comparisons": rows,
            "operation_count": len(rows),
            "full_operation_count": count,
            "counts": dict(Counter(row["status"] for row in rows)),
            "execution_affected_count": sum(row["execution_affected"] for row in rows),
            "time_scope": {
                "range_start": scope.range_start,
                "range_end": scope.range_end,
                "interval": "half_open_overlap",
                "membership": "either_side_overlap",
                "counterpart_policy": "retain_complete_counterpart",
                "time_basis": "factory_local",
                "unplanned_policy": "included_without_time_interval",
                "unknown_or_zero_interval_policy": "included_without_time_interval",
            },
            "batch_ref": scope.batch_ref,
            "delta_basis": "candidate_minus_admission_baseline",
            "duration_basis": "elapsed_wall_clock_hours_not_effective_processing",
            "data_gaps": [
                baseline_reason(code)
                for code in ("effective_hours_not_recorded", "not_an_optimization_score")
            ],
        }
