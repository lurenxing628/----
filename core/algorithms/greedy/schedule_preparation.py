"""Fixed native inputs owned by one scheduling operation or search session."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Tuple, Union

from core.algorithm_contracts.date_parsers import require_optional_date, require_optional_datetime
from core.algorithm_contracts.fixed_topology import (
    BatchTopologyBounds,
    ReachableFixedWindows,
    operation_fixed_window,
    tighten_fixed_window,
)
from core.algorithm_contracts.resource_occupancy import PreparedSeedApplication, ResourceOccupancy
from core.algorithm_contracts.resource_pool import ResourcePool
from core.algorithm_contracts.sort_strategies import BatchForSort, StrategyFactory, WeightedParams
from core.algorithm_contracts.types import OpForScheduleAlgo, ScheduleResult
from core.algorithm_contracts.value_domains import MERGED
from core.algorithm_runtime.calendar_timing_memo import TimingCalendar
from core.algorithm_runtime.checkpoint_calendar import (
    checkpoint_calendar_signature,
    unsupported_calendar,
)
from core.algorithm_runtime.checkpoint_inputs import input_record, input_value
from core.algorithm_runtime.piece_input import external_group_key, operation_batch
from core.algorithm_runtime.resource_demand import ResourceClaim
from core.errors import ValidationError
from core.models.batch import Batch
from core.models.enums import SortStrategy

from .auto_assign import fixed_resource_inputs, prepare_resource_candidates
from .dispatch.sgs_checkpoint import seed_signature

if TYPE_CHECKING:
    from .dispatch.sgs_graph import PreparedGraphReadyTopology


@dataclass
class NativeSchedulePreparation:
    normalized_machine_downtimes: Dict[str, List[Tuple[datetime, datetime]]]
    calendar: TimingCalendar
    registered_operations: Dict[int, OpForScheduleAlgo]
    batches: Dict[str, Batch]
    seed_results: List[ScheduleResult]
    seed_applications: Tuple[PreparedSeedApplication, ...]
    seed_occupancies_by_op_id: Mapping[int, Tuple[ResourceOccupancy, ...]]
    # Historical actual production (completed outside the run + paused operation history segments),
    # occupied before every decode without advancing batch progress or producing result rows.
    historical_occupancies: Tuple[ResourceOccupancy, ...]
    seed_external_group_cache: Dict[Any, Any]
    resource_pool: ResourcePool
    graph_ready_context: Any
    warnings: Tuple[str, ...]
    fallback_counts: Dict[str, int]
    # Compiled once from graph_ready_context; None exactly when the run has no graph input.
    topology: Optional[PreparedGraphReadyTopology]
    # Seed fixed windows: along the graph's precedence when the run has a graph and seeds (``seed_graph_windows``),
    # otherwise by in-batch sequence (``seed_topology_bounds``, empty without seeds).
    seed_graph_windows: Optional[ReachableFixedWindows]
    seed_topology_bounds: Mapping[str, BatchTopologyBounds]
    resource_candidates: Dict[Any, Any] = field(default_factory=dict)
    resource_claims: Dict[int, Any] = field(default_factory=dict)
    piece_batches: Dict[int, Any] = field(default_factory=dict)
    total_hours_by_op_id: Dict[int, float] = field(default_factory=dict)
    average_internal_proc_hours: Optional[float] = None
    _windowed_operations: Dict[int, Tuple[OpForScheduleAlgo, OpForScheduleAlgo]] = field(
        default_factory=dict, init=False, repr=False
    )
    _batch_sort_inputs: Dict[SortStrategy, Tuple[BatchForSort, ...]] = field(
        default_factory=dict, init=False, repr=False
    )
    _batch_orders: Dict[Tuple[Any, ...], Tuple[str, ...]] = field(
        default_factory=dict, init=False, repr=False
    )
    _parsed_due_dates: Dict[str, Optional[date]] = field(
        default_factory=dict, init=False, repr=False
    )
    _all_due_dates_parsed: bool = field(default=False, init=False, repr=False)
    _batch_due_dates_valid: Optional[bool] = field(default=None, init=False, repr=False)
    _parsed_created_at: Optional[Dict[str, Optional[datetime]]] = field(
        default=None, init=False, repr=False
    )
    _parsed_ready_starts: Optional[Dict[str, Optional[datetime]]] = field(
        default=None, init=False, repr=False
    )
    _calendar_signature: Any = field(init=False, repr=False, default=None)
    _checkpoint_parts: Any = field(init=False, repr=False, default=None)

    def graph_topology(self) -> PreparedGraphReadyTopology:
        """The compiled graph facts every graph-mode consumer shares, including its schedulable id set."""
        if self.topology is None:
            raise ValueError("本次排产没有图输入，不能按图模式解码或搜索。")
        return self.topology

    def parsed_due_dates(self) -> Dict[str, Optional[date]]:
        if not self._all_due_dates_parsed:
            for batch_id, batch in self.batches.items():
                if batch_id not in self._parsed_due_dates:
                    self._parsed_due_dates[batch_id] = require_optional_date(batch.due_date, field="due_date")
            self._all_due_dates_parsed = True
            self._batch_due_dates_valid = True
        return self._parsed_due_dates

    def due_date_for_batch(self, batch_id: str) -> Optional[date]:
        if batch_id not in self._parsed_due_dates:
            self._parsed_due_dates[batch_id] = require_optional_date(self.batches[batch_id].due_date, field="due_date")
        return self._parsed_due_dates[batch_id]

    def all_batch_due_dates_valid(self) -> bool:
        if self._batch_due_dates_valid is None:
            try:
                self.parsed_due_dates()
            except ValidationError:
                self._batch_due_dates_valid = False
            else:
                self._batch_due_dates_valid = True
        return self._batch_due_dates_valid

    def parsed_created_at(self) -> Dict[str, Optional[datetime]]:
        if self._parsed_created_at is None:
            self._parsed_created_at = {
                batch_id: require_optional_datetime(batch.created_at, field="created_at")
                for batch_id, batch in self.batches.items()
            }
        return self._parsed_created_at

    def parsed_ready_starts(self) -> Dict[str, Optional[datetime]]:
        if self._parsed_ready_starts is None:
            ready_starts: Dict[str, Optional[datetime]] = {}
            for batch_id, batch in self.batches.items():
                ready_date = require_optional_date(batch.ready_date, field="ready_date")
                ready_starts[batch_id] = (
                    datetime(ready_date.year, ready_date.month, ready_date.day, 0, 0, 0)
                    if ready_date is not None
                    else None
                )
            self._parsed_ready_starts = ready_starts
        return self._parsed_ready_starts

    def batch_sort_inputs(self, *, strategy: SortStrategy) -> Tuple[BatchForSort, ...]:
        cached = self._batch_sort_inputs.get(strategy)
        if cached is None:
            due_dates = self.parsed_due_dates()
            created_at = self.parsed_created_at() if strategy == SortStrategy.FIFO else None
            cached = tuple(
                BatchForSort(
                    batch_id=batch_id,
                    priority=batch.priority,
                    due_date=due_dates[batch_id],
                    created_at=created_at[batch_id] if created_at is not None else None,
                )
                for batch_id, batch in self.batches.items()
            )
            self._batch_sort_inputs[strategy] = cached
        return cached

    def batch_order(
        self,
        *,
        start_dt: Union[datetime, date],
        strategy: SortStrategy,
        weights: Optional[WeightedParams],
    ) -> Tuple[str, ...]:
        base_date = start_dt.date() if isinstance(start_dt, datetime) else start_dt
        key = (strategy, base_date, weights)
        cached = self._batch_orders.get(key)
        if cached is None:
            sortable = self.batch_sort_inputs(strategy=strategy)
            sorter = StrategyFactory.create(strategy, weights)
            cached = tuple(item.batch_id for item in sorter.sort(sortable, base_date=base_date))
            self._batch_orders[key] = cached
        return cached

    def operation_batch(self, op: OpForScheduleAlgo, batch: Batch) -> Batch:
        if op.piece_id is None:
            return batch
        token = id(batch)
        if token not in self.piece_batches:
            self.piece_batches[token] = operation_batch(op, batch)
        return self.piece_batches[token]

    def resource_candidates_for(self, op: OpForScheduleAlgo) -> Any:
        fixed = fixed_resource_inputs(op)
        scoped_op_id = op.id if op.id in self.resource_pool.excluded_operators_by_op_id else None
        key: Any = fixed if scoped_op_id is None else (*fixed, scoped_op_id)
        if key not in self.resource_candidates:
            self.resource_candidates[key] = prepare_resource_candidates(fixed, self.resource_pool, op_id=scoped_op_id)
        return self.resource_candidates[key]

    def qualified_resource_pairs(self, op: OpForScheduleAlgo) -> Any:
        return self.resource_candidates_for(op).pairs

    def sorted_qualified_resource_pairs(self, op: OpForScheduleAlgo) -> Tuple[Tuple[str, str], ...]:
        return self.resource_candidates_for(op).sorted_pairs

    def eligible_auto_assign_resources(self, op: OpForScheduleAlgo) -> Any:
        return self.resource_candidates_for(op).eligible_resources

    def resource_claim_for(self, op: OpForScheduleAlgo) -> Any:
        token = id(op)
        if token in self.resource_claims:
            return self.resource_claims[token]
        claim = None
        op_id, batch_id, piece = op.id, op.batch_id, op.piece_id
        # A zero-hour operation is a point event and claims no resource time.
        if op.source == "internal" and self.total_hours_by_op_id[op_id] != 0.0:
            pairs = frozenset(self.qualified_resource_pairs(op))
            claim = ResourceClaim(token, op_id, batch_id, (batch_id, piece), pairs,
                                  Counter(mid for mid, _ in pairs), Counter(oid for _, oid in pairs))
        self.resource_claims[token] = claim
        return claim

    def operation_with_fixed_window(self, op: OpForScheduleAlgo) -> OpForScheduleAlgo:
        """为本趟解码绑定最终生效的固定拓扑时窗（与工序已带时窗取更紧交集）；时窗不变或无种子时零拷贝返回原对象。"""
        if self.seed_graph_windows is None and not self.seed_topology_bounds:
            return op
        token = id(op)
        cached = self._windowed_operations.get(token)
        if cached is not None:
            return cached[1]
        group = external_group_key(op) if op.ext_merge_mode == MERGED else None
        if self.seed_graph_windows is not None:
            release_at, finish_by = tighten_fixed_window(op, *self.seed_graph_windows.fixed_window(op.id, group=group))
        else:
            release_at, finish_by = operation_fixed_window(op, self.seed_topology_bounds, group=group)
        if release_at == op.fixed_release_at and finish_by == op.fixed_finish_by:
            self._windowed_operations[token] = (op, op)
            return op
        bound = replace(op, fixed_release_at=release_at, fixed_finish_by=finish_by)
        self.register_operation_variant(bound)
        self._windowed_operations[token] = (op, bound)
        return bound

    def register_operation_variant(self, variant_op: OpForScheduleAlgo) -> None:
        variant_token = id(variant_op)
        self.registered_operations[variant_token] = variant_op
        if self._checkpoint_parts is not None:
            self._checkpoint_parts["operations"][variant_token] = input_record(variant_op, field="operations")
        self.resource_claim_for(variant_op)

    def checkpoint_calendar_component(self) -> Tuple[Any, ...]:
        if self._calendar_signature is None:
            raw_signature = checkpoint_calendar_signature(self.calendar)
            try:
                self._calendar_signature = input_value(raw_signature, field="calendar_signature")
            except ValidationError:
                unsupported_calendar()
        return self._calendar_signature

    def checkpoint_fixed_parts(self) -> Dict[str, Any]:
        """Encode fixed checkpoint records lazily; ordinary full decodes never need them."""
        if self._checkpoint_parts is None:
            self._checkpoint_parts = {
                "operations": {
                    token: input_record(op, field="operations")
                    for token, op in self.registered_operations.items()
                },
                "batches": tuple((key, input_record(batch, field="batches")) for key, batch in self.batches.items()),
                "downtimes": input_value(self.normalized_machine_downtimes, field="machine_downtimes"),
                "seeds": tuple(seed_signature(result) for result in self.seed_results),
                "historical": input_value(tuple(tuple(item) for item in self.historical_occupancies),
                                          field="historical_occupancies"),
                "contexts": {},
            }
        return self._checkpoint_parts
