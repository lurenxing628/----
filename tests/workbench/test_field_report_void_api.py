"""Real HTTP preview/confirm binds reason, revision and all execution facts."""

import pytest

from core.models.workbench_command import WorkbenchCommandRejected
from tests.workbench.execution_ledger_support import all_rows
from tests.workbench.field_workspace_support import BASE, _ledger_fixture, success  # noqa: F401
from tests.workbench.field_workspace_support import field_api as _field_api  # noqa: F401


def preview(api, record, reason="误报本次加工"):
    payload = {"original_revision_ref": record["revision_ref"], "reason": reason, "declared_operator": "班组长"}
    data = success(api.client.post(BASE + '/reports/' + record['report_ref'] + '/void-preview', json={"input": payload}))['data']
    return payload, data


def test_field_preview_confirm_refresh_and_original_receipt_replay(field_api):
    api = field_api
    api.create()
    record = api.task()['execution']['reports'][0]
    before = all_rows(api.case.conn)
    payload, data = preview(api, record)
    assert data['can_confirm'] and data['before']['known_completed_quantity'] == 2
    assert data['after']['known_completed_quantity'] == 0
    assert all_rows(api.case.conn) == before
    body = api.body(data['write_context'], payload)
    path = BASE + '/reports/' + record['report_ref'] + '/void'
    saved = success(api.client.post(path, json=body))
    replay = success(api.client.post(path, json={**body, 'write_token': 'expired'}))
    assert replay['replayed'] and replay['receipt_ref'] == saved['receipt_ref']
    task = api.task()
    assert task['execution']['reports'] == [] and task['execution']['execution_state'] == 'unreported'
    audit = task['execution']['voided_reports'][0]
    assert audit['report']['report_no'] == record['report_no'] and audit['report']['completed_quantity'] == 2
    assert audit['report']['actual_start'] == record['actual_start'] and audit['report']['actual_machine_label'] == 'Lathe'
    assert audit['void_fact']['reason'] == payload['reason']
    case = api.case
    api.create(case.values(10, effective_processing_hours=1.5), task)
    completed_report = api.task()['execution']['reports'][0]
    next_op = case.op('OP2', seq=2)
    case.plan(2, [case.op_id, next_op], start='2026-09-09T11:00:00', end='2026-09-09T12:00:00')
    reports = []
    for quantity, start, end in ((5, '11', '12'), (0, '12', '13'), (5, '13', '14')):
        next_task = api.read()['data']['tasks'][1]
        row = api.create(case.values(quantity, actual_start='2026-09-09T' + start + ':00:00',
            actual_end='2026-09-09T' + end + ':00:00', effective_processing_hours=.5), next_task)
        reports.append(row['data']['rows'][0]['report_ref'])
    before = all_rows(case.conn)
    payload, data = preview(api, completed_report, '后道已有执行与正式安排时不能撤回前道完工')
    summary = api.read()['data']['summary']
    assert summary['effective_processing_hours'] == 3.0 and summary['known_effective_processing_hours'] == 3.0
    assert summary['unknown_hour_reports'] == 0
    assert not data['can_confirm']
    assert 'downstream_requires_completion' in {item['code'] for item in data['downstream_impacts']}
    assert all_rows(case.conn) == before
    # Withdrawing the next operation's adopted quantity/actuals still conflicts.
    actual = next(row for row in api.read()['data']['tasks'][1]['execution']['reports'] if row['report_ref'] == reports[1])
    case.plan(3, [case.op_id, next_op], start='2026-09-09T11:00:00', end='2026-09-09T12:00:00')
    before = all_rows(case.conn)
    first = next(row for row in api.detail(api.read()['data']['tasks'][1])['execution']['reports'] if row['report_ref'] == reports[0])
    response = api.client.post(BASE + '/reports/' + first['report_ref'] + '/correct', json=api.body(first['write_context'], {
        'original_revision_ref': first['revision_ref'], 'reason': '核对第一段结束', 'actual_end': '2026-09-09T13:00:00'}))
    assert response.status_code == 409 and response.get_json()['error']['code'] == 'constraint_conflict'
    assert all_rows(case.conn) == before
    payload, data = preview(api, actual)
    # The zero-quantity row still owns the adopted machine/operator interval 12–13.
    assert not data['can_confirm'] and {item['code'] for item in data['downstream_impacts']} == {
        'adopted_actual_period_changed', 'adopted_actual_resource_changed'}
    assert data['before']['known_completed_quantity'] == data['after']['known_completed_quantity'] == 10
    with pytest.raises(WorkbenchCommandRejected) as error:
        case.command('report_void', actual['report_ref'], payload)
    assert error.value.code == 'constraint_conflict' and all_rows(case.conn) == before
    actual = next(row for row in api.read()['data']['tasks'][1]['execution']['reports'] if row['report_ref'] == reports[0])
    payload, data = preview(api, actual)
    assert not data['can_confirm'] and 'adopted_execution_basis_changed' in {item['code'] for item in data['downstream_impacts']}
    with pytest.raises(WorkbenchCommandRejected) as error:
        case.command('report_void', actual['report_ref'], payload)
    assert error.value.code == 'constraint_conflict' and all_rows(case.conn) == before


def test_voided_report_keeps_the_names_of_unplanned_machine_and_operator(field_api):
    api = field_api
    case = api.case
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','二号车床')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','二号操作工')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2')")
    case.conn.commit()
    api.create(case.values(2, actual_machine_ref=case.ref('machine', 'M2'), actual_operator_ref=case.ref('operator', 'O2')))
    record = api.task()['execution']['reports'][0]
    payload, data = preview(api, record)
    success(api.client.post(BASE + '/reports/' + record['report_ref'] + '/void', json=api.body(data['write_context'], payload)))
    # 撤销后这条报工只在详情的撤销记录里：计划只排了 M1/O1，名称仍要和有效报工一起批量读出。
    execution = api.task()['execution']
    assert execution['reports'] == []
    audit, = execution['voided_reports']
    assert (audit['report']['actual_machine_label'], audit['report']['actual_operator_label']) == ('二号车床', '二号操作工')


def test_stale_manual_report_returns_stale_write_even_after_other_tab_reports_full_quantity(field_api):
    """另一标签页无论先报 1 件还是先报满剩余数量，持旧写票提交的手工报工一律稳定返回 409 stale_write。"""
    api, case = field_api, field_api.case
    stale_detail_partial = api.task()
    stale_detail_full = api.task()
    # 另一标签页先报 1 件：持旧写票提交返回 409 stale_write，而非业务冲突。
    api.create(case.values(1))
    resp_partial = api.client.post(
        BASE + '/tasks/' + stale_detail_partial['task_ref'] + '/reports',
        json=api.body(stale_detail_partial['execution']['write_context'], case.values(2)),
    )
    assert resp_partial.status_code == 409
    assert resp_partial.get_json()['error']['code'] == 'stale_write'
    # 另一标签页再把剩余 9 件报满（整道工序已完工）：持旧写票提交仍先核验写票，稳定返回 409 stale_write 而非 constraint_conflict。
    api.create(case.values(9, actual_start='2026-09-09T10:00:00', actual_end='2026-09-09T12:00:00', effective_processing_hours=1.0))
    before = all_rows(case.conn)
    resp_full = api.client.post(
        BASE + '/tasks/' + stale_detail_full['task_ref'] + '/reports',
        json=api.body(stale_detail_full['execution']['write_context'], case.values(1)),
    )
    assert resp_full.status_code == 409
    assert resp_full.get_json()['error']['code'] == 'stale_write'
    assert all_rows(case.conn) == before


def test_stale_void_token_returns_stale_write_when_downstream_impact_appears_after_preview(field_api):
    """撤销预检拿到写票后，若另一标签页产生新下游影响，持旧撤销写票提交稳定返回 409 stale_write 而非 constraint_conflict。"""
    api, case = field_api, field_api.case
    api.create(case.values(10, actual_start='2026-09-09T08:00:00', actual_end='2026-09-09T10:00:00'))
    first_report = api.task()['execution']['reports'][0]
    payload, data = preview(api, first_report, '误报本次加工')
    assert data['can_confirm'] is True
    # 另一标签页新增后道工序、发布包含后道的正式计划并给后道报工，产生新的下游撤销影响。
    next_op = case.op('OP2', seq=2)
    case.plan(2, [case.op_id, next_op], start='2026-09-09T11:00:00', end='2026-09-09T12:00:00')
    next_task = api.read()['data']['tasks'][1]
    api.create(
        case.values(5, actual_start='2026-09-09T11:00:00', actual_end='2026-09-09T12:00:00', effective_processing_hours=0.5),
        next_task,
    )
    before = all_rows(case.conn)
    resp = api.client.post(
        BASE + '/reports/' + first_report['report_ref'] + '/void',
        json=api.body(data['write_context'], payload),
    )
    assert resp.status_code == 409
    assert resp.get_json()['error']['code'] == 'stale_write'
    assert all_rows(case.conn) == before


def _void_progress_client(conn, clock_box):
    from flask import Blueprint, Flask, g

    from web.routes.workbench.batches import register_batch_routes
    from web.routes.workbench.execution import register_execution_routes
    from web.routes.workbench.field_progress import register_field_progress_routes
    from web.runtime_host import install_wall_clock

    app = Flask('void-progress-e2e')
    install_wall_clock(app, lambda: clock_box[0])
    app.config['TESTING'] = True
    bp = Blueprint('workbench', __name__)
    register_execution_routes(bp)
    register_field_progress_routes(bp)
    register_batch_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def bind_db():
        g.db = conn

    return app.test_client()


def test_void_preview_commit_tolerates_cancelled_pause_and_rejects_live_progress_change(ledger_case):
    """普通报工撤销签票后，另一窗口误登记暂停随即取消（展示、影响、结算不变）原票仍 200 committed；
    若暂停未取消，原票返回 409 stale_write。"""
    from datetime import datetime

    case, conn = ledger_case, ledger_case.conn
    clock = [datetime(2026, 9, 9, 12, 0, 0)]
    client = _void_progress_client(conn, clock)
    task_ref = case.task(1, case.op_id)
    op_ref = conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)
    ).fetchone()[0]

    r1 = case.command('create', task_ref, case.values(
        2, actual_start='2026-09-09T08:00:00', actual_end='2026-09-09T09:00:00', effective_processing_hours=1.0
    ))['data']['rows'][0]
    r2 = case.command('create', task_ref, case.values(
        2, actual_start='2026-09-09T10:00:00', actual_end='2026-09-09T11:00:00', effective_processing_hours=1.0
    ))['data']['rows'][0]

    r2_payload = {'original_revision_ref': r2['revision_ref'], 'reason': '撤销第二班误报', 'declared_operator': '班长'}
    prev_r2 = success(client.post(BASE + '/reports/' + r2['report_ref'] + '/void-preview', json={'input': r2_payload}))['data']
    assert prev_r2['can_confirm'] is True

    # 另一窗口误登记暂停，随后立即取消（展示、影响、结算均不变）。
    paused = success(client.post(
        BASE + '/operations/' + op_ref + '/pause',
        json={'request_key': 'void-noise-pause-001', 'input': {'reason': '误点暂停', 'declared_operator': '调度员'}},
    ))
    pause_ref = paused['data']['pause_ref']
    clock[0] = datetime(2026, 9, 9, 12, 5, 0)
    success(client.post(
        BASE + '/operations/' + op_ref + '/pause/cancel',
        json={'request_key': 'void-noise-cancel-01', 'input': {'pause_ref': pause_ref}},
    ))

    committed = success(client.post(
        BASE + '/reports/' + r2['report_ref'] + '/void',
        json={
            'request_key': 'void-r2-after-cancel-1',
            'write_token': prev_r2['write_context']['write_token'],
            'input': r2_payload,
        },
    ))
    assert committed['result'] == 'committed'
    assert [row.report_ref for row in case.task_projection(task_ref).reports] == [r1['report_ref']]

    # 对照：签票后另一窗口登记暂停未取消，持原票确认返回 409 stale_write。
    r1_payload = {'original_revision_ref': r1['revision_ref'], 'reason': '尝试撤销第一班', 'declared_operator': '班长'}
    prev_r1 = success(client.post(BASE + '/reports/' + r1['report_ref'] + '/void-preview', json={'input': r1_payload}))['data']
    assert prev_r1['can_confirm'] is True
    clock[0] = datetime(2026, 9, 9, 12, 10, 0)
    success(client.post(
        BASE + '/operations/' + op_ref + '/pause',
        json={'request_key': 'void-real-pause-0001', 'input': {'reason': '真实让机', 'declared_operator': '调度员'}},
    ))
    before = all_rows(conn)
    stale_resp = client.post(
        BASE + '/reports/' + r1['report_ref'] + '/void',
        json={
            'request_key': 'void-r1-stale-pause-1',
            'write_token': prev_r1['write_context']['write_token'],
            'input': r1_payload,
        },
    )
    assert stale_resp.status_code == 409
    assert stale_resp.get_json()['error']['code'] == 'stale_write'
    assert all_rows(conn) == before


def test_void_reopen_pause_pinned_short_circuits_preview_and_repin_after_preview_returns_stale_write(
    ledger_case, monkeypatch
):
    """撤销会恢复暂停且批次已钉死时，预览立即 409 constraint_conflict 且零次读取整批工艺关系与校准依据；
    签票后再钉死提交报 409 stale_write 零写入，既有同键回执继续优先重放。"""
    from datetime import datetime

    from core.services.workbench.execution import production_report_void as void_mod

    case, conn = ledger_case, ledger_case.conn
    op2_id = case.op('OP2', seq=2)
    case.plan(2, [case.op_id, op2_id])
    op_ref = conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)
    ).fetchone()[0]
    b1_ref = case.ref('batch', 'B1')
    task_ref = case.task(2, case.op_id)

    clock = [datetime(2026, 9, 9, 12, 0, 0)]
    client = _void_progress_client(conn, clock)

    # R1(08:00-09:00) -> 12:00 暂停 P1 -> R2(13:00-14:00) 复工关闭 P1 -> 钉死 B1
    case.command('create', task_ref, case.values(
        2, actual_start='2026-09-09T08:00:00', actual_end='2026-09-09T09:00:00', effective_processing_hours=1.0
    ))
    success(client.post(
        BASE + '/operations/' + op_ref + '/pause',
        json={'request_key': 'e2e-reopen-p1-00001', 'input': {'reason': '让急单', 'declared_operator': '调度员'}},
    ))
    r2 = case.command('create', task_ref, case.values(
        2, actual_start='2026-09-09T13:00:00', actual_end='2026-09-09T14:00:00', effective_processing_hours=1.0
    ))['data']['rows'][0]
    success(client.post(
        '/api/workbench/v1/entities/batch/' + b1_ref + '/pin',
        json={'request_key': 'e2e-reopen-pin-0001', 'input': {'pinned': True}},
    ))

    r2_proj = case.report_projection(r2['report_ref'])
    void_payload = {'original_revision_ref': r2_proj.revision_ref, 'reason': '误报复工', 'declared_operator': '班长'}

    # 1. 已钉死状态下预览：立即 409 constraint_conflict，零次读取整批工艺关系与校准配额依据。
    orig_prepare = void_mod.ReportDependencies.prepare
    orig_quota = void_mod.adopted_quota_impacts
    monkeypatch.setattr(
        void_mod.ReportDependencies, 'prepare', lambda *_a, **_kw: pytest.fail('已钉死预览短路前不应读取整批工艺关系')
    )
    monkeypatch.setattr(
        void_mod, 'adopted_quota_impacts', lambda *_a, **_kw: pytest.fail('已钉死预览短路前不应读取校准配额依据')
    )
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        blocked_prev = client.post(BASE + '/reports/' + r2['report_ref'] + '/void-preview', json={'input': void_payload})
    finally:
        conn.set_trace_callback(None)
    assert blocked_prev.status_code == 409
    assert blocked_prev.get_json()['error']['code'] == 'constraint_conflict'
    assert '钉死' in blocked_prev.get_json()['error']['message']
    assert not any('Calibration' in stmt for stmt in statements), statements
    monkeypatch.setattr(void_mod.ReportDependencies, 'prepare', orig_prepare)
    monkeypatch.setattr(void_mod, 'adopted_quota_impacts', orig_quota)

    # 2. 解钉后预览拿票 -> 确认前重新钉死 -> 提交返回 409 stale_write 且零写入。
    success(client.post(
        '/api/workbench/v1/entities/batch/' + b1_ref + '/pin',
        json={'request_key': 'e2e-reopen-unpin-01', 'input': {'pinned': False}},
    ))
    ok_prev = success(client.post(BASE + '/reports/' + r2['report_ref'] + '/void-preview', json={'input': void_payload}))['data']
    assert ok_prev['can_confirm'] is True
    success(client.post(
        '/api/workbench/v1/entities/batch/' + b1_ref + '/pin',
        json={'request_key': 'e2e-reopen-repin-01', 'input': {'pinned': True}},
    ))
    before = all_rows(conn)
    stale_commit = client.post(
        BASE + '/reports/' + r2['report_ref'] + '/void',
        json={'request_key': 'e2e-reopen-stale-01', 'write_token': ok_prev['write_context']['write_token'], 'input': void_payload},
    )
    assert stale_commit.status_code == 409
    assert stale_commit.get_json()['error']['code'] == 'stale_write'
    assert all_rows(conn) == before

    # 3. 再次解钉并提交成功，之后同键重放仍优先返回原回执。
    success(client.post(
        '/api/workbench/v1/entities/batch/' + b1_ref + '/pin',
        json={'request_key': 'e2e-reopen-unpin-02', 'input': {'pinned': False}},
    ))
    ok_prev2 = success(client.post(BASE + '/reports/' + r2['report_ref'] + '/void-preview', json={'input': void_payload}))['data']
    commit_body = {
        'request_key': 'e2e-reopen-commit-1',
        'write_token': ok_prev2['write_context']['write_token'],
        'input': void_payload,
    }
    saved = success(client.post(BASE + '/reports/' + r2['report_ref'] + '/void', json=commit_body))
    assert saved['result'] == 'committed'
    replay = success(client.post(BASE + '/reports/' + r2['report_ref'] + '/void', json={**commit_body, 'write_token': 'expired'}))
    assert replay['replayed'] is True and replay['receipt_ref'] == saved['receipt_ref']


def test_void_allows_zero_qty_auxiliary_report_when_downstream_active_and_isolates_prior_plan_adopted_base(field_api):
    """后道已有实际报工时，撤销本版 0 数量辅助记录且前道仍完工不冲突放行；同工序混有版前/本版报工时撤销各自按版前底座与本版分流。"""
    api, case = field_api, field_api.case
    next_op = case.op('OP2', seq=2)
    case.plan(2, [case.op_id, next_op], start='2026-09-09T11:00:00', end='2026-09-09T12:00:00')
    tasks = {task['sequence']: task for task in api.read()['data']['tasks']}
    api.create(case.values(0, actual_start='2026-09-09T08:00:00', actual_end='2026-09-09T08:30:00',
                           effective_processing_hours=0.5), tasks[1])
    api.create(case.values(10, actual_start='2026-09-09T08:30:00', actual_end='2026-09-09T10:00:00',
                           effective_processing_hours=1.5), tasks[1])
    api.create(case.values(5, actual_start='2026-09-09T11:00:00', actual_end='2026-09-09T12:00:00',
                           effective_processing_hours=1.0), tasks[2])

    op1_reports = api.detail(api.read()['data']['tasks'][0])['execution']['reports']
    zero_rec = next(row for row in op1_reports if row['completed_quantity'] == 0)
    full_rec = next(row for row in op1_reports if row['completed_quantity'] == 10)

    # 撤销 0 数量辅助报工后前道仍 complete（完工 10:00 <= 后道开工 11:00），不再被旧 downstream_execution_exists 误拦。
    zero_payload, zero_prev = preview(api, zero_rec, '撤销多余 0 件辅助记录')
    assert zero_prev['can_confirm'] is True and zero_prev['downstream_impacts'] == []
    assert success(api.client.post(
        BASE + '/reports/' + zero_rec['report_ref'] + '/void',
        json=api.body(zero_prev['write_context'], zero_payload),
    ))['result'] == 'committed'

    # 撤销支撑完工的主报工仍被后道真实执行拦截。
    full_rec = api.detail(api.read()['data']['tasks'][0])['execution']['reports'][0]
    _, full_prev = preview(api, full_rec, '尝试撤回主完工记录')
    assert full_prev['can_confirm'] is False
    assert {item['code'] for item in full_prev['downstream_impacts']} == {'downstream_requires_completion'}

    # 版前单（v2）+ 本版后建单（v3）：撤销本版单不触发 adopted_conflicts，撤销版前单继续触发 adopted_conflicts。
    case.plan(3, [case.op_id, next_op], start='2026-09-09T11:00:00', end='2026-09-09T12:00:00')
    op2_task_v3 = next(task for task in api.read()['data']['tasks'] if task['sequence'] == 2)
    api.create(case.values(5, actual_start='2026-09-09T12:00:00', actual_end='2026-09-09T13:00:00',
                           effective_processing_hours=1.0), op2_task_v3)
    op2_reports = api.detail(op2_task_v3)['execution']['reports']
    v2_rec = next(row for row in op2_reports if row['recorded_against_plan_ref'] == case.plan_ref(2))
    v3_rec = next(row for row in op2_reports if row['recorded_against_plan_ref'] == case.plan_ref(3))

    v3_payload, v3_prev = preview(api, v3_rec, '撤销 v3 本版后建报工')
    assert v3_prev['can_confirm'] is True and v3_prev['downstream_impacts'] == []
    _, v2_prev = preview(api, v2_rec, '尝试撤销 v2 版前已采用报工')
    assert v2_prev['can_confirm'] is False
    assert 'adopted_execution_basis_changed' in {item['code'] for item in v2_prev['downstream_impacts']}
    assert 'adopted_completion_required' not in {item['code'] for item in v2_prev['downstream_impacts']}
    assert success(api.client.post(
        BASE + '/reports/' + v3_rec['report_ref'] + '/void',
        json=api.body(v3_prev['write_context'], v3_payload),
    ))['result'] == 'committed'
