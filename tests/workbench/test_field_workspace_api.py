"""Field route evidence against a real, isolated database and AJ's real ledger."""

from datetime import date
from io import BytesIO

import pytest
from flask import Blueprint
from openpyxl import load_workbook

from core.services.workbench.execution.field_workspace import FieldWorkspaceService
from core.services.workbench.execution.field_workspace_scope import normalize_scope
from core.shared.local_datetime import plan_finish_bounds_us
from core.shared.refs import new_ref
from data.repositories.operator_machine_repo import OperatorMachineRepository
from data.repositories.workbench_execution_report_repo import WorkbenchExecutionReportRepository
from data.repositories.workbench_report_facts_repo import WorkbenchReportFactsRepository
from tests.workbench.execution_ledger_support import LedgerCase, all_rows, current_database
from tests.workbench.field_workspace_support import (  # noqa: F401
    BASE,
    FieldAPI,
    _ledger_fixture,
    success,
    traced_statements,
)
from tests.workbench.field_workspace_support import field_api as _field_api  # noqa: F401
from tests.workbench.plan_catalog_support import update_schedule_rows
from web.routes.workbench.reports import register_report_routes


def test_unreported_null_zero_partial_finish_and_readonly(field_api):
    api = field_api
    before = all_rows(api.case.conn)
    task = api.task()
    assert task['execution']['execution_state'] == 'unreported'
    assert task['execution']['reports'] == []
    assert all_rows(api.case.conn) == before
    api.create({'actual_start': '2026-09-01T08:00:00'})
    p = api.task()['execution']
    assert p['execution_state'] == 'started' and p['remaining_quantity'] is None
    record = p['reports'][0]
    body = api.body(record['write_context'], {'original_revision_ref': record['revision_ref'], 'reason': '核对现场记录',
        **api.case.values(0, actual_start='2026-09-01T08:00:00', actual_end='2026-09-01T10:00:00', effective_processing_hours=0)})
    success(api.client.post(BASE + '/reports/' + record['report_ref'] + '/supplement', json=body))
    assert api.task()['execution']['reports'][0]['completed_quantity'] == 0
    api.create(api.case.values(4, actual_start='2026-09-01T11:00:00', actual_end='2026-09-01T13:00:00'))
    assert api.task()['execution']['execution_state'] == 'partial'
    api.create(api.case.values(6, actual_start='2026-09-01T14:00:00', actual_end='2026-09-01T16:00:00'))
    p = api.task()['execution']
    assert p['execution_state'] == 'complete' and p['known_completed_quantity'] == 10 and p['remaining_quantity'] == 0
    api.case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Lathe'),('M3','M1')")
    api.case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1'),('M3','T1')")
    api.case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Operator'),('O3','O1')")
    api.case.conn.commit()
    reading = api.read()
    before = all_rows(api.case.conn)
    exported = api.client.post(BASE + '/files/export', json={**reading['data']['scope'],
        'snapshot_ref': reading['meta']['snapshot_ref']})
    assert exported.status_code == 200
    book = load_workbook(BytesIO(exported.data))
    assert [(row[7].value, row[8].value) for row in list(book.worksheets[0])[1:]] == [('M1', 'O1')] * 3
    # 实绩时刻与录入时间按页面写成空格写法（接口照原值是 T）；回导按解析后的时刻比较，下面原样导回仍是 3 条未改。
    assert [(row[4].value, row[5].value) for row in list(book.worksheets[0])[1:]] == [
        ('2026-09-01 08:00:00', '2026-09-01 10:00:00'), ('2026-09-01 11:00:00', '2026-09-01 13:00:00'),
        ('2026-09-01 14:00:00', '2026-09-01 16:00:00')]
    assert [[cell.value for cell in row][5:] for row in book['工序汇总']] == [
        ['工序状态', '完成依据', '资料完整性'], ['已完工', '逐次报工记录', '完整']]
    recorded = [report['recorded_at'] for report in p['reports']]
    assert all('T' in value for value in recorded)
    assert [[cell.value for cell in row][:3] for row in list(book['录入信息'])[1:]] == [
        [report['report_no'], report['recorded_at'].replace('T', ' '), '手工填写'] for report in p['reports']]
    checked = success(api.upload(exported.data))['data']
    assert checked['can_confirm'] and checked['summary']['unchanged'] == 3 and checked['summary']['rejected'] == 0
    assert all_rows(api.case.conn) == before
    book.worksheets[0].cell(2, 8, 'Lathe')
    output = BytesIO()
    book.save(output)
    book.close()
    checked = success(api.upload(output.getvalue()))['data']
    assert not checked['can_confirm'] and checked['summary']['rejected'] == 1
    assert all_rows(api.case.conn) == before


def test_supplement_keeps_known_facts_through_correction(ledger_case):
    case = ledger_case
    api = FieldAPI(case)
    reports = Blueprint("report_hours", __name__)
    register_report_routes(reports)
    api.app.register_blueprint(reports)
    task = api.task()
    api.create(case.values(10, effective_processing_hours=None, actual_operator_ref=None), task)
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','New planned machine')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.plan(2, [case.op_id])
    update_schedule_rows(case.conn, 2, machine_id="M2", sync_history=False)
    case.conn.commit()
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','New craft')")
    case.conn.execute("UPDATE MachineOpTypes SET op_type_id='T2' WHERE machine_id='M1'")
    OperatorMachineRepository(case.conn).remove("O1", "M1")
    case.conn.commit()
    task = api.task()
    assert task["planned_machine_ref"] == case.ref("machine", "M2")
    assert len(api.read(resource_type="machine", resource_ref=case.ref("machine", "M1"))["data"]["tasks"]) == 1
    assert len(api.read(query="Lathe")["data"]["tasks"]) == 1
    summary = api.read()["data"]["summary"]
    assert summary["effective_processing_hours"] is None and summary["unknown_hour_reports"] == 1
    record = task["execution"]["reports"][0]
    before = all_rows(case.conn)
    response = api.client.post(BASE + "/reports/" + record["report_ref"] + "/supplement", json=api.body(
        record["write_context"], {"original_revision_ref": record["revision_ref"], "reason": "不能用补齐覆盖原开工时间",
                                  "actual_start": "2026-09-09T09:00:00", "effective_processing_hours": 0.5}))
    assert response.status_code == 409 and all_rows(case.conn) == before
    success(api.client.post(BASE + "/reports/" + record["report_ref"] + "/supplement", json=api.body(
        record["write_context"], {"original_revision_ref": record["revision_ref"], "reason": "只补原记录缺少的工时",
                                  "effective_processing_hours": 1.5})))
    summary = api.read()["data"]["summary"]
    assert summary["effective_processing_hours"] == 1.5 and summary["unknown_hour_reports"] == 0
    report = success(api.client.get("/api/workbench/v1/analytics", query_string={"topic": "records"}))["data"]
    assert report["summary"]["production_reports"] == 1 and "records" not in report["summary"]
    assert report["summary"]["effective_processing_hours"] == 1.5 and report["summary"]["unknown_hour_events"] == 0
    assert report["resources"]["machines"][0]["effective_processing_hours"] == 1.5
    assert report["resources"]["people"][0]["effective_processing_hours"] == 1.5
    execution = api.task()["execution"]
    record = execution["reports"][0]
    assert (record["actual_start"], record["actual_end"], record["completed_quantity"]) == (
        "2026-09-09T08:00:00", "2026-09-09T10:00:00", 10)
    assert record["actual_machine_ref"] == case.ref("machine", "M1") and record["actual_operator_ref"] is None
    assert execution["known_completed_quantity"] == 10 and execution["unknown_record_count"] == 0
    assert execution["data_quality"] == "incomplete"
    before = all_rows(case.conn)
    response = api.client.post(BASE + "/reports/" + record["report_ref"] + "/correct", json=api.body(
        record["write_context"], {"original_revision_ref": record["revision_ref"], "reason": "未知人员仍需当前资格",
                                "actual_operator_ref": case.ref("operator", "O1")}))
    assert response.status_code == 409 and all_rows(case.conn) == before
    # Maintaining hours/remark on an earlier plan's report preserves historical machine/operator actuals.
    with case.ledger.read_snapshot() as ledger_scope:
        original = case.ledger.load(ledger_scope, [record["operation_ref"]])["reports"][record["operation_ref"]][record["report_ref"]][-1]
    damaged = dict(original, revision_ref=new_ref(), sequence=3, previous_revision_ref=original["revision_ref"],
                   action="correct", reason="old accepted correction", values=dict(original["values"],
                   effective_processing_hours=0.5))
    request_key = case.conn.execute("SELECT request_key FROM WorkbenchProductionReportRevisions WHERE revision_ref=?",
                                   (original["revision_ref"],)).fetchone()[0]
    case.conn.execute("BEGIN")
    WorkbenchExecutionReportRepository(case.conn).append_many([damaged], request_key=request_key)
    case.conn.commit()
    assert api.read()["data"]["summary"]["effective_processing_hours"] == 0.5
    record = api.task()["execution"]["reports"][0]
    success(api.client.post(BASE + "/reports/" + record["report_ref"] + "/correct", json=api.body(
        record["write_context"], {"original_revision_ref": record["revision_ref"], "reason": "恢复核对后的有效工时",
                                "effective_processing_hours": 1.5})))
    execution = api.task()["execution"]
    assert execution["known_completed_quantity"] == 10 and execution["unknown_record_count"] == 0
    assert execution["reports"][0]["actual_start"] == "2026-09-09T08:00:00"
    assert api.read()["data"]["summary"]["effective_processing_hours"] == 1.5


def test_file_confirmation_retains_source_after_read_expiry_and_rechecks_write_expiry(field_api, monkeypatch):
    from datetime import datetime

    from core.services.workbench.execution.production_report import WorkbenchProductionReportService
    from web import public_token_registry
    from web.routes.workbench.execution_files import PREVIEW_NAMESPACE
    from web.routes.workbench.read_context import _SCOPE
    from web.runtime_host import install_wall_clock

    api = field_api
    api.create()
    reading = api.read()
    exported = api.client.post(BASE + '/files/export', json={**reading['data']['scope'],
        'snapshot_ref': reading['meta']['snapshot_ref']})
    assert exported.status_code == 200
    preview = success(api.upload(exported.data))
    assert preview['data']['can_confirm']
    with api.app.app_context():
        public_token_registry._registry()[_SCOPE]['tokens'][reading['meta']['snapshot_ref']]['expires_at'] = 0
    confirmed = success(api.client.post(BASE + '/files/confirm', json=api.confirm_body(preview)))
    assert confirmed['result'] == 'unchanged'

    preview = success(api.upload(exported.data))
    ref, before = preview['data']['preview_ref'], all_rows(api.case.conn)
    prepare = WorkbenchProductionReportService.prepare_file_batch
    prepared = []

    def expired_after_prepare(service, *args, **kwargs):
        # The file has been prepared outside the lock; the write-lock guard must still reject expiry.
        prepared.append(prepare(service, *args, **kwargs))
        public_token_registry._registry()[PREVIEW_NAMESPACE]['tokens'][ref]['expires_at'] = 0
        return prepared[-1]

    with monkeypatch.context() as patch:
        patch.setattr(WorkbenchProductionReportService, 'prepare_file_batch', expired_after_prepare)
        response = api.client.post(BASE + '/files/confirm', json=api.confirm_body(preview))
    assert len(prepared) == 1
    assert response.status_code == 409 and response.get_json()['error']['code'] == 'stale_write'
    assert all_rows(api.case.conn) == before

    current_clock = datetime(2026, 9, 8, 12)
    install_wall_clock(api.client.application, lambda: current_clock)
    rejected_preview = success(api.upload(exported.data))
    assert not rejected_preview['data']['can_confirm']
    current_clock = datetime(2026, 9, 10, 12)
    response = api.client.post(BASE + '/files/confirm', json=api.confirm_body(rejected_preview))
    assert response.status_code == 409 and response.get_json()['error']['code'] == 'stale_write'

    valid_preview = success(api.upload(exported.data))
    assert valid_preview['data']['can_confirm']
    current_clock = datetime(2026, 9, 8, 12)
    rollback_response = api.client.post(BASE + '/files/confirm', json=api.confirm_body(valid_preview))
    assert rollback_response.status_code == 409 and rollback_response.get_json()['error']['code'] == 'stale_write'
    assert all_rows(api.case.conn) == before


def _exported_reports(api):
    api.create()
    reading = api.read()
    exported = api.client.post(BASE + '/files/export', json={**reading['data']['scope'],
        'snapshot_ref': reading['meta']['snapshot_ref']})
    assert exported.status_code == 200
    return exported.data


def test_file_preview_checks_rows_at_the_one_time_its_response_reports(field_api):
    """只读预检按入口那一次取时核对文件行，与响应快照时间一致：入口之后墙钟再往后走也不改判。"""
    from datetime import datetime

    from web.runtime_host import install_wall_clock

    api = field_api
    content = _exported_reports(api)  # 已有报工的实际时间在 2026-09-09
    readings = []

    def advancing_clock():
        readings.append(None)
        return datetime(2026, 9, 8, 12) if len(readings) == 1 else datetime(2026, 9, 10, 12)

    install_wall_clock(api.client.application, advancing_clock)
    preview = success(api.upload(content))
    assert readings == [None]
    assert preview['meta']['as_of'] == '2026-09-08T12:00:00'
    assert not preview['data']['can_confirm']
    assert [error['message'] for row in preview['data']['rows'] for error in row['errors']] == ['实际时间不能晚于当前时间。']


def test_file_confirm_checks_rows_at_a_time_read_inside_its_read_snapshot(field_api):
    """确认每轮在读快照里（首条读已定格快照）取这一轮的业务判断时间；录入时间另在写锁里取。"""
    from datetime import datetime

    from flask import g

    from web.runtime_host import install_wall_clock

    api = field_api
    statements = traced_statements(api)
    preview = success(api.upload(_exported_reports(api)))
    readings = []

    def clock():
        readings.append((g.db.in_transaction, len(statements)))
        return datetime.now()

    def phase(issued):
        """取时那一刻所在的事务（最近一次 BEGIN 的写法），以及这个事务里是否已经发出过读。"""
        begin = max(index for index, sql in enumerate(issued) if sql.startswith('BEGIN'))
        return issued[begin], any(sql.lstrip().upper().startswith(('SELECT', 'WITH')) for sql in issued[begin + 1:])

    install_wall_clock(api.client.application, clock)
    statements.clear()
    confirmed = success(api.client.post(BASE + '/files/confirm', json=api.confirm_body(preview)))
    assert confirmed['result'] == 'unchanged'
    # 第一次在读快照里、首条读之后取；第二次在写锁事务里取。
    assert [(in_transaction, phase(statements[:issued])) for in_transaction, issued in readings] == [
        (True, ('BEGIN', True)), (True, ('BEGIN IMMEDIATE', True))]


def test_report_by_an_operator_not_authorized_for_the_machine_shows_the_plain_message(field_api):
    api = field_api
    OperatorMachineRepository(api.case.conn).remove('O1', 'M1')
    api.case.conn.commit()
    task = api.task()
    before = all_rows(api.case.conn)
    body = api.body(task['execution']['write_context'], api.case.values(2))
    response = api.client.post(BASE + '/tasks/' + task['task_ref'] + '/reports', json=body)
    assert response.status_code == 409, response.get_data(as_text=True)
    error = response.get_json()['error']
    # O1 没登记技能也没有 M1 的授权：普通拒绝，不给临时顶班或永久授权的二选一；报工文案不提排产。
    assert error['code'] == 'constraint_conflict'
    assert error['message'] == ('人员“O1”还没有设备“M1”的操作授权，也没有登记技能。'
                                '请先在人员或设备资料里维护技能或授权，再来报工。')
    assert all_rows(api.case.conn) == before


def _report_rejection(response, paths, message):
    assert response.status_code == 422, response.get_data(as_text=True)
    error = response.get_json()['error']
    assert (error['code'], error['message']) == ('invalid_input', message)
    assert error['fields'] == [{'path': path, 'message': message} for path in paths]


@pytest.mark.parametrize(('patch', 'paths', 'message'), [
    ({'completed_quantity': 1.5}, ['completed_quantity'], '完成数量请填 0 或正整数；不填就留空。'),
    ({'actual_start': '2026-09-09 08:00'}, ['actual_start'], '实际时间格式不对，请按 2026-09-13 08:30:00 这样填写。'),
    ({'actual_end': '2026-02-30T08:00:00'}, ['actual_end'], '实际时间不是有效日期。'),
    ({'remark': 'x' * 2001}, ['remark'], '报工里的文字填写不对或太长。'),
    ({'declared_operator': 7}, ['declared_operator'], '报工里的文字填写不对或太长。'),
    ({'actual_start': '2099-01-01T08:00:00', 'actual_end': '2099-01-01T09:00:00'}, ['actual_start', 'actual_end'],
     '实际时间不能晚于当前时间。'),
    ({'actual_end': '2026-09-09T07:00:00'}, ['actual_end'], '实际结束不能早于实际开始。'),
    ({'effective_processing_hours': 3}, ['effective_processing_hours'], '有效加工小时不能超过实际起止时间的时长。'),
], ids=['quantity', 'time-shape', 'time-day', 'remark', 'operator', 'future', 'reversed', 'over-span'])
def test_report_rejection_points_at_the_report_field(field_api, patch, paths, message):
    api = field_api
    task = api.task()
    before = all_rows(api.case.conn)
    body = api.body(task['execution']['write_context'], api.case.values(2, **patch))
    _report_rejection(api.client.post(BASE + '/tasks/' + task['task_ref'] + '/reports', json=body), paths, message)
    assert all_rows(api.case.conn) == before


def test_correction_and_void_reasons_point_at_the_reason_field_and_a_supplement_needs_none(field_api):
    api = field_api
    api.create({'actual_start': '2026-09-01T08:00:00'})
    record = api.task()['execution']['reports'][0]
    before = all_rows(api.case.conn)
    body = api.body(record['write_context'], {'original_revision_ref': record['revision_ref'], 'reason': ' ',
                                              'completed_quantity': 1})
    _report_rejection(api.client.post(BASE + '/reports/' + record['report_ref'] + '/correct', json=body),
                      ['reason'], '更正报工必须填写原因。')
    payload = {'original_revision_ref': record['revision_ref'], 'reason': ' ', 'declared_operator': '班组长'}
    _report_rejection(api.client.post(BASE + '/reports/' + record['report_ref'] + '/void-preview', json={'input': payload}),
                      ['reason'], '请填写撤销原因，原报工和更正记录会保留。')
    assert all_rows(api.case.conn) == before

    # 补齐只填原来空着的项，不写原因（或只填空白）自动记缺省说明，回执与历史同源；原样重传 unchanged 不造新修订或说明。
    body = api.body(record['write_context'], {'original_revision_ref': record['revision_ref'], 'completed_quantity': 1})
    supplemented = success(api.client.post(BASE + '/reports/' + record['report_ref'] + '/supplement', json=body))
    assert supplemented['result'] == 'committed'
    assert supplemented['data']['rows'][0]['reason'] == '表单补齐原报工'
    record = api.task()['execution']['reports'][0]
    history = record['correction_history']
    assert [(item['action'], item['reason']) for item in history] == [('create', ''), ('supplement', '表单补齐原报工')]

    # 原样重传：unchanged，不产生新修订，回执 reason 为空串。
    same_body = api.body(record['write_context'], {'original_revision_ref': record['revision_ref'], 'completed_quantity': 1})
    unchanged = success(api.client.post(BASE + '/reports/' + record['report_ref'] + '/supplement', json=same_body))
    assert unchanged['result'] == 'unchanged'
    assert unchanged['data']['rows'][0]['reason'] == ''
    assert len(api.task()['execution']['reports'][0]['correction_history']) == 2

    # 补齐只填纯空白原因同样记缺省说明；手写原因则原样保留。
    blank_reason_body = api.body(
        record['write_context'],
        {'original_revision_ref': record['revision_ref'], 'reason': '   ', 'actual_end': '2026-09-01T09:00:00'},
    )
    blank_reason_res = success(api.client.post(BASE + '/reports/' + record['report_ref'] + '/supplement', json=blank_reason_body))
    assert blank_reason_res['result'] == 'committed'
    assert blank_reason_res['data']['rows'][0]['reason'] == '表单补齐原报工'

    record = api.task()['execution']['reports'][0]
    explicit_body = api.body(
        record['write_context'],
        {'original_revision_ref': record['revision_ref'], 'reason': '夜班补录', 'remark': '已核对'},
    )
    explicit_res = success(api.client.post(BASE + '/reports/' + record['report_ref'] + '/supplement', json=explicit_body))
    assert explicit_res['result'] == 'committed'
    assert explicit_res['data']['rows'][0]['reason'] == '夜班补录'
    history = api.task()['execution']['reports'][0]['correction_history']
    assert [(item['action'], item['reason']) for item in history] == [
        ('create', ''),
        ('supplement', '表单补齐原报工'),
        ('supplement', '表单补齐原报工'),
        ('supplement', '夜班补录'),
    ]


def test_field_workspace_pagination_rejects_oversized_non_ascii_and_leading_zero_inputs(field_api):
    import pytest

    from core.models.workbench_command import WorkbenchCommandRejected
    from core.services.workbench.execution.field_workspace_scope import page_input

    # The read body is JSON: page and size are numbers, so digit strings are refused like any other text.
    for bad_query in (
        {'page': 0},
        {'page': '1'},
        {'page': '１'},
        {'page': -1},
        {'page': 100001},
        {'page': int('9' * 6000)},
        {'size': 0},
        {'size': '20'},
        {'size': '２０'},
        {'size': 101},
        {'size': int('9' * 6000)},
    ):
        response = field_api.client.post(BASE + '/tasks', json=bad_query)
        assert response.status_code == 400
        assert response.get_json()['error']['code'] == 'invalid_input'

    for bad_raw in ({'page': 10 ** 5000}, {'page': True}, {'size': False}, {'size': 1.0}):
        with pytest.raises(WorkbenchCommandRejected) as exc_info:
            page_input(bad_raw)
        assert exc_info.value.status == 400 and exc_info.value.code == 'invalid_input'

    assert page_input({'page': 100000, 'size': 100}) == (100000, 100)
    first_wide = field_api.read(page=1, size=100)['data']
    assert first_wide['page']['number'] == 1 and first_wide['page']['size'] == 100


def test_external_operation_template_preserves_incomplete_row_and_allocates_new_row_when_three_fields_complete(field_api):
    from tests.workbench.execution_ledger_support import publish_official_plan

    api = field_api
    conn = api.case.conn
    conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('T_EXT','热处理','external')")
    conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','外协一厂')")
    ext_op_id = conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_us) "
        "VALUES ('OP_EXT','B1',2,'T_EXT','热处理','external','S1',172800000000)"
    ).lastrowid
    publish_official_plan(
        conn,
        2,
        [{"op_id": ext_op_id, "machine_id": None, "operator_id": None,
          "start_time": "2026-09-02T08:00:00", "end_time": "2026-09-04T08:00:00"}],
    )
    conn.commit()

    # ② 若已有外协报工缺必填项（如 actual_end 为空），/files/template 仍带出原报工单号供补齐。
    ext_task = api.task()
    assert ext_task['source'] == 'external'
    # 列表与详情都带计划基准行冻结的外协供应商；供应商改名后仍是这一版冻结的名称。
    conn.execute("UPDATE Suppliers SET name='外协一厂新名' WHERE supplier_id='S1'")
    conn.commit()
    listed, detailed = api.read()['data']['tasks'][0], api.task()
    for task in (listed, detailed):
        assert (task['planned_supplier_ref'], task['planned_supplier_label']) == (api.case.ref('supplier', 'S1'), '外协一厂')
        assert task['planned_machine_ref'] is None and task['planned_operator_ref'] is None
    api.create({'actual_start': '2026-09-02T08:00:00', 'completed_quantity': 4}, ext_task)
    first_report = api.task()['execution']['reports'][0]
    first_report_no = first_report['report_no']
    assert api.task()['execution']['records_complete'] is False

    reading = api.read()
    template_incomplete = api.client.post(
        BASE + '/files/template',
        json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']},
    )
    assert template_incomplete.status_code == 200
    book = load_workbook(BytesIO(template_incomplete.data))
    sheet = book.worksheets[0]
    assert sheet.max_row == 2
    assert sheet.cell(2, 1).value == first_report_no
    assert sheet.cell(2, 4).value == '4'
    assert sheet.cell(2, 6).value is None
    sheet.cell(2, 6, '2026-09-03 08:00:00')
    supplement_buf = BytesIO()
    book.save(supplement_buf)
    book.close()

    supplement_preview = success(api.upload(supplement_buf.getvalue()))
    assert supplement_preview['data']['can_confirm'] is True
    assert supplement_preview['data']['rows'][0]['result'] == 'supplement'
    confirmed_supplement = success(api.client.post(BASE + '/files/confirm', json=api.confirm_body(supplement_preview)))
    assert confirmed_supplement['result'] == 'committed'
    assert confirmed_supplement['data']['rows'][0]['reason'] == 'Excel 导入补齐原报工'
    assert api.task()['execution']['reports'][0]['correction_history'][-1]['reason'] == 'Excel 导入补齐原报工'

    # ① 外协工序目标数量 10、已有一条起止与数量齐全的完整报工（数量 4，外协不填有效工时）时，下载 /files/template
    # 生成全新 BG-T-... 单号空白行，填写本次数量 6 后经 /files/preview + /files/confirm 成功新增第 2 条外协报工且不触发
    # supplement 覆盖冲突。
    after_first = api.task()['execution']
    assert after_first['target_quantity'] == 10 and after_first['known_completed_quantity'] == 4
    assert after_first['records_complete'] is True and after_first['execution_state'] == 'partial'

    reading = api.read()
    template_complete = api.client.post(
        BASE + '/files/template',
        json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']},
    )
    assert template_complete.status_code == 200
    book2 = load_workbook(BytesIO(template_complete.data))
    sheet2 = book2.worksheets[0]
    assert sheet2.max_row == 2
    second_report_no = sheet2.cell(2, 1).value
    assert isinstance(second_report_no, str) and second_report_no.startswith('BG-T-')
    assert second_report_no != first_report_no
    assert [sheet2.cell(2, col).value for col in range(4, 10)] == [None] * 6

    sheet2.cell(2, 4, 6)
    sheet2.cell(2, 5, '2026-09-03 09:00:00')
    sheet2.cell(2, 6, '2026-09-04 08:00:00')
    second_buf = BytesIO()
    book2.save(second_buf)
    book2.close()

    second_preview = success(api.upload(second_buf.getvalue()))
    assert second_preview['data']['can_confirm'] is True
    assert second_preview['data']['rows'][0]['result'] == 'create'
    assert second_preview['data']['summary'] == {'total': 1, 'blank': 0, 'rejected': 0, 'changed': 1, 'unchanged': 0}
    confirmed_second = success(api.client.post(BASE + '/files/confirm', json=api.confirm_body(second_preview)))
    assert confirmed_second['result'] == 'committed'

    final_exec = api.task()['execution']
    assert final_exec['execution_state'] == 'complete'
    assert final_exec['known_completed_quantity'] == 10 and final_exec['remaining_quantity'] == 0
    assert final_exec['records_complete'] is True and final_exec['data_quality'] == 'complete'
    assert [(r['report_no'], r['completed_quantity']) for r in final_exec['reports']] == [
        (first_report_no, 4),
        (second_report_no, 6),
    ]


def test_external_template_row_estimate_counts_only_the_report_still_to_supplement(field_api):
    """外协报工本就不填设备人员和有效工时：同一道外协工序一条只填起止与数量的完整报工、一条缺完工时间的待补报工时，
    模板只带出待补的那条，导出前的行数核对也只算它。"""
    from tests.workbench.execution_ledger_support import publish_official_plan

    api = field_api
    conn = api.case.conn
    conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('T_EXT','热处理','external')")
    conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','外协一厂')")
    ext_op_id = conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_us) "
        "VALUES ('OP_EXT','B1',2,'T_EXT','热处理','external','S1',172800000000)"
    ).lastrowid
    publish_official_plan(conn, 2, [{"op_id": ext_op_id, "machine_id": None, "operator_id": None,
                                     "start_time": "2026-09-02T08:00:00", "end_time": "2026-09-04T08:00:00"}])
    conn.commit()
    ext_task = api.task()
    api.create({'actual_start': '2026-09-02T08:00:00', 'actual_end': '2026-09-03T08:00:00', 'completed_quantity': 4},
               ext_task)
    api.create({'actual_start': '2026-09-03T08:00:00', 'completed_quantity': 3}, ext_task)
    pending, = [report['report_no'] for report in api.task()['execution']['reports'] if report['actual_end'] is None]

    reader = FieldWorkspaceService(conn)
    with reader.read_snapshot() as ws_scope:
        read = reader.prepare_read(ws_scope, normalize_scope({}))
        cohort = reader.export_cohort(ws_scope, read, template=True, row_limit=1)
    assert [[report.report_no for report in task['template_reports']] for task in cohort['tasks']] == [[pending]]


def test_template_row_with_only_effective_hours_is_a_new_internal_report(field_api):
    """外协不再要求有效工时，但有效工时仍算 Excel 新增行的实际数据：自制工序的模板新单号行只填有效工时，照常新增。"""
    api = field_api
    reading = api.read()
    template = api.client.post(BASE + '/files/template',
                               json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']})
    assert template.status_code == 200
    book = load_workbook(BytesIO(template.data))
    book.worksheets[0].cell(2, 7, 1.5)
    hours_only = BytesIO()
    book.save(hours_only)
    book.close()
    preview = success(api.upload(hours_only.getvalue()))['data']
    assert preview['can_confirm'] and [row['result'] for row in preview['rows']] == ['create']


def test_template_row_with_only_a_remark_is_not_a_new_report(field_api):
    """模板新单号行的实际设备/人员默认留空，计划设备/人员写在末尾只读参考列；原样不动是空白行，只写备注不能新增报工。"""
    api = field_api
    reading = api.read()
    template = api.client.post(BASE + '/files/template',
                               json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']})
    assert template.status_code == 200
    content = template.data
    book = load_workbook(BytesIO(content))
    sheet = book.worksheets[0]
    assert sheet.cell(2, 1).value.startswith('BG-T-')
    assert [sheet.cell(2, column).value for column in range(4, 11)] == [None, None, None, None, None, None, None]
    assert (sheet.cell(2, 15).value, sheet.cell(2, 16).value) == ('M1', 'O1')
    untouched = success(api.upload(content))['data']
    assert [row['result'] for row in untouched['rows']] == ['blank'] and not untouched['can_confirm']

    sheet.cell(2, 10, '只写了备注')
    remarked = BytesIO()
    book.save(remarked)
    book.close()
    before = all_rows(api.case.conn)
    preview = success(api.upload(remarked.getvalue()))['data']
    assert not preview['can_confirm'] and [row['result'] for row in preview['rows']] == ['rejected']
    assert (preview['rows'][0]['errors'][0]['code'], preview['rows'][0]['errors'][0]['message']) == (
        'invalid_input', '报工至少要填一项实际数据。')
    assert all_rows(api.case.conn) == before and api.task()['execution']['reports'] == []


def test_void_preview_does_not_issue_write_tokens_for_downstream_operations(ledger_case):
    from web import public_token_registry
    from web.routes.workbench.write_context import _SCOPE as WRITE_SCOPE

    case = ledger_case
    downstream = case.op("OP2", seq=2)
    case.plan(2, [case.op_id, downstream])
    api = FieldAPI(case)
    first_task = next(row for row in api.read()["data"]["tasks"] if row["sequence"] == 1)
    api.create(case.values(4), first_task)
    report = next(row for row in api.read()["data"]["tasks"] if row["sequence"] == 1)["execution"]["reports"][0]

    with api.app.app_context():
        before_tokens = set(public_token_registry._registry().get(WRITE_SCOPE, {}).get("tokens", ()))

    preview = success(
        api.client.post(
            BASE + "/reports/" + report["report_ref"] + "/void-preview",
            json={
                "input": {
                    "original_revision_ref": report["revision_ref"],
                    "reason": "核对下游影响",
                    "declared_operator": "Foreman",
                }
            },
        )
    )["data"]

    with api.app.app_context():
        after_tokens = set(public_token_registry._registry()[WRITE_SCOPE]["tokens"])

    assert after_tokens - before_tokens == {preview["write_context"]["write_token"]}


def test_unreported_task_stays_unreported_and_summary_sums_decimal_hours_exactly(ledger_case):
    # 批次数量由 Batches 的 CHECK 定为正整数，没有目标数量为 0 的工序。
    case = ledger_case
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B_IDLE','P1',1)")
    idle_op = case.op("OP_IDLE", seq=1, batch="B_IDLE")
    second_op = case.op("OP2", seq=2, batch="B1")
    case.plan(2, [case.op_id, second_op, idle_op])
    api = FieldAPI(case)

    idle_reading = api.read(batch_ids=["B_IDLE"])["data"]
    assert idle_reading["summary"]["state_counts"]["unreported"] == 1
    assert idle_reading["summary"]["complete"] == 0
    assert idle_reading["tasks"][0]["execution"]["execution_state"] == "unreported"

    first_task = next(row for row in api.read()["data"]["tasks"] if row["batch_id"] == "B1" and row["sequence"] == 1)
    second_task = next(row for row in api.read()["data"]["tasks"] if row["batch_id"] == "B1" and row["sequence"] == 2)
    api.create(case.values(1, effective_processing_hours=0.1), first_task)
    api.create(case.values(1, effective_processing_hours=0.2), second_task)

    partial_filtered = api.read(state="partial")["data"]
    assert partial_filtered["summary"]["state_scope_tasks"] == 3
    assert partial_filtered["summary"]["state_counts"] == {
        "unreported": 1,
        "started": 0,
        "partial": 2,
        "complete": 0,
    }
    assert partial_filtered["summary"]["tasks"] == 2
    assert partial_filtered["summary"]["reports"] == 2
    assert partial_filtered["summary"]["known_effective_processing_hours"] == 0.3
    assert partial_filtered["summary"]["effective_processing_hours"] == 0.3


def test_finish_date_upper_bound_filter_succeeds_across_list_detail_and_cohort(ledger_case):
    case = ledger_case
    case.plan(2, [case.op_id], start="2026-10-01T08:00:00", end="2026-10-01T23:59:59")
    api = FieldAPI(case)

    date_scope = {"plan_finish_date_from": "2026-09-30", "plan_finish_date_to": "2026-10-01"}
    listing = api.read(**date_scope)
    assert len(listing["data"]["tasks"]) == 1
    task_ref = listing["data"]["tasks"][0]["task_ref"]

    detail = api.read("/tasks/" + task_ref, **date_scope)
    assert detail["data"]["task"]["task_ref"] == task_ref

    query = {**listing["data"]["scope"], "snapshot_ref": listing["meta"]["snapshot_ref"]}
    exported = api.client.post(BASE + "/files/export", json=query)
    assert exported.status_code == 200
    template = api.client.post(BASE + "/files/template", json=query)
    assert template.status_code == 200

    from core.models.workbench_field_report_file import ROW_LIMIT

    service = FieldWorkspaceService(case.conn)
    with service.read_snapshot() as ws_scope:
        cohort_data = service.export_cohort(
            ws_scope,
            service.prepare_read(ws_scope, normalize_scope(dict(date_scope))),
            template=False,
            row_limit=ROW_LIMIT,
        )
    assert [row["task_ref"] for row in cohort_data["tasks"]] == [task_ref]

    repo = WorkbenchReportFactsRepository(case.conn)
    plan_rows = repo.plan_rows(
        2, repo.closed_out_batch_ids(2), finish_bounds_us=plan_finish_bounds_us(date(2026, 9, 30), date(2026, 10, 1)),
        batch_id=None, limit=10,
    )
    assert [row["task_ref"] for row in plan_rows] == [task_ref]


def _rejected(response, status, code):
    assert response.status_code == status, response.get_data(as_text=True)
    assert response.get_json()['error']['code'] == code
    return response.get_json()['error']


def _outsourcing_receipt(case, api, operation_ref):
    """Confirm a real outsourcing dispatch for ``operation_ref`` and return the committed receipt data."""
    from core.services.workbench.outsourcing.commands import WorkbenchOutsourcingCommandService
    from tests.workbench.execution_ledger_support import NOW
    from web.routes.workbench.write_context import admit_write_context, issue_write_context

    with api.app.app_context():
        writer = WorkbenchOutsourcingCommandService(case.conn, clock=lambda: NOW, actor_provider=lambda: 'local-operator',
                                                    context_factory=issue_write_context)
        preview = writer.preview({
            'target': {'kind': 'single', 'batch_ref': case.ref('batch', 'B1'), 'supplier_ref': case.ref('supplier', 'S1'),
                       'operation_refs': [operation_ref]},
            'sent': '2026-09-07T09:00:00', 'planned': '2026-09-09T12:00:00',
            'confirmedState': 'in_transit', 'declared_operator': '发货员', 'reason': '核对发货单'}, now=NOW)
        assert 'execution' not in preview
        token = preview['write_context']['write_token']
        receipt = writer.execute(preview['input'], request_key='outsourcing-field-lookup-0001',
                                 admit_context=lambda subject, action: admit_write_context(token, subject, action))
        assert 'execution' not in receipt['data']
    return receipt['data']


def test_outsourcing_receipt_finds_its_current_official_task_by_operation_alone(ledger_case):
    from tests.workbench.execution_ledger_support import publish_official_plan

    case = ledger_case
    conn = case.conn
    conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('T_EXT','热处理','external')")
    conn.execute("INSERT INTO Suppliers(supplier_id,name,default_ext_us) VALUES ('S1','外协一厂',172800000000)")
    conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','T_EXT')")
    external = conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_us) "
        "VALUES ('OP_EXT','B1',2,'T_EXT','热处理','external','S1',172800000000)"
    ).lastrowid
    unscheduled = case.op('OP_LATER', seq=3)
    publish_official_plan(conn, 2, [
        {'op_id': case.op_id, 'machine_id': 'M1', 'operator_id': 'O1',
         'start_time': '2026-09-06T08:00:00', 'end_time': '2026-09-06T10:00:00'},
        {'op_id': external, 'machine_id': None, 'operator_id': None,
         'start_time': '2026-09-07T09:00:00', 'end_time': '2026-09-09T12:00:00'},
    ])
    conn.commit()
    api = FieldAPI(case)
    first, task = api.read()['data']['tasks']
    receipt_data = _outsourcing_receipt(case, api, task['operation_ref'])
    op_refs = [row['operation_ref'] for row in receipt_data['target']['operations']]
    assert op_refs == [task['operation_ref']]

    # 外协回执按工序永久编号定位当前正式任务所在的那一页，再从任务详情取写令牌登记报工。
    found = success(api.client.post(BASE + '/tasks', json={'operation_ref': op_refs[0], 'size': 1}))['data']
    assert found['page']['number'] == 2 and [row['task_ref'] for row in found['tasks']] == [task['task_ref']]
    assert 'write_context' not in found['tasks'][0]['execution']
    detail_path = BASE + '/tasks/' + task['task_ref']
    detail = success(api.client.post(detail_path, json={'operation_ref': op_refs[0]}))['data']['task']
    context = detail['execution']['write_context']
    assert context['write_token'] and context['capabilities'] == {'create': True}
    command_path = detail_path + '/reports'
    saved = success(api.client.post(command_path, json=api.body(context, {
        'actual_start': '2026-09-07T09:00:00', 'actual_end': '2026-09-09T12:00:00',
        'completed_quantity': 10})))
    assert saved['result'] == 'committed'

    before = all_rows(conn)
    unscheduled_ref = conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=?",
                                   (str(unscheduled),)).fetchone()[0]
    # 本版没有安排的工序、当前筛选范围外的工序都按“不在当前范围”处理。
    for body in ({'operation_ref': unscheduled_ref}, {'operation_ref': task['operation_ref'], 'batch_ids': ['B_OTHER']}):
        _rejected(api.client.post(BASE + '/tasks', json=body), 404, 'entity_not_found')
    # 同时给任务和工序时仍核对两者是同一条安排；详情地址里的任务同样要和请求体对得上。
    _rejected(api.client.post(BASE + '/tasks', json={'task_ref': first['task_ref'], 'operation_ref': task['operation_ref']}),
              409, 'constraint_conflict')
    _rejected(api.client.post(detail_path, json={'operation_ref': first['operation_ref']}), 409, 'constraint_conflict')
    _rejected(api.client.post(detail_path, json={'task_ref': first['task_ref']}), 409, 'constraint_conflict')
    for key in ('task_ref', 'operation_ref'):
        _rejected(api.client.post(BASE + '/tasks', json={key: 'not-a-ref'}), 400, 'invalid_input')
    assert all_rows(conn) == before


@pytest.mark.parametrize(('scope', 'expected_message'), [
    ({'plan_finish_date_from': '２０２６-09-09', 'plan_finish_date_to': '2026-09-09'}, '计划日期或时间范围无效。'),
    ({'range_start': '２０２６-09-09T08:00:00', 'range_end': '2026-09-09T10:00:00'},
     '时间格式不对，请按 2026-09-13T08:30:00 这样填写。'),
], ids=['finish-date', 'time-range'])
def test_full_width_digits_in_field_dates_are_rejected_as_invalid_input(field_api, scope, expected_message):
    # 全角数字过去能过 \d 与 strptime，到下游按 ISO 解析才炸成 500。
    for suffix in ('/tasks', '/files/export'):
        error = _rejected(field_api.client.post(BASE + suffix, json=dict(scope, snapshot_ref='s' * 32)
                                                if suffix != '/tasks' else scope), 400, 'invalid_input')
        assert error['message'] == expected_message


def test_reversed_finish_dates_are_rejected_with_the_order_message(field_api):
    scope = {'plan_finish_date_from': '2026-09-10', 'plan_finish_date_to': '2026-09-09'}
    error = _rejected(field_api.client.post(BASE + '/tasks', json=scope), 400, 'invalid_input')
    assert error['message'] == '计划范围起止顺序无效。'


@pytest.mark.parametrize('scope', [
    {'plan_ref': ''},
    {'resource_ref': ''},
    {'resource_type': 'machine', 'resource_ref': ''},
    {'range_start': '', 'range_end': ''},
    {'range_start': ''},
    {'plan_finish_date_from': '', 'plan_finish_date_to': ''},
    {'plan_finish_date_from': ''},
], ids=['empty-plan-ref', 'empty-resource-ref', 'empty-typed-resource-ref', 'empty-range-pair', 'empty-range-single', 'empty-date-pair', 'empty-date-single'])
def test_empty_string_time_and_date_bounds_are_rejected_as_invalid_input(field_api, scope):
    """R6-MIN03：显式传入空串的引用与时间/日期边界不得静默过滤，须统一返回 400 invalid_input。"""
    _rejected(field_api.client.post(BASE + '/tasks', json=scope), 400, 'invalid_input')


def test_field_task_detail_marks_recorded_plan_relation_current_earlier_and_later(tmp_path):
    conn = current_database(tmp_path / 'field-plan-relation.sqlite')
    try:
        conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T1','Turning')")
        conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M1','Lathe')")
        conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T1')")
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O1','Operator')")
        conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M1')")
        conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P1','Part')")
        conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B1','P1',10)")
        case = LedgerCase(conn)
        # 建 v1 前即设置匹配 2 小时排程段的定额（10 * 0.2 = 2.0h），不排零定额正时长假夹具。
        case.op_id = conn.execute(
            "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
            "VALUES ('OP1','B1',1,'T1','Turning','internal',0,720000000)"
        ).lastrowid
        case.plan(1, [case.op_id], start='2026-09-09T08:00:00', end='2026-09-09T10:00:00')
        api = FieldAPI(case)
        v1_plan = case.plan_ref(1)
        v1_task = case.task(1, case.op_id)
        api.create(
            case.values(
                4,
                actual_start='2026-09-09T08:00:00',
                actual_end='2026-09-09T09:00:00',
                effective_processing_hours=0.5,
            ),
            api.task(),
        )
        # 合法撤销 v1 报工后工序恢复未开工，再合法发布改期（同为 2 小时）的 v2 并登记 v2 报工。
        v1_initial = api.read('/tasks/' + v1_task, plan_ref=v1_plan)['data']['task']['execution']
        v1_report = v1_initial['reports'][0]
        void_input = {
            'original_revision_ref': v1_report['revision_ref'],
            'reason': '重排前作废',
            'declared_operator': '班组长',
        }
        void_preview = success(
            api.client.post(
                BASE + '/reports/' + v1_report['report_ref'] + '/void-preview',
                json={'input': void_input},
            )
        )['data']
        success(
            api.client.post(
                BASE + '/reports/' + v1_report['report_ref'] + '/void',
                json=api.body(void_preview['write_context'], void_input),
            )
        )

        case.plan(2, [case.op_id], start='2026-09-09T10:00:00', end='2026-09-09T12:00:00')
        v2_plan = case.plan_ref(2)
        v2_task = case.task(2, case.op_id)
        api.create(
            case.values(
                6,
                actual_start='2026-09-09T10:00:00',
                actual_end='2026-09-09T11:00:00',
                effective_processing_hours=0.5,
            ),
            api.task(),
        )

        v2_list = api.read('/tasks', plan_ref=v2_plan)['data']['tasks'][0]['execution']
        v2_detail = api.read('/tasks/' + v2_task, plan_ref=v2_plan)['data']['task']['execution']
        v1_detail = api.read('/tasks/' + v1_task, plan_ref=v1_plan)['data']['task']['execution']

        assert all('recorded_plan_relation' not in r for r in v2_list['reports'])
        assert [
            (r['recorded_against_plan_ref'], r['recorded_plan_relation'])
            for r in v2_detail['reports']
        ] == [(v2_plan, 'current')]
        assert [
            (item['report']['recorded_against_plan_ref'], item['report']['recorded_plan_relation'])
            for item in v2_detail['voided_reports']
        ] == [(v1_plan, 'earlier')]
        assert [
            (r['recorded_against_plan_ref'], r['recorded_plan_relation'])
            for r in v1_detail['reports']
        ] == [(v2_plan, 'later')]
        assert [
            (item['report']['recorded_against_plan_ref'], item['report']['recorded_plan_relation'])
            for item in v1_detail['voided_reports']
        ] == [(v1_plan, 'current')]
    finally:
        conn.close()


def test_execution_seed_keeps_original_planned_basis_in_field_workspace(ledger_case):
    """重排沿用实绩写入 execution_seed 后，现场工作台的计划起止、计划设备筛选/搜索与计划完工日筛选仍命中原计划基准。"""
    from tests.workbench.execution_ledger_support import publish_official_plan

    case = ledger_case
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Mill')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2')")
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B_NEXT','P1',5)")
    other_op = case.op("OP_NEXT", batch="B_NEXT")
    case.conn.commit()
    # v1 计划在 2026-09-09 08:00-10:00、M1(Lathe)；现场在 M2(Mill)、2026-09-10 09:00-11:30 报工完工。
    v1_task = case.task(1, case.op_id)
    case.command(
        "create",
        v1_task,
        case.values(
            10,
            actual_start="2026-09-10T09:00:00",
            actual_end="2026-09-10T11:30:00",
            actual_machine_ref=case.ref("machine", "M2"),
        ),
    )
    publish_official_plan(
        case.conn,
        2,
        [
            {
                "op_id": case.op_id,
                "machine_id": "M2",
                "operator_id": "O1",
                "start_time": "2026-09-10T09:00:00",
                "end_time": "2026-09-10T11:30:00",
                "basis_kind": "execution_seed",
            },
            {
                "op_id": other_op,
                "machine_id": "M2",
                "operator_id": "O1",
                "start_time": "2026-09-10T13:00:00",
                "end_time": "2026-09-10T15:00:00",
            },
        ],
    )
    case.conn.commit()
    v2_task = case.task(2, case.op_id)
    other_task = case.task(2, other_op)
    api = FieldAPI(case)

    listed = api.read()["data"]["tasks"]
    (seed_row,) = [row for row in listed if row["task_ref"] == v2_task]
    assert (seed_row["planned_start"], seed_row["planned_end"], seed_row["planned_machine_ref"]) == (
        "2026-09-09T08:00:00",
        "2026-09-09T10:00:00",
        case.ref("machine", "M1"),
    )
    # 按原计划设备名 Lathe 搜索、按原计划设备 M1 筛选、按原计划完工日 09-09 筛选、按 09-09 时间窗筛选均命中。
    assert [r["task_ref"] for r in api.read(query="Lathe")["data"]["tasks"]] == [v2_task]
    assert [
        r["task_ref"]
        for r in api.read(resource_type="machine", resource_ref=case.ref("machine", "M1"))["data"]["tasks"]
    ] == [v2_task]
    assert [
        r["task_ref"]
        for r in api.read(plan_finish_date_from="2026-09-09", plan_finish_date_to="2026-09-09")["data"]["tasks"]
    ] == [v2_task]
    assert [
        r["task_ref"]
        for r in api.read(range_start="2026-09-09T00:00:00", range_end="2026-09-10T00:00:00")["data"]["tasks"]
    ] == [v2_task]
    # 09-10 计划完工日只命中新排的 B_NEXT，不把按实绩写在 09-10 的种子行算成 09-10 计划完工。
    assert [
        r["task_ref"]
        for r in api.read(plan_finish_date_from="2026-09-10", plan_finish_date_to="2026-09-10")["data"]["tasks"]
    ] == [other_task]


def test_field_tasks_check_task_ref_handles_in_scope_out_of_scope_and_no_plan(ledger_case):
    """MAJOR 7：列表端点 check_task_ref 在界时跳页并标 in_scope=True，出界或无计划时不抛 404 且夹逼页码并标 in_scope=False。"""
    from tests.workbench.execution_ledger_support import END, START, publish_official_plan

    case = ledger_case
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',10)")
    b2_op = case.op("B2-OP1", batch="B2")
    publish_official_plan(
        case.conn,
        2,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1", "start_time": START, "end_time": END},
            {"op_id": b2_op, "machine_id": "M1", "operator_id": "O1", "start_time": END, "end_time": "2026-09-09T12:00:00"},
        ],
    )
    case.conn.commit()
    b1_task = case.task(2, case.op_id)
    b2_task = case.task(2, b2_op)
    api = FieldAPI(case)

    # 未传 check_task_ref 时返回不含 checked_task。
    plain = api.read(size=1)["data"]
    assert "checked_task" not in plain

    # 1. 在界命中：请求第 1 页但 check_task_ref 在第 2 页，自动定位至第 2 页并附 in_scope=True。
    in_scope = api.read(size=1, page=1, check_task_ref=b2_task)["data"]
    assert in_scope["checked_task"] == {"task_ref": b2_task, "in_scope": True}
    assert in_scope["page"]["number"] == 2
    assert [row["task_ref"] for row in in_scope["tasks"]] == [b2_task]

    # 2. 离开当前筛选范围：不抛 404，旧页码 9 被夹逼到 pages=1，返回当前筛选页并附 in_scope=False。
    out_of_scope = api.read(batch_ids=["B1"], size=1, page=9, check_task_ref=b2_task)["data"]
    assert out_of_scope["checked_task"] == {"task_ref": b2_task, "in_scope": False}
    assert out_of_scope["page"]["number"] == 1 and out_of_scope["page"]["pages"] == 1
    assert [row["task_ref"] for row in out_of_scope["tasks"]] == [b1_task]

    # 3. 互斥与详情路由拒绝：check_task_ref 与 task_ref/operation_ref 互斥；详情端点不接受 check_task_ref。
    for bad_body in (
        {"check_task_ref": b2_task, "task_ref": b1_task},
        {"check_task_ref": b2_task, "operation_ref": case.conn.execute(
            "SELECT operation_ref FROM Schedule WHERE task_ref=?", (b1_task,)
        ).fetchone()[0]},
    ):
        resp = api.client.post(BASE + "/tasks", json=bad_body)
        assert resp.status_code == 400 and resp.get_json()["error"]["code"] == "invalid_input"
    detail_resp = api.client.post(BASE + "/tasks/" + b1_task, json={"check_task_ref": b1_task})
    assert detail_resp.status_code == 400 and detail_resp.get_json()["error"]["code"] == "invalid_input"

    # 4. 无正式计划（read.plan_ref is None）：传入 check_task_ref（含越界页码）不抛 404/400，返空页 + in_scope=False。
    for table in ("ScheduleFrozenSegments", "ScheduleVersionRelations", "ScheduleCriticalChain",
                  "Schedule", "ScheduleDeferredOperations", "ScheduleVersionBatches", "ScheduleHistory"):
        case.conn.execute(f'DELETE FROM "{table}"')
    case.conn.commit()
    no_plan = api.read(page=5, check_task_ref=b2_task)["data"]
    assert no_plan["plan"] is None and no_plan["tasks"] == []
    assert no_plan["page"]["number"] == 1 and no_plan["page"]["pages"] == 1
    assert no_plan["checked_task"] == {"task_ref": b2_task, "in_scope": False}


def test_field_tasks_clamps_out_of_range_page_on_new_snapshot_but_rejects_with_snapshot_ref(ledger_case):
    """E1 后端：未带 snapshot_ref 的新快照浏览页码超末页时服务端直接夹逼到末页（无计划夹逼到 1）；带 snapshot_ref 续页越界仍拒 400。"""
    from tests.workbench.execution_ledger_support import END, START, publish_official_plan

    case = ledger_case
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',10)")
    b2_op = case.op("B2-OP1", batch="B2")
    publish_official_plan(
        case.conn,
        2,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1", "start_time": START, "end_time": END},
            {"op_id": b2_op, "machine_id": "M1", "operator_id": "O1", "start_time": END, "end_time": "2026-09-09T12:00:00"},
        ],
    )
    case.conn.commit()
    b1_task = case.task(2, case.op_id)
    api = FieldAPI(case)

    # 1. 新快照（无 snapshot_ref）缩范围后携带旧页码 page=5，服务端夹逼到 pages=1 并返回新 snapshot_ref。
    narrowed = api.read(batch_ids=["B1"], size=1, page=5)
    assert narrowed["meta"]["snapshot_ref"]
    assert narrowed["data"]["page"]["number"] == 1 and narrowed["data"]["page"]["pages"] == 1
    assert [row["task_ref"] for row in narrowed["data"]["tasks"]] == [b1_task]

    # 2. 携带同一 snapshot_ref 续页请求越界页码 page=5，仍照常拒绝 400 invalid_input。
    stale_page = api.client.post(
        BASE + "/tasks",
        json={"batch_ids": ["B1"], "size": 1, "page": 5, "snapshot_ref": narrowed["meta"]["snapshot_ref"]},
    )
    assert stale_page.status_code == 400 and stale_page.get_json()["error"]["code"] == "invalid_input"

    # 3. 无正式计划（plan_ref is None）时，新快照 page=5 夹逼到 1；带 snapshot_ref 续页 page=5 仍拒 400。
    for table in ("ScheduleFrozenSegments", "ScheduleVersionRelations", "ScheduleCriticalChain",
                  "Schedule", "ScheduleDeferredOperations", "ScheduleVersionBatches", "ScheduleHistory"):
        case.conn.execute(f'DELETE FROM "{table}"')
    case.conn.commit()
    no_plan_new = api.read(page=5)
    assert no_plan_new["data"]["plan"] is None
    assert no_plan_new["data"]["page"]["number"] == 1 and no_plan_new["data"]["page"]["pages"] == 1
    no_plan_continued = api.client.post(
        BASE + "/tasks",
        json={"page": 5, "snapshot_ref": no_plan_new["meta"]["snapshot_ref"]},
    )
    assert no_plan_continued.status_code == 400 and no_plan_continued.get_json()["error"]["code"] == "invalid_input"


def test_json_excel_source_uses_direct_form_guidance_and_default_reason(ledger_case):
    """b4r2-rep 1：POST /tasks/<task_ref>/reports 传 source='excel' 走真实直报入口（from_file=False），
    所有拒绝指引均给现场直报指引而非文件提示，同号补齐缺省说明亦记「表单补齐原报工」。"""
    from core.models.workbench_execution_input import CLOSED_OUT_MESSAGES
    from tests.workbench.execution_ledger_support import publish_official_plan

    case = ledger_case
    conn = case.conn
    conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('T_EXT','热处理','external')")
    conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','外协一厂')")
    conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M_NOAUTH','未授权车床')")
    conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M_NOAUTH','T1')")
    conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O1','T1')")
    conn.execute(
        "INSERT INTO WorkbenchOperatorProfiles(operator_id,skills_declared) VALUES ('O1',1) "
        "ON CONFLICT(operator_id) DO UPDATE SET skills_declared=1"
    )
    ext_op_id = conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_us) "
        "VALUES ('OP_EXT','B1',2,'T_EXT','热处理','external','S1',172800000000)"
    ).lastrowid
    publish_official_plan(
        conn,
        2,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
            {"op_id": ext_op_id, "machine_id": None, "operator_id": None, "supplier_id": "S1",
             "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T12:00:00"},
        ],
    )
    conn.commit()
    api = FieldAPI(case)
    v2_ref = case.plan_ref(2)
    int_task_ref = case.task(2, case.op_id)
    ext_task_ref = case.task(2, ext_op_id)

    def detail(task_ref, plan_ref=None):
        return api.read("/tasks/" + task_ref, plan_ref=plan_ref)["data"]["task"]

    def post_report(task_ref, context, payload):
        return api.client.post(BASE + "/tasks/" + task_ref + "/reports", json=api.body(context, payload))

    # 1. 外协工序 JSON 传 source='excel' + 有效工时：返回现场直报指引，不含文件提示。
    ext_ctx = detail(ext_task_ref)["execution"]["write_context"]
    ext_resp = post_report(
        ext_task_ref,
        ext_ctx,
        {
            "source": "excel",
            "actual_start": "2026-09-09T10:00:00",
            "actual_end": "2026-09-09T11:00:00",
            "completed_quantity": 2,
            "effective_processing_hours": 1.0,
        },
    )
    assert ext_resp.status_code == 409
    ext_err = ext_resp.get_json()["error"]
    assert ext_err["code"] == "constraint_conflict"
    assert "请留空；跟进人请填在经办人里" in ext_err["message"]
    assert "重新预检" not in ext_err["message"]

    # 2. 缺设备授权（仅凭技能匹配）JSON 传 source='excel'：返回现场直报二选一指引，不含文件预检指引。
    int_ctx = detail(int_task_ref)["execution"]["write_context"]
    auth_resp = post_report(
        int_task_ref,
        int_ctx,
        case.values(2, source="excel", actual_machine_ref=case.ref("machine", "M_NOAUTH")),
    )
    assert auth_resp.status_code == 409
    auth_err = auth_resp.get_json()["error"]
    assert auth_err["code"] == "operator_machine_not_authorized"
    assert "可以选择「仅本次临时顶班」，或「永久加入授权并提交」" in auth_err["message"]
    assert "重新预检" not in auth_err["message"]

    # 3. 同号补齐：JSON source='excel' 建单后，再用同一 JSON 入口同号覆盖已填项给现场指引，补空备注记「表单补齐原报工」。
    first = success(post_report(
        int_task_ref,
        int_ctx,
        case.values(4, source="excel", report_no="BG-JSON-EXCEL-01"),
    ))
    assert first["result"] == "committed"

    after_first_ctx = detail(int_task_ref)["execution"]["write_context"]
    overwrite_resp = post_report(
        int_task_ref,
        after_first_ctx,
        {"source": "excel", "report_no": "BG-JSON-EXCEL-01", "completed_quantity": 5},
    )
    assert overwrite_resp.status_code == 409
    overwrite_err = overwrite_resp.get_json()["error"]
    assert overwrite_err["code"] == "constraint_conflict"
    assert overwrite_err["message"] == "已有的报工记录不能用「补齐」盖掉。请改用「更正」。"

    supplemented = success(post_report(
        int_task_ref,
        after_first_ctx,
        {"source": "excel", "report_no": "BG-JSON-EXCEL-01", "remark": "直报同号补备注"},
    ))
    assert supplemented["result"] == "committed"
    assert supplemented["data"]["rows"][0]["action"] == "supplement"
    assert supplemented["data"]["rows"][0]["reason"] == "表单补齐原报工"
    history = detail(int_task_ref)["execution"]["reports"][0]["correction_history"]
    assert history[-1]["reason"] == "表单补齐原报工"

    # 4. 报满完工后，JSON 传 source='excel' 新增：返回现场直报指引，不报「请删掉这一行」。
    before_done_ctx = detail(int_task_ref)["execution"]["write_context"]
    finish = success(post_report(
        int_task_ref,
        before_done_ctx,
        case.values(
            6,
            source="excel",
            actual_start="2026-09-09T10:00:00",
            actual_end="2026-09-09T11:00:00",
            effective_processing_hours=1.0,
        ),
    ))
    assert finish["result"] == "committed"

    done_ctx = detail(int_task_ref)["execution"]["write_context"]
    done_resp = post_report(
        int_task_ref,
        done_ctx,
        case.values(
            1,
            source="excel",
            actual_start="2026-09-09T11:00:00",
            actual_end="2026-09-09T12:00:00",
            effective_processing_hours=1.0,
        ),
    )
    assert done_resp.status_code == 409
    done_err = done_resp.get_json()["error"]
    assert done_err["code"] == "constraint_conflict"
    assert done_err["message"] == "这道工序已经报完工，用「新增」不能把完工撤掉。请改用「更正」并填写原因。"

    # 5. 外协也报满完工，随后结案前持有真实 create 写票并前滚 v3 结案：JSON 传 source='excel' 新增返现场结案提示，不报「请删掉这一行」。
    ext_done = success(post_report(
        ext_task_ref,
        ext_ctx,
        {
            "source": "excel",
            "actual_start": "2026-09-09T11:00:00",
            "actual_end": "2026-09-09T12:00:00",
            "completed_quantity": 10,
        },
    ))
    assert ext_done["result"] == "committed"
    conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',5)")
    case.plan(3, [case.op("OP_B2", batch="B2")], start="2026-09-10T08:00:00", end="2026-09-10T10:00:00")

    closed_create = post_report(
        int_task_ref,
        done_ctx,
        case.values(
            1,
            source="excel",
            actual_start="2026-09-09T11:00:00",
            actual_end="2026-09-09T12:00:00",
            effective_processing_hours=1.0,
        ),
    )
    assert closed_create.status_code == 409
    closed_err = closed_create.get_json()["error"]
    assert closed_err["code"] == "plan_not_writable"
    assert closed_err["message"] == CLOSED_OUT_MESSAGES["create"]
    assert detail(int_task_ref, plan_ref=v2_ref)["execution"]["closed_out_maintenance"] is True


def test_field_list_stays_lightweight_while_detail_and_ui_disambiguate_codes_exact_void_hours_and_retained_choice(field_api):
    """列表行不冗余带 actual_*_business_code；详情有效与已撤销报工带业务码（0 额外 SQL）；
    前端报工表与已撤销记录消歧、日常浏览表保 3 位 + 精确 title、撤销窗与已撤销区保留精确工时、草稿跨刷新保留页外已选资源身份。"""
    from tests._support.gantt_current_js import run_current_js

    api = field_api
    task = api.task()
    api.create(api.case.values(4, effective_processing_hours=0.0625), task)
    first_report = api.task()["execution"]["reports"][0]
    void_input = {
        "original_revision_ref": first_report["revision_ref"],
        "reason": "核对精度作废",
        "declared_operator": "班组长",
    }
    void_preview = success(
        api.client.post(BASE + "/reports/" + first_report["report_ref"] + "/void-preview", json={"input": void_input})
    )["data"]
    success(
        api.client.post(BASE + "/reports/" + first_report["report_ref"] + "/void",
                        json=api.body(void_preview["write_context"], void_input))
    )
    api.create(api.case.values(6, effective_processing_hours=0.0626), api.task())

    listed_report = api.read()["data"]["tasks"][0]["execution"]["reports"][0]
    assert "actual_machine_business_code" not in listed_report
    assert "actual_operator_business_code" not in listed_report

    detail_exec = api.task()["execution"]
    active_report = detail_exec["reports"][0]
    voided_report = detail_exec["voided_reports"][0]["report"]
    assert (active_report["actual_machine_business_code"], active_report["actual_operator_business_code"]) == ("M1", "O1")
    assert (voided_report["actual_machine_business_code"], voided_report["actual_operator_business_code"]) == ("M1", "O1")

    assert run_current_js(r"""
const FieldDetail = h.module('FieldDetail.jsx').FieldDetail;
const FieldVoidEditor = h.module('FieldVoidEditor.jsx').FieldVoidEditor;
const FieldEditor = h.module('FieldEditor.jsx').FieldEditor;
const { useWriteBasis } = h.module('shared/session/write-basis.js');

const taskRef = h.reference(1), planRef = h.reference(2), opRef = h.reference(3);
const rep1 = h.reference(11), rep2 = h.reference(12), repVoid = h.reference(13), repPrev = h.reference(14);
const m1Ref = h.reference(21), mOffRef = h.reference(22), o1Ref = h.reference(31), oOffRef = h.reference(32);

const detailTask = {
  task_ref: taskRef, plan_ref: planRef, operation_ref: opRef, batch_id: 'B-UI',
  operation_label: '10 车削', piece_id: null, quantity: 10, batch_quantity: 10,
  source: 'internal', processing_hours_applicable: true,
  planned_start: '2026-09-09T08:00:00', planned_end: '2026-09-09T12:00:00',
  execution: {
    execution_state: 'partial', closed_out_maintenance: false,
    known_completed_quantity: 4, remaining_quantity: 6, target_quantity: 10, unknown_record_count: 0,
    write_context: { write_token: 'w'.repeat(32), capabilities: { create: true }, blocked_reasons: [] },
    data_gaps: [],
    reports: [
      {
        report_ref: rep1, revision_ref: 'r'.repeat(48), report_no: 'BG-01',
        recorded_against_plan_ref: planRef, recorded_against_task_ref: taskRef, recorded_plan_relation: 'current',
        completed_quantity: 4, actual_start: '2026-09-09T08:00:00', actual_end: '2026-09-09T09:00:00',
        effective_processing_hours: 0.0625, processing_hours_applicable: true,
        actual_machine_ref: m1Ref, actual_machine_business_code: 'M1', actual_machine_label: '车床',
        actual_operator_ref: o1Ref, actual_operator_business_code: 'O1', actual_operator_label: '王工',
        remark: '', recorded_at: '2026-09-09T09:05:00', local_operator: '甲', declared_operator: '', source: 'manual',
        write_context: { write_token: 'a'.repeat(32), capabilities: { supplement: true, correct: true, report_void: true }, blocked_reasons: [] },
        correction_history: [],
      },
      {
        report_ref: rep2, revision_ref: 's'.repeat(48), report_no: 'BG-02',
        recorded_against_plan_ref: planRef, recorded_against_task_ref: taskRef, recorded_plan_relation: 'current',
        completed_quantity: 0, actual_start: '2026-09-09T09:00:00', actual_end: '2026-09-09T09:10:00',
        effective_processing_hours: 0, processing_hours_applicable: true,
        actual_machine_ref: null, actual_machine_business_code: null, actual_machine_label: null,
        actual_operator_ref: null, actual_operator_business_code: null, actual_operator_label: null,
        remark: '', recorded_at: '2026-09-09T09:12:00', local_operator: '甲', declared_operator: '', source: 'manual',
        write_context: { write_token: 'b'.repeat(32), capabilities: { supplement: true, correct: true, report_void: true }, blocked_reasons: [] },
        correction_history: [],
      },
    ],
    voided_reports: [{
      void_fact: { void_fact_ref: h.reference(99), recorded_at: '2026-09-09T09:20:00', local_operator: '甲', declared_operator: '', reason: '重录' },
      report: {
        report_ref: repVoid, revision_ref: 'v'.repeat(48), report_no: 'BG-VOID',
        recorded_against_plan_ref: planRef, recorded_plan_relation: 'current',
        completed_quantity: 2, actual_start: '2026-09-09T08:00:00', actual_end: '2026-09-09T08:30:00',
        effective_processing_hours: 0.0626, processing_hours_applicable: true,
        actual_machine_ref: mOffRef, actual_machine_business_code: 'M120', actual_machine_label: '车床',
        actual_operator_ref: oOffRef, actual_operator_business_code: 'O99', actual_operator_label: '王工',
        remark: '', recorded_at: '2026-09-09T08:35:00', local_operator: '甲', declared_operator: '', source: 'manual',
        correction_history: [],
      },
    }],
  },
};

h.serve({
  ['POST /api/workbench/v1/execution/tasks/' + taskRef]: () => h.route.envelope({ task: detailTask, scope: {}, plan: {} }),
  'GET /api/workbench/v1/entities/machine': call => h.route.envelope({
    entities: call.query.query === 'M120'
      ? [{ ref: mOffRef, business_code: 'M120', label: '车床', status: 'active', fields: { category: 'precision' } }]
      : [{ ref: m1Ref, business_code: 'M1', label: '车床', status: 'active', fields: { category: 'general' } }],
    page: { number: 1, pages: 2, total: 55, size: 50 },
  }),
  'GET /api/workbench/v1/entities/operator': () => h.route.envelope({
    entities: [{ ref: o1Ref, business_code: 'O1', label: '王工', status: 'active', fields: {} }],
    page: { number: 1, pages: 2, total: 55, size: 50 },
  }),
});

// 1. FieldDetail：日常浏览表保留 3 位精度 + 精确 title，资源列显示 编码 · 名称；已撤销区显示精确原值与业务码。
const detail = h.mount(FieldDetail, {
  taskRef, scope: {}, returnContext: {}, snapshot: 'snap-1',
  command: h.commandStub({ phase: 'idle', busy: false }),
  editor: null, retained: null, guardOwner: null, taskOutOfScope: false, reportRetired: false,
  onTaskStatus() {}, onDraft() {}, onEdit() {}, onCloseEditor() {}, onNavigate() {},
  nextDraft: null, onContinueReady() {}, onRefresh() {},
  isCurrentOfficial: false, refreshing: false, progress: { locked: false },
});
let tree = await detail.settle();
const rows = h.walk(tree).filter(n => n.type === 'tr');
const r1Cells = h.walk(rows[1]).filter(n => n.type === 'td');
assert.strictEqual(h.text(r1Cells[4]), '0.063', '日常浏览表保留 3 位阅读精度');
assert.strictEqual(r1Cells[4].props.title, '0.0625 小时', '日常浏览表悬停显示精确原值');
assert(h.text(r1Cells[5]).includes('M1 · 车床') && h.text(r1Cells[5]).includes('O1 · 王工'), h.text(r1Cells[5]));
const r2Cells = h.walk(rows[2]).filter(n => n.type === 'td');
assert.strictEqual(h.text(r2Cells[4]), '0', '合法 0 正常显示');
assert.strictEqual(r2Cells[4].props.title, '0 小时', '合法 0 也有精确 title');
assert(h.text(r2Cells[5]).includes('未填写'), h.text(r2Cells[5]));
const voidSection = h.walk(tree).find(n => n.type === 'details');
const voidText = h.text(voidSection.children);
assert(voidText.includes('原有效工时 0.0626 小时'), voidText);
assert(voidText.includes('原设备 / 人员M120 · 车床 / O99 · 王工'), voidText);
detail.unmount();

const stubFormScroll = mounted => {
  const formNode = h.walk(mounted.tree).find(n => n.type === 'form' && n.dom);
  if (formNode) formNode.dom.scrollIntoView = () => {};
};

// 2. FieldVoidEditor：撤销确认摘要显示精确工时原值。
const voidEd = h.mount(FieldVoidEditor, {
  record: detailTask.execution.reports[0],
  command: h.commandStub({ phase: 'idle', busy: false }),
  retained: null, guardOwner: null, onDraft() {}, onRefresh() {}, onClose() {},
});
stubFormScroll(voidEd);
tree = await voidEd.settle();
assert(h.text(tree).includes('有效工时 0.0625 小时'), h.text(tree));
voidEd.unmount();

// 3. FieldEditor：搜索选中页外资源 M120，跨重挂载（retained）仍立即显示 M120 · 车床 且不谎报停用；复制上一条同理。
const taskWithOffPrev = {
  ...detailTask,
  execution: {
    ...detailTask.execution,
    reports: [{
      ...detailTask.execution.reports[0],
      report_ref: repPrev,
      actual_machine_ref: mOffRef, actual_machine_business_code: 'M120', actual_machine_label: '车床', actual_machine_recordable_now: true,
      actual_operator_ref: oOffRef, actual_operator_business_code: 'O99', actual_operator_label: '王工', actual_operator_recordable_now: true,
    }],
  },
};
const command = h.commandStub({ phase: 'idle', busy: false });
const read = { data: { task: taskWithOffPrev } };
function EditorHost(props) {
  const basis = useWriteBasis(props.command.ledger, props.read);
  return h.runtime.React.createElement(FieldEditor, { ...props, basis });
}
let latestDraft = null;
const ed1 = h.mount(EditorHost, {
  read, task: taskWithOffPrev, record: null, action: 'create', command, retained: null,
  onDraft: d => { latestDraft = d; }, onRefresh() {}, onClose() {},
});
stubFormScroll(ed1);
tree = await ed1.settle();
h.walk(tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索实际设备').props.onChange({ target: { value: 'M120' } });
tree = ed1.update();
h.walk(tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索实际设备').props.onKeyDown({ key: 'Enter', preventDefault() {} });
tree = await ed1.settle();
const machineSelect = () => h.walk(tree).find(n => n.type === 'select' && n.props['aria-label'] === undefined && h.text(n).includes('M120 · 车床'));
const selNode = machineSelect();
assert(selNode, '搜索结果列出 M120 · 车床');
selNode.props.onChange({ target: { value: mOffRef } });
tree = await ed1.settle();
assert.strictEqual(latestDraft.selectedResources.actual_machine_ref.business_code, 'M120');
const savedRetained = latestDraft;
ed1.unmount();

// 重挂载（回到第 1 页，不含 M120）：靠 retained.selectedResources 立即保真展示 M120 · 车床。
const ed2 = h.mount(EditorHost, {
  read, task: taskWithOffPrev, record: null, action: 'create', command, retained: savedRetained,
  onDraft: d => { latestDraft = d; }, onRefresh() {}, onClose() {},
});
stubFormScroll(ed2);
tree = await ed2.settle();
const remountedSelectText = h.walk(tree).filter(n => n.type === 'select').map(h.text).join(' | ');
assert(remountedSelectText.includes('M120 · 车床') && !remountedSelectText.includes('停用 / 未确认'), remountedSelectText);
ed2.unmount();

// 复制上一条（上一条的设备和人员均在第 1 页外）：立即携带业务码并可跨重挂载保留。
const ed3 = h.mount(EditorHost, {
  read, task: taskWithOffPrev, record: null, action: 'create', command, retained: null,
  onDraft: d => { latestDraft = d; }, onRefresh() {}, onClose() {},
});
stubFormScroll(ed3);
tree = await ed3.settle();
h.walk(tree).find(n => n.type === 'button' && h.text(n) === '复制上一条').props.onClick({ currentTarget: {}, preventDefault() {} });
tree = await ed3.settle();
const copiedText = h.walk(tree).filter(n => n.type === 'select').map(h.text).join(' | ');
assert(copiedText.includes('M120 · 车床') && copiedText.includes('O99 · 王工') && !copiedText.includes('停用 / 未确认'), copiedText);
assert.strictEqual(latestDraft.selectedResources.actual_operator_ref.business_code, 'O99');
ed3.unmount();

// 4. 更正报工打开且修改了未保存备注 -> 设备在基础资料改名后刷新详情（同 revision_ref）-> 保留脏备注草稿、不弹合并提示且下拉框立即显示新设备名。
const origRec = detailTask.execution.reports[0];
const renamedRec = { ...origRec, actual_machine_label: '五轴数控车床' };
const renamedTask = {
  ...detailTask,
  execution: {
    ...detailTask.execution,
    reports: [renamedRec, detailTask.execution.reports[1]],
  },
};
const ed4 = h.mount(EditorHost, {
  read: { data: { task: detailTask } }, task: detailTask, record: origRec, action: 'correct', command, retained: null,
  onDraft: d => { latestDraft = d; }, onRefresh() {}, onClose() {},
});
stubFormScroll(ed4);
tree = await ed4.settle();
h.walk(tree).find(n => n.type === 'textarea' && n.props['aria-label'] === '作业备注').props.onChange({ target: { value: '未保存备注草稿' } });
tree = await ed4.settle();
assert.strictEqual(h.walk(tree).find(n => n.type === 'textarea' && n.props['aria-label'] === '作业备注').props.value, '未保存备注草稿');
// 同 revision_ref 详情刷新，设备改名为「五轴数控车床」
ed4.render({
  read: { data: { task: renamedTask } }, task: renamedTask, record: renamedRec, action: 'correct', command, retained: null,
  onDraft: d => { latestDraft = d; }, onRefresh() {}, onClose() {},
});
tree = await ed4.settle();
assert.strictEqual(h.walk(tree).find(n => n.type === 'textarea' && n.props['aria-label'] === '作业备注').props.value, '未保存备注草稿', '保留用户未保存的备注草稿');
assert(!h.text(tree).includes('采用最新记录继续编辑'), '同 revision_ref 仅资源改名不误弹人工合并提示');
const updatedMachineSelect = h.walk(tree).filter(n => n.type === 'select').map(h.text).join(' | ');
assert(updatedMachineSelect.includes('M1 · 五轴数控车床') && !updatedMachineSelect.includes('M1 · 车床'), updatedMachineSelect);
ed4.unmount();

// 5. 页外设备经 retained 重挂载：最新 record 同 ref 标签立即覆盖 retained.selectedResources 旧名，同时保留脏备注且不误标停用。
const offRecOld = taskWithOffPrev.execution.reports[0];
const offRecNew = { ...offRecOld, actual_machine_label: '精密五轴车床' };
const offTaskNew = { ...taskWithOffPrev, execution: { ...taskWithOffPrev.execution, reports: [offRecNew] } };
const ed5Init = h.mount(EditorHost, {
  read: { data: { task: taskWithOffPrev } }, task: taskWithOffPrev, record: offRecOld, action: 'correct', command, retained: null,
  onDraft: d => { latestDraft = d; }, onRefresh() {}, onClose() {},
});
stubFormScroll(ed5Init);
tree = await ed5Init.settle();
h.walk(tree).find(n => n.type === 'textarea' && n.props['aria-label'] === '作业备注').props.onChange({ target: { value: '重挂载保留备注' } });
tree = await ed5Init.settle();
const staleRetained = latestDraft;
assert.strictEqual(staleRetained.selectedResources.actual_machine_ref.label, '车床');
ed5Init.unmount();

const ed5Remount = h.mount(EditorHost, {
  read: { data: { task: offTaskNew } }, task: offTaskNew, record: offRecNew, action: 'correct', command, retained: staleRetained,
  onDraft: d => { latestDraft = d; }, onRefresh() {}, onClose() {},
});
stubFormScroll(ed5Remount);
tree = await ed5Remount.settle();
assert.strictEqual(h.walk(tree).find(n => n.type === 'textarea' && n.props['aria-label'] === '作业备注').props.value, '重挂载保留备注');
const remountUpdatedText = h.walk(tree).filter(n => n.type === 'select').map(h.text).join(' | ');
assert(remountUpdatedText.includes('M120 · 精密五轴车床') && !remountUpdatedText.includes('停用 / 未确认'), remountUpdatedText);
ed5Remount.unmount();
return true;
""")["result"] is True


def test_field_detail_heading_names_the_frozen_external_supplier_or_states_none_was_recorded(field_api):
    """现场详情标题区：外协工序写这一版冻结的外协供应商，没记供应商写“未指定外协供应商”（与后端计划资源同字）；
    自制工序不写供应商行。详情由真实现场接口读出，经真实 FieldDetail 渲染。"""
    from core.services.report.plan_labels import UNSPECIFIED_SUPPLIER_LABEL
    from tests._support.gantt_current_js import run_current_js
    from tests.workbench.execution_ledger_support import publish_official_plan

    api = field_api
    conn = api.case.conn
    conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('T_EXT','热处理','external')")
    conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','外协一厂')")
    supplied_op = conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_us) "
        "VALUES ('OP_EXT','B1',2,'T_EXT','热处理','external','S1',172800000000)"
    ).lastrowid
    unsupplied_op = conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_us) "
        "VALUES ('OP_EXT2','B1',3,'T_EXT','热处理','external',NULL,172800000000)"
    ).lastrowid
    publish_official_plan(conn, 2, [
        {"op_id": api.case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-01T08:00:00", "end_time": "2026-09-01T12:00:00"},
        {"op_id": supplied_op, "machine_id": None, "operator_id": None,
         "start_time": "2026-09-02T08:00:00", "end_time": "2026-09-04T08:00:00"},
        {"op_id": unsupplied_op, "machine_id": None, "operator_id": None,
         "start_time": "2026-09-04T08:00:00", "end_time": "2026-09-06T08:00:00"},
    ])
    conn.commit()

    plan_ref = api.case.plan_ref(2)
    bodies = {
        name: api.read("/tasks/" + api.case.task(2, op_id), plan_ref=plan_ref)
        for name, op_id in (("internal", api.case.op_id), ("supplied", supplied_op), ("unsupplied", unsupplied_op))
    }
    tasks = {name: body["data"]["task"] for name, body in bodies.items()}
    assert (tasks["supplied"]["source"], tasks["supplied"]["planned_supplier_label"]) == ("external", "外协一厂")
    assert (tasks["unsupplied"]["source"], tasks["unsupplied"]["planned_supplier_label"]) == ("external", None)
    assert tasks["internal"]["source"] == "internal"

    assert run_current_js(r"""
const FieldDetail = h.module('FieldDetail.jsx').FieldDetail;
async function headingNotes(body) {
  const task = body.data.task;
  h.serve({ ['POST /api/workbench/v1/execution/tasks/' + task.task_ref]: () => body });
  const detail = h.mount(FieldDetail, {
    taskRef: task.task_ref, scope: { plan_ref: task.plan_ref }, returnContext: {}, snapshot: body.meta.snapshot_ref,
    command: h.commandStub({ phase: 'idle', busy: false }),
    editor: null, retained: null, guardOwner: null, taskOutOfScope: false, reportRetired: false,
    onTaskStatus() {}, onDraft() {}, onEdit() {}, onCloseEditor() {}, onNavigate() {},
    nextDraft: null, onContinueReady() {}, onRefresh() {},
    isCurrentOfficial: true, refreshing: false, progress: { locked: false },
  });
  const tree = await detail.settle();
  const heading = h.walk(tree).find(n => n.props && n.props.className === 'field-detail-heading');
  assert(heading, '详情标题区已渲染');
  const notes = h.walk(heading).filter(n => n.type === 'span' && n.props.className === 'field-note').map(h.text);
  detail.unmount();
  return notes;
}
const supplied = await headingNotes(sourceData.bodies.supplied);
assert(supplied.includes('外协供应商：外协一厂'), '外协工序标题区写冻结的外协供应商：' + JSON.stringify(supplied));
const unsupplied = await headingNotes(sourceData.bodies.unsupplied);
assert(unsupplied.includes(sourceData.unspecified), '外协工序没记供应商时写“未指定外协供应商”：' + JSON.stringify(unsupplied));
const internal = await headingNotes(sourceData.bodies.internal);
assert(!internal.some(note => note.includes('外协供应商')), '自制工序标题区不写供应商行：' + JSON.stringify(internal));
return true;
""", {"bodies": bodies, "unspecified": UNSPECIFIED_SUPPLIER_LABEL})["result"] is True


def test_field_task_table_marks_only_the_expanded_row_with_data_selected(field_api):
    """现场任务表：展开的任务行标 data-selected（选中底色走标准表框共同规则），其余行不带选中标记。
    任务由真实现场接口读出，经真实 FieldTable 渲染。"""
    from tests._support.gantt_current_js import run_current_js

    api = field_api
    second_op = api.case.op("OP2", seq=2)
    api.case.plan(2, [api.case.op_id, second_op])
    tasks = api.read()["data"]["tasks"]
    assert len(tasks) == 2

    assert run_current_js(r"""
const FieldTable = h.module('FieldTable.jsx').default;
const tasks = sourceData.tasks;
const mounted = h.mount(FieldTable, {
  tasks, loading: false, loaded: true, filtered: false, onClear() {}, error: null, onRetry() {},
  opened: tasks[1].task_ref, onOpen() {}, disabled: false, canCollapseOpened: false,
});
const rows = h.walk(mounted.tree).filter(n => n.type === 'tr' && n.props['data-field-task'] !== undefined);
assert.deepStrictEqual(rows.map(row => row.props['data-field-task']), tasks.map(task => task.task_ref));
const [collapsed, expanded] = rows;
assert.strictEqual(expanded.props['data-selected'], true, '展开的任务行标 data-selected');
assert.strictEqual(collapsed.props['data-selected'], undefined, '未展开的任务行不带选中标记');
mounted.unmount();
return true;
""", {"tasks": tasks})["result"] is True


def test_field_planned_resource_codes_and_explicit_assist_buttons(field_api):
    """列表与详情复用内存资源字典补发计划资源业务码与可用态；自制报工默认展开资源区且不自动预填，
    支持按侧可写性显式带入计划资源与精确秒差换算工时（1–3 秒保正不截 0、已结案仍可按作业时长填入）。"""
    from tests._support.gantt_current_js import run_current_js

    api = field_api
    listed = api.read()["data"]["tasks"][0]
    detail = api.task()
    for row in (listed, detail):
        assert row["planned_machine_business_code"] == "M1"
        assert row["planned_operator_business_code"] == "O1"
        assert "planned_machine_available" not in row
        assert "planned_operator_available" not in row
        assert row["planned_machine_recordable_now"] is True
        assert row["planned_operator_recordable_now"] is True

    assert run_current_js(r"""
const FieldEditor = h.module('FieldEditor.jsx').FieldEditor;
const { useWriteBasis } = h.module('shared/session/write-basis.js');

const taskRef = h.reference(501), planRef = h.reference(502), opRef = h.reference(503);
const mRef = h.reference(511), oRef = h.reference(512), repRef = h.reference(521);
const makeTask = (overrides = {}) => ({
  task_ref: taskRef, plan_ref: planRef, operation_ref: opRef, batch_id: 'B-ASSIST',
  operation_label: '10 铣削', piece_id: null, quantity: 10, batch_quantity: 10,
  source: 'internal', processing_hours_applicable: true,
  planned_start: '2026-09-09T08:00:00', planned_end: '2026-09-09T12:00:00',
  planned_machine_ref: mRef, planned_machine_label: '铣床甲', planned_machine_business_code: 'M10', planned_machine_recordable_now: true,
  planned_operator_ref: oRef, planned_operator_label: '赵工', planned_operator_business_code: 'O10', planned_operator_recordable_now: true,
  execution: {
    execution_state: 'unreported', closed_out_maintenance: false,
    known_completed_quantity: 0, remaining_quantity: 10, target_quantity: 10, unknown_record_count: 0,
    write_context: { write_token: 'w'.repeat(32), capabilities: { create: true }, blocked_reasons: [] },
    data_gaps: [], reports: [], voided_reports: [],
  },
  ...overrides,
});

h.serve({
  'GET /api/workbench/v1/entities/machine': () => h.route.envelope({ entities: [], page: { number: 1, pages: 1, total: 0, size: 50 } }),
  'GET /api/workbench/v1/entities/operator': () => h.route.envelope({ entities: [], page: { number: 1, pages: 1, total: 0, size: 50 } }),
});

function EditorHost(props) {
  const basis = useWriteBasis(props.command.ledger, props.read);
  return h.runtime.React.createElement(FieldEditor, { ...props, basis });
}
const stubScroll = mounted => {
  const formNode = h.walk(mounted.tree).find(n => n.type === 'form' && n.dom);
  if (formNode) formNode.dom.scrollIntoView = () => {};
};
const cmd = h.commandStub({ phase: 'idle', busy: false });
const click = node => node.props.onClick({ currentTarget: {}, preventDefault() {} });
const btn = (tree, label) => h.walk(tree).find(n => n.type === 'button' && h.text(n) === label);
const inputByLabel = (tree, label) => h.walk(tree).find(n => n.type === 'input' && n.props['aria-label'] === label);

// 1. 新增自制报工：设备/人员区默认展开、初始不预填计划资源、显式带入同步 selectedResources、2 秒区间填入正小数。
let latest = null;
const tCreate = makeTask();
const m1 = h.mount(EditorHost, {
  read: { data: { task: tCreate } }, task: tCreate, record: null, action: 'create', command: cmd, retained: null,
  onDraft: d => { latest = d; }, onRefresh() {}, onClose() {},
});
stubScroll(m1);
let tree = await m1.settle();
const details = h.walk(tree).find(n => n.type === 'details');
assert.strictEqual(details.props.open, true, '自制新增报工默认展开设备/人员区');
assert.strictEqual(latest.draft.actual_machine_ref, '', '初始草稿不自动预填计划设备');
assert.strictEqual(latest.draft.actual_operator_ref, '', '初始草稿不自动预填计划人员');
click(btn(tree, '带入计划资源'));
tree = await m1.settle();
assert.strictEqual(latest.draft.actual_machine_ref, mRef);
assert.strictEqual(latest.draft.actual_operator_ref, oRef);
assert.strictEqual(latest.selectedResources.actual_machine_ref.business_code, 'M10');
assert.strictEqual(latest.selectedResources.actual_operator_ref.business_code, 'O10');

for (const [endStamp, expected, label] of [
  ['2026-09-09T08:00:00', '0', '0 秒保持 0'],
  ['2026-09-09T08:00:01', '0.0002', '1 秒保正不截 0'],
  ['2026-09-09T08:00:02', '0.0005', '2 秒保正不截 0 且不超过 2/3600'],
  ['2026-09-09T08:00:03', '0.0008', '3 秒保正不截 0'],
  ['2026-09-09T09:30:00', '1.5', '1.5 小时整洁去尾零'],
]) {
  inputByLabel(tree, '实际开工').props.onChange({ target: { value: '2026-09-09T08:00:00' } });
  inputByLabel(tree, '本次实际完工').props.onChange({ target: { value: endStamp } });
  tree = await m1.settle();
  click(btn(tree, '按作业时长填入'));
  tree = await m1.settle();
  assert.strictEqual(latest.draft.effective_processing_hours, expected, label);
}
m1.unmount();

// 2. supplement 补齐态：已有实际设备只读、实际人员为空 -> 带入计划资源只填人员、绝不覆写只读设备；计划资源不可用时不带入。
const recSupp = {
  report_ref: repRef, revision_ref: 'r'.repeat(48), report_no: 'BG-S1',
  completed_quantity: 4, actual_start: '2026-09-09T08:00:00', actual_end: '2026-09-09T09:00:00',
  effective_processing_hours: null, actual_machine_ref: h.reference(599), actual_machine_business_code: 'M99', actual_machine_label: '旧设备',
  actual_operator_ref: null, actual_operator_business_code: null, actual_operator_label: null, remark: '',
  write_context: { write_token: 's'.repeat(32), capabilities: { supplement: true }, blocked_reasons: [] },
};
const m2 = h.mount(EditorHost, {
  read: { data: { task: tCreate } }, task: tCreate, record: recSupp, action: 'supplement', command: cmd, retained: null,
  onDraft: d => { latest = d; }, onRefresh() {}, onClose() {},
});
stubScroll(m2);
tree = await m2.settle();
click(btn(tree, '带入计划资源'));
tree = await m2.settle();
assert.strictEqual(latest.draft.actual_machine_ref, h.reference(599), 'supplement 已填只读设备不被覆写');
assert.strictEqual(latest.draft.actual_operator_ref, oRef, 'supplement 空人员侧正常带入');
m2.unmount();

// 3. closed_out_maintenance 已结案维护：起止只读、工时可写 -> 「按作业时长填入」仍可用。
const tClosed = makeTask({
  execution: {
    ...tCreate.execution, closed_out_maintenance: true,
    write_context: { write_token: 'c'.repeat(32), capabilities: {}, blocked_reasons: [] },
  },
});
const recClosed = {
  ...recSupp, effective_processing_hours: 0.5,
  write_context: { write_token: 'c'.repeat(32), capabilities: { correct: true }, blocked_reasons: [] },
};
const m3 = h.mount(EditorHost, {
  read: { data: { task: tClosed } }, task: tClosed, record: recClosed, action: 'correct', command: cmd, retained: null,
  onDraft: d => { latest = d; }, onRefresh() {}, onClose() {},
});
stubScroll(m3);
tree = await m3.settle();
assert.strictEqual(btn(tree, '按作业时长填入').props.disabled, false, '已结案更正工时保留按作业时长填入可用');
click(btn(tree, '按作业时长填入'));
tree = await m3.settle();
assert.strictEqual(latest.draft.effective_processing_hours, '1');
m3.unmount();

return true;
""")["result"] is True


def test_recordable_now_separates_history_display_from_new_recording_across_backend_and_ui(field_api):
    """实绩资源资格 recordable_now 与历史 available 解耦：停机/停用/请假资源禁止新记入或换入，
    但既有报工维护非资源字段或仅补齐另一侧有效资源时保留原历史资源不被误拒；前端带入计划与复制上一条同源。"""
    from core.models.workbench_terms import MAINTENANCE_ENTRY_PATHS
    from tests._support.gantt_current_js import run_current_js

    api, case = field_api, field_api.case
    case.conn.executescript(
        """
        INSERT INTO Machines(machine_id, name, status) VALUES ('M_MNT', '维护车床', 'maintain');
        INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M_MNT', 'T1');
        INSERT INTO Operators(operator_id, name, status) VALUES ('O2', '李工', 'active');
        INSERT INTO OperatorMachine(operator_id, machine_id) VALUES ('O1', 'M_MNT'), ('O2', 'M1'), ('O2', 'M_MNT');
        """
    )
    case.conn.commit()
    m1_ref = case.ref("machine", "M1")
    o1_ref = case.ref("operator", "O1")
    m_mnt_ref = case.ref("machine", "M_MNT")
    o2_ref = case.ref("operator", "O2")

    # 1. 先在 M1/O1 均为 active 时录两条历史报工：R1 含 M1+O1，R2 仅含 M1（人员留空待补）。
    r1 = api.create(case.values(2, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00",
                                effective_processing_hours=1.0, remark=""))["data"]["rows"][0]
    r2 = api.create({
        "actual_start": "2026-09-09T09:00:00",
        "actual_end": "2026-09-09T10:00:00",
        "completed_quantity": 2,
        "effective_processing_hours": 1.0,
        "actual_machine_ref": m1_ref,
        "actual_operator_ref": None,
        "remark": "",
        "declared_operator": "张三",
    })["data"]["rows"][0]

    # 2. 将 M1 置为停机(maintain)，O1 置为停用+请假(inactive + leave)。
    case.conn.execute("UPDATE Machines SET status='maintain' WHERE machine_id='M1'")
    case.conn.execute("UPDATE Operators SET status='inactive' WHERE operator_id='O1'")
    case.conn.execute(
        """INSERT INTO WorkbenchOperatorProfiles(operator_id, shift_profile_id, skills_declared, inactive_reason)
           VALUES ('O1', NULL, 0, 'leave')
           ON CONFLICT(operator_id) DO UPDATE SET inactive_reason='leave'"""
    )
    case.conn.commit()

    # 3. 列表与详情：不再返回无消费者 planned_*_available，recordable_now 为 False。
    listed = api.read()["data"]["tasks"][0]
    detail = api.task()
    for row in (listed, detail):
        assert "planned_machine_available" not in row
        assert "planned_operator_available" not in row
        assert row["planned_machine_recordable_now"] is False
        assert row["planned_operator_recordable_now"] is False
    rep1 = next(item for item in detail["execution"]["reports"] if item["report_ref"] == r1["report_ref"])
    rep2 = next(item for item in detail["execution"]["reports"] if item["report_ref"] == r2["report_ref"])
    assert rep1["actual_machine_recordable_now"] is False
    assert rep1["actual_operator_recordable_now"] is False
    assert rep2["actual_machine_recordable_now"] is False
    assert rep2["actual_operator_recordable_now"] is False

    # 4. 新增报工使用停机设备或请假人员均 409 拒绝并带字段路径与基础资料指路。
    resp_m = api.client.post(
        BASE + "/tasks/" + detail["task_ref"] + "/reports",
        json=api.body(detail["execution"]["write_context"], case.values(
            1, actual_start="2026-09-09T10:00:00", actual_end="2026-09-09T11:00:00",
            effective_processing_hours=1.0, actual_machine_ref=m1_ref, actual_operator_ref=o2_ref,
        )),
    )
    assert resp_m.status_code == 409
    err_m = resp_m.get_json()["error"]
    assert err_m["code"] == "constraint_conflict" and [f["path"] for f in err_m["fields"]] == ["actual_machine_ref"]
    assert "停机" in err_m["message"] and MAINTENANCE_ENTRY_PATHS["machine"] in err_m["message"]

    resp_o = api.client.post(
        BASE + "/tasks/" + detail["task_ref"] + "/reports",
        json=api.body(detail["execution"]["write_context"], {
            "actual_start": "2026-09-09T10:00:00", "actual_end": "2026-09-09T11:00:00",
            "completed_quantity": 1, "effective_processing_hours": 1.0,
            "actual_machine_ref": None, "actual_operator_ref": o1_ref, "declared_operator": "张三",
        }),
    )
    assert resp_o.status_code == 409
    err_o = resp_o.get_json()["error"]
    assert err_o["code"] == "constraint_conflict" and [f["path"] for f in err_o["fields"]] == ["actual_operator_ref"]
    assert "请假" in err_o["message"] and MAINTENANCE_ENTRY_PATHS["operator"] in err_o["message"]

    # 5. 既有历史报工保持原资源引用不变时：补齐备注、更正数量/结束时间、或仅补齐另一侧在岗人员 O2 均放行。
    supp_remark = success(api.client.post(
        BASE + "/reports/" + rep1["report_ref"] + "/supplement",
        json=api.body(rep1["write_context"], {"original_revision_ref": rep1["revision_ref"], "remark": "历史补备注"}),
    ))
    assert supp_remark["result"] == "committed"

    detail = api.task()
    rep1 = next(item for item in detail["execution"]["reports"] if item["report_ref"] == r1["report_ref"])
    corr_qty_end = success(api.client.post(
        BASE + "/reports/" + rep1["report_ref"] + "/correct",
        json=api.body(rep1["write_context"], {
            "original_revision_ref": rep1["revision_ref"], "reason": "核对原单数量与完工时间",
            "completed_quantity": 3, "actual_end": "2026-09-09T08:50:00", "effective_processing_hours": 0.8,
        }),
    ))
    assert corr_qty_end["result"] == "committed"

    detail = api.task()
    rep2 = next(item for item in detail["execution"]["reports"] if item["report_ref"] == r2["report_ref"])
    supp_op = success(api.client.post(
        BASE + "/reports/" + rep2["report_ref"] + "/supplement",
        json=api.body(rep2["write_context"], {
            "original_revision_ref": rep2["revision_ref"], "actual_operator_ref": o2_ref,
        }),
    ))
    assert supp_op["result"] == "committed"

    # 6. 更正中把原设备换成另一台停机设备 M_MNT -> 409 拒绝。
    detail = api.task()
    rep1 = next(item for item in detail["execution"]["reports"] if item["report_ref"] == r1["report_ref"])
    bad_swap = api.client.post(
        BASE + "/reports/" + rep1["report_ref"] + "/correct",
        json=api.body(rep1["write_context"], {
            "original_revision_ref": rep1["revision_ref"], "reason": "换设备", "actual_machine_ref": m_mnt_ref,
        }),
    )
    assert bad_swap.status_code == 409 and [f["path"] for f in bad_swap.get_json()["error"]["fields"]] == ["actual_machine_ref"]

    # 7. 前端同源校验：带入计划资源与复制上一条只带 recordable_now === true 的一侧；FieldFiles 渲染真实 delta 并遵守新 useImportFlow。
    assert run_current_js(r"""
const FieldEditor = h.module('FieldEditor.jsx').FieldEditor;
const FieldDraftModel = h.module('FieldDraftModel.js').FieldDraftModel;
const { useWriteBasis } = h.module('shared/session/write-basis.js');

const taskRef = h.reference(701), planRef = h.reference(702), opRef = h.reference(703);
const mRef = h.reference(711), oRef = h.reference(712), repRef = h.reference(721);
const prevRec = {
  report_ref: repRef, revision_ref: 'r'.repeat(48), report_no: 'BG-PREV', recorded_against_task_ref: taskRef,
  completed_quantity: 2, actual_start: '2026-09-09T08:00:00', actual_end: '2026-09-09T09:00:00',
  effective_processing_hours: 1,
  actual_machine_ref: mRef, actual_machine_business_code: 'M1', actual_machine_label: '车床', actual_machine_recordable_now: false,
  actual_operator_ref: oRef, actual_operator_business_code: 'O2', actual_operator_label: '李工', actual_operator_recordable_now: true,
  remark: '原单',
  write_context: { write_token: 'w'.repeat(32), capabilities: { create: true }, blocked_reasons: [] },
};
const taskPartial = {
  task_ref: taskRef, plan_ref: planRef, operation_ref: opRef, batch_id: 'B-REC',
  operation_label: '10 车削', piece_id: null, quantity: 10, batch_quantity: 10,
  source: 'internal', processing_hours_applicable: true,
  planned_start: '2026-09-09T08:00:00', planned_end: '2026-09-09T12:00:00',
  planned_machine_ref: mRef, planned_machine_label: '车床', planned_machine_business_code: 'M1',
  planned_machine_recordable_now: false,
  planned_operator_ref: oRef, planned_operator_label: '李工', planned_operator_business_code: 'O2',
  planned_operator_recordable_now: true,
  execution: {
    execution_state: 'partial', closed_out_maintenance: false,
    known_completed_quantity: 2, remaining_quantity: 8, target_quantity: 10, unknown_record_count: 0,
    write_context: { write_token: 'w'.repeat(32), capabilities: { create: true }, blocked_reasons: [] },
    data_gaps: [], reports: [prevRec], voided_reports: [],
  },
};
const taskNeither = {
  ...taskPartial,
  planned_operator_recordable_now: false,
  execution: { ...taskPartial.execution, reports: [{ ...prevRec, actual_operator_recordable_now: false }] },
};

// FieldDraftModel.initialize 复用 kit.localNow 且保留可清除建议时间
const initRes = FieldDraftModel.initialize({ record: null, action: 'create', previousReport: prevRec, handler: '班长', now: new Date(2026, 8, 9, 10, 5, 6) });
assert.strictEqual(initRes.draft.actual_start, '2026-09-09T09:00:00');
assert.strictEqual(initRes.draft.actual_end, '2026-09-09T10:05:06');
assert.strictEqual(initRes.suggestions.actual_end, '本机当前时间');

h.serve({
  'GET /api/workbench/v1/entities/machine': () => h.route.envelope({ entities: [], page: { number: 1, pages: 1, total: 0, size: 50 } }),
  'GET /api/workbench/v1/entities/operator': () => h.route.envelope({ entities: [], page: { number: 1, pages: 1, total: 0, size: 50 } }),
});
function EditorHost(props) {
  const basis = useWriteBasis(props.command.ledger, props.read);
  return h.runtime.React.createElement(FieldEditor, { ...props, basis });
}
const stubScroll = m => { const f = h.walk(m.tree).find(n => n.type === 'form' && n.dom); if (f) f.dom.scrollIntoView = () => {}; };
const cmd = h.commandStub({ phase: 'idle', busy: false });
const btn = (tree, label) => h.walk(tree).find(n => n.type === 'button' && h.text(n) === label);
const click = node => node.props.onClick({ currentTarget: {}, preventDefault() {} });

// A: 带入计划资源只填 recordable_now=true 的人员，跳过停机设备；复制上一条同理
let latest = null;
const m1 = h.mount(EditorHost, {
  read: { data: { task: taskPartial } }, task: taskPartial, record: null, action: 'create', command: cmd, retained: null,
  onDraft: d => { latest = d; }, onRefresh() {}, onClose() {},
});
stubScroll(m1);
let tree = await m1.settle();
click(btn(tree, '带入计划资源'));
tree = await m1.settle();
assert.strictEqual(latest.draft.actual_machine_ref, '', '停机计划设备 available=true 但 recordable_now=false 不得带入');
assert.strictEqual(latest.draft.actual_operator_ref, oRef, '在岗计划人员正常带入');

click(btn(tree, '复制上一条'));
tree = await m1.settle();
assert.strictEqual(latest.draft.actual_machine_ref, '', '复制上一条不带入停机设备');
assert.strictEqual(latest.selectedResources.actual_machine_ref, undefined, '停机设备不残留 selectedResources');
assert.strictEqual(latest.draft.actual_operator_ref, oRef, '复制上一条保留在岗人员');
assert.strictEqual(latest.selectedResources.actual_operator_ref.business_code, 'O2');
m1.unmount();

// B: 两侧均不可用时带入计划按钮禁用，复制上一条两侧均留空
const m2 = h.mount(EditorHost, {
  read: { data: { task: taskNeither } }, task: taskNeither, record: null, action: 'create', command: cmd, retained: null,
  onDraft: d => { latest = d; }, onRefresh() {}, onClose() {},
});
stubScroll(m2);
tree = await m2.settle();
assert.strictEqual(btn(tree, '带入计划资源').props.disabled, true, '计划设备与人员均非 recordable_now 时带入按钮禁用');
click(btn(tree, '复制上一条'));
tree = await m2.settle();
assert.strictEqual(latest.draft.actual_machine_ref, '');
assert.strictEqual(latest.draft.actual_operator_ref, '');
assert.deepEqual(latest.selectedResources, {});
m2.unmount();

return true;
""")["result"] is True


def test_field_slot_isolation_single_pass_casefold_and_detail_point_lookup(ledger_case):
    """分片 2 契约：现场列表走独立 FIELD_READ_SLOTS 不被 PLAN_READ_SLOTS 阻塞，单条详情脱槽直读并走 task_ref 唯一索引点查，
    且全文搜索保留 100% 精确 aps_casefold（Maße 搜 MASSE 必命中）。"""
    import threading
    import time

    from data.repositories.workbench_field_query_repo import WorkbenchFieldQueryRepository
    from web.routes.workbench.read_budget import FIELD_READ_SLOTS, PLAN_READ_SLOTS

    case = ledger_case
    case.conn.execute("UPDATE Machines SET name = 'Maße-车床' WHERE machine_id = 'M1'")
    case.conn.commit()
    api = FieldAPI(case)

    # 1. 精确 aps_casefold：Maße 搜 MASSE 必命中（拒绝有反例的 lower() 特判）。
    searched = api.read(query="MASSE")["data"]
    assert len(searched["tasks"]) == 1
    task_ref = searched["tasks"][0]["task_ref"]

    # 2. 单条详情 task_ref 下推至 raw_tasks 且无 ORDER BY，命中 Schedule(task_ref) 唯一索引。
    repo = WorkbenchFieldQueryRepository(case.conn)
    statements = []
    case.conn.set_trace_callback(statements.append)
    try:
        rows = repo.field_task_rows(
            1, {}, finish_bounds_us=None, range_bounds_us=None, archived=False, task_ref=task_ref
        )
    finally:
        case.conn.set_trace_callback(None)
    assert [row["task_ref"] for row in rows] == [task_ref]
    detail_sql = next(sql for sql in statements if "FROM Schedule" in sql)
    assert "ORDER BY batch_id" not in detail_sql
    plan_steps = [
        row[3]
        for row in case.conn.execute("EXPLAIN QUERY PLAN " + detail_sql).fetchall()
    ]
    assert any("USING INDEX" in step and "task_ref" in step for step in plan_steps), plan_steps
    assert not any("USE TEMP B-TREE FOR ORDER BY" in step for step in plan_steps), plan_steps

    # 3. 槽位隔离：占满 PLAN_READ_SLOTS(2) 时现场列表与单条详情均不阻塞；
    #    占满 FIELD_READ_SLOTS(2) 时现场列表真实阻塞直到释槽，而单条详情仍脱槽直读。
    from concurrent.futures import ThreadPoolExecutor

    release_plan = threading.Event()
    release_field = threading.Event()
    plan_ready = []
    field_ready = []

    def _hold_slot(budget, ready: threading.Event, release: threading.Event):
        with budget.slot():
            ready.set()
            release.wait()

    threads = []
    pool = ThreadPoolExecutor(max_workers=4)
    try:
        for _ in range(2):
            ready = threading.Event()
            plan_ready.append(ready)
            t = threading.Thread(target=_hold_slot, args=(PLAN_READ_SLOTS, ready, release_plan), daemon=True)
            t.start()
            threads.append(t)
        assert all(ev.wait(timeout=2) for ev in plan_ready)
        # PLAN_READ_SLOTS 全满时，field_tasks 列表和 field_task 详情均在限时内直接完成（不依赖 PLAN 槽）。
        assert pool.submit(api.read).result(timeout=2)["data"]["summary"]["tasks"] == 1
        assert pool.submit(api.read, "/tasks/" + task_ref).result(timeout=2)["data"]["task"]["task_ref"] == task_ref

        for _ in range(2):
            ready = threading.Event()
            field_ready.append(ready)
            t = threading.Thread(target=_hold_slot, args=(FIELD_READ_SLOTS, ready, release_field), daemon=True)
            t.start()
            threads.append(t)
        assert all(ev.wait(timeout=2) for ev in field_ready)
        # 双槽全满时，单条详情仍立即脱槽直读完成。
        detail = pool.submit(api.read, "/tasks/" + task_ref).result(timeout=2)
        assert detail["data"]["task"]["task_ref"] == task_ref
        # FIELD_READ_SLOTS 全满时，field_tasks 列表必须真实阻塞等待 FIELD 槽。
        blocked_list = pool.submit(api.read)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not FIELD_READ_SLOTS._waiting:
            time.sleep(0.01)
        assert FIELD_READ_SLOTS._waiting, "field_tasks list did not queue on FIELD_READ_SLOTS"
        assert not blocked_list.done(), "field_tasks list bypassed full FIELD_READ_SLOTS"

        release_field.set()
        assert blocked_list.result(timeout=2)["data"]["summary"]["tasks"] == 1
    finally:
        release_field.set()
        release_plan.set()
        pool.shutdown(wait=True)
        for t in threads:
            t.join(timeout=2)
