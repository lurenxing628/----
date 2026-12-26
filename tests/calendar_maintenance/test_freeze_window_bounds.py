"""冻结窗口的当前计算下界、上界和分件前缀。"""

from datetime import datetime

from core.models.duration import HOUR_US
from core.services.workbench.run.freeze_window import build_freeze_window_seed
from core.shared.local_datetime import datetime_to_us
from tests.workbench.wb_catalog_support import update_schedule_rows
from tests.workbench.wb_run_support import compute_run, selected_candidate, unchanged
from tests.workbench.wb_run_support import run_case as _run_case  # noqa: F401


def test_freeze_window_bounds(run_case):
    case = run_case
    ids = {"before": case.op_id}
    for batch in ("inside", "after"):
        case.batch(batch)
        ids[batch] = case.operation(batch)
    case.plan(1, list(ids.values()))
    for batch, start, end in (
        ("before", "2026-09-09 07:00:00", "2026-09-09 08:00:00"),
        ("inside", "2026-09-09 10:00:00", "2026-09-09 11:00:00"),
        ("after", "2026-09-10 08:00:00", "2026-09-10 09:00:00"),
    ):
        update_schedule_rows(case.conn, 1, where="op_id = ?", params=(ids[batch],), start_time=start, end_time=end)
    case.conn.commit()
    settings = case.settings(
        "B1", "inside", "after", hold_window={"start": "2026-09-09T08:00:00", "end": "2026-09-10T08:00:00"}
    )
    result = unchanged(case, lambda: compute_run(case.conn, settings, case.projections()))
    assert {seed["op_id"] for seed in selected_candidate(result).business.seeds.seed_results} == {ids["inside"]}
    assert result.candidates
    for candidate in result.candidates:
        held = next(row for row in candidate.payload.schedule_rows if row.op_id == ids["inside"])
        assert (held.start_time, held.end_time) == (datetime(2026, 9, 9, 10), datetime(2026, 9, 9, 11))


def test_build_freeze_window_seed_selects_by_stored_instants():
    """不重排时段直接按已保存的微秒筛选基准排程行：与时段重叠的、开工即完工且正落在起点
    的保留，窗口外贴边的不取；只取候选工序与基准排程行的交集，缺槽工序（5）与非候选行（6）都不取。"""
    from types import SimpleNamespace as Op

    def row(op_id, start, end):
        return {
            "op_id": op_id,
            "machine_id": "M1",
            "operator_id": "O1",
            "start_us": datetime_to_us(start),
            "end_us": datetime_to_us(end),
            "is_point_event": int(start == end),
            "setup_us": 0,
            "unit_us": 0 if start == end else HOUR_US,
            "quantity": 1,
        }

    at = datetime(2026, 9, 9, 8)
    plan_rows = {
        1: row(1, datetime(2026, 9, 9, 7), at),
        2: row(2, at, at),
        3: row(3, datetime(2026, 9, 9, 9), datetime(2026, 9, 9, 10)),
        4: row(4, datetime(2026, 9, 9, 12), datetime(2026, 9, 9, 13)),
        6: row(6, at, datetime(2026, 9, 9, 9)),
    }
    ops = [
        Op(
            id=oid,
            op_code=f"B{oid}-10",
            batch_id=f"B{oid}",
            seq=10,
            piece_id=None,
            source="internal",
            op_type_name="Turning",
            op_type_id="T1",
        )
        for oid in (1, 2, 3, 4, 5)
    ]
    outcome = build_freeze_window_seed(
        start_dt=at,
        operations=ops,
        freezable_op_ids=frozenset(op.id for op in ops),
        plan_rows=plan_rows,
        hold_window=(at, datetime(2026, 9, 9, 12)),
    )
    assert outcome.frozen_op_ids == frozenset({2, 3})
    assert [(item["op_id"], item["start_time"], item["end_time"]) for item in outcome.seed_results] == [
        (2, at, at),
        (3, datetime(2026, 9, 9, 9), datetime(2026, 9, 9, 10)),
    ]


def test_piece_batches_hold_only_the_covered_piece_and_common_work():
    """分件批次里，时段盖住 A 件的工序时，前道只算 A 件和共同工序；B 件排在后面的工序不算，整批不会因此被跳过。
    有窗口但无匹配预约时不冻任何工序，保留 hold_window。"""
    from types import SimpleNamespace as Op

    def row(op_id, start, end):
        return {
            "op_id": op_id,
            "machine_id": "M1",
            "operator_id": "O1",
            "start_us": datetime_to_us(start),
            "end_us": datetime_to_us(end),
            "is_point_event": 0,
            "setup_us": 0,
            "unit_us": HOUR_US,
            "quantity": 1,
        }

    ops = [
        Op(
            id=1,
            op_code="B1-10",
            batch_id="B1",
            seq=10,
            piece_id=None,
            source="internal",
            op_type_name="Turning",
            op_type_id="T1",
        ),
        Op(
            id=2,
            op_code="B1-A-20",
            batch_id="B1",
            seq=20,
            piece_id="A",
            source="internal",
            op_type_name="Turning",
            op_type_id="T1",
        ),
        Op(
            id=3,
            op_code="B1-A-30",
            batch_id="B1",
            seq=30,
            piece_id="A",
            source="internal",
            op_type_name="Turning",
            op_type_id="T1",
        ),
        Op(
            id=4,
            op_code="B1-B-20",
            batch_id="B1",
            seq=20,
            piece_id="B",
            source="internal",
            op_type_name="Turning",
            op_type_id="T1",
        ),
        Op(
            id=5,
            op_code="B1-B-30",
            batch_id="B1",
            seq=30,
            piece_id="B",
            source="internal",
            op_type_name="Turning",
            op_type_id="T1",
        ),
        Op(
            id=6,
            op_code="B1-40",
            batch_id="B1",
            seq=40,
            piece_id=None,
            source="internal",
            op_type_name="Turning",
            op_type_id="T1",
        ),
    ]
    plan_rows = {
        1: row(1, datetime(2026, 9, 9, 8), datetime(2026, 9, 9, 9)),
        2: row(2, datetime(2026, 9, 9, 9), datetime(2026, 9, 9, 10)),
        3: row(3, datetime(2026, 9, 9, 10), datetime(2026, 9, 9, 11)),
        4: row(4, datetime(2026, 9, 10, 8), datetime(2026, 9, 10, 9)),
        5: row(5, datetime(2026, 9, 10, 9), datetime(2026, 9, 10, 10)),
        6: row(6, datetime(2026, 9, 10, 10), datetime(2026, 9, 10, 11)),
    }
    all_op_ids = frozenset(op.id for op in ops)
    outcome = build_freeze_window_seed(
        start_dt=datetime(2026, 9, 9, 8),
        operations=ops,
        freezable_op_ids=all_op_ids,
        plan_rows=plan_rows,
        hold_window=(datetime(2026, 9, 9, 10), datetime(2026, 9, 9, 12)),
    )
    assert outcome.frozen_op_ids == frozenset({1, 2, 3})
    assert outcome.skipped_batch_ids == ()
    assert [item["op_id"] for item in outcome.seed_results] == [1, 2, 3]

    # 窗口有效但没有任何重叠预约（仅有窗口前的历史可读行 / 或基准无行）：不冻任何工序并保留 hold_window。
    no_window_match = build_freeze_window_seed(
        start_dt=datetime(2026, 9, 9, 8),
        operations=ops,
        freezable_op_ids=all_op_ids,
        plan_rows={1: plan_rows[1]},
        hold_window=(datetime(2026, 9, 9, 10), datetime(2026, 9, 9, 12)),
    )
    assert no_window_match.hold_window == (datetime(2026, 9, 9, 10), datetime(2026, 9, 9, 12))
    assert no_window_match.frozen_op_ids == frozenset()

    no_rows_outcome = build_freeze_window_seed(
        start_dt=datetime(2026, 9, 9, 8),
        operations=ops,
        freezable_op_ids=all_op_ids,
        plan_rows={},
        hold_window=(datetime(2026, 9, 9, 10), datetime(2026, 9, 9, 12)),
    )
    assert no_rows_outcome.hold_window == (datetime(2026, 9, 9, 10), datetime(2026, 9, 9, 12))
    assert no_rows_outcome.frozen_op_ids == frozenset()

    # 时段盖住各件汇合后的共同工序时，两件的前道与共同工序都算前缀。
    common = build_freeze_window_seed(
        start_dt=datetime(2026, 9, 9, 8),
        operations=ops,
        freezable_op_ids=all_op_ids,
        plan_rows=plan_rows,
        hold_window=(datetime(2026, 9, 10, 10), datetime(2026, 9, 10, 12)),
    )
    assert common.frozen_op_ids == frozenset({1, 2, 3, 4, 5, 6})
    # 普通批次只取到时段里最后一道为止的前缀，排在后面的不算。
    plain = [
        Op(
            id=index,
            op_code=f"B2-{index * 10}",
            batch_id="B2",
            seq=index * 10,
            piece_id=None,
            source="internal",
            op_type_name="Turning",
            op_type_id="T1",
        )
        for index in (1, 2, 3)
    ]
    plain_rows = {
        index: row(index, datetime(2026, 9, 9, 7 + index), datetime(2026, 9, 9, 8 + index)) for index in (1, 2, 3)
    }
    plain_outcome = build_freeze_window_seed(
        start_dt=datetime(2026, 9, 9, 8),
        operations=plain,
        freezable_op_ids=frozenset(op.id for op in plain),
        plan_rows=plain_rows,
        hold_window=(datetime(2026, 9, 9, 9, 30), datetime(2026, 9, 9, 10)),
    )
    assert plain_outcome.frozen_op_ids == frozenset({1, 2})


def test_point_prefix_is_held_as_a_zero_length_seed():
    """零工时点事件原安排随前缀一起保留，物化成起止相同的保留种子。"""
    from types import SimpleNamespace as Op

    ops = [
        Op(
            id=oid,
            op_code="B1-" + str(oid),
            batch_id="B1",
            seq=oid,
            piece_id=None,
            source="internal",
            op_type_name="Turning",
            op_type_id="T1",
        )
        for oid in (1, 2)
    ]
    plan_rows = {
        1: {
            "op_id": 1,
            "machine_id": "M1",
            "operator_id": "O1",
            "start_us": datetime_to_us(datetime(2026, 9, 9, 8)),
            "end_us": datetime_to_us(datetime(2026, 9, 9, 10)),
            "is_point_event": 0,
            "setup_us": 0,
            "unit_us": HOUR_US // 2,
            "quantity": 3,
        },
        2: {
            "op_id": 2,
            "machine_id": "M1",
            "operator_id": "O1",
            "start_us": datetime_to_us(datetime(2026, 9, 9, 10)),
            "end_us": datetime_to_us(datetime(2026, 9, 9, 10)),
            "is_point_event": 1,
            "setup_us": 0,
            "unit_us": 0,
            "quantity": 3,
        },
    }

    outcome = build_freeze_window_seed(
        start_dt=datetime(2026, 9, 9),
        operations=ops,
        freezable_op_ids=frozenset(op.id for op in ops),
        plan_rows=plan_rows,
        hold_window=(datetime(2026, 9, 9, 9), datetime(2026, 9, 9, 11)),
    )
    assert outcome.frozen_op_ids == frozenset({1, 2})
    interval, point = outcome.seed_results
    assert (interval["op_id"], interval["start_time"], interval["end_time"]) == (
        1,
        datetime(2026, 9, 9, 8),
        datetime(2026, 9, 9, 10),
    )
    assert (point["op_id"], point["start_time"], point["end_time"]) == (
        2,
        datetime(2026, 9, 9, 10),
        datetime(2026, 9, 9, 10),
    )


def test_merged_external_derived_seed_is_fixed_but_not_a_hold_window_member(schema_conn):
    """无不重排时段时，合并外协实际派生的兄弟工序种子由求解器固定，但不算不重排时段保留的工序。
    时段由负责关闭它的保留安排入口（``retained_arrangements``）在有上一版、不设时段时关掉。"""
    from types import SimpleNamespace as Op

    from core.services.workbench.facts.retention import RetentionSource
    from core.services.workbench.run.fixed_topology import build_retention_topology
    from core.services.workbench.run.input_external import merged_group_identity
    from core.services.workbench.run.input_runtime import retained_arrangements
    from core.services.workbench.run.preflight_facts import LivePreflightFacts
    from core.services.workbench.run.seed_preparation import prepare_seed_preparation

    completed_op = Op(
        id=10,
        op_code="B1-10",
        batch_id="B1",
        seq=10,
        piece_id=None,
        source="external",
        supplier_id="S1",
        op_type_id="T-EXT",
        op_type_name="外协",
        machine_id=None,
        operator_id=None,
    )
    sibling_op = Op(
        id=20,
        op_code="B1-20",
        batch_id="B1",
        seq=20,
        piece_id=None,
        source="external",
        supplier_id="S1",
        op_type_id="T-EXT",
        op_type_name="外协",
        machine_id=None,
        operator_id=None,
    )
    ops = [completed_op, sibling_op]
    start, end = datetime(2026, 9, 10, 8), datetime(2026, 9, 11, 8)
    with LivePreflightFacts.open(schema_conn) as facts:
        retained = retained_arrangements(
            facts=facts,
            prev_version=1,
            start_dt=start,
            operations=[sibling_op],
            execution_projections={},
            closed_out_op_ids=frozenset(),
            pinned_batch_ids=frozenset(),
            hold_window=None,
        )
    outcome = retained.freeze
    assert outcome.hold_window is None and outcome.frozen_op_ids == frozenset()

    exec_seed = {
        "op_id": 10,
        "source": "external",
        "start_time": start,
        "end_time": end,
        "machine_id": None,
        "operator_id": None,
        "seed_source": "execution_fact",
    }
    group_key = merged_group_identity("B1", None, merge_mode="merged", group_id="G1")
    topology = build_retention_topology(
        [
            {"batch_id": "B1", "sequence": 10, "op_id": 10, "operation_ref": "op-10", "predecessor_refs": ()},
            {"batch_id": "B1", "sequence": 20, "op_id": 20, "operation_ref": "op-20", "predecessor_refs": ("op-10",)},
        ],
        groups={10: group_key, 20: group_key},
    )
    prepared = prepare_seed_preparation(
        operations=ops,
        reschedulable_ops=ops,
        groups={10: group_key, 20: group_key},
        completed_ids={10},
        continuation_ids=set(),
        execution_seeds=[exec_seed],
        execution_facts={10: Op(first_actual_start=start)},
        actual_group_intervals={group_key: (start, end)},
        topology=topology,
        retained=retained,
    )
    # 求解器仍固定派生的兄弟工序 20（组实际推导种子、不再待排），它不是不重排时段保留的工序。
    assert prepared.to_schedule == []
    assert {
        row["op_id"]: (row["seed_source"], row["start_time"], row["end_time"]) for row in prepared.seed_results
    } == {
        10: ("execution_fact", start, end),
        20: ("merged_execution_group", start, end),
    }
    assert prepared.retention_source_by_op_id[20] is RetentionSource.NONE


def test_piece_freeze_closure_propagates_across_reported_common_join():
    """分件批次里已报工共同汇合点必须保留拓扑传导：30a 落入冻窗时，经过已报工 20 共同可达的 10b
    在可读区间内应一并冻结，若 10b 落在读取起点之前则整批跳过冻结。"""
    from types import SimpleNamespace as Op

    from core.services.workbench.run.input_runtime import retained_from_plan_rows

    def make_op(op_id, seq, piece_id):
        return Op(
            id=op_id,
            op_code=f"BP-{seq}-{piece_id or 'C'}",
            batch_id="BP",
            seq=seq,
            piece_id=piece_id,
            source="internal",
            op_type_name="Turning",
            op_type_id="T1",
        )

    def make_row(op_id, start, end):
        return {
            "op_id": op_id,
            "machine_id": "M1",
            "operator_id": "O1",
            "start_us": datetime_to_us(start),
            "end_us": datetime_to_us(end),
            "is_point_event": 0,
            "setup_us": 0,
            "unit_us": HOUR_US,
            "quantity": 1,
        }

    ops = [
        make_op(1, 10, "A"),
        make_op(2, 10, "B"),
        make_op(3, 20, None),
        make_op(4, 30, "A"),
        make_op(5, 30, "B"),
    ]
    op_refs = {op.id: f"op-{op.id}" for op in ops}
    projections = {
        "op-1": Op(reports=[]),
        "op-2": Op(reports=[]),
        "op-3": Op(reports=["reported"]),
        "op-4": Op(reports=[]),
        "op-5": Op(reports=[]),
    }
    base_rows = {
        1: make_row(1, datetime(2026, 9, 9, 8), datetime(2026, 9, 9, 9)),
        2: make_row(2, datetime(2026, 9, 9, 9), datetime(2026, 9, 9, 10)),
        3: make_row(3, datetime(2026, 9, 9, 10), datetime(2026, 9, 9, 11)),
        4: make_row(4, datetime(2026, 9, 9, 11), datetime(2026, 9, 9, 12)),
        5: make_row(5, datetime(2026, 9, 9, 14), datetime(2026, 9, 9, 15)),
    }
    start_dt = datetime(2026, 9, 9)
    hold = (datetime(2026, 9, 9, 11, 30), datetime(2026, 9, 9, 13))

    held = retained_from_plan_rows(
        operations=ops,
        operation_refs=op_refs,
        execution_projections=projections,
        closed_out_op_ids=frozenset(),
        pinned_batch_ids=frozenset(),
        pin_rows_by_op_id=base_rows,
        window_rows_by_op_id=base_rows,
        start_dt=start_dt,
        hold_window=hold,
    )
    assert held.freeze.frozen_op_ids == frozenset({1, 2, 4})
    assert held.freeze.skipped_batch_ids == ()

    # 10b 原安排在排产起日零点前已结束且未报工：未报工前驱缺可读槽，整批跳过冻结。
    stale_rows = {**base_rows, 2: make_row(2, datetime(2026, 9, 8, 14), datetime(2026, 9, 8, 15))}
    skipped = retained_from_plan_rows(
        operations=ops,
        operation_refs=op_refs,
        execution_projections=projections,
        closed_out_op_ids=frozenset(),
        pinned_batch_ids=frozenset(),
        pin_rows_by_op_id=stale_rows,
        window_rows_by_op_id=stale_rows,
        start_dt=start_dt,
        hold_window=hold,
    )
    assert skipped.freeze.frozen_op_ids == frozenset()
    assert skipped.freeze.skipped_batch_ids == ("BP",)


def test_unified_seed_topology_enforces_first_actual_start_and_group_attribution():
    """种子拓扑单轨化：分件与普通批次共用 RetentionTopology，校验首次实开（含暂停与续占尾段，相等合法）、
    穿透无种子中间工序、合并外协组最小种子锚点及按组实际来源归责统一错误码。"""
    from types import SimpleNamespace as Op

    import pytest

    from core.errors import AppError
    from core.services.workbench.run.fixed_topology import build_retention_topology
    from core.services.workbench.run.freeze_window import FreezeWindowOutcome
    from core.services.workbench.run.input_external import merged_group_identity
    from core.services.workbench.run.input_runtime import RetainedArrangements
    from core.services.workbench.run.seed_preparation import prepare_seed_preparation

    def op(op_id, batch_id, seq, piece_id=None, source="internal"):
        return Op(
            id=op_id,
            op_code=f"{batch_id}-{seq}",
            batch_id=batch_id,
            seq=seq,
            piece_id=piece_id,
            source=source,
            supplier_id="S1" if source == "external" else None,
            op_type_id="T1",
            op_type_name="Turning",
            machine_id="M1" if source == "internal" else None,
            operator_id="O1" if source == "internal" else None,
        )

    # 1) 完整分件图（10A/B -> 20共同 -> 30A/B）穿透无种子共同工序 + 暂停（仅首开）与续占（首开早于前道完工、尾段晚于前道完工）+ 相等边界合法。
    ops = [
        op(1, "BP", 10, "A"),
        op(2, "BP", 10, "B"),
        op(3, "BP", 20, None),
        op(4, "BP", 30, "A"),
        op(5, "BP", 30, "B"),
    ]
    topo = build_retention_topology(
        [
            {"batch_id": "BP", "sequence": 10, "op_id": 1, "operation_ref": "op-1", "predecessor_refs": ()},
            {"batch_id": "BP", "sequence": 10, "op_id": 2, "operation_ref": "op-2", "predecessor_refs": ()},
            {
                "batch_id": "BP",
                "sequence": 20,
                "op_id": 3,
                "operation_ref": "op-3",
                "predecessor_refs": ("op-1", "op-2"),
            },
            {"batch_id": "BP", "sequence": 30, "op_id": 4, "operation_ref": "op-4", "predecessor_refs": ("op-3",)},
            {"batch_id": "BP", "sequence": 30, "op_id": 5, "operation_ref": "op-5", "predecessor_refs": ("op-3",)},
        ],
        groups={},
    )
    retained_seed = {
        "op_id": 1,
        "source": "internal",
        "start_time": datetime(2026, 9, 9, 9),
        "end_time": datetime(2026, 9, 9, 11),
        "machine_id": "M1",
        "operator_id": "O1",
        "seed_source": "freeze_window",
    }
    held = RetainedArrangements(
        freeze=FreezeWindowOutcome(
            hold_window=(datetime(2026, 9, 9, 8), datetime(2026, 9, 9, 12)),
            frozen_op_ids=frozenset({1}),
            seed_results=(retained_seed,),
        )
    )
    # 暂停工序 5（30B）首开 10:00 < 前道 10A 保留完工 11:00 -> locked_predecessor_finish_conflict
    with pytest.raises(AppError) as paused_err:
        prepare_seed_preparation(
            operations=ops,
            reschedulable_ops=ops,
            groups={},
            completed_ids=set(),
            continuation_ids=set(),
            execution_seeds=[],
            execution_facts={5: Op(first_actual_start=datetime(2026, 9, 9, 10))},
            actual_group_intervals={},
            topology=topo,
            retained=held,
        )
    assert paused_err.value.details["reason"] == "locked_predecessor_finish_conflict"

    # 续占工序 5（30B）尾段 12:00-14:00，但首次实开 10:00 < 11:00 -> 同样阻断
    cont_seed = {
        "op_id": 5,
        "source": "internal",
        "start_time": datetime(2026, 9, 9, 12),
        "end_time": datetime(2026, 9, 9, 14),
        "machine_id": "M1",
        "operator_id": "O1",
        "seed_source": "execution_fact",
    }
    with pytest.raises(AppError) as cont_err:
        prepare_seed_preparation(
            operations=ops,
            reschedulable_ops=ops,
            groups={},
            completed_ids=set(),
            continuation_ids={5},
            execution_seeds=[cont_seed],
            execution_facts={5: Op(first_actual_start=datetime(2026, 9, 9, 10))},
            actual_group_intervals={},
            topology=topo,
            retained=held,
        )
    assert cont_err.value.details["reason"] == "locked_predecessor_finish_conflict"

    # 前道完工 == 后道首次实开 (11:00 == 11:00) -> 合法放行
    ok = prepare_seed_preparation(
        operations=ops,
        reschedulable_ops=ops,
        groups={},
        completed_ids=set(),
        continuation_ids=set(),
        execution_seeds=[],
        execution_facts={5: Op(first_actual_start=datetime(2026, 9, 9, 11))},
        actual_group_intervals={},
        topology=topo,
        retained=held,
    )
    assert [o.id for o in ok.to_schedule] == [2, 3, 4, 5]

    # 2) 合并外协组：派生成员 op=10 不在 completed_ids（报工在 op=20），冲突仍沿组实际来源归责为已完工前道冲突；
    #    同组保留种子与实际报工周期不一致也统一走 _validate_seed_topology 报 execution_merged_group_split（锚点取最小种子 op_id）。
    group_key = merged_group_identity("BG", None, merge_mode="merged", group_id="G1")
    g_ops = [op(10, "BG", 10, None, "external"), op(20, "BG", 20, None, "external"), op(30, "BG", 30, None, "internal")]
    g_groups = {10: group_key, 20: group_key}
    g_topo = build_retention_topology(
        [
            {"batch_id": "BG", "sequence": 10, "op_id": 10, "operation_ref": "op-10", "predecessor_refs": ()},
            {"batch_id": "BG", "sequence": 20, "op_id": 20, "operation_ref": "op-20", "predecessor_refs": ("op-10",)},
            {"batch_id": "BG", "sequence": 30, "op_id": 30, "operation_ref": "op-30", "predecessor_refs": ("op-20",)},
        ],
        groups=g_groups,
    )
    g_start, g_end = datetime(2026, 9, 9, 8), datetime(2026, 9, 9, 12)
    with pytest.raises(AppError) as derived_err:
        prepare_seed_preparation(
            operations=g_ops,
            reschedulable_ops=g_ops,
            groups=g_groups,
            completed_ids={20},
            continuation_ids=set(),
            execution_seeds=[
                {
                    "op_id": 20,
                    "source": "external",
                    "start_time": g_start,
                    "end_time": g_end,
                    "machine_id": None,
                    "operator_id": None,
                    "seed_source": "execution_fact",
                }
            ],
            execution_facts={
                20: Op(first_actual_start=g_start),
                30: Op(first_actual_start=datetime(2026, 9, 9, 11)),
            },
            actual_group_intervals={group_key: (g_start, g_end)},
            topology=g_topo,
            retained=RetainedArrangements(),
        )
    assert derived_err.value.details["reason"] == "execution_completed_downstream_before_actual_finish"
    assert derived_err.value.details["completed_op_id"] == 10

    actual_end = datetime(2026, 9, 9, 13)
    split_held = RetainedArrangements(
        freeze=FreezeWindowOutcome(
            hold_window=(datetime(2026, 9, 9, 8), datetime(2026, 9, 9, 13)),
            frozen_op_ids=frozenset({10}),
            seed_results=(
                {
                    "op_id": 10,
                    "source": "external",
                    "start_time": g_start,
                    "end_time": g_end,
                    "machine_id": None,
                    "operator_id": None,
                    "seed_source": "freeze_window",
                },
            ),
        )
    )
    with pytest.raises(AppError) as split_err:
        prepare_seed_preparation(
            operations=g_ops,
            reschedulable_ops=g_ops,
            groups=g_groups,
            completed_ids={20},
            continuation_ids=set(),
            execution_seeds=[
                {
                    "op_id": 20,
                    "source": "external",
                    "start_time": g_start,
                    "end_time": actual_end,
                    "machine_id": None,
                    "operator_id": None,
                    "seed_source": "execution_fact",
                }
            ],
            execution_facts={20: Op(first_actual_start=g_start)},
            actual_group_intervals={group_key: (g_start, actual_end)},
            topology=g_topo,
            retained=split_held,
        )
    assert split_err.value.details == {
        "reason": "execution_merged_group_split",
        "op_id": 20,
        "completed_op_id": 10,
    }
