"""Real report protection keeps complete public conflict identities through HTTP and files."""

import codecs
import csv
import re
import struct
import time
import tracemalloc
from datetime import date, datetime, timedelta
from io import BytesIO, StringIO
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from openpyxl.utils.datetime import MAC_EPOCH, WINDOWS_EPOCH
from werkzeug.http import parse_options_header

from core.models.workbench_field_report_file import FIELDS
from core.services.scheduler.execution.execution_ledger_guard import ensure_ledger_execution_schedulable
from core.services.workbench.execution.field_report_files_codec import decode_reports
from core.services.workbench.execution.field_report_files_codec import encode_reports as _encode_reports
from core.shared.local_datetime import datetime_to_us
from tests.workbench.execution_ledger_support import all_rows, publish_official_plan
from tests.workbench.field_workspace_support import BASE, _ledger_fixture, report_export_row, success  # noqa: F401
from tests.workbench.field_workspace_support import field_api as _field_api  # noqa: F401
from tests.workbench.scheduler_execution_ledger_support import read_facts


def encode_reports(rows, *, summaries=(), metadata=()):
    return _encode_reports([report_export_row(row) for row in rows], summaries=summaries, metadata=metadata)


def _publish_timed(case, version, slots):
    """按真实工时发布正式计划 ``version``：``slots`` 是依次排在同一台设备、同一个人身上、互不重叠的
    (工序, 开始, 结束)；每道工序的单件工时取时段长度除以批次数量，计划时长就是它的标准工时。"""
    for op_id, start, end in slots:
        span_us = datetime_to_us(datetime.fromisoformat(end)) - datetime_to_us(datetime.fromisoformat(start))
        case.conn.execute("""UPDATE BatchOperations SET setup_us=0,
            unit_us=? / (SELECT quantity FROM Batches WHERE Batches.batch_id=BatchOperations.batch_id) WHERE id=?""",
                          (span_us, op_id))
    publish_official_plan(case.conn, version, [
        {'op_id': op_id, 'machine_id': 'M1', 'operator_id': 'O1', 'start_time': start, 'end_time': end}
        for op_id, start, end in slots
    ])
    case.conn.commit()


def test_correction_and_void_allow_current_plan_reports_and_protect_downstream_actuals_and_prior_plan(field_api):
    api, case = field_api, field_api.case
    downstream = [case.op('OP2', seq=2), case.op('OP3', seq=3)]
    planned = {downstream[0]: ('2026-09-09T11:00:00', '2026-09-09T12:00:00'),
               downstream[1]: ('2026-09-09T12:00:00', '2026-09-09T13:00:00')}
    _publish_timed(case, 2, [(case.op_id, '2026-09-09T08:00:00', '2026-09-09T10:00:00')]
                   + [(op, *planned[op]) for op in downstream])
    # 1. 先发正式版 v2，再在本版登记报工，且后道零实际报工：更正减量、更正晚于后道计划起点的完工时间与整单撤销均放行。
    api.create(case.values(10))
    report = api.task()['execution']['reports'][0]
    reduced = success(api.client.post(BASE + '/reports/' + report['report_ref'] + '/correct', json=api.body(
        report['write_context'], {'original_revision_ref': report['revision_ref'], 'reason': '本版核对减量',
                                  'completed_quantity': 8, 'effective_processing_hours': 1.2})))
    assert reduced['result'] == 'committed'
    report = api.task()['execution']['reports'][0]
    late_done = success(api.client.post(BASE + '/reports/' + report['report_ref'] + '/correct', json=api.body(
        report['write_context'], {'original_revision_ref': report['revision_ref'], 'reason': '本版更正晚点完工',
                                  'completed_quantity': 10, 'actual_end': '2026-09-09T11:30:00',
                                  'effective_processing_hours': 2.0})))
    assert late_done['result'] == 'committed'
    report = api.task()['execution']['reports'][0]
    void_payload = {'original_revision_ref': report['revision_ref'], 'reason': '本版误报整单撤销', 'declared_operator': ''}
    void_prev = success(api.client.post(BASE + '/reports/' + report['report_ref'] + '/void-preview',
                                        json={'input': void_payload}))['data']
    assert void_prev['can_confirm'] is True and void_prev['downstream_impacts'] == []
    voided = success(api.client.post(BASE + '/reports/' + report['report_ref'] + '/void',
                                     json=api.body(void_prev['write_context'], void_payload)))
    assert voided['result'] == 'committed'
    assert api.task()['execution']['execution_state'] == 'unreported'

    # 2. 后道 OP2/OP3 录有真实实际报工后，前道 OP1 减量打开完工或撤销继续 409 拦截并附带正式安排定位。
    tasks_by_ref = {task['task_ref']: task for task in api.read()['data']['tasks']}
    api.create(case.values(10), tasks_by_ref[case.task(2, case.op_id)])
    api.create(case.values(5, actual_start='2026-09-09T11:00:00', actual_end='2026-09-09T11:30:00',
                           effective_processing_hours=0.5), tasks_by_ref[case.task(2, downstream[0])])
    api.create(case.values(5, actual_start='2026-09-09T12:00:00', actual_end='2026-09-09T12:30:00',
                           effective_processing_hours=0.5), tasks_by_ref[case.task(2, downstream[1])])
    report = api.task()['execution']['reports'][0]
    before = all_rows(case.conn)
    response = api.client.post(BASE + '/reports/' + report['report_ref'] + '/correct', json=api.body(
        report['write_context'], {'original_revision_ref': report['revision_ref'], 'reason': '核对数量',
                                  'completed_quantity': 8, 'effective_processing_hours': 1.2}))
    assert response.status_code == 409
    body = response.get_json()
    assert body['ok'] is False and body['committed'] is False
    assert body['error']['code'] == 'constraint_conflict' and body['error']['row_number'] == 1
    conflicts = body['error']['conflicts']
    assert len(conflicts) == 2
    assert {item['code'] for item in conflicts} == {'downstream_requires_completion'}
    downstream_tasks = [case.task(2, op) for op in downstream]
    headers = case.ledger.repo.task_headers(downstream_tasks)
    assert {item['operation_ref'] for item in conflicts} == {headers[task]['operation_ref'] for task in downstream_tasks}
    assert {item['operation_label'] for item in conflicts} == {'2 Turning', '3 Turning'}
    for item in conflicts:
        op = next(op for op in downstream if case.task(2, op) == item['plan']['task_ref'])
        assert item['batch_id'] == 'B1' and item['operation_code'] in ('OP2', 'OP3')
        assert item['message'] == '后道工序的实际执行依赖本工序完工'
        assert item['piece_id'] is None
        assert item['plan'] == {'plan_ref': case.plan_ref(2), 'task_ref': case.task(2, op), 'version': 2,
                                'start': planned[op][0], 'end': planned[op][1]}
    assert all_rows(case.conn) == before
    assert api.task()['execution']['known_completed_quantity'] == 10
    preview = success(api.client.post(BASE + '/reports/' + report['report_ref'] + '/void-preview', json={
        'input': {'original_revision_ref': report['revision_ref'], 'reason': '核对撤销', 'declared_operator': ''}}))['data']
    assert not preview['can_confirm']
    assert sorted(preview['downstream_impacts'], key=lambda item: item['operation_ref']) == sorted(conflicts, key=lambda item: item['operation_ref'])
    assert all_rows(case.conn) == before


def test_file_preview_locates_over_quantity_conflict_on_changed_row_instead_of_trailing_unchanged_replay(field_api):
    api, case = field_api, field_api.case
    api.create(case.values(4))
    reading = api.read()
    exported = api.client.post(
        BASE + '/files/export',
        json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']},
    )
    assert exported.status_code == 200
    saved_row = decode_reports(exported.data, parsed_times={})[0]['values']
    assert saved_row['report_no'] and saved_row['completed_quantity'] == 4

    before = all_rows(case.conn)
    new_over_row = dict(saved_row, report_no='', completed_quantity=7)
    unchanged_replay_row = dict(saved_row)
    content = encode_reports([new_over_row, unchanged_replay_row], summaries=(), metadata=())

    preview_envelope = success(api.upload(content))
    preview = preview_envelope['data']
    assert preview['can_confirm'] is False
    assert preview['summary'] == {'total': 2, 'blank': 0, 'rejected': 1, 'changed': 0, 'unchanged': 0}
    rows_by_excel_line = {row['row']: row for row in preview['rows']}
    assert rows_by_excel_line[2]['result'] == 'rejected'
    assert len(rows_by_excel_line[2]['errors']) == 1
    assert rows_by_excel_line[2]['errors'][0]['row'] == 2
    assert rows_by_excel_line[2]['errors'][0]['code'] == 'constraint_conflict'
    assert rows_by_excel_line[3]['result'] != 'rejected'
    assert rows_by_excel_line[3]['errors'] == []

    confirm_resp = api.client.post(BASE + '/files/confirm', json=api.confirm_body(preview_envelope))
    assert confirm_resp.status_code == 409
    assert all_rows(case.conn) == before
    assert api.task()['execution']['known_completed_quantity'] == 4


def test_file_preview_blames_over_quantity_row_instead_of_trailing_remark_supplement(field_api):
    api, case = field_api, field_api.case
    api.create(case.values(4))
    reading = api.read()
    exported = api.client.post(
        BASE + '/files/export',
        json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']},
    )
    assert exported.status_code == 200
    saved_row = decode_reports(exported.data, parsed_times={})[0]['values']
    assert saved_row['report_no'] and saved_row['completed_quantity'] == 4

    before = all_rows(case.conn)
    new_over_row = dict(saved_row, report_no='', completed_quantity=7)
    remark_supplement_row = dict(saved_row, remark='补旧报工备注')
    content = encode_reports([new_over_row, remark_supplement_row], summaries=(), metadata=())

    preview_envelope = success(api.upload(content))
    preview = preview_envelope['data']
    assert preview['can_confirm'] is False
    assert preview['summary'] == {'total': 2, 'blank': 0, 'rejected': 1, 'changed': 0, 'unchanged': 0}
    rows_by_excel_line = {row['row']: row for row in preview['rows']}
    assert rows_by_excel_line[2]['result'] == 'rejected'
    assert len(rows_by_excel_line[2]['errors']) == 1
    assert rows_by_excel_line[2]['errors'][0]['row'] == 2
    assert rows_by_excel_line[2]['errors'][0]['code'] == 'constraint_conflict'
    assert rows_by_excel_line[3]['result'] != 'rejected'
    assert rows_by_excel_line[3]['errors'] == []

    confirm_resp = api.client.post(BASE + '/files/confirm', json=api.confirm_body(preview_envelope))
    assert confirm_resp.status_code == 409
    assert all_rows(case.conn) == before
    assert api.task()['execution']['known_completed_quantity'] == 4


def _plan_two_ops(case, downstream, *, second_start='2026-09-09T11:00:00', second_end='2026-09-09T12:00:00'):
    _publish_timed(case, 2, [(case.op_id, '2026-09-09T08:00:00', '2026-09-09T10:00:00'),
                             (downstream, second_start, second_end)])


def test_file_preview_blames_downstream_time_conflict_row_instead_of_trailing_remark_supplement(field_api):
    api, case = field_api, field_api.case
    downstream = case.op('OP2', seq=2)
    _plan_two_ops(case, downstream)
    tasks_by_ref = {task['task_ref']: task for task in api.read()['data']['tasks']}
    # 补完工后这条是 10:00–11:30，与 08:00–10:00 那条首尾相接、不重叠，只撞下游 11:00 的实际开工。
    api.create(case.values(6, actual_start='2026-09-09T10:00:00', actual_end=None), tasks_by_ref[case.task(2, case.op_id)])
    api.create(case.values(4), tasks_by_ref[case.task(2, case.op_id)])
    api.create(
        case.values(5, actual_start='2026-09-09T11:00:00', actual_end='2026-09-09T12:00:00', effective_processing_hours=1.0),
        tasks_by_ref[case.task(2, downstream)],
    )
    reading = api.read()
    exported = api.client.post(
        BASE + '/files/export',
        json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']},
    )
    assert exported.status_code == 200
    op1_task_ref = case.task(2, case.op_id)
    saved_rows = [row['values'] for row in decode_reports(exported.data, parsed_times={}) if row['values']['task_ref'] == op1_task_ref]
    incomplete_row = next(row for row in saved_rows if row['actual_end'] is None)
    other_row = next(row for row in saved_rows if row['actual_end'] is not None)

    before = all_rows(case.conn)
    late_finish_row = dict(incomplete_row, actual_end='2026-09-09T11:30:00')
    remark_supplement_row = dict(other_row, remark='补另一条备注')
    content = encode_reports([late_finish_row, remark_supplement_row], summaries=(), metadata=())

    preview_envelope = success(api.upload(content))
    preview = preview_envelope['data']
    assert preview['can_confirm'] is False
    assert preview['summary'] == {'total': 2, 'blank': 0, 'rejected': 1, 'changed': 0, 'unchanged': 0}
    rows_by_excel_line = {row['row']: row for row in preview['rows']}
    assert rows_by_excel_line[2]['result'] == 'rejected'
    assert len(rows_by_excel_line[2]['errors']) == 1
    assert rows_by_excel_line[2]['errors'][0]['row'] == 2
    assert rows_by_excel_line[2]['errors'][0]['code'] == 'constraint_conflict'
    assert [item['code'] for item in rows_by_excel_line[2]['errors'][0]['conflicts']] == ['downstream_time_conflict']
    assert rows_by_excel_line[3]['result'] != 'rejected'
    assert rows_by_excel_line[3]['errors'] == []

    confirm_resp = api.client.post(BASE + '/files/confirm', json=api.confirm_body(preview_envelope))
    assert confirm_resp.status_code == 409
    assert all_rows(case.conn) == before


def test_file_preview_blames_upstream_time_conflict_row_instead_of_trailing_valid_start(field_api):
    api, case = field_api, field_api.case
    downstream = case.op('OP2', seq=2)
    _plan_two_ops(case, downstream, second_start='2026-09-09T10:00:00', second_end='2026-09-09T12:00:00')
    api.create(case.values(10, actual_start='2026-09-09T08:00:00', actual_end='2026-09-09T10:00:00'))
    reading = api.read()
    template = api.client.post(
        BASE + '/files/template',
        json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']},
    )
    assert template.status_code == 200
    template_row = decode_reports(template.data, parsed_times={})[0]['values']
    assert template_row['task_ref'] == case.task(2, downstream)

    before = all_rows(case.conn)
    early_start_row = dict(
        template_row,
        report_no='',
        completed_quantity=4,
        actual_start='2026-09-09T09:00:00',
        actual_end='2026-09-09T10:30:00',
        effective_processing_hours=1.5,
    )
    valid_start_row = dict(
        template_row,
        report_no='',
        completed_quantity=6,
        actual_start='2026-09-09T10:00:00',
        actual_end='2026-09-09T12:00:00',
        effective_processing_hours=2.0,
    )
    content = encode_reports([early_start_row, valid_start_row], summaries=(), metadata=())

    preview_envelope = success(api.upload(content))
    preview = preview_envelope['data']
    assert preview['can_confirm'] is False
    assert preview['summary'] == {'total': 2, 'blank': 0, 'rejected': 1, 'changed': 0, 'unchanged': 0}
    rows_by_excel_line = {row['row']: row for row in preview['rows']}
    assert rows_by_excel_line[2]['result'] == 'rejected'
    assert len(rows_by_excel_line[2]['errors']) == 1
    assert rows_by_excel_line[2]['errors'][0]['row'] == 2
    assert rows_by_excel_line[2]['errors'][0]['code'] == 'constraint_conflict'
    assert [item['code'] for item in rows_by_excel_line[2]['errors'][0]['conflicts']] == ['upstream_time_conflict']
    assert rows_by_excel_line[3]['result'] != 'rejected'
    assert rows_by_excel_line[3]['errors'] == []

    confirm_resp = api.client.post(BASE + '/files/confirm', json=api.confirm_body(preview_envelope))
    assert confirm_resp.status_code == 409
    assert all_rows(case.conn) == before


def test_file_preview_blames_downstream_time_conflict_hours_supplement_instead_of_trailing_zero_qty_report(field_api):
    api, case = field_api, field_api.case
    downstream = case.op('OP2', seq=2)
    _plan_two_ops(case, downstream)
    tasks_by_ref = {task['task_ref']: task for task in api.read()['data']['tasks']}
    api.create(
        case.values(
            10,
            actual_start='2026-09-09T08:00:00',
            actual_end='2026-09-09T11:30:00',
            effective_processing_hours=None,
        ),
        tasks_by_ref[case.task(2, case.op_id)],
    )
    api.create(
        case.values(5, actual_start='2026-09-09T11:00:00', actual_end='2026-09-09T12:00:00', effective_processing_hours=1.0),
        tasks_by_ref[case.task(2, downstream)],
    )
    reading = api.read()
    exported = api.client.post(
        BASE + '/files/export',
        json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']},
    )
    assert exported.status_code == 200
    op1_task_ref = case.task(2, case.op_id)
    saved_row = next(row['values'] for row in decode_reports(exported.data, parsed_times={}) if row['values']['task_ref'] == op1_task_ref)
    assert saved_row['effective_processing_hours'] is None and saved_row['actual_end'] == '2026-09-09T11:30:00'

    before = all_rows(case.conn)
    hours_supplement_row = dict(saved_row, effective_processing_hours=2.0)
    zero_qty_row = dict(
        saved_row,
        report_no='',
        completed_quantity=0,
        actual_start='2026-09-09T08:00:00',
        actual_end='2026-09-09T10:00:00',
        effective_processing_hours=0.5,
    )
    content = encode_reports([hours_supplement_row, zero_qty_row], summaries=(), metadata=())

    preview_envelope = success(api.upload(content))
    preview = preview_envelope['data']
    assert preview['can_confirm'] is False
    assert preview['summary'] == {'total': 2, 'blank': 0, 'rejected': 1, 'changed': 0, 'unchanged': 0}
    rows_by_excel_line = {row['row']: row for row in preview['rows']}
    assert rows_by_excel_line[2]['result'] == 'rejected'
    assert len(rows_by_excel_line[2]['errors']) == 1
    assert rows_by_excel_line[2]['errors'][0]['row'] == 2
    assert rows_by_excel_line[2]['errors'][0]['code'] == 'constraint_conflict'
    assert [item['code'] for item in rows_by_excel_line[2]['errors'][0]['conflicts']] == ['downstream_time_conflict']
    assert rows_by_excel_line[3]['result'] != 'rejected'
    assert rows_by_excel_line[3]['errors'] == []

    confirm_resp = api.client.post(BASE + '/files/confirm', json=api.confirm_body(preview_envelope))
    assert confirm_resp.status_code == 409
    assert all_rows(case.conn) == before


def _prepare_schedulable_v2(api, case):
    downstream = case.op('OP2', seq=2)
    case.conn.commit()
    api.create(
        case.values(
            10,
            actual_start='2026-09-09T08:00:00',
            actual_end='2026-09-09T10:00:00',
            effective_processing_hours=1.5,
        )
    )
    ensure_ledger_execution_schedulable(read_facts(case.conn, 1), merged_external_op_ids=frozenset())
    _plan_two_ops(case, downstream, second_start='2026-09-09T11:00:00', second_end='2026-09-09T12:00:00')
    ensure_ledger_execution_schedulable(read_facts(case.conn, 2), merged_external_op_ids=frozenset())
    return downstream


def test_http_correct_on_prior_plan_report_rejects_adopted_start_change(field_api):
    api, case = field_api, field_api.case
    _prepare_schedulable_v2(api, case)
    op1_task_ref = case.task(2, case.op_id)
    op1_task = next(task for task in api.read()['data']['tasks'] if task['task_ref'] == op1_task_ref)
    prior_report = api.detail(op1_task)['execution']['reports'][0]
    assert prior_report['recorded_against_plan_ref'] == case.plan_ref(1)

    before = all_rows(case.conn)
    response = api.client.post(
        BASE + '/reports/' + prior_report['report_ref'] + '/correct',
        json=api.body(
            prior_report['write_context'],
            {
                'original_revision_ref': prior_report['revision_ref'],
                'actual_start': '2026-09-09T08:30:00',
                'reason': '核对旧计划开工时刻',
            },
        ),
    )
    assert response.status_code == 409
    body = response.get_json()
    assert body['ok'] is False and body['committed'] is False
    assert body['error']['code'] == 'constraint_conflict'
    assert body['error']['row_number'] == 1
    assert {item['code'] for item in body['error']['conflicts']} == {
        'adopted_execution_basis_changed',
        'adopted_actual_period_changed',
    }
    assert all_rows(case.conn) == before


def test_file_remark_supplement_on_existing_report_does_not_block_new_late_completion_against_planned_downstream(
    field_api,
):
    api, case = field_api, field_api.case
    downstream = case.op('OP2', seq=2)
    _plan_two_ops(case, downstream)
    api.create(case.values(4, actual_start='2026-09-09T08:00:00', actual_end='2026-09-09T10:00:00'))
    reading = api.read()
    exported = api.client.post(
        BASE + '/files/export',
        json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']},
    )
    assert exported.status_code == 200
    saved_row = decode_reports(exported.data, parsed_times={})[0]['values']

    remark_row = dict(saved_row, remark='补旧单备注')
    late_new_row = dict(
        saved_row,
        report_no='',
        completed_quantity=6,
        actual_start='2026-09-09T10:00:00',
        actual_end='2026-09-09T11:30:00',
        effective_processing_hours=1.5,
        remark='',
    )
    content = encode_reports([remark_row, late_new_row], summaries=(), metadata=())

    preview_envelope = success(api.upload(content))
    preview = preview_envelope['data']
    assert preview['can_confirm'] is True
    assert preview['summary'] == {'total': 2, 'blank': 0, 'rejected': 0, 'changed': 2, 'unchanged': 0}
    assert {row['row']: row['result'] for row in preview['rows']} == {2: 'supplement', 3: 'create'}

    confirmed = success(api.client.post(BASE + '/files/confirm', json=api.confirm_body(preview_envelope)))
    assert confirmed['result'] == 'committed'
    execution = api.task()['execution']
    assert execution['execution_state'] == 'complete'
    assert execution['known_completed_quantity'] == 10
    assert execution['confirmed_finish'] == '2026-09-09T11:30:00'
    reports_by_no = {item['report_no']: item for item in execution['reports']}
    assert reports_by_no[saved_row['report_no']]['remark'] == '补旧单备注'


def test_file_remark_supplement_on_prior_plan_report_does_not_block_new_current_plan_report(field_api):
    api, case = field_api, field_api.case
    downstream = _prepare_schedulable_v2(api, case)
    reading = api.read()
    scope_body = {**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']}
    exported = api.client.post(BASE + '/files/export', json=scope_body)
    assert exported.status_code == 200
    saved_op1_row = decode_reports(exported.data, parsed_times={})[0]['values']
    assert saved_op1_row['task_ref'] == case.task(2, case.op_id)

    template = api.client.post(BASE + '/files/template', json=scope_body)
    assert template.status_code == 200
    template_op2_row = decode_reports(template.data, parsed_times={})[0]['values']
    assert template_op2_row['task_ref'] == case.task(2, downstream)

    remark_row = dict(saved_op1_row, remark='补v1旧单备注')
    current_plan_new_row = dict(
        template_op2_row,
        report_no='',
        completed_quantity=4,
        actual_start='2026-09-09T11:00:00',
        actual_end='2026-09-09T11:30:00',
        effective_processing_hours=0.5,
        remark='',
    )
    content = encode_reports([remark_row, current_plan_new_row], summaries=(), metadata=())

    preview_envelope = success(api.upload(content))
    preview = preview_envelope['data']
    assert preview['can_confirm'] is True
    assert preview['summary'] == {'total': 2, 'blank': 0, 'rejected': 0, 'changed': 2, 'unchanged': 0}
    assert {row['row']: row['result'] for row in preview['rows']} == {2: 'supplement', 3: 'create'}

    confirmed = success(api.client.post(BASE + '/files/confirm', json=api.confirm_body(preview_envelope)))
    assert confirmed['result'] == 'committed'
    tasks_by_ref = {task['task_ref']: task for task in api.read()['data']['tasks']}
    op1_exec = api.detail(tasks_by_ref[case.task(2, case.op_id)])['execution']
    op2_exec = api.detail(tasks_by_ref[case.task(2, downstream)])['execution']
    assert op1_exec['known_completed_quantity'] == 10
    assert len(op1_exec['reports']) == 1
    assert op1_exec['reports'][0]['remark'] == '补v1旧单备注'
    assert op1_exec['reports'][0]['recorded_against_plan_ref'] == case.plan_ref(1)
    assert op2_exec['known_completed_quantity'] == 4
    assert len(op2_exec['reports']) == 1
    assert op2_exec['reports'][0]['completed_quantity'] == 4
    assert op2_exec['reports'][0]['recorded_against_plan_ref'] == case.plan_ref(2)


def test_file_same_batch_new_report_number_split_across_rows_does_not_block_late_completion(field_api):
    api, case = field_api, field_api.case
    downstream = case.op('OP2', seq=2)
    _plan_two_ops(case, downstream)
    api.create(case.values(4, actual_start='2026-09-09T08:00:00', actual_end='2026-09-09T10:00:00'))
    reading = api.read()
    exported = api.client.post(
        BASE + '/files/export',
        json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']},
    )
    assert exported.status_code == 200
    saved_row = decode_reports(exported.data, parsed_times={})[0]['values']

    new_no = 'BG-SAME-BATCH-NEW-01'
    create_new_row = dict(
        saved_row,
        report_no=new_no,
        completed_quantity=6,
        actual_start='2026-09-09T10:00:00',
        actual_end='2026-09-09T11:30:00',
        effective_processing_hours=None,
        remark='',
    )
    supplement_same_new_row = dict(
        saved_row,
        report_no=new_no,
        completed_quantity=None,
        actual_start=None,
        actual_end=None,
        effective_processing_hours=1.5,
        machine_label=None,
        operator_label=None,
        remark='同批补齐新单工时',
    )
    content = encode_reports([create_new_row, supplement_same_new_row], summaries=(), metadata=())

    preview_envelope = success(api.upload(content))
    preview = preview_envelope['data']
    assert preview['can_confirm'] is True
    assert preview['summary'] == {'total': 2, 'blank': 0, 'rejected': 0, 'changed': 2, 'unchanged': 0}
    assert {row['row']: row['result'] for row in preview['rows']} == {2: 'create', 3: 'supplement'}

    confirmed = success(api.client.post(BASE + '/files/confirm', json=api.confirm_body(preview_envelope)))
    assert confirmed['result'] == 'committed'
    execution = api.task()['execution']
    assert execution['execution_state'] == 'complete'
    assert execution['known_completed_quantity'] == 10
    assert execution['confirmed_finish'] == '2026-09-09T11:30:00'
    reports_by_no = {item['report_no']: item for item in execution['reports']}
    assert reports_by_no[new_no]['effective_processing_hours'] == 1.5
    assert reports_by_no[new_no]['remark'] == '同批补齐新单工时'


def test_file_hours_supplement_on_partial_existing_report_does_not_let_unmodified_report_block_new_completion(
    field_api,
):
    api, case = field_api, field_api.case
    downstream = case.op('OP2', seq=2)
    _plan_two_ops(case, downstream)
    api.create(
        case.values(
            2,
            actual_start='2026-09-09T08:00:00',
            actual_end='2026-09-09T09:30:00',
            effective_processing_hours=None,
        )
    )
    api.create(
        case.values(
            2,
            actual_start='2026-09-09T09:30:00',
            actual_end='2026-09-09T11:30:00',
            effective_processing_hours=2.0,
        )
    )
    reading = api.read()
    exported = api.client.post(
        BASE + '/files/export',
        json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']},
    )
    assert exported.status_code == 200
    saved_rows = [row['values'] for row in decode_reports(exported.data, parsed_times={})]
    report_a = next(row for row in saved_rows if row['effective_processing_hours'] is None)

    supplement_a_hours = dict(report_a, effective_processing_hours=1.5)
    create_remaining = dict(
        report_a,
        report_no='',
        completed_quantity=6,
        actual_start='2026-09-09T11:30:00',
        actual_end='2026-09-09T12:30:00',
        effective_processing_hours=1.0,
        remark='',
    )
    content = encode_reports([supplement_a_hours, create_remaining], summaries=(), metadata=())

    preview_envelope = success(api.upload(content))
    preview = preview_envelope['data']
    assert preview['can_confirm'] is True
    assert preview['summary'] == {'total': 2, 'blank': 0, 'rejected': 0, 'changed': 2, 'unchanged': 0}
    assert {row['row']: row['result'] for row in preview['rows']} == {2: 'supplement', 3: 'create'}

    confirmed = success(api.client.post(BASE + '/files/confirm', json=api.confirm_body(preview_envelope)))
    assert confirmed['result'] == 'committed'
    execution = api.task()['execution']
    assert execution['execution_state'] == 'complete'
    assert execution['known_completed_quantity'] == 10
    assert execution['confirmed_finish'] == '2026-09-09T12:30:00'


@pytest.mark.parametrize('order', ['b_then_a', 'a_then_b'])
def test_file_preview_blames_upstream_hours_supplement_across_operations_regardless_of_row_order(field_api, order):
    api, case = field_api, field_api.case
    downstream = case.op('OP2', seq=2)
    _plan_two_ops(case, downstream)
    tasks_by_ref = {task['task_ref']: task for task in api.read()['data']['tasks']}
    task_a_ref = case.task(2, case.op_id)
    task_b_ref = case.task(2, downstream)
    api.create(
        case.values(
            10,
            actual_start='2026-09-09T08:00:00',
            actual_end='2026-09-09T11:30:00',
            effective_processing_hours=None,
        ),
        tasks_by_ref[task_a_ref],
    )
    api.create(
        case.values(
            5,
            actual_start='2026-09-09T11:00:00',
            actual_end='2026-09-09T12:00:00',
            effective_processing_hours=1.0,
        ),
        tasks_by_ref[task_b_ref],
    )

    reading = api.read()
    exported = api.client.post(
        BASE + '/files/export',
        json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']},
    )
    assert exported.status_code == 200
    saved_rows = [row['values'] for row in decode_reports(exported.data, parsed_times={})]
    saved_a = next(row for row in saved_rows if row['task_ref'] == task_a_ref)
    saved_b = next(row for row in saved_rows if row['task_ref'] == task_b_ref)

    before = all_rows(case.conn)
    row_a = dict(saved_a, effective_processing_hours=3.5)
    row_b = dict(
        saved_b,
        report_no='',
        completed_quantity=5,
        actual_start='2026-09-09T12:15:00',
        actual_end='2026-09-09T12:30:00',
        effective_processing_hours=0.25,
    )
    if order == 'b_then_a':
        excel_rows = [row_b, row_a]
        expected_a_line, expected_b_line = 3, 2
    else:
        excel_rows = [row_a, row_b]
        expected_a_line, expected_b_line = 2, 3
    content = encode_reports(excel_rows, summaries=(), metadata=())

    preview_envelope = success(api.upload(content))
    preview = preview_envelope['data']
    assert preview['can_confirm'] is False
    assert preview['summary'] == {'total': 2, 'blank': 0, 'rejected': 1, 'changed': 0, 'unchanged': 0}
    rows_by_line = {row['row']: row for row in preview['rows']}
    assert rows_by_line[expected_a_line]['result'] == 'rejected'
    assert len(rows_by_line[expected_a_line]['errors']) == 1
    error = rows_by_line[expected_a_line]['errors'][0]
    assert error['row'] == expected_a_line
    assert error['code'] == 'constraint_conflict'
    assert [(item['code'], item['operation_code']) for item in error['conflicts']] == [
        ('downstream_time_conflict', 'OP2')
    ]
    assert rows_by_line[expected_b_line]['result'] != 'rejected'
    assert rows_by_line[expected_b_line]['errors'] == []

    confirm_resp = api.client.post(BASE + '/files/confirm', json=api.confirm_body(preview_envelope))
    assert confirm_resp.status_code == 409
    assert all_rows(case.conn) == before


def test_file_preview_ignores_resolved_prefix_conflict_and_blames_surviving_over_quantity_row(field_api):
    api, case = field_api, field_api.case
    downstream = case.op('OP2', seq=2)
    _plan_two_ops(case, downstream)
    tasks_by_ref = {task['task_ref']: task for task in api.read()['data']['tasks']}
    task_a_ref = case.task(2, case.op_id)
    task_b_ref = case.task(2, downstream)
    api.create(
        case.values(
            5,
            actual_start='2026-09-09T11:00:00',
            actual_end='2026-09-09T12:00:00',
            effective_processing_hours=1.0,
        ),
        tasks_by_ref[task_b_ref],
    )

    reading = api.read()
    template = api.client.post(
        BASE + '/files/template',
        json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']},
    )
    assert template.status_code == 200
    tpl_by_task = {row['values']['task_ref']: row['values'] for row in decode_reports(template.data, parsed_times={})}
    tpl_a = tpl_by_task[task_a_ref]
    tpl_b = tpl_by_task[task_b_ref]

    before = all_rows(case.conn)
    row2_a_late_complete = dict(
        tpl_a,
        report_no='',
        completed_quantity=10,
        actual_start='2026-09-09T08:00:00',
        actual_end='2026-09-09T11:30:00',
        effective_processing_hours=3.5,
    )
    row3_a_clear_finish = dict(
        tpl_a,
        report_no='',
        completed_quantity=0,
        actual_start='2026-09-09T11:30:00',
        actual_end='2026-09-09T12:00:00',
        effective_processing_hours=None,
    )
    row4_b_over_qty = dict(
        tpl_b,
        report_no='',
        completed_quantity=6,
        actual_start='2026-09-09T12:00:00',
        actual_end='2026-09-09T12:30:00',
        effective_processing_hours=0.5,
    )

    prefix_two_content = encode_reports([row2_a_late_complete, row3_a_clear_finish], summaries=(), metadata=())
    prefix_two_preview = success(api.upload(prefix_two_content))['data']
    assert prefix_two_preview['can_confirm'] is True
    assert prefix_two_preview['summary'] == {'total': 2, 'blank': 0, 'rejected': 0, 'changed': 2, 'unchanged': 0}

    full_content = encode_reports(
        [row2_a_late_complete, row3_a_clear_finish, row4_b_over_qty],
        summaries=(),
        metadata=(),
    )
    preview_envelope = success(api.upload(full_content))
    preview = preview_envelope['data']
    assert preview['can_confirm'] is False
    assert preview['summary'] == {'total': 3, 'blank': 0, 'rejected': 1, 'changed': 0, 'unchanged': 0}
    rows_by_line = {row['row']: row for row in preview['rows']}
    assert rows_by_line[2]['result'] != 'rejected' and rows_by_line[2]['errors'] == []
    assert rows_by_line[3]['result'] != 'rejected' and rows_by_line[3]['errors'] == []
    assert rows_by_line[4]['result'] == 'rejected'
    assert len(rows_by_line[4]['errors']) == 1
    assert rows_by_line[4]['errors'][0]['row'] == 4
    assert rows_by_line[4]['errors'][0]['code'] == 'constraint_conflict'
    assert rows_by_line[4]['errors'][0]['conflicts'] == []

    confirm_resp = api.client.post(BASE + '/files/confirm', json=api.confirm_body(preview_envelope))
    assert confirm_resp.status_code == 409
    assert all_rows(case.conn) == before


def test_file_preview_blames_reconfirmed_conflict_row_on_same_operation_t_f_t_sequence(field_api):
    api, case = field_api, field_api.case
    downstream = case.op('OP2', seq=2)
    _plan_two_ops(case, downstream)
    tasks_by_ref = {task['task_ref']: task for task in api.read()['data']['tasks']}
    task_a_ref = case.task(2, case.op_id)
    task_b_ref = case.task(2, downstream)
    api.create(
        case.values(
            5,
            actual_start='2026-09-09T11:00:00',
            actual_end='2026-09-09T12:00:00',
            effective_processing_hours=1.0,
        ),
        tasks_by_ref[task_b_ref],
    )

    reading = api.read()
    scope_body = {**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']}
    exported = api.client.post(BASE + '/files/export', json=scope_body)
    assert exported.status_code == 200
    saved_b = decode_reports(exported.data, parsed_times={})[0]['values']
    assert saved_b['task_ref'] == task_b_ref

    template = api.client.post(BASE + '/files/template', json=scope_body)
    assert template.status_code == 200
    tpl_by_task = {row['values']['task_ref']: row['values'] for row in decode_reports(template.data, parsed_times={})}
    tpl_a = tpl_by_task[task_a_ref]

    before = all_rows(case.conn)
    row2_a_n1 = dict(
        tpl_a,
        report_no='BG-TFT-N1',
        completed_quantity=10,
        actual_start='2026-09-09T08:00:00',
        actual_end='2026-09-09T11:30:00',
        effective_processing_hours=3.5,
        machine_label='M1',
        operator_label='O1',
    )
    row3_a_n2_missing_hours = dict(
        tpl_a,
        report_no='BG-TFT-N2',
        completed_quantity=0,
        actual_start='2026-09-09T11:30:00',
        actual_end='2026-09-09T12:00:00',
        effective_processing_hours=None,
        machine_label='M1',
        operator_label='O1',
    )
    row4_a_n2_supplement_hours = dict(
        tpl_a,
        report_no='BG-TFT-N2',
        completed_quantity=None,
        actual_start=None,
        actual_end=None,
        effective_processing_hours=0.5,
        machine_label=None,
        operator_label=None,
    )
    row5_b_remark = dict(saved_b, remark='补B备注')

    content = encode_reports(
        [row2_a_n1, row3_a_n2_missing_hours, row4_a_n2_supplement_hours, row5_b_remark],
        summaries=(),
        metadata=(),
    )
    preview_envelope = success(api.upload(content))
    preview = preview_envelope['data']
    assert preview['can_confirm'] is False
    assert preview['summary'] == {'total': 4, 'blank': 0, 'rejected': 1, 'changed': 0, 'unchanged': 0}
    rows_by_line = {row['row']: row for row in preview['rows']}
    assert rows_by_line[2]['result'] != 'rejected' and rows_by_line[2]['errors'] == []
    assert rows_by_line[3]['result'] != 'rejected' and rows_by_line[3]['errors'] == []
    assert rows_by_line[5]['result'] != 'rejected' and rows_by_line[5]['errors'] == []
    assert rows_by_line[4]['result'] == 'rejected'
    assert len(rows_by_line[4]['errors']) == 1
    assert rows_by_line[4]['errors'][0]['row'] == 4
    assert rows_by_line[4]['errors'][0]['code'] == 'constraint_conflict'
    assert [(item['code'], item['operation_code']) for item in rows_by_line[4]['errors'][0]['conflicts']] == [
        ('downstream_time_conflict', 'OP2')
    ]

    confirm_resp = api.client.post(BASE + '/files/confirm', json=api.confirm_body(preview_envelope))
    assert confirm_resp.status_code == 409
    assert all_rows(case.conn) == before


@pytest.mark.parametrize('culprit_index', [0, 4999])
def test_file_preview_5000_rows_blames_exact_over_quantity_row_within_budget(field_api, culprit_index):
    api = field_api
    reading = api.read()
    template = api.client.post(
        BASE + '/files/template',
        json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']},
    )
    assert template.status_code == 200
    template_row = decode_reports(template.data, parsed_times={})[0]['values']

    base = datetime(2026, 9, 1, 8, 0, 0)
    excel_rows = []
    for index in range(5000):
        start = (base + timedelta(minutes=index)).isoformat()
        end = (base + timedelta(minutes=index + 1)).isoformat()
        excel_rows.append(
            dict(
                template_row,
                report_no='',
                completed_quantity=11 if index == culprit_index else 0,
                actual_start=start,
                actual_end=end,
                effective_processing_hours=0.01,
            )
        )
    content = encode_reports(excel_rows, summaries=(), metadata=())

    started = time.perf_counter()
    preview_envelope = success(api.upload(content))
    elapsed = time.perf_counter() - started

    expected_excel_row = culprit_index + 2
    preview = preview_envelope['data']
    assert elapsed < 5.0, f'5000-row preview (culprit={culprit_index}) took {elapsed:.2f}s'
    assert preview['can_confirm'] is False
    assert preview['summary'] == {'total': 5000, 'blank': 0, 'rejected': 1, 'changed': 0, 'unchanged': 0}
    target = preview['rows'][culprit_index]
    assert target['row'] == expected_excel_row
    assert target['result'] == 'rejected'
    assert len(target['errors']) == 1
    assert target['errors'][0]['row'] == expected_excel_row
    assert target['errors'][0]['code'] == 'constraint_conflict'
    assert all(
        row['errors'] == [] and row['result'] != 'rejected'
        for idx, row in enumerate(preview['rows'])
        if idx != culprit_index
    )


def test_file_preview_blames_over_quantity_after_same_report_remark_supplement(field_api):
    api, case = field_api, field_api.case
    api.create(case.values(None, remark=''))

    reading = api.read()
    scope_body = {**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']}
    exported = api.client.post(BASE + '/files/export', json=scope_body)
    assert exported.status_code == 200
    saved_r1 = decode_reports(exported.data, parsed_times={})[0]['values']
    assert saved_r1['report_no']

    template = api.client.post(BASE + '/files/template', json=scope_body)
    assert template.status_code == 200
    tpl = decode_reports(template.data, parsed_times={})[0]['values']

    before = all_rows(case.conn)
    row2_r1_remark = dict(
        saved_r1,
        completed_quantity=None,
        actual_start=None,
        actual_end=None,
        effective_processing_hours=None,
        machine_label=None,
        operator_label=None,
        remark='先补备注',
    )
    row3_r1_over_qty = dict(
        saved_r1,
        completed_quantity=11,
        actual_start=None,
        actual_end=None,
        effective_processing_hours=None,
        machine_label=None,
        operator_label=None,
        remark=None,
    )
    row4_new_zero = dict(
        tpl,
        report_no='',
        completed_quantity=0,
        actual_start='2026-09-09T10:00:00',
        actual_end='2026-09-09T11:00:00',
        effective_processing_hours=1.0,
    )

    content = encode_reports([row2_r1_remark, row3_r1_over_qty, row4_new_zero], summaries=(), metadata=())
    preview_envelope = success(api.upload(content))
    preview = preview_envelope['data']
    assert preview['can_confirm'] is False
    assert preview['summary'] == {'total': 3, 'blank': 0, 'rejected': 1, 'changed': 0, 'unchanged': 0}
    rows_by_line = {row['row']: row for row in preview['rows']}
    assert rows_by_line[2]['result'] != 'rejected' and rows_by_line[2]['errors'] == []
    assert rows_by_line[4]['result'] != 'rejected' and rows_by_line[4]['errors'] == []
    assert rows_by_line[3]['result'] == 'rejected'
    assert len(rows_by_line[3]['errors']) == 1
    assert rows_by_line[3]['errors'][0]['row'] == 3
    assert rows_by_line[3]['errors'][0]['code'] == 'constraint_conflict'

    confirm_resp = api.client.post(BASE + '/files/confirm', json=api.confirm_body(preview_envelope))
    assert confirm_resp.status_code == 409
    assert all_rows(case.conn) == before


def _setup_merged_external_ops(case, count, *, batch_id='B_EXT', quantity=10, version=2, extra_op_ids=()):
    from datetime import datetime

    from core.infrastructure.transaction import TransactionManager
    from core.services.process.workflow_settlement import settle_part_workflows
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.operations import WorkbenchBatchOperationService
    from core.services.workbench.batch.scope import BatchFactScope

    conn = case.conn
    conn.executescript(
        f"""
        INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','External','external');
        INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier');
        INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT');
        INSERT INTO Parts(part_no,part_name,route_parsed) VALUES ('P_EXT','External Part','yes');
        INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id)
        VALUES ('G1','P_EXT',1,{count},'merged',172800000000,'S1');
        """
    )
    for seq in range(1, count + 1):
        conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,ext_group_id) "
            "VALUES ('P_EXT',?,'EXT','External','external','S1',86400000000,'G1')",
            (seq,),
        )
    conn.execute(
        "INSERT INTO Batches(batch_id,part_no,quantity) VALUES (?,'P_EXT',?)",
        (batch_id, quantity),
    )
    conn.commit()
    with TransactionManager(conn).transaction(begin_immediate=True):
        settle_part_workflows(conn, ["P_EXT"], now=datetime(2026, 9, 9))
    batch_ref = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='batch' AND entity_key=? AND active=1",
        (batch_id,),
    ).fetchone()[0]
    with TransactionManager(conn).transaction(begin_immediate=True):
        scope = BatchFactScope(
            BatchFacts(conn, material_day="2026-09-09"),
            command=True,
            mode="single_sync",
            target_ref=batch_ref,
        )
        WorkbenchBatchOperationService(conn).sync_normalized(scope, batch_ref, WorkbenchBatchOperationService.normalize_sync({}))
    op_ids = [
        row[0]
        for row in conn.execute(
            "SELECT id FROM BatchOperations WHERE batch_id=? ORDER BY seq",
            (batch_id,),
        )
    ]
    publish_official_plan(
        conn,
        version,
        [
            {
                'op_id': op_id,
                'machine_id': None,
                'operator_id': None,
                'start_time': '2026-09-09T08:00:00',
                'end_time': '2026-09-11T08:00:00',
            }
            for op_id in op_ids
        ]
        + [
            {
                'op_id': op_id,
                'machine_id': 'M1',
                'operator_id': 'O1',
                'start_time': '2026-09-09T08:00:00',
                'end_time': '2026-09-09T10:00:00',
            }
            for op_id in extra_op_ids
        ],
    )
    conn.commit()
    return op_ids


def test_file_preview_three_merged_external_ops_blames_only_surviving_divergent_member(field_api):
    api, case = field_api, field_api.case
    op_a, op_b, op_c = _setup_merged_external_ops(case, 3, quantity=10)
    reading = api.read()
    template = api.client.post(
        BASE + '/files/template',
        json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']},
    )
    assert template.status_code == 200
    tpl_by_task = {row['values']['task_ref']: row['values'] for row in decode_reports(template.data, parsed_times={})}
    tpl_a = tpl_by_task[case.task(2, op_a)]
    tpl_b = tpl_by_task[case.task(2, op_b)]
    tpl_c = tpl_by_task[case.task(2, op_c)]

    before = all_rows(case.conn)
    row2_a = dict(
        tpl_a,
        report_no='',
        completed_quantity=10,
        actual_start='2026-09-09T09:00:00',
        actual_end='2026-09-09T12:00:00',
        effective_processing_hours=None,
    )
    # 同一道工序的报工时段不能重叠：B 先报后半段 10:30–12:00（开工晚于同组），再补前半段 09:00–10:30 才与同组对齐。
    row3_b_late = dict(
        tpl_b,
        report_no='',
        completed_quantity=4,
        actual_start='2026-09-09T10:30:00',
        actual_end='2026-09-09T12:00:00',
        effective_processing_hours=None,
    )
    row4_c_divergent = dict(
        tpl_c,
        report_no='',
        completed_quantity=10,
        actual_start='2026-09-09T10:00:00',
        actual_end='2026-09-09T12:00:00',
        effective_processing_hours=None,
    )
    row5_b_align = dict(
        tpl_b,
        report_no='',
        completed_quantity=6,
        actual_start='2026-09-09T09:00:00',
        actual_end='2026-09-09T10:30:00',
        effective_processing_hours=None,
    )

    aligned_content = encode_reports([row2_a, row3_b_late, row5_b_align], summaries=(), metadata=())
    aligned_preview = success(api.upload(aligned_content))['data']
    assert aligned_preview['can_confirm'] is True
    assert aligned_preview['summary'] == {'total': 3, 'blank': 0, 'rejected': 0, 'changed': 3, 'unchanged': 0}

    full_content = encode_reports([row2_a, row3_b_late, row4_c_divergent, row5_b_align], summaries=(), metadata=())
    preview_envelope = success(api.upload(full_content))
    preview = preview_envelope['data']
    assert preview['can_confirm'] is False
    assert preview['summary'] == {'total': 4, 'blank': 0, 'rejected': 1, 'changed': 0, 'unchanged': 0}
    rows_by_line = {row['row']: row for row in preview['rows']}
    assert rows_by_line[2]['result'] != 'rejected' and rows_by_line[2]['errors'] == []
    assert rows_by_line[3]['result'] != 'rejected' and rows_by_line[3]['errors'] == []
    assert rows_by_line[5]['result'] != 'rejected' and rows_by_line[5]['errors'] == []
    assert rows_by_line[4]['result'] == 'rejected'
    assert len(rows_by_line[4]['errors']) == 1
    assert rows_by_line[4]['errors'][0]['row'] == 4
    assert rows_by_line[4]['errors'][0]['code'] == 'constraint_conflict'
    assert (
        '同组第 1 道已登记实际开工 2026-09-09 09:00:00、实际完工 2026-09-09 12:00:00'
        in rows_by_line[4]['errors'][0]['message']
    )

    confirm_resp = api.client.post(BASE + '/files/confirm', json=api.confirm_body(preview_envelope))
    assert confirm_resp.status_code == 409
    assert all_rows(case.conn) == before


def test_file_preview_65_rows_merged_external_relapse_blames_excel_row_66(field_api):
    api, case = field_api, field_api.case
    op_a, op_b = _setup_merged_external_ops(case, 2, quantity=100)
    tasks_by_ref = {task['task_ref']: task for task in api.read()['data']['tasks']}
    api.create(
        case.external_values(10, actual_start='2026-09-09T09:00:00', actual_end='2026-09-09T12:00:00'),
        tasks_by_ref[case.task(2, op_a)],
    )

    reading = api.read()
    template = api.client.post(
        BASE + '/files/template',
        json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']},
    )
    assert template.status_code == 200
    tpl_by_task = {row['values']['task_ref']: row['values'] for row in decode_reports(template.data, parsed_times={})}
    tpl_b = tpl_by_task[case.task(2, op_b)]

    before = all_rows(case.conn)
    base_late = datetime(2026, 9, 9, 9, 10, 0)
    excel_rows = []
    for index in range(65):
        if index == 39:
            start = '2026-09-09T09:00:00'
        elif index == 64:
            start = '2026-09-09T08:00:00'
        else:
            start = (base_late + timedelta(minutes=index)).isoformat()
        excel_rows.append(
            dict(
                tpl_b,
                report_no=f'BG-EXT65-{index + 1:03d}',
                completed_quantity=1,
                actual_start=start,
                actual_end=None,
                effective_processing_hours=None,
            )
        )
    content = encode_reports(excel_rows, summaries=(), metadata=())

    preview_envelope = success(api.upload(content))
    preview = preview_envelope['data']
    assert preview['can_confirm'] is False
    assert preview['summary'] == {'total': 65, 'blank': 0, 'rejected': 1, 'changed': 0, 'unchanged': 0}
    target = preview['rows'][64]
    assert target['row'] == 66
    assert target['result'] == 'rejected'
    assert len(target['errors']) == 1
    assert target['errors'][0]['row'] == 66
    assert target['errors'][0]['code'] == 'constraint_conflict'
    assert all(
        row['errors'] == [] and row['result'] != 'rejected'
        for idx, row in enumerate(preview['rows'])
        if idx != 64
    )

    confirm_resp = api.client.post(BASE + '/files/confirm', json=api.confirm_body(preview_envelope))
    assert confirm_resp.status_code == 409
    assert all_rows(case.conn) == before


def test_file_preview_5000_rows_2500_paired_reports_blames_row_2_within_budget(field_api):
    api = field_api
    reading = api.read()
    template = api.client.post(
        BASE + '/files/template',
        json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']},
    )
    assert template.status_code == 200
    template_row = decode_reports(template.data, parsed_times={})[0]['values']

    base = datetime(2026, 9, 1, 8, 0, 0)
    excel_rows = []
    for index in range(2500):
        report_no = f'BG-PAIR-{index + 1:04d}'
        start = (base + timedelta(minutes=index * 2)).isoformat()
        end = (base + timedelta(minutes=index * 2 + 1)).isoformat()
        excel_rows.append(
            dict(
                template_row,
                report_no=report_no,
                completed_quantity=11 if index == 0 else 0,
                actual_start=start,
                actual_end=None,
                effective_processing_hours=None,
            )
        )
        excel_rows.append(
            dict(
                template_row,
                report_no=report_no,
                completed_quantity=None,
                actual_start=None,
                actual_end=end,
                effective_processing_hours=0.01,
                machine_label=None,
                operator_label=None,
            )
        )
    content = encode_reports(excel_rows, summaries=(), metadata=())

    started = time.perf_counter()
    preview_envelope = success(api.upload(content))
    elapsed = time.perf_counter() - started

    preview = preview_envelope['data']
    assert elapsed < 5.0, f'5000-row paired-report preview took {elapsed:.2f}s'
    assert preview['can_confirm'] is False
    assert preview['summary'] == {'total': 5000, 'blank': 0, 'rejected': 1, 'changed': 0, 'unchanged': 0}
    target = preview['rows'][0]
    assert target['row'] == 2
    assert target['result'] == 'rejected'
    assert len(target['errors']) == 1
    assert target['errors'][0]['row'] == 2
    assert target['errors'][0]['code'] == 'constraint_conflict'
    assert all(row['errors'] == [] and row['result'] != 'rejected' for row in preview['rows'][1:])


def test_file_preview_5000_rows_two_merged_external_ops_blames_row_2_within_budget(field_api):
    api, case = field_api, field_api.case
    op_a, op_b = _setup_merged_external_ops(case, 2, quantity=10000)
    tasks_by_ref = {task['task_ref']: task for task in api.read()['data']['tasks']}
    api.create(
        case.external_values(1, actual_start='2026-09-09T09:00:00', actual_end='2026-09-09T12:00:00'),
        tasks_by_ref[case.task(2, op_a)],
    )

    reading = api.read()
    template = api.client.post(
        BASE + '/files/template',
        json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']},
    )
    assert template.status_code == 200
    tpl_by_task = {row['values']['task_ref']: row['values'] for row in decode_reports(template.data, parsed_times={})}
    tpl_a = tpl_by_task[case.task(2, op_a)]
    tpl_b = tpl_by_task[case.task(2, op_b)]

    base = datetime(2026, 9, 9, 9, 0, 0)
    excel_rows = []
    for index in range(5000):
        tpl = tpl_b if index % 2 == 0 else tpl_a
        start = '2026-09-09T08:59:00' if index == 0 else (base + timedelta(seconds=index)).isoformat()
        excel_rows.append(
            dict(
                tpl,
                report_no='',
                completed_quantity=1,
                actual_start=start,
                actual_end=None,
                effective_processing_hours=None,
            )
        )
    content = encode_reports(excel_rows, summaries=(), metadata=())

    started = time.perf_counter()
    preview_envelope = success(api.upload(content))
    elapsed = time.perf_counter() - started

    preview = preview_envelope['data']
    assert elapsed < 5.0, f'5000-row merged-external preview took {elapsed:.2f}s'
    assert preview['can_confirm'] is False
    assert preview['summary'] == {'total': 5000, 'blank': 0, 'rejected': 1, 'changed': 0, 'unchanged': 0}
    target = preview['rows'][0]
    assert target['row'] == 2
    assert target['result'] == 'rejected'
    assert len(target['errors']) == 1
    assert target['errors'][0]['row'] == 2
    assert target['errors'][0]['code'] == 'constraint_conflict'
    assert all(row['errors'] == [] and row['result'] != 'rejected' for row in preview['rows'][1:])


def test_file_preview_merged_external_message_points_to_saved_peer_instead_of_later_unsaved_row(field_api):
    api, case = field_api, field_api.case
    op_1, op_2, op_3 = _setup_merged_external_ops(case, 3, quantity=10)
    tasks_by_ref = {task['task_ref']: task for task in api.read()['data']['tasks']}
    api.create(
        case.external_values(10, actual_start='2026-09-09T09:00:00', actual_end='2026-09-09T12:00:00'),
        tasks_by_ref[case.task(2, op_2)],
    )

    reading = api.read()
    template = api.client.post(
        BASE + '/files/template',
        json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']},
    )
    assert template.status_code == 200
    tpl_by_task = {row['values']['task_ref']: row['values'] for row in decode_reports(template.data, parsed_times={})}
    tpl_1 = tpl_by_task[case.task(2, op_1)]
    tpl_3 = tpl_by_task[case.task(2, op_3)]

    before = all_rows(case.conn)
    row2_op3 = dict(
        tpl_3,
        report_no='',
        completed_quantity=10,
        actual_start='2026-09-09T10:00:00',
        actual_end='2026-09-09T12:00:00',
        effective_processing_hours=None,
    )
    row3_op1 = dict(
        tpl_1,
        report_no='',
        completed_quantity=10,
        actual_start='2026-09-09T08:00:00',
        actual_end='2026-09-09T12:00:00',
        effective_processing_hours=None,
    )
    content = encode_reports([row2_op3, row3_op1], summaries=(), metadata=())

    preview_envelope = success(api.upload(content))
    preview = preview_envelope['data']
    assert preview['can_confirm'] is False
    assert preview['summary'] == {'total': 2, 'blank': 0, 'rejected': 1, 'changed': 0, 'unchanged': 0}
    rows_by_line = {row['row']: row for row in preview['rows']}
    assert rows_by_line[2]['result'] == 'rejected'
    assert len(rows_by_line[2]['errors']) == 1
    assert rows_by_line[2]['errors'][0]['row'] == 2
    assert rows_by_line[2]['errors'][0]['code'] == 'constraint_conflict'
    assert (
        '同组第 2 道已登记实际开工 2026-09-09 09:00:00、实际完工 2026-09-09 12:00:00'
        in rows_by_line[2]['errors'][0]['message']
    )
    assert '同组第 1 道' not in rows_by_line[2]['errors'][0]['message']
    assert rows_by_line[3]['result'] != 'rejected'
    assert rows_by_line[3]['errors'] == []

    confirm_resp = api.client.post(BASE + '/files/confirm', json=api.confirm_body(preview_envelope))
    assert confirm_resp.status_code == 409
    assert all_rows(case.conn) == before


def test_file_preview_merged_external_tie_prefers_saved_peer_even_with_trailing_remark_supplement(field_api):
    api, case = field_api, field_api.case
    op_1, op_2, op_3 = _setup_merged_external_ops(case, 3, quantity=10)
    tasks_by_ref = {task['task_ref']: task for task in api.read()['data']['tasks']}
    api.create(
        case.external_values(10, actual_start='2026-09-09T09:00:00', actual_end='2026-09-09T12:00:00'),
        tasks_by_ref[case.task(2, op_2)],
    )

    reading = api.read()
    template = api.client.post(
        BASE + '/files/template',
        json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']},
    )
    assert template.status_code == 200
    tpl_by_task = {row['values']['task_ref']: row['values'] for row in decode_reports(template.data, parsed_times={})}
    tpl_1 = tpl_by_task[case.task(2, op_1)]
    tpl_3 = tpl_by_task[case.task(2, op_3)]

    exported = api.client.post(
        BASE + '/files/export',
        json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']},
    )
    assert exported.status_code == 200
    saved_op2_row = decode_reports(exported.data, parsed_times={})[0]['values']
    assert saved_op2_row['report_no'] and saved_op2_row['task_ref'] == case.task(2, op_2)

    before = all_rows(case.conn)
    row2_op1 = dict(
        tpl_1,
        report_no='',
        completed_quantity=10,
        actual_start='2026-09-09T09:00:00',
        actual_end='2026-09-09T12:00:00',
        effective_processing_hours=None,
    )
    row3_op3 = dict(
        tpl_3,
        report_no='',
        completed_quantity=10,
        actual_start='2026-09-09T10:00:00',
        actual_end='2026-09-09T12:00:00',
        effective_processing_hours=None,
    )
    row4_op2_remark = dict(saved_op2_row, remark='补第2道纯备注')
    content = encode_reports([row2_op1, row3_op3, row4_op2_remark], summaries=(), metadata=())

    preview_envelope = success(api.upload(content))
    preview = preview_envelope['data']
    assert preview['can_confirm'] is False
    assert preview['summary'] == {'total': 3, 'blank': 0, 'rejected': 1, 'changed': 0, 'unchanged': 0}
    rows_by_line = {row['row']: row for row in preview['rows']}
    assert rows_by_line[2]['result'] != 'rejected'
    assert rows_by_line[2]['errors'] == []
    assert rows_by_line[3]['result'] == 'rejected'
    assert len(rows_by_line[3]['errors']) == 1
    assert rows_by_line[3]['errors'][0]['row'] == 3
    assert rows_by_line[3]['errors'][0]['code'] == 'constraint_conflict'
    assert (
        '同组第 2 道已登记实际开工 2026-09-09 09:00:00、实际完工 2026-09-09 12:00:00'
        in rows_by_line[3]['errors'][0]['message']
    )
    assert '同组第 1 道' not in rows_by_line[3]['errors'][0]['message']
    assert rows_by_line[4]['result'] != 'rejected'
    assert rows_by_line[4]['errors'] == []

    confirm_resp = api.client.post(BASE + '/files/confirm', json=api.confirm_body(preview_envelope))
    assert confirm_resp.status_code == 409
    assert all_rows(case.conn) == before


def test_file_preview_2000_merged_external_ops_linear_memory_and_conflict_attribution(field_api):
    api, case = field_api, field_api.case
    op_ids = _setup_merged_external_ops(case, 2000, quantity=10)
    task_ref_by_op_id = dict(
        case.conn.execute("SELECT op_id, task_ref FROM Schedule WHERE version=2").fetchall()
    )

    reading = api.read()
    template = api.client.post(
        BASE + '/files/template',
        json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']},
    )
    assert template.status_code == 200
    tpl_by_task = {row['values']['task_ref']: row['values'] for row in decode_reports(template.data, parsed_times={})}
    ordered_templates = [tpl_by_task[task_ref_by_op_id[op_id]] for op_id in op_ids]

    aligned_rows = [
        dict(
            tpl,
            report_no='',
            completed_quantity=10,
            actual_start='2026-09-09T08:00:00',
            actual_end='2026-09-11T08:00:00',
            effective_processing_hours=None,
        )
        for tpl in ordered_templates
    ]
    aligned_content = encode_reports(aligned_rows, summaries=(), metadata=())

    tracemalloc.start()
    try:
        started = time.perf_counter()
        aligned_envelope = success(api.upload(aligned_content))
        aligned_elapsed = time.perf_counter() - started
        _, aligned_peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    aligned_preview = aligned_envelope['data']
    assert aligned_elapsed < 5.0, f'2000-op aligned preview took {aligned_elapsed:.2f}s'
    assert aligned_peak < 45 * 1024 * 1024, f'2000-op aligned preview peak {aligned_peak / (1024 * 1024):.1f} MiB'
    assert aligned_preview['can_confirm'] is True
    assert aligned_preview['summary'] == {'total': 2000, 'blank': 0, 'rejected': 0, 'changed': 2000, 'unchanged': 0}

    divergent_rows = [
        dict(
            tpl,
            report_no='',
            completed_quantity=10,
            actual_start='2026-09-09T08:00:00' if idx < 1000 else '2026-09-09T09:00:00',
            actual_end='2026-09-11T08:00:00' if idx < 1000 else '2026-09-11T09:00:00',
            effective_processing_hours=None,
        )
        for idx, tpl in enumerate(ordered_templates)
    ]
    divergent_content = encode_reports(divergent_rows, summaries=(), metadata=())

    before = all_rows(case.conn)
    tracemalloc.start()
    try:
        started = time.perf_counter()
        divergent_envelope = success(api.upload(divergent_content))
        divergent_elapsed = time.perf_counter() - started
        _, divergent_peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    divergent_preview = divergent_envelope['data']
    assert divergent_elapsed < 5.0, f'2000-op divergent preview took {divergent_elapsed:.2f}s'
    assert divergent_peak < 45 * 1024 * 1024, (
        f'2000-op divergent preview peak {divergent_peak / (1024 * 1024):.1f} MiB'
    )
    assert divergent_preview['can_confirm'] is False
    assert divergent_preview['summary'] == {'total': 2000, 'blank': 0, 'rejected': 1, 'changed': 0, 'unchanged': 0}
    target = divergent_preview['rows'][1000]
    assert target['row'] == 1002
    assert target['result'] == 'rejected'
    assert len(target['errors']) == 1
    assert target['errors'][0]['row'] == 1002
    assert target['errors'][0]['code'] == 'constraint_conflict'
    assert '同组第 1 道' in target['errors'][0]['message']
    assert all(
        row['errors'] == [] and row['result'] != 'rejected'
        for idx, row in enumerate(divergent_preview['rows'])
        if idx != 1000
    )

    confirm_resp = api.client.post(BASE + '/files/confirm', json=api.confirm_body(divergent_envelope))
    assert confirm_resp.status_code == 409
    assert all_rows(case.conn) == before


def _file_rows(api, reading, kind):
    """``kind`` 为 template 或 export：按当前读取范围下载的模板行或已存报工行。"""
    response = api.client.post(
        BASE + '/files/' + kind,
        json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']},
    )
    assert response.status_code == 200
    return [row['values'] for row in decode_reports(response.data, parsed_times={})]


SERIAL_BASE = datetime(2026, 9, 1, 8, 0, 0)


def _setup_serial_route(case, count):
    """批次 B_SER 的 ``count`` 道普通串行工序，第 i 道在 v2 正式计划里排在第 i 分钟。"""
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B_SER','P1',10)")
    op_ids = [case.op(f'S{seq:04d}', seq=seq, batch='B_SER') for seq in range(1, count + 1)]
    _publish_timed(case, 2, [(op_id, (SERIAL_BASE + timedelta(minutes=index)).isoformat(),
                              (SERIAL_BASE + timedelta(minutes=index + 1)).isoformat())
                             for index, op_id in enumerate(op_ids)])
    return op_ids


def _serial_completion_rows(api, case, op_ids, *, second_start=None):
    """每道一行完工：第 i 道占第 i 分钟，首尾相接；``second_start`` 只改第 2 道的开工。"""
    reading = api.read()
    task_ref_by_op_id = dict(case.conn.execute("SELECT op_id, task_ref FROM Schedule WHERE version=2").fetchall())
    tpl_by_task = {row['task_ref']: row for row in _file_rows(api, reading, 'template')}
    rows = []
    for index, op_id in enumerate(op_ids):
        start = SERIAL_BASE + timedelta(minutes=index)
        if index == 1 and second_start is not None:
            start = second_start
        rows.append(
            dict(
                tpl_by_task[task_ref_by_op_id[op_id]],
                report_no='',
                completed_quantity=10,
                actual_start=start.isoformat(),
                actual_end=(SERIAL_BASE + timedelta(minutes=index + 1)).isoformat(),
                effective_processing_hours=0.01,
                machine_label='M1',
                operator_label='O1',
            )
        )
    return reading, rows


def test_file_preview_2000_serial_operations_legal_completion_within_memory_and_time_budget(field_api):
    api, case = field_api, field_api.case
    op_ids = _setup_serial_route(case, 2000)
    reading, rows = _serial_completion_rows(api, case, op_ids)
    content = encode_reports(rows, summaries=(), metadata=())

    tracemalloc.start()
    try:
        started = time.perf_counter()
        envelope = success(api.upload(content))
        elapsed = time.perf_counter() - started
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    preview = envelope['data']
    assert elapsed < 2.5, f'2000-op serial preview took {elapsed:.2f}s'
    assert peak < 45 * 1024 * 1024, f'2000-op serial preview peak {peak / (1024 * 1024):.1f} MiB'
    assert preview['can_confirm'] is True
    assert preview['summary'] == {'total': 2000, 'blank': 0, 'rejected': 0, 'changed': 2000, 'unchanged': 0}
    assert all(row['errors'] == [] and row['result'] == 'create' for row in preview['rows'])


def test_file_preview_1000_serial_operations_blames_only_second_operation_overlapping_first(field_api):
    api, case = field_api, field_api.case
    op_ids = _setup_serial_route(case, 1000)
    reading, rows = _serial_completion_rows(api, case, op_ids, second_start=SERIAL_BASE + timedelta(seconds=30))
    content = encode_reports(rows, summaries=(), metadata=())

    before = all_rows(case.conn)
    tracemalloc.start()
    try:
        started = time.perf_counter()
        envelope = success(api.upload(content))
        elapsed = time.perf_counter() - started
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    preview = envelope['data']
    assert elapsed < 2.5, f'1000-op serial overlap preview took {elapsed:.2f}s'
    assert peak < 45 * 1024 * 1024, f'1000-op serial overlap preview peak {peak / (1024 * 1024):.1f} MiB'
    assert preview['can_confirm'] is False
    assert preview['summary'] == {'total': 1000, 'blank': 0, 'rejected': 1, 'changed': 0, 'unchanged': 0}
    target = preview['rows'][1]
    assert target['row'] == 3
    assert target['result'] == 'rejected'
    assert len(target['errors']) == 1
    assert target['errors'][0]['row'] == 3
    assert target['errors'][0]['code'] == 'constraint_conflict'
    assert [(item['code'], item['operation_code']) for item in target['errors'][0]['conflicts']] == [
        ('upstream_time_conflict', 'S0001')
    ]
    assert all(
        row['errors'] == [] and row['result'] != 'rejected'
        for idx, row in enumerate(preview['rows'])
        if idx != 1
    )

    confirm_resp = api.client.post(BASE + '/files/confirm', json=api.confirm_body(envelope))
    assert confirm_resp.status_code == 409
    assert all_rows(case.conn) == before


def test_file_errors_csv_lists_1200_downstream_time_conflicts_one_line_each_in_linear_time(field_api):
    """问题清单是带 BOM 的 CSV“报工导入问题.csv”：一条报工冲突关联几道后道工序，就按工序、分件、版本各展开一行。"""
    api, case = field_api, field_api.case
    op_ids = _setup_serial_route(case, 1201)
    reading, rows = _serial_completion_rows(api, case, op_ids)
    seed = success(api.upload(encode_reports(rows[1:], summaries=(), metadata=())))
    assert seed['data']['can_confirm'] is True
    assert success(api.client.post(BASE + '/files/confirm', json=api.confirm_body(seed)))['result'] == 'committed'

    # 后道 1200 道都已完工；首道补报的完工晚于全部后道开工，一行报工带出 1200 条后道时间冲突。
    late_first = dict(rows[0], actual_end=(SERIAL_BASE + timedelta(minutes=1201)).isoformat())
    preview = success(api.upload(encode_reports([late_first], summaries=(), metadata=())))['data']
    assert preview['can_confirm'] is False
    [error] = preview['rows'][0]['errors']
    assert error['row'] == 2 and error['code'] == 'constraint_conflict'
    conflicts = error['conflicts']
    assert [item['code'] for item in conflicts] == ['downstream_time_conflict'] * 1200

    started = time.perf_counter()
    response = api.client.get(BASE + '/files/errors', query_string={'preview_ref': preview['preview_ref']})
    elapsed = time.perf_counter() - started
    assert response.status_code == 200
    assert elapsed < 1.0, f'1200-conflict issue download took {elapsed:.2f}s'
    assert response.mimetype == 'text/csv' and response.headers['X-Workbench-Row-Count'] == '1200'
    _, options = parse_options_header(response.headers['Content-Disposition'])
    assert options['filename'] == '报工导入问题.csv'
    assert response.data.startswith(codecs.BOM_UTF8)
    lines = list(csv.reader(StringIO(response.data.decode('utf-8-sig'))))
    assert lines[0] == ['Excel 行号', '编号', '处理结果', '问题说明',
                        '关联批次', '关联工序', '分件', '正式计划版本', '计划开始', '计划结束', '冲突说明']
    assert len(lines) == 1 + len(conflicts)
    for line, item in zip(lines[1:], conflicts):
        plan = item['plan']
        # 预检接口照原值交出计划起止；问题清单给人看，工厂本地时刻写成空格写法。空单号行的编号格留空。
        assert 'T' in plan['start'] and 'T' in plan['end']
        assert line == ['2', '', '拒绝', error['message'], 'B_SER', item['operation_label'], '', '2',
                        plan['start'].replace('T', ' '), plan['end'].replace('T', ' '), item['message']]


def test_file_preview_2000_merged_external_ops_with_3001_new_rows_blames_row_2_within_budget(field_api):
    api, case = field_api, field_api.case
    op_ids = _setup_merged_external_ops(case, 2000, quantity=10)
    task_ref_by_op_id = dict(case.conn.execute("SELECT op_id, task_ref FROM Schedule WHERE version=2").fetchall())

    # 批前每道一条只报了开工的部分报工，走生产的文件导入登记。
    reading = api.read()
    tpl_by_task = {row['task_ref']: row for row in _file_rows(api, reading, 'template')}
    seed_rows = [
        dict(
            tpl_by_task[task_ref_by_op_id[op_id]],
            report_no='',
            completed_quantity=1,
            actual_start='2026-09-09T09:00:00',
            actual_end=None,
            effective_processing_hours=None,
        )
        for op_id in op_ids
    ]
    seed_envelope = success(api.upload(encode_reports(seed_rows, summaries=(), metadata=())))
    assert seed_envelope['data']['can_confirm'] is True
    assert success(api.client.post(BASE + '/files/confirm', json=api.confirm_body(seed_envelope)))['result'] == 'committed'

    reading = api.read()
    saved_by_task = {row['task_ref']: row for row in _file_rows(api, reading, 'export')}
    assert len(saved_by_task) == 2000
    first_saved = saved_by_task[task_ref_by_op_id[op_ids[0]]]
    late_start = datetime(2026, 9, 9, 9, 0, 0)
    new_first_rows = [
        dict(
            first_saved,
            report_no='',
            completed_quantity=0,
            actual_start='2026-09-09T08:00:00' if index == 0 else (late_start + timedelta(seconds=index)).isoformat(),
            actual_end=None,
            effective_processing_hours=None,
            remark='',
        )
        for index in range(3001)
    ]
    remark_rows = [dict(saved_by_task[task_ref_by_op_id[op_id]], remark='补备注') for op_id in op_ids[1:]]
    content = encode_reports(new_first_rows + remark_rows, summaries=(), metadata=())

    before = all_rows(case.conn)
    started = time.perf_counter()
    envelope = success(api.upload(content))
    elapsed = time.perf_counter() - started

    preview = envelope['data']
    assert elapsed < 3.0, f'2000-op merged-external 5000-row preview took {elapsed:.2f}s'
    assert preview['can_confirm'] is False
    assert preview['summary'] == {'total': 5000, 'blank': 0, 'rejected': 1, 'changed': 0, 'unchanged': 0}
    target = preview['rows'][0]
    assert target['row'] == 2
    assert target['result'] == 'rejected'
    assert len(target['errors']) == 1
    assert target['errors'][0]['row'] == 2
    assert target['errors'][0]['code'] == 'constraint_conflict'
    assert '同组第 2 道已登记实际开工 2026-09-09 09:00:00、实际完工 未填' in target['errors'][0]['message']
    assert all(row['errors'] == [] and row['result'] != 'rejected' for row in preview['rows'][1:])

    confirm_resp = api.client.post(BASE + '/files/confirm', json=api.confirm_body(envelope))
    assert confirm_resp.status_code == 409
    assert all_rows(case.conn) == before


def test_file_preview_merged_external_late_member_value_does_not_jump_ahead_of_other_operation_over_quantity(
    field_api,
):
    api, case = field_api, field_api.case
    op_a, op_b = _setup_merged_external_ops(case, 2, quantity=10, extra_op_ids=(case.op_id,))
    tasks_by_ref = {task['task_ref']: task for task in api.read()['data']['tasks']}
    api.create(
        case.external_values(10, actual_start='2026-09-09T09:00:00', actual_end='2026-09-09T12:00:00'),
        tasks_by_ref[case.task(2, op_a)],
    )

    reading = api.read()
    tpl_by_task = {row['task_ref']: row for row in _file_rows(api, reading, 'template')}
    saved_a = next(row for row in _file_rows(api, reading, 'export') if row['task_ref'] == case.task(2, op_a))
    tpl_b, tpl_z = tpl_by_task[case.task(2, op_b)], tpl_by_task[case.task(2, case.op_id)]

    def content(z_quantity, rest_start):
        row2_b_partial = dict(
            tpl_b,
            report_no='',
            completed_quantity=4,
            actual_start='2026-09-09T10:00:00',
            actual_end='2026-09-09T12:00:00',
            effective_processing_hours=None,
        )
        row3_z = dict(
            tpl_z,
            report_no='',
            completed_quantity=z_quantity,
            actual_start='2026-09-09T08:00:00',
            actual_end='2026-09-09T10:00:00',
            effective_processing_hours=1.5,
        )
        row4_a_remark = dict(saved_a, remark='补A备注')
        # 同一道工序的报工时段不能重叠：B 的其余 6 件补在 10:00 之前，开工早于还是等于同组决定对不对齐。
        row5_b_rest = dict(
            tpl_b,
            report_no='',
            completed_quantity=6,
            actual_start=rest_start,
            actual_end='2026-09-09T10:00:00',
            effective_processing_hours=None,
        )
        return encode_reports([row2_b_partial, row3_z, row4_a_remark, row5_b_rest], summaries=(), metadata=())

    before = all_rows(case.conn)
    envelope = success(api.upload(content(11, '2026-09-09T09:30:00')))
    preview = envelope['data']
    assert preview['can_confirm'] is False
    assert preview['summary'] == {'total': 4, 'blank': 0, 'rejected': 1, 'changed': 0, 'unchanged': 0}
    rows_by_line = {row['row']: row for row in preview['rows']}
    for line in (2, 4, 5):
        assert rows_by_line[line]['result'] != 'rejected' and rows_by_line[line]['errors'] == []
    assert rows_by_line[3]['result'] == 'rejected'
    assert len(rows_by_line[3]['errors']) == 1
    assert rows_by_line[3]['errors'][0]['row'] == 3
    assert rows_by_line[3]['errors'][0]['code'] == 'constraint_conflict'
    assert rows_by_line[3]['errors'][0]['conflicts'] == []

    confirm_resp = api.client.post(BASE + '/files/confirm', json=api.confirm_body(envelope))
    assert confirm_resp.status_code == 409
    assert all_rows(case.conn) == before

    aligned = success(api.upload(content(5, '2026-09-09T09:00:00')))
    assert aligned['data']['can_confirm'] is True
    assert aligned['data']['summary'] == {'total': 4, 'blank': 0, 'rejected': 0, 'changed': 4, 'unchanged': 0}


def test_file_preview_split_merged_group_blames_changed_member_before_other_operation_over_quantity(field_api):
    api, case = field_api, field_api.case
    op_a, op_b, op_c = _setup_merged_external_ops(case, 3, quantity=10, extra_op_ids=(case.op_id,))
    tasks_by_ref = {task['task_ref']: task for task in api.read()['data']['tasks']}
    # 外协报工完整只看起止与数量：B 只缺完工时间，仍未完工。
    for op_id, end in ((op_a, '2026-09-09T11:00:00'), (op_c, '2026-09-09T11:00:00'), (op_b, None)):
        api.create(
            case.external_values(10, actual_start='2026-09-09T08:00:00', actual_end=end),
            tasks_by_ref[case.task(2, op_id)],
        )
    # 整组先挪一道：C 单独更正开工到 10:00，原本一致的 A、B 暂不跟着改，组从此分裂。
    report_c = api.detail(tasks_by_ref[case.task(2, op_c)])['execution']['reports'][0]
    success(api.client.post(
        BASE + '/reports/' + report_c['report_ref'] + '/correct',
        json=api.body(
            report_c['write_context'],
            {
                'original_revision_ref': report_c['revision_ref'],
                'reason': '整组先挪一道',
                'actual_start': '2026-09-09T10:00:00',
            },
        ),
    ))

    reading = api.read()
    tpl_by_task = {row['task_ref']: row for row in _file_rows(api, reading, 'template')}
    saved_b = next(row for row in _file_rows(api, reading, 'export') if row['task_ref'] == case.task(2, op_b))
    assert saved_b['actual_end'] is None
    row2_b_finish = dict(saved_b, actual_end='2026-09-09T11:00:00')
    row3_z_over = dict(
        tpl_by_task[case.task(2, case.op_id)],
        report_no='',
        completed_quantity=11,
        actual_start='2026-09-09T08:00:00',
        actual_end='2026-09-09T10:00:00',
        effective_processing_hours=1.5,
    )
    row4_b_zero = dict(
        tpl_by_task[case.task(2, op_b)],
        report_no='',
        completed_quantity=0,
        actual_start='2026-09-09T11:00:00',
        actual_end='2026-09-09T12:00:00',
        effective_processing_hours=None,
    )
    content = encode_reports([row2_b_finish, row3_z_over, row4_b_zero], summaries=(), metadata=())

    before = all_rows(case.conn)
    envelope = success(api.upload(content))
    preview = envelope['data']
    assert preview['can_confirm'] is False
    assert preview['summary'] == {'total': 3, 'blank': 0, 'rejected': 1, 'changed': 0, 'unchanged': 0}
    rows_by_line = {row['row']: row for row in preview['rows']}
    for line in (3, 4):
        assert rows_by_line[line]['result'] != 'rejected' and rows_by_line[line]['errors'] == []
    assert rows_by_line[2]['result'] == 'rejected'
    assert len(rows_by_line[2]['errors']) == 1
    assert rows_by_line[2]['errors'][0]['row'] == 2
    assert rows_by_line[2]['errors'][0]['code'] == 'constraint_conflict'
    assert (
        '同组第 3 道已登记实际开工 2026-09-09 10:00:00、实际完工 2026-09-09 11:00:00'
        in rows_by_line[2]['errors'][0]['message']
    )

    confirm_resp = api.client.post(BASE + '/files/confirm', json=api.confirm_body(envelope))
    assert confirm_resp.status_code == 409
    assert all_rows(case.conn) == before


_TIME_FIELDS = ('actual_end', 'actual_start')


def _filled_template(api, reading, field, value, number_format=None, *, epoch=WINDOWS_EPOCH, iso_dates=False):
    """模板第 2 行填成一条完整的新报工，再把 ``field`` 这一格换成 ``value``，需要时设上数字格式。

    ``epoch`` 是工作簿的日期纪元（1900 或 1904）；``iso_dates`` 为真时日期时间写成原生 ``<c t="d">`` 格。
    """
    template = api.client.post(BASE + '/files/template',
                               json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']})
    assert template.status_code == 200
    book = load_workbook(BytesIO(template.data))
    book.epoch, book.iso_dates = epoch, iso_dates
    sheet = book.worksheets[0]
    for column, filled in ((4, 2), (5, '2026-09-12 20:00'), (6, '2026-09-13 08:30'), (7, 1.5)):
        sheet.cell(2, column, filled)
    cell = sheet.cell(2, FIELDS.index(field) + 1, value)
    if number_format is not None:
        cell.number_format = number_format
    content = BytesIO()
    book.save(content)
    book.close()
    return content.getvalue()


# 纯日期按开工在前、完工在后填：拒绝只能来自时间格式本身，不会被“完工早于开工”顶替。
_DATE_ONLY = {'actual_start': '2026-09-09', 'actual_end': '2026-09-10'}


@pytest.mark.parametrize('field', _TIME_FIELDS)
def test_form_report_rejects_date_only_actual_time(field_api, field):
    api, case = field_api, field_api.case
    task = api.task()
    before = all_rows(case.conn)
    response = api.client.post(BASE + '/tasks/' + task['task_ref'] + '/reports', json=api.body(
        task['execution']['write_context'], case.values(2, **{field: _DATE_ONLY[field]})))
    assert response.status_code == 422
    error = response.get_json()['error']
    message = '实际时间格式不对，请按 2026-09-13 08:30:00 这样填写。'
    assert (error['code'], error['message']) == ('invalid_input', message)
    assert error['fields'] == [{'path': field, 'message': message}]
    assert all_rows(case.conn) == before


def _assert_cell_rejected(api, envelope, field, message, before):
    preview = envelope['data']
    assert preview['can_confirm'] is False
    assert [row['result'] for row in preview['rows']] == ['rejected']
    errors = preview['rows'][0]['errors']
    assert [(error['row'], error['field']) for error in errors] == [(2, field)]
    assert message in errors[0]['message']
    assert api.client.post(BASE + '/files/confirm', json=api.confirm_body(envelope)).status_code == 409
    assert all_rows(api.case.conn) == before
    assert api.task()['execution']['reports'] == []


def _confirmed_report(api, reading, content):
    envelope = success(api.upload(content))
    assert envelope['data']['can_confirm'] is True
    confirmed = success(api.client.post(BASE + '/files/confirm', json=api.confirm_body(envelope)))
    assert confirmed['result'] == 'committed'
    [report] = api.task()['execution']['reports']
    return report


_NO_TIME = '实际时间请按 2026-09-13 08:30 这样填'
_DATE_WITHOUT_TIME = '实际时间不能只有日期'


@pytest.mark.parametrize('field', _TIME_FIELDS)
@pytest.mark.parametrize('value, number_format, message', [
    ('2026-09-13', None, _NO_TIME),
    (date(2026, 9, 13), 'yyyy-mm-dd', _DATE_WITHOUT_TIME),
    (datetime(2026, 9, 13, 0, 37), 'yyyy-mm-dd', _DATE_WITHOUT_TIME),
    (datetime(2026, 9, 13, 0, 37), 'hh yyyy-mm-dd', _NO_TIME),
    (datetime(2026, 9, 13, 0, 37), 'yyyy-dd hh:mm', _NO_TIME),
    (datetime(2026, 9, 13, 0, 37), 'yyyy-mm-dddd hh:mm', _NO_TIME),
    (10, 'General', _NO_TIME),
], ids=['text', 'native-date', 'hidden-minutes-date-format', 'hour-without-minute', 'day-without-month',
        'weekday-without-day', 'general-number'])
def test_file_preview_rejects_actual_time_cell_without_hours_and_minutes(field_api, field, value, number_format, message):
    """格子在 Excel 里看不到年月日和时分（只显示日期、mm 落成月、dddd 只显示星期、General 数字），
    都和文本格、表单一样不算填了时分；隐藏在日期格式后面的分钟也不算。"""
    api = field_api
    reading = api.read()
    before = all_rows(api.case.conn)
    envelope = success(api.upload(_filled_template(api, reading, field, value, number_format)))
    _assert_cell_rejected(api, envelope, field, message, before)


@pytest.mark.parametrize('field', _TIME_FIELDS)
def test_file_import_keeps_explicit_midnight_in_datetime_formatted_cell(field_api, field):
    api = field_api
    reading = api.read()
    content = _filled_template(api, reading, field, datetime(2026, 9, 13, 0, 0), 'yyyy-mm-dd hh:mm')
    assert _confirmed_report(api, reading, content)[field] == '2026-09-13T00:00:00'


_CONDITIONAL_FORMAT = '[=0]"-";yyyy-mm-dd hh:mm'


def test_file_import_reads_conditional_multi_section_datetime_format(field_api):
    """openpyxl 只看第一段格式，这种格子读出来还是数字；按实际生效那一段格式认时间，0 落在只显示横线的那段。"""
    api = field_api
    reading = api.read()
    before = all_rows(api.case.conn)
    zero = success(api.upload(_filled_template(api, reading, 'actual_end', 0, _CONDITIONAL_FORMAT)))
    _assert_cell_rejected(api, zero, 'actual_end', _NO_TIME, before)
    content = _filled_template(api, reading, 'actual_end', datetime(2026, 9, 13, 12, 34), _CONDITIONAL_FORMAT)
    assert _confirmed_report(api, reading, content)['actual_end'] == '2026-09-13T12:34:00'


def _with_native_iso_cell(content, field, text):
    """把第 2 行的时间格换成 Excel 原生 ISO 日期时间格 <c t="d">，其余文件内容原样保留。"""
    ref = get_column_letter(FIELDS.index(field) + 1) + '2'
    output = BytesIO()
    with ZipFile(BytesIO(content)) as source, ZipFile(output, 'w') as target:
        for item in source.infolist():
            data = source.read(item.filename)
            if item.filename == 'xl/worksheets/sheet1.xml':
                cell = f'<c r="{ref}" t="d"><v>{text}</v></c>'.encode()
                data, count = re.subn(b'<c r="' + ref.encode() + b'"[^>]*>.*?</c>', cell, data)
                assert count == 1
            target.writestr(item, data)
    return output.getvalue()


@pytest.mark.parametrize('field', _TIME_FIELDS)
@pytest.mark.parametrize('text, message', [
    ('2026-09-13', _DATE_WITHOUT_TIME),
    ('2026-09-13T00:37:00Z', _NO_TIME),
    ('2026-09-13T00:37:00+08:00', _NO_TIME),
], ids=['date-only', 'utc', 'offset'])
def test_file_preview_rejects_native_iso_cell_without_local_time(field_api, field, text, message):
    """openpyxl 读 <c t="d"> 只认前缀，会悄悄丢掉 Z、+08:00；按原文核对，工厂本地时间不带时区。"""
    api = field_api
    reading = api.read()
    before = all_rows(api.case.conn)
    content = _with_native_iso_cell(_filled_template(api, reading, field, '2026-09-13 00:00'), field, text)
    _assert_cell_rejected(api, success(api.upload(content)), field, message, before)


@pytest.mark.parametrize('field', _TIME_FIELDS)
def test_file_import_keeps_native_iso_local_time_cell(field_api, field):
    api = field_api
    reading = api.read()
    content = _with_native_iso_cell(_filled_template(api, reading, field, '2026-09-13 00:00'), field,
                                    '2026-09-13T00:37:00')
    assert _confirmed_report(api, reading, content)[field] == '2026-09-13T00:37:00'


def test_template_replay_keeps_saved_report_without_resources_unchanged(field_api):
    """分次报工模板带出的未补齐报工保持真实已存的空设备人员；原样回导不能拿计划资源把它补齐判完工。"""
    api, case = field_api, field_api.case
    api.create(case.values(10, actual_machine_ref=None, actual_operator_ref=None))
    execution = api.task()['execution']
    assert execution['execution_state'] == 'partial'
    [saved] = execution['reports']
    reading = api.read()
    template = api.client.post(BASE + '/files/template',
                               json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']})
    assert template.status_code == 200
    [row] = [item['values'] for item in decode_reports(template.data, parsed_times={})]
    assert row['report_no'] == saved['report_no']
    assert (row['machine_label'], row['operator_label']) == ('', '')
    before = all_rows(case.conn)
    untouched = success(api.upload(template.data))
    assert [item['result'] for item in untouched['data']['rows']] == ['unchanged']
    assert untouched['data']['can_confirm'] is True
    assert untouched['data']['summary'] == {'total': 1, 'blank': 0, 'rejected': 0, 'changed': 0, 'unchanged': 1}
    assert success(api.client.post(BASE + '/files/confirm', json=api.confirm_body(untouched)))['result'] == 'unchanged'
    # 空操作只留下这次确认请求的回执，其余各表逐行不动。
    after = all_rows(case.conn)
    receipts = 'WorkbenchCommandReceipts'
    assert len(after[receipts]) == len(before[receipts]) + 1
    assert {**after, receipts: None} == {**before, receipts: None}
    execution = api.task()['execution']
    assert execution['execution_state'] == 'partial'
    [kept] = execution['reports']
    assert kept['revision_count'] == 1 and (kept['actual_machine_ref'], kept['actual_operator_ref']) == (None, None)
    reading = api.read()
    # 同一道工序的报工时段不能重叠，新的零数量报工接在已存那条 08:00–10:00 之后。
    zero_qty_row = dict(row, report_no='', completed_quantity=0, actual_start='2026-09-09T10:00:00',
                        actual_end='2026-09-09T12:00:00', machine_label='M1', operator_label='O1')
    envelope = success(api.upload(encode_reports([row, zero_qty_row], summaries=(), metadata=())))
    assert [item['result'] for item in envelope['data']['rows']] == ['unchanged', 'create']
    assert success(api.client.post(BASE + '/files/confirm', json=api.confirm_body(envelope)))['result'] == 'committed'
    execution = api.task()['execution']
    assert execution['execution_state'] == 'partial'
    kept = next(report for report in execution['reports'] if report['report_no'] == saved['report_no'])
    assert len(execution['reports']) == 2 and kept['revision_count'] == 1
    assert (kept['actual_machine_ref'], kept['actual_operator_ref']) == (None, None)


def test_two_blank_number_rows_cannot_silently_merge_into_one_saved_import(field_api):
    """两行空单号同内容、库里只有一条同内容的旧导入报工：预检两行都拒，填上原单号后另一行才是新报工。
    报工不填完工时间，同内容的两条才不会因同一道工序的报工时段重叠被拒。"""
    api, case = field_api, field_api.case
    reading = api.read()
    [template] = _file_rows(api, reading, 'template')
    row = dict(template, report_no='', completed_quantity=1, actual_start='2026-09-09T08:00:00',
               actual_end=None, effective_processing_hours=1.0)
    first = _confirmed_report(api, reading, encode_reports([row], summaries=(), metadata=()))
    reading = api.read()
    before = all_rows(case.conn)
    envelope = success(api.upload(encode_reports([row, row], summaries=(), metadata=())))
    preview = envelope['data']
    assert preview['can_confirm'] is False and [item['result'] for item in preview['rows']] == ['rejected', 'rejected']
    assert [[error['message'] for error in item['errors']] for item in preview['rows']] == [
        ['内容相同的导入报工无法唯一对应，请填写原报工编号。']] * 2
    assert api.client.post(BASE + '/files/confirm', json=api.confirm_body(envelope)).status_code == 409
    assert all_rows(case.conn) == before
    assert api.task()['execution']['known_completed_quantity'] == 1
    named = dict(row, report_no=first['report_no'])
    envelope = success(api.upload(encode_reports([named, row], summaries=(), metadata=())))
    assert [item['result'] for item in envelope['data']['rows']] == ['unchanged', 'create']
    assert success(api.client.post(BASE + '/files/confirm', json=api.confirm_body(envelope)))['result'] == 'committed'
    execution = api.task()['execution']
    assert len(execution['reports']) == 2 and execution['known_completed_quantity'] == 2


_NOT_A_NUMBER = '数量和工时要填 0 或大于 0 的数字。'


@pytest.mark.parametrize('field, value, number_format', [
    ('effective_processing_hours', datetime(2026, 9, 13), _CONDITIONAL_FORMAT),
    ('completed_quantity', datetime(2026, 9, 13), _CONDITIONAL_FORMAT),
    ('effective_processing_hours', 0.5, 'h:mm'),
    ('effective_processing_hours', 0.5, '[h]:mm:ss'),
    ('effective_processing_hours', 0.5, '[=0]"-";h:mm'),
    ('effective_processing_hours', 0.5, '[s].000'),
    ('effective_processing_hours', 0.5, 'AM/PM'),
    ('effective_processing_hours', 0.5, 'A/P'),
    ('effective_processing_hours', 0.5, '上午/下午'),
    ('effective_processing_hours', 0.5, 'aaaa'),
], ids=['hours-conditional-date', 'quantity-conditional-date', 'hours-clock-time', 'hours-elapsed-time',
        'hours-conditional-clock-time', 'hours-elapsed-seconds-with-decimals', 'hours-shown-as-am-pm',
        'hours-shown-as-a-p', 'hours-shown-as-chinese-am-pm', 'hours-shown-as-chinese-weekday'])
def test_file_preview_rejects_number_cell_displayed_as_date_or_time(field_api, field, value, number_format):
    """数量、工时格按实际生效的那段格式显示成日期、时刻、上下午或累计时长，就不是数量工时：openpyxl 只看第一段格式，
    多段格式里的日期会读成 46278 这样的大数、12:00 读成 0.5，只设 AM/PM、上午/下午的 0.5 显示成“PM”“下午”，
    只设 aaaa 的显示成星期几，都不能入库。"""
    api = field_api
    reading = api.read()
    before = all_rows(api.case.conn)
    envelope = success(api.upload(_filled_template(api, reading, field, value, number_format)))
    _assert_cell_rejected(api, envelope, field, _NOT_A_NUMBER, before)


def test_file_import_reads_number_shown_by_numeric_section_of_date_first_format(field_api):
    """[=0]yyyy-mm-dd;0.00 填 2 显示的是数字 2：openpyxl 按第一段日期格式把它转成日期，按生效的数字段认回 2。"""
    api = field_api
    reading = api.read()
    content = _filled_template(api, reading, 'effective_processing_hours', 2, '[=0]yyyy-mm-dd;0.00')
    assert _confirmed_report(api, reading, content)['effective_processing_hours'] == 2.0


@pytest.mark.parametrize('field', _TIME_FIELDS)
def test_native_iso_cell_follows_its_explicit_display_style(field_api, field):
    """原生 <c t="d"> 格显式设了 yyyy-mm-dd 样式，Excel 里看不到时分，和数字格一样按只有日期拒绝；
    样式带时分的同一格正常导入。"""
    api = field_api
    reading = api.read()
    before = all_rows(api.case.conn)
    value = datetime(2026, 9, 13, 0, 37)
    date_only = _filled_template(api, reading, field, value, 'yyyy-mm-dd', iso_dates=True)
    with ZipFile(BytesIO(date_only)) as archive:
        assert b't="d"' in archive.read('xl/worksheets/sheet1.xml')
    _assert_cell_rejected(api, success(api.upload(date_only)), field, _DATE_WITHOUT_TIME, before)
    with_time = _filled_template(api, reading, field, value, 'yyyy-mm-dd hh:mm', iso_dates=True)
    assert _confirmed_report(api, reading, with_time)[field] == '2026-09-13T00:37:00'


def _with_builtin_number_format(content, format_code, format_id):
    """把格子用的自定义数字格式 ``format_code`` 换成 Excel 内置格式编号 ``format_id``：样式只记编号、不带格式代码，
    和中文版 Excel 保存内置的“时分”“年月日”格式一样。"""
    escaped = re.escape(format_code.replace('"', '&quot;').encode())
    custom = rb'<numFmt numFmtId="(\d+)" formatCode="' + escaped + rb'" */>'
    output = BytesIO()
    with ZipFile(BytesIO(content)) as source, ZipFile(output, 'w') as target:
        for item in source.infolist():
            data = source.read(item.filename)
            if item.filename == 'xl/styles.xml':
                [custom_id] = re.findall(custom, data)
                data = re.sub(custom, b'', data)
                data, count = re.subn(rb'numFmtId="' + custom_id + rb'"', b'numFmtId="%d"' % format_id, data)
                assert count == 1
            target.writestr(item, data)
    return output.getvalue()


@pytest.mark.parametrize('field, value, format_code, format_id, message', [
    ('effective_processing_hours', 0.5, 'h"时"mm"分"', 32, _NOT_A_NUMBER),
    ('actual_end', datetime(2026, 9, 13, 0, 37), 'yyyy"年"m"月"d"日"', 31, _DATE_WITHOUT_TIME),
], ids=['hours-shown-as-clock-time', 'native-iso-time-shown-as-date'])
def test_file_preview_reads_chinese_builtin_number_format_by_its_id(field_api, field, value, format_code, format_id,
                                                                     message):
    """中文版 Excel 的内置“时分”“年月日”格式在文件里只记编号，openpyxl 不认识这些编号、读成 General。
    按编号还原后，显示成 0时30分 的工时格不能当 0.5 小时入库，显示成 2026年9月13日 的原生日期时间格看不到时分。"""
    api = field_api
    reading = api.read()
    before = all_rows(api.case.conn)
    content = _filled_template(api, reading, field, value, format_code, iso_dates=True)
    content = _with_builtin_number_format(content, format_code, format_id)
    _assert_cell_rejected(api, success(api.upload(content)), field, message, before)


@pytest.mark.parametrize('format_code, format_id', [
    ('t0', None),
    ('t0', 59),
    ('t# ?/?', 69),
], ids=['explicit-thai-number', 'builtin-thai-number-59', 'builtin-fraction-69'])
def test_native_iso_cell_with_builtin_number_format_is_rejected_like_explicit_one(field_api, format_code, format_id):
    """原生 <c t="d"> 格设成泰文数字 t0、分数这类内置数字格式，在 Excel 里显示的是序列数字、看不到年月日时分。
    openpyxl 不认识 59、69 这些编号、读成 General；只有编号 0 才是真正的 General，内置编号和显式写出 t0 一样拒绝。"""
    api = field_api
    reading = api.read()
    before = all_rows(api.case.conn)
    content = _filled_template(api, reading, 'actual_end', datetime(2026, 9, 13, 12, 34), format_code, iso_dates=True)
    if format_id is not None:
        content = _with_builtin_number_format(content, format_code, format_id)
    with ZipFile(BytesIO(content)) as archive:
        assert b't="d"' in archive.read('xl/worksheets/sheet1.xml')
    _assert_cell_rejected(api, success(api.upload(content)), 'actual_end', _NO_TIME, before)


def test_file_preview_rejects_fractional_second_instead_of_rounding_into_next_day(field_api):
    """23:59:59.9996 是填了小数秒：按原始序列值核对，不能像 openpyxl 那样先舍入到毫秒再进位成次日零点。"""
    api = field_api
    reading = api.read()
    before = all_rows(api.case.conn)
    content = _filled_template(api, reading, 'actual_end', datetime(2026, 9, 13, 23, 59, 59, 999600),
                               'yyyy-mm-dd hh:mm:ss.000')
    _assert_cell_rejected(api, success(api.upload(content)), 'actual_end', '实际时间最多填到秒', before)


@pytest.mark.parametrize('epoch', [WINDOWS_EPOCH, MAC_EPOCH], ids=['1900', '1904'])
@pytest.mark.parametrize('value, number_format, expected', [
    (datetime(2026, 9, 13, 23, 59, 59), 'yyyy-mm-dd hh:mm:ss', '2026-09-13T23:59:59'),
    (datetime(2026, 9, 13, 12, 34), 'yyyy-mm-dd" ("ddd")" hh:mm', '2026-09-13T12:34:00'),
    (datetime(2026, 9, 13, 12, 34), 'yyyy-mm-dd hh:mm AM/PM', '2026-09-13T12:34:00'),
    (datetime(2026, 9, 13, 12, 34), 'yyyy-mm-dd aaaa hh:mm', '2026-09-13T12:34:00'),
], ids=['last-whole-second', 'quoted-weekday-literal', 'twelve-hour-clock', 'chinese-weekday'])
def test_file_import_reads_serial_datetime_by_workbook_epoch(field_api, epoch, value, number_format, expected):
    """序列值按工作簿自己的纪元换算到整秒；格式里引号括起的字面量不会把日号和星期粘成一个词；
    年月日、时分俱全再带 AM/PM 的 12 小时制格式、带中文星期 aaaa 的格式照常导入。"""
    api = field_api
    reading = api.read()
    content = _filled_template(api, reading, 'actual_end', value, number_format, epoch=epoch)
    assert _confirmed_report(api, reading, content)['actual_end'] == expected


def _with_corrupt_deflate(content, name):
    """把 ``name`` 这一项压缩流的第一个字节改成非法的 DEFLATE 块类型，目录、长度和校验和原样保留。"""
    with ZipFile(BytesIO(content)) as archive:
        info = archive.getinfo(name)
    assert info.compress_type == ZIP_DEFLATED
    data = bytearray(content)
    name_length, extra_length = struct.unpack('<HH', data[info.header_offset + 26:info.header_offset + 30])
    data[info.header_offset + 30 + name_length + extra_length] = 0xFF
    return bytes(data)


def test_file_preview_rejects_corrupt_deflate_stream_as_invalid_input(field_api):
    api = field_api
    reading = api.read()
    before = all_rows(api.case.conn)
    content = _with_corrupt_deflate(_filled_template(api, reading, 'actual_end', '2026-09-13 08:30'),
                                    'xl/worksheets/sheet1.xml')
    response = api.upload(content)
    assert response.status_code == 422
    assert response.get_json()['error']['code'] == 'invalid_input'
    assert all_rows(api.case.conn) == before


def _blank_number_row(api, reading, **values):
    """按模板拼一行空单号新报工：设备人员沿用模板为新报工预填的计划资源。"""
    [template] = _file_rows(api, reading, 'template')
    return {**template, 'report_no': '', 'completed_quantity': 1, 'actual_start': '2026-09-09T08:00:00',
            'actual_end': '2026-09-09T09:00:00', 'effective_processing_hours': 1.0, **values}


def test_blank_number_reimport_recovers_import_whose_hours_form_supplemented_as_integer(field_api):
    """空单号导入的报工在表单补了整数工时 1；同内容空单号回导读出 1.0，仍认回同一条，累计数量不翻倍。"""
    api = field_api
    reading = api.read()
    row = _blank_number_row(api, reading, completed_quantity=2, effective_processing_hours=None)
    record = _confirmed_report(api, reading, encode_reports([row], summaries=(), metadata=()))
    assert record['effective_processing_hours'] is None
    success(api.client.post(BASE + '/reports/' + record['report_ref'] + '/supplement', json=api.body(
        record['write_context'], {'original_revision_ref': record['revision_ref'], 'reason': '补工时',
                                  'effective_processing_hours': 1})))
    reading = api.read()
    replay = encode_reports([dict(row, effective_processing_hours=1)], summaries=(), metadata=())
    envelope = success(api.upload(replay))
    assert [item['result'] for item in envelope['data']['rows']] == ['unchanged']
    assert success(api.client.post(BASE + '/files/confirm', json=api.confirm_body(envelope)))['result'] == 'unchanged'
    execution = api.task()['execution']
    assert [report['report_no'] for report in execution['reports']] == [record['report_no']]
    assert execution['known_completed_quantity'] == 2


def test_user_typed_number_like_generated_one_does_not_swallow_later_blank_number_row(field_api):
    """自填单号 BG-X-001 不是系统为空单号生成的编号：后来同内容的空单号行是新报工，两条都入账。
    报工不填完工时间，同内容的两条才不会因同一道工序的报工时段重叠被拒。"""
    api = field_api
    reading = api.read()
    row = _blank_number_row(api, reading, actual_end=None)
    typed = _confirmed_report(api, reading, encode_reports([dict(row, report_no='BG-X-001')], summaries=(),
                                                           metadata=()))
    assert typed['report_no'] == 'BG-X-001'
    reading = api.read()
    envelope = success(api.upload(encode_reports([row], summaries=(), metadata=())))
    assert [item['result'] for item in envelope['data']['rows']] == ['create']
    assert success(api.client.post(BASE + '/files/confirm', json=api.confirm_body(envelope)))['result'] == 'committed'
    execution = api.task()['execution']
    assert len(execution['reports']) == 2 and execution['known_completed_quantity'] == 2


def test_saved_report_with_only_machine_replays_unchanged_and_takes_operator_supplement(field_api):
    """表单只登记了设备的报工：模板原样回导核对成没变，不算空白行；补上人员就补到它身上，同表新报工照常新增。"""
    api, case = field_api, field_api.case
    api.create({'actual_machine_ref': case.ref('machine', 'M1')})
    [saved] = api.task()['execution']['reports']
    reading = api.read()
    template = api.client.post(BASE + '/files/template',
                               json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']})
    assert template.status_code == 200
    [row] = [item['values'] for item in decode_reports(template.data, parsed_times={})]
    assert row['report_no'] == saved['report_no'] and (row['machine_label'], row['operator_label']) == ('M1', '')
    untouched = success(api.upload(template.data))
    assert [item['result'] for item in untouched['data']['rows']] == ['unchanged']
    assert untouched['data']['can_confirm'] is True
    new_row = dict(row, report_no='', completed_quantity=2, actual_start='2026-09-09T08:00:00',
                   actual_end='2026-09-09T09:00:00', effective_processing_hours=1.0, operator_label='O1')
    content = encode_reports([dict(row, operator_label='O1'), new_row], summaries=(), metadata=())
    envelope = success(api.upload(content))
    assert [item['result'] for item in envelope['data']['rows']] == ['supplement', 'create']
    assert success(api.client.post(BASE + '/files/confirm', json=api.confirm_body(envelope)))['result'] == 'committed'
    execution = api.task()['execution']
    kept = next(report for report in execution['reports'] if report['report_no'] == saved['report_no'])
    assert len(execution['reports']) == 2 and execution['known_completed_quantity'] == 2
    assert kept['actual_operator_ref'] == case.ref('operator', 'O1') and kept['revision_count'] == 2


def test_file_new_report_split_across_rows_takes_operator_from_later_resource_only_row(field_api):
    """同一个新单号分两行：第 2 行登记数量、起止、工时和设备，第 3 行只填人员。第 3 行补到第 2 行刚建的报工上，
    不能因为库里还没有这个单号就当成空白行跳过。"""
    api = field_api
    reading = api.read()
    [template] = _file_rows(api, reading, 'template')
    created = dict(template, completed_quantity=10, actual_start='2026-09-09T08:00:00',
                   actual_end='2026-09-09T09:00:00', effective_processing_hours=1.0, machine_label='M1',
                   operator_label='')
    operator_only = dict(template, machine_label='', operator_label='O1')
    envelope = success(api.upload(encode_reports([created, operator_only], summaries=(), metadata=())))
    assert [item['result'] for item in envelope['data']['rows']] == ['create', 'supplement']
    assert success(api.client.post(BASE + '/files/confirm', json=api.confirm_body(envelope)))['result'] == 'committed'
    execution = api.task()['execution']
    assert execution['execution_state'] == 'complete'
    [report] = execution['reports']
    assert report['report_no'] == template['report_no']
    assert report['actual_operator_ref'] == api.case.ref('operator', 'O1') and report['revision_count'] == 2


def test_voided_report_template_row_with_only_operator_is_rejected_instead_of_skipped(field_api):
    """表单登记了只有设备的报工，下载分次报工模板后又把它撤销：旧模板这一行补上人员再导入，要按已撤销拒绝整份，
    不能当空白行跳过，让同表的新报工照常入账。"""
    api, case = field_api, field_api.case
    api.create({'actual_machine_ref': case.ref('machine', 'M1')})
    [saved] = api.task()['execution']['reports']
    [row] = _file_rows(api, api.read(), 'template')
    assert row['report_no'] == saved['report_no'] and (row['machine_label'], row['operator_label']) == ('M1', '')
    payload = {'original_revision_ref': saved['revision_ref'], 'reason': '误报本次加工', 'declared_operator': '班组长'}
    path = BASE + '/reports/' + saved['report_ref']
    void = success(api.client.post(path + '/void-preview', json={'input': payload}))['data']
    success(api.client.post(path + '/void', json=api.body(void['write_context'], payload)))
    before = all_rows(case.conn)
    new_row = dict(row, report_no='', completed_quantity=2, actual_start='2026-09-09T08:00:00',
                   actual_end='2026-09-09T09:00:00', effective_processing_hours=1.0, operator_label='O1')
    content = encode_reports([dict(row, operator_label='O1'), new_row], summaries=(), metadata=())
    envelope = success(api.upload(content))
    preview = envelope['data']
    assert preview['can_confirm'] is False and preview['rows'][0]['result'] == 'rejected'
    assert [error['code'] for error in preview['rows'][0]['errors']] == ['report_voided']
    assert api.client.post(BASE + '/files/confirm', json=api.confirm_body(envelope)).status_code == 409
    assert all_rows(case.conn) == before
    assert api.task()['execution']['reports'] == []


def test_file_preview_queries_report_headers_by_number_once_for_mixed_numbered_and_blank_rows(field_api, monkeypatch):
    """W4-R6：同表混有只带单号的空白行与空单号填写行时，单号闭包查询仅触发一次 SQL，零二次补查。"""
    from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository

    api = field_api
    reading = api.read()
    [template] = _file_rows(api, reading, 'template')
    # 1. 先按空单号导入 1 条记录，使工序里已有可按内容认回的 BG-X-* 报工。
    reclaim_row = dict(template, report_no='', completed_quantity=1, actual_start='2026-09-09T08:00:00',
                       actual_end='2026-09-09T09:00:00', effective_processing_hours=1.0)
    _confirmed_report(api, reading, encode_reports([reclaim_row], summaries=(), metadata=()))

    # 2. 再次导入：第 1 行是未入库的新模板单号且未填任何数据（触发 _candidates 单号查库），
    # 第 2 行是空单号同内容认回行，第 3 行是空单号新增行。全程 report_headers(..., by_number=True) 只跑 1 次。
    reading = api.read()
    [fresh_template] = _file_rows(api, reading, 'template')
    blank_numbered = dict(fresh_template, report_no='BG-T-NEVER-PERSISTED-001',
                          completed_quantity=None, actual_start=None, actual_end=None,
                          effective_processing_hours=None, remark='')
    new_blank = dict(fresh_template, report_no='', completed_quantity=2, actual_start='2026-09-09T09:00:00',
                     actual_end='2026-09-09T10:00:00', effective_processing_hours=1.0)
    calls = []
    orig = WorkbenchExecutionRepository.report_headers

    def counted(self, report_nos):
        calls.append(set(report_nos))
        return orig(self, report_nos)

    monkeypatch.setattr(WorkbenchExecutionRepository, 'report_headers', counted)
    content = encode_reports([blank_numbered, reclaim_row, new_blank], summaries=(), metadata=())
    envelope = success(api.upload(content))
    assert len(calls) == 1, f'expected 1 by_number query, got {len(calls)}: {calls}'
    assert [row['result'] for row in envelope['data']['rows']] == ['blank', 'unchanged', 'create']
    assert envelope['data']['can_confirm'] is True


def test_file_preview_takes_only_the_file_narrows_cohort_and_skips_task_headers(field_api, monkeypatch):
    """导入预检只收文件：带页面范围或读票的旧表单先于解码按表单不对拒绝；OD-22/OD-23/OD-24：预检与确认按文件目标
    工序收窄读取且跳过 task_headers 二次点查。"""
    from core.services.workbench.execution import field_file_cohort as cohort_mod
    from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository
    from web.routes.workbench import execution_files as route_mod

    api, case = field_api, field_api.case
    op2 = case.op('OP2', seq=2)
    op3 = case.op('OP3', seq=3)
    _publish_timed(
        case,
        2,
        [
            (case.op_id, '2026-09-09T08:00:00', '2026-09-09T09:00:00'),
            (op2, '2026-09-09T09:00:00', '2026-09-09T10:00:00'),
            (op3, '2026-09-09T10:00:00', '2026-09-09T11:00:00'),
        ],
    )
    reading = api.read()
    rows_all = _file_rows(api, reading, 'template')
    target_row = next(row for row in rows_all if row['task_ref'] == case.task(2, case.op_id))

    # 旧表单还带页面范围或读票：先于 decode_reports 按表单不对拒绝，不解析工作簿。
    orig_decode = route_mod.decode_reports
    monkeypatch.setattr(
        route_mod,
        'decode_reports',
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError('表单不对时不应调用 decode_reports')),
    )
    for extra in ({'scope': '{}'}, {'snapshot_ref': reading['meta']['snapshot_ref']}):
        shaped = api.client.post(
            BASE + '/files/preview',
            data={**extra, 'file': (BytesIO(b'not-even-xlsx'), 'reports.xlsx')},
            content_type='multipart/form-data',
        )
        assert shaped.status_code == 400, shaped.get_json()
        assert shaped.get_json()['error']['code'] == 'invalid_input'
    monkeypatch.setattr(route_mod, 'decode_reports', orig_decode)

    # 先按空单号写入一条记录，准备测 OD-24 单次提取与 OD-22/23 收窄读取
    reclaim_row = dict(
        target_row,
        report_no='',
        completed_quantity=2,
        actual_start='2026-09-09T08:00:00',
        actual_end='2026-09-09T08:30:00',
        effective_processing_hours=0.5,
    )
    _confirmed_report(api, reading, encode_reports([reclaim_row], summaries=(), metadata=()))

    reading = api.read()
    fresh_target = next(row for row in _file_rows(api, reading, 'template') if row['task_ref'] == case.task(2, case.op_id))
    blank_numbered = dict(
        fresh_target,
        report_no='BG-T-NEVER-PERSISTED-999',
        completed_quantity=None,
        actual_start=None,
        actual_end=None,
        effective_processing_hours=None,
        remark='',
    )
    new_row = dict(
        fresh_target,
        report_no='',
        completed_quantity=3,
        actual_start='2026-09-09T08:30:00',
        actual_end='2026-09-09T09:00:00',
        effective_processing_hours=0.5,
    )
    content = encode_reports([blank_numbered, reclaim_row, new_row], summaries=(), metadata=())

    active_reads = []
    orig_active = WorkbenchExecutionRepository.active_reports
    monkeypatch.setattr(
        WorkbenchExecutionRepository,
        'active_reports',
        lambda repo, refs, limit: (active_reads.append(list(refs)), orig_active(repo, refs, limit))[1],
    )
    report_reads = []
    orig_reports = WorkbenchExecutionRepository.reports
    monkeypatch.setattr(
        WorkbenchExecutionRepository,
        'reports',
        lambda repo, refs, limit: (report_reads.append(list(refs)), orig_reports(repo, refs, limit))[1],
    )
    monkeypatch.setattr(
        WorkbenchExecutionRepository,
        'task_headers',
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError('文件导入链路不应再次调用 repo.task_headers')),
    )
    index_calls = []
    orig_index = cohort_mod.generated_report_content_index

    def tracked_index(facts, op_ref):
        result = orig_index(facts, op_ref)
        index_calls.append((op_ref, len(result[1])))
        return result

    monkeypatch.setattr(cohort_mod, 'generated_report_content_index', tracked_index)

    target_op_ref = next(
        task['operation_ref']
        for task in reading['data']['tasks']
        if task['task_ref'] == case.task(2, case.op_id)
    )
    sibling_op_refs = {
        task['operation_ref']
        for task in reading['data']['tasks']
        if task['operation_ref'] != target_op_ref
    }
    envelope = success(api.upload(content))
    assert [row['result'] for row in envelope['data']['rows']] == ['blank', 'unchanged', 'create']
    assert envelope['data']['can_confirm'] is True
    # OD-22: 3 道工序的计划中首趟只读文件涉及的 1 道目标工序，且有效报工直接从单次 reports 历史读取中派生（0 次 active_reports）；
    # 随后读齐这批报工核对要读的事实（read_file_batch）时复用快照缓存里的目标工序，仅补读同批其余 2 道关联工序用于批量校验。
    assert active_reads == []
    assert len(report_reads) == 2
    assert report_reads[0] == [target_op_ref]
    assert set(report_reads[1]) == sibling_op_refs
    # 未入库模板空行在读快照预分类阶段直接判 blank，仅为空单号填写行的目标工序单趟轻读交付内容索引与单号表头
    assert index_calls == [(target_op_ref, 1)]

    active_reads.clear()
    report_reads.clear()
    index_calls.clear()
    confirmed = success(api.client.post(BASE + '/files/confirm', json=api.confirm_body(envelope)))
    assert confirmed['result'] == 'committed'
    assert active_reads == []
    assert len(report_reads) == 2
    assert report_reads[0] == [target_op_ref]
    assert set(report_reads[1]) == sibling_op_refs
    assert index_calls == [(target_op_ref, 1)]


def test_non_blank_file_import_skips_cohort_projection_and_direct_form_reuses_admitted_target(field_api, monkeypatch):
    """OD40 + OD41：非空单号文件导入在导入目标集中不读取/不投影报工历史，直接交付 operation_ref；
    直接表单报工在核票前完成唯一 admit_report_target 后直接传入 _BatchRows.add，不再二次核验。"""
    from core.services.workbench.execution import field_file_cohort as cohort_mod
    from core.services.workbench.execution import production_report as rep_mod
    from core.services.workbench.execution import production_report_prepare as prep_mod
    from core.services.workbench.execution import production_report_validation as val_mod

    api, case = field_api, field_api.case
    reading = api.read()
    template = api.client.post(
        BASE + '/files/template',
        json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']},
    )
    assert template.status_code == 200
    [row] = [item['values'] for item in decode_reports(template.data, parsed_times={})]
    filled = dict(
        row,
        completed_quantity=1,
        actual_start='2026-09-09 08:00:00',
        actual_end='2026-09-09 09:00:00',
        effective_processing_hours=1.0,
    )
    content = encode_reports([filled], summaries=(), metadata=())

    cohort_projections = []
    orig_ws_project = cohort_mod.project_loaded_operation

    def tracked_ws_project(facts, ref):
        cohort_projections.append(ref)
        return orig_ws_project(facts, ref)

    monkeypatch.setattr(cohort_mod, 'project_loaded_operation', tracked_ws_project)
    preview = success(api.upload(content))
    assert preview['data']['can_confirm'] is True
    assert cohort_projections == []

    # OD41 + §3.3.2: 直接表单单条报工核票前做唯一一次 admit_report_target，prepare_admitted_report 不再二次调用。
    assert not hasattr(val_mod, 'require_writable_target')
    admit_calls = []
    orig_admit = val_mod.admit_report_target

    def tracked_admit(*args, **kwargs):
        admit_calls.append(args[1])
        return orig_admit(*args, **kwargs)

    with monkeypatch.context() as form_patch:
        form_patch.setattr(rep_mod, 'admit_report_target', tracked_admit)
        form_patch.setattr(
            prep_mod,
            'admit_report_target',
            lambda *a, **kw: pytest.fail('直接表单报工应复用核票前已准入的 target，不再二次调用 admit_report_target'),
        )
        created = api.create(case.values(1), api.task())
    assert created['result'] == 'committed'
    assert len(admit_calls) == 1

    # R2-m11：显式单号同工序活跃补齐行在早查后直接透传 report_ref 给批内准入复用，零二次 excel_supplement_target。
    from core.services.workbench.execution import field_report_files as files_mod

    reading_after = api.read()
    exported_after = api.client.post(
        BASE + '/files/export',
        json={**reading_after['data']['scope'], 'snapshot_ref': reading_after['meta']['snapshot_ref']},
    )
    assert exported_after.status_code == 200
    [saved_explicit] = [item['values'] for item in decode_reports(exported_after.data, parsed_times={})]
    supplement_calls = []
    orig_supplement_target = val_mod.excel_supplement_target

    def tracked_supplement_target(existing, op_ref):
        supplement_calls.append(op_ref)
        return orig_supplement_target(existing, op_ref)

    with monkeypatch.context() as patch:
        patch.setattr(files_mod, 'excel_supplement_target', tracked_supplement_target)
        patch.setattr(
            val_mod,
            'excel_supplement_target',
            lambda *_a, **_kw: pytest.fail('早查已命中的显式单号补齐不应在 admit_report_target 二次调用 excel_supplement_target'),
        )
        supp_preview = success(
            api.upload(
                encode_reports([dict(saved_explicit, remark='R2-m11补备注')], summaries=(), metadata=()),
            )
        )
    assert supp_preview['data']['can_confirm'] is True
    assert supp_preview['data']['rows'][0]['result'] == 'supplement'
    assert len(supplement_calls) == 1
