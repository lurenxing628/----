"""Execution reads keep their real cohort without unrelated plan projections."""

import csv
from datetime import datetime, timedelta
from io import BytesIO, StringIO

import pytest
from openpyxl import load_workbook

from core.models.hours import exact_hours_text, stored_exact_hours, sum_hours
from core.models.process_route_text import serialize_route_rows
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_WINDOW_REPORTS
from core.models.workbench_process_route import admit_route_text
from core.services.workbench.plan import queries
from data.repositories.schedule_plan_query_repo import SchedulePlanQueryRepository
from tests._support.gantt_current_js import run_current_js
from tests.workbench.execution_ledger_support import all_rows, publish_official_plan
from tests.workbench.field_workspace_support import FieldAPI, _ledger_fixture, success  # noqa: F401
from tests.workbench.point_downstream_support import ACTUAL, FIELD, app_for, read_body


def _three_tasks(case):
    second, third = case.op('OP2', seq=2), case.op('OP3', seq=3)
    rows = [
        {
            'op_id': op_id,
            'machine_id': 'M1',
            'operator_id': 'O1',
            'start_time': '2026-09-09T' + start,
            'end_time': '2026-09-09T' + end,
        }
        for op_id, start, end in (
            (case.op_id, '08:00:00', '10:00:00'),
            (second, '10:00:00', '12:00:00'),
            (third, '12:00:00', '14:00:00'),
        )
    ]
    publish_official_plan(case.conn, 2, rows)
    case.conn.commit()
    case.path = case.conn.execute('PRAGMA database_list').fetchone()[2]
    return case.plan_ref(2), [case.task(2, op_id) for op_id in (case.op_id, second, third)]


def _no_gantt_graph_read(message):
    """在甘特图节点读取入口上拦下整份工序图的读取。"""
    def guarded(*args, **kwargs):
        pytest.fail(message)

    return guarded


def _unrelated_too_large(*args, **kwargs):
    raise WorkbenchCommandRejected('query_too_large', 'Oversized unrelated baseline comparison.', 413)


def test_unrelated_plan_projection_cannot_block_execution_cohort(ledger_case, monkeypatch):
    case = ledger_case
    plan_ref, refs = _three_tasks(case)
    api = FieldAPI(case)
    task = api.task(plan_ref=plan_ref)
    api.create(case.values(2), task)
    client = app_for(case).test_client()
    before = all_rows(case.conn)
    monkeypatch.setattr(queries, 'workspace_projections', _unrelated_too_large)
    full = client.get('/api/workbench/v1/plans/' + plan_ref + '/workspace')
    assert full.status_code == 413 and full.get_json()['error']['code'] == 'query_too_large'
    scope = dict(plan_ref=plan_ref, range_start='2026-09-09T08:00:00', range_end='2026-09-09T10:00:00')
    field = read_body(client, FIELD + '/tasks', **scope)
    actual = read_body(client, ACTUAL, **scope)
    row, = field['data']['tasks']
    item, = actual['data']['items']
    assert row['task_ref'] == item['task']['task_ref'] == refs[0]
    assert row['quantity'] == item['task']['quantity'] == 10
    assert row['quantity_basis'] == item['task']['quantity_basis'] == 'run_admission'
    assert row['execution']['target_quantity'] == item['execution']['target_quantity'] == 10
    assert row['planned_start'] == item['task']['start'] == scope['range_start']
    assert row['planned_end'] == item['task']['end'] == scope['range_end']
    assert row['execution']['execution_state'] == item['execution']['execution_state'] == 'partial'
    assert row['execution']['reports'][0]['revision_ref'] == item['execution']['reports'][0]['revision_ref']
    assert row['execution']['reports'][0]['revision_count'] == item['execution']['reports'][0]['revision_count'] == 1
    detail = read_body(client, FIELD + '/tasks/' + refs[0], **scope, snapshot_ref=field['meta']['snapshot_ref'])

    detail_only_report_keys = (
        'write_context',
        'correction_history',
        'recorded_plan_relation',
        'actual_machine_business_code',
        'actual_operator_business_code',
        'actual_machine_recordable_now',
        'actual_operator_recordable_now',
    )

    def listed_facts(task):
        execution = {key: value for key, value in task['execution'].items() if key not in ('write_context', 'voided_reports')}
        execution['reports'] = [
            {key: value for key, value in report.items() if key not in detail_only_report_keys}
            for report in execution['reports']
        ]
        return {**task, 'execution': execution}

    # Neither the list nor the actual Gantt carries write contexts, correction history, voided reports or
    # detail-only recorded_plan_relation / actual_*_business_code / actual_*_recordable_now; recording reads the detail for them, and the detail projects the same facts.
    assert not {'planned_machine_recordable_now', 'planned_operator_recordable_now'} & set(item['task'])
    for execution in (row['execution'], item['execution']):
        assert not {'write_context', 'voided_reports'} & set(execution)
        assert all(
            not set(detail_only_report_keys) & set(report)
            for report in execution['reports']
        )
    assert detail['data']['task']['planned_machine_recordable_now'] is True
    assert detail['data']['task']['planned_operator_recordable_now'] is True
    assert detail['data']['task']['execution']['write_context']['write_token'] is not None
    assert len(detail['data']['task']['execution']['reports'][0]['correction_history']) == 1
    assert detail['data']['task']['execution']['reports'][0]['recorded_plan_relation'] == 'current'
    assert detail['data']['task']['execution']['reports'][0]['actual_machine_business_code'] == 'M1'
    assert detail['data']['task']['execution']['reports'][0]['actual_operator_business_code'] == 'O1'
    assert detail['data']['task']['execution']['reports'][0]['actual_machine_recordable_now'] is True
    assert detail['data']['task']['execution']['reports'][0]['actual_operator_recordable_now'] is True
    assert listed_facts(detail['data']['task']) == listed_facts(row)
    # 现场实际甘特不投影班表：页面不读它，响应里也没有。
    assert 'calendar' not in actual['data']
    assert actual['data']['gantt_graph']['state'] == 'available'
    assert len(actual['data']['gantt_graph']['nodes']) == 3
    assert all_rows(case.conn) == before


def test_scoped_actual_graph_keeps_full_plan_chain_and_hover_skips_report_reads(ledger_case):
    case = ledger_case
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Parallel lathe')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Parallel operator')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2')")
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B_SIDE','P1',10)")
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B_BRIDGE','P1',10)")
    side_op = case.op('OP_SIDE', seq=1, batch='B_SIDE')
    bridge_crit = case.op('OP_BRIDGE_CRIT', seq=1, batch='B_BRIDGE')
    bridge_bystander = case.op('OP_BRIDGE_BYSTANDER', seq=2, batch='B_BRIDGE')
    second, third = case.op('OP2', seq=2), case.op('OP3', seq=3)
    publish_official_plan(
        case.conn,
        2,
        [
            {'op_id': bridge_crit, 'machine_id': 'M1', 'operator_id': 'O1', 'start_time': '2026-09-09T06:00:00', 'end_time': '2026-09-09T08:00:00'},
            {'op_id': case.op_id, 'machine_id': 'M1', 'operator_id': 'O1', 'start_time': '2026-09-09T08:00:00', 'end_time': '2026-09-09T10:00:00'},
            {'op_id': second, 'machine_id': 'M1', 'operator_id': 'O1', 'start_time': '2026-09-09T10:00:00', 'end_time': '2026-09-09T12:00:00'},
            {'op_id': third, 'machine_id': 'M1', 'operator_id': 'O1', 'start_time': '2026-09-09T12:00:00', 'end_time': '2026-09-09T14:00:00'},
            {'op_id': side_op, 'machine_id': 'M2', 'operator_id': 'O2', 'start_time': '2026-09-09T08:00:00', 'end_time': '2026-09-09T09:00:00'},
            {'op_id': bridge_bystander, 'machine_id': 'M2', 'operator_id': 'O2', 'start_time': '2026-09-09T09:00:00', 'end_time': '2026-09-09T10:00:00'},
        ],
    )
    case.conn.commit()
    case.path = case.conn.execute('PRAGMA database_list').fetchone()[2]
    plan_ref = case.plan_ref(2)
    bridge_crit_ref = case.task(2, bridge_crit)
    bridge_bystander_ref = case.task(2, bridge_bystander)
    refs = [bridge_crit_ref] + [case.task(2, op_id) for op_id in (case.op_id, second, third)]
    # 写入 3 条合法可达、时间不重叠的分次报工，并对第一条做一次修正，验证公开契约下的详情切换与悬浮零重查。
    field_api = FieldAPI(case)
    third_task = next(row for row in field_api.read(plan_ref=plan_ref)['data']['tasks'] if row['task_ref'] == refs[-1])
    first_report = field_api.create(
        case.values(
            2,
            actual_start='2026-09-09T12:00:00',
            actual_end='2026-09-09T12:30:00',
            effective_processing_hours=0.5,
        ),
        third_task,
    )['data']['rows'][0]
    third_task = next(row for row in field_api.read(plan_ref=plan_ref)['data']['tasks'] if row['task_ref'] == refs[-1])
    second_report = field_api.create(
        case.values(
            3,
            actual_start='2026-09-09T12:30:00',
            actual_end='2026-09-09T13:00:00',
            effective_processing_hours=0.5,
        ),
        third_task,
    )['data']['rows'][0]
    third_task = next(row for row in field_api.read(plan_ref=plan_ref)['data']['tasks'] if row['task_ref'] == refs[-1])
    field_api.create(
        case.values(
            2,
            actual_start='2026-09-09T13:00:00',
            actual_end='2026-09-09T13:30:00',
            effective_processing_hours=0.5,
        ),
        third_task,
    )
    detail_after = field_api.detail(third_task)['execution']
    first_detail = next(rep for rep in detail_after['reports'] if rep['report_ref'] == first_report['report_ref'])
    success(
        field_api.client.post(
            FIELD + '/reports/' + first_report['report_ref'] + '/correct',
            json=field_api.body(
                first_detail['write_context'],
                {
                    **case.values(
                        2,
                        actual_start='2026-09-09T12:00:00',
                        actual_end='2026-09-09T12:25:00',
                        effective_processing_hours=0.4,
                    ),
                    'original_revision_ref': first_report['revision_ref'],
                    'reason': '核对实际加工时长',
                },
            ),
        )
    )
    assert second_report['report_ref'] != first_report['report_ref']
    client = app_for(case).test_client()
    scope = dict(plan_ref=plan_ref, range_start='2026-09-09T12:00:00', range_end='2026-09-09T14:00:00')
    actual = read_body(client, ACTUAL, **scope)
    batch_query = dict(plan_ref=plan_ref, batch_ids=['B2', 'B1'])
    batched = read_body(client, ACTUAL, plan_ref=plan_ref, batch_ids=batch_query['batch_ids'])
    assert batched['data']['scope']['batch_ids'] == ['B1', 'B2']
    # Filtering by B1/B2 keeps B1 plus critical bridge_crit, while pruning unselected B_SIDE and non-critical B_BRIDGE bystander.
    batched_refs = {node['task_ref'] for node in batched['data']['gantt_graph']['nodes']}
    assert batched_refs == set(refs)
    assert bridge_bystander_ref not in batched_refs
    # Filtering by non-critical B_SIDE keeps B_SIDE plus critical-chain tasks only (non-critical B_BRIDGE bystander pruned).
    side_batched = read_body(client, ACTUAL, plan_ref=plan_ref, batch_ids=['B_SIDE'])
    side_refs = {node['task_ref'] for node in side_batched['data']['gantt_graph']['nodes']}
    assert side_refs == set(refs) | {case.task(2, side_op)}
    assert bridge_bystander_ref not in side_refs
    graph = actual['data']['gantt_graph']
    assert actual['data']['task_count'] == 1 and 'items_complete' not in actual['data'] and 'availability' not in actual['data']
    assert graph['state'] == 'available' and graph['scope'] == 'full_plan'
    assert len(graph['nodes']) == 6 and graph['critical_task_refs'] == refs
    assert 'critical_chain' not in actual['data']
    # The shipped frontend contract accepts the scoped response whose graph keeps the full-plan chain,
    # and mounting the real workspace via HTTP contract performs zero extra requests on hover/detail selection.
    assert run_current_js(r"""
const C = h.module('ActualGanttContract.js'), ActualGanttWorkspace = h.module('ActualGanttWorkspace.jsx').default;
const admitted = C.workspace(sourceData.payload, sourceData.query);
assert.deepStrictEqual(admitted.data.gantt_graph, sourceData.payload.data.gantt_graph);
const admittedBatched = C.workspace(sourceData.batched, C.scope(sourceData.batchQuery));
assert.deepStrictEqual(admittedBatched.data.gantt_graph, sourceData.batched.data.gantt_graph);
const item = admitted.data.items[0], taskRef = item.task.task_ref, reports = item.execution.reports;
assert.strictEqual(reports.length, 3);
let actualGanttRequests = 0;
h.serve({
  'POST /api/workbench/v1/actual-gantt': () => {
    actualGanttRequests++;
    return sourceData.payload;
  },
});
const { plan_ref, ...range } = sourceData.query;
const page = h.mount(ActualGanttWorkspace, { initialContext: { plan_ref, task_ref: taskRef, scope: range }, onNavigate() {} });
const readyTree = await page.settle();
assert.strictEqual(actualGanttRequests, 1, 'Initial mount issues exactly one actual-gantt request');
const reportSelect = tree => h.walk(tree).find(node => node.type === 'select' && node.props['aria-label'] === '选择报工详情');
h.walk(readyTree).find(node => node.type === 'button' && node.props['aria-controls'] === 'actual-gantt-detail').props.onClick({ currentTarget: {}, preventDefault() {}, stopPropagation() {} });
const firstTree = await page.settle();
const selectNode = reportSelect(firstTree);
assert(selectNode && selectNode.children[1].length === 3);
assert.strictEqual(actualGanttRequests, 1, 'Opening details must not trigger extra requests');
// Hover the selected task's first report mark (keyboard focus reports the mark itself).
h.walk(firstTree).find(node => node.props && node.props['data-task-ref'] === taskRef && node.props['data-report-ref'] === reports[0].report_ref && node.props.onFocus)
  .props.onFocus({ type: 'focus', currentTarget: { getBoundingClientRect: () => ({ right: 180, top: 120 }) } });
const hoverTree = await page.settle();
assert(h.walk(hoverTree).some(node => node.props && node.props.role === 'tooltip'), 'The hovered report shows its tooltip');
assert.strictEqual(actualGanttRequests, 1, 'Hovering a report mark must not trigger extra network requests');
const selectAfter = reportSelect(hoverTree);
assert.strictEqual(selectAfter.children[1].length, 3);
selectAfter.props.onChange({ target: { value: reports[0].report_ref } });
const reportTree = await page.settle();
const historyNode = h.walk(reportTree).find(node => node.type === 'p' && Array.isArray(node.children) && node.children.join('').includes('历史版本 2 条'));
assert(historyNode, 'Selected report detail must display revision_count without reading a correction history');
assert.strictEqual(actualGanttRequests, 1, 'Selecting report detail must not trigger extra network requests');
page.unmount();
return true;
""", {'payload': actual, 'query': scope, 'batched': batched, 'batchQuery': batch_query})['result'] is True


def _hours_text(amount):
    return None if amount is None else exact_hours_text(amount)


def _hour_totals(values):
    totals = sum_hours(values)
    return {'known': _hours_text(totals.known), 'unknown': totals.unknown}


def test_actual_group_hours_match_backend_exact_totals(ledger_case):
    """Actual Gantt groups sum the browser's local visible set exactly as the backend's sum_hours does."""
    case = ledger_case
    plan_ref, refs = _three_tasks(case)
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Second lathe')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Second operator')")
    case.conn.executemany("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES (?,?)",
                          [('O1', 'M2'), ('O2', 'M1'), ('O2', 'M2')])
    case.conn.commit()
    api = FieldAPI(case)
    # 0.1 + 0.2, a legal zero, an unknown and ordinary report hours, summed across machines and operators.
    reports = [(refs[0], 0.1, 'M1', 'O1'), (refs[0], 0.2, 'M1', 'O2'), (refs[0], 0, 'M2', 'O1'),
               (refs[0], None, 'M2', 'O2'), (refs[1], 1.25, 'M1', 'O1'),
               (refs[1], 2, 'M1', 'O2'), (refs[2], 0.375, 'M2', 'O1'), (refs[2], 1.75, 'M2', 'O2')]
    # One operation's reports may not overlap, so each task's reports take consecutive two-hour slots.
    slots = {}
    for task_ref, hours, machine, operator in reports:
        task = next(row for row in api.read(plan_ref=plan_ref)['data']['tasks'] if row['task_ref'] == task_ref)
        slot = slots[task_ref] = slots.get(task_ref, -1) + 1
        start = datetime(2026, 9, 9, 8) + timedelta(hours=2 * slot)
        api.create(case.values(1, actual_start=start.isoformat(), actual_end=(start + timedelta(hours=2)).isoformat(),
                               effective_processing_hours=hours, actual_machine_ref=case.ref('machine', machine),
                               actual_operator_ref=case.ref('operator', operator)), task)
    scope = {'plan_ref': plan_ref}
    payload = read_body(app_for(case).test_client(), ACTUAL, **scope)
    items = payload['data']['items']
    # Expected amounts come from the stored exact text, never from the public number.
    stored = {ref: None if text is None else stored_exact_hours(text) for ref, text in case.conn.execute(
        "SELECT report_ref, effective_processing_hours FROM WorkbenchProductionReports WHERE voided = 0")}
    assert len(stored) == len(reports) == sum(len(item['execution']['reports']) for item in items)
    for item in items:
        for report in item['execution']['reports']:
            assert report['effective_processing_hours_exact'] == _hours_text(stored[report['report_ref']])
    expected = {}
    for mode in ('machine', 'operator', 'batch'):
        for view, shown in (('all', items), ('selected', [item for item in items if item['task']['task_ref'] == refs[0]])):
            groups = {}
            for item in shown:
                planned = item['task']['batch_id'] if mode == 'batch' else item['task'][mode + '_ref']
                groups.setdefault(planned, [])
                for report in item['execution']['reports']:
                    key = item['task']['batch_id'] if mode == 'batch' else report['actual_' + mode + '_ref']
                    groups.setdefault(key, []).append(stored[report['report_ref']])
            expected[mode + ':' + view] = {key: _hour_totals(values) for key, values in groups.items()}
    m1, m2 = case.ref('machine', 'M1'), case.ref('machine', 'M2')
    assert expected['machine:selected'][m1]['known'] == '0.3' and expected['machine:selected'][m2]['known'] == '0'
    assert expected['machine:all'][m1] == {'known': '3.55', 'unknown': 0}
    assert expected['machine:all'][m2] == {'known': '2.125', 'unknown': 1}
    primitives = [[], [0], [0, None], [None], [0.1, 0.2], [1.25, 2], [0.375, 1.75, 3]]
    result = run_current_js(r"""
const C = h.module('ActualGanttContract.js'), M = h.module('ActualGanttModel.js'), H = h.module('shared/hours.js');
const text = amount => amount === null ? null : H.exactHoursText(amount);
const totals = hours => ({ known: text(hours.known), unknown: hours.unknown });
const admitted = C.workspace(sourceData.payload, sourceData.query), prepared = M.prepare(admitted.data, admitted.meta.as_of);
const view = { query: '', late: 'all', feedback: 'all', onlySelected: false, selected: null }, groups = {};
for (const mode of ['machine', 'operator', 'batch']) {
  const grouped = M.groupPrepared(prepared, mode);
  for (const [name, value] of [['all', view], ['selected', { ...view, onlySelected: true, selected: sourceData.selected }]])
    groups[mode + ':' + name] = Object.fromEntries(M.selectPrepared(grouped, value).groups.map(group => [group.id, totals(group.hours)]));
}
const primitives = sourceData.primitives.map(texts => totals(H.sumHours(texts.map(value => value === null ? null : H.parseHours(value)))));
return { groups, primitives };
""", {'payload': payload, 'query': scope, 'selected': refs[0],
      'primitives': [[_hours_text(value) for value in values] for values in primitives]})['result']
    assert result['groups'] == expected
    assert result['primitives'] == [_hour_totals(values) for values in primitives]
    assert result['primitives'][:4] == [{'known': None, 'unknown': 0}, {'known': '0', 'unknown': 0},
                                        {'known': '0', 'unknown': 1}, {'known': None, 'unknown': 1}]


def test_field_scoped_page_write_and_files_keep_same_snapshot(ledger_case, monkeypatch, record_property):
    from core.services.workbench.execution import field_workspace
    from core.services.workbench.execution.field_workspace import FieldWorkspaceService
    from core.services.workbench.execution.ledger import ExecutionLedgerService
    from data.repositories.workbench_field_query_repo import WorkbenchFieldQueryRepository

    case = ledger_case
    plan_ref, refs = _three_tasks(case)
    api = FieldAPI(case)
    scope = dict(plan_ref=plan_ref, range_start='2026-09-09T08:00:00', range_end='2026-09-09T14:00:00')
    original, calls = FieldWorkspaceService.page, []

    def page_spy(reader, ws_scope, values, number, size, **kwargs):
        calls.append((values, number, size))
        return original(reader, ws_scope, values, number, size, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(FieldWorkspaceService, 'page', page_spy)
        direct = api.read(**scope, size=1, page=2)
    assert len(calls) == 1 and direct['data']['page']['number'] == 2
    assert direct['data']['tasks'][0]['task_ref'] == refs[1]
    record_property('direct_page', 2)
    record_property('cohort_query_calls', len(calls))
    record_property('data_fields', sorted(direct['data']))
    token = direct['meta']['snapshot_ref']
    second = api.read(**scope, size=1, page=2, snapshot_ref=token)
    assert second['data'] == direct['data'] and second['meta'].keys() == direct['meta'].keys()
    assert second['meta']['request_ref'] != direct['meta']['request_ref']
    assert all(second['meta'][key] == value for key, value in direct['meta'].items() if key != 'request_ref')
    first = api.read(**scope, size=1, snapshot_ref=token)
    assert second['meta']['snapshot_ref'] == token and second['meta']['as_of'] == first['meta']['as_of']
    assert second['data']['tasks'][0]['task_ref'] == refs[1]
    omitted = api.read(range_start=scope['range_start'], range_end=scope['range_end'], size=1, snapshot_ref=token)
    assert omitted['meta']['snapshot_ref'] == token and omitted['data']['scope'] == first['data']['scope']
    located = api.read(**scope, size=1, task_ref=refs[1], operation_ref=second['data']['tasks'][0]['operation_ref'])
    assert located['data']['page']['number'] == 2 and located['data']['tasks'][0]['task_ref'] == refs[1]
    mismatch = api.client.post(FIELD + '/tasks', json=dict(scope, size=1, task_ref=refs[1],
        operation_ref=first['data']['tasks'][0]['operation_ref']))
    assert mismatch.status_code == 409 and mismatch.get_json()['error']['code'] == 'constraint_conflict'
    response = api.client.post(FIELD + '/files/template', json=dict(scope, snapshot_ref=token))
    assert response.status_code == 200
    template_bytes = response.data
    book = load_workbook(BytesIO(template_bytes)); assert book.worksheets[0].max_row == 4; book.close()
    changed = api.client.post(FIELD + '/tasks', json=dict(scope, range_end='2026-09-09T12:00:00', snapshot_ref=token))
    assert changed.status_code == 409 and changed.get_json()['error']['code'] == 'snapshot_stale'
    api.create(case.values(2), first['data']['tasks'][0])
    with monkeypatch.context() as patch:
        patch.setattr(WorkbenchFieldQueryRepository, 'field_task_rows',
                      lambda *a, **kw: pytest.fail('should not query field task rows on stale snapshot'))
        patch.setattr(WorkbenchFieldQueryRepository, 'field_page_matches',
                      lambda *a, **kw: pytest.fail('should not query field matches on stale snapshot'))
        patch.setattr(ExecutionLedgerService, 'load',
                      lambda *a, **kw: pytest.fail('should not load ledger on stale snapshot'))
        patch.setattr(field_workspace, 'project_loaded_operation',
                      lambda *a, **kw: pytest.fail('should not project operation on stale snapshot'))
        for path, extra in ((FIELD + '/tasks', dict(page=2, size=1)),
                            (FIELD + '/tasks/' + refs[0], {}),
                            (FIELD + '/files/template', {}), (FIELD + '/files/export', {})):
            response = api.client.post(path, json=dict(scope, snapshot_ref=token, **extra))
            assert response.status_code == 409 and response.get_json()['error']['code'] == 'snapshot_stale'
    # 导入预检不收页面读票：页面票过期了，同一份模板照常预检（三行都没填，算空白）。
    assert success(api.upload(template_bytes))['data']['summary'] == {
        'total': 3, 'blank': 3, 'rejected': 0, 'changed': 0, 'unchanged': 0}


def test_field_files_reuse_one_ledger_for_cohort_and_import_preparation(ledger_case, monkeypatch):
    from core.services.workbench.execution.ledger import ExecutionLedgerService
    from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository
    from tests.workbench.field_workspace_support import BASE

    case = ledger_case
    plan_ref, _ = _three_tasks(case)
    api = FieldAPI(case)
    api.create(task=api.task(plan_ref=plan_ref))
    reading = api.read()
    calls = {"ledgers": 0, "active_reports": 0, "reports": 0, "current_plans": 0}
    initialize = ExecutionLedgerService.__init__
    active_reports = WorkbenchExecutionRepository.active_reports
    reports = WorkbenchExecutionRepository.reports

    def ledger(loaded, *args, **kwargs):
        calls["ledgers"] += 1
        initialize(loaded, *args, **kwargs)
        provider = loaded.current_plan_provider

        def current(conn):
            calls["current_plans"] += 1
            return provider(conn)

        loaded.current_plan_provider = current

    def active_report_rows(repo, refs, limit):
        calls["active_reports"] += 1
        return active_reports(repo, refs, limit)

    def report_rows(repo, refs, limit):
        calls["reports"] += 1
        return reports(repo, refs, limit)

    monkeypatch.setattr(ExecutionLedgerService, "__init__", ledger)
    monkeypatch.setattr(WorkbenchExecutionRepository, "active_reports", active_report_rows)
    monkeypatch.setattr(WorkbenchExecutionRepository, "reports", report_rows)
    exported = api.client.post(BASE + "/files/export", json={**reading["data"]["scope"],
        "snapshot_ref": reading["meta"]["snapshot_ref"]})
    assert exported.status_code == 200
    assert calls == {"ledgers": 1, "active_reports": 1, "reports": 0, "current_plans": 1}
    calls.update(ledgers=0, active_reports=0, reports=0, current_plans=0)
    preview = success(api.upload(exported.data))
    assert preview["data"]["can_confirm"] and preview["data"]["summary"]["unchanged"] == 1
    # 报工核对在读快照外进行：读快照里一次读齐这批工序的报工，再一次读齐同批路线上其余工序的报工（前后关系核对的依赖）。
    assert calls == {"ledgers": 1, "active_reports": 0, "reports": 2, "current_plans": 1}
    calls.update(ledgers=0, active_reports=0, reports=0, current_plans=0)
    confirmed = success(api.client.post(BASE + "/files/confirm", json=api.confirm_body(preview)))
    assert confirmed["result"] == "unchanged"
    assert calls == {"ledgers": 1, "active_reports": 0, "reports": 2, "current_plans": 1}

    # Choosing an old plan does not make its tasks the current writable tasks.
    case.plan(3, [case.op_id])
    current_task = case.task(3, case.op_id)
    calls.update(ledgers=0, active_reports=0, reports=0, current_plans=0)
    old = api.read(plan_ref=plan_ref)["data"]["tasks"][0]
    assert old["execution"]["comparison_task_ref"] == old["task_ref"]
    assert old["execution"]["current_task_ref"] == current_task != old["task_ref"]
    # The task list projects active reports only; correction history, voids and write contexts stay with the detail.
    assert "write_context" not in old["execution"]
    assert calls == {"ledgers": 1, "active_reports": 1, "reports": 0, "current_plans": 1}
    assert api.detail(old)["execution"]["write_context"]["capabilities"]["create"] is False
    calls.update(ledgers=0, active_reports=0, reports=0, current_plans=0)
    actual = read_body(app_for(case).test_client(), ACTUAL, plan_ref=plan_ref)["data"]["items"][0]
    assert actual["execution"]["comparison_task_ref"] == old["task_ref"]
    assert actual["execution"]["current_task_ref"] == current_task
    assert calls == {"ledgers": 1, "active_reports": 1, "reports": 0, "current_plans": 1}


def test_field_task_pages_bound_only_the_returned_page(ledger_case, monkeypatch):
    from web.routes.workbench import execution as execution_routes

    case = ledger_case
    # One task alone exceeds the field response budget; the other pages stay small.
    # Only the actual HTTP page is bounded, never the whole scoped plan.
    # A name a real route save admits (the route text cap is 256 KiB); the budget shrinks instead.
    name = '工序' * 4096
    admit_route_text(serialize_route_rows([(1, name)]))
    monkeypatch.setattr(execution_routes, 'MAX_WINDOW_RESPONSE_BYTES', 16 * 1024)
    case.conn.execute('UPDATE BatchOperations SET op_type_name=? WHERE id=?', (name, case.op_id))
    plan_ref, _ = _three_tasks(case)
    before = all_rows(case.conn)
    client = app_for(case).test_client()
    field = client.post(FIELD + '/tasks', json=dict(plan_ref=plan_ref, size=1, page=2))
    assert field.status_code == 200 and field.get_json()['data']['page']['total'] == 3
    oversized = client.post(FIELD + '/tasks', json=dict(plan_ref=plan_ref, size=1, page=1))
    assert oversized.status_code == 413 and oversized.get_json()['error']['code'] == 'query_too_large'
    assert all_rows(case.conn) == before


def test_actual_large_plan_applies_finish_batch_and_overlap_before_ledger(ledger_case, monkeypatch):
    from core.services.workbench.execution import actual_gantt
    from web.routes.workbench import actual_gantt as actual_gantt_routes

    case = ledger_case
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Critical lathe')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Critical operator')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2')")
    batches = ['SCALE-' + str(index).zfill(3) for index in range(200)]
    case.conn.executemany("INSERT INTO Batches(batch_id,part_no,quantity) VALUES (?,'P1',10)",
                          [(batch,) for batch in batches])
    # 每道内制工序设合法正定额（10 件 × 6 秒 = 1 分钟；batches[1] 末工序 10 件 × 12 秒 = 2 分钟，与排程时长匹配）。
    case.conn.executemany("INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
                          "VALUES (?,?,?,'T1','Turning','internal',0,?)",
                          [('SCALE-' + str(index), batch, sequence,
                            12_000_000 if batch == batches[1] and sequence == 100 else 6_000_000)
                           for index, (batch, sequence) in enumerate((batch, sequence)
                               for batch in batches for sequence in range(1, 101))])
    rows = list(case.conn.execute("SELECT id,batch_id,seq FROM BatchOperations WHERE batch_id LIKE 'SCALE-%' ORDER BY id"))
    assert len(rows) == 20000
    # batches[1] 独占 M2/O2 且末工序最晚结束（2026-09-09 11:21），令全局关键链严格只含 batches[1]（100 个节点）；
    # batches[0] 排在 2026-09-09 08:00..09:40（M1/O1），其余 198 批排在 2026-09-08 及更早（M1/O1），均为非关键批次。
    start = datetime(2026, 9, 9, 8)
    batch_index = {batch: idx for idx, batch in enumerate(batches)}
    schedule = []
    for row in rows:
        b_idx = batch_index[row['batch_id']]
        seq = int(row['seq'])
        if b_idx == 0:
            low = start + timedelta(minutes=seq - 1)
            high = low + timedelta(minutes=1)
            machine_id, operator_id = "M1", "O1"
        elif b_idx == 1:
            low = start + timedelta(minutes=100 + seq - 1)
            high = low + timedelta(minutes=2 if seq == 100 else 1)
            machine_id, operator_id = "M2", "O2"
        else:
            day_back = (b_idx - 2) // 2 + 1
            minute_offset = ((b_idx - 2) % 2) * 100 + (seq - 1)
            low = start - timedelta(days=day_back) + timedelta(minutes=minute_offset)
            high = low + timedelta(minutes=1)
            machine_id, operator_id = "M1", "O1"
        schedule.append({"op_id": row['id'], "machine_id": machine_id, "operator_id": operator_id,
                         "start_time": low.isoformat(), "end_time": high.isoformat()})
    publish_official_plan(case.conn, 2, schedule)
    case.conn.commit()
    case.path = case.conn.execute('PRAGMA database_list').fetchone()[2]
    plan_ref, projected = case.plan_ref(2), []
    prepared_counts, project_tasks = [], actual_gantt.project_tasks
    graph_row_calls = []
    orig_list_gantt_graph_rows = SchedulePlanQueryRepository.list_gantt_graph_rows

    def tracked_list_gantt_graph_rows(
        self,
        version,
        *,
        scoped_batch_ids=None,
        critical_task_refs,
        include_reservations=False,
    ):
        graph_row_calls.append((
            None if scoped_batch_ids is None else set(scoped_batch_ids),
            bool(include_reservations),
        ))
        return orig_list_gantt_graph_rows(
            self,
            version,
            scoped_batch_ids=scoped_batch_ids,
            critical_task_refs=critical_task_refs,
            include_reservations=include_reservations,
        )

    monkeypatch.setattr(SchedulePlanQueryRepository, "list_gantt_graph_rows", tracked_list_gantt_graph_rows)

    def track_project_tasks(ref, rows, seed_segments):
        prepared_counts.append(len(rows))
        return project_tasks(ref, rows, seed_segments)

    monkeypatch.setattr(actual_gantt, "project_tasks", track_project_tasks)
    original = actual_gantt.ExecutionLedgerService.workspace_window

    def project(ledger, ledger_scope, operation_refs, *, comparison_task_refs, include_history, event_limit):
        # 实际甘特按有效报工条数把上限交给台账装载阶段。
        assert (event_limit.limit, event_limit.effective_reports) == (MAX_WINDOW_REPORTS, True)
        projected.append(len(operation_refs))
        return original(ledger, ledger_scope, operation_refs, comparison_task_refs=comparison_task_refs,
                        include_history=include_history, event_limit=event_limit)

    monkeypatch.setattr(actual_gantt.ExecutionLedgerService, 'workspace_window', project)
    app = app_for(case)
    client = app.test_client()
    scopes = [
        ({'plan_finish_date_from': '2026-09-09', 'plan_finish_date_to': '2026-09-09'}, 200, [(None, True)], 20000),
        ({'batch_ids': [batches[0]]}, 100, [({batches[0]}, True)], 200),
        ({'range_start': '2026-09-09T08:00:00', 'range_end': '2026-09-09T08:10:00'}, 10, [], 20000),
    ]
    for scope, expected, expected_graph_calls, expected_graph_nodes in scopes:
        graph_row_calls.clear()
        response = client.post(ACTUAL, json=dict(plan_ref=plan_ref, **scope))
        assert response.status_code == 200, response.get_json()
        data = response.get_json()['data']
        assert data['task_count'] == len(data['items']) == projected[-1] == expected
        assert 'availability' not in data and 'items_complete' not in data
        assert data['gantt_graph']['state'] == 'available'
        assert len(data['gantt_graph']['nodes']) == expected_graph_nodes
        assert len(data['gantt_graph']['critical_task_refs']) == 100
        if 'batch_ids' in scope:
            assert {node['batch_id'] for node in data['gantt_graph']['nodes']} == {batches[0], batches[1]}
        assert 'critical_chain' not in data
        assert graph_row_calls == expected_graph_calls
        if scope.get("plan_finish_date_from"):
            prepared_counts.clear()
            graph_row_calls.clear()
            exported = client.post(ACTUAL + "/export", json=dict(plan_ref=plan_ref, format="csv",
                snapshot_ref=response.get_json()["meta"]["snapshot_ref"], **scope))
            assert exported.status_code == 200, exported.get_json()
            assert graph_row_calls == []
            assert exported.headers["X-Workbench-Operation-Count"] == str(expected)
            assert prepared_counts and max(prepared_counts) == expected and sum(prepared_counts) == expected
    # 全版静态图字节缓存已预热：整版 POST 同样 0 次调用 list_gantt_graph_rows。
    graph_row_calls.clear()
    whole = client.post(ACTUAL, json={'plan_ref': plan_ref})
    assert whole.status_code == 200 and projected[-1] == 20000
    assert graph_row_calls == []
    data = whole.get_json()['data']
    assert data['task_count'] == len(data['items']) == 20000 and 'items_complete' not in data
    with monkeypatch.context() as patch:
        patch.setattr(actual_gantt_routes, 'MAX_ACTUAL_RESPONSE_BYTES', 1024 * 1024)
        response = client.post(ACTUAL, json=dict(plan_ref=plan_ref, **scopes[-1][0]))
    assert response.status_code == 413
    error = response.get_json()['error']
    assert error['code'] == 'query_too_large' and '现场甘特数据太多' in error['message']
    assert '日期范围' in error['message'] and '批次' in error['message']


def test_actual_resource_filter_keeps_planned_and_reported_owners(ledger_case):
    case = ledger_case
    plan_ref, refs = _three_tasks(case)
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Reported machine')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2')")
    case.conn.commit()
    api = FieldAPI(case)
    task = next(row for row in api.read(plan_ref=plan_ref)['data']['tasks'] if row['task_ref'] == refs[0])
    api.create(case.values(2, actual_machine_ref=case.ref('machine', 'M2')), task)
    client = app_for(case).test_client()
    scope = dict(plan_ref=plan_ref, plan_finish_date_from='2026-09-09',
                 plan_finish_date_to='2026-09-09', batch_ids=['B1'], resource_type='machine')
    for key, expected in (('M1', refs), ('M2', refs[:1])):
        data = read_body(client, ACTUAL, resource_ref=case.ref('machine', key), **scope)['data']
        assert {item['task']['task_ref'] for item in data['items']} == set(expected)


def test_actual_export_skips_graph_and_keeps_workspace_snapshot_and_deviations(ledger_case, monkeypatch):
    from core.services.workbench.execution import actual_gantt
    from core.services.workbench.execution.actual_gantt_scope import ActualGanttScope

    case = ledger_case
    plan_ref, _ = _three_tasks(case)
    service = actual_gantt.ActualGanttService(case.conn)
    scope = ActualGanttScope.parse({"plan_ref": plan_ref})
    with service.read_snapshot() as gantt_scope:
        full, full_state = service.workspace(gantt_scope, scope)
    with service.read_snapshot() as gantt_scope:
        exported, export_state = service.export_workspace(gantt_scope, scope)
    assert full["gantt_graph"] is not None
    assert "gantt_graph" not in exported and "calendar" not in exported
    assert full_state == export_state
    actual_gantt.bind_item_deviations(exported, "2026-09-10T12:00:00")
    assert all("deviation" in item for item in exported["items"])
    client = app_for(case).test_client()
    listed = read_body(client, ACTUAL, plan_ref=plan_ref)

    monkeypatch.setattr(SchedulePlanQueryRepository, "list_gantt_graph_rows",
                        _no_gantt_graph_read("CSV export rebuilt the full process graph"))
    response = client.post(ACTUAL + "/export", json={"plan_ref": plan_ref, "format": "csv",
        "snapshot_ref": listed["meta"]["snapshot_ref"]})
    assert response.status_code == 200, response.get_json()
    assert response.headers["X-Workbench-Snapshot-Ref"] == listed["meta"]["snapshot_ref"]
    assert response.headers["X-Workbench-Operation-Count"] == "3"
    # 没有剩余安排这一事实：导出不带剩余计划四列，偏差不带预计晚完成，本地筛选也不再接受它。
    header = next(csv.reader(StringIO(response.data.decode("utf-8-sig"))))
    assert "剩余数量" in header and not {"剩余计划开工", "剩余计划完工", "剩余设备", "剩余人员"} & set(header)
    assert all(not {"forecast_late", "forecast_deviation_minutes"} & set(item["deviation"]) for item in listed["data"]["items"])
    rejected = client.post(ACTUAL + "/export", json={"plan_ref": plan_ref, "format": "csv",
        "snapshot_ref": listed["meta"]["snapshot_ref"], "late_filter": "forecastLate"})
    assert rejected.status_code == 400 and rejected.get_json()["error"]["code"] == "invalid_input"


_ACTUAL_REJECTED = '现场甘特的筛选条件有重复或不支持的项，当前筛选没有变化。请刷新页面后重新选择。'
_FIELD_REJECTED = '现场记录的筛选条件有重复或不支持的项，当前筛选没有变化。请刷新页面后重新选择。'


@pytest.mark.parametrize("raw", ('[{"id":"B1","id":"B2"}]', '[NaN]', '[1e999]', '["B1"'))
def test_execution_read_bodies_reject_duplicate_keys_and_nonfinite_numbers_as_unreadable_json(ledger_case, raw):
    from core.services.workbench.execution.field_workspace_scope import normalize_scope

    plan_ref, _ = _three_tasks(ledger_case)
    client = app_for(ledger_case).test_client()
    body = '{"plan_ref": "' + plan_ref + '", "batch_ids": ' + raw + '}'
    for path, message in ((ACTUAL, _ACTUAL_REJECTED), (FIELD + '/tasks', _FIELD_REJECTED)):
        response = client.post(path, data=body, content_type='application/json')
        assert response.status_code == 400 and response.get_json()['error']['message'] == message
    # The file-preview form scope is decoded by the same strict JSON reader, and its list is checked as is.
    assert normalize_scope({'batch_ids': ['B2', 'B1', 'B2']}).filters == {'batch_ids': ['B1', 'B2']}


def test_execution_reads_take_the_scope_only_from_a_post_body(ledger_case):
    plan_ref, refs = _three_tasks(ledger_case)
    client = app_for(ledger_case).test_client()
    for path in (ACTUAL, ACTUAL + '/export', FIELD + '/tasks', FIELD + '/tasks/' + refs[0],
                 FIELD + '/files/template', FIELD + '/files/export'):
        assert client.get(path, query_string={'plan_ref': plan_ref}).status_code == 405
    for path, message in ((ACTUAL, _ACTUAL_REJECTED), (FIELD + '/tasks', _FIELD_REJECTED)):
        response = client.post(path + '?plan_ref=' + plan_ref, json={})
        assert response.status_code == 400 and response.get_json()['error']['message'] == message


def test_execution_reads_carry_batch_lists_longer_than_a_request_line(ledger_case, monkeypatch):
    import json
    from urllib.parse import urlencode

    from core.services.workbench.execution import actual_gantt_scope, field_workspace_scope

    case = ledger_case
    plan_ref, refs = _three_tasks(case)
    before = all_rows(case.conn)
    client = app_for(case).test_client()
    batches = ['B1'] + ['NO-SUCH-BATCH-' + str(index).zfill(6) for index in range(4999)]
    # As a GET argument this list would not fit the 65536-byte request line (the server answers 414).
    assert len(urlencode({'batch_ids': json.dumps(batches)})) > 65536
    cohort = dict(plan_ref=plan_ref, batch_ids=batches)
    actual = read_body(client, ACTUAL, **cohort)
    assert actual['data']['scope']['batch_ids'] == sorted(batches)
    assert {item['task']['task_ref'] for item in actual['data']['items']} == set(refs)
    token = actual['meta']['snapshot_ref']
    assert read_body(client, ACTUAL, snapshot_ref=token, **cohort)['meta']['snapshot_ref'] == token
    exported = client.post(ACTUAL + '/export', json=dict(cohort, format='csv', snapshot_ref=token))
    assert exported.status_code == 200 and exported.headers['X-Workbench-Operation-Count'] == '3'
    field = read_body(client, FIELD + '/tasks', **cohort)
    assert field['data']['scope']['batch_ids'] == sorted(batches)
    assert [row['task_ref'] for row in field['data']['tasks']] == refs
    pinned = dict(field['data']['scope'], snapshot_ref=field['meta']['snapshot_ref'])
    assert read_body(client, FIELD + '/tasks/' + refs[0], **pinned)['data']['task']['task_ref'] == refs[0]
    for mode in ('template', 'export'):
        assert client.post(FIELD + '/files/' + mode, json=pinned).status_code == 200
    # The whole list is admitted against the one backend bound: one batch past it is refused, not truncated,
    # and the refusal names the bound so the user knows how far to narrow the range.
    monkeypatch.setattr(actual_gantt_scope, 'MAX_WINDOW_BATCHES', len(batches) - 1)
    monkeypatch.setattr(field_workspace_scope, 'MAX_WINDOW_BATCHES', len(batches) - 1)
    for path in (ACTUAL, FIELD + '/tasks'):
        error = client.post(path, json=cohort)
        assert error.status_code == 400
        assert error.get_json()['error']['code'] == 'invalid_input'
        assert error.get_json()['error']['message'] == '一次最多选 4999 个批次，请缩小范围后重试。'
    assert all_rows(case.conn) == before


def test_actual_gantt_rejects_stale_snapshot_before_projection(ledger_case, monkeypatch):
    from core.services.workbench.execution import actual_gantt
    from core.services.workbench.execution.ledger import ExecutionLedgerService

    case = ledger_case
    plan_ref, _ = _three_tasks(case)
    client = app_for(case).test_client()
    token = read_body(client, ACTUAL, plan_ref=plan_ref)["meta"]["snapshot_ref"]
    case.conn.execute("UPDATE Machines SET name = 'Renamed Machine M1' WHERE machine_id = 'M1'")
    case.conn.commit()
    monkeypatch.setattr(actual_gantt, "project_tasks",
                        lambda *a, **kw: pytest.fail("should not project planned tasks on stale snapshot"))
    monkeypatch.setattr(ExecutionLedgerService, "workspace_window",
                        lambda *a, **kw: pytest.fail("should not load the ledger on stale snapshot"))
    for path, extra in ((ACTUAL, {}), (ACTUAL + "/export", {"format": "csv"})):
        response = client.post(path, json={"plan_ref": plan_ref, "snapshot_ref": token, **extra})
        assert response.status_code == 409 and response.get_json()["error"]["code"] == "snapshot_stale"


def test_actual_gantt_report_limit_rejects_while_the_ledger_loads(ledger_case, monkeypatch):
    from core.services.workbench.execution import actual_gantt
    from core.services.workbench.execution.ledger import ExecutionLedgerService

    case = ledger_case
    plan_ref, tasks = _three_tasks(case)
    for task in tasks[:2]:
        case.command('create', task, case.values(1))
    client = app_for(case).test_client()
    assert read_body(client, ACTUAL, plan_ref=plan_ref)['data']['report_count'] == 2
    monkeypatch.setattr(actual_gantt, 'MAX_WINDOW_REPORTS', 1)
    monkeypatch.setattr(actual_gantt, 'project_archived_operation',
                        lambda *a, **kw: pytest.fail('over the report limit must be refused before projecting'))
    monkeypatch.setattr(ExecutionLedgerService, 'resources',
                        lambda *a, **kw: pytest.fail('over the report limit must be refused before reading resources'))
    # 计划任务投影排在报工上限之后：超限拒绝时一样不算。
    monkeypatch.setattr(actual_gantt, 'project_tasks',
                        lambda *a, **kw: pytest.fail('over the report limit must be refused before projecting tasks'))
    response = client.post(ACTUAL, json={'plan_ref': plan_ref})
    assert response.status_code == 413, response.get_json()
    error = response.get_json()['error']
    assert error['code'] == 'query_too_large'
    assert error['message'] == ('所选范围超过一次能读的 1 条报工上限，系统没有返回截断后的记录。'
                                ' 请缩小计划完工日期范围或减少所选批次后重试。')


def test_b5r3_actual_gantt_frozen_version_resource_labels_consistent_across_filters_without_graph_decode(
    ledger_case, monkeypatch
):
    """Batch 5 R3 #7 回归：V2 中 B2 排了 M2(Lathe 2)/O2(Worker 2)，发布后活表改名 Updated M2/Updated O2，
    B1 实际在 M2/O2 报工：全版、筛 B1、筛 O1、筛 O2 与窄日期窗下页面与 CSV 一致取冻结旧名，
    窄 CSV 导出因 Schedule 行命中零次读取冻结分段表，且补名不扩大成员、行数或窗口。"""
    case = ledger_case
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Lathe 2')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Worker 2')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2')")
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',10)")
    b2_op = case.op("OP-B2", seq=1, batch="B2")
    publish_official_plan(
        case.conn,
        2,
        [
            {
                "op_id": case.op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T10:00:00",
            },
            {
                "op_id": b2_op,
                "machine_id": "M2",
                "operator_id": "O2",
                "start_time": "2026-09-11T08:00:00",
                "end_time": "2026-09-11T10:00:00",
            },
        ],
    )
    case.conn.commit()
    # 发布 V2 后改活表名称，再由 B1 在 M2/O2 报工。
    case.conn.execute("UPDATE Machines SET name='Updated M2' WHERE machine_id='M2'")
    case.conn.execute("UPDATE Operators SET name='Updated O2' WHERE operator_id='O2'")
    case.conn.commit()
    case.path = case.conn.execute("PRAGMA database_list").fetchone()[2]

    plan_ref = case.plan_ref(2)
    b1_task = case.task(2, case.op_id)
    m2_ref, o1_ref, o2_ref = case.ref("machine", "M2"), case.ref("operator", "O1"), case.ref("operator", "O2")
    assert (
        case.command(
            "create",
            b1_task,
            case.values(1, actual_machine_ref=m2_ref, actual_operator_ref=o2_ref),
        )["result"]
        == "committed"
    )
    client = app_for(case).test_client()

    cases = [
        ("full", {}, 2),
        ("batch_b1", {"batch_ids": ["B1"]}, 1),
        ("operator_o1", {"resource_type": "operator", "resource_ref": o1_ref}, 1),
        ("operator_o2", {"resource_type": "operator", "resource_ref": o2_ref}, 2),
        ("narrow_day", {"plan_finish_date_from": "2026-09-09", "plan_finish_date_to": "2026-09-09"}, 1),
    ]
    for label, filters, expected_ops in cases:
        ws = read_body(client, ACTUAL, plan_ref=plan_ref, **filters)
        assert ws["data"]["task_count"] == expected_ops, label
        res_labels = {row["ref"]: row["label"] for row in ws["data"]["resources"]}
        assert res_labels[m2_ref] == "Lathe 2", (label, res_labels)
        assert res_labels[o2_ref] == "Worker 2", (label, res_labels)
        if expected_ops == 1:
            assert [item["task"]["batch_id"] for item in ws["data"]["items"]] == ["B1"], label

        with monkeypatch.context() as patch:
            from data.repositories.schedule_version_archive_repo import ScheduleVersionArchiveRepository

            patch.setattr(
                SchedulePlanQueryRepository,
                "list_gantt_graph_rows",
                _no_gantt_graph_read(f"{label}: narrow CSV export must not read gantt graph rows"),
            )
            patch.setattr(
                ScheduleVersionArchiveRepository,
                "frozen_segment_resource_labels",
                _no_gantt_graph_read(f"{label}: narrow CSV export must not fallback to frozen segment labels"),
            )
            exported = client.post(
                ACTUAL + "/export",
                json={"plan_ref": plan_ref, "format": "csv", "snapshot_ref": ws["meta"]["snapshot_ref"], **filters},
            )
        assert exported.status_code == 200, (label, exported.get_data(as_text=True))
        assert int(exported.headers["X-Workbench-Operation-Count"]) == expected_ops, label
        csv_rows = list(csv.DictReader(StringIO(exported.data.decode("utf-8-sig"))))
        b1_csv = next(r for r in csv_rows if r["批次"] == "B1")
        assert b1_csv["实际设备"] == "Lathe 2", (label, b1_csv)
        assert b1_csv["实际人员"] == "Worker 2", (label, b1_csv)
        if expected_ops == 1:
            assert {r["批次"] for r in csv_rows} == {"B1"}, label
