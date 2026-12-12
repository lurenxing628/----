"""已结案退出当前正式计划的批次：原报工只能补齐或更正有效工时和备注，不能新增、不能撤销；现场转去最后排入的那版。

真实链路：v1 排入批次 B1 并报工到 09-09 完工，v2 从 09-10 起只排另一批次 B2（B1 完工不晚于窗口起点，整批结案退出）。
"""

from io import BytesIO

import pytest
from openpyxl import load_workbook

from core.infrastructure.transaction import TransactionManager
from core.services.personnel.operator_machine_changes import prepare_operator_machine_changes
from core.services.personnel.operator_machine_service import OperatorMachineService
from core.services.workbench.execution.production_report_resources import ReportResourceValidator
from tests.workbench.execution_ledger_support import all_rows, publish_official_plan
from tests.workbench.field_workspace_support import BASE, FieldAPI, _ledger_fixture, success  # noqa: F401

VOID_BLOCKED = (
    '这批已完工结案，不能撤销报工。已结案原单仅可「补齐」空备注；'
    '自制工序修改有效工时或备注请在原单点「更正」，外协工序不填有效工时，仅可维护备注。'
)
CREATE_BLOCKED = (
    '这批已完工结案，不能新增报工。已结案原单仅可「补齐」空备注；'
    '自制工序修改有效工时或备注请在原单点「更正」，外协工序不填有效工时，仅可维护备注。'
)
CLOSED_OUT_FILE_CREATE_BLOCKED = (
    '这批已完工结案，不能通过文件新增报工。请删掉这一行；如需给原单补空备注，请保留原报工编号；'
    '自制工序修改有效工时或备注请到「现场记录」打开原单点「更正」，外协工序不填有效工时。'
)
FORM_INTERNAL_LOCKED_MESSAGE = (
    '已结案批次的自制原单仅可补齐空备注，或点「更正」修改有效工时与备注；'
    '数量、实际起止时间、实际设备人员与临时顶班不能修改，也不能加设备授权。'
)
FORM_EXTERNAL_LOCKED_MESSAGE = (
    '已结案批次的外协原单仅可维护备注，不填有效工时；'
    '数量、实际起止时间、实际设备人员与临时顶班不能修改，也不能加设备授权。'
)
FILE_INTERNAL_LOCKED_MESSAGE = (
    '已结案批次不能修改数量、实际起止时间与实际设备人员。'
    '请恢复锁定列原值；保留原报工编号仅可补齐空备注，'
    '自制工序修改有效工时或已填备注请到「现场记录」打开原单点「更正」。'
)
FILE_EXTERNAL_LOCKED_MESSAGE = (
    '已结案批次不能修改数量、实际起止时间与实际设备人员。'
    '请恢复锁定列原值；保留原报工编号仅可补齐空备注，'
    '修改已填备注请到「现场记录」打开原单点「更正」，外协工序不填有效工时。'
)
ENTITIES = '/api/workbench/v1/entities/'
# v2 的排产窗口从 B1 完工（09-09 10:00）之后的 09-10 开始。
V2_START, V2_END = '2026-09-10T08:00:00', '2026-09-10T10:00:00'


def _close_out_b1(case, **values):
    """B1 在 v1 里按 ``values`` 报工完工，v2 从 09-10 起只排 B2；返回 B1 在 v1 的任务编号。"""
    v1_task = case.task(1, case.op_id)
    case.command('create', v1_task, case.values(10, **values))
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',5)")
    case.plan(2, [case.op('OP2', batch='B2')], start=V2_START, end=V2_END)
    return v1_task


def _detail(api, plan_ref, task_ref):
    return api.read('/tasks/' + task_ref, plan_ref=plan_ref)['data']['task']


def _rejected(response, status, code):
    assert response.status_code == status, response.get_data(as_text=True)
    error = response.get_json()['error']
    assert error['code'] == code, error
    return error


def _correct(api, record, patch):
    body = api.body(record['write_context'], {'original_revision_ref': record['revision_ref'], 'reason': '补录工时', **patch})
    return api.client.post(BASE + '/reports/' + record['report_ref'] + '/correct', json=body)


def _exported(api, case):
    """B1 所在的 v1 范围导出的报工文件：表头一行，B1 的原报工一行。"""
    reading = api.read(plan_ref=case.plan_ref(1))
    exported = api.client.post(BASE + '/files/export', json={**reading['data']['scope'],
                                                              'snapshot_ref': reading['meta']['snapshot_ref']})
    assert exported.status_code == 200
    book = load_workbook(BytesIO(exported.data))
    assert [cell.value for cell in book.worksheets[0][1]][:10] == [
        '报工编号', '批次号', '工序', '本次完成数量', '实际开工', '本次实际完工', '有效加工工时(h)', '实际设备', '实际人员', '备注']
    return reading, book


def _preview(api, reading, book):
    content = BytesIO()
    book.save(content)
    book.close()
    return success(api.upload(content.getvalue()))['data']


def test_closed_out_task_detail_keeps_only_hours_and_remark_maintenance(ledger_case):
    case = ledger_case
    v1_task = _close_out_b1(case)
    api = FieldAPI(case)
    task = _detail(api, case.plan_ref(1), v1_task)
    execution = task['execution']
    assert execution['closed_out_maintenance'] is True
    assert 'last_official_plan' not in execution
    # 任务上不签新增令牌；原报工可补齐、更正，撤销被挡并写明原因。
    assert execution['write_context'] == {'write_token': None, 'expires_at': None, 'capabilities': {'create': False},
                                          'blocked_reasons': [{'code': 'batch_closed_out', 'message': CREATE_BLOCKED}]}
    record = execution['reports'][0]
    context = record['write_context']
    assert context['write_token']
    assert context['capabilities'] == {'correct': True, 'supplement': True, 'report_void': False}
    assert context['blocked_reasons'] == [{'code': 'batch_closed_out', 'message': VOID_BLOCKED}]

    # 数量、实际起止、实际设备人员与临时顶班标志不能改，也不能借更正加设备授权；有效工时不能清空（改完要仍是完整完工记录）。
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Lathe 2')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.commit()
    before = all_rows(case.conn)
    for patch in ({'completed_quantity': 9}, {'actual_start': '2026-09-09T08:30:00'},
                  {'actual_end': '2026-09-09T09:30:00'}, {'actual_machine_ref': case.ref('machine', 'M2')},
                  {'actual_operator_ref': None}, {'temporary_cover': True},
                  {'remark': '补记', 'grant_machine_permission': True}):
        error = _rejected(_correct(api, record, patch), 409, 'closed_out_field_locked')
        assert error['message'] == FORM_INTERNAL_LOCKED_MESSAGE
    _rejected(_correct(api, record, {'effective_processing_hours': None}), 409, 'closed_out_field_locked')
    assert all_rows(case.conn) == before

    saved = success(_correct(api, record, {'effective_processing_hours': 1.75, 'remark': '夜班补记'}))
    assert saved['result'] == 'committed'
    after = _detail(api, case.plan_ref(1), v1_task)['execution']
    assert after['closed_out_maintenance'] is True and after['execution_state'] == 'complete'
    assert (after['reports'][0]['effective_processing_hours'], after['reports'][0]['remark']) == (1.75, '夜班补记')
    assert after['reports'][0]['completed_quantity'] == 10


def test_closed_out_reports_cannot_be_withdrawn_or_added(ledger_case):
    case = ledger_case
    api = FieldAPI(case)
    v1_task = case.task(1, case.op_id)
    case.command('create', v1_task, case.values(10))
    # 结案前分别按真实路径取得合法的「新增报工」写票与「撤销报工」写票。
    open_task = _detail(api, case.plan_ref(1), v1_task)
    open_record = open_task['execution']['reports'][0]
    void_input = {'original_revision_ref': open_record['revision_ref'], 'reason': '误报'}
    void_preview = success(api.client.post(
        BASE + '/reports/' + open_record['report_ref'] + '/void-preview', json={'input': void_input}
    ))['data']
    assert void_preview['write_context']['write_token']
    create_context = open_task['execution']['write_context']
    assert create_context['write_token']

    # 批次结案退出当前正式计划（v2 只排其他批次）。
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',5)")
    case.plan(2, [case.op('OP2', batch='B2')], start=V2_START, end=V2_END)
    record = _detail(api, case.plan_ref(1), v1_task)['execution']['reports'][0]
    before = all_rows(case.conn)
    preview = _rejected(api.client.post(BASE + '/reports/' + record['report_ref'] + '/void-preview', json={'input': void_input}),
                        409, 'plan_not_writable')
    assert preview['message'] == VOID_BLOCKED
    # 结案后仅带 supplement/correct 能力的详情票打 /void，在第 0 步纯内存验票即被 stale_write 拒绝。
    _rejected(api.client.post(BASE + '/reports/' + record['report_ref'] + '/void',
                              json=api.body(record['write_context'], void_input)), 409, 'stale_write')
    # 结案前签发的真实 report_void 与 create 写票进入写锁后，层 ② 已结案永久禁令优先于层 ③ 核票报 plan_not_writable。
    executed = _rejected(api.client.post(BASE + '/reports/' + record['report_ref'] + '/void',
                                         json=api.body(void_preview['write_context'], void_input)), 409, 'plan_not_writable')
    assert executed['message'] == VOID_BLOCKED
    created = _rejected(api.client.post(BASE + '/tasks/' + v1_task + '/reports', json=api.body(
        create_context, case.values(1, actual_start='2026-09-09T10:00:00', actual_end='2026-09-09T11:00:00'))),
        409, 'plan_not_writable')
    assert created['message'] == CREATE_BLOCKED
    assert all_rows(case.conn) == before


def test_closed_out_already_voided_report_rejects_new_void_but_replays_original_request_key(ledger_case):
    """结案前曾撤销旧报工并重报完工结案后：对旧已撤销报工发起新预检或新撤销均以 409 plan_not_writable 拒绝且不签令牌，
    而原已提交的 request_key 仍可重放原回执。"""
    case = ledger_case
    api = FieldAPI(case)
    v1_task = case.task(1, case.op_id)
    case.command('create', v1_task, case.values(10))
    old_record = _detail(api, case.plan_ref(1), v1_task)['execution']['reports'][0]
    void_input = {'original_revision_ref': old_record['revision_ref'], 'reason': '误报重录'}
    preview = success(api.client.post(
        BASE + '/reports/' + old_record['report_ref'] + '/void-preview', json={'input': void_input}
    ))['data']
    assert preview['write_context']['write_token']
    original_key = 'void-before-closeout-0001'
    void_body = {
        'request_key': original_key,
        'write_token': preview['write_context']['write_token'],
        'input': void_input,
    }
    voided = success(api.client.post(BASE + '/reports/' + old_record['report_ref'] + '/void', json=void_body))
    assert voided['result'] == 'committed'

    # 重报完工并前滚发布 v2，使 B1 整批结案退出当前正式计划。
    _close_out_b1(case)
    before = all_rows(case.conn)

    # 结案后对旧已撤销报工发起新撤销预检或新 request_key 撤销，一律 409 plan_not_writable 拒绝且不签发新令牌。
    new_preview = _rejected(
        api.client.post(BASE + '/reports/' + old_record['report_ref'] + '/void-preview', json={'input': void_input}),
        409,
        'plan_not_writable',
    )
    assert new_preview['message'] == VOID_BLOCKED
    new_void = _rejected(
        api.client.post(
            BASE + '/reports/' + old_record['report_ref'] + '/void',
            json={**void_body, 'request_key': 'void-after-closeout-0002'},
        ),
        409,
        'plan_not_writable',
    )
    assert new_void['message'] == VOID_BLOCKED
    assert all_rows(case.conn) == before

    # 原已提交的 request_key 在进 guard 之前直接重放原回执。
    replayed = success(api.client.post(BASE + '/reports/' + old_record['report_ref'] + '/void', json=void_body))
    assert replayed['result'] == 'committed' and replayed['replayed'] is True
    assert replayed['data']['void_fact_ref'] == voided['data']['void_fact_ref']
    assert all_rows(case.conn) == before


def test_closed_out_hours_survive_a_retired_resource(ledger_case, monkeypatch):
    case = ledger_case
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Historical lathe')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2')")
    case.conn.commit()
    machine = case.ref('machine', 'M2')
    v1_task = _close_out_b1(case, actual_machine_ref=machine)
    api = FieldAPI(case)
    # 结案后 M2 退下来：取消 O1 在 M2 上的授权，再在资料里把 M2 停用。原报工的设备人员不按今天的授权和状态复核。
    permissions = OperatorMachineService(case.conn)
    with TransactionManager(case.conn).transaction():
        current = permissions.repo.list_simple_rows_for_operators(['O1'])
        permissions.apply_changes(prepare_operator_machine_changes(current, {('O1', 'M2'): None}))
    entity = api.client.get(ENTITIES + 'machine/' + machine)
    assert entity.status_code == 200, entity.get_data(as_text=True)
    retired = api.body(entity.get_json()['data']['write_context'], {'fields': {'status': 'inactive'}})
    assert success(api.client.post(ENTITIES + 'machine/' + machine + '/update', json=retired))['result'] == 'committed'
    assert tuple(case.conn.execute("SELECT (SELECT status FROM Machines WHERE machine_id='M2'),"
                                   " (SELECT COUNT(*) FROM OperatorMachine WHERE machine_id='M2')").fetchone()) == ('inactive', 0)

    record = _detail(api, case.plan_ref(1), v1_task)['execution']['reports'][0]
    preloaded = []
    preload = ReportResourceValidator.preload

    def tracked_preload(self, refs):
        preloaded.append(set(refs))
        return preload(self, refs)

    monkeypatch.setattr(ReportResourceValidator, 'preload', tracked_preload)
    assert success(_correct(api, record, {'effective_processing_hours': 1.25}))['result'] == 'committed'
    # 不复核也就不预读：已结案工序的原报工设备人员不进资源预取。
    assert preloaded == [set()]
    report = _detail(api, case.plan_ref(1), v1_task)['execution']['reports'][0]
    assert (report['effective_processing_hours'], report['actual_machine_ref']) == (1.25, machine)


@pytest.mark.parametrize('sparse', [False, True], ids=['whole-row', 'number-and-remark-only'])
def test_closed_out_excel_fills_remark_on_the_existing_report_number(ledger_case, sparse):
    case = ledger_case
    v1_task = _close_out_b1(case)
    api = FieldAPI(case)
    reading, book = _exported(api, case)
    sheet = book.worksheets[0]
    assert sheet.cell(2, 10).value in (None, '')
    sheet.cell(2, 10, '结案后补记')
    if sparse:
        # 只留报工编号、身份列和备注：数量、起止、工时、设备人员都空着，不算空白行。
        for column in range(4, 10):
            sheet.cell(2, column).value = None
    # 按已有单号导入的行就是补齐，和表单补齐走同一个写入许可。
    preview = _preview(api, reading, book)
    assert preview['can_confirm'] and [row['result'] for row in preview['rows']] == ['supplement']
    assert preview['summary'] == {'total': 1, 'blank': 0, 'rejected': 0, 'changed': 1, 'unchanged': 0}
    start_sql = len(api.app.ak_statements)
    confirmed = success(api.client.post(BASE + '/files/confirm', json=api.confirm_body({'data': preview})))
    confirm_sql = api.app.ak_statements[start_sql:]
    assert confirmed['result'] == 'committed'
    # 结案 Excel 补备注确认在单次读快照内复用 plan_context 与 ledger_scope：当前正式计划只查 1 次；导入不看文件
    # 来自哪一版、页面看的哪一版，不按版本查计划头。
    assert sum('FROM ScheduleHistory WHERE version > 0 ORDER BY version DESC LIMIT 1' in stmt for stmt in confirm_sql) == 1, confirm_sql
    assert sum(
        f"FROM ScheduleHistory WHERE plan_ref = '{case.plan_ref(1)}'" in stmt for stmt in confirm_sql
    ) == 0, confirm_sql
    assert sum('FROM ScheduleHistory WHERE version = ' in stmt for stmt in confirm_sql) == 0, confirm_sql
    report = _detail(api, case.plan_ref(1), v1_task)['execution']['reports'][0]
    assert (report['remark'], report['effective_processing_hours'], report['completed_quantity']) == ('结案后补记', 1.5, 10)
    assert (report['actual_start'], report['actual_end']) == ('2026-09-09T08:00:00', '2026-09-09T10:00:00')


def test_closed_out_excel_reimport_of_the_unchanged_export_is_unchanged(ledger_case):
    case = ledger_case
    v1_task = _close_out_b1(case)
    api = FieldAPI(case)
    before = _detail(api, case.plan_ref(1), v1_task)['execution']['reports']
    reading, book = _exported(api, case)
    preview = _preview(api, reading, book)
    assert preview['can_confirm'] and [row['result'] for row in preview['rows']] == ['unchanged']
    assert preview['summary'] == {'total': 1, 'blank': 0, 'rejected': 0, 'changed': 0, 'unchanged': 1}
    confirmed = success(api.client.post(BASE + '/files/confirm', json=api.confirm_body({'data': preview})))
    assert confirmed['result'] == 'unchanged'
    assert _detail(api, case.plan_ref(1), v1_task)['execution']['reports'] == before


@pytest.mark.parametrize('column,value,code', [
    (4, '9', 'closed_out_field_locked'),
    (5, '2026-09-09 08:30', 'closed_out_field_locked'),
    # 有效工时可以维护，但 Excel 只补空着的项；盖掉已填工时要去现场记录点「更正」。
    (7, '2', 'constraint_conflict'),
], ids=['quantity', 'actual-start', 'filled-hours'])
def test_closed_out_excel_change_is_judged_like_the_form(ledger_case, column, value, code):
    case = ledger_case
    _close_out_b1(case)
    api = FieldAPI(case)
    reading, book = _exported(api, case)
    book.worksheets[0].cell(2, column, value)
    before = all_rows(case.conn)
    preview = _preview(api, reading, book)
    assert not preview['can_confirm'] and [row['result'] for row in preview['rows']] == ['rejected']
    error = preview['rows'][0]['errors'][0]
    assert error['code'] == code
    if code == 'closed_out_field_locked':
        assert error['message'] == FILE_INTERNAL_LOCKED_MESSAGE
    assert all_rows(case.conn) == before


def test_closed_out_excel_preserves_multiline_remark_with_trailing_newline(ledger_case):
    case = ledger_case
    second = case.op('OP2', seq=2)
    publish_official_plan(case.conn, 2, [
        {'op_id': case.op_id, 'machine_id': 'M1', 'operator_id': 'O1',
         'start_time': '2026-09-09T08:00:00', 'end_time': '2026-09-09T10:00:00'},
        {'op_id': second, 'machine_id': 'M1', 'operator_id': 'O1',
         'start_time': '2026-09-09T10:00:00', 'end_time': '2026-09-09T12:00:00'},
    ])
    case.conn.commit()
    first_task, second_task = case.task(2, case.op_id), case.task(2, second)
    case.command('create', first_task, case.values(10))
    case.command('create', second_task, case.values(10, actual_start='2026-09-09T10:00:00', actual_end='2026-09-09T12:00:00'))
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',5)")
    case.plan(3, [case.op('OP_B2', batch='B2')], start=V2_START, end=V2_END)

    api = FieldAPI(case)
    v2_ref = case.plan_ref(2)
    multiline_remark = '夜班说明\n交接记录\n'
    first_record = _detail(api, v2_ref, first_task)['execution']['reports'][0]
    assert success(_correct(api, first_record, {'remark': multiline_remark}))['result'] == 'committed'
    assert _detail(api, v2_ref, first_task)['execution']['reports'][0]['remark'] == multiline_remark

    reading = api.read(plan_ref=v2_ref)
    exported = api.client.post(BASE + '/files/export', json={**reading['data']['scope'],
                                                             'snapshot_ref': reading['meta']['snapshot_ref']})
    assert exported.status_code == 200
    book = load_workbook(BytesIO(exported.data))
    sheet = book.worksheets[0]
    rows_by_task = {sheet.cell(row, 11).value: row for row in range(2, sheet.max_row + 1)}
    assert sheet.cell(rows_by_task[first_task], 10).value == multiline_remark
    assert sheet.cell(rows_by_task[second_task], 10).value in (None, '')
    sheet.cell(rows_by_task[second_task], 10, '二序补记')

    preview = _preview(api, reading, book)
    assert preview['can_confirm']
    assert preview['summary'] == {'total': 2, 'blank': 0, 'rejected': 0, 'changed': 1, 'unchanged': 1}
    results_by_row = {row['row']: row['result'] for row in preview['rows']}
    assert results_by_row == {rows_by_task[first_task]: 'unchanged', rows_by_task[second_task]: 'supplement'}
    confirmed = success(api.client.post(BASE + '/files/confirm', json=api.confirm_body({'data': preview})))
    assert confirmed['result'] == 'committed'
    assert _detail(api, v2_ref, first_task)['execution']['reports'][0]['remark'] == multiline_remark
    assert _detail(api, v2_ref, second_task)['execution']['reports'][0]['remark'] == '二序补记'


def test_current_plan_search_points_to_the_last_official_plan_of_a_closed_out_batch(ledger_case):
    case = ledger_case
    v1_task = _close_out_b1(case)
    api = FieldAPI(case)
    hint = [{'batch_id': 'B1', 'last_version': 1, 'last_plan_ref': case.plan_ref(1)}]
    searched = api.read(query='b1')['data']
    assert searched['scope']['plan_ref'] == case.plan_ref(2) and searched['tasks'] == []
    assert searched['closed_out_batches'] == hint
    assert api.read(batch_ids=['B1', 'B2'])['data']['closed_out_batches'] == hint
    # 没搜、没搜到已结案批次、查看历史版本时都给空列表，形状不变。
    assert api.read()['data']['closed_out_batches'] == []
    assert api.read(query='B2')['data']['closed_out_batches'] == []
    old = api.read(plan_ref=case.plan_ref(1), query='B1')['data']
    assert old['closed_out_batches'] == [] and [task['task_ref'] for task in old['tasks']] == [v1_task]
    # 外协回执只知道工序：按工序定位不到当前任务时，指出它所在批次最后排入的那版。
    operation_ref = case.conn.execute("SELECT operation_ref FROM Schedule WHERE task_ref=?", (v1_task,)).fetchone()[0]
    located = api.read(operation_ref=operation_ref)['data']
    assert located['closed_out_batches'] == hint and located['page']['number'] == 1
    # 按任务定位只认本版任务：旧版任务照旧不在当前范围，搜到已结案批次也不改变。
    _rejected(api.client.post(BASE + '/tasks', json={'task_ref': v1_task, 'query': 'B1'}), 404, 'entity_not_found')


def test_closed_out_supplement_capability_only_issued_for_blank_remark(ledger_case):
    """R9 MINOR 10：已结案报工的有效工时在结案时均已齐全，仅备注为空时签发补齐能力；
    备注已填时不再签发补齐令牌，且返回定向 nothing_to_supplement 说明，更正仍畅通。"""
    case = ledger_case
    v1_task = _close_out_b1(case, remark='已有完工说明')
    api = FieldAPI(case)
    record = _detail(api, case.plan_ref(1), v1_task)['execution']['reports'][0]
    context = record['write_context']
    assert context['write_token']
    assert context['capabilities'] == {'correct': True, 'supplement': False, 'report_void': False}
    assert context['blocked_reasons'] == [
        {'code': 'batch_closed_out', 'message': VOID_BLOCKED},
        {
            'code': 'nothing_to_supplement',
            'action': 'supplement',
            'message': '这条已结案报工没有可补齐的空项；如需修改请点「更正」',
        },
    ]
    # 仍可通过「更正」修改有效工时或清空备注；一旦把备注更正为空，详情重新签发 supplement 能力。
    cleared = success(_correct(api, record, {'remark': ''}))
    assert cleared['result'] == 'committed'
    after_clear = _detail(api, case.plan_ref(1), v1_task)['execution']['reports'][0]['write_context']
    assert after_clear['capabilities'] == {'correct': True, 'supplement': True, 'report_void': False}
    assert after_clear['blocked_reasons'] == [{'code': 'batch_closed_out', 'message': VOID_BLOCKED}]


def test_adopted_seed_hours_only_correction_skips_dependency_preparation(ledger_case, monkeypatch):
    """跨版本沿用为执行种子的已完工工序：一步更正只改有效工时（仍为完整完工记录）时不拉前后道与计划依赖；清空有效工时仍被采用保护拦截。"""
    from core.services.workbench.execution.production_report_dependencies import ReportDependencies

    case = ledger_case
    second = case.op('OP2', seq=2)
    case.conn.commit()
    v1_task = case.task(1, case.op_id)
    case.command('create', v1_task, case.values(10, effective_processing_hours=1.5))
    publish_official_plan(case.conn, 2, [
        {'op_id': case.op_id, 'machine_id': 'M1', 'operator_id': 'O1',
         'start_time': '2026-09-09T08:00:00', 'end_time': '2026-09-09T10:00:00',
         'retention_reason': 'report_protected', 'basis_kind': 'execution_seed'},
        {'op_id': second, 'machine_id': 'M1', 'operator_id': 'O1',
         'start_time': '2026-09-10T08:00:00', 'end_time': '2026-09-10T10:00:00'},
    ])
    case.conn.commit()

    api = FieldAPI(case)
    v2_ref = case.plan_ref(2)
    v2_task = case.task(2, case.op_id)
    record = _detail(api, v2_ref, v2_task)['execution']['reports'][0]

    prepared_ops = []
    orig_prepare = ReportDependencies.prepare
    monkeypatch.setattr(
        ReportDependencies,
        'prepare',
        lambda self, operations: prepared_ops.append(list(operations)) or orig_prepare(self, operations),
    )

    updated = success(_correct(api, record, {'effective_processing_hours': 2.0}))
    assert updated['result'] == 'committed'
    assert prepared_ops == [[]]

    fresh_record = _detail(api, v2_ref, v2_task)['execution']['reports'][0]
    prepared_ops.clear()
    rejected = _rejected(_correct(api, fresh_record, {'effective_processing_hours': None}), 409, 'constraint_conflict')
    assert {item['code'] for item in rejected['conflicts']} >= {'adopted_completion_required'}
    assert len(prepared_ops) == 1 and len(prepared_ops[0]) == 1


def test_closed_out_file_create_and_workbook_instructions_state_real_source_rules(ledger_case):
    """rep-3 ⑤ & rep-4：结案后传新单的提示与 CSV 同源且只给文件可做动作；模板/导出/归档说明按自制与外协如实写清规则。"""
    import csv
    from io import StringIO

    case = ledger_case
    _close_out_b1(case)
    api = FieldAPI(case)
    # 1. 结案后传新单（改动原单号为新号）：文件预检与 CSV 同源，给出真实可做动作。
    reading, book = _exported(api, case)
    book.worksheets[0].cell(2, 1, 'BG-NEW-AFTER-CLOSE')
    preview = _preview(api, reading, book)
    assert preview['can_confirm'] is False
    [error] = preview['rows'][0]['errors']
    assert error['code'] == 'plan_not_writable'
    assert error['message'] == CLOSED_OUT_FILE_CREATE_BLOCKED
    csv_resp = api.client.get(BASE + '/files/errors', query_string={'preview_ref': preview['preview_ref']})
    assert csv_resp.status_code == 200
    csv_rows = list(csv.DictReader(StringIO(csv_resp.data.decode('utf-8-sig'))))
    assert [row['问题说明'] for row in csv_rows] == [CLOSED_OUT_FILE_CREATE_BLOCKED]

    # 2. 模板、普通导出（当前版）、归档导出（结案旧版）三处工作簿说明书同源，如实区分自制与外协。
    current_reading = api.read()
    archived_reading = api.read(plan_ref=case.plan_ref(1))
    downloads = [
        api.client.post(BASE + '/files/template', json={**current_reading['data']['scope'],
                                                        'snapshot_ref': current_reading['meta']['snapshot_ref']}),
        api.client.post(BASE + '/files/export', json={**current_reading['data']['scope'],
                                                      'snapshot_ref': current_reading['meta']['snapshot_ref']}),
        api.client.post(BASE + '/files/export', json={**archived_reading['data']['scope'],
                                                      'snapshot_ref': archived_reading['meta']['snapshot_ref']}),
    ]
    for resp in downloads:
        assert resp.status_code == 200
        wb = load_workbook(BytesIO(resp.data))
        try:
            text = '\n'.join(
                str(cell.value)
                for row in wb['填写说明'].iter_rows()
                for cell in row
                if cell.value is not None
            )
        finally:
            wb.close()
        assert '只能按原报工编号补齐空备注' in text
        assert '自制工序已填的有效工时要到「现场记录」打开原单点「更正」' in text
        assert '外协工序始终不填有效工时' in text
        assert '仍可按原报工编号补齐工时和备注' not in text


def test_closed_out_locked_field_rejection_distinguishes_entry_and_source(ledger_case):
    """b4r2-rep 2：结案锁定项拒绝按真实入口（表单/文件）与工序来源（自制/外协）四组合如实出词，问题 CSV 同源。"""
    import csv
    from io import StringIO

    case = ledger_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('T_EXT','热处理','external')")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','外协一厂')")
    ext_op_id = case.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_days) "
        "VALUES ('OP_EXT','B1',2,'T_EXT','热处理','external','S1',2)"
    ).lastrowid
    publish_official_plan(case.conn, 2, [
        {'op_id': case.op_id, 'machine_id': 'M1', 'operator_id': 'O1',
         'start_time': '2026-09-09T08:00:00', 'end_time': '2026-09-09T10:00:00'},
        {'op_id': ext_op_id, 'machine_id': None, 'operator_id': None, 'supplier_id': 'S1',
         'start_time': '2026-09-09T10:00:00', 'end_time': '2026-09-09T12:00:00'},
    ])
    case.conn.commit()
    int_task = case.task(2, case.op_id)
    ext_task = case.task(2, ext_op_id)
    case.command('create', int_task, case.values(10, source='excel', report_no='BG-CL-INT-01'))
    case.command('create', ext_task, {
        'source': 'excel',
        'report_no': 'BG-CL-EXT-01',
        'actual_start': '2026-09-09T10:00:00',
        'actual_end': '2026-09-09T12:00:00',
        'completed_quantity': 10,
    })

    # 结案前保留真实 create 写票，随后 v3 只排 B2 使 B1 整批结案退出。
    api = FieldAPI(case)
    v2_ref = case.plan_ref(2)
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',5)")
    case.plan(3, [case.op('OP_B2', batch='B2')], start=V2_START, end=V2_END)

    int_record = _detail(api, v2_ref, int_task)['execution']['reports'][0]
    ext_record = _detail(api, v2_ref, ext_task)['execution']['reports'][0]
    before = all_rows(case.conn)

    # 1. 表单 × 自制 / 表单 × 外协：保留 409 closed_out_field_locked 与实际 fields，分别给出自制/外协可做动作。
    int_form_err = _rejected(_correct(api, int_record, {'completed_quantity': 9}), 409, 'closed_out_field_locked')
    assert [item['path'] for item in int_form_err['fields']] == ['completed_quantity']
    assert int_form_err['message'] == FORM_INTERNAL_LOCKED_MESSAGE

    ext_form_err = _rejected(_correct(api, ext_record, {'completed_quantity': 9}), 409, 'closed_out_field_locked')
    assert [item['path'] for item in ext_form_err['fields']] == ['completed_quantity']
    assert ext_form_err['message'] == FORM_EXTERNAL_LOCKED_MESSAGE

    # 2. 文件 × 自制 / 文件 × 外协：预检与问题 CSV 同源给出文件恢复指引并按自制/外协区分工时说明。
    for target_task, expected_msg in (
        (int_task, FILE_INTERNAL_LOCKED_MESSAGE),
        (ext_task, FILE_EXTERNAL_LOCKED_MESSAGE),
    ):
        reading = api.read(plan_ref=v2_ref)
        exported = api.client.post(BASE + '/files/export', json={
            **reading['data']['scope'],
            'snapshot_ref': reading['meta']['snapshot_ref'],
        })
        assert exported.status_code == 200
        book = load_workbook(BytesIO(exported.data))
        sheet = book.worksheets[0]
        row_by_task = {sheet.cell(r, 11).value: r for r in range(2, sheet.max_row + 1)}
        sheet.cell(row_by_task[target_task], 4, '9')
        preview = _preview(api, reading, book)
        assert preview['can_confirm'] is False
        rejected_rows = [row for row in preview['rows'] if row['result'] == 'rejected']
        assert len(rejected_rows) == 1
        [error] = rejected_rows[0]['errors']
        assert error['code'] == 'closed_out_field_locked'
        assert error['message'] == expected_msg
        csv_resp = api.client.get(BASE + '/files/errors', query_string={'preview_ref': preview['preview_ref']})
        assert csv_resp.status_code == 200
        csv_rows = list(csv.DictReader(StringIO(csv_resp.data.decode('utf-8-sig'))))
        assert [row['问题说明'] for row in csv_rows] == [expected_msg]

    assert all_rows(case.conn) == before

    # 3. 外协已结案原单仅维护备注仍正常提交。
    ext_saved = success(_correct(api, ext_record, {'remark': '外协结案补记'}))
    assert ext_saved['result'] == 'committed'
    assert _detail(api, v2_ref, ext_task)['execution']['reports'][0]['remark'] == '外协结案补记'
