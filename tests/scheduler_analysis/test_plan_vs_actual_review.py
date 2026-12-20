"""Current report cohort, detail, export binding and standalone XLSX contracts."""

from __future__ import annotations

from datetime import datetime
from io import BytesIO

import openpyxl
import pytest

from core.errors import ValidationError
from core.infrastructure.transaction import TransactionManager
from core.services.report.date_range_limits import ensure_report_date_range_within_limit
from core.services.report.exporters.xlsx import export_execution_review_xlsx
from tests.workbench.execution_ledger_support import LedgerCase, current_database
from tests.workbench.plan_catalog_support import update_schedule_rows
from web.runtime_host import install_wall_clock


class _ReviewLedgerCase(LedgerCase):
    op_id: int


@pytest.fixture(name="ledger_case")
def _ledger_fixture(tmp_path):
    conn = current_database(tmp_path / "plan-vs-actual-review.sqlite")
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T1','Turning')")
        conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M1','Lathe')")
        conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T1')")
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O1','Operator')")
        conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M1')")
        conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P1','Part')")
        conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B1','P1',10)")
        case = _ReviewLedgerCase(conn)
        case.op_id = case.op()
    case.plan(1, [case.op_id])
    try:
        yield case
    finally:
        conn.close()

EXPECTED_HEADERS = [
    "批次",
    "工序",
    "计划开始",
    "实际开始",
    "开工偏差",
    "计划结束",
    "实际结束",
    "完工偏差",
    "计划资源",
    "实际资源",
    "现场反馈状态",
]


def test_workbench_report_bounds_finish_cohort_before_detail_admission(ledger_case, monkeypatch):
    from flask import Blueprint, Flask, g

    from core.models.workbench_command import WorkbenchCommandRejected
    from core.models.workbench_plan_scope import PlanReadScope
    from core.models.workbench_report import ReportScope
    from core.services.workbench.plan import queries as plan_queries
    from core.services.workbench.report import facts as report_facts
    from web.routes.workbench.reports import register_report_routes

    case = ledger_case
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',10)")
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M3','Other batch lathe')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M3','T1')")
    others = [case.op('CROSS-' + str(index), batch='B2', seq=index) for index in (1, 2)]
    case.plan(2, [case.op_id] + others, end='2026-09-10 00:00:00')
    update_schedule_rows(case.conn, 2, where="op_id <> ?", params=(case.op_id,), machine_id='M3')
    update_schedule_rows(case.conn, 2, where="op_id = ?", params=(case.op_id,), end_time='2026-09-09T23:59:59.123456')
    case.conn.commit()
    monkeypatch.setattr(plan_queries, 'MAX_WINDOW_OPERATIONS', 2)
    monkeypatch.setattr(report_facts, 'MAX_WINDOW_OPERATIONS', 2)
    app = Flask('bounded-finish-report')
    install_wall_clock(app, datetime.now)
    app.config.update(TESTING=True, SECRET_KEY='bounded-finish-test')
    bp = Blueprint('bounded_finish_report', __name__)
    register_report_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def database():
        g.db = case.conn

    client, url = app.test_client(), '/api/workbench/v1/analytics'
    whole = client.get(url)
    assert whole.status_code == 413 and whole.get_json()['error']['code'] == 'query_too_large'
    dates = {'plan_finish_date_from': '2026-09-09', 'plan_finish_date_to': '2026-09-09'}
    before = case.conn.total_changes
    resource_map_calls, original_maps = [], report_facts.WorkbenchReportFacts._resource_maps

    def captured_resources(plan_context, rows):
        resource_map_calls.append(rows)
        return original_maps(plan_context, rows)

    with monkeypatch.context() as patch:
        patch.setattr(report_facts.WorkbenchReportFacts, '_resource_maps', staticmethod(captured_resources))
        first = client.get(url, query_string=dates)
    assert len(resource_map_calls) == 1
    assert first.status_code == 200, first.get_data(as_text=True)
    payload = first.get_json()
    assert payload['data']['summary']['operations'] == 1
    assert payload['data']['rows'][0]['planned_end'] == '2026-09-09T23:59:59.123456'
    export_scope = {**dates, 'snapshot_ref': payload['meta']['snapshot_ref'], 'format': 'csv'}
    exported = client.get(url + '/export', query_string=export_scope)
    assert exported.status_code == 200 and exported.headers['X-Workbench-Row-Count'] == '1'
    for kind in ('utilization', 'downtime'):
        catalog = client.get('/api/workbench/v1/reports/' + kind, query_string={
            'window_date_from': '2026-09-09', 'window_date_to': '2026-09-09'})
        assert catalog.status_code == 200, catalog.get_data(as_text=True)
        assert catalog.get_json()['data']['scope']['selection'] == 'schedule_window_overlap'
    batch = client.get(url, query_string={'batch_ref': case.ref('batch', 'B1')})
    assert batch.status_code == 200 and batch.get_json()['data']['summary']['operations'] == 1
    choices = batch.get_json()['data']['choices']
    assert {row['label'] for row in choices['batch']} == {'B1', 'B2'}
    assert {row['label'] for row in choices['machine']} == {'Lathe', 'Other batch lathe'}
    other_ref = next(row['ref'] for row in choices['batch'] if row['label'] == 'B2')
    switched = client.get(url, query_string={'batch_ref': other_ref})
    assert switched.status_code == 200 and switched.get_json()['data']['summary']['operations'] == 2
    assert case.conn.total_changes == before
    case.conn.execute("UPDATE Machines SET name='Changed outside selected scope' WHERE machine_id='M3'")
    case.conn.commit()
    stale_choices = client.get(url + '/export', query_string=export_scope)
    assert stale_choices.status_code == 409 and stale_choices.get_json()['error']['code'] == 'snapshot_stale'
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Active reported lathe')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2')")
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M4','Unused lathe')")
    case.conn.commit()
    historical_ref = case.ref('machine', 'M2')
    unused_ref = case.ref('machine', 'M4')
    case.command('create', case.task(2, case.op_id), case.values(10, actual_machine_ref=historical_ref))
    case.conn.execute("DELETE FROM Machines WHERE machine_id='M4'")
    case.conn.commit()
    deleted = client.get(url, query_string={'resource_type': 'machine', 'resource_ref': unused_ref})
    assert deleted.status_code == 404 and deleted.get_json()['error']['code'] == 'entity_not_found'
    empty = client.get(url, query_string={'resource_type': 'machine', 'resource_ref': historical_ref,
        'plan_finish_date_from': '2026-09-20', 'plan_finish_date_to': '2026-09-20'})
    assert empty.status_code == 200 and empty.get_json()['data']['summary']['operations'] == 0
    case.command('create', case.task(2, others[0]), {'effective_processing_hours': 0})
    before = case.conn.total_changes
    uncertain = {'batch_ref': other_ref, 'resource_type': 'machine', 'resource_ref': historical_ref}
    planned = client.get(url, query_string={**uncertain, 'resource_ref': case.ref('machine', 'M3')})
    assert planned.status_code == 200 and planned.get_json()['data']['summary']['operations'] == 2
    unreported = client.get(url, query_string={**uncertain, 'focus': 'unreported'})
    assert unreported.status_code == 200 and unreported.get_json()['data']['summary']['operations'] == 0
    omitted = client.get(url, query_string={**uncertain, 'resource_ref': 'unassigned'})
    assert omitted.status_code == 200 and omitted.get_json()['data']['summary']['operations'] == 1
    assert case.conn.total_changes == before
    export_scope['snapshot_ref'] = client.get(url, query_string=dates).get_json()['meta']['snapshot_ref']
    reader = plan_queries.WorkbenchPlanQueryService(case.conn)
    with reader.read_snapshot() as context:
        selected, _ = context.selected(case.plan_ref(2))
        assert selected.version == 2
        with pytest.raises(WorkbenchCommandRejected) as rejection:
            reader.workspace(context, PlanReadScope(case.plan_ref(2)))
    assert rejection.value.code == 'query_too_large'
    update_schedule_rows(case.conn, 2, where="op_id = ?", params=(case.op_id,), end_time='2026-09-09 23:59:59.234567')
    case.conn.commit()
    stale = client.get(url + '/export', query_string=export_scope)
    assert stale.status_code == 409 and stale.get_json()['error']['code'] == 'snapshot_stale'
    reused = report_facts.WorkbenchReportFacts(case.conn)
    scope = ReportScope(**dates)
    with reused.read_snapshot() as snapshot:
        assert len(reused.read(snapshot.plan_context, scope, bind_snapshot=lambda _scope, _fp: None,
                               include_choices=False, revisions=snapshot.revisions)['rows']) == 1

def test_workbench_report_restores_second_page_once_and_keeps_export_binding(ledger_case, monkeypatch, record_property):
    from flask import Blueprint, Flask, g

    from core.services.workbench.report.facts import WorkbenchReportFacts
    from web.routes.workbench.reports import register_report_routes

    case = ledger_case
    others = [case.op('R18-' + str(index), seq=index) for index in range(2, 12)]
    case.plan(2, [case.op_id] + others)
    app = Flask('direct-report-page')
    install_wall_clock(app, datetime.now)
    app.config.update(TESTING=True, SECRET_KEY='temporary-direct-report-page')
    bp = Blueprint('direct_report_page', __name__)
    register_report_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def database():
        g.db = case.conn

    original, calls = WorkbenchReportFacts.read, []

    def captured(reader, plan_context, scope, **kwargs):
        calls.append(scope)
        return original(reader, plan_context, scope, **kwargs)

    client, url, query = app.test_client(), '/api/workbench/v1/analytics', {'page': 2, 'size': 10}
    before = case.conn.total_changes
    with monkeypatch.context() as patch:
        patch.setattr(WorkbenchReportFacts, 'read', captured)
        response = client.get(url, query_string=query)
    assert response.status_code == 200, response.get_json()
    direct = response.get_json()
    assert len(calls) == 1 and direct['data']['page']['number'] == 2
    assert direct['data']['page']['total'] == 11 and len(direct['data']['rows']) == 1
    record_property('direct_page', 2)
    record_property('fact_query_calls', len(calls))
    record_property('data_fields', sorted(direct['data']))
    token = direct['meta']['snapshot_ref']
    from core.services.workbench.report import queries as report_queries

    def unwanted_workspace(*args, **kwargs):
        raise AssertionError('A detail read must not build the list workspace')

    detail_url = url + '/operations/' + direct['data']['rows'][0]['operation_ref']
    from core.models.workbench_execution import ExecutionProjection

    to_dict_calls, orig_to_dict = [], ExecutionProjection.to_dict

    def counted_to_dict(self):
        to_dict_calls.append(self.operation_ref)
        return orig_to_dict(self)

    with monkeypatch.context() as patch:
        patch.setattr(report_queries, 'summary', unwanted_workspace)
        patch.setattr(report_queries, 'charts', unwanted_workspace)
        patch.setattr(ExecutionProjection, 'to_dict', counted_to_dict)
        detail = client.get(detail_url, query_string={**query, 'snapshot_ref': token})
    assert detail.status_code == 200, detail.get_json()
    assert to_dict_calls == [direct['data']['rows'][0]['operation_ref']]
    assert set(detail.get_json()['data']) == {'plan', 'detail'}
    assert detail.get_json()['data']['detail']['operation'] == direct['data']['rows'][0]
    excluded_scope = {'query': 'no matching operation'}
    excluded = client.get(url, query_string=excluded_scope).get_json()
    outside = client.get(detail_url, query_string={**excluded_scope, 'snapshot_ref': excluded['meta']['snapshot_ref']})
    assert outside.status_code == 404 and outside.get_json()['error']['code'] == 'entity_not_found'
    repeated = client.get(url, query_string={**query, 'snapshot_ref': token}).get_json()
    assert repeated['data'] == direct['data'] and repeated['meta'].keys() == direct['meta'].keys()
    assert repeated['meta']['request_ref'] != direct['meta']['request_ref']
    assert all(repeated['meta'][key] == value for key, value in direct['meta'].items() if key != 'request_ref')
    for target in (url + '/export', url + '/operations/' + direct['data']['rows'][0]['operation_ref']):
        missing = client.get(target, query_string=query)
        assert missing.status_code == 400 and missing.get_json()['error']['code'] == 'snapshot_required'
        bound = client.get(target, query_string={**query, 'snapshot_ref': token})
        assert bound.status_code == 200, bound.get_json()
    changed = client.get(url, query_string={**query, 'batch_ref': case.ref('batch', 'B1'), 'snapshot_ref': token})
    assert changed.status_code == 409 and changed.get_json()['error']['code'] == 'snapshot_stale'
    assert case.conn.total_changes == before
    # Catalog pages use the same direct-page snapshot contract.
    from web.routes.workbench import reports_catalog

    for index, operation_id in enumerate(others, 2):
        machine_id = 'R18-CATALOG-' + str(index)
        case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES (?,?)", (machine_id, 'Catalog machine ' + str(index)))
        case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,'T1')", (machine_id,))
        update_schedule_rows(case.conn, 2, where="op_id = ?", params=(operation_id,), machine_id=machine_id, sync_history=False)
    case.conn.commit()
    catalog_calls, catalog_read = [], reports_catalog.catalog_facts

    def captured_catalog(reader, plan_context, scope, **kwargs):
        catalog_calls.append(scope)
        return catalog_read(reader, plan_context, scope, **kwargs)

    catalog_url = '/api/workbench/v1/reports/utilization'
    from contextlib import contextmanager

    admitted = []

    @contextmanager
    def catalog_slot():
        admitted.append(True)
        yield

    with monkeypatch.context() as patch:
        patch.setattr(reports_catalog.PLAN_READ_SLOTS, 'slot', catalog_slot)
        rejected = client.get(catalog_url, query_string={'snapshot_ref': 'invalid'})
        assert rejected.status_code == 409 and rejected.get_json()['error']['code'] == 'snapshot_stale'
        for invalid_page in ('１', '+1', '0'):
            rejected = client.get(catalog_url, query_string={'page': invalid_page})
            assert rejected.status_code == 400 and rejected.get_json()['error']['code'] == 'invalid_input'
    assert admitted == []
    before = case.conn.total_changes
    with monkeypatch.context() as patch:
        patch.setattr(reports_catalog, 'catalog_facts', captured_catalog)
        response = client.get(catalog_url, query_string=query)
    assert response.status_code == 200, response.get_json()
    direct_catalog = response.get_json()
    assert len(catalog_calls) == 1 and direct_catalog['data']['page']['number'] == 2
    assert direct_catalog['data']['page']['total'] == 12 and len(direct_catalog['data']['rows']) == 2
    record_property('catalog_direct_page_fact_calls', len(catalog_calls))
    catalog_token = direct_catalog['meta']['snapshot_ref']
    rebound = client.get(catalog_url, query_string={**query, 'snapshot_ref': catalog_token}).get_json()
    assert rebound['data'] == direct_catalog['data']
    missing = client.get(catalog_url + '/export', query_string={**query, 'format': 'csv'})
    assert missing.status_code == 400 and missing.get_json()['error']['code'] == 'snapshot_required'
    from core.services.workbench.report import exports as report_exports

    static_encodes, original_scope_text = [], report_exports.scope_text

    def capture_scope(data):
        static_encodes.append(data['scope'])
        return original_scope_text(data)

    with monkeypatch.context() as patch:
        patch.setattr(report_exports, 'scope_text', capture_scope)
        exported = client.get(catalog_url + '/export', query_string={**query, 'snapshot_ref': catalog_token, 'format': 'csv'})
    assert len(static_encodes) == 1
    assert exported.status_code == 200 and exported.headers['X-Workbench-Row-Count'] == '12'
    # 每行同一句中文筛选范围：统计对象与占用来源写中文，计划编号、统计起止日与计算方式版本照原值。
    import csv
    from io import StringIO

    scope = direct_catalog['data']['scope']
    assert {row['筛选范围'] for row in csv.DictReader(StringIO(exported.data.decode('utf-8-sig')))} == {
        '统计对象：与统计起止日相交的安排 · 计划编号：' + scope['plan_ref'] + ' · 统计起日：' + scope['window_date_from']
        + ' · 统计止日：' + scope['window_date_to'] + ' · 占用来源：正式计划安排 · 计算方式版本：available_occupancy_v2'}
    assert case.conn.total_changes == before

def _all_workbook_values(wb) -> str:
    values = []
    for ws in wb.worksheets:
        values.append(ws.title)
        for row in ws.iter_rows():
            for cell in row:
                if cell.value is not None:
                    values.append(str(cell.value))
    return "\n".join(values)

def test_execution_review_xlsx_uses_canonical_labels_when_legacy_export_aliases_exist() -> None:
    row = {
        "batch_id_label": "B1",
        "operation_label": "OP10 / 车削",
        "planned_start_time_label": "2026-05-01 08:00:00",
        "actual_start_time_label": "2026-05-01 08:10:00",
        "start_deviation_label": "晚了 10 分钟",
        "planned_end_time_label": "2026-05-01 09:00:00",
        "actual_end_time_label": "2026-05-01 09:05:00",
        "end_deviation_label": "晚了 5 分钟",
        "planned_resource_label": "计划资源",
        "actual_resource_label": "实际资源",
        "feedback_status_label": "已完工",
        "planned_resource_export_label": "旧计划资源",
        "actual_resource_export_label": "旧实际资源",
    }

    wb = openpyxl.load_workbook(export_execution_review_xlsx([row], summary_rows=[["计划编号", "P1"]]), data_only=True)
    try:
        ws = wb["计划和现场实际"]
        assert [cell.value for cell in ws[1]] == EXPECTED_HEADERS
        assert ws["I2"].value == "计划资源"
        assert ws["J2"].value == "实际资源"
        all_values = _all_workbook_values(wb)
        for token in ("旧计划资源", "旧实际资源"):
            assert token not in all_values
    finally:
        wb.close()


def test_report_date_limit_and_offline_view_contract():
    from datetime import date

    with pytest.raises(ValidationError, match="日期范围不能超过 62 天"):
        ensure_report_date_range_within_limit(date(2026, 1, 1), date(2026, 4, 15))


def test_standalone_execution_xlsx_stream_keeps_canonical_headers():
    output = export_execution_review_xlsx(
        [
            {
                "batch_id_label": "B1",
                "operation_label": "OP10 / 车削",
                "planned_start_time_label": "2026-05-01 08:00:00",
                "actual_start_time_label": "2026-05-01 08:10:00",
                "start_deviation_label": "晚了 10 分钟",
                "planned_end_time_label": "2026-05-01 09:00:00",
                "actual_end_time_label": "2026-05-01 09:05:00",
                "end_deviation_label": "晚了 5 分钟",
                "planned_resource_label": "一号设备 / 张三",
                "actual_resource_label": "二号设备 / 李四",
                "feedback_status_label": "已完工",
            }
        ],
        summary_rows=[["计划编号", "P1"]], write_only=True)
    workbook = openpyxl.load_workbook(BytesIO(output.read()), data_only=True)
    try:
        sheet = workbook["计划和现场实际"]
        assert [cell.value for cell in sheet[1]] == EXPECTED_HEADERS
        assert sheet["J2"].value == "二号设备 / 李四"
    finally:
        workbook.close()


def test_report_workspace_uses_lightweight_ledger_while_detail_and_records_export_load_target_history(
    ledger_case, monkeypatch
):
    import csv
    from io import StringIO

    from flask import Blueprint, Flask, g

    from core.models.workbench_execution import ExecutionProjection
    from core.services.execution import projection as exec_projection
    from core.services.workbench.report import facts as report_facts
    from web.routes.workbench.reports import register_report_routes

    case = ledger_case
    other_op_id = case.op("OP2", seq=2)
    case.plan(2, [case.op_id, other_op_id])
    created = case.command(
        "create", case.task(2, other_op_id), case.values(5, remark="initial", report_no="000123"))["data"]["rows"][0]
    first_report = case.report_projection(created["report_ref"])
    case.command(
        "correct",
        first_report.report_ref,
        {"original_revision_ref": first_report.revision_ref, "reason": "复核数量", "completed_quantity": 6},
    )

    app = Flask("lightweight-report-review")
    install_wall_clock(app, datetime.now)
    app.config.update(TESTING=True, SECRET_KEY="lightweight-report-review-test")
    bp = Blueprint("lightweight_report_review", __name__)
    register_report_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def database():
        g.db = case.conn

    client, url = app.test_client(), "/api/workbench/v1/analytics"
    history_calls, orig_build_history = [], exec_projection.validated_correction_history

    def counted_history(rows, *args, **kwargs):
        history_calls.append(len(rows))
        return orig_build_history(rows, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(exec_projection, "validated_correction_history", counted_history)
        listing = client.get(url)
        records_listing = client.get(url, query_string={"topic": "records"})
    assert listing.status_code == 200, listing.get_json()
    assert records_listing.status_code == 200, records_listing.get_json()
    assert history_calls == []
    assert records_listing.get_json()["data"]["rows"][0]["revision_count"] == 2
    assert records_listing.get_json()["data"]["rows"][0]["completed_quantity"] == 6

    token = listing.get_json()["meta"]["snapshot_ref"]
    with monkeypatch.context() as patch:
        patch.setattr(exec_projection, "validated_correction_history", counted_history)
        delivery_export = client.get(
            url + "/export", query_string={"topic": "delivery", "format": "csv", "snapshot_ref": token}
        )
    assert delivery_export.status_code == 200
    assert history_calls == []

    with monkeypatch.context() as patch:
        patch.setattr(exec_projection, "validated_correction_history", counted_history)
        records_export = client.get(
            url + "/export", query_string={"topic": "records", "format": "csv", "snapshot_ref": token}
        )
    assert records_export.status_code == 200
    assert history_calls == [2]
    exported_rows = list(csv.DictReader(StringIO(records_export.data.decode("utf-8-sig"))))
    assert len(exported_rows) == 1
    # 完整更正记录逐次写成中文明细：每次修订一条，动作、登记时间、原因、人员、前后各项与编号都在。
    created_history, corrected_history = case.report_history(created["report_ref"])["correction_history"]
    machine_ref, operator_ref = case.ref("machine", "M1"), case.ref("operator", "O1")

    def revision_head(revision, action, reason):
        assert "T" in revision["recorded_at"]
        return ["动作：" + action, "登记时间：" + revision["recorded_at"].replace("T", " "), "原因：" + reason,
                "记录人：" + revision["local_operator"], "经办人：" + revision["declared_operator"]]

    def revision_refs(revision):
        return ["版本编号：" + revision["revision_ref"], "结果编号：" + revision["receipt_ref"]]

    # 数字样式的报工单号在 CSV 里加一撇当文本；本次实际起止、登记时间写空格分隔的工厂本地时刻。
    assert exported_rows[0]["报工单号"] == "'000123"
    assert [exported_rows[0][name] for name in ("实际开工", "本次实际结束", "实际记录时间")] == [
        "2026-09-09 08:00:00", "2026-09-09 10:00:00", "2026-09-09 10:00:00"]
    assert exported_rows[0]["登记时间"] == created_history["recorded_at"].replace("T", " ")
    assert exported_rows[0]["完整更正记录"].split("；") == [
        " · ".join(revision_head(created_history, "新增", "无") + [
            "更正前：新增，无原值", "实际开工：2026-09-09 08:00:00", "本次实际结束：2026-09-09 10:00:00",
            "本次完成数量：5", "有效加工工时（小时）：1.5", "备注：initial"] + revision_refs(created_history) + [
            "新设备编号：" + machine_ref, "新人员编号：" + operator_ref]),
        " · ".join(revision_head(corrected_history, "更正", "复核数量") + [
            "实际开工：2026-09-09 08:00:00 → 2026-09-09 08:00:00", "本次实际结束：2026-09-09 10:00:00 → 2026-09-09 10:00:00",
            "本次完成数量：5 → 6", "有效加工工时（小时）：1.5 → 1.5", "备注：initial → initial"] + revision_refs(corrected_history) + [
            "原设备编号：" + machine_ref, "新设备编号：" + machine_ref, "原人员编号：" + operator_ref,
            "新人员编号：" + operator_ref]),
    ]

    healthy_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1",
        (str(case.op_id),),
    ).fetchone()[0]
    other_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1",
        (str(other_op_id),),
    ).fetchone()[0]

    history_calls.clear()
    to_dict_calls, orig_to_dict = [], ExecutionProjection.to_dict

    def counted_to_dict(self):
        to_dict_calls.append(self.operation_ref)
        return orig_to_dict(self)

    with monkeypatch.context() as patch:
        patch.setattr(exec_projection, "validated_correction_history", counted_history)
        patch.setattr(ExecutionProjection, "to_dict", counted_to_dict)
        healthy_detail = client.get(f"{url}/operations/{healthy_ref}", query_string={"snapshot_ref": token})
    assert healthy_detail.status_code == 200, healthy_detail.get_json()
    assert to_dict_calls == [healthy_ref]
    assert history_calls == []

    other_detail = client.get(f"{url}/operations/{other_ref}", query_string={"snapshot_ref": token})
    assert other_detail.status_code == 200, other_detail.get_json()
    assert len(other_detail.get_json()["data"]["detail"]["records"][0]["correction_history"]) == 2

    # 详情只读目标工序自己：整个范围超额时列表仍拒绝，健康工序的详情照常打开，自己超额的工序才被拒绝。
    from web.read_cache import get_read_cache

    with monkeypatch.context() as patch:
        patch.setattr(report_facts, "MAX_WINDOW_REPORTS", 1)
        get_read_cache(client.application).clear()
        too_many_list = client.get(url)
        healthy_under_cap = client.get(f"{url}/operations/{healthy_ref}", query_string={"snapshot_ref": token})
        own_too_many = client.get(f"{url}/operations/{other_ref}", query_string={"snapshot_ref": token})
    assert too_many_list.status_code == 413 and too_many_list.get_json()["error"]["code"] == "query_too_large"
    assert healthy_under_cap.status_code == 200, healthy_under_cap.get_json()
    assert healthy_under_cap.get_json()["data"]["detail"]["operation"]["operation_ref"] == healthy_ref
    assert own_too_many.status_code == 413 and own_too_many.get_json()["error"]["code"] == "query_too_large"


def test_unassigned_resource_never_collides_with_literal_none_resource_id_and_external_boundary_holds(ledger_case):
    from flask import Blueprint, Flask, g

    from tests.workbench.execution_ledger_support import END, START, publish_official_plan
    from web.routes.workbench.reports import register_report_routes

    case = ledger_case
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('None','Literal None Machine')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('None','T1')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('None','Literal None Operator')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('None','None')")
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',10), ('B3','P1',10)")
    unassigned_op_id = case.op("OP-UNASSIGNED", batch="B2", seq=1)
    ext_op_id = case.conn.execute(
        """INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_name,source,setup_us,unit_us,ext_us)
           VALUES ('OP-EXT','B3',1,'电镀','external',NULL,NULL,172800000000)"""
    ).lastrowid
    publish_official_plan(
        case.conn,
        2,
        [
            {"op_id": case.op_id, "machine_id": "None", "operator_id": "None", "start_time": START, "end_time": END},
            {"op_id": unassigned_op_id, "machine_id": None, "operator_id": None, "start_time": START, "end_time": END},
            {"op_id": ext_op_id, "machine_id": None, "operator_id": None, "start_time": START, "end_time": END},
        ],
    )
    case.conn.commit()

    case.command(
        "create",
        case.task(2, case.op_id),
        case.values(
            10,
            actual_machine_ref=case.ref("machine", "None"),
            actual_operator_ref=case.ref("operator", "None"),
        ),
    )
    case.command(
        "create",
        case.task(2, ext_op_id),
        {
            "actual_start": START,
            "actual_end": END,
            "completed_quantity": 10,
            "actual_machine_ref": None,
            "actual_operator_ref": None,
            "remark": "外协回厂",
        },
    )

    app = Flask("none-collision-and-external-boundary")
    install_wall_clock(app, datetime.now)
    app.config.update(TESTING=True, SECRET_KEY="none-collision-test")
    bp = Blueprint("none_collision_and_external_boundary", __name__)
    register_report_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def database():
        g.db = case.conn

    client, url = app.test_client(), "/api/workbench/v1/analytics"
    delivery = client.get(url).get_json()["data"]
    assert delivery["summary"]["operations"] == 3
    assert delivery["summary"]["production_reports"] == 2
    # 外协报工不填有效工时：汇总工时只算自制的 1.5，外协不算待补；资源工时只算自制工序，外协不进设备人员行。
    assert (delivery["summary"]["effective_processing_hours"], delivery["summary"]["unknown_hour_events"]) == (1.5, 0)
    assert [(row["resource_label"], row["effective_processing_hours"]) for row in delivery["resources"]["machines"]] == [
        ("Literal None Machine", 1.5)
    ]
    by_op_label = {row["operation_label"]: row for row in delivery["rows"]}
    assert by_op_label["OP1 / Turning"]["machine_label"] == "Literal None Machine"
    assert by_op_label["OP1 / Turning"]["operator_label"] == "Literal None Operator"
    assert by_op_label["OP-UNASSIGNED / Turning"]["machine_ref"] is None
    assert by_op_label["OP-UNASSIGNED / Turning"]["machine_label"] == "未填写"
    assert by_op_label["OP-UNASSIGNED / Turning"]["operator_ref"] is None
    assert by_op_label["OP-UNASSIGNED / Turning"]["operator_label"] == "未填写"
    assert by_op_label["OP-EXT / 电镀"]["operation_source"] == "external"
    assert (by_op_label["OP-EXT / 电镀"]["effective_processing_hours"], by_op_label["OP-EXT / 电镀"]["unknown_hour_events"]) == (
        None, 0)
    # 外协工序不占本厂设备、人员：写“不适用”而不是“未填写”；这道外协没记供应商，冻结名称为空。
    assert by_op_label["OP-EXT / 电镀"]["machine_ref"] is None
    assert (by_op_label["OP-EXT / 电镀"]["machine_label"], by_op_label["OP-EXT / 电镀"]["operator_label"]) == ("不适用", "不适用")
    assert by_op_label["OP-EXT / 电镀"]["supplier_label"] is None

    for topic in ("records", "quality"):
        topic_data = client.get(url, query_string={"topic": topic}).get_json()["data"]
        assert topic_data["summary"]["operations"] == 3
        assert topic_data["summary"]["production_reports"] == 2
        if topic == "records":
            external_records = [row for row in topic_data["rows"] if row["operation_source"] == "external"]
            assert external_records and all(
                (row["machine_ref"], row["machine_label"], row["operator_label"], row["supplier_label"])
                == (None, "不适用", "不适用", None)
                for row in external_records
            )

    machines_data = client.get(url, query_string={"topic": "machines"}).get_json()["data"]
    assert [(r["resource_label"], r["production_reports"]) for r in machines_data["rows"]] == [
        ("Literal None Machine", 1)
    ]
    assert (
        machines_data["summary"]["operations"],
        machines_data["summary"]["production_reports"],
        machines_data["summary"]["effective_processing_hours"],
        machines_data["summary"]["unknown_hour_events"],
    ) == (1, 1, 1.5, 0)
    people_data = client.get(url, query_string={"topic": "people"}).get_json()["data"]
    assert [(r["resource_label"], r["production_reports"]) for r in people_data["rows"]] == [
        ("Literal None Operator", 1)
    ]
    assert (
        people_data["summary"]["operations"],
        people_data["summary"]["production_reports"],
        people_data["summary"]["effective_processing_hours"],
        people_data["summary"]["unknown_hour_events"],
    ) == (1, 1, 1.5, 0)

    unassigned_filtered = client.get(
        url, query_string={"resource_type": "machine", "resource_ref": "unassigned"}
    ).get_json()["data"]
    assert [row["operation_label"] for row in unassigned_filtered["rows"]] == ["OP-UNASSIGNED / Turning"]

    # 导出的筛选范围写页面已选条件的中文：资源类型、未分配写“未填写”；没选的条件不写。
    import csv
    from io import StringIO

    def export(fmt, **scope):
        listing = client.get(url, query_string=scope)
        assert listing.status_code == 200, listing.get_json()
        exported = client.get(url + "/export", query_string={
            **scope, "format": fmt, "snapshot_ref": listing.get_json()["meta"]["snapshot_ref"]})
        assert exported.status_code == 200, exported.get_json()
        return listing.get_json()["data"]["plan"]["plan_ref"], exported.data

    plan_ref, data = export("csv", resource_type="machine", resource_ref="unassigned")
    assert {row["筛选范围"] for row in csv.DictReader(StringIO(data.decode("utf-8-sig")))} == {
        "计划编号：" + plan_ref + " · 资源类型：设备 · 关联资源：未填写"}
    # 选中的批次、资源写实际所选对象（批次号、资源名称），分析范围写页面叫法，日期与搜索词照原值；人员专题的行里没有批次，
    # 批次号取自命中的工序。
    plan_ref, data = export("xlsx", topic="people", batch_ref=case.ref("batch", "B1"), resource_type="operator",
                            resource_ref=case.ref("operator", "None"), plan_finish_date_from="2026-09-09",
                            plan_finish_date_to="2026-09-09", query="OP1", focus="complete")
    workbook = openpyxl.load_workbook(BytesIO(data), read_only=True)
    try:
        items = {row[0]: row[1] for row in workbook["范围与计算方式"].iter_rows(values_only=True)}
    finally:
        workbook.close()
    assert items["筛选范围"] == (
        "计划编号：" + plan_ref + " · 计划完工起日：2026-09-09 · 计划完工止日：2026-09-09 · 批次：B1 · 搜索：OP1"
        " · 资源类型：人员 · 关联资源：Literal None Operator · 分析范围：已确认整道完工")


def test_external_operations_carry_frozen_supplier_and_not_applicable_resources_in_every_review_outlet(ledger_case):
    """外协工序按这一版排程行冻结的工序来源归属，五处出口逐字一致：工序完成情况专题行、单工序详情（工序与逐次报工）、
    正式执行复盘页、逐次报工专题行都带冻结的供应商永久编号与名称（采用后改名仍是冻结旧名，没记供应商时都是 None），
    实际设备、人员写“不适用”、没有编号；正式执行复盘 XLSX 的计划资源写冻结的外协供应商（没记供应商写“未指定外协供应商”），
    实际资源单列只写一个“不适用”，不写成“未安排计划资源”“未填写”。本厂工序照旧按报工写设备 / 人员。"""
    from flask import Blueprint, Flask, g

    from tests.workbench.execution_ledger_support import END, START, publish_official_plan
    from web.routes.workbench.reports import register_report_routes

    case = ledger_case
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name,default_ext_us) VALUES ('S1','电镀一厂',172800000000)")
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',10)")
    # OP-EXT-N 是历史已发布版本或排程表结构允许的空供方外协行（``Schedule.supplier_label IS NULL``），
    # 出口按契约写“未指定外协供应商”。
    supplied, unsupplied = (
        case.conn.execute(
            "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_name,source,supplier_id,ext_us)"
            " VALUES (?,'B2',?,'电镀','external',?,172800000000)",
            (code, seq, supplier),
        ).lastrowid
        for code, seq, supplier in (("OP-EXT-S", 1, "S1"), ("OP-EXT-N", 2, None))
    )
    publish_official_plan(
        case.conn,
        2,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1", "start_time": START, "end_time": END},
            {"op_id": supplied, "machine_id": None, "operator_id": None, "start_time": START, "end_time": END},
            {"op_id": unsupplied, "machine_id": None, "operator_id": None, "start_time": START, "end_time": END},
        ],
    )
    # 采用后供应商改名：复盘仍写这一版冻结的名称。
    case.conn.execute("UPDATE Suppliers SET name='电镀一厂新名' WHERE supplier_id='S1'")
    case.conn.commit()
    case.command("create", case.task(2, case.op_id), case.values(10))
    case.command("create", case.task(2, supplied), case.external_values(10))
    # 后道外协在前道回厂后才开工，报工不和前道冲突。
    case.command("create", case.task(2, unsupplied), case.external_values(10, actual_start=END, actual_end="2026-09-09T11:00:00"))

    app = Flask("external-supplier-review")
    install_wall_clock(app, datetime.now)
    app.config.update(TESTING=True, SECRET_KEY="external-supplier-review-test")
    bp = Blueprint("external_supplier_review", __name__)
    register_report_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def database():
        g.db = case.conn

    client, url = app.test_client(), "/api/workbench/v1/analytics"
    supplier_ref, machine_ref, operator_ref = case.ref("supplier", "S1"), case.ref("machine", "M1"), case.ref("operator", "O1")
    not_applicable = {"actual_machine_ref": None, "actual_machine_refs": [], "actual_machine_label": "不适用",
                      "actual_operator_ref": None, "actual_operator_refs": [], "actual_operator_label": "不适用"}
    expected_operations = {
        "OP1 / Turning": {"supplier_ref": None, "supplier_label": None,
                          "actual_machine_ref": machine_ref, "actual_machine_refs": [machine_ref], "actual_machine_label": "Lathe",
                          "actual_operator_ref": operator_ref, "actual_operator_refs": [operator_ref],
                          "actual_operator_label": "Operator"},
        "OP-EXT-S / 电镀": {"supplier_ref": supplier_ref, "supplier_label": "电镀一厂", **not_applicable},
        "OP-EXT-N / 电镀": {"supplier_ref": None, "supplier_label": None, **not_applicable},
    }
    expected_records = {
        "OP1 / Turning": (None, None, machine_ref, "Lathe", operator_ref, "Operator"),
        "OP-EXT-S / 电镀": (supplier_ref, "电镀一厂", None, "不适用", None, "不适用"),
        "OP-EXT-N / 电镀": (None, None, None, "不适用", None, "不适用"),
    }

    def operation_fields(rows):
        return {row["operation_label"]: {key: row[key] for key in expected_operations[row["operation_label"]]}
                for row in rows}

    def record_fields(rows):
        return {row["operation_label"]: tuple(row[key] for key in (
            "supplier_ref", "supplier_label", "machine_ref", "machine_label", "operator_ref", "operator_label"))
                for row in rows}

    delivery = client.get(url)
    assert delivery.status_code == 200, delivery.get_json()
    delivery_rows = delivery.get_json()["data"]["rows"]
    assert operation_fields(delivery_rows) == expected_operations
    records = client.get(url, query_string={"topic": "records"})
    assert records.status_code == 200, records.get_json()
    assert record_fields(records.get_json()["data"]["rows"]) == expected_records
    token = delivery.get_json()["meta"]["snapshot_ref"]
    for row in delivery_rows:
        detail = client.get(url + "/operations/" + row["operation_ref"], query_string={"snapshot_ref": token})
        assert detail.status_code == 200, detail.get_json()
        detail_data = detail.get_json()["data"]["detail"]
        assert detail_data["operation"] == row
        assert record_fields(detail_data["records"]) == {row["operation_label"]: expected_records[row["operation_label"]]}

    official = client.get("/api/workbench/v1/reports/official-review")
    assert official.status_code == 200, official.get_json()
    assert operation_fields(official.get_json()["data"]["rows"]) == expected_operations
    reviewed = client.get("/api/workbench/v1/reports/official-review/export",
                          query_string={"snapshot_ref": official.get_json()["meta"]["snapshot_ref"]})
    assert reviewed.status_code == 200, reviewed.get_json()
    workbook = openpyxl.load_workbook(BytesIO(reviewed.data), data_only=True)
    try:
        sheet = workbook["计划和现场实际"]
        headers = [cell.value for cell in sheet[1]]
        columns = [headers.index(name) for name in ("工序", "计划资源", "实际资源")]
        rows = {values[columns[0]]: (values[columns[1]], values[columns[2]])
                for values in sheet.iter_rows(min_row=2, values_only=True)}
    finally:
        workbook.close()
    assert rows == {
        "OP1 / Turning": ("Lathe / Operator", "Lathe / Operator"),
        "OP-EXT-S / 电镀": ("外协供应商：电镀一厂", "不适用"),
        "OP-EXT-N / 电镀": ("未指定外协供应商", "不适用"),
    }


def test_padded_operation_name_preserved_in_review_screen_and_xlsx_export(ledger_case):
    from flask import Blueprint, Flask, g

    from tests.workbench.execution_ledger_support import END, START, publish_official_plan
    from web.routes.workbench.reports import register_report_routes

    case = ledger_case
    pad_op_id = case.conn.execute(
        """INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_us,unit_us)
           VALUES ('OP-PAD','B1',2,'T1',' A ','internal',1800000000,900000000)"""
    ).lastrowid
    publish_official_plan(
        case.conn,
        2,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1", "start_time": START, "end_time": END},
            {
                "op_id": pad_op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": END,
                "end_time": "2026-09-09T11:00:00",
            },
        ],
    )
    case.conn.commit()

    app = Flask("padded-op-name-review")
    install_wall_clock(app, datetime.now)
    app.config.update(TESTING=True, SECRET_KEY="padded-op-name-review-test")
    bp = Blueprint("padded_op_name_review", __name__)
    register_report_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def database():
        g.db = case.conn

    client, url = app.test_client(), "/api/workbench/v1/analytics"
    resp = client.get(url)
    assert resp.status_code == 200, resp.get_json()
    payload = resp.get_json()
    labels = [row["operation_label"] for row in payload["data"]["rows"]]
    assert "OP-PAD /  A " in labels

    exported = client.get(
        url + "/export",
        query_string={"format": "xlsx", "snapshot_ref": payload["meta"]["snapshot_ref"]},
    )
    assert exported.status_code == 200
    workbook = openpyxl.load_workbook(BytesIO(exported.data), data_only=True)
    try:
        sheet = workbook["范围全部结果"]
        headers = [cell.value for cell in sheet[1]]
        op_col = headers.index("工序") + 1
        xlsx_labels = [sheet.cell(row=idx, column=op_col).value for idx in range(2, sheet.max_row + 1)]
        assert "OP-PAD /  A " in xlsx_labels
    finally:
        workbook.close()

    # 正式执行复盘走真实下载出口，整行标签里的工序名同样保留首尾空格。
    official = client.get("/api/workbench/v1/reports/official-review")
    assert official.status_code == 200, official.get_json()
    reviewed = client.get("/api/workbench/v1/reports/official-review/export",
                          query_string={"snapshot_ref": official.get_json()["meta"]["snapshot_ref"]})
    assert reviewed.status_code == 200, reviewed.get_json()
    review_wb = openpyxl.load_workbook(BytesIO(reviewed.data), data_only=True)
    try:
        review_sheet = review_wb["计划和现场实际"]
        review_labels = [review_sheet.cell(row=idx, column=2).value for idx in range(2, review_sheet.max_row + 1)]
        assert "OP-PAD /  A " in review_labels
    finally:
        review_wb.close()
