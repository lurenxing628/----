"""排产检查核对不重排时段里要原样保留的原安排：资格、齐套、到料或日历对不上时，报一条工序级阻断。"""

from datetime import date, datetime

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_batch_material import normalize_material_changes
from core.services.scheduler.template_lineage import TemplateCopyTarget, TemplateLineageWriter
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.run.preflight import PreflightService
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.run_compute_support import run_case as run_case  # noqa: F401

HOLD = {"start": "2026-09-09T00:00:00", "end": "2026-09-10T00:00:00"}
UNPROVEN = ("，但按现在的工作日历或外协周期算不出这道工序的完工时间。排产会原样保留这个安排，排出的方案都不能采用。"
            "请核对相关的工作日历、个人日历、班次或外协周期，或到排产检查把不重排时段改短或不设。")


def _held_blockers(case, *batch_ids):
    data = PreflightService(case.conn).evaluate_input(
        case.settings(*batch_ids, hold_window=HOLD),
        material_day=date.today().isoformat(),
        evaluated_at=datetime(2026, 9, 10, 12),
    ).data
    return data["blockers"], data


def _operation_ref(data, sequence):
    return next(task["operation_ref"] for task in data["tasks"] if (task["batch_id"], task["sequence"]) == ("B1", sequence))


def test_held_arrangement_whose_operator_never_works_is_one_calendar_unproven_blocker(run_case):
    case = run_case
    publish_official_plan(case.conn, 1, [{"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
                                          "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T08:45:00"}])
    case.conn.commit()
    blockers, data = _held_blockers(case)
    assert blockers == []
    # 人员换到只有休息日的班次：往后 10 年都没有允许这个优先级的班段。
    case.conn.execute("INSERT INTO WorkbenchShiftProfiles(profile_id,name,anchor_date,cycle_days) "
                      "VALUES ('REST','Rest','2026-09-01',1)")
    case.conn.execute("INSERT INTO WorkbenchShiftPatternDays(profile_id,day_offset,is_rest,periods_json) "
                      "VALUES ('REST',0,1,'[]')")
    case.conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,shift_profile_id) VALUES ('O1','REST')")
    case.conn.commit()
    blockers, data = _held_blockers(case)
    assert [(row["code"], row["operation_ref"], row["batch_id"]) for row in blockers] == [
        ("locked_calendar_unproven", _operation_ref(data, 1), "B1")]
    assert blockers[0]["message"] == ("这道工序在正式计划里排在 2026-09-09 08:00:00 至 2026-09-09 08:45:00，"
                                      "因不重排时段（2026-09-09 00:00 至 2026-09-10 00:00）保持原安排" + UNPROVEN)


def test_held_point_arrangement_stays_while_hours_are_zero_and_conflicts_once_the_operation_has_hours(run_case):
    """零工时保留安排与采用同口径：工时为零时这一刻本身成立就原样保留；工序改出工时后报零工时冲突。"""
    case = run_case
    case.conn.execute("UPDATE BatchOperations SET unit_hours=0 WHERE id=?", (case.op_id,))
    publish_official_plan(case.conn, 1, [{"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
                                          "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T08:00:00"}])
    case.conn.commit()
    blockers, data = _held_blockers(case)
    assert blockers == []
    case.conn.execute("UPDATE BatchOperations SET unit_hours=0.25 WHERE id=?", (case.op_id,))
    case.conn.commit()
    blockers, data = _held_blockers(case)
    assert [(row["code"], row["operation_ref"]) for row in blockers] == [("locked_point_conflict", _operation_ref(data, 1))]
    assert "原安排是开工即完工的零工时安排，但这道工序现在有工时，不再是零工时工序。" in blockers[0]["message"]


HELD = ("这道工序在正式计划里排在 2026-09-09 08:00:00 至 2026-09-09 08:45:00，"
        "因不重排时段（2026-09-09 00:00 至 2026-09-10 00:00）保持原安排")
KEEP = "排产会原样保留这个安排，排出的方案都不能采用。"
SHORTEN = "，或到排产检查把不重排时段改短或不设。"


def _publish_held(case, machine_id="M1", operator_id="O1"):
    publish_official_plan(case.conn, 1, [{"op_id": case.op_id, "machine_id": machine_id, "operator_id": operator_id,
                                          "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T08:45:00"}])
    case.conn.commit()


def test_held_arrangement_on_an_unauthorized_operator_names_the_missing_authorization(run_case):
    """保留安排用的是计划行自己的设备人员：工序资料里的人员有授权，计划行上的人员没有，照样报资源阻断。"""
    case = run_case
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Mill')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Second')")
    _publish_held(case, "M2", "O2")
    blockers, data = _held_blockers(case)
    assert [(row["code"], row["operation_ref"]) for row in blockers] == [("locked_resource_invalid", _operation_ref(data, 1))]
    assert blockers[0]["message"] == (HELD + "，用的是设备 M2、人员 O2，但人员没有这台设备的操作授权。" + KEEP
                                      + "请到资料总览核对设备、人员和工种" + SHORTEN)


def test_held_arrangement_before_the_batch_ready_date_is_one_ready_date_blocker(run_case):
    case = run_case
    _publish_held(case)
    case.conn.execute("UPDATE Batches SET ready_date='2026-09-10' WHERE batch_id='B1'")
    case.conn.commit()
    blockers, data = _held_blockers(case)
    assert [(row["code"], row["operation_ref"]) for row in blockers] == [("locked_before_ready_date", _operation_ref(data, 1))]
    assert blockers[0]["message"] == (HELD + "，但这批的齐套日期是 2026-09-10，比原安排晚。" + KEEP
                                      + "请到批次管理核对齐套日期" + SHORTEN)


def test_held_arrangement_before_its_material_arrives_names_the_arrival_day(run_case):
    case = run_case
    _publish_held(case)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    operation_ref = case.conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? "
                                      "AND active=1", (str(case.op_id),)).fetchone()[0]
    with TransactionManager(case.conn).transaction():
        batch_ref = case.ref("batch", "B1")
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True, mode="single_instance", target_ref=batch_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, batch_ref, normalize_material_changes({
            "removed_keys": [], "rows": [{"row_key": None, "material_ref": case.ref("material", "STEEL"),
                                          "required_quantity": 3, "available_quantity": 0, "operation_ref": operation_ref,
                                          "arrivals": [{"arrival_date": "2026-09-10", "quantity": 3}]}]}))
    blockers, data = _held_blockers(case)
    assert [(row["code"], row["operation_ref"]) for row in blockers] == [("locked_material_late", _operation_ref(data, 1))]
    assert blockers[0]["message"] == (HELD + "，但本序物料要到 2026-09-10 才到齐。" + KEEP
                                      + "请到批次管理核对物料到料" + SHORTEN)


def _merged_external_batch(case):
    """零件 P_EXT 的第 10、20 道是同一合并外协组（整组 2 天），按模板复制成批次 EXT；返回两道工序编号。"""
    conn = case.conn
    conn.executescript("""
        INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','External','external');
        INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier');
        INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT');
        INSERT INTO Parts(part_no,part_name,route_parsed) VALUES ('P_EXT','External Part','yes');
        INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_days,supplier_id)
        VALUES ('G1','P_EXT',10,20,'merged',2,'S1');
        INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_days,ext_group_id)
        VALUES ('P_EXT',10,'EXT','External','external','S1',1,'G1'), ('P_EXT',20,'EXT','External','external','S1',1,'G1');
    """)
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO Batches(batch_id,part_no,quantity,due_date,ready_status) "
                     "VALUES ('EXT','P_EXT',1,'2026-09-25','yes')")
        writer = TemplateLineageWriter(conn)
        facts = BatchFactScope(BatchFacts(conn, material_day=date.today().isoformat())).load()
        rows = [row for row in facts["PartOperations"] if row["part_no"] == "P_EXT" and row["status"] == "active"]
        groups = {row["group_id"]: row for row in facts["ExternalGroups"] if row["part_no"] == "P_EXT"}
        writer.copy_prepared_templates([TemplateCopyTarget("EXT", writer.prepare_templates(rows, facts=facts, groups=groups))])
    return [row[0] for row in conn.execute("SELECT id FROM BatchOperations WHERE batch_id='EXT' ORDER BY seq")]


@pytest.mark.parametrize("second_start, second_end, conflict", [
    ("2026-09-09T08:00:00", "2026-09-10T08:00:00", False),
    ("2026-09-09T09:00:00", "2026-09-10T09:00:00", True),
])
def test_group_derived_member_is_not_marked_held_but_still_checks_cycle(run_case, second_start, second_end, conflict):
    """合并外协组第 1 道已报完工，第 2 道按整组实际周期推出（候选任务行记 group_derived）：它的原安排虽落在不重排时段里，
    排产检查不给它标不重排时段保留，与候选建稿同一口径；B1 照常标 hold_window。它的原安排仍要和实际周期一致；
    纯底盘无冲突全落入不重排时段合法放行，不再报 all_tasks_held。"""
    case = run_case
    first, second = _merged_external_batch(case)
    publish_official_plan(case.conn, 1, [
        {"op_id": first, "machine_id": None, "operator_id": None,
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-10T08:00:00"},
        {"op_id": second, "machine_id": None, "operator_id": None, "start_time": second_start, "end_time": second_end},
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T08:45:00"},
    ])
    case.conn.commit()
    reported = case.command("create", case.task(1, first), case.external_values(
        1, actual_start="2026-09-09T08:00:00", actual_end="2026-09-10T08:00:00"))
    assert reported["result"] == "committed", reported

    blockers, data = _held_blockers(case, "B1", "EXT")
    held = {(row["batch_id"], row["sequence"]): row["held"] for row in data["tasks"]}
    assert held[("B1", 1)] == {"basis": "hold_window", "start": "2026-09-09T08:00:00", "end": "2026-09-09T08:45:00"}
    assert held[("EXT", 20)] is None
    derived_ref = next(row["operation_ref"] for row in data["tasks"] if (row["batch_id"], row["sequence"]) == ("EXT", 20))
    expected = [("external_cycle_locked_conflict", derived_ref)] if conflict else []
    assert [(row["code"], row["operation_ref"]) for row in blockers] == expected

    blockers, data = _held_blockers(case, "EXT")
    assert [row["held"] for row in data["tasks"] if row["sequence"] == 20] == [None]
    assert [(row["code"], row["operation_ref"]) for row in blockers] == expected

    # 只勾 B1 时，v1 在用底盘里的 EXT 自动带入，无冲突时整批放行、有周期冲突时仍精准拦下。
    blockers, _ = _held_blockers(case, "B1")
    assert [(row["code"], row["operation_ref"]) for row in blockers] == expected


def test_pinned_batch_marked_unready_blocks_immediately_at_preflight_and_deferred_op_stays_unpinned(run_case):
    """钉死批次 B1 改为不齐套后，只勾 B2 排产也必须在预检当场报钉死冲突阻断；首版待料未排的既有后道不标钉死。"""
    case = run_case
    deferred_op = case.operation("B1", seq=2)
    case.conn.commit()
    _publish_held(case)
    case.batch("B2")
    case.operation("B2", seq=1)
    case.conn.execute("UPDATE Batches SET pinned=1, ready_status='no' WHERE batch_id='B1'")
    case.conn.commit()

    data = PreflightService(case.conn).evaluate_input(
        case.settings("B2", hold_window=None),
        material_day=date.today().isoformat(),
        evaluated_at=datetime(2026, 9, 10, 12),
    ).data
    b1_op1_ref = _operation_ref(data, 1)
    b1_op2_ref = _operation_ref(data, 2)
    tasks_by_ref = {row["operation_ref"]: row for row in data["tasks"]}
    assert tasks_by_ref[b1_op1_ref]["held"] == {
        "basis": "batch_pinned",
        "start": "2026-09-09T08:00:00",
        "end": "2026-09-09T08:45:00",
    }
    assert tasks_by_ref[b1_op2_ref]["held"] is None
    assert [(row["code"], row["operation_ref"]) for row in data["blockers"]] == [
        ("locked_material_late", b1_op1_ref)
    ]
    assert "因所在批次已钉死保持原安排" in data["blockers"][0]["message"]
    assert deferred_op > 0


def test_pure_chassis_all_in_hold_window_passes_preflight_and_computes_cards(run_case):
    """纯底盘两批原预约全部落在不重排时段且无冲突时，预检放行且真实归档计算成功出卡。"""
    from tests.workbench.run_compute_support import compute_run

    case = run_case
    case.batch("B2")
    b2_op = case.operation("B2", seq=1)
    publish_official_plan(case.conn, 1, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T08:45:00"},
        {"op_id": b2_op, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:45:00", "end_time": "2026-09-09T09:30:00"},
    ])
    case.conn.commit()
    settings = case.settings("B1", "B2", hold_window=HOLD)
    data = PreflightService(case.conn).evaluate_input(
        settings, material_day="2026-09-09", evaluated_at=datetime(2026, 9, 9, 7, 30)
    ).data
    assert data["blockers"] == [], data["blockers"]
    assert data["counts"]["eligible_tasks"] == 2
    assert data["counts"]["held_tasks"] == 2

    computed = compute_run(
        case.conn,
        settings,
        case.projections("B1", "B2", start_date="2026-09-09"),
        evaluated_at=datetime(2026, 9, 9, 7, 30),
    )
    assert computed.state == "complete"
    assert computed.candidate_comparison.candidates


def test_mixed_piece_route_retained_seed_catches_cross_piece_transitive_finish_conflict(run_case):
    """混合分件路线 P1(seq=10, 完工 12:00) -> 共同工序(seq=20, 保留 08:30) -> P2(seq=30, 保留 10:00)：
    v1 正式版包含完整工艺 5 道工序；预检经真实工艺传递闭包检出跨分件前道完工倒置，并同步更新 blocked_tasks、
    ready_tasks/eligible_tasks、行级 blocked 与 issues（不污染 evaluation_rows）。"""
    case = run_case
    case.conn.executescript("""
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Mill M2');
        INSERT INTO Operators(operator_id,name) VALUES ('O2','Op O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O2','T1');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2');
    """)
    case.conn.execute("UPDATE Batches SET quantity=2 WHERE batch_id='B1'")
    case.conn.execute(
        "UPDATE BatchOperations SET seq=10, piece_id='P1', op_code='B1-P1-10', setup_hours=0, unit_hours=0.5 WHERE id=?",
        (case.op_id,),
    )
    p1_10 = case.op_id
    p2_10 = case.operation("B1", seq=10, piece_id="P2", op_code="B1-P2-10", machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=0.5)
    common_20 = case.operation("B1", seq=20, piece_id=None, op_code="B1-C-20", machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=0.5)
    p1_30 = case.operation("B1", seq=30, piece_id="P1", op_code="B1-P1-30", machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=0.5)
    p2_30 = case.operation("B1", seq=30, piece_id="P2", op_code="B1-P2-30", machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=0.5)
    publish_official_plan(case.conn, 1, [
        {"op_id": p1_10, "machine_id": "M1", "operator_id": "O1", "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T08:30:00"},
        {"op_id": p2_10, "machine_id": "M2", "operator_id": "O2", "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T08:30:00"},
        {"op_id": common_20, "machine_id": "M1", "operator_id": "O1", "start_time": "2026-09-09T08:30:00", "end_time": "2026-09-09T09:30:00"},
        {"op_id": p1_30, "machine_id": "M1", "operator_id": "O1", "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T10:30:00"},
        {"op_id": p2_30, "machine_id": "M2", "operator_id": "O2", "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T10:30:00"},
    ])
    case.conn.execute("UPDATE Batches SET pinned=1 WHERE batch_id='B1'")
    case.conn.commit()
    reported = case.command("create", case.task(1, p1_10), case.values(
        1, actual_start="2026-09-09T11:00:00", actual_end="2026-09-09T12:00:00", effective_processing_hours=1.0,
    ))
    assert reported["result"] == "committed", reported

    # 钉死 B1（完整 v1 下 common_20、P1-30、P2-30 与 P2-10 均为钉死保留种子；P1-10 完工 12:00 沿传递闭包影响 common_20/P1-30/P2-30，不牵连独立分件 P2-10）。
    prepared = PreflightService(case.conn).evaluate_input(
        case.settings("B1", hold_window=None),
        material_day=date.today().isoformat(),
        evaluated_at=datetime(2026, 9, 9, 12, 5),
    )
    data = prepared.data
    tasks_by_code = {row["operation_code"]: row for row in data["tasks"]}
    p2_30_ref = tasks_by_code["B1-P2-30"]["operation_ref"]
    p1_30_ref = tasks_by_code["B1-P1-30"]["operation_ref"]
    common_ref = tasks_by_code["B1-C-20"]["operation_ref"]
    conflict_refs = {item["operation_ref"] for item in data["blockers"] if item["code"] == "locked_predecessor_finish_conflict"}
    assert conflict_refs == {common_ref, p1_30_ref, p2_30_ref}, data["blockers"]
    # 三道受阻工序精确计入 blocked_tasks 并从 ready_tasks/eligible_tasks 扣除，仅同层独立分件 P2-10 仍可排。
    assert data["counts"]["blocked_tasks"] == 3
    assert data["counts"]["ready_tasks"] == 1
    assert data["counts"]["eligible_tasks"] == 1
    assert tasks_by_code["B1-C-20"]["blocked"] is True
    assert tasks_by_code["B1-P2-30"]["blocked"] is True
    assert any(item["code"] == "locked_predecessor_finish_conflict" for item in tasks_by_code["B1-P2-30"]["issues"])
    assert tasks_by_code["B1-P2-10"]["blocked"] is False
    # 公开行合入阻断明细不得原地污染 evaluation_rows。
    raw_p2_30 = next(row for row in prepared.evaluation_rows if row["operation_ref"] == p2_30_ref)
    assert "blocked" not in raw_p2_30
    assert not any(item["code"] == "locked_predecessor_finish_conflict" for item in raw_p2_30["issues"])


def test_merged_external_lead_days_blocks_each_affected_operation_in_group(run_case):
    """合并外协组（总周期 2 天）后接已完工内序：L + 2d > U_mandatory 时预检按组内每道受影响工序逐道硬阻断，L + 2d <= U_mandatory 时放行。"""
    case = run_case
    first, second = _merged_external_batch(case)
    op30 = case.operation("EXT", seq=30, op_code="EXT-30", machine_id="M1", operator_id="O1", unit_hours=0.5)
    publish_official_plan(case.conn, 1, [
        {"op_id": first, "machine_id": None, "operator_id": None,
         "start_time": "2026-09-08T00:00:00", "end_time": "2026-09-10T00:00:00"},
        {"op_id": second, "machine_id": None, "operator_id": None,
         "start_time": "2026-09-08T00:00:00", "end_time": "2026-09-10T00:00:00"},
        {"op_id": op30, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-10T08:00:00", "end_time": "2026-09-10T08:45:00"},
    ])
    case.conn.commit()
    assert case.command("create", case.task(1, op30), case.values(
        1, actual_start="2026-09-10T08:00:00", actual_end="2026-09-10T08:45:00", effective_processing_hours=0.75,
    ))["result"] == "committed"

    # start_date=09-09 -> L + 2d = 09-11 00:00 > U_mandatory(09-10 08:00) -> 组内两道工序各产出一条阻断。
    blocked_data = PreflightService(case.conn).evaluate_input(
        case.settings("EXT", start_date="2026-09-09", end_date="2026-09-15", hold_window=None),
        material_day="2026-09-09", evaluated_at=datetime(2026, 9, 10, 9, 0),
    ).data
    ext_blockers = [b for b in blocked_data["blockers"] if b["code"] == "predecessor_window_blocked_by_fixed_successor"]
    first_ref, second_ref = (
        case.conn.execute(
            "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_id),)
        ).fetchone()[0]
        for op_id in (first, second)
    )
    blocker_refs = [b["operation_ref"] for b in ext_blockers]
    assert len(blocker_refs) == 2 and set(blocker_refs) == {first_ref, second_ref}, blocked_data["blockers"]
    assert blocked_data["counts"]["blocked_tasks"] == 2
    assert blocked_data["counts"]["ready_tasks"] == 0
    assert blocked_data["counts"]["eligible_tasks"] == 0
    assert all(b["successor_sequence"] == 30 and b["successor_start"] == "2026-09-10 08:00:00" for b in ext_blockers)

    # start_date=09-08 -> L + 2d = 09-10 00:00 <= U_mandatory(09-10 08:00) -> 放行。
    ok_data = PreflightService(case.conn).evaluate_input(
        case.settings("EXT", start_date="2026-09-08", end_date="2026-09-15", hold_window=None),
        material_day="2026-09-08", evaluated_at=datetime(2026, 9, 10, 9, 0),
    ).data
    assert ok_data["blockers"] == [], ok_data["blockers"]
    assert ok_data["counts"]["blocked_tasks"] == 0
