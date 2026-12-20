"""计算入口级业务场景：有底盘时的 A/B/C 策略卡。

B 卡的急单切点与受挤老批松弛、C 卡复用与独立胜出、急单交付统计（含待料无从判定）、按急单争用资源池保留的底盘道数、A 卡
底盘原安排冲突的公开问题码与中文说明，以及撤出与删后重建批次照新批次排。底盘都经公开服务链排出并正式采用。
"""

from datetime import datetime

from core.models.duration import HOUR_US, MINUTE_US
from tests.workbench.batch_support import delete_batch, withdraw_batch
from tests.workbench.compute_business_support import (
    GLOBAL,
    INSERT_ONLY,
    RUN_NOW,
    RUSH,
    add_machine_operator,
    cards_by_role,
    compute,
    downtime,
    finish_estimate,
    material_requirement,
    pin,
    placed,
    publish_first_candidate,
    recommended,
    report,
    retained_fills,
    seed_sources,
    strategy_cards,
)
from tests.workbench.run_candidate_adoption_support import candidate_case as _candidate_case  # noqa: F401


def _arrangement(candidate):
    return {op_id: (row.machine_id, row.operator_id, row.start_time, row.end_time)
            for op_id, row in placed(candidate).items()}


def test_squeezed_old_batch_relaxes_onto_another_operator_so_the_rush_and_it_are_both_on_time(candidate_case):
    """v1 把 B1（4 小时，交期 09-09）排在 M1/O1；新特急单 R1 要 M2/O1 6 小时、同日交付。B 卡受挤老批松弛：B1 同机换人到
    M1/O2，急单与老批都按期（切点结论“松弛后可行”、来源阶段是松弛）；C 卡复用 B，推荐 B。"""
    case = candidate_case
    case.conn.execute("INSERT INTO Machines(machine_id,name,status) VALUES ('M2','设备M2','active')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO Operators(operator_id,name,status) VALUES ('O2','人员O2','active')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id,is_primary,skill_level) VALUES "
                      "('O1','M2','yes','normal'), ('O2','M1','no','normal')")
    case.conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,skills_declared) VALUES ('O2',1)")
    case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id,skill_level,is_primary) "
                      "VALUES ('O2','T1','normal','yes')")
    case.conn.execute("UPDATE Batches SET quantity=4, due_date='2026-09-09', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.conn.commit()
    publish_first_candidate(case, "relax-v1", "B1", end_date="2026-09-12")
    case.batch("R1", quantity=6, due_date="2026-09-09", priority="critical")
    rush_op = case.operation("R1", machine_id="M2", operator_id="O1", setup_us=0, unit_us=HOUR_US)
    case.config(objective="min_overdue")

    result = compute(case, "R1", end_date="2026-09-12")
    cards = cards_by_role(result)
    assert set(cards) == {INSERT_ONLY, RUSH, GLOBAL}
    info = strategy_cards(result)
    assert (info[RUSH]["cut_status"], info[RUSH]["unmet_rush_batch_ids"]) == ("relaxed_feasible", [])
    assert cards[RUSH].artifact["origin"]["phase"] == "relax"
    day = datetime(2026, 9, 9)
    assert _arrangement(cards[RUSH]) == {
        rush_op: ("M2", "O1", day.replace(hour=8), day.replace(hour=14)),
        case.op_id: ("M1", "O2", day.replace(hour=8), day.replace(hour=12))}
    assert cards[RUSH].artifact["metrics"]["overdue_count"] == 0
    assert cards[INSERT_ONLY].artifact["metrics"]["overdue_count"] == 1
    assert info[GLOBAL]["reused_from_role"] == RUSH
    assert _arrangement(cards[GLOBAL]) == _arrangement(cards[RUSH])
    assert recommended(result).strategy_role == RUSH


def test_global_reoptimize_card_wins_the_primary_objective_on_its_own(candidate_case):
    """v1 把 B1（8 小时，交期 09-12）排满 09-09 一班；新普通单 N（2 小时，交期 09-09）没有急单可保：A、B 卡都把 N 排在 B1
    之后而超期，C 卡不复用、从空硬底按优先级与交期重排让 N 先做，主目标严格更优，赢下主目标方向；推荐仍是 B 卡。"""
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=8, due_date='2026-09-12', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.conn.commit()
    publish_first_candidate(case, "replace-v1", "B1", end_date="2026-09-12")
    case.batch("N", quantity=2, due_date="2026-09-09", priority="normal")
    op_n = case.operation("N", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()

    result = compute(case, "N", end_date="2026-09-12")
    cards = cards_by_role(result)
    assert set(cards) == {INSERT_ONLY, RUSH, GLOBAL}
    info = strategy_cards(result)
    assert info[GLOBAL]["reused_from_role"] is None
    reopt = cards[GLOBAL]
    assert reopt.artifact["origin"]["phase"] == "construct"
    assert seed_sources(reopt) == {op_n: None, case.op_id: None}
    rows = placed(reopt)
    assert rows[op_n].end_time <= rows[case.op_id].start_time
    assert (reopt.artifact["metrics"]["overdue_count"], cards[RUSH].artifact["metrics"]["overdue_count"]) == (0, 1)
    primary = result.selection["primary_objective"]
    assert result.selection["objective_winners"][primary] == GLOBAL
    assert info["primary_winner_relation"] == "strictly_better"
    assert recommended(result).strategy_role == RUSH


def _piece_chain_beside_a_waiting_rush(case, arrivals):
    """分件批 BP 的 A 件整链已报完工、B 件待排；新特急单 R1（交期 09-09）第 1 道照常、第 2 道等钢材（``arrivals``）。
    返回 R1 两道工序编号。"""
    add_machine_operator(case, "M2", "O2")
    case.batch("BP", quantity=2, due_date="2026-09-12", priority="normal")
    pieces = {(piece, seq): case.operation("BP", seq=seq, piece_id=piece, op_code=f"BP-{piece}-{seq}",
                                           machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US // 2)
              for piece in ("A", "B") for seq in (10, 20)}
    case.conn.commit()
    publish_first_candidate(case, f"material-v1-{len(arrivals)}", "B1", "BP", end_date="2026-09-12")
    at = datetime(2026, 9, 9, 9, 5)
    report(case, pieces["A", 10], at=at, start="2026-09-09T08:00:00", end="2026-09-09T08:30:00", machine="M2",
           operator="O2")
    report(case, pieces["A", 20], at=at, start="2026-09-09T08:30:00", end="2026-09-09T09:00:00", machine="M2",
           operator="O2")
    case.batch("R1", quantity=3, due_date="2026-09-09", priority="critical")
    rush_ops = [case.operation("R1", seq=seq, setup_us=0, unit_us=HOUR_US // 2) for seq in (1, 2)]
    material_requirement(case, "R1", rush_ops[1], 3, arrivals)
    case.conn.commit()
    return pieces, rush_ops


def test_rush_waiting_for_material_that_arrives_late_is_a_known_unmet_rush(candidate_case):
    """R1 第 2 道的钢材 09-10 到：它排在到料之后，R1 整批有安排、交付可判定而逾期，B 卡急单未满足且不是无从判定；分件 A 件
    的完工实绩原样保留，B 件照常排入。"""
    case = candidate_case
    pieces, rush_ops = _piece_chain_beside_a_waiting_rush(case, [("2026-09-10", 3)])

    result = compute(case, "R1", start_date="2026-09-09", end_date="2026-09-12",
                     evaluated_at=datetime(2026, 9, 9, 9, 10))
    info = strategy_cards(result)[RUSH]
    assert (info["cut_status"], info["unmet_rush_batch_ids"], info["unknown_rush_batch_ids"]) == (
        "all_released_unmet", ["R1"], [])
    rush = cards_by_role(result)[RUSH]
    rows = placed(rush)
    assert rows[rush_ops[1]].start_time >= datetime(2026, 9, 10)
    assert {pieces["B", 10], pieces["B", 20], *rush_ops} <= set(rows)
    sources = seed_sources(rush)
    assert (sources[pieces["A", 10]], sources[pieces["A", 20]]) == ("execution_fact", "execution_fact")


def test_active_rush_with_an_operation_waiting_for_material_is_unknown_and_unmet(candidate_case):
    """按阶段齐套排产，R1 第 2 道的钢材一直不到：这道等料不排，R1 照常排入第 1 道，整批交付无从判定，B 卡把它同时记成急单
    未满足与无从判定，结果部分发布。"""
    case = candidate_case
    _, rush_ops = _piece_chain_beside_a_waiting_rush(case, [])

    result = compute(case, "R1", start_date="2026-09-09", end_date="2026-09-12", material_strategy="stage",
                     evaluated_at=datetime(2026, 9, 9, 9, 10))
    info = strategy_cards(result)[RUSH]
    assert (info["unmet_rush_batch_ids"], info["unknown_rush_batch_ids"]) == (["R1"], ["R1"])
    rows = placed(cards_by_role(result)[RUSH])
    assert rush_ops[0] in rows and rush_ops[1] not in rows
    assert result.state == "partial"


def _old_batches_beside_a_rush(case):
    """老批 B2 在 M1/O1 上 14 道半小时工序，老批 B3 一道半小时工序只预设 M2；返回 (B2 各道, B3 那道)。"""
    case.batch("B2", quantity=1, due_date="2026-09-25", priority="normal")
    b2_ops = [case.operation("B2", seq=seq, setup_us=0, unit_us=HOUR_US // 2) for seq in range(1, 15)]
    case.batch("B3", quantity=1, due_date="2026-09-25", priority="normal")
    b3_op = case.operation("B3", machine_id="M2", operator_id=None, setup_us=0, unit_us=HOUR_US // 2)
    return b2_ops, b3_op


def _rush_card_beside_the_chassis(case, *, evaluated_at):
    """新插入要 M1/O1 5 小时、当天交付的急单 R：A 卡原样保留使 R 超期；B 卡从晚往早找第一个让 R 按期的切点。返回 B 卡。"""
    case.batch("R", quantity=1, due_date="2026-09-09", priority="critical")
    rush_op = case.operation("R", setup_us=0, unit_us=5 * HOUR_US)
    case.conn.commit()
    result = compute(case, "R", start_date="2026-09-09", end_date="2026-09-12", evaluated_at=evaluated_at)
    cards = cards_by_role(result)
    assert cards[INSERT_ONLY].artifact["metrics"]["overdue_count"] == 1
    info = strategy_cards(result)[RUSH]
    assert (info["cut_status"], info["unmet_rush_batch_ids"]) == ("latest_feasible", [])
    assert placed(cards[RUSH])[rush_op].end_time <= datetime(2026, 9, 10)
    return cards[RUSH]


def test_pinned_rush_of_a_work_type_no_pending_operation_consumes_draws_no_cutpoint(candidate_case):
    """急单 B1 的唯一工序是 T2、不预设设备人员，正式版自动派在 M2/O2，之后整批钉死。急单争用只认本次待排工序消费的工种
    （T1）：钉死的 T2 种子不把 M2/O2 拉进争用，B 卡在 11:00 切开，保留 B2 前 6 道与 B3 共 7 道底盘。"""
    case = candidate_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling')")
    add_machine_operator(case, "M2", "O2")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T2')")
    case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id,skill_level,is_primary) "
                      "VALUES ('O2','T2','normal','no')")
    case.conn.execute("UPDATE Batches SET quantity=3, due_date='2026-09-09', priority='critical' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET op_type_id='T2', op_type_name='Milling', machine_id=NULL, "
                      "operator_id=NULL, setup_us=0, unit_us=? WHERE id=?", (25 * MINUTE_US, case.op_id))
    b2_ops, b3_op = _old_batches_beside_a_rush(case)
    case.conn.commit()
    publish_first_candidate(case, "squeeze-v1", "B1", "B2", "B3", end_date="2026-09-12")
    pin(case, "B1", key="squeeze-b1")

    rush = _rush_card_beside_the_chassis(case, evaluated_at=RUN_NOW)
    assert retained_fills(rush) == {*b2_ops[:6], b3_op}
    assert seed_sources(rush)[case.op_id] == "batch_pinned"


def test_rush_seed_presetting_only_its_operator_draws_the_operators_machine(candidate_case):
    """M2 能做 T1、T2，本次只排 T1；O3 授权 M2。急单 R0 的唯一工序只预设 O3，正式版排在 M2/O3、08:00 开工后一直开着
    （预计 09:15 完工），之后 O3 只剩 T2 技能：R0 是续占种子，经 O3 的授权把 M2 拉进全局急单争用，B3 的 09:15 多出一个
    切点，全局扫描跳过 11:00 先落 10:30，再由二阶段定向切点（narrowCuts，仅看未达急单 R 的 M1/O1）精炼回 11:00
    （first_found_seq=12），最终保留 B2 前 6 道与 B3 共 7 道底盘。"""
    case = candidate_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling')")
    add_machine_operator(case, "M2", "O2")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T2')")
    case.conn.execute("INSERT INTO Operators(operator_id,name,status) VALUES ('O3','人员O3','active')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id,is_primary,skill_level) "
                      "VALUES ('O3','M2','no','normal')")
    case.conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,skills_declared) VALUES ('O3',1)")
    case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id,skill_level,is_primary) "
                      "VALUES ('O3','T1','normal','yes'), ('O3','T2','normal','no')")
    case.batch("R0", quantity=3, due_date="2026-09-09", priority="critical")
    seed_op = case.operation("R0", machine_id=None, operator_id="O3", setup_us=0, unit_us=25 * MINUTE_US)
    b2_ops, b3_op = _old_batches_beside_a_rush(case)
    case.conn.commit()
    publish_first_candidate(case, "operator-seed-v1", "R0", "B2", "B3", end_date="2026-09-12")
    now = datetime(2026, 9, 9, 8, 10)
    report(case, seed_op, at=now, start="2026-09-09T08:00:00", end=None, machine="M2", operator="O3")
    finish_estimate(case, seed_op, at=now, finish="2026-09-09T09:15:00", key="operator-seed")
    case.conn.execute("DELETE FROM OperatorSkill WHERE operator_id='O3' AND op_type_id='T1'")
    case.conn.commit()

    rush = _rush_card_beside_the_chassis(case, evaluated_at=now)
    assert retained_fills(rush) == {*b2_ops[:6], b3_op}
    assert rush.artifact["first_found_seq"] == 12
    assert seed_sources(rush)[seed_op] == "wip_continuation"
    assert _arrangement(rush)[seed_op] == ("M2", "O3", datetime(2026, 9, 9, 8), datetime(2026, 9, 9, 9, 15))


def test_open_report_continuation_keeps_its_single_tail_and_blocks_the_successors_original_arrangement(candidate_case):
    """B1 第 1 道 08:00 开工的报工一直开着（没有闭合的历史段），登记预计 14:00 完工：续占种子原样保留 08:00～14:00 这一段；
    第 2 道的底盘原安排（08:45 开工）早于它的预计完工，A 卡以“前道完工冲突”不可用，中文说明点出前道与预计完工；其余卡把
    第 2 道排在 14:00 之后。"""
    case = candidate_case
    op2 = case.operation("B1", seq=2, setup_us=0, unit_us=HOUR_US // 2)
    case.conn.commit()
    publish_first_candidate(case, "tail-v1", "B1", end_date="2026-09-12")
    now = datetime(2026, 9, 9, 9, 10)
    report(case, case.op_id, at=now, start="2026-09-09T08:00:00", end=None, quantity=1)
    finish_estimate(case, case.op_id, at=now, finish="2026-09-09T14:00:00", key="tail-op1")
    case.conn.commit()

    result = compute(case, "B1", start_date="2026-09-09", end_date="2026-09-12", evaluated_at=now)
    insert_only = strategy_cards(result)[INSERT_ONLY]
    assert insert_only["available"] is False
    (conflict,) = insert_only["conflicts"]
    assert (conflict["code"], conflict["operation_code"]) == ("locked_predecessor_finish_conflict", "B1-2")
    assert "同批前道第 1 道（Turning）正在加工，预计 2026-09-09 14:00:00 才完工，晚于这个安排的开工" in conflict["message"]
    selected = recommended(result)
    assert seed_sources(selected) == {case.op_id: "wip_continuation", op2: None}
    rows = placed(selected)
    assert (rows[case.op_id].start_time, rows[case.op_id].end_time) == (datetime(2026, 9, 9, 8), datetime(2026, 9, 9, 14))
    assert rows[op2].start_time >= rows[case.op_id].end_time


def test_insert_only_card_reports_every_kind_of_broken_original_arrangement(candidate_case):
    """正式版排了 B1～B5 之后现场变了：B1 第 1 道实际 09:10 才完工（晚于第 2 道原定开工）；M2 08:30～10:00 停机压住 B2；
    O3 失去 T1 资格；B5 提前在 M4 上开工压住 B4。A 卡不可用，逐条报出前道完工、停机、资质缺口与执行实占重叠，各带中文说明；
    其余卡照常推荐。"""
    case = candidate_case
    for index in (2, 3, 4):
        add_machine_operator(case, f"M{index}", f"O{index}")
    case.conn.execute("INSERT INTO Operators(operator_id,name,status) VALUES ('O3B','人员O3B','active')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id,is_primary,skill_level) "
                      "VALUES ('O3B','M3','no','normal')")
    case.conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,skills_declared) VALUES ('O3B',1)")
    case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id,skill_level,is_primary) "
                      "VALUES ('O3B','T1','normal','yes')")
    case.operation("B1", seq=2, setup_us=0, unit_us=HOUR_US // 2)
    placed_ops = {}
    for code, machine, operator in (("B2", "M2", "O2"), ("B3", "M3", "O3"), ("B4", "M4", "O4"), ("B5", "M4", "O4")):
        case.batch(code, quantity=1, due_date="2026-09-12", priority="normal")
        placed_ops[code] = case.operation(code, machine_id=machine, operator_id=operator, setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    publish_first_candidate(case, "fills-v1", "B1", "B2", "B3", "B4", "B5", end_date="2026-09-12")
    now = datetime(2026, 9, 9, 9, 40)
    report(case, case.op_id, at=now, start="2026-09-09T08:00:00", end="2026-09-09T09:10:00", quantity=3)
    report(case, placed_ops["B5"], at=now, start="2026-09-09T08:30:00", end="2026-09-09T09:30:00", machine="M4",
           operator="O4")
    downtime(case, "M2", datetime(2026, 9, 9, 8, 30), datetime(2026, 9, 9, 10))
    case.conn.execute("DELETE FROM OperatorSkill WHERE operator_id='O3'")
    case.conn.commit()

    result = compute(case, "B1", "B2", "B3", "B4", "B5", start_date="2026-09-09", end_date="2026-09-12",
                     evaluated_at=now)
    insert_only = strategy_cards(result)[INSERT_ONLY]
    assert insert_only["available"] is False
    # 公开冲突按协议先 S0（种子判定，按底盘原安排 (开始, 工序主键)：B2-1、B3-1 都在 08:00 开工，B1-2 在 08:45），再 S1。
    assert [item["operation_code"] for item in insert_only["conflicts"]] == ["B2-1", "B3-1", "B1-2", "B4-1"]
    conflicts = {item["operation_code"]: item for item in insert_only["conflicts"]}
    assert {code: item["code"] for code, item in conflicts.items()} == {
        "B1-2": "locked_predecessor_finish_conflict", "B2-1": "locked_downtime_conflict",
        "B3-1": "locked_resource_invalid", "B4-1": "locked_execution_resource_overlap"}
    expected = {
        "B1-2": "同批前道第 1 道（Turning）实际 2026-09-09 09:10:00 才完工，晚于这个安排的开工",
        "B2-1": "这台设备在 2026-09-09 08:30:00 至 2026-09-09 10:00:00 有停机",
        "B3-1": "用的是设备 M3、人员 O3，但人员没有这个工种的资格",
        "B4-1": "与设备 M4在 2026-09-09 08:30:00 至 2026-09-09 09:30:00 的实际占用重叠",
    }
    assert all(text in conflicts[code]["message"] for code, text in expected.items())
    assert recommended(result).strategy_role == RUSH


def test_withdrawn_and_rebuilt_batches_beside_the_active_chassis_are_scheduled_as_new(candidate_case):
    """正式版排了 B1、B2、B3；之后 B1 从正式版撤出（这次再勾上），B3 撤出、删除后用同一批号重建。只有仍在底盘里的 B2 沿用
    原安排；B1 与重建的 B3 都不在底盘里，三张卡都照新批次排。"""
    case = candidate_case
    case.batch("B2", quantity=2, due_date="2026-09-12", priority="normal")
    op_b2 = case.operation("B2", setup_us=0, unit_us=HOUR_US)
    case.batch("B3", quantity=2, due_date="2026-09-12", priority="normal")
    case.operation("B3", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    publish_first_candidate(case, "rebuilt-v1", "B1", "B2", "B3", end_date="2026-09-12")
    withdraw_batch(case.conn, "B1")
    withdraw_batch(case.conn, "B3")
    delete_batch(case.conn, "B3")
    case.batch("B3", quantity=2, due_date="2026-09-12", priority="normal")
    rebuilt = case.operation("B3", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()

    result = compute(case, "B1", "B2", "B3", end_date="2026-09-12")
    cards = cards_by_role(result)
    assert set(cards) == {INSERT_ONLY, RUSH, GLOBAL}
    assert all(seed_sources(card) == {op_b2: "baseline_fill", case.op_id: None, rebuilt: None}
               for card in cards.values())
