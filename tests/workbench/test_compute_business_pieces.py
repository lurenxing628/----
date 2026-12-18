"""计算入口级业务场景：分件与等料。

分件 DAG 与暂停后道混排、分件汇合不早于两件都完工、求解请求帧照实带配置的派工方式而只有活跃分件批让内核改按分件图派工，
以及按阶段齐套等料跳过的单道外协。数据都经公开写入口造出，计算走 worker 同一条受理归档链与真实 aps-solver。
"""

from datetime import datetime

import pytest

from core.infrastructure import wire_codec
from core.models.duration import HOUR_US
from core.services.workbench.run import compute as compute_module
from core.services.workbench.run.solve_wire import encode_solve_request
from tests.workbench.compute_business_support import (
    RUN_NOW,
    add_machine_operator,
    compute,
    downtime,
    failures,
    material_requirement,
    pause,
    placed,
    publish_first_candidate,
    recommended,
    report,
)
from tests.workbench.run_candidate_adoption_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.trial_adoption_support import external_operation


def test_paused_successor_leaves_its_chain_unscheduled_beside_a_piece_dag(candidate_case):
    """在用正式版 B1 第 2 道 08:30 首实开后登记暂停，M1 停机使第 1 道赶不到它之前；同时勾选普通批 B0 与分件批 BP（A/B
    两件各两道）：B0 与 BP 全部排入，分件按件内前后道排；B1 整链未排，第 1 道因固定后道截止在求解前隔离，第 2 道随之隔离。"""
    case = candidate_case
    add_machine_operator(case, "M2", "O2")
    case.conn.execute("UPDATE Batches SET quantity=2, due_date='2026-09-12', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=1800000000 WHERE id=?", (case.op_id,))
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US // 2)
    case.conn.commit()
    publish_first_candidate(case, "paused-v1", "B1", end_date="2026-09-12")
    at = datetime(2026, 9, 9, 9, 5)
    report(case, op2, at=at, start="2026-09-09T08:30:00", end="2026-09-09T09:00:00", machine="M2", operator="O2")
    pause(case, op2, at=at, key="paused-op2")
    downtime(case, "M1", datetime(2026, 9, 9, 8), datetime(2026, 9, 9, 12))
    case.batch("B0", quantity=2, due_date="2026-09-12", priority="normal")
    op_b0 = case.operation("B0", setup_us=0, unit_us=HOUR_US // 2)
    case.batch("BP", quantity=2, due_date="2026-09-12", priority="normal")
    pieces = {(piece, seq): case.operation("BP", seq=seq, piece_id=piece, op_code=f"BP-{piece}-{seq}",
                                           machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US // 2)
              for piece in ("A", "B") for seq in (10, 20)}
    case.conn.commit()

    result = compute(case, "B0", "BP", start_date="2026-09-09", end_date="2026-09-12",
                     evaluated_at=datetime(2026, 9, 9, 9, 10))
    assert result.state == "partial"
    selected = recommended(result)
    rows = placed(selected)
    assert set(rows) == {op_b0, *pieces.values()}
    assert all(rows[pieces[piece, 10]].end_time <= rows[pieces[piece, 20]].start_time for piece in ("A", "B"))
    details = failures(selected)
    assert {op_id: detail["code"] for op_id, detail in details.items()} == {
        case.op_id: "fixed_successor_deadline_exceeded", op2: "predecessor_excluded"}
    assert details[case.op_id]["deadline"] == "2026-09-09 08:30"


def test_piece_branches_join_no_earlier_than_both_pieces_finish(candidate_case):
    """分件批 BP 的 A、B 两件第 10 道分在 M1、M2 上并行，第 20 道是不分件的共同工序：它排在两件第 10 道都完工之后。"""
    case = candidate_case
    add_machine_operator(case, "M2", "O2")
    case.batch("BP", quantity=2, due_date="2026-09-12", priority="normal")
    branches = [case.operation("BP", seq=10, piece_id=piece, op_code=f"BP-{piece}-10", machine_id=machine,
                               operator_id=operator, setup_us=0, unit_us=HOUR_US)
                for piece, machine, operator in (("A", "M1", "O1"), ("B", "M2", "O2"))]
    join = case.operation("BP", seq=20, op_code="BP-20", setup_us=0, unit_us=HOUR_US // 2)
    case.conn.commit()

    result = compute(case, "BP", end_date="2026-09-12")
    (only,) = result.candidates
    rows = placed(only)
    assert set(rows) == {*branches, join}
    assert (rows[branches[0]].machine_id, rows[branches[1]].machine_id) == ("M1", "M2")
    assert rows[join].start_time >= max(rows[op_id].end_time for op_id in branches)
    assert result.state == "complete"


@pytest.mark.parametrize("piece_batch", ("plain", "active", "closed_out", "waiting_material"))
def test_only_an_active_piece_batch_switches_batch_order_dispatch_to_the_piece_graph(
        candidate_case, piece_batch, monkeypatch):
    """``batch_order`` 派工、不开工艺图时同选 B1 与普通批 B2：求解请求帧照实带配置的批次序派工，实际派工方式由内核回报的
    候选来源决定。B1 不分件时整轮按批次序派工全部排入；B1 是活跃分件批时整轮按分件图派工；B1 是整批已结案或整批待料的
    分件批时，B2 照常按批次序派工排入，不被分件批误切成分件图派工，B1 一道都不排。"""
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=2 WHERE batch_id='B1'")
    case.batch("B2", quantity=2, due_date="2026-09-25", priority="normal")
    b2_ops = [case.operation("B2", seq=seq) for seq in (1, 2)]
    if piece_batch == "closed_out":
        case.conn.execute("UPDATE BatchOperations SET seq=10, piece_id='A', op_code='B1-A-10' WHERE id=?",
                          (case.op_id,))
        b1_ops = [case.op_id, case.operation("B1", seq=10, piece_id="B", op_code="B1-B-10")]
    elif piece_batch == "plain":
        b1_ops = [case.op_id, case.operation("B1", seq=2)]
    else:
        case.conn.execute("UPDATE BatchOperations SET seq=10 WHERE id=?", (case.op_id,))
        b1_ops = [case.op_id, *(case.operation("B1", seq=20, piece_id=piece, op_code=f"B1-{piece}-20")
                               for piece in ("A", "B"))]
    case.conn.commit()
    case.config(dispatch_mode="batch_order", graph_analysis_mode="off")
    evaluated_at, settings = RUN_NOW, {}
    if piece_batch == "closed_out":
        publish_first_candidate(case, "closed-piece-v1", "B1", "B2")
        at = datetime(2026, 9, 9, 12)
        for hour, op_id in zip((8, 9), b1_ops):
            report(case, op_id, at=at, start=f"2026-09-09T{hour:02d}:00:00", end=f"2026-09-09T{hour:02d}:30:00")
        evaluated_at, settings = datetime(2026, 9, 10, 7), {"start_date": "2026-09-10"}
    elif piece_batch == "waiting_material":
        material_requirement(case, "B1", case.op_id, 2, [])
        settings = {"material_strategy": "stage"}
    frames = []

    def recording_encode(business):
        encoded = encode_solve_request(business)
        frames.append(encoded.request.dispatch_mode)
        return encoded

    monkeypatch.setattr(compute_module, "encode_solve_request", recording_encode)
    result = compute(case, "B1", "B2", evaluated_at=evaluated_at, **settings)

    assert frames == [wire_codec.SOLVE_DISPATCH_BATCH_ORDER]
    assert result.candidates
    expected = ("sgs", "sgs") if piece_batch == "active" else ("batch_order", "batch_order")
    assert all((candidate.artifact["dispatch_mode"], candidate.artifact["origin"]["dispatch_mode"]) == expected
               for candidate in result.candidates)
    scheduled = set(placed(recommended(result)))
    assert scheduled == ({*b1_ops, *b2_ops} if piece_batch in ("plain", "active") else set(b2_ops))


def test_single_external_waiting_for_its_stage_material_is_skipped_while_the_rest_is_scheduled(candidate_case):
    """按阶段齐套排产：B1 第 2 道单道外协（两天周期）登记的物料一直不到，等料跳过、不进失败明细；B1 第 1 道与 B2 照常
    排入，结果部分发布。"""
    case = candidate_case
    external = external_operation(case)
    material_requirement(case, "B1", external, 3, [])
    case.batch("B2", quantity=2, due_date="2026-09-12", priority="normal")
    op_b2 = case.operation("B2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()

    result = compute(case, "B1", "B2", end_date="2026-09-12", material_strategy="stage")
    (only,) = result.candidates
    assert set(placed(only)) == {case.op_id, op_b2}
    assert failures(only) == {}
    assert result.state == "partial"
