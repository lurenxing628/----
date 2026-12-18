"""计算入口级业务场景：三项结果相关发布复核（空方案、零工时定额非零、前道受固定后继阻断）、纯保留种子的合法发布与合并外协
组实绩周期优先。

整轮没有可发布候选时，计算入口按最后一张带拒绝行的卡交出业务拒绝（公开码、中文文案与明细）；有可发布候选时只读候选、
选择结果与保存的优化过程。数据都经公开写入口造出，计算走 worker 同一条受理归档链与真实 aps-solver。
"""

from datetime import datetime

import pytest

from core.models.duration import HOUR_US
from tests.workbench.compute_business_support import (
    GLOBAL,
    INSERT_ONLY,
    RUSH,
    add_machine_operator,
    cards_by_role,
    compute,
    downtime,
    failures,
    finish_estimate,
    inactive_shift_operator,
    pause,
    pin,
    placed,
    publish_first_candidate,
    recommended,
    rejected,
    report,
    seed_sources,
    strategy_cards,
)
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.run_candidate_adoption_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.test_preflight_held_arrangements import _merged_external_batch

_WINDOW_EXCEEDED = "本次排产在当前排产日期范围内未能排入任何工序，系统没有写入新排产。请延长排产结束日期后重试。"
_POINT_DURATION_NONZERO = "这道工序有实际工时，不是零工时工序。"


def test_predecessor_blocked_by_its_fixed_successor_rejects_the_run_naming_both_operations(candidate_case):
    """在用正式版 B1 第 2 道 08:30:20 首实开、预计续占到 14:00，M1 08:00～12:00 停机使第 1 道赶不到它之前：三张卡都发布不了，
    整轮以“前道受固定后继阻断”拒绝，文案点名批次、两道工序与后继精确到秒的实际开工，明细带前道、批次与后继工序。"""
    case = candidate_case
    add_machine_operator(case, "M2", "O2")
    case.conn.execute("UPDATE Batches SET quantity=2, due_date='2026-09-12', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=1800000000 WHERE id=?", (case.op_id,))
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US // 2)
    case.conn.commit()
    publish_first_candidate(case, "blocked-v1", "B1", end_date="2026-09-12")
    now = datetime(2026, 9, 9, 9, 10)
    report(case, op2, at=now, start="2026-09-09T08:30:20", end="2026-09-09T09:00:00", machine="M2", operator="O2",
           hours=0.25)
    finish_estimate(case, op2, at=now, finish="2026-09-09T14:00:00", key="blocked-op2")
    downtime(case, "M1", datetime(2026, 9, 9, 8), datetime(2026, 9, 9, 12))
    case.conn.commit()

    error = rejected(case, "B1", start_date="2026-09-09", end_date="2026-09-12", evaluated_at=now)
    message = ("批次 B1 第 1 道（Turning）在本次待排范围内，但受同批固定后道第 2 道（Turning，已在 2026-09-09 08:30:20 实际"
               "开工）的时间上限及班表、停机或资源限制影响未能排入，结果没有保存。请到现场记录补录前道实际报工、更正或撤销误登记"
               "的后道报工，或调整排产开始日期/保留约束。")
    assert (error.code, str(error)) == ("candidate_predecessor_blocked_by_fixed_successor", message)
    assert error.issues == [{"code": error.code, "message": message, "op_id": case.op_id, "batch_id": "B1",
                             "successor_op_id": op2}]


def _zero_remainder(case, *, piece: bool) -> int:
    """在用正式版里 B2 的工序（分件时是 A 件那道）暂停时已报满目标数量、报工却没有完工时刻：余量为 0 而原定额非零。"""
    case.batch("B2", quantity=2 if piece else 3, due_date="2026-09-12", priority="normal")
    if piece:
        target = case.operation("B2", piece_id="A", op_code="B2-A-1")
        case.operation("B2", piece_id="B", op_code="B2-B-1")
    else:
        target = case.operation("B2")
    case.conn.commit()
    publish_first_candidate(case, f"zero-v1-{piece}", "B1", "B2", end_date="2026-09-12")
    at = datetime(2026, 9, 9, 9, 5)
    report(case, target, at=at, start="2026-09-09T08:45:00", end=None, quantity=1 if piece else 3)
    pause(case, target, at=at, key=f"zero-{piece}")
    case.conn.commit()
    return target


@pytest.mark.parametrize("piece", (False, True), ids=("ordinary", "piece"))
def test_zero_remainder_operation_placed_as_a_point_rejects_the_run(candidate_case, piece):
    """余量为 0 而原定额非零的自制工序一旦排成零时长点，普通与分件模式都以零工时拒绝整轮。"""
    case = candidate_case
    _zero_remainder(case, piece=piece)

    error = rejected(case, "B1", "B2", start_date="2026-09-09", end_date="2026-09-12",
                     evaluated_at=datetime(2026, 9, 9, 9, 10))
    assert (error.code, str(error)) == ("point_duration_nonzero", _POINT_DURATION_NONZERO)
    assert error.issues == [{"code": "point_duration_nonzero", "message": _POINT_DURATION_NONZERO}]


def test_zero_remainder_operation_left_unplaced_lets_the_other_batches_publish_partially(candidate_case):
    """同一种余量为 0 的暂停工序是 B2 第 2 道：它在 08:30 首实开，M1 停机使第 1 道赶不到它之前，两道都排不进。没有排成零
    时长点就不触发零工时拒绝，B1 照常排入，结果部分发布，B2 两道都留在失败明细里。"""
    case = candidate_case
    add_machine_operator(case, "M2", "O2")
    case.batch("B2", quantity=3, due_date="2026-09-12", priority="normal")
    first = case.operation("B2", seq=1, setup_us=0, unit_us=HOUR_US // 2)
    second = case.operation("B2", seq=2, machine_id="M2", operator_id="O2")
    case.conn.commit()
    publish_first_candidate(case, "zero-unplaced-v1", "B1", "B2", end_date="2026-09-12")
    at = datetime(2026, 9, 9, 9, 5)
    report(case, second, at=at, start="2026-09-09T08:30:00", end=None, quantity=3, machine="M2", operator="O2")
    pause(case, second, at=at, key="zero-unplaced")
    downtime(case, "M1", datetime(2026, 9, 9, 8), datetime(2026, 9, 9, 12))
    case.conn.commit()

    result = compute(case, "B1", "B2", start_date="2026-09-09", end_date="2026-09-12",
                     evaluated_at=datetime(2026, 9, 9, 9, 10))
    assert result.state == "partial"
    selected = recommended(result)
    assert set(placed(selected)) == {case.op_id}
    assert {op_id: detail["code"] for op_id, detail in failures(selected).items()} == {
        first: "fixed_successor_deadline_exceeded", second: "predecessor_excluded"}


@pytest.mark.parametrize("chassis", (False, True), ids=("free", "chassis"))
def test_window_too_short_for_any_operation_rejects_the_run_as_window_exceeded(candidate_case, chassis):
    """B1 唯一工序要 30 小时，排产窗口只有 09-10 一天（8 小时班）：一道也排不进，空方案以“超出排产窗口”拒绝整轮；有底盘时
    v1 的原安排早于起日，A 卡也用不了，同样整轮拒绝。"""
    case = candidate_case
    if chassis:
        publish_first_candidate(case, "window-v1", "B1", end_date="2026-09-12")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=? WHERE id=?", (10 * HOUR_US, case.op_id))
    case.conn.commit()

    error = rejected(case, "B1", start_date="2026-09-10", end_date="2026-09-10", evaluated_at=datetime(2026, 9, 10, 7))
    assert (error.code, str(error)) == ("schedule_window_exceeded", _WINDOW_EXCEEDED)
    assert error.issues == [{"code": "schedule_window_exceeded", "message": _WINDOW_EXCEEDED}]


@pytest.mark.parametrize("beside", (False, True), ids=("alone", "beside_b1"))
def test_operations_excluded_before_solving_have_no_working_time(candidate_case, beside):
    """B9 第 1 道固定给班次已停用、没有个人日历的人员，第 2 道随之在求解前隔离：只排 B9 时整轮以“没有可用工作班段”拒绝；
    和 B1 一起排时 B1 照常排入，B9 两道带着隔离原因留在失败明细里。"""
    case = candidate_case
    inactive_shift_operator(case, "O9", profile_id="SP-INACTIVE-O9")
    case.batch("B9", quantity=1, due_date="2026-09-12", priority="normal")
    first = case.operation("B9", seq=1, operator_id="O9", setup_us=0, unit_us=2 * HOUR_US)
    second = case.operation("B9", seq=2, setup_us=0, unit_us=HOUR_US)
    case.conn.commit()

    if not beside:
        error = rejected(case, "B9", end_date="2026-09-12")
        assert error.code == "calendar_no_working_time"
        assert str(error).startswith("本次排产所选工序在当前班表视界内没有可用工作班段")
        assert [item["code"] for item in error.issues] == ["calendar_no_working_time"]
        return
    result = compute(case, "B1", "B9", end_date="2026-09-12")
    assert result.state == "partial"
    selected = recommended(result)
    assert set(placed(selected)) == {case.op_id}
    details = failures(selected)
    assert {op_id: detail["code"] for op_id, detail in details.items()} == {
        first: "calendar_no_working_time", second: "predecessor_excluded"}
    assert details[second]["failed_op_code"] == "B9-1"


def _pin_whole_chassis(case) -> int:
    """正式版排了 B1 与 B2（1 小时），两批都钉死：没有待排工序，只有钉死的保留种子；返回 B2 的工序编号。"""
    case.batch("B2", quantity=2, due_date="2026-09-12", priority="normal")
    op_b2 = case.operation("B2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    publish_first_candidate(case, "seeds-v1", "B1", "B2", end_date="2026-09-12")
    pin(case, "B1", key="seeds-b1")
    pin(case, "B2", key="seeds-b2")
    return op_b2


@pytest.mark.parametrize("algo_mode", ("greedy", "improve"))
def test_pinned_chassis_with_nothing_to_schedule_publishes_only_its_retained_seeds(candidate_case, algo_mode):
    """正式版 B1、B2 都钉死后重排：只有保留种子的方案不是空方案，三张卡都发布、都原样带着两道钉死工序、没有新排行；B 卡没有
    急单，直接复用 A。改进模式的过程只记 A 卡单趟与 C 卡零待排的一次构造，都在主方向；两个辅方向不适用，没有复用，停止原因
    是搜索穷尽。"""
    case = candidate_case
    op_b2 = _pin_whole_chassis(case)
    case.config(algo_mode=algo_mode)

    result = compute(case, "B1", "B2", end_date="2026-09-12")
    cards = cards_by_role(result)
    assert set(cards) == {INSERT_ONLY, RUSH, GLOBAL}
    assert all(seed_sources(card) == {case.op_id: "batch_pinned", op_b2: "batch_pinned"} for card in cards.values())
    info = strategy_cards(result)
    assert (info[RUSH]["cut_status"], info[RUSH]["reused_from_role"]) == ("no_rush_reused_insert_only", INSERT_ONLY)
    assert result.state == "complete"
    process = result.process
    if algo_mode == "greedy":
        assert process["stop_reason"] == "greedy_single_construction"
        return
    assert (process["stop_reason"], process["consumed_decodes"], process["reused_decodes"]) == (
        "search_exhausted", 2, 0)
    primary, *auxiliary = process["target_objectives"]
    targets = process["targets"]
    assert (targets[primary]["objective_status"], targets[primary]["consumed_decodes"]) == ("searched", 2)
    assert [(stage["phase"], stage["decodes"]) for stage in targets[primary]["stages"]] == [
        ("insert_only", 1), ("construct", 1)]
    assert [(targets[name]["objective_status"], targets[name]["consumed_decodes"]) for name in auxiliary] == [
        ("not_applicable", 0)] * 2


def test_merged_external_member_pinned_before_the_start_keeps_the_group_cycle(candidate_case):
    """合并外协组第 10 道报完工、批次钉死，起日 09-10：第 20 道按整组实绩周期派生（09-08 10:00 起，早于起日）。组实绩周期
    优先于钉死，豁免起日检查：预检放行，三张卡都原样带着两道发布，第 20 道的区间来源是组实绩派生；A 卡照样能正式采用。"""
    case = candidate_case
    first, second = _merged_external_batch(case)
    publish_official_plan(case.conn, 1, [
        {"op_id": op_id, "machine_id": None, "operator_id": None,
         "start_time": "2026-09-08T10:00:00", "end_time": "2026-09-10T10:00:00"} for op_id in (first, second)])
    case.conn.commit()
    reported = case.command("create", case.task(1, first), case.external_values(
        1, actual_start="2026-09-08T10:00:00", actual_end="2026-09-10T10:00:00"))
    assert reported["result"] == "committed", reported
    pin(case, "EXT", key="merged-group")
    window = dict(start_date="2026-09-10", end_date="2026-09-20", hold_window=None,
                  evaluated_at=datetime(2026, 9, 10, 12))

    result = compute(case, "EXT", **window)
    cards = cards_by_role(result)
    assert set(cards) == {INSERT_ONLY, RUSH, GLOBAL}
    cycle = (datetime(2026, 9, 8, 10), datetime(2026, 9, 10, 10))
    for card in cards.values():
        rows = placed(card)
        assert set(rows) == {first, second}
        assert all((row.start_time, row.end_time) == cycle for row in rows.values())
        assert {op_id: card.business.basis_kind_by_op_id[op_id] for op_id in rows} == {
            first: "execution_seed", second: "group_actual_derived"}
    publish_first_candidate(case, "merged-adopt", "EXT", **window)
