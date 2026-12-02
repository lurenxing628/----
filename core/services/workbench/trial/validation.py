"""Live constraints over saved original work, using the unique execution ledger."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from functools import cached_property, partial
from typing import TYPE_CHECKING, Any, Callable, Dict, Mapping, NamedTuple, Optional, Tuple, Union

from core.errors import AppError
from core.models.content import same
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_preflight import AdmittedRunInput
from core.models.workbench_run_compute import CandidateRunInputError
from core.models.workbench_trial import AdmittedTrialChange, issue, reject, validation
from core.services.scheduler.run.freeze_window import NOT_HELD, FreezeWindowOutcome
from core.services.workbench.facts.archived_calendar import ArchivedCalendar
from core.services.workbench.run.candidate_adoption_constraints import evaluate_draft_schedule_constraints

from .arrangements import same_arrangement
from .calendar import estimate, original_duration, prepare_slot_work
from .constraints import admitted_spans, build_trial_intervals, original_interval
from .execution_anchors import resolve_execution_anchors
from .facts import occupancy_live
from .materials import (
    ParsedBatchReadyDate,
    adoption_input,
    parse_trial_batch_ready_dates,
    trial_readiness_end,
)
from .piece_scope import evaluate_trial_piece_scope
from .protection import TrialProtection, frozen_issue, keeps_frozen, prepare_frozen_arrangements

if TYPE_CHECKING:
    from core.models.workbench_piece_adoption import PieceAdoptionScope


@dataclass(frozen=True)
class TrialEvaluation:
    """One check of a trial's rows against this transaction's live context, built only by ``TrialValidator``.

    ``trial_intervals`` are the rows' admitted intervals and occupancy (``build_trial_intervals``) and ``row_blocks``
    each row's protection (``TrialProtection.check``). ``active_rows`` are the rows whose operation is still the live
    one: only they enter the live constraints, occupancy and changeovers. ``unarranged_issues`` are the problems of the
    unarranged source members still awaiting work, by operation ref. ``run_input`` is the one-run input an adoption is
    rechecked with (``materials.adoption_input``), ``held`` and ``frozen`` (seeds by operation id) the arrangements it
    keeps for the source run's hold window. ``readiness_end_for`` gives, by operation ref, the day this check judged
    each operation's material and batch readiness by (``materials.trial_readiness_end``); the adoption classifies by
    the same days.
    """

    issues: Tuple[Dict[str, Any], ...]
    trial_intervals: Mapping[str, Any]
    row_blocks: Mapping[str, Optional[Dict[str, Any]]]
    unarranged_issues: Mapping[str, Dict[str, Any]]
    active_rows: Tuple[Dict[str, Any], ...]
    piece_scope: Optional[PieceAdoptionScope]
    run_input: AdmittedRunInput
    held: FreezeWindowOutcome
    frozen: Mapping[int, Dict[str, Any]]
    row_hours: Mapping[str, Union[Dict[str, Any], WorkbenchCommandRejected]]
    batch_ready_dates: Mapping[str, ParsedBatchReadyDate]
    readiness_end_for: Callable[[str], str]

    @cached_property
    def validation(self) -> Dict[str, Any]:
        """The public validation of ``issues``, built once: a draft write stores the document its response shows. A
        reader that rewrites it copies it first."""
        return validation(list(self.issues))


@dataclass(frozen=True)
class AdjustedRowPlan:
    """The admitted current intervals after ``adjusted`` changed ``row_ref``, plus that row's calendar estimate,
    original duration and admitted original ``(span, witness)`` so ``evaluate_adjusted`` and ``tasks_projection``
    reuse them without recomputing."""

    row_ref: str
    current_spans: Dict[str, Tuple[datetime, datetime]]
    estimated_span: Tuple[datetime, datetime]
    hours: Dict[str, Any]
    original_interval: Tuple[Tuple[datetime, datetime], Any]


class _Hold(NamedTuple):
    """The adoption input for one span of rows and what the source run's hold window keeps over it."""

    run_input: AdmittedRunInput
    held: FreezeWindowOutcome
    frozen: Dict[int, Dict[str, Any]]
    issue: Optional[Dict[str, Any]]
    protection: TrialProtection


class TrialValidator:
    def __init__(
        self,
        admission,
        rows,
        live,
        *,
        resolved_anchors=None,
        batch_ready_dates: Optional[Mapping[str, ParsedBatchReadyDate]] = None,
    ):
        self.admission, self.rows, self.live = admission, rows, live
        self.source = live["origin"].source
        self.tables = live["facts"]["tables"]
        self.checks = live["preflight_facts"].checks()
        self.calendar = ArchivedCalendar(self.tables, metadata_basis="current_transaction_snapshot")
        self.engine = self.calendar.engine
        self.anchors, self.anchor_errors = (
            resolve_execution_anchors(rows, live) if resolved_anchors is None else resolved_anchors
        )
        self.batch_ready_dates: Mapping[str, ParsedBatchReadyDate] = (
            parse_trial_batch_ready_dates(rows) if batch_ready_dates is None else batch_ready_dates
        )
        # 本试调来源不重排时段的冻结结果与保护检查器，在这份行与现场上下文里只算一次。
        self._frozen: Optional[Tuple[Any, ...]] = None

    def evaluate_saved(self) -> TrialEvaluation:
        """A stored draft or saved scenario rechecked, including whether production and the official plan are still
        the ones its admission captured."""
        return self._evaluate(self._saved_issues(), admitted_spans(self.rows))

    def evaluate_adjusted(self, plan: AdjustedRowPlan) -> TrialEvaluation:
        """``evaluate_saved`` of the rows after ``adjusted`` changed one of them: ``plan`` carries the admitted
        current intervals, the changed row's calendar estimate, its original duration and its admitted original
        ``(span, witness)``, and ``adjusted`` already verified ``protection.check`` is ``None`` for ``plan.row_ref``,
        so nothing is admitted, checked or estimated twice."""
        return self._evaluate(
            self._saved_issues(),
            plan.current_spans,
            estimated_spans={plan.row_ref: plan.estimated_span},
            precomputed_hours={plan.row_ref: plan.hours},
            original_intervals={plan.row_ref: plan.original_interval},
            precomputed_row_blocks={plan.row_ref: None},
        )

    def evaluate_for_adoption(self) -> TrialEvaluation:
        """A saved scenario rechecked for adoption, including whether production is still the one its admission
        captured. The adoption refused an official plan other than the admission's before reading this live context
        (``validate_trial_adoption``), so the plan is not compared again."""
        return self._evaluate(self._facts_issues(), admitted_spans(self.rows))

    def evaluate_current(self) -> TrialEvaluation:
        """The caller just captured this admission from the same live context."""
        return self._evaluate([], admitted_spans(self.rows))

    def _saved_issues(self):
        issues = self._facts_issues()
        if not same(self.admission["baseline"], self.live["baseline"]):
            issues.append(issue("trial_baseline_changed", "建草稿时的正式计划已经变了，草稿没有自动切到最新计划。"))
        return issues

    def _facts_issues(self):
        if self.live["facts_unchanged"]:
            return []
        return [issue("trial_facts_changed", "建草稿之后现场数据变了；草稿里的工序和对比基准没变，不能按旧数据正式采用。")]

    def _ensure_frozen(self):
        if self._frozen is None:
            self._frozen = self._frozen_arrangements(self.source.hold_spec)
        return self._frozen

    def _hold(self, current_bounds):
        """The adoption input for rows within ``current_bounds`` (``build_trial_intervals``) and the arrangements the
        source run's hold window keeps."""
        run_input = adoption_input(self.live["origin"], current_bounds=current_bounds)
        return _Hold(run_input, *self._ensure_frozen())

    def _frozen_arrangements(self, hold):
        """(held, frozen seeds by operation id, the problem that kept none, protection) of one hold input."""
        try:
            held = prepare_frozen_arrangements(self.rows, self.live, hold=hold)
        except CandidateRunInputError:
            # 唯一的领域拒绝：不重排时段里的零工时原安排与正式计划的依据对不上（point_evidence_unproven）。
            # 存储损坏与代码缺陷原样上抛；采用时的存储损坏翻译只在 adoption_validation 一处。
            held, problem = NOT_HELD, issue(
                "locked_point_evidence_unproven",
                "正式采用要原样保留来源排产不重排时段里的原安排，但其中零工时原安排在正式计划里找不到对应依据，"
                "不能正式采用。请重新做排产检查，或把不重排时段改短或不设后再试。",
            )
        else:
            problem = None
        frozen = {seed["op_id"]: dict(seed, hold_window=held.hold_window) for seed in held.seed_results}
        return held, frozen, problem, TrialProtection(self.live, frozen, self.anchors)

    def _estimate_row(self, row, start, point_proven, *, estimated_spans, row_hours):
        row_ref = row["row_ref"]
        if row_ref in estimated_spans:
            return estimated_spans[row_ref]
        try:
            algo_op, batch_model, effort = prepare_slot_work(row["original"])
            duration = original_duration(row["original"], effort=effort, point_proven=point_proven)
        except WorkbenchCommandRejected as exc:
            row_hours[row_ref] = exc.with_traceback(None)
            raise
        row_hours[row_ref] = duration
        return estimate(
            self.engine,
            row["current"],
            algo_op=algo_op,
            batch_model=batch_model,
            start=start,
            duration=duration,
        )

    def _evaluate(
        self,
        admission_issues,
        current_spans,
        *,
        estimated_spans: Optional[Mapping[str, Tuple[datetime, datetime]]] = None,
        precomputed_hours: Optional[Mapping[str, Dict[str, Any]]] = None,
        original_intervals: Optional[Mapping[str, Tuple[Tuple[datetime, datetime], Any]]] = None,
        precomputed_row_blocks: Optional[Mapping[str, Optional[Dict[str, Any]]]] = None,
    ) -> TrialEvaluation:
        """The one construction of a ``TrialEvaluation``, from the rows' admitted current intervals ``current_spans``.

        Every row keeps its display interval and its own protection. A row whose permanent operation ref is no
        longer live (deleted or replaced since) only reports that: its stale arrangement leaves the row, precedence
        and occupancy checks, so it never claims a healthy sibling's resources. Every unarranged member still
        awaiting work is checked by the same identity, execution and open-state rules (``unarranged_issues``)."""
        intervals = build_trial_intervals(
            self.rows,
            reported=self.live["execution_reported"],
            current_spans=current_spans,
            original_intervals=original_intervals,
        )
        current_by_row = intervals["current_by_row"]
        hold = self._hold(intervals["current_bounds"])
        readiness_end_for = partial(trial_readiness_end, self.source.settings["end_date"], intervals["current_by_op"])
        known_blocks = {} if precomputed_row_blocks is None else precomputed_row_blocks
        row_blocks = {
            row["row_ref"]: (
                known_blocks[row["row_ref"]]
                if row["row_ref"] in known_blocks
                else hold.protection.check(row)
            )
            for row in self.rows
        }
        row_protections = {
            row["row_ref"]: self._row_protection(row, row_blocks[row["row_ref"]], hold, current_by_row[row["row_ref"]])
            for row in self.rows
        }
        active_rows = []
        base_issues = list(self.admission["base_issues"]) + admission_issues
        for row in self.rows:
            blocked = row_blocks[row["row_ref"]]
            if blocked is not None and blocked["code"] == "operation_identity_changed":
                base_issues.extend(row_protections[row["row_ref"]][0])
            else:
                active_rows.append(row)
        unarranged_issues = {}
        for ref, member in self.live["origin"].unarranged.items():
            if not member["closed_out"]:
                found = hold.protection.check_unarranged(ref, member)
                if found is not None:
                    unarranged_issues[ref] = found
        base_issues.extend(unarranged_issues.values())
        piece_scope, piece_issues = evaluate_trial_piece_scope(
            active_rows, self.live, hold.run_input.settings, readiness_end_for
        )
        if hold.issue is not None:
            base_issues.append(hold.issue)
        base_issues.extend(self.anchor_errors)
        row_hours: Dict[str, Union[Dict[str, Any], WorkbenchCommandRejected]] = (
            {} if precomputed_hours is None else dict(precomputed_hours)
        )
        known_estimates = {} if estimated_spans is None else estimated_spans
        context = self._context(
            active_rows,
            intervals,
            hold.run_input.settings,
            base_issues,
            piece_issues,
            row_protections,
            readiness_end_for=readiness_end_for,
            estimate_fn=lambda row, start, point_proven: self._estimate_row(
                row, start, point_proven, estimated_spans=known_estimates, row_hours=row_hours
            ),
        )
        return TrialEvaluation(
            issues=evaluate_draft_schedule_constraints(self.calendar, active_rows, context=context),
            trial_intervals=intervals,
            row_blocks=row_blocks,
            unarranged_issues=unarranged_issues,
            active_rows=tuple(active_rows),
            piece_scope=piece_scope,
            run_input=hold.run_input,
            held=hold.held,
            frozen=hold.frozen,
            row_hours=row_hours,
            batch_ready_dates=self.batch_ready_dates,
            readiness_end_for=readiness_end_for,
        )

    def _context(
        self, active_rows, intervals, settings, base_issues, piece_issues, row_protections, *, readiness_end_for,
        estimate_fn,
    ):
        # 非已完工执行锚的试调行可以挪到来源排产起日之前：范围外历史实占从最早可调行与来源起日中较早者起核对；
        # 已完工执行锚只保留自己的历史实绩，不把范围外保护起点无故拉早。
        current_by_row = intervals["current_by_row"]
        starts = [self.live["window_start"]]
        for row in active_rows:
            anchor = row["original"].get("execution_anchor")
            if anchor is None or anchor["basis"] != "completed_actuals":
                starts.append(current_by_row[row["row_ref"]][0])
        occupancy_since = min(starts)
        return {
            "live": occupancy_live(self.live, occupancy_since),
            "occupancy_since": occupancy_since,
            "checks": self.checks,
            "settings": settings,
            "readiness_end_for": readiness_end_for,
            "anchors": self.anchors,
            "batch_ready_dates": self.batch_ready_dates,
            "trial_intervals": intervals,
            # 范围外占用只认当前正式计划自身的安排；整批结案退出的批次只剩真实报工，由执行占用一处核对。
            "latest_schedule": self.live["preflight_facts"].latest_plan_rows(self.live["baseline"]["version"] or 0),
            "piece_issues": piece_issues,
            "estimate_fn": estimate_fn,
            "base_issues": base_issues,
            "row_protections": row_protections,
        }

    def _row_protection(self, row, protected, hold, span):
        """(issues, effective protection, frozen seed) of one row, from its protection ``protected`` and its admitted
        current interval ``span``."""
        original, current = row["original"], row["current"]
        issues = []
        anchor = self.anchors.get(original["operation"]["id"])
        if anchor is not None and not same_arrangement(current, anchor["arrangement"]):
            issues.append(
                issue(
                    "scenario_execution_anchor_outdated",
                    "这份试调保留的时间或资源与实际报工不同，请从当前正式计划重新发起试调。",
                    row["task_ref"],
                )
            )
        if protected and protected["code"] == "task_frozen":
            seed = hold.frozen[original["operation"]["id"]]
            if not keeps_frozen(row, seed, span):
                issues.append(frozen_issue(row, seed, changed=True))
            return issues, None, seed
        if protected and protected["code"] == "scenario_execution_anchor_outdated":
            if not any(item["code"] == "scenario_execution_anchor_outdated" for item in issues):
                issues.append(protected)
            return issues, None, None
        if protected:
            expected = anchor["arrangement"] if anchor is not None else original["arrangement"]
            if protected["code"] != "execution_protected" or (
                anchor is None and not same_arrangement(current, expected)
            ):
                issues.append(protected)
        return issues, protected, None

    def adjusted(self, row, intent) -> Tuple[Dict[str, Any], AdjustedRowPlan]:
        """(``row``'s arrangement after ``intent``, ``AdjustedRowPlan`` with every row's admitted current ``(start, end)``
        plus this row's calendar estimate and original duration).

        The caller stores the arrangement as ``row["current"]`` and rechecks the rows with ``evaluate_adjusted``."""
        # 能不能改这一行、原工时依据是否成立，按改之前这一版各行准入后的起止判断；改完由 evaluate_adjusted 按这份起止
        # （本行换成这次算出的起止）复核新的一版。
        # 拖动前只用与跨度无关的冻结与执行保护（不建点事件见证、不算旧跨度采用输入），以及这一行原安排的零工时依据。
        spans = admitted_spans(self.rows)
        _, _, _, protection = self._ensure_frozen()
        protected = protection.check(row)
        if protected:
            reject(protected["code"], protected["message"])
        current = self._requested_arrangement(intent)
        if row["original"]["operation"]["source"] == "external" and (
            intent.machine_ref is not None or intent.operator_ref is not None
        ):
            reject("external_internal_resource", "外协工序必须明确使用空内部资源。", 422)
        algo_op, batch_model, effort = prepare_slot_work(row["original"])
        orig_interval = original_interval(row)
        point_proven = orig_interval[1] is not None
        hours = original_duration(row["original"], effort=effort, point_proven=point_proven)
        start, end, estimated_span = self._adjusted_times(
            row, current, algo_op=algo_op, batch_model=batch_model, start=intent.start, duration=hours
        )
        current["end"] = end.isoformat()
        spans[row["row_ref"]] = (start, end)
        plan = AdjustedRowPlan(row["row_ref"], spans, estimated_span, hours, orig_interval)
        if same_arrangement(row["current"], current):
            return row["current"], plan
        if same_arrangement(current, row["original"]["arrangement"]):
            return current, plan
        execution = row["original"]["execution"]
        current["operation_effort"] = dict(
            effort.to_dict(),
            operation_ref=row["operation_ref"],
            execution_target_quantity=execution["target_quantity"],
            execution_quantity_basis=execution["target_basis"],
        )
        return current, plan

    def _requested_arrangement(self, intent: AdmittedTrialChange):
        refs = {item["ref"]: item for item in self.tables["WorkbenchEntityRefs"]}
        current: Dict[str, Any] = {"start": intent.start_text}
        for kind, ref in (("machine", intent.machine_ref), ("operator", intent.operator_ref)):
            entity = refs.get(ref)
            if ref is not None and (entity is None or entity["kind"] != kind):
                reject("entity_not_found", "所选设备或人员不存在、已被替换或类型不对。", 404)
            current[kind + "_ref"] = ref
            current[kind + "_id"] = entity["entity_key"] if entity else None
        return current

    def _adjusted_times(self, row, current, *, algo_op, batch_model, start: datetime, duration):
        """The ``(start, end)`` of the requested arrangement and its raw calendar estimate ``(estimated_start, end)``."""
        # 开始时刻已由 change_input 准入成工厂本地时间的 datetime；完工不早于开始，这一行不再经 admitted_times 准入。
        try:
            estimated_start, end = estimate(
                self.engine,
                current,
                algo_op=algo_op,
                batch_model=batch_model,
                start=start,
                duration=duration,
            )
        except AppError:
            # 日历引擎的领域拒绝：班次里找不到可排时间、越过可表示日期、日历资料不合规则。
            # estimate 自己的拒绝、存储损坏与代码缺陷不是 AppError，原样上抛。
            reject("calendar_unproven", "真实日历或原工时不能计算完工时间，本次调整未写入。", 422)
        if row["original"].get("point_work") is not None and estimated_start != start:
            reject("point_calendar_conflict", "所选点时间不在允许班次内，未推迟完工或改成正时长，原草稿保留。", 422)
        return start, end, (estimated_start, end)
