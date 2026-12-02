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
from tests.workbench.field_workspace_support import BASE, FieldAPI, _ledger_fixture, success  # noqa: F401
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
    assert not any(sql.lstrip().split()[0].upper() in ('INSERT', 'UPDATE', 'DELETE', 'CREATE') for sql in api.app.ak_statements)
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
    checked = success(api.upload(exported.data, reading))['data']
    assert checked['can_confirm'] and checked['summary']['unchanged'] == 3 and checked['summary']['rejected'] == 0
    assert all_rows(api.case.conn) == before
    book.worksheets[0].cell(2, 8, 'Lathe')
    output = BytesIO()
    book.save(output)
    book.close()
    checked = success(api.upload(output.getvalue(), reading))['data']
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

    from core.services.workbench.commands import WorkbenchCommandService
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
    preview = success(api.upload(exported.data, reading))
    assert preview['data']['can_confirm']
    with api.app.app_context():
        public_token_registry._registry()[_SCOPE]['tokens'][reading['meta']['snapshot_ref']]['expires_at'] = 0
    confirmed = success(api.client.post(BASE + '/files/confirm', json=api.confirm_body(preview)))
    assert confirmed['result'] == 'unchanged'

    preview = success(api.upload(exported.data))
    ref, before = preview['data']['preview_ref'], all_rows(api.case.conn)
    commit = WorkbenchCommandService._commit

    def expired_after_prefetch(service, *args, **kwargs):
        # The file has been prepared; the write-lock guard must still reject expiry.
        public_token_registry._registry()[PREVIEW_NAMESPACE]['tokens'][ref]['expires_at'] = 0
        return commit(service, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(WorkbenchCommandService, '_commit', expired_after_prefetch)
        response = api.client.post(BASE + '/files/confirm', json=api.confirm_body(preview))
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
    assert error['code'] == 'constraint_conflict'
    # 资格拒绝原样交出中文提示，不带内部错误码前缀。
    assert '未被配置为可操作设备' in error['message'] and '[' not in error['message']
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


def test_report_supplement_and_void_reasons_point_at_the_reason_field(field_api):
    api = field_api
    api.create({'actual_start': '2026-09-01T08:00:00'})
    record = api.task()['execution']['reports'][0]
    before = all_rows(api.case.conn)
    body = api.body(record['write_context'], {'original_revision_ref': record['revision_ref'], 'reason': ' ',
                                              'completed_quantity': 1})
    _report_rejection(api.client.post(BASE + '/reports/' + record['report_ref'] + '/supplement', json=body),
                      ['reason'], '补齐或更正必须填写原因，并选好要改的那条记录。')
    payload = {'original_revision_ref': record['revision_ref'], 'reason': ' ', 'declared_operator': '班组长'}
    _report_rejection(api.client.post(BASE + '/reports/' + record['report_ref'] + '/void-preview', json={'input': payload}),
                      ['reason'], '请填写撤销原因，原报工和更正记录会保留。')
    assert all_rows(api.case.conn) == before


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


def test_external_operation_template_preserves_incomplete_row_and_allocates_new_row_when_four_fields_complete(field_api):
    from tests.workbench.execution_ledger_support import publish_official_plan

    api = field_api
    conn = api.case.conn
    conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('T_EXT','热处理','external')")
    conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','外协一厂')")
    ext_op_id = conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_days) "
        "VALUES ('OP_EXT','B1',2,'T_EXT','热处理','external','S1',2)"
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
    api.create(
        {'actual_start': '2026-09-02T08:00:00', 'completed_quantity': 4, 'effective_processing_hours': 8},
        ext_task,
    )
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

    supplement_preview = success(api.upload(supplement_buf.getvalue(), reading))
    assert supplement_preview['data']['can_confirm'] is True
    assert supplement_preview['data']['rows'][0]['result'] == 'supplement'
    confirmed_supplement = success(api.client.post(BASE + '/files/confirm', json=api.confirm_body(supplement_preview)))
    assert confirmed_supplement['result'] == 'committed'

    # ① 外协工序目标数量 10、已有一条四项齐全的完整报工（数量 4）时，下载 /files/template 生成全新 BG-T-... 单号空白行，
    # 填写本次数量 6 后经 /files/preview + /files/confirm 成功新增第 2 条外协报工且不触发 supplement 覆盖冲突。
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
    sheet2.cell(2, 7, 10)
    second_buf = BytesIO()
    book2.save(second_buf)
    book2.close()

    second_preview = success(api.upload(second_buf.getvalue(), reading))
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


def test_template_row_with_only_a_remark_is_not_a_new_report(field_api):
    """模板新单号行按计划预填了设备人员；原样不动是空白行，只写备注不能凭预填的设备人员新增报工。"""
    api = field_api
    reading = api.read()
    template = api.client.post(BASE + '/files/template',
                               json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']})
    assert template.status_code == 200
    content = template.data
    book = load_workbook(BytesIO(content))
    sheet = book.worksheets[0]
    assert sheet.cell(2, 1).value.startswith('BG-T-')
    assert [sheet.cell(2, column).value for column in range(4, 11)] == [None, None, None, None, 'M1', 'O1', None]
    untouched = success(api.upload(content, reading))['data']
    assert [row['result'] for row in untouched['rows']] == ['blank'] and not untouched['can_confirm']

    sheet.cell(2, 10, '只写了备注')
    remarked = BytesIO()
    book.save(remarked)
    book.close()
    before = all_rows(api.case.conn)
    preview = success(api.upload(remarked.getvalue(), reading))['data']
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
            'sent': '2026-09-07T09:00:00', 'planned': '2026-09-09T12:00:00', 'returned': None,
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
    conn.execute("INSERT INTO Suppliers(supplier_id,name,default_days) VALUES ('S1','外协一厂',2)")
    conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','T_EXT')")
    external = conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_days) "
        "VALUES ('OP_EXT','B1',2,'T_EXT','热处理','external','S1',2)"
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
        'completed_quantity': 10, 'effective_processing_hours': 8})))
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
            "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_hours,unit_hours) "
            "VALUES ('OP1','B1',1,'T1','Turning','internal',0,0.2)"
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

        start_index = len(api.app.ak_statements)
        v2_list = api.read('/tasks', plan_ref=v2_plan)['data']['tasks'][0]['execution']
        v2_detail = api.read('/tasks/' + v2_task, plan_ref=v2_plan)['data']['task']['execution']
        v1_detail = api.read('/tasks/' + v1_task, plan_ref=v1_plan)['data']['task']['execution']
        sql = api.app.ak_statements[start_index:]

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
        # 3 次请求仅各自入口按当前查看的 plan_ref 单条点查一次完整计划头行（共 3 次）；
        # 自身版本不再二次 WHERE version = 查头，仅 v1_detail 查 current_plan 时按最新版 version = 2 读头一次。
        plan_ref_lookups = [
            stmt for stmt in sql if 'FROM ScheduleHistory WHERE plan_ref =' in stmt
        ]
        assert len(plan_ref_lookups) == 3, plan_ref_lookups
        version_head_lookups = [
            stmt for stmt in sql if 'FROM ScheduleHistory WHERE version =' in stmt
        ]
        assert len(version_head_lookups) == 1 and 'WHERE version = 2' in version_head_lookups[0], version_head_lookups
        # 异版登记计划仅对未缓存的历史引用走单次 json_each 批量查询（v2_detail 查 v1_plan 共 1 次；v1_detail 查看时 v2_plan 已被 current_plan 预热进 plan_context 缓存故 0 次）。
        batch_plan_ref_lookups = [
            stmt for stmt in sql if 'SELECT plan_ref, version FROM ScheduleHistory WHERE plan_ref IN' in stmt
        ]
        assert len(batch_plan_ref_lookups) == 1, batch_plan_ref_lookups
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
                "lock_status": "locked",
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
    case.conn.execute("DELETE FROM Schedule")
    case.conn.execute("DELETE FROM ScheduleHistory")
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
    case.conn.execute("DELETE FROM Schedule")
    case.conn.execute("DELETE FROM ScheduleHistory")
    case.conn.commit()
    no_plan_new = api.read(page=5)
    assert no_plan_new["data"]["plan"] is None
    assert no_plan_new["data"]["page"]["number"] == 1 and no_plan_new["data"]["page"]["pages"] == 1
    no_plan_continued = api.client.post(
        BASE + "/tasks",
        json={"page": 5, "snapshot_ref": no_plan_new["meta"]["snapshot_ref"]},
    )
    assert no_plan_continued.status_code == 400 and no_plan_continued.get_json()["error"]["code"] == "invalid_input"
