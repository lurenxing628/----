"""One request's archived run, candidate arrangements and fixed comparison scope."""

from dataclasses import dataclass
from datetime import datetime
from functools import cached_property
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Tuple, overload

from core.models.content import read_stored_json
from core.models.enums import RUN_RESOURCE_VIEW_VALUES, RUN_UNFINISHED_STATE_VALUES
from core.models.workbench_plan_scope import request_window
from core.models.workbench_run_candidate import local_time as archived_local_time
from core.models.workbench_run_candidate import reference, reject
from core.models.workbench_run_receipt import PersistedReceipt
from core.services.scheduler.run.optimizer.shared_process import UNIFIED_PROCESS_VERSION
from core.services.workbench.facts.candidate_delivery import project_delivery_detail
from core.services.workbench.facts.candidate_read_source import CandidateReadSource, SavedRun, load_saved_run
from core.services.workbench.facts.candidate_tasks import validate_candidate_tasks
from core.services.workbench.facts.candidate_values import corrupt
from core.services.workbench.facts.completion_scope import project_completion_summary
from core.services.workbench.facts.decision_baseline import read_decision_baseline
from core.services.workbench.facts.decision_delivery import project_unbased_decision_delivery
from core.services.workbench.facts.decision_metrics import METRIC_VERSION
from core.services.workbench.facts.decision_preparation import project_decision_preparation
from core.services.workbench.facts.decision_read_models import (
    Memberships,
    analysis_arrangements,
    by_operation,
    decode_model,
    expand_resource_tasks,
    resource_catalog,
)
from core.services.workbench.facts.decision_selection import selection_basis
from core.services.workbench.facts.delivery_projection import DELIVERY_SOURCES
from core.services.workbench.facts.operation_effort_evidence import saved_operation_efforts
from core.shared.local_datetime import LocalWindow
from data.repositories.workbench_run_repo import WorkbenchRunRepository


@dataclass(frozen=True)
class AdmittedDecisionQuery:
    comparison_mode: str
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
    comparison_mode="candidates",
    reference_candidate_ref=None,
    selected_candidate_ref=None,
    window=None,
    resource_view="selected_batches",
)


def admit_decision_query(
    *,
    comparison_mode: str = "candidates",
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
    if comparison_mode not in ("candidates", "admission_official"):
        reject("invalid_input", "请选择同次候选方案或排产时的正式计划作为比较模式。", 422)
    if comparison_mode == "admission_official" and reference_candidate_ref is not None:
        reject("invalid_input", "比较排产时的正式计划时，请清除候选方案基准。", 422)
    if resource_view not in RUN_RESOURCE_VIEW_VALUES:
        reject("invalid_input", "请选择本次所选批次或方案全部安排。", 422)
    window = request_window(
        range_start,
        range_end,
        status=422,
        missing_message="比较时间范围要同时填写开始和结束时间。",
        order_message="比较时间范围结束时间须晚于开始时间。",
        format_message="比较时间范围需要有效的本地时间。",
        nonexistent_message="比较时间范围需要有效的本地时间。",
    )
    return AdmittedDecisionQuery(
        comparison_mode=comparison_mode,
        reference_candidate_ref=reference_candidate_ref,
        selected_candidate_ref=selected_candidate_ref,
        window=window,
        resource_view=resource_view,
    )


class DecisionSource:
    def __init__(
        self,
        store,
        run_ref,
        *,
        admitted_query: AdmittedDecisionQuery = DEFAULT_ADMITTED_DECISION_QUERY,
        run: Optional[SavedRun] = None,
        candidate_sources: Tuple[CandidateReadSource, ...] = (),
    ):
        """``admitted_query``, ``run`` and ``candidate_sources`` are what the caller already admitted/read in this request."""
        self.store, self.repo = store, WorkbenchRunRepository(store.conn)
        self._saved_run = run
        self.run = run.run if run is not None else store.run(run_ref)
        # A queued or running run's read model is still as admitted: it has no header yet.
        self.finished = self.run["state"] not in RUN_UNFINISHED_STATE_VALUES
        fields = ("header", "context", "memberships") if self.finished else ("context", "memberships")
        model = decode_model(self.repo.decision_read_model(run_ref, fields), fields)
        self.context, self.memberships = model["context"], Memberships(model["memberships"])
        self.header = model["header"] if self.finished else None
        self.rows = self.header["candidates"] if self.header is not None else []
        if self.header is not None and self.header["state"] != self.run["state"]:
            corrupt()
        self._candidate_models = self._load_candidate_models(run_ref)
        self.basis = selection_basis(None if self.header is None else self.header["selection"], self.rows)
        self.comparison_mode, self.resource_view = admitted_query.comparison_mode, admitted_query.resource_view
        self.reference_ref = (
            (
                admitted_query.reference_candidate_ref
                if admitted_query.reference_candidate_ref is not None
                else self.basis["selected_candidate_ref"]
            )
            if admitted_query.comparison_mode == "candidates"
            else None
        )
        self.selected_ref = (
            admitted_query.selected_candidate_ref
            if admitted_query.selected_candidate_ref is not None
            else self.basis["selected_candidate_ref"]
        )
        self._reference_row = self._candidate_reference(self.reference_ref)
        self.selected = self._candidate_reference(self.selected_ref)
        self._candidate_sources: Dict[str, CandidateReadSource] = {
            source.candidate["candidate_ref"]: source for source in candidate_sources}
        self._candidate_records = {ref: source.candidate for ref, source in self._candidate_sources.items()}
        self._task_intervals = {ref: source.task_intervals for ref, source in self._candidate_sources.items()}
        self._analysis, self._operation_arrangements = {}, {}
        self._actual_occupancy_cache: Dict[str, Any] = {}
        self._batch_details: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._occupancy: Dict[str, Any] = {}
        self._resource_occupancy: Dict[Tuple[str, Optional[Tuple[str, ...]]], Any] = {}
        self.batch_refs: List[str] = sorted(self.input["batch_refs"])
        self.admitted_operation_refs: List[str] = sorted(self._members("admission_operation_refs"))
        self.scope = self._scope(admitted_query)
        self.scope["resource_refs"] = {kind: self.resource_cohort[kind + "_refs"] for kind in ("machine", "operator")}

    def _load_candidate_models(self, run_ref: str) -> Dict[str, Any]:
        models = {}
        for row in self.repo.candidate_read_models(run_ref) if self.rows else ():
            model = decode_model(row, ("summary",))
            summary = model["summary"]
            if row["run_ref"] != run_ref or summary.get("run_ref") != run_ref or summary.get("candidate_ref") != row["candidate_ref"]:
                corrupt()
            models[row["candidate_ref"]] = model
        if set(models) != {row["candidate_ref"] for row in self.rows}:
            corrupt()
        for row in self.rows:
            summary = models[row["candidate_ref"]]["summary"]
            if summary.get("task_count") != row["task_count"]:
                corrupt()
        return models

    @property
    def saved_run(self) -> SavedRun:
        """This run's saved archive: the one the caller handed over, or loaded on first use and bound to the
        candidates of the saved decision header."""
        if self._saved_run is None:
            self._saved_run = load_saved_run(self.store, self.run, self.rows)
        return self._saved_run

    @property
    def receipt(self) -> PersistedReceipt:
        # Only the views of a run with candidates read its receipt.
        return self.saved_run.persisted

    @property
    def capture(self): return self.saved_run.capture

    @property
    def facts(self): return self.saved_run.facts

    @property
    def disposition(self) -> Dict[str, Dict[str, Any]]: return self.saved_run.disposition

    @property
    def input(self): return self.context["input"]

    def _members(self, field): return self.memberships.refs(self.context[field], "operation")

    def saved_candidate(self, candidate_ref, *, include_evaluations: bool = True, metric_keys=None):
        internal = {"catalog", "scheduled_operation_refs", "resource_views", "run_ref",
                    "default_resource_cohorts", "default_changeovers", *(() if include_evaluations else ("evaluations",))}
        raw = {key: item for key, item in self._candidate_models[candidate_ref]["summary"].items() if key not in internal}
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
    def is_default_window(self) -> bool:
        return self.scope["range_start"] == self.context["range_start"] and self.scope["range_end"] == self.context["range_end"]

    def side_key(self, key: str) -> str:
        comp = self.computation_key(key)
        if comp == "reference":
            return "official" if self.comparison_mode == "admission_official" else "missing_reference"
        return comp

    def precomputed_resource_cohort(self, key: str) -> Optional[Dict[str, Any]]:
        comp = self.computation_key(key)
        if not self.is_default_window or comp == "reference" and self.comparison_mode == "candidates":
            return None
        container = self.official if comp == "reference" else self._candidate_models[comp]["summary"]
        cohorts = container.get("default_resource_cohorts")
        return None if cohorts is None else self.memberships.expand(cohorts[f"{self.comparison_mode}:{self.resource_view}"])

    def precomputed_resource_details(self, key: str) -> Optional[Dict[str, Any]]:
        side = self.side_key(key)
        if not self.is_default_window or not self.rows or side == "missing_reference":
            return None
        raw = self.repo.side_resource_detail(self.run["run_ref"], side, self.resource_view)
        if raw is None:
            corrupt()
        return {
            "window_rows": read_stored_json(raw[0], dict),
            "day_filter_summaries": read_stored_json(raw[1], dict),
            "drill_bounds": read_stored_json(raw[2], dict),
        }

    def precomputed_resource_day_periods(
        self, key: str, resource_refs: Sequence[str], group_keys: Sequence[str]
    ) -> Dict[Tuple[str, str], Dict[str, Any]]:
        rows = self.repo.side_resource_day_periods(
            self.run["run_ref"], self.side_key(key), self.resource_view, resource_refs, group_keys
        )
        return {
            (resource_ref, group_key): read_stored_json(period_json, dict)
            for resource_ref, group_key, period_json in rows
        }

    def _raw_precomputed_changeovers(self, key: str) -> Optional[Dict[str, Any]]:
        comp = self.computation_key(key)
        if not self.is_default_window or comp == "reference" and self.comparison_mode == "candidates":
            return None
        container = self.official if comp == "reference" else self._candidate_models[comp]["summary"]
        return container["default_changeovers"]

    def precomputed_changeovers(self, key: str) -> Optional[Dict[str, Any]]:
        raw = self._raw_precomputed_changeovers(key)
        if raw is None:
            return None
        return self.memberships.expand({field: value for field, value in raw.items() if field != "events"})

    def precomputed_changeover_events(self, key: str) -> Optional[List[Dict[str, Any]]]:
        raw = self._raw_precomputed_changeovers(key)
        return None if raw is None else raw["events"]

    def _saved_projection(self, key, field):
        """Load and validate a request's cached raw field before membership expansion."""
        key = self.computation_key(key)
        if key == "reference":
            projection = self.missing_reference if self.comparison_mode == "candidates" else self.official
            return projection[field]
        model = self._candidate_models[key]
        if field not in model:
            saved = self.repo.candidate_read_model(key, (field,))
            if saved is None or saved["run_ref"] != self.run["run_ref"]:
                corrupt()
            model.update(decode_model(saved, (field,)))
        return model[field]

    def saved_projection(self, key, field):
        return self.memberships.expand(self._saved_projection(key, field))

    def candidate_record(self, candidate_ref: str):
        if candidate_ref not in self._candidate_records:
            candidate = self.store.candidate(candidate_ref)
            saved = self._candidate_reference(candidate_ref)
            if candidate["run_ref"] != self.run["run_ref"] or any(candidate[name] != saved[name] for name in ("task_count", "sequence")):
                corrupt()
            self._candidate_records[candidate_ref] = candidate
        return self._candidate_records[candidate_ref]

    def analysis_tasks(self, key):
        """This side's arranged rows from one decode of its compact arrangements (``analysis_arrangements``), which
        also keeps their intervals and actual occupancies for ``occupancy``."""
        key = self.computation_key(key)
        if key not in self._analysis:
            if key != "reference":
                rows, intervals, actual = analysis_arrangements(
                    self._saved_projection(key, "arrangements"),
                    known_intervals=self._task_intervals.get(key),
                )
            elif self.comparison_mode == "admission_official":
                rows, intervals, actual = self.official_arrangements
            else:
                rows, intervals, actual = [], {}, {}
            self._analysis[key] = rows
            # A candidate's intervals already taken from its validated store rows stay the ones in use.
            self._task_intervals.setdefault(key, intervals)
            self._actual_occupancy_cache[key] = actual
        return self._analysis[key]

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
        if len(positions) != len(operations) or any(type(pos) is not int or not 0 <= pos < len(batches) for pos in positions):
            corrupt()
        return {ref: batches[pos] for ref, pos in zip(operations, positions)}

    def operation_batch_ref(self, operation_ref):
        """``operation_ref`` 是本次运行成员目录里的工序；每道成员工序在受理时都存了所属批次的下标。"""
        return self._operation_batch_refs[operation_ref]

    def scheduled_refs(self, key):
        key = self.computation_key(key)
        value = self.official["operation_refs"] if key == "reference" else self._candidate_models[key]["summary"]["scheduled_operation_refs"]
        refs = set(self.memberships.refs(value, "operation"))
        return refs & self.operation_refs if key == "reference" else refs

    @cached_property
    def calendar_archive(self):
        return decode_model(self.repo.decision_read_model(self.run["run_ref"], ("calendar",)), ("calendar",))["calendar"]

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
        views = [self.official["resource_views"][view]] if self.comparison_mode == "admission_official" else []
        views += [self._candidate_models[candidate["candidate_ref"]]["summary"]["resource_views"][view]
                  for candidate in self.rows]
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
        process = decode_model(self.repo.decision_read_model(self.run["run_ref"], ("process",)), ("process",))["process"]
        options = self.context["run_options"]
        if (process["version"] != UNIFIED_PROCESS_VERSION or process["primary_objective"] != options["primary_objective"]
                or process["target_objectives"] != options["target_objectives"]):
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

    def _scope(self, admitted_query: AdmittedDecisionQuery):
        window = admitted_query.window
        if window is not None:
            # 准入只收规范的本地时刻文本，公开范围就是这两个时刻的文本。
            start, end = window.start, window.end
            range_start, range_end = start.isoformat(), end.isoformat()
        else:
            range_start, range_end = self.context["range_start"], self.context["range_end"]
            try:
                start = archived_local_time(range_start)
                end = archived_local_time(range_end)
            except ValueError:
                corrupt()
            if start >= end:
                corrupt()
        self.window_bounds: Tuple[datetime, datetime] = (start, end)
        baseline = self.baseline
        identity = {"kind": "candidate", "candidate_ref": self.reference_ref} if self.comparison_mode == "candidates" else {
            "kind": "admission_official", "baseline_ref": baseline["baseline_ref"]}
        return {"run_ref": self.run["run_ref"], "comparison_mode": self.comparison_mode, "selected_candidate_ref": self.selected_ref,
                "reference": identity, "reference_state": baseline["state"], "range_start": range_start, "range_end": range_end,
                "batch_count": len(self.batch_refs), "operation_count": len(self.admitted_operation_refs),
                "resource_view": self.resource_view, "metric_scope": "full_admission",
                "time_basis": "factory_local", "delta_basis": "candidate_minus_reference",
                "run_options": self.context["run_options"]}

    def tasks(self, candidate_ref):
        return self.candidate_source(candidate_ref).tasks

    def candidate_source(self, candidate_ref) -> CandidateReadSource:
        if candidate_ref not in self._candidate_sources:
            candidate = self.candidate_record(candidate_ref)
            validated = validate_candidate_tasks(self.store, candidate, self.facts)
            self._task_intervals[candidate_ref] = validated.task_intervals
            self._candidate_sources[candidate_ref] = CandidateReadSource.of(self.saved_run, candidate, validated)
        return self._candidate_sources[candidate_ref]

    def batch_detail(self, side_key: str, batch_ref: str, raw: str) -> Dict[str, Any]:
        """The saved batch detail ``raw`` that ``side_key`` holds for ``batch_ref`` (``WorkbenchRunSideBatches.detail_json``),
        decoded once per request: a side's whole delivery, its single-batch read and the paged comparison rows share it."""
        key = side_key, batch_ref
        if key not in self._batch_details:
            self._batch_details[key] = read_stored_json(raw, dict)
        return self._batch_details[key]

    @staticmethod
    def _checked_delivery(rows):
        if any(type(row) is not dict or row.get("delivery_source") not in DELIVERY_SOURCES for row in rows):
            corrupt()
        return rows

    def delivery(self, key):
        """Each admitted batch's saved delivery on this side, in permanent batch-ref order: a candidate's is the one its
        batch pagination rows hold (``batch_detail``), the reference's its own projection's, whose delivery rows hold
        no membership field."""
        comp = self.computation_key(key)
        return self._checked_delivery(
            self._saved_projection(comp, "delivery") if comp == "reference" else
            [self.batch_detail(comp, batch_ref, raw)["delivery"]
             for batch_ref, raw in self.repo.side_batch_details(self.run["run_ref"], comp)])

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
        deliveries = self._checked_delivery(
            [self.batch_detail(candidate_ref, batch_ref, raw)["delivery"] for batch_ref, raw in rows]
        )
        return deliveries, total

    def delivery_detail(self, candidate_ref):
        """The candidate's saved delivery of every admitted batch paired with its tied last operations."""
        return project_delivery_detail(self.tasks(candidate_ref), self.delivery(candidate_ref))

    def batch_delivery_detail(self, candidate_ref, batch_ref):
        """``delivery_detail`` of one admitted batch: only its saved row (``(run_ref, side_key, batch_ref)``) is read and
        only its tasks' tied last operations are paired."""
        raw = self.repo.side_batch_detail(self.run["run_ref"], candidate_ref, batch_ref)
        delivery = self._checked_delivery([self.batch_detail(candidate_ref, batch_ref, raw)["delivery"]])
        source = self.candidate_source(candidate_ref)
        batch_id = source.facts.batch_id(batch_ref)
        raw_tasks = [
            task for task in source.raw_tasks
            if source.prepared_tasks[task["row_ref"]]["batch_id"] == batch_id
        ]
        return project_delivery_detail(source.project_tasks(raw_tasks), delivery)

    def computation_key(self, key):
        return self.reference_ref if key == "reference" and self.comparison_mode == "candidates" and self.reference_ref is not None else key

    def task_intervals(self, key):
        key = self.computation_key(key)
        if key not in self._task_intervals:
            self.analysis_tasks(key)
        return self._task_intervals[key]

    @cached_property
    def official_details(self):
        """The admission baseline rebuilt from the saved capture."""
        return read_decision_baseline(self.capture, self.facts, self.disposition)

    @cached_property
    def official(self) -> Dict[str, Any]:
        """The admitted official projection, with the default resource cohorts a run that saved results added."""
        return decode_model(self.repo.decision_read_model(self.run["run_ref"], ("official",)), ("official",))["official"]

    @cached_property
    def missing_reference(self) -> Dict[str, Any]:
        """The candidate comparison's reference while no candidate is chosen to compare against: nothing is arranged,
        so its preparation, delivery and completion are those of the admitted work with every arrangement unknown."""
        refs, deferred = self.admitted_operation_refs, self.deferred_refs
        preparation = project_decision_preparation(self.facts, refs, {}, {}, run_ref=self.run["run_ref"], available=False,
                                                   deferred_refs=deferred)
        delivery = project_unbased_decision_delivery(self.facts, self.batch_refs)
        return {"preparation": preparation["summary"], "delivery": delivery,
                "completion": project_completion_summary(delivery, [], available=False)}

    @cached_property
    def official_arrangements(self):
        raw = decode_model(
            self.repo.decision_read_model(self.run["run_ref"], ("official_arrangements",)),
            ("official_arrangements",),
        )["official_arrangements"]
        return analysis_arrangements(raw)

    @property
    def official_tasks(self): return self.official_arrangements[0]

    @cached_property
    def official_members(self): return self.memberships.expand(self.context["official_members"])

    @cached_property
    def baseline(self):
        if self.comparison_mode == "admission_official":
            return {**self.official["identity"], "candidate_ref": None}
        row = self._reference_row
        return {"kind": "candidate", "candidate_ref": self.reference_ref, "baseline_ref": None, "version": None,
                "source_candidate_ref": None, "label": row["label"] if row else None,
                "state": "available" if row else "selection_required"}

    @cached_property
    def before_tasks(self):
        return [row for row in self.official_details["tasks"] if row["operation_ref"] in self.operation_refs]

    def occupancy(self, key):
        """This side's whole arrangement as resource occupancy rows, their intervals and the rows carrying actual
        occupancy (``expand_resource_tasks``)."""
        comp = self.computation_key(key)
        if comp not in self._occupancy:
            rows = self.analysis_tasks(comp)
            self._occupancy[comp] = expand_resource_tasks(rows, self.task_intervals(comp), self._actual_occupancy_cache[comp])
        return self._occupancy[comp]

    def resource_occupancy(self, key, *, batch_refs=None):
        """``occupancy`` narrowed to the batches asked for, else to the resource view."""
        comp = self.computation_key(key)
        scope_key = None if batch_refs is None else tuple(sorted(set(batch_refs)))
        cache_key = (comp, scope_key)
        if cache_key not in self._resource_occupancy:
            rows, intervals, actual = self.occupancy(comp)
            if scope_key is not None:
                allowed = set(scope_key)
                rows = [row for row in rows if row["batch_ref"] in allowed]
            elif self.resource_view != "full_candidate":
                rows = [row for row in rows if row["operation_ref"] in self.operation_refs]
            self._resource_occupancy[cache_key] = rows, intervals, actual
        return self._resource_occupancy[cache_key]

    def resource_tasks(self, candidate_ref):
        return self.resource_occupancy(candidate_ref)[0]

    def resource_task_intervals(self, key):
        return self.resource_occupancy(key)[1]

    def resource_actual_refs(self, key):
        return self.resource_occupancy(key)[2]

    @cached_property
    def operation_refs(self) -> FrozenSet[str]: return frozenset(self.admitted_operation_refs)

    @cached_property
    def resource_before_tasks(self): return self.resource_tasks("reference")

    @cached_property
    def resource_catalog(self) -> List[Dict[str, Any]]:
        """The comparison's common resource catalog (``resource_catalog``) in this resource view: every candidate's and,
        comparing the admission plan, the official side's resources, the same catalog admission precomputed its
        default cohorts from. A candidate reference is one of the candidates."""
        views = [self._candidate_models[row["candidate_ref"]]["summary"]["resource_views"] for row in self.rows]
        if self.comparison_mode == "admission_official":
            views.append(self.official["resource_views"])
        return resource_catalog([view[self.resource_view]["resources"] for view in views], self.context["resources"])

    @cached_property
    def resource_cohort(self):
        resources = [{field: row[field] for field in ("kind", "ref", "label")} for row in self.resource_catalog]
        return {"source": "all_run_candidates_and_reference", "resource_view": self.resource_view, "resources": resources,
                **{kind + "_refs": [row["ref"] for row in resources if row["kind"] == kind] for kind in ("machine", "operator")}}

    @cached_property
    def resources(self):
        from .decision_resource_engine import DecisionResources
        return DecisionResources(self)

    @cached_property
    def operation_efforts(self): return saved_operation_efforts(self.receipt.operation_effort, identities=self.facts.operations)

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
    def deferred_refs(self) -> FrozenSet[str]: return frozenset(self._members("deferred_operation_refs"))

    @cached_property
    def closed_out_operation_refs(self) -> FrozenSet[str]:
        return self.operation_refs - frozenset(self._members("expected_operation_refs")) - self.deferred_refs

    @cached_property
    def active_operation_refs(self) -> FrozenSet[str]:
        """受理时仍在计划里的工序：整批结案退出的不计。调整工序与换设备工序都只统计它们。"""
        return self.operation_refs - self.closed_out_operation_refs

    @cached_property
    def reference_deferred_ids(self):
        refs = self.deferred_refs if self.comparison_mode == "candidates" else self.reference_deferred_refs
        return {self.facts.operations[ref] for ref in refs}

    @cached_property
    def reference_deferred_refs(self):
        return self.deferred_refs if self.comparison_mode == "candidates" else set(self.memberships.refs(self.official["deferred_operation_refs"], "operation"))

    def state(self):
        return {"run": self.run, "capture_ref": self.run["run_ref"], "metric_version": METRIC_VERSION,
                "recommendation_version": "decision-recommendation-v1",
                "official_sources": self.official["source_states"] if self.comparison_mode == "admission_official" else [],
                "candidates": [{"candidate_ref": row["candidate_ref"], "task_count": row["task_count"]} for row in self.rows]}
