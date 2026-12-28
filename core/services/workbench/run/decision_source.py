"""One request's archived run, candidate arrangements and fixed comparison scope."""

from dataclasses import dataclass
from datetime import datetime
from functools import cached_property
from typing import (
    AbstractSet,
    Any,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
    overload,
)

from core.models.content import read_stored_json
from core.models.enums import (
    RUN_RESOURCE_VIEW_VALUES,
    RUN_UNFINISHED_STATE_VALUES,
    PlanImpactReferenceKind,
    PlanImpactTargetKind,
)
from core.models.workbench_plan_scope import request_window
from core.models.workbench_run_artifact import UNIFIED_PROCESS_VERSION
from core.models.workbench_run_candidate import local_time as archived_local_time
from core.models.workbench_run_candidate import reference, reject
from core.models.workbench_run_receipt import PersistedReceipt
from core.services.workbench.facts.candidate_read_source import SavedRun, load_saved_run
from core.services.workbench.facts.candidate_values import corrupt
from core.services.workbench.facts.changeover_scans import (
    UNAVAILABLE_CHANGEOVER_SCAN,
    ChangeoverInput,
    ChangeoverScan,
    ChangeoverScans,
)
from core.services.workbench.facts.changeovers import (
    EMPTY_ACTUAL_BACKGROUND,
    EMPTY_SIDE_OCCUPANCY,
    ActualBackground,
    SideOccupancy,
)
from core.services.workbench.facts.completion_scope import project_completion_summary
from core.services.workbench.facts.decision_baseline import read_decision_baseline
from core.services.workbench.facts.decision_delivery import UnbasedDelivery, project_unbased_decision_delivery
from core.services.workbench.facts.decision_metrics import (
    METRIC_DEFINITIONS_BY_KEY,
    delivery_summary_from_coverage,
)
from core.services.workbench.facts.decision_preparation import project_decision_preparation_rows
from core.services.workbench.facts.decision_read_models import (
    Memberships,
    analysis_arrangements,
    by_operation,
    decode_model,
    resource_catalog,
)
from core.services.workbench.facts.decision_selection import selection_basis
from core.services.workbench.facts.delay_diagnosis_copy import admit_public_delay_diagnosis
from core.services.workbench.facts.delivery_projection import DELIVERY_SOURCES
from core.services.workbench.facts.operation_effort_evidence import saved_operation_efforts
from core.services.workbench.facts.preparation_projection import build_external_group_labels, preparation_summary
from core.services.workbench.facts.resource_projection import OccupancyBudget
from core.shared.local_datetime import LocalWindow
from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository
from data.repositories.workbench_plan_impacts_repo import WorkbenchPlanImpactsRepository
from data.repositories.workbench_run_repo import WorkbenchRunRepository

#: The stability differences a recommendation backs with saved operation comparison rows.
STABILITY_METRIC_KEYS = tuple(key for key, row in METRIC_DEFINITIONS_BY_KEY.items() if row["group"] == "stability")
#: Default page size used when drilling from a recommendation support target into the preparation table.
PREPARATION_DRILL_PAGE_SIZE = 20


class PreparationTarget(NamedTuple):
    operation_ref: str
    batch_ref: str
    side: str
    allocation_state: str
    page: int


_SEALED_MESSAGE = (
    "决策读快照已关闭，投影阶段不能再查数据库。请在该视图的读取步骤（读快照内，decision_session.sealed_load "
    "之前）先取出这项归档。"
)


@dataclass(frozen=True)
class AdmittedDecisionQuery:
    comparison_mode: Optional[str]
    reference_candidate_ref: Optional[str]
    selected_candidate_ref: Optional[str]
    window: Optional[LocalWindow]
    resource_view: str

    def require_selected(self, message: str) -> None:
        if self.selected_candidate_ref is None:
            reject("invalid_input", message, 422)

    def require_official_selected(self, message: str) -> None:
        if self.selected_candidate_ref is None or self.comparison_mode != "admission_official":
            reject("invalid_input", message, 422)


DEFAULT_ADMITTED_DECISION_QUERY = AdmittedDecisionQuery(
    comparison_mode=None,
    reference_candidate_ref=None,
    selected_candidate_ref=None,
    window=None,
    resource_view="selected_batches",
)


def admit_decision_query(
    *,
    comparison_mode: Optional[str] = None,
    reference_candidate_ref: Optional[str] = None,
    selected_candidate_ref: Optional[str] = None,
    range_start: object = None,
    range_end: object = None,
    resource_view: str = "selected_batches",
) -> AdmittedDecisionQuery:
    if reference_candidate_ref is not None:
        reference(reference_candidate_ref)
    if selected_candidate_ref is not None:
        reference(selected_candidate_ref)
    if comparison_mode is not None and comparison_mode not in ("candidates", "admission_official"):
        reject("invalid_input", "请选择同次候选方案或排产时的正式计划作为比较模式。", 422)
    if comparison_mode == "admission_official" and reference_candidate_ref is not None:
        reject("invalid_input", "比较排产时的正式计划时，请清除候选对比基准。", 422)
    effective_mode = (
        "candidates" if comparison_mode is None and reference_candidate_ref is not None else comparison_mode
    )
    if resource_view not in RUN_RESOURCE_VIEW_VALUES:
        reject("invalid_input", "请选择本次所选批次或方案全部安排。", 422)
    window = request_window(
        range_start,
        range_end,
        status=422,
        missing_message="比较时间范围要同时填写开始和结束时间。",
        order_message="比较时间范围结束时间须晚于开始时间。",
        format_message="比较时间范围请按 2026-09-13 08:30 这样填写有效时间。",
        nonexistent_message="比较时间范围请按 2026-09-13 08:30 这样填写有效时间。",
    )
    return AdmittedDecisionQuery(
        comparison_mode=effective_mode,
        reference_candidate_ref=reference_candidate_ref,
        selected_candidate_ref=selected_candidate_ref,
        window=window,
        resource_view=resource_view,
    )


class DecisionRunFacts:
    """One run's decision facts that no comparison mode or window changes, read and checked once: its head, its saved
    decision header, context and memberships and each saved candidate summary; on first use each side's saved
    compact occupancy, the admitted calendar and the run's saved historical work. Every
    view of the run a request reads (``DecisionSource``: a history trend reads one run over several windows) shares
    them. The side caches are keyed by computation key, ``reference`` being the admission official plan (no other
    reference side saves any)."""

    def __init__(self, store, run_ref: str, *, checked_candidate_refs: Sequence[str] = ()):
        self._repo, self._sealed = WorkbenchRunRepository(store.conn), False
        self.run = store.run(run_ref)
        # A queued or running run's read model is still as admitted: it has no header yet.
        self.finished = self.run["state"] not in RUN_UNFINISHED_STATE_VALUES
        if not self.finished:
            for candidate_ref in checked_candidate_refs:
                if store.candidate_run(candidate_ref) != run_ref:
                    reject("invalid_input", "比较候选属于另一轮排产，请选择本次排产中的方案。", 422)
                corrupt()
        if self.finished and checked_candidate_refs:
            raw_header = self.repo.decision_read_model(run_ref, ("header",))
            header = decode_model(raw_header, ("header",))["header"]
            if header["state"] != self.run["state"]:
                corrupt()
            rows = header["candidates"]
            row_refs = {row["candidate_ref"] for row in rows}
            for candidate_ref in checked_candidate_refs:
                if candidate_ref not in row_refs:
                    if store.candidate_run(candidate_ref) != run_ref:
                        reject("invalid_input", "比较候选属于另一轮排产，请选择本次排产中的方案。", 422)
                    corrupt()
            self.header, self.rows = header, rows
            raw_body = self.repo.decision_read_model(run_ref, ("context", "memberships"))
        else:
            fields = ("header", "context", "memberships") if self.finished else ("context", "memberships")
            raw_body = self.repo.decision_read_model(run_ref, fields)
            if self.finished:
                header = decode_model(raw_body, ("header",))["header"]
                if header["state"] != self.run["state"]:
                    corrupt()
                self.header, self.rows = header, header["candidates"]
            else:
                self.header, self.rows = None, []
        body = decode_model(raw_body, ("context", "memberships"))
        self.context, self.memberships = body["context"], Memberships(body["memberships"])
        self.candidate_models = self._load_candidate_models(run_ref)
        self.side_occupancy: Dict[str, SideOccupancy] = {}

    @property
    def repo(self) -> WorkbenchRunRepository:
        if self._sealed:
            raise RuntimeError(_SEALED_MESSAGE)
        return self._repo

    def seal(self) -> None:
        """Close the run's archive reads when its read snapshot closes: what was read stays, a further query raises."""
        self._sealed = True

    def _load_candidate_models(self, run_ref: str) -> Dict[str, Dict[str, Dict[str, Any]]]:
        """Each saved candidate's read model by candidate ref, its decoded fields (``decode_model``) by name: its
        summary, checked here; ``DecisionSource._candidate_projection`` adds the others on first use."""
        models: Dict[str, Dict[str, Dict[str, Any]]] = {}
        for row in self.repo.candidate_read_models(run_ref) if self.rows else ():
            model = decode_model(row, ("summary",))
            summary = model["summary"]
            if (
                row["run_ref"] != run_ref
                or summary.get("run_ref") != run_ref
                or summary.get("candidate_ref") != row["candidate_ref"]
            ):
                corrupt()
            models[row["candidate_ref"]] = model
        if set(models) != {row["candidate_ref"] for row in self.rows}:
            corrupt()
        for row in self.rows:
            summary = models[row["candidate_ref"]]["summary"]
            if summary.get("task_count") != row["task_count"]:
                corrupt()
        return models

    @cached_property
    def calendar_archive(self):
        """The admitted calendar archive every resource window of the run reads its capacity from."""
        return decode_model(self.repo.decision_read_model(self.run["run_ref"], ("calendar",)), ("calendar",))[
            "calendar"
        ]

    @cached_property
    def actual_background(self) -> ActualBackground:
        """The run's saved valid historical internal work its candidates' changeover scans read."""
        return ActualBackground(
            decode_model(
                self.repo.decision_read_model(self.run["run_ref"], ("actual_background",)),
                ("actual_background",),
            )["actual_background"]
        )

    @cached_property
    def external_group_labels(self) -> Dict[Tuple[str, str], str]:
        """Stable readable external-group labels over the run's full archived sides plus admission baseline version."""
        baseline_version = self.context["official_members"]["identity"]["version"]
        return build_external_group_labels(
            self.repo.external_group_entries(self.run["run_ref"], baseline_version=baseline_version)
        )


class DecisionSource:
    def __init__(
        self,
        store,
        run_ref,
        *,
        admitted_query: AdmittedDecisionQuery = DEFAULT_ADMITTED_DECISION_QUERY,
        run_facts: Optional[DecisionRunFacts] = None,
        changeover_scans: Optional[ChangeoverScans] = None,
        occupancy_budget: Optional[OccupancyBudget] = None,
    ):
        """``admitted_query`` is what the caller already admitted in this request; ``run_facts`` the run's facts
        another view of it already read from ``store`` (``HistoryReader``), else this view reads them;
        ``changeover_scans`` the request's changeover batch and ``occupancy_budget`` the resource cells budget its
        other views share (``HistoryReader``), else this view keeps its own."""
        if run_facts is None:
            checked = tuple(
                dict.fromkeys(
                    ref
                    for ref in (admitted_query.reference_candidate_ref, admitted_query.selected_candidate_ref)
                    if ref is not None
                )
            )
            run_facts = DecisionRunFacts(store, run_ref, checked_candidate_refs=checked)
        self._store, self._impacts_repo, self._sealed = store, WorkbenchPlanImpactsRepository(store.conn), False
        self._run_facts = run_facts
        self._archive: Optional[Tuple[SavedRun, Dict[str, Dict[str, Any]]]] = None
        self._official_full: Optional[Dict[str, Any]] = None
        self._official_summary: Optional[Dict[str, Any]] = None
        self._reference_delivery: Optional[List[Dict[str, Any]]] = None
        self._pair_impact_aggregates: Dict[str, Dict[str, Any]] = {}
        self._batch_impacts: Dict[Tuple[str, Tuple[str, ...]], Dict[str, Dict[str, Any]]] = {}
        self._supporting_operations: Dict[Tuple[str, str], List[Tuple[str, bool, str]]] = {}
        self._preparation_targets: Dict[str, Mapping[str, Tuple[PreparationTarget, ...]]] = {}
        self._identity_codes: Dict[str, Optional[str]] = {}
        self._operation_labels: Dict[str, Dict[str, Any]] = {}
        self.run, self.finished = run_facts.run, run_facts.finished
        self.context, self.memberships = run_facts.context, run_facts.memberships
        self.header, self.rows = run_facts.header, run_facts.rows
        self._candidate_models = run_facts.candidate_models
        self._side_occupancy = run_facts.side_occupancy
        self._changeover_scans = ChangeoverScans() if changeover_scans is None else changeover_scans
        self._changeover_handles: Dict[Tuple[str, Optional[FrozenSet[str]]], int] = {}
        self.occupancy_budget = OccupancyBudget() if occupancy_budget is None else occupancy_budget
        self.basis = selection_basis(None if self.header is None else self.header["selection"], self.rows)
        strategy_cards = self.basis["strategy_cards"]
        default_comparison = None if strategy_cards is None else strategy_cards["default_comparison"]
        self.resource_view = admitted_query.resource_view
        if admitted_query.comparison_mode is None:
            if default_comparison is not None:
                self.comparison_mode = default_comparison["comparison_mode"]
                self.reference_ref = default_comparison["reference_candidate_ref"]
            else:
                self.comparison_mode = "candidates"
                self.reference_ref = self.basis["selected_candidate_ref"]
        else:
            self.comparison_mode = admitted_query.comparison_mode
            if self.comparison_mode == "candidates":
                if admitted_query.reference_candidate_ref is not None:
                    self.reference_ref = admitted_query.reference_candidate_ref
                elif default_comparison is not None and default_comparison["reference_candidate_ref"] is not None:
                    self.reference_ref = default_comparison["reference_candidate_ref"]
                else:
                    self.reference_ref = self.basis["selected_candidate_ref"]
            else:
                self.reference_ref = None
        self.selected_ref = (
            admitted_query.selected_candidate_ref
            if admitted_query.selected_candidate_ref is not None
            else self.basis["selected_candidate_ref"]
        )
        self._reference_row = self._candidate_reference(self.reference_ref)
        self.selected = self._candidate_reference(self.selected_ref)
        self._analysis, self._operation_arrangements, self._operation_efforts = {}, {}, {}
        self._batch_details: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._batch_deliveries: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._occupancy: Dict[str, Any] = {}
        self._resource_occupancy: Dict[Tuple[str, Optional[Tuple[str, ...]]], Any] = {}
        self.batch_refs: List[str] = sorted(self.input["batch_refs"])
        self.admitted_operation_refs: List[str] = sorted(self._members("admission_operation_refs"))
        self._range_start, self._range_end, self.window_bounds = self._resolve_window(admitted_query)

    def require_finished(self) -> None:
        if not self.finished:
            reject("constraint_conflict", "排产尚未结束，请刷新排产进度后再查看方案", 409)

    @property
    def store(self):
        if self._sealed:
            raise RuntimeError(_SEALED_MESSAGE)
        return self._store

    @property
    def repo(self) -> WorkbenchRunRepository:
        return self._run_facts.repo

    @property
    def impacts_repo(self) -> WorkbenchPlanImpactsRepository:
        if self._sealed:
            raise RuntimeError(_SEALED_MESSAGE)
        return self._impacts_repo

    def seal(self) -> None:
        """Close this view's archive reads once its read snapshot closes: everything the view's read step took out
        stays readable for its projection, any further query raises."""
        self._sealed = True
        self._run_facts.seal()

    def _saved_archive(self) -> Tuple[SavedRun, Dict[str, Dict[str, Any]]]:
        """This run's saved archive, loaded on first use and bound to the candidates of the saved decision header, with
        its admitted dispositions read in the same step: a sealed projection never reaches the store through it."""
        if self._archive is None:
            saved = load_saved_run(self.store, self.run, self.rows)
            self._archive = saved, saved.disposition
        return self._archive

    @property
    def saved_run(self) -> SavedRun:
        return self._saved_archive()[0]

    @property
    def receipt(self) -> PersistedReceipt:
        # Only the views of a run with candidates read its receipt.
        return self.saved_run.persisted

    @property
    def capture(self):
        return self.saved_run.capture

    @property
    def facts(self):
        return self.saved_run.facts

    @property
    def disposition(self) -> Dict[str, Dict[str, Any]]:
        return self._saved_archive()[1]

    @property
    def input(self):
        return self.context["input"]

    def _members(self, field):
        return self.memberships.refs(self.context[field], "operation")

    def saved_candidate(self, candidate_ref, *, include_evaluations: bool = True, metric_keys=None):
        internal = {
            "catalog",
            "scheduled_operation_refs",
            "resource_views",
            "run_ref",
            "default_resource_cohorts",
            *(() if include_evaluations else ("evaluations",)),
        }
        raw = {
            key: item for key, item in self._candidate_models[candidate_ref]["summary"].items() if key not in internal
        }
        if metric_keys is not None:
            wanted = set(metric_keys)
            raw["metrics"] = {key: item for key, item in raw["metrics"].items() if key in wanted}
        return self.memberships.expand(raw)

    def saved_candidate_catalog(self, candidate_ref, *, fields=None):
        value = self._candidate_models[candidate_ref]["summary"]["catalog"]
        return self.memberships.expand(value if fields is None else {field: value[field] for field in fields})

    def full_candidate_resources(self, candidate_ref: str) -> List[Dict[str, Any]]:
        return self._candidate_models[candidate_ref]["summary"]["resource_views"]["full_candidate"]["resources"]

    @property
    def range_start(self) -> str:
        return self._range_start

    @property
    def range_end(self) -> str:
        return self._range_end

    @property
    def is_default_window(self) -> bool:
        return self._range_start == self.context["range_start"] and self._range_end == self.context["range_end"]

    def side_key(self, key: str) -> str:
        comp = self.computation_key(key)
        if comp == "reference":
            return "official" if self.comparison_mode == "admission_official" else "missing_reference"
        return comp

    def impact_reference(self) -> Tuple[str, str]:
        """The ``(reference_kind, reference_ref)`` pair for persisted ``WorkbenchPlanImpacts`` lookups."""
        if self.comparison_mode == "candidates":
            if self.reference_ref is not None:
                return PlanImpactReferenceKind.RUN_CANDIDATE.value, self.reference_ref
            return PlanImpactReferenceKind.NONE.value, ""
        if self.baseline["state"] == "available":
            return PlanImpactReferenceKind.OFFICIAL_PLAN.value, self.baseline["plan_ref"]
        return PlanImpactReferenceKind.NONE.value, ""

    def pair_impact_aggregate(self, candidate_ref: str) -> Optional[Dict[str, Any]]:
        """Full-admission operation-change totals and pair comparability aggregated once per candidate from
        persisted ``WorkbenchPlanImpacts``; None when the viewing baseline is unavailable."""
        if self.baseline["state"] != "available":
            return None
        if candidate_ref not in self._pair_impact_aggregates:
            ref_kind, ref_ref = self.impact_reference()
            self._pair_impact_aggregates[candidate_ref] = self.impacts_repo.aggregate_operation_changes(
                target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
                target_ref=candidate_ref,
                reference_kind=ref_kind,
                reference_ref=ref_ref,
            )
        return self._pair_impact_aggregates[candidate_ref]

    def pair_comparable_by_refs(self, candidate_ref: str, batch_refs: Sequence[str]) -> Dict[str, bool]:
        """Persisted per-batch delivery comparability for ``batch_refs`` against the active viewing baseline: taken
        from the impact rows this request already read for them (``impacts_by_batch_refs``), else read alone. Its one
        caller keeps the projection per candidate (``DecisionCompletion._common_projection``)."""
        key = candidate_ref, tuple(batch_refs)
        if key in self._batch_impacts:
            return {ref: row["details"]["comparable"] for ref, row in self._batch_impacts[key].items()}
        ref_kind, ref_ref = self.impact_reference()
        return self.impacts_repo.comparable_by_batch_refs(
            target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
            target_ref=candidate_ref,
            reference_kind=ref_kind,
            reference_ref=ref_ref,
            batch_refs=batch_refs,
        )

    def impacts_by_batch_refs(self, candidate_ref: str, batch_refs: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        """Persisted batch impact rows for ``batch_refs`` against the active viewing baseline, read once per candidate
        and batch set."""
        key = candidate_ref, tuple(batch_refs)
        if key not in self._batch_impacts:
            ref_kind, ref_ref = self.impact_reference()
            self._batch_impacts[key] = self.impacts_repo.impacts_by_batch_refs(
                target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
                target_ref=candidate_ref,
                reference_kind=ref_kind,
                reference_ref=ref_ref,
                batch_refs=batch_refs,
            )
        return self._batch_impacts[key]

    def set_preparation_targets(self, candidate_ref: str, targets: Mapping[str, Tuple[PreparationTarget, ...]]) -> None:
        """Store pre-seal resolved preparation drill targets keyed by metric name for ``candidate_ref``."""
        self._preparation_targets[candidate_ref] = targets

    def preparation_targets(self, candidate_ref: str) -> Mapping[str, Tuple[PreparationTarget, ...]]:
        """Pre-seal resolved preparation drill targets for ``candidate_ref``."""
        return self._preparation_targets[candidate_ref]

    def supporting_operation_rows(self, candidate_ref: str, metric: str) -> List[Tuple[str, bool, str]]:
        """Up to three saved operation comparison rows backing stability ``metric`` of ``candidate_ref`` against the
        available reference (``WorkbenchRunRepository.supporting_operation_refs``), read once per candidate and
        metric."""
        key = candidate_ref, metric
        if key not in self._supporting_operations:
            self._supporting_operations[key] = self.repo.supporting_operation_refs(
                self.run["run_ref"], self.side_key("reference"), candidate_ref, metric=metric
            )
        return self._supporting_operations[key]

    def side_delivery_summary(self, key: str) -> Dict[str, Any]:
        """One side's whole-batch delivery summary: a saved side's restored from its archived ``coverage.delivery``
        without decoding per-batch JSON; a candidate comparison's reference choosing no candidate gets it with its
        unbased rows from their one kernel frame, projected after the read (``_missing_reference_delivery``; read step
        ``materialize_projection(key, "delivery")``)."""
        comp = self.computation_key(key)
        if comp == "reference":
            if self.comparison_mode != "admission_official":
                return self._missing_reference_delivery.summary
            cov = self.official_summary["coverage"]["delivery"]
        else:
            cov = self._candidate_models[comp]["summary"]["coverage"]["delivery"]
        return delivery_summary_from_coverage(cov)

    def delivery_covered_batch_refs(self, key: str) -> List[str]:
        """Archived ``covered_batch_refs`` of ``overdue_count`` for ``key``, expanded from memberships."""
        comp = self.computation_key(key)
        raw_metric = (
            self.official_summary["core_metrics"]["overdue_count"]
            if comp == "reference"
            else self._candidate_models[comp]["summary"]["metrics"]["overdue_count"]
        )
        return self.memberships.refs(raw_metric["covered_batch_refs"], "batch")

    @property
    def external_group_labels(self) -> Dict[Tuple[str, str], str]:
        """Fixed full-run merged external-group labels shared across every comparison mode and read path."""
        return self._run_facts.external_group_labels

    @cached_property
    def _context_resource_codes(self) -> Dict[str, str]:
        return {item["ref"]: item["saved_id"] for item in self.context["resources"]}

    def resource_business_codes(self, refs: Iterable[str]) -> Dict[str, str]:
        """Resolve ``{ref: business_code}`` for referenced machine/operator/supplier refs.

        Reads admitted ``context['resources']`` (projected from admission ``entity_refs``) first, then batch-fills
        any remaining refs (suppliers and historical out-of-admission resource identities) via
        ``WorkbenchIdentityRepository`` without loading ``saved_run``.
        """
        wanted = sorted({ref for ref in refs if ref})
        if not wanted:
            return {}
        known = self._context_resource_codes
        result = {ref: known[ref] for ref in wanted if ref in known}
        missing = [ref for ref in wanted if ref not in result and ref not in self._identity_codes]
        if missing:
            identities = WorkbenchIdentityRepository(self.store.conn).map_by_refs(missing)
            for ref in missing:
                identity = identities.get(ref)
                self._identity_codes[ref] = (
                    identity.entity_key
                    if identity is not None and identity.kind in ("machine", "operator", "supplier")
                    else None
                )
        for ref in wanted:
            if ref in result:
                continue
            code = self._identity_codes[ref]
            if code is not None:
                result[ref] = code
        return result

    def operation_labels(self, refs: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        """Batch-resolve readable operation labels from the run's operation catalog (falling back to the baseline
        version's own archive for formal-only operations outside the admitted catalog), cached on this source so
        projections after ``seal()`` read what the read step materialized."""
        wanted = sorted({ref for ref in refs if ref})
        if not wanted:
            return {}
        missing = [ref for ref in wanted if ref not in self._operation_labels]
        if missing:
            fetched = self.repo.operation_catalog_labels(self.run["run_ref"], missing)
            self._operation_labels.update(fetched)
            formal_only = [ref for ref in missing if ref not in fetched]
            if formal_only:
                facts = self.facts
                rows = {row["operation_ref"]: row for row in facts.baseline_archive.rows}
                for ref in formal_only:
                    self._operation_labels[ref] = facts.baseline_operation_labels(rows[ref])
        return {ref: self._operation_labels[ref] for ref in wanted}

    def batch_label(self, batch_ref: str) -> str:
        """One admitted batch's batch number, reading already-decoded batch deliveries before ``batch_labels``."""
        if self.selected_ref is not None:
            cached = self._batch_deliveries.get((self.selected_ref, batch_ref))
            if cached is not None:
                return cached["batch_id"]
        return self.batch_labels[batch_ref]

    def _default_resource_cohort(self, key: str) -> Optional[Dict[str, Any]]:
        """This side's saved default resource cohort of the read's comparison mode and resource view, still in its
        membership encoding; None off the default window, for a candidate comparison's reference choosing none, or
        for a side that saved none."""
        comp = self.computation_key(key)
        if not self.is_default_window or comp == "reference" and self.comparison_mode == "candidates":
            return None
        container = self.official if comp == "reference" else self._candidate_models[comp]["summary"]
        cohorts = container.get("default_resource_cohorts")
        return None if cohorts is None else cohorts[f"{self.comparison_mode}:{self.resource_view}"]

    def has_precomputed_resource_cohort(self, key: str) -> bool:
        """Whether this side saved the default cohort ``precomputed_resource_cohort`` expands, read without expanding
        it."""
        return self._default_resource_cohort(key) is not None

    def precomputed_resource_cohort(
        self, key: str, *, metric_keys: AbstractSet[str], include_summaries: bool = True
    ) -> Optional[Dict[str, Any]]:
        raw = self._default_resource_cohort(key)
        if raw is None:
            return None
        metrics = {k: v for k, v in raw["metrics"].items() if k in metric_keys}
        expanded_metrics = self.memberships.expand(metrics) if metrics else {}
        if not include_summaries:
            return {"metrics": expanded_metrics}
        return {"summaries": self.memberships.expand(raw["summaries"]), "metrics": expanded_metrics}

    def _saved_projection(self, key, field):
        """Load and validate a request's cached raw field before membership expansion."""
        key = self.computation_key(key)
        if key == "reference":
            if self.comparison_mode == "candidates":
                return self._missing_reference_projection(field)
            if field == "completion":
                return self.official_summary["completion"]
            return self.official[field]
        return self._candidate_projection(key, field)

    def _candidate_projection(self, candidate_ref: str, field: str) -> Dict[str, Any]:
        """``candidate_ref``'s saved read-model ``field``, decoded into its model (``_load_candidate_models``) once."""
        model = self._candidate_models[candidate_ref]
        if field not in model:
            saved = self.repo.candidate_read_model(candidate_ref, (field,))
            if saved is None or saved["run_ref"] != self.run["run_ref"]:
                corrupt()
            model.update(decode_model(saved, (field,)))
        return model[field]

    def saved_projection(self, key, field):
        return self.memberships.expand(self._saved_projection(key, field))

    def materialize_projection(self, key, field) -> None:
        """Read the saved ``field`` projection ``saved_projection`` returns for ``key``. A candidate comparison's
        reference choosing no candidate projects it from the saved run (``_missing_reference_projection``) after the
        read."""
        comp = self.computation_key(key)
        if comp == "reference" and self.comparison_mode == "candidates":
            self._saved_archive()
        else:
            self._saved_projection(comp, field)

    def _arrangements(self, key) -> Tuple[List[Dict[str, Any]], Dict[str, Tuple[datetime, datetime]]]:
        """This side's arranged rows and their intervals from one decode of its compact arrangements
        (``analysis_arrangements``); nothing while no candidate is chosen to compare against."""
        key = self.computation_key(key)
        if key not in self._analysis:
            if key != "reference":
                self._analysis[key] = analysis_arrangements(self._candidate_projection(key, "arrangements"))
            elif self.comparison_mode == "admission_official":
                self._analysis[key] = self.official_arrangements
            else:
                self._analysis[key] = [], {}
        return self._analysis[key]

    def analysis_tasks(self, key):
        """This side's arranged rows (``_arrangements``)."""
        return self._arrangements(key)[0]

    def operation_arrangements(self, key):
        """Each operation's one arranged task on this side, keyed by permanent operation reference."""
        name = self.computation_key(key)
        if name not in self._operation_arrangements:
            self._operation_arrangements[name] = by_operation(self.analysis_tasks(name))
        return self._operation_arrangements[name]

    def arrangement_available(self, key):
        """Every saved candidate has its arrangement; only the reference side can lack one."""
        return self.computation_key(key) != "reference" or self.baseline["state"] == "available"

    @cached_property
    def _operation_batch_refs(self) -> Dict[str, str]:
        operations, batches = self.memberships.value["operation_refs"], self.memberships.value["batch_refs"]
        positions = self.context["operation_batch_indices"]
        if len(positions) != len(operations) or any(
            type(pos) is not int or not 0 <= pos < len(batches) for pos in positions
        ):
            corrupt()
        return {ref: batches[pos] for ref, pos in zip(operations, positions)}

    def operation_batch_ref(self, operation_ref):
        """``operation_ref`` 是本次运行成员目录里的工序；每道成员工序在受理时都存了所属批次的下标。"""
        return self._operation_batch_refs[operation_ref]

    def scheduled_refs(self, key):
        key = self.computation_key(key)
        value = (
            self.official["operation_refs"]
            if key == "reference"
            else self._candidate_models[key]["summary"]["scheduled_operation_refs"]
        )
        refs = set(self.memberships.refs(value, "operation"))
        return refs & self.operation_refs if key == "reference" else refs

    @property
    def calendar_archive(self):
        return self._run_facts.calendar_archive

    @cached_property
    def catalog_machines(self):
        return self.repo.saved_catalog_machines(self.run["run_ref"])

    @cached_property
    def batch_labels(self) -> Dict[str, str]:
        """Each admitted batch's batch number by permanent ref, as the selected side saved it (every side saved a row
        per admitted batch): what the batch dropdowns show and an export names a selected batch by; read on first use."""
        return self.repo.side_batch_labels(self.run["run_ref"], self.selected_ref)

    def _view_resources(self, view, field, kinds):
        """The saved ``kinds`` resources of the reference plan's and every candidate's resource ``view`` (its
        ``field``: ``resources`` or ``arranged_resources``), by ref."""
        views = [self.official_summary["resource_views"][view]] if self.comparison_mode == "admission_official" else []
        views += [
            self._candidate_models[candidate["candidate_ref"]]["summary"]["resource_views"][view]
            for candidate in self.rows
        ]
        resources = {}
        for view_data in views:
            for row in view_data[field]:
                if row["kind"] in kinds:
                    resources[row["ref"]] = {"ref": row["ref"], "label": row["label"], "kind": row["kind"]}
        return resources

    def arranged_resources(self, view, kinds):
        """The saved ``kinds`` resources the reference plan's and every candidate's arrangements name in ``view``,
        each occupied segment's included, point events' too, by ref."""
        return self._view_resources(view, "arranged_resources", kinds)

    @cached_property
    def occupied_machines(self):
        """Every machine this run's full arrangements hold positive internal machine time on: the machines a
        changeover sequence can run on."""
        return self._view_resources("full_candidate", "resources", ("machine",))

    @cached_property
    def archive_machines(self):
        """Every machine an arrangement of this run names plus the admission catalog's other machines: every machine
        a saved requirement may name."""
        machines = self.arranged_resources("full_candidate", ("machine",))
        for row in self.catalog_machines:
            machines.setdefault(row["ref"], {"ref": row["ref"], "label": row["label"], "kind": "machine"})
        return machines

    @cached_property
    def saved_process(self):
        """完成运行的共同过程存档，在存储边界一次性核验版本，以及它与本次 run_options 的目标目录一致。"""
        process = decode_model(self.repo.decision_read_model(self.run["run_ref"], ("process",)), ("process",))[
            "process"
        ]
        options = self.context["run_options"]
        if (
            process["version"] != UNIFIED_PROCESS_VERSION
            or process["primary_objective"] != options["primary_objective"]
            or process["target_objectives"] != options["target_objectives"]
        ):
            corrupt()
        return process

    @overload
    def _candidate_reference(self, candidate_ref: None) -> None: ...
    @overload
    def _candidate_reference(self, candidate_ref: str) -> Dict[str, Any]: ...

    def _candidate_reference(self, candidate_ref: Optional[str]) -> Optional[Dict[str, Any]]:
        if candidate_ref is None:
            return
        candidate = next((row for row in self.rows if row["candidate_ref"] == candidate_ref), None)
        if candidate is None:
            if self.store.candidate_run(candidate_ref) != self.run["run_ref"]:
                reject("invalid_input", "比较候选属于另一轮排产，请选择本次排产中的方案。", 422)
            corrupt()
        return candidate

    def _resolve_window(self, admitted_query: AdmittedDecisionQuery) -> Tuple[str, str, Tuple[datetime, datetime]]:
        window = admitted_query.window
        if window is not None:
            # 准入只收规范的本地时刻文本，公开范围就是这两个时刻的文本。
            start, end = window.start, window.end
            return start.isoformat(), end.isoformat(), (start, end)
        range_start, range_end = self.context["range_start"], self.context["range_end"]
        try:
            start = archived_local_time(range_start)
            end = archived_local_time(range_end)
        except ValueError:
            corrupt()
        if start >= end:
            corrupt()
        return range_start, range_end, (start, end)

    @cached_property
    def scope(self) -> Dict[str, Any]:
        baseline = self.baseline
        identity = (
            {"kind": "candidate", "candidate_ref": self.reference_ref}
            if self.comparison_mode == "candidates"
            else {"kind": "admission_official", "baseline_ref": baseline["baseline_ref"]}
        )
        return {
            "run_ref": self.run["run_ref"],
            "comparison_mode": self.comparison_mode,
            "selected_candidate_ref": self.selected_ref,
            "reference": identity,
            "reference_state": baseline["state"],
            "range_start": self._range_start,
            "range_end": self._range_end,
            "batch_count": len(self.batch_refs),
            "operation_count": len(self.admitted_operation_refs),
            "resource_view": self.resource_view,
            "metric_scope": "full_admission",
            "time_basis": "factory_local",
            "delta_basis": "candidate_minus_reference",
            "run_options": self.context["run_options"],
            "resource_refs": {kind: self.resource_cohort[kind + "_refs"] for kind in ("machine", "operator")},
        }

    def _delivery_nav_context(self, side_key: str, batch_ref: str) -> Dict[str, Any]:
        if side_key == "official":
            return {
                "side_kind": "official",
                "plan_ref": self.baseline.get("plan_ref"),
                "batch_ref": batch_ref,
            }
        return {
            "side_kind": "candidate",
            "run_ref": self.run["run_ref"],
            "candidate_ref": side_key,
            "batch_ref": batch_ref,
        }

    def _admit_delivery_row(self, side_key: str, row: Any) -> Dict[str, Any]:
        if type(row) is not dict or row.get("delivery_source") not in DELIVERY_SOURCES:
            corrupt()
        admitted = dict(row)
        admitted["delay_diagnosis"] = admit_public_delay_diagnosis(
            row,
            basis="run_admission",
            carrier="decision",
            nav_context=self._delivery_nav_context(side_key, row["batch_ref"]),
        )
        return admitted

    def batch_detail(self, side_key: str, batch_ref: str, raw: str) -> Dict[str, Any]:
        """The saved batch detail ``raw`` that ``side_key`` holds for ``batch_ref`` (``WorkbenchRunSideBatches.detail_json``),
        decoded once per request: a side's whole delivery, its single-batch read and the paged comparison rows share it,
        and its delivery row is the one ``side_delivery_rows`` gives for that batch."""
        key = side_key, batch_ref
        if key not in self._batch_details:
            decoded = read_stored_json(raw, dict)
            admitted_delivery = self._admit_delivery_row(side_key, decoded["delivery"])
            decoded["delivery"] = admitted_delivery
            self._batch_details[key] = decoded
            self._batch_deliveries[key] = admitted_delivery
        return self._batch_details[key]

    def delivery(self, key):
        """Each admitted batch's saved delivery on this side, in permanent batch-ref order: a candidate's is the one its
        batch pagination rows hold (``batch_detail``), taken as is once this request holds every admitted batch's row
        (``side_delivery_rows``); the reference's its own projection's, whose delivery rows hold no membership field
        and, against the admission's official plan, are the rows that side saved per batch, so ``side_delivery_rows``
        gives them back."""
        comp = self.computation_key(key)
        if comp == "reference":
            if self._reference_delivery is None:
                side = self.side_key("reference")
                rows = [self._admit_delivery_row(side, row) for row in self._saved_projection(comp, "delivery")]
                if self.comparison_mode == "admission_official":
                    self._batch_deliveries.update((("official", row["batch_ref"]), row) for row in rows)
                self._reference_delivery = rows
            return self._reference_delivery
        if all((comp, ref) in self._batch_deliveries for ref in self.batch_refs):
            return [self._batch_deliveries[comp, ref] for ref in self.batch_refs]
        return [
            self.batch_detail(comp, batch_ref, raw)["delivery"]
            for batch_ref, raw in self.repo.side_batch_details(self.run["run_ref"], comp)
        ]

    def side_deliveries(self, key: str, batch_refs: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        """Saved delivery rows of admitted ``batch_refs`` on ``key`` by batch ref: a saved side's per-batch rows
        (``side_delivery_rows``); the reference's own projection rows of them while it saved none, comparing no chosen
        candidate or in a run without candidates."""
        if not batch_refs:
            return {}
        if self.side_key(key) == "missing_reference" or not self.rows:
            wanted = set(batch_refs)
            return {row["batch_ref"]: row for row in self.delivery("reference") if row["batch_ref"] in wanted}
        return self.side_delivery_rows(key, batch_refs)

    def side_delivery_rows(self, key: str, batch_refs: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        """A saved side's ``$.delivery`` rows of admitted ``batch_refs`` (every side saved a row per admitted batch) by
        batch ref: a row this request already holds (a decoded detail's, the reference's whole delivery or an earlier
        read; ``batch_detail`` / ``delivery``) gives its own, the rest read in one query without ``last_operations``
        or ``task_bounds_us``."""
        side = self.side_key(key)
        result: Dict[str, Dict[str, Any]] = {}
        missing: List[str] = []
        for ref in dict.fromkeys(batch_refs):
            pair = (side, ref)
            if pair in self._batch_deliveries:
                result[ref] = self._batch_deliveries[pair]
            else:
                missing.append(ref)
        if missing:
            fetched = self.repo.side_batch_deliveries_for_refs(self.run["run_ref"], side, missing)
            if len(fetched) != len(missing):
                corrupt()
            for ref, raw in fetched.items():
                row = self._admit_delivery_row(side, read_stored_json(raw, dict))
                self._batch_deliveries[side, ref] = row
                result[ref] = row
        return result

    def paged_completion_deliveries(
        self,
        candidate_ref: str,
        *,
        batch_refs: Optional[Sequence[str]],
        order: str,
        offset: int,
        limit: int,
    ) -> Tuple[List[Dict[str, Any]], int]:
        rows, total = self.repo.page_completion_batches(
            self.run["run_ref"],
            candidate_ref,
            batch_refs=batch_refs,
            order=order,
            offset=offset,
            limit=limit,
        )
        deliveries = [self.batch_detail(candidate_ref, batch_ref, raw)["delivery"] for batch_ref, raw in rows]
        return deliveries, total

    def _delivery_with_last_operations(self, detail: Dict[str, Any]) -> Dict[str, Any]:
        """A saved batch detail's delivery with the tied last operations its row saved beside it
        (``build_side_batch_rows``)."""
        return {**detail["delivery"], "last_operations": detail["last_operations"]}

    def delivery_detail(self, candidate_ref):
        """The candidate's saved delivery of every admitted batch, in permanent batch-ref order, with each batch's tied
        last operations: read from its batch pagination rows alone (``batch_detail``)."""
        return [
            self._delivery_with_last_operations(self.batch_detail(candidate_ref, batch_ref, raw))
            for batch_ref, raw in self.repo.side_batch_details(self.run["run_ref"], candidate_ref)
        ]

    def side_delivery_details(self, candidate_ref: str, batch_refs: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        """``delivery_detail`` of admitted ``batch_refs`` (the candidate saved a detail per admitted batch) by batch
        ref: a detail this request already decoded (``batch_detail``) gives its own, the rest read in one query without
        the candidate's other batches."""
        wanted = tuple(dict.fromkeys(batch_refs))
        missing = [ref for ref in wanted if (candidate_ref, ref) not in self._batch_details]
        if missing:
            fetched = self.repo.side_batch_details_for_refs(self.run["run_ref"], candidate_ref, missing)
            if len(fetched) != len(missing):
                corrupt()
            for ref, raw in fetched.items():
                self.batch_detail(candidate_ref, ref, raw)
        return {ref: self._delivery_with_last_operations(self._batch_details[candidate_ref, ref]) for ref in wanted}

    def computation_key(self, key):
        return (
            self.reference_ref
            if key == "reference" and self.comparison_mode == "candidates" and self.reference_ref is not None
            else key
        )

    def task_intervals(self, key):
        """This side's arranged rows' intervals (``_arrangements``)."""
        return self._arrangements(key)[1]

    @cached_property
    def official_details(self):
        """The admission baseline rebuilt from the saved capture."""
        return read_decision_baseline(self.capture, self.facts, self.disposition)

    @property
    def official(self) -> Dict[str, Any]:
        """The admitted official projection, with the default resource cohorts a run that saved results added."""
        official = self._official_full
        if official is None:
            official = decode_model(
                self.repo.decision_read_model(self.run["run_ref"], ("official",)),
                ("official",),
            )["official"]
            self._official_full = official
        return official

    @property
    def official_summary(self) -> Dict[str, Any]:
        """Lightweight official projection fields without decoding ``delivery``, ``preparation`` or ``operation_refs``."""
        if self._official_full is not None:
            return self._official_full
        if self._official_summary is None:
            row = self.repo.official_summary(self.run["run_ref"])
            if row is None:
                corrupt()
            self._official_summary = {
                "coverage": read_stored_json(row["coverage"], dict),
                "core_metrics": read_stored_json(row["core_metrics"], dict),
                "completion": read_stored_json(row["completion"], dict),
                "resource_views": read_stored_json(row["resource_views"], dict),
                "deferred_operation_refs": read_stored_json(row["deferred_operation_refs"], dict),
            }
        return self._official_summary

    def preload_official(self) -> None:
        """Load the full official projection once when this read needs full official fields."""
        if self.comparison_mode == "admission_official":
            _ = self.official

    def _has_view_resource(self, view: str, field: str, resource_ref: str, kinds: Sequence[str]) -> bool:
        for candidate in self.rows:
            view_data = self._candidate_models[candidate["candidate_ref"]]["summary"]["resource_views"][view]
            if any(row["ref"] == resource_ref and row["kind"] in kinds for row in view_data[field]):
                return True
        return False

    def preload_official_for_resource(
        self,
        view: str,
        field: str,
        resource_ref: str,
        kinds: Sequence[str],
        *,
        include_catalog_machines: bool = False,
    ) -> bool:
        """Confirm ``resource_ref`` (of ``kinds``) belongs to ``(view, field)`` and, in ``admission_official`` mode,
        load full ``official_json`` once only when the resource belongs to the comparison.

        Unknown resources return ``False`` without decoding ``official_json`` or querying ``official_summary``."""
        in_memory = self._has_view_resource(view, field, resource_ref, kinds) or (
            include_catalog_machines and any(row["ref"] == resource_ref for row in self.catalog_machines)
        )
        if self.comparison_mode != "admission_official":
            return in_memory
        if in_memory:
            self.preload_official()
            return True
        row = self.repo.official_read_model_if_resource(self.run["run_ref"], view, field, resource_ref, kinds)
        if row is None:
            corrupt()
        if row["official_json"] is None:
            return False
        self._official_full = decode_model(row, ("official",))["official"]
        return True

    def _missing_reference_projection(self, field: str):
        """The candidate comparison's reference while no candidate is chosen to compare against: nothing is arranged,
        so its preparation, delivery and completion are those of the admitted work with every arrangement unknown, each
        projected on first use from the saved run ``materialize_projection`` read, and only the one asked for."""
        if field == "preparation":
            return self._missing_reference_preparation
        if field == "delivery":
            return self._missing_reference_delivery.rows
        if field == "completion":
            return self._missing_reference_completion
        raise KeyError(field)

    @cached_property
    def _missing_reference_preparation(self) -> Dict[str, Any]:
        """Every admitted operation unarranged, summarized without the kernel."""
        rows = project_decision_preparation_rows(
            self.facts,
            self.admitted_operation_refs,
            {},
            {},
            run_ref=self.run["run_ref"],
            available=False,
            deferred_refs=self.deferred_refs,
        )
        return preparation_summary(rows, available=False, include_coverage=False)

    @cached_property
    def _missing_reference_delivery(self) -> UnbasedDelivery:
        """Every admitted batch without an admission baseline and their summary, judged by the kernel in one frame its
        completion and ``side_delivery_summary`` share, so it is projected after the read."""
        return project_unbased_decision_delivery(self.facts, self.batch_refs)

    @cached_property
    def _missing_reference_completion(self) -> Dict[str, Any]:
        """The completion of ``_missing_reference_delivery``: no batch is known complete."""
        return project_completion_summary(self._missing_reference_delivery.rows, [], available=False)

    @cached_property
    def official_arrangements(self) -> Tuple[List[Dict[str, Any]], Dict[str, Tuple[datetime, datetime]]]:
        raw = decode_model(
            self.repo.decision_read_model(self.run["run_ref"], ("official_arrangements",)),
            ("official_arrangements",),
        )["official_arrangements"]
        return analysis_arrangements(raw)

    @property
    def official_tasks(self):
        return self.official_arrangements[0]

    @cached_property
    def official_members(self):
        return self.memberships.expand(self.context["official_members"])

    @cached_property
    def baseline(self):
        if self.comparison_mode == "admission_official":
            return {**self.context["official_members"]["identity"], "candidate_ref": None}
        row = self._reference_row
        return {
            "kind": "candidate",
            "candidate_ref": self.reference_ref,
            "baseline_ref": None,
            "version": None,
            "source_candidate_ref": None,
            "label": row["label"] if row else None,
            "state": "available" if row else "selection_required",
        }

    @cached_property
    def before_tasks(self):
        return [row for row in self.official_details["tasks"] if row["operation_ref"] in self.operation_refs]

    def side_occupancy(self, key) -> SideOccupancy:
        """This side's saved compact occupancy (``SideOccupancy``), decoded once for every view of the run
        (``DecisionRunFacts``): a candidate's, the admission official plan's, or nothing while no candidate is chosen
        to compare against."""
        comp = self.computation_key(key)
        if comp == "reference" and self.comparison_mode != "admission_official":
            return EMPTY_SIDE_OCCUPANCY
        if comp not in self._side_occupancy:
            self._side_occupancy[comp] = SideOccupancy(
                self._candidate_projection(comp, "occupancy")
                if comp != "reference"
                else decode_model(
                    self.repo.decision_read_model(self.run["run_ref"], ("official_occupancy",)),
                    ("official_occupancy",),
                )["official_occupancy"]
            )
        return self._side_occupancy[comp]

    @property
    def actual_background(self) -> ActualBackground:
        """The run's saved valid historical internal work (``DecisionRunFacts.actual_background``)."""
        return self._run_facts.actual_background

    def _changeover_input(self, side: SideOccupancy) -> ChangeoverInput:
        """A side's arrangements for its changeover scan. A candidate's are followed by the entries of the run's valid
        historical work it saved (those of operations it arranges no row of): the run's background is read only for a
        side that saved any. An official reference plan saves none."""
        return side.changeover_input(self.actual_background if side.has_background else EMPTY_ACTUAL_BACKGROUND)

    def _changeover_handle(self, key, batch_refs: Optional[AbstractSet[str]]) -> int:
        comp = self.computation_key(key)
        scope_key = None if batch_refs is None else frozenset(batch_refs)
        cache_key = (comp, scope_key)
        handle = self._changeover_handles.get(cache_key)
        if handle is None:
            side = self.side_occupancy(comp)
            members = side.operation_refs if scope_key is None else side.batch_operation_refs(scope_key)
            handle = self._changeover_scans.register(
                (self.run["run_ref"], comp),
                lambda: self._changeover_input(side),
                scope=members & self.operation_refs,
                window=self.window_bounds,
            )
            self._changeover_handles[cache_key] = handle
        return handle

    def materialize_changeovers(self, key, *, batch_refs: Optional[AbstractSet[str]] = None) -> None:
        """Register ``changeover_scan``'s scan of ``key`` (of ``batch_refs`` unless None) in the request's changeover
        batch, reading its side's saved occupancy and, when that side saved entries of the run's historical work, the
        background they come from."""
        if self.arrangement_available(key):
            self._changeover_handle(key, batch_refs)

    def changeover_scan(self, key, *, batch_refs: Optional[AbstractSet[str]] = None) -> ChangeoverScan:
        """This side's changeovers under the request window (``materialize_changeovers`` registered it): each admitted
        operation it occupies machine time for (of ``batch_refs`` unless None) is a member. A reference side without
        an arrangement knows none."""
        if not self.arrangement_available(key):
            return UNAVAILABLE_CHANGEOVER_SCAN
        return self._changeover_scans.scan(self._changeover_handle(key, batch_refs))

    def unplaced_occupancy_count(self, key, batch_refs: AbstractSet[str]) -> int:
        """This side's whole occupancy rows of ``batch_refs`` in the resource view holding no machine."""
        view_refs = None if self.resource_view == "full_candidate" else self.operation_refs
        return self.side_occupancy(key).unplaced_count(view_refs, batch_refs)

    def occupancy(self, key):
        """This side's resource occupancy rows overlapping the request window, their intervals and the rows carrying
        actual occupancy (``SideOccupancy.occupancy``): every resource read stays inside ``window_bounds``."""
        comp = self.computation_key(key)
        if comp not in self._occupancy:
            self._occupancy[comp] = self.side_occupancy(comp).occupancy(*self.window_bounds)
        return self._occupancy[comp]

    def resource_occupancy(self, key, *, batch_refs=None):
        """``occupancy`` in the resource view (``selected_batches``: the admitted operations), narrowed to the batches
        asked for."""
        comp = self.computation_key(key)
        scope_key = None if batch_refs is None else tuple(sorted(set(batch_refs)))
        cache_key = (comp, scope_key)
        if cache_key not in self._resource_occupancy:
            rows, intervals, actual = self.occupancy(comp)
            if self.resource_view != "full_candidate":
                rows = [row for row in rows if row["operation_ref"] in self.operation_refs]
            if scope_key is not None:
                allowed = set(scope_key)
                rows = [row for row in rows if row["batch_ref"] in allowed]
            self._resource_occupancy[cache_key] = rows, intervals, actual
        return self._resource_occupancy[cache_key]

    def resource_tasks(self, candidate_ref):
        return self.resource_occupancy(candidate_ref)[0]

    def resource_task_intervals(self, key):
        return self.resource_occupancy(key)[1]

    def resource_actual_refs(self, key):
        return self.resource_occupancy(key)[2]

    @cached_property
    def operation_refs(self) -> FrozenSet[str]:
        return frozenset(self.admitted_operation_refs)

    @cached_property
    def resource_before_tasks(self):
        return self.resource_tasks("reference")

    @cached_property
    def resource_catalog(self) -> List[Dict[str, Any]]:
        """The comparison's common resource catalog (``resource_catalog``) in this resource view: every candidate's and,
        comparing the admission plan, the official side's resources, the same catalog admission precomputed its
        default cohorts from. A candidate reference is one of the candidates."""
        views = [self._candidate_models[row["candidate_ref"]]["summary"]["resource_views"] for row in self.rows]
        if self.comparison_mode == "admission_official":
            views.append(self.official_summary["resource_views"])
        return resource_catalog([view[self.resource_view]["resources"] for view in views], self.context["resources"])

    @cached_property
    def resource_cohort(self):
        resources = [{field: row[field] for field in ("kind", "ref", "label")} for row in self.resource_catalog]
        return {
            "source": "all_run_candidates_and_reference",
            "resource_view": self.resource_view,
            "resources": resources,
            **{
                kind + "_refs": [row["ref"] for row in resources if row["kind"] == kind]
                for kind in ("machine", "operator")
            },
        }

    @cached_property
    def resources(self):
        from .decision_resource_engine import DecisionResources

        return DecisionResources(self)

    def operation_efforts(self, candidate_ref: str):
        if candidate_ref not in self._operation_efforts:
            self._operation_efforts[candidate_ref] = saved_operation_efforts(
                self.receipt.operation_effort_for(candidate_ref), identities=self.facts.operations
            )
        return self._operation_efforts[candidate_ref]

    @cached_property
    def preparation(self):
        from .decision_preparation import DecisionPreparation

        return DecisionPreparation(self)

    @cached_property
    def changeovers(self):
        from .decision_changeovers import DecisionChangeovers

        return DecisionChangeovers(self)

    @cached_property
    def completion(self):
        from .decision_completion import DecisionCompletion

        return DecisionCompletion(self)

    @cached_property
    def deferred_refs(self) -> FrozenSet[str]:
        return frozenset(self._members("deferred_operation_refs"))

    @cached_property
    def closed_out_operation_refs(self) -> FrozenSet[str]:
        return self.operation_refs - frozenset(self._members("expected_operation_refs")) - self.deferred_refs

    @cached_property
    def active_operation_refs(self) -> FrozenSet[str]:
        """受理时仍在计划里的工序：整批结案退出的不计。调整工序与换设备工序都只统计它们。"""
        return self.operation_refs - self.closed_out_operation_refs

    @cached_property
    def reference_deferred_refs(self) -> FrozenSet[str]:
        """The reference side's deferred operations: a candidate reference's are this run's admitted ones, the
        admission official plan's those its own version deferred (``ScheduleDeferredOperations``)."""
        if self.comparison_mode == "candidates":
            return self.deferred_refs
        return frozenset(self.memberships.refs(self.official_summary["deferred_operation_refs"], "operation"))
