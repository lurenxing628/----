"""Real calendar, qualification, execution ledger and editable business conflicts."""

from contextlib import nullcontext
from datetime import date, datetime

import pytest
from flask import Blueprint, Flask, g

from core.infrastructure.transaction import TransactionManager
from core.models.duration import DAY_US, HOUR_US
from core.models.workbench_batch_material import material_row_key, normalize_material_changes
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.execution.ledger_reader import project_loaded_fact_map
from core.services.personnel.operator_qualification import OperatorQualificationError, OperatorQualificationService
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.run import schedule_occupancy_constraints
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.preflight_result import project_preflight_public_data
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.services.workbench.trial.protection import TrialProtection
from core.shared.local_datetime import datetime_to_us
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.batch_support import delete_batch, withdraw_batch
from tests.workbench.decision_history_support import api as history_api
from tests.workbench.decision_history_support import read as history_read
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.identity_metadata_support import insert_row
from tests.workbench.plan_catalog_support import insert_schedule_rows, update_schedule_rows
from tests.workbench.run_candidate_adoption_support import service as candidate_adoption
from tests.workbench.run_compute_support import compute_run, prepare_run_input
from tests.workbench.trial_adoption_support import INTENT
from tests.workbench.trial_adoption_support import service as adoption_service
from tests.workbench.trial_support import (
    BASE,
    api,
    candidate,
    change,
    change_summary,
    changed,
    create,
    move,
    official,
    read_draft,
    read_scenario,
    record_template_births,
    revise_template_hours,
    service,
    settle_part_template,
    snapshot,
    sync_operations,
    written_draft,
    written_scenario,
)
from tests.workbench.trial_support import trial_case as trial_case
from web.runtime_host import install_wall_clock


def codes(data):
    return {row["code"] for row in data["validation"]["issues"]}


def test_resources_and_start_one_change_and_conflict_remains_editable(trial_case):
    case = trial_case
    draft = create(case)
    conflicted = changed(case, draft, operator="O1")
    assert "machine_authorization_missing" in codes(conflicted)
    assert conflicted["validation"]["constraints_status"] == "blocked"
    assert set(conflicted["validation"]) == {"constraints_status", "issues"}
    assert conflicted["tasks"][0]["edit_context"]["can_change"] is True
    fixed = changed(case, conflicted, key="trial-change-00000002")
    assert fixed["validation"]["constraints_status"] == "valid", fixed["validation"]
    rows = case.conn.execute("SELECT before_json,after_json FROM WorkbenchTrialChanges ORDER BY revision").fetchall()
    assert len(rows) == 2


def test_captured_qualifications_match_live_rules_across_work_types_without_sql(trial_case, monkeypatch):
    from core.services.personnel.operator_qualification import (
        require_machine_authorization,
        require_work_type_qualification,
    )
    from data.repositories.operator_machine_repo import OperatorMachineRepository
    from data.repositories.operator_qualification_repo import OperatorQualificationRepository

    case = trial_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2')")
    other = case.operation(seq=2, op_type_id="T2", op_type_name="Milling", unit_us=HOUR_US)
    case.plan(1, [case.op_id, other], start="2026-09-09T08:00:00", end="2026-09-09T11:00:00")
    update_schedule_rows(
        case.conn, 1, where="op_id = ?", params=(other,), start_time="2026-09-09T11:00:00", end_time="2026-09-09T14:00:00"
    )
    case.conn.commit()
    draft = None

    def unexpected_sql(*args, **kwargs):
        raise AssertionError("Trial qualification must consume the current capture")

    for state in ("undeclared", "T1", "T1_T2", "unauthorized"):
        if state == "T1":
            case.conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,skills_declared) VALUES ('O1',1)")
            case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O1','T1')")
        elif state == "T1_T2":
            case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O1','T2')")
        elif state == "unauthorized":
            case.conn.execute("DELETE FROM OperatorMachine WHERE operator_id='O1' AND machine_id='M1'")
        case.conn.commit()
        # The live rules: today's stored skill facts and authorizations, interpreted by the same functions.
        qualifications = OperatorQualificationService.project_facts(
            *OperatorQualificationRepository(case.conn).read_skill_facts(["O1"]))
        authorized = {(row["operator_id"], row["machine_id"])
                      for row in OperatorMachineRepository(case.conn).list_simple_rows_for_operators(["O1"])}
        expected = {}
        for sequence, work_type in ((1, "T1"), (2, "T2")):
            try:
                require_machine_authorization(authorized, "O1", "M1")
                require_work_type_qualification(qualifications, "O1", work_type)
                expected[sequence] = False
            except OperatorQualificationError:
                expected[sequence] = True
        with monkeypatch.context() as captured:
            captured.setattr(OperatorQualificationRepository, "read_skill_facts", unexpected_sql)
            captured.setattr(OperatorMachineRepository, "list_simple_rows_for_operators", unexpected_sql)
            draft = (create(case, {"base": {"plan_ref": case.plan_ref(1)}}) if draft is None
                     else read_draft(case.conn, draft["draft_ref"]))
        for task in draft["tasks"]:
            task_codes = {item["code"] for item in draft["validation"]["issues"] if item.get("task_ref") == task["task_ref"]}
            assert bool(task_codes & {"operator_skill_missing", "machine_authorization_missing"}) is expected[task["sequence"]], state
            assert "operator_qualification_invalid" not in task_codes
            assert ("operator_skill_missing" in task_codes) is (state == "T1" and task["sequence"] == 2)
            assert ("machine_authorization_missing" in task_codes) is (state == "unauthorized")


def test_stored_retention_reason_does_not_block_trial_changes(trial_case):
    """正式计划行记下的保留原因（来源排产按不重排时段原样保留）只说明那一版为什么留着它，试调不拿它当依据：第 1 版在
    开着 3 天不重排时段时由试调采用成第 2 版，时段里的 B1 按同一条规则记为时段保留；之后关掉不重排时段，从第 2 版
    建稿，没报工、不在这次来源不重排时段里的 B1 照常能改。"""
    case = trial_case
    case.config(freeze_window_enabled="yes", freeze_window_days=3)
    case.batch("B2")
    b2_op = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    publish_official_plan(case.conn, 1, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
        {"op_id": b2_op, "machine_id": "M2", "operator_id": "O2",
         "start_time": "2026-09-15T08:00:00", "end_time": "2026-09-15T11:00:00"},
    ])
    case.conn.commit()
    held = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="held-reason-create-v1")
    b2_index = next(index for index, task in enumerate(held["tasks"]) if task["batch_id"] == "B2")
    moved = changed(case, held, start="2026-09-15T13:00:00", machine="M3", operator="O3", task=b2_index,
                    key="held-reason-change-v1")
    saved = service(case.conn).save(moved["draft_ref"], {"name": "Held B1"}, moved["write_context"]["write_token"],
                                    "held-reason-save-v1")["data"]
    adopter = adoption_service(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is True, checked["validation"]
    v2 = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"], "held-reason-adopt-v1",
                       INTENT)["data"]["official_plan"]
    assert dict(case.conn.execute("SELECT op_id,retention_reason FROM Schedule WHERE version=?", (v2["version"],))) == {
        case.op_id: "hold_window", b2_op: "none"}

    case.config(freeze_window_enabled="no")
    draft = create(case, {"base": {"plan_ref": v2["plan_ref"]}}, key="held-reason-create-v2")
    b1_index = next(index for index, task in enumerate(draft["tasks"]) if task["batch_id"] == "B1")
    assert draft["tasks"][b1_index]["edit_context"] == {
        "blocked_reasons": [],
        "can_change": True,
        "pause_constraint": None,
    }
    task = changed(case, draft, task=b1_index, key="held-reason-change-v2")["tasks"][b1_index]
    assert task["changed"] is True and task["start"] == "2026-09-09T13:00:00"


def test_fixed_and_unique_execution_projection_protect_changes(trial_case):
    case = trial_case
    draft = create(case)
    values = case.values(quantity=3, effective_processing_hours=1, actual_end="2026-09-09T10:00:00")
    case.command("create", case.task(1, case.op_id), values)
    case.conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,skills_declared) VALUES ('O1',1)")
    case.conn.execute("DELETE FROM OperatorMachine WHERE operator_id='O1' AND machine_id='M1'")
    case.conn.commit()
    refreshed = read_draft(case.conn, draft["draft_ref"])
    assert refreshed["tasks"][0]["edit_context"]["can_change"] is False
    assert refreshed["tasks"][0]["execution"]["execution_state"] == "complete"
    # 建稿时还没报工、之后才完工的行没有建稿完工锚：它仍是普通计划预约，照常核设备人员资格，并报建稿依据已变。
    assert {"operator_skill_missing", "machine_authorization_missing", "scenario_execution_anchor_outdated"} <= codes(
        refreshed
    )
    before = snapshot(case.conn)
    with pytest.raises(WorkbenchCommandRejected) as error:
        change(case, refreshed)
    assert error.value.code == "execution_protected"
    assert snapshot(case.conn) == before


def _merged_external_members(case):
    """B1 的工艺补进合并外协组 G 的第 2、3 道，经公开的批次工序同步按模板补齐 B1：第 1 道生于这份工艺、与它一致，原样
    保留（``case.op_id`` 不变），第 2、3 道按模板新建；返回两道合并外协工序编号。"""
    case.conn.execute("UPDATE OpTypes SET category='both' WHERE op_type_id='T1'")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','T1')")
    case.conn.execute("INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id) "
                      "VALUES ('G','P1',2,3,'merged',86400000000,'S1')")
    case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us)"
                      " VALUES ('P1',1,'T1','Turning','internal',0,3600000000)")
    for seq in (2, 3):
        case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,"
                          "ext_group_id,setup_us,unit_us) "
                          "VALUES ('P1',?,'T1','Turning','external','S1','G',0,0)", (seq,))
    settle_part_template(case.conn)
    record_template_births(case.conn, "B1")
    kept, *members = sync_operations(case, "B1", "trial-merged-external-sync-01")
    assert kept == case.op_id
    return members


def _mixed_external_cycle(case):
    members = _merged_external_members(case)
    case.batch('B2')
    movable = case.operation('B2', machine_id='M2', operator_id='O2')
    case.plan(1, [case.op_id, *members, movable], end="2026-09-09T11:00:00")
    update_schedule_rows(
        case.conn, 1, where="op_id IN (?, ?)", params=tuple(members),
        machine_id=None, operator_id=None, start_time="2026-09-09T11:00:00", end_time="2026-09-10T11:00:00",
    )
    update_schedule_rows(
        case.conn, 1, where="op_id = ?", params=(movable,),
        machine_id="M2", operator_id="O2", start_time="2026-09-09T11:00:00", end_time="2026-09-09T11:45:00",
    )
    case.conn.commit()
    case.command('create', case.task(1, case.op_id), case.values(3, actual_end='2026-09-09T11:00:00',
                                                              effective_processing_hours=3))
    case.command('create', case.task(1, members[0]), case.external_values(3, actual_start='2026-09-09T11:00:00',
        actual_end='2026-09-10T11:30:00'))
    return members, movable


def test_confirmed_merged_return_replaces_estimate_in_real_trial_adoption(trial_case):
    case = trial_case
    members, _ = _mixed_external_cycle(case)
    settings = case.settings('B2')
    checked = project_preflight_public_data(PreflightService(case.conn).evaluate_input(
        settings, material_day=date.today().isoformat(), evaluated_at=datetime(2026, 9, 10, 12)
    ))
    assert checked['blockers'] == []
    prepared = prepare_run_input(case.conn, settings, case.projections('B2'))
    assert set(prepared.batches) == {'B2'} and not prepared.execution_guard.execution_completed_op_ids
    assert compute_run(case.conn, settings, case.projections('B2')).state == 'complete'
    retained = {table: list(case.conn.execute('SELECT * FROM ' + table)) for table in
                ('WorkbenchProductionReports', 'WorkbenchProductionReportRevisions')}
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        case.accept(key='merged-role-candidate-run-01', settings=case.settings('B1', 'B2'))['run_ref'],
        admit_claim=nullcontext(True))
    assert run['state'] == 'complete', run
    from_candidate = create(case, {'base': {'candidate_ref': run['candidates'][0]['candidate_ref']}},
                            key='merged-role-candidate-trial-01')
    assert {item['op_id']: item['requirement_role'] for item in from_candidate['operation_effort']['items']
            if item['op_id'] in members} == {members[0]: 'completed', members[1]: 'retained'}
    # 原安排侧是排产保存的工时账：未报成员由整组实绩派生成固定种子，排产记为保留原安排。
    assert {task['sequence']: (task['operation_effort']['before']['requirement_role'],
                               task['operation_effort']['after']['requirement_role'])
            for task in from_candidate['tasks'] if task['batch_id'] == 'B1' and task['sequence'] in (2, 3)} == {
        2: ('completed', 'completed'), 3: ('retained', 'retained')}
    draft = create(case, {'base': {'plan_ref': case.plan_ref(1)}})
    group = [task for task in draft['tasks'] if task['sequence'] in (2, 3)]
    assert {task['execution_anchor']['end'] for task in group} == {'2026-09-10T11:30:00'}
    derived = next(task for task in group if task['sequence'] == 3)
    assert derived['execution_anchor']['basis'] == 'merged_external_actuals'
    assert '合并外协组已有实际记录' in derived['execution_anchor']['message']
    assert draft['validation']['constraints_status'] == 'valid', draft['validation']
    # 整组按同一实际周期固定，角色仍只看本工序台账：报完的第 2 道是完工，没报的第 3 道是保留原安排。
    # 正式计划来源没有工时账；候选来源带着自己的工时账（见上），两条读法都按本工序台账判。
    assert {task['sequence']: task['operation_effort']['after']['requirement_role'] for task in group} == {
        2: 'completed', 3: 'retained'}
    index = next(index for index, task in enumerate(draft['tasks']) if task['batch_id'] == 'B2')
    draft = changed(case, draft, task=index, start='2026-09-11T08:00:00',
                    machine='M2', operator='O2', key='merged-legacy-trial-change-01')
    saved = service(case.conn).save(draft['draft_ref'], {'name': 'Merged cycle trial'},
        draft['write_context']['write_token'], 'merged-legacy-trial-save-01')['data']
    checked = adoption_service(case.conn).preview(saved['scenario_ref'])
    assert checked['validation']['can_adopt'], checked['validation']
    result = adoption_service(case.conn).adopt(saved['scenario_ref'], checked['write_context']['write_token'],
                                              'merged-legacy-trial-adopt-01', INTENT)
    assert result['result'] == 'committed'
    rows = case.conn.execute('SELECT start_time,end_time FROM Schedule WHERE version=? AND op_id IN (?,?)',
                             (result['data']['official_plan']['version'], *members)).fetchall()
    assert {tuple(datetime.fromisoformat(value) for value in row) for row in rows} == {
        (datetime(2026, 9, 9, 11), datetime(2026, 9, 10, 11, 30))}
    ref = case.conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1",
                            (str(members[1]),)).fetchone()[0]
    with case.ledger.read_snapshot() as scope:
        loaded = case.ledger.load(scope, [ref], include_history=False)
    projection = project_loaded_fact_map(loaded).by_ref[ref]
    assert projection.execution_state == 'unreported' and projection.confirmed_finish is None
    assert projection.known_completed_quantity == 0
    refreshed = prepare_run_input(case.conn, case.settings('B1', 'B2'), case.projections())
    assert members[1] in {seed['op_id'] for seed in refreshed.seeds.seed_results}
    assert members[1] not in {op.id for op in refreshed.seeds.to_schedule}
    assert (
        members[0] in refreshed.execution_guard.execution_completed_op_ids
        and case.op_id in refreshed.execution_guard.execution_completed_op_ids
    )
    seeds = {seed['op_id']: (seed['start_time'], seed['end_time']) for seed in refreshed.seeds.seed_results}
    assert seeds[members[1]] == (datetime(2026, 9, 9, 11), datetime(2026, 9, 10, 11, 30))
    for table, old in retained.items():
        assert list(case.conn.execute('SELECT * FROM ' + table)) == old


_OCCUPANCY_CODES = frozenset({
    "machine_overlap", "operator_overlap", "execution_resource_overlap", "execution_resource_release_unknown",
    "execution_resource_interval_unknown", "execution_resource_unknown",
})


def _occupancy_issues(data):
    return sorted(
        (item["code"], item.get("task_ref"), item.get("related_task_ref"))
        for item in data["validation"]["issues"] if item["code"] in _OCCUPANCY_CODES
    )


@pytest.mark.parametrize(("unit_us", "reports", "expected"), [
    # 零工时工序的零时长完工报工不占设备人员。
    (0, [("2026-09-09T10:00:00", "2026-09-09T10:00:00", 0, 3)], []),
    # 零工时工序另有一段正时长报工：那一段照实占 M1/O1，与试调撞上。
    (0, [("2026-09-09T10:00:00", "2026-09-09T10:00:00", 0, 1), ("2026-09-09T10:00:00", "2026-09-09T11:00:00", 1, 2)],
     ["execution_resource_overlap", "machine_overlap", "operator_overlap"]),
    # 正工时工序的零时长报工不是合法点报工，占用区间无法证明。
    (HOUR_US // 3, [("2026-09-09T10:00:00", "2026-09-09T10:00:00", 0, 3)], ["execution_resource_interval_unknown"]),
])
def test_completed_outside_work_occupies_only_its_positive_reports(trial_case, unit_us, reports, expected):
    """B1 试调从只排了它的 v1 发起（09:00–12:00 在 M1/O1）；当前正式计划 v2 在 M1/O1 10:00 还排着范围外的 B2，B2 按
    ``reports`` 在 M1/O1 报齐 3 件。"""
    case = trial_case
    case.batch("B2")
    outside = case.operation("B2", setup_us=0, unit_us=unit_us)
    case.plan(1, [case.op_id], start="2026-09-09T09:00:00", end="2026-09-09T12:00:00")
    publish_official_plan(case.conn, 2, [
        {"op_id": outside, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T10:00:00" if unit_us == 0 else "2026-09-09T11:00:00"},
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T12:00:00", "end_time": "2026-09-09T15:00:00"},
    ])
    case.conn.commit()
    for index, (start, end, hours, quantity) in enumerate(reports):
        _created_report(case.command("create", case.task(2, outside), case.values(
            quantity, actual_start=start, actual_end=end, effective_processing_hours=hours), key=f"outside-report-{index}"))
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}})
    assert sorted(code for code, _task, _related in _occupancy_issues(draft)) == expected, draft["validation"]


def test_moved_row_completed_after_draft_keeps_its_actual_occupancy(trial_case):
    """建稿时 B1（08:00–11:00 在 M1/O1）与 B2（13:00–14:00 在 M2/O2）都未报工；B1 先移到 13:00 起，之后现场按原时段
    08:00–11:00 在 M1/O1 报齐 B1。B1 已发生的实绩留在它自己的历史占用上：B2 移进这段报真实生产重叠与对 B1 的人机重叠，
    紧接着它之后则不冲突。"""
    case = trial_case
    case.batch("B2")
    other = case.operation("B2", unit_us=HOUR_US // 3)
    publish_official_plan(case.conn, 1, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
        {"op_id": other, "machine_id": "M2", "operator_id": "O2",
         "start_time": "2026-09-09T13:00:00", "end_time": "2026-09-09T14:00:00"},
    ])
    case.conn.commit()
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}})
    first, second = _task_of(draft, "B1", 1), _task_of(draft, "B2", 1)
    moved = move(case, draft, first["operation_ref"], machine="M1", operator="O1", start="2026-09-09T13:00:00",
                 key="moved-completed-b1")
    _created_report(case.command("create", case.task(1, case.op_id), case.values(
        3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T11:00:00", effective_processing_hours=3)))
    after = move(case, read_draft(case.conn, moved["draft_ref"]), second["operation_ref"], machine="M1", operator="O1",
                 start="2026-09-09T11:00:00", key="moved-completed-b2-after")
    assert _occupancy_issues(after) == [], after["validation"]
    inside = move(case, after, second["operation_ref"], machine="M1", operator="O1", start="2026-09-09T08:30:00",
                  key="moved-completed-b2-inside")
    assert _occupancy_issues(inside) == [
        ("execution_resource_overlap", second["task_ref"], None),
        ("machine_overlap", second["task_ref"], first["task_ref"]),
        ("operator_overlap", second["task_ref"], first["task_ref"]),
    ], inside["validation"]


def test_occupancy_issue_limit_counts_distinct_issues(trial_case, monkeypatch):
    """范围外 B2 在 M1/O1 报了 3 段、4 件只完成 3 件，释放时间未知：试调 B1 用的设备与人员各核一次，同一行只记一条
    释放未知，不随报工段数与资源种类加倍；去重后的条数超过上限才整次拒绝，不截断冲突。"""
    case = trial_case
    case.batch("B2", quantity=4)
    started = case.operation("B2", unit_us=HOUR_US // 3)
    case.plan(1, [case.op_id], start="2026-09-09T10:00:00", end="2026-09-09T13:00:00")
    publish_official_plan(case.conn, 2, [
        {"op_id": started, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T09:20:00"},
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T13:00:00"},
    ])
    case.conn.commit()
    for index, (start, end) in enumerate((("08:00", "08:20"), ("08:20", "08:40"), ("08:40", "09:00"))):
        _created_report(case.command("create", case.task(2, started), case.values(
            1, actual_start="2026-09-09T" + start + ":00", actual_end="2026-09-09T" + end + ":00",
            effective_processing_hours=1 / 3), key=f"started-report-{index}"))
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}})
    task = _task_of(draft, "B1", 1)
    monkeypatch.setattr(schedule_occupancy_constraints, "MAX_OCCUPANCY_ISSUES", 1)
    assert _occupancy_issues(read_draft(case.conn, draft["draft_ref"])) == [
        ("execution_resource_release_unknown", task["task_ref"], None)]
    monkeypatch.setattr(schedule_occupancy_constraints, "MAX_OCCUPANCY_ISSUES", 0)
    with pytest.raises(WorkbenchCommandRejected) as error:
        read_draft(case.conn, draft["draft_ref"])
    assert (error.value.code, error.value.status) == ("validation_too_large", 413)


def test_completed_outside_work_occupies_its_actual_reports_not_its_old_reservation(trial_case):
    case = trial_case
    case.batch("B2")
    outside = case.operation("B2", unit_us=HOUR_US // 3)
    # 试调从只排了 B1 的上一版发起；当前正式计划还排着 B2，它不在试调里，是范围外的正式安排（v2 两道工序分时段不重叠）。
    case.plan(1, [case.op_id], start="2026-09-09T09:00:00", end="2026-09-09T12:00:00")
    publish_official_plan(case.conn, 2, [
        {"op_id": outside, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-09T14:00:00"},
    ])
    case.conn.commit()
    m2, o2 = case.ref("machine", "M2"), case.ref("operator", "O2")
    case.command("create", case.task(2, outside), case.values(3, actual_start="2026-09-09T08:00:00",
        actual_end="2026-09-09T09:00:00", effective_processing_hours=1, actual_machine_ref=m2, actual_operator_ref=o2))
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}})
    # 当前计划在 M1/O1 给 B2 预留到 11 点，实际 8–9 点已在 M2/O2 完工：M1/O1 9 点后已经空出来。
    assert not codes(draft) & {"machine_overlap", "operator_overlap", "execution_resource_overlap"}, draft["validation"]
    moved = changed(case, draft, start="2026-09-09T08:00:00")
    assert {"machine_overlap", "operator_overlap", "execution_resource_overlap"} <= codes(moved)


def test_live_validation_aligns_reports_and_reads_the_corrected_completion(trial_case):
    """B1 真实排产采用后分两段换机报齐，后段（09:00–11:00 在 M2/O2）先登记、前段（08:00–09:00 在 M1/O1）后登记：建稿按
    报工单号把各段实际时刻和人机对上，按完工实绩固定，各段只占自己的设备人员。之后后段完工更正为 10:30：旧稿重读按
    现场更正后的完工占用并报锚过期，建稿时的完工仍是 11:00。"""
    case = trial_case
    version = _adopted_candidate(case, "aligned-reports", "B1", start_date="2026-09-09")
    m1, o1 = case.ref("machine", "M1"), case.ref("operator", "O1")
    m2, o2 = case.ref("machine", "M2"), case.ref("operator", "O2")
    later = _created_report(case.command("create", case.task(version, case.op_id), case.values(
        2, actual_start="2026-09-09T09:00:00", actual_end="2026-09-09T11:00:00", effective_processing_hours=2,
        actual_machine_ref=m2, actual_operator_ref=o2)))
    earlier = _created_report(case.command("create", case.task(version, case.op_id), case.values(
        1, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=1)))
    draft = create(case, {"base": {"plan_ref": case.plan_ref(version)}}, key="aligned-reports-draft")
    task = _task_of(draft, "B1", 1)
    assert {report["report_ref"]: (report["actual_start"], report["actual_end"], report["actual_machine_ref"],
                                   report["actual_operator_ref"]) for report in task["execution"]["reports"]} == {
        later["report_ref"]: ("2026-09-09T09:00:00", "2026-09-09T11:00:00", m2, o2),
        earlier["report_ref"]: ("2026-09-09T08:00:00", "2026-09-09T09:00:00", m1, o1),
    }
    assert (task["execution_anchor"]["end"], task["execution_anchor"]["basis"]) == (
        "2026-09-09T11:00:00", "completed_actuals")
    reread = read_draft(case.conn, draft["draft_ref"])
    assert not codes(reread) & {"machine_overlap", "operator_overlap", "execution_resource_overlap"}, reread["validation"]
    for kind, key, hours in (("machine", "M1", 1.0), ("operator", "O1", 1.0), ("machine", "M2", 2.0),
                             ("operator", "O2", 2.0)):
        assert _occupied_hours(reread, case, kind, key) == pytest.approx(hours)

    corrected = case.command("correct", later["report_ref"], {
        "original_revision_ref": later["revision_ref"],
        "actual_end": "2026-09-09T10:30:00",
        "effective_processing_hours": 1.5,
        "reason": "更正后段完工时间",
    })
    assert corrected["result"] == "committed", corrected
    after_correct = read_draft(case.conn, draft["draft_ref"])
    task = _task_of(after_correct, "B1", 1)
    assert task["execution_at_creation"]["confirmed_finish"] == "2026-09-09T11:00:00"
    assert task["execution"]["confirmed_finish"] == "2026-09-09T10:30:00"
    assert "scenario_execution_anchor_outdated" in _task_codes(after_correct, task), after_correct["validation"]
    assert _occupied_hours(after_correct, case, "machine", "M2") == pytest.approx(1.5)
    assert _occupied_hours(after_correct, case, "operator", "O2") == pytest.approx(1.5)


def test_started_internal_report_without_operator_reports_resource_and_release_unknown(trial_case):
    case = trial_case
    case.batch("B2")
    started = case.operation("B2", unit_us=HOUR_US // 3)
    publish_official_plan(case.conn, 1, [
        {"op_id": started, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T09:00:00"},
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T09:00:00", "end_time": "2026-09-09T12:00:00"},
    ])
    case.conn.commit()
    # 自制进行中报工允许暂不填人员：已知设备 M1 释放时间未知，未填的实际人员报资源不明。
    outcome = case.command("create", case.task(1, started), case.values(
        1, actual_start="2026-09-09T08:00:00", actual_end=None, effective_processing_hours=None,
        actual_machine_ref=case.ref("machine", "M1"), actual_operator_ref=None))
    assert outcome["result"] == "committed", outcome
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}})
    assert {"execution_resource_unknown", "execution_resource_release_unknown"} <= codes(draft), draft["validation"]


def test_operation_deleted_after_draft_reports_identity_changed(trial_case):
    case = trial_case
    case.batch("B2")
    case.operation("B2", unit_us=HOUR_US // 3)
    case.conn.commit()
    accepted = case.accept(settings=case.settings("B1", "B2"))
    candidate_ref = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))["candidates"][0]["candidate_ref"]
    draft = create(case, {"base": {"candidate_ref": candidate_ref}})
    assert "operation_identity_changed" not in codes(draft)
    b2_ref = case.ref("batch", "B2")
    task, = [task for task in draft["tasks"] if task["batch_ref"] == b2_ref]
    delete_batch(case.conn, "B2")
    # 建草稿后这道未入正式计划的批次经公开批量删除删掉，它的永久编号已停用：只有它报“已删除或被替换”，
    # 其卡片 execution 冻结在建稿准入时点，不再带入现场删除后的 target_quantity_unknown / operation_retired。
    reread = read_draft(case.conn, draft["draft_ref"])
    assert [item["task_ref"] for item in reread["validation"]["issues"]
            if item["code"] == "operation_identity_changed"] == [task["task_ref"]]
    retired_task, = [item for item in reread["tasks"] if item["task_ref"] == task["task_ref"]]
    assert [item["code"] for item in retired_task["edit_context"]["blocked_reasons"]] == [
        "operation_identity_changed"
    ]
    assert retired_task["execution"] == task["execution_at_creation"]
    assert retired_task["execution"]["data_gaps"] == []
    # 停用的行不再占资源，但资源窗口仍覆盖全部当前行（含这一行）的最早开始到最晚结束。
    assert (reread["capacity"]["start"], reread["capacity"]["end"]) == (
        min(item["start"] for item in reread["tasks"]), max(item["end"] for item in reread["tasks"]))


def _plan_after_completed_first(case, version, second, start, end):
    """第 ``version`` 版正式计划：已完工的第 1 道按实绩（08:00 至 10:00）作执行种子行保留，第 2 道排在 ``start`` 至 ``end``。"""
    publish_official_plan(case.conn, version, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1", "basis_kind": "execution_seed",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
        {"op_id": second, "machine_id": "M1", "operator_id": "O1", "start_time": start, "end_time": end},
    ])
    case.conn.commit()


def test_completed_predecessor_bounds_start_by_its_confirmed_finish(trial_case):
    """正式计划只会整批排进批次的全部工序：前一道已完工时按实绩作执行种子行留在这一版里，试调按它锚定的实绩完工判先后。"""
    case = trial_case
    second = case.operation(seq=2, unit_us=HOUR_US)
    publish_official_plan(case.conn, 1, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
        {"op_id": second, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-09T14:00:00"},
    ])
    case.conn.commit()
    case.command("create", case.task(1, case.op_id), case.values(3, actual_start="2026-09-09T08:00:00",
                                                                  actual_end="2026-09-09T10:00:00"))
    # 前一道已确认 10 点完工：9 点开工早于它完工，10 点开工不冲突。
    _plan_after_completed_first(case, 2, second, "2026-09-09T09:00:00", "2026-09-09T12:00:00")
    assert "precedence_violation" in codes(create(case, {"base": {"plan_ref": case.plan_ref(2)}}))
    _plan_after_completed_first(case, 3, second, "2026-09-09T10:00:00", "2026-09-09T13:00:00")
    late = create(case, {"base": {"plan_ref": case.plan_ref(3)}}, key="trial-create-00000002")
    assert not codes(late) & {"precedence_violation", "predecessor_missing"}, late["validation"]


def test_report_without_end_is_unfinished_and_blocks_release(trial_case):
    case = trial_case
    case.batch("B2")
    outside = case.operation("B2", unit_us=HOUR_US // 3)
    case.plan(1, [outside], start="2026-09-09T08:00:00", end="2026-09-09T09:00:00")
    case.command("create", case.task(1, outside), case.values(3, actual_start="2026-09-09T08:00:00", actual_end=None,
                                                              effective_processing_hours=1))
    case.plan(2, [case.op_id], start="2026-09-09T09:00:00", end="2026-09-09T12:00:00")
    draft = create(case, {"base": {"plan_ref": case.plan_ref(2)}})
    # 数量已满但缺终点不算整道完工：M1/O1 的释放时间未知，不能借整道首尾推测。
    assert "execution_resource_release_unknown" in codes(draft)
    assert "execution_resource_release_unknown" not in codes(changed(case, draft))


def test_completed_multi_resource_seed_occupies_each_report_segment(trial_case):
    case = trial_case
    case.batch("B2")
    outside = case.operation("B2", unit_us=HOUR_US // 3)
    case.plan(1, [case.op_id], start="2026-09-09T08:00:00", end="2026-09-09T11:00:00")
    m2, o2 = case.ref("machine", "M2"), case.ref("operator", "O2")
    case.command("create", case.task(1, case.op_id), case.values(1, actual_start="2026-09-09T08:00:00",
        actual_end="2026-09-09T09:00:00", effective_processing_hours=1))
    case.command("create", case.task(1, case.op_id), case.values(2, actual_start="2026-09-09T09:00:00",
        actual_end="2026-09-09T11:00:00", effective_processing_hours=2, actual_machine_ref=m2, actual_operator_ref=o2))
    # 当前正式计划把 B2 排在 M1/O1 的 9:30–10:30；试调从只排了 B1 的上一版发起，B2 是范围外的正式安排。
    publish_official_plan(case.conn, 2, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
        {"op_id": outside, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T09:30:00", "end_time": "2026-09-09T10:30:00"},
    ])
    case.conn.commit()
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}})
    task, = draft["tasks"]
    assert task["execution_anchor"]["basis"] == "completed_actuals"
    assert (task["machine_ref"], task["start"], task["end"]) == (case.ref("machine", "M1"), "2026-09-09T08:00:00",
                                                                 "2026-09-09T11:00:00")
    # 任务头保留首段资源与首尾时间；实际只在 8–9 点占 M1/O1，9–11 点占 M2/O2。
    assert not codes(draft) & {"machine_overlap", "operator_overlap", "execution_resource_overlap"}, draft["validation"]
    hours = {row["resource_ref"]: row["arranged_hours"] for row in draft["capacity"]["resources"]}
    assert hours[case.ref("machine", "M1")] == hours[case.ref("operator", "O1")] == 1
    assert hours[m2] == hours[o2] == 2
    update_schedule_rows(case.conn, 2, where="op_id = ?", params=(outside,), machine_id="M2", operator_id="O2", sync_history=False)
    case.conn.commit()
    assert {"machine_overlap", "operator_overlap"} <= codes(read_draft(case.conn, draft["draft_ref"]))


def test_trial_downtime_validation_reports_active_overlap_and_ignores_cancelled_rows(trial_case):
    case = trial_case
    draft = create(case)
    window = (datetime_to_us(datetime(2026, 9, 9, 9)), datetime_to_us(datetime(2026, 9, 9, 10)))
    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id,start_time,end_time,start_us,end_us,reason_code,status) "
        "VALUES ('M1','2026-09-09 09:00:00','2026-09-09 10:00:00',?,?,'maintenance','cancelled')",
        window,
    )
    case.conn.commit()
    assert "machine_downtime" not in codes(read_draft(case.conn, draft["draft_ref"]))

    case.conn.execute("UPDATE MachineDowntimes SET status='active'")
    case.conn.commit()
    overlapped = read_draft(case.conn, draft["draft_ref"])
    assert "machine_downtime" in codes(overlapped)
    assert "calendar_unproven" not in codes(overlapped)


def test_hold_window_zero_duration_point_arrangement_is_editable_with_override_warning(trial_case):
    # 不重排时段里的合法零工时点事件（准备/单件工时均为 0）作为窗口种子保留且允许试调改动（改后出黄灯、可保存可采用）。
    case = trial_case
    point = case.operation(seq=2, setup_us=0, unit_us=0)
    case.config(freeze_window_enabled="yes", freeze_window_days=2)
    intent = official(case)
    insert_schedule_rows(case.conn, 1, [{"op_id": point, "machine_id": "M1", "operator_id": "O1",
                                         "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-09T11:00:00"}])
    case.conn.commit()
    data = read_draft(case.conn, create(case, intent)["draft_ref"])
    assert [task["edit_context"] for task in data["tasks"]] == [
        {"can_change": True, "blocked_reasons": [], "pause_constraint": None}
    ] * 2
    moved = changed(case, data, start="2026-09-14T11:00:00", machine="M1", operator="O1", task=1,
                    key="hold-point-move-01")
    assert moved["validation"]["constraints_status"] == "warning"
    assert [row["code"] for row in moved["validation"]["issues"]] == ["hold_window_override"]
    saved = written_scenario(service(case.conn), service(case.conn).save(
        moved["draft_ref"], {"name": "Moved point seed"}, moved["write_context"]["write_token"], "hold-point-save-01"
    ))
    assert saved["frozen_operation_refs"] == [moved["tasks"][0]["operation_ref"]]
    adopter = adoption_service(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["status"] == "warning" and checked["validation"]["can_adopt"] is True
    adopted = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"], "hold-point-adopt-01", INTENT)
    assert adopted["result"] == "committed", adopted


def _external_trial(case):
    """B1 第 2 道外协（周期 2 天）接在第 1 道之后进正式计划；发布的外协计划行不记设备人员。"""
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','Heat treatment','external')")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT')")
    insert_row(case.conn, "ExternalGroups", dict(group_id="EG", part_no="P1", start_seq=2, end_seq=2,
               merge_mode="separate", total_us=None, supplier_id="S1"))
    insert_row(case.conn, "PartOperations", dict(part_no="P1", seq=2, op_type_id="EXT", op_type_name="Heat treatment",
               source="external", supplier_id="S1", ext_group_id="EG", ext_us=2 * DAY_US, setup_us=None, unit_us=None,
               status="active"))
    external = case.operation(seq=2, op_type_id="EXT", op_type_name="Heat treatment", source="external",
                              supplier_id="S1", machine_id=None, operator_id=None, setup_us=None, unit_us=None, ext_us=2 * DAY_US)
    publish_official_plan(case.conn, 1, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
        {"op_id": external, "machine_id": None, "operator_id": None,
         "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-11T11:00:00"}])
    case.conn.commit()
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}})
    return draft, next(index for index, row in enumerate(draft["tasks"]) if row["source"] == "external")


def test_adjusting_an_external_start_moves_its_return_by_the_cycle(trial_case):
    case = trial_case
    draft, task = _external_trial(case)
    moved = changed(case, draft, start="2026-09-12T11:00:00", machine=None, operator=None, task=task)
    assert (moved["tasks"][task]["start"], moved["tasks"][task]["end"]) == ("2026-09-12T11:00:00", "2026-09-14T11:00:00")


def test_changing_an_external_row_onto_a_machine_is_rejected_at_the_write_boundary(trial_case):
    """把外协行改到设备 M3：试调改动的公开写入口在写边界以 422 拒绝外协带内部资源。"""
    case = trial_case
    draft, task = _external_trial(case)
    response = api(case).post(f"{BASE}/drafts/{draft['draft_ref']}/change", json={
        "request_key": "trial-change-00000001", "write_token": draft["write_context"]["write_token"],
        "input": {"task_ref": draft["tasks"][task]["task_ref"], "machine_ref": case.ref("machine", "M3"),
                  "operator_ref": None, "start": "2026-09-12T11:00:00", "cascade_downstream": False}})
    assert response.status_code == 422, response.get_json()
    assert response.get_json()["error"]["code"] == "external_internal_resource"


def test_moving_a_point_outside_the_shift_is_point_calendar_conflict(trial_case):
    case = trial_case
    point = case.operation(seq=2, setup_us=0, unit_us=0)
    intent = official(case)
    insert_schedule_rows(case.conn, 1, [{"op_id": point, "machine_id": "M1", "operator_id": "O1",
                                         "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-09T11:00:00"}])
    case.conn.commit()
    draft = create(case, intent)
    task = next(index for index, row in enumerate(draft["tasks"]) if row["start"] == row["end"])
    moved = changed(case, draft, start="2026-09-10T09:00:00", machine="M1", operator="O1", task=task)
    assert moved["tasks"][task]["start"] == moved["tasks"][task]["end"] == "2026-09-10T09:00:00"
    # 班次 08:00-16:00：20:00 的点时间不在允许班次内，拒绝而不推迟完工。
    with pytest.raises(WorkbenchCommandRejected) as caught:
        change(case, moved, start="2026-09-10T20:00:00", machine="M1", operator="O1", task=task, key="trial-change-00000002")
    assert (caught.value.code, caught.value.status) == ("point_calendar_conflict", 422)


def test_voided_source_actual_anchor_blocks_edit_and_adoption_without_bypass(trial_case):
    """M3-2（P0）：候选或正式计划来源的 15 分钟实绩锚在 T1 撤销后，试调显式报 scenario_execution_anchor_outdated，
    不免除工时校验，且阻断该行编辑与正式采用。"""
    from tests.workbench.run_candidate_adoption_support import INTENT
    from tests.workbench.run_candidate_adoption_support import service as candidate_adopter
    from tests.workbench.trial_adoption_support import service as trial_adopter

    case = trial_case
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2", unit_us=HOUR_US)
    case.conn.commit()
    worker = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST)
    adopter = candidate_adopter(case.conn)

    # 1. 发布 V1，然后 B1（标准 3 小时）按 15 分钟实际报工完工。
    r_v1 = worker.execute(
        case.accept(key="m32-v1-run-req-0001", settings=case.settings("B1", "B2", start_date="2026-09-09"))["run_ref"], admit_claim=nullcontext(True)
    )
    cand_v1 = r_v1["candidates"][0]["candidate_ref"]
    v1_prev = adopter.preview(cand_v1)
    v1 = adopter.adopt(cand_v1, v1_prev["write_context"]["write_token"], "m32-v1-adopt-req-01", INTENT)["data"]["official_plan"]
    rep = case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(
            3,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T08:15:00",
            effective_processing_hours=0.25,
        ),
    )["data"]["rows"][0]

    # 2. 基于 15 分钟实绩生成候选 C1（尚未采用为新正式计划）。
    r_v2 = worker.execute(
        case.accept(key="m32-v2-run-req-0001", settings=case.settings("B1", "B2", start_date="2026-09-09"))["run_ref"], admit_claim=nullcontext(True)
    )
    cand_actual = r_v2["candidates"][0]["candidate_ref"]

    # 3. T1 合法撤销该 15 分钟报工，B1 回到 unreported。
    voided = case.command(
        "report_void",
        rep["report_ref"],
        {"original_revision_ref": rep["revision_ref"], "reason": "误报撤销", "declared_operator": "班组长"},
    )
    assert voided["result"] == "committed", voided

    # 4. 候选来源建试调：阻断编辑与采用，且不赋予免工时校验通行证。
    draft = create(case, {"base": {"candidate_ref": cand_actual}}, key="m32-trial-create-cand-01")
    b1_idx, b1_task = next((i, t) for i, t in enumerate(draft["tasks"]) if t["batch_id"] == "B1")
    assert b1_task["edit_context"]["can_change"] is False
    assert b1_task["edit_context"]["blocked_reasons"][0]["code"] == "scenario_execution_anchor_outdated"
    issue_codes = codes(draft)
    assert "scenario_execution_anchor_outdated" in issue_codes, draft["validation"]
    assert "calendar_duration_conflict" in issue_codes, draft["validation"]
    with pytest.raises(WorkbenchCommandRejected) as edit_err:
        change(case, draft, task=b1_idx, start="2026-09-09T13:00:00", machine="M1", operator="O1", key="m32-trial-edit-cand-01")
    assert edit_err.value.code == "scenario_execution_anchor_outdated"

    saved = service(case.conn).save(
        draft["draft_ref"],
        {"name": "Outdated candidate"},
        draft["write_context"]["write_token"],
        "m32-trial-save-cand-01",
    )["data"]
    checked = trial_adopter(case.conn).preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is False
    assert "scenario_execution_anchor_outdated" in {item["code"] for item in checked["validation"]["issues"]}


def test_saved_scenario_adopt_preview_reports_outdated_anchor_after_report_void(trial_case):
    """R8 MINOR 1：已保存试调方案在报工撤销后，adopt-preview 保留 snapshot_stale 并同时交付 scenario_execution_anchor_outdated 工序诊断。"""
    from tests.workbench.run_candidate_adoption_support import INTENT as CANDIDATE_INTENT
    from tests.workbench.run_candidate_adoption_support import service as candidate_adopter
    from tests.workbench.trial_adoption_support import service as trial_adopter

    case = trial_case
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2", unit_us=HOUR_US)
    case.conn.commit()
    worker = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST)
    adopter = candidate_adopter(case.conn)

    r_v1 = worker.execute(
        case.accept(key="r8-min1-v1-run-01", settings=case.settings("B1", "B2", start_date="2026-09-09"))["run_ref"], admit_claim=nullcontext(True)
    )
    cand_v1 = r_v1["candidates"][0]["candidate_ref"]
    v1_prev = adopter.preview(cand_v1)
    v1 = adopter.adopt(cand_v1, v1_prev["write_context"]["write_token"], "r8-min1-v1-adopt", CANDIDATE_INTENT)[
        "data"
    ]["official_plan"]

    # B1 完工报工后基于 v1 建试调草稿并保存方案。
    rep = case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(
            3,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T09:00:00",
            effective_processing_hours=1.0,
        ),
    )["data"]["rows"][0]
    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="r8-min1-trial-create")
    saved = written_scenario(service(case.conn), service(case.conn).save(
        draft["draft_ref"],
        {"name": "Saved before void"},
        draft["write_context"]["write_token"],
        "r8-min1-trial-save",
    ))
    b1_scenario_task = next(row for row in saved["tasks"] if row["batch_id"] == "B1")

    # 保存方案后撤销 B1 报工，adopt-preview 保留顶层 snapshot_stale 同时带出 B1 的 scenario_execution_anchor_outdated。
    voided = case.command(
        "report_void",
        rep["report_ref"],
        {"original_revision_ref": rep["revision_ref"], "reason": "保存方案后撤销", "declared_operator": "班组长"},
    )
    assert voided["result"] == "committed", voided

    checked = trial_adopter(case.conn).preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is False
    issues = checked["validation"]["issues"]
    assert issues[0]["code"] == "snapshot_stale"
    outdated = [item for item in issues if item["code"] == "scenario_execution_anchor_outdated"]
    assert len(outdated) == 1
    assert outdated[0]["task_ref"] == b1_scenario_task["task_ref"]


def test_partial_report_on_sibling_batch_preserves_merged_external_anchor(trial_case):
    """R8 MINOR 2：按批次隔离执行锚解析，B2 部分报工阻断采用的同时绝不误伤 B1 有效合并外协锚。"""
    case = trial_case
    _members, movable = _mixed_external_cycle(case)
    # B2 仅登记部分报工（1/3 未完工），使 B2 执行锚校验失败。
    case.command(
        "create",
        case.task(1, movable),
        case.values(
            1,
            actual_start="2026-09-09T11:00:00",
            actual_end="2026-09-09T11:15:00",
            effective_processing_hours=0.25,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )

    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="r8-min2-batch-isolation")
    issue_codes = codes(draft)
    assert "wip_eta_expired" in issue_codes, draft["validation"]
    assert "scenario_execution_anchor_outdated" not in issue_codes, draft["validation"]

    derived = next(task for task in draft["tasks"] if task["batch_id"] == "B1" and task["sequence"] == 3)
    assert derived["execution_anchor"]["basis"] == "merged_external_actuals"
    assert (derived["start"], derived["end"]) == ("2026-09-09T11:00:00", "2026-09-10T11:30:00")
    assert derived["edit_context"]["can_change"] is False
    assert derived["edit_context"]["blocked_reasons"][0]["code"] == "execution_protected"


def test_post_hoc_report_does_not_overwrite_official_before_changeovers(trial_case):
    """R9 MAJOR 4：正式计划 v1 的原安排为 planned，T1 事后多段报工完工后建试调，before 原换型仍严格按 T0 原计划单段，不被 T1 实绩篡改。"""
    case = trial_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2')")
    case.batch("B2")
    op2 = case.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
        "VALUES ('OP-B2-T2','B2',1,'T2','Milling','internal',0,3600000000)"
    ).lastrowid
    assert op2 is not None
    insert_schedule_rows(
        case.conn,
        1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
            {"op_id": op2, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-09T14:00:00"},
        ],
    )
    case.conn.commit()
    # T1：B1 改在 M2 上做完（08:00-11:00，恰好与原时间相同但实绩换到 M2，不再占用 M1）。
    # 原计划 v1（T0）在 M1 上是 T1 -> T2（1 次换型）；T1 实绩后 M1 上仅剩 T2（0 次换型）。
    case.command(
        "create",
        case.task(1, case.op_id),
        case.values(
            3,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T11:00:00",
            effective_processing_hours=3.0,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="r9-maj4-before-changeover")
    changeovers = draft["comparison"]["changeover_common"]
    assert changeovers["before"]["count"] == 1
    assert changeovers["after"]["count"] == 0


def test_partial_report_anchor_error_isolates_faulty_batch_delivery_from_healthy_siblings(trial_case):
    """R9 MAJOR 5：单批部分报工导致执行锚失败时，仅该故障批次交付标 unknown，健康兄弟批次完整保留确认交付。"""
    case = trial_case
    _members, movable = _mixed_external_cycle(case)
    b2_task_v1 = case.task(1, movable)
    case.command(
        "create",
        b2_task_v1,
        case.values(
            1,
            actual_start="2026-09-09T11:00:00",
            actual_end="2026-09-09T11:15:00",
            effective_processing_hours=0.25,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="r9-maj5-batch-delivery")
    assert draft["validation"]["constraints_status"] == "blocked"
    anchor_issues = [item for item in draft["validation"]["issues"] if item["code"] == "wip_eta_expired"]
    assert len(anchor_issues) == 1
    b2_trial_task = next(task for task in draft["tasks"] if task["batch_id"] == "B2")
    assert anchor_issues[0]["batch_id"] == "B2"
    assert anchor_issues[0]["task_ref"] == b2_trial_task["task_ref"]

    by_batch = {row["batch_id"]: row for row in draft["impacts"]}
    assert "trial_constraints_blocked" in by_batch["B2"]["after"]["issues"]
    assert by_batch["B2"]["new_finish_at"] is None
    assert "trial_constraints_blocked" not in by_batch["B1"]["after"]["issues"]
    assert by_batch["B1"]["new_finish_at"] is not None


def test_voiding_second_report_to_partial_reports_outdated_anchor_while_remark_edit_does_not(trial_case):
    """R9 MINOR 3 后端：2 笔报工完工建稿存方案后，仅改备注不误判失效锚；撤第 2 笔剩 partial 时 adopt-preview 交付带 task_ref 的 scenario_execution_anchor_outdated。"""
    from tests.workbench.run_candidate_adoption_support import INTENT as CANDIDATE_INTENT
    from tests.workbench.run_candidate_adoption_support import service as candidate_adopter
    from tests.workbench.trial_adoption_support import service as trial_adopter

    case = trial_case
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2", unit_us=HOUR_US)
    case.conn.commit()
    worker = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST)
    adopter = candidate_adopter(case.conn)

    r_v1 = worker.execute(
        case.accept(key="r9-min3-v1-run-01", settings=case.settings("B1", "B2", start_date="2026-09-09"))["run_ref"], admit_claim=nullcontext(True)
    )
    cand_v1 = r_v1["candidates"][0]["candidate_ref"]
    v1_prev = adopter.preview(cand_v1)
    v1 = adopter.adopt(cand_v1, v1_prev["write_context"]["write_token"], "r9-min3-v1-adopt", CANDIDATE_INTENT)[
        "data"
    ]["official_plan"]

    # B1 3 件分两笔报工完工（1 + 2）。
    v1_task = case.task(v1["version"], case.op_id)
    case.command(
        "create",
        v1_task,
        case.values(
            1,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T08:30:00",
            effective_processing_hours=0.5,
        ),
    )
    rep2 = case.command(
        "create",
        v1_task,
        case.values(
            2,
            actual_start="2026-09-09T08:30:00",
            actual_end="2026-09-09T09:30:00",
            effective_processing_hours=1.0,
        ),
    )["data"]["rows"][0]

    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="r9-min3-trial-create")
    saved = written_scenario(service(case.conn), service(case.conn).save(
        draft["draft_ref"],
        {"name": "Two reports completed"},
        draft["write_context"]["write_token"],
        "r9-min3-trial-save",
    ))
    b1_scenario_task = next(row for row in saved["tasks"] if row["batch_id"] == "B1")

    # 1. 仅更正备注（起止时间与资源未变）：不误报 scenario_execution_anchor_outdated，也不再误报 snapshot_stale，仍可采用。
    corrected = case.command(
        "correct",
        rep2["report_ref"],
        {
            "original_revision_ref": rep2["revision_ref"],
            "completed_quantity": 2,
            "actual_start": "2026-09-09T08:30:00",
            "actual_end": "2026-09-09T09:30:00",
            "effective_processing_hours": 1.0,
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
            "remark": "补充说明",
            "reason": "补写备注",
            "declared_operator": "班组长",
        },
    )
    assert corrected["result"] == "committed", corrected
    rep2_rev = corrected["data"]["rows"][0]["revision_ref"]
    checked_remark = trial_adopter(case.conn).preview(saved["scenario_ref"])
    assert checked_remark["validation"]["can_adopt"] is True, checked_remark["validation"]
    assert checked_remark["validation"]["issues"] == []

    # 2. 撤销第 2 笔报工（剩 partial 1/3）：adopt-preview 保留 snapshot_stale 同时交付带 task_ref 的 scenario_execution_anchor_outdated。
    voided = case.command(
        "report_void",
        rep2["report_ref"],
        {"original_revision_ref": rep2_rev, "reason": "撤回后笔", "declared_operator": "班组长"},
    )
    assert voided["result"] == "committed", voided
    checked_partial = trial_adopter(case.conn).preview(saved["scenario_ref"])
    assert checked_partial["validation"]["can_adopt"] is False
    issues = checked_partial["validation"]["issues"]
    assert issues[0]["code"] == "snapshot_stale"
    outdated = [item for item in issues if item["code"] == "scenario_execution_anchor_outdated"]
    assert len(outdated) == 1
    assert outdated[0]["task_ref"] == b1_scenario_task["task_ref"]


def test_trial_capacity_treats_parallel_actual_seeds_as_non_conflict(trial_case):
    """R9 MAJOR 3 试调侧：两道已完工实绩一人看两机并行时，trial_capacity 视其为历史实占，不计排程冲突。"""
    case = trial_case
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2')")
    case.batch("B2")
    op2 = case.operation("B2", machine_id="M2", operator_id="O1", unit_us=HOUR_US)
    insert_schedule_rows(
        case.conn,
        1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
            {"op_id": op2, "machine_id": "M2", "operator_id": "O1",
             "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T12:00:00"},
        ],
    )
    case.conn.commit()
    case.command(
        "create",
        case.task(1, case.op_id),
        case.values(
            3,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T10:00:00",
            effective_processing_hours=2.0,
            actual_machine_ref=case.ref("machine", "M1"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )
    case.command(
        "create",
        case.task(1, op2),
        case.values(
            3,
            actual_start="2026-09-09T09:00:00",
            actual_end="2026-09-09T11:00:00",
            effective_processing_hours=2.0,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="r9-maj3-trial-cap")
    o1 = next(
        row for row in draft["capacity"]["resources"]
        if row["resource_type"] == "operator" and row["resource_ref"] == case.ref("operator", "O1")
    )
    assert o1["arranged_hours"] == pytest.approx(4.0)
    assert o1["occupied_hours"] == pytest.approx(3.0)
    assert o1["overlap_hours"] == 0.0
    assert o1["window_metrics"]["conflict"] is False


def test_split_merged_external_cycle_blocks_trial_and_surfaces_in_stale_adoption_preview(trial_case):
    """R9 MAJOR 1 试调侧：合并外协同组实绩周期分裂时，新建试调不结案且报 external_cycle_actuals_differ（不连坐健康兄弟批）；
    已保存试调方案（含在行内与在正式计划行外两类）在 adopt-preview 提前出口保留 snapshot_stale 同时附带 external_cycle_actuals_differ 诊断。"""
    case = trial_case
    members, _movable = _mixed_external_cycle(case)
    # 先按同周期完成第二道合并外协报工，使全组起止一致（合法稳态）。
    rep_second = case.command(
        "create",
        case.task(1, members[1]),
        case.external_values(3, actual_start="2026-09-09T11:00:00", actual_end="2026-09-10T11:30:00"),
    )["data"]["rows"][0]

    # 1. 分裂前保存一份覆盖全版（含 B1 与 B2）的试调方案，以及一份仅含 B2 候选的试调方案（B1 在试调行外、但仍在正式计划中）。
    draft_full = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="r9-maj1-trial-full-create")
    saved_full = service(case.conn).save(
        draft_full["draft_ref"],
        {"name": "Full before external split"},
        draft_full["write_context"]["write_token"],
        "r9-maj1-trial-full-save",
    )["data"]
    run_b2 = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        case.accept(key="r9-maj1-run-b2-0001", settings=case.settings("B2", start_date="2026-09-09"))["run_ref"], admit_claim=nullcontext(True)
    )
    cand_b2 = run_b2["candidates"][0]["candidate_ref"]
    draft_b2 = create(case, {"base": {"candidate_ref": cand_b2}}, key="r9-maj1-trial-b2-create")
    saved_b2 = service(case.conn).save(
        draft_b2["draft_ref"],
        {"name": "B2 candidate before external split"},
        draft_b2["write_context"]["write_token"],
        "r9-maj1-trial-b2-save",
    )["data"]

    # 2. 现场更正合并外协第二道完工时刻（只改了一道尚未改齐另一道），造成同组周期分裂。
    corrected = case.command(
        "correct",
        rep_second["report_ref"],
        {
            "original_revision_ref": rep_second["revision_ref"],
            "actual_end": "2026-09-10T12:00:00",
            "reason": "现场先更正第二道回厂时间",
            "declared_operator": "班组长",
        },
    )
    assert corrected["result"] == "committed", corrected

    # 3. 含 B1 的全版方案报 snapshot_stale 并附带 B1 分裂诊断；仅含 B2 的方案由外批现场复核直接报 B1 的 external_cycle_actuals_differ。
    checked_full = adoption_service(case.conn).preview(saved_full["scenario_ref"])
    assert checked_full["validation"]["can_adopt"] is False
    full_issues = checked_full["validation"]["issues"]
    assert full_issues[0]["code"] == "snapshot_stale", full_issues
    full_splits = [item for item in full_issues if item["code"] == "external_cycle_actuals_differ"]
    assert len(full_splits) == 1 and full_splits[0]["batch_id"] == "B1", full_issues

    checked_b2 = adoption_service(case.conn).preview(saved_b2["scenario_ref"])
    assert checked_b2["validation"]["can_adopt"] is False
    b2_splits = [item for item in checked_b2["validation"]["issues"] if item["code"] == "external_cycle_actuals_differ"]
    assert len(b2_splits) == 1 and b2_splits[0]["batch_id"] == "B1", checked_b2["validation"]["issues"]

    # 4. 分裂后新建试调：B1 不结案、不生成 completed_actuals 锚，产出带 batch_id 与首成员 task_ref 的 external_cycle_actuals_differ，且不连坐 B2 交付。
    draft_after = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="r9-maj1-trial-after-split")
    assert draft_after["validation"]["constraints_status"] == "blocked"
    split_issues = [item for item in draft_after["validation"]["issues"] if item["code"] == "external_cycle_actuals_differ"]
    assert len(split_issues) == 1, draft_after["validation"]
    first_ext_task = next(task for task in draft_after["tasks"] if task["batch_id"] == "B1" and task["sequence"] == 2)
    assert split_issues[0]["batch_id"] == "B1"
    assert split_issues[0]["task_ref"] == first_ext_task["task_ref"]
    assert "execution_anchor" not in first_ext_task
    by_batch = {row["batch_id"]: row for row in draft_after["impacts"]}
    assert "trial_constraints_blocked" in by_batch["B1"]["after"]["issues"]
    assert "trial_constraints_blocked" not in by_batch["B2"]["after"]["issues"]
    assert by_batch["B2"]["new_finish_at"] is not None

    # 5. 现场把第二道回厂时间也更正回 11:30，两道一致、分裂消除：分裂诊断是每次核对的实时结果，不随草稿准入冻结，
    #    重读分裂时建的草稿不再带它。
    rejoined = case.command(
        "correct",
        rep_second["report_ref"],
        {
            "original_revision_ref": corrected["data"]["rows"][0]["revision_ref"],
            "actual_end": "2026-09-10T11:30:00",
            "reason": "现场把第二道回厂时间更正一致",
            "declared_operator": "班组长",
        },
    )
    assert rejoined["result"] == "committed", rejoined
    reread = read_draft(case.conn, draft_after["draft_ref"])
    assert "external_cycle_actuals_differ" not in codes(reread), reread["validation"]


def test_split_merged_cycle_in_a_batch_replaced_before_the_draft_stays_out_of_its_trial(trial_case):
    """旧候选只排了 B1 还没报工的第 1 道；之后 B1 的工艺补进合并外协组、又改了第 1 道的工时，经公开批次工序同步按模板
    补齐 B1 并替换第 1 道（旧工序随之退役），新工序排进正式计划并报工，两道回厂时间不一致。旧工序在建稿前已被替换，不参与本次试调：基于这份候选的建稿
    预检、建稿、打开草稿都不报 B1 的分裂与身份问题，旧任务只读并说明已删除或被替换，交付对比不拦 B1。整稿没有参与的
    工序，保存后采用预检返回 no_eligible_operations；报工再变按现场已变返回 snapshot_stale，并补报试调以外 B1 的
    分裂；正式计划换版则点查版本直接返回 trial_baseline_changed。"""
    case = trial_case
    base = candidate(case)
    members = _merged_external_members(case)
    # 第 1 道换型 1.5 小时、单件半小时，整批 3 件的总工时与原来一样是 3 小时。
    revise_template_hours(case.conn, "late-merged-split-template-hours", {1: {"setup_hours": 1.5, "unit_hours": 0.5}})
    case.op_id, *kept = sync_operations(case, "B1", "late-merged-split-resync-01")
    assert kept == members
    case.plan(1, [case.op_id, *members], end="2026-09-09T11:00:00")
    update_schedule_rows(
        case.conn, 1, where="op_id IN (?, ?)", params=tuple(members),
        machine_id=None, operator_id=None, start_time="2026-09-09T11:00:00", end_time="2026-09-10T11:00:00",
    )
    case.conn.commit()
    reports = [
        case.command("create", case.task(1, member), case.external_values(
            3, actual_start="2026-09-09T11:00:00", actual_end="2026-09-10T11:30:00"))["data"]["rows"][0]
        for member in members
    ]
    corrected = case.command("correct", reports[1]["report_ref"], {
        "original_revision_ref": reports[1]["revision_ref"], "actual_end": "2026-09-10T12:00:00",
        "reason": "现场先更正第二道回厂时间", "declared_operator": "班组长"})
    assert corrected["result"] == "committed", corrected

    def adoption_codes(scenario_ref):
        checked = adoption_service(case.conn).preview(scenario_ref)
        assert checked["validation"]["can_adopt"] is False
        return [item["code"] for item in checked["validation"]["issues"]]

    preview = service(case.conn).preview_create(base)
    assert preview["validation"]["issues"] == [], preview["validation"]
    created = service(case.conn).create(base, preview["write_context"]["write_token"], "late-merged-split-trial-create")
    draft = written_draft(service(case.conn), created)
    task, = draft["tasks"]
    assert task["sequence"] == 1
    assert created["data"]["revision"] == 1 and created["data"]["status"] == "editing", created
    assert draft["validation"]["constraints_status"] == "valid", draft["validation"]
    assert draft["validation"]["issues"] == [], draft["validation"]
    assert task["edit_context"]["can_change"] is False
    assert task["edit_context"]["blocked_reasons"][0]["code"] == "operation_identity_changed"
    assert draft["impacts"][0]["after"] is None and draft["impacts"][0]["membership_state"] == "reference_only"

    saved = service(case.conn).save(draft["draft_ref"], {"name": "Late merged split"},
                                    draft["write_context"]["write_token"], "late-merged-split-trial-save")["data"]
    assert adoption_codes(saved["scenario_ref"]) == ["no_eligible_operations"]
    remarked = case.command("correct", reports[1]["report_ref"], {
        "original_revision_ref": corrected["data"]["rows"][0]["revision_ref"], "remark": "补记备注",
        "reason": "只补备注", "declared_operator": "班组长"})
    assert remarked["result"] == "committed", remarked
    # 外批只补报工备注不再误报 snapshot_stale，仍按无参与工序返回 no_eligible_operations；正式计划换版则直接返回 trial_baseline_changed。
    assert adoption_codes(saved["scenario_ref"]) == ["no_eligible_operations"]
    case.plan(2, [case.op_id])
    assert adoption_codes(saved["scenario_ref"]) == ["trial_baseline_changed"]


def test_trial_staleness_isolates_healthy_delivery_while_invalidating_changed_or_voided_confirmed_batch(trial_case):
    """R10 MAJOR 3：跳过陈旧码时不连坐健康批次交付，且按批核实 after 侧确认实绩：
    仅改备注保留确认交付，兄弟批部分报工不污染健康批，自身改完工时刻或撤销报工立即失效为 unknown。"""
    from tests.workbench.run_candidate_adoption_support import INTENT as CANDIDATE_INTENT
    from tests.workbench.run_candidate_adoption_support import service as candidate_adopter

    case = trial_case
    case.batch("B2")
    b2_op = case.operation("B2", machine_id="M2", operator_id="O2", unit_us=HOUR_US)
    case.conn.commit()
    worker = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST)
    adopter = candidate_adopter(case.conn)

    # 1. 发布 v1（起点 09-10，含 B1 + B2）；B1 在 09-09 08:00-10:00 提前整批结案。
    r_v1 = worker.execute(
        case.accept(key="r10-maj3-v1-run-01", settings=case.settings("B1", "B2", start_date="2026-09-10"))["run_ref"], admit_claim=nullcontext(True)
    )
    cand_v1 = r_v1["candidates"][0]["candidate_ref"]
    v1_prev = adopter.preview(cand_v1)
    v1 = adopter.adopt(cand_v1, v1_prev["write_context"]["write_token"], "r10-maj3-v1-adopt-1", CANDIDATE_INTENT)[
        "data"
    ]["official_plan"]
    b1_rep = case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(
            3,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T10:00:00",
            effective_processing_hours=2.0,
        ),
    )["data"]["rows"][0]

    # 生成 09-10 候选（B1 已结案无任务行，B2 有任务行），同时从正式计划 v1 和该候选各建一份草稿。
    cand_next = worker.execute(
        case.accept(key="r10-maj3-c2-run-01", settings=case.settings("B1", "B2", start_date="2026-09-10"))["run_ref"], admit_claim=nullcontext(True)
    )["candidates"][0]["candidate_ref"]
    draft_plan = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="r10-maj3-trial-plan")
    draft_cand = create(case, {"base": {"candidate_ref": cand_next}}, key="r10-maj3-trial-cand")

    def batch_map(draft_ref):
        reread = read_draft(case.conn, draft_ref)
        return reread, {row["batch_id"]: row for row in reread["impacts"]}

    # 2. 仅修改 B1 报工备注（不再触发 trial_facts_changed，且 B1 完工时刻未变）：两类草稿中 B1 均保留确认交付 10:00。
    remark_res = case.command(
        "correct",
        b1_rep["report_ref"],
        {
            "original_revision_ref": b1_rep["revision_ref"],
            "remark": "仅补充备注",
            "reason": "补充说明",
            "declared_operator": "班组长",
        },
    )
    assert remark_res["result"] == "committed", remark_res
    b1_rev = remark_res["data"]["rows"][0]["revision_ref"]
    for draft in (draft_plan, draft_cand):
        reread, by_batch = batch_map(draft["draft_ref"])
        assert "trial_facts_changed" not in codes(reread)
        assert by_batch["B1"]["new_finish_at"] == "2026-09-09T10:00:00"
        assert "trial_constraints_blocked" not in by_batch["B1"]["after"]["issues"]
        assert by_batch["B2"]["new_finish_at"] is not None

    # 3. 兄弟批 B2 新增部分报工：B2 交付变 unknown，但健康结案批 B1 不受连坐仍保留确认交付 10:00。
    b2_rep = case.command(
        "create",
        case.task(v1["version"], b2_op),
        case.values(
            1,
            actual_start="2026-09-10T08:00:00",
            actual_end="2026-09-10T08:30:00",
            effective_processing_hours=0.5,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )["data"]["rows"][0]
    for draft in (draft_plan, draft_cand):
        reread, by_batch = batch_map(draft["draft_ref"])
        assert "trial_facts_changed" not in codes(reread)
        assert by_batch["B1"]["new_finish_at"] == "2026-09-09T10:00:00"
        assert "trial_constraints_blocked" not in by_batch["B1"]["after"]["issues"]
        assert by_batch["B2"]["new_finish_at"] is None
        assert "trial_constraints_blocked" in by_batch["B2"]["after"]["issues"]

    # 撤掉 B2 部分报工恢复 B2 健康。
    case.command(
        "report_void",
        b2_rep["report_ref"],
        {"original_revision_ref": b2_rep["revision_ref"], "reason": "撤回测试部分报工", "declared_operator": "班组长"},
    )

    # 4. 更正 B1 完工时刻 10:00 -> 10:30（仍 <= 09-10 00:00 结案窗口）：B1 交付立即失效为 unknown，不再谎报旧的 10:00；B2 保持健康。
    corr_res = case.command(
        "correct",
        b1_rep["report_ref"],
        {
            "original_revision_ref": b1_rev,
            "actual_end": "2026-09-09T10:30:00",
            "reason": "更正实际完工时刻",
            "declared_operator": "班组长",
        },
    )
    assert corr_res["result"] == "committed", corr_res
    b1_rev = corr_res["data"]["rows"][0]["revision_ref"]
    for draft in (draft_plan, draft_cand):
        _reread, by_batch = batch_map(draft["draft_ref"])
        assert by_batch["B1"]["new_finish_at"] is None
        assert by_batch["B1"]["after"]["completion_state"] == "unknown"
        assert "trial_constraints_blocked" in by_batch["B1"]["after"]["issues"]
        assert by_batch["B2"]["new_finish_at"] is not None
        assert "trial_constraints_blocked" not in by_batch["B2"]["after"]["issues"]

    # 5. 撤销 B1 报工：有槽草稿 B1 失效为 unknown，无槽结案草稿 B1 暴露 1 道普通未安排缺口（incomplete），两者均阻断且无完工时刻；B2 保持健康。
    void_res = case.command(
        "report_void",
        b1_rep["report_ref"],
        {"original_revision_ref": b1_rev, "reason": "撤销误报", "declared_operator": "班组长"},
    )
    assert void_res["result"] == "committed", void_res
    for draft, expected_state, expected_unscheduled in (
        (draft_plan, "unknown", 0),
        (draft_cand, "incomplete", 1),
    ):
        _reread, by_batch = batch_map(draft["draft_ref"])
        b1_after = by_batch["B1"]["after"]
        assert by_batch["B1"]["new_finish_at"] is None
        assert b1_after["completion_state"] == expected_state
        assert b1_after["unscheduled_operation_count"] == expected_unscheduled
        assert b1_after["ordinary_unscheduled_operation_count"] == expected_unscheduled
        assert "trial_constraints_blocked" in b1_after["issues"]
        assert by_batch["B2"]["new_finish_at"] is not None
        assert "trial_constraints_blocked" not in by_batch["B2"]["after"]["issues"]


def test_voided_completed_anchor_reverts_to_envelope_occupancy_and_detects_overlap(trial_case):
    """R10 constraints.py：建稿时带 completed_actuals 锚的工序在报工撤销退回包络占位后，不再被标为实绩行漏检排程冲突。"""
    case = trial_case
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2')")
    case.batch("B2", quantity=2)
    op2 = case.operation("B2", machine_id="M2", operator_id="O1", setup_us=0, unit_us=HOUR_US)
    insert_schedule_rows(
        case.conn,
        1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
            {"op_id": op2, "machine_id": "M2", "operator_id": "O1",
             "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-09T13:00:00"},
        ],
    )
    case.conn.commit()
    rep1 = case.command(
        "create",
        case.task(1, case.op_id),
        case.values(
            3,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T11:00:00",
            effective_processing_hours=3.0,
            actual_machine_ref=case.ref("machine", "M1"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )["data"]["rows"][0]
    case.command(
        "create",
        case.task(1, op2),
        case.values(
            2,
            actual_start="2026-09-09T10:00:00",
            actual_end="2026-09-09T12:00:00",
            effective_processing_hours=2.0,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )

    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="r10-void-overlap-create")
    assert "operator_overlap" not in codes(draft), draft["validation"]
    draft_o1 = next(
        row for row in draft["capacity"]["resources"]
        if row["resource_type"] == "operator" and row["resource_ref"] == case.ref("operator", "O1")
    )
    assert draft_o1["overlap_hours"] == 0.0
    assert draft_o1["window_metrics"]["conflict"] is False

    # 撤销 B1 报工：B1 不再是实绩行而退回 08:00-11:00 包络占位，与仍在 10:00-12:00 占 O1 的 B2 检出 1h 重叠。
    voided = case.command(
        "report_void",
        rep1["report_ref"],
        {"original_revision_ref": rep1["revision_ref"], "reason": "撤回误报", "declared_operator": "班组长"},
    )
    assert voided["result"] == "committed", voided
    reread = read_draft(case.conn, draft["draft_ref"])
    assert "scenario_execution_anchor_outdated" in codes(reread), reread["validation"]
    assert "operator_overlap" in codes(reread), reread["validation"]
    reread_o1 = next(
        row for row in reread["capacity"]["resources"]
        if row["resource_type"] == "operator" and row["resource_ref"] == case.ref("operator", "O1")
    )
    assert reread_o1["overlap_hours"] == pytest.approx(1.0)
    assert reread_o1["window_metrics"]["conflict"] is True


def test_operation_synced_into_unplanned_batch_after_draft_keeps_draft_and_adoption_check_working(trial_case):
    """候选草稿含未入正式计划、未报工的 B1 与可调的 B2；建稿并保存方案后，B1 的工艺改了第 1 道的工时、新增一道工序，经
    公开批次工序同步（batch.sync_confirm）按模板替换第 1 道、新建第 2 道：活库结案闭包里出现草稿准入范围外的新工序。草稿读取与 B2 调整照常核对，
    不因结案判定缺新工序的执行投影报 500；B1 的原工序已替换，只报 operation_identity_changed；采用预检不误报
    snapshot_stale，按原工序已变（scenario_work_changed）如实阻断。"""
    case = trial_case
    case.batch("B2", quantity=1)
    case.operation("B2", machine_id="M2", operator_id="O2", unit_us=HOUR_US)
    case.conn.commit()
    accepted = case.accept(key="synced-op-trial-run", settings=case.settings("B1", "B2"))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "complete", run
    intent = {"base": {"candidate_ref": run["candidates"][0]["candidate_ref"]}}
    draft = create(case, intent, key="synced-op-trial-create")
    saved = service(case.conn).save(draft["draft_ref"], {"name": "Saved before operation sync"},
                                    draft["write_context"]["write_token"], "synced-op-trial-save-01")["data"]
    editing = create(case, intent, key="synced-op-trial-create-2")

    # B1 的工序生于这份工艺；现场之后改了第 1 道的工时、新增第 2 道，再把 B1 按模板同步：原工序连同永久编号退役，
    # B1 换成两道新工序，不排程、不报工。
    for seq in (1, 2):
        case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us)"
                          " VALUES ('P1',?,'T1','Turning','internal',0,3600000000)", (seq,))
    settle_part_template(case.conn)
    record_template_births(case.conn, "B1")
    revise_template_hours(case.conn, "synced-op-trial-template-hours", {1: {"unit_hours": 0.5}})
    assert len(sync_operations(case, "B1", "synced-op-trial-sync-01")) == 2

    refreshed = read_draft(case.conn, editing["draft_ref"])
    assert "trial_facts_changed" not in codes(refreshed), refreshed["validation"]
    b1_task, = [task for task in refreshed["tasks"] if task["batch_id"] == "B1"]
    assert [item.get("task_ref") for item in refreshed["validation"]["issues"]
            if item["code"] == "operation_identity_changed"] == [b1_task["task_ref"]]
    movable = next(index for index, task in enumerate(refreshed["tasks"]) if task["batch_id"] == "B2")
    changed_view = changed(case, refreshed, task=movable, machine="M2", operator="O2", start="2026-09-09T13:00:00",
                           key="synced-op-trial-change-1")
    assert changed_view["revision"] == refreshed["revision"] + 1, changed_view["revision"]
    assert changed_view["tasks"][movable]["start"] == "2026-09-09T13:00:00"

    checked = adoption_service(case.conn).preview(saved["scenario_ref"])
    adoption_codes = [item["code"] for item in checked["validation"]["issues"]]
    assert checked["validation"]["can_adopt"] is False
    assert "snapshot_stale" not in adoption_codes, adoption_codes
    assert "scenario_work_changed" in adoption_codes, adoption_codes


def _adopted_candidate(case, key, *batch_ids, start_date):
    """按所选批次排产并经公开候选采用成为新一版正式计划，返回版本号。"""
    accepted = case.accept(key="synced-closeout-run-" + key, settings=case.settings(*batch_ids, start_date=start_date))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "complete", run
    ref = run["candidates"][0]["candidate_ref"]
    checked = candidate_adoption(case.conn).preview(ref)
    assert checked["validation"]["can_adopt"], checked["validation"]
    outcome = candidate_adoption(case.conn).adopt(ref, checked["write_context"]["write_token"],
                                                  "synced-closeout-adopt-" + key, INTENT)
    assert outcome["result"] == "committed", outcome
    return outcome["data"]["official_plan"]["version"]


def _report_as_planned(case, version, op_id):
    """按这一版正式计划给这道工序的整批数量报完工，实际起止与设备人员即计划安排。"""
    machine, operator, start, end = case.conn.execute(
        "SELECT machine_id,operator_id,start_time,end_time FROM Schedule WHERE version=? AND op_id=?", (version, op_id)).fetchone()
    hours = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() / 3600
    outcome = case.command("create", case.task(version, op_id), case.values(
        3, actual_start=start, actual_end=end, effective_processing_hours=hours,
        actual_machine_ref=case.ref("machine", machine), actual_operator_ref=case.ref("operator", operator)))
    assert outcome["result"] == "committed", outcome


@pytest.mark.parametrize("b2_reported", [False, True], ids=["b2-unreported", "b2-reported"])
def test_old_candidate_whose_synced_batch_closed_out_keeps_replaced_rows_out_of_closeout(trial_case, b2_reported):
    """旧候选含 B1、B2；之后经公开批次工序同步（batch.sync_confirm）替换 B1 的工序，新工序随第 1 版排产并报完工，
    再随第 2 版（09-10 起只排 B2）整批结案退出。从旧候选预检、建稿、读稿都成功：B1 的旧工序已被替换，不算结案成员、
    不伪造结案实绩锚；它在建稿前已退出，不参与本次试调，只读并说明已删除或被替换，不报核对问题、不拦 B1 的交付；兄弟
    批次 B2 不受连坐，已报工时照常按实绩固定。"""
    case = trial_case
    case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us)"
                      " VALUES ('P1',1,'T1','Turning','internal',0,3600000000)")
    settle_part_template(case.conn)
    record_template_births(case.conn, "B1")
    case.batch("B2")
    b2 = case.operation("B2", machine_id="M2", operator_id="O2")
    case.conn.commit()
    accepted = case.accept(key="synced-closeout-run-old", settings=case.settings("B1", "B2", start_date="2026-09-09"))
    old = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert old["state"] == "complete", old
    intent = {"base": {"candidate_ref": old["candidates"][0]["candidate_ref"]}}

    revise_template_hours(case.conn, "synced-closeout-template-hours", {1: {"unit_hours": 0.5}})
    b1_new, = sync_operations(case, "B1", "synced-closeout-sync-01")
    v1 = _adopted_candidate(case, "v1", "B1", "B2", start_date="2026-09-09")
    _report_as_planned(case, v1, b1_new)
    v2 = _adopted_candidate(case, "v2", "B2", start_date="2026-09-10")
    assert {row[0] for row in case.conn.execute("SELECT op_id FROM Schedule WHERE version=?", (v2,))} == {b2}
    if b2_reported:
        _report_as_planned(case, v2, b2)

    preview = service(case.conn).preview_create(intent)
    draft = written_draft(service(case.conn), service(case.conn).create(
        intent, preview["write_context"]["write_token"], "synced-closeout-trial-create"))
    assert preview["validation"]["issues"] == [], preview["validation"]
    b1_task, = [task for task in draft["tasks"] if task["batch_id"] == "B1"]
    b2_task, = [task for task in draft["tasks"] if task["batch_id"] == "B2"]
    assert "execution_anchor" not in b1_task
    assert b1_task["edit_context"]["blocked_reasons"][0]["code"] == "operation_identity_changed"
    assert (b2_task.get("execution_anchor") or {}).get("basis") == ("completed_actuals" if b2_reported else None)
    assert draft["validation"]["issues"] == [], draft["validation"]
    by_batch = {row["batch_id"]: row for row in draft["impacts"]}
    assert by_batch["B1"]["after"] is None and by_batch["B1"]["membership_state"] == "reference_only"
    assert "trial_constraints_blocked" not in by_batch["B2"]["after"]["issues"]
    assert by_batch["B2"]["new_finish_at"] is not None


def test_invalid_base_date_adoption_conflict_keeps_its_field_and_never_an_operation_id(trial_case):
    """原批次交期无效（历史资料里存下的不合法日期）时，采用预检与 409 冲突里的 trial_base_date_invalid 带着
    task_ref 与 field，结构上不带内部工序编号。"""
    case = trial_case
    case.conn.execute("UPDATE Batches SET due_date='2026-02-30' WHERE batch_id='B1'")
    case.conn.commit()
    draft = create(case, key="invalid-due-trial-create")
    saved = written_scenario(service(case.conn), service(case.conn).save(draft["draft_ref"], {"name": "Invalid due date"},
                                    draft["write_context"]["write_token"], "invalid-due-trial-save-1"))
    adopter = adoption_service(case.conn)

    checked = adopter.preview(saved["scenario_ref"])
    task_ref = saved["tasks"][0]["task_ref"]
    date_issues = [item for item in checked["validation"]["issues"] if item["code"] == "trial_base_date_invalid"]
    assert date_issues == [{"code": "trial_base_date_invalid", "message": date_issues[0]["message"],
                            "severity": "blocker", "task_ref": task_ref, "field": "due_date"}]
    assert checked["validation"]["can_adopt"] is False
    assert checked["write_context"]["write_token"] is None
    assert date_issues[0] in checked["write_context"]["blocked_reasons"]
    assert all("op_id" not in item for item in [*checked["validation"]["issues"], *checked["write_context"]["blocked_reasons"]])
    with pytest.raises(WorkbenchCommandRejected) as blocked:
        adopter.adopt(saved["scenario_ref"], "0" * 32, "invalid-due-trial-adopt-01", INTENT)
    assert (blocked.value.code, blocked.value.status) == ("stale_write", 409)


def _operation_ref(case, op_id):
    return case.conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=?",
                             (str(op_id),)).fetchone()[0]


def _apply_materials(case, batch_id, changes):
    """经公开批次物料服务改这一批的物料需求。"""
    batch_ref = case.ref("batch", batch_id)
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True,
                               mode="single_instance", target_ref=batch_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, batch_ref, normalize_material_changes(changes))


@pytest.mark.parametrize("source", ["candidate", "official"])
def test_replaced_deferred_member_stays_out_of_a_later_trial_on_every_source(trial_case, source):
    """来源（旧候选，或它采用成的正式计划）里 B1 已排、B2 整批待料未排。之后现场清料、工艺改了工时，经公开批次工序
    同步替换 B2 的工序（正式计划来源的 B2 在当前计划里，先从当前计划撤出）。新工序排产完工并随新版整批结案退出后再
    从来源建稿与重读：B2 的待料工序在建稿前已被替换，不参与本次试调，未安排清单如实写已删除或被
    替换，不报核对问题、不拦 B2 的交付；B1 照常保存、核对并正式采用，新正式版只写 B1，不复活 B2 的待料。"""
    case = trial_case
    case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us)"
                      " VALUES ('P1',1,'T1','Turning','internal',0,3600000000)")
    settle_part_template(case.conn)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.batch("B2")
    waiting = case.operation("B2", machine_id="M2", operator_id="O2")
    record_template_births(case.conn, "B2")
    waiting_ref, b2_ref = _operation_ref(case, waiting), case.ref("batch", "B2")
    _apply_materials(case, "B2", {"removed_keys": [], "rows": [{
        "row_key": None, "material_ref": case.ref("material", "STEEL"), "required_quantity": 3,
        "available_quantity": 0, "operation_ref": waiting_ref, "arrivals": []}]})
    accepted = case.accept(key="replaced-deferred-run-old",
                           settings=case.settings("B1", "B2", start_date="2026-09-09", material_strategy="stage"))
    # 整批待料让这次排产只产出部分结果：B2 留作待料，不排。
    old = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert old["state"] == "partial", old
    candidate_ref = old["candidates"][0]["candidate_ref"]
    if source == "candidate":
        intent = {"base": {"candidate_ref": candidate_ref}}
    else:
        checked = candidate_adoption(case.conn).preview(candidate_ref)
        assert checked["validation"]["can_adopt"], checked["validation"]
        adopted = candidate_adoption(case.conn).adopt(candidate_ref, checked["write_context"]["write_token"],
                                                      "replaced-deferred-adopt-old", INTENT)["data"]["official_plan"]
        deferred = [row[0] for row in case.conn.execute(
            "SELECT operation_ref FROM ScheduleDeferredOperations WHERE version=?", (adopted["version"],))]
        assert deferred == [waiting_ref]
        intent = {"base": {"plan_ref": adopted["plan_ref"]}}
        withdraw_batch(case.conn, "B2")

    # 现场到料齐套、把用料改为开工前用料（解除对待料工序的绑定），工艺改了工时，再按模板同步 B2：待料工序连同永久
    # 编号退役，新工序排进下一版并报完工，再随次日起排的新版整批结案退出。
    _apply_materials(case, "B2", {"removed_keys": [], "rows": [{
        "row_key": material_row_key(b2_ref, 1), "material_ref": case.ref("material", "STEEL"), "required_quantity": 3,
        "available_quantity": 3, "operation_ref": None, "arrivals": []}]})
    revise_template_hours(case.conn, "replaced-deferred-template-hours", {1: {"unit_hours": 0.5}})
    replacement, = sync_operations(case, "B2", "replaced-deferred-sync-01")
    v1 = _adopted_candidate(case, "replaced-deferred-v1", "B1", "B2", start_date="2026-09-09")
    _report_as_planned(case, v1, replacement)
    _adopted_candidate(case, "replaced-deferred-v2", "B1", start_date="2026-09-10")

    preview = service(case.conn).preview_create(intent)
    draft = written_draft(service(case.conn), service(case.conn).create(
        intent, preview["write_context"]["write_token"], "replaced-deferred-create"))
    saved = service(case.conn).save(draft["draft_ref"], {"name": "Replaced deferred member"},
                                    draft["write_context"]["write_token"], "replaced-deferred-save-01")["data"]
    for data in (preview, draft, read_scenario(case.conn, saved["scenario_ref"])):
        assert data["validation"]["issues"] == [], data["validation"]
        assert data["validation"]["constraints_status"] == "valid"
    for data in (draft, read_scenario(case.conn, saved["scenario_ref"])):
        assert {task["batch_id"] for task in data["tasks"]} == {"B1"}
        unplanned, = data["unplanned_operations"]
        assert unplanned["operation_ref"] == waiting_ref and unplanned["reason"] == {
            "code": "operation_identity_changed", "message": "这道工序在基础方案中没有安排，之后已删除或被替换。"}
        by_batch = {row["batch_id"]: row for row in data["impacts"]}
        assert by_batch["B2"]["after"] is None and by_batch["B2"]["membership_state"] == "reference_only"
        assert by_batch["B2"]["op_changed"] == 0

    adopter = adoption_service(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is True, checked["validation"]
    adopted = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"], "replaced-deferred-adopt-01",
                            INTENT)
    assert adopted["result"] == "committed", adopted
    version = adopted["data"]["official_plan"]["version"]
    assert {row[0] for row in case.conn.execute("SELECT batch_id FROM Schedule WHERE version=?", (version,))} == {"B1"}
    assert case.conn.execute("SELECT COUNT(*) FROM ScheduleDeferredOperations WHERE version=?", (version,)).fetchone()[0] == 0


def test_retired_row_leaves_live_constraints_so_its_healthy_sibling_keeps_resources_and_actual_delivery(trial_case):
    """旧候选里 B1 占 M1/O1 09-10 08:00–11:00、B2 在 M2/O2。之后经公开工序同步替换 B1，新工序在 9 月 9 日完工并随 9 月 10 日
    起排的新版整批结案退出；兄弟批次 B2 留在新版，在 M1/O1 报了 08:00–08:45 的有效完工。从旧候选建稿与重读：B1 在建稿前
    已被替换，不参与本次试调，只读并说明已删除或被替换；它作废的旧安排不再占 M1/O1，B2 没有虚假的设备、人员重叠，照常按
    确认完工时间交付；资源页与核对同一范围，草稿、重读、保存与保存后回读的 M1/O1 都没有重叠。"""
    case = trial_case
    case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us)"
                      " VALUES ('P1',1,'T1','Turning','internal',0,3600000000)")
    settle_part_template(case.conn)
    record_template_births(case.conn, "B1")
    case.batch("B2")
    b2 = case.operation("B2", machine_id="M2", operator_id="O2")
    case.conn.commit()
    accepted = case.accept(key="retired-row-run-old", settings=case.settings("B1", "B2", start_date="2026-09-10"))
    old = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert old["state"] == "complete", old
    intent = {"base": {"candidate_ref": old["candidates"][0]["candidate_ref"]}}

    revise_template_hours(case.conn, "retired-row-template-hours", {1: {"unit_hours": 0.5}})
    b1_new, = sync_operations(case, "B1", "retired-row-sync-01")
    v1 = _adopted_candidate(case, "retired-row-v1", "B1", "B2", start_date="2026-09-09")
    _report_as_planned(case, v1, b1_new)
    v2 = _adopted_candidate(case, "retired-row-v2", "B2", start_date="2026-09-10")
    reported = case.command("create", case.task(v2, b2), case.values(
        3, actual_start="2026-09-10T08:00:00", actual_end="2026-09-10T08:45:00", effective_processing_hours=0.75,
        actual_machine_ref=case.ref("machine", "M1"), actual_operator_ref=case.ref("operator", "O1")))
    assert reported["result"] == "committed", reported

    preview = service(case.conn).preview_create(intent)
    draft = written_draft(service(case.conn), service(case.conn).create(
        intent, preview["write_context"]["write_token"], "retired-row-trial-create"))
    for data in (preview, draft):
        issues = data["validation"]["issues"]
        assert not {"machine_overlap", "operator_overlap", "execution_resource_overlap"} & {item["code"] for item in issues}, issues
        if "tasks" not in data:
            continue
        b1_task, = [task for task in data["tasks"] if task["batch_id"] == "B1"]
        b2_task, = [task for task in data["tasks"] if task["batch_id"] == "B2"]
        assert (b1_task["machine_ref"], b1_task["start"]) == (case.ref("machine", "M1"), "2026-09-10T08:00:00")
        assert b1_task["edit_context"]["blocked_reasons"][0]["code"] == "operation_identity_changed"
        assert issues == [], issues
        assert b2_task["execution_anchor"]["basis"] == "completed_actuals"
        by_batch = {row["batch_id"]: row for row in data["impacts"]}
        assert by_batch["B1"]["after"] is None and by_batch["B1"]["membership_state"] == "reference_only"
        assert "trial_constraints_blocked" not in by_batch["B2"]["after"]["issues"]
        assert by_batch["B2"]["new_finish_at"] == "2026-09-10T08:45:00"
    saved = written_scenario(service(case.conn), service(case.conn).save(draft["draft_ref"], {"name": "Retired row resources"},
                                    draft["write_context"]["write_token"], "retired-row-trial-save"))
    for data in (draft, saved):
        assert data["comparison"]["changeovers"] == 0 and data["comparison"]["changeover_reason"] is None, data["comparison"]
    for data in (read_draft(case.conn, draft["draft_ref"]), saved):
        resources = {(row["resource_type"], row["resource_ref"]): row for row in data["capacity"]["resources"]}
        for key in (("machine", case.ref("machine", "M1")), ("operator", case.ref("operator", "O1"))):
            assert resources[key]["overlap_hours"] == 0.0, resources[key]
            assert resources[key]["window_metrics"]["conflict"] is False, resources[key]


def _replaceable_b1_candidate(case, key):
    """候选含 B1（M1/O1 上 09-09 08:00–11:00，未报工）与 B2（M2/O2 上 08:00–08:45）；B1 的工序生于 P1 的工艺模板，之后
    模板的单件工时改成半小时，B1 可经公开工序同步按模板替换。返回从这份候选建稿的意图。"""
    case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us)"
                      " VALUES ('P1',1,'T1','Turning','internal',0,3600000000)")
    settle_part_template(case.conn)
    record_template_births(case.conn, "B1")
    revise_template_hours(case.conn, key + "-template-hours", {1: {"unit_hours": 0.5}})
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2")
    case.conn.commit()
    accepted = case.accept(key=key + "-candidate-run", settings=case.settings("B1", "B2"))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "complete", run
    return {"base": {"candidate_ref": run["candidates"][0]["candidate_ref"]}}


def _b1_index(data):
    return next(index for index, task in enumerate(data["tasks"]) if task["batch_id"] == "B1")


def _assert_b1_frozen_at_base(case, data, label):
    """B1 已退出本次试调：卡片停在重放前底稿 M1/O1 09-09 08:00–11:00（来源安排）、未变，只读并说明已删除或被替换，不计
    当前汇总；展示与容量窗口只到它的底稿，不被末次手调撑到 16:00。"""
    task = data["tasks"][_b1_index(data)]
    assert (task["machine_ref"], task["operator_ref"], task["start"], task["end"]) == (
        case.ref("machine", "M1"), case.ref("operator", "O1"), "2026-09-09T08:00:00", "2026-09-09T11:00:00"), label
    assert task["changed"] is False, label
    assert task["edit_context"]["blocked_reasons"][0]["code"] == "operation_identity_changed", label
    assert task["operation_effort"]["counted_in_after"] is False, label
    assert data["capacity"]["end"] == data["time_scope"]["end"] == "2026-09-09T11:00:00", label


def test_member_moved_then_replaced_freezes_at_its_pre_replay_base_on_every_read(trial_case):
    """B1 建稿时在 M1 08:00、保留原安排，手调到 M2 13:00 后经公开工序同步（sync-preview → sync-confirm）替换：草稿重读、
    普通保存与方案重开都把它冻结在重放前底稿 M1 08:00、未变，展示窗口不被末次手调撑到 16:00，调整记录照常保留；从该
    方案另起草稿时这条调整不沿用，并说明该工序已删除或被替换。"""
    case = trial_case
    draft = create(case, _replaceable_b1_candidate(case, "moved-replaced"), key="moved-replaced-create")
    assert draft["tasks"][_b1_index(draft)]["operation_effort"]["after"]["requirement_role"] == "retained"
    moved = changed(case, draft, task=_b1_index(draft), key="moved-replaced-change")
    assert moved["tasks"][_b1_index(moved)]["start"] == "2026-09-09T13:00:00"
    assert moved["time_scope"]["end"] == "2026-09-09T16:00:00"
    sync_operations(case, "B1", "moved-replaced-sync")

    reread = read_draft(case.conn, draft["draft_ref"])
    saved = _save(case, reread, "Moved then replaced", "moved-replaced-save")
    for label, data in (("draft_get", reread), ("scenario_get", saved)):
        _assert_b1_frozen_at_base(case, data, label)
        assert len(data["change_history"]) == 1, (label, data["change_history"])
    derived = create(case, scenario_ref=saved["scenario_ref"], key="moved-replaced-derive")
    skipped, = derived["derivation"]["skipped"]
    assert derived["derivation"]["carried"] == 0
    assert "B1" in skipped["label"] and "已删除或被替换" in skipped["reason"], skipped


def test_derived_row_replayed_then_moved_again_and_replaced_returns_to_its_pre_replay_base(trial_case):
    """派生稿第一版把 B1 重放到 M2 13:00，再手调到 M3 13:00 后经公开工序同步替换：重读、保存与重开都回到重放前底稿
    M1 08:00（来源安排），既不停在末次手调的 M3，也不停在重放出的 M2。"""
    case = trial_case
    root = create(case, _replaceable_b1_candidate(case, "derived-replaced"), key="derived-replaced-root-create")
    moved = changed(case, root, task=_b1_index(root), key="derived-replaced-root-change")
    scenario = _save(case, moved, "Root moved", "derived-replaced-root-save")
    derived = create(case, scenario_ref=scenario["scenario_ref"], key="derived-replaced-derive")
    replayed = derived["tasks"][_b1_index(derived)]
    assert derived["derivation"]["carried"] == 1
    assert (replayed["machine_ref"], replayed["start"]) == (case.ref("machine", "M2"), "2026-09-09T13:00:00")
    again = changed(case, derived, task=_b1_index(derived), machine="M3", operator="O3",
                    key="derived-replaced-change")
    assert again["tasks"][_b1_index(again)]["machine_ref"] == case.ref("machine", "M3")
    sync_operations(case, "B1", "derived-replaced-sync")

    reread = read_draft(case.conn, derived["draft_ref"])
    saved = _save(case, reread, "Derived replaced", "derived-replaced-save")
    for label, data in (("draft_get", reread), ("scenario_get", saved)):
        _assert_b1_frozen_at_base(case, data, label)


def test_candidate_draft_and_its_reread_bind_the_same_live_batch_closure_after_batch_recreated(trial_case, monkeypatch):
    """旧候选含 B1、B2；之后 B2 经公开批量删除删掉，再以同一批次号重建（新永久编号）。候选建稿与草稿重读读同一份活库批次
    闭包，都含重建后的 B2；旧 B2 的工序仍按永久编号只读列出，说明已删除或被替换，不参与本次试调、不报核对问题。"""
    from core.services.workbench.facts.production_capture import ProductionFactsCapture

    case = trial_case
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2")
    case.conn.commit()
    accepted = case.accept(key="recreated-batch-run-old", settings=case.settings("B1", "B2"))
    old = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert old["state"] == "complete", old
    intent = {"base": {"candidate_ref": old["candidates"][0]["candidate_ref"]}}
    old_b2_ref = case.ref("batch", "B2")
    delete_batch(case.conn, "B2")
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2")
    case.conn.commit()
    assert case.ref("batch", "B2") != old_b2_ref

    bound = []
    original_bind = ProductionFactsCapture.bind_scope

    def record(capture, scope):
        bound.append(scope.batch_ids)
        return original_bind(capture, scope)

    monkeypatch.setattr(ProductionFactsCapture, "bind_scope", record)
    draft = create(case, intent, key="recreated-batch-trial-create")
    created = bound[-1]
    reread = read_draft(case.conn, draft["draft_ref"])
    assert created == bound[-1] == frozenset({"B1", "B2"})
    b2_task, = [task for task in reread["tasks"] if task["batch_id"] == "B2"]
    assert b2_task["edit_context"]["blocked_reasons"][0]["code"] == "operation_identity_changed"
    assert reread["validation"]["issues"] == [], reread["validation"]


def test_zero_duration_point_row_stays_a_point_event_when_reread_moved_and_restored(trial_case):
    """W4-R7：真实零时长正式计划建稿产生的零工时安排在原位读取、移到新时刻与移回原位时都仍是点事件，原安排保留原时刻。"""
    case = trial_case
    point = case.operation(seq=2, setup_us=0, unit_us=0)
    intent = official(case)
    insert_schedule_rows(
        case.conn,
        1,
        [
            {
                "op_id": point,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T11:00:00",
                "end_time": "2026-09-09T11:00:00",
            }
        ],
    )
    case.conn.commit()
    draft = create(case, intent)
    task_idx = next(index for index, row in enumerate(draft["tasks"]) if row["start"] == row["end"])
    assert draft["tasks"][task_idx]["event_kind"] == "point"
    assert draft["tasks"][task_idx]["start"] == draft["tasks"][task_idx]["end"] == "2026-09-09T11:00:00"

    reread = read_draft(case.conn, draft["draft_ref"])
    assert reread["tasks"][task_idx]["event_kind"] == "point"
    assert reread["tasks"][task_idx]["start"] == reread["tasks"][task_idx]["end"] == "2026-09-09T11:00:00"

    moved = changed(case, reread, start="2026-09-10T09:00:00", machine="M1", operator="O1", task=task_idx)
    assert moved["tasks"][task_idx]["event_kind"] == "point"
    assert moved["tasks"][task_idx]["start"] == moved["tasks"][task_idx]["end"] == "2026-09-10T09:00:00"
    assert moved["tasks"][task_idx]["original"]["event_kind"] == "point"
    assert moved["tasks"][task_idx]["original"]["start"] == "2026-09-09T11:00:00"

    restored = changed(
        case,
        moved,
        start="2026-09-09T11:00:00",
        machine="M1",
        operator="O1",
        task=task_idx,
        key="trial-change-point-restore-01",
    )
    assert restored["tasks"][task_idx]["event_kind"] == "point"
    assert restored["tasks"][task_idx]["start"] == restored["tasks"][task_idx]["end"] == "2026-09-09T11:00:00"


def test_public_trial_capacity_exposes_top_level_downtime_windows_and_cross_day_move_skips_old_span_settings(
    trial_case, monkeypatch
):
    """R3-MIN-1 & R3-OD-14a：公开登记微秒停机并创建/读取试调后，resource.calendar.downtime_windows 携带合并跨午夜后的
    顶层微秒停机区间；跨日调整仅对新跨度计算 1 次 adoption_input，不为改动前旧跨度白算。"""
    from core.models.enums import MACHINE_DOWNTIME_REASON_VALUES
    from core.services.workbench.trial import validation as trial_validation_mod
    from web.routes.workbench.downtimes import register_downtime_routes
    from web.routes.workbench.trial import register_trial_routes

    case = trial_case
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.config["SECRET_KEY"] = "temporary-trial-downtime-contract"
    install_wall_clock(app, lambda: datetime(2026, 9, 9, 7, 30, 0))
    bp = Blueprint("wb_trial_dt", __name__)
    register_downtime_routes(bp)
    register_trial_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def _open_db():
        g.db = case.conn

    client = app.test_client()
    m1_ref = case.ref("machine", "M1")
    for idx, (dt_start, dt_end) in enumerate(
        (
            ("2026-09-09T09:00:00.123456", "2026-09-09T10:00:00.234567"),
            ("2026-09-09T22:30:00.111111", "2026-09-10T01:30:00.222222"),
        ),
        start=1,
    ):
        dt_get = client.get("/api/workbench/v1/entities/machine/" + m1_ref + "/downtimes")
        assert dt_get.status_code == 200, dt_get.get_json()
        dt_token = dt_get.get_json()["data"]["write_context"]["write_token"]
        reg_resp = client.post(
            "/api/workbench/v1/entities/machine/" + m1_ref + "/downtimes/create",
            json={
                "write_token": dt_token,
                "request_key": f"trial-dt-register-{idx:06d}",
                "input": {
                    "start_time": dt_start,
                    "end_time": dt_end,
                    "reason_code": MACHINE_DOWNTIME_REASON_VALUES[0],
                    "reason_detail": "计划检修",
                },
            },
        )
        assert reg_resp.status_code == 200, reg_resp.get_json()

    case.plan(2, [case.op_id], start="2026-09-09T08:00:00", end="2026-09-10T11:00:00")
    case.conn.commit()
    plan_ref = case.plan_ref(2)

    preview_resp = client.post(
        "/api/workbench/v1/trial/drafts/preview",
        json={"base": {"plan_ref": plan_ref}},
    )
    assert preview_resp.status_code == 200, preview_resp.get_json()
    create_token = preview_resp.get_json()["data"]["write_context"]["write_token"]

    created_resp = client.post(
        "/api/workbench/v1/trial/drafts",
        json={
            "write_token": create_token,
            "request_key": "trial-dt-create-000001",
            "input": {"base": {"plan_ref": plan_ref}},
        },
    )
    assert created_resp.status_code == 200, created_resp.get_json()
    draft_ref = created_resp.get_json()["data"]["draft_ref"]

    reread_resp = client.get("/api/workbench/v1/trial/drafts/" + draft_ref)
    assert reread_resp.status_code == 200, reread_resp.get_json()
    draft_data = reread_resp.get_json()["data"]
    m1_cap = next(r for r in draft_data["capacity"]["resources"] if r["resource_ref"] == m1_ref)
    assert m1_cap["calendar"]["downtime_windows"] == [
        {"start": "2026-09-09T09:00:00.123456", "end": "2026-09-09T10:00:00.234567"},
        {"start": "2026-09-09T22:30:00.111111", "end": "2026-09-10T01:30:00.222222"},
    ]

    # R3-OD-14a & R4-OD-13a：跨日移动仅对新跨度调用 1 次 adoption_input，且同一行只执行 1 次冻结保护检查、实例无 _holds 伪缓存。
    validator_attr_sets = []
    settings_spans = []
    checked_task_refs = []
    orig_validator_init = trial_validation_mod.TrialValidator.__init__
    orig_adoption_input = trial_validation_mod.adoption_input
    orig_protection_check = TrialProtection.check

    def spy_validator_init(self, *args, **kwargs):
        orig_validator_init(self, *args, **kwargs)
        validator_attr_sets.append(set(vars(self)))

    def spy_adoption_input(*args, **kwargs):
        settings_spans.append(kwargs["current_bounds"])
        return orig_adoption_input(*args, **kwargs)

    def spy_protection_check(self, row):
        checked_task_refs.append(row["task_ref"])
        return orig_protection_check(self, row)

    monkeypatch.setattr(trial_validation_mod.TrialValidator, "__init__", spy_validator_init)
    monkeypatch.setattr(trial_validation_mod, "adoption_input", spy_adoption_input)
    monkeypatch.setattr(TrialProtection, "check", spy_protection_check)
    target_task_ref = draft_data["tasks"][0]["task_ref"]
    moved_resp = client.post(
        "/api/workbench/v1/trial/drafts/" + draft_ref + "/change",
        json={
            "write_token": draft_data["write_context"]["write_token"],
            "request_key": "trial-dt-cross-day-move-01",
            "input": {
                "task_ref": target_task_ref,
                "start": "2026-09-11T08:00:00",
                "machine_ref": m1_ref,
                "operator_ref": case.ref("operator", "O1"),
                "cascade_downstream": False,
            },
        },
    )
    assert moved_resp.status_code == 200, moved_resp.get_json()
    assert moved_resp.get_json()["result"] == "committed"
    assert validator_attr_sets and all("_holds" not in attrs for attrs in validator_attr_sets)
    assert len(settings_spans) == 1
    assert settings_spans[0][0] == datetime(2026, 9, 11, 8, 0)
    assert checked_task_refs == [target_task_ref]


def _task_of(data, batch_id, sequence):
    return next(task for task in data["tasks"] if task["batch_id"] == batch_id and task["sequence"] == sequence)


def _task_codes(data, task):
    return {item["code"] for item in data["validation"]["issues"] if item.get("task_ref") == task["task_ref"]}


def _occupied_hours(data, case, kind, key):
    return next(
        row["occupied_hours"] for row in data["capacity"]["resources"]
        if row["resource_type"] == kind and row["resource_ref"] == case.ref(kind, key)
    )


def _void(case, report, reason):
    voided = case.command("report_void", report["report_ref"], {
        "original_revision_ref": report["revision_ref"], "reason": reason, "declared_operator": "班组长"})
    assert voided["result"] == "committed", voided


def test_sibling_partial_report_keeps_each_completed_anchor_of_the_batch(trial_case):
    """同批第 1 道已完工、第 2 道登记部分报工后又更正第 1 道的实际设备人员：执行锚逐道解析，第 2 道不连带第 1 道。

    旧稿重读：第 1 道报 scenario_execution_anchor_outdated，但仍按现场新实绩固定，不按标准工时、可开工日与齐套重算，
    实占记在新设备人员上；第 2 道预计完工已过又没登记暂停，是未证在制，只占已证实的 11:00–12:00 历史段，不再按
    11:00–14:00 旧预约占 M1（与范围外在制同口径）；新建草稿：第 1 道固定在新实绩锚，只有第 2 道单独报 wip_eta_expired。"""
    case = trial_case
    second = case.operation("B1", seq=2, unit_us=HOUR_US)
    publish_official_plan(case.conn, 1, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
        {"op_id": second, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-09T14:00:00"},
    ])
    case.conn.commit()
    done = case.command("create", case.task(1, case.op_id), case.values(
        3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00",
        effective_processing_hours=1))["data"]["rows"][0]
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="per-op-anchor-old-draft")
    assert _task_of(draft, "B1", 1)["execution_anchor"]["machine_ref"] == case.ref("machine", "M1")
    case.command("create", case.task(1, second), case.values(
        1, actual_start="2026-09-09T11:00:00", actual_end="2026-09-09T12:00:00", effective_processing_hours=1))
    corrected = case.command("correct", done["report_ref"], {
        "original_revision_ref": done["revision_ref"], "actual_machine_ref": case.ref("machine", "M2"),
        "actual_operator_ref": case.ref("operator", "O2"), "reason": "现场更正第 1 道实际设备人员"})
    assert corrected["result"] == "committed", corrected

    reread = read_draft(case.conn, draft["draft_ref"])
    first = _task_of(reread, "B1", 1)
    assert "scenario_execution_anchor_outdated" in _task_codes(reread, first), reread["validation"]
    assert not _task_codes(reread, first) & {
        "calendar_duration_conflict", "before_ready_date", "material_not_ready", "before_material_date",
        "execution_anchor_unproven",
    }, reread["validation"]
    assert _occupied_hours(reread, case, "machine", "M2") == pytest.approx(1.0)
    assert _occupied_hours(reread, case, "operator", "O2") == pytest.approx(1.0)
    assert _occupied_hours(reread, case, "machine", "M1") == pytest.approx(1.0)

    fresh = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="per-op-anchor-new-draft")
    first, later = _task_of(fresh, "B1", 1), _task_of(fresh, "B1", 2)
    assert {key: first["execution_anchor"][key] for key in ("start", "end", "machine_ref", "operator_ref", "basis")} == {
        "start": "2026-09-09T08:00:00", "end": "2026-09-09T09:00:00", "machine_ref": case.ref("machine", "M2"),
        "operator_ref": case.ref("operator", "O2"), "basis": "completed_actuals",
    }
    assert (first["start"], first["end"]) == ("2026-09-09T08:00:00", "2026-09-09T09:00:00")
    assert "execution_anchor" not in later
    unproven = [item for item in fresh["validation"]["issues"] if item["code"] == "wip_eta_expired"]
    assert [(item["batch_id"], item["task_ref"]) for item in unproven] == [("B1", later["task_ref"])]
    assert "calendar_duration_conflict" not in _task_codes(fresh, first), fresh["validation"]


def test_zero_duration_anchor_corrected_to_positive_occupies_its_actual_hour_everywhere(trial_case):
    """零时长完工建稿后报工补正为 09:00–10:00：旧稿重读、保存返回、方案重开与同现场新稿在同一容量窗口里都记这 1 小时实占。"""
    case = trial_case
    case.batch("B2")
    point = case.operation("B2", seq=1, setup_us=0, unit_us=0)
    after = case.operation("B2", seq=2, unit_us=HOUR_US // 3)
    publish_official_plan(case.conn, 1, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
        {"op_id": point, "machine_id": "M2", "operator_id": "O2",
         "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T10:00:00"},
        {"op_id": after, "machine_id": "M2", "operator_id": "O2",
         "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-09T12:00:00"},
    ])
    case.conn.commit()
    m2, o2 = case.ref("machine", "M2"), case.ref("operator", "O2")
    zero = case.command("create", case.task(1, point), case.values(
        3, actual_start="2026-09-09T10:00:00", actual_end="2026-09-09T10:00:00", effective_processing_hours=0,
        actual_machine_ref=m2, actual_operator_ref=o2))["data"]["rows"][0]
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="zero-anchor-corrected-draft")
    anchor = _task_of(draft, "B2", 1)["execution_anchor"]
    assert (anchor["start"], anchor["end"], anchor["basis"]) == (
        "2026-09-09T10:00:00", "2026-09-09T10:00:00", "completed_actuals")
    assert _occupied_hours(draft, case, "machine", "M2") == pytest.approx(1.0)
    corrected = case.command("correct", zero["report_ref"], {
        "original_revision_ref": zero["revision_ref"], "actual_start": "2026-09-09T09:00:00",
        "effective_processing_hours": 1, "reason": "零时长报工补正为实际加工时段"})
    assert corrected["result"] == "committed", corrected

    reread = read_draft(case.conn, draft["draft_ref"])
    point_task = _task_of(reread, "B2", 1)
    assert (point_task["start"], point_task["end"]) == ("2026-09-09T10:00:00", "2026-09-09T10:00:00")
    assert "scenario_execution_anchor_outdated" in _task_codes(reread, point_task), reread["validation"]
    saved = written_scenario(service(case.conn), service(case.conn).save(draft["draft_ref"], {"name": "Corrected point"},
                                    reread["write_context"]["write_token"], "zero-anchor-corrected-save"))
    fresh = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="zero-anchor-corrected-fresh")
    assert (_task_of(fresh, "B2", 1)["start"], _task_of(fresh, "B2", 1)["end"]) == (
        "2026-09-09T09:00:00", "2026-09-09T10:00:00")
    for data in (reread, saved, fresh):
        assert (data["capacity"]["start"], data["capacity"]["end"]) == ("2026-09-09T08:00:00", "2026-09-09T12:00:00")
        assert _occupied_hours(data, case, "machine", "M2") == pytest.approx(2.0)
        assert _occupied_hours(data, case, "operator", "O2") == pytest.approx(2.0)


def test_revoked_completed_anchor_rechecks_release_of_unreleased_production(trial_case):
    """建稿时按完工实绩固定的工序报工被撤销后，它退回普通安排：同设备上另一道已开工未完工的实际生产让旧稿重读与新稿
    都报 execution_resource_release_unknown。"""
    case = trial_case
    case.batch("B2")
    started = case.operation("B2", unit_us=HOUR_US // 3)
    publish_official_plan(case.conn, 1, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
        {"op_id": started, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-09T12:00:00"},
    ])
    case.conn.commit()
    done = case.command("create", case.task(1, case.op_id), case.values(
        3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00",
        effective_processing_hours=1))["data"]["rows"][0]
    case.command("create", case.task(1, started), case.values(
        1, actual_start="2026-09-09T09:00:00", actual_end="2026-09-09T09:20:00", effective_processing_hours=1 / 3))
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="revoked-anchor-release-draft")
    first = _task_of(draft, "B1", 1)
    assert first["execution_anchor"]["basis"] == "completed_actuals"
    assert "execution_resource_release_unknown" not in _task_codes(draft, first), draft["validation"]
    _void(case, done, "撤销第 1 道完工报工")

    reread = read_draft(case.conn, draft["draft_ref"])
    first = _task_of(reread, "B1", 1)
    assert {"scenario_execution_anchor_outdated", "execution_resource_release_unknown"} <= _task_codes(reread, first), (
        reread["validation"])
    fresh = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="revoked-anchor-release-fresh")
    assert "execution_resource_release_unknown" in _task_codes(fresh, _task_of(fresh, "B1", 1)), fresh["validation"]


def test_revoked_anchor_before_the_source_window_reads_outside_actuals_from_its_start(trial_case):
    """建稿时按来源窗口前的完工实绩固定的工序（它的批次在来源起日前整批完工）报工被撤销后，旧稿重读把范围外实占的补读
    起点拉到它的起点：它的原安排与窗口前范围外的已完工报工重叠，报 execution_resource_overlap。"""
    case = trial_case
    case.batch("B9")
    outside = case.operation("B9", unit_us=HOUR_US // 3)
    publish_official_plan(case.conn, 1, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-08T08:00:00", "end_time": "2026-09-08T11:00:00"},
        {"op_id": outside, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-08T11:00:00", "end_time": "2026-09-08T12:00:00"},
    ])
    case.conn.commit()
    case.command("create", case.task(1, outside), case.values(
        3, actual_start="2026-09-08T08:30:00", actual_end="2026-09-08T09:30:00", effective_processing_hours=1))
    # 当前正式计划从 9 月 9 日排起，只排 B1；B9 已在上一版做完，不在当前计划里，是范围外的真实生产。B1 的完工报工登记在
    # 当前计划上，撤销它不牵动别的正式计划。
    publish_official_plan(case.conn, 2, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
    ])
    case.conn.commit()
    done = case.command("create", case.task(2, case.op_id), case.values(
        3, actual_start="2026-09-08T08:00:00", actual_end="2026-09-08T09:00:00",
        effective_processing_hours=1))["data"]["rows"][0]
    draft = create(case, {"base": {"plan_ref": case.plan_ref(2)}}, key="revoked-early-anchor-draft")
    first = _task_of(draft, "B1", 1)
    assert (first["start"], first["end"]) == ("2026-09-08T08:00:00", "2026-09-08T09:00:00")
    assert "execution_resource_overlap" not in codes(draft), draft["validation"]
    _void(case, done, "撤销窗口前的完工报工")

    reread = read_draft(case.conn, draft["draft_ref"])
    first = _task_of(reread, "B1", 1)
    assert (first["start"], first["end"]) == ("2026-09-08T08:00:00", "2026-09-08T09:00:00")
    assert {"scenario_execution_anchor_outdated", "execution_resource_overlap"} <= _task_codes(reread, first), (
        reread["validation"])


def _resource_row(data, case, kind, key):
    return next(
        row for row in data["capacity"]["resources"]
        if row["resource_type"] == kind and row["resource_ref"] == case.ref(kind, key)
    )


def _save(case, data, name, key):
    return written_scenario(service(case.conn), service(case.conn).save(data["draft_ref"], {"name": name}, data["write_context"]["write_token"], key))


def _created_report(outcome):
    """The report a committed ledger ``create`` command just appended."""
    assert outcome["result"] == "committed", outcome
    return outcome["data"]["rows"][-1]


def _two_batch_plan(case, key):
    """B1（3 小时）与 B2（1 小时）都在 M1/O1 上真实排产并经公开候选采用：B1 排 08:00–11:00，B2 紧接着排 11:00–12:00。"""
    case.batch("B2")
    other = case.operation("B2", unit_us=HOUR_US // 3)
    case.conn.commit()
    version = _adopted_candidate(case, key, "B1", "B2", start_date="2026-09-09")
    assert [tuple(row) for row in case.conn.execute(
        "SELECT op_id,machine_id,operator_id,start_time,end_time FROM Schedule WHERE version=? ORDER BY start_time",
        (version,))] == [
        (case.op_id, "M1", "O1", "2026-09-09T08:00:00", "2026-09-09T11:00:00"),
        (other, "M1", "O1", "2026-09-09T11:00:00", "2026-09-09T12:00:00")]
    return version


def _split_report(case, version):
    """B1 分段换机报齐：08:00–09:00 在 M1/O1，09:00–11:00 在 M2/O2，首尾时刻与首段人机恰好等于它的预约。"""
    case.command("create", case.task(version, case.op_id), case.values(
        1, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=1))
    case.command("create", case.task(version, case.op_id), case.values(
        2, actual_start="2026-09-09T09:00:00", actual_end="2026-09-09T11:00:00", effective_processing_hours=2,
        actual_machine_ref=case.ref("machine", "M2"), actual_operator_ref=case.ref("operator", "O2")))


def test_unanchored_reservation_keeps_its_own_occupancy_after_split_reports_complete_it(trial_case):
    """没有建稿锚的普通预约 B1（M1/O1 08:00–11:00）在试调里与挪到 09:00–10:00 的 B2 重叠 1 小时；之后 B1 分段换机报齐。
    B1 仍是普通预约：旧稿重读、保存返回与方案重开中，M1/O1 保持安排累计/占用并集/重叠 4/3/1h，同时 M2/O2 各完整保留
    已发生的 09:00–11:00（2.0h）真实占用。"""
    case = trial_case
    version = _two_batch_plan(case, "split-reservation")
    draft = create(case, {"base": {"plan_ref": case.plan_ref(version)}}, key="split-reported-reservation-draft")
    other = next(index for index, task in enumerate(draft["tasks"]) if task["batch_id"] == "B2")
    draft = changed(case, draft, task=other, start="2026-09-09T09:00:00", machine="M1", operator="O1",
                    key="split-reported-reservation-change")
    assert {"machine_overlap", "operator_overlap"} <= codes(draft), draft["validation"]
    _split_report(case, version)

    reread = read_draft(case.conn, draft["draft_ref"])
    assert "execution_anchor" not in _task_of(reread, "B1", 1)
    saved = _save(case, reread, "Split reported reservation", "split-reported-reservation-save")
    for data in (reread, saved):
        assert {"machine_overlap", "operator_overlap"} <= codes(data), data["validation"]
        for kind, key in (("machine", "M1"), ("operator", "O1")):
            row = _resource_row(data, case, kind, key)
            assert (row["arranged_hours"], row["occupied_hours"], row["overlap_hours"]) == pytest.approx((4.0, 3.0, 1.0))
        for kind, key in (("machine", "M2"), ("operator", "O2")):
            row = _resource_row(data, case, kind, key)
            assert (row["arranged_hours"], row["occupied_hours"], row["overlap_hours"]) == pytest.approx((2.0, 2.0, 0.0))
            assert row["segments"] == [
                {"start": "2026-09-09T09:00:00", "end": "2026-09-09T11:00:00", "concurrent_operations": 1}
            ]


def test_adopted_trial_history_counts_its_saved_reservations_not_reports_after_adoption(trial_case):
    """从同一份合法正式计划建无冲突的试调，保存并经公开采用；之后 B1 分段换机报齐。公开历史按这次采用的条目读：M1/O1
    在 08:00–11:00 各占 3 小时、08:00–16:00 各占 4 小时，都是方案保存的预约，不是采用之后的报工。"""
    case = trial_case
    version = _two_batch_plan(case, "adopted-history")
    draft = create(case, {"base": {"plan_ref": case.plan_ref(version)}}, key="adopted-history-draft")
    assert draft["validation"]["issues"] == [], draft["validation"]
    saved = _save(case, draft, "Adopted history", "adopted-history-save")
    checked = adoption_service(case.conn).preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"], checked["validation"]
    adopted = adoption_service(case.conn).adopt(saved["scenario_ref"], checked["write_context"]["write_token"],
                                                "adopted-history-adopt", INTENT)
    assert adopted["result"] == "committed", adopted
    _split_report(case, adopted["data"]["official_plan"]["version"])

    client = history_api(case)
    for end, hours in (("2026-09-09T11:00:00", 3), ("2026-09-09T16:00:00", 4)):
        entry = history_read(client, timeline="official", selected_entry_ref="adoption:" + adopted["receipt_ref"],
                             range_start="2026-09-09T08:00:00", range_end=end,
                             metric_keys=["machine_occupied_hours", "operator_occupied_hours"])["data"]["selection"]["entry"]
        assert {kind: entry["metrics"][kind + "_occupied_hours"]["value"] for kind in ("machine", "operator")} == {
            "machine": pytest.approx(hours), "operator": pytest.approx(hours)}


def test_unanchored_reservation_still_meets_its_machine_downtime_after_reported_elsewhere(trial_case):
    """没有建稿锚的预约改到 M2 13:00–16:00，命中 M2 13:00–14:00 的停机；之后这道工序在 M1 08:00–09:00 报齐。预约仍是
    普通预约，旧稿重读照常报 machine_downtime。"""
    case = trial_case
    draft = changed(case, create(case))
    assert (draft["tasks"][0]["start"], draft["tasks"][0]["end"]) == ("2026-09-09T13:00:00", "2026-09-09T16:00:00")
    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id,start_time,end_time,start_us,end_us,reason_code,status) "
        "VALUES ('M2','2026-09-09 13:00:00','2026-09-09 14:00:00',?,?,'maintenance','active')",
        (datetime_to_us(datetime(2026, 9, 9, 13)), datetime_to_us(datetime(2026, 9, 9, 14))),
    )
    case.conn.commit()
    assert "machine_downtime" in codes(read_draft(case.conn, draft["draft_ref"]))
    case.command("create", case.task(1, case.op_id), case.values(
        3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=1))

    reread = read_draft(case.conn, draft["draft_ref"])
    assert "execution_anchor" not in reread["tasks"][0]
    assert "machine_downtime" in codes(reread), reread["validation"]


def test_completed_anchor_corrected_into_an_unseedable_completion_keeps_its_actual_hours(trial_case):
    """建稿时 B1 按 08:00–10:00 的完工实绩固定（标准工时 3 小时）；之后后段报工更正为 10:00 起止同刻，B1 仍有效完工（共
    1 小时），但标准工时为正的工序有起止同刻的报工，压不成求解种子（中间留空的两段可以）。旧稿重读报
    scenario_execution_anchor_outdated，按这 1 小时实占计，不按标准工时重算，不误报 calendar_duration_conflict。"""
    case = trial_case
    case.plan(1, [case.op_id])
    case.command("create", case.task(1, case.op_id), case.values(
        1, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=1))
    later = _created_report(case.command("create", case.task(1, case.op_id), case.values(
        2, actual_start="2026-09-09T09:00:00", actual_end="2026-09-09T10:00:00", effective_processing_hours=1)))
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="unseedable-completion-draft")
    anchor = draft["tasks"][0]["execution_anchor"]
    assert (anchor["start"], anchor["end"], anchor["basis"]) == (
        "2026-09-09T08:00:00", "2026-09-09T10:00:00", "completed_actuals")
    corrected = case.command("correct", later["report_ref"], {
        "original_revision_ref": later["revision_ref"], "actual_start": "2026-09-09T10:00:00",
        "effective_processing_hours": 0, "reason": "后段只在 10 点登记了数量"})
    assert corrected["result"] == "committed", corrected

    reread = read_draft(case.conn, draft["draft_ref"])
    found = codes(reread)
    assert {"scenario_execution_anchor_outdated", "execution_anchor_unproven"} <= found, reread["validation"]
    assert "calendar_duration_conflict" not in found, reread["validation"]
    assert _occupied_hours(reread, case, "machine", "M1") == pytest.approx(1)
    assert _occupied_hours(reread, case, "operator", "O1") == pytest.approx(1)


def test_anchored_predecessor_bounds_its_successor_by_its_corrected_finish(trial_case):
    """建稿时第 1 道按 08:00–09:00 的完工实绩固定，第 2 道在稿里挪到 09:00 开工；之后第 1 道报工更正为 10:00 完工，它仍
    是有效完工。第 2 道按第 1 道本阶段的确认完工时刻受约束：旧稿重读、保存返回与方案重开都报 precedence_violation。"""
    case = trial_case
    second = case.operation(seq=2, unit_us=HOUR_US)
    publish_official_plan(case.conn, 1, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
        {"op_id": second, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-09T14:00:00"},
    ])
    case.conn.commit()
    done = _created_report(case.command("create", case.task(1, case.op_id), case.values(
        3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=1)))
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="anchored-predecessor-draft")
    assert _task_of(draft, "B1", 1)["execution_anchor"]["end"] == "2026-09-09T09:00:00"
    later = next(index for index, task in enumerate(draft["tasks"]) if task["sequence"] == 2)
    draft = changed(case, draft, task=later, start="2026-09-09T09:00:00", machine="M1", operator="O1")
    assert "precedence_violation" not in codes(draft), draft["validation"]
    corrected = case.command("correct", done["report_ref"], {
        "original_revision_ref": done["revision_ref"], "actual_end": "2026-09-09T10:00:00",
        "effective_processing_hours": 2, "reason": "第 1 道实际 10 点才完工"})
    assert corrected["result"] == "committed", corrected

    reread = read_draft(case.conn, draft["draft_ref"])
    saved = _save(case, reread, "Corrected predecessor", "anchored-predecessor-save")
    for data in (reread, saved):
        first, successor = _task_of(data, "B1", 1), _task_of(data, "B1", 2)
        assert [(item["task_ref"], item["related_task_ref"]) for item in data["validation"]["issues"]
                if item["code"] == "precedence_violation"] == [(successor["task_ref"], first["task_ref"])]


def test_unanchored_predecessor_bounds_its_successor_by_its_draft_arrangement(trial_case):
    """没有建稿锚的第 1 道在稿里排 13:00–16:00、第 2 道排 10:00–13:00，草稿内先后颠倒；之后第 1 道在现场 08:00–09:00
    报齐。第 1 道仍是普通预约，按草稿安排的终点约束第 2 道：旧稿重读仍报 precedence_violation。"""
    case = trial_case
    second = case.operation(seq=2, unit_us=HOUR_US)
    publish_official_plan(case.conn, 1, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
        {"op_id": second, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-09T14:00:00"},
    ])
    case.conn.commit()
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="unanchored-predecessor-draft")
    first = next(index for index, task in enumerate(draft["tasks"]) if task["sequence"] == 1)
    later = next(index for index, task in enumerate(draft["tasks"]) if task["sequence"] == 2)
    draft = changed(case, draft, task=first, start="2026-09-09T13:00:00", machine="M1", operator="O1")
    draft = changed(case, draft, task=later, start="2026-09-09T10:00:00", machine="M2", operator="O2",
                    key="trial-change-00000002")
    assert "precedence_violation" in codes(draft), draft["validation"]
    case.command("create", case.task(1, case.op_id), case.values(
        3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=1))

    reread = read_draft(case.conn, draft["draft_ref"])
    assert "execution_anchor" not in _task_of(reread, "B1", 1)
    assert "precedence_violation" in codes(reread), reread["validation"]


_POINT_KEYS = ("event_kind", "duration_seconds", "occupies_resources")


def _zero_anchor_case(case, request_key):
    """B2 的真零工时第 1 道（准备与单件工时都为 0）在 M2/O2 10:00 零时长报齐后建稿：它按这次零时长完工固定。返回
    (草稿, 这条零时长报工)。"""
    case.batch("B2")
    point = case.operation("B2", seq=1, setup_us=0, unit_us=0)
    publish_official_plan(case.conn, 1, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
        {"op_id": point, "machine_id": "M2", "operator_id": "O2",
         "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T10:00:00"},
    ])
    case.conn.commit()
    zero = _created_report(case.command("create", case.task(1, point), case.values(
        3, actual_start="2026-09-09T10:00:00", actual_end="2026-09-09T10:00:00", effective_processing_hours=0,
        actual_machine_ref=case.ref("machine", "M2"), actual_operator_ref=case.ref("operator", "O2"))))
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key=request_key)
    task = _task_of(draft, "B2", 1)
    assert {key: task[key] for key in _POINT_KEYS} == {"event_kind": "point", "duration_seconds": 0,
                                                       "occupies_resources": False}
    return draft, zero


def _assert_point_anchor_withdrawn(data):
    """The zero-length completed anchor no longer stands: the current task drops the point keys and keeps its old
    zero-length arrangement, its anchor and the anchor's outdated issue; its original arrangement stays a point."""
    task = _task_of(data, "B2", 1)
    assert not set(_POINT_KEYS) & set(task), task
    assert task["start"] == task["end"] == "2026-09-09T10:00:00"
    assert {key: task["original"][key] for key in _POINT_KEYS} == {"event_kind": "point", "duration_seconds": 0,
                                                                   "occupies_resources": False}
    assert task["original"]["start"] == task["original"]["end"] == "2026-09-09T10:00:00"
    assert (task["execution_anchor"]["start"], task["execution_anchor"]["end"], task["execution_anchor"]["basis"]) == (
        "2026-09-09T10:00:00", "2026-09-09T10:00:00", "completed_actuals")
    assert "scenario_execution_anchor_outdated" in _task_codes(data, task), data["validation"]


def test_completion_corrected_to_one_instant_after_its_candidate_is_a_current_point_through_adoption(trial_case):
    """真零工时工序（准备与单件工时都为 0）先在 M2/O2 报 09:00–10:00，排出候选后这笔报工更正为 10:00 零时长完工，再从
    该候选建稿。原安排仍是候选排的 09:00–10:00；当前侧按这次零时长完工固定，由当前侧的完工事实证明是点事件：建稿、
    重读、保存返回与方案重开都带当前点三键，工时给出标准工时 0 与目标量 3，没有 duration_reason；采用后新正式计划里
    它是点事件。"""
    case = trial_case
    case.batch("B2")
    point = case.operation("B2", seq=1, setup_us=0, unit_us=0)
    case.conn.commit()
    version = _adopted_candidate(case, "current-point-v1", "B1", "B2", start_date="2026-09-09")
    report = _created_report(case.command("create", case.task(version, point), case.values(
        3, actual_start="2026-09-09T09:00:00", actual_end="2026-09-09T10:00:00", effective_processing_hours=1,
        actual_machine_ref=case.ref("machine", "M2"), actual_operator_ref=case.ref("operator", "O2"))))
    accepted = case.accept(key="current-point-candidate-run", settings=case.settings("B1", "B2"))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "complete", run
    corrected = case.command("correct", report["report_ref"], {
        "original_revision_ref": report["revision_ref"], "actual_start": "2026-09-09T10:00:00",
        "effective_processing_hours": 0, "reason": "零工时工序按完工时刻登记"})
    assert corrected["result"] == "committed", corrected

    draft = create(case, {"base": {"candidate_ref": run["candidates"][0]["candidate_ref"]}}, key="current-point-draft")
    reread = read_draft(case.conn, draft["draft_ref"])
    saved = _save(case, reread, "Current point", "current-point-save")
    for data in (reread, saved):
        task = _task_of(data, "B2", 1)
        assert {key: task[key] for key in _POINT_KEYS} == {"event_kind": "point", "duration_seconds": 0,
                                                           "occupies_resources": False}, task
        assert task["start"] == task["end"] == "2026-09-09T10:00:00"
        assert (task["original"]["start"], task["original"]["end"]) == ("2026-09-09T09:00:00", "2026-09-09T10:00:00")
        assert not set(_POINT_KEYS) & set(task["original"])
        assert task["duration_reason"] is None
        assert (task["hours"]["total_hours"], task["hours"]["quantity"]) == (0, 3)
        assert _task_codes(data, task) == set(), data["validation"]
    checked = adoption_service(case.conn).preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"], checked["validation"]
    adopted = adoption_service(case.conn).adopt(saved["scenario_ref"], checked["write_context"]["write_token"],
                                                "current-point-adopt", INTENT)
    assert adopted["result"] == "committed", adopted
    assert tuple(case.conn.execute("SELECT start_time,end_time,is_point_event FROM Schedule WHERE version=? AND op_id=?",
                                   (adopted["data"]["official_plan"]["version"], point)).fetchone()) == (
        "2026-09-09T10:00:00", "2026-09-09T10:00:00", 1)


@pytest.mark.parametrize("revision", ["corrected_to_an_hour", "voided"])
def test_zero_duration_completed_anchor_no_longer_standing_is_no_current_point(trial_case, revision):
    """真零工时工序建稿时按零时长完工固定；之后这条报工补正为 09:00–10:00（1 小时），或被撤销。当前任务不再是点：旧稿重读、
    保存返回与方案重开都撤下当前点事件三键，原安排仍是原点，执行锚与它的失效原因照常保留。"""
    case = trial_case
    draft, zero = _zero_anchor_case(case, "zero-anchor-withdrawn-" + revision)
    if revision == "voided":
        _void(case, zero, "撤销零时长完工报工")
    else:
        corrected = case.command("correct", zero["report_ref"], {
            "original_revision_ref": zero["revision_ref"], "actual_start": "2026-09-09T09:00:00",
            "effective_processing_hours": 1, "reason": "零时长报工补正为实际加工时段"})
        assert corrected["result"] == "committed", corrected

    reread = read_draft(case.conn, draft["draft_ref"])
    saved = _save(case, reread, "Withdrawn point " + revision, "zero-anchor-withdrawn-save-" + revision)
    for data in (reread, saved):
        _assert_point_anchor_withdrawn(data)


def test_zero_duration_completion_corrected_to_another_machine_counts_one_machine_change_on_every_reading(trial_case):
    """真零工时工序建稿时按 M2/O2 10:00 的零时长完工固定，与正式计划同机同人同一时刻，未变。之后这笔报工的实际设备
    更正为 M3（O2 没有 M3 的操作授权，人员一并更正为 O3），仍是同一时刻的零时长完工：没有正时长报工段，当前侧按这笔
    报工的设备人员算，与原侧的 M2/O2 不同。旧稿重读、保存后方案重开与从同一正式计划重新建稿都计实绩变化、换设备 1。"""
    case = trial_case
    draft, zero = _zero_anchor_case(case, "zero-anchor-machine-draft")
    same = (False, "unchanged", False)
    assert change_summary(draft) == ({"B1": same, "B2": same}, {"B1": (0, 0), "B2": (0, 0)}, (0, 0))
    corrected = case.command("correct", zero["report_ref"], {
        "original_revision_ref": zero["revision_ref"], "actual_machine_ref": case.ref("machine", "M3"),
        "actual_operator_ref": case.ref("operator", "O3"), "reason": "零时长完工实际在 M3 上"})
    assert corrected["result"] == "committed", corrected

    reread = read_draft(case.conn, draft["draft_ref"])
    saved = _save(case, reread, "Corrected point machine", "zero-anchor-machine-save")
    rebuilt = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="zero-anchor-machine-rebuild")
    for data in (reread, saved, rebuilt):
        assert change_summary(data) == ({"B1": same, "B2": (True, "execution_change", False)},
                                  {"B1": (0, 0), "B2": (1, 1)}, (1, 1))


@pytest.mark.parametrize(
    ("mode", "machine_key", "operator_key", "expected_kind", "expected_key"),
    [
        ("machine_only", "M3", None, "machine", "M3"),
        ("operator_only", None, "O3", "operator", "O3"),
        ("both_missing", None, None, None, None),
    ],
)
def test_one_sided_resource_report_retains_known_occupancy_and_skips_double_missing(
    trial_case, mode, machine_key, operator_key, expected_kind, expected_key
):
    """经公开报工入口登记 06:00–07:00 单边资源（仅 M3 或仅 O3）时，草稿 GET、保存回执与方案重开均保真计入该侧 1.0h
    实际占用并将 time_scope.start 扩至 06:00；双缺 (None, None) 保留原报工告警与保护，但不生成空身份资源行、不扩容量窗。"""
    case = trial_case
    case.plan(1, [case.op_id], start="2026-09-09T08:00:00", end="2026-09-09T11:00:00")
    outcome = case.command(
        "create",
        case.task(1, case.op_id),
        case.values(
            1,
            actual_start="2026-09-09T06:00:00",
            actual_end="2026-09-09T07:00:00",
            effective_processing_hours=1,
            actual_machine_ref=None if machine_key is None else case.ref("machine", machine_key),
            actual_operator_ref=None if operator_key is None else case.ref("operator", operator_key),
        ),
    )
    assert outcome["result"] == "committed", outcome

    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="one-sided-draft-" + mode)
    reread = read_draft(case.conn, draft["draft_ref"])
    saved = _save(case, reread, "One sided " + mode, "one-sided-save-" + mode)
    for data in (reread, saved):
        assert all(row["resource_ref"] is not None for row in data["capacity"]["resources"])
        common = data["capacity"]["resource_common"]
        if expected_kind is not None:
            missing_kind = "operator" if expected_kind == "machine" else "machine"
            assert data["capacity"]["state"] == "partial"
            assert common[expected_kind]["state"] == "complete"
            assert common[missing_kind]["state"] == "partial"
            assert "resource_identity_unknown" in {item["code"] for item in common[missing_kind]["issues"]}
            assert data["time_scope"]["start"] == "2026-09-09T06:00:00"
            row = _resource_row(data, case, expected_kind, expected_key)
            assert (row["arranged_hours"], row["occupied_hours"], row["overlap_hours"]) == pytest.approx((1.0, 1.0, 0.0))
            assert row["segments"] == [
                {"start": "2026-09-09T06:00:00", "end": "2026-09-09T07:00:00", "concurrent_operations": 1}
            ]
        else:
            assert data["capacity"]["state"] == "available"
            assert common["machine"]["state"] == "complete"
            assert common["operator"]["state"] == "complete"
            assert data["time_scope"]["start"] == "2026-09-09T08:00:00"
            refs = {(row["resource_type"], row["resource_ref"]) for row in data["capacity"]["resources"]}
            assert refs == {("machine", case.ref("machine", "M1")), ("operator", case.ref("operator", "O1"))}


def test_trial_capacity_streams_windows_and_segments_within_the_occupancy_budget(trial_case, monkeypatch):
    """驻留预算压到 2 格（一台资源单日窗口的整窗格加 1 个自然日格）：试调容量按批测窗口与并发段，计划的 M1/O1 与报工
    的 M3/O3 逐台各成一批，每帧测完驻留不超过预算；容量结果与大预算一次测完逐字段相同。"""
    from core.services.workbench.facts import resource_projection

    case = trial_case
    case.plan(1, [case.op_id], start="2026-09-09T08:00:00", end="2026-09-09T11:00:00")
    outcome = case.command(
        "create",
        case.task(1, case.op_id),
        case.values(1, actual_start="2026-09-09T06:00:00", actual_end="2026-09-09T07:00:00",
                    effective_processing_hours=1, actual_machine_ref=case.ref("machine", "M3"),
                    actual_operator_ref=case.ref("operator", "O3")),
    )
    assert outcome["result"] == "committed", outcome
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="streamed-capacity-draft")

    def capacity(budget):
        frames, resident, original = [], [], resource_projection.measure_frame

        def measure_and_count(calendar, items):
            original(calendar, items)
            frames.append({(resource["kind"], resource["ref"]) for _index, resource, _need in items})
            resident.append(items[0][0].budget.resident_cells())

        with monkeypatch.context() as scoped:
            scoped.setattr(resource_projection, "MAX_OCCUPANCY_FRAME_CELLS", budget)
            scoped.setattr(resource_projection, "measure_frame", measure_and_count)
            data = read_draft(case.conn, draft["draft_ref"])["capacity"]
        return data, frames, resident

    streamed, frames, resident = capacity(2)
    whole, whole_frames, whole_resident = capacity(200000)
    resources = {(row["resource_type"], row["resource_ref"]) for row in whole["resources"]}
    assert {case.ref("machine", "M3"), case.ref("operator", "O3")} <= {ref for _kind, ref in resources}
    occupied = [row for row in whole["resources"] if row["occupied_hours"]]
    assert occupied and all(row["segments"] for row in occupied)
    # 大预算一帧测完全部资源；压到 2 格后每帧只测一台，驻留始终不超过预算。
    assert whole_frames == [resources] and max(whole_resident) == 2 * len(resources)
    assert sorted(frames, key=sorted) == sorted(({key} for key in resources), key=sorted) and max(resident) <= 2
    assert streamed == whole


def test_trial_capacity_state_available_for_full_known_and_external_only(trial_case):
    """全已知完整班表（两侧 complete）与纯外协（两侧 not_applicable）时，试调顶层 capacity.state 均为 available。"""
    case = trial_case
    case.plan(1, [case.op_id], start="2026-09-09T08:00:00", end="2026-09-09T11:00:00")
    outcome = case.command(
        "create",
        case.task(1, case.op_id),
        case.values(
            1,
            actual_start="2026-09-09T06:00:00",
            actual_end="2026-09-09T07:00:00",
            effective_processing_hours=1,
            actual_machine_ref=case.ref("machine", "M3"),
            actual_operator_ref=case.ref("operator", "O3"),
        ),
    )
    assert outcome["result"] == "committed", outcome
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="full-known-cap-draft")
    reread = read_draft(case.conn, draft["draft_ref"])
    saved = _save(case, reread, "Full known cap", "full-known-cap-save")
    for data in (reread, saved):
        assert data["capacity"]["state"] == "available"
        assert data["capacity"]["resource_common"]["machine"]["state"] == "complete"
        assert data["capacity"]["resource_common"]["operator"]["state"] == "complete"

    # 先把 v1 里已报 1/3 的 B1 经合法报工结案，再发布纯外协批次 v2，验证纯外协两侧 not_applicable 时顶层仍为 available。
    close_out = case.command(
        "create",
        case.task(1, case.op_id),
        case.values(
            2,
            actual_start="2026-09-09T07:00:00",
            actual_end="2026-09-09T09:00:00",
            effective_processing_hours=2,
            actual_machine_ref=case.ref("machine", "M3"),
            actual_operator_ref=case.ref("operator", "O3"),
        ),
    )
    assert close_out["result"] == "committed", close_out
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','Heat treatment','external')")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT')")
    case.conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('PEXT','External only')")
    insert_row(case.conn, "ExternalGroups", dict(group_id="EG", part_no="PEXT", start_seq=1, end_seq=1,
               merge_mode="separate", total_us=None, supplier_id="S1"))
    insert_row(case.conn, "PartOperations", dict(part_no="PEXT", seq=1, op_type_id="EXT", op_type_name="Heat treatment",
               source="external", supplier_id="S1", ext_group_id="EG", ext_us=2 * DAY_US, setup_us=None, unit_us=None,
               status="active"))
    case.batch("BEXT", part_no="PEXT")
    ext_op = case.operation(batch="BEXT", seq=1, op_type_id="EXT", op_type_name="Heat treatment", source="external",
                            supplier_id="S1", machine_id=None, operator_id=None, setup_us=None, unit_us=None, ext_us=2 * DAY_US)
    publish_official_plan(case.conn, 2, [
        {"op_id": ext_op, "machine_id": None, "operator_id": None,
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-11T08:00:00"},
    ])
    case.conn.commit()
    ext_draft = create(case, {"base": {"plan_ref": case.plan_ref(2)}}, key="ext-only-cap-draft")
    ext_reread = read_draft(case.conn, ext_draft["draft_ref"])
    ext_saved = _save(case, ext_reread, "External only cap", "ext-only-cap-save")
    for data in (ext_reread, ext_saved):
        assert data["capacity"]["state"] == "available"
        assert data["capacity"]["resource_common"]["machine"]["state"] == "not_applicable"
        assert data["capacity"]["resource_common"]["operator"]["state"] == "not_applicable"


def test_morning_actuals_do_not_hide_afternoon_planned_overlap_between_summary_and_details(trial_case):
    """两道工序建稿后各在早班（06:00–07:00）报齐完工、没有完工锚，仍是普通预约：下午预约 08:00–11:00 与 09:00–12:00
    在同一资源重叠 2.0h，资源容量汇总冲突工时（自然窗与班内窗）与时段明细的冲突均为 2.0h，早班实绩彼此重叠不计冲突。"""
    from core.services.workbench.facts.archived_calendar import ArchivedCalendar
    from core.services.workbench.facts.resource_calendar import ResourceCalendar
    from core.services.workbench.facts.resource_projection import ResourceTaskIndex

    case = trial_case
    case.batch("B2")
    op2 = case.operation("B2", unit_us=HOUR_US)
    publish_official_plan(case.conn, 1, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
        {"op_id": op2, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-09T14:00:00"},
    ])
    case.conn.commit()
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="morning-actual-afternoon-overlap-draft")
    b2_index = next(index for index, task in enumerate(draft["tasks"]) if task["batch_id"] == "B2")
    draft = changed(
        case,
        draft,
        task=b2_index,
        start="2026-09-09T09:00:00",
        machine="M1",
        operator="O1",
        key="morning-actual-afternoon-overlap-change",
    )
    for target_op in (case.op_id, op2):
        res = case.command(
            "create",
            case.task(1, target_op),
            case.values(
                3,
                actual_start="2026-09-09T06:00:00",
                actual_end="2026-09-09T07:00:00",
                effective_processing_hours=1,
            ),
        )
        assert res["result"] == "committed", res
    reread = read_draft(case.conn, draft["draft_ref"])
    saved = _save(case, reread, "Morning actual afternoon overlap", "morning-actual-afternoon-overlap-save")
    for data in (reread, saved):
        for kind, key in (("machine", "M1"), ("operator", "O1")):
            row = _resource_row(data, case, kind, key)
            assert row["overlap_hours"] == pytest.approx(2.0)
            assert row["window_metrics"]["overlap_hours"] == pytest.approx(2.0)
            assert row["window_metrics"]["overlap_span_hours"] == pytest.approx(2.0)
            assert row["window_metrics"]["span_overlap_hours"] == pytest.approx(2.0)
            assert row["window_metrics"]["conflict"] is True

    # 同源核验 ResourceTaskIndex 汇总与 period_details 在班内与自然窗逐段一致：
    # 早班 06:00–07:00 两道实绩并行免报，08:00–09:00 同工序实绩与自身预约去重免报，09:00–11:00 跨工序预约重叠精确 2.0h。
    machine = {"ref": "M1-ref", "kind": "machine", "saved_id": "M1"}
    operator = {"ref": "O1-ref", "kind": "operator"}
    rows = [
        {"row_ref": "r1", "segment_index": 0, "operation_ref": "op1", "batch_ref": "b1", "batch_label": "B1",
         "process_label": "P1", "start": "2026-09-09T06:00:00", "end": "2026-09-09T07:00:00", "source": "internal",
         "retention_reason": "none", "machine": machine, "operator": operator},
        {"row_ref": "r1", "segment_index": 1, "operation_ref": "op1", "batch_ref": "b1", "batch_label": "B1",
         "process_label": "P1", "start": "2026-09-09T08:00:00", "end": "2026-09-09T09:00:00", "source": "internal",
         "retention_reason": "none", "machine": machine, "operator": operator},
        {"row_ref": "r1", "segment_index": None, "operation_ref": "op1", "batch_ref": "b1", "batch_label": "B1",
         "process_label": "P1", "start": "2026-09-09T08:00:00", "end": "2026-09-09T11:00:00", "source": "internal",
         "retention_reason": "none", "machine": machine, "operator": operator},
        {"row_ref": "r2", "segment_index": 0, "operation_ref": "op2", "batch_ref": "b2", "batch_label": "B2",
         "process_label": "P1", "start": "2026-09-09T06:00:00", "end": "2026-09-09T07:00:00", "source": "internal",
         "retention_reason": "none", "machine": machine, "operator": operator},
        {"row_ref": "r2", "segment_index": None, "operation_ref": "op2", "batch_ref": "b2", "batch_label": "B2",
         "process_label": "P1", "start": "2026-09-09T09:00:00", "end": "2026-09-09T12:00:00", "source": "internal",
         "retention_reason": "none", "machine": machine, "operator": operator},
    ]
    intervals = {
        (row["row_ref"], row["segment_index"]): (
            datetime.fromisoformat(row["start"]),
            datetime.fromisoformat(row["end"]),
        )
        for row in rows
    }
    actual_refs = frozenset({("r1", 0), ("r1", 1), ("r2", 0)})
    day_start, day_end = datetime(2026, 9, 9, 0, 0), datetime(2026, 9, 10, 0, 0)
    # 归档班表：M1 当天 08:00–17:00 一个班。
    archived = ArchivedCalendar({
        "SchemaVersion": [{"id": 1, "version": 54}],
        "WorkbenchEntityRefs": [{"kind": "machine", "ref": machine["ref"], "entity_key": "M1", "active": 1}],
        "Machines": [{"machine_id": "M1", "name": "M1", "status": "active"}], "Operators": [],
        "WorkCalendar": [{"date": "2026-09-09", "day_type": "workday", "efficiency_bp": 10000, "allow_normal": "yes",
                          "allow_urgent": "yes", "remark": None,
                          "periods_json": '[{"start":"08:00","end":"17:00","day_offset":0}]'}],
        "OperatorCalendar": [], "MachineDowntimes": [], "WorkbenchOperatorProfiles": [], "WorkbenchShiftProfiles": [],
        "WorkbenchShiftPatternDays": [], "WorkbenchCalendarDefaults": [],
    })
    (_resource, projected), = archived.project([machine], day_start, day_end).resources
    cal = ResourceCalendar(projected["days"])
    index = ResourceTaskIndex(
        rows,
        day_start,
        day_end,
        calendar=archived,
        cross_window=False,
        task_intervals=intervals,
        actual_occupancy_refs=actual_refs,
    )
    wm = index.window(machine, cal)
    assert wm["overlap_hours"] == pytest.approx(2.0)
    assert wm["overlap_span_hours"] == pytest.approx(2.0)
    assert wm["span_overlap_hours"] == pytest.approx(2.0)
    assert wm["conflict"] is True
    day_bound, = index.period_bounds(machine, grain="day")
    detail, _spans = index.period_details(machine, cal, day_bound)
    expected_conflict = [{
        "start": "2026-09-09T09:00:00",
        "end": "2026-09-09T11:00:00",
        "operation_refs": ["op1", "op2"],
        "row_refs": ["r1", "r2"],
    }]
    assert detail["conflicts"] == expected_conflict
    assert detail["reservation_overlaps"] == expected_conflict
