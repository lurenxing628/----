"""Each trial row's facts, settled once per check: both sides' admitted intervals, roles, occupancy and point witnesses,
and the finish its current side bounds its successors by."""

from __future__ import annotations

from datetime import datetime
from itertools import groupby
from typing import AbstractSet, Any, Dict, Iterable, Mapping, Optional, Tuple, Union, cast

from core.models.enums import RetentionReason
from core.models.schedule_arrangement import SchedulePointEvidence, is_point_work
from core.models.workbench_trial import reject, same_arrangement
from core.services.scheduler.execution.execution_ledger_guard import PAUSED_REMAINING_UNKNOWN_CODE
from core.services.workbench.facts.candidate_facts import OccupiedSegmentTuple
from core.services.workbench.facts.plan_closeout import MERGED_CYCLE_SPLIT_CODE, is_valid_completed_execution
from core.services.workbench.facts.trial_source_candidate import CandidateTrialSource
from core.services.workbench.facts.zero_duration import PointEventError, completed_point_evidence, point_work_quantity
from core.services.workbench.run.fixed_topology import topology_bounds
from core.services.workbench.run.schedule_row_constraints import (
    COMPLETED_ACTUAL,
    MERGED_EXTERNAL_ACTUAL,
    PLANNED,
    WIP_CONTINUATION,
    WIP_UNPROVEN,
    ResourceSequence,
    Segment,
    TrialIntervals,
    TrialRowFacts,
    TrialSide,
)
from core.shared.stored_dates import stored_local_iso_datetime

from .occupancy import (
    ArchivedExecution,
    ReportedExecution,
    holds_completed_anchor,
    planned_occupancy,
    reported_archive,
)
from .work_scope import is_standing_completion

_ARRANGEMENT_INVALID = "试调保存的安排时间已损坏，不能继续核对或采用，正式计划没有改变。请从当前正式计划重新发起试调。"
#: 原安排侧的角色由来源自己排成的区间来源定（``Schedule.basis_kind`` / 候选任务的保留原因）。
_ORIGINAL_ROLES = {
    "planned": PLANNED,
    "execution_seed": COMPLETED_ACTUAL,
    "group_actual_derived": MERGED_EXTERNAL_ACTUAL,
}
_ARCHIVED_PAUSED_BLOCKER_CODES = frozenset(
    (
        PAUSED_REMAINING_UNKNOWN_CODE,
        "execution_anchor_unproven",
    )
)


def point_witness(span, arrangement, *, original) -> Optional[SchedulePointEvidence]:
    """The point witness of ``arrangement`` (one side of the row whose original is ``original``) at its admitted
    ``span``: None unless the span is zero-length and the row's point work proves a point event there.

    Whether a zero-length row is a proven point event is a domain judgment, not a storage invariant: an unproven one
    keeps its ``(start, start)`` interval without a witness, and validation, adoption and freezing block it by their own
    rules."""
    start, end = span
    point_work = original.get("point_work")
    if start < end or point_work is None:
        return None
    op = point_work["operation"]
    try:
        quantity = point_work_quantity(op["piece_id"], point_work["batch"]["quantity"], point_work["execution"])
    except PointEventError:
        return None
    setup, unit = op["setup_us"], op["unit_us"]
    machine_id, operator_id = arrangement["machine_id"], arrangement["operator_id"]
    if not is_point_work(op["source"], setup, unit, quantity) or any(
        type(key) is not str or not key.strip() for key in (machine_id, operator_id)
    ):
        return None
    return SchedulePointEvidence(op["id"], machine_id, operator_id, start)


def _completed_point_witness(origin, operation_ref, at, arrangement, execution) -> Optional[SchedulePointEvidence]:
    """The point witness of a row's current side standing on its draft's zero-length completion at ``at``: the work
    its draft admitted for ``operation_ref`` (``TrialOrigin.admitted_work``; the source's own work only shapes the
    original side) has zero setup and zero unit hours over the target ``execution`` (its stage's) records for it, done
    on the actual machine and operator the draft anchored ``arrangement`` at (``completed_point_evidence``); None when
    that work has hours or its target cannot be proven."""
    op, batch_quantity = origin.admitted_work(operation_ref)
    try:
        quantity = point_work_quantity(op["piece_id"], batch_quantity, execution)
        return completed_point_evidence(
            op["id"],
            op["setup_us"],
            op["unit_us"],
            quantity,
            at=at,
            machine_id=arrangement["machine_id"],
            operator_id=arrangement["operator_id"],
        )
    except PointEventError:
        return None


def admitted_times(value):
    """One arrangement's stored ``(start, end)``.

    Draft rows (``original_json``/``current_json``) and a saved scenario's ``payload_json`` times are JSON copies
    without a table CHECK; this is their only read boundary, and rows computed in this process for a create pass
    here too. An edit hands over the interval it computed for its row (``EditedRow``). It admits only
    the storage invariants, strict instants and ``start <= end``, and rejects a breach as damaged storage.
    """
    start, end = stored_local_iso_datetime(value["start"]), stored_local_iso_datetime(value["end"])
    if start is None or end is None or end < start:
        reject("trial_snapshot_invalid", _ARRANGEMENT_INVALID)
    return start, end


def admitted_spans(rows, *, edited: Mapping[str, Any]) -> Dict[str, Tuple[datetime, datetime]]:
    """Each row's current ``(start, end)`` by row ref: a row this edit changed (``edited``, by row ref) takes the
    ``EditedRow.span`` it computed, every other one its admitted current arrangement (``admitted_times``)."""
    return {
        row["row_ref"]: edited[row["row_ref"]].span if row["row_ref"] in edited else admitted_times(row["current"])
        for row in rows
    }


def original_interval(row):
    """The admitted ``(start, end)`` of ``row``'s original arrangement and its point witness (``point_witness``)."""
    arrangement = row["original"]["arrangement"]
    span = admitted_times(arrangement)
    return span, point_witness(span, arrangement, original=row["original"])


def _source_seed_segments(source, operation_ref):
    """The positive report segments the source's own archive holds for its execution seed of ``operation_ref``: a
    candidate's run archive (``GenerationFacts.execution_occupied_tuples``: the run seeds only a valid completion), an
    official version's frozen segments (``PublishedVersion.seed_segments``)."""
    if isinstance(source, CandidateTrialSource):
        occupied = cast(Tuple[OccupiedSegmentTuple, ...], source.facts.execution_occupied_tuples(operation_ref))
        return tuple((start, end, machine["ref"], operator["ref"]) for start, end, machine, operator in occupied)
    return source.published.seed_segments(operation_ref)


def _source_execution_history(row, source) -> Tuple[Tuple[Segment, ...], Optional[datetime]]:
    """A non-seed internal row's execution history as its source archived it (WIP continuation or paused remainder):
    its historical segments and, separately, its first actual start (a zero-length point report starts the work
    without holding a segment). A candidate's run archive holds both in its execution snapshot
    (``reported_archive``); an official version froze them on its plan row (``source_frozen_segments`` /
    ``source_first_actual_start``)."""
    original = row["original"]
    if isinstance(source, CandidateTrialSource):
        execution = source.facts.execution[row["operation_ref"]]
        if execution["execution_state"] in ("started", "partial"):
            archived = reported_archive(execution)
            return archived.segments, archived.first_actual_start
        return (), None
    segments = tuple(
        (
            datetime.fromisoformat(segment["start"]),
            datetime.fromisoformat(segment["end"]),
            segment["machine_ref"],
            segment["operator_ref"],
        )
        for segment in original.get("source_frozen_segments", ())
    )
    raw_first = original.get("source_first_actual_start")
    return segments, None if raw_first is None else datetime.fromisoformat(raw_first)


def _fold_adjacent(refs: Iterable[Optional[str]]) -> Tuple[str, ...]:
    """Permanent resource refs in time order, skipping None, with each run of one ref kept once: ``M1, M1`` is
    ``(M1,)``; a return stays, ``M1, M2, M1`` is ``(M1, M2, M1)``."""
    return tuple(ref for ref, _run in groupby(ref for ref in refs if ref is not None))


def _resource_sequence(
    segments: Tuple[Segment, ...],
    resources: Tuple[Optional[str], Optional[str]],
    *,
    completed: bool,
) -> ResourceSequence:
    """The machines and operators one internal side's work runs on (``TrialSide.resource_sequence``). A valid whole
    completion (``completed``) runs on its positive report ``segments`` alone, and a pure point completion without one
    on its primary report's ``resources`` (``ReportTimeline.actual_resources``), as the official plan and a candidate
    seed it; unfinished work on its historical ``segments`` followed by the ``resources`` it is selected on or still
    runs on. ``segments`` come in the time order their upstream execution projection already settled."""
    held = [segment[2:] for segment in segments]
    if not (completed and held):
        held.append(resources)
    return (
        _fold_adjacent(machine for machine, _operator in held),
        _fold_adjacent(operator for _machine, operator in held),
    )


def _original_side(row, span, witness, source) -> TrialSide:
    """A row's original side as its source arranged it: an internal execution seed occupies and runs on its source
    archive's own report segments (a zero-length seed on its arrangement's resources); a WIP continuation or paused
    remainder carries its source's historical segments separately from its tail/remainder reservation and runs on them,
    then on its arrangement's resources, and starts at its source's first actual start; external work and a
    zero-length span occupy nothing. External work and an execution seed start at their span's start."""
    original = row["original"]
    arrangement = original["arrangement"]
    role = _ORIGINAL_ROLES[original["source_basis_kind"]]
    if role == PLANNED and original["source_retention_reason"] == RetentionReason.WIP_CONTINUATION.value:
        role = WIP_CONTINUATION
    if original["operation"]["source"] != "internal":
        return TrialSide(span, span[0], role, (), witness, (), (None, None), ((), ()))
    resources = (arrangement["machine_ref"], arrangement["operator_ref"])
    if role == COMPLETED_ACTUAL:
        seeds = () if span[0] == span[1] else _source_seed_segments(source, row["operation_ref"])
        return TrialSide(
            span, span[0], role, seeds, witness, (), (None, None), _resource_sequence(seeds, resources, completed=True)
        )
    history_segments, first_start = _source_execution_history(row, source)
    return TrialSide(
        span,
        span[0] if first_start is None else first_start,
        role,
        planned_occupancy(span, arrangement),
        witness,
        history_segments,
        (None, None),
        _resource_sequence(history_segments, resources, completed=False),
    )


def _valid_confirmed_finish(stage: Union[ReportedExecution, ArchivedExecution]) -> Optional[datetime]:
    """``stage``'s resolved confirmed finish while its execution is a valid completion
    (``is_valid_completed_execution``), else None (``TrialRowFacts.confirmed_finish``)."""
    return stage.confirmed_finish if is_valid_completed_execution(stage.execution) else None


def base_arrangement(row):
    """A row's pre-replay base: the arrangement its draft fixed it at (``execution_anchor``), else its source's."""
    anchor = row["original"].get("execution_anchor")
    return row["original"]["arrangement"] if anchor is None else anchor["arrangement"]


def _original_span(row, current, curr_span: Tuple[datetime, datetime], edited_original):
    """The admitted ``(span, witness)`` of ``row``'s original side: the one an edit already admitted
    (``edited_original``), the current side's span while ``current`` still sits at the original times, else the
    original arrangement's own (``original_interval``)."""
    if edited_original is not None:
        return edited_original
    original = row["original"]
    orig_arr = original["arrangement"]
    if (current["start"], current["end"]) == (orig_arr["start"], orig_arr["end"]):
        return curr_span, point_witness(curr_span, orig_arr, original=original)
    return original_interval(row)


def _settle_row(
    row,
    origin,
    *,
    current,
    curr_span: Tuple[datetime, datetime],
    stage: Union[ReportedExecution, ArchivedExecution],
    merged_cycle: Optional[Tuple[datetime, datetime]],
    standing_completion: bool,
    continuation_tail: Optional[Segment],
    paused_admitted: bool,
    effective: bool,
    edited_original: Optional[Tuple[Tuple[datetime, datetime], Any]] = None,
) -> TrialRowFacts:
    """Settle one trial row's original side and its current side on ``current``, the arrangement selected for it
    (``TrialRowFacts.arrangement``) at its admitted ``curr_span``, with the precedence endpoints; the current side's
    role, interval, occupancy and checked resources are settled here once, by one rule:

    - a row standing on its completed anchor (``holds_completed_anchor``) is history: its stage's report segments;
    - ``continuation_tail``, the effective WIP continuation tail its execution holds, alone makes it a continuation:
      successors wait for the tail's end, it occupies the tail on the tail's resources next to its history;
    - a merged external member fixed at its group's proven cycle bounds by that cycle and occupies nothing;
    - an ``effective`` internal row already started without such a tail and without an admitted paused remainder
      (``not paused_admitted``) is an unproven WIP (``WIP_UNPROVEN``): it keeps its span as the precedence bound,
      occupies only its proven history (no stale reservation, as outside WIP does) and its release is checked on its
      actual resources;
    - every other row (including an admitted paused remainder, ``paused_admitted=True``) is a planned reservation on
      its selected arrangement next to its history.

    An internal current side runs (``_resource_sequence``) on its stage's positive segments while its execution is a
    valid completion (a pure point completion on its primary report's resources), else on its history followed by its
    checked resources. The selected arrangement keeps the span the draft shows."""
    original = row["original"]
    orig_span, orig_witness = _original_span(row, current, curr_span, edited_original)
    internal = original["operation"]["source"] == "internal"
    anchor = original.get("execution_anchor")
    execution = stage.execution
    zero_internal = internal and curr_span[0] == curr_span[1]
    first_actual_start = stage.first_actual_start
    witness = None
    segments: Tuple[Segment, ...] = ()
    history_segments: Tuple[Segment, ...] = ()
    checked: Tuple[Optional[str], Optional[str]] = (None, None)
    if holds_completed_anchor(original, execution):
        role, interval = COMPLETED_ACTUAL, (curr_span[0], cast(datetime, stage.confirmed_finish))
        if internal:
            segments = stage.segments
        if zero_internal and standing_completion:
            witness = _completed_point_witness(origin, row["operation_ref"], curr_span[0], current, execution)
    elif continuation_tail is not None:
        role, interval = WIP_CONTINUATION, (continuation_tail[0], continuation_tail[1])
        segments, history_segments = (continuation_tail,), stage.segments
        checked = (continuation_tail[2], continuation_tail[3])
    elif anchor is not None and anchor["basis"] == "merged_external_actuals" and merged_cycle is not None:
        role, interval, first_actual_start = MERGED_EXTERNAL_ACTUAL, merged_cycle, None
    elif effective and internal and execution["execution_state"] in ("started", "partial") and not paused_admitted:
        role, interval = WIP_UNPROVEN, curr_span
        history_segments, checked = stage.segments, stage.actual_resources
    else:
        role, interval = PLANNED, curr_span
        if internal:
            segments, history_segments = planned_occupancy(curr_span, current), stage.segments
            checked = (current["machine_ref"], current["operator_ref"])
        # 建稿时按完工实绩固定、之后完工被撤销的行不再是点：只有没有建稿锚的普通预约按点工作签发见证。
        if zero_internal and anchor is None:
            witness = (
                orig_witness
                if same_arrangement(current, original["arrangement"])
                else point_witness(curr_span, current, original=original)
            )
    valid_finish = _valid_confirmed_finish(stage)
    if internal:
        completed = valid_finish is not None
        sequence = _resource_sequence(
            stage.segments, stage.actual_resources if completed else checked, completed=completed
        )
        reports = execution["reports"]
        unrecorded = (
            any(report["actual_machine_ref"] is None for report in reports),
            any(report["actual_operator_ref"] is None for report in reports),
        )
    else:
        sequence, unrecorded = ((), ()), (False, False)
    bounds = topology_bounds(first_actual_start=first_actual_start, interval=interval)
    return TrialRowFacts(
        _original_side(row, orig_span, orig_witness, origin.source),
        TrialSide(
            curr_span,
            cast(datetime, bounds.start),
            role,
            segments,
            witness,
            history_segments,
            checked,
            sequence,
        ),
        cast(datetime, bounds.finish),
        stage.execution,
        current,
        valid_finish,
        unrecorded,
    )


def settle_trial_rows(
    rows,
    origin,
    *,
    reported: Mapping[str, Union[ReportedExecution, ArchivedExecution]],
    cycles: Mapping[int, Tuple[datetime, datetime]],
    standing: AbstractSet[str],
    current_spans: Mapping[str, Tuple[datetime, datetime]],
    edited: Mapping[str, Any],
    continuation_tails: Mapping[int, Segment],
    admitted_paused_ops: AbstractSet[int],
    pre_settled: Optional[Mapping[str, TrialRowFacts]] = None,
) -> Dict[str, TrialRowFacts]:
    """Every row's facts (``TrialRowFacts``) by operation ref, settled here once for every reader.

    ``current_spans`` are the admitted current intervals, by row ref, of the rows not ``pre_settled``
    (``admitted_spans``, or the ones an edit handed over with its changed rows); ``edited`` hands over any
    ``EditedRow`` whose original ``(span, witness)`` was already admitted by the caller. ``reported`` is each row's live
    execution, ``cycles`` the merged external cycles this check proves by member operation id
    (``ExecutionAnchors.cycles``), ``standing`` the rows whose draft completed anchor is still their stage's completion
    (``work_scope.standing_completions_of``), ``continuation_tails`` the effective continuation tails this check's
    ledger guard admitted by operation id (``ExecutionAnchors.continuation_tails``), ``admitted_paused_ops`` the
    operation ids admitted as paused remainders (``ExecutionAnchors.paused_remainders``), and ``pre_settled`` optional
    already-settled facts for unchanged rows (reused
    when present and the row is not in ``edited``): a draft check hands its rows out of the trial's effective scope
    frozen at their pre-replay base over their admission's frozen execution (``settle_archived_rows``). Every other
    row's current side is its current arrangement. An edit's cascade settles its unmoved same-batch rows here alone,
    without ``trial_intervals``, and hands them on as its check's ``pre_settled``.

    The original side reads only the source's own archive (``_original_side``). The current side's role and
    precedence endpoints are settled by ``_settle_row``: a row standing on completed actuals bounds successors by the
    stage's confirmed finish; a row whose operation holds an effective continuation tail, whether its draft anchored
    it there or it started since, occupies that tail and bounds successors by its end; a merged external actual cycle
    bounds by its cycle; a row already started without an admitted paused remainder or such a tail is an unproven WIP
    occupying only its history; every other row is a planned reservation bounded by its own span. Every row settled
    here is effective."""
    settled: Dict[str, TrialRowFacts] = {}
    for row in rows:
        row_ref, op_ref = row["row_ref"], row["operation_ref"]
        if pre_settled and row_ref not in edited and op_ref in pre_settled:
            settled[op_ref] = pre_settled[op_ref]
            continue
        op_id = row["original"]["operation"]["id"]
        settled[op_ref] = _settle_row(
            row,
            origin,
            current=row["current"],
            curr_span=current_spans[row_ref],
            stage=reported[op_ref],
            merged_cycle=cycles.get(op_id),
            standing_completion=op_ref in standing,
            continuation_tail=continuation_tails.get(op_id),
            paused_admitted=op_id in admitted_paused_ops,
            effective=True,
            edited_original=edited[row_ref].original_interval if row_ref in edited else None,
        )
    return settled


def build_trial_intervals(
    rows,
    origin,
    *,
    reported: Mapping[str, Union[ReportedExecution, ArchivedExecution]],
    cycles: Mapping[int, Tuple[datetime, datetime]],
    standing: AbstractSet[str],
    current_spans: Mapping[str, Tuple[datetime, datetime]],
    edited: Mapping[str, Any],
    continuation_tails: Mapping[int, Segment],
    admitted_paused_ops: AbstractSet[int],
    pre_settled: Optional[Mapping[str, TrialRowFacts]] = None,
) -> TrialIntervals:
    """A draft check's rows settled once (``settle_trial_rows``) with their ``trial_intervals``."""
    return trial_intervals(
        settle_trial_rows(
            rows,
            origin,
            reported=reported,
            cycles=cycles,
            standing=standing,
            current_spans=current_spans,
            edited=edited,
            continuation_tails=continuation_tails,
            admitted_paused_ops=admitted_paused_ops,
            pre_settled=pre_settled,
        )
    )


def trial_intervals(settled: Dict[str, TrialRowFacts]) -> TrialIntervals:
    """``settled`` with its ``current_bounds``, accumulated once over every row's selected current span: a frozen
    background row's base, a point event's instant and external work included (a trial always has a row)."""
    spans = (facts.current.span for facts in settled.values())
    first_start, last_end = next(spans)
    for start, end in spans:
        if start < first_start:
            first_start = start
        if end > last_end:
            last_end = end
    return TrialIntervals(settled, (first_start, last_end))


def display_bounds(
    current_bounds: Tuple[datetime, datetime],
    occupied_intervals: Iterable[Tuple[datetime, datetime]],
) -> Tuple[datetime, datetime]:
    """试调完整范围容量与展示窗口：取行自身边界 ``current_bounds`` 与当前侧全部容量占用区间 ``occupied_intervals`` 的并集。

    ``current_bounds`` 保持仅含行自身区间（含点事件与外协），避免前一日历史或无行结案实绩推移 ``adoption_input`` 与
    不重排时段起算日；仅供换型前序的范围外背景不进入 ``occupied_intervals``，不扩大容量窗口。"""
    start, end = current_bounds
    for seg_start, seg_end in occupied_intervals:
        if seg_start < start:
            start = seg_start
        if seg_end > end:
            end = seg_end
    return start, end


def settle_archived_rows(
    rows,
    origin,
    execution: Mapping[str, Dict[str, Any]],
    *,
    active_refs: AbstractSet[str],
    merged_cycles: Mapping[str, Tuple[datetime, datetime]],
    continuation_tails: Mapping[str, Segment],
    admitted_paused_refs: AbstractSet[str],
) -> Dict[str, TrialRowFacts]:
    """Each of ``rows`` settled over its archived execution snapshot (``execution``, by operation ref): a saved
    scenario's, or the draft admission's frozen one for a draft row out of the trial's effective scope
    (``TrialValidator``). A row its check found effective (its operation ref in ``active_refs``: the draft check's, or
    what the scenario's save recorded, ``saved_effective_members``) settles its current arrangement like a live one,
    an unproven WIP (including an un-admitted pause) included; every other one is frozen at its pre-replay base
    (``base_arrangement``), never an unproven WIP, whatever edit its current arrangement still records for a later
    replay to report. No live check reads such a row, so its snapshot hands its own parse, its merged cycle (an effective
    row's the cycle its save settled it on, ``merged_cycles`` by operation ref; a frozen row's its admitted base span),
    its zero-duration standing completion verdict, the continuation tail its save settled it on (``continuation_tails``
    by operation ref) and whether its save admitted it as a paused remainder (``admitted_paused_refs``,
    ``build_archived_trial_intervals``; a draft's frozen rows have none of these) straight to ``_settle_row``: a draft,
    its save and the reopened scenario settle such a row alike."""
    admission_execution = origin.admission["execution"]
    settled: Dict[str, TrialRowFacts] = {}
    for row in rows:
        op_ref = row["operation_ref"]
        stage_exec = execution[op_ref]
        effective = op_ref in active_refs
        current = row["current"] if effective else base_arrangement(row)
        curr_span = admitted_times(current)
        if effective:
            merged_cycle = merged_cycles.get(op_ref)
        else:
            anchor = row["original"].get("execution_anchor")
            merged_cycle = curr_span if anchor is not None and anchor["basis"] == "merged_external_actuals" else None
        standing_completion = (
            row["original"]["operation"]["source"] == "internal"
            and curr_span[0] == curr_span[1]
            and is_standing_completion(row, admission_execution, stage_exec)
        )
        settled[op_ref] = _settle_row(
            row,
            origin,
            current=current,
            curr_span=curr_span,
            stage=reported_archive(stage_exec),
            merged_cycle=merged_cycle,
            standing_completion=standing_completion,
            continuation_tail=continuation_tails.get(op_ref),
            paused_admitted=op_ref in admitted_paused_refs,
            effective=effective,
        )
    return settled


def _archived_continuation_tails(saved: Mapping[str, Any]) -> Dict[str, Segment]:
    """The effective continuation tails a saved scenario's save settled its rows on, by permanent operation ref
    (``scenario_build._scenario_archive_fields``), each read back at its admitted times (``admitted_times``) on its
    permanent resource refs: the geometry its reopening and its decision history restore."""
    return {
        ref: (*admitted_times(tail), tail["machine_ref"], tail["operator_ref"])
        for ref, tail in saved["continuation_tails"].items()
    }


def _archived_merged_cycles(saved: Mapping[str, Any]) -> Dict[str, Tuple[datetime, datetime]]:
    """The merged external cycles a saved scenario's save settled its effective members on, by permanent operation ref
    (``scenario_build._scenario_archive_fields``), each read back at its admitted times (``admitted_times``): the
    precedence its reopening and its decision history restore."""
    return {ref: admitted_times(cycle) for ref, cycle in saved["merged_cycles"].items()}


def _archived_admitted_paused_refs(
    rows,
    saved: Mapping[str, Any],
    execution: Mapping[str, Dict[str, Any]],
    active_refs: AbstractSet[str],
) -> AbstractSet[str]:
    """Active internal paused rows whose save-time ledger guard admitted a ``paused`` disposition: each active
    internal row in ``started``/``partial`` state with ``open_pause`` set, carrying neither a task-level execution
    or pause blocker nor a batch-level merged external cycle split in ``saved["validation"]["issues"]``."""
    candidates = [
        row
        for row in rows
        if row["operation_ref"] in active_refs
        and row["original"]["operation"]["source"] == "internal"
        and execution[row["operation_ref"]]["execution_state"] in ("started", "partial")
        and execution[row["operation_ref"]]["open_pause"] is not None
    ]
    if not candidates:
        return frozenset()
    blocked_tasks = set()
    split_batches = set()
    for item in saved["validation"]["issues"]:
        code = item["code"]
        if code in _ARCHIVED_PAUSED_BLOCKER_CODES and "task_ref" in item:
            blocked_tasks.add(item["task_ref"])
        elif code == MERGED_CYCLE_SPLIT_CODE:
            split_batches.add(item["batch_id"])
    return frozenset(
        row["operation_ref"]
        for row in candidates
        if row["task_ref"] not in blocked_tasks and row["original"]["batch"]["batch_id"] not in split_batches
    )


def build_archived_trial_intervals(
    rows,
    origin,
    *,
    saved: Mapping[str, Any],
    execution: Mapping[str, Dict[str, Any]],
    active_refs: AbstractSet[str],
) -> TrialIntervals:
    """Every row of a saved scenario (``saved``, its admitted metadata) settled over its saved execution snapshot
    (``settle_archived_rows``), the rows its save found effective (``active_refs``) on their current arrangement,
    merged external cycles (``_archived_merged_cycles``), continuation tails (``_archived_continuation_tails``) and
    admitted paused remainders (``_archived_admitted_paused_refs``)."""
    tails = _archived_continuation_tails(saved)
    paused_refs = _archived_admitted_paused_refs(rows, saved, execution, active_refs)
    return trial_intervals(
        settle_archived_rows(
            rows,
            origin,
            execution,
            active_refs=active_refs,
            merged_cycles=_archived_merged_cycles(saved),
            continuation_tails=tails,
            admitted_paused_refs=paused_refs,
        )
    )
