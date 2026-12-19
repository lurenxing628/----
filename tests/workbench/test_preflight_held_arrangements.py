"""排产检查核对不重排时段里要原样保留的原安排：资格、齐套、到料或日历对不上时，报一条工序级阻断。"""

from datetime import date, datetime

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.duration import DAY_US, HOUR_US
from core.models.workbench_batch_material import normalize_material_changes
from core.services.scheduler.template_lineage import TemplateCopyTarget, TemplateLineageWriter
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.preflight_result import project_preflight_public_data
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.run_compute_support import run_case as run_case  # noqa: F401
from tests.workbench.test_closed_out_execution_scope import _correct_latest_report, _external

HOLD = {"start": "2026-09-09T00:00:00", "end": "2026-09-10T00:00:00"}
UNPROVEN = ("，但按现在的工作日历、个人日历和班次算不出这道工序的完工时间。排产会原样保留这个安排，排出的方案都不能采用。"
            "请核对相关的工作日历、个人日历或班次，或到排产检查把不重排时段改短或不设。")


def _held_blockers(case, *batch_ids):
    data = project_preflight_public_data(PreflightService(case.conn).evaluate_input(
        case.settings(*batch_ids, hold_window=HOLD),
        material_day=date.today().isoformat(),
        evaluated_at=datetime(2026, 9, 10, 12),
    ))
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


def test_held_point_arrangement_on_a_working_moment_stays_held(run_case):
    """零工时保留安排与采用同口径：这一刻按工作日历本身成立就原样保留，不报阻断。"""
    case = run_case
    case.conn.execute("UPDATE BatchOperations SET unit_us=0 WHERE id=?", (case.op_id,))
    publish_official_plan(case.conn, 1, [{"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
                                          "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T08:00:00"}])
    case.conn.commit()
    blockers, data = _held_blockers(case)
    assert blockers == []
    assert data["counts"]["held_tasks"] == 1


HELD = ("这道工序在正式计划里排在 2026-09-09 08:00:00 至 2026-09-09 08:45:00，"
        "因不重排时段（2026-09-09 00:00 至 2026-09-10 00:00）保持原安排")
KEEP = "排产会原样保留这个安排，排出的方案都不能采用。"
SHORTEN = "，或到排产检查把不重排时段改短或不设。"


def _publish_held(case, machine_id="M1", operator_id="O1", *, deferred_op_ids=()):
    publish_official_plan(case.conn, 1, [{"op_id": case.op_id, "machine_id": machine_id, "operator_id": operator_id,
                                          "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T08:45:00"}],
                          deferred_op_ids=deferred_op_ids)
    case.conn.commit()


def test_held_arrangement_on_an_unauthorized_operator_names_the_missing_authorization(run_case):
    """保留安排用的是计划行自己的设备人员：正式计划按 O2 对 M2 的授权排定后撤掉这条授权，工序资料里的人员仍有授权，
    计划行上的人员没有了，照样报资源阻断。"""
    case = run_case
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Mill')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Second')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2')")
    _publish_held(case, "M2", "O2")
    case.conn.execute("DELETE FROM OperatorMachine WHERE operator_id='O2' AND machine_id='M2'")
    case.conn.commit()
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


def _require_unarrived_material(case, arrivals):
    """经批次物料维护给 B1 第 1 道登记 3 件钢材、现有 0 件，到料计划是 ``arrivals``（[] 表示还没有到料日）。"""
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
                                          "arrivals": arrivals}]}))


def test_held_arrangement_before_its_material_arrives_names_the_arrival_day(run_case):
    case = run_case
    _publish_held(case)
    _require_unarrived_material(case, [{"arrival_date": "2026-09-10", "quantity": 3}])
    blockers, data = _held_blockers(case)
    assert [(row["code"], row["operation_ref"]) for row in blockers] == [("locked_material_late", _operation_ref(data, 1))]
    assert blockers[0]["message"] == (HELD + "，但本序物料要到 2026-09-10 才到齐。" + KEEP
                                      + "请到批次管理核对物料到料" + SHORTEN)


def _merged_external_batches(case, parts, batches, *, quantity=1):
    """建外协工种 EXT 与供应商 S1，``parts`` 是 {零件号: ((合并外协组号, 整组周期微秒, 工序号…), …)}（每组的这几道同属一个
    合并外协组），按模板复制成 ``batches`` {批次号: 零件号}；返回 {批次号: 按工序号排的工序编号}。"""
    conn = case.conn
    conn.executescript("""
        INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','External','external');
        INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier');
        INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT');
    """)
    for part_no, groups in parts.items():
        conn.execute("INSERT INTO Parts(part_no,part_name,route_parsed) VALUES (?,?,'yes')", (part_no, part_no))
        for group_id, total_us, seqs in groups:
            conn.execute("INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id) "
                         "VALUES (?,?,?,?,'merged',?,'S1')", (group_id, part_no, seqs[0], seqs[-1], total_us))
            conn.executemany("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,"
                             "ext_group_id) VALUES (?,?,'EXT','External','external','S1',?,?)",
                             [(part_no, seq, DAY_US, group_id) for seq in seqs])
    with TransactionManager(conn).transaction():
        conn.executemany("INSERT INTO Batches(batch_id,part_no,quantity,due_date,ready_status) "
                         "VALUES (?,?,?,'2026-09-25','yes')", [(batch_id, part_no, quantity) for batch_id, part_no in batches.items()])
        writer = TemplateLineageWriter(conn)
        facts = BatchFactScope(BatchFacts(conn, material_day=date.today().isoformat())).load()
        targets = []
        for batch_id, part_no in batches.items():
            rows = [row for row in facts["PartOperations"] if row["part_no"] == part_no and row["status"] == "active"]
            groups = {row["group_id"]: row for row in facts["ExternalGroups"] if row["part_no"] == part_no}
            targets.append(TemplateCopyTarget(batch_id, writer.prepare_templates(rows, facts=facts, groups=groups)))
        writer.copy_prepared_templates(targets)
    return {batch_id: [row[0] for row in conn.execute("SELECT id FROM BatchOperations WHERE batch_id=? ORDER BY seq",
                                                     (batch_id,))] for batch_id in batches}


def _merged_external_batch(case):
    """零件 P_EXT 的第 10、20 道是同一合并外协组（整组 2 天），按模板复制成批次 EXT；返回两道工序编号。"""
    return _merged_external_batches(case, {"P_EXT": (("G1", 2 * DAY_US, (10, 20)),)}, {"EXT": "P_EXT"})["EXT"]


def _external_plan_rows(op_ids, start, end):
    return [{"op_id": op_id, "machine_id": None, "operator_id": None, "start_time": start, "end_time": end}
            for op_id in op_ids]


@pytest.mark.parametrize("actual_start, actual_end, conflict", [
    ("2026-09-08T08:00:00", "2026-09-10T08:00:00", False),
    ("2026-09-08T09:00:00", "2026-09-10T09:00:00", True),
])
def test_group_derived_member_is_not_marked_held_but_still_checks_cycle(run_case, actual_start, actual_end, conflict):
    """正式计划按整组 2 天周期把合并外协组两道排在同一时段（09-08 08:00 至 09-10 08:00），第 1 道按实际报完工，第 2 道按
    整组实际周期推出（候选任务行记 group_derived）：它的原安排虽落在不重排时段里，排产检查不给它标不重排时段保留，与候选
    建稿同一口径；B1 照常标 hold_window。它的原安排仍要和实际周期一致：实际与原安排同一时段时放行（纯底盘全落入不重排
    时段也不报 all_tasks_held），现场实际晚 1 小时开工、回厂时，第 2 道的原安排与实际周期对不上。"""
    case = run_case
    first, second = _merged_external_batch(case)
    publish_official_plan(case.conn, 1, _external_plan_rows((first, second), "2026-09-08T08:00:00", "2026-09-10T08:00:00") + [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T08:45:00"},
    ])
    case.conn.commit()
    _external(case, 1, first, 1, actual_start, actual_end)

    blockers, data = _held_blockers(case, "B1", "EXT")
    held = {(row["batch_id"], row["sequence"]): row["held"] for row in data["tasks"]}
    assert held[("B1", 1)] == {"basis": "hold_window", "start": "2026-09-09T08:00:00", "end": "2026-09-09T08:45:00"}
    assert held[("EXT", 20)] is None
    derived = next(row for row in data["tasks"] if (row["batch_id"], row["sequence"]) == ("EXT", 20))
    expected_codes = ["external_group_actuals_preserved"] + (["external_cycle_locked_conflict"] if conflict else [])
    assert [item["code"] for item in derived["issues"]] == expected_codes
    expected = [("external_cycle_locked_conflict", derived["operation_ref"])] if conflict else []
    assert [(row["code"], row["operation_ref"]) for row in blockers] == expected

    blockers, data = _held_blockers(case, "EXT")
    assert [row["held"] for row in data["tasks"] if row["sequence"] == 20] == [None]
    assert [(row["code"], row["operation_ref"]) for row in blockers] == expected

    # 只勾 B1 时，v1 在用底盘里的 EXT 自动带入，无冲突时整批放行、有周期冲突时仍精准拦下。
    blockers, _ = _held_blockers(case, "B1")
    assert [(row["code"], row["operation_ref"]) for row in blockers] == expected


def test_split_group_only_blocks_itself_and_keeps_the_sibling_group_cycle_in_the_same_batch(run_case):
    """同一批次两个合并外协组：G1（第 10、20 道，整组 1 天）第 10 道按原安排报完工、第 20 道未报工；G2（第 40、50、60 道）
    前两道按同一周期报完工后，现场把第 50 道更正到晚 1 小时（同组半途没改齐），第 60 道未报工。排产检查只对 G2 报一条合并
    外协组实际周期不一致，同批 G1 的第 20 道照常按 G1 的实际周期推出、不标保留，不因同批另一组分裂被清空周期；分裂的 G2
    推不出周期，第 60 道照常待排，不按 G2 的报工误推出周期。"""
    case = run_case
    g1_first, g1_second, g2_first, g2_second, g2_third = _merged_external_batches(
        case, {"P_EXT2": (("G1", DAY_US, (10, 20)), ("G2", DAY_US, (40, 50, 60)))}, {"EXT2": "P_EXT2"})["EXT2"]
    publish_official_plan(case.conn, 1, (
        _external_plan_rows((g1_first, g1_second), "2026-09-08T08:00:00", "2026-09-09T08:00:00")
        + _external_plan_rows((g2_first, g2_second, g2_third), "2026-09-09T08:00:00", "2026-09-10T08:00:00")
    ))
    case.conn.commit()
    _external(case, 1, g1_first, 1, "2026-09-08T08:00:00", "2026-09-09T08:00:00")
    for op_id in (g2_first, g2_second):
        _external(case, 1, op_id, 1, "2026-09-09T08:00:00", "2026-09-10T08:00:00")
    _correct_latest_report(case, g2_second, start="2026-09-09T09:00:00", end="2026-09-10T09:00:00")

    blockers, data = _held_blockers(case, "EXT2")
    tasks = {row["sequence"]: row for row in data["tasks"]}
    assert [(row["code"], row["batch_id"], row["operation_ref"]) for row in blockers] == [
        ("external_cycle_actuals_differ", "EXT2", tasks[40]["operation_ref"])]
    assert "第 40 道" in blockers[0]["message"] and "第 50 道" in blockers[0]["message"]
    assert "第 10 道" not in blockers[0]["message"]
    assert tasks[20]["held"] is None
    assert [item["code"] for item in tasks[20]["issues"]] == ["external_group_actuals_preserved"]
    assert tasks[60]["status"] == "eligible"
    assert tasks[60]["issues"] == []


def test_held_external_arrangement_whose_supplier_is_disabled_names_the_supplier(run_case):
    """正式计划排了合并外协组两道（整组 2 天），之后新增另一家可用供应商 S2、停用原供应商 S1：两道的原安排落在不重排时段里，
    排产检查对每道各报一条保留安排资料无效，说清外协供应商已停用、引导核对供应商，不拿本厂设备人员说事。"""
    case = run_case
    first, second = _merged_external_batch(case)
    publish_official_plan(case.conn, 1, _external_plan_rows((first, second), "2026-09-09T08:00:00", "2026-09-11T08:00:00"))
    case.conn.executescript("""
        INSERT INTO Suppliers(supplier_id,name) VALUES ('S2','Second supplier');
        INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S2','EXT');
        UPDATE Suppliers SET status='inactive' WHERE supplier_id='S1';
    """)
    case.conn.commit()

    blockers, data = _held_blockers(case, "EXT")
    refs = {row["sequence"]: row["operation_ref"] for row in data["tasks"]}
    resource = [row for row in blockers if row["code"] == "locked_resource_invalid"]
    assert [row["operation_ref"] for row in resource] == [refs[10], refs[20]]
    for row in resource:
        assert row["message"] == (
            "这道工序在正式计划里排在 2026-09-09 08:00:00 至 2026-09-11 08:00:00，"
            "因不重排时段（2026-09-09 00:00 至 2026-09-10 00:00）保持原安排，但外协供应商没填或已停用。请到资料总览核对供应商。"
            + KEEP + "若暂不调整资料，可到排产检查把不重排时段改短或不设。"
        ), row["message"]


def test_pinned_batch_marked_unready_blocks_immediately_at_preflight_and_deferred_op_stays_unpinned(run_case):
    """钉死批次 B1 改为不齐套后，只勾 B2 排产也必须在预检当场报钉死冲突阻断；首版待料未排的既有后道不标钉死。"""
    case = run_case
    deferred_op = case.operation("B1", seq=2)
    case.conn.commit()
    _publish_held(case, deferred_op_ids=[deferred_op])
    case.batch("B2")
    case.operation("B2", seq=1)
    case.conn.execute("UPDATE Batches SET pinned=1, ready_status='no' WHERE batch_id='B1'")
    case.conn.commit()

    data = project_preflight_public_data(PreflightService(case.conn).evaluate_input(
        case.settings("B2", hold_window=None),
        material_day=date.today().isoformat(),
        evaluated_at=datetime(2026, 9, 10, 12),
    ))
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
    data = project_preflight_public_data(PreflightService(case.conn).evaluate_input(
        settings, material_day="2026-09-09", evaluated_at=datetime(2026, 9, 9, 7, 30)
    ))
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
    assert computed.candidates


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
        "UPDATE BatchOperations SET seq=10, piece_id='P1', op_code='B1-P1-10', setup_us=0, unit_us=1800000000 WHERE id=?",
        (case.op_id,),
    )
    p1_10 = case.op_id
    p2_10 = case.operation("B1", seq=10, piece_id="P2", op_code="B1-P2-10", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US // 2)
    common_20 = case.operation("B1", seq=20, piece_id=None, op_code="B1-C-20", machine_id="M1", operator_id="O1", setup_us=0, unit_us=HOUR_US // 2)
    p1_30 = case.operation("B1", seq=30, piece_id="P1", op_code="B1-P1-30", machine_id="M1", operator_id="O1", setup_us=0, unit_us=HOUR_US // 2)
    p2_30 = case.operation("B1", seq=30, piece_id="P2", op_code="B1-P2-30", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US // 2)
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
    data = project_preflight_public_data(prepared)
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
    op30 = case.operation("EXT", seq=30, op_code="EXT-30", machine_id="M1", operator_id="O1", unit_us=HOUR_US // 2)
    publish_official_plan(case.conn, 1, [
        {"op_id": first, "machine_id": None, "operator_id": None,
         "start_time": "2026-09-08T00:00:00", "end_time": "2026-09-10T00:00:00"},
        {"op_id": second, "machine_id": None, "operator_id": None,
         "start_time": "2026-09-08T00:00:00", "end_time": "2026-09-10T00:00:00"},
        {"op_id": op30, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-10T08:00:00", "end_time": "2026-09-10T08:30:00"},
    ])
    case.conn.commit()
    assert case.command("create", case.task(1, op30), case.values(
        1, actual_start="2026-09-10T08:00:00", actual_end="2026-09-10T08:45:00", effective_processing_hours=0.75,
    ))["result"] == "committed"

    # start_date=09-09 -> L + 2d = 09-11 00:00 > U_mandatory(09-10 08:00) -> 组内两道工序各产出一条阻断。
    blocked_data = project_preflight_public_data(PreflightService(case.conn).evaluate_input(
        case.settings("EXT", start_date="2026-09-09", end_date="2026-09-15", hold_window=None),
        material_day="2026-09-09", evaluated_at=datetime(2026, 9, 10, 9, 0),
    ))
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
    ok_data = project_preflight_public_data(PreflightService(case.conn).evaluate_input(
        case.settings("EXT", start_date="2026-09-08", end_date="2026-09-15", hold_window=None),
        material_day="2026-09-08", evaluated_at=datetime(2026, 9, 10, 9, 0),
    ))
    assert ok_data["blockers"] == [], ok_data["blockers"]
    assert ok_data["counts"]["blocked_tasks"] == 0


def test_partially_reported_merged_external_member_blocks_only_itself_and_keeps_other_groups_cycles(run_case):
    """合并外协组按组隔离实际周期（外协标准周期 24 小时）：v1 按标准周期排 A、C 两批（B 批排在不重排时段之后），A 批第 10
    道、C 批第 10 道实际 23.5 小时就报完工，v2 按这两组的实际周期重新采用（同组未报工成员排在实际周期上）；之后 B 批第
    10 道只报了一半，C 批第 30 道同一开工时刻也只报了一半。排产检查只给两道没报齐的工序各报一条带现场处置入口的合并外协组
    报工待核对（不再加报待复核），A、C 两组未报工的第 20 道照常按实际周期推出且与 v2 原安排一致，不会因 B 批、C 批第 30
    道没报齐被清空周期、再当成不重排时段保留。"""
    case = run_case
    ops = _merged_external_batches(case, {"P_EXT2": (("G2", DAY_US, (10, 20)),), "P_EXT3": (("G3", DAY_US, (10, 20, 30)),)},
                                   {"EXT_A": "P_EXT2", "EXT_B": "P_EXT2", "EXT_C": "P_EXT3"}, quantity=2)
    (a10, a20), (b10, b20), (c10, c20, c30) = ops["EXT_A"], ops["EXT_B"], ops["EXT_C"]
    start, actual_end = "2026-09-09T08:00:00", "2026-09-10T07:30:00"
    later = _external_plan_rows((b10, b20), "2026-09-11T08:00:00", "2026-09-12T08:00:00")
    publish_official_plan(case.conn, 1, _external_plan_rows((a10, a20, c10, c20, c30), start, "2026-09-10T08:00:00") + later)
    case.conn.commit()
    for op_id in (a10, c10):
        _external(case, 1, op_id, 2, start, actual_end)
    publish_official_plan(case.conn, 2, _external_plan_rows((a10, a20, c10, c20, c30), start, actual_end) + later)
    case.conn.commit()
    for op_id in (b10, c30):
        _external(case, 2, op_id, 1, start, "2026-09-09T18:00:00")

    blockers, data = _held_blockers(case, "EXT_A", "EXT_B", "EXT_C")
    tasks = {(row["batch_id"], row["sequence"]): row for row in data["tasks"]}
    partial_refs = {tasks[("EXT_B", 10)]["operation_ref"], tasks[("EXT_C", 30)]["operation_ref"]}
    assert sorted((row["code"], row["operation_ref"], row["disposition_target"]["operation_ref"]) for row in blockers) == sorted(
        ("execution_ledger_requires_reconciliation", ref, ref) for ref in partial_refs)
    for key in (("EXT_B", 10), ("EXT_C", 30)):
        assert [item["code"] for item in tasks[key]["issues"]] == ["actuals_preserved", "execution_ledger_requires_reconciliation"]
    # A、C 两组未报工成员按实际周期推出（不标不重排时段保留）。
    for key in (("EXT_A", 20), ("EXT_C", 20)):
        assert tasks[key]["held"] is None
        assert [item["code"] for item in tasks[key]["issues"]] == ["external_group_actuals_preserved"]
    # B 批与 A 批同零件同组号，但 B 批的组没有已证完工成员：第 20 道不借 A 批的周期，按前道没报齐被跳过。
    assert tasks[("EXT_B", 20)]["status"] == "skipped"
    assert [item["code"] for item in tasks[("EXT_B", 20)]["issues"]] == ["predecessor_excluded"]


def test_completed_predecessor_whose_disposition_is_unproven_still_bounds_the_held_successor(run_case):
    """自制前道报完工但起止同在 10:00（不是零工时工序，作不了排程种子，处置证不成立，前道单独报待复核）、同批后道原安排
    09:00～09:45 落在不重排时段：前道确实已在 10:00 完工，后道照样报前道完工冲突，不因前道处置未定而漏掉完工下界。"""
    case = run_case
    case.conn.executescript("""
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Mill M2');
        INSERT INTO Operators(operator_id,name) VALUES ('O2','Op O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O2','T1');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2');
    """)
    successor = case.operation("B1", seq=2, machine_id="M2", operator_id="O2")
    publish_official_plan(case.conn, 1, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T08:45:00"},
        {"op_id": successor, "machine_id": "M2", "operator_id": "O2",
         "start_time": "2026-09-09T09:00:00", "end_time": "2026-09-09T09:45:00"},
    ])
    case.conn.commit()
    reported = case.command("create", case.task(1, case.op_id), case.values(
        3, actual_start="2026-09-09T10:00:00", actual_end="2026-09-09T10:00:00", effective_processing_hours=0))
    assert reported["result"] == "committed", reported

    blockers, data = _held_blockers(case)
    assert sorted((row["code"], row["operation_ref"]) for row in blockers) == sorted([
        ("execution_review_required", _operation_ref(data, 1)),
        ("locked_predecessor_finish_conflict", _operation_ref(data, 2)),
    ])
    finish = next(row for row in blockers if row["code"] == "locked_predecessor_finish_conflict")
    assert finish["message"].startswith(
        "这道工序在正式计划里排在 2026-09-09 09:00:00 至 2026-09-09 09:45:00，因不重排时段（2026-09-09 00:00 至 "
        "2026-09-10 00:00）保持原安排，但同批前道第 1 道（Turning）实际 2026-09-09 10:00:00 才完工，晚于这个安排的开工"
    ), finish["message"]
