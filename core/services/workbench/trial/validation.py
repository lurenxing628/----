"""Live constraints over saved original work, using the unique execution ledger."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from functools import cached_property, partial
from types import MappingProxyType
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    FrozenSet,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from core.models.workbench_preflight import AdmittedRunInput
from core.models.workbench_run_effort import OperationEffort
from core.models.workbench_trial import (
    issue,
    reject,
    same_arrangement,
    validation,
)
from core.services.scheduler.execution.execution_fact_provider import ExecutionFact
from core.services.workbench.facts.eval_frame import EvalCalendar
from core.services.workbench.facts.trial_origin import IDENTITY_CHANGED
from core.services.workbench.run.input_runtime import RetainedArrangements
from core.services.workbench.run.schedule_occupancy_constraints import DraftOccupancy
from core.services.workbench.run.schedule_row_constraints import TrialIntervals, TrialRowFacts

from .constraints import admitted_spans, build_trial_intervals, settle_archived_rows
from .draft_check import (
    TrialUnarrangedMaterial,
    check_unarranged_deferred_materials,
    draft_constraint_issues,
)
from .effort import SlotWorkCache, WorkRejection, original_duration
from .evaluate import Adjustment, EditedRow, EditPlan, OriginalInterval, SlotWork, slot_work
from .execution_anchors import ExecutionAnchors, PausedRemainder, resolve_execution_anchors
from .materials import ParsedBatchReadyDate, adoption_input, parse_trial_batch_ready_dates, trial_readiness_end
from .piece_scope import TrialPieceWork, evaluate_trial_piece_scope
from .protection import (
    TrialProtection,
    hold_window_override,
    keeps_frozen,
    kept_hold_arrangements,
    pinned_issue,
    prepare_frozen_arrangements,
    settle_row_identities,
)
from .topology import (
    UnarrangedStartedNode,
    draft_predecessor_topology,
    source_group_keys,
    source_predecessors,
    unarranged_started_successors,
)
from .work_scope import TrialLiveWork

if TYPE_CHECKING:
    from core.models.workbench_piece_adoption import PieceAdoptionScope


@dataclass(frozen=True)
class TrialEvaluation:
    """One check of a trial's rows against this transaction's live context, built only by ``TrialValidator``."""

    issues: Tuple[Dict[str, Any], ...]
    trial_intervals: TrialIntervals
    row_blocks: Mapping[str, Optional[Dict[str, Any]]]
    unarranged_issues: Mapping[str, Dict[str, Any]]
    active_rows: Tuple[Dict[str, Any], ...]
    active_refs: FrozenSet[str]
    effective_refs: FrozenSet[str]
    piece_work: Optional[TrialPieceWork]
    live_work: TrialLiveWork
    run_input: AdmittedRunInput
    held: RetainedArrangements
    batch_ready_dates: Mapping[str, ParsedBatchReadyDate]
    readiness_end_for: Callable[[str], str]
    dispositions: Mapping[int, ExecutionFact]
    paused_remainders: Mapping[str, PausedRemainder]
    prepared_slot_work: SlotWorkCache
    draft_occupancy: DraftOccupancy
    material_ready_days: Mapping[str, str]
    unarranged_materials: Mapping[str, TrialUnarrangedMaterial]

    @cached_property
    def validation(self) -> Dict[str, Any]:
        """The public validation of ``issues``, built once: a draft write stores the document its response shows. A
        reader that rewrites it copies it first."""
        return validation(list(self.issues))

    @cached_property
    def piece_scope(self) -> Optional[PieceAdoptionScope]:
        """The split scope of the selection the adoption writes (``SelectedScope.piece_scope``), built on its read: only
        the adoption reads it; without a split batch there is none."""
        return None if self.piece_work is None else self.piece_work.scope()


_EMPTY_EDITED: Mapping[str, EditedRow] = MappingProxyType({})


class _Hold(NamedTuple):
    """The adoption input for one span of rows and what pinned batches plus the hold window keep over it."""

    run_input: AdmittedRunInput
    held: RetainedArrangements
    frozen: Dict[int, Dict[str, Any]]
    pinned: Dict[int, Dict[str, Any]]
    protection: TrialProtection


class TrialValidator:
    def __init__(
        self,
        admission,
        rows,
        live,
        *,
        resolved_anchors: Optional[ExecutionAnchors] = None,
        batch_ready_dates: Optional[Mapping[str, ParsedBatchReadyDate]] = None,
        predecessors_by_op_id: Optional[Mapping[int, Sequence[str]]] = None,
    ):
        self.admission, self.rows, self.live = admission, rows, live
        self.origin = live["origin"]
        self.source = self.origin.source
        self.checks = live["preflight_facts"].checks()
        # 这次核对的执行锚与合并外协组周期：逐行事实、保护与锚过期都读这一份；建稿当次交来它刚解析的那一份。
        self.resolved: ExecutionAnchors = (
            resolve_execution_anchors(rows, live) if resolved_anchors is None else resolved_anchors
        )
        self.batch_ready_dates: Mapping[str, ParsedBatchReadyDate] = (
            parse_trial_batch_ready_dates(rows) if batch_ready_dates is None else batch_ready_dates
        )
        self._predecessors_by_op_id = predecessors_by_op_id
        # 现场与来源工作的对照：身份、完工锚、当前侧交付与采用核对都读这一份，改行后复核（evaluate_adjusted）照样复用。
        self.live_work = TrialLiveWork(self.origin, rows, live)
        # 本轮行身份一次结算：建稿前已退出、建稿后身份失效与有效参与行，校验、保护与顺延共享同一份结果。
        self.row_identities = settle_row_identities(rows, self.origin, self.live_work)
        # 有效活跃行的已认定暂停余段一次归口，供估时、下界校验、拖动顺延与前端暂停约束提示共享。
        self.paused_remainders: Dict[str, PausedRemainder] = {}
        if self.resolved.paused_remainders:
            for row in self.row_identities.active_rows:
                paused = self.resolved.paused_remainders.get(row["original"]["operation"]["id"])
                if paused is not None:
                    self.paused_remainders[row["operation_ref"]] = paused
        # 本试调来源不重排时段的冻结结果与保护检查器，在这份行与现场上下文里只算一次。
        self._frozen: Optional[Tuple[Any, ...]] = None
        self._protection_by_row_ref: Dict[str, Optional[Dict[str, Any]]] = {}
        # 本次核对唯一的工时准备：准入、估时、任务投影与需求账本都经它读取，每行每个计件量只准备一次。
        self.prepared_slot_work = SlotWorkCache()

    def evaluate(self, *, edited: Mapping[str, EditedRow] = _EMPTY_EDITED) -> TrialEvaluation:
        """Check the trial's rows against this transaction's live context (optionally with replayed edits)."""
        current_spans = admitted_spans(self.row_identities.active_rows, edited=edited)
        return self._evaluate(current_spans, edited=edited, pre_settled=self._exited_row_facts)

    def evaluate_adjusted(self, plan: EditPlan) -> TrialEvaluation:
        """``evaluate`` of the rows after ``plan_edit`` changed one or more of them: ``plan`` carries every
        active row's admitted current interval, each edited row's ``EditedRow`` (already verified unprotected by
        ``admit_adjustment``) and already-settled facts of unmoved same-batch rows, so nothing is recomputed twice."""
        pre_settled = {**self._exited_row_facts, **plan.pre_settled}
        return self._evaluate(plan.current_spans, edited=plan.edited, pre_settled=pre_settled)

    @cached_property
    def _exited_row_facts(self) -> Mapping[str, TrialRowFacts]:
        """The rows out of the trial's effective scope (``SettledRowIdentities.inactive_rows``) settled once, frozen at
        their pre-replay base over the execution their admission froze, as the scenario saved from this check reads
        them again; no edit moves them, no live tail holds them and only the active rows' current spans are admitted."""
        return settle_archived_rows(
            self.row_identities.inactive_rows,
            self.origin,
            self.origin.admission["execution"],
            active_refs=self.row_identities.active_refs,
            merged_cycles={},
            continuation_tails={},
            admitted_paused_refs=frozenset(),
        )

    def _ensure_frozen(self):
        if self._frozen is None:
            self._frozen = self._frozen_arrangements(self.source.hold_spec)
        return self._frozen

    def _hold(self, current_bounds):
        """The adoption input for rows within ``current_bounds`` (``build_trial_intervals``) and the arrangements the
        source run's hold window keeps."""
        run_input = adoption_input(self.origin, current_bounds=current_bounds)
        return _Hold(run_input, *self._ensure_frozen())

    def _frozen_arrangements(self, hold):
        """(retained, frozen seeds by op id, pinned seeds by op id, protection)."""
        held = prepare_frozen_arrangements(self.row_identities.active_rows, self.live, hold=hold)
        frozen = {seed["op_id"]: seed for seed in held.freeze.seed_results}
        pinned = {seed["op_id"]: seed for seed in held.pinned_seed_results}
        return (
            held,
            frozen,
            pinned,
            TrialProtection(
                self.live,
                pinned,
                self.resolved.cycles,
                self.live_work,
                self.resolved.dispositions,
                self.row_identities.left_reasons,
            ),
        )

    def _evaluate(
        self,
        current_spans,
        *,
        edited: Mapping[str, EditedRow],
        pre_settled: Mapping[str, TrialRowFacts],
    ) -> TrialEvaluation:
        """Build one ``TrialEvaluation`` from admitted ``current_spans``, precomputed ``edited`` rows and the rows
        already settled (``pre_settled``: the exited rows' frozen facts, and an edit's unmoved same-batch rows)."""
        intervals = build_trial_intervals(
            self.rows,
            self.origin,
            reported=self.live["execution_reported"],
            cycles=self.resolved.cycles,
            standing=self.live_work.standing_completions,
            current_spans=current_spans,
            edited=edited,
            continuation_tails=self.resolved.continuation_tails,
            admitted_paused_ops=self.resolved.paused_remainders.keys(),
            pre_settled=pre_settled,
        )
        hold = self._hold(intervals.current_bounds)
        settings = hold.run_input.settings
        readiness_end_for = partial(trial_readiness_end, self.source.settings["end_date"], intervals.rows)
        live_batches = self.live["capture"].index("Batches", "batch_id")
        live_operations = self.live["capture"].index("BatchOperations", "id")
        live_op_refs = self.live["preflight_facts"].operation_refs
        readiness_cache: Dict[Tuple[str, int], Tuple[List[Dict[str, Any]], Optional[str]]] = {}

        def readiness_for(batch_id: str, op_id: int) -> Tuple[List[Dict[str, Any]], Optional[str]]:
            key = (batch_id, op_id)
            cached = readiness_cache.get(key)
            if cached is not None:
                return cached
            policy = {**settings, "end_date": readiness_end_for(live_op_refs[op_id])}
            result = self.checks.operation_readiness(live_batches[batch_id], live_operations[op_id], policy)
            readiness_cache[key] = result
            return result

        row_blocks = {
            row["row_ref"]: (None if row["row_ref"] in edited else self.check_protection(row)) for row in self.rows
        }
        active_rows = self.row_identities.active_rows
        active_refs = self.row_identities.active_refs
        kept_held = kept_hold_arrangements(
            hold.held, hold.frozen, active_rows, self.origin.participating_refs, intervals
        )
        kept_frozen = kept_held.freeze.frozen_op_ids
        row_protections: Dict[str, Any] = {}
        base_issues = list(self.admission["base_issues"])
        for row in self.row_identities.checked_rows:
            row_ref = row["row_ref"]
            blocked = row_blocks[row_ref]
            protections = self._row_protection(
                row, blocked, hold, intervals.rows[row["operation_ref"]].current.span, kept_frozen
            )
            row_protections[row_ref] = protections
            if blocked is not None and blocked["code"] == IDENTITY_CHANGED:
                base_issues.extend(protections)
        unarranged_issues = {}
        for ref, member in self.origin.unarranged.items():
            found = hold.protection.check_unarranged(ref, member)
            if found is not None:
                unarranged_issues[ref] = found
        base_issues.extend(unarranged_issues.values())
        inactive_unarranged = {ref for ref, found in unarranged_issues.items() if found["code"] == IDENTITY_CHANGED}
        effective_refs = self.origin.effective_refs(active_refs, inactive_unarranged)
        # 资源与约束核对照常读整批结案的实绩行；分件完整性与前后关系只核仍有有效参与成员的参与批次，整批结案的批次不再排。
        piece_work, piece_issues = evaluate_trial_piece_scope(
            (row for row in active_rows if row["operation_ref"] in self.origin.participating_refs),
            effective_refs,
            self.live,
            settings,
            readiness_for,
        )
        base_issues.extend(self.resolved.problems)
        predecessor_topology = draft_predecessor_topology(
            self.origin,
            active_rows,
            intervals.rows,
            self.live["execution_reported"],
            unarranged_started=self.unarranged_started,
            inactive_unarranged=inactive_unarranged,
            inactive_rows=self.row_identities.inactive_rows,
            get_predecessors=lambda: self.source_predecessors,
            group_keys=self.source_group_keys,
        )
        issues, draft_occ, material_ready_days = draft_constraint_issues(
            self,
            intervals,
            settings=settings,
            readiness_for=readiness_for,
            edited=edited,
            row_protections=row_protections,
            topology=predecessor_topology,
            base_issues=base_issues,
            piece_issues=piece_issues,
        )
        unarranged_materials = check_unarranged_deferred_materials(
            self,
            effective_refs=effective_refs,
            settings=settings,
            readiness_for=readiness_for,
        )
        return TrialEvaluation(
            issues=issues,
            trial_intervals=intervals,
            row_blocks=row_blocks,
            unarranged_issues=unarranged_issues,
            active_rows=active_rows,
            active_refs=active_refs,
            effective_refs=effective_refs,
            piece_work=piece_work,
            live_work=self.live_work,
            run_input=hold.run_input,
            held=kept_held,
            batch_ready_dates=self.batch_ready_dates,
            readiness_end_for=readiness_end_for,
            dispositions=self.resolved.dispositions,
            paused_remainders=self.paused_remainders,
            prepared_slot_work=self.prepared_slot_work,
            draft_occupancy=draft_occ,
            material_ready_days=material_ready_days,
            unarranged_materials=unarranged_materials,
        )

    def _row_protection(self, row, protected, hold, span, kept_frozen):
        """Protection issues and hold-window override warning of one row, from its protection ``protected`` and its
        admitted current interval ``span``.

        A row is fixed by this check's live execution when its draft fixed it at its merged external group's cycle and
        the cycle is still proven (``ExecutionAnchors.cycles``), otherwise when its operation has a live anchor
        (``ExecutionAnchors.anchors``); a fixed row whose current arrangement is not that fixing is outdated."""
        original, current = row["original"], row["current"]
        op_id = original["operation"]["id"]
        issues = []
        draft_anchor = original.get("execution_anchor")
        if draft_anchor is not None and draft_anchor["basis"] == "merged_external_actuals":
            fixed = op_id in self.resolved.cycles
            outdated = fixed and span != self.resolved.cycles[op_id]
        else:
            anchor = self.resolved.anchors.get(op_id)
            fixed = anchor is not None
            outdated = anchor is not None and not same_arrangement(current, anchor["arrangement"])
        if outdated:
            issues.append(
                issue(
                    "scenario_execution_anchor_outdated",
                    "这份试调保留的时间或资源与实际报工不同，请从当前正式计划重新发起试调。",
                    row["task_ref"],
                )
            )
        if protected and protected["code"] == "task_pinned":
            seed = hold.pinned[op_id]
            if not keeps_frozen(row, seed, span):
                issues.append(pinned_issue(row, seed, changed=True))
            return issues
        if protected and protected["code"] == "scenario_execution_anchor_outdated":
            if not outdated:
                issues.append(protected)
            return issues
        if protected is not None:
            if protected["code"] != "execution_protected" or (
                not fixed and not same_arrangement(current, original["arrangement"])
            ):
                issues.append(protected)
            return issues
        warning = hold_window_override(
            row,
            window=hold.held.freeze.hold_window,
            has_seed=op_id in hold.frozen,
            kept=op_id in kept_frozen,
            span=span,
        )
        if warning is not None:
            issues.append(warning)
        return issues

    @cached_property
    def source_predecessors(self) -> Mapping[int, Sequence[str]]:
        return (
            source_predecessors(self.origin)[0] if self._predecessors_by_op_id is None else self._predecessors_by_op_id
        )

    @cached_property
    def source_group_keys(self) -> Mapping[str, Optional[Tuple[Any, Any, Any]]]:
        return source_group_keys(self.origin, self.rows)

    @cached_property
    def unarranged_started(self) -> Tuple[UnarrangedStartedNode, ...]:
        """Participating unarranged source operations that already started in live production, cached once."""
        return unarranged_started_successors(
            self.origin,
            self.live["execution_reported"],
            self.live_work,
            get_predecessors=lambda: self.source_predecessors,
        )

    def check_protection(self, row) -> Optional[Dict[str, Any]]:
        """Return the protection issue blocking edits to ``row``, or None when ``row`` is editable."""
        row_ref = row["row_ref"]
        if row_ref not in self._protection_by_row_ref:
            self._protection_by_row_ref[row_ref] = self._ensure_frozen()[3].check(row)
        return self._protection_by_row_ref[row_ref]

    @cached_property
    def calendar(self) -> EvalCalendar:
        """这次核对的日历来源：只读读事务预读的日历表，拖动、重放与草稿核对的各帧共用这一份。"""
        return EvalCalendar(self.live["capture"].table, self.checks.catalogs)

    def admit_adjustment(
        self,
        row,
        *,
        machine_ref: Optional[str],
        operator_ref: Optional[str],
        start: Optional[datetime],
        original: OriginalInterval,
    ) -> Adjustment:
        """Admit moving ``row`` onto the requested resources, rejecting on the first failure in this order: its
        protection, the resources themselves, an external operation's empty internal resources, a paused remainder's
        lower bound and its own standard work on them: its preparation, its point witness and its slot on the resources,
        whose rejections (``WorkRejection``) become the command's only here.

        ``start`` is the requested start a drag or a replay keeps exactly, so a paused remainder may not start before
        its ``pause_release_at``; a cascade push gives none: the kernel advances a paused remainder to that bound and
        adopts the calendar's start. ``original`` is the row's admitted original ``(span, witness)``: a push hands over
        the one its settled facts already hold."""
        protected = self.check_protection(row)
        if protected is not None:
            reject(protected["code"], protected["message"])
        arrangement = self._requested_arrangement(machine_ref, operator_ref)
        if row["original"]["operation"]["source"] == "external" and (
            machine_ref is not None or operator_ref is not None
        ):
            reject("external_internal_resource", "外协工序必须明确使用空内部资源。", 422)
        paused = self.paused_remainders.get(row["operation_ref"])
        if start is not None and paused is not None and start < paused.pause_release_at:
            reject("before_execution_release", "暂停工序的剩余安排不能早于暂停后的最早可重排时间。", 422)
        prepared = self._live_slot_work(row)
        if isinstance(prepared, WorkRejection):
            reject(prepared.code, prepared.message, 422)
        duration = original_duration(row["original"], effort=prepared, point_proven=original[1] is not None)
        if isinstance(duration, WorkRejection):
            reject(duration.code, duration.message, 422)
        work = slot_work(row["original"], arrangement, arrangement["operator_id"], duration)
        if isinstance(work, WorkRejection):
            reject(work.code, work.message, 422)
        return Adjustment(row, arrangement, prepared, original, work)

    def draft_row_work(self, row, *, point_proven: bool) -> Union[SlotWork, WorkRejection]:
        """An unedited planned row's work on its current arrangement for the check's estimate, or the rejection
        (``WorkRejection``) that is the row's own issue: its chosen permanent operator is looked up live (``live_key``),
        so one deleted since, even with a namesake rebuilt under the same code, is estimated on the global calendar."""
        current = row["current"]
        prepared = self._live_slot_work(row)
        if isinstance(prepared, WorkRejection):
            return prepared
        duration = original_duration(row["original"], effort=prepared, point_proven=point_proven)
        if isinstance(duration, WorkRejection):
            return duration
        return slot_work(row["original"], current, self.live_key("operator", current["operator_ref"]), duration)

    def _live_slot_work(self, row) -> Union[OperationEffort, WorkRejection]:
        """An active row's standard work on this check's live execution, a paused remainder's on its remaining slot
        quantity, or its rejection, through the check's one work preparation (``prepared_slot_work``)."""
        paused = self.paused_remainders.get(row["operation_ref"])
        return self.prepared_slot_work.prepare(
            row,
            execution=self.live["execution"][row["operation_ref"]],
            slot_quantity=None if paused is None else paused.slot_quantity,
        )

    def live_key(self, kind: str, ref: Optional[str]) -> Optional[str]:
        """The business key the permanent ``kind`` resource ``ref`` holds in live data (``entity_keys_by_ref``): None
        when none is chosen and when that permanent resource is gone, even if another one was created under its code
        since; an inactive one keeps its key."""
        return None if ref is None else self.live["preflight_facts"].entity_keys_by_ref.get((kind, ref))

    def _requested_arrangement(self, machine_ref: Optional[str], operator_ref: Optional[str]):
        """The requested resources by live permanent ref of their kind (``live_key``); None clears one."""
        current: Dict[str, Any] = {}
        for kind, ref in (("machine", machine_ref), ("operator", operator_ref)):
            key = self.live_key(kind, ref)
            if ref is not None and key is None:
                reject("entity_not_found", "所选设备或人员不存在、已被替换或类型不对。", 404)
            current[kind + "_ref"] = ref
            current[kind + "_id"] = key
        return current
