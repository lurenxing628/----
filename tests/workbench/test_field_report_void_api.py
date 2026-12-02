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
    api.create(case.values(9, actual_start='2026-09-09T09:00:00', actual_end='2026-09-09T11:00:00', effective_processing_hours=1.0))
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
