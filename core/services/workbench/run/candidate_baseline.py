"""Compare a candidate with its admission baseline directly from self-contained Schedule rows."""

from collections import Counter

from core.models.enums import RetentionReason
from core.models.workbench_run_baseline import RunBaselineComparison, baseline_reason
from core.models.workbench_run_candidate import reject
from core.services.workbench.facts.arrangement_segments import (
    arrangement_overlaps_window,
    frozen_history_segments,
    occupied_segments_overlap_window,
)
from core.services.workbench.facts.candidate_baseline import AdmissionBaseline, invalid_baseline
from core.services.workbench.facts.candidate_projection import baseline_capture
from core.services.workbench.facts.candidate_read_source import CandidateReadSource, saved_candidate_catalog
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.candidate_tasks import (
    operation_labels,
    operation_sequence_order,
    validate_candidate_tasks,
)
from core.services.workbench.facts.zero_duration import point_event_dto
from core.shared.local_datetime import row_interval

from .candidates import load_scoped_candidate


def candidate_interval(task, interval):
    """One arranged task as a comparison side (``RunBaselineComparison``), whichever side it is on."""
    fields = (
        "row_ref",
        "start",
        "end",
        "source",
        "machine",
        "operator",
        "supplier",
        "retention_reason",
        "data_gaps",
        "occupied_segments",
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


def _check_raw_task_window(raw_tasks, admission, *, task_intervals):
    """Every task the run arranged anew lies in its window. A task kept as it was may lie outside: each carries its
    retention reason, a protected operation's included (an execution seed is ``report_protected``, a merged external
    group's member ``group_derived``)."""
    dates = admission.run_input.dates
    start, end = dates.start, dates.end_exclusive
    for row in raw_tasks:
        if row["retention_reason"] == RetentionReason.NONE.value:
            task_start, task_end = task_intervals[row["row_ref"]]
            if task_start < start or task_end > end:
                invalid_baseline()


#: How a comparison pair belongs to the requested time range (``pair_in_time``), as both comparison reads report it.
COMPARISON_TIME_POLICY = {
    "interval": "half_open_overlap",
    "membership": "either_side_overlap",
    "counterpart_policy": "retain_complete_counterpart",
    "time_basis": "factory_local",
    "unplanned_policy": "included_without_time_interval",
    "unknown_or_zero_interval_policy": "arranged_side_decides_point_at_instant",
}


def pair_in_time(candidate, baseline, start, end, *, candidate_segments, baseline_segments):
    """Whether a comparison pair belongs to the half-open range ``[start, end)`` (``COMPARISON_TIME_POLICY``).

    ``candidate`` and ``baseline`` are the two sides' intervals, ``None`` for a side without an arrangement: either side
    overlapping the range (by its own interval/point or any frozen historical segment) keeps the pair, so a side
    without one leaves it to the other; only a pair neither side arranged has no interval and always stays."""
    if candidate is None and baseline is None:
        return True
    return any(
        side is not None and occupied_segments_overlap_window(side, segs, start, end)
        for side, segs in ((candidate, candidate_segments), (baseline, baseline_segments))
    )


def _comparison_labels(admission, ref):
    """An admitted operation's labels as the run archived it; an operation only the official plan arranged reads that
    plan's own row and batch head (``baseline_operation_labels``), and has no execution at admission once deleted."""
    facts = admission.facts
    if ref in admission.selected:
        labels, _ = operation_labels(facts, ref)
    else:
        labels = facts.baseline_operation_labels(admission.by_operation[ref])
    if labels["execution_at_generation"] is None:
        return labels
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
    labels = _comparison_labels(admission, ref)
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

    def baseline(self, scope, *, bind_snapshot, continuation: bool):
        """与候选工作区同一读序（``load_scoped_candidate``）：续读先按归属标量核票，错范围或另一候选的票不再读回执与运行
        归档；首读直接读完整候选行后签票。对照的基线是运行受理时归档的正式计划，受理后不可改，票据只绑候选与它的运行。"""
        store = self.store
        with store.snapshot():
            saved, candidate, snapshot = load_scoped_candidate(
                store, scope, bind_snapshot=bind_snapshot, continuation=continuation
            )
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
        _check_raw_task_window(source.raw_tasks, admission, task_intervals=source.task_intervals)
        return admission, refs, raw_by_ref

    def _baseline(self, source, admission, refs, raw_by_ref, scope):
        target_refs = refs
        if scope.batch_ref is not None:
            # 对照范围的批次：本次受理的批次与基线版本的全部批次头；原版整批待料、本次没选的批次没有可对照的工序。
            batch_of = {ref: admission.facts.member_batch_ref(ref) for ref in refs}
            if scope.batch_ref not in set(batch_of.values()) | admission.facts.baseline_batch_refs:
                reject("entity_not_found", "该批次不在排产时的对照范围内，请重新选择。", 404)
            target_refs = [ref for ref in target_refs if batch_of[ref] == scope.batch_ref]
        if scope.window is not None:
            start, end = scope.window.start, scope.window.end
            facts = source.facts
            task_intervals, baseline_rows = source.task_intervals, admission.by_operation
            frozen_by_op = admission.baseline["frozen_segments"]

            def _ref_in_window(ref: str) -> bool:
                cand_row = raw_by_ref.get(ref)
                base_row = baseline_rows.get(ref)
                if cand_row is None and base_row is None:
                    return True
                if cand_row is not None and arrangement_overlaps_window(
                    task_intervals[cand_row["row_ref"]],
                    facts.execution_history_segments(ref) if cand_row["source"] == "internal" else (),
                    start,
                    end,
                ):
                    return True
                return base_row is not None and arrangement_overlaps_window(
                    row_interval(base_row),
                    frozen_history_segments(frozen_by_op.get(ref)) if base_row["source"] == "internal" else (),
                    start,
                    end,
                )

            target_refs = [ref for ref in target_refs if _ref_in_window(ref)]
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

        desc = scope.order == "desc"
        if scope.sort == "sequence":
            rows = sorted(rows, key=operation_sequence_order, reverse=desc)
        else:
            timed, untimed = [], []
            for row in rows:
                side = row["candidate"] or row["baseline_segment"]
                if side is None:
                    untimed.append(row)
                else:
                    timed.append((side[scope.sort], row["operation_ref"], row))
            timed.sort(key=lambda item: (item[0], item[1]), reverse=desc)
            rows = [item[2] for item in timed] + untimed
        return self._dto(
            source.run,
            saved_candidate_catalog(self.store, source.candidate),
            admission,
            rows,
            len(refs),
            scope,
        )

    @staticmethod
    def _dto(run, candidate, admission, rows, count, scope):
        available = any(row["comparison_available"] for row in rows)
        captured = admission.baseline["version"] is not None
        reason = (
            None if available else baseline_reason("no_comparable_operations" if captured else "no_admission_baseline")
        )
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
            "time_scope": {"range_start": scope.range_start, "range_end": scope.range_end, **COMPARISON_TIME_POLICY},
            "batch_ref": scope.batch_ref,
            "delta_basis": "candidate_minus_admission_baseline",
            "duration_basis": "elapsed_wall_clock_hours_not_effective_processing",
            "data_gaps": [
                baseline_reason(code) for code in ("effective_hours_not_recorded", "not_an_optimization_score")
            ],
        }
