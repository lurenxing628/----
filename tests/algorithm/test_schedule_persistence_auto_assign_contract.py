"""共同排产 payload 校验与 Schedule 唯一索引迁移合同。"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Set

import pytest

from core.algorithm_contracts.resource_pool import ResourcePool
from core.algorithm_contracts.types import ScheduleResult
from core.algorithms.greedy.auto_assign import fixed_resource_inputs, prepare_resource_candidates
from core.errors import ValidationError
from core.models.batch_operation import BatchOperation
from core.services.scheduler.run.schedule_payload_contract import (
    build_validated_schedule_payload,
)
from tests._support.algo_operations import make_batch_operation, make_schedule_result
from tests._support.paths import REPO_ROOT


def _load_schema(conn: sqlite3.Connection) -> None:
    conn.executescript((REPO_ROOT / "schema.sql").read_text(encoding="utf-8"))
    conn.commit()


def _make_dt(hours: int) -> datetime:
    return datetime(2026, 1, 1, 8, 0, 0) + timedelta(hours=hours)


def _result(
    op_id: int,
    *,
    machine_id: Optional[str] = "MC_A",
    operator_id: Optional[str] = "OP_A",
    source: str = "internal",
    start_offset: int = 0,
    end_offset: int = 1,
) -> ScheduleResult:
    return make_schedule_result(
        op_id=op_id,
        op_code=f"B001_{op_id:02d}",
        batch_id="B001",
        seq=op_id,
        machine_id=machine_id,
        operator_id=operator_id,
        start_time=_make_dt(start_offset),
        end_time=_make_dt(end_offset),
        source=source,
        op_type_name="A",
    )


def _operations(sources: Dict[int, str]) -> List[BatchOperation]:
    return [
        make_batch_operation(id=op_id, op_code=f"B001_{op_id:02d}", batch_id="B001", seq=op_id, source=source)
        for op_id, source in sorted(sources.items())
    ]


def _no_point_evidence(row: Any) -> None:
    """这些工序都不是零工时工序：生产见证核对对它们给不出证据。"""
    return None


def _build_payload(results: List[Any], *, allowed_op_ids: Set[int], operations: List[BatchOperation]):
    # 与生产 workbench/run/input 同口径：工序来源表由本次全部工序派生。
    return build_validated_schedule_payload(
        results,
        allowed_op_ids=allowed_op_ids,
        operation_sources={op.id: op.source for op in operations},
        point_validator=_no_point_evidence,
    )


def _assert_validation_reason(results: List[Any], *, allowed_op_ids: Set[int], reason: str) -> Dict[str, Any]:
    operations = _operations({op_id: "internal" for op_id in allowed_op_ids})
    with pytest.raises(ValidationError) as exc_info:
        _build_payload(results, allowed_op_ids=allowed_op_ids, operations=operations)
    details = dict(getattr(exc_info.value, "details", {}) or {})
    assert details.get("reason") == reason, details
    return details


def test_schedule_payload_error_priority_and_no_actionable_details() -> None:
    invalid = _result(1, start_offset=1, end_offset=1)
    valid = _result(2, start_offset=2, end_offset=3)
    out_of_scope = _result(99, start_offset=3, end_offset=4)

    details = _assert_validation_reason(
        [invalid, valid, out_of_scope],
        allowed_op_ids={1, 2},
        reason="out_of_scope_schedule_rows",
    )
    assert details.get("sample_op_ids") == [99], details
    assert details.get("allowed_scope_kind") == "reschedulable_op_ids", details

    details = _assert_validation_reason(
        [invalid, valid],
        allowed_op_ids={1, 2},
        reason="invalid_schedule_rows",
    )
    assert details.get("invalid_schedule_row_count") == 1, details
    assert "start_time must be earlier than end_time" in "\n".join(details.get("validation_errors") or [])

    details = _assert_validation_reason(
        [_result(1, start_offset=1, end_offset=1), _result(2, start_offset=2, end_offset=2)],
        allowed_op_ids={1, 2},
        reason="invalid_schedule_rows",
    )
    assert len(details.get("validation_errors") or []) == 2, details

    # 合法 0 行结果不伪装成损坏载荷，由共同候选发布边界定型为确定性业务拒绝。
    empty_payload = _build_payload([], allowed_op_ids={1, 2}, operations=_operations({1: "internal", 2: "internal"}))
    assert empty_payload.schedule_rows == [] and empty_payload.scheduled_op_ids == set()


def test_schedule_payload_rejects_duplicate_op_id_before_persistence() -> None:
    details = _assert_validation_reason(
        [
            _result(1, machine_id="MC_A", start_offset=0, end_offset=1),
            _result(1, machine_id="MC_B", start_offset=2, end_offset=3),
        ],
        allowed_op_ids={1},
        reason="duplicate_schedule_rows",
    )

    assert details.get("sample_op_ids") == [1], details
    assert details.get("count") == 1, details


@pytest.mark.parametrize(
    "invalid_result, expected_text",
    [
        (_result(2, source="internal", machine_id=None, operator_id="OP_A"), "internal 工序必须有设备和人员"),
        (_result(2, source="internal", machine_id="MC_A", operator_id=None), "internal 工序必须有设备和人员"),
        (
            make_schedule_result(
                op_id=2,
                op_code="B001_02",
                batch_id="B001",
                seq=2,
                machine_id="MC_A",
                operator_id="OP_A",
                start_time="2026-01-01 08:00:00",
                end_time=_make_dt(1),
                source="internal",
                op_type_name="A",
            ),
            "start_time/end_time 必须是有效时间",
        ),
        (_result(2, source="legacy", machine_id="MC_A", operator_id="OP_A"), "source 必须是 internal 或 external"),
    ],
)
def test_schedule_payload_rejects_invalid_persist_rows_before_any_valid_save(invalid_result, expected_text) -> None:
    valid = _result(1, machine_id="MC_A", operator_id="OP_A", start_offset=0, end_offset=1)

    details = _assert_validation_reason(
        [valid, invalid_result],
        allowed_op_ids={1, 2},
        reason="invalid_schedule_rows",
    )

    assert expected_text in "\n".join(details.get("validation_errors") or []), details


def test_schedule_payload_rejects_result_source_that_disagrees_with_operation_source() -> None:
    valid = _result(1, machine_id="MC_A", operator_id="OP_A", source="internal")
    wrong_source = _result(2, machine_id="MC_A", operator_id="OP_A", source="external")
    operations = _operations({1: "internal", 2: "internal"})

    with pytest.raises(ValidationError) as exc_info:
        _build_payload([valid, wrong_source], allowed_op_ids={1, 2}, operations=operations)

    details = dict(getattr(exc_info.value, "details", {}) or {})
    assert details.get("reason") == "invalid_schedule_rows", details
    assert "source 与原工序不一致" in "\n".join(details.get("validation_errors") or []), details


def _seed_common(conn: sqlite3.Connection, rows: Iterable[tuple]) -> None:
    conn.execute("INSERT INTO Parts (part_no, part_name, route_parsed) VALUES (?, ?, ?)", ("P001", "part", "yes"))
    conn.execute(
        """
        INSERT INTO Batches (batch_id, part_no, part_name, quantity, due_date, priority, ready_status)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        ("B001", "P001", "part", 1, "2026-01-10", "normal", "yes"),
    )
    for machine_id in ("MC_A", "MC_B", "MC_C", "MC_D", "MC_KEEP"):
        conn.execute(
            "INSERT INTO Machines (machine_id, name, status) VALUES (?, ?, ?)",
            (machine_id, machine_id, "active"),
        )
    for operator_id in ("OP_A", "OP_B", "OP_C", "OP_D", "OP_KEEP"):
        conn.execute(
            "INSERT INTO Operators (operator_id, name, status) VALUES (?, ?, ?)",
            (operator_id, operator_id, "active"),
        )
    conn.executemany(
        """
        INSERT INTO BatchOperations
        (id, op_code, batch_id, piece_id, seq, op_type_id, op_type_name, source, machine_id, operator_id, supplier_id, setup_hours, unit_hours, ext_days)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                op_id,
                f"B001_{op_id:02d}",
                "B001",
                None,
                op_id,
                "OT_A",
                "A",
                source,
                machine_id,
                operator_id,
                None,
                1.0,
                0.0,
                None,
            )
            for op_id, source, _label, machine_id, operator_id in rows
        ],
    )
    conn.commit()


def test_schedule_schema_rejects_duplicate_version_op_rows() -> None:
    from tests.workbench.plan_catalog_support import ensure_history_head, insert_schedule_row

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    _load_schema(conn)
    try:
        _seed_common(conn, [(1, "internal", "missing", None, None)])
        ensure_history_head(conn, 21)
        ensure_history_head(conn, 22)
        insert_schedule_row(
            conn, 21, 1, "2026-01-01T08:00:00", "2026-01-01T09:00:00",
            machine_id="MC_A", operator_id="OP_A",
        )
        with pytest.raises(sqlite3.IntegrityError):
            insert_schedule_row(
                conn, 21, 1, "2026-01-01T10:00:00", "2026-01-01T11:00:00",
                machine_id="MC_B", operator_id="OP_B",
            )
        insert_schedule_row(
            conn, 22, 1, "2026-01-01T10:00:00", "2026-01-01T11:00:00",
            machine_id="MC_B", operator_id="OP_B",
        )
    finally:
        conn.close()


def test_whitespace_padded_resource_identities_stay_distinct_from_trimmed_siblings() -> None:
    from types import SimpleNamespace

    from core.algorithm_contracts.ordering import clean_resource_id
    from core.algorithm_contracts.schedule_point_evidence import SchedulePointEvidence
    from core.errors import AppError
    from core.models.operation_execution_scope import EXECUTION_STATUS_COMPLETED
    from core.models.workbench_run_compute import CandidateRunInputError
    from core.services.execution.ledger_reader import AdmittedExecutionProjections
    from core.services.scheduler.execution.execution_fact_provider import ExecutionFact
    from core.services.scheduler.graph.analysis_service import ScheduleGraphAnalysisService
    from core.services.scheduler.graph.id_policy import display_id, make_machine_node_id
    from core.services.scheduler.graph.resource_matching import summarize_operation_machine_matching
    from core.services.scheduler.graph.types import OperationGraphNode
    from core.services.scheduler.resource_pool_builder import CapturedResourceFacts, build_resource_pool
    from core.services.scheduler.run.optimizer.neighborhood_move_support import pick_resource_pair
    from core.services.scheduler.run.optimizer.neighborhood_moves import resource_alternative_move
    from core.services.scheduler.run.schedule_execution_guardrails import (
        build_execution_guardrails_from_projections,
    )
    from core.services.scheduler.run.schedule_input_runtime_support import (
        prepare_runtime_seeds,
    )
    from core.services.scheduler.run.schedule_payload_contract import arrangement_row
    from core.services.workbench.facts.zero_duration import PointEventError, estimate_point_event
    from core.services.workbench.run.compute_validation import validate_candidate
    from tests._support.algo_operations import make_algo_op, make_batch
    from tests._support.schedule_decode import prepared_metrics

    # 1. clean_resource_id 自身契约，以及 id_policy / 点事件见证对内部空格编号 "M 1" 与未分配 None 的处理
    assert clean_resource_id("M 1") == "M 1"
    assert clean_resource_id("M1") == "M1"
    assert clean_resource_id(None) == ""
    assert clean_resource_id("M 1") != clean_resource_id("M1")

    node_id = make_machine_node_id("M 1")
    assert node_id == "machine:M 1"
    assert display_id(node_id) == "M 1"

    at = _make_dt(0)
    point_evidence = SchedulePointEvidence(
        op_id=1,
        machine_id="M 1",
        operator_id="O 1",
        at=at,
        setup_hours=0.0,
        unit_hours=0.0,
        quantity=1,
    )
    spaced_row = arrangement_row(
        {
            "op_id": 1,
            "machine_id": "M 1",
            "operator_id": "O 1",
            "start_time": at,
            "end_time": at,
            "source": "internal",
        }
    )
    compact_row = arrangement_row(
        {
            "op_id": 1,
            "machine_id": "M1",
            "operator_id": "O1",
            "start_time": at,
            "end_time": at,
            "source": "internal",
        }
    )
    assert point_evidence.matches(spaced_row)
    assert not point_evidence.matches(compact_row)

    class _PointCalendar:
        def adjust_to_working_time(self, dt: datetime, priority=None, operator_id=None) -> datetime:
            return dt

        def add_effective_hours(self, dt: datetime, hours: float, priority=None, operator_id=None) -> datetime:
            return dt + timedelta(hours=float(hours))

        def advance_effective_hours(
            self, start: datetime, hours: float, *, priority=None, operator_id=None, finish_by=None
        ):
            slot_start = self.adjust_to_working_time(start, priority=priority, operator_id=operator_id)
            slot_end = self.add_effective_hours(slot_start, hours, priority=priority, operator_id=operator_id)
            if finish_by is not None and slot_end > finish_by:
                return slot_start, slot_end, "deadline_exceeded"
            return slot_start, slot_end, None

        def working_hours_between(self, start: datetime, end: datetime, priority=None, operator_id=None) -> float:
            return (end - start).total_seconds() / 3600.0

    assert estimate_point_event(
        _PointCalendar(),
        setup_hours=0.0,
        unit_hours=0.0,
        quantity=1,
        machine_id="M 1",
        operator_id="O 1",
        priority="normal",
        start=at,
    ) == (at, at)
    with pytest.raises(PointEventError):
        estimate_point_event(
            _PointCalendar(),
            setup_hours=0.0,
            unit_hours=0.0,
            quantity=1,
            machine_id=None,
            operator_id="O 1",
            priority="normal",
            start=at,
        )

    # 2. 完工种子、冻结种子合并与持久化守卫不允许 "M 1" / "O 1" 漂移到 "M1" / "O1"
    op = make_batch_operation(id=1, op_code="B001_01", batch_id="B001", seq=1, source="internal")
    fact = ExecutionFact(
        op_id=1,
        batch_id="B001",
        actual_status=EXECUTION_STATUS_COMPLETED,
        actual_start_time=_make_dt(0),
        actual_end_time=_make_dt(1),
        actual_machine_id="M 1",
        actual_operator_id="O 1",
        ledger_operation_ref="op-ref-1",
        ledger_execution_state="complete",
        target_quantity=1,
        disposition_kind="completed",
    )
    eval_at = _make_dt(2)
    guardrail_facts = SimpleNamespace(resource_execution={(1, eval_at): ({1: fact}, "snap-1")})
    guardrail = build_execution_guardrails_from_projections(
        [op],
        prev_version=1,
        execution_projections=AdmittedExecutionProjections(by_ref={}, plan_identity=None),
        facts=guardrail_facts,
        guarded_op_ids={1},
        evaluated_at=eval_at,
    )
    completed_ids, seeds = guardrail.completed_op_ids, guardrail.execution_seed_results
    assert completed_ids == {1} and len(seeds) == 1
    seed = seeds[0]
    assert (seed["machine_id"], seed["operator_id"]) == ("M 1", "O 1")

    with pytest.raises(AppError) as conflict_exc:
        prepare_runtime_seeds(
            operations=[op],
            algo_ops=[make_algo_op(id=1, op_code="B001_01", batch_id="B001", seq=1)],
            frozen_op_ids={1},
            freeze_seed_results=[{**seed, "machine_id": "M1"}],
            execution_completed_op_ids={1},
            execution_continuation_op_ids=set(),
            execution_seed_results=[seed],
            actual_group_intervals={},
            raise_schedule_empty_result_fn=lambda *_a, **_kw: None,
            validate_fixed_operator_qualifications_fn=lambda *_a, **_kw: None,
            allow_all_seeded=False,
            execution_topology_starts={1: _make_dt(0)},
        )
    assert conflict_exc.value.details is not None
    assert conflict_exc.value.details["reason"] == "execution_seed_conflict"

    prepared_guard = SimpleNamespace(
        execution_guard=SimpleNamespace(
            execution_facts={1: fact},
            execution_completed_op_ids={1},
        ),
        seeds=SimpleNamespace(
            seed_results=[seed],
            frozen_op_ids={1},
        ),
        allowed_op_ids={1},
        operations=[op],
        missing_internal_resource_op_ids=set(),
        operation_sources={1: "internal"},
        start=_make_dt(0),
        end_date=_make_dt(1).date(),
        dispositions=[{"op_id": 1, "operation_ref": "op-ref-1", "predecessor_refs": []}],
        algo_ops=[make_algo_op(id=1, op_code="B001_01", batch_id="B001", seq=1)],
    )
    from core.services.workbench.run.compute_validation import prepare_candidate_validation_context

    guard_ctx = prepare_candidate_validation_context(prepared_guard)
    validate_candidate(prepared_guard, [arrangement_row(seed)], failure_details=(), context=guard_ctx)
    with pytest.raises(CandidateRunInputError) as guard_exc:
        validate_candidate(
            prepared_guard,
            [arrangement_row({**seed, "machine_id": "M1"})],
            failure_details=(),
            context=guard_ctx,
        )
    assert guard_exc.value.code == "protected_seed_changed"

    # 3. 图指标、二分图设备匹配与评估指标中 "M 1" 与 "M1" 计为 2 台不同设备
    graph_nodes = [
        OperationGraphNode(
            node_id="op:1",
            op_id=1,
            batch_id="B001",
            op_code="B001_01",
            seq=1,
            duration_minutes=60,
            machine_id="M 1",
            candidate_machine_ids=("M 1", "M1"),
        ),
        OperationGraphNode(
            node_id="op:2",
            op_id=2,
            batch_id="B002",
            op_code="B002_01",
            seq=1,
            duration_minutes=60,
            machine_id="M1",
            candidate_machine_ids=("M 1", "M1"),
        ),
    ]
    assert graph_nodes[0].candidate_machine_ids == ("M 1", "M1")
    matching = summarize_operation_machine_matching(graph_nodes)
    assert matching.machine_count == 2
    assert matching.matched_operation_count == 2
    assert {item.machine_id for item in matching.matches} == {"M 1", "M1"}

    graph_summary = ScheduleGraphAnalysisService().analyze_precedence(graph_nodes, [], metrics_mode="full")
    # 两道 60 分钟工序共享 2 台候选设备 ("M 1", "M1")，每台分摊 60 分钟 = 1.0h，折扣 sqrt(2)
    assert graph_summary.node_metrics["op:1"]["bottleneck_machine_score"] == round(1.0 / (2.0 ** 0.5), 6)

    eval_metrics = prepared_metrics(
        [
            _result(1, machine_id="M 1", operator_id="O 1", start_offset=0, end_offset=1),
            _result(2, machine_id="M1", operator_id="O1", start_offset=0, end_offset=1),
        ],
        {"B001": make_batch(batch_id="B001", due_date="2026-01-02")},
        expected_operations=[
            make_algo_op(id=1, op_code="B001_01", batch_id="B001", seq=1),
            make_algo_op(id=2, op_code="B001_02", batch_id="B001", seq=2),
        ],
        seed_occupancies_by_op_id={},
        failure_details=(),
    )
    assert eval_metrics.machine_used_count == 2
    assert eval_metrics.operator_used_count == 2

    # 4. 资源池构建、资格过滤与邻域备选动作原样保留含内部空格的 'M 1'
    open_op = make_algo_op(
        id=10,
        op_code="B001_10",
        batch_id="B001",
        seq=10,
        op_type_id="OT_A",
        op_type_name="A",
        source="internal",
        machine_id=None,
        operator_id=None,
    )
    # 库里的资源编号是主键或 NOT NULL 外键，写入口与 DDL 已拒绝空编号及首尾空格；这里锁含内部空格的 "M 1" 全链路原样保留。
    resource_facts = CapturedResourceFacts(
        {
            "Machines": [
                {"machine_id": "M 1", "name": "SpacedM", "category": None, "status": "active", "remark": None, "team_id": None, "created_at": None, "updated_at": None},
            ],
            "MachineOpTypes": [{"machine_id": "M 1", "op_type_id": "OT_A"}],
            "Operators": [
                {"operator_id": "O1", "name": "Op1", "status": "active", "remark": None, "team_id": None},
                {"operator_id": "O2", "name": "Op2", "status": "active", "remark": None, "team_id": None},
            ],
            "OperatorMachine": [
                {"operator_id": "O1", "machine_id": "M 1", "skill_level": "expert", "is_primary": "yes"},
                {"operator_id": "O2", "machine_id": "M 1", "skill_level": "normal", "is_primary": "no"},
            ],
            "WorkbenchOperatorProfiles": [
                {"operator_id": "O1", "skills_declared": 1},
                {"operator_id": "O2", "skills_declared": 1},
            ],
            "OpTypes": [{"op_type_id": "OT_A", "name": "A", "category": "internal"}],
            "OperatorSkill": [
                {"operator_id": "O1", "op_type_id": "OT_A", "skill_level": "expert", "is_primary": "yes"},
                {"operator_id": "O2", "op_type_id": "OT_A", "skill_level": "normal", "is_primary": "no"},
            ],
        }
    )
    pool = build_resource_pool(
        cfg=SimpleNamespace(auto_assign_enabled=True),
        algo_ops=[open_op],
        resource_facts=resource_facts,
    )
    assert pool.enabled
    assert pool.machines_by_op_type["OT_A"] == ("M 1",)
    assert pool.operators_by_machine == {"M 1": ("O1", "O2")}
    assert prepare_resource_candidates(fixed_resource_inputs(open_op), pool).pairs == (("M 1", "O1"), ("M 1", "O2"))

    picked = pick_resource_pair(pool)
    assert picked is not None and picked[:2] == ("O2", "M 1")
    move = resource_alternative_move(["B001"], pool)
    assert move.resource_pair_rank == {("O2", "M 1"): -1}


def test_canonical_batch_identities_flow_through_prepare_decode_evaluate_and_due_risk() -> None:
    from core.algorithm_contracts.ordering import normalize_batch_order_override
    from core.algorithm_runtime.seed_results import seed_external_group_key, with_seed_external_group_metadata
    from core.algorithms.greedy.scheduler import GreedyScheduler
    from core.services.scheduler.summary.due_risk_items import (
        build_overdue_items,
        incomplete_batch_ids_from_failure_details,
        incomplete_batches_payload,
    )
    from tests._support.algo_operations import make_algo_op, make_batch
    from tests._support.optimizer_graph_ready_benchmark import ContinuousCalendar
    from tests._support.schedule_decode import config_snapshot, decode_in_session, production_decode_in_session

    batches = {
        "B001": make_batch(batch_id="B001", due_date="2026-01-01"),
        "B002": make_batch(batch_id="B002", due_date="2026-01-05"),
    }

    assert normalize_batch_order_override(["B002", "B001"], batches) == ["B002", "B001"]
    with pytest.raises(ValidationError) as override_exc:
        normalize_batch_order_override([" B001 "], batches)
    assert override_exc.value.field == "batch_order_override"
    assert "批次顺序覆盖引用了不存在的批次： B001 " in str(override_exc.value)

    ext_seed_row = make_schedule_result(
        op_id=10,
        op_code="B001_10",
        batch_id="B001",
        seq=10,
        machine_id=None,
        operator_id=None,
        start_time=_make_dt(0),
        end_time=_make_dt(24),
        source="external",
        op_type_name="EXT",
    )
    canonical_ext_seed = with_seed_external_group_metadata(
        ext_seed_row,
        {"batch_id": "B001", "ext_group_id": "EXT_G1"},
    )
    assert seed_external_group_key(canonical_ext_seed) == ("B001", "EXT_G1")

    op1 = make_algo_op(
        id=1,
        op_code="B001_01",
        batch_id="B001",
        seq=1,
        source="internal",
        machine_id="MC_A",
        operator_id="OP_A",
        setup_hours=2.0,
        unit_hours=0.0,
    )
    op2 = make_algo_op(
        id=2,
        op_code="B002_01",
        batch_id="B002",
        seq=1,
        source="internal",
        machine_id="MC_A",
        operator_id="OP_A",
        setup_hours=2.0,
        unit_hours=0.0,
    )
    scheduler = GreedyScheduler(ContinuousCalendar(), config_snapshot(auto_assign_enabled="no"))
    start_dt = datetime(2026, 1, 2, 8, 0, 0)
    session, evaluation = production_decode_in_session(
        scheduler,
        operations=[op1, op2],
        batches=batches,
        start_dt=start_dt,
        batch_order_override=["B002", "B001"],
    )
    assert session.native_preparation.batches is batches
    claim = session.native_preparation.resource_claim_for(op1)
    assert claim is not None and claim.batch_id == "B001" and claim.group == ("B001", None)
    assert evaluation.decoded_batch_order == ("B002", "B001")
    assert set(evaluation.metrics._finish_by_batch) == {"B001", "B002"}
    assert set(evaluation.metrics._due_by_batch) == {"B001", "B002"}
    assert evaluation.metrics.overdue_count == 1

    with pytest.raises(ValidationError) as session_override_exc:
        decode_in_session(session, batch_order_override=[" B001 "])
    assert session_override_exc.value.field == "batch_order_override"

    overdue_items, near_due_items = build_overdue_items(
        batches=batches,
        finish_by_batch=evaluation.metrics._finish_by_batch,
        incomplete_batch_ids=set(),
        due_by_batch=evaluation.metrics._due_by_batch,
    )
    assert [item["batch_id"] for item in overdue_items] == ["B001"]
    assert near_due_items == []

    failure_details = [{"batch_id": "B002", "code": "missing_resource", "op_id": 3, "op_code": "B002_02", "seq": 2}]
    incomplete_ids = incomplete_batch_ids_from_failure_details(
        failure_details, evaluation.metrics._finish_by_batch
    )
    assert incomplete_ids == {"B002"}
    incomplete_payload = incomplete_batches_payload(
        failure_details=failure_details,
        finish_by_batch=evaluation.metrics._finish_by_batch,
        batches=batches,
        results=evaluation.results,
        incomplete_batch_ids=incomplete_ids,
    )
    assert incomplete_payload["count"] == 1
    assert incomplete_payload["items"][0]["batch_id"] == "B002"
    assert incomplete_payload["items"][0]["scheduled_op_count"] == 1


def test_sgs_window_blocked_auto_assign_reuses_scoring_verdict_without_second_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date

    from core.algorithm_runtime.auto_assign_contract import AUTO_ASSIGN_REASON_WINDOW_BLOCKED
    from core.algorithm_runtime.seed_results import with_seed_external_group_metadata
    from core.algorithms.greedy import run_context as run_context_module
    from core.algorithms.greedy.scheduler import GreedyScheduler
    from tests._support.algo_operations import make_algo_op, make_batch
    from tests._support.optimizer_graph_ready_benchmark import ContinuousCalendar
    from tests._support.schedule_decode import (
        config_snapshot,
        decode_in_session,
        production_decode_in_session,
    )

    calls: List[tuple] = []
    original_attempt = run_context_module.auto_assign_internal_resources_attempt

    def record_attempt(**kwargs: Any):
        calls.append((kwargs["op"].id, bool(kwargs.get("probe_only"))))
        return original_attempt(**kwargs)

    monkeypatch.setattr(run_context_module, "auto_assign_internal_resources_attempt", record_attempt)

    pool = ResourcePool(
        enabled=True,
        machines_by_op_type={"OT_FAST": ("M_FAST",), "OT_SLOW": ("M_SLOW1", "M_SLOW2")},
        operators_by_machine={"M_FAST": ("O_FAST",), "M_SLOW1": ("O_SLOW",), "M_SLOW2": ("O_SLOW",)},
        machines_by_operator={"O_FAST": ("M_FAST",), "O_SLOW": ("M_SLOW1", "M_SLOW2")},
        pair_rank={}, operator_skills=None,
    )
    batches = {
        "B_OK": make_batch(batch_id="B_OK", due_date="2026-01-05"),
        "B_BLOCKED": make_batch(batch_id="B_BLOCKED", due_date="2026-01-03"),
    }
    operations = [
        make_algo_op(
            id=1,
            op_code="B_OK_02",
            batch_id="B_OK",
            seq=2,
            source="internal",
            machine_id=None,
            operator_id=None,
            op_type_id="OT_FAST",
            op_type_name="FAST",
            setup_hours=2.0,
            unit_hours=0.0,
        ),
        make_algo_op(
            id=2,
            op_code="B_BLOCKED_01",
            batch_id="B_BLOCKED",
            seq=1,
            source="internal",
            machine_id=None,
            operator_id=None,
            op_type_id="OT_SLOW",
            op_type_name="SLOW",
            setup_hours=20.0,
            unit_hours=0.0,
        ),
    ]
    scheduler = GreedyScheduler(
        ContinuousCalendar(),
        config_snapshot(auto_assign_enabled="yes", dispatch_mode="sgs"),
    )
    session, decoded = production_decode_in_session(
        scheduler,
        operations=operations,
        batches=batches,
        start_dt=datetime(2026, 1, 2, 8, 0, 0),
        end_date=date(2026, 1, 2),
        dispatch_mode="sgs",
        dispatch_rule="slack",
        resource_pool=pool,
    )

    assert [row.op_id for row in decoded.results] == [1]
    assert decoded.summary.failed_ops == 1
    assert decoded.summary.failure_details == [
        {
            "batch_id": "B_BLOCKED",
            "op_id": 2,
            "op_code": "B_BLOCKED_01",
            "seq": 1,
            "code": "auto_assign_window_blocked",
            "source": "internal",
            "auto_assign_reason": AUTO_ASSIGN_REASON_WINDOW_BLOCKED,
        }
    ]
    # 每道候选仅在 SGS 评分期探测 1 次；正式放置直接消费评分结论，不再跑 probe_only=False 的二次探测。
    assert sorted(calls) == [(1, True), (2, True)]
    expected_counts = {
        "internal_auto_assign_attempt_count": 2,
        "internal_auto_assign_success_count": 1,
        "auto_assign_window_blocked_count": 1,
        "internal_auto_assign_failed_count": 1,
    }
    assert decoded.fallback_counts == expected_counts
    assert session.native_preparation.fallback_counts == {}
    second = decode_in_session(session, dispatch_mode="sgs", dispatch_rule="cr")
    assert second.fallback_counts == expected_counts

    ext_seed = with_seed_external_group_metadata(
        make_schedule_result(
            op_id=99,
            op_code="B_OK_01",
            batch_id="B_OK",
            seq=1,
            machine_id=None,
            operator_id=None,
            start_time=datetime(2026, 1, 1, 8, 0, 0),
            end_time=datetime(2026, 1, 2, 8, 0, 0),
            source="external",
            op_type_name="EXT",
        ),
        {"batch_id": "B_OK", "ext_group_id": "EXT_G1"},
    )
    seeded_session, seeded_first = production_decode_in_session(
        scheduler,
        operations=operations,
        batches=batches,
        seed_results=[ext_seed],
        start_dt=datetime(2026, 1, 2, 8, 0, 0),
        end_date=date(2026, 1, 2),
        dispatch_mode="sgs",
        dispatch_rule="slack",
        resource_pool=pool,
    )
    seeded_second = decode_in_session(seeded_session, dispatch_mode="sgs", dispatch_rule="cr")
    assert seeded_session.native_preparation.fallback_counts == {"seed_external_group_cache_rebuilt_count": 1}
    assert seeded_first.fallback_counts == {"seed_external_group_cache_rebuilt_count": 1, **expected_counts}
    assert seeded_second.fallback_counts == seeded_first.fallback_counts
