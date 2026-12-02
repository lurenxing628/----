"""Real calendar, qualification, execution ledger and editable business conflicts."""

import json
from contextlib import nullcontext
from datetime import date, datetime
from types import SimpleNamespace
from typing import Optional

import pytest
from flask import Blueprint, Flask, g

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_batch_material import material_row_key, normalize_material_changes
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_preflight import HoldWindowSpec, RunDates
from core.services.personnel.operator_qualification import OperatorQualificationError, OperatorQualificationService
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.batch.service import WorkbenchBatchService
from core.services.workbench.facts.trial_origin import OfficialTrialSource
from core.services.workbench.run import schedule_occupancy_constraints
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.schedule_occupancy_constraints import collect_occupancy_issues
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.services.workbench.trial import constraints, facts
from core.services.workbench.trial.constraints import admitted_spans, build_trial_intervals
from core.services.workbench.trial.occupancy import reported_archive
from core.services.workbench.trial.protection import TrialProtection
from core.shared.local_datetime import datetime_to_us
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.identity_metadata_support import insert_row
from tests.workbench.plan_catalog_support import insert_schedule_rows, update_schedule_rows
from tests.workbench.run_candidate_adoption_support import service as candidate_adoption
from tests.workbench.run_compute_support import compute_run, prepare_run_input
from tests.workbench.trial_adoption_support import INTENT
from tests.workbench.trial_adoption_support import service as adoption_service
from tests.workbench.trial_support import (
    candidate,
    change,
    create,
    official,
    read_draft,
    read_scenario,
    service,
    snapshot,
)
from tests.workbench.trial_support import trial_case as trial_case
from web.routes.workbench.batches import register_batch_routes
from web.runtime_host import install_wall_clock


def codes(data):
    return {row["code"] for row in data["validation"]["issues"]}


def test_resources_and_start_one_change_and_conflict_remains_editable(trial_case):
    case = trial_case
    draft = create(case)
    conflicted = change(case, draft, operator="O1")["data"]
    assert "machine_authorization_missing" in codes(conflicted)
    assert conflicted["validation"]["constraints_status"] == "blocked"
    assert set(conflicted["validation"]) == {"constraints_status", "issues"}
    assert conflicted["tasks"][0]["edit_context"]["can_change"] is True
    fixed = change(case, conflicted, key="trial-change-00000002")["data"]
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
    other = case.operation(seq=2, op_type_id="T2", op_type_name="Milling", unit_hours=1)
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


def test_old_lock_mark_no_longer_blocks_trial_changes(trial_case):
    """正式计划里的锁定标记（旧版「锁定近期排程」顺带打上的）不再起作用：没报工、不在不重排时段里的工序试调照常能改。"""
    case = trial_case
    draft = create(case)
    case.conn.execute("UPDATE Schedule SET lock_status='locked'")
    case.conn.commit()
    refreshed = read_draft(case.conn, draft["draft_ref"])
    assert refreshed["tasks"][0]["edit_context"] == {"blocked_reasons": [], "can_change": True}
    task = change(case, refreshed)["data"]["tasks"][0]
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
    assert not codes(refreshed) & {"operator_skill_missing", "machine_authorization_missing"}
    before = snapshot(case.conn)
    with pytest.raises(WorkbenchCommandRejected) as error:
        change(case, refreshed)
    assert error.value.code == "execution_protected"
    assert snapshot(case.conn) == before


def _sync_operations(case, batch_id, key):
    """经公开的批次工序同步（sync-preview → sync-confirm，即 batch.sync_confirm）按工艺模板重建批次全部工序，
    旧工序连同永久编号一并退役；返回按工序号排列的新工序编号。"""
    app = Flask("trial-batch-sync")
    install_wall_clock(app, datetime.now)
    app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"] = case.app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"]
    blueprint = Blueprint("workbench", __name__)
    register_batch_routes(blueprint)
    app.register_blueprint(blueprint)

    @app.before_request
    def bind():
        g.db = case.conn

    client = app.test_client()
    path = "/api/workbench/v1/entities/batch/" + case.ref("batch", batch_id)
    snapshot_ref = client.get(path).get_json()["meta"]["snapshot_ref"]
    preview = client.post(path + "/sync-preview", json={"input": {}, "snapshot_ref": snapshot_ref})
    assert preview.status_code == 200, preview.get_json()
    data = preview.get_json()["data"]
    confirmed = client.post(path + "/sync-confirm", json={"request_key": key, "write_token": data["write_context"]["write_token"],
                                                           "input": {"preview_ref": data["preview_ref"]}})
    assert confirmed.status_code == 200 and confirmed.get_json()["result"] == "committed", confirmed.get_json()
    return [row[0] for row in case.conn.execute("SELECT id FROM BatchOperations WHERE batch_id=? ORDER BY seq", (batch_id,))]


def _confirm_p1_template(conn, stamp):
    conn.execute(
        "UPDATE Parts SET route_parsed='yes', route_confirmed_at=?, source_confirmed_at=?, hours_confirmed_at=? "
        "WHERE part_no='P1'",
        (stamp, stamp, stamp),
    )


def _merged_external_members(case):
    """B1 的工艺补进合并外协组 G 的第 2、3 道，经公开的批次工序同步按模板重建 B1：第 1 道也换成按模板新建的工序，
    ``case.op_id`` 随之指向它；返回两道合并外协工序编号。"""
    case.conn.execute("UPDATE OpTypes SET category='both' WHERE op_type_id='T1'")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','T1')")
    case.conn.execute("INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_days,supplier_id) "
                      "VALUES ('G','P1',2,3,'merged',1,'S1')")
    stamp = "2026-09-09T00:00:00.000000Z"
    _confirm_p1_template(case.conn, stamp)
    case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_hours,unit_hours,"
                      "source_confirmed_at,hours_confirmed_at) VALUES ('P1',1,'T1','Turning','internal',0,1,?,?)",
                      (stamp, stamp))
    for seq in (2, 3):
        case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,"
                          "ext_group_id,setup_hours,unit_hours,source_confirmed_at,hours_confirmed_at) "
                          "VALUES ('P1',?,'T1','Turning','external','S1','G',0,0,?,?)", (seq, stamp, stamp))
    case.conn.commit()
    case.op_id, *members = _sync_operations(case, "B1", "trial-merged-external-sync-01")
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
    case.command('create', case.task(1, members[0]), case.values(3, actual_start='2026-09-09T11:00:00',
        actual_end='2026-09-10T11:30:00', effective_processing_hours=1,
        actual_machine_ref=None, actual_operator_ref=None))
    return members, movable


def test_confirmed_merged_return_replaces_estimate_in_real_trial_adoption(trial_case):
    case = trial_case
    members, _ = _mixed_external_cycle(case)
    settings = case.settings('B2')
    checked = PreflightService(case.conn).evaluate_input(settings, material_day=date.today().isoformat()).data
    assert checked['blockers'] == []
    prepared = prepare_run_input(case.conn, settings, case.projections('B2'))
    assert prepared.normalized_batch_ids == ['B2'] and not prepared.execution_guard.execution_completed_op_ids
    assert compute_run(case.conn, settings, case.projections('B2')).state == 'complete'
    retained = {table: list(case.conn.execute('SELECT * FROM ' + table)) for table in
                ('WorkbenchProductionReports', 'WorkbenchProductionReportRevisions')}
    run = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(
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
    draft = change(case, draft, task=index, start='2026-09-11T08:00:00',
                   machine='M2', operator='O2', key='merged-legacy-trial-change-01')['data']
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
        projection = case.ledger.project_operation_map(scope, [ref]).by_ref[ref]
    assert projection.execution_state == 'unreported' and projection.confirmed_finish is None
    assert projection.known_completed_quantity == 0
    refreshed = prepare_run_input(case.conn, case.settings('B1', 'B2'), case.projections())
    assert members[1] in refreshed.seeds.frozen_op_ids
    assert (
        members[0] in refreshed.execution_guard.execution_completed_op_ids
        and case.op_id in refreshed.execution_guard.execution_completed_op_ids
    )
    seeds = {seed['op_id']: (seed['start_time'], seed['end_time']) for seed in refreshed.seeds.seed_results}
    assert seeds[members[1]] == (datetime(2026, 9, 9, 11), datetime(2026, 9, 10, 11, 30))
    for table, old in retained.items():
        assert list(case.conn.execute('SELECT * FROM ' + table)) == old


def _report(start, end, hours, machine: Optional[str] = "MR1", operator: Optional[str] = "OR1"):
    return {"actual_start": start, "actual_end": end, "effective_processing_hours": hours,
            "actual_machine_ref": machine, "actual_operator_ref": operator}


def _execution(state, reports=(), first=None, finish=None):
    return {"execution_state": state, "reports": list(reports), "first_actual_start": first, "confirmed_finish": finish,
            "target_quantity": 3}


def _trial_row(name, op_id, window, execution):
    current = {"start": window[0], "end": window[1], "machine_ref": "MR1", "operator_ref": "OR1",
               "machine_id": "M1", "operator_id": "O1"}
    return {"row_ref": "row-" + name, "source_row_ref": "src-" + name, "operation_ref": "op-" + name,
            "task_ref": "task-" + name,
            "original": {
                "operation": {"source": "internal", "id": op_id},
                "arrangement": current,
                "execution": execution,
                "source_basis_kind": "planned",
            },
            "current": current}


def _live_issues(rows, others=(), schedule=()):
    """一次现场资源核验：每道工序都有在用来源编号，当前正式计划的安排都在 M1/O1，报工资源经现场永久编号换回业务编号。"""
    operations = [(row["operation_ref"], row["original"]["operation"]["id"], 1, row["original"]["execution"])
                  for row in rows]
    operations.extend(others)
    latest_schedule = {
        op_id: {
            "op_id": op_id,
            "start_us": datetime_to_us(datetime.fromisoformat(start)),
            "end_us": datetime_to_us(datetime.fromisoformat(end)),
            "is_point_event": 1 if start == end else 0,
            "machine_id": "M1",
            "operator_id": "O1",
        }
        for op_id, start, end in schedule
    }
    live = {"execution": {ref: execution for ref, _, _, execution in operations},
            "execution_reported": {ref: reported_archive(execution) for ref, _, _, execution in operations},
            "execution_operations": {
                ref: {"operation_ref": ref, "identity_active": 1, "id": op_id,
                      "source": "internal", "setup_hours": 0, "unit_hours": unit_hours}
                for ref, op_id, unit_hours, _ in operations
            },
            "origin": SimpleNamespace(
                unarranged={},
                source=OfficialTrialSource({}, RunDates(datetime(2026, 9, 9), date(2026, 9, 9)), HoldWindowSpec.default()),
                admission_operations={},
                admission_refs_by_op_id={},
                admission={"facts": {"tables": {"BatchOperations": [], "WorkbenchPlanSourceRefs": []}}},
            ),
            "preflight_facts": SimpleNamespace(refs={("machine", "M1"): "MR1", ("operator", "O1"): "OR1"},
                                               operation_refs={op_id: ref for ref, op_id, _, _ in operations})}
    reported = live["execution_reported"]
    cutoff = min(
        datetime.fromisoformat(row["current"]["start"]) for row in rows
    ).replace(hour=0, minute=0, second=0, microsecond=0)
    return collect_occupancy_issues(
        rows,
        live,
        trial_intervals=build_trial_intervals(rows, reported=reported, current_spans=admitted_spans(rows)),
        latest_schedule=latest_schedule,
        since=cutoff,
    )


def _resource_codes(*, unit_hours, reports, finish="2026-09-09T10:00:00"):
    done = _execution("complete", reports, "2026-09-09T10:00:00", finish)
    row = _trial_row("trial", 8, ("2026-09-09T09:00:00", "2026-09-09T12:00:00"), _execution("unreported"))
    return sorted(item["code"] for item in _live_issues(
        [row], [("op-actual", 7, unit_hours, done)], [(7, "2026-09-09T10:00:00", finish)]))


def test_completed_point_work_zero_duration_reports_hold_no_resources():
    point = "2026-09-09T10:00:00"
    assert _resource_codes(unit_hours=0, reports=[_report(point, point, 0)]) == []
    mixed = [_report(point, point, 0), _report(point, "2026-09-09T11:00:00", 1)]
    assert _resource_codes(unit_hours=0, reports=mixed, finish="2026-09-09T11:00:00") == [
        "execution_resource_overlap", "machine_overlap", "operator_overlap"]
    # 正工时工序的零时长报工不是合法点报工，占用区间无法证明。
    assert _resource_codes(unit_hours=1, reports=[_report(point, point, 0)]) == ["execution_resource_interval_unknown"]


def test_moved_completed_row_real_production_only_reports_execution_overlap():
    done = _execution("complete", [_report("2026-09-09T08:00:00", "2026-09-09T09:00:00", 1)],
                      "2026-09-09T08:00:00", "2026-09-09T09:00:00")

    def issues(window):
        moved = _trial_row("x", 1, ("2026-09-09T13:00:00", "2026-09-09T14:00:00"), done)
        rows = [moved, _trial_row("y", 2, window, _execution("unreported"))]
        found = _live_issues(rows, schedule=[(1, "2026-09-09T08:00:00", "2026-09-09T09:00:00"),
                                             (2, "2026-09-09T10:00:00", "2026-09-09T11:00:00")])
        return {(item["code"], item["task_ref"]) for item in found}

    # X 的保存安排挪离了现场种子：它 8–9 点的真实分段只算真实生产重叠，不算设备人员安排重叠。
    assert issues(("2026-09-09T08:30:00", "2026-09-09T09:30:00")) == {("execution_resource_overlap", "task-y")}
    assert issues(("2026-09-09T10:00:00", "2026-09-09T11:00:00")) == set()


def test_too_many_issues_counts_distinct_issues(monkeypatch):
    # 释放未知与时间无关，每行只计一次：同资源上一道未完工工序的多条报工不再把去重前的条数撑过上限。
    monkeypatch.setattr(schedule_occupancy_constraints, "MAX_OCCUPANCY_ISSUES", 10)
    started = _execution("partial", [_report("2026-09-08T08:00:00", "2026-09-08T09:00:00", 1)] * 3, "2026-09-08T08:00:00")
    rows = [_trial_row(str(hour), hour, (f"2026-09-09T{hour:02d}:00:00", f"2026-09-09T{hour:02d}:30:00"),
                       _execution("unreported")) for hour in range(8, 13)]
    found = _live_issues(rows, [("op-started", 7, 1, started)], [(7, "2026-09-08T08:00:00", "2026-09-08T09:00:00")])
    assert [item["code"] for item in found] == ["execution_resource_release_unknown"] * 5
    assert {item["task_ref"] for item in found} == {row["task_ref"] for row in rows}
    # 真冲突仍拒绝：3 行在同一设备人员上互相重叠，去重后 6 条超过上限 3。
    monkeypatch.setattr(schedule_occupancy_constraints, "MAX_OCCUPANCY_ISSUES", 3)
    with pytest.raises(WorkbenchCommandRejected) as error:
        _live_issues([_trial_row(str(index), index, ("2026-09-09T08:00:00", "2026-09-09T11:00:00"),
                                 _execution("unreported")) for index in range(1, 4)])
    assert (error.value.code, error.value.status) == ("validation_too_large", 413)


def test_completed_outside_work_occupies_its_actual_reports_not_its_old_reservation(trial_case):
    case = trial_case
    case.batch("B2")
    outside = case.operation("B2", unit_hours=1 / 3)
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
    moved = change(case, draft, start="2026-09-09T08:00:00")["data"]
    assert {"machine_overlap", "operator_overlap", "execution_resource_overlap"} <= codes(moved)


def test_live_validation_parses_each_stage_execution_once(trial_case, monkeypatch):
    case = trial_case
    case.batch("B2")
    outside = case.operation("B2", unit_hours=1 / 3)
    case.plan(1, [outside], start="2026-09-09T12:00:00", end="2026-09-09T13:00:00")
    m1, o1 = case.ref("machine", "M1"), case.ref("operator", "O1")
    m2, o2 = case.ref("machine", "M2"), case.ref("operator", "O2")
    case.command("create", case.task(1, outside), case.values(3, actual_start="2026-09-09T12:00:00",
        actual_end="2026-09-09T13:00:00", effective_processing_hours=1, actual_machine_ref=m2, actual_operator_ref=o2))
    case.plan(2, [case.op_id], start="2026-09-09T08:00:00", end="2026-09-09T11:00:00")
    # 后段先登记、前段后登记：DTO 报告按登记顺序，typed report_segments 按实际时间顺序，按 report_ref 对齐不串位。
    later = case.command("create", case.task(2, case.op_id), case.values(2, actual_start="2026-09-09T09:00:00",
        actual_end="2026-09-09T11:00:00", effective_processing_hours=2,
        actual_machine_ref=m2, actual_operator_ref=o2))["data"]["rows"][0]
    earlier = case.command("create", case.task(2, case.op_id), case.values(1, actual_start="2026-09-09T08:00:00",
        actual_end="2026-09-09T09:00:00", effective_processing_hours=1))["data"]["rows"][-1]
    refs = {op_id: case.conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1",
                                     (str(op_id),)).fetchone()[0] for op_id in (case.op_id, outside)}
    projected = []
    archived = []

    def observe_projection(projection, snapshot, _build=facts.reported_projection):
        built = _build(projection, snapshot)
        projected.append((projection, built))
        return built

    monkeypatch.setattr(facts, "reported_projection", observe_projection)
    monkeypatch.setattr(
        constraints,
        "reported_archive",
        lambda execution, _parse=constraints.reported_archive: archived.append(execution) or _parse(execution),
    )

    def projections_for(op_id):
        return [(projection, built) for projection, built in projected if projection.operation_ref == refs[op_id]]

    draft = create(case, {"base": {"plan_ref": case.plan_ref(2)}})
    # 正式计划建草稿核验两次（preview、create）：现场侧直接从 typed ExecutionProjection 构造并复用 _cache，
    # 原始侧与现场共享同一 snapshot 对象，全程 0 次触发 reported_archive 重解析 DTO。
    assert archived == []
    assert len({id(projection) for projection, _ in projected}) == len(projected)
    assert len(projections_for(case.op_id)) == 2 and len(projections_for(outside)) == 2
    _, built_op = projections_for(case.op_id)[-1]
    assert [(report["report_ref"], span) for report, span in built_op.spans] == [
        (later["report_ref"], (datetime(2026, 9, 9, 9), datetime(2026, 9, 9, 11))),
        (earlier["report_ref"], (datetime(2026, 9, 9, 8), datetime(2026, 9, 9, 9))),
    ]
    assert built_op.segments == (
        (datetime(2026, 9, 9, 8), datetime(2026, 9, 9, 9), m1, o1),
        (datetime(2026, 9, 9, 9), datetime(2026, 9, 9, 11), m2, o2),
    )

    del projected[:], archived[:]
    reread = read_draft(case.conn, draft["draft_ref"])
    assert not codes(reread) & {"machine_overlap", "operator_overlap", "execution_resource_overlap"}, reread["validation"]
    # 读取已保存草稿时：现场侧每道工序通过 reported_projection 复用 typed 缓存 1 次；
    # v2 为 planned 原安排（R9 MAJOR 4），原侧直接走 planned_occupancy，全程 0 次触发 reported_archive。
    assert len(projections_for(case.op_id)) == 1 and len(projections_for(outside)) == 1
    assert {"parsed_times", "report_segments", "actual_period"} <= set(
        projections_for(case.op_id)[0][0].__dict__["_cache"]
    )
    assert archived == []

    del projected[:], archived[:]
    case.command("correct", later["report_ref"], {
        "original_revision_ref": later["revision_ref"],
        "actual_end": "2026-09-09T10:30:00",
        "effective_processing_hours": 1.5,
        "reason": "更正后段完工时间",
    })
    after_correct = read_draft(case.conn, draft["draft_ref"])
    assert archived == []
    assert projections_for(case.op_id)[0][1].seed == (datetime(2026, 9, 9, 8), datetime(2026, 9, 9, 10, 30))
    assert after_correct["tasks"][0]["execution_at_creation"]["confirmed_finish"] == "2026-09-09T11:00:00"
    assert after_correct["tasks"][0]["execution"]["confirmed_finish"] == "2026-09-09T10:30:00"
    assert "scenario_execution_anchor_outdated" in codes(after_correct)

    # 正式计划行本身为 execution_seed 时，读取已保存草稿才对原侧独立走 reported_archive 解析 1 次。
    publish_official_plan(
        case.conn,
        3,
        [
            {
                "op_id": case.op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T10:30:00",
                "lock_status": "locked",
                "basis_kind": "execution_seed",
            }
        ],
    )
    case.conn.commit()
    seed_draft = create(case, {"base": {"plan_ref": case.plan_ref(3)}}, key="live-val-seed-draft")
    del projected[:], archived[:]
    read_draft(case.conn, seed_draft["draft_ref"])
    assert [execution["operation_ref"] for execution in archived] == [refs[case.op_id]]


def test_started_internal_report_without_operator_reports_resource_and_release_unknown(trial_case):
    case = trial_case
    case.batch("B2")
    started = case.operation("B2", unit_hours=1 / 3)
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
    case.operation("B2", unit_hours=1 / 3)
    case.conn.commit()
    accepted = case.accept(settings=case.settings("B1", "B2"))
    candidate_ref = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))["candidates"][0]["candidate_ref"]
    draft = create(case, {"base": {"candidate_ref": candidate_ref}})
    assert "operation_identity_changed" not in codes(draft)
    b2_ref = case.ref("batch", "B2")
    task, = [task for task in draft["tasks"] if task["batch_ref"] == b2_ref]
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True,
                               mode="single_instance", target_ref=b2_ref)
        batch_service = WorkbenchBatchService(case.conn)
        change_item = batch_service.preparation(scope).prepare("delete", {}, b2_ref)
        batch_service.apply_prepared(change_item)
    # 建草稿后这道未入正式计划的批次通过公开批次服务删除，它的永久编号已停用：只有它报“已删除或被替换”。
    reread = read_draft(case.conn, draft["draft_ref"])
    assert [item["task_ref"] for item in reread["validation"]["issues"]
            if item["code"] == "operation_identity_changed"] == [task["task_ref"]]
    retired_task, = [item for item in reread["tasks"] if item["task_ref"] == task["task_ref"]]
    retired_gaps = [item["code"] for item in retired_task["execution"]["data_gaps"]]
    assert retired_gaps == ["target_quantity_unknown", "operation_retired"]
    # 停用的行不再占资源，但资源窗口仍覆盖全部当前行（含这一行）的最早开始到最晚结束。
    assert (reread["capacity"]["start"], reread["capacity"]["end"]) == (
        min(item["start"] for item in reread["tasks"]), max(item["end"] for item in reread["tasks"]))
    assert "operation_source_invalid" not in retired_gaps


def test_outside_completed_predecessor_bounds_start_by_its_confirmed_finish(trial_case):
    case = trial_case
    second = case.operation(seq=2, unit_hours=1)
    case.plan(1, [case.op_id], start="2026-09-09T08:00:00", end="2026-09-09T11:00:00")
    case.command("create", case.task(1, case.op_id), case.values(3, actual_start="2026-09-09T08:00:00",
                                                                  actual_end="2026-09-09T10:00:00"))
    # 前一道不在草稿里、现场已确认 10 点完工：9 点开工早于它完工，10 点开工不冲突。
    case.plan(2, [second], start="2026-09-09T09:00:00", end="2026-09-09T12:00:00")
    assert "precedence_violation" in codes(create(case, {"base": {"plan_ref": case.plan_ref(2)}}))
    case.plan(3, [second], start="2026-09-09T10:00:00", end="2026-09-09T13:00:00")
    late = create(case, {"base": {"plan_ref": case.plan_ref(3)}}, key="trial-create-00000002")
    assert not codes(late) & {"precedence_violation", "predecessor_missing"}, late["validation"]


def test_outside_unconfirmed_predecessor_is_missing(trial_case):
    case = trial_case
    second = case.operation(seq=2, unit_hours=1)
    case.plan(1, [second], start="2026-09-09T09:00:00", end="2026-09-09T12:00:00")
    # 前一道不在草稿里、现场也没有它整道完工的记录：定不了后一道的开工时间。
    assert "predecessor_missing" in codes(create(case, {"base": {"plan_ref": case.plan_ref(1)}}))


def test_report_without_end_is_unfinished_and_blocks_release(trial_case):
    case = trial_case
    case.batch("B2")
    outside = case.operation("B2", unit_hours=1 / 3)
    case.plan(1, [outside], start="2026-09-09T08:00:00", end="2026-09-09T09:00:00")
    case.command("create", case.task(1, outside), case.values(3, actual_start="2026-09-09T08:00:00", actual_end=None,
                                                              effective_processing_hours=1))
    case.plan(2, [case.op_id], start="2026-09-09T09:00:00", end="2026-09-09T12:00:00")
    draft = create(case, {"base": {"plan_ref": case.plan_ref(2)}})
    # 数量已满但缺终点不算整道完工：M1/O1 的释放时间未知，不能借整道首尾推测。
    assert "execution_resource_release_unknown" in codes(draft)
    assert "execution_resource_release_unknown" not in codes(change(case, draft)["data"])


def test_completed_multi_resource_seed_occupies_each_report_segment(trial_case):
    case = trial_case
    case.batch("B2")
    outside = case.operation("B2", unit_hours=1 / 3)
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


@pytest.mark.parametrize("periods_json", ["{", '[{"start":"25:00","end":"26:00","day_offset":0}]'])
def test_trial_corrupt_calendar_storage_fails_the_read_instead_of_becoming_an_issue(trial_case, periods_json):
    # 当天工作日历的时段存坏了（读不出来，或内容不合时段规则）是存储损坏（500），不是试调排得对不对，不能混进试调问题列表。
    case = trial_case
    draft = create(case)
    case.conn.execute(
        "INSERT INTO WorkCalendar(date,day_type,periods_json,efficiency,allow_normal,allow_urgent) "
        "VALUES ('2026-09-09','workday',?,1.0,'yes','yes')",
        (periods_json,),
    )
    case.conn.commit()
    with pytest.raises(WorkbenchCommandRejected) as caught:
        read_draft(case.conn, draft["draft_ref"])
    assert (caught.value.code, caught.value.status) == ("storage_failure", 500)


@pytest.mark.parametrize(("unit_hours", "unavailable", "blocked"), [(0, False, ["task_frozen"]), (0.25, True, [])])
def test_hold_window_point_arrangement_without_matching_evidence_is_locked_point_evidence_unproven(
        trial_case, unit_hours, unavailable, blocked):
    # 不重排时段里的零工时原安排：工时确实为零就原样保留；有实际工时却排成零时长，在正式计划里找不到对应依据，
    # 整段不保留，报 locked_point_evidence_unproven（领域拒绝），不能正式采用。
    case = trial_case
    point = case.operation(seq=2, setup_hours=0, unit_hours=unit_hours)
    case.config(freeze_window_enabled="yes", freeze_window_days=2)
    intent = official(case)
    insert_schedule_rows(case.conn, 1, [{"op_id": point, "machine_id": "M1", "operator_id": "O1",
                                         "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-09T11:00:00"}])
    case.conn.commit()
    data = read_draft(case.conn, create(case, intent)["draft_ref"])
    assert [row["message"] for row in data["validation"]["issues"] if row["code"] == "locked_point_evidence_unproven"] == (
        ["正式采用要原样保留来源排产不重排时段里的原安排，但其中零工时原安排在正式计划里找不到对应依据，"
         "不能正式采用。请重新做排产检查，或把不重排时段改短或不设后再试。"] if unavailable else [])
    assert [[reason["code"] for reason in task["edit_context"]["blocked_reasons"]] for task in data["tasks"]] == [blocked] * 2


def _external_trial(case):
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','Heat treatment','external')")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT')")
    insert_row(case.conn, "ExternalGroups", dict(group_id="EG", part_no="P1", start_seq=2, end_seq=2,
               merge_mode="separate", total_days=None, supplier_id="S1"))
    insert_row(case.conn, "PartOperations", dict(part_no="P1", seq=2, op_type_id="EXT", op_type_name="Heat treatment",
               source="external", supplier_id="S1", ext_group_id="EG", ext_days=2, setup_hours=None, unit_hours=None,
               status="active"))
    external = case.operation(seq=2, op_type_id="EXT", op_type_name="Heat treatment", source="external",
                              supplier_id="S1", machine_id=None, operator_id=None, setup_hours=None, unit_hours=None, ext_days=2)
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
    moved = change(case, draft, start="2026-09-12T11:00:00", machine=None, operator=None, task=task)["data"]
    assert (moved["tasks"][task]["start"], moved["tasks"][task]["end"]) == ("2026-09-12T11:00:00", "2026-09-14T11:00:00")


def test_moving_a_point_outside_the_shift_is_point_calendar_conflict(trial_case):
    case = trial_case
    point = case.operation(seq=2, setup_hours=0, unit_hours=0)
    intent = official(case)
    insert_schedule_rows(case.conn, 1, [{"op_id": point, "machine_id": "M1", "operator_id": "O1",
                                         "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-09T11:00:00"}])
    case.conn.commit()
    draft = create(case, intent)
    task = next(index for index, row in enumerate(draft["tasks"]) if row["start"] == row["end"])
    moved = change(case, draft, start="2026-09-10T09:00:00", machine="M1", operator="O1", task=task)["data"]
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
    case.operation("B2", machine_id="M2", operator_id="O2", unit_hours=1.0)
    case.conn.commit()
    worker = WorkbenchRunWorker(case.conn, clock=datetime.now)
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
    case.operation("B2", machine_id="M2", operator_id="O2", unit_hours=1.0)
    case.conn.commit()
    worker = WorkbenchRunWorker(case.conn, clock=datetime.now)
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
    saved = service(case.conn).save(
        draft["draft_ref"],
        {"name": "Saved before void"},
        draft["write_context"]["write_token"],
        "r8-min1-trial-save",
    )["data"]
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
    assert "execution_anchor_unproven" in issue_codes, draft["validation"]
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
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_hours,unit_hours) "
        "VALUES ('OP-B2-T2','B2',1,'T2','Milling','internal',0.0,1.0)"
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
    anchor_issues = [item for item in draft["validation"]["issues"] if item["code"] == "execution_anchor_unproven"]
    assert len(anchor_issues) == 1
    b2_trial_task = next(task for task in draft["tasks"] if task["batch_id"] == "B2")
    assert anchor_issues[0]["batch_id"] == "B2"
    assert anchor_issues[0]["task_ref"] == b2_trial_task["task_ref"]

    by_batch = {row["batch_id"]: row for row in draft["comparison"]["batches"]}
    assert "trial_constraints_blocked" in by_batch["B2"]["after"]["issues"]
    assert by_batch["B2"]["finish"] is None
    assert "trial_constraints_blocked" not in by_batch["B1"]["after"]["issues"]
    assert by_batch["B1"]["finish"] is not None


def test_voiding_second_report_to_partial_reports_outdated_anchor_while_remark_edit_does_not(trial_case):
    """R9 MINOR 3 后端：2 笔报工完工建稿存方案后，仅改备注不误判失效锚；撤第 2 笔剩 partial 时 adopt-preview 交付带 task_ref 的 scenario_execution_anchor_outdated。"""
    from tests.workbench.run_candidate_adoption_support import INTENT as CANDIDATE_INTENT
    from tests.workbench.run_candidate_adoption_support import service as candidate_adopter
    from tests.workbench.trial_adoption_support import service as trial_adopter

    case = trial_case
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2", unit_hours=1.0)
    case.conn.commit()
    worker = WorkbenchRunWorker(case.conn, clock=datetime.now)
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
    saved = service(case.conn).save(
        draft["draft_ref"],
        {"name": "Two reports completed"},
        draft["write_context"]["write_token"],
        "r9-min3-trial-save",
    )["data"]
    b1_scenario_task = next(row for row in saved["tasks"] if row["batch_id"] == "B1")

    # 1. 仅更正备注（起止时间与资源未变）：不误报 scenario_execution_anchor_outdated，只报 snapshot_stale。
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
    assert checked_remark["validation"]["can_adopt"] is False
    remark_codes = [item["code"] for item in checked_remark["validation"]["issues"]]
    assert remark_codes == ["snapshot_stale"], checked_remark["validation"]["issues"]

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
    op2 = case.operation("B2", machine_id="M2", operator_id="O1", unit_hours=1.0)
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
        case.values(
            3,
            actual_start="2026-09-09T11:00:00",
            actual_end="2026-09-10T11:30:00",
            effective_processing_hours=1,
            actual_machine_ref=None,
            actual_operator_ref=None,
        ),
    )["data"]["rows"][0]

    # 1. 分裂前保存一份覆盖全版（含 B1 与 B2）的试调方案，以及一份仅含 B2 候选的试调方案（B1 在试调行外、但仍在正式计划中）。
    draft_full = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="r9-maj1-trial-full-create")
    saved_full = service(case.conn).save(
        draft_full["draft_ref"],
        {"name": "Full before external split"},
        draft_full["write_context"]["write_token"],
        "r9-maj1-trial-full-save",
    )["data"]
    run_b2 = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(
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

    # 3. 两种已保存方案在 adopt-preview 均保留 snapshot_stale，并一并附带 B1 的 external_cycle_actuals_differ 诊断。
    for saved in (saved_full, saved_b2):
        checked = adoption_service(case.conn).preview(saved["scenario_ref"])
        assert checked["validation"]["can_adopt"] is False
        issues = checked["validation"]["issues"]
        assert issues[0]["code"] == "snapshot_stale", issues
        split_issues = [item for item in issues if item["code"] == "external_cycle_actuals_differ"]
        assert len(split_issues) == 1, issues
        assert split_issues[0]["batch_id"] == "B1"

    # 4. 分裂后新建试调：B1 不结案、不生成 completed_actuals 锚，产出带 batch_id 与首成员 task_ref 的 external_cycle_actuals_differ，且不连坐 B2 交付。
    draft_after = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="r9-maj1-trial-after-split")
    assert draft_after["validation"]["constraints_status"] == "blocked"
    split_issues = [item for item in draft_after["validation"]["issues"] if item["code"] == "external_cycle_actuals_differ"]
    assert len(split_issues) == 1, draft_after["validation"]
    first_ext_task = next(task for task in draft_after["tasks"] if task["batch_id"] == "B1" and task["sequence"] == 2)
    assert split_issues[0]["batch_id"] == "B1"
    assert split_issues[0]["task_ref"] == first_ext_task["task_ref"]
    assert "execution_anchor" not in first_ext_task
    by_batch = {row["batch_id"]: row for row in draft_after["comparison"]["batches"]}
    assert "trial_constraints_blocked" in by_batch["B1"]["after"]["issues"]
    assert "trial_constraints_blocked" not in by_batch["B2"]["after"]["issues"]
    assert by_batch["B2"]["finish"] is not None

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


def test_split_merged_cycle_added_after_an_unreported_candidate_surfaces_in_its_trial(trial_case):
    """旧候选只排了 B1 还没报工的第 1 道；之后 B1 的工艺补进合并外协组，经公开批次工序同步按模板重建 B1（旧工序随之
    退役），新工序排进正式计划并报工，两道回厂时间不一致。来源工序都没报工也照样按 B1 的全部现有工序判分裂：基于这份
    候选的建稿预检、建稿、打开草稿和交付对比都报出 external_cycle_actuals_differ，旧工序另报 operation_identity_changed。
    保存后同版采用预检按原工序已被替换返回 scenario_work_changed，报工再变也一样；正式计划换版则点查版本直接返回
    snapshot_stale。"""
    case = trial_case
    base = candidate(case)
    members = _merged_external_members(case)
    case.plan(1, [case.op_id, *members], end="2026-09-09T11:00:00")
    update_schedule_rows(
        case.conn, 1, where="op_id IN (?, ?)", params=tuple(members),
        machine_id=None, operator_id=None, start_time="2026-09-09T11:00:00", end_time="2026-09-10T11:00:00",
    )
    case.conn.commit()
    reports = [
        case.command("create", case.task(1, member), case.values(
            3, actual_start="2026-09-09T11:00:00", actual_end="2026-09-10T11:30:00", effective_processing_hours=1,
            actual_machine_ref=None, actual_operator_ref=None))["data"]["rows"][0]
        for member in members
    ]
    corrected = case.command("correct", reports[1]["report_ref"], {
        "original_revision_ref": reports[1]["revision_ref"], "actual_end": "2026-09-10T12:00:00",
        "reason": "现场先更正第二道回厂时间", "declared_operator": "班组长"})
    assert corrected["result"] == "committed", corrected

    def split_issues(issues):
        found = [item for item in issues if item["code"] == "external_cycle_actuals_differ"]
        # 分裂的两道都不在试调行里：带批次，不带任务编号。
        assert [(item["batch_id"], "task_ref" in item) for item in found] == [("B1", False)], issues
        return found

    def adoption_codes(scenario_ref):
        checked = adoption_service(case.conn).preview(scenario_ref)
        assert checked["validation"]["can_adopt"] is False
        return [item["code"] for item in checked["validation"]["issues"]]

    preview = service(case.conn).preview_create(base)
    split_issues(preview["validation"]["issues"])
    assert [item["code"] for item in preview["validation"]["issues"]].count("operation_identity_changed") == 1
    created = service(case.conn).create(base, preview["write_context"]["write_token"], "late-merged-split-trial-create")
    assert created["ok"] is True, created
    draft = created["data"]
    old_task, = draft["tasks"]
    assert old_task["sequence"] == 1
    for data in (draft, read_draft(case.conn, draft["draft_ref"])):
        issues = data["validation"]["issues"]
        assert data["validation"]["constraints_status"] == "blocked"
        split_issues(issues)
        assert [item["task_ref"] for item in issues if item["code"] == "operation_identity_changed"] == [old_task["task_ref"]]
        assert "trial_constraints_blocked" in data["comparison"]["batches"][0]["after"]["issues"]

    saved = service(case.conn).save(draft["draft_ref"], {"name": "Late merged split"},
                                    draft["write_context"]["write_token"], "late-merged-split-trial-save")["data"]
    assert adoption_codes(saved["scenario_ref"]) == ["scenario_work_changed"]
    remarked = case.command("correct", reports[1]["report_ref"], {
        "original_revision_ref": corrected["data"]["rows"][0]["revision_ref"], "remark": "补记备注",
        "reason": "只补备注", "declared_operator": "班组长"})
    assert remarked["result"] == "committed", remarked
    assert adoption_codes(saved["scenario_ref"]) == ["scenario_work_changed"]
    case.plan(2, [case.op_id])
    assert adoption_codes(saved["scenario_ref"]) == ["snapshot_stale"]


def test_trial_staleness_isolates_healthy_delivery_while_invalidating_changed_or_voided_confirmed_batch(trial_case):
    """R10 MAJOR 3：跳过陈旧码时不连坐健康批次交付，且按批核实 after 侧确认实绩：
    仅改备注保留确认交付，兄弟批部分报工不污染健康批，自身改完工时刻或撤销报工立即失效为 unknown。"""
    from tests.workbench.run_candidate_adoption_support import INTENT as CANDIDATE_INTENT
    from tests.workbench.run_candidate_adoption_support import service as candidate_adopter

    case = trial_case
    case.batch("B2")
    b2_op = case.operation("B2", machine_id="M2", operator_id="O2", unit_hours=1.0)
    case.conn.commit()
    worker = WorkbenchRunWorker(case.conn, clock=datetime.now)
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
        return reread, {row["batch_id"]: row for row in reread["comparison"]["batches"]}

    # 2. 仅修改 B1 报工备注（触发 trial_facts_changed，但 B1 完工时刻未变）：两类草稿中 B1 均保留确认交付 10:00。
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
        assert "trial_facts_changed" in codes(reread)
        assert by_batch["B1"]["finish"] == "2026-09-09T10:00:00"
        assert "trial_constraints_blocked" not in by_batch["B1"]["after"]["issues"]
        assert by_batch["B2"]["finish"] is not None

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
        assert "trial_facts_changed" in codes(reread)
        assert by_batch["B1"]["finish"] == "2026-09-09T10:00:00"
        assert "trial_constraints_blocked" not in by_batch["B1"]["after"]["issues"]
        assert by_batch["B2"]["finish"] is None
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
        assert by_batch["B1"]["finish"] is None
        assert by_batch["B1"]["completion_state"] == "unknown"
        assert "trial_constraints_blocked" in by_batch["B1"]["after"]["issues"]
        assert by_batch["B2"]["finish"] is not None
        assert "trial_constraints_blocked" not in by_batch["B2"]["after"]["issues"]

    # 5. 撤销 B1 报工：B1 交付同样失效为 unknown，B2 保持健康。
    void_res = case.command(
        "report_void",
        b1_rep["report_ref"],
        {"original_revision_ref": b1_rev, "reason": "撤销误报", "declared_operator": "班组长"},
    )
    assert void_res["result"] == "committed", void_res
    for draft in (draft_plan, draft_cand):
        _reread, by_batch = batch_map(draft["draft_ref"])
        assert by_batch["B1"]["finish"] is None
        assert by_batch["B1"]["completion_state"] == "unknown"
        assert "trial_constraints_blocked" in by_batch["B1"]["after"]["issues"]
        assert by_batch["B2"]["finish"] is not None
        assert "trial_constraints_blocked" not in by_batch["B2"]["after"]["issues"]


def test_voided_completed_anchor_reverts_to_envelope_occupancy_and_detects_overlap(trial_case):
    """R10 constraints.py：建稿时带 completed_actuals 锚的工序在报工撤销退回包络占位后，不再被标为实绩行漏检排程冲突。"""
    case = trial_case
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2')")
    case.batch("B2", quantity=2)
    op2 = case.operation("B2", machine_id="M2", operator_id="O1", setup_hours=0, unit_hours=1.0)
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
    """候选草稿含未入正式计划、未报工的 B1 与可调的 B2；建稿并保存方案后，B1 的工艺新增一道工序，经公开批次工序同步
    （batch.sync_confirm）按模板重建 B1：活库结案闭包里出现草稿准入范围外的新工序。草稿读取与 B2 调整照常核对，
    不因结案判定缺新工序的执行投影报 500；B1 的原工序已替换，只报 operation_identity_changed；采用预检不误报
    snapshot_stale，按原工序已变（scenario_work_changed）如实阻断。"""
    case = trial_case
    case.batch("B2", quantity=1)
    case.operation("B2", machine_id="M2", operator_id="O2", unit_hours=1)
    case.conn.commit()
    accepted = case.accept(key="synced-op-trial-run", settings=case.settings("B1", "B2"))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "complete", run
    intent = {"base": {"candidate_ref": run["candidates"][0]["candidate_ref"]}}
    draft = create(case, intent, key="synced-op-trial-create")
    saved = service(case.conn).save(draft["draft_ref"], {"name": "Saved before operation sync"},
                                    draft["write_context"]["write_token"], "synced-op-trial-save-01")["data"]
    editing = create(case, intent, key="synced-op-trial-create-2")

    # 现场在工艺里新增第 2 道，再把 B1 按模板同步：原工序连同永久编号退役，B1 换成两道新工序，不排程、不报工。
    stamp = "2026-09-09T00:00:00.000000Z"
    _confirm_p1_template(case.conn, stamp)
    for seq in (1, 2):
        case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_hours,unit_hours,"
                          "source_confirmed_at,hours_confirmed_at) VALUES ('P1',?,'T1','Turning','internal',0,1,?,?)",
                          (seq, stamp, stamp))
    case.conn.commit()
    assert len(_sync_operations(case, "B1", "synced-op-trial-sync-01")) == 2

    refreshed = read_draft(case.conn, editing["draft_ref"])
    assert "trial_facts_changed" in codes(refreshed), refreshed["validation"]
    b1_task, = [task for task in refreshed["tasks"] if task["batch_id"] == "B1"]
    assert [item.get("task_ref") for item in refreshed["validation"]["issues"]
            if item["code"] == "operation_identity_changed"] == [b1_task["task_ref"]]
    movable = next(index for index, task in enumerate(refreshed["tasks"]) if task["batch_id"] == "B2")
    changed = change(case, refreshed, task=movable, machine="M2", operator="O2", start="2026-09-09T13:00:00",
                     key="synced-op-trial-change-1")
    assert changed["result"] == "committed", changed
    assert changed["data"]["tasks"][movable]["start"] == "2026-09-09T13:00:00"

    checked = adoption_service(case.conn).preview(saved["scenario_ref"])
    adoption_codes = [item["code"] for item in checked["validation"]["issues"]]
    assert checked["validation"]["can_adopt"] is False
    assert "snapshot_stale" not in adoption_codes, adoption_codes
    assert "scenario_work_changed" in adoption_codes, adoption_codes


def _adopted_candidate(case, key, *batch_ids, start_date):
    """按所选批次排产并经公开候选采用成为新一版正式计划，返回版本号。"""
    accepted = case.accept(key="synced-closeout-run-" + key, settings=case.settings(*batch_ids, start_date=start_date))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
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
    不伪造结案实绩锚，只报 operation_identity_changed 并阻断 B1 的交付；兄弟批次 B2 不受连坐，已报工时照常按实绩固定。"""
    case = trial_case
    stamp = "2026-09-09T00:00:00.000000Z"
    _confirm_p1_template(case.conn, stamp)
    case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_hours,unit_hours,"
                      "source_confirmed_at,hours_confirmed_at) VALUES ('P1',1,'T1','Turning','internal',0,1,?,?)",
                      (stamp, stamp))
    case.batch("B2")
    b2 = case.operation("B2", machine_id="M2", operator_id="O2")
    case.conn.commit()
    accepted = case.accept(key="synced-closeout-run-old", settings=case.settings("B1", "B2", start_date="2026-09-09"))
    old = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert old["state"] == "complete", old
    intent = {"base": {"candidate_ref": old["candidates"][0]["candidate_ref"]}}

    b1_new, = _sync_operations(case, "B1", "synced-closeout-sync-01")
    v1 = _adopted_candidate(case, "v1", "B1", "B2", start_date="2026-09-09")
    _report_as_planned(case, v1, b1_new)
    v2 = _adopted_candidate(case, "v2", "B2", start_date="2026-09-10")
    assert {row[0] for row in case.conn.execute("SELECT op_id FROM Schedule WHERE version=?", (v2,))} == {b2}
    if b2_reported:
        _report_as_planned(case, v2, b2)

    preview = service(case.conn).preview_create(intent)
    draft = service(case.conn).create(intent, preview["write_context"]["write_token"], "synced-closeout-trial-create")
    assert draft["ok"] is True, draft
    draft = draft["data"]
    reread = read_draft(case.conn, draft["draft_ref"])
    previewed = preview["validation"]["issues"]
    assert [item["code"] for item in previewed].count("operation_identity_changed") == 1, previewed
    assert "execution_anchor_unproven" not in {item["code"] for item in previewed}, previewed
    for data in (draft, reread):
        b1_task, = [task for task in data["tasks"] if task["batch_id"] == "B1"]
        b2_task, = [task for task in data["tasks"] if task["batch_id"] == "B2"]
        assert "execution_anchor" not in b1_task
        assert (b2_task.get("execution_anchor") or {}).get("basis") == ("completed_actuals" if b2_reported else None)
        issues = data["validation"]["issues"]
        assert [item["task_ref"] for item in issues if item["code"] == "operation_identity_changed"] == [b1_task["task_ref"]], issues
        assert "execution_anchor_unproven" not in {item["code"] for item in issues}, issues
        by_batch = {row["batch_id"]: row for row in data["comparison"]["batches"]}
        assert "trial_constraints_blocked" in by_batch["B1"]["after"]["issues"]
        assert "trial_constraints_blocked" not in by_batch["B2"]["after"]["issues"]
        assert by_batch["B2"]["finish"] is not None


def test_invalid_base_date_adoption_conflict_keeps_its_field_and_never_an_operation_id(trial_case):
    """原批次交期无效（历史资料里存下的不合法日期）时，采用预检与 409 冲突里的 trial_base_date_invalid 带着
    task_ref 与 field，结构上不带内部工序编号。"""
    case = trial_case
    case.conn.execute("UPDATE Batches SET due_date='2026-02-30' WHERE batch_id='B1'")
    case.conn.commit()
    draft = create(case, key="invalid-due-trial-create")
    saved = service(case.conn).save(draft["draft_ref"], {"name": "Invalid due date"},
                                    draft["write_context"]["write_token"], "invalid-due-trial-save-1")["data"]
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
def test_replaced_deferred_member_blocks_its_batch_and_adoption_on_every_source(trial_case, source):
    """来源（旧候选，或它采用成的正式计划）里 B1 已排、B2 整批待料未排。之后现场清料，经公开批次工序同步替换 B2 的工序，
    新工序排产完工并随新版整批结案退出。从来源建稿与重读：B2 仍按原待料成员留在试调里，报 operation_identity_changed
    阻断 B2 的交付，未安排清单如实写已删除或被替换；保存后采用预检与确认都按 scenario_work_changed 拦下。"""
    case = trial_case
    stamp = "2026-09-09T00:00:00.000000Z"
    _confirm_p1_template(case.conn, stamp)
    case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_hours,unit_hours,"
                      "source_confirmed_at,hours_confirmed_at) VALUES ('P1',1,'T1','Turning','internal',0,1,?,?)",
                      (stamp, stamp))
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.batch("B2")
    waiting = case.operation("B2", machine_id="M2", operator_id="O2")
    case.conn.commit()
    waiting_ref, b2_ref = _operation_ref(case, waiting), case.ref("batch", "B2")
    _apply_materials(case, "B2", {"removed_keys": [], "rows": [{
        "row_key": None, "material_ref": case.ref("material", "STEEL"), "required_quantity": 3,
        "available_quantity": 0, "operation_ref": waiting_ref, "arrivals": []}]})
    accepted = case.accept(key="replaced-deferred-run-old",
                           settings=case.settings("B1", "B2", start_date="2026-09-09", material_strategy="stage"))
    # 整批待料让这次排产只产出部分结果：B2 留作待料，不排。
    old = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert old["state"] == "partial", old
    candidate_ref = old["candidates"][0]["candidate_ref"]
    if source == "candidate":
        intent = {"base": {"candidate_ref": candidate_ref}}
    else:
        checked = candidate_adoption(case.conn).preview(candidate_ref)
        assert checked["validation"]["can_adopt"], checked["validation"]
        adopted = candidate_adoption(case.conn).adopt(candidate_ref, checked["write_context"]["write_token"],
                                                      "replaced-deferred-adopt-old", INTENT)["data"]["official_plan"]
        deferred = case.conn.execute("SELECT deferred_operation_ids_json FROM ScheduleHistory WHERE version=?",
                                     (adopted["version"],)).fetchone()[0]
        assert json.loads(deferred) == [waiting]
        intent = {"base": {"plan_ref": adopted["plan_ref"]}}
        pre_sync_preview = service(case.conn).preview_create(intent)
        pre_sync_draft = service(case.conn).create(
            intent, pre_sync_preview["write_context"]["write_token"], "replaced-deferred-pre-sync-create"
        )["data"]
        pre_sync_changed = change(
            case, pre_sync_draft, start="2026-09-09T13:00:00", machine="M2", operator="O2",
            key="replaced-deferred-pre-sync-change",
        )["data"]
        pre_sync_saved = service(case.conn).save(
            pre_sync_changed["draft_ref"], {"name": "Pre-sync adoptable"},
            pre_sync_changed["write_context"]["write_token"], "replaced-deferred-pre-sync-save",
        )["data"]
        pre_sync_checked = adoption_service(case.conn).preview(pre_sync_saved["scenario_ref"])
        assert pre_sync_checked["validation"]["can_adopt"] is True, pre_sync_checked["validation"]
        pre_sync_token = pre_sync_checked["write_context"]["write_token"]
        assert pre_sync_token

    # 现场到料齐套、把用料改为开工前用料（解除对待料工序的绑定），再按模板同步 B2：待料工序连同永久编号退役，
    # 新工序排进下一版并报完工，再随次日起排的新版整批结案退出。
    _apply_materials(case, "B2", {"removed_keys": [], "rows": [{
        "row_key": material_row_key(b2_ref, 1), "material_ref": case.ref("material", "STEEL"), "required_quantity": 3,
        "available_quantity": 3, "operation_ref": None, "arrivals": []}]})
    replacement, = _sync_operations(case, "B2", "replaced-deferred-sync-01")
    if source == "official":
        with pytest.raises(WorkbenchCommandRejected) as live_blocked:
            adoption_service(case.conn).adopt(
                pre_sync_saved["scenario_ref"], pre_sync_token, "replaced-deferred-live-adopt-01", INTENT
            )
        assert (live_blocked.value.code, live_blocked.value.status) == ("scenario_work_changed", 409)
    v1 = _adopted_candidate(case, "replaced-deferred-v1", "B1", "B2", start_date="2026-09-09")
    _report_as_planned(case, v1, replacement)
    _adopted_candidate(case, "replaced-deferred-v2", "B1", start_date="2026-09-10")

    preview = service(case.conn).preview_create(intent)
    draft = service(case.conn).create(intent, preview["write_context"]["write_token"], "replaced-deferred-create")
    assert draft["ok"] is True, draft
    draft = draft["data"]
    saved = service(case.conn).save(draft["draft_ref"], {"name": "Replaced deferred member"},
                                    draft["write_context"]["write_token"], "replaced-deferred-save-01")["data"]
    for data in (preview, draft, read_scenario(case.conn, saved["scenario_ref"])):
        identity = [item for item in data["validation"]["issues"] if item["code"] == "operation_identity_changed"]
        assert identity == [dict(identity[0], batch_id="B2")] and "task_ref" not in identity[0], data["validation"]
        assert data["validation"]["constraints_status"] == "blocked"
    for data in (draft, read_scenario(case.conn, saved["scenario_ref"])):
        assert {task["batch_id"] for task in data["tasks"]} == {"B1"}
        unplanned, = data["unplanned_operations"]
        assert unplanned["operation_ref"] == waiting_ref and unplanned["reason"]["code"] == "operation_identity_changed"
        by_batch = {row["batch_id"]: row for row in data["comparison"]["batches"]}
        assert "trial_constraints_blocked" in by_batch["B2"]["after"]["issues"]
        assert by_batch["B2"]["finish"] is None and by_batch["B2"]["after"]["completion_state"] != "complete"

    adopter = adoption_service(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is False
    assert [item["code"] for item in checked["validation"]["issues"]] == ["scenario_work_changed"]
    assert [item["code"] for item in checked["write_context"]["blocked_reasons"]] == ["scenario_work_changed"]
    assert checked["write_context"]["write_token"] is None
    version = case.conn.execute("SELECT MAX(version) FROM ScheduleHistory").fetchone()[0]
    with pytest.raises(WorkbenchCommandRejected) as blocked:
        adopter.adopt(saved["scenario_ref"], "0" * 32, "replaced-deferred-adopt-01", INTENT)
    assert (blocked.value.code, blocked.value.status) == ("stale_write", 409)
    assert case.conn.execute("SELECT MAX(version) FROM ScheduleHistory").fetchone()[0] == version


def test_retired_row_leaves_live_constraints_so_its_healthy_sibling_keeps_resources_and_actual_delivery(trial_case):
    """旧候选里 B1 占 M1/O1 09-10 08:00–11:00、B2 在 M2/O2。之后经公开工序同步替换 B1，新工序在 9 月 9 日完工并随 9 月 10 日
    起排的新版整批结案退出；兄弟批次 B2 留在新版，在 M1/O1 报了 08:00–08:45 的有效完工。从旧候选建稿与重读：B1 只报
    operation_identity_changed，它作废的旧安排不再占 M1/O1，B2 没有虚假的设备、人员重叠，照常按确认完工时间交付；
    资源页与核对同一范围，草稿、重读、保存与保存后回读的 M1/O1 都没有重叠。"""
    case = trial_case
    stamp = "2026-09-09T00:00:00.000000Z"
    _confirm_p1_template(case.conn, stamp)
    case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_hours,unit_hours,"
                      "source_confirmed_at,hours_confirmed_at) VALUES ('P1',1,'T1','Turning','internal',0,1,?,?)",
                      (stamp, stamp))
    case.batch("B2")
    b2 = case.operation("B2", machine_id="M2", operator_id="O2")
    case.conn.commit()
    accepted = case.accept(key="retired-row-run-old", settings=case.settings("B1", "B2", start_date="2026-09-10"))
    old = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert old["state"] == "complete", old
    intent = {"base": {"candidate_ref": old["candidates"][0]["candidate_ref"]}}

    b1_new, = _sync_operations(case, "B1", "retired-row-sync-01")
    v1 = _adopted_candidate(case, "retired-row-v1", "B1", "B2", start_date="2026-09-09")
    _report_as_planned(case, v1, b1_new)
    v2 = _adopted_candidate(case, "retired-row-v2", "B2", start_date="2026-09-10")
    reported = case.command("create", case.task(v2, b2), case.values(
        3, actual_start="2026-09-10T08:00:00", actual_end="2026-09-10T08:45:00", effective_processing_hours=0.75,
        actual_machine_ref=case.ref("machine", "M1"), actual_operator_ref=case.ref("operator", "O1")))
    assert reported["result"] == "committed", reported

    preview = service(case.conn).preview_create(intent)
    draft = service(case.conn).create(intent, preview["write_context"]["write_token"], "retired-row-trial-create")
    assert draft["ok"] is True, draft
    draft = draft["data"]
    for data in (preview, draft, read_draft(case.conn, draft["draft_ref"])):
        issues = data["validation"]["issues"]
        assert not {"machine_overlap", "operator_overlap", "execution_resource_overlap"} & {item["code"] for item in issues}, issues
        if "tasks" not in data:
            continue
        b1_task, = [task for task in data["tasks"] if task["batch_id"] == "B1"]
        b2_task, = [task for task in data["tasks"] if task["batch_id"] == "B2"]
        assert (b1_task["machine_ref"], b1_task["start"]) == (case.ref("machine", "M1"), "2026-09-10T08:00:00")
        assert [item.get("task_ref") for item in issues if item["code"] == "operation_identity_changed"] == [b1_task["task_ref"]]
        assert not [item for item in issues if b2_task["task_ref"] in (item.get("task_ref"), item.get("related_task_ref"))], issues
        assert b2_task["execution_anchor"]["basis"] == "completed_actuals"
        by_batch = {row["batch_id"]: row for row in data["comparison"]["batches"]}
        assert "trial_constraints_blocked" in by_batch["B1"]["after"]["issues"]
        assert "trial_constraints_blocked" not in by_batch["B2"]["after"]["issues"]
        assert by_batch["B2"]["finish"] == "2026-09-10T08:45:00"
    saved = service(case.conn).save(draft["draft_ref"], {"name": "Retired row resources"},
                                    draft["write_context"]["write_token"], "retired-row-trial-save")["data"]
    for data in (draft, read_draft(case.conn, draft["draft_ref"]), saved):
        assert data["comparison"]["changeovers"] == 0 and data["comparison"]["changeover_reason"] is None, data["comparison"]
    for data in (draft, read_draft(case.conn, draft["draft_ref"]), saved, read_scenario(case.conn, saved["scenario_ref"])):
        resources = {(row["resource_type"], row["resource_ref"]): row for row in data["capacity"]["resources"]}
        for key in (("machine", case.ref("machine", "M1")), ("operator", case.ref("operator", "O1"))):
            assert resources[key]["overlap_hours"] == 0.0, resources[key]
            assert resources[key]["window_metrics"]["conflict"] is False, resources[key]


def test_candidate_draft_and_its_reread_bind_the_same_live_batch_closure_after_batch_recreated(trial_case, monkeypatch):
    """旧候选含 B1、B2；之后 B2 经公开批次服务删除，再以同一批次号重建（新永久编号）。候选建稿与草稿重读读同一份活库批次
    闭包，都含重建后的 B2；旧 B2 的工序仍按永久编号报 operation_identity_changed。"""
    from core.services.workbench.facts.production_capture import ProductionFactsCapture

    case = trial_case
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2")
    case.conn.commit()
    accepted = case.accept(key="recreated-batch-run-old", settings=case.settings("B1", "B2"))
    old = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert old["state"] == "complete", old
    intent = {"base": {"candidate_ref": old["candidates"][0]["candidate_ref"]}}
    old_b2_ref = case.ref("batch", "B2")
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True,
                               mode="single_instance", target_ref=old_b2_ref)
        batch_service = WorkbenchBatchService(case.conn)
        batch_service.apply_prepared(batch_service.preparation(scope).prepare("delete", {}, old_b2_ref))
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
    for data in (draft, reread):
        b2_task, = [task for task in data["tasks"] if task["batch_id"] == "B2"]
        assert [item.get("task_ref") for item in data["validation"]["issues"]
                if item["code"] == "operation_identity_changed"] == [b2_task["task_ref"]]


def test_build_trial_intervals_reuses_original_point_witness_in_place(trial_case, monkeypatch):
    """W4-R7：真实零时长正式计划建稿产生的原位零工时见证在原位读取与移回原位时直接复用，移到新时刻才重新生成见证。"""
    from core.services.workbench.trial import constraints

    case = trial_case
    point = case.operation(seq=2, setup_hours=0, unit_hours=0)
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

    calls = []
    orig = constraints._point_witness

    def tracked(span, arrangement, *, original):
        result = orig(span, arrangement, original=original)
        if original["operation"]["id"] == point:
            calls.append(result)
        return result

    monkeypatch.setattr(constraints, "_point_witness", tracked)

    # 1. 原位重新读取：只在计算 original_interval 时构造 1 次见证，build_trial_intervals 原位复用，不重复构造。
    reread = read_draft(case.conn, draft["draft_ref"])
    assert len(calls) == 1
    assert calls[0] is not None and calls[0].at == datetime(2026, 9, 9, 11, 0)
    assert reread["tasks"][task_idx]["event_kind"] == "point"
    assert reread["tasks"][task_idx]["start"] == reread["tasks"][task_idx]["end"] == "2026-09-09T11:00:00"

    # 2. 移动零工时到新时刻：original_interval 1 次 + 移动后新位置 1 次，共 2 次，且交出新见证时刻。
    calls.clear()
    moved = change(case, reread, start="2026-09-10T09:00:00", machine="M1", operator="O1", task=task_idx)["data"]
    assert len(calls) == 2
    assert calls[0] is not None and calls[0].at == datetime(2026, 9, 9, 11, 0)
    assert calls[1] is not None and calls[1].at == datetime(2026, 9, 10, 9, 0)
    assert moved["tasks"][task_idx]["event_kind"] == "point"
    assert moved["tasks"][task_idx]["start"] == moved["tasks"][task_idx]["end"] == "2026-09-10T09:00:00"
    assert moved["tasks"][task_idx]["original"]["event_kind"] == "point"
    assert moved["tasks"][task_idx]["original"]["start"] == "2026-09-09T11:00:00"

    # 3. 移回原位：adjusted 计算 1 次 original_interval 后，evaluate_adjusted 直接原位复用，只调 1 次 _point_witness。
    calls.clear()
    restored = change(
        case,
        moved,
        start="2026-09-09T11:00:00",
        machine="M1",
        operator="O1",
        task=task_idx,
        key="trial-change-point-restore-01",
    )["data"]
    assert len(calls) == 1
    assert calls[0] is not None and calls[0].at == datetime(2026, 9, 9, 11, 0)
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
    draft_data = created_resp.get_json()["data"]
    draft_ref = draft_data["draft_ref"]

    reread_resp = client.get("/api/workbench/v1/trial/drafts/" + draft_ref)
    assert reread_resp.status_code == 200, reread_resp.get_json()
    for payload in (draft_data, reread_resp.get_json()["data"]):
        m1_cap = next(r for r in payload["capacity"]["resources"] if r["resource_ref"] == m1_ref)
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
            },
        },
    )
    assert moved_resp.status_code == 200, moved_resp.get_json()
    assert moved_resp.get_json()["result"] == "committed"
    assert validator_attr_sets and all("_holds" not in attrs for attrs in validator_attr_sets)
    assert len(settings_spans) == 1
    assert settings_spans[0][0] == datetime(2026, 9, 11, 8, 0)
    assert checked_task_refs == [target_task_ref]
