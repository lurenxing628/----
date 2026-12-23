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
        reschedulable_operations=ops,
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
    outcome = build_freeze_window_seed(
        start_dt=datetime(2026, 9, 9, 8),
        reschedulable_operations=ops,
        plan_rows=plan_rows,
        hold_window=(datetime(2026, 9, 9, 10), datetime(2026, 9, 9, 12)),
    )
    assert outcome.frozen_op_ids == frozenset({1, 2, 3})
    assert outcome.skipped_batch_ids == ()
    assert [item["op_id"] for item in outcome.seed_results] == [1, 2, 3]

    # 窗口有效但没有任何重叠预约（仅有窗口前的历史可读行 / 或基准无行）：不冻任何工序并保留 hold_window。
    no_window_match = build_freeze_window_seed(
        start_dt=datetime(2026, 9, 9, 8),
        reschedulable_operations=ops,
        plan_rows={1: plan_rows[1]},
        hold_window=(datetime(2026, 9, 9, 10), datetime(2026, 9, 9, 12)),
    )
    assert no_window_match.hold_window == (datetime(2026, 9, 9, 10), datetime(2026, 9, 9, 12))
    assert no_window_match.frozen_op_ids == frozenset()

    no_rows_outcome = build_freeze_window_seed(
        start_dt=datetime(2026, 9, 9, 8),
        reschedulable_operations=ops,
        plan_rows={},
        hold_window=(datetime(2026, 9, 9, 10), datetime(2026, 9, 9, 12)),
    )
    assert no_rows_outcome.hold_window == (datetime(2026, 9, 9, 10), datetime(2026, 9, 9, 12))
    assert no_rows_outcome.frozen_op_ids == frozenset()

    # 时段盖住各件汇合后的共同工序时，两件的前道与共同工序都算前缀。
    common = build_freeze_window_seed(
        start_dt=datetime(2026, 9, 9, 8),
        reschedulable_operations=ops,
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
        reschedulable_operations=plain,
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
        reschedulable_operations=ops,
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
    prepared = prepare_seed_preparation(
        operations=ops,
        reschedulable_ops=ops,
        groups={10: group_key, 20: group_key},
        completed_ids={10},
        continuation_ids=set(),
        execution_seeds=[exec_seed],
        execution_facts={10: Op(first_actual_start=start)},
        actual_group_intervals={group_key: (start, end)},
        piece_scope=None,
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
