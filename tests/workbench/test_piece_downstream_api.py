"""FB: real admission/adoption -> Field -> actual Gantt, with read-only proofs."""

import csv
import io

from core.models.duration import HOUR_US
from core.models.workbench_plan_scope import PlanReadScope
from core.services.workbench.plan.queries import WorkbenchPlanQueryService
from tests.workbench.piece_chain_support import adopt_candidate, piece_layout
from tests.workbench.point_downstream_support import ACTUAL, FIELD, app_for, read_body
from tests.workbench.run_candidate_support import compute
from tests.workbench.test_piece_chain_end_to_end import workspace
from tests.workbench.trial_support import snapshot
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401

FIELDS = ('piece_id', 'quantity', 'batch_quantity', 'quantity_basis', 'quantity_reason')


def _listed(task):
    """The part of a task its list row carries: no write contexts, correction history, voided reports or detail-only plan relation / resource business codes."""
    execution = {key: value for key, value in task['execution'].items() if key not in ('write_context', 'voided_reports')}
    execution['reports'] = [
        {key: value for key, value in report.items()
         if key not in ('write_context', 'correction_history', 'recorded_plan_relation',
                        'actual_machine_business_code', 'actual_operator_business_code',
                        'actual_machine_recordable_now', 'actual_operator_recordable_now')}
        for report in execution['reports']
    ]
    return dict(task, execution=execution)
PIECES = ("第一件主体多字中文业务编号甲", "第二件主体多字中文业务编号乙", "第三件主体多字中文业务编号丙")


def setup(case):
    """Build real piece candidates, then adopt the first one."""
    ids = piece_layout(case)
    for old, new in zip(("item-A", "item-B", "item-C"), PIECES):
        case.conn.execute("UPDATE BatchOperations SET piece_id=? WHERE piece_id=?", (new, old))
    case.batch("B2", quantity=1)
    case.operation(batch="B2", seq=10, unit_us=HOUR_US // 2)
    case.conn.commit()
    for version in (1, 2, 3, 4):
        case.plan(version, [ids[None, 10]], end="2026-09-09T08:45:00")
    case.conn.commit()
    receipt = case.command("create", case.task(4, ids[None, 10]), case.values(
        3, actual_end="2026-09-09T08:45:00", effective_processing_hours=.75))
    assert receipt["ok"], receipt
    _, refs = compute(case, case.settings("B1", "B2"))
    adopted = adopt_candidate(case, refs[0])
    plan = adopted['data']['official_plan']
    return app_for(case).test_client(), plan, adopted


def verify_chain(client, case, plan):
    before = snapshot(case.conn)
    formal = workspace(case.conn, plan['plan_ref'])
    svc = WorkbenchPlanQueryService(case.conn)
    with svc.read_snapshot() as context:
        loaded = svc.gantt_graph(context, PlanReadScope(plan['plan_ref']))
    formal_graph = loaded.project()['gantt_graph']
    field = read_body(client, FIELD + '/tasks', plan_ref=plan['plan_ref'])
    actual = read_body(client, ACTUAL, plan_ref=plan['plan_ref'])
    assert formal['gantt_graph']['nodes_complete'] is False
    assert formal['gantt_graph']['node_count'] == len(formal_graph['nodes'])
    actual_graph = actual['data']['gantt_graph']
    actual_items = {i['task']['task_ref']: i for i in actual['data']['items']}
    expected_nodes = {n['task_ref']: n for n in formal_graph['nodes']}
    assert len(actual_graph['nodes']) == len(formal_graph['nodes'])
    stripped_nodes = []
    for node in actual_graph['nodes']:
        task_ref = node['task_ref']
        item_task = actual_items[task_ref]['task']
        if node['basis_kind'] == 'planned' and node['start'] != node['end']:
            assert node['reservation'] == {
                'start': item_task['start'],
                'end': item_task['end'],
                'machine_ref': item_task['machine_ref'],
                'operator_ref': item_task['operator_ref'],
                'retention_reason': item_task['retention_reason'],
            }, task_ref
        else:
            assert 'reservation' not in node, task_ref
        stripped = {k: v for k, v in node.items() if k != 'reservation'}
        assert stripped == expected_nodes[task_ref], task_ref
        stripped_nodes.append(stripped)
    assert {**actual_graph, 'nodes': stripped_nodes} == {
        k: v for k, v in formal_graph.items() if k not in ('node_count', 'nodes_complete')
    }
    original = {t['task_ref']: t for t in formal['tasks']}
    assert set(original) == set(actual_items) == {t['task_ref'] for t in field['data']['tasks']}
    for task in field['data']['tasks']:
        source, item = original[task['task_ref']], actual_items[task['task_ref']]
        for key in FIELDS + ('operation_ref', 'task_ref', 'plan_ref'):
            assert task[key] == source[key] == item['task'][key], key
        detail = read_body(client, FIELD + '/tasks/' + task['task_ref'],
                      plan_ref=plan['plan_ref'], snapshot_ref=field['meta']['snapshot_ref'])
        # 列表行只带有效报工本身；写令牌、更正历史与撤销记录只在任务详情里。
        detailed = detail['data']['task']
        assert _listed(detailed) == _listed(task)
        assert task['execution']['execution_state'] == item['execution']['execution_state']
        # Field adds labels/write contexts, but never rewrites report identities or facts.
        assert len(detailed['execution']['reports']) == len(item['execution']['reports'])
        for left, right in zip(detailed['execution']['reports'], item['execution']['reports']):
            assert 'correction_history' not in right and 'write_context' not in right
            assert 'recorded_plan_relation' not in right
            assert left['recorded_plan_relation'] == 'earlier'
            assert left['revision_count'] == right['revision_count'] == len(left['correction_history'])
            for key, value in right.items():
                if key != 'effective_processing_hours_exact':
                    assert left[key] == value, key
    assert snapshot(case.conn) == before
    return formal, field, actual


def test_piece_downstream_exact_identity_quantity_and_search(trial_case):
    case = trial_case
    client, plan, _ = setup(case)
    formal, field, actual = verify_chain(client, case, plan)
    pieces = [t for t in field['data']['tasks'] if t['piece_id'] is not None]
    assert len(pieces) == 6
    assert {t['piece_id'] for t in pieces} == set(PIECES)
    assert all(t['quantity'] == t['execution']['target_quantity'] == 1 and t['batch_quantity'] == 3 for t in pieces)
    common = [t for t in field['data']['tasks'] if t['batch_id'] == 'B1' and t['piece_id'] is None]
    assert len(common) == 2 and all(t['quantity'] == t['execution']['target_quantity'] == 3 for t in common)
    for piece in PIECES:
        filtered = read_body(client, FIELD + '/tasks', plan_ref=plan['plan_ref'], query=piece)['data']['tasks']
        assert len(filtered) == 2 and {t['piece_id'] for t in filtered} == {piece}
        response = client.post(ACTUAL + '/export', json=dict(plan_ref=plan['plan_ref'],
            snapshot_ref=actual['meta']['snapshot_ref'], format='csv', local_query=piece))
        assert response.status_code == 200, response.get_data(as_text=True)
        rows = list(csv.DictReader(io.StringIO(response.data.decode('utf-8-sig'))))
        assert len(rows) == 2
        assert all(r['单件编号'] == piece and r['计划应做数量'] == '1' and r['计划批次数量'] == '3' for r in rows)
        assert {r['任务编号'] for r in rows} == {t['task_ref'] for t in filtered}


def test_piece_downstream_frontend_model():
    from pathlib import Path

    from tests._support.node_runtime_support import run_node

    run_node([Path(__file__).with_name('piece_downstream_contract.cjs')])
