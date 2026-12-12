"""Actual and field consume only persisted, adopted point witnesses."""

import csv
from contextlib import nullcontext
from datetime import datetime, timedelta
from io import StringIO
from typing import Any

import pytest

from core.models.workbench_run_baseline import RunCandidateBaselineScope
from core.services.workbench.run.candidate_analysis import read_candidate_analysis
from core.services.workbench.run.candidate_baseline import WorkbenchRunCandidateBaselineQueryService
from core.services.workbench.run.decision_queries import normalize_filters, read_decision_details
from core.services.workbench.run.decision_source import admit_decision_query
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests.workbench.plan_transport_support import run_probe
from tests.workbench.point_downstream_support import ACTUAL, FIELD, adopted, app_for, read, read_body, report
from tests.workbench.run_decision_support import FIRST_READ
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401


def test_real_point_report_http_retains_intervals_unknowns_and_readback(trial_case, monkeypatch):
    from core.services.workbench.facts import candidate_archive

    identity = adopted(trial_case)
    client = app_for(trial_case).test_client()
    catalog = read(client, '/api/workbench/v1/plans', collection='history')['data']['plans']
    assert identity['plan']['plan_ref'] in {row['plan_ref'] for row in catalog}
    scope_reads, require_scope = [], candidate_archive.require_candidate_scope

    def scope_once(candidate, *args, **kwargs):
        scope_reads.append(candidate['candidate_ref'])
        return require_scope(candidate, *args, **kwargs)

    with monkeypatch.context() as point_read:
        point_read.setattr(candidate_archive, 'require_candidate_scope', scope_once)
        plan = read(client, '/api/workbench/v1/plans/' + identity['plan']['plan_ref'] + '/workspace')
    assert scope_reads == []
    task, = plan['data']['tasks']
    assert task['event_kind'] == 'point' and task['start'] == task['end']
    assert task['task_ref'] == identity['task']['task_ref']
    report_fn: Any = report
    known = report_fn(client, identity)
    instant = report_fn(client, identity, quantity=0, start='2026-09-09T09:10:00', end='2026-09-09T09:10:00', hours=None)
    unknown = report_fn(client, identity, quantity=None, start='2026-09-09T09:20:00', end=None, hours=None)
    actual = read_body(client, ACTUAL, plan_ref=identity['plan']['plan_ref'])
    row, = actual['data']['items']
    assert row['task'] == identity['task']
    assert row['execution']['execution_state'] == 'partial'
    assert row['execution']['remaining_quantity'] is None
    assert row['execution']['unknown_record_count'] == 1
    assert row['deviation']['finish_deviation_minutes'] is None and row['deviation']['finish_late'] is False
    assert row['deviation']['unclosed'] is True
    by_ref = {r['report_ref']: r for r in row['execution']['reports']}
    assert by_ref[known['report_ref']]['effective_processing_hours'] == 1.25
    assert by_ref[known['report_ref']]['actual_start'] < by_ref[known['report_ref']]['actual_end']
    assert by_ref[instant['report_ref']]['completed_quantity'] == 0
    assert by_ref[instant['report_ref']]['effective_processing_hours'] is None
    assert by_ref[unknown['report_ref']]['completed_quantity'] is None
    assert by_ref[unknown['report_ref']]['actual_end'] is None
    field = read_body(client, FIELD + '/tasks', plan_ref=identity['plan']['plan_ref'])
    assert field['data']['tasks'][0]['event_kind'] == 'point'
    response = client.post(ACTUAL + '/export', json={'plan_ref': identity['plan']['plan_ref'], 'format': 'csv', 'snapshot_ref': actual['meta']['snapshot_ref']})
    assert response.status_code == 200
    rows = list(csv.DictReader(StringIO(response.data.decode('utf-8-sig'))))
    # 零工时工序的计划列写页面叫法：安排类型“零工时工序”、不占资源写“否”、数量依据写详情页那句话。
    assert len(rows) == 3 and all((row['计划事件类型'], row['计划占用资源'], row['计划数量依据'])
                                  == ('零工时工序', '否', '来自上次排产候选方案的数据，已核对采用记录') for row in rows)
    # 两条未补齐的报工让这道工序带两条缺项：每条先写它指向的报工单号，再写页面上那句「记录问题」，不写 JSON；时刻写空格。
    missing = '记录问题：这条逐次报工还有必填项没填，系统按记录不完整处理，请补齐。'
    assert {row['数据缺项'] for row in rows} == {'报工单号：' + by_ref[instant['report_ref']]['report_no'] + ' · ' + missing + '；'
                                             + '报工单号：' + by_ref[unknown['report_ref']]['report_no'] + ' · ' + missing}
    assert next(row for row in rows if row['报工编号'] == instant['report_ref'])['本次开工'] == '2026-09-09 09:10:00'
    assert next(row for row in rows if row['报工编号'] == unknown['report_ref'])['本次数量'] == ''
    assert next(row for row in rows if row['报工编号'] == known['report_ref'])['有效加工工时（小时）'] == '1.25'


def test_real_point_one_microsecond_http_preserves_capacity_and_full_dto(trial_case, tmp_path):
    identity = adopted(trial_case)
    task = identity['task']
    scope = {'range_start': task['start'],
             'range_end': (datetime.fromisoformat(task['start']) + timedelta(microseconds=1)).isoformat()}
    plan_ref = identity['plan']['plan_ref']
    client = app_for(trial_case).test_client()
    response = read(client, '/api/workbench/v1/plans/' + plan_ref + '/workspace', **scope)
    data = response['data']
    point, = data['tasks']
    assert point['task_ref'] == task['task_ref'] and point['event_kind'] == 'point'
    assert point['start'] == point['end'] == scope['range_start']
    assert {key: data['time_scope'][key] for key in scope} == scope
    baseline = read(client, '/api/workbench/v1/plans/' + plan_ref + '/baseline',
                    snapshot_ref=response['meta']['snapshot_ref'], **scope)['data']
    assert baseline['items_complete'] is (baseline['state'] == 'available')
    assert baseline['page']['total'] == baseline['item_count']
    calendar = data['projections']['calendar']
    capacity = 1e-6 / 3600.0
    hours_fields = ('available_hours', 'effective_hours', 'normal_available_hours', 'normal_effective_hours',
                    'urgent_available_hours', 'urgent_effective_hours')
    assert {row['kind'] for row in calendar['resources']} == {'machine', 'operator'}
    for row in [calendar['global']] + calendar['resources']:
        assert all(row[field] == capacity for field in hours_fields)
    capacities = {row['resource_ref']: row['available_hours'] for row in calendar['resources']}
    occupancy = data['projections']['occupancy']['resources']
    assert {row['kind'] for row in occupancy} == {'machine', 'operator'}
    for row in occupancy:
        assert row['available_hours'] == capacities[row['resource_ref']] == capacity
        assert row['utilization'] == 0
        assert all(row[field] == 0 for field in ('arranged_hours', 'occupied_hours', 'overlap_hours',
                   'excess_arranged_hours', 'available_occupied_hours', 'outside_available_hours',
                   'capacity_shortfall_hours', 'available_overlap_hours'))
    fixture = {'name': 'real adopted point one-microsecond scope', 'kind': 'workspace',
               'plan_ref': plan_ref, 'scope': scope, 'payload': response}
    run_probe(tmp_path, [fixture])


@pytest.mark.parametrize('current_unit_hours', [0, 0.5])
def test_candidate_comparison_keeps_original_adopted_point_after_hours_change(trial_case, current_unit_hours):
    case = trial_case
    adopted(case)
    case.conn.execute('UPDATE BatchOperations SET unit_hours=? WHERE id=?', (current_unit_hours, case.op_id))
    case.conn.commit()
    accepted = case.accept(key='point-baseline-rerun-0001', settings=case.settings(start_date='2026-09-10'))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted['run_ref'], admit_claim=nullcontext(True))
    assert result['state'] == 'complete', result
    ref = result['candidates'][0]['candidate_ref']
    data, _ = WorkbenchRunCandidateBaselineQueryService(case.conn).baseline(
        RunCandidateBaselineScope(ref), bind_snapshot=lambda scope, state: state, continuation=False
    )
    row, = data['comparisons']
    previous = row['baseline_segment']
    assert previous['event_kind'] == 'point'
    assert previous['elapsed_hours'] == 0 and previous['occupies_resources'] is False
    assert row['status'] == 'matched' and row['comparison_available']
    assert row['delta']['start_hours'] == 24 and row['delta']['elapsed_hours'] == current_unit_hours * 3
    # 零工时工序也选好了设备和人员（只是不占时间），没有供应商：两侧比较都是已知的“没变”。
    assert previous['machine'] == row['candidate']['machine'] == {'ref': case.ref('machine', 'M1'), 'label': 'Lathe 1'}
    assert previous['operator'] == row['candidate']['operator'] == {'ref': case.ref('operator', 'O1'), 'label': 'Operator 1'}
    assert previous['supplier'] is row['candidate']['supplier'] is None
    assert row['delta']['machine_changed'] is row['delta']['operator_changed'] is row['delta']['supplier_changed'] is False
    assert row['reasons'] == []
    details, _ = read_decision_details(
        case.conn,
        accepted['run_ref'],
        'operations',
        bind_snapshot=lambda scope, state: state,
        filters=normalize_filters('operations'),
        admitted_query=admit_decision_query(selected_candidate_ref=ref, comparison_mode='admission_official'),
    )
    item, = details['items']
    assert item['change_kinds'] == ['moved']
    assert item['machine_changed'] is item['operator_changed'] is item['supplier_changed'] is False
    assert details['summary']['operation_changes']['machine_change_count']['value'] == 0
    analysis, _ = read_candidate_analysis(case.conn, ref, **FIRST_READ)
    assert analysis['operations']['changed_operation_refs'] == [row['operation_ref']]
    assert analysis['metrics']['changed_operation_count']['value'] == 1
    assert analysis['before_metrics']['overdue_count']['unknown_count'] == 0
    assert analysis['before_metrics']['total_tardiness_hours']['value'] == 0
    assert analysis['batches'][0]['before']['risk'] == 'on_time'


def test_held_adopted_point_carries_its_witness_into_runtime_seeds(trial_case):
    """不重排时段保留已采用的零工时安排：见证在冻结前缀校验时取得并随 seed 带出，不再事后补挂。"""
    from core.algorithm_contracts.schedule_point_evidence import PointSeedResult, SchedulePointEvidence
    from core.services.scheduler.run.schedule_seed_contracts import coerce_seed_result_item
    from tests.workbench.run_compute_support import compute_run

    case = trial_case
    point = datetime.fromisoformat(adopted(case)['task']['start'])
    successor = case.operation(seq=2)
    window = {'start': point.isoformat(),
              'end': (point + timedelta(hours=1)).isoformat()}
    result = compute_run(case.conn, case.settings(hold_window=window), case.projections())
    schedule_input: Any = result.candidate_inputs[result.candidate_comparison.selection.selected_candidate_key]
    assert schedule_input.seeds.frozen_op_ids == {case.op_id}
    seed, = [row for row in schedule_input.seeds.seed_results if row['op_id'] == case.op_id]
    assert seed['seed_source'] == 'freeze_window' and seed['start_time'] == seed['end_time'] == point
    assert type(seed['_point_evidence']) is SchedulePointEvidence
    assert type(coerce_seed_result_item(seed)) is PointSeedResult
    for outcome in result.candidate_outcomes.values():
        rows = {row.op_id: row for row in outcome.validated_payload.schedule_rows}
        assert rows[case.op_id].start_time == rows[case.op_id].end_time == point
        assert rows[successor].start_time >= point
