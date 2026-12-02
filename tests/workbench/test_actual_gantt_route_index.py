"""实际甘特的完整工艺路线按已加载工序判断“范围外”：被本地搜索暂时隐藏的已加载工序仍可点击定位。"""

from tests._support.gantt_current_js import run_current_js
from tests.workbench.execution_ledger_support import ledger_case as ledger_fixture  # noqa: F401
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.point_downstream_support import ACTUAL, app_for, read_body


def test_route_list_locates_loaded_operation_hidden_by_local_search(ledger_case):
    case = ledger_case
    second, third = case.op("OP2", seq=2), case.op("OP3", seq=3)
    publish_official_plan(case.conn, 2, [
        {"op_id": op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T" + start, "end_time": "2026-09-09T" + end}
        for op_id, start, end in ((case.op_id, "08:00:00", "10:00:00"), (second, "10:00:00", "12:00:00"),
                                  (third, "12:00:00", "14:00:00"))
    ], record_source=True)
    case.conn.commit()
    case.path = case.conn.execute("PRAGMA database_list").fetchone()[2]
    refs = [case.task(2, op_id) for op_id in (case.op_id, second, third)]
    # 只有第一道工序有报工，用它的报工单号做本地搜索，另外两道已加载却被搜索隐藏。
    report_no = case.command("create", refs[0], case.values(1))["data"]["rows"][0]["report_no"]
    payload = read_body(app_for(case).test_client(), ACTUAL, plan_ref=case.plan_ref(2))
    assert payload["data"]["task_count"] == 3
    assert run_current_js(r"""
const C = h.module('ActualGanttContract.js'), ActualGanttWorkspace = h.module('ActualGanttWorkspace.jsx').default;
const SessionQuery = h.module('shared/session/query.js');
// 页面读到的是经契约准入后的结果。
const payload = C.workspace(sourceData.payload, { plan_ref: sourceData.planRef }), [first, second] = sourceData.refs;
const origUseQuery = SessionQuery.useQuery;
SessionQuery.useQuery = () => ({ result: payload, shown: payload, loading: false, error: null, status: 'ready', reload() {} });
try {
  const page = h.mount(ActualGanttWorkspace, { initialContext: { plan_ref: sourceData.planRef, task_ref: first,
    scope: { query: sourceData.query } }, onNavigate() {} });
  h.walk(page.tree).find(node => node.type === 'button' && node.props['aria-controls'] === 'actual-gantt-detail')
    .props.onClick({ currentTarget: {}, preventDefault() {}, stopPropagation() {} });
  let tree = page.update();
  const routeNode = (root, ref) => h.walk(root).find(node => node.props && node.props['data-gantt-route-node'] === ref);
  const hidden = routeNode(tree, second);
  assert(hidden, 'The full route lists the loaded operation');
  assert.strictEqual(hidden.props['data-outside'], undefined, 'A loaded operation hidden by the local search is not outside the range');
  assert(!h.text(hidden).includes('范围外'));
  h.walk(hidden).find(node => node.type === 'button' && String(node.props['aria-label']).startsWith('定位工序'))
    .props.onClick({ currentTarget: {}, preventDefault() {}, stopPropagation() {} });
  tree = page.update();
  assert(!h.text(tree).includes('这道工序不在当前日期、资源或批次范围内'), 'Locating a loaded operation is not refused');
  assert(!h.text(tree).includes('选中工序在当前筛选范围外'), 'Locating clears the local search that hid it');
  assert.strictEqual(routeNode(tree, second).props['data-selected'], true);
  page.unmount();
} finally {
  SessionQuery.useQuery = origUseQuery;
}
return true;
""", {"payload": payload, "refs": refs, "planRef": case.plan_ref(2), "query": report_no.lower()})["result"] is True
