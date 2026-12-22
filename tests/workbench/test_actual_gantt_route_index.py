"""实际甘特：完整工艺路线按已加载工序判断“范围外”；外协工序的报工不计入有效工时。"""

from tests._support.gantt_current_js import run_current_js
from tests.workbench.execution_ledger_support import ledger_case as ledger_fixture  # noqa: F401
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.point_downstream_support import ACTUAL, app_for, read_body
from tests.workbench.trial_adoption_support import external_operation


def test_route_list_locates_loaded_operation_hidden_by_local_search(ledger_case):
    case = ledger_case
    second, third = case.op("OP2", seq=2), case.op("OP3", seq=3)
    publish_official_plan(case.conn, 2, [
        {"op_id": op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T" + start, "end_time": "2026-09-09T" + end}
        for op_id, start, end in ((case.op_id, "08:00:00", "10:00:00"), (second, "10:00:00", "12:00:00"),
                                  (third, "12:00:00", "14:00:00"))
    ])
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
  const routeButton = (root, ref) => h.walk(routeNode(root, ref)).find(node => node.type === 'button' && String(node.props['aria-label']).startsWith('定位工序'));
  const hidden = routeNode(tree, second);
  assert(hidden, 'The full route lists the loaded operation');
  assert.strictEqual(hidden.props['data-outside'], undefined, 'A loaded operation hidden by the local search is not outside the range');
  assert(!h.text(hidden).includes('范围外'));
  routeButton(tree, second).props.onClick({ currentTarget: {}, preventDefault() {}, stopPropagation() {} });
  tree = page.update();
  assert(!h.text(tree).includes('这道工序不在当前日期、资源或批次范围内'), 'Locating a loaded operation is not refused');
  assert(!h.text(tree).includes('选中工序在当前筛选范围外'), 'Locating clears the local search that hid it');
  assert.strictEqual(routeButton(tree, second).props['aria-current'], 'step');
  page.unmount();
} finally {
  SessionQuery.useQuery = origUseQuery;
}
return true;
""", {"payload": payload, "refs": refs, "planRef": case.plan_ref(2), "query": report_no.lower()})["result"] is True


def test_external_operation_reports_are_left_out_of_effective_hours(ledger_case):
    """外协工序不填有效工时：条目带上这一版排程行冻结的工序来源，批次组只合计本厂工序的报工工时。"""
    case = ledger_case
    external = external_operation(case)
    publish_official_plan(case.conn, 2, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
        {"op_id": external, "machine_id": None, "operator_id": None,
         "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-11T10:00:00"},
    ])
    case.conn.commit()
    case.path = case.conn.execute("PRAGMA database_list").fetchone()[2]
    internal_ref, external_ref = case.task(2, case.op_id), case.task(2, external)
    for ref, values in ((internal_ref, case.values(1)), (external_ref, case.external_values(
            1, actual_start="2026-09-09T10:00:00", actual_end="2026-09-10T10:00:00"))):
        assert case.command("create", ref, values)["result"] == "committed"
    payload = read_body(app_for(case).test_client(), ACTUAL, plan_ref=case.plan_ref(2))
    assert {item["task"]["task_ref"]: item["task"]["source"] for item in payload["data"]["items"]} == {
        internal_ref: "internal", external_ref: "external"}
    result = run_current_js(r"""
const C = h.module('ActualGanttContract.js'), M = h.module('ActualGanttModel.js'), H = h.module('shared/hours.js');
const admitted = C.workspace(sourceData.payload, { plan_ref: sourceData.planRef });
const prepared = M.prepare(admitted.data, admitted.meta.as_of), labels = prepared.labels;
const view = { query: '', late: 'all', feedback: 'all', onlySelected: false, selected: null };
const [group] = M.selectPrepared(M.groupPrepared(prepared, 'batch'), view).groups;
const item = ref => admitted.data.items.find(row => row.task.task_ref === ref);
const hoverText = ref => M.describe(item(ref), labels, item(ref).execution.reports[0]).join('\n');
return { known: H.exactHoursText(group.hours.known), unknown: group.hours.unknown,
  internal: hoverText(sourceData.internal), external: hoverText(sourceData.external) };
""", {"payload": payload, "planRef": case.plan_ref(2), "internal": internal_ref, "external": external_ref})["result"]
    # 外协报工没有有效工时，也不算“工时待补”：本组已知工时只有本厂工序的 1.5 小时。
    assert (result["known"], result["unknown"]) == ("1.5", 0)
    assert "有效工时：外协工序不填有效工时" in result["external"]
    assert "有效工时：1.50 小时" in result["internal"]


def test_actual_gantt_csv_writes_external_operations_on_their_frozen_supplier(ledger_case):
    """只读 CSV 按这一版排程行冻结的工序来源归属：外协工序的计划设备、计划人员与实际设备、实际人员写“不适用”，
    计划外协供应商写这一版冻结的名称（没记供应商写“未指定外协供应商”）；本厂工序照旧写设备人员，供应商写“不适用”。"""
    import csv
    from io import StringIO

    case = ledger_case
    external = external_operation(case)
    # OP-EXT-N 是历史已发布版本或排程表结构允许的空供方外协行（``Schedule.supplier_label IS NULL``），
    # CSV 出口按契约写“未指定外协供应商”。
    unsupplied = case.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,ext_us) "
        "VALUES ('OP-EXT-N','B1',3,'EXT','Heat treatment','external',172800000000)"
    ).lastrowid
    publish_official_plan(case.conn, 2, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
        {"op_id": external, "machine_id": None, "operator_id": None,
         "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-11T10:00:00"},
        {"op_id": unsupplied, "machine_id": None, "operator_id": None, "supplier_id": None,
         "start_time": "2026-09-11T10:00:00", "end_time": "2026-09-13T10:00:00"},
    ])
    # 采用后供应商改名：导出仍写这一版冻结的名称。
    case.conn.execute("UPDATE Suppliers SET name='Supplier renamed' WHERE supplier_id='S1'")
    case.conn.commit()
    case.path = case.conn.execute("PRAGMA database_list").fetchone()[2]
    internal_ref, external_ref, unsupplied_ref = (case.task(2, op_id) for op_id in (case.op_id, external, unsupplied))
    for ref, values in ((internal_ref, case.values(1)), (external_ref, case.external_values(
            1, actual_start="2026-09-09T10:00:00", actual_end="2026-09-10T10:00:00"))):
        assert case.command("create", ref, values)["result"] == "committed"
    client = app_for(case).test_client()
    payload = read_body(client, ACTUAL, plan_ref=case.plan_ref(2))
    response = client.post(ACTUAL + "/export", json={
        "plan_ref": case.plan_ref(2), "format": "csv", "snapshot_ref": payload["meta"]["snapshot_ref"]})
    assert response.status_code == 200, response.get_data(as_text=True)
    columns = ("计划设备", "计划人员", "计划外协供应商", "实际设备", "实际人员")
    rows = {row["任务编号"]: tuple(row[name] for name in columns)
            for row in csv.DictReader(StringIO(response.data.decode("utf-8-sig")))}
    assert rows == {
        internal_ref: ("Lathe", "Operator", "不适用", "Lathe", "Operator"),
        external_ref: ("不适用", "不适用", "Supplier", "不适用", "不适用"),
        unsupplied_ref: ("不适用", "不适用", "未指定外协供应商", "", ""),
    }


def test_route_locate_hidden_internal_keeps_collapsed_external_and_fold_all_merges_groups(ledger_case):
    """定位被本地搜索隐藏的自制工序只放宽遮挡筛选并展开该自制目标组，保持已手动折叠的 external 外协组折叠；
    搜索隐藏 external 后点击全部折叠/全部展开只合并当前视图中的组键，不抹掉 external 折叠记忆。"""
    case = ledger_case
    external = external_operation(case)
    second = case.op("OP2", seq=3)
    publish_official_plan(case.conn, 2, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
        {"op_id": second, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T12:00:00"},
        {"op_id": external, "machine_id": None, "operator_id": None,
         "start_time": "2026-09-09T12:00:00", "end_time": "2026-09-10T12:00:00"},
    ])
    case.conn.commit()
    case.path = case.conn.execute("PRAGMA database_list").fetchone()[2]
    refs = [case.task(2, op_id) for op_id in (case.op_id, second, external)]
    report_no = case.command("create", refs[0], case.values(1))["data"]["rows"][0]["report_no"]
    payload = read_body(app_for(case).test_client(), ACTUAL, plan_ref=case.plan_ref(2))
    assert run_current_js(r"""
const C = h.module('ActualGanttContract.js'), ActualGanttWorkspace = h.module('ActualGanttWorkspace.jsx').default;
const SessionQuery = h.module('shared/session/query.js');
const payload = C.workspace(sourceData.payload, { plan_ref: sourceData.planRef }), [first, second] = sourceData.refs;
const origUseQuery = SessionQuery.useQuery;
SessionQuery.useQuery = () => ({ result: payload, shown: payload, loading: false, error: null, status: 'ready', reload() {} });
const clickEvt = () => ({ currentTarget: {}, preventDefault() {}, stopPropagation() {} });
try {
  const page = h.mount(ActualGanttWorkspace, { initialContext: { plan_ref: sourceData.planRef, task_ref: first, scope: {} }, onNavigate() {} });
  const extToggle = () => {
    const g = h.walk(page.tree).find(n => n.props && n.props['data-resource'] === 'external');
    return g && h.walk(g).find(n => n.type === 'button');
  };
  const searchBox = () => h.walk(page.tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索现场甘特');
  const foldAllBtn = () => h.walk(page.tree).find(n => n.type === 'button' && (n.props['aria-label'] === '全部折叠' || n.props['aria-label'] === '全部展开'));
  assert.strictEqual(extToggle().props['aria-expanded'], false, '初始外协组默认折叠');
  // 展开再手动折叠外协组，写入显式 collapsed.external = true
  extToggle().props.onClick(clickEvt());
  page.update();
  extToggle().props.onClick(clickEvt());
  page.update();
  assert.strictEqual(extToggle().props['aria-expanded'], false, '显式手动折叠外协组');
  // 用第 1 道报工单号搜索，仅保留 M1 组（外协组与第 2 道自制工序均被搜索隐藏）
  searchBox().props.onChange({ target: { value: sourceData.query } });
  page.update();
  // 搜索从空进非空展开一次后，再次在搜索态收窄前先清空 -> 手动折叠外协 -> 改用 feedback='reported' 隐藏外协和未报工的第 2 道自制工序
  searchBox().props.onChange({ target: { value: '' } });
  page.update();
  extToggle().props.onClick(clickEvt());
  page.update();
  assert.strictEqual(extToggle().props['aria-expanded'], false, '手动折叠外协组');
  const feedbackSelect = () => h.walk(page.tree).find(n => n.type === 'select' && n.props['aria-label'] === '报工状态筛选');
  feedbackSelect().props.onChange({ target: { value: 'reported' } });
  page.update();
  assert(!extToggle(), '报工状态筛选为「有报工」时外协组暂时不在视图中');
  // 在外协组隐藏时点「全部折叠」再点「全部展开」，不应抹掉 external=true 的折叠记忆
  foldAllBtn().props.onClick(clickEvt());
  page.update();
  foldAllBtn().props.onClick(clickEvt());
  page.update();
  // 打开详情面板并从完整工艺路线定位被 feedback 隐藏的第 2 道自制工序
  h.walk(page.tree).find(n => n.type === 'button' && n.props['aria-controls'] === 'actual-gantt-detail').props.onClick(clickEvt());
  page.update();
  const routeNode = (root, ref) => h.walk(root).find(n => n.props && n.props['data-gantt-route-node'] === ref);
  const routeButton = (root, ref) => h.walk(routeNode(root, ref)).find(n => n.type === 'button' && String(n.props['aria-label']).startsWith('定位工序'));
  routeButton(page.tree, second).props.onClick(clickEvt());
  page.update();
  assert.strictEqual(routeButton(page.tree, second).props['aria-current'], 'step', '隐藏的自制工序被成功选中定位');
  assert.strictEqual(extToggle().props['aria-expanded'], false, '定位隐藏自制工序后已手动折叠的 external 外协组保持折叠');
  page.unmount();
} finally {
  SessionQuery.useQuery = origUseQuery;
}
return true;
""", {"payload": payload, "refs": refs, "planRef": case.plan_ref(2), "query": report_no.lower()})["result"] is True


def test_route_locate_preserves_only_selected_and_repeats_scroll_after_pan(ledger_case):
    """开启「只看选中」后从完整工艺路线定位另一道工序仍保持 onlySelected（1/3 视图与导出范围不扩大）；
    横向平移画布后再次定位同一任务立即滚回目标位置。"""
    case = ledger_case
    second, third = case.op("OP2", seq=2), case.op("OP3", seq=3)
    publish_official_plan(case.conn, 2, [
        {"op_id": op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T" + start, "end_time": "2026-09-09T" + end}
        for op_id, start, end in ((case.op_id, "08:00:00", "10:00:00"), (second, "10:00:00", "12:00:00"),
                                  (third, "12:00:00", "14:00:00"))
    ])
    case.conn.commit()
    case.path = case.conn.execute("PRAGMA database_list").fetchone()[2]
    refs = [case.task(2, op_id) for op_id in (case.op_id, second, third)]
    payload = read_body(app_for(case).test_client(), ACTUAL, plan_ref=case.plan_ref(2))
    assert payload["data"]["task_count"] == 3
    assert run_current_js(r"""
const C = h.module('ActualGanttContract.js'), ActualGanttWorkspace = h.module('ActualGanttWorkspace.jsx').default;
const SessionQuery = h.module('shared/session/query.js');
const payload = C.workspace(sourceData.payload, { plan_ref: sourceData.planRef }), [first, , third] = sourceData.refs;
const origUseQuery = SessionQuery.useQuery;
SessionQuery.useQuery = () => ({ result: payload, shown: payload, loading: false, error: null, status: 'ready', reload() {} });
const clickEvt = () => ({ currentTarget: {}, preventDefault() {}, stopPropagation() {} });
try {
  const page = h.mount(ActualGanttWorkspace, { initialContext: { plan_ref: sourceData.planRef, task_ref: first, scope: {} }, onNavigate() {} });
  await page.settle();
  h.walk(page.tree).find(n => n.type === 'button' && n.props['aria-controls'] === 'actual-gantt-detail').props.onClick(clickEvt());
  await page.settle();
  const onlySelectedInput = () => h.walk(h.walk(page.tree).find(n => n.type === 'label' && n.props.className === 'fg-chain-toggle')).find(n => n.type === 'input');
  onlySelectedInput().props.onChange({ target: { checked: true } });
  await page.settle();
  const countText = () => h.text(h.walk(page.tree).find(n => n.props && n.props['data-actual-count']));
  assert(countText().includes('1 / 3 道工序'), countText());
  const routeNode = ref => h.walk(page.tree).find(n => n.props && n.props['data-gantt-route-node'] === ref);
  const routeButton = ref => h.walk(routeNode(ref)).find(n => n.type === 'button' && String(n.props['aria-label']).startsWith('定位工序'));
  routeButton(third).props.onClick(clickEvt());
  await page.settle();
  assert.strictEqual(onlySelectedInput().props.checked, true, 'Locating another operation keeps onlySelected enabled');
  assert(countText().includes('1 / 3 道工序'), 'View stays 1 / 3 instead of expanding to 3 / 3: ' + countText());
  assert.strictEqual(routeButton(third).props['aria-current'], 'step');
  // 放大并记下定位后的目标横坐标，手动横向平移远离目标后再次定位同一任务 third -> 立即精确滚回目标位置
  h.walk(page.tree).find(n => n.type === 'button' && n.props['aria-label'] === '放大时间轴').props.onClick(clickEvt());
  await page.settle();
  h.walk(page.tree).find(n => n.type === 'button' && n.props['aria-label'] === '放大时间轴').props.onClick(clickEvt());
  await page.settle();
  const boardDom = h.walk(page.tree).find(n => n.props && n.props['data-actual-scroll']).dom;
  h.walk(page.tree).find(n => n.type === 'button' && n.props['aria-label'] === '定位选中工序').props.onClick(clickEvt());
  await page.settle();
  const targetLeft = boardDom.scrollLeft;
  boardDom.scrollLeft = targetLeft + 300;
  h.walk(page.tree).find(n => n.type === 'button' && n.props['aria-label'] === '定位选中工序').props.onClick(clickEvt());
  await page.settle();
  assert.strictEqual(boardDom.scrollLeft, targetLeft, 'Repeating locate on the same task after panning scrolls back to the target');
  page.unmount();
} finally {
  SessionQuery.useQuery = origUseQuery;
}
return true;
""", {"payload": payload, "refs": refs, "planRef": case.plan_ref(2)})["result"] is True
