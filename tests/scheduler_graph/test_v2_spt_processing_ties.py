"""GraphReady v2 candidate features read releases and due dates the way the decode does.

Features come from the run's own shared session (``prepare_shared_graph_features``) over the shared benchmark
graph, whose preparation admits the graph topology: op 1 (B_LONG, 12h), op 2 (B_MED, 8h), op 3 (B_SHORT_A, 2h)
and op 4 (B_SHORT_B, 2h), each internal on one fixed machine and operator, on a continuous calendar.
"""

from datetime import datetime

import pytest

from core.algorithm_contracts.resource_pool import DISABLED_RESOURCE_POOL
from core.services.scheduler.run.optimizer.graph.candidates import PreparedDecisionFeatures
from core.services.scheduler.run.optimizer.graph.ready import prepare_shared_graph_features
from core.services.scheduler.run.optimizer.graph_ready_feature_basis import (
    BATCH_WORKLOAD_BASIS,
    SUCCESSOR_WORKLOAD_BASIS,
)
from core.services.scheduler.run.optimizer.graph_ready_profiles import resolve_v2_profiles
from core.services.scheduler.run.schedule_shared_search import open_shared_search
from tests._support.algo_operations import make_batch
from tests._support.optimizer_graph_ready_benchmark import (
    BASE_BATCH_ORDER,
    START_DT,
    _scheduler,
    graph_ready_benchmark_context,
    graph_ready_benchmark_operations,
)
from tests._support.schedule_decode import NO_END_DATE, required_hours_by_op_id, shared_process_ledger

_OP_BY_BATCH = {"B_LONG": 1, "B_MED": 2, "B_SHORT_A": 3, "B_SHORT_B": 4}
# Every batch is due on 2026-01-10 unless a test says otherwise: due_exclusive is 2026-01-11 00:00.
_DUE = "2026-01-10"


def _features(*, readiness_gate_enabled, due_dates=(), ready_dates=(), material_ready=()):
    operations = graph_ready_benchmark_operations()
    material = dict(material_ready)
    for op in operations:
        op.material_ready_date = material.get(op.id)
    due, ready = dict(due_dates), dict(ready_dates)
    batches = {batch_id: make_batch(batch_id=batch_id, part_no=batch_id, due_date=due.get(batch_id, _DUE),
                                    ready_date=ready.get(batch_id))
               for batch_id in BASE_BATCH_ORDER}
    context = graph_ready_benchmark_context()
    search = open_shared_search(
        objective_name="min_tardiness", scheduler=_scheduler(), operations=operations, batches=batches,
        required_hours_by_op_id=required_hours_by_op_id(operations, batches), seed_results=[], downtime_map={},
        historical_occupancies=(),
        resource_pool=DISABLED_RESOURCE_POOL, graph_ready_context=context, start_dt=START_DT, end_date=NO_END_DATE,
        readiness_gate_enabled=readiness_gate_enabled,
        ledger=shared_process_ledger("min_tardiness", deadline=60.0))
    features = prepare_shared_graph_features(decode_session=search.decode_session, graph_ready_context=context,
                                             batches=batches, downtime_map={}, seed_results=[])
    assert isinstance(features, PreparedDecisionFeatures)
    return features


def _profile(formula, basis):
    return next(item for item in resolve_v2_profiles(seed=0, objective_name="min_tardiness")
                if item.formula_slug == formula and item.feature_basis == basis)


def test_equal_processing_hours_share_a_rank_and_the_tighter_due_operation_goes_first():
    features = _features(readiness_gate_enabled=False,
                         due_dates={"B_SHORT_A": "2026-01-20", "B_SHORT_B": "2026-01-05"})
    metrics = features.views.successor
    assert [metrics[op_id]["processing_hours"] for op_id in (1, 2, 3, 4)] == [12.0, 8.0, 2.0, 2.0]
    assert features.ranks_by_basis[SUCCESSOR_WORKLOAD_BASIS]["processing_hours_rank01"] == {
        1: 1.0, 2: 2 / 3, 3: 1 / 6, 4: 1 / 6}

    keys = features.priority_keys_for_profile(_profile("spt", SUCCESSOR_WORKLOAD_BASIS))
    assert keys[3][0] == keys[4][0]
    assert keys.order == (4, 3, 2, 1)


@pytest.mark.parametrize("basis", [SUCCESSOR_WORKLOAD_BASIS, BATCH_WORKLOAD_BASIS])
@pytest.mark.parametrize("early_batch, late_batch", [("B_SHORT_A", "B_SHORT_B"), ("B_SHORT_B", "B_SHORT_A")])
def test_spt_ties_past_the_capacity_horizon_still_put_the_earlier_due_date_first(basis, early_batch, late_batch):
    # From 2026-01-01 08:00 both due ends lie past the 30-day residual-capacity horizon, so both budgets stop there.
    features = _features(readiness_gate_enabled=False,
                         due_dates={early_batch: "2026-02-15", late_batch: "2026-03-15"})
    early, late = _OP_BY_BATCH[early_batch], _OP_BY_BATCH[late_batch]
    view = features.views.successor if basis == SUCCESSOR_WORKLOAD_BASIS else features.views.baseline
    assert view[early]["processing_hours"] == view[late]["processing_hours"] == 2.0
    assert view[early]["due_budget_hours"] == view[late]["due_budget_hours"] == 720.0

    order = features.priority_keys_for_profile(_profile("spt", basis)).order
    assert order.index(early) < order.index(late)


def test_a_closed_readiness_gate_leaves_batch_ready_dates_out_of_the_candidate_features():
    plain = _features(readiness_gate_enabled=False)
    held = _features(readiness_gate_enabled=False, ready_dates={"B_SHORT_A": "2026-01-05"})

    assert held.views == plain.views
    for formula in ("spt", "edd", "min_slack"):
        for basis in (SUCCESSOR_WORKLOAD_BASIS, BATCH_WORKLOAD_BASIS):
            profile = _profile(formula, basis)
            assert (held.priority_keys_for_profile(profile).order
                    == plain.priority_keys_for_profile(profile).order)


def test_an_open_readiness_gate_and_the_material_release_hold_the_operation_back_like_the_decode():
    plain = _features(readiness_gate_enabled=True)
    held = _features(readiness_gate_enabled=True, ready_dates={"B_SHORT_A": "2026-01-05"},
                     material_ready={4: datetime(2026, 1, 6)})

    # Residual capacity runs from the operation's release to the due end on the continuous calendar.
    assert [plain.views.successor[op_id]["due_budget_hours"] for op_id in (3, 4)] == [232.0, 232.0]
    assert [held.views.successor[op_id]["due_budget_hours"] for op_id in (3, 4)] == [144.0, 120.0]
    assert [held.views.successor[op_id] == plain.views.successor[op_id] for op_id in (1, 2)] == [True, True]


@pytest.mark.parametrize("basis", [SUCCESSOR_WORKLOAD_BASIS, BATCH_WORKLOAD_BASIS])
@pytest.mark.parametrize("sentinel_batch, dated_batch", [("B_SHORT_A", "B_SHORT_B"), ("B_SHORT_B", "B_SHORT_A")])
@pytest.mark.parametrize("dated_due", ["2026-01-20", "2026-03-15"])
def test_spt_ties_put_a_real_due_date_before_the_no_due_sentinel(basis, sentinel_batch, dated_batch, dated_due):
    sentinel = _features(readiness_gate_enabled=False,
                         due_dates={sentinel_batch: "9999-12-31", dated_batch: dated_due})
    no_due = _features(readiness_gate_enabled=False, due_dates={sentinel_batch: None, dated_batch: dated_due})

    assert sentinel.views == no_due.views
    order = sentinel.priority_keys_for_profile(_profile("spt", basis)).order
    assert order.index(_OP_BY_BATCH[dated_batch]) < order.index(_OP_BY_BATCH[sentinel_batch])
