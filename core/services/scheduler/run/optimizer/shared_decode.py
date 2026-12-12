"""One request ledger and real decode boundary for a shared optimizer run."""

from __future__ import annotations

from copy import copy
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from core.algorithm_contracts.ordering import normalize_batch_order_override
from core.algorithm_contracts.resource_occupancy import ResourceOccupancy
from core.algorithm_contracts.resource_pool import ResourcePool
from core.algorithm_contracts.sort_strategies import WeightedParams
from core.algorithm_contracts.types import ScheduleSummary
from core.algorithms.evaluation import compute_metrics
from core.algorithms.evaluation_completion import PreparedEvaluationContext
from core.algorithms.greedy.schedule_params import resolve_schedule_params
from core.algorithms.greedy.scheduler import build_batch_order, prepare_native_schedule_inputs
from core.models.enums import SortStrategy

from .shared_archive import ArchiveObservation, CandidateArchiveRef, decoded_batch_order
from .shared_budget import SharedSearchBudget, SharedSearchSkip

if TYPE_CHECKING:
    from core.algorithms.greedy.dispatch.sgs_priority_keys import ValidatedGraphPriorityKeys
    from core.algorithms.greedy.scheduler import GreedyScheduler

_REDECODE_KINDS = {
    "capture_checkpoints": "capture_checkpoints", "validate_trial": "validation_decode",
    "restore_parent": "restore_parent",
}


@dataclass(frozen=True)
class DecodeRequest:
    """A decode request's identity within its session; the run's start, window end, readiness gate and
    resource pool (with it, whether resources are assigned automatically) are the session's own and not
    repeated here."""

    dispatch_mode: str
    dispatch_rule: str
    batch_order: Tuple[str, ...]
    sort_inputs: Tuple[Any, ...]
    graph_enabled: bool
    score_enabled: bool
    graph_preorder: Tuple[Tuple[int, ...], ...]
    operation_resources: Tuple[Tuple[int, str, str], ...]
    # The request's pair-rank overrides of the run's pool, sorted; empty when it decodes with the run's ranks.
    resource_pair_rank: Tuple[Tuple[Tuple[str, str], int], ...]


@dataclass
class DecodedEvaluation:
    results: Any
    summary: Any
    metrics: Any
    used_strategy: Any
    used_params: Dict[str, Any]
    fallback_counts: Dict[str, int]
    receipt: Dict[str, Any]
    decoded_batch_order: Tuple[str, ...]
    entry_id: int
    archive_observation: ArchiveObservation

    def archive_ref(self) -> CandidateArchiveRef:
        """The identity the candidate built from this decode carries; its observation is reported once."""
        return CandidateArchiveRef(self.entry_id, self.archive_observation)


@dataclass(frozen=True)
class _VerifiedDecode:
    entry_id: int
    fallback_counts: Dict[str, int]


@dataclass
class _RequestRecord:
    request_id: int
    request: DecodeRequest
    verified: Optional[_VerifiedDecode] = None
    original_decode_ms: Optional[float] = None
    source_runtime_ms: Optional[float] = None
    source_initial_decode_runtime_ms: Optional[float] = None
    exploration_requested: bool = False
    new_decision_registered: bool = False


@dataclass
class DecodeAccounting:
    """Shared request-id sequence and real decode/reuse tallies across one run's decode sessions."""

    next_request_id: int = 1
    actual_decoder_calls: int = 0
    new_decisions: int = 0
    reused_decisions: int = 0
    skipped_requests: int = 0
    failed_decoder_calls: int = 0
    request_count: int = 0
    execution_counts: Dict[str, int] = field(default_factory=dict)

    def allocate_request_id(self) -> int:
        rid = self.next_request_id
        self.next_request_id += 1
        self.request_count += 1
        return rid

    def record_execution(self, kind: str) -> None:
        self.execution_counts[kind] = self.execution_counts.get(kind, 0) + 1

    def stats(self) -> Dict[str, Any]:
        return {
            "actual_decoder_calls": self.actual_decoder_calls,
            "new_decisions": self.new_decisions,
            "decision_reuses": self.reused_decisions,
            "skipped_requests": self.skipped_requests,
            "failed_decoder_calls": self.failed_decoder_calls,
            "request_count": self.request_count,
            "execution_counts": dict(self.execution_counts),
        }


def with_pre_excluded_failures(
    summary: ScheduleSummary,
    pre_excluded_failures: Sequence[Dict[str, Any]],
) -> ScheduleSummary:
    """将求解前班段准入隔离的结构化失败明细合入求解摘要，按新增失败工序去重计数，保持 ``total_ops == scheduled_ops + failed_ops``。"""
    if not pre_excluded_failures:
        return summary
    existing_op_ids = {detail["op_id"] for detail in summary.failure_details}
    added_op_ids = {detail["op_id"] for detail in pre_excluded_failures} - existing_op_ids
    extra_count = len(added_op_ids)
    return replace(
        summary,
        success=False,
        total_ops=summary.total_ops + extra_count,
        failed_ops=summary.failed_ops + extra_count,
        failure_details=[*summary.failure_details, *pre_excluded_failures],
    )


class SharedDecodeSession:
    """One optimizer run's scope: its decode inputs, request identity and costs.

    The run's start, scheduling window end and readiness gate are loaded once from the run input; every
    decode request reads them here. ``operations_by_id`` is the run's one index of its operations, shared by
    decode resource variants, graph features and the elite repair scope. The run's resource pool is the native preparation's
    (``native_preparation.resource_pool``); a request's pair-rank overrides derive its decode pool from it.
    Time is the run budget's (``budget.clock``, ``started_at``, ``deadline``). Completed schedules belong to
    the archive.
    """

    def __init__(
        self, *, archive: Any, budget: SharedSearchBudget, scheduler: GreedyScheduler, operations: Any, batches: Any,
        required_hours_by_op_id: Mapping[int, float], seed_results: Any,
        historical_occupancies: Tuple[ResourceOccupancy, ...], downtime_map: Any, resource_pool: ResourcePool,
        graph_ready_context: Optional[Dict[str, Any]], start_dt: datetime, end_date: date,
        readiness_gate_enabled: bool,
        event_sink: Callable[[Dict[str, Any]], int],
        evaluation_context: PreparedEvaluationContext,
        accounting: DecodeAccounting,
        pre_excluded_failures: Sequence[Dict[str, Any]],
    ) -> None:
        self.archive, self.budget, self.scheduler = archive, budget, scheduler
        self.operations = operations
        self.start_dt, self.end_date = start_dt, end_date
        self.readiness_gate_enabled = readiness_gate_enabled
        self.event_sink = event_sink
        self.accounting = accounting
        self.pre_excluded_failures: Tuple[Dict[str, Any], ...] = tuple(pre_excluded_failures)
        self.native_preparation = prepare_native_schedule_inputs(
            downtime_map, scheduler=scheduler, operations=operations, batches=batches,
            required_hours_by_op_id=required_hours_by_op_id, seed_results=seed_results,
            historical_occupancies=historical_occupancies, resource_pool=resource_pool,
            graph_ready_context=graph_ready_context,
        )
        self.evaluation_context = evaluation_context
        self._graph_context = self.native_preparation.graph_ready_context
        # An unassigned machine or operator stays None, as in the input operation; changes name real pairs.
        self._base_operation_resources: Dict[int, Tuple[Optional[str], Optional[str]]] = {
            op.id: (op.machine_id, op.operator_id) for op in operations}
        self.operations_by_id: Dict[int, Any] = {op.id: op for op in operations}
        self._op_variant_cache: Dict[Tuple[int, str, str], Any] = {}
        self._last_resources_ops: Optional[Tuple[Tuple[Tuple[int, str, str], ...], List[Any]]] = None
        self._records: Dict[DecodeRequest, _RequestRecord] = {}
        self._by_id: Dict[int, _RequestRecord] = {}

    @property
    def actual_decoder_calls(self) -> int:
        return self.accounting.actual_decoder_calls

    @property
    def new_decisions(self) -> int:
        return self.accounting.new_decisions

    @property
    def reused_decisions(self) -> int:
        return self.accounting.reused_decisions

    def _request(self, kwargs: Dict[str, Any]) -> Tuple[DecodeRequest, Any, Dict[str, int], Any, Any, Any]:
        pair_rank = kwargs["resource_pair_rank"]
        pool = self.native_preparation.resource_pool.with_pair_rank(pair_rank)
        params = resolve_schedule_params(
            auto_assign_enabled=pool.enabled, strategy=kwargs["strategy"],
            strategy_params=kwargs["strategy_params"], graph_ready_profile=kwargs["graph_ready_profile"],
            start_dt=self.start_dt, end_date=self.end_date, dispatch_mode=kwargs["dispatch_mode"],
            dispatch_rule=kwargs["dispatch_rule"],
        )
        override = normalize_batch_order_override(kwargs["batch_order_override"], self.native_preparation.batches)
        full_override = bool(override) and len(override) == len(self.native_preparation.batches)
        order, batch_ranks = build_batch_order(
            self.native_preparation.batches,
            params,
            batch_order_override=override,
            preparation=self.native_preparation,
        )
        sort_inputs = () if full_override else (params.strategy.value, params.weights)
        graph_enabled = kwargs["graph_enabled"]
        score_enabled, preorder, context = False, (), None
        if graph_enabled:
            score_enabled = kwargs["graph_score_enabled"]
            keys = kwargs["graph_priority_key_by_op_id"]
            if score_enabled:
                preorder = keys.preorder
            context = dict(self._graph_context, score_enabled=score_enabled, graph_priority_key_by_op_id=keys)
        resource_changes = kwargs["operation_resources"]
        resources = (
            tuple(sorted((op_id, machine_id, operator_id) for op_id, (machine_id, operator_id) in resource_changes.items()
                         if (machine_id, operator_id) != self._base_operation_resources[op_id]))
            if resource_changes else ()
        )
        operations = self.operations
        if resources:
            if self._last_resources_ops is not None and self._last_resources_ops[0] == resources:
                operations = self._last_resources_ops[1]
            else:
                replacements = {}
                for op_id, machine_id, operator_id in resources:
                    variant_key = (op_id, machine_id, operator_id)
                    variant_op = self._op_variant_cache.get(variant_key)
                    if variant_op is None:
                        base_op = self.operations_by_id[op_id]
                        variant_op = copy(base_op)
                        variant_op.machine_id, variant_op.operator_id = machine_id, operator_id
                        self.native_preparation.register_operation_variant(variant_op)
                        self._op_variant_cache[variant_key] = variant_op
                    replacements[op_id] = variant_op
                operations = [replacements.get(op.id, op) for op in self.operations]
                self._last_resources_ops = (resources, operations)
        request = DecodeRequest(
            params.dispatch_mode_key, params.dispatch_rule_spec.token, order, sort_inputs,
            graph_enabled, score_enabled, preorder, resources, tuple(sorted(pair_rank.items())),
        )
        return request, params, batch_ranks, operations, pool, context

    def _decode(self, kwargs: Dict[str, Any], params: Any, batch_order: Dict[str, int],
                operations: Any, resource_pool: Any, context: Any) -> Any:
        return self.scheduler.schedule_prepared(
            self.native_preparation, params=params, batch_order=batch_order,
            operations=operations, resource_pool=resource_pool, graph_ready_context=context,
            readiness_gate_enabled=self.readiness_gate_enabled,
            decode_resume=kwargs["decode_resume"],
            decode_checkpoints=kwargs["decode_checkpoints"],
        )

    def _record(self, request: DecodeRequest) -> _RequestRecord:
        record = self._records.get(request)
        if record is None:
            record = _RequestRecord(self.accounting.allocate_request_id(), request)
            self._records[request] = record
            self._by_id[record.request_id] = record
        return record

    def _receipt(self, record: _RequestRecord, kind: str, *, verified: bool, calls: int,
                 elapsed_ms: float, reason: Optional[str] = None) -> Dict[str, Any]:
        return {
            "request_id": record.request_id, "execution_kind": kind, "verified": verified,
            "actual_decoder_calls": calls, "original_decode_ms": record.original_decode_ms,
            "current_elapsed_ms": elapsed_ms, "source_runtime_ms": record.source_runtime_ms,
            "source_initial_decode_runtime_ms": record.source_initial_decode_runtime_ms, "reason": reason,
        }

    def _event(self, record: _RequestRecord, receipt: Dict[str, Any], *, objective_name: str) -> None:
        event_type = receipt["execution_kind"]
        if receipt["actual_decoder_calls"] and receipt["reason"] is not None:
            event_type = "decoder_failed"
        event = dict(receipt, event_type=event_type, search_objective=objective_name,
                     dispatch_mode=record.request.dispatch_mode, dispatch_rule=record.request.dispatch_rule,
                     elapsed_ms=max(int((self.budget.clock() - self.budget.started_at) * 1000), 0))
        receipt["source_event_ref"] = self.event_sink(event)

    def _skip(self, record: _RequestRecord, *, reason: str, objective_name: str, started: float,
              error: Optional[SharedSearchSkip] = None) -> None:
        self.accounting.skipped_requests += 1
        receipt = self._receipt(record, "decode_skipped", verified=False, calls=0,
                                elapsed_ms=max((self.budget.clock() - started) * 1000, 0), reason=reason)
        self._event(record, receipt, objective_name=objective_name)
        if error is None:
            error = SharedSearchSkip(reason, request_id=record.request_id, receipt=receipt)
        else:
            error.request_id, error.receipt = record.request_id, receipt
        raise error

    def evaluate(self, *, objective_name: str,
                 before_decode: Optional[Callable[[], None]], redecode_reason: Optional[str],
                 schedule_kwargs: Dict[str, Any]) -> DecodedEvaluation:
        clock = self.budget.clock
        started = clock()
        request, params, batch_order, operations, pool, context = self._request(schedule_kwargs)
        record = self._record(request)
        if redecode_reason is not None and redecode_reason not in _REDECODE_KINDS:
            raise ValueError("Unknown shared decode reconstruction reason: " + str(redecode_reason))
        resumed = schedule_kwargs["decode_resume"] is not None
        needs_capture = (redecode_reason == "capture_checkpoints"
                         or (not resumed and schedule_kwargs["decode_checkpoints"] is not None))
        verified_decode = record.verified
        if verified_decode is not None and not needs_capture:
            if verified_decode.entry_id in self.archive:
                candidate = self.archive.view(verified_decode.entry_id, objective=objective_name)
                self.accounting.reused_decisions += 1
                receipt = self._receipt(record, "decision_reused", verified=True, calls=0,
                                        elapsed_ms=max((clock() - started) * 1000, 0))
                self._event(record, receipt, objective_name=objective_name)
                return DecodedEvaluation(
                    candidate["results"], candidate["summary"], candidate["metrics"],
                    params.strategy, params.used_params, verified_decode.fallback_counts, receipt,
                    candidate["decoded_batch_order"],
                    verified_decode.entry_id, ArchiveObservation(entry_id=verified_decode.entry_id, reused=True),
                )
            if redecode_reason != "restore_parent":
                self._skip(record, reason="seen_without_payload", objective_name=objective_name, started=started)
        if redecode_reason is not None:
            kind = _REDECODE_KINDS[redecode_reason]
        else:
            kind = "trial_decode" if resumed else ("capture_checkpoints" if verified_decode is not None else "new_decision")
        cost_kind = "sgs_resume" if resumed else ("sgs_full" if request.dispatch_mode == "sgs" else "batch_order_full")
        unpruned_sgs = cost_kind == "sgs_full" and not request.score_enabled
        try:
            self.budget.require_decode(cost_kind, reserve_full=resumed,
                                       first_construction=self.actual_decoder_calls == 0,
                                       unpruned_sgs=unpruned_sgs)
        except SharedSearchSkip as exc:
            self._skip(record, reason=exc.reason, objective_name=objective_name, started=started, error=exc)
        if before_decode is not None:
            before_decode()
        call_started = clock()
        if call_started >= self.budget.deadline:
            try:
                self.budget.reject("time_budget")
            except SharedSearchSkip as exc:
                self._skip(record, reason=exc.reason, objective_name=objective_name, started=started, error=exc)
        self.accounting.actual_decoder_calls += 1
        self.accounting.record_execution(kind)
        try:
            res, summ, fallback_counts = self._decode(schedule_kwargs, params, batch_order, operations, pool, context)
            summ = with_pre_excluded_failures(summ, self.pre_excluded_failures)
            metrics = compute_metrics(res, prepared=self.evaluation_context,
                                      seed_occupancies_by_op_id=self.native_preparation.seed_occupancies_by_op_id,
                                      historical_occupancies=self.native_preparation.historical_occupancies,
                                      failure_details=summ.failure_details)
        except Exception as exc:
            elapsed = max(clock() - call_started, 0)
            self.budget.record_decode(cost_kind, elapsed, unpruned_sgs=unpruned_sgs)
            self.accounting.failed_decoder_calls += 1
            receipt = self._receipt(record, kind, verified=False, calls=1, elapsed_ms=elapsed * 1000,
                                    reason=type(exc).__name__)
            self._event(record, receipt, objective_name=objective_name)
            raise
        elapsed = max(clock() - call_started, 0)
        self.budget.record_decode(cost_kind, elapsed, unpruned_sgs=unpruned_sgs)
        if record.original_decode_ms is None:
            record.original_decode_ms = elapsed * 1000
        if kind in ("new_decision", "trial_decode"):
            record.exploration_requested = True
        receipt = self._receipt(record, kind, verified=not resumed, calls=1, elapsed_ms=elapsed * 1000)
        self._event(record, receipt, objective_name=objective_name)
        observation = self.archive.register_decode(
            {"results": res, "summary": summ, "metrics": metrics, "strategy": params.strategy,
             "params": params.weights, "fallback_counts": fallback_counts, "decode_receipt": receipt},
            verified=not resumed, elapsed_ms=max(int((clock() - self.budget.started_at) * 1000), 0),
        )
        entry_id = observation.entry_id
        receipt["entry_id"] = entry_id
        if not resumed:
            record.verified = _VerifiedDecode(entry_id, fallback_counts)
        if entry_id not in self.archive:
            decoded_order = decoded_batch_order(res)
        else:
            # The archived entry has this decode's content identity, hence its start order.
            decoded_order = self.archive.decoded_order(entry_id)
            if not resumed and observation.reused:
                # Share the archive's results object only when it equals this decode's native output
                # exactly, enumeration order included: IG checks a resumed trial against its full decode
                # by those rows in order (decode_output_contents), so content alone is not enough.
                archived_results = self.archive.results(entry_id)
                if archived_results == res:
                    res = archived_results
        return DecodedEvaluation(res, summ, metrics, params.strategy, params.used_params, fallback_counts, receipt,
                                 decoded_order, entry_id, observation)

    def bind_observation(self, receipt: Dict[str, Any], entry_id: int, verified: bool,
                         candidate: Dict[str, Any]) -> None:
        if not verified or not receipt["verified"]:
            return
        record = self._by_id[receipt["request_id"]]
        new = record.exploration_requested and not record.new_decision_registered
        if new:
            record.new_decision_registered = True
            self.accounting.new_decisions += 1
        if record.source_runtime_ms is None:
            value = candidate.get("runtime_ms")
            record.source_runtime_ms = value if value is not None else record.original_decode_ms
            record.source_initial_decode_runtime_ms = candidate.get("initial_decode_runtime_ms")
        receipt.update(entry_id=entry_id, observation_bound=True, new_decision_registered=new,
                       source_runtime_ms=record.source_runtime_ms,
                       source_initial_decode_runtime_ms=record.source_initial_decode_runtime_ms)

    def record_local_reuse(self, *, execution_kind: str, objective_name: str,
                           request_id: Optional[int], entry_id: Optional[int]) -> Dict[str, Any]:
        receipt = {"request_id": request_id, "entry_id": entry_id, "execution_kind": execution_kind,
                   "actual_decoder_calls": 0,
                   "verified": execution_kind == "reference_reused" and entry_id in self.archive,
                   "current_elapsed_ms": 0.0}
        receipt["source_event_ref"] = self.event_sink(dict(
            receipt, event_type="local_reuse", search_objective=objective_name,
            elapsed_ms=max(int((self.budget.clock() - self.budget.started_at) * 1000), 0)))
        return receipt

    def executed_decision_keys(self) -> Set[Tuple[str, str, Tuple[str, ...]]]:
        return {
            (record.request.dispatch_mode, record.request.dispatch_rule, record.request.batch_order)
            for record in self._records.values()
            if record.original_decode_ms is not None
            and not record.request.graph_enabled
            and not record.request.operation_resources
            and not record.request.resource_pair_rank
        }

    def stats(self) -> Dict[str, Any]:
        return self.accounting.stats()


def decode_and_metrics(
    *, decode_session: SharedDecodeSession, objective_name: str,
    before_decode: Optional[Callable[[], None]] = None, redecode_reason: Optional[str] = None,
    strategy: SortStrategy, strategy_params: Optional[WeightedParams],
    batch_order_override: Sequence[str], dispatch_mode: str, dispatch_rule: str,
    graph_enabled: bool, graph_score_enabled: bool,
    graph_priority_key_by_op_id: Optional[ValidatedGraphPriorityKeys],
    graph_ready_profile: Optional[Dict[str, Any]] = None, operation_resources: Any = None,
    resource_pair_rank: Mapping[Tuple[str, str], int], decode_resume: Any = None, decode_checkpoints: Any = None,
) -> DecodedEvaluation:
    """One decode request of the session's run (its start, window end and readiness gate are the session's).

    A scored graph request brings keys its producer built with ``graph_priority_key_map``; an unscored
    request brings none.
    ``graph_ready_profile`` is the graph-ready weight profile a graph stage decodes under; it only enters
    the decode's ``used_params`` record (and so its checkpoint signature). ``resource_pair_rank`` holds the
    request's pair-rank overrides of the run's pool, empty for the run's own ranks."""
    return decode_session.evaluate(
        objective_name=objective_name, before_decode=before_decode,
        redecode_reason=redecode_reason, schedule_kwargs={
            "strategy": strategy, "strategy_params": strategy_params, "graph_ready_profile": graph_ready_profile,
            "batch_order_override": batch_order_override, "dispatch_mode": dispatch_mode,
            "dispatch_rule": dispatch_rule,
            "graph_enabled": graph_enabled, "graph_score_enabled": graph_score_enabled,
            "graph_priority_key_by_op_id": graph_priority_key_by_op_id, "operation_resources": operation_resources,
            "resource_pair_rank": resource_pair_rank, "decode_resume": decode_resume,
            "decode_checkpoints": decode_checkpoints,
        },
    )


__all__ = ["DecodeAccounting", "DecodeRequest", "DecodedEvaluation", "SharedDecodeSession", "decode_and_metrics"]
