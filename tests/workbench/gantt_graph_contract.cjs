'use strict';
const assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const { compile } = require('../../scripts/workbench/compile.cjs');
const { spawnNodeSync } = require('../_support/spawn_node.cjs');
const root = path.resolve(__dirname, '../..'), window = {};
const context = vm.createContext({ window, Date, Number, Map, Set });
const initialFiles = ['WorkbenchFormat.js', 'WorkbenchTerms.js', 'ArrangementExecutor.js', 'FieldContract.js', 'PointContract.js', 'PointGanttModel.js', 'PlanGanttModel.js', 'GanttPresentation.js', 'RunCandidateModel.js', 'RunBaselineModel.js', 'GanttGraph.js', 'shared/hours.js', 'ActualGanttModel.js'];
for (const out of compile({
  sources: initialFiles.map(file => ({ path: file, code: fs.readFileSync(path.join(root, 'frontend/workbench/app', file), 'utf8') })),
  check_combined: false,
}).outputs) {
  vm.runInContext(out.code, context, { filename: out.path });
}
const getMod = rel => context.__wbRuntime.getModule(rel);
const G = getMod('GanttGraph.js'), ref = n => n.toString(16).padStart(48, '0'), clone = value => JSON.parse(JSON.stringify(value));
const PlanGanttModel = getMod('PlanGanttModel.js');
const SegmentLaneModel = getMod('SegmentLaneModel.js');
const RunCandidateModel = getMod('RunCandidateModel.js');
const RunBaselineModel = getMod('RunBaselineModel.js');
const GanttPresentation = getMod('GanttPresentation.js');
const PointGanttModel = getMod('PointGanttModel.js');
{
  const edges = [];
  const ctx = { save() {}, restore() {}, setLineDash() {}, beginPath() {}, moveTo() {}, lineTo() {}, closePath() {}, fill() {},
    stroke() { edges.push([this.strokeStyle, this.lineWidth]); } };
  PointGanttModel.paint(ctx, 14, 14, 'white', 'blue', true, 2, 'gold');
  assert.deepEqual(edges, [['gold', 4], ['blue', 2]], '选中关键零工时点时仍留出金色外沿');
}
const ActualGanttModel = getMod('ActualGanttModel.js');
// 执行主体唯一出口：外协由冻结的外协供应商承接、本厂设备人员位置写“不适用”，自制原样透传调用方给的设备人员文字；与后端 plan_labels.py 同字。
// 输入按生产组合：外协不占本厂设备人员（调用方给的设备、人员搜索词为空，位置文字已经是“不适用”），自制不带外协供应商（写入边界保证）。
{
  const E = getMod('ArrangementExecutor.js').default;
  assert.deepEqual([E.isExternal('external'), E.isExternal('internal')], [true, false]);
  assert.deepEqual([E.supplierName('外协商甲'), E.supplierName(null)], ['外协商甲', '未指定外协供应商']);
  assert.deepEqual([E.supplierText('外协商甲'), E.supplierText(null)], ['外协供应商：外协商甲', '未指定外协供应商']);
  assert.deepEqual([E.slot('external', '未选设备'), E.slot('internal', '未选设备'), E.slot('internal', '一号车床')], ['不适用', '未选设备', '一号车床']);
  assert.deepEqual([E.summary('external', '外协商甲', '不适用 / 不适用'), E.summary('external', null, '不适用 / 不适用'), E.summary('internal', null, '一号车床 / 张三')],
    ['外协供应商：外协商甲', '未指定外协供应商', '一号车床 / 张三']);
  assert.deepEqual([E.searchWords('external', { supplier: '外协商甲', machine: undefined, operator: undefined }), E.searchWords('external', { supplier: null, machine: undefined, operator: undefined }),
    E.searchWords('internal', { supplier: null, machine: 'M1', operator: 'O1' })].map(words => Array.from(words)), [['外协商甲'], [''], ['M1', 'O1']]);
  assert.deepEqual(Object.keys(E.terms).sort(), ['not_applicable', 'supplier', 'unassigned_supplier']);
}
const at = hour => '2026-10-12T' + String(hour).padStart(2, '0') + ':00:00';
const refs = values => Array.from(values).sort(), expected = values => values.map(ref).sort();
const edgesOf = value => Array.from(value.adjacency.values()).flat().sort((a, b) => a.order - b.order).map(item => item.edge);
const specs = [
  [1, null, 8, 9, 'common-start'], [2, 'A', 9, 10, 'piece-a-before'], [3, 'A', 10, 10, 'piece-a-point'],
  [4, 'A', 10, 11, 'piece-a-after'], [5, 'B', 9, 11, 'piece-b'], [6, null, 11, 12, 'common-end'],
  [7, 'A', 7, 8, 'other-batch']
];
const tasks = specs.map(([id, piece_id, start, end, process_label]) => ({
  task_ref: ref(id), operation_ref: ref(id + 20), plan_ref: ref(100), batch_id: id === 7 ? 'B2' : 'B1',
  piece_id, start: at(start), end: at(end), process_label, sequence: id * 10,
  machine_ref: ref(id === 7 ? 202 : 200), operator_ref: null, supplier_ref: null, occupied_segments: [],
  ...(start === end ? { event_kind: 'point', duration_seconds: 0, occupies_resources: false } : {})
}));
const edge = (from, to, edge_type = 'process') => ({ from_task_ref: ref(from), to_task_ref: ref(to), edge_type });
const predecessors = new Map([[2, [1]], [3, [2]], [4, [3]], [6, [4, 5]], [5, [1]]]);
const graph = { state: 'available', reason: null, scope: 'full_plan', nodes: tasks.map((task, index) => ({ ...task,
  predecessor_operation_refs: (predecessors.get(index + 1) || []).map(id => ref(id + 20)) })),
  critical_task_refs: [7, 1, 2, 3, 4, 6].map(ref),
  critical_edges: [edge(7, 1, 'machine'), ...[[1, 2], [2, 3], [3, 4], [4, 6]].map(pair => edge(...pair))] };
const candidateTasks = tasks.map(task => ({ ...task, row_ref: task.task_ref }));
const largeGraph = { ...graph, nodes: Array.from({ length: 10001 }, (_, index) => index === 0 ? graph.nodes[0] : ({ ...graph.nodes[0], task_ref: ref(index + 1000), operation_ref: ref(index + 20000), batch_id: 'B-LARGE-' + index, predecessor_operation_refs: [] })), critical_task_refs: [], critical_edges: [] };
assert.equal(G.create(largeGraph).nodes.size, 10001);
const missingGraph = clone(graph); missingGraph.nodes[2].predecessor_operation_refs.push(ref(999));
const missingIndex = G.create(missingGraph);
assert.equal(missingIndex.missingPredecessors.get(ref(3)), 1);
assert.deepEqual(refs(G.route(missingIndex, ref(3)).previous.get(ref(3)).map(node => node.task_ref)), expected([2]));
context.React = { createElement: (type, props, ...children) => ({ type, props: { ...props, children } }), useMemo: fn => fn() };
context.__wbRuntime.setStub('ResourceControls.jsx', { Button: 'button' });
vm.runInContext(compile({
  sources: [{ path: 'GanttRouteList.jsx', code: fs.readFileSync(path.join(root, 'frontend/workbench/app/GanttRouteList.jsx'), 'utf8') }] }).outputs[0].code, context, { filename: path.join(root, 'frontend/workbench/app/GanttRouteList.jsx') });
const createGraph = G.create; let detailGraphBuilds = 0;
G.create = value => { detailGraphBuilds++; return createGraph(value); };
const routeList = getMod('GanttRouteList.jsx')({ index: missingIndex, targetRef: ref(3), loadedRefs: new Set([ref(3)]), onSelect() {} });
G.create = createGraph;
const routeText = value => Array.isArray(value) ? value.map(routeText).join('') : value && typeof value === 'object' ? routeText(value.props.children) : value == null || value === false ? '' : String(value);
assert.equal(detailGraphBuilds, 0, 'The route consumes the existing prepared index without rebuilding it');
assert(routeText(routeList).includes('所选工序有 1 道前序未在本计划安排。'));
const tieGraph = G.create({
  state: 'available', reason: null, scope: 'full_plan',
  nodes: [
    { task_ref: ref(93), operation_ref: ref(193), batch_id: 'B-TIE', piece_id: 'B', sequence: 10, process_label: '分件B十序', start: at(9), end: at(10), predecessor_operation_refs: [ref(191)] },
    { task_ref: ref(92), operation_ref: ref(192), batch_id: 'B-TIE', piece_id: 'A', sequence: 10, process_label: '分件A十序', start: at(8), end: at(9), predecessor_operation_refs: [ref(191)] },
    { task_ref: ref(91), operation_ref: ref(191), batch_id: 'B-TIE', piece_id: null, sequence: 2, process_label: '二序最前', start: at(7), end: at(8), predecessor_operation_refs: [] },
  ],
  critical_task_refs: [], critical_edges: [],
});
assert.deepEqual(clone(G.route(tieGraph, ref(91)).groups.map(group => [group.pieceId, group.nodes.map(node => node.task_ref)])),
  [[null, [ref(91)]], ['A', [ref(92)]], ['B', [ref(93)]]]);

// Selecting a middle operation includes predecessors, successors and common operations without crossing to a sibling piece.
const index = G.create(graph), active = G.selection(index, { targetRef: ref(3) });
const fullRoute = G.route(index, ref(3));
const samePiece = G.selection(index, { targetRef: ref(4) }), sameBatchRoute = G.route(index, ref(1));
assert.strictEqual(samePiece.related, active.related);
assert.strictEqual(samePiece.adjacency, active.adjacency); assert.strictEqual(samePiece.critical, active.critical);
assert.strictEqual(sameBatchRoute.groups, fullRoute.groups); assert.strictEqual(sameBatchRoute.previous, fullRoute.previous);
assert.equal(samePiece.target.task_ref, ref(4)); assert.equal(sameBatchRoute.target.task_ref, ref(1));
assert.deepEqual(clone(fullRoute.groups.map(group => [group.pieceId, group.nodes.map(node => node.task_ref)])),
  [[null, [ref(1), ref(6)]], ['A', [ref(2), ref(3), ref(4)]], ['B', [ref(5)]]], 'The list keeps common operations and sibling branches distinct');
assert.deepEqual(refs(fullRoute.previous.get(ref(6)).map(node => node.task_ref)), expected([4, 5]), 'A common join shows both real branch predecessors');
assert.equal(fullRoute.count, 6); assert.equal(fullRoute.groups[0].nodes[1].process_label, 'common-end', 'Labels come from the complete frozen graph, including nodes outside loaded tasks');
const reversedSchedule = clone(graph);
Object.assign(reversedSchedule.nodes.find(node => node.task_ref === ref(2)), { start: at(11), end: at(12) });
Object.assign(reversedSchedule.nodes.find(node => node.task_ref === ref(4)), { start: at(7), end: at(8) });
assert.deepEqual(clone(G.route(G.create(reversedSchedule), ref(3)).groups.find(group => group.pieceId === 'A').nodes.map(node => node.task_ref)),
  [ref(2), ref(3), ref(4)], 'The route follows explicit dependencies even when the schedule runs in reverse order');
assert.deepEqual(refs(G.selection(index).critical), expected([7, 1, 2, 3, 4, 6]));
assert.deepEqual(refs(active.related), expected([1, 2, 3, 4, 6]));
assert.equal(active.target.task_ref, ref(3));
const activeEdges = edgesOf(active);
assert.equal(activeEdges.filter(item => item.kind === 'related').length, 4);
assert(activeEdges.every(item => item.kind === 'related'), 'Focus hides global edges instead of leaving unrelated lines');
assert.equal(edgesOf(G.selection(index)).length, 0, 'Global lines start off while critical marks remain');
assert(!activeEdges.some(item => item.from_task_ref === ref(5) || item.to_task_ref === ref(5)));
assert.equal(new Set(activeEdges.map(item => item.from_task_ref + ':' + item.to_task_ref + ':' + item.edge_type)).size, activeEdges.length,
  'A process edge shared by critical and related chains must be drawn once with the related style');
assert.deepEqual(refs(G.selection(index, { targetRef: ref(1) }).related), expected([1, 2, 3, 4, 5, 6]));
assert.deepEqual(refs(G.selection(index, { targetRef: ref(7) }).related), expected([7]));
const relatedOnly = G.selection(index, { enabled: false, targetRef: ref(3) });
assert.equal(relatedOnly.critical.size, 6); assert.equal(edgesOf(relatedOnly).length, 4);
assert.deepEqual(refs(relatedOnly.related), refs(active.related));

// One visible connection per task pair: the active process route replaces an overlapping resource dependency.
const resourceGraph = { ...graph, critical_edges: graph.critical_edges.map(item =>
  item.from_task_ref === ref(1) && item.to_task_ref === ref(2) ? { ...item, edge_type: 'machine' } : item) };
const resourceIndex = G.create(resourceGraph), pair = value => edgesOf(value).filter(item => item.from_task_ref === ref(1) && item.to_task_ref === ref(2));
assert.equal(pair(G.selection(resourceIndex, { enabled: true }))[0].edge_type, 'machine', 'The default critical connection keeps its resource dash style');
const highlightedPair = pair(G.selection(resourceIndex, { targetRef: ref(3) }));
assert.equal(highlightedPair.length, 1, 'Resource and process edges must not paint over each other');
assert.equal(highlightedPair[0].edge_type, 'process'); assert.equal(highlightedPair[0].kind, 'related');
assert.equal(resourceGraph.critical_edges.find(item => item.from_task_ref === ref(1)).edge_type, 'machine', 'Display selection must preserve the source graph');

const data = { tasks, gantt_graph: graph, resources: [{ ref: ref(200), label: 'Machine' }, { ref: ref(202), label: 'Other machine' }],
  scope: { range_start: null, range_end: null }, plan_span: { start: at(7), end: at(12) }, task_span: { start: at(7), end: at(12) }, time_scope: { range_start: at(7), range_end: at(12) },
  projections: { calendar: { resources: [] }, occupancy: { resources: [] }, baseline: { state: 'unavailable', items: [] }, delivery_risks: { items: [] } } };
const occupancy = { resource_ref: ref(200), kind: 'machine', has_overlap: false, conflict_segments: [], segments: [],
  task_refs: tasks.filter(t => t.machine_ref === ref(200)).map(t => t.task_ref),
  utilization: 0.75, available_occupied_hours: 3, available_hours: 4 };
data.projections.occupancy.resources.push(occupancy);
assert.equal(PlanGanttModel.tone({ risk: 'on_time' }), 'primary', 'On-time tasks retain the normal pale-blue tone');
assert.equal(PlanGanttModel.tone({ risk: 'overdue' }), 'critical');
const candidateData = { gantt_graph: { ...graph, scope: 'full_candidate' }, task_span: data.task_span, unplanned_operations: [],
  time_scope: { range_start: null, range_end: null, time_basis: 'factory_local' }, tasks: candidateTasks.map(task => ({ ...task,
  batch_ref: ref(task.batch_id === 'B1' ? 300 : 301), batch_label: task.batch_id,
  machine: data.resources.find(resource => resource.ref === task.machine_ref), operator: null,
  // 零工时点不占设备人员（facts/candidate_tasks.py 的 occupied_resource_details）。
  occupied_machine_refs: task.start === task.end ? [] : [task.machine_ref], occupied_operator_refs: [], occupied_segments: [], data_gaps: [] })) };
// Same chain as RunCandidateGantt without a loaded baseline.
const candidateLayout = (value, mode, query, width = 1000, operationRefs = null) => {
  const M = RunCandidateModel, B = RunBaselineModel;
  const facts = M.prepare(value), candidate = M.selectPrepared(M.groupPrepared(facts, mode, null), query, operationRefs);
  return B.layoutPrepared(B.selectPrepared(candidate, B.groupPrepared(B.prepare(null), mode, null, facts.range), query, operationRefs, false), width);
};
const preparePlan = (value, baselineItems = null) => {
  const M = PlanGanttModel, taskFacts = M.prepareTasks(value);
  return M.combinePrepared(taskFacts, M.prepareBaseline(value, taskFacts, baselineItems), M.prepareOccupancy(value, null));
};
const planLayout = (value, mode, query = '', changedOnly = false, baseline = false, width = 1000) => {
  const M = PlanGanttModel, facts = preparePlan(value);
  const grouped = M.groupPrepared(facts, mode);
  const baselineGrouped = baseline ? M.groupBaseline(facts, mode) : null;
  return M.layoutPrepared(M.selectPrepared(grouped, query, changedOnly, baseline, facts, baselineGrouped), width);
};
const width = 1000;
for (const candidate of [false, true]) {
  const layout = query => candidate ? candidateLayout(candidateData, 'machine', query, width)
    : planLayout(data, 'machine', query, false, false, width);
  const model = layout(''), options = { candidate }, viewport = { left: 0, top: 0, width, height: model.height };
  if (!candidate) assert.strictEqual(model.rows.find(row => row.id === ref(200)).occupancy, occupancy, 'Resource summary uses the existing occupancy projection');
  const positions = G.locations(model, options), locationIndex = G.locationIndex(positions);
  const indexed = () => G.paths(active, model, width, viewport, { locationIndex }), rendered = indexed();
  let positionScans = 0, criticalScans = 0, edgeScans = 0;
  const positionIterator = positions[Symbol.iterator], criticalIterator = active.critical[Symbol.iterator], adjacencyIterator = active.adjacency[Symbol.iterator];
  positions[Symbol.iterator] = function () { positionScans++; return positionIterator.call(this); };
  active.critical[Symbol.iterator] = function () { criticalScans++; return criticalIterator.call(this); };
  active.adjacency[Symbol.iterator] = function () { edgeScans++; return adjacencyIterator.call(this); };
  indexed(); G.paths(active, model, width, { ...viewport, top: 56, height: 56 }, { locationIndex });
  delete positions[Symbol.iterator]; delete active.critical[Symbol.iterator]; delete active.adjacency[Symbol.iterator];
  assert.equal(positionScans, 0); assert.equal(criticalScans, 0); assert.equal(edgeScans, 0);
  assert.equal(rendered.paths.length, 4); assert.equal(rendered.relatedVisible, 5); assert.equal(rendered.criticalVisible, 6);
  assert.equal(positions.get(ref(3)).in.start, positions.get(ref(3)).in.end, 'The zero-duration operation must keep its own coordinate');
  assert.strictEqual(positions.get(ref(3)).in, positions.get(ref(3)).out, 'A whole bar is both the incoming and outgoing endpoint');
  assert(rendered.paths.some(item => item.to_task_ref === ref(3)) && rendered.paths.some(item => item.from_task_ref === ref(3)),
    'The zero-duration operation retains both incoming and outgoing connectors');
  assert(rendered.paths.every(item => !/NaN|Infinity|undefined/.test(item.d)));

  const filtered = layout('piece-a'), filteredPoints = G.locations(filtered, options);
  const filteredPaths = G.paths(active, filtered, width, { ...viewport, height: filtered.height }, { locationIndex: G.locationIndex(filteredPoints) });
  assert.deepEqual(refs(active.related), expected([1, 2, 3, 4, 6]), 'Display filtering must not change semantic membership');
  assert.equal(filteredPaths.relatedVisible, 3); assert.equal(filteredPaths.paths.length, 2);
  assert(filteredPaths.paths.every(item => filteredPoints.has(item.from_task_ref) && filteredPoints.has(item.to_task_ref)),
    'Display filtering only connects operations drawn in the filtered view');
  const pointRow = model.rows.find(row => row.items.some(item => item.task[candidate ? 'row_ref' : 'task_ref'] === ref(3)));
  const clipped = G.paths(active, model, width, { ...viewport, top: pointRow.top, height: pointRow.height }, { locationIndex });
  assert.equal(clipped.relatedVisible, 1); assert.equal(clipped.paths.length, 0, 'Offscreen endpoint rows must not leave dangling connectors');
}

// The original plan can reuse an operation/task identity, but must never replace the current endpoint coordinates.
const baselineItems = [{ operation_ref: tasks[3].operation_ref, change: 'moved',
  before: { ...tasks[3], start: at(7), end: at(8), machine_ref: ref(202) } }];
data.projections.baseline = { state: 'available', items: [], item_count: 1, items_complete: false };
const unloadedPlan = preparePlan(data);
assert.equal(unloadedPlan.baselineLoaded, false);
assert.equal(unloadedPlan.before.length, 0);
const onDemandPlan = preparePlan(data, baselineItems);
assert.equal(onDemandPlan.baselineLoaded, true);
assert.equal(onDemandPlan.before.length, 1);
data.projections.baseline = { state: 'available', items: baselineItems, items_complete: true };
const comparison = planLayout(data, 'machine', '', false, true, width);
assert(comparison.rows.filter(row => row.before).every(row => row.occupancy === null), 'Baseline rows must not present current-plan utilization');
const current = G.locations(comparison).get(ref(4));
assert.equal(current.in.start, PointGanttModel.instant(at(10))); assert.equal(current.out.end, PointGanttModel.instant(at(11)));
assert.equal(current.boxes.length, 1, 'Baseline rows never add a box to the current operation');
// 原安排里有实占段的工序同样逐段落到各段设备的原安排行（与 RunBaselineModel 同口径），各段身份落在自己的原安排行上。
{
  // 原安排实占段带采用时冻结的名称（plan/official_persistence.py 写入、plan/baseline.py 的 _frozen_occupied 读出），故意与当前目录不同。
  const frozen = { [ref(200)]: '冻结时的车床', [ref(202)]: '冻结时的旧车床', [ref(203)]: '冻结时的操作员' };
  const seg = (start, end, machine) => ({ start: at(start), end: at(end), machine: { ref: machine, label: frozen[machine] }, operator: { ref: ref(203), label: frozen[ref(203)] } });
  const splitItems = [{ operation_ref: tasks[3].operation_ref, change: 'moved', before: { ...tasks[3], start: at(7), end: at(9), machine_ref: ref(202),
    occupied_segments: [seg(7, 8, ref(202)), seg(8, 9, ref(200))] } }];
  const split = planLayout({ ...data, projections: { ...data.projections, baseline: { state: 'available', items: splitItems, items_complete: true } } }, 'machine', '', false, true, width);
  const beforeRows = split.rows.filter(row => row.before), segLabels = item => ['machine', 'operator'].map(kind => PlanGanttModel.barLabel(item, kind));
  assert.equal(beforeRows.length, 2);
  // 原安排行按段设备编号归到同一设备的行（行名是设备当前名称），每段条写出采用时冻结的设备与人员名称。
  assert.deepEqual(clone(Object.fromEntries(beforeRows.map(row => [row.id, row.items.map(item => [item.segIndex, ...segLabels(item)])]))),
    { [ref(202)]: [[0, frozen[ref(202)], frozen[ref(203)]]], [ref(200)]: [[1, frozen[ref(200)], frozen[ref(203)]]] }, '原安排每段落在自己设备的行上，段条写冻结名称');
  const beforeLane = segIndex => split.rows[split.barLocations.get(SegmentLaneModel.barKey(tasks[3].task_ref, segIndex, true)).row];
  assert.deepEqual([beforeLane(0).id, beforeLane(1).id, beforeLane(0).before], [ref(202), ref(200), true]);
}
const candidate = candidateLayout(candidateData, 'machine', '', width), before = G.locations(candidate, { candidate: true }).get(ref(4));
const baselineRow = { baseline: true, top: candidate.height, height: 26, items: [{ task: candidateData.tasks[3], start: 0, end: 1 }] };
assert.deepEqual(G.locations({ ...candidate, rows: [...candidate.rows, baselineRow] }, { candidate: true }).get(ref(4)), before);

// 候选的实占段是一道工序按时间先后在不同资源上的正时长段，互不重叠：入边落在最早的一段，出边起于最晚的一段。
// 端点段被单资源筛选隐藏时省略这条边，不改连到剩下的段。
{
  const M1 = ref(210), M2 = ref(211), O1 = ref(212), O2 = ref(213), labels = { [M1]: 'M1', [M2]: 'M2', [O1]: 'O1', [O2]: 'O2' };
  const resource = value => ({ ref: value, label: labels[value] });
  const segment = (start, end, machine, operator) => ({ start: at(start), end: at(end), machine: resource(machine), operator: resource(operator) });
  const operation = (id, start, end, machine, segments = []) => ({ ...candidateData.tasks[0], task_ref: ref(id), row_ref: ref(id), operation_ref: ref(id + 20),
    start: at(start), end: at(end), machine_ref: machine, machine: resource(machine),
    occupied_machine_refs: segments.length ? [...new Set(segments.map(seg => seg.machine.ref))] : [machine], occupied_segments: segments });
  const before = operation(31, 6, 7, M2), after = operation(33, 13, 14, M2);
  const split = { ...candidateData, gantt_graph: null, task_span: { start: at(6), end: at(14) },
    tasks: [before, operation(32, 8, 12, M1, [segment(8, 10, M1, O1), segment(10, 12, M2, O2)]), after] };
  const chain = [[31, 32], [32, 33]].map(([from, to], order) => ({ edge: { from_task_ref: ref(from), to_task_ref: ref(to), edge_type: 'process' }, order }));
  const linked = { adjacency: new Map(chain.map(item => [item.edge.from_task_ref, [item]])), critical: new Set(), related: new Set([31, 32, 33].map(ref)), target: null };
  const drawn = (value, mode, focus = null) => {
    const M = RunCandidateModel, B = RunBaselineModel;
    const facts = M.prepare(value), shown = M.selectPrepared(M.groupPrepared(facts, mode, focus), '', null);
    const model = B.layoutPrepared(B.selectPrepared(shown, B.groupPrepared(B.prepare(null), mode, null, facts.range), '', null, false), width);
    const points = G.locations(model, { candidate: true });
    return { model, points, ...G.paths(linked, model, width, { left: 0, top: 0, width, height: model.height }, { locationIndex: G.locationIndex(points) }) };
  };
  assert.deepEqual(SegmentLaneModel.bars(RunCandidateModel.prepare(split).items[1], 'machine', null).map(bar => [bar.segIndex, bar.entry, bar.exit]), [[0, true, false], [1, false, true]],
    'The first segment is the incoming endpoint and the latest-finishing segment the outgoing one');
  const whole = drawn(split, 'machine'), wholeEnds = whole.points.get(ref(32)), laneTop = id => whole.model.rows.find(row => row.id === id).top;
  assert.equal(wholeEnds.boxes.length, 2, 'Every drawn segment is a box of the operation');
  assert.deepEqual([wholeEnds.in.top, wholeEnds.out.top], [laneTop(M1), laneTop(M2)],
    'The incoming edge enters the 08-10 segment on M1 and the outgoing edge leaves the 10-12 segment on M2');
  assert.deepEqual([wholeEnds.in.start, wholeEnds.out.end], [PointGanttModel.instant(at(8)), PointGanttModel.instant(at(12))]);
  assert.equal(whole.paths.length, 2); assert(whole.paths.every(item => !/NaN|Infinity|undefined/.test(item.d)));
  const focused = drawn(split, 'machine', { kind: 'machine', ref: M2 }), focusedEnds = focused.points.get(ref(32));
  assert.deepEqual([focusedEnds.boxes.length, focusedEnds.in, focusedEnds.out.start], [1, null, PointGanttModel.instant(at(10))],
    'Only the last 10-12 segment is drawn on the M2 canvas');
  assert.equal(focused.relatedVisible, 3);
  assert.deepEqual(Array.from(focused.paths, item => item.from_task_ref), [ref(32)],
    'The edge into the hidden first segment is omitted; the edge out of the drawn last segment stays');
  const batch = drawn(split, 'batch');
  assert.equal(batch.points.get(ref(32)).boxes.length, 1); assert.equal(batch.paths.length, 2, 'The batch lane draws one whole bar holding both endpoints');

  // 关键链资源边携带 0 基 from_segment / to_segment：后端关键链恒为单链（不伪造分叉双出边），按真实实占段锚点连线；
  // 单资源筛选只绘端点段在当前画布内的边，批次视图聚焦单资源时只登记聚焦资源上的分段，超报工上限回退整道条保持关键链连通。
  const m1Next = operation(34, 10, 11, M1);
  const segSplit = { ...split, tasks: [before, split.tasks[1], after, m1Next] };
  const makeSegGraph = (taskIds, criticalEdges) => ({
    state: 'available', reason: null, scope: 'full_candidate',
    nodes: segSplit.tasks.map(t => ({ ...t, predecessor_operation_refs: [] })),
    critical_task_refs: taskIds.map(ref),
    critical_edges: criticalEdges,
  });
  const m2ChainActive = G.selection(G.create(makeSegGraph([31, 32, 33], [
    { from_task_ref: ref(31), to_task_ref: ref(32), edge_type: 'machine', to_segment: 1 },
    { from_task_ref: ref(32), to_task_ref: ref(33), edge_type: 'machine', from_segment: 1 },
  ])), { enabled: true });
  const m1ChainActive = G.selection(G.create(makeSegGraph([32, 34], [
    { from_task_ref: ref(32), to_task_ref: ref(34), edge_type: 'machine', from_segment: 0 },
  ])), { enabled: true });
  const drawnSeg = (activeChain, value, mode, focus = null) => {
    const M = RunCandidateModel, B = RunBaselineModel;
    const facts = M.prepare(value), shown = M.selectPrepared(M.groupPrepared(facts, mode, focus), '', null);
    const model = B.layoutPrepared(B.selectPrepared(shown, B.groupPrepared(B.prepare(null), mode, null, facts.range), '', null, false), width);
    const points = G.locations(model, { candidate: true });
    return { model, points, ...G.paths(activeChain, model, width, { left: 0, top: 0, width, height: model.height }, { locationIndex: G.locationIndex(points) }) };
  };
  const m2All = drawnSeg(m2ChainActive, segSplit, 'machine'), segScale = width / (m2All.model.end - m2All.model.start);
  const segX = hour => (PointGanttModel.instant(at(hour)) - m2All.model.start) * segScale;
  const segLaneY = id => m2All.model.rows.find(row => row.id === id).top + 27;
  assert.equal(m2All.paths.length, 2, 'Both M2 segment-1 critical edges draw in the full machine view');
  const intoSeg1 = m2All.paths.find(p => p.from_task_ref === ref(31) && p.to_task_ref === ref(32));
  const outSeg1 = m2All.paths.find(p => p.from_task_ref === ref(32) && p.to_task_ref === ref(33));
  assert.equal(route(intoSeg1.d), 'M' + segX(7) + ',' + segLaneY(M2) + ' H' + segX(10), 'to_segment: 1 lands on segment 1 (10:00 on M2) instead of segment 0 (08:00 on M1)');
  assert.equal(route(outSeg1.d), 'M' + segX(12) + ',' + segLaneY(M2) + ' H' + segX(13), 'from_segment: 1 leaves segment 1 (12:00 on M2)');
  const m1All = drawnSeg(m1ChainActive, segSplit, 'machine');
  assert.equal(m1All.paths.length, 1);
  assert.equal(route(m1All.paths[0].d), 'M' + segX(10) + ',' + segLaneY(M1) + ' H' + segX(10), 'from_segment: 0 leaves segment 0 (10:00 on M1) instead of segment 1 (12:00 on M2)');
  const segM1Only = drawnSeg(m1ChainActive, segSplit, 'machine', { kind: 'machine', ref: M1 });
  assert.deepEqual(Array.from(segM1Only.paths, p => [p.from_task_ref, p.to_task_ref, p.from_segment]), [[ref(32), ref(34), 0]],
    'Filtering to M1 draws the M1 segment-0 handoff even though segment 1 (point.out) is hidden');
  assert.equal(drawnSeg(m2ChainActive, segSplit, 'machine', { kind: 'machine', ref: M1 }).paths.length, 0,
    'Filtering to M1 omits M2 segment-1 critical edges');
  const segM2Only = drawnSeg(m2ChainActive, segSplit, 'machine', { kind: 'machine', ref: M2 });
  assert.deepEqual(Array.from(segM2Only.paths, p => [p.from_task_ref, p.to_task_ref, p.from_segment, p.to_segment]),
    [[ref(31), ref(32), undefined, 1], [ref(32), ref(33), 1, undefined]],
    'Filtering to M2 draws both M2 segment-1 edges');
  assert.equal(drawnSeg(m1ChainActive, segSplit, 'machine', { kind: 'machine', ref: M2 }).paths.length, 0,
    'Filtering to M2 omits the hidden M1 segment-0 edge');
  assert.equal(drawnSeg(m2ChainActive, segSplit, 'batch').paths.length, 2, 'The unfocused batch view maps every segment ordinal onto the whole bar');
  // MINOR-5 ①：两道工序同时占用 M1(段 0) 与 M2(段 1)，聚焦 M1 切到 batch 视图时只登记 M1 段序号，不误画 M2 关键边。
  const dualA = operation(35, 6, 8, M1, [segment(6, 7, M1, O1), segment(7, 8, M2, O2)]);
  const dualB = operation(36, 8, 12, M1, [segment(8, 10, M1, O1), segment(10, 12, M2, O2)]);
  const dualSplit = { ...candidateData, gantt_graph: null, task_span: { start: at(6), end: at(12) }, tasks: [dualA, dualB] };
  const dualM2Chain = G.selection(G.create({
    state: 'available', reason: null, scope: 'full_candidate',
    nodes: dualSplit.tasks.map(t => ({ ...t, predecessor_operation_refs: [] })),
    critical_task_refs: [35, 36].map(ref),
    critical_edges: [{ from_task_ref: ref(35), to_task_ref: ref(36), edge_type: 'machine', from_segment: 1, to_segment: 1 }],
  }), { enabled: true });
  assert.equal(drawnSeg(dualM2Chain, dualSplit, 'batch').paths.length, 1, 'Unfocused batch view draws the M2 segment-1 handoff');
  const dualBatchM1 = drawnSeg(dualM2Chain, dualSplit, 'batch', { kind: 'machine', ref: M1 });
  assert.equal(dualBatchM1.points.get(ref(35)).split, true);
  assert.equal(dualBatchM1.paths.length, 0, 'Focusing M1 in batch view registers only M1 segments and omits M2 critical edges');
  assert.equal(drawnSeg(dualM2Chain, dualSplit, 'batch', { kind: 'machine', ref: M2 }).paths.length, 1,
    'Focusing M2 in batch view keeps M2 critical edges');
  // A1 ③：正式计划未拆段回退整道包络条（occupied_segments 为空，split: false），独立 gantt_graph 仍带段序号时，
  // machine 泳道模式省略未展开段边（绝不把 M2 段边错画到 M1 整道包络条上），仅 batch 视图保留整道端点连通。
  const fallbackTasks = [before, { ...split.tasks[1], occupied_segments: [] }, after];
  const fallbackPlanData = { ...data, tasks: fallbackTasks, resources: [{ ref: M1, label: 'M1' }, { ref: M2, label: 'M2' }],
    plan_span: { start: at(6), end: at(14) }, time_scope: { range_start: at(6), range_end: at(14) },
    projections: { ...data.projections, occupancy: { resources: [] }, baseline: { state: 'unavailable', items: [] } } };
  const fallbackModel = planLayout(fallbackPlanData, 'machine', '', false, false, width);
  const fallbackPoints = G.locations(fallbackModel);
  assert.equal(fallbackPoints.get(ref(32)).split, false, 'Unsplit fallback whole bar is marked split: false');
  const fallbackPaths = G.paths(m2ChainActive, fallbackModel, width, { left: 0, top: 0, width, height: fallbackModel.height }, { locationIndex: G.locationIndex(fallbackPoints) });
  assert.equal(fallbackPaths.paths.length, 0, 'Machine lane omits unexpanded segment-tagged critical edges on whole-bar fallback instead of drawing M2 edges onto M1');
  const fallbackBatchModel = planLayout(fallbackPlanData, 'batch', '', false, false, width);
  const fallbackBatchPoints = G.locations(fallbackBatchModel);
  assert.equal(fallbackBatchPoints.get(ref(32)).split, false);
  const fallbackBatchPaths = G.paths(m2ChainActive, fallbackBatchModel, width, { left: 0, top: 0, width, height: fallbackBatchModel.height }, { locationIndex: G.locationIndex(fallbackBatchPoints) });
  assert.equal(fallbackBatchPaths.paths.length, 2, 'Batch view keeps segment-tagged critical chain connected via whole-bar fallback');
}
// 段身份与占用包络的单一来源（SegmentLaneModel.laneFact / bars）：备事实时一次算出整道起止并上全部实占段的包络 span；显式日期窗与资源焦点
// 先判定入窗、在焦点上再构造条，批次视图的整道条带它代表的段（segIndexes）。定位表（place）、连线端点（GanttGraph.locations）、
// “日期窗内有没有这一条”（hasWindowBar）、候选的任务表 / 泳道 / 对照列表都读这一份，原安排对照的时间轴并入原安排的包络。
{
  const instant = PointGanttModel.instant, L = SegmentLaneModel, P = PlanGanttModel, M1 = ref(200), M2 = ref(202), O1 = ref(232);
  const machine = value => ({ ref: value, label: value === M1 ? 'Machine' : 'Other machine' });
  const seg = (start, end, onMachine, role) => ({ start: at(start), end: at(end), role, machine: machine(onMachine), operator: { ref: O1, label: 'O1' } });
  const keys = model => Array.from(model.barLocations.keys());
  // 1) 正式计划显式日期窗 08-12：执行中的工序安排 09-10，早于安排起点的 07-08 冻结实绩段在 Machine（窗外），09-10 的计划尾段在
  //    Other machine（窗内）；占用包络 span 取安排与各段的并集 07-10。
  const frozen = { ...tasks[0], task_ref: ref(240), operation_ref: ref(241), start: at(9), end: at(10), machine_ref: M2, machine_label: 'Other machine',
    occupied_segments: [seg(7, 8, M1, 'actual'), seg(9, 10, M2, 'planned')] };
  const windowData = { ...data, tasks: [frozen, tasks[3]], scope: { range_start: at(8), range_end: at(12) }, time_scope: { range_start: at(8), range_end: at(12) },
    projections: { ...data.projections, occupancy: { resources: [] }, baseline: { state: 'unavailable', items: [] } } };
  const windowFacts = preparePlan(windowData), fact = windowFacts.taskIndex.get(ref(240));
  assert.deepEqual([fact.start, fact.end, fact.span.start, fact.span.end], [instant(at(9)), instant(at(10)), instant(at(7)), instant(at(10))]);
  const [whole] = L.bars(fact, 'batch', windowFacts.range, null);
  assert.deepEqual(clone([whole.start, whole.end, whole.segIndex, whole.segIndexes, whole.entry, whole.exit]), [instant(at(8)), instant(at(10)), null, [1], false, true],
    'The batch whole bar is clipped from the envelope and only stands for the in-window segment 2, so it is the outgoing endpoint only');
  assert.deepEqual(clone(L.bars(fact, 'machine', windowFacts.range, null).map(bar => bar.segIndex)), [1], 'Machine lanes build only the in-window segment');
  const batchWindow = planLayout(windowData, 'batch');
  assert.deepEqual([L.barKey(ref(240), null), L.barKey(ref(240), 0), L.barKey(ref(240), 1)].map(key => batchWindow.barLocations.has(key)), [true, false, true],
    'The batch bar locates the operation and its in-window segment, never the out-of-window frozen segment');
  const batchPoint = G.locations(batchWindow).get(ref(240));
  assert.deepEqual([Array.from(batchPoint.segments.keys()), batchPoint.in, batchPoint.out === batchPoint.boxes[0]], [[1], null, true],
    'Critical-chain anchors on the batch bar only register the in-window segment; the incoming endpoint lies outside the window');
  const picked = (segIndex, mode) => P.hasWindowBar(windowFacts, { task: frozen, before: false, segIndex }, mode);
  assert.deepEqual(['batch', 'machine'].map(mode => [0, 1, null].map(segIndex => picked(segIndex, mode))), [[false, true, true], [false, true, true]],
    'Both views agree that the frozen segment 1 has no bar in the window while segment 2 and the operation do');
  assert.deepEqual([L.barPicked(0, whole), L.barPicked(1, whole), L.barPicked(null, whole)], [false, true, true], 'Highlight reads the same segment set');
  // 重叠消歧选项读条自己的段（item.seg / item.segIndex）：分段条写段序、角色与这一段的起止，整道条写安排起止；摘要写总条数与前几条。
  const [segmentBar] = L.bars(fact, 'machine', windowFacts.range, null);
  const segmentOption = GanttPresentation.pickOption('k1', segmentBar, 'B1 · 10 A', frozen), wholeOption = GanttPresentation.pickOption('k2', whole, 'B1 · 10 A', frozen);
  assert(segmentOption.detail.startsWith('第 2 / 2 段计划：') && segmentOption.detail.includes('09:00') && !wholeOption.detail.startsWith('第'), segmentOption.detail + ' / ' + wholeOption.detail);
  assert.equal(GanttPresentation.overlapText(5, [segmentOption, wholeOption]), ['此处重叠 5 条安排，点击后选择', 'B1 · 10 A · ' + segmentOption.detail, 'B1 · 10 A · ' + wholeOption.detail, '另有 3 条'].join('\n'));
  // 完整计划视图（不带日期窗）：同一道工序的批次整道条从冻结段起点画起，代表全部两段，两端都在它上面。
  const fullData = { ...windowData, scope: { range_start: null, range_end: null }, plan_span: { start: at(7), end: at(12) }, time_scope: { range_start: at(7), range_end: at(12) } };
  const batchFull = planLayout(fullData, 'batch'), fullItem = batchFull.barLocations.get(L.barKey(ref(240), null)).item;
  assert.deepEqual(clone([fullItem.start, fullItem.segIndexes, fullItem.entry, fullItem.exit, batchFull.barLocations.has(L.barKey(ref(240), 0))]), [instant(at(7)), [0, 1], true, true, true],
    'Without a window the batch bar starts at the frozen segment and stands for both segments');

  // 2) 原安排对照：已结案退出（当前计划已移除）的工序原安排 09-10，06-07 的冻结实绩段早于安排起点，也早于当前计划跨度 07-12。
  //    对照时间轴并入原安排包络，06-07 这一段完整画在轴上，打印泳道不会把它压成轴左缘 1px 的条。
  const removed = { ...tasks[0], task_ref: ref(270), operation_ref: ref(271), start: at(9), end: at(10), machine_ref: M1, machine_label: 'Machine',
    occupied_segments: [seg(6, 7, M1, 'actual'), seg(9, 10, M1, 'planned')] };
  const envelopeData = { ...fullData, tasks: [tasks[3]], projections: { ...fullData.projections, baseline: { state: 'available', items_complete: true,
    items: [{ operation_ref: removed.operation_ref, change: 'removed', changed_fields: [], before: removed, after: null, before_in_scope: true, after_in_scope: false }] } } };
  const envelopeFacts = preparePlan(envelopeData), before = envelopeFacts.before[0];
  assert.deepEqual([before.start, before.span.start, before.span.end], [instant(at(9)), instant(at(6)), instant(at(10))], 'The original envelope includes its frozen segment');
  for (const mode of ['machine', 'batch']) {
    const grouped = P.groupBaseline(envelopeFacts, mode);
    assert.deepEqual([grouped.baselineStart, grouped.baselineEnd], [instant(at(6)), instant(at(12))], mode + ': the comparison axis merges the original envelope');
  }
  const envelopeModel = planLayout(envelopeData, 'machine', '', false, true, 640), baselineRow = envelopeModel.rows.find(row => row.before);
  assert.deepEqual(clone(baselineRow.items.map(item => [item.segIndex, item.start, item.end])), [[0, instant(at(6)), instant(at(7))], [1, instant(at(9)), instant(at(10))]],
    'On the merged axis the original frozen segment is drawn whole');
  const printed = GanttPresentation.layoutPrintLane(baselineRow, baselineRow.items, envelopeModel, 640, () => '1', 170);
  const hourPx = 640 / 6;
  assert(printed.marks.every((mark, index) => Math.abs(mark.x - [0, 3 * hourPx][index]) < 1e-9 && Math.abs(mark.w - hourPx) < 1e-9),
    'Both original segments print at full width on the merged axis: ' + JSON.stringify(printed.marks.map(mark => [mark.x, mark.w])));
  const batchBaseline = planLayout(envelopeData, 'batch', '', false, true, 640).rows.find(row => row.before).items[0];
  assert.deepEqual(clone([batchBaseline.start, batchBaseline.end, batchBaseline.segIndexes]), [instant(at(6)), instant(at(10)), [0, 1]], 'The batch original bar reuses the envelope');

  // 3) 候选显式日期窗 12-18 与资源焦点：跨机工序 X 上午 08-10 在 M1（窗外）、下午 13-15 在 M2（窗内）；同窗 M1 上另有整道安排 Y 14-15。
  //    聚焦 M1 时任务表、泳道与对照列表都只有 Y（X 只在窗外占用 M1）；聚焦 M2 时都只有 X。
  const C = RunCandidateModel, B = RunBaselineModel, A = ref(280), Bm = ref(281);
  const candidateMachine = value => ({ ref: value, label: value === A ? 'M1' : 'M2' });
  const candSeg = (start, end, value) => ({ start: at(start), end: at(end), machine: candidateMachine(value), operator: { ref: O1, label: 'O1' } });
  const base = candidateData.tasks[0];
  const crossing = { ...base, row_ref: ref(282), task_ref: ref(282), operation_ref: ref(283), start: at(8), end: at(15), machine: candidateMachine(Bm),
    occupied_machine_refs: [A, Bm], occupied_operator_refs: [O1], occupied_segments: [candSeg(8, 10, A), candSeg(13, 15, Bm)] };
  const onA = { ...base, row_ref: ref(284), task_ref: ref(284), operation_ref: ref(285), start: at(14), end: at(15), machine: candidateMachine(A),
    occupied_machine_refs: [A], occupied_operator_refs: [], occupied_segments: [] };
  const windowed = { ...candidateData, gantt_graph: null, task_span: { start: at(8), end: at(15) },
    time_scope: { range_start: at(12), range_end: at(18), time_basis: 'factory_local' }, tasks: [crossing, onA] };
  // 两道工序的原安排都在窗内 12-13：X 的原安排在 M2，Y 的原安排在 M1。
  const comparisonOf = (task, rowRef, onMachine) => ({ operation_ref: task.operation_ref, row_ref: task.row_ref, batch_ref: task.batch_ref, batch_label: task.batch_label, piece_id: null,
    sequence: task.sequence, process_label: task.process_label, data_gaps: [], status: 'matched', comparison_available: true,
    delta: { start_hours: 0, end_hours: 0, elapsed_hours: 0, machine_changed: false, operator_changed: false, supplier_changed: false, effective_processing_hours: null },
    candidate: task, baseline_segment: { row_ref: rowRef, start: at(12), end: at(13), elapsed_hours: 1, machine: candidateMachine(onMachine), operator: null, source: 'internal',
      supplier: null, effective_processing_hours: null, occupied_machine_refs: [onMachine], occupied_operator_refs: [], occupied_segments: [] } });
  const windowBaseline = B.prepare({ comparisons: [comparisonOf(crossing, ref(286), Bm), comparisonOf(onA, ref(287), A)] });
  const facts = C.prepare(windowed);
  const shown = focus => {
    const candidate = C.selectPrepared(C.groupPrepared(facts, 'machine', focus), '', null), baselineGroups = B.groupPrepared(windowBaseline, 'machine', focus, facts.range);
    const model = B.layoutPrepared(B.selectPrepared(candidate, baselineGroups, '', null, true), 1000);
    return clone([C.matching(facts, '', focus, false).map(task => task.row_ref), candidate.tasks.map(task => task.row_ref),
      model.rows.map(row => [row.id, !!row.baseline, row.items.map(item => (row.baseline ? item.segment : item.task).row_ref)]), model.comparisons.map(row => row.operation_ref)]);
  };
  assert.deepEqual(shown({ kind: 'machine', ref: A }), [[onA.row_ref], [onA.row_ref], [[A, false, [onA.row_ref]], [A, true, [ref(287)]]], [onA.operation_ref]],
    'Focusing M1 in the afternoon window lists only Y: X occupies M1 only outside the window');
  assert.deepEqual(shown({ kind: 'machine', ref: Bm }), [[crossing.row_ref], [crossing.row_ref], [[Bm, false, [crossing.row_ref]], [Bm, true, [ref(286)]]], [crossing.operation_ref]],
    'Focusing M2 lists only X, drawn by its in-window segment');
  assert.deepEqual(C.occupies(facts.taskIndex.get(crossing.row_ref), crossing, { kind: 'machine', ref: A }, null), true, 'In the full view the morning M1 segment counts');
  // 4) 批次视图聚焦 M1：同批两道未分段工序 onM1（13-15 在 M1）与 onM2（14-16 在 M2）时间重叠。onM2 不占用 M1，不进泳道排轨，
  //    onM1 独占一条子行，不留“重叠子行 1/2”的标签和重叠标记。
  const onM1 = { ...onA, row_ref: ref(288), task_ref: ref(288), operation_ref: ref(289), start: at(13), end: at(15) };
  const onM2 = { ...onA, row_ref: ref(290), task_ref: ref(290), operation_ref: ref(291), start: at(14), end: at(16), machine: candidateMachine(Bm), occupied_machine_refs: [Bm] };
  const batchFacts = C.prepare({ ...candidateData, gantt_graph: null, task_span: { start: at(13), end: at(16) }, tasks: [onM1, onM2] });
  const batchRows = focus => {
    const group = C.selectPrepared(C.groupPrepared(batchFacts, 'batch', focus), '', null).groups.get(onA.batch_ref);
    return C.groupRows(group, batchFacts.span.start, batchFacts.span.end, 1000);
  };
  const unfocusedBatch = batchRows(null);
  assert.deepEqual(clone(unfocusedBatch.map(row => [row.normalLaneCount, C.laneLabel(row)])), [[2, '重叠子行 1/2'], [2, '重叠子行 2/2']],
    'Without focus the two overlapping operations of one batch split into two overlap sub-rows');
  assert(unfocusedBatch.every(row => row.items.length > 0 && row.items.every(item => !('overlap' in item))),
    'Visual lane splitting must not attach fake overlap conflict flags to candidate bars');
  const focusedBatch = batchRows({ kind: 'machine', ref: A });
  assert.deepEqual(clone(focusedBatch.map(row => [row.normalLaneCount, C.laneLabel(row), row.items.map(item => [item.task.row_ref, 'overlap' in item])])),
    [[1, '新安排', [[onM1.row_ref, false]]]], 'Focusing M1 leaves the operation on M2 out of lane packing: one lane without overlap flags');
}
// 现场报工允许重叠：08-12 包裹 09-10 时，related 工艺路线入边落在最早开工、出边起于最晚完工的同一条 08-12（ActualGanttModel.anchorKeys）。
// 视口只露出 09-10 所在的泳道，或单资源只看 M2 时，这道工序仍计为可见，但端点条不在画面里，不画连向屏外的悬空边。
// 点标记的 24px 高只是点击命中框，连线端点取画布实绘菱形的上下沿（中心 mark.y + 12，上下各 7px）。
{
  const instant = PointGanttModel.instant, M1 = ref(220), M2 = ref(221);
  const task = id => ({ task: { task_ref: ref(id), source: 'internal' } });
  const plan = (start, end) => ({ key: 'plan', kind: 'plan', start: instant(at(start)), end: instant(at(end)), y: 74, height: 7 });
  const report = (key, start, end, machine = null, operator = null) => ({ key, kind: 'actual', start: instant(at(start)), end: instant(at(end)), y: 14, height: 38,
    report: { actual_machine_ref: machine, actual_operator_ref: operator } });
  const row = (id, top, group, marks) => ({ kind: 'actual', group: { id: group }, top, height: 88, item: task(id), marks });
  const res = (start, end, machine = M1, operator = ref(230), retention = 'none') => ({ start: at(start), end: at(end), machine_ref: machine, operator_ref: operator, retention_reason: retention });
  const anchors = (id, entry, exit) => ({ item: task(id), anchors: { entry, exit } });
  const laneLocationsOf = list => {
    const map = new Map();
    for (const r of list) {
      if (r.kind !== 'actual') continue;
      const rRef = r.item.task.task_ref;
      let byLane = map.get(rRef);
      if (!byLane) map.set(rRef, byLane = new Map());
      if (!byLane.has(r.group.id) || r.baseline) byLane.set(r.group.id, r);
    }
    return map;
  };
  const rows = [row(32, 0, M1, [report('outer', 8, 12, M1)]), row(31, 88, M2, [plan(6, 7)]), row(32, 176, M2, [report('inner', 9, 10, M2)]),
    row(33, 264, M2, [plan(13, 14)])];
  const taskIndex = new Map([[ref(31), anchors(31, 'plan', 'plan')], [ref(32), anchors(32, 'outer', 'outer')], [ref(33), anchors(33, 'plan', 'plan')]]);
  const model = { mode: 'machine', start: instant(at(6)), end: instant(at(14)), rows, taskIndex, laneLocations: laneLocationsOf(rows), height: 352 };
  const chain = [[31, 32], [32, 33]].map(([from, to], order) => ({ edge: { from_task_ref: ref(from), to_task_ref: ref(to), edge_type: 'process', kind: 'related' }, order }));
  const linked = { adjacency: new Map(chain.map(item => [item.edge.from_task_ref, [item]])), critical: new Set(), related: new Set([31, 32, 33].map(ref)), target: null };
  const emptyActualGraph = G.create({ state: 'unavailable', reason: null, scope: 'full_plan', nodes: [], critical_task_refs: [], critical_edges: [] });
  const draw = (value, viewport) => {
    const points = ActualGanttModel.graphLocations(value, emptyActualGraph);
    return { points, ...G.paths(linked, value, width, { left: 0, width, ...viewport }, { locationIndex: G.locationIndex(points) }) };
  };
  const whole = draw(model, { top: 0, height: model.height }), ends = whole.points.get(ref(32));
  assert.equal(ends.segments, null, 'ActualGanttModel.graphLocations explicitly marks segments: null so related edges use live whole in/out endpoints');
  assert.equal(ends.boxes.length, 2, 'Every drawn report is a box of the operation');
  assert.strictEqual(ends.in, ends.out, 'The enclosing 08-12 report holds both endpoints');
  assert.deepEqual([ends.in.start, ends.out.end, ends.in.top], [instant(at(8)), instant(at(12)), 0]);
  assert.equal(whole.paths.length, 2); assert(whole.paths.every(item => !/NaN|Infinity|undefined/.test(item.d)));
  const middleOnly = draw(model, { top: 176, height: 88 });
  assert.equal(middleOnly.relatedVisible, 1, 'The operation whose inner report is in view counts once');
  assert.equal(middleOnly.paths.length, 0, 'Edges whose endpoint report lies outside the viewport are omitted, never drawn towards it');
  const m2Rows = rows.filter(value => value.group.id === M2);
  const m2Only = draw({ ...model, rows: m2Rows, laneLocations: laneLocationsOf(m2Rows) }, { top: 0, height: model.height });
  assert.deepEqual([m2Only.points.get(ref(32)).boxes.length, m2Only.points.get(ref(32)).in, m2Only.points.get(ref(32)).out], [1, null, null]);
  assert.equal(m2Only.relatedVisible, 3);
  assert.equal(m2Only.paths.length, 0, 'Edges whose real endpoint report is filtered out are omitted, never rebound to the inner report');

  // A1 ①：原单段计划 A(M1 08-11) -> B(M1 11-13) 后补录 M1 08-10 + M2 10-12，实际甘特关键链落 M1 原计划条 11:00->11:00，
  // 绝不倒画 M2 12:00 -> M1 11:00（单筛 M2 时省略）；同时 related 工艺路线仍走实时报工 M2 10-12。
  const postRows = [
    row(51, 0, M1, [plan(8, 11), report('r1', 8, 10, M1, ref(230))]),
    row(52, 88, M1, [plan(11, 13)]),
    row(51, 176, M2, [report('r2', 10, 12, M2, ref(231))]),
    row(53, 264, M1, [plan(13, 15)]),
  ];
  const postTaskIndex = new Map([
    [ref(51), anchors(51, 'r1', 'r2')],
    [ref(52), anchors(52, 'plan', 'plan')],
    [ref(53), anchors(53, 'plan', 'plan')],
  ]);
  const postModel = { mode: 'machine', start: instant(at(8)), end: instant(at(16)), rows: postRows, taskIndex: postTaskIndex, laneLocations: laneLocationsOf(postRows), height: 352 };
  const postGraph = G.create({
    state: 'available', reason: null, scope: 'full_plan',
    nodes: [
      { task_ref: ref(51), operation_ref: ref(151), batch_id: 'B1', piece_id: null, sequence: 10, process_label: 'A', start: at(8), end: at(11), basis_kind: 'planned', reservation: res(8, 11), predecessor_operation_refs: [] },
      { task_ref: ref(52), operation_ref: ref(152), batch_id: 'B1', piece_id: null, sequence: 20, process_label: 'B', start: at(11), end: at(13), basis_kind: 'planned', reservation: res(11, 13), predecessor_operation_refs: [ref(151)] },
      { task_ref: ref(53), operation_ref: ref(153), batch_id: 'B1', piece_id: null, sequence: 30, process_label: 'C-derived', start: at(14), end: at(16), basis_kind: 'group_actual_derived', predecessor_operation_refs: [ref(152)] },
    ],
    critical_task_refs: [ref(51), ref(52), ref(53)],
    critical_edges: [
      { from_task_ref: ref(51), to_task_ref: ref(52), edge_type: 'machine' },
      { from_task_ref: ref(52), to_task_ref: ref(53), edge_type: 'process' },
    ],
  });
  const postPoints = ActualGanttModel.graphLocations(postModel, postGraph);
  assert.equal(postPoints.get(ref(51)).out.end, instant(at(12)), 'Live related anchor still uses the latest actual report on M2');
  assert.equal(postPoints.get(ref(51)).criticalOut.end, instant(at(11)), 'Planned critical anchor stays on frozen M1 plan bar 08-11');
  assert.equal(postPoints.get(ref(53)).criticalIn, null, 'group_actual_derived without matching plan bar omits critical endpoint');
  const postCritical = G.paths(G.selection(postGraph, { enabled: true }), postModel, width, { left: 0, top: 0, width, height: postModel.height }, { locationIndex: G.locationIndex(postPoints) });
  assert.equal(postCritical.paths.length, 1, 'Draws A->B on M1 plan bars and omits mismatched group_actual_derived B->C');
  const abScale = width / (postModel.end - postModel.start), abX11 = (instant(at(11)) - postModel.start) * abScale;
  assert.equal(route(postCritical.paths[0].d), 'M' + abX11 + ',81 V162', 'A->B critical edge drops straight down at 11:00 on M1 without backward detour from M2 12:00');
  const postRelated = G.paths(G.selection(postGraph, { enabled: true, targetRef: ref(51) }), postModel, width, { left: 0, top: 0, width, height: postModel.height }, { locationIndex: G.locationIndex(postPoints) });
  assert.equal(postRelated.paths.length, 2, 'Focused related route still connects live reports across A->B->C');
  const postM2Rows = postRows.filter(value => value.group.id === M2);
  const postM2Model = { ...postModel, rows: postM2Rows, laneLocations: laneLocationsOf(postM2Rows) };
  const postM2Points = ActualGanttModel.graphLocations(postM2Model, postGraph);
  assert.equal(postM2Points.get(ref(51)).criticalOut, null, 'M2-only view hides A plan bar on M1');
  assert.equal(G.paths(G.selection(postGraph, { enabled: true }), postM2Model, width, { left: 0, top: 0, width, height: postM2Model.height }, { locationIndex: G.locationIndex(postM2Points) }).paths.length, 0,
    'Filtering to M2 omits M1 planned critical edge');

  const pointRows = [row(41, 0, M1, [plan(8, 9)]), row(42, 144, M1, [{ key: 'point', kind: 'point', start: instant(at(10)), end: instant(at(10)), y: 20, height: 24 }]),
    row(43, 300, M1, [{ key: 'plan', kind: 'plan-point', start: instant(at(11)), end: instant(at(11)), y: 64, height: 24 }])];
  const pointModel = { mode: 'machine', start: instant(at(6)), end: instant(at(14)), rows: pointRows, laneLocations: laneLocationsOf(pointRows), height: 388,
    taskIndex: new Map([[ref(41), anchors(41, 'plan', 'plan')], [ref(42), anchors(42, 'point', 'point')], [ref(43), anchors(43, 'plan', 'plan')]]) };
  const pointGraph = G.create({
    state: 'available', reason: null, scope: 'full_plan',
    nodes: [
      { task_ref: ref(41), operation_ref: ref(141), batch_id: 'B1', piece_id: null, sequence: 10, process_label: 'P1', start: at(8), end: at(9), basis_kind: 'planned', reservation: res(8, 9), predecessor_operation_refs: [] },
      { task_ref: ref(42), operation_ref: ref(142), batch_id: 'B1', piece_id: null, sequence: 20, process_label: 'P2', start: at(10), end: at(10), basis_kind: 'execution_seed', entry_report_ref: 'point', exit_report_ref: 'point', predecessor_operation_refs: [ref(141)] },
      { task_ref: ref(43), operation_ref: ref(143), batch_id: 'B1', piece_id: null, sequence: 30, process_label: 'P3', start: at(11), end: at(11), basis_kind: 'planned', predecessor_operation_refs: [ref(142)] },
    ],
    critical_task_refs: [ref(41), ref(42), ref(43)],
    critical_edges: [{ from_task_ref: ref(41), to_task_ref: ref(42), edge_type: 'process' }, { from_task_ref: ref(42), to_task_ref: ref(43), edge_type: 'process' }],
  });
  const pointEdge = { edge: { from_task_ref: ref(41), to_task_ref: ref(42), edge_type: 'process', kind: 'related' }, order: 0 };
  const pointLinked = { adjacency: new Map([[ref(41), [pointEdge]]]), critical: new Set(), related: new Set([41, 42].map(ref)), target: null };
  const pointPoints = ActualGanttModel.graphLocations(pointModel, pointGraph), pointIndex = G.locationIndex(pointPoints);
  const reported = pointPoints.get(ref(42)).in, planned = pointPoints.get(ref(43)).in;
  assert.strictEqual(pointPoints.get(ref(42)).criticalIn, reported, 'Zero-duration execution_seed critical anchor binds its drawn point report diamond');
  assert.strictEqual(pointPoints.get(ref(43)).criticalIn, planned, 'Zero-duration planned critical anchor binds its drawn plan-point diamond');
  assert.equal(G.paths(G.selection(pointGraph, { enabled: true }), pointModel, width, { left: 0, top: 0, width, height: pointModel.height }, { locationIndex: pointIndex }).paths.length, 2);
  assert.deepEqual([reported.markTop, reported.markBottom, reported.y], [169, 183, 176], 'A reported point anchors on its drawn 14px diamond, not its 24px hit box');
  assert.deepEqual([planned.markTop, planned.markBottom, planned.y], [369, 383, 376], 'A planned point anchors on its drawn diamond too');
  const pointPaths = height => G.paths(pointLinked, pointModel, width, { left: 0, top: 0, width, height }, { locationIndex: pointIndex }).paths.length;
  assert.equal(pointPaths(166), 0, 'A viewport ending above the drawn diamond draws no dangling edge into the hit box margin');
  assert.equal(pointPaths(170), 1, 'Once the diamond itself enters the viewport the edge is drawn');

  // Batch 5：带冻结历史报工段的 planned 节点（在制续占 / 暂停余段），关键链段序号 0..N-1 落历史报工条，N 落计划尾段/余段条。
  {
    const wipRows = [
      row(61, 0, M1, [plan(13, 17), report('r-morning', 8, 12, M1, ref(230))]),
      row(62, 88, M1, [plan(12, 13)]),
    ];
    const wipTaskIndex = new Map([[ref(61), anchors(61, 'r-morning', 'r-morning')], [ref(62), anchors(62, 'plan', 'plan')]]);
    const wipModel = { mode: 'machine', start: instant(at(8)), end: instant(at(18)), rows: wipRows, taskIndex: wipTaskIndex, laneLocations: laneLocationsOf(wipRows), height: 176 };
    const wipGraph = G.create({
      state: 'available', reason: null, scope: 'full_plan',
      nodes: [
        {
          task_ref: ref(61), operation_ref: ref(161), batch_id: 'B1', piece_id: null, sequence: 10, process_label: '续占工序',
          start: at(13), end: at(17), basis_kind: 'planned', reservation: res(13, 17, M1, ref(230), 'wip_continuation'), predecessor_operation_refs: [],
          segments: [{ start: at(8), end: at(12), machine_ref: M1, machine_label: 'M1', operator_ref: ref(230), operator_label: 'O1', report_ref: 'r-morning' }],
        },
        { task_ref: ref(62), operation_ref: ref(162), batch_id: 'B2', piece_id: null, sequence: 10, process_label: '午休插单', start: at(12), end: at(13), basis_kind: 'planned', reservation: res(12, 13), predecessor_operation_refs: [] },
      ],
      critical_task_refs: [ref(61), ref(62)],
      critical_edges: [
        { from_task_ref: ref(61), to_task_ref: ref(62), edge_type: 'machine', from_segment: 0 },
        { from_task_ref: ref(62), to_task_ref: ref(61), edge_type: 'machine', to_segment: 1 },
      ],
    });
    const wipPoints = ActualGanttModel.graphLocations(wipModel, wipGraph);
    const p61 = wipPoints.get(ref(61));
    assert.equal(p61.criticalSplit, true, 'Planned node with frozen history segments enables criticalSplit');
    assert.equal(p61.criticalSegments.get(0).start, instant(at(8)), 'Segment 0 binds frozen history report 08-12');
    assert.equal(p61.criticalSegments.get(1).start, instant(at(13)), 'Segment 1 binds planned tail/remainder 13-17');
    assert.equal(p61.criticalIn.start, instant(at(8)), 'criticalIn anchors on first frozen history segment');
    assert.equal(p61.criticalOut.end, instant(at(17)), 'criticalOut anchors on planned tail/remainder');
    const wipPaths = G.paths(G.selection(wipGraph, { enabled: true }), wipModel, width, { left: 0, top: 0, width, height: wipModel.height }, { locationIndex: G.locationIndex(wipPoints) });
    assert.equal(wipPaths.paths.length, 2, 'Both history->lunch-insert and lunch-insert->tail critical edges render');

    // Batch 5 R3 #6：原计划 M1/O1 08-12，续占转机 M2/O2 13-15（覆盖 N=0 无历史与 N=1 有历史），尾段与关键边均落 M2 泳道；M2 缺失时不借 M1 画假边。
    const O1 = ref(230), O2 = ref(231), openMark = { key: 'r-open', kind: 'point', start: instant(at(13)), end: instant(at(13)), y: 20, height: 24, report: { actual_machine_ref: M2, actual_operator_ref: O2 } };
    const contRows = [row(63, 0, M1, [plan(8, 12), report('r-am', 8, 10, M1, O1)]), row(63, 176, M2, [openMark]), row(64, 264, M2, [plan(15, 17)])];
    const contModel = { mode: 'machine', start: instant(at(8)), end: instant(at(18)), rows: contRows, taskIndex: new Map([[ref(63), anchors(63, 'r-am', 'r-open')], [ref(64), anchors(64, 'plan', 'plan')]]), laneLocations: laneLocationsOf(contRows), height: 352 };
    const nextNode = { task_ref: ref(64), operation_ref: ref(164), batch_id: 'B1', piece_id: null, sequence: 20, process_label: '后道', start: at(15), end: at(17), basis_kind: 'planned', reservation: res(15, 17, M2, O2), predecessor_operation_refs: [ref(163)] };
    const baseTail = { task_ref: ref(63), operation_ref: ref(163), batch_id: 'B1', piece_id: null, sequence: 10, process_label: '续占', start: at(13), end: at(15), basis_kind: 'planned', reservation: res(13, 15, M2, O2, 'wip_continuation'), predecessor_operation_refs: [] };
    const x15 = (instant(at(15)) - contModel.start) * (width / (contModel.end - contModel.start));
    const n1Graph = G.create({ state: 'available', reason: null, scope: 'full_plan', critical_task_refs: [ref(63), ref(64)],
      nodes: [{ ...baseTail, segments: [{ start: at(8), end: at(10), machine_ref: M1, machine_label: 'M1', operator_ref: O1, operator_label: 'O1', report_ref: 'r-am' }] }, nextNode],
      critical_edges: [{ from_task_ref: ref(63), to_task_ref: ref(64), edge_type: 'machine', from_segment: 1 }] });
    const n1Parts = JSON.parse(JSON.stringify(ActualGanttModel.criticalParts(n1Graph.nodes.get(ref(63)))));
    assert.deepEqual(n1Parts.map(p => [p.kind, p.machine_ref, p.start, p.end]), [['report', M1, at(8), at(10)], ['planned', M2, at(13), at(15)]]);
    const n1Points = ActualGanttModel.graphLocations(contModel, n1Graph), p63 = n1Points.get(ref(63));
    assert.deepEqual([contRows[0].marks[0].start, contRows[0].marks[0].end], [instant(at(8)), instant(at(12))], '原计划对照条仍留 M1 08-12');
    assert.deepEqual([p63.criticalSegments.get(0).top, p63.criticalSegments.get(0).end], [0, instant(at(10))], 'N=1 段 0 落 M1 历史 08-10');
    assert.deepEqual([p63.criticalSegments.get(1).top, p63.criticalSegments.get(1).start, p63.criticalSegments.get(1).end], [176, instant(at(13)), instant(at(15))], 'N=1 段 1 落 M2 泳道 13-15');
    const n1Paths = G.paths(G.selection(n1Graph, { enabled: true }), contModel, width, { left: 0, top: 0, width, height: contModel.height }, { locationIndex: G.locationIndex(n1Points) });
    assert.equal(n1Paths.paths.length, 1);
    assert.equal(route(n1Paths.paths[0].d), 'M' + x15 + ',257 V338', 'N=1 尾段关键边从 M2 行底直连后道 M2 行顶');
    const n0Graph = G.create({ state: 'available', reason: null, scope: 'full_plan', critical_task_refs: [ref(63), ref(64)],
      nodes: [baseTail, nextNode], critical_edges: [{ from_task_ref: ref(63), to_task_ref: ref(64), edge_type: 'machine' }] });
    assert.deepEqual(JSON.parse(JSON.stringify(ActualGanttModel.criticalParts(n0Graph.nodes.get(ref(63))))).map(p => [p.segIndex, p.kind, p.machine_ref]), [[0, 'planned', M2]]);
    const n0Points = ActualGanttModel.graphLocations(contModel, n0Graph);
    assert.deepEqual([n0Points.get(ref(63)).criticalOut.top, n0Points.get(ref(63)).criticalOut.start, n0Points.get(ref(63)).criticalOut.end], [176, instant(at(13)), instant(at(15))]);
    const n0Paths = G.paths(G.selection(n0Graph, { enabled: true }), contModel, width, { left: 0, top: 0, width, height: contModel.height }, { locationIndex: G.locationIndex(n0Points) });
    assert.equal(n0Paths.paths.length, 1);
    assert.equal(route(n0Paths.paths[0].d), 'M' + x15 + ',257 V338', 'N=0 单尾段无 from_segment 亦精确落 M2 泳道 15:00');
    const noM2Rows = [contRows[0], contRows[2]];
    assert.equal(ActualGanttModel.graphLocations({ ...contModel, rows: noM2Rows, laneLocations: laneLocationsOf(noM2Rows) }, n0Graph).get(ref(63)).criticalOut, null, 'M2 报工撤销后不借 M1 原计划行画假边');
  }
}

// A short/zero time gap must not invent a backward loop. Only a genuinely reversed dependency may run left.
function connector({ gap, fromTop = 0, toTop = 56, candidate = false, point = false }) {
  const end = 200, next = end + gap, height = 56;
  const source = { task_ref: ref(801), row_ref: ref(801) }, target = { task_ref: ref(802), row_ref: ref(802) };
  const sourceItem = { task: source, start: point ? end : 100, end, entry: true, exit: true }, targetItem = { task: target, start: next, end: next + 100, entry: true, exit: true };
  const rows = fromTop === toTop ? [{ top: fromTop, height, items: [sourceItem, targetItem] }]
    : [{ top: fromTop, height, point, items: [sourceItem] }, { top: toTop, height, items: [targetItem] }];
  const model = { start: 0, end: 500, rows, height: Math.max(fromTop, toTop) + height };
  const refs = new Set([source.task_ref, target.task_ref]);
  const edge = { from_task_ref: source.task_ref, to_task_ref: target.task_ref };
  const adjacency = new Map([[source.task_ref, [{ edge, order: 0 }]]]);
  return G.paths({ adjacency, critical: refs, related: refs },
    model, 500, { left: 0, top: 0, width: 500, height: model.height }, { locationIndex: G.locationIndex(G.locations(model, { candidate })) }).paths[0].d;
}
function route(path) { return path.split(' M')[0]; }
function horizontalSteps(path) {
  const start = /^M([^,]+),/.exec(route(path)), values = [Number(start[1])];
  for (const match of route(path).matchAll(/ H(-?[\d.]+)/g)) values.push(Number(match[1]));
  return values;
}
for (const candidate of [false, true]) {
  const height = 56;
  for (const gap of [0, 0.25, 8, 30]) for (const [fromTop, toTop] of [[0, 0], [0, height], [height, 0]]) {
    const path = connector({ gap, fromTop, toTop, candidate }), xs = horizontalSteps(path);
    assert(xs.every((value, i) => i === 0 || value >= xs[i - 1]), 'Forward dependencies must never backtrack horizontally: ' + path);
    if (fromTop === toTop) assert(!route(path).includes(' V'), 'One-row connectors stay at the shared seam');
    else if (gap === 0) assert(!route(path).includes(' H'), 'Equal-time handoffs connect vertically without a loop');
  }
  const down = connector({ gap: 0, toTop: height, candidate }), up = connector({ gap: 0, fromTop: height, toTop: 0, candidate });
  const lower = 47;
  assert.equal(route(down), 'M200,' + lower + ' V' + (height + 7), 'Downward links leave and enter the bar edges');
  assert.equal(route(up), 'M200,' + (height + 7) + ' V' + lower, 'Upward links leave and enter the bar edges');
  assert(down.endsWith(' L202.5,' + (height + 3)), 'Downward arrow points down');
  assert(up.endsWith(' L202.5,' + (lower + 4)), 'Upward arrow points up');
  const reversed = horizontalSteps(connector({ gap: -30, toTop: height, candidate }));
  assert(reversed.some((value, i) => i > 0 && value < reversed[i - 1]), 'Actual reversed timing remains visible');
  assert.equal(route(connector({ gap: 0, toTop: height, candidate, point: true })),
    'M200,34 V' + (height + 7), 'Zero-hour handoffs use the diamond edge');
}

// 连线端点可见与画布绘条同一几何：纵向按条的实际上下沿（markTop / markBottom），不按泳道上下界；横向区间条按绘制像素区间
// （GanttPresentation.isBarPaintedInViewport / visiblePaintedItems），条恰好止于视口左界或始于视口右界时画布不绘它，也不画连向它的悬空线。
{
  const source = { task_ref: ref(951) }, target = { task_ref: ref(952) }, linked = new Set([source.task_ref, target.task_ref]);
  const active = { adjacency: new Map([[source.task_ref, [{ edge: { from_task_ref: source.task_ref, to_task_ref: target.task_ref }, order: 0 }]]]),
    critical: linked, related: linked };
  const drawn = (rows, viewport) => {
    const model = { start: 0, end: 500, rows, height: Math.max(...rows.map(row => row.top + row.height)) };
    return G.paths(active, model, 500, viewport, { locationIndex: G.locationIndex(G.locations(model)) });
  };
  // 整道条两端都在自己（SegmentLaneModel.bars 的 entry / exit）。
  const whole = (task, start, end) => ({ task, start, end, entry: true, exit: true });
  const stacked = [{ top: 0, height: 56, items: [whole(source, 100, 200)] },
    { top: 392, height: 56, items: [whole(target, 200, 300)] }];
  const lower = G.locations({ rows: stacked }).get(target.task_ref).in;
  assert.deepEqual([lower.top, lower.markTop, lower.markBottom], [392, 399, 439], 'The lower lane starts at 392 and draws its bar over 399..439');
  const tall = { left: 0, width: 500 };
  const belowBar = drawn(stacked, { ...tall, top: 0, height: 397 });
  assert.equal(belowBar.paths.length, 0, 'A viewport ending at 397 shows the lane but not its bar, so no connector dangles towards it');
  assert.equal(belowBar.relatedVisible, 1, 'Only the operation whose bar is drawn counts as visible');
  assert.equal(drawn(stacked, { ...tall, top: 0, height: 400 }).paths.length, 1, 'Once the bar edge at 399 is in view the connector is drawn');
  assert.equal(drawn(stacked, { ...tall, top: 47, height: 400 }).paths.length, 0, 'A bar scrolled out at its bottom edge 47 no longer anchors a connector');
  assert.equal(drawn(stacked, { ...tall, top: 46, height: 400 }).paths.length, 1);
  const seam = [{ top: 0, height: 56, items: [whole(source, 100, 200), whole(target, 200, 300)] }];
  const band = { top: 0, height: 56 };
  assert.equal(drawn(seam, { ...band, left: 200, width: 300 }).paths.length, 0, 'A predecessor ending exactly at the left edge is not drawn and anchors no connector');
  assert.equal(drawn(seam, { ...band, left: 199, width: 301 }).paths.length, 1);
  assert.equal(drawn(seam, { ...band, left: 0, width: 200 }).paths.length, 0, 'A successor starting exactly at the right edge is not drawn and receives no connector');
  assert.equal(drawn(seam, { ...band, left: 0, width: 201 }).paths.length, 1);
  assert.deepEqual(clone(drawn(seam, { ...band, left: 0, width: 0 })), { paths: [], criticalVisible: 0, relatedVisible: 0, focused: false }, 'An empty viewport draws nothing');
}

// Shared presentation groups calendar dates without collapsing the overnight interval.
const P = GanttPresentation, start = Date.parse('2026-10-12T08:00:00Z'), end = Date.parse('2026-10-13T12:00:00Z');
const axis = P.axis({ start, end, width: 840, left: 0, viewport: 840 });
// Legal microsecond intervals must keep positive duration instead of collapsing into zero-hour points.
const epoch = PointGanttModel.instant;
const microStart = epoch('2026-10-12T08:00:00.000001'), microEnd = epoch('2026-10-12T08:00:00.000002');
assert(microEnd > microStart, 'Distinct microseconds in the same millisecond retain their order');
const crossSecond = epoch('2026-10-12T08:00:01') - epoch('2026-10-12T08:00:00.999999');
assert(crossSecond > 0 && crossSecond < .002, 'The fractional milliseconds are added once across a second boundary');
const microAxis = P.axis({ start: microStart, end: microEnd, width: 640 });
assert(microAxis.bands.length > 0 && microAxis.bands.every(band => Number.isFinite(band.x) && Number.isFinite(band.width)), 'Short positive spans keep finite shared-axis coordinates');
assert.deepEqual(Array.from(axis.bands, band => band.label), ['10-12 周一', '10-13 周二']);
assert.equal(axis.bands[1].x, 480, 'Midnight remains sixteen real hours after the range start');
const dayMs = 86400000;
const daily = P.axis({ start, end: start + dayMs * 24, width: 24 * 62 });
assert.equal(daily.bands[1].label, '10-13');
assert.equal(daily.bands[1].title, '10-13 周二');
assert.equal(daily.bands.at(-1).label, '', '零碎末格不露出半个日期');
assert(daily.ticks.some(t => t.showLabel), '缩写后仍显示中间刻度');
const partialAxis = P.axis({ start, end, width: 840, left: 465, viewport: 180 });
assert.equal(partialAxis.bands[0].label, '');
assert.equal(partialAxis.bands[1].x, 480);
assert.deepEqual(Array.from(partialAxis.ticks.filter(t => t.showLabel), t => t.x), [480], '局部视口仅显示落入范围的 00:00 刻度（非空数组断言）');
// 月级视图步长 >= 28 天时下层显示 MM-DD 避免与上层「YYYY年M月」重复；日级视图步长 = 1 天时下层显示 HH:MM 避免与上层日期重复。
const monthAxis = P.axis({ start: Date.parse('2026-09-01T00:00:00Z'), end: Date.parse('2026-12-01T00:00:00Z'), width: 900 });
assert(monthAxis.bands.length > 0 && monthAxis.bands[0].label === '2026年9月');
assert(monthAxis.ticks.filter(t => t.showLabel).length > 0 && monthAxis.ticks.filter(t => t.showLabel).every(t => /^\d{2}-\d{2}$/.test(t.label)), '月级长跨度下层刻度写月日，不与上层年月重复');
const oneDayStepAxis = P.axis({ start: Date.parse('2026-09-07T00:00:00Z'), end: Date.parse('2026-09-12T00:00:00Z'), width: 5 * 140 });
assert(oneDayStepAxis.bands[0].label.startsWith('09-07'));
assert(oneDayStepAxis.ticks.filter(t => t.showLabel).length > 0 && oneDayStepAxis.ticks.filter(t => t.showLabel).every(t => /^\d{2}:\d{2}$/.test(t.label)), '日级单天步长下层刻度写时分，不与上层日期重复');
// A-05: 日级视图下 2 天步长（80px/天）与 7 天步长（56px/天）上层已按日分格，下层均写 HH:MM 不重复日期。
const twoDayStart = Date.parse('2026-09-07T00:00:00Z'), twoDayEnd = twoDayStart + 10 * dayMs;
assert.equal(PlanGanttModel.tickStep(twoDayStart, twoDayEnd, 10 * 80), 2 * dayMs, 'A-05: 80px/天命中 2 天步长');
const twoDayStepAxis = P.axis({ start: twoDayStart, end: twoDayEnd, width: 10 * 80 });
assert(twoDayStepAxis.bands[0].label.startsWith('09-07'), 'A-05: 2 天步长上层为日级分格');
assert(twoDayStepAxis.ticks.filter(t => t.showLabel).length > 0 && twoDayStepAxis.ticks.filter(t => t.showLabel).every(t => /^\d{2}:\d{2}$/.test(t.label)), 'A-05: 日级 2 天步长下层写 HH:MM，不与上层日期重复');
const sevenDayEnd = twoDayStart + 20 * dayMs;
assert.equal(PlanGanttModel.tickStep(twoDayStart, sevenDayEnd, 20 * 56), 7 * dayMs, 'A-05: 56px/天命中 7 天步长');
const sevenDayStepAxis = P.axis({ start: twoDayStart, end: sevenDayEnd, width: 20 * 56 });
assert(sevenDayStepAxis.bands[0].label.startsWith('09-07'), 'A-05: 7 天步长上层为日级分格');
assert(sevenDayStepAxis.ticks.filter(t => t.showLabel).length > 0 && sevenDayStepAxis.ticks.filter(t => t.showLabel).every(t => /^\d{2}:\d{2}$/.test(t.label)), 'A-05: 日级 7 天步长下层写 HH:MM，不与上层日期重复');
assert(axis.ticks.every(tick => /^\d{2}:\d{2}$/.test(tick.label)), 'Normal zoom omits seconds');
assert(P.axis({ start, end: start + 10000, width: 840 }).ticks.every(tick => /^\d{2}:\d{2}:\d{2}$/.test(tick.label)), 'Second-level zoom retains seconds');
assert.equal(P.taskLines({ sequence: 20, process: '车削', batch: 'B1', piece: '分件 A', resource: 'M1' }, 'machine', 50).primary, '车削');
assert.equal(P.taskLines({ sequence: 20, process: '车削', batch: 'B1', piece: '分件 A', resource: 'M1 / 张三' }, 'batch', 150).secondary, 'M1 / 张三 · 分件 A');
assert.equal(P.taskLines({ sequence: 20, process: '车削', batch: 'B1', piece: '分件 A', resource: '张三' }, 'machine', 150).secondary, 'B1 · 张三 · 分件 A',
  'Resource lanes show the batch, the other resource dimension and the piece');
const laneNames = { machine: 'M1', operator: '张三' };
assert.deepEqual(['machine', 'operator', 'batch'].map(mode => P.laneResource(mode, kind => laneNames[kind])), ['张三', 'M1', 'M1 / 张三'],
  'Each lane names the resource dimension it does not group by');
const changed = candidateLayout(candidateData, 'machine', '', width, new Set([tasks[3].operation_ref]));
assert.deepEqual(Array.from(changed.tasks, task => task.row_ref), [tasks[3].task_ref]);
assert.equal(changed.start, candidateLayout(candidateData, 'machine', '', width).start, 'Changed-only filtering preserves the full time range');

// Width changes consume prepared ordinary lanes and sort point inputs only once.
context.__normalSorts = 0; context.__baselineSorts = 0; context.__pointSorts = 0;
vm.runInContext(`const originalSort = Array.prototype.sort; Array.prototype.sort = function (compare) {
  const item = this[0], task = item && (item.task || item.segment);
  if (task) {
    if (__wbRuntime.getModule('PointContract.js').isPoint(task)) __pointSorts++;
    else if (item.segment) __baselineSorts++;
    else __normalSorts++;
  }
  return originalSort.call(this, compare);
};`, context);
const pointTask = { ...candidateData.tasks[2], row_ref: ref(900), task_ref: ref(900), operation_ref: ref(901),
  start: '2026-10-12T10:05:00', end: '2026-10-12T10:05:00' };
const candidateFacts = RunCandidateModel.prepare({ ...candidateData, tasks: [...candidateData.tasks, pointTask] });
const candidateGroups = RunCandidateModel.groupPrepared(candidateFacts, 'machine', null);
const preparedCandidate = RunCandidateModel.selectPrepared(candidateGroups, '', null);
// 原安排段按后端真实形状（core/services/workbench/facts/candidate_baseline.py 的 segment）：区间、资源、来源与实占，点事件另带点标记；
// 没有候选独有的字段（保留原因、缺口列表、批次标签等）。这里的工序都是本厂设备、无人员、无实绩分段。
const baselineSegment = (task, rowRef, start, end) => ({ row_ref: rowRef, start, end,
  ...(start === end ? { event_kind: 'point', duration_seconds: 0, occupies_resources: false } : {}),
  elapsed_hours: (Date.parse(end) - Date.parse(start)) / 3600000, machine: task.machine, operator: null, source: 'internal', supplier: null,
  effective_processing_hours: null, occupied_machine_refs: start === end ? [] : [task.machine.ref], occupied_operator_refs: [], occupied_segments: [] });
// 比较行按后端真实三层（core/models/workbench_run_baseline.py 的 RunBaselineComparison.to_dict）：外层是工序标签、状态、差异与缺口，两侧段另放。
// 每道工序最多一段原安排（UNIQUE(candidate_ref, operation_ref)）：三段分属三道候选里没有的工序（本次范围外批次 B3），所以是“仅原安排”；
// 原安排落在候选任务所在的同一台设备上。
const baseline = { comparisons: [
  [candidateData.tasks[2], ref(905), 10, ref(902), at(0), at(0)],
  [pointTask, ref(906), 20, ref(903), '2026-10-12T00:05:00', '2026-10-12T00:05:00'],
  [candidateData.tasks[3], ref(907), 30, ref(904), at(1), at(2)]
].map(([task, operationRef, sequence, rowRef, start, end]) => ({ operation_ref: operationRef, row_ref: null, batch_ref: ref(302), batch_label: 'B3', piece_id: null,
  sequence, process_label: 'outside-' + sequence, data_gaps: [], status: 'baseline_only', comparison_available: false,
  delta: { start_hours: null, end_hours: null, elapsed_hours: null, machine_changed: null, operator_changed: null, supplier_changed: null, effective_processing_hours: null },
  candidate: null, baseline_segment: baselineSegment(task, rowRef, start, end) })) };
const baselineGroups = RunBaselineModel.groupPrepared(RunBaselineModel.prepare(baseline), 'machine', null, preparedCandidate.range);
const prepared = RunBaselineModel.selectPrepared(preparedCandidate, baselineGroups, '', null, true);
const sorts = [context.__normalSorts, context.__baselineSorts, context.__pointSorts], pointCalls = [], layoutTracks = PointGanttModel.layoutTracks;
PointGanttModel.layoutTracks = (...args) => { pointCalls.push({ start: args[1], end: args[2], width: args[3] }); return layoutTracks(...args); };
const compact = RunBaselineModel.layoutPrepared(prepared, 640), wide = RunBaselineModel.layoutPrepared(prepared, 10000);
assert.deepEqual([context.__normalSorts, context.__baselineSorts, context.__pointSorts], sorts);
assert.equal(pointCalls.length, 4, 'Each final width lays out current and baseline points once');
assert(pointCalls.every(call => call.start === prepared.start && call.end === prepared.end));
assert(compact.rows.filter(row => row.point).length > wide.rows.filter(row => row.point).length);
const compactNormal = compact.rows.filter(row => !row.point && !row.baseline);
const wideNormal = wide.rows.filter(row => !row.point && !row.baseline);
assert(compactNormal.length > 0 && compactNormal.every(row => row.items.every(item => !('overlap' in item))));
assert.deepEqual(clone(compactNormal.map(row => [row.normalLaneCount, row.lane, row.items.map(item => [item.task.row_ref, item.start, item.end])])),
  clone(wideNormal.map(row => [row.normalLaneCount, row.lane, row.items.map(item => [item.task.row_ref, item.start, item.end])])));
const planFacts = preparePlan(data);
const preparedPlan = PlanGanttModel.selectPrepared(PlanGanttModel.groupPrepared(planFacts, 'machine'), 'piece-b', false, true, planFacts, PlanGanttModel.groupBaseline(planFacts, 'machine')), planSorts = [context.__normalSorts, context.__pointSorts];
const hiddenLanes = PlanGanttModel.layoutPrepared(preparedPlan, 640), hiddenWide = PlanGanttModel.layoutPrepared(preparedPlan, 10000);
assert.deepEqual([context.__normalSorts, context.__pointSorts], planSorts);
const shown = hiddenLanes.rows.find(row => !row.before && !row.point);
assert.equal(shown.track, 1); assert.equal(shown.subrow, 2); assert.equal(shown.trackCount, 2, 'Filtering keeps the full plan lane ordinals');
assert.deepEqual(clone(hiddenWide.rows.map(row => [row.key, row.track, row.trackCount, row.subrow])), clone(hiddenLanes.rows.map(row => [row.key, row.track, row.trackCount, row.subrow])));
PointGanttModel.layoutTracks = layoutTracks;
vm.runInContext('Array.prototype.sort = originalSort;', context);

// 跨机两段实绩工序 B1：08:00-09:30 在 Machine 1、09:30-11:00 在 Machine 2，两段都是 Operator 1；读取范围 09:30-10:30 只覆盖第二段。
// 显式日期窗定轴：时间轴就是 09:30-10:30，窗外的第一段不上轴（不占泳道、不进定位表），跨右界的第二段裁到窗内绘制，悬浮与读屏仍写真实起止。
// 计划分析页点 Machine 2 或 Operator 1 的负荷行：跳到甘特时带上任务、资源、按资源类别的分组轴和读取范围内那一段的段序号，
// 甘特高亮这一段；普通入口选中第二段再换分组轴，页面快照重进后精确恢复这一段与分组轴。
// 整条链走真实的 PlanWorkspace、PlanDetailsUI、PlanGantt 与 SegmentLaneModel（完整运行时 tests/_support/gantt_current_runtime.cjs）。
async function narrowWindowResourceJump(h, assert) {
  const PlanWorkspace = h.module('PlanWorkspace.jsx').default, M = h.module('PlanGanttModel.js'), L = h.module('SegmentLaneModel.js');
  const SessionQuery = h.module('shared/session/query.js'), PageContext = h.module('WorkbenchPageContext.jsx');
  const data = h.fixture(), [split, whole] = data.tasks, planRef = data.plan.plan_ref;
  const m1 = h.reference(200), o1 = h.reference(201), m2 = h.reference(202), at = clock => '2026-05-11T' + clock;
  const segment = (start, end, machine, label) => ({ start: at(start), end: at(end), machine: { ref: machine, label }, operator: { ref: o1, label: 'Operator 1' } });
  Object.assign(split, { start: at('08:00:00'), end: at('11:00:00'),
    occupied_segments: [segment('08:00:00', '09:30:00', m1, 'Machine 1'), segment('09:30:00', '11:00:00', m2, 'Machine 2')] });
  Object.assign(whole, { start: at('09:30:00'), end: at('10:30:00') });
  data.resources.push({ ref: m2, label: 'Machine 2', business_code: 'M2' });
  const range = { range_start: at('09:30:00'), range_end: at('10:30:00') };
  Object.assign(data.plan, { display_name: 'Formal plan 5', is_current_official: true });
  Object.assign(data.scope, range); Object.assign(data.time_scope, range);
  data.plan_span = { start: at('08:00:00'), end: at('11:00:00') };
  // 负荷投影按实占段拆分：窗口内 Machine 1 只有 B 工序，Machine 2 只有 B1 的第二段，Operator 1 有 B1 的第二段与 B。
  const load = (kind, resourceRef, label, taskRefs) => ({ kind, resource_ref: resourceRef, label, state: 'available', operation_count: taskRefs.length,
    capacity_basis: 'shift_calendar', available_hours: 1, available_occupied_hours: 1, utilization: 1, arranged_hours: 1, occupied_hours: 1,
    overlap_hours: 0, excess_arranged_hours: 0, outside_available_hours: 0, capacity_shortfall_hours: 0, capacity_insufficient: false,
    metric_version: 'decision-resource-v4', available_overlap_hours: 0, has_overlap: false, conflict_segments: [],
    outside_calendar_basis: 'reservation_span_outside_work_calendar', conflict_basis: 'work_calendar_reservation_overlap', issues: [],
    task_refs: taskRefs, segments: [{ ...range, concurrent_operations: 1 }] });
  data.projections.occupancy = { state: 'available', plan_ref: planRef, basis: 'selected_plan_only', time_scope: data.time_scope, issues: [], resources: [
    load('machine', m1, 'Machine 1', [whole.task_ref]), load('machine', m2, 'Machine 2', [split.task_ref]), load('operator', o1, 'Operator 1', [split.task_ref, whole.task_ref])] };
  // 资源班表投影与负荷投影的资源集合一致，但班表行自身不带 task_refs。
  const cal = (kind, resourceRef, label) => ({ kind, resource_ref: resourceRef, label, state: 'available',
    basis: kind === 'machine' ? 'global_calendar_machine_availability' : 'personal_or_operator_shift_calendar',
    available_hours: 1, normal_effective_hours: 1, urgent_effective_hours: 1,
    windows: [{ start: range.range_start, end: range.range_end, allow_normal: true, allow_urgent: true, efficiency: 1 }],
    downtime_windows: [], issues: [] });
  data.projections.calendar = { state: 'available', plan_ref: planRef, time_scope: data.time_scope, global: { state: 'available', issues: [] },
    resources: [cal('machine', m1, 'Machine 1'), cal('machine', m2, 'Machine 2'), cal('operator', o1, 'Operator 1')], issues: [], windows_complete: true };

  // 模型：时间轴锁定在读取范围上；设备维度下 B1 窗外的第一段不上轴，第二段落在 Machine 2，这一段与整道身份都落在它上面。
  const facts = M.combinePrepared(M.prepareTasks(data), M.prepareBaseline(data, M.prepareTasks(data)), M.prepareOccupancy(data, null));
  const layout = M.layoutPrepared(M.selectPrepared(M.groupPrepared(facts, 'machine')), 1000);
  const laneOf = key => layout.rows[layout.barLocations.get(key).row].id;
  assert.deepEqual([layout.start, layout.end], [facts.scope.start, facts.scope.end], 'The axis is exactly the explicit window, not the 08:00-11:00 plan span');
  assert.equal(layout.barLocations.has(L.barKey(split.task_ref, 0)), false, 'The out-of-window first segment is not on the axis');
  assert.deepEqual([laneOf(L.barKey(split.task_ref, 1)), laneOf(L.barKey(split.task_ref, null))], [m2, m2]);
  assert.deepEqual(layout.rows.map(row => [row.id, row.taskCount]), [[m2, 1], [m1, 1]], 'Machine 2 carries only B1 segment 2; Machine 1 only B, no empty lane for the outside segment');
  const clipped = layout.barLocations.get(L.barKey(split.task_ref, 1)).item;
  assert.deepEqual([clipped.start, clipped.end, clipped.seg.end], [facts.scope.start, facts.scope.end, at('11:00:00')],
    'The crossing segment draws clipped to the window while its own segment keeps the real 11:00 end');
  // 同一人员上的两段：读取范围内的第二段优先，不取这名人员的第一段；范围内没有这台资源的段时取它的第一段。取段读甘特事实
  // 已解析的实占段（SegmentLaneModel.parse 的结果），不再解析一遍时间。
  const parsed = task => facts.taskIndex.get(task.task_ref).segments;
  assert.deepEqual([L.resourceSegment(parsed(split), 'operator', o1, facts.scope), L.resourceSegment(parsed(split), 'machine', m1, facts.scope),
    L.resourceSegment(parsed(split), 'machine', h.reference(299), facts.scope), L.resourceSegment(parsed(whole), 'machine', m1, facts.scope)], [1, 0, null, null]);

  const result = { data, meta: { as_of: at('12:00:00'), snapshot_ref: 'narrow-read' }, warnings: [] };
  const oldQuery = SessionQuery.useQuery, oldSnapshot = PageContext.useSnapshot, navigated = [], remembered = [], trialCalls = [];
  const click = node => node.props.onClick({ currentTarget: {}, preventDefault() {} });
  const openGantt = async context => {
    const mounted = h.mount(PlanWorkspace, { view: 'gantt', initialContext: context, onNavigate() {}, renderTrial: value => { trialCalls.push(value); return null; } });
    await mounted.settle();
    return mounted;
  };
  // B1 的甘特条：[段序号, 是否高亮, 所在泳道]，段序号读条的说明（第 n / 2 段实占），泳道名取资源标签说明的第一项。
  const splitBars = mounted => mounted.nodes.filter(node => String(node.props.className).startsWith('plan-lane')).flatMap(lane => {
    const label = h.walk(lane).find(node => node.props.className === 'plan-resource').props.title.split(' · ')[0];
    return h.walk(lane).filter(node => node.type === 'button' && node.props['data-plan-task'] === split.task_ref)
      .map(bar => [bar.props.title.includes('第 2 / 2 段实占：') ? 2 : 1, bar.props['aria-pressed'], label]);
  });
  const axis = mounted => mounted.nodes.find(node => node.props['data-plan-scroll']).props['aria-label'];
  try {
    SessionQuery.useQuery = (_read, dependencies) => {
      const value = dependencies[0] === planRef ? result : { data: { plans: [data.plan], page: { has_more: false } }, warnings: [] };
      return { loading: false, error: null, reload() {}, result: value, shown: value };
    };
    PageContext.useSnapshot = (value, ready) => { if (ready) remembered.push(JSON.parse(JSON.stringify(value))); };
    const analysis = h.render(PlanWorkspace, { view: 'analysis', initialContext: { plan_ref: planRef, ...range, projection_tab: 'load', projection_page: 0 },
      onNavigate: (target, context) => navigated.push({ target, context }), renderTrial: () => null });
    for (const label of ['Machine 2', 'Operator 1']) click(h.walk(analysis).find(node => node.type === 'button' && h.text(node) === label));
    assert.deepEqual(navigated.map(entry => entry.target), ['gantt', 'gantt']);
    const [machineJump, operatorJump] = navigated.map(entry => entry.context);
    const jumpKeys = ['selected_task_ref', 'selected_task_side', 'gantt_mode', 'resource_kind', 'resource_ref', 'selected_segment_index'];
    assert.deepEqual(jumpKeys.map(key => machineJump[key]), [split.task_ref, 'current', 'machine', 'machine', m2, 1],
      'The machine load row opens the gantt on its first task in the window with its segment on that machine');
    assert.deepEqual(jumpKeys.map(key => operatorJump[key]), [split.task_ref, 'current', 'operator', 'operator', o1, 1],
      'The operator load row picks the in-window second segment, not the out-of-window first segment on the same operator');
    // MAJOR-5：「资源班表」页签点击设备与人员同样通过 effectivePrepared.occupancy 唯一任务成员事实源跳转甘特。
    const calendarAnalysis = h.render(PlanWorkspace, { view: 'analysis', initialContext: { plan_ref: planRef, ...range, projection_tab: 'calendar', projection_page: 0 },
      onNavigate: (target, context) => navigated.push({ target, context }), renderTrial: () => null });
    assert(h.walk(calendarAnalysis).some(node => node.type === 'table' && node.props['aria-label'] === '资源班表列表'));
    for (const label of ['Machine 2', 'Operator 1']) click(h.walk(calendarAnalysis).find(node => node.type === 'button' && h.text(node) === label));
    assert.deepEqual(navigated.slice(2).map(entry => entry.target), ['gantt', 'gantt']);
    const [calMachineJump, calOperatorJump] = navigated.slice(2).map(entry => entry.context);
    assert.deepEqual(jumpKeys.map(key => calMachineJump[key]), [split.task_ref, 'current', 'machine', 'machine', m2, 1],
      'The machine calendar row opens the gantt on its first task in the window with its segment on that machine');
    assert.deepEqual(jumpKeys.map(key => calOperatorJump[key]), [split.task_ref, 'current', 'operator', 'operator', o1, 1],
      'The operator calendar row opens the gantt on the in-window second segment');

    const gantt = await openGantt(machineJump);
    assert.equal(axis(gantt), '设备甘特时间轴');
    assert.deepEqual(splitBars(gantt), [[2, true, 'Machine 2']], 'Only the in-window second segment on Machine 2 is drawn, and it is highlighted');
    const secondBar = gantt.nodes.find(node => node.type === 'button' && node.props['data-plan-task'] === split.task_ref);
    // 视口宽 830px（1000 减资源列 170）就是整个日期窗：裁剪后的条铺满窗宽，两端各留 2px 条隙；悬浮与读屏仍写真实的 11:00 结束。
    assert.deepEqual([secondBar.props.style.left, secondBar.props.style.width, secondBar.props.title.includes('11:00')], [2, 826, true],
      'The clipped bar spans the whole window while its title keeps the real end time');
    // 负荷行带来的资源只用于选段与分组轴：正式计划页的试调入口照旧只拿读取时间窗，不额外制造设备筛选。
    assert(trialCalls.length > 0 && trialCalls.every(call => call.resourceFocus === undefined && JSON.stringify(Object.keys(call.scope)) === JSON.stringify(['range_start', 'range_end'])),
      'The formal plan trial entry carries only the read window, not the load row resource');
    const locateButton = () => gantt.nodes.find(node => node.props['aria-label'] === '定位选中任务');
    assert(!locateButton().props.disabled);
    // 详情面板的资源总负荷列 B1 在读取范围内实际占用的资源：第二段的 Machine 2 与 Operator 1，不列只在范围外第一段用到的 Machine 1。
    const loadSection = gantt.nodes.find(node => node.type === 'details' && h.walk(node).some(child => child.type === 'summary' && h.text(child) === '资源总负荷'));
    assert.equal(JSON.stringify(h.walk(loadSection).filter(node => node.type === 'strong').map(node => h.text(node))), JSON.stringify(['Machine 2', 'Operator 1']),
      'The detail lists the resources B1 occupies inside the window');
    // 放大后时间轴比视口宽（真实的横向溢出），定位把裁到窗内的 09:30-10:30 这一段滚进视口，滚动量在溢出范围之内。
    click(gantt.nodes.find(node => node.props['aria-label'] === '放大时间轴')); await gantt.settle();
    click(locateButton()); await gantt.settle();
    const board = gantt.nodes.find(node => node.props['data-plan-scroll']).dom;
    const overflow = gantt.nodes.find(node => node.props.className === 'plan-board-inner').props.style.width - board.clientWidth;
    assert(overflow > 0 && board.scrollLeft > 0 && board.scrollLeft <= overflow,
      'Locating at 2x zoom scrolls the clipped segment into view within the real horizontal overflow: ' + board.scrollLeft + ' / ' + overflow);
    assert.deepEqual(['selected_task_ref', 'selected_segment_index', 'gantt_mode'].map(key => remembered.at(-1)[key]), [split.task_ref, 1, 'machine'],
      'The gantt snapshot keeps the exact segment and the grouping axis so Back lands on the same segment');
    gantt.unmount();

    const operatorGantt = await openGantt(operatorJump);
    assert.equal(axis(operatorGantt), '人员甘特时间轴');
    assert.deepEqual(splitBars(operatorGantt), [[2, true, 'Operator 1']],
      'On the shared operator lane only the in-window second segment is drawn and highlighted');
    operatorGantt.unmount();

    // 普通入口：选中 Machine 2 上的第二段，再把分组轴换成人员；页面快照记下精确段号与分组轴，重进后两者都恢复。
    const plain = await openGantt({ plan_ref: planRef, ...range });
    assert.equal(axis(plain), '设备甘特时间轴');
    click(plain.nodes.find(node => node.type === 'button' && node.props['data-plan-task'] === split.task_ref && node.props.title.includes('第 2 / 2 段实占：')));
    await plain.settle();
    const grouping = plain.nodes.find(node => node.props.role === 'group' && node.props['aria-label'] === '甘特分组');
    click(h.walk(grouping).find(node => node.type === 'button' && h.text(node) === '人员')); await plain.settle();
    assert.equal(axis(plain), '人员甘特时间轴');
    const snapshot = remembered.at(-1);
    assert.deepEqual(['selected_task_ref', 'selected_task_side', 'selected_segment_index', 'gantt_mode'].map(key => snapshot[key]), [split.task_ref, 'current', 1, 'operator']);
    plain.unmount();
    const restored = await openGantt(snapshot);
    assert.equal(axis(restored), '人员甘特时间轴', 'The remembered grouping axis comes back');
    assert.deepEqual(splitBars(restored), [[2, true, 'Operator 1']], 'The remembered second segment comes back exactly');
    restored.unmount();
  } finally {
    SessionQuery.useQuery = oldQuery; PageContext.useSnapshot = oldSnapshot;
  }
  return { narrow_window_resource_jump: true };
}
const narrowJump = spawnNodeSync([path.join(__dirname, '../_support/gantt_current_runtime.cjs')], {
  cwd: root, timeout: 30000, input: JSON.stringify({ root, program: `return (${narrowWindowResourceJump.toString()})(h, assert);` })
}, 'Narrow window resource jump contract');
assert.deepEqual(JSON.parse(narrowJump.stdout).result, { narrow_window_resource_jump: true });
// A3：同一正式版里同一台设备，保留安排记建稿名、新槽记保存名；名称目录（plan/projection.resource_directory）同一资源只留第一条名称。
// 点开哪一道，正式工序详情的「设备」都和这道甘特条悬浮里写的设备名相同，都是这道安排自己冻结的名称，不按目录写成建稿名。
async function frozenNameDetailMatchesBar(h, assert) {
  const PlanWorkspace = h.module('PlanWorkspace.jsx').default;
  const SessionQuery = h.module('shared/session/query.js'), PageContext = h.module('WorkbenchPageContext.jsx');
  const data = h.fixture(), [kept, slot] = data.tasks, planRef = data.plan.plan_ref;
  data.resources[0].label = '建稿名车床'; kept.machine_label = '建稿名车床'; slot.machine_label = '保存名车床';
  const result = { data, meta: { as_of: '2026-05-11T12:00:00', snapshot_ref: 'frozen-name-read' }, warnings: [] };
  const oldQuery = SessionQuery.useQuery, oldSnapshot = PageContext.useSnapshot;
  const bar = (mounted, task) => mounted.nodes.find(node => node.type === 'button' && node.props['data-plan-task'] === task.task_ref);
  // [详情「设备」一栏, 这道甘特条悬浮「设备 / 人员」一行里的设备名]
  const shown = (mounted, task) => {
    const facts = h.walk(mounted.nodes.find(node => node.props['data-plan-inspector'])).filter(node => node.type === 'dt' || node.type === 'dd');
    const resources = bar(mounted, task).props.title.split('\n').find(line => line.endsWith(' / Operator 1'));
    return [h.text(facts[facts.findIndex(node => node.type === 'dt' && h.text(node) === '设备') + 1]), resources.split(' / ')[0]];
  };
  try {
    SessionQuery.useQuery = (_read, dependencies) => {
      const value = dependencies[0] === planRef ? result : { data: { plans: [data.plan], page: { has_more: false } }, warnings: [] };
      return { loading: false, error: null, reload() {}, result: value, shown: value };
    };
    PageContext.useSnapshot = () => {};
    for (const [task, name, message] of [[slot, '保存名车床', 'A3: 新槽的正式工序详情与甘特条都写它自己冻结的保存名，不按名称目录写建稿名'],
      [kept, '建稿名车床', 'A3: 保留安排的正式工序详情与甘特条同写建稿名']]) {
      const mounted = h.mount(PlanWorkspace, { view: 'gantt', initialContext: { plan_ref: planRef, selected_task_ref: task.task_ref, selected_task_side: 'current' },
        onNavigate() {}, renderTrial: () => null });
      await mounted.settle();
      assert.deepEqual(shown(mounted, task), [name, name], message);
      mounted.unmount();
    }
  } finally {
    SessionQuery.useQuery = oldQuery; PageContext.useSnapshot = oldSnapshot;
  }
  return { frozen_name_detail_matches_bar: true };
}
const frozenName = spawnNodeSync([path.join(__dirname, '../_support/gantt_current_runtime.cjs')], {
  cwd: root, timeout: 30000, input: JSON.stringify({ root, program: `return (${frozenNameDetailMatchesBar.toString()})(h, assert);` })
}, 'Formal detail and bar share the frozen name contract');
assert.deepEqual(JSON.parse(frozenName.stdout).result, { frozen_name_detail_matches_bar: true });
// 原安排对照里移出读取范围的当前安排：工序 C 的原安排 11:00-12:00（两段：Machine 1、Machine 2）在读取范围 08:00-12:00 内，
// 当前安排 13:00-15:00 已移出范围，不在工作区的已排工序里。返回原安排时页面等按需读到完整对照再恢复，等待期间页面快照原样记下
// 焦点（含段序号）；在详情里点「查看当前安排」选中窗外的当前安排后，页面快照记下它，返回时同样等完整对照、从对照明细找回它，
// 只在详情里展示，不报“要恢复的工序不在当前范围内”。正式甘特打印明细一道工序一个编号，跨机多段工序逐段写出起止与设备人员；
// 负荷投影不可用或部分可用时甘特写出后端给的具体原因。
async function outOfScopeFocusPrintAndOccupancy(h, assert) {
  const PlanWorkspace = h.module('PlanWorkspace.jsx').default, PlanGantt = h.module('PlanGantt.jsx').default, M = h.module('PlanGanttModel.js');
  const { DenseRow } = h.module('PlanGanttCanvas.jsx'), L = h.module('SegmentLaneModel.js');
  const F = h.module('WorkbenchFormat.js'), GanttGraph = h.module('GanttGraph.js'), Controls = h.module('WorkbenchControls.jsx'), API = h.module('PlanAPI.js');
  const SessionQuery = h.module('shared/session/query.js'), PageContext = h.module('WorkbenchPageContext.jsx');
  const m1 = h.reference(200), o1 = h.reference(201), m2 = h.reference(202), at = clock => '2026-05-11T' + clock;
  const segment = (start, end, machine, label) => ({ start: at(start), end: at(end), machine: { ref: machine, label }, operator: { ref: o1, label: 'Operator 1' } });
  const data = h.fixture(), planRef = data.plan.plan_ref, range = { range_start: at('08:00:00'), range_end: at('12:00:00') };
  Object.assign(data.plan, { display_name: 'Formal plan 5', is_current_official: true });
  Object.assign(data.scope, range); Object.assign(data.time_scope, range);
  data.plan_span = { start: at('08:00:00'), end: at('15:00:00') };
  data.resources.push({ ref: m2, label: 'Machine 2', business_code: 'M2' });
  // 符合真实生产约束的两组对照场景：
  // 1) 已完成 execution_seed 工序（data.tasks[0]）带两段实占，在现行计划中保持原实占段 unchanged（before_in_scope: true, after_in_scope: true）；
  // 2) 普通 planned 工序 C 原安排 11:00-12:00 在窗口内，重排后 13:00-15:00 移出窗口（前后 occupied_segments 均为 []）。
  const seeded = data.tasks[0];
  Object.assign(seeded, { start: at('08:00:00'), end: at('09:30:00'),
    occupied_segments: [segment('08:00:00', '08:45:00', m1, 'Machine 1'), segment('08:45:00', '09:30:00', m2, 'Machine 2')] });
  const origSeeded = { ...seeded, plan_ref: h.reference(99), task_ref: h.reference(300) };
  const moved = { ...data.tasks[1], task_ref: h.reference(3), operation_ref: h.reference(22), sequence: 30, process_label: 'C', start: at('13:00:00'), end: at('15:00:00'),
    occupied_segments: [] };
  const origMoved = { ...moved, plan_ref: h.reference(99), task_ref: h.reference(301), start: at('11:00:00'), end: at('12:00:00'),
    occupied_segments: [] };
  const baselineRows = [
    { operation_ref: seeded.operation_ref, change: 'unchanged', changed_fields: [], before: origSeeded, after: { task_ref: seeded.task_ref }, before_resources: { machine: [{ ref: m1, label: 'Machine 1' }, { ref: m2, label: 'Machine 2' }], operator: [{ ref: o1, label: 'Operator 1' }] }, after_resources: { machine: [{ ref: m1, label: 'Machine 1' }, { ref: m2, label: 'Machine 2' }], operator: [{ ref: o1, label: 'Operator 1' }] }, before_in_scope: true, after_in_scope: true },
    { operation_ref: moved.operation_ref, change: 'changed', changed_fields: ['start', 'end'], before: origMoved, after: moved, before_resources: { machine: [{ ref: m1, label: 'Machine 1' }], operator: [{ ref: o1, label: 'Operator 1' }] }, after_resources: { machine: [{ ref: m1, label: 'Machine 1' }], operator: [{ ref: o1, label: 'Operator 1' }] }, before_in_scope: true, after_in_scope: false },
  ];
  assert(!M.prepareTasks(data).taskIndex.has(moved.task_ref), 'The moved current arrangement is outside the plotted tasks');
  const result = { data, meta: { as_of: at('12:00:00'), snapshot_ref: 'focus-read' }, warnings: [] };
  const oldQuery = SessionQuery.useQuery, oldSnapshot = PageContext.useSnapshot, oldBaseline = API.baseline, oldPrint = Controls.usePrintLayout, origParse = L.parse;
  const remembered = [], baselineReads = [];
  let activeBaselineRows = baselineRows, parseCalls = 0;
  const focus = context => ['selected_task_ref', 'selected_task_side', 'selected_segment_index'].map(key => context[key]);
  const click = node => node.props.onClick({ currentTarget: {}, preventDefault() {} });
  const inspector = tree => [h.walk(tree).find(node => node.props.className === 'plan-muted plan-inspector-kind'), h.walk(tree).find(node => node.props.className === 'plan-inspector-title')].map(node => node && h.text(node));
  try {
    SessionQuery.useQuery = (_read, dependencies) => {
      const value = dependencies[0] === planRef ? result : { data: { plans: [data.plan], page: { has_more: false } }, warnings: [] };
      return { loading: false, error: null, reload() {}, result: value, shown: value };
    };
    PageContext.useSnapshot = (value, ready) => { if (ready) remembered.push(JSON.parse(JSON.stringify(value))); };
    API.baseline = async (ref, scope) => { baselineReads.push(scope); return { data: { ...data.projections.baseline, item_count: activeBaselineRows.length, items: activeBaselineRows, items_complete: true } }; };
    L.parse = segments => { parseCalls++; return origParse(segments); };
    const open = context => h.mount(PlanWorkspace, { view: 'gantt', initialContext: { plan_ref: planRef, ...range, ...context }, onNavigate() {}, renderTrial: () => null });

    // 实占段只在 SegmentLaneModel.laneFact 备事实时解析一次（模块内调用，不经这里替换的导出）；L.parse 计数只记焦点恢复路径的重复解析。
    // 1a) 读取范围内的普通 planned 工序（data.tasks[1]，fact.segments === null）携带资源焦点恢复：'segments' in found 命中缓存 null，不二次调 parse。
    parseCalls = 0;
    const inScopePlanned = open({ selected_task_ref: data.tasks[1].task_ref, selected_task_side: 'current', resource_kind: 'machine', resource_ref: m1 });
    await inScopePlanned.settle();
    assert.equal(parseCalls, 0, 'focusSegment reuses found.segments === null via `in` instead of reparsing empty occupied_segments');
    inScopePlanned.unmount();

    // 1b) 已完成 execution_seed 的原安排带两段实占（现行保持 unchanged）：等待对照期间快照保留段序号，读到后精确恢复第 2 段。
    data.projections.baseline = { state: 'available', reason_code: null, reason: null, basis: 'candidate_adoption',
      baseline_plan: { ...data.plan, plan_ref: origSeeded.plan_ref, version: 4, is_current_official: false }, items: [], item_count: 2, items_complete: false };
    parseCalls = 0;
    const seededBefore = open({ selected_task_ref: origSeeded.task_ref, selected_task_side: 'before', selected_segment_index: 1 });
    assert.deepEqual(focus(remembered.at(-1)), [origSeeded.task_ref, 'before', 1], 'While the comparison loads the snapshot keeps the saved focus and segment');
    await seededBefore.settle();
    assert.equal(baselineReads.length, 1, 'The saved original focus reads the complete comparison once');
    assert.equal(parseCalls, 0, 'Only laneFact parses segments while preparing facts; focusTarget parses 0 times');
    assert.deepEqual(inspector(seededBefore.tree), ['原安排', 'B1 · 10']);
    assert.deepEqual(focus(remembered.at(-1)), [origSeeded.task_ref, 'before', 1], 'The restored original execution_seed keeps its exact segment');
    seededBefore.unmount();

    // 2) 普通 planned 工序移出窗口（前后 occupied_segments 均为 []）：
    activeBaselineRows = [baselineRows[1]];
    const movedBefore = open({ selected_task_ref: origMoved.task_ref, selected_task_side: 'before' });
    await movedBefore.settle();
    assert.equal(baselineReads.length, 2);
    assert.deepEqual(inspector(movedBefore.tree), ['原安排', 'B1 · 30']);
    click(movedBefore.nodes.find(node => node.type === 'button' && h.text(node) === '查看当前安排')); await movedBefore.settle();
    assert.deepEqual(inspector(movedBefore.tree), ['当前所选计划安排', 'B1 · 30']);
    const saved = remembered.at(-1);
    assert.deepEqual(focus(saved), [moved.task_ref, 'current', undefined], 'Picking the out-of-range current arrangement is remembered as the current side');
    movedBefore.unmount();

    // 返回窗外的当前安排（不带资源焦点）：保留窗外当前安排恢复。
    parseCalls = 0;
    const returned = h.mount(PlanWorkspace, { view: 'gantt', initialContext: saved, onNavigate() {}, renderTrial: () => null });
    assert.deepEqual(focus(remembered.at(-1)), [moved.task_ref, 'current', undefined], 'While the comparison loads the snapshot keeps the out-of-range focus');
    await returned.settle();
    assert.equal(baselineReads.length, 3, 'Returning to an out-of-range current arrangement reads the complete comparison');
    assert.equal(parseCalls, 0, 'Restoring an out-of-range arrangement without resource focus never reparses segments');
    assert.deepEqual(inspector(returned.tree), ['当前所选计划安排', 'B1 · 30'], 'The out-of-range current arrangement is selected again');
    // 详情里的对照小节（收起的 details）由完整对照给出：这道当前安排已移出所选时间范围。
    assert(returned.nodes.some(node => node.type === 'p' && h.text(node) === '当前安排已移出所选时间范围，仍显示完整起止时间。'));
    assert(!h.text(returned.tree).includes('要恢复的工序不在当前范围内。'));
    assert.deepEqual(focus(remembered.at(-1)), [moved.task_ref, 'current', undefined]);
    assert(!returned.nodes.some(node => node.props['data-plan-task'] && node.props['aria-pressed'] === true), 'The arrangement outside the read range is not drawn or located on the gantt');
    returned.unmount();
  } finally {
    SessionQuery.useQuery = oldQuery; PageContext.useSnapshot = oldSnapshot; API.baseline = oldBaseline; L.parse = origParse;
  }

  // MINOR-5 打印明细与全形态图号：
  // 1) 多段工序在成对 .plan-print-segment 行内标明段号 1. / 2. 并同行配对起止与设备人员（超长设备名折行不错位）；
  // 2) printNumbers 以 SegmentLaneModel.barKey(task_ref, null, baseline) 为键，原安排即使与现行安排同 task_ref 也不覆盖现行图号；
  // 3) Bar 原安排条、PointGantt.Marker 现行与原安排点事件，以及 DenseRow 画布的原安排行与点事件均绘制对应图中编号。
  const longMachine = '超长五轴联动龙门加工中心-东跨三号机台';
  const printData = h.fixture(), [split, whole] = printData.tasks;
  printData.resources[0].label = longMachine; whole.machine_label = longMachine;
  printData.resources.push({ ref: m2, label: 'Machine 2', business_code: 'M2' });
  split.occupied_segments = [segment('08:00:00', '08:30:00', m1, longMachine), segment('08:30:00', '09:00:00', m2, 'Machine 2')];
  const pointTask = { ...whole, task_ref: h.reference(4), operation_ref: h.reference(24), sequence: 30, process_label: 'C-Point',
    start: at('10:30:00'), end: at('10:30:00'), machine_ref: m1, operator_ref: null, event_kind: 'point', duration_seconds: 0, occupies_resources: false };
  printData.tasks.push(pointTask); printData.task_count = printData.tasks.length;
  const origWhole = { ...whole, plan_ref: h.reference(99), task_ref: h.reference(302), start: at('09:00:00'), end: at('09:45:00'), machine_ref: m2, machine_label: 'Machine 2' };
  const origPoint = { ...pointTask, plan_ref: h.reference(99), task_ref: h.reference(304), start: at('09:45:00'), end: at('09:45:00'), machine_ref: m2, machine_label: 'Machine 2' };
  printData.projections.baseline = { state: 'available', items_complete: true, items: [
    { operation_ref: whole.operation_ref, change: 'changed', changed_fields: ['start', 'end', 'machine_ref'], before: origWhole, after: { task_ref: whole.task_ref }, before_resources: { machine: [{ ref: m2, label: 'Machine 2' }], operator: [{ ref: o1, label: 'Operator 1' }] }, after_resources: { machine: [{ ref: m1, label: longMachine }], operator: [{ ref: o1, label: 'Operator 1' }] }, before_in_scope: true, after_in_scope: true },
    { operation_ref: pointTask.operation_ref, change: 'changed', changed_fields: ['start', 'end', 'machine_ref'], before: origPoint, after: { task_ref: pointTask.task_ref }, before_resources: { machine: [{ ref: m2, label: 'Machine 2' }], operator: [] }, after_resources: { machine: [{ ref: m1, label: longMachine }], operator: [] }, before_in_scope: true, after_in_scope: true },
  ] };
  const gantt = (value, extra = {}) => h.render(PlanGantt, { data: value, prepared: h.prepare(M, value), graph: GanttGraph.create(value.gantt_graph), asOf: at('12:00:00'),
    query: '', selected: null, mode: 'machine', onModeChange() {}, baselineSlice: h.slice(), graphSlice: h.slice(), onSelect() {}, onQuery() {}, ...extra });
  try {
    Controls.usePrintLayout = () => true;
    const nodes = h.walk(gantt(printData, { initialBaseline: true })), rows = nodes.filter(node => node.type === 'tr' && node.props['data-plan-print-task']);
    // Machine 1: split(seg0)=1, whole=2, pointTask=3; Machine 2: split(seg1)=共用1, origWhole(before)=4, origPoint(before)=5。
    assert.deepEqual(rows.map(row => [row.props['data-plan-print-task'], !!row.props['data-before']]), [
      [split.task_ref, false], [whole.task_ref, false], [pointTask.task_ref, false], [origWhole.task_ref, true], [origPoint.task_ref, true],
    ], 'Print table lists each current and original arrangement once in lane order');
    const markLabels = (ref, before) => {
      const inline = nodes.filter(node => node.type === 'g' && node.props['data-plan-task'] === ref && !!node.props['data-before'] === before)
        .map(g => h.text(g)).filter(Boolean);
      const external = nodes.filter(node => node.type === 'g' && node.props['data-plan-print-label'] === ref && !!node.props['data-before'] === before)
        .map(g => h.text(g)).filter(Boolean);
      return inline.concat(external);
    };
    assert.deepEqual(markLabels(split.task_ref, false), ['1', '1'], 'Both segment bars carry the operation\'s single print number');
    assert.deepEqual(markLabels(whole.task_ref, false), ['2'], 'Current bar renders its own print number');
    assert.deepEqual(markLabels(pointTask.task_ref, false), ['3'], 'Current point marker renders its print number');
    assert.deepEqual(markLabels(origWhole.task_ref, true), ['4'], 'Original bar renders its own distinct print number');
    assert.deepEqual(markLabels(origPoint.task_ref, true), ['5'], 'Original point marker renders its print number');
    assert(nodes.some(node => node.type === 'g' && node.props['data-point-ref'] === pointTask.task_ref && node.props['data-point-at'] === pointTask.start),
      'Printed point SVG group preserves data-point-ref and data-point-at');
    const segRows = h.walk(rows[0]).filter(node => node.props['data-plan-print-segment'] !== undefined);
    assert.equal(segRows.length, 2, 'Each segment has one paired alignment row');
    assert.deepEqual(segRows.map(segRow => [
      h.text(h.walk(segRow).find(n => n.props['data-plan-print-segment-time'])),
      h.text(h.walk(segRow).find(n => n.props['data-plan-print-segment-resource'])),
    ]), [
      ['1. ' + F.compactDateTime(split.occupied_segments[0].start) + F.compactDateTime(split.occupied_segments[0].end), '1. ' + longMachine + 'Operator 1'],
      ['2. ' + F.compactDateTime(split.occupied_segments[1].start) + F.compactDateTime(split.occupied_segments[1].end), '2. Machine 2Operator 1'],
    ], 'Paired segment rows number and align start/end with machine/operator');
    const wholeCells = h.walk(rows[1]).filter(node => node.type === 'td');
    assert.deepEqual([h.walk(rows[1]).filter(node => node.props['data-plan-print-segment'] !== undefined), h.text(wholeCells[3]), h.text(wholeCells[4])],
      [[], F.compactDateTime(whole.start) + F.compactDateTime(whole.end), longMachine + 'Operator 1'],
      'A single arrangement keeps the whole-operation row');

    // 统一 640 逻辑打印坐标系：7 天跨度内相邻 10 分钟极短工序、宽条、最右端短条与原安排行零重叠、零裁切，
    // 外置图号不压任何条身或内嵌图号；同时锁定屏幕 DenseRow 读取预计算 row.taskCount 零二次扫描。
    const sevenDayData = h.fixture(), [shortCur, wideCur] = sevenDayData.tasks;
    const sevenSpan = { start: '2026-05-11T00:00:00', end: '2026-05-18T00:00:00' };
    sevenDayData.plan_span = sevenSpan;
    sevenDayData.scope = { range_start: sevenSpan.start, range_end: sevenSpan.end };
    sevenDayData.time_scope = { range_start: sevenSpan.start, range_end: sevenSpan.end };
    Object.assign(shortCur, { start: '2026-05-11T08:00:00', end: '2026-05-11T08:10:00', occupied_segments: [] });
    const adjShort2 = { ...shortCur, task_ref: h.reference(11), operation_ref: h.reference(31), sequence: 12, process_label: 'Short2',
      start: '2026-05-11T08:10:00', end: '2026-05-11T08:20:00' };
    const adjShort3 = { ...shortCur, task_ref: h.reference(12), operation_ref: h.reference(32), sequence: 14, process_label: 'Short3',
      start: '2026-05-11T08:20:00', end: '2026-05-11T08:30:00' };
    const adjShort4 = { ...shortCur, task_ref: h.reference(13), operation_ref: h.reference(33), sequence: 16, process_label: 'Short4',
      start: '2026-05-11T08:30:00', end: '2026-05-11T08:40:00' };
    Object.assign(wideCur, { start: '2026-05-12T00:00:00', end: '2026-05-14T00:00:00', occupied_segments: [] });
    const rightAdjShort = { ...shortCur, task_ref: h.reference(14), operation_ref: h.reference(34), sequence: 38, process_label: 'RightAdj',
      start: '2026-05-17T23:40:00', end: '2026-05-17T23:50:00' };
    const rightEdgeShort = { ...shortCur, task_ref: h.reference(6), operation_ref: h.reference(26), sequence: 40, process_label: 'RightEdge',
      start: '2026-05-17T23:50:00', end: '2026-05-18T00:00:00' };
    sevenDayData.tasks.push(adjShort2, adjShort3, adjShort4, rightAdjShort, rightEdgeShort);
    sevenDayData.task_count = sevenDayData.tasks.length;
    const origShort = { ...shortCur, plan_ref: h.reference(99), task_ref: h.reference(306), start: '2026-05-11T09:00:00', end: '2026-05-11T09:10:00' };
    const origOnlyM2 = { ...shortCur, plan_ref: h.reference(99), task_ref: h.reference(307), operation_ref: h.reference(37), machine_ref: m2, machine_label: 'Machine 2', start: '2026-05-11T10:00:00', end: '2026-05-11T10:10:00' };
    sevenDayData.resources.push({ ref: m2, label: 'Machine 2', business_code: 'M2' });
    sevenDayData.projections.baseline = { state: 'available', items_complete: true, items: [
      { operation_ref: shortCur.operation_ref, change: 'changed', changed_fields: ['start', 'end'], before: origShort, after: { task_ref: shortCur.task_ref }, before_in_scope: true, after_in_scope: true },
      { operation_ref: origOnlyM2.operation_ref, change: 'removed', changed_fields: ['machine_ref'], before: origOnlyM2, after: null, before_in_scope: true, after_in_scope: false },
    ] };
    const rectsOverlap = (a, b) => a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h;
    const extractLaneBoxes = laneNode => {
      const bands = h.walk(laneNode).filter(n => n.props && n.props['data-print-band'] !== undefined);
      let bandTop = 0;
      const shapes = [], labels = [];
      for (const band of bands) {
        const svg = h.walk(band).find(n => n.type === 'svg' && String(n.props.className).includes('plan-print-svg'));
        const vb = String(svg.props.viewBox).split(' ').map(Number);
        assert.equal(vb[2], 640, 'Every print SVG uses the unified 640 logical coordinate width');
        for (const rect of h.walk(svg).filter(n => n.type === 'rect' && String(n.props.className).includes('plan-print-bar'))) {
          shapes.push({ x: rect.props.x, y: bandTop + rect.props.y, w: rect.props.width, h: rect.props.height });
        }
        for (const poly of h.walk(svg).filter(n => n.type === 'polygon' && String(n.props.className).includes('plan-print-point'))) {
          const pts = String(poly.props.points).trim().split(/\s+/).map(p => p.split(',').map(Number));
          const xs = pts.map(p => p[0]), ys = pts.map(p => p[1]);
          shapes.push({ x: Math.min(...xs), y: bandTop + Math.min(...ys), w: Math.max(...xs) - Math.min(...xs), h: Math.max(...ys) - Math.min(...ys) });
        }
        for (const lbl of h.walk(svg).filter(n => n.type === 'g' && n.props['data-plan-print-label'])) {
          const bg = h.walk(lbl).find(n => n.type === 'rect');
          labels.push({ ref: lbl.props['data-plan-print-label'], before: !!lbl.props['data-before'], tier: lbl.props['data-tier'],
            left: !!lbl.props['data-print-left'], text: h.text(lbl), x: bg.props.x, y: bandTop + bg.props.y, w: bg.props.width, h: bg.props.height });
        }
        bandTop += vb[3];
      }
      return { bands, shapes, labels, totalHeight: bandTop };
    };
    const sevenNodes = h.walk(gantt(sevenDayData, { initialBaseline: true }));
    const sevenLanes = sevenNodes.filter(n => n.type === 'div' && String(n.props.className).split(/\s+/).includes('plan-print-lane'));
    const m1Lane = sevenLanes[0];
    const m1Geo = extractLaneBoxes(m1Lane);
    assert(m1Geo.shapes.every(s => s.x >= 0 && s.x + s.w <= 640 && s.w >= 1), 'All printed bars stay inside [0, 640] with >= 1px width');
    const wideGroup = h.walk(m1Lane).find(n => n.type === 'g' && n.props['data-plan-task'] === wideCur.task_ref);
    const wideText = h.walk(wideGroup).find(n => n.type === 'text' && String(n.props.className).includes('plan-print-inline-label'));
    const wideRect = h.walk(wideGroup).find(n => n.type === 'rect' && String(n.props.className).includes('plan-print-bar'));
    assert(wideText && h.text(wideText) === '5' && wideText.props.textAnchor === 'start' && wideText.props.x === wideRect.props.x + 4,
      'Wide printed bar renders left-aligned inline print number at bar.x + 4');
    assert(!m1Geo.labels.some(l => l.ref === wideCur.task_ref), 'Wide bar does not duplicate an external label');
    assert.equal(m1Geo.labels.length, 6, 'All 6 short bars on Machine 1 render external labels');
    assert(m1Geo.labels.find(l => l.ref === rightEdgeShort.task_ref).left, 'Right-edge short bar flips label to the left side');
    for (const lbl of m1Geo.labels) {
      assert(lbl.x >= 0 && lbl.x + lbl.w <= 640, 'External label stays within [0, 640]: ' + JSON.stringify(lbl));
      for (const shape of m1Geo.shapes) {
        assert(!rectsOverlap(lbl, shape), 'External label must never overlap any bar body: ' + JSON.stringify([lbl, shape]));
      }
    }
    for (let i = 0; i < m1Geo.labels.length; i++) for (let j = i + 1; j < m1Geo.labels.length; j++) {
      assert(!rectsOverlap(m1Geo.labels[i], m1Geo.labels[j]), 'External labels must never overlap: ' + JSON.stringify([m1Geo.labels[i], m1Geo.labels[j]]));
    }
    // MINOR-12：原安排主带无论是否同组存在现行安排（Machine 1 有现行安排、Machine 2 仅原安排），均显示「row.label · 原安排」。
    assert(sevenNodes.some(n => n.props.className === 'plan-resource-meta' && h.text(n) === 'Machine 1 · 原安排'),
      'Baseline row in a group with current tasks still carries its resource label for page-top clarity');
    assert(sevenNodes.some(n => n.props.className === 'plan-resource-meta' && h.text(n) === 'Machine 2 · 原安排'),
      'Baseline-only group reads groupTaskCount === 0 and retains its resource label');
    // MINOR-13：打印态非原安排按期宽条渲染 SVG 圆点，原安排条不画按期圆点；页底图例按期圆点改用内联 SVG 圆点。
    sevenDayData.projections.delivery_risks = { summary: { actual_count: 0 }, items: [{ batch_id: wideCur.batch_id, risk: 'on_time', delivery_source: 'planned' }] };
    const onTimeNodes = h.walk(gantt(sevenDayData, { initialBaseline: true }));
    const onTimeWideGroup = onTimeNodes.find(n => n.type === 'g' && n.props['data-plan-task'] === wideCur.task_ref && !n.props['data-before']);
    const onTimeCircle = h.walk(onTimeWideGroup).find(n => n.type === 'circle' && n.props.className === 'plan-print-on-time');
    assert(onTimeCircle && onTimeCircle.props.r === 2, 'Wide on-time current print bar renders an SVG on-time circle');
    const baselineGroup = onTimeNodes.find(n => n.type === 'g' && n.props['data-plan-task'] === origShort.task_ref && n.props['data-before']);
    assert(!h.walk(baselineGroup).some(n => n.type === 'circle'), 'Baseline print bar never renders an on-time dot');
    const legendDotSvg = onTimeNodes.find(n => n.type === 'svg' && n.props.className === 'wb-gantt-status-dot');
    assert(legendDotSvg && h.walk(legendDotSvg).some(n => n.type === 'circle'), 'Footer on-time legend uses an inline SVG circle so it prints with background graphics off');

    // 90 道连续 5 分钟工序压测（> 70 条）：统一 640 逻辑坐标系自动开辟溢出标签层并切分独立 plan-print-band 分页带，
    // 0 对标签重叠、0 压条身、0 裁切，且下一条泳道连线切片 top 精确累加前面泳道增高后的高度。
    const dense90Data = h.fixture();
    dense90Data.plan_span = sevenSpan;
    dense90Data.scope = { range_start: sevenSpan.start, range_end: sevenSpan.end };
    dense90Data.time_scope = { range_start: sevenSpan.start, range_end: sevenSpan.end };
    dense90Data.resources.push({ ref: m2, label: 'Machine 2', business_code: 'M2' });
    const baseMs = Date.parse('2026-05-11T08:00:00Z');
    const stampIso = ms => new Date(ms).toISOString().slice(0, 19);
    dense90Data.tasks = Array.from({ length: 90 }, (_, idx) => ({
      ...dense90Data.tasks[0],
      task_ref: h.reference(600 + idx), operation_ref: h.reference(700 + idx),
      sequence: idx + 1, process_label: 'Tiny-' + (idx + 1),
      start: stampIso(baseMs + idx * 300000), end: stampIso(baseMs + (idx + 1) * 300000),
      machine_ref: m1, operator_ref: null, occupied_segments: [],
    }));
    dense90Data.tasks.push({
      ...dense90Data.tasks[0],
      task_ref: h.reference(800), operation_ref: h.reference(850),
      sequence: 91, process_label: 'NextLane',
      start: '2026-05-12T08:00:00', end: '2026-05-12T12:00:00',
      machine_ref: m2, machine_label: 'Machine 2', operator_ref: null, operator_label: null, occupied_segments: [],
    });
    dense90Data.task_count = dense90Data.tasks.length;
    // 同时加一条同组原安排溢出压测，锁住原安排续带同样带 row.label · 原安排（续图号）且每条续带 SVG 顶画内部分隔线（MINOR-11/12）。
    dense90Data.projections.baseline = { state: 'available', items_complete: true, items: Array.from({ length: 25 }, (_, idx) => ({
      operation_ref: h.reference(700 + idx), change: 'changed', changed_fields: ['start', 'end'],
      before: { ...dense90Data.tasks[idx], plan_ref: h.reference(99), task_ref: h.reference(900 + idx) },
      after: { task_ref: dense90Data.tasks[idx].task_ref }, before_in_scope: true, after_in_scope: true,
    })) };
    const dense90Nodes = h.walk(gantt(dense90Data, { initialBaseline: true }));
    const dense90Lanes = dense90Nodes.filter(n => n.type === 'div' && String(n.props.className).split(/\s+/).includes('plan-print-lane'));
    assert.equal(dense90Lanes.length, 3);
    assert(dense90Lanes.every(lane => lane.props['data-print-height'] === undefined), 'Printed lanes omit unconsumed data-print-height attribute');
    const lane0 = extractLaneBoxes(dense90Lanes[0]);
    assert.equal(lane0.shapes.length, 90, 'All 90 consecutive 5-minute operations render as 640-space SVG rects');
    assert.equal(lane0.labels.length, 90, 'All 90 short bars receive complete unclipped print labels');
    assert.deepEqual(lane0.labels.map(l => Number(l.text)).sort((a, b) => a - b), Array.from({ length: 90 }, (_, i) => i + 1),
      'All 90 distinct print numbers 1..90 are rendered across main and overflow bands');
    assert(lane0.bands.length >= 2, 'Dense 90-op lane splits overflow label tiers into paginated plan-print-band chunks: ' + lane0.bands.length);
    assert(lane0.totalHeight > 56, 'Dense 90-op lane grows dynamically beyond base 56px height');
    assert(h.walk(dense90Lanes[0]).some(n => String(n.props.className).includes('plan-print-continuation') && h.text(n) === 'Machine 1（续图号）'),
      'Overflow bands repeat the lane label with continuation copy for page breaks');
    for (const band of lane0.bands.slice(1)) {
      const divider = h.walk(band).find(n => n.type === 'line' && n.props.className === 'plan-print-band-divider');
      assert(divider && divider.props.x1 === 0 && divider.props.x2 === 640 && divider.props.y1 === 0.5 && divider.props.y2 === 0.5,
        'Overflow band draws its top divider inside SVG instead of CSS border-top');
    }
    // 泳道底边线仅画在每条打印泳道最后一个条带 SVG 底部（无续带画在主带，有续带画在最末续带），避免 CSS border-bottom 引发跨泳道 1px 累积漂移。
    lane0.bands.forEach((band, idx) => {
      const laneDivider = h.walk(band).find(n => n.type === 'line' && String(n.props.className).includes('plan-print-lane-divider'));
      if (idx === lane0.bands.length - 1) assert(laneDivider && laneDivider.props.x1 === 0 && laneDivider.props.x2 === 640, 'Last overflow band draws the lane bottom divider inside SVG');
      else assert(!laneDivider, 'Non-final bands must not draw a lane bottom divider');
    });
    const lane2Divider = h.walk(dense90Lanes[2]).find(n => n.type === 'line' && String(n.props.className).includes('plan-print-lane-divider'));
    assert(lane2Divider && lane2Divider.props.y1 === 55.5 && lane2Divider.props.y2 === 55.5, 'Single-band lane draws its bottom divider inside the main SVG at baseHeight - 0.5');
    const baselineDenseLane = dense90Lanes[1];
    assert(h.walk(baselineDenseLane).some(n => String(n.props.className).includes('plan-print-continuation') && h.text(n) === 'Machine 1 · 原安排（续图号）'),
      'Baseline overflow continuation bands include row.label · 原安排（续图号）');
    for (const lbl of lane0.labels) {
      assert(lbl.x >= 0 && lbl.x + lbl.w <= 640, 'Dense 90-op label stays within [0, 640]: ' + JSON.stringify(lbl));
      for (const shape of lane0.shapes) {
        assert(!rectsOverlap(lbl, shape), 'Dense 90-op label must never overlap any bar body: ' + JSON.stringify([lbl, shape]));
      }
    }
    for (let i = 0; i < lane0.labels.length; i++) for (let j = i + 1; j < lane0.labels.length; j++) {
      assert(!rectsOverlap(lane0.labels[i], lane0.labels[j]), 'Dense 90-op labels must have 0 pairwise overlaps: ' + JSON.stringify([lane0.labels[i], lane0.labels[j]]));
    }
    const baselineDenseHeight = extractLaneBoxes(baselineDenseLane).totalHeight;
    const lane2Slice = h.walk(dense90Lanes[2]).find(n => n.props && n.props['data-gantt-graph-slice'] !== undefined);
    assert.equal(lane2Slice.props['data-gantt-graph-slice'], lane0.totalHeight + baselineDenseHeight,
      'Next printed lane graph slice aligns with accumulated dynamic height of previous lanes');
    const asOfLine = dense90Nodes.find(n => n.props && n.props['data-plan-time-line'] === 'as-of');
    const lane2Height = extractLaneBoxes(dense90Lanes[2]).totalHeight;
    assert.equal(asOfLine.props.style.height, lane0.totalHeight + baselineDenseHeight + lane2Height, 'as-of time line logical height matches total expanded print height');

    // 打印态连线按条带真实纵向包围盒一次分桶：同行水平连线只出现在主带，不泄漏进溢出续带；跨泳道连线穿过中间续带，不泄漏进目标泳道续带。
    {
      const bucketData = h.clone(dense90Data);
      bucketData.projections.baseline = { state: 'unavailable', items_complete: true, items: [] };
      const op0 = bucketData.tasks[0], op1 = bucketData.tasks[1], opNext = bucketData.tasks[90];
      bucketData.gantt_graph = {
        state: 'available', reason: null, scope: 'full_plan', nodes_complete: true,
        nodes: [op0, op1, opNext].map((t, idx) => ({
          task_ref: t.task_ref, operation_ref: t.operation_ref, batch_id: t.batch_id, piece_id: null,
          sequence: t.sequence, process_label: t.process_label, start: t.start, end: t.end,
          predecessor_operation_refs: idx === 0 ? [] : [idx === 1 ? op0.operation_ref : op1.operation_ref],
        })),
        critical_task_refs: [op0.task_ref, op1.task_ref, opNext.task_ref],
        critical_edges: [
          { from_task_ref: op0.task_ref, to_task_ref: op1.task_ref, edge_type: 'process' },
          { from_task_ref: op1.task_ref, to_task_ref: opNext.task_ref, edge_type: 'process' },
        ],
      };
      const bucketNodes = h.walk(gantt(bucketData, { selected: { task: op1, before: false } }));
      const bucketLanes = bucketNodes.filter(n => n.type === 'div' && String(n.props.className).split(/\s+/).includes('plan-print-lane'));
      const m1Bands = h.walk(bucketLanes[0]).filter(n => n.props && n.props['data-print-band'] !== undefined);
      assert(m1Bands.length >= 2, 'Bucketed print lane has main band plus overflow continuation bands');
      const bandEdges = band => h.walk(band).filter(n => n.type === 'path' && n.props['data-gantt-edge']);
      const mainEdges = bandEdges(m1Bands[0]);
      assert(mainEdges.some(p => p.props['data-from-task'] === op0.task_ref && p.props['data-to-task'] === op1.task_ref),
        'Same-lane horizontal connector renders inside main band');
      assert(mainEdges.some(p => p.props['data-from-task'] === op1.task_ref && p.props['data-to-task'] === opNext.task_ref),
        'Cross-lane connector leaves main band');
      for (const overflowBand of m1Bands.slice(1)) {
        const edges = bandEdges(overflowBand);
        assert(!edges.some(p => p.props['data-from-task'] === op0.task_ref && p.props['data-to-task'] === op1.task_ref),
          'Same-lane horizontal connector must not leak into overflow continuation bands');
        assert(edges.some(p => p.props['data-from-task'] === op1.task_ref && p.props['data-to-task'] === opNext.task_ref),
          'Cross-lane connector continues through intermediate overflow bands');
      }
      const m2Bands = h.walk(bucketLanes[1]).filter(n => n.props && n.props['data-print-band'] !== undefined);
      assert(bandEdges(m2Bands[0]).some(p => p.props['data-from-task'] === op1.task_ref && p.props['data-to-task'] === opNext.task_ref),
        'Cross-lane connector arrives in target main band');
    }

    // 屏幕态 DenseRow 读取预计算 row.taskCount（零二次 SegmentLaneModel.taskCount 调用）。
    const sevenFacts = h.prepare(M, sevenDayData);
    const sevenModel = M.layoutPrepared(M.selectPrepared(M.groupPrepared(sevenFacts, 'machine'), '', false, true, sevenFacts, M.groupBaseline(sevenFacts, 'machine')), 640);
    const m2BaselineRow = sevenModel.rows.find(row => row.id === m2 && row.before);
    assert.deepEqual([m2BaselineRow.taskCount, m2BaselineRow.groupTaskCount], [1, 0], 'PlanGanttModel.layoutPrepared outputs row taskCount and group groupTaskCount separately');
    const origRowTaskCount = L.taskCount;
    let denseTaskCountCalls = 0;
    L.taskCount = (...args) => { denseTaskCountCalls++; return origRowTaskCount(...args); };
    try {
      const dense = h.mount(DenseRow, { row: sevenModel.rows[0], items: sevenModel.rows[0].items, model: sevenModel, width: 640, viewport: 640, left: 0,
        selectedRef: null, selectedBefore: false, selectedSegment: null, active: { related: new Set(), critical: new Set(), target: null },
        deliveryRisks: sevenFacts.deliveryRisks, onSelect() {}, onStep() {}, onPointer() {} });
      await dense.settle();
      dense.unmount();
    } finally {
      L.taskCount = origRowTaskCount;
    }
    assert.equal(denseTaskCountCalls, 0, 'DenseRow reads precomputed row.taskCount without calling SegmentLaneModel.taskCount during render');

    // 打印态零工时点工序（row.point）：最右端点翻转到左侧不越界 [0, 640]，同轨相邻点工序分层避让不重叠且不压点菱形。
    // 读取窗是左闭右开 [起, 止)，落在止点上的零工时点不在窗内（后端同样不返回），最右端点取止点前一分钟。
    const pointPrintData = h.fixture();
    pointPrintData.plan_span = sevenSpan;
    pointPrintData.scope = { range_start: sevenSpan.start, range_end: sevenSpan.end };
    pointPrintData.time_scope = { range_start: sevenSpan.start, range_end: sevenSpan.end };
    const mkPoint = (id, seq, atTime) => ({
      ...pointPrintData.tasks[0], task_ref: h.reference(id), operation_ref: h.reference(id + 20),
      sequence: seq, process_label: 'Pt-' + seq, start: atTime, end: atTime,
      machine_ref: m1, operator_ref: null, occupied_segments: [],
      event_kind: 'point', duration_seconds: 0, occupies_resources: false,
    });
    const mkNormal = (id, seq, startTime, endTime) => ({
      ...pointPrintData.tasks[0], task_ref: h.reference(id), operation_ref: h.reference(id + 20),
      sequence: seq, process_label: 'Op-' + seq, start: startTime, end: endTime,
      machine_ref: m1, operator_ref: null, occupied_segments: [],
    });
    pointPrintData.tasks = [
      ...Array.from({ length: 8 }, (_, idx) => mkNormal(490 + idx, (idx + 1) * 10,
        '2026-05-' + String(11 + Math.floor(idx / 2)).padStart(2, '0') + (idx % 2 === 0 ? 'T08:00:00' : 'T14:00:00'),
        '2026-05-' + String(11 + Math.floor(idx / 2)).padStart(2, '0') + (idx % 2 === 0 ? 'T12:00:00' : 'T18:00:00'))),
      mkPoint(501, 90, '2026-05-11T00:00:00'),
      mkPoint(502, 100, '2026-05-17T08:00:00'),
      mkPoint(503, 110, '2026-05-17T16:00:00'),
      mkPoint(504, 120, '2026-05-17T23:59:00'),
    ];
    pointPrintData.task_count = pointPrintData.tasks.length;
    const pointPrintNodes = h.walk(gantt(pointPrintData));
    const pointLanes = pointPrintNodes.filter(n => n.props['data-gantt-row-kind'] === 'point');
    assert.equal(pointLanes.length, 1, 'Points >= 28px apart share one point lane');
    const ptGeo = extractLaneBoxes(pointLanes[0]);
    assert.equal(ptGeo.shapes.length, 4);
    assert.equal(ptGeo.labels.length, 4);
    assert(ptGeo.labels.find(b => b.ref === h.reference(504)).left, 'Right-edge zero-duration point flips its print label to the left');
    for (const lbl of ptGeo.labels) {
      assert(lbl.x >= 0 && lbl.x + lbl.w <= 640, 'Point print label stays within [0, 640]: ' + JSON.stringify(lbl));
      for (const diamond of ptGeo.shapes) {
        assert(!rectsOverlap(lbl, diamond), 'Point print label must not overlap any point diamond: ' + JSON.stringify([lbl, diamond]));
      }
    }
    for (let i = 0; i < ptGeo.labels.length; i++) for (let j = i + 1; j < ptGeo.labels.length; j++) {
      assert(!rectsOverlap(ptGeo.labels[i], ptGeo.labels[j]), 'Point print labels on the same lane must not overlap: ' + JSON.stringify([ptGeo.labels[i], ptGeo.labels[j]]));
    }
  } finally {
    Controls.usePrintLayout = oldPrint;
  }

  // MINOR 6：极短正时长实占段在正式甘特 DOM Bar、密集 Canvas DenseRow 与候选甘特 Lane 均保持至少 1px 可见宽且保留真实 left 与文字阈值。
  {
    const GanttPresentationMod = h.module('GanttPresentation.js');
    const shortPlan = h.fixture();
    const spanStart = '2026-05-11T00:00:00', spanEnd = '2026-05-18T00:00:00';
    shortPlan.plan_span = { start: spanStart, end: spanEnd };
    shortPlan.scope = { range_start: spanStart, range_end: spanEnd };
    shortPlan.time_scope = { range_start: spanStart, range_end: spanEnd };
    const tinyTask = { ...shortPlan.tasks[0], task_ref: h.reference(961), operation_ref: h.reference(962),
      sequence: 10, process_label: '一分钟短段', start: '2026-05-12T08:00:00', end: '2026-05-12T08:01:00',
      machine_ref: m1, operator_ref: null, occupied_segments: [] };
    const mediumTask = { ...shortPlan.tasks[0], task_ref: h.reference(963), operation_ref: h.reference(964),
      sequence: 20, process_label: '三小时宽段', start: '2026-05-13T08:00:00', end: '2026-05-13T11:00:00',
      machine_ref: m1, operator_ref: null, occupied_segments: [] };
    shortPlan.tasks = [tinyTask, mediumTask];
    shortPlan.task_count = 2;
    const screenTree = gantt(shortPlan);
    const tinyBtn = h.walk(screenTree).find(n => n.type === 'button' && n.props['data-plan-task'] === tinyTask.task_ref);
    assert(tinyBtn && tinyBtn.props.style.width === 1 && tinyBtn.props.style.left > 0, 'PlanGantt screen Bar clamps sub-pixel positive duration to 1px while keeping true left');
    const tinyFace = h.walk(tinyBtn).find(n => n.props && n.props.className === 'plan-bar-face');
    assert.strictEqual(tinyFace.props.style.padding, 0, 'Short bar face padding still checks true size');
    assert.strictEqual(tinyFace.props.style.borderWidth, 0, 'Short bar face border still checks true size');
    assert.strictEqual(h.text(tinyFace), '', 'Short bar omits inline text when true size < 28');

    // DenseRow Canvas：barWidth < 2 时 inset = 0 且 painted = Math.max(1, barWidth)；barWidth >= 2 保持原内缩公式。
    const shortFacts = h.prepare(M, shortPlan);
    const shortModel = M.layoutPrepared(M.selectPrepared(M.groupPrepared(shortFacts, 'machine'), '', false, false, shortFacts, null), 640);
    const paintCalls = [];
    const origPaintBar = GanttPresentationMod.paintBar;
    const origUseCanvasPaint = GanttPresentationMod.useCanvasPaint;
    GanttPresentationMod.paintBar = (_ctx, opts) => { paintCalls.push(opts); };
    GanttPresentationMod.useCanvasPaint = (_ref, paint, _palette) => {
      const colors = { primary: { fill: '#1', edge: '#2', ink: '#3' }, plan: { fill: '#1', edge: '#2', ink: '#3' },
        critical: { fill: '#1', edge: '#2', ink: '#3' }, success: { edge: '#4' }, overlap: { edge: '#5' }, gold: '#6', font: '12px sans-serif' };
      paint({}, 640, 56, colors);
    };
    try {
      const denseSelected = [], densePointer = [], denseSteps = [];
      const denseProps = selectedRef => ({ row: shortModel.rows[0], items: shortModel.rows[0].items, model: shortModel, width: 640, viewport: 640, left: 0,
        selectedRef, selectedBefore: false, selectedSegment: null, active: { related: new Set(), critical: new Set(), target: null },
        deliveryRisks: shortFacts.deliveryRisks, onSelect: (task, before, seg) => denseSelected.push([task.task_ref, before, seg]),
        onStep: (event, index) => denseSteps.push([event.key, index]), onPointer: (event, x, y, click) => densePointer.push([event && event.clientX, x, y, click]) });
      const dense = h.mount(DenseRow, denseProps(null));
      await dense.settle();
      const denseCanvas = h.walk(dense.tree).find(n => n.type === 'canvas');
      denseCanvas.dom.getBoundingClientRect = () => ({ left: 0, top: 0 });
      // 画布只报时间轴横坐标与行内纵坐标，命中交给 PlanGantt 的 pointer（与 DOM 行的轨道同一套 paintedBarsAt）；移出时不带事件。
      denseCanvas.props.onClick({ clientX: 122, clientY: 20 });
      denseCanvas.props.onMouseMove({ clientX: 123, clientY: 20 });
      denseCanvas.props.onMouseLeave();
      assert.deepEqual(densePointer, [[122, 122, 20, true], [123, 123, 20, false], [null, 0, 0, false]], 'DenseRow reports timeline x and row y to the shared pointer');
      // W4 R12 MINOR 3：7 天 640px 下 1 分钟短条画在 [121.90, 122.90)，x=122 命中，x=123 未命中。
      const shortScale = 640 / (shortModel.end - shortModel.start);
      const body = GanttPresentationMod.barBody.current;
      const hitRefs = (x, y = 20) => GanttPresentationMod.paintedBarsAt(shortModel.rows[0].items, x, y, body, shortModel.start, shortScale, true).map(item => item.task.task_ref);
      assert.deepEqual([hitRefs(122), hitRefs(123)], [[tinyTask.task_ref], []], 'The shared hit test resolves the 1px-clamped 1-minute bar at x=122 only');
      // 纵向与绘制同一份条身（当前安排 y=7、高 40）：条身上下缘之外不命中，上缘命中、下缘开区间。
      assert.deepEqual([hitRefs(122, 6), hitRefs(122, 7), hitRefs(122, 46), hitRefs(122, 47)], [[], [tinyTask.task_ref], [tinyTask.task_ref], []],
        'The shared hit test only resolves pointers inside the painted bar body');
      // 键盘：没有选中时当前下标为 -1，ArrowRight / Enter 落到第一条、End 落到最后一条；选中第二条后 ArrowLeft / Home 回到第一条、空格选定第二条。
      const key = (canvas, value) => canvas.props.onKeyDown({ key: value, preventDefault() {} });
      for (const value of ['ArrowRight', 'End', 'Enter']) key(denseCanvas, value);
      dense.unmount();
      const densePaint = paintCalls.splice(0);
      const picked = h.mount(DenseRow, denseProps(mediumTask.task_ref));
      await picked.settle();
      const pickedCanvas = h.walk(picked.tree).find(n => n.type === 'canvas');
      for (const value of ['ArrowLeft', 'Home', ' ']) key(pickedCanvas, value);
      picked.unmount();
      // 画布只报按键与当前下标（无选中时为 -1），逐条切换由 PlanGantt 用共同的 GanttPresentation.stepIndex 算。
      assert.deepEqual(denseSteps, [['ArrowRight', -1], ['End', -1], ['ArrowLeft', 1], ['Home', 1]], 'DenseRow reports the key and current index to the shared stepper');
      assert.deepEqual(denseSteps.map(([value, index]) => shortModel.rows[0].items[GanttPresentationMod.stepIndex(value, index, 2)].task.task_ref),
        [tinyTask.task_ref, mediumTask.task_ref, tinyTask.task_ref, tinyTask.task_ref], 'DenseRow arrows and Home / End step bar by bar');
      assert.strictEqual(GanttPresentationMod.stepIndex('Tab', 0, 2), undefined, 'Keys other than arrows / Home / End do not step');
      assert.deepEqual(denseSelected, [[tinyTask.task_ref, false, null], [mediumTask.task_ref, false, null]], 'DenseRow Enter / Space activate the current bar');
      assert.strictEqual(densePaint.length, 2);
      const scale = 640 / (shortModel.end - shortModel.start);
      const tinyItem = shortModel.rows[0].items[0], wideItem = shortModel.rows[0].items[1];
      const tinyX = (tinyItem.start - shortModel.start) * scale;
      const wideX = (wideItem.start - shortModel.start) * scale, wideW = (wideItem.end - wideItem.start) * scale;
      const wideInset = Math.min(2, wideW * 0.1);
      assert.strictEqual(densePaint[0].x, tinyX, 'DenseRow uses inset=0 when barWidth < 2');
      assert.strictEqual(densePaint[0].width, 1, 'DenseRow paints at least 1px when barWidth < 1');
      assert(Math.abs(densePaint[1].x - (wideX + wideInset)) < 1e-9, 'DenseRow preserves inset formula when barWidth >= 2');
      assert(Math.abs(densePaint[1].width - (wideW - wideInset * 2)) < 1e-9, 'DenseRow preserves painted width formula when barWidth >= 2');
      // 滚动偏移：画布左缘在时间轴 left 处，报出的横坐标加回 left，与绘制几何（barGeometry）同一坐标系。
      const scrolledPointer = [];
      const scrolledDense = h.mount(DenseRow, { row: shortModel.rows[0], items: shortModel.rows[0].items, model: shortModel, width: 640, viewport: 200, left: 100,
        selectedRef: null, selectedBefore: false, selectedSegment: null, active: { related: new Set(), critical: new Set(), target: null },
        deliveryRisks: shortFacts.deliveryRisks, onSelect() {}, onStep() {}, onPointer: (_event, x) => scrolledPointer.push(x) });
      await scrolledDense.settle();
      const scrolledCanvas = h.walk(scrolledDense.tree).find(n => n.type === 'canvas');
      scrolledCanvas.dom.getBoundingClientRect = () => ({ left: 10, top: 0 });
      scrolledCanvas.props.onClick({ clientX: 32, clientY: 20 }); // 32 - 10 + 100 = 122
      scrolledCanvas.props.onClick({ clientX: Math.floor(wideX + wideInset + 2) - 100 + 10, clientY: 20 });
      scrolledDense.unmount();
      assert.deepEqual(scrolledPointer.map(x => hitRefs(x)), [[tinyTask.task_ref], [mediumTask.task_ref]], 'DenseRow scrolled pointer matches painted bar coordinates');

      // RunCandidateGantt Lane：极短候选条同样保持至少 1px 可见宽，且 7 天 640px 下 x=122 点击与悬停精确命中。
      paintCalls.length = 0;
      const RunCandidateGanttMod = h.module('RunCandidateGantt.jsx').default;
      const RunCandidateModelMod = h.module('RunCandidateModel.js');
      const rcShort = {
        tasks: [{
          row_ref: h.reference(970), operation_ref: h.reference(971), batch_ref: h.reference(972), batch_label: 'B-SHORT',
          part_label: 'P1', sequence: 10, process_label: '一分钟候选', piece_id: null, source: 'internal', status: 'scheduled',
          start: '2026-05-12T08:00:00', end: '2026-05-12T08:01:00', event_kind: 'interval', duration_seconds: 60, occupies_resources: true,
          machine: { ref: m1, label: 'M1' }, operator: null, supplier: null, occupied_segments: [], occupied_machine_refs: [m1],
          occupied_operator_refs: [], retention_reason: 'none', quantity: 1, batch_quantity: 1, data_gaps: [],
          execution_at_generation: {}, reason: null,
        }],
        unplanned_operations: [],
        task_span: { start: spanStart, end: spanEnd },
        time_scope: { range_start: spanStart, range_end: spanEnd },
        delivery_risks: { summary: { closed_out_batch_count: 0, completed_actual_batch_count: 0 }, items: [] },
        gantt_graph: { state: 'unavailable', reason: 'test', nodes: [], critical_task_refs: [], critical_edges: [] },
        reference: false,
      };
      const rcSelected = [], origRO = h.runtime.ResizeObserver;
      let triggerResize = null;
      h.runtime.ResizeObserver = class { constructor(cb) { triggerResize = cb; } observe() {} disconnect() {} };
      try {
        const emptyBaseline = { enabled: false, result: null, retainedResult: null, error: null, busy: false, toggle() {}, retry() {} };
        const rcMounted = h.mount(RunCandidateGanttMod, { data: rcShort, prepared: h.prepare(RunCandidateModelMod, rcShort),
          canCompare: false, changedOps: new Set(), baseline: emptyBaseline, changedOnly: false, onChangedOnlyChange() {}, query: '', onQuery() {}, selected: null, selectedSegment: null, baselineSelected: null, locateRequest: null, onConsumeLocate() {}, onSelect: task => rcSelected.push(task && task.row_ref), onBaselineSelect() {}, expanded: false, onToggleExpanded() {}, subject: '候选' });
        await rcMounted.settle();
        // 让 RunCandidateGantt 的 owner 宽度对应 640px 轨道（labelWidth=156 -> clientWidth=796），精确复现 7 天 640px 下 x=122 命中。
        const rcScroll = h.walk(rcMounted.tree).find(n => n.props && n.props['data-candidate-gantt-scroll']);
        rcScroll.dom.clientWidth = 796;
        rcScroll.dom.clientHeight = 310;
        triggerResize();
        await rcMounted.settle();
        const rcCanvas = h.walk(rcMounted.tree).find(n => n.type === 'canvas' && n.props['data-candidate-lane']);
        assert.strictEqual(rcCanvas.props.style.width, 640, 'RunCandidateGantt track width is 640px');
        rcCanvas.dom.getBoundingClientRect = () => ({ left: 0, top: 0 });
        rcCanvas.props.onClick({ clientX: 122, clientY: 20 });
        rcCanvas.props.onMouseMove({ clientX: 122, clientY: 20 });
        await rcMounted.settle();
        assert(h.walk(rcMounted.tree).some(n => n.props && n.props.role === 'tooltip' && h.text(n).includes('一分钟候选')), 'RunCandidateGantt Lane hover at x=122 hits 1px-clamped 1-minute bar');
        rcCanvas.props.onMouseMove({ clientX: 123, clientY: 20 });
        await rcMounted.settle();
        assert(!h.walk(rcMounted.tree).some(n => n.props && n.props.role === 'tooltip'), 'RunCandidateGantt Lane hover at x=123 outside 1px bar clears tooltip');
        // 纵向与绘制同一份条身（GanttPresentation.barBody.current，y=7、高 40）：同一横坐标落在条身上方不命中。
        rcCanvas.props.onMouseMove({ clientX: 122, clientY: 3 });
        await rcMounted.settle();
        assert(!h.walk(rcMounted.tree).some(n => n.props && n.props.role === 'tooltip'), 'RunCandidateGantt Lane hover above the painted bar body hits nothing');
        rcMounted.unmount();
      } finally {
        h.runtime.ResizeObserver = origRO;
      }
      assert.deepEqual(rcSelected, [rcShort.tasks[0].row_ref], 'RunCandidateGantt Lane click at x=122 hits 1px-clamped 1-minute bar');
      assert(paintCalls.length >= 1, 'RunCandidateGantt Lane paints the short bar');
      assert(paintCalls.every(call => call.width === 1), 'RunCandidateGantt Lane clamps sub-pixel bar to 1px visible width');
      assert(paintCalls.every(call => call.lines.primary === ''), 'RunCandidateGantt Lane keeps text threshold on true barWidth');
    } finally {
      GanttPresentationMod.paintBar = origPaintBar;
      GanttPresentationMod.useCanvasPaint = origUseCanvasPaint;
    }

    // W4 R13 MINOR 4 & OD 8：视口裁剪、DOM/Canvas 绘制、鼠标命中与连线可见性统一到同一像素几何，且消除 .plan-bar-face CSS 二次内缩。
    {
      const cssFoundation = h.styles();
      assert(cssFoundation.includes('.plan-bar-face { position:absolute; inset:0;'), '.plan-bar-face uses inset:0 without CSS double-inset');
      assert(!/\.plan-bar-face\s*\{[^}]*min\(2px/.test(cssFoundation), '.plan-bar-face no longer applies CSS double-inset');
      assert.strictEqual(M.visibleItems, undefined, 'Legacy time-only PlanGanttModel.visibleItems is removed');
      assert.strictEqual(typeof M.firstIntersecting, 'function', 'PlanGanttModel exports shared firstIntersecting');
      // 7 天宽 1280px 滚到 left=244px：1 分钟短条 rawX≈243.8095px、rawWidth≈0.1270px，绘制像素 [243.8095, 244.8095) 仍与视口 [244, 884) 相交。
      const width1280 = 1280;
      const model1280 = M.layoutPrepared(M.selectPrepared(M.groupPrepared(shortFacts, 'machine'), '', false, false, shortFacts, null), width1280);
      const scale1280 = width1280 / (model1280.end - model1280.start);
      const laneItems = model1280.rows[0].items;
      const tinyGeom = GanttPresentationMod.barGeometry(laneItems[0].start, laneItems[0].end, model1280.start, scale1280, true);
      const medGeom = GanttPresentationMod.barGeometry(laneItems[1].start, laneItems[1].end, model1280.start, scale1280, true);
      assert(tinyGeom.x > 243 && tinyGeom.x < 244 && tinyGeom.width === 1 && tinyGeom.x + tinyGeom.width > 244,
        '1-minute bar at 1280px extends from ~243.81px to ~244.81px');
      assert.strictEqual(GanttPresentationMod.isBarPaintedInViewport(laneItems[0].start, laneItems[0].end, 244, 884, model1280.start, scale1280, true), true);
      assert.strictEqual(GanttPresentationMod.isBarPaintedInViewport(laneItems[0].start, laneItems[0].end, 245, 885, model1280.start, scale1280, true), false);
      const visibleAt244Inset = GanttPresentationMod.visiblePaintedItems(laneItems, 244, 884, model1280.start, scale1280, true);
      const visibleAt244NoInset = GanttPresentationMod.visiblePaintedItems(laneItems, 244, 884, model1280.start, scale1280, false);
      const visibleAt245Inset = GanttPresentationMod.visiblePaintedItems(laneItems, 245, 885, model1280.start, scale1280, true);
      assert.strictEqual(visibleAt244Inset[0].task.task_ref, tinyTask.task_ref, 'visiblePaintedItems(withInset=true) keeps 1px bar at left=244');
      assert.strictEqual(visibleAt244NoInset[0].task.task_ref, tinyTask.task_ref, 'visiblePaintedItems(withInset=false) keeps 1px bar at left=244');
      assert(!visibleAt245Inset.some(item => item.task.task_ref === tinyTask.task_ref), 'visiblePaintedItems drops 1px bar once left=245 passes 244.81');
      assert.deepEqual(GanttPresentationMod.paintedBarsAt(visibleAt244Inset, 244.5, 20, GanttPresentationMod.barBody.current, model1280.start, scale1280, true).map(item => item.task.task_ref), [tinyTask.task_ref],
        'paintedBarsAt hits the same 1px bar at pointerX=244.5');
      // PlanGantt DOM 宽条与短条均直接走 barGeometry(..., true)，不再被 CSS 二次内缩。
      const medBtn = h.walk(screenTree).find(n => n.type === 'button' && n.props['data-plan-task'] === mediumTask.task_ref);
      const screenScale = (1000 - 170) / (model1280.end - model1280.start);
      const expectedMed = GanttPresentationMod.barGeometry(laneItems[1].start, laneItems[1].end, model1280.start, screenScale, true);
      assert(Math.abs(medBtn.props.style.left - expectedMed.x) < 1e-9 && Math.abs(medBtn.props.style.width - expectedMed.width) < 1e-9,
        'PlanGantt screen Bar applies barGeometry(withInset=true) once in JS');
      // GanttGraph.paths 与绘条同一像素可见判定：left=244 时短条可见并绘制连线，left=245 时短条与连线同步消失。
      const shortGraph = { state: 'available', reason: null, scope: 'full_plan',
        nodes: [
          { task_ref: tinyTask.task_ref, operation_ref: tinyTask.operation_ref, batch_id: tinyTask.batch_id, piece_id: null, sequence: 10, process_label: tinyTask.process_label, predecessor_operation_refs: [] },
          { task_ref: mediumTask.task_ref, operation_ref: mediumTask.operation_ref, batch_id: mediumTask.batch_id, piece_id: null, sequence: 20, process_label: mediumTask.process_label, predecessor_operation_refs: [tinyTask.operation_ref] },
        ],
        critical_task_refs: [tinyTask.task_ref, mediumTask.task_ref],
        critical_edges: [{ from_task_ref: tinyTask.task_ref, to_task_ref: mediumTask.task_ref, edge_type: 'process' }] };
      const GanttGraphMod = h.module('GanttGraph.js');
      const shortActive = GanttGraphMod.selection(GanttGraphMod.create(shortGraph), { enabled: true, targetRef: tinyTask.task_ref });
      const shortLocIndex = GanttGraphMod.locationIndex(GanttGraphMod.locations(model1280));
      assert.strictEqual(GanttGraphMod.paths(shortActive, model1280, width1280, { left: 244, top: 0, width: 640, height: 100 }, { locationIndex: shortLocIndex, withInset: true }).paths.length, 1,
        'GanttGraph.paths keeps connector anchored while 1px bar is visible at left=244');
      assert.strictEqual(GanttGraphMod.paths(shortActive, model1280, width1280, { left: 245, top: 0, width: 640, height: 100 }, { locationIndex: shortLocIndex, withInset: true }).paths.length, 0,
        'GanttGraph.paths drops connector once 1px bar leaves viewport at left=245');
      assert(medGeom.rawWidth > medGeom.width, 'Wide bar retains inset gap in barGeometry(withInset=true)');
    }

    // OD 25：RunCandidateGantt 打印态通过 GanttGraphLayer.bucketPaths 一次性按泳道预分桶，Lines 不再做每行全量 filter。
    const GanttGraphLayerMod = h.module('GanttGraphLayer.jsx');
    const RunCandidateGanttMod = h.module('RunCandidateGantt.jsx').default;
    const RunCandidateModelMod = h.module('RunCandidateModel.js');
    const m3 = h.reference(203);
    const rcPrint = {
      tasks: [
        { row_ref: h.reference(980), operation_ref: h.reference(981), batch_ref: h.reference(982), batch_label: 'B-P',
          part_label: 'P1', sequence: 10, process_label: 'Op1', piece_id: null, source: 'internal', status: 'scheduled',
          start: '2026-05-11T08:00:00', end: '2026-05-11T10:00:00', event_kind: 'interval', duration_seconds: 7200, occupies_resources: true,
          machine: { ref: m1, label: 'M1' }, operator: null, supplier: null, occupied_segments: [], occupied_machine_refs: [m1],
          occupied_operator_refs: [], retention_reason: 'none', quantity: 1, batch_quantity: 1, data_gaps: [], execution_at_generation: {}, reason: null },
        { row_ref: h.reference(983), operation_ref: h.reference(984), batch_ref: h.reference(982), batch_label: 'B-P',
          part_label: 'P1', sequence: 20, process_label: 'Op2', piece_id: null, source: 'internal', status: 'scheduled',
          start: '2026-05-11T10:00:00', end: '2026-05-11T12:00:00', event_kind: 'interval', duration_seconds: 7200, occupies_resources: true,
          machine: { ref: m2, label: 'M2' }, operator: null, supplier: null, occupied_segments: [], occupied_machine_refs: [m2],
          occupied_operator_refs: [], retention_reason: 'none', quantity: 1, batch_quantity: 1, data_gaps: [], execution_at_generation: {}, reason: null },
        { row_ref: h.reference(985), operation_ref: h.reference(986), batch_ref: h.reference(987), batch_label: 'B-Q',
          part_label: 'P2', sequence: 10, process_label: 'Op3', piece_id: null, source: 'internal', status: 'scheduled',
          start: '2026-05-11T08:00:00', end: '2026-05-11T12:00:00', event_kind: 'interval', duration_seconds: 14400, occupies_resources: true,
          machine: { ref: m3, label: 'M3' }, operator: null, supplier: null, occupied_segments: [], occupied_machine_refs: [m3],
          occupied_operator_refs: [], retention_reason: 'none', quantity: 1, batch_quantity: 1, data_gaps: [], execution_at_generation: {}, reason: null },
      ],
      unplanned_operations: [],
      task_span: { start: '2026-05-11T08:00:00', end: '2026-05-11T12:00:00' },
      time_scope: { range_start: '2026-05-11T08:00:00', range_end: '2026-05-11T12:00:00' },
      delivery_risks: { summary: { closed_out_batch_count: 0, completed_actual_batch_count: 0 }, items: [] },
      gantt_graph: {
        state: 'available', reason: null, scope: 'full_candidate', nodes_complete: true,
        nodes: [
          { task_ref: h.reference(980), operation_ref: h.reference(981), batch_id: 'B-P', piece_id: null, sequence: 10, process_label: 'Op1', start: '2026-05-11T08:00:00', end: '2026-05-11T10:00:00', predecessor_operation_refs: [] },
          { task_ref: h.reference(983), operation_ref: h.reference(984), batch_id: 'B-P', piece_id: null, sequence: 20, process_label: 'Op2', start: '2026-05-11T10:00:00', end: '2026-05-11T12:00:00', predecessor_operation_refs: [h.reference(981)] },
        ],
        critical_task_refs: [h.reference(980), h.reference(983)],
        critical_edges: [{ from_task_ref: h.reference(980), to_task_ref: h.reference(983), edge_type: 'process' }],
      },
      reference: false,
    };
    const origBucketPaths = GanttGraphLayerMod.bucketPaths;
    let bucketCalls = 0;
    GanttGraphLayerMod.bucketPaths = (...args) => { bucketCalls++; return origBucketPaths(...args); };
    Controls.usePrintLayout = () => true;
    try {
      const emptyBaseline = { enabled: false, result: null, retainedResult: null, error: null, busy: false, toggle() {}, retry() {} };
      const rcPrintTree = h.render(RunCandidateGanttMod, { data: rcPrint, prepared: h.prepare(RunCandidateModelMod, rcPrint),
        canCompare: false, changedOps: new Set(), baseline: emptyBaseline, changedOnly: false, onChangedOnlyChange() {}, query: '', onQuery() {}, selected: rcPrint.tasks[0], selectedSegment: null, baselineSelected: null, locateRequest: null, onConsumeLocate() {}, onSelect() {}, onBaselineSelect() {}, expanded: false, onToggleExpanded() {}, subject: '候选' });
      assert.strictEqual(bucketCalls, 1, 'RunCandidateGantt print mode buckets geometry.paths once across all lanes');
      const rcLanes = h.walk(rcPrintTree).filter(n => n.type === 'div' && String(n.props.className).split(/\s+/).includes('rc-lane'));
      assert.strictEqual(rcLanes.length, 3);
      const laneEdgeCounts = rcLanes.map(lane => h.walk(lane).filter(n => n.type === 'path' && n.props['data-gantt-edge']).length);
      assert.deepEqual(laneEdgeCounts, [1, 1, 0], 'Pre-bucketed connector appears only in M1 and M2, never leaking into M3');
    } finally {
      GanttGraphLayerMod.bucketPaths = origBucketPaths;
      Controls.usePrintLayout = oldPrint;
    }
  }

  // 负荷投影不可用或部分可用时写出后端给的原因，可用时不写。
  const issueData = h.fixture(), message = '设备人员和日期的组合太多，算不完。请缩小时间范围后重试。';
  const shown = state => {
    issueData.projections.occupancy = { state, resources: [], issues: [{ code: 'calendar_cell_limit', message }] };
    return h.walk(gantt(issueData)).some(node => node.props.role === 'status' && h.text(node) === message);
  };
  assert.deepEqual(['unavailable', 'partial', 'available'].map(shown), [true, true, false]);

  // 图模型去冗余断言：ActualGanttModel.graphLocations 显式带 split: false，RunCandidateModel.selectPrepared 去除无人读的 group.items。
  const ActualGanttModel = h.module('ActualGanttModel.js');
  const actualPrepared = ActualGanttModel.prepare({
    items: [{
      task: { task_ref: h.reference(901), batch_id: 'B-A', sequence: 10, process_label: '车削', piece_id: null,
        start: at('08:00:00'), end: at('09:00:00'), machine_ref: m1, operator_ref: null, quantity: 10, batch_quantity: 10,
        quantity_reason: null, event_kind: 'interval', duration_seconds: 3600, occupies_resources: true },
      execution: { execution_state: 'unreported', confirmed_finish: null, known_completed_quantity: 0, remaining_quantity: 10, completion_basis: null, data_gaps: [], reports: [] },
      deviation: { complete: false, finish_deviation_minutes: null, finish_late: false, unclosed: false },
    }],
    resources: [{ ref: m1, label: 'M1', business_code: 'M1' }],
    axis_span: { start: at('08:00:00'), end: at('09:00:00') },
  }, at('08:30:00'));
  const actualModel = ActualGanttModel.layoutPrepared(ActualGanttModel.selectPrepared(ActualGanttModel.groupPrepared(actualPrepared, 'machine'), { query: '', late: 'all', feedback: 'all', onlySelected: false, selected: null }), {});
  const emptyGraphIdx = h.module('GanttGraph.js').create({ state: 'unavailable', nodes: [], critical_task_refs: [], critical_edges: [] });
  assert.strictEqual(ActualGanttModel.graphLocations.length, 2, 'OD8: ActualGanttModel.graphLocations requires explicit graph without default');
  const actualEndpoint = ActualGanttModel.graphLocations(actualModel, emptyGraphIdx).get(h.reference(901));
  assert.strictEqual(actualEndpoint.split, false, 'ActualGanttModel.graphLocations explicitly sets split: false');
  const RunCandidateModel = h.module('RunCandidateModel.js');
  const rcPrepared = RunCandidateModel.prepare({
    tasks: [{
      row_ref: h.reference(910), operation_ref: h.reference(911), batch_ref: h.reference(912), batch_label: 'B-RC',
      part_label: 'P1', sequence: 10, process_label: 'Pt', piece_id: null, source: 'internal', status: 'scheduled',
      start: at('08:00:00'), end: at('08:00:00'), event_kind: 'point', duration_seconds: 0, occupies_resources: false,
      machine: { ref: m1, label: 'M1' }, operator: null, supplier: null, occupied_segments: [], occupied_machine_refs: [],
      occupied_operator_refs: [], retention_reason: 'none', quantity: 1, batch_quantity: 1, data_gaps: [],
      execution_at_generation: {}, reason: null,
    }],
    unplanned_operations: [],
    task_span: { start: at('08:00:00'), end: at('08:00:00') },
    time_scope: { range_start: at('08:00:00'), range_end: at('09:00:00') },
  });
  const rcGrouped = RunCandidateModel.groupPrepared(rcPrepared, 'machine', null);
  assert.strictEqual('items' in rcGrouped.groups.get(m1), false, 'RunCandidateModel.groupPrepared omits unused group.items');
  const rcSelected = RunCandidateModel.selectPrepared(rcGrouped, '', null);
  const rcGroup = rcSelected.groups.get(m1);
  assert.strictEqual('items' in rcGroup, false, 'RunCandidateModel.selectPrepared omits unused group.items');
  assert.equal(RunCandidateModel.groupRows(rcGroup, rcPrepared.range.start, rcPrepared.range.end, 640).length, 1, 'Point rows are laid out from full group.points and filtered by shownPoints');
  const GanttPresentationMod = h.module('GanttPresentation.js');
  assert.strictEqual('PRINT_TIER_HEIGHT' in GanttPresentationMod, false, 'GanttPresentation omits unconsumed PRINT_TIER_HEIGHT export');
  assert.strictEqual('PRINT_OVERFLOW_BAND_TIERS' in GanttPresentationMod, false, 'GanttPresentation omits unconsumed PRINT_OVERFLOW_BAND_TIERS export');
  assert.strictEqual('printLabelPlacer' in GanttPresentationMod, false, 'GanttPresentation omits internal printLabelPlacer export');
  const shortOverflowItems = Array.from({ length: 10 }, (_, idx) => ({
    task: { task_ref: h.reference(930 + idx) }, start: idx * 5, end: idx * 5 + 5, baseline: true,
  }));
  const shortOverflowLayout = GanttPresentationMod.layoutPrintLane({ before: true, point: false, label: 'M1' }, shortOverflowItems, { start: 0, end: 10000 }, 640, item => shortOverflowItems.indexOf(item) + 1, 170);
  const shortOverflow125 = GanttPresentationMod.layoutPrintLane({ before: true, point: false, label: 'M1' }, shortOverflowItems, { start: 0, end: 10000 }, 640, item => shortOverflowItems.indexOf(item) + 1, 125);
  assert(shortOverflowLayout.overflowBands.length >= 1, 'Short baseline overflow creates continuation band');
  assert(shortOverflowLayout.overflowBands.every(band => band.height >= 22), 'Single-line baseline continuation band under 170px allocates safe logical height');
  assert(shortOverflow125.overflowBands.every(band => band.height >= 34), 'Two-line baseline continuation band under 125px expands beyond single-line height');
  let expectedY = shortOverflowLayout.baseHeight;
  for (const band of shortOverflowLayout.overflowBands) {
    assert.strictEqual(band.y, expectedY, 'Overflow band y accumulates continuously without seam drift');
    assert(band.labels.every(b => b.y >= 2 && b.y + b.height <= band.height), 'Overflow band label y stays inside local band coordinates');
    expectedY += band.height;
  }
  assert.strictEqual(shortOverflowLayout.height, expectedY, 'Layout total height equals baseHeight plus accumulated overflow band heights');
  // 词元折行高度估算：中英混排含多段英文整词时按词换行估算，125px/170px 下续带高度足以覆盖真实折行无裁切；
  // 即使超长设备名把满 8 层续带撑过 116px，下一续带首个图号仍按 localTier 落在局部 y=2，绝不出现负偏移。
  const longName = '高精度大型五轴联动龙门铣削加工中心一车间北侧产线01号设备组';
  const mixedName = '高精度五轴 CNC-Machining Center North-Workshop Line01 精密龙门铣削加工中心 Heavy-Duty Unit-2026';
  const longOverflowItems = Array.from({ length: 18 }, (_, idx) => ({
    task: { task_ref: h.reference(940 + idx) }, start: idx * 3, end: idx * 3 + 3, baseline: false,
  }));
  const longLabel170 = GanttPresentationMod.layoutPrintLane({ before: false, point: false, label: longName }, longOverflowItems, { start: 0, end: 10000 }, 640, item => longOverflowItems.indexOf(item) + 1, 170);
  const longLabel125 = GanttPresentationMod.layoutPrintLane({ before: false, point: false, label: longName }, longOverflowItems, { start: 0, end: 10000 }, 640, item => longOverflowItems.indexOf(item) + 1, 125);
  assert(longLabel170.overflowBands.length >= 1 && longLabel170.overflowBands[0].height > 28, 'Long 3-line device name expands overflow band height beyond 28 under 170px label column');
  assert(longLabel125.overflowBands[0].height > longLabel170.overflowBands[0].height, 'Compact 125px label column allocates taller continuation band than 170px for the same long label');
  const mixed125 = GanttPresentationMod.layoutPrintLane({ before: false, point: false, label: mixedName }, longOverflowItems, { start: 0, end: 10000 }, 640, item => longOverflowItems.indexOf(item) + 1, 125);
  const mixed170 = GanttPresentationMod.layoutPrintLane({ before: false, point: false, label: mixedName }, longOverflowItems, { start: 0, end: 10000 }, 640, item => longOverflowItems.indexOf(item) + 1, 170);
  assert(mixed125.overflowBands[0].height >= 100 && mixed170.overflowBands[0].height >= 70,
    'Word-aware wrapping reserves sufficient continuation band height for 6-line mixed CJK/ASCII labels');
  const multiBandItems = Array.from({ length: 40 }, (_, idx) => ({
    task: { task_ref: h.reference(950 + idx) }, start: idx * 2, end: idx * 2 + 2, baseline: false,
  }));
  const ultraLongName = longName.repeat(4);
  const multiBandLayout = GanttPresentationMod.layoutPrintLane({ before: false, point: false, label: ultraLongName }, multiBandItems, { start: 0, end: 10000 }, 640, item => multiBandItems.indexOf(item) + 1, 125);
  assert(multiBandLayout.overflowBands.length >= 2, '40 tiny operations produce multiple overflow continuation bands');
  assert(multiBandLayout.overflowBands[0].height > 116, 'Ultra-long label expands a full 8-tier band past 116 logical height');
  let multiExpectedY = multiBandLayout.baseHeight;
  for (const band of multiBandLayout.overflowBands) {
    assert.strictEqual(band.y, multiExpectedY, 'Multi-band overflow seam accumulates without drift');
    assert.strictEqual(band.labels[0].y, 2, 'First label in every continuation band anchors at localTier=0 (y=2), never negative');
    assert(band.labels.every(b => b.y >= 2 && b.y + b.height <= band.height), 'All overflow labels remain strictly within their band bounds');
    multiExpectedY += band.height;
  }
  assert.strictEqual(multiBandLayout.height, multiExpectedY);
  const sampleLayout = GanttPresentationMod.layoutPrintLane({ before: false, point: false, label: 'M1' }, [
    { task: { task_ref: h.reference(920) }, start: 0, end: 100, baseline: false },
  ], { start: 0, end: 200 }, 640, () => 1, 170);
  assert.strictEqual('baseTiers' in sampleLayout, false);
  assert.strictEqual('badge' in sampleLayout.marks[0], false);
  assert.strictEqual('y' in sampleLayout.marks[0].inline, false);
  assert.strictEqual('width' in sampleLayout.marks[0].inline, false);

  // A1 ② + AOD BM-12: 现场实际甘特多段 execution_seed 冻结段级关键链（graphLocations/Chain/GanttGraphLayer key）与 PlanGanttModel.hasConflict 必传 segIndex。
  {
    const ActualGanttControls = h.module('ActualGanttControls.jsx');
    const GanttGraphMod = h.module('GanttGraph.js');
    const GanttGraphLayer = h.module('GanttGraphLayer.jsx');
    const PlanGanttModel = h.module('PlanGanttModel.js');
    assert.strictEqual(PlanGanttModel.hasConflict.length, 3, 'AOD BM-12: PlanGanttModel.hasConflict requires explicit segIndex without default');

    const tA = h.reference(961), tB = h.reference(962), tC = h.reference(963), tD = h.reference(964);
    const m1r = h.reference(971), m2r = h.reference(972), o1r = h.reference(973), o2r = h.reference(974);
    const mkTask = (ref, seq, startH, endH, machineRef, operatorRef = o1r) => ({
      task_ref: ref, operation_ref: h.reference(980 + seq), batch_id: 'B-SEG', sequence: seq, process_label: '工序' + seq, piece_id: null,
      start: at(startH + ':00:00'), end: at(endH + ':00:00'), machine_ref: machineRef, operator_ref: operatorRef,
      quantity: 10, batch_quantity: 10, quantity_reason: null, event_kind: 'interval', duration_seconds: (endH - startH) * 3600, occupies_resources: true,
    });
    const mkReport = (ref, startH, endH, machineRef, operatorRef = o1r) => ({
      report_ref: ref, report_no: 'R-' + startH, actual_start: at(startH + ':00:00'), actual_end: endH ? at(endH + ':00:00') : null,
      actual_machine_ref: machineRef, actual_operator_ref: operatorRef, completed_quantity: 5, effective_processing_hours: 1, effective_processing_hours_exact: null, remark: '',
    });
    const segPrepared = ActualGanttModel.prepare({
      items: [
        {
          task: mkTask(tA, 10, '08', '12', m1r, o1r),
          execution: {
            execution_state: 'complete', confirmed_finish: at('13:00:00'), known_completed_quantity: 10, remaining_quantity: 0, completion_basis: 'reports', data_gaps: [],
            // 含未排序冻结段 + 零时长点报工 + 计划落库后额外补录的 12-13 报工：关键链严格绑定冻结 segments，不被额外报工带偏。
            reports: [
              mkReport(h.reference(991), '11', '12', m2r, o2r),
              mkReport(h.reference(992), '09', '09', m1r, o1r),
              mkReport(h.reference(993), '08', '09', m1r, o1r),
              mkReport(h.reference(997), '12', '13', m2r, o2r),
            ],
          },
          deviation: { complete: true, finish_deviation_minutes: 0, finish_late: false, unclosed: false },
        },
        {
          task: mkTask(tB, 20, '09', '10', m1r, o1r),
          execution: { execution_state: 'complete', confirmed_finish: at('10:00:00'), known_completed_quantity: 10, remaining_quantity: 0, completion_basis: 'reports', data_gaps: [], reports: [mkReport(h.reference(994), '09', '10', m1r, o1r)] },
          deviation: { complete: true, finish_deviation_minutes: 0, finish_late: false, unclosed: false },
        },
        {
          task: mkTask(tC, 30, '10', '11', m2r, o2r),
          execution: { execution_state: 'complete', confirmed_finish: at('11:00:00'), known_completed_quantity: 10, remaining_quantity: 0, completion_basis: 'reports', data_gaps: [], reports: [mkReport(h.reference(995), '10', '11', m2r, o2r)] },
          deviation: { complete: true, finish_deviation_minutes: 0, finish_late: false, unclosed: false },
        },
        {
          task: mkTask(tD, 40, '12', '13', m2r, o2r),
          execution: { execution_state: 'complete', confirmed_finish: at('13:00:00'), known_completed_quantity: 10, remaining_quantity: 0, completion_basis: 'reports', data_gaps: [], reports: [mkReport(h.reference(996), '12', '13', m2r, o2r)] },
          deviation: { complete: true, finish_deviation_minutes: 0, finish_late: false, unclosed: false },
        },
      ],
      resources: [{ ref: m1r, label: 'M1', business_code: 'M1' }, { ref: m2r, label: 'M2', business_code: 'M2' },
        { ref: o1r, label: 'O1', business_code: 'O1' }, { ref: o2r, label: 'O2', business_code: 'O2' }],
      axis_span: { start: at('08:00:00'), end: at('13:00:00') },
    }, at('13:00:00'));
    const segModel = ActualGanttModel.layoutPrepared(ActualGanttModel.selectPrepared(ActualGanttModel.groupPrepared(segPrepared, 'machine'), { query: '', late: 'all', feedback: 'all', onlySelected: false, selected: null }), {});
    const critEdges = [
      { from_task_ref: tA, from_segment: 0, to_task_ref: tB, edge_type: 'machine' },
      { from_task_ref: tB, to_task_ref: tC, edge_type: 'process' },
      { from_task_ref: tC, to_task_ref: tA, to_segment: 1, edge_type: 'machine' },
      { from_task_ref: tA, from_segment: 1, to_task_ref: tD, edge_type: 'operator' },
    ];
    const mkPlannedNode = (ref, seq, startH, endH, machineRef, operatorRef, preds = [], extra = {}) => ({
      ...mkTask(ref, seq, startH, endH, machineRef, operatorRef), basis_kind: 'planned', predecessor_operation_refs: preds,
      reservation: { start: at(startH + ':00:00'), end: at(endH + ':00:00'), machine_ref: machineRef, operator_ref: operatorRef, retention_reason: extra.retention_reason || 'none' }, ...extra,
    });
    const segGraph = {
      state: 'available',
      nodes: [
        {
          ...mkTask(tA, 10, '08', '12', m1r, o1r),
          basis_kind: 'execution_seed',
          entry_report_ref: h.reference(993),
          exit_report_ref: h.reference(991),
          segments: [
            { start: at('08:00:00'), end: at('09:00:00'), machine_ref: m1r, operator_ref: o1r, report_ref: h.reference(993) },
            { start: at('11:00:00'), end: at('12:00:00'), machine_ref: m2r, operator_ref: o2r, report_ref: h.reference(991) },
          ],
          predecessor_operation_refs: [],
        },
        mkPlannedNode(tB, 20, '09', '10', m1r, o1r),
        mkPlannedNode(tC, 30, '10', '11', m2r, o2r, [h.reference(980 + 20)]),
        mkPlannedNode(tD, 40, '12', '13', m2r, o2r),
      ],
      critical_task_refs: [tA, tB, tC, tD],
      critical_edges: critEdges,
    };
    const segIndex = GanttGraphMod.create(segGraph);
    const segPoints = ActualGanttModel.graphLocations(segModel, segIndex);
    const ptA = segPoints.get(tA);
    assert.strictEqual(ptA.split, false, 'A1: related live endpoint stays unsplit');
    assert.strictEqual(ptA.segments, null);
    assert.strictEqual(ptA.criticalSplit, true, 'A1: multi-segment execution_seed sets criticalSplit=true');
    assert.strictEqual(ptA.criticalSegments.size, 2, 'A1: registers only the 2 frozen segments, ignoring post-adoption 12-13 report');
    assert.strictEqual(ptA.criticalOut.end, ptA.criticalSegments.get(1).end, 'A1: criticalOut stays on frozen seg 1 (12:00), not post-adoption 13:00');
    assert(ptA.out.end > ptA.criticalOut.end, 'A1: live related out still reflects post-adoption 13:00 report');
    assert(ptA.criticalSegments.get(0).end <= ptA.criticalSegments.get(1).start, 'A1: frozen seg 0 precedes seg 1');

    const segActive = GanttGraphMod.selection(segIndex, { enabled: true });
    const segPaths = GanttGraphMod.paths(segActive, segModel, 1000, { left: 0, top: 0, width: 1000, height: segModel.height }, { locationIndex: GanttGraphMod.locationIndex(segPoints) });
    assert.strictEqual(segPaths.paths.length, 4, 'A1: draws all 4 segment-level critical edges');
    // A(seg 0, ends 09:00) -> B(starts 09:00) must go forward (no backward detour H(a+6) V(detourY))
    const edgeAB = segPaths.paths.find(p => p.from_task_ref === tA && p.to_task_ref === tB);
    assert(edgeAB && !edgeAB.d.includes('H' + ((ptA.criticalSegments.get(0).end - segModel.start) / (segModel.end - segModel.start) * 1000 + 6)), 'A1: A(seg 0)->B connects forward from frozen seg 0 end without backward detour');

    // ActualGanttControls.Chain preserves all 4 edge reasons across re-entered task A, displays segment labels, and passes (ref, segIndex) to onLocate.
    const locatedCalls = [];
    const chainTree = h.render(ActualGanttControls.Chain, { index: segIndex, model: segModel, criticalVisible: segPaths.criticalVisible, selected: tA, report: h.reference(991), onLocate: (ref, segIndex) => locatedCalls.push([ref, segIndex]) });
    const chainNodes = h.walk(chainTree).filter(node => node.props['data-chain-node']);
    const chainReasons = h.walk(chainTree).filter(node => node.props['data-chain-edge-reason']);
    assert.deepEqual(chainNodes.map(n => n.props['data-chain-node']), [tA, tB, tC, tA, tD], 'A1: Chain lists all 5 ordered step nodes including revisited segmented task');
    assert.deepEqual(chainNodes.map(n => n.props['data-chain-segment']), [0, undefined, undefined, 1, undefined], 'A1: Chain annotates segment steps on multi-segment execution_seed');
    assert(h.text(chainNodes[0]).includes('第 1 / 2 段实占') && h.text(chainNodes[3]).includes('第 2 / 2 段实占'), 'A1: Chain displays segment ordinal text');
    assert.strictEqual(chainReasons.length, 4, 'A1: Chain shows all 4 edge reasons');
    assert(h.text(chainTree).includes('筛选范围内 4 / 4 道关键工序 · 画面可见 4 道'), '关键链按工序去重，不重复计入返工段');
    assert.deepEqual(chainNodes.filter(n => n.props['aria-current'] === 'step').map(n => n.props['data-chain-segment']), [1], '只选中相应报工段');
    chainNodes.forEach(node => node.props.onClick({ currentTarget: {} }));
    assert.deepEqual(locatedCalls, [[tA, 0], [tB, null], [tC, null], [tA, 1], [tD, null]], 'MINOR 6: Chain click forwards (taskRef, segIndex) to onLocate');

    // Batch 5 R3 #6: ActualGanttControls.Chain 展开含转机续占尾段（N=1 from_segment=1）的关键链显示“第 2 / 2 段计划”且转发 (taskRef, 1)。
    {
      const tailRef = h.reference(971), nextRef = h.reference(972);
      const tailGraph = GanttGraphMod.create({
        state: 'available',
        nodes: [
          mkPlannedNode(tailRef, 10, '13', '15', m2r, o2r, [], {
            retention_reason: 'wip_continuation',
            segments: [{ start: at('08:00:00'), end: at('10:00:00'), machine_ref: m1r, operator_ref: o1r, report_ref: h.reference(993) }],
          }),
          mkPlannedNode(nextRef, 20, '15', '17', m2r, o2r, [h.reference(980 + 10)]),
        ],
        critical_task_refs: [tailRef, nextRef],
        critical_edges: [{ from_task_ref: tailRef, to_task_ref: nextRef, edge_type: 'machine', from_segment: 1 }],
      });
      const tailLocated = [];
      const tailChainTree = h.render(ActualGanttControls.Chain, { index: tailGraph, criticalVisible: 2, model: { shownRefs: new Set([tailRef, nextRef]) }, onLocate: (r, s) => tailLocated.push([r, s]) });
      const tailNodes = h.walk(tailChainTree).filter(node => node.props['data-chain-node']);
      assert.equal(tailNodes.length, 2);
      assert(h.text(tailNodes[0]).includes('第 2 / 2 段计划') && h.text(tailNodes[0]).includes('13:00') && h.text(tailNodes[0]).includes('15:00'));
      tailNodes[0].props.onClick({ currentTarget: {} });
      assert.deepEqual(tailLocated, [[tailRef, 1]]);
    }

    // Batch 5 R4 A7 + C-03 & A-01①: 08:00 开工未结束报工（partial，完成 5/10 件）在 10:00 暂停让机（冻结段 08:00–10:00）、
    // 下一急单 B 在 M1 上 10:00–16:00 接用并成为全盘最晚完工瓶颈时，设备、人员、批次三视图的关键链交接边均绑定真实绘制标记：
    // 仅当真实开放报工菱形在视口内时才从 10:00 横坐标出边，另一资源 M2 的原计划条入镜绝不幽灵激活 M1 交接边。
    {
      const PointGanttModel = h.module('PointGanttModel.js');
      const tPaused = h.reference(975), tRush = h.reference(976), openReportRef = h.reference(977);
      const ms08 = PointGanttModel.instant(at('08:00:00'));
      const ms10 = PointGanttModel.instant(at('10:00:00'));
      const ms13 = PointGanttModel.instant(at('13:00:00'));
      const ms15 = PointGanttModel.instant(at('15:00:00'));
      const pausedTask = { ...mkTask(tPaused, 10, '13', '15', m2r, o2r), batch_id: 'B-PAUSED' };
      const rushTask = { ...mkTask(tRush, 20, '10', '16', m1r, o1r), batch_id: 'B-RUSH' };
      const pausedPrepared = ActualGanttModel.prepare({
        items: [
          {
            task: pausedTask,
            execution: {
              execution_state: 'partial', confirmed_finish: null, known_completed_quantity: 5, remaining_quantity: 5, completion_basis: null, data_gaps: [],
              reports: [mkReport(openReportRef, '08', null, m1r, o1r)],
            },
            deviation: { complete: false, finish_deviation_minutes: null, finish_late: false, unclosed: false },
          },
          {
            task: rushTask,
            execution: { execution_state: 'unreported', confirmed_finish: null, known_completed_quantity: 0, remaining_quantity: 10, completion_basis: null, data_gaps: [], reports: [] },
            deviation: { complete: false, finish_deviation_minutes: null, finish_late: false, unclosed: false },
          },
        ],
        resources: [{ ref: m1r, label: 'M1', business_code: 'M1' }, { ref: m2r, label: 'M2', business_code: 'M2' },
          { ref: o1r, label: 'O1', business_code: 'O1' }, { ref: o2r, label: 'O2', business_code: 'O2' }],
        axis_span: { start: at('08:00:00'), end: at('16:00:00') },
      }, at('16:00:00'));
      const pausedGraph = GanttGraphMod.create({
        state: 'available',
        nodes: [
          {
            ...mkPlannedNode(tPaused, 10, '13', '15', m2r, o2r, [], {
              segments: [{ start: at('08:00:00'), end: at('10:00:00'), machine_ref: m1r, operator_ref: o1r, report_ref: openReportRef }],
            }),
            batch_id: 'B-PAUSED',
          },
          { ...mkPlannedNode(tRush, 20, '10', '16', m1r, o1r), batch_id: 'B-RUSH' },
        ],
        critical_task_refs: [tPaused, tRush],
        critical_edges: [{ from_task_ref: tPaused, from_segment: 0, to_task_ref: tRush, edge_type: 'machine' }],
      });
      for (const mode of ['machine', 'operator', 'batch']) {
        const grouped = ActualGanttModel.selectPrepared(ActualGanttModel.groupPrepared(pausedPrepared, mode), { query: '', late: 'all', feedback: 'all', onlySelected: false, selected: null });
        const model = ActualGanttModel.layoutPrepared(grouped, {});
        const liveMark = model.rows.flatMap(r => r.marks || []).find(m => m.key === openReportRef);
        assert(liveMark && liveMark.kind === 'point' && liveMark.start === ms08 && liveMark.end === ms08, `A7(${mode}): 实时开放报工菱形保持在 08:00`);
        const pts = ActualGanttModel.graphLocations(model, pausedGraph);
        const ptPaused = pts.get(tPaused);
        assert.strictEqual(ptPaused.out.start, ms08, `A7(${mode}): 实时关联端点留在 08:00`);
        assert.strictEqual(ptPaused.out.end, ms08, `A7(${mode}): 实时关联端点终点留在 08:00`);
        assert.strictEqual(ptPaused.criticalSegments.get(0).start, ms08, `A7(${mode}): 冻结段 0 起点为 08:00`);
        assert.strictEqual(ptPaused.criticalSegments.get(0).end, ms10, `A7(${mode}): 冻结段 0 终点为 10:00`);
        assert.strictEqual(ptPaused.criticalSegments.get(1).start, ms13, `A7(${mode}): 尾段起点为 13:00`);
        assert.strictEqual(ptPaused.criticalSegments.get(1).end, ms15, `A7(${mode}): 尾段终点为 15:00`);
        const locIdx = GanttGraphMod.locationIndex(pts);
        const activeCrit = GanttGraphMod.selection(pausedGraph, { enabled: true });
        const vpRange = (fromTime, toTime) => {
          const s = PointGanttModel.instant(at(fromTime)), e = PointGanttModel.instant(at(toTime));
          return { left: ((s - model.start) / (model.end - model.start)) * 1000, top: 0, width: ((e - s) / (model.end - model.start)) * 1000, height: model.height };
        };
        // ① 08:30–09:30：实时菱形 08:00 与所有计划条均在视口外，仅冻结虚拟锚点穿过视口 -> criticalVisible === 0, paths.length === 0
        const midGeom = GanttGraphMod.paths(activeCrit, model, 1000, vpRange('08:30:00', '09:30:00'), { locationIndex: locIdx, actualBars: true });
        assert.strictEqual(midGeom.criticalVisible, 0, `A-01①(${mode}): 08:30-09:30 冻结虚拟锚点不虚增画面可见关键工序数`);
        assert.strictEqual(midGeom.paths.length, 0, `A-01①(${mode}): 08:30-09:30 两端均无真实绘制条时不画悬空边`);
        // ② 09:30–10:30：B 在 10:00 入镜，但 A 的真实标记均在视口外 -> paths.length === 0
        const bOnlyGeom = GanttGraphMod.paths(activeCrit, model, 1000, vpRange('09:30:00', '10:30:00'), { locationIndex: locIdx, actualBars: true });
        assert.strictEqual(bOnlyGeom.criticalVisible, 1, `A-01①(${mode}): 09:30-10:30 仅 B 可见`);
        assert.strictEqual(bOnlyGeom.paths.length, 0, `A-01①(${mode}): 09:30-10:30 A 真实标记不可见时不画交接边`);
        // ③ 09:30–13:30：右界扩至 13:30 纳入 M2 原计划条（13:00–15:00），A 虽可见，但冻结段 0 绑定的 M1 开放报工菱形 08:00 仍在视口外 -> 绝不幽灵激活！
        const ghostGeom = GanttGraphMod.paths(activeCrit, model, 1000, vpRange('09:30:00', '13:30:00'), { locationIndex: locIdx, actualBars: true });
        assert.strictEqual(ghostGeom.criticalVisible, 2, `A-01①(${mode}): 09:30-13:30 M2 原计划条与 B 均入镜`);
        assert.strictEqual(ghostGeom.paths.length, 0, `A-01①(${mode}): M2 原计划条入镜绝不幽灵激活 M1 的 10:00 交接边`);
        // ④ 全视口：M1 真实菱形与 B 均可见，交接边正常从 10:00 引出
        const geom = GanttGraphMod.paths(activeCrit, model, 1000, { left: 0, top: 0, width: 1000, height: model.height }, { locationIndex: locIdx, actualBars: true });
        const edge = geom.paths.find(p => p.from_task_ref === tPaused && p.to_task_ref === tRush);
        assert(edge, `A7(${mode}): 全视口绘制暂停冻结段到下一急单的关键链交接边`);
        const match = /^M([\d.]+),/.exec(edge.d);
        assert(match, `A7(${mode}): 交接边 SVG 路径合法`);
        const startX = Number(match[1]);
        const expectedX10 = ((ms10 - model.start) / (model.end - model.start)) * 1000;
        const x08 = ((ms08 - model.start) / (model.end - model.start)) * 1000;
        assert(Math.abs(startX - expectedX10) < 0.01 && startX > x08 + 1, `A7(${mode}): 关键链交接边从 10:00 横坐标(${expectedX10.toFixed(2)})出边而非 08:00(${x08.toFixed(2)})，实际=${startX}`);
      }
      // 折叠 M1 或原报工已撤销时省略该段关键边，不借邻行画假边。
      const collapsedM1 = ActualGanttModel.layoutPrepared(ActualGanttModel.selectPrepared(ActualGanttModel.groupPrepared(pausedPrepared, 'machine'), { query: '', late: 'all', feedback: 'all', onlySelected: false, selected: null }), { [m1r]: true });
      assert.strictEqual(ActualGanttModel.graphLocations(collapsedM1, pausedGraph).get(tPaused).criticalSegments.has(0), false, 'A7: 折叠 M1 时暂停冻结段不借 M2 邻行画假边');
    }

    // A-01②: 实际甘特极短正时长条（rawWidth=0.625px，实际绘宽 4px）与 GanttGraph.paths(actualBars: true) 可见统计对齐及右边界回移。
    {
      const tShort = h.reference(978), tEdge = h.reference(979);
      // 轴长 16 小时（57600s）映射到 1000px：
      // tShort [02:52:48, 02:53:24]（36s）-> rawX = 180px, rawWidth = 0.625px -> 实际绘区 [180, 184)
      const shortPrepared = ActualGanttModel.prepare({
        items: [
          {
            task: {
              ...mkTask(tShort, 10, '02', '03', m1r, o1r), batch_id: 'B-SHORT',
              start: at('02:52:48'), end: at('02:53:24'), duration_seconds: 36,
            },
            execution: { execution_state: 'unreported', confirmed_finish: null, known_completed_quantity: 0, remaining_quantity: 10, completion_basis: null, data_gaps: [], reports: [] },
            deviation: { complete: false, finish_deviation_minutes: null, finish_late: false, unclosed: false },
          },
        ],
        resources: [{ ref: m1r, label: 'M1', business_code: 'M1' }, { ref: o1r, label: 'O1', business_code: 'O1' }],
        axis_span: { start: at('00:00:00'), end: at('16:00:00') },
      }, at('16:00:00'));
      const shortModel = ActualGanttModel.layoutPrepared(ActualGanttModel.selectPrepared(ActualGanttModel.groupPrepared(shortPrepared, 'machine'), { query: '', late: 'all', feedback: 'all', onlySelected: false, selected: null }), {});
      const shortGraph = GanttGraphMod.create({
        state: 'available',
        nodes: [{ ...mkPlannedNode(tShort, 10, '02', '03', m1r, o1r), batch_id: 'B-SHORT', start: at('02:52:48'), end: at('02:53:24'), reservation: { start: at('02:52:48'), end: at('02:53:24'), machine_ref: m1r, operator_ref: o1r, retention_reason: 'none' } }],
        critical_task_refs: [tShort],
        critical_edges: [],
      });
      const shortLoc = GanttGraphMod.locationIndex(ActualGanttModel.graphLocations(shortModel, shortGraph));
      const shortActive = GanttGraphMod.selection(shortGraph, { enabled: true });
      for (const scrollLeft of [180, 181, 182, 183]) {
        const res = GanttGraphMod.paths(shortActive, shortModel, 1000, { left: scrollLeft, top: 0, width: 200, height: shortModel.height }, { locationIndex: shortLoc, actualBars: true });
        assert.strictEqual(res.criticalVisible, 1, `A-01②: rawWidth=0.625px 实际绘宽 4px，scrollLeft=${scrollLeft} 时 actualBars:true 仍判可见`);
      }
      const past4 = GanttGraphMod.paths(shortActive, shortModel, 1000, { left: 184, top: 0, width: 200, height: shortModel.height }, { locationIndex: shortLoc, actualBars: true });
      assert.strictEqual(past4.criticalVisible, 0, 'A-01②: scrollLeft=184 离开 4px 绘宽右缘时判不可见');
      const plan1px = GanttGraphMod.paths(shortActive, shortModel, 1000, { left: 181, top: 0, width: 200, height: shortModel.height }, { locationIndex: shortLoc, actualBars: false });
      assert.strictEqual(plan1px.criticalVisible, 0, 'A-01②: 对照 actualBars:false（1px 绘宽）在 scrollLeft=181 判不可见');
      // 右边界回移验证：rawX=99.5, rawWidth=0.25, width=100 -> paintLeft=96, paintWidth=4 -> [96, 100)
      const edgePrepared = ActualGanttModel.prepare({
        items: [
          {
            task: {
              ...mkTask(tEdge, 20, '09', '10', m1r, o1r), batch_id: 'B-EDGE',
              start: at('09:59:24'), end: at('09:59:42'), duration_seconds: 18,
            },
            execution: { execution_state: 'unreported', confirmed_finish: null, known_completed_quantity: 0, remaining_quantity: 10, completion_basis: null, data_gaps: [], reports: [] },
            deviation: { complete: false, finish_deviation_minutes: null, finish_late: false, unclosed: false },
          },
        ],
        resources: [{ ref: m1r, label: 'M1', business_code: 'M1' }, { ref: o1r, label: 'O1', business_code: 'O1' }],
        axis_span: { start: at('08:00:00'), end: at('10:00:00') },
      }, at('10:00:00'));
      const edgeModel = ActualGanttModel.layoutPrepared(ActualGanttModel.selectPrepared(ActualGanttModel.groupPrepared(edgePrepared, 'machine'), { query: '', late: 'all', feedback: 'all', onlySelected: false, selected: null }), {});
      const edgeGraph = GanttGraphMod.create({
        state: 'available',
        nodes: [{ ...mkPlannedNode(tEdge, 20, '09', '10', m1r, o1r), batch_id: 'B-EDGE', start: at('09:59:24'), end: at('09:59:42'), reservation: { start: at('09:59:24'), end: at('09:59:42'), machine_ref: m1r, operator_ref: o1r, retention_reason: 'none' } }],
        critical_task_refs: [tEdge],
        critical_edges: [],
      });
      const edgeLoc = GanttGraphMod.locationIndex(ActualGanttModel.graphLocations(edgeModel, edgeGraph));
      const edgeActive = GanttGraphMod.selection(edgeGraph, { enabled: true });
      // 7200s 映射到 100px：09:59:24 = 7164s -> rawX = 99.5, 18s -> rawWidth = 0.25 -> paintLeft = 96, paintWidth = 4 -> [96, 100)
      assert.strictEqual(GanttGraphMod.paths(edgeActive, edgeModel, 100, { left: 90, top: 0, width: 7, height: edgeModel.height }, { locationIndex: edgeLoc, actualBars: true }).criticalVisible, 1, 'A-01②: 右边界回移至 [96,100) 在视口 [90,97) 内可见');
      assert.strictEqual(GanttGraphMod.paths(edgeActive, edgeModel, 100, { left: 90, top: 0, width: 6, height: edgeModel.height }, { locationIndex: edgeLoc, actualBars: true }).criticalVisible, 0, 'A-01②: 右边界回移至 [96,100) 在视口 [90,96) 外不可见');
    }

    // MAJOR 5: 多段外协 execution_seed（无 segments，按冻结 entry_report_ref / exit_report_ref 定位入/出边）及报工作废时省略；
    // 同秒跨泳道点事件 execution_seed 按冻结 entry_report_ref / exit_report_ref 精确绑定，折叠入口泳道时不漂移到另一泳道。
    const tPrev = h.reference(1001), tExt = h.reference(1002), tNext = h.reference(1003);
    const extR1 = h.reference(1011), extR2 = h.reference(1012);
    const extPrepared = ActualGanttModel.prepare({
      items: [
        {
          task: mkTask(tPrev, 10, '07', '08', m1r, o1r),
          execution: { execution_state: 'unreported', confirmed_finish: null, known_completed_quantity: 0, remaining_quantity: 10, completion_basis: null, data_gaps: [], reports: [] },
          deviation: { complete: false, finish_deviation_minutes: null, finish_late: false, unclosed: false },
        },
        {
          task: { ...mkTask(tExt, 20, '08', '12', null, null), source: 'external', machine_ref: null, operator_ref: null },
          execution: {
            execution_state: 'complete', confirmed_finish: at('12:00:00'), known_completed_quantity: 10, remaining_quantity: 0, completion_basis: 'reports', data_gaps: [],
            reports: [mkReport(extR1, '08', '10', null, null), mkReport(extR2, '10', '12', null, null)],
          },
          deviation: { complete: true, finish_deviation_minutes: 0, finish_late: false, unclosed: false },
        },
        {
          task: mkTask(tNext, 30, '12', '13', m1r, o1r),
          execution: { execution_state: 'unreported', confirmed_finish: null, known_completed_quantity: 0, remaining_quantity: 10, completion_basis: null, data_gaps: [], reports: [] },
          deviation: { complete: false, finish_deviation_minutes: null, finish_late: false, unclosed: false },
        },
      ],
      resources: [{ ref: m1r, label: 'M1', business_code: 'M1' }, { ref: o1r, label: 'O1', business_code: 'O1' }],
      axis_span: { start: at('07:00:00'), end: at('13:00:00') },
    }, at('13:00:00'));
    const extSelected = ActualGanttModel.selectPrepared(ActualGanttModel.groupPrepared(extPrepared, 'machine'), { query: '', late: 'all', feedback: 'all', onlySelected: false, selected: null });
    const extDefaultModel = ActualGanttModel.layoutPrepared(extSelected, {});
    assert(extDefaultModel.rows.some(r => r.kind === 'group' && r.group.id === 'external' && r.group.collapsed === true), 'Screen layout collapses external group by default when real machines coexist');
    const extPrintModel = ActualGanttModel.layoutPrepared(extSelected, {}, { printing: true });
    assert(extPrintModel.rows.some(r => r.kind === 'actual' && r.group.id === 'external'), 'Print layout never collapses external group');
    const extModel = ActualGanttModel.layoutPrepared(extSelected, { external: false });
    const extGraph = GanttGraphMod.create({
      state: 'available',
      nodes: [
        mkPlannedNode(tPrev, 10, '07', '08', m1r, o1r),
        { ...mkTask(tExt, 20, '08', '12', null, null), basis_kind: 'execution_seed', entry_report_ref: extR1, exit_report_ref: extR2, predecessor_operation_refs: [h.reference(990)] },
        mkPlannedNode(tNext, 30, '12', '13', m1r, o1r, [h.reference(1000)]),
      ],
      critical_task_refs: [tPrev, tExt, tNext],
      critical_edges: [
        { from_task_ref: tPrev, to_task_ref: tExt, edge_type: 'process' },
        { from_task_ref: tExt, to_task_ref: tNext, edge_type: 'process' },
      ],
    });
    const extPoints = ActualGanttModel.graphLocations(extModel, extGraph);
    assert.strictEqual(extPoints.get(tExt).criticalIn.start, ActualGanttModel.prepare({ items: [], resources: [], axis_span: { start: at('08:00:00'), end: at('12:00:00') } }, at('12:00:00')).asOf - 4 * 3600000);
    assert.strictEqual(extPoints.get(tExt).criticalIn.end, extPoints.get(tExt).criticalOut.start, 'MAJOR 5: Multi-segment external seed anchors criticalIn on extR1 (08-10) and criticalOut on extR2 (10-12)');
    assert.strictEqual(GanttGraphMod.paths(GanttGraphMod.selection(extGraph, { enabled: true }), extModel, 1000, { left: 0, top: 0, width: 1000, height: extModel.height }, { locationIndex: GanttGraphMod.locationIndex(extPoints) }).paths.length, 2, 'MAJOR 5: Both incoming and outgoing critical edges draw on multi-segment external seed');
    // 若出口报工已作废（不在活跃报工中），criticalOut 为 null 且省略出边、不回退错连到 extR1。
    const extVoidedGraph = GanttGraphMod.create({
      ...extGraph.graph,
      nodes: extGraph.graph.nodes.map(n => n.task_ref === tExt ? { ...n, exit_report_ref: h.reference(1099) } : n),
    });
    const extVoidedPoints = ActualGanttModel.graphLocations(extModel, extVoidedGraph);
    assert.strictEqual(extVoidedPoints.get(tExt).criticalOut, null, 'MAJOR 5: Voided frozen exit_report_ref yields null criticalOut instead of mis-anchoring');
    assert.strictEqual(GanttGraphMod.paths(GanttGraphMod.selection(extVoidedGraph, { enabled: true }), extModel, 1000, { left: 0, top: 0, width: 1000, height: extModel.height }, { locationIndex: GanttGraphMod.locationIndex(extVoidedPoints) }).paths.length, 1);

    // 同秒跨泳道零时长点事件种子：M1 折叠后，entry_report_ref 所在的 M1 菱形隐藏，criticalIn 必为 null，不漂移到 M2 同秒菱形。
    const tPt = h.reference(1021), ptR1 = h.reference(1022), ptR2 = h.reference(1023);
    const ptPrepared = ActualGanttModel.prepare({
      items: [{
        task: { ...mkTask(tPt, 10, '10', '10', m1r, o1r), event_kind: 'point', duration_seconds: 0, occupies_resources: false },
        execution: {
          execution_state: 'complete', confirmed_finish: at('10:00:00'), known_completed_quantity: 10, remaining_quantity: 0, completion_basis: 'reports', data_gaps: [],
          reports: [mkReport(ptR1, '10', '10', m1r, o1r), mkReport(ptR2, '10', '10', m2r, o2r)],
        },
        deviation: { complete: true, finish_deviation_minutes: 0, finish_late: false, unclosed: false },
      }],
      resources: [{ ref: m1r, label: 'M1', business_code: 'M1' }, { ref: m2r, label: 'M2', business_code: 'M2' },
        { ref: o1r, label: 'O1', business_code: 'O1' }, { ref: o2r, label: 'O2', business_code: 'O2' }],
      axis_span: { start: at('09:00:00'), end: at('11:00:00') },
    }, at('11:00:00'));
    const ptGrouped = ActualGanttModel.selectPrepared(ActualGanttModel.groupPrepared(ptPrepared, 'machine'), { query: '', late: 'all', feedback: 'all', onlySelected: false, selected: null });
    const ptGraph = GanttGraphMod.create({
      state: 'available',
      nodes: [{ ...mkTask(tPt, 10, '10', '10', m1r, o1r), basis_kind: 'execution_seed', entry_report_ref: ptR1, exit_report_ref: ptR2, predecessor_operation_refs: [] }],
      critical_task_refs: [tPt],
      critical_edges: [],
    });
    const ptOpen = ActualGanttModel.graphLocations(ActualGanttModel.layoutPrepared(ptGrouped, {}), ptGraph).get(tPt);
    assert(ptOpen.criticalIn && ptOpen.criticalOut && ptOpen.criticalIn.top !== ptOpen.criticalOut.top, 'MAJOR 5: Same-second cross-lane point seed binds distinct M1/M2 diamonds by report_ref');
    const ptCollapsedM1 = ActualGanttModel.graphLocations(ActualGanttModel.layoutPrepared(ptGrouped, { [m1r]: true }), ptGraph).get(tPt);
    assert.strictEqual(ptCollapsedM1.criticalIn, null, 'MAJOR 5: Collapsing M1 leaves criticalIn null instead of drifting onto M2 same-second diamond');
    assert(ptCollapsedM1.criticalOut !== null, 'MAJOR 5: M2 exit diamond stays anchored when only M1 is collapsed');

    // 0-edge single-node chain falls back to critical_task_refs.
    const singleIndex = GanttGraphMod.create({ state: 'available', nodes: [segGraph.nodes[0]], critical_task_refs: [tA], critical_edges: [] });
    const singleTree = h.render(ActualGanttControls.Chain, { index: singleIndex, model: segModel, criticalVisible: 0, onLocate: () => {} });
    assert.deepEqual(h.walk(singleTree).filter(node => node.props['data-chain-node']).map(n => n.props['data-chain-node']), [tA], 'A1: 0-edge chain falls back to critical_task_refs');
    assert.strictEqual(h.walk(singleTree).filter(node => node.props['data-chain-edge-reason']).length, 0);
    assert(h.text(singleTree).includes('筛选范围内 1 / 1 道关键工序 · 画面可见 0 道'), '折叠或滚出画面后筛选范围不变，画面可见数归零');
    const crossDay = { ...segGraph.nodes[1], reservation: { ...segGraph.nodes[1].reservation,
      start: '2026-12-31T23:59:59.400000', end: '2027-01-01T00:00:00.000001' } };
    const crossIndex = GanttGraphMod.create({ state: 'available', nodes: [crossDay], critical_task_refs: [tB], critical_edges: [] });
    const crossTree = h.render(ActualGanttControls.Chain, { index: crossIndex, model: segModel, criticalVisible: 1, onLocate() {} });
    assert.deepEqual(h.walk(crossTree).filter(n => n.type === 'time').map(h.text),
      ['2026-12-31 23:59:59.4', '至 2027-01-01 00:00:00.000001'], '跨年保留日期与非零小数精度，只省略尾随零');

    // GanttGraphLayer.Lines uses segment-aware path keys to avoid React duplicate key collisions on repeated (from, to, edge_type).
    const dupGeom = {
      focused: false,
      paths: [
        { from_task_ref: tA, from_segment: 0, to_task_ref: tB, to_segment: 0, edge_type: 'machine', kind: 'critical', d: 'M0,0 H10', top: 0, bottom: 10 },
        { from_task_ref: tA, from_segment: 1, to_task_ref: tB, to_segment: 1, edge_type: 'machine', kind: 'critical', d: 'M20,0 H30', top: 0, bottom: 10 },
      ],
    };
    const linesEl = GanttGraphLayer.Lines({ geometry: dupGeom, width: 100, height: 50, labelWidth: 0 });
    const pathKeys = linesEl.props.children.map(node => node.key);
    assert.deepEqual(pathKeys, [tA + ':0:' + tB + ':0:machine', tA + ':1:' + tB + ':1:machine'], 'A1: GanttGraphLayer path keys include segment indices');

    // v52 R3 MINOR 1 + OD21 + OD22: ActualGanttControls.Chain renders dual in/out buttons under 1 edge reason when inSeg !== outSeg;
    // ActualGanttModel drops unused reportIndex.
    const dualNode = {
      ...mkTask(tB, 20, '09', '12', m1r, o1r),
      basis_kind: 'execution_seed',
      segments: [
        { segment_index: 0, start: at('09:00:00'), end: at('10:00:00'), machine_ref: m1r, operator_ref: o1r, report_ref: h.reference(1051) },
        { segment_index: 1, start: at('10:00:00'), end: at('12:00:00'), machine_ref: m2r, operator_ref: o1r, report_ref: h.reference(1052) },
      ],
      predecessor_operation_refs: [],
    };
    const dualGraph = GanttGraphMod.create({
      state: 'available',
      nodes: [segGraph.nodes[0], dualNode, { ...mkTask(tC, 30, '12', '13', m2r, o1r), predecessor_operation_refs: [] }],
      critical_task_refs: [tA, tB, tC],
      critical_edges: [
        { from_task_ref: tA, from_segment: 0, to_task_ref: tB, to_segment: 0, edge_type: 'operator' },
        { from_task_ref: tB, from_segment: 1, to_task_ref: tC, to_segment: null, edge_type: 'machine' },
      ],
    });
    const dualClicks = [];
    const dualTree = h.render(ActualGanttControls.Chain, {
      index: dualGraph, model: segModel, criticalVisible: 3, onLocate: (taskRef, segIdx) => dualClicks.push([taskRef, segIdx]),
    });
    const dualStepEl = h.walk(dualTree).find(n => n.props.className === 'fg-chain-step' && h.walk(n).some(c => c.props['data-chain-node'] === tB));
    const inBtn = h.walk(dualStepEl).find(n => n.type === 'button' && n.props['data-chain-segment-role'] === 'in');
    const outBtn = h.walk(dualStepEl).find(n => n.type === 'button' && n.props['data-chain-segment-role'] === 'out');
    assert(inBtn && outBtn, 'R3 MINOR 1: distinct inSeg and outSeg render separate jump buttons');
    assert.strictEqual(h.walk(dualStepEl).filter(n => n.props['data-chain-edge-reason']).length, 1, 'R3 MINOR 1: single edge reason kept on shared node');
    inBtn.props.onClick({ preventDefault() {} });
    outBtn.props.onClick({ preventDefault() {} });
    assert.deepEqual(dualClicks, [[tB, 0], [tB, 1]], 'R3 MINOR 1: in/out jump buttons pass exact segment indices');
    assert.strictEqual('reportIndex' in ptPrepared.facts[0].reports[0], false, 'R3 OD22: ActualGanttModel drops unused reportIndex');

    // v52 R4 MINOR 1 Frontend: PlanDetailsUI consumes frozen before_resources / after_resources directly.
    const PlanDetailsUI = h.module('PlanDetailsUI.jsx').default;
    const secTask = {
      task_ref: tB, operation_ref: tB, batch_ref: h.reference(1053), batch_id: 'B1', part_no: 'P1', part_label: '件1',
      sequence: 20, process_label: '精车', piece_id: null, start: at('09:00:00'), end: at('12:00:00'),
      machine_ref: m1r, machine_label: 'M1', operator_ref: o1r, operator_label: 'O1', duration_hours: 3, event_kind: 'interval', occupies_resources: true,
      occupied_segments: [],
      execution: null,
    };
    const secComparison = {
      status: 'changed',
      changed_fields: ['machine_ref', 'operator_ref'],
      before_resources: {
        machine: [{ ref: m1r, label: 'M1' }],
        operator: [{ ref: o1r, label: 'O1' }],
      },
      after_resources: {
        machine: [{ ref: m1r, label: 'M1' }, { ref: m2r, label: 'M2' }],
        operator: [{ ref: o1r, label: 'O1' }, { ref: o2r, label: 'O2' }],
      },
      before: {
        start: at('09:00:00'), end: at('12:00:00'), machine_ref: m1r, operator_ref: o1r,
        occupied_segments: [],
      },
      after: {
        start: at('09:00:00'), end: at('12:00:00'), machine_ref: m1r, operator_ref: o1r,
        occupied_segments: [],
      },
    };
    const secLabels = new Map([[m1r, 'M1'], [m2r, 'M2'], [o1r, 'O1'], [o2r, 'O2']]);
    const secPrepared = {
      labels: secLabels,
      baselineLoaded: true,
      taskIndex: new Map([[secTask.task_ref, secTask]]),
      deliveryRisks: new Map(),
      taskResources: new Map(),
      comparisons: new Map([[secTask.operation_ref, { ...secComparison, change: 'changed', beforeTime: { start: 0, end: 10 }, afterTime: { start: 0, end: 10 } }]]),
    };
    const secData = {
      plan: { plan_ref: h.reference(1090), version: 2, is_current_official: true },
      projections: { baseline: { state: 'available', comparison_basis: 'previous_official_plan', base_plan: { version: 1 } } },
    };
    const secGraph = GanttGraphMod.create({ state: 'unavailable', nodes: [], critical_task_refs: [], critical_edges: [] });
    const fieldTargets = [];
    const renderSecDetail = (data, before) => h.render(PlanDetailsUI.TaskDetail, {
      data, prepared: secPrepared, graph: secGraph, selected: { task: secTask, before },
      onSelect() {}, onRelated() {}, onCollapse: null, renderTrial: () => null, onField: task => fieldTargets.push(task.task_ref), scope: {}, query: '', disabled: false,
      baselineSlice: { loading: false, error: null }, graphSlice: { loading: false, error: null },
    });
    const detailTree = renderSecDetail(secData, false);
    const detailText = h.text(detailTree);
    assert(detailText.includes('设备变化（含后续实占段）') && detailText.includes('M1 ⇒ M1 → M2'), 'R3 MINOR 2: secondary-segment machine change displayed: ' + detailText);
    assert(detailText.includes('人员变化（含后续实占段）') && detailText.includes('O1 ⇒ O1 → O2'), 'R3 MINOR 2: secondary-segment operator change displayed: ' + detailText);
    // 甘特详情去现场：当前正式计划的本版安排是「去现场报工」，历史版本和原安排是「查看现场记录」，都带所选工序去现场。
    const fieldButton = tree => h.walk(tree).find(node => node.type === 'button' && /去现场报工|查看现场记录/.test(h.text(node)));
    const historical = { ...secData, plan: { ...secData.plan, is_current_official: false } };
    const fieldLabels = [[secData, false], [historical, false], [secData, true]].map(([data, before]) => {
      const button = fieldButton(renderSecDetail(data, before));
      button.props.onClick({ currentTarget: {} });
      return h.text(button);
    });
    assert.deepEqual(fieldLabels, ['去现场报工', '查看现场记录', '查看现场记录']);
    assert.deepEqual(fieldTargets, [secTask.task_ref, secTask.task_ref, secTask.task_ref], 'Every label opens the selected task in the field page');
  }
  return { out_of_scope_focus_print_and_occupancy: true };
}
const focusPrint = spawnNodeSync([path.join(__dirname, '../_support/gantt_current_runtime.cjs')], {
  cwd: root, timeout: 30000, input: JSON.stringify({ root, program: `return (${outOfScopeFocusPrintAndOccupancy.toString()})(h, assert);` })
}, 'Out-of-range focus, print segments and occupancy reasons contract');
assert.deepEqual(JSON.parse(focusPrint.stdout).result, { out_of_scope_focus_print_and_occupancy: true });
// 键盘逐条切换的焦点接力与条身二维命中（真实 PlanGantt / RunCandidateGantt，焦点由 h.query 按属性选择器找回节点）：
// 1) 正式甘特一行 71 道 1 分钟工序（11:00 起）再加 17:00 的一道远处工序，放大 2 倍：近处可见条超过 70 道由密集行画布绘制，
//    在画布上按 End 选中远处工序并定位过去，那里只剩一条 DOM 条，焦点落到它的按钮；在按钮上按 Home 回到第一道，焦点回到这一行的画布；
// 2) 指针纵向落在条身（当前安排 y=7、高 40）之外时不命中条；
// 3) 候选甘特零工时点行（放大后后两个点在视口外）：ArrowRight / End / Home 逐点切换、选中新点并由选中滚动带进视口，焦点跟过去；
//    已在首个点上按 ArrowLeft 不动。
async function keyboardFocusRelayAndBarBody(h, assert) {
  const PlanGantt = h.module('PlanGantt.jsx').default, M = h.module('PlanGanttModel.js'), GanttGraph = h.module('GanttGraph.js'), L = h.module('SegmentLaneModel.js');
  const RunCandidateGantt = h.module('RunCandidateGantt.jsx').default, RunCandidateModel = h.module('RunCandidateModel.js'), React = h.runtime.React;
  const document = h.runtime.document, key = (node, value) => node.props.onKeyDown({ key: value, preventDefault() {} });
  const clock = minutes => '2026-05-11T' + String(Math.floor(minutes / 60)).padStart(2, '0') + ':' + String(minutes % 60).padStart(2, '0') + ':00';
  const specs = Array.from({ length: 71 }, (_, index) => ['D' + index, clock(660 + index), clock(661 + index)]).concat([['FAR', clock(1020), clock(1050)]]);
  const data = h.fixture(specs);
  data.plan_span = { start: clock(480), end: clock(1080) };
  Object.assign(data.time_scope, { range_start: clock(480), range_end: clock(1080) });
  const prepared = h.prepare(M, data), graph = GanttGraph.create(data.gantt_graph), first = data.tasks[0], far = data.tasks[71];
  function Host() {
    const [selected, setSelected] = React.useState(null);
    return React.createElement(PlanGantt, { data, prepared, graph, asOf: clock(720), query: '', selected, mode: 'machine', onModeChange() {}, baselineSlice: h.slice(), graphSlice: h.slice(), onQuery() {},
      onSelect: (task, before = false, locate = false, segIndex = null) => setSelected(task ? { task, before, segIndex, ...(locate ? { locate: true } : {}) } : null) });
  }
  const plan = h.mount(Host, {});
  await plan.settle();
  plan.nodes.find(node => node.props['data-plan-scroll']).dom.querySelector = h.query(plan);
  plan.nodes.find(node => node.type === 'button' && node.props['aria-label'] === '放大时间轴').props.onClick({ currentTarget: {}, preventDefault() {} });
  await plan.settle();
  const dense = () => plan.nodes.find(node => node.type === 'canvas' && node.props['data-plan-dense-row']);
  const rowKey = dense().props['data-plan-dense-row'];
  assert(!plan.nodes.some(node => node.props['data-plan-task'] === far.task_ref), 'At 2x zoom the visible 71 near bars are painted by the dense canvas and the far bar is off screen');
  key(dense(), 'End'); await plan.settle();
  const farBar = plan.nodes.find(node => node.type === 'button' && node.props['data-plan-task'] === far.task_ref);
  assert(farBar && !dense() && farBar.props['aria-pressed'] === false, 'End on the dense canvas moves DOM focus to the far bar without selecting it');
  assert.equal(document.activeElement.props['data-plan-bar'], L.barKey(far.task_ref, null), 'Focus moves from the dense canvas to the far DOM bar');
  farBar.props.onClick(); await plan.settle();
  const selectedFarBar = plan.nodes.find(node => node.type === 'button' && node.props['data-plan-task'] === far.task_ref);
  assert.equal(selectedFarBar.props['aria-pressed'], true, 'Activating the focused far bar selects it');
  key(selectedFarBar, 'Home'); await plan.settle();
  assert(dense() && !plan.nodes.some(node => node.props['data-plan-task'] === far.task_ref), 'Home on the DOM bar locates back to the dense near bars');
  assert.deepEqual([document.activeElement.type, document.activeElement.props['data-plan-dense-row']], ['canvas', rowKey], 'Focus moves from the DOM bar back to the dense row canvas');
  plan.unmount();

  // 2) 两道 1 小时工序、视口 830px 下第一道画在 [2, 274)：横坐标在条上，纵坐标在条身上下缘之外不命中，条身内命中。
  const plain = h.fixture(), plainMounted = h.mount(PlanGantt, { data: plain, prepared: h.prepare(M, plain), graph: GanttGraph.create(plain.gantt_graph), asOf: clock(720),
    query: '', selected: null, mode: 'machine', onModeChange() {}, baselineSlice: h.slice(), graphSlice: h.slice(), onSelect() {}, onQuery() {} });
  await plainMounted.settle();
  const track = plainMounted.nodes.find(node => node.type === 'div' && node.props.className === 'plan-track'), box = { getBoundingClientRect: () => ({ left: 0, top: 0 }), closest: () => null };
  const tipAt = async y => { track.props.onMouseMove({ clientX: 100, clientY: y, currentTarget: box, target: box }); await plainMounted.settle();
    return plainMounted.nodes.some(node => node.props.role === 'tooltip'); };
  assert.deepEqual([await tipAt(3), await tipAt(7), await tipAt(46), await tipAt(47)], [false, true, true, false], 'The DOM track hits bars only inside the painted bar body');
  plainMounted.unmount();

  // 3) 候选零工时点行：三点 08:00 / 12:00 / 16:00 落在同一台设备的同一行。
  const m1 = h.reference(200), point = (id, at) => ({ row_ref: h.reference(id), operation_ref: h.reference(id + 50), batch_ref: h.reference(330), batch_label: 'B-POINT', part_label: 'P1',
    sequence: id, process_label: '检验 ' + id, piece_id: null, source: 'internal', status: 'scheduled', start: at, end: at, event_kind: 'point', duration_seconds: 0, occupies_resources: false,
    machine: { ref: m1, label: 'M1' }, operator: null, supplier: null, occupied_segments: [], occupied_machine_refs: [], occupied_operator_refs: [], retention_reason: 'none',
    quantity: 1, batch_quantity: 1, data_gaps: [], execution_at_generation: {}, reason: null });
  const points = { tasks: [point(31, clock(480)), point(32, clock(720)), point(33, clock(960))], unplanned_operations: [], task_span: { start: clock(480), end: clock(960) },
    time_scope: { range_start: null, range_end: null, time_basis: 'factory_local' }, delivery_risks: { summary: { closed_out_batch_count: 0, completed_actual_batch_count: 0 }, items: [] },
    gantt_graph: { state: 'unavailable', reason: 'test', nodes: [], critical_task_refs: [], critical_edges: [] }, reference: false };
  const candidateFacts = h.prepare(RunCandidateModel, points), picked = [];
  const emptyBaseline = { enabled: false, result: null, retainedResult: null, error: null, busy: false, toggle() {}, retry() {} };
  function CandidateHost() {
    const [selected, setSelected] = React.useState(null);
    return React.createElement(RunCandidateGantt, { data: points, prepared: candidateFacts, canCompare: false, changedOps: new Set(), baseline: emptyBaseline, changedOnly: false, onChangedOnlyChange() {}, query: '', onQuery() {}, selected, selectedSegment: null, baselineSelected: null, locateRequest: null, onConsumeLocate() {},
      onSelect: task => { picked.push(task.row_ref); setSelected(task); }, onBaselineSelect() {}, expanded: false, onToggleExpanded() {}, subject: '候选' });
  }
  const candidate = h.mount(CandidateHost, {});
  await candidate.settle();
  candidate.nodes.find(node => node.props['data-candidate-gantt-scroll']).dom.querySelector = h.query(candidate);
  const marker = id => candidate.nodes.find(node => node.props['data-point-ref'] === h.reference(id));
  // 放大 4 倍后共享绝对中心时间视口保持在 12:00 中点（仅露出中间点 32），左右两个点在视口之外，键盘切换时由选中滚动带进视口。
  for (let index = 0; index < 2; index++) {
    candidate.nodes.find(node => node.type === 'button' && node.props['aria-label'] === '放大候选时间轴').props.onClick({ currentTarget: {}, preventDefault() {} });
    await candidate.settle();
  }
  assert(!marker(31) && marker(32) && !marker(33), 'At 4x zoom center-time preservation keeps the middle point drawn');
  const step = async (id, value) => { key(marker(id), value); await candidate.settle(); return [picked.length, document.activeElement && document.activeElement.props['data-point-ref']]; };
  assert.deepEqual(await step(32, 'Home'), [0, h.reference(31)], 'Home moves focus to the first point without selecting');
  assert.deepEqual(await step(31, 'ArrowRight'), [0, h.reference(32)], 'ArrowRight moves focus to the next point without selecting');
  assert.deepEqual(await step(32, 'End'), [0, h.reference(33)], 'End moves focus to the last point without selecting');
  assert.deepEqual(await step(33, 'Home'), [0, h.reference(31)], 'Home returns focus to the first point without selecting');
  key(marker(31), 'ArrowLeft'); key(marker(31), 'Tab'); await candidate.settle();
  assert.deepEqual([picked.length, document.activeElement.props['data-point-ref']], [0, h.reference(31)], 'ArrowLeft on the first point and other keys leave focus unchanged and trigger no selection');
  marker(31).props.onClick(); await candidate.settle();
  assert.deepEqual([picked, marker(31).props['aria-pressed']], [[h.reference(31)], true], 'Activating the focused point selects it');
  candidate.unmount();
  return { keyboard_focus_relay_and_bar_body: true };
}
const focusRelay = spawnNodeSync([path.join(__dirname, '../_support/gantt_current_runtime.cjs')], {
  cwd: root, timeout: 30000, input: JSON.stringify({ root, program: `return (${keyboardFocusRelayAndBarBody.toString()})(h, assert);` })
}, 'Keyboard focus relay and bar body hit test contract');
assert.deepEqual(JSON.parse(focusRelay.stdout).result, { keyboard_focus_relay_and_bar_body: true });
// 亚像素重叠消歧与显式日期窗裁剪：条按钮不接指针，轨道按绘制几何（GanttPresentation.paintedBarsAt）取指针下的全部条。
// 1) 7 天窗口 1 倍缩放下同一设备连续 10 道 1 分钟工序都画成保底 1px，在同一像素上叠住：悬停写重叠摘要，点击在指针附近列出全部 10 条，
//    鼠标选第 1 条、键盘 End + Enter 选第 10 条，Escape 关闭并把焦点还给轨道所在的滚动区；
// 2) 1 天窗口里约 12.8px 宽的条点中就直接选中，不弹列表，相邻条之间的留隙不命中任何条；
// 3) 全局时间轴直方图不给窗外的安排在左右端记桶，打印泳道按轴域 [0, width] 裁剪跨界条，不把它平移进来。
async function overlapPickAndWindowClip(h, assert) {
  const PlanGantt = h.module('PlanGantt.jsx').default, M = h.module('PlanGanttModel.js'), V = h.module('GanttPresentation.js');
  const { Overview } = h.module('PlanGanttCanvas.jsx'), GanttGraph = h.module('GanttGraph.js');
  const windowed = (start, end, specs) => {
    const data = h.fixture(specs), range = { range_start: start, range_end: end };
    Object.assign(data.scope, range); Object.assign(data.time_scope, range);
    data.plan_span = { start: data.tasks[0].start, end: data.tasks[data.tasks.length - 1].end };
    return data;
  };
  const mountGantt = (data, selections) => h.mount(PlanGantt, { data, prepared: h.prepare(M, data), graph: GanttGraph.create(data.gantt_graph), asOf: '2026-05-11T12:00:00',
    query: '', selected: null, mode: 'machine', onModeChange() {}, baselineSlice: h.slice(), graphSlice: h.slice(), onSelect: task => selections.push(task.task_ref), onQuery() {} });
  const focused = [], board = { focus: () => focused.push('board') };
  const trackEvent = x => {
    const track = { getBoundingClientRect: () => ({ left: 0, top: 0 }), closest: () => board };
    return { clientX: x, clientY: 30, currentTarget: track, target: track };
  };
  const trackOf = mounted => h.walk(mounted.tree).find(node => node.type === 'div' && node.props.className === 'plan-track');
  const listOf = mounted => h.walk(mounted.tree).find(node => node.props.role === 'listbox');
  const keyOn = (node, key) => node.props.onKeyDown({ key, preventDefault() {}, stopPropagation() {} });

  // 1) 10 道连续 1 分钟工序：830px / 7 天下每道约 0.082px，保底 1px 后 x=158.9 同时落在全部 10 条上。
  const minute = index => '2026-05-12T08:' + String(index).padStart(2, '0') + ':00';
  const tenData = windowed('2026-05-11T00:00:00', '2026-05-18T00:00:00', Array.from({ length: 10 }, (_, index) => ['T' + index, minute(index), minute(index + 1)]));
  const tenRefs = tenData.tasks.map(task => task.task_ref), tenSelected = [];
  const ten = mountGantt(tenData, tenSelected);
  await ten.settle();
  assert(h.walk(ten.tree).filter(node => node.type === 'button' && node.props['data-plan-bar']).every(node => node.props.style.width === 1), 'Each 1-minute bar is painted at the 1px floor');
  // 悬停摘要只为前三条生成选项（GanttPresentation.pickOption），点击展开列表时才为全部 10 条生成。
  const origPickOption = V.pickOption, optionKeys = [];
  V.pickOption = (...args) => { optionKeys.push(args[0]); return origPickOption(...args); };
  try {
    trackOf(ten).props.onMouseMove(trackEvent(158.9)); await ten.settle();
    const overlapTip = h.text(h.walk(ten.tree).find(node => node.props.role === 'tooltip'));
    assert(overlapTip.startsWith('此处重叠 10 条安排，点击后选择') && overlapTip.includes('B1 · 10 T0') && overlapTip.includes('另有 7 条'), 'Hovering the shared pixel summarizes the overlap: ' + overlapTip);
    assert.deepEqual(Array.from(new Set(optionKeys)), tenRefs.slice(0, 3), 'The hover summary builds options for the first three bars only');
    trackOf(ten).props.onClick(trackEvent(158.9)); await ten.settle();
    assert.deepEqual(Array.from(new Set(optionKeys)).sort(), tenRefs.slice().sort(), 'Opening the picker builds an option for every bar under the pointer');
  } finally { V.pickOption = origPickOption; }
  const options = list => h.walk(list).filter(node => node.props.role === 'option');
  assert.deepEqual(options(listOf(ten)).map(node => h.text(h.walk(node).find(child => child.type === 'strong'))), tenData.tasks.map(task => 'B1 · ' + task.sequence + ' ' + task.process_label),
    'Clicking the shared pixel lists all 10 bars in time order');
  assert(!h.walk(ten.tree).some(node => node.props.role === 'tooltip'), 'Opening the picker clears the hover tooltip');
  options(listOf(ten))[0].props.onClick(); await ten.settle();
  assert.deepEqual([tenSelected, !!listOf(ten), focused], [[tenRefs[0]], false, ['board']], 'Choosing the first option selects it, closes the picker and returns focus');
  trackOf(ten).props.onClick(trackEvent(158.9)); await ten.settle();
  keyOn(listOf(ten), 'End'); await ten.settle();
  assert.equal(options(listOf(ten))[9].props['aria-selected'], true, 'End moves to the last option');
  keyOn(listOf(ten), 'Enter'); await ten.settle();
  assert.deepEqual(tenSelected, [tenRefs[0], tenRefs[9]], 'Keyboard End + Enter selects the tenth bar');
  trackOf(ten).props.onClick(trackEvent(158.9)); await ten.settle();
  keyOn(listOf(ten), 'Escape'); await ten.settle();
  assert.deepEqual([tenSelected.length, !!listOf(ten), focused.length], [2, false, 3], 'Escape closes the picker without selecting and returns focus');
  // 条按钮自己的键盘激活（Enter / 空格合成的点击）冒泡到轨道时不再按指针命中一次。
  const firstButton = h.walk(ten.tree).find(node => node.type === 'button' && node.props['data-plan-task'] === tenRefs[0]);
  trackOf(ten).props.onClick({ ...trackEvent(158.9), target: { closest: selector => selector === 'button' ? firstButton : null } }); await ten.settle();
  assert.deepEqual([tenSelected.length, !!listOf(ten)], [2, false], 'A keyboard click bubbling from a bar button is left to the button');
  // 滚动不产生指针事件：滚动后按指针最后的视口位置重新命中，条滚出指针下时提示清除（轨道在资源列 170px 与时间轴 52px 之后）。
  const viewTrack = { getBoundingClientRect: () => ({ left: 170, top: 52 }), closest: () => board };
  const tooltip = () => h.walk(ten.tree).some(node => node.props.role === 'tooltip');
  for (const clientX of [170 + 158.9, 170 + 159]) trackOf(ten).props.onMouseMove({ clientX, clientY: 52 + 30, currentTarget: viewTrack, target: viewTrack });
  await ten.settle();
  assert(tooltip(), 'Hovering the shared pixel in viewport coordinates shows the overlap tooltip');
  const scroller = h.walk(ten.tree).find(node => node.props['data-plan-scroll']);
  scroller.dom.scrollLeft = 100; scroller.props.onScroll();
  await new Promise(resolve => setTimeout(resolve, 5)); await ten.settle();
  assert(!tooltip(), 'Bars scrolled away from under the stationary pointer clear the tooltip');
  ten.unmount();

  // 2) 1 天窗口：22 分 12 秒的条在 830px 下约 12.8px，扣两端留隙后画在 [277.95, 288.18)，点中直接选中，相邻条之间的留隙不命中。
  const dayData = windowed('2026-05-11T00:00:00', '2026-05-12T00:00:00', [['X', '2026-05-11T08:00:00', '2026-05-11T08:22:12'], ['Y', '2026-05-11T08:22:12', '2026-05-11T08:44:24']]);
  const daySelected = [], day = mountGantt(dayData, daySelected);
  await day.settle();
  const scale = 830 / 86400000, xGeom = V.barGeometry(Date.parse('2026-05-11T08:00:00'), Date.parse('2026-05-11T08:22:12'), Date.parse('2026-05-11T00:00:00'), scale, true);
  assert(Math.abs(xGeom.rawWidth - 12.8) < .01, 'The 1-day window bar is about 12.8px wide: ' + xGeom.rawWidth);
  const xButton = h.walk(day.tree).find(node => node.type === 'button' && node.props['data-plan-task'] === dayData.tasks[0].task_ref);
  assert(Math.abs(xButton.props.style.left - xGeom.x) < 1e-9 && Math.abs(xButton.props.style.width - xGeom.width) < 1e-9, 'The explicit window locks the axis: the DOM bar sits at the window geometry');
  trackOf(day).props.onClick(trackEvent(xGeom.x + xGeom.width / 2)); await day.settle();
  trackOf(day).props.onClick(trackEvent(xGeom.rawX + xGeom.rawWidth)); await day.settle();
  trackOf(day).props.onClick(trackEvent(xGeom.rawX + xGeom.rawWidth * 1.5)); await day.settle();
  assert.deepEqual([daySelected, !!listOf(day)], [[dayData.tasks[0].task_ref, dayData.tasks[1].task_ref], false], 'A 12.8px bar is selected directly; the gap between neighbours hits nothing');
  day.unmount();

  // 3) 全局时间轴按每道工序真实占用的时间记桶：读取范围 08:00-12:00 里执行中的工序 06:00-10:00 有两段实占（06:00-07:00 的冻结实绩段
  //    在窗外，09:00-10:00 的计划尾段在窗内），只在 09:00-10:00 记桶，段间空档与窗外的段都不记；11:00 的零工时点画菱形、不进直方图。
  const hour = clock => Date.parse('2026-05-11T' + clock);
  const overviewData = windowed('2026-05-11T08:00:00', '2026-05-11T12:00:00', [['S', '2026-05-11T06:00:00', '2026-05-11T10:00:00'], ['P', '2026-05-11T11:00:00', '2026-05-11T11:00:00']]);
  const [executing, zero] = overviewData.tasks, segmentAt = (start, end, role) => ({ start: '2026-05-11T' + start, end: '2026-05-11T' + end, role,
    machine: { ref: executing.machine_ref, label: 'Machine 1' }, operator: { ref: executing.operator_ref, label: 'Operator 1' } });
  executing.occupied_segments = [segmentAt('06:00:00', '07:00:00', 'actual'), segmentAt('09:00:00', '10:00:00', 'planned')];
  Object.assign(zero, { event_kind: 'point', duration_seconds: 0, occupies_resources: false, operator_ref: null, operator_label: null });
  const overviewFacts = h.prepare(M, overviewData), fills = [], diamonds = [], origPaint = V.useCanvasPaint;
  const ctx = { fillRect: x => fills.push(x), strokeRect() {}, save() {}, restore() {}, setLineDash() {}, beginPath() {}, moveTo: (x, y) => diamonds.push([x, y]), lineTo() {}, closePath() {}, fill() {}, stroke() {} };
  V.useCanvasPaint = (_ref, paint) => paint(ctx, 640, 40, { primary: { edge: '#1' }, plan: { fill: '#2', edge: '#3' }, gold: '#4' });
  try {
    const overview = h.mount(Overview, { model: { start: overviewFacts.start, end: overviewFacts.end }, prepared: overviewFacts, cache: { current: null }, width: 1280, viewport: 640, left: 0, onPan() {} });
    await overview.settle();
    overview.unmount();
  } finally { V.useCanvasPaint = origPaint; }
  assert.deepEqual([Math.min(...fills), Math.max(...fills)], [160, 319], 'The overview histogram only counts the in-window occupied segment');
  assert.deepEqual(diamonds, [[480, 1]], 'The zero-duration point is drawn as a diamond, not counted in the histogram');
  // 打印泳道：读取范围 08:00-12:00 下跨左界的 07:00-09:00 与跨右界的 11:00-13:00 已由甘特条裁入轴域（SegmentLaneModel.bars），
  //    打印成 [0, 160) 与 [480, 640)，不平移、不伸出轴域。
  const printData = windowed('2026-05-11T08:00:00', '2026-05-11T12:00:00', [['L', '2026-05-11T07:00:00', '2026-05-11T09:00:00'], ['R', '2026-05-11T11:00:00', '2026-05-11T13:00:00']]);
  const printFacts = h.prepare(M, printData), printModel = M.layoutPrepared(M.selectPrepared(M.groupPrepared(printFacts, 'machine'), '', false, false, printFacts, null), 640);
  const [printRow] = printModel.rows;
  assert.equal(printModel.rows.length, 1, 'Both bars share one lane on the window-locked axis');
  const lane = V.layoutPrintLane(printRow, printRow.items, printModel, 640, () => '1', 170);
  assert.deepEqual(lane.marks.map(mark => [mark.x, mark.w]), [[0, 160], [480, 160]], 'Print lane bars clipped by the window stay inside [0, width] instead of being shifted');

  // 4) 外协工序人机「不适用」、执行主体写冻结的外协供应商（ArrangementExecutor）：严格按冻结 task.source === 'external' 判定，自制缺资源保留原「未知/未选/未填写」。
  const PlanDetailsUI = h.module('PlanDetailsUI.jsx'), ActualGanttModel = h.module('ActualGanttModel.js');
  const FieldTable = h.module('FieldTable.jsx').FieldTable, FieldDetail = h.module('FieldDetail.jsx').FieldDetail;
  const supRef = h.reference(501), extTask = { ...printData.tasks[0], source: 'external', machine_ref: null, machine_label: null, operator_ref: null, operator_label: null, supplier_ref: supRef, supplier_label: '外协商甲', occupied_segments: [] };
  const intMissingTask = { ...printData.tasks[1], source: 'internal', machine_ref: null, machine_label: null, operator_ref: null, operator_label: null, supplier_ref: null, supplier_label: null, occupied_segments: [] };
  assert.deepEqual([M.barLabel({ task: extTask }, 'machine'), M.barLabel({ task: extTask }, 'operator')], ['不适用', '不适用'], 'PlanGanttModel 外协空人机返回不适用');
  assert.deepEqual([M.barLabel({ task: intMissingTask }, 'machine'), M.barLabel({ task: intMissingTask }, 'operator')], ['未选设备', '未选人员'], 'PlanGanttModel 自制缺资源保留未选设备/未选人员');
  assert(M.taskTitle(extTask, null, false).includes('外协供应商：外协商甲') && !M.taskTitle(extTask, null, false).includes('不适用 / 不适用'), 'PlanGanttModel 外协悬浮提示写冻结的外协供应商');
  const planSourceData = { ...printData, tasks: [extTask, intMissingTask], resources: [{ ref: supRef, label: '外协商甲', business_code: 'SUP1' }] };
  const planSourcePrep = h.prepare(M, planSourceData);
  const extDetailText = h.text(h.render(PlanDetailsUI.TaskDetail, { data: planSourceData, prepared: planSourcePrep, graph: GanttGraph.create(planSourceData.gantt_graph), selected: { task: extTask, before: false }, onSelect() {}, onRelated() {}, renderTrial: () => null, onField() {}, scope: {}, query: {}, disabled: false }));
  assert(extDetailText.includes('设备不适用') && extDetailText.includes('人员不适用') && extDetailText.includes('外协供应商外协商甲'), extDetailText);
  const intDetailText = h.text(h.render(PlanDetailsUI.TaskDetail, { data: planSourceData, prepared: planSourcePrep, graph: GanttGraph.create(planSourceData.gantt_graph), selected: { task: intMissingTask, before: false }, onSelect() {}, onRelated() {}, renderTrial: () => null, onField() {}, scope: {}, query: {}, disabled: false }));
  assert(intDetailText.includes('设备未选设备') && intDetailText.includes('人员未选人员') && !intDetailText.includes('供应商'), intDetailText);
  const mkActualItem = task => ({
    task,
    execution: { execution_state: 'started', known_completed_quantity: 1, remaining_quantity: 1, confirmed_finish: null, completion_basis: null, data_gaps: [],
      reports: [{ report_ref: h.reference(601), report_no: 'R-1', actual_start: task.start, actual_end: task.end, completed_quantity: 1, effective_processing_hours: null, actual_machine_ref: null, actual_operator_ref: null, remark: '' }] },
    deviation: { complete: false, finish_deviation_minutes: null, finish_late: false, unclosed: false },
  });
  const extActual = mkActualItem(extTask), intActual = mkActualItem(intMissingTask);
  const emptyLabels = new Map();
  const extDesc = ActualGanttModel.describe(extActual, emptyLabels, extActual.execution.reports[0]).join('\n');
  const intDesc = ActualGanttModel.describe(intActual, emptyLabels, intActual.execution.reports[0]).join('\n');
  assert(extDesc.includes('外协供应商：外协商甲') && !extDesc.includes('计划资源：') && extDesc.includes('实际资源：不适用 / 不适用'), extDesc);
  assert(intDesc.includes('计划资源：设备未填写 / 人员未填写') && intDesc.includes('实际资源：设备未填写 / 人员未填写'), intDesc);
  const actualPrepared = ActualGanttModel.prepare({ items: [extActual, intActual], resources: [], axis_span: { start: extTask.start, end: extTask.end } }, extTask.start);
  const actualMachineGroups = ActualGanttModel.groupPrepared(actualPrepared, 'machine').groups;
  assert.deepEqual(actualMachineGroups.map(g => [g.id, g.label]), [['external', '外协供应商'], ['unbound', '设备未填写']], 'ActualGanttModel 设备模式外协独立泳道且自制缺资源归 unbound');
  const actualOperatorGroups = ActualGanttModel.groupPrepared(actualPrepared, 'operator').groups;
  assert.deepEqual(actualOperatorGroups.map(g => [g.id, g.label]), [['external', '外协供应商'], ['unbound', '人员未填写']], 'ActualGanttModel 人员模式外协独立泳道且自制缺资源归 unbound');
  assert.equal(ActualGanttModel.partLane({ machine_ref: null, operator_ref: null }, 'machine', 'B1', true), 'external', 'ActualGanttModel.partLane 外协定位指向 external 泳道');
  assert.equal(ActualGanttModel.partLane({ machine_ref: null, operator_ref: null }, 'operator', 'B1', false), 'unbound', 'ActualGanttModel.partLane 自制空资源定位指向 unbound 泳道');
  const planMachineGroups = M.groupPrepared(planSourcePrep, 'machine').groups.map(f => [f.group.id, f.group.label]);
  assert.deepEqual(planMachineGroups, [['external', '外协供应商'], ['unbound', '未选设备']], 'PlanGanttModel 设备模式外协独立泳道且自制缺资源归 unbound');
  const planOperatorGroups = M.groupPrepared(planSourcePrep, 'operator').groups.map(f => [f.group.id, f.group.label]);
  assert.deepEqual(planOperatorGroups, [['external', '外协供应商'], ['unbound', '未选人员']], 'PlanGanttModel 人员模式外协独立泳道且自制缺资源归 unbound');

  // 4b) 计划甘特设备/人员视图稳定分区排序（D4b）：本厂真实资源（含仅存在于 baseline 的资源组）按原序在前，external 与 unbound 保持相对顺序排末尾；按批次视图不动。
  {
    const mA = h.reference(511), mB = h.reference(512), oA = h.reference(513);
    const tIntA = { ...printData.tasks[0], task_ref: h.reference(521), operation_ref: h.reference(531), batch_id: 'B-INT-A', source: 'internal', machine_ref: mA, machine_label: '机床A', operator_ref: oA, operator_label: '甲', occupied_segments: [] };
    const tExtFirst = { ...extTask, task_ref: h.reference(522), operation_ref: h.reference(532), batch_id: 'B-EXT-0' };
    const tUnboundMid = { ...intMissingTask, task_ref: h.reference(523), operation_ref: h.reference(533), batch_id: 'B-UNB-1' };
    const tBaseOnlyB = { ...printData.tasks[1], task_ref: h.reference(524), operation_ref: h.reference(534), batch_id: 'B-BASE-B', source: 'internal', machine_ref: mB, machine_label: '机床B', operator_ref: oA, operator_label: '甲', occupied_segments: [] };
    const orderData = {
      ...printData,
      tasks: [tExtFirst, tUnboundMid, tIntA],
      resources: [
        { ref: supRef, label: '外协商甲', business_code: 'SUP1' },
        { ref: mA, label: '机床A', business_code: 'MA' },
        { ref: mB, label: '机床B', business_code: 'MB' },
        { ref: oA, label: '甲', business_code: 'OA' },
      ],
      projections: {
        ...printData.projections,
        baseline: {
          state: 'available',
          items_complete: true,
          items: [
            { operation_ref: tBaseOnlyB.operation_ref, change: 'removed', after_in_scope: false, before: tBaseOnlyB, after: null },
          ],
        },
      },
    };
    const orderPrep = h.prepare(M, orderData);
    const machSel = M.selectPrepared(M.groupPrepared(orderPrep, 'machine'));
    assert.deepEqual(machSel.groups.map(f => f.group.id), [mA, 'external', 'unbound'], '设备视图无原安排时将 external/unbound 稳定置后');
    const machBaseSel = M.selectPrepared(M.groupPrepared(orderPrep, 'machine'), '', false, true, orderPrep, M.groupBaseline(orderPrep, 'machine'));
    assert.deepEqual(machBaseSel.groups.map(f => f.group.id), [mA, mB, 'external', 'unbound'], '设备视图合并 baseline 独有资源组后仍将所有本厂资源排在 external/unbound 之前');
    const opSel = M.selectPrepared(M.groupPrepared(orderPrep, 'operator'));
    assert.deepEqual(opSel.groups.map(f => f.group.id), [oA, 'external', 'unbound'], '人员视图将 external/unbound 稳定置后');
    const batchSel = M.selectPrepared(M.groupPrepared(orderPrep, 'batch'));
    assert.deepEqual(batchSel.groups.map(f => f.group.id), ['B-EXT-0', 'B-UNB-1', 'B-INT-A'], '按批次视图保持原有批次顺序');
  }

  // 4b-2) R2-B4：PlanGanttModel 搜索词组与实际甘特同构（编码、原名、编码 · 名称；覆盖当前安排、纯原安排对照泳道、导出匹配计数与紧凑前缀去重；原安排编码搜索取自工作区资源目录，目录外历史原安排由下方冻结名称断言覆盖），泳道标题仍保持目录/冻结名称。
  {
    assert.equal(M.names, undefined, 'R2-B4: PlanGanttModel 内部辅助 names 不再对外暴露');
    assert.equal(M.searchText, undefined, 'R2-B4: PlanGanttModel 内部辅助 searchText 不再对外暴露');
    const pm1 = h.reference(581), pm2 = h.reference(582), pmB = h.reference(583), pmOld = h.reference(584), po1 = h.reference(585);
    const pt1 = { ...printData.tasks[0], task_ref: h.reference(591), operation_ref: h.reference(601), batch_id: 'BP-1', source: 'internal', machine_ref: pm1, machine_label: '数控车床', operator_ref: po1, operator_label: '张师傅', occupied_segments: [] };
    const pt2 = { ...printData.tasks[1], task_ref: h.reference(592), operation_ref: h.reference(602), batch_id: 'BP-2', source: 'internal', machine_ref: pm2, machine_label: 'M2  数控车床', operator_ref: po1, operator_label: '张师傅', occupied_segments: [] };
    const pb1Renamed = { ...printData.tasks[0], task_ref: h.reference(593), operation_ref: h.reference(601), batch_id: 'BP-1', source: 'internal', machine_ref: pm1, machine_label: '老车床', operator_ref: po1, operator_label: '张师傅', occupied_segments: [] };
    const pbOnly = { ...printData.tasks[1], task_ref: h.reference(594), operation_ref: h.reference(603), batch_id: 'BP-BASE', source: 'internal', machine_ref: pmB, machine_label: '立式铣床', operator_ref: po1, operator_label: '张师傅', occupied_segments: [] };
    const pbRetired = { ...printData.tasks[1], task_ref: h.reference(595), operation_ref: h.reference(604), batch_id: 'BP-OLD', source: 'internal', machine_ref: pmOld, machine_label: '已退役磨床', operator_ref: po1, operator_label: '张师傅', occupied_segments: [] };
    const planSearchData = {
      ...printData,
      tasks: [pt1, pt2],
      resources: [
        { kind: 'machine', ref: pm1, business_code: 'M1', label: '数控车床' },
        { kind: 'machine', ref: pm2, business_code: 'M2', label: 'M2  数控车床' },
        { kind: 'machine', ref: pmB, business_code: 'MB', label: '立式铣床' },
        { kind: 'operator', ref: po1, business_code: 'O1', label: '张师傅' },
      ],
      projections: {
        ...printData.projections,
        baseline: {
          state: 'available',
          items_complete: true,
          items: [
            { operation_ref: pt1.operation_ref, change: 'changed', after_in_scope: true, before: pb1Renamed, after: { task_ref: pt1.task_ref } },
            { operation_ref: pbOnly.operation_ref, change: 'removed', after_in_scope: false, before: pbOnly, after: null },
            { operation_ref: pbRetired.operation_ref, change: 'removed', after_in_scope: false, before: pbRetired, after: null },
          ],
        },
      },
    };
    const psPrep = h.prepare(M, planSearchData);
    assert.deepEqual([psPrep.labels.get(pm1), psPrep.labels.get(pmB)], ['数控车床', '立式铣床'], '泳道标题保持目录原名不变');
    const psGrouped = M.groupPrepared(psPrep, 'machine');
    const psBaseGrouped = M.groupBaseline(psPrep, 'machine');
    const currentMatched = query => M.selectPrepared(psGrouped, query, false, false, psPrep, null).tasks.map(t => t.task_ref);
    const baselineRowsMatched = query => M.layoutPrepared(M.selectPrepared(psGrouped, query, false, true, psPrep, psBaseGrouped), 800).rows.filter(r => r.before).flatMap(r => r.items.map(i => i.task.task_ref));
    for (const [query, expected] of [
      ['M1', [pt1.task_ref]],
      ['数控车床', [pt1.task_ref, pt2.task_ref]],
      ['M1 · 数控车床', [pt1.task_ref]],
      ['M2', [pt2.task_ref]],
      ['M2  数控车床', [pt2.task_ref]],
      ['M2 · 数控车床', [pt2.task_ref]],
      ['O1', [pt1.task_ref, pt2.task_ref]],
      ['O1 · 张师傅', [pt1.task_ref, pt2.task_ref]],
    ]) {
      assert.deepEqual(currentMatched(query), expected, 'PlanGanttModel 当前安排命中: ' + query);
      assert.equal(M.matching(M.prepareTasks(planSearchData), query).length, expected.length, 'PlanExportUI 导出匹配计数命中: ' + query);
    }
    for (const [query, expectedBefore] of [
      ['MB', [pbOnly.task_ref]],
      ['立式铣床', [pbOnly.task_ref]],
      ['MB · 立式铣床', [pbOnly.task_ref]],
      ['M1 · 老车床', [pb1Renamed.task_ref]],
      ['已退役磨床', [pbRetired.task_ref]],
    ]) {
      assert.deepEqual(baselineRowsMatched(query), expectedBefore, 'PlanGanttModel 原安排对照泳道命中: ' + query);
    }
    assert.deepEqual(baselineRowsMatched('数控车床'), [], '原安排对照搜索不泄漏改名后的现用名称');
    assert.deepEqual(M.selectPrepared(psGrouped).tasks.map(t => t.task_ref), [pt1.task_ref, pt2.task_ref], '保留 selectPrepared(grouped) 省参契约');

    // 当前安排一侧的资源改名：安排行冻结的设备名、人员名（machine_label / operator_label）或实占段冻结的设备名（seg.machine.label）
    // 是改名前的名称，工作区资源目录和泳道标题是现名。冻结名、「编码 · 冻结名」、目录现名（泳道标题）都能搜到这道安排，导出匹配计数同口径。
    const rm3 = h.reference(586), rm4 = h.reference(587), ro2 = h.reference(588);
    const prRow = { ...printData.tasks[0], task_ref: h.reference(596), operation_ref: h.reference(605), batch_id: 'BP-RN-ROW', source: 'internal',
      machine_ref: rm3, machine_label: '旧镗床', operator_ref: ro2, operator_label: '李工', occupied_segments: [] };
    // 执行中的工序：开工时冻结的实绩段记着改名前的设备名，计划尾段与安排行是保存时的现名。
    const renamedSeg = (start, end, role, label) => ({ start: '2026-05-11T' + start, end: '2026-05-11T' + end, role,
      machine: { ref: rm4, label }, operator: { ref: po1, label: '张师傅' } });
    const prSeg = { ...printData.tasks[1], task_ref: h.reference(597), operation_ref: h.reference(606), batch_id: 'BP-RN-SEG', source: 'internal',
      machine_ref: rm4, machine_label: '新铣床', operator_ref: po1, operator_label: '张师傅',
      occupied_segments: [renamedSeg('11:00:00', '12:00:00', 'actual', '旧铣床'), renamedSeg('12:00:00', '13:00:00', 'planned', '新铣床')] };
    const renameData = {
      ...printData,
      tasks: [prRow, prSeg],
      resources: [
        { kind: 'machine', ref: rm3, business_code: 'M3', label: '新镗床' },
        { kind: 'machine', ref: rm4, business_code: 'M4', label: '新铣床' },
        { kind: 'operator', ref: ro2, business_code: 'O2', label: '李师傅' },
        { kind: 'operator', ref: po1, business_code: 'O1', label: '张师傅' },
      ],
      projections: { ...printData.projections, baseline: { state: 'available', items_complete: true, items: [] } },
    };
    const rnPrep = h.prepare(M, renameData), rnGrouped = M.groupPrepared(rnPrep, 'machine');
    assert.deepEqual(rnGrouped.groups.map(f => [f.group.id, f.group.label]), [[rm3, '新镗床'], [rm4, '新铣床']], '当前安排改名后泳道标题仍是目录现名');
    for (const [query, expected] of [
      ['旧镗床', [prRow.task_ref]],
      ['M3 · 旧镗床', [prRow.task_ref]],
      ['新镗床', [prRow.task_ref]],
      ['M3 · 新镗床', [prRow.task_ref]],
      ['李工', [prRow.task_ref]],
      ['O2 · 李工', [prRow.task_ref]],
      ['李师傅', [prRow.task_ref]],
      ['旧铣床', [prSeg.task_ref]],
      ['M4 · 旧铣床', [prSeg.task_ref]],
      ['新铣床', [prSeg.task_ref]],
      ['M4 · 新铣床', [prSeg.task_ref]],
    ]) {
      assert.deepEqual(M.selectPrepared(rnGrouped, query, false, false, rnPrep, null).tasks.map(t => t.task_ref), expected, 'PlanGanttModel 当前安排改名后命中: ' + query);
      assert.equal(M.matching(M.prepareTasks(renameData), query).length, expected.length, 'PlanExportUI 导出匹配计数在当前安排改名后命中: ' + query);
    }
  }

  // 4c) 现场实际甘特资源编码消歧（prepare.labels + Range 下拉）、余段/空态去重与空 marks 不挂 DenseRow。
  {
    const ActualGanttControls = h.module('ActualGanttControls.jsx');
    const ActualGanttRows = h.module('ActualGanttRows.jsx').default;
    const dupM1 = h.reference(541), dupM2 = h.reference(542);
    const dupResources = [
      { kind: 'machine', ref: dupM1, business_code: 'M1', label: '数控车床' },
      { kind: 'machine', ref: dupM2, business_code: 'M2', label: '数控车床' },
    ];
    assert.equal(ActualGanttModel.names, undefined, 'ActualGanttModel 内部辅助 names 不再对外暴露');
    const rangeTree = h.render(ActualGanttControls.Range, { scope: {}, resources: dupResources, onApply() {}, busy: false });
    const rangeOptions = h.walk(rangeTree).filter(n => n.type === 'option').map(h.text);
    assert(rangeOptions.includes('设备 · M1 · 数控车床') && rangeOptions.includes('设备 · M2 · 数控车床'), rangeOptions.join(' | '));

    const tCross = { ...printData.tasks[0], task_ref: h.reference(551), operation_ref: h.reference(552), batch_id: 'B-CROSS', source: 'internal', machine_ref: dupM1, operator_ref: null, occupied_segments: [] };
    const crossItem = {
      task: tCross,
      execution: {
        execution_state: 'started', known_completed_quantity: 2, remaining_quantity: 8, confirmed_finish: null, completion_basis: null, data_gaps: [],
        reports: [{ report_ref: h.reference(553), report_no: 'R-NOSTART', actual_start: null, actual_end: null, completed_quantity: 2, effective_processing_hours: null, effective_processing_hours_exact: null, actual_machine_ref: dupM2, actual_operator_ref: null, remark: '' }],
      },
      deviation: { complete: false, finish_deviation_minutes: null, finish_late: false, unclosed: false },
    };
    const crossPrep = ActualGanttModel.prepare({ items: [crossItem], resources: dupResources, axis_span: { start: tCross.start, end: tCross.end } }, tCross.start);
    assert.deepEqual([crossPrep.labels.get(dupM1), crossPrep.labels.get(dupM2)], ['M1 · 数控车床', 'M2 · 数控车床'], 'ActualGanttModel.prepare 区分同名不同编码资源');
    const crossLayout = ActualGanttModel.layoutPrepared(ActualGanttModel.selectPrepared(ActualGanttModel.groupPrepared(crossPrep, 'machine'), { query: '', late: 'all', feedback: 'all', onlySelected: false, selected: null }), {});
    const rowsTree = h.render(ActualGanttRows, {
      model: crossLayout, view: { mode: 'machine', collapsed: {}, selected: null },
      width: 600, viewport: 600, left: 0, top: 0, height: 600, labelWidth: 200, dense: true,
      active: { target: null, critical: new Set(), related: new Set() },
      onSelect() {}, onHover() {}, onOverlap() {}, onChainTarget() {}, onFocusMark() {}, onStep() {}, patch() {},
    });
    const allRowNodes = h.walk(rowsTree);
    const virtualRows = allRowNodes.filter(n => n.type === 'div' && n.props && n.props['data-task-row'] === tCross.task_ref);
    assert.equal(virtualRows.length, 3, '跨资源含已知正余量产生 M1 actual + M1 remaining + M2 actual 三行');
    const zeroRemPrep = ActualGanttModel.prepare({
      items: [
        { ...crossItem, execution: { ...crossItem.execution, remaining_quantity: 0 } },
        { ...crossItem, task: { ...tCross, task_ref: h.reference(555) }, execution: { ...crossItem.execution, remaining_quantity: null } },
      ],
      resources: dupResources,
      axis_span: { start: tCross.start, end: tCross.end },
    }, tCross.start);
    const zeroRemLayout = ActualGanttModel.layoutPrepared(ActualGanttModel.selectPrepared(ActualGanttModel.groupPrepared(zeroRemPrep, 'machine'), { query: '', late: 'all', feedback: 'all', onlySelected: false, selected: null }), {});
    assert.equal(zeroRemLayout.rows.filter(r => r.kind === 'remaining').length, 0, 'R2-B4: remaining_quantity 为 0 或 null 时不生成剩余行');
    const remRow = virtualRows.find(n => n.props['data-kind'] === 'remaining');
    const remText = h.text(remRow);
    assert(remText.includes('执行剩余 8.00 件') && !remText.includes('剩余数量还没安排'), remText);
    assert(!h.walk(remRow).some(n => n.type === 'canvas'), 'remaining 空 marks 行在 dense=true 下绝不挂载 DenseRow canvas');
    assert(!allRowNodes.some(n => n.props && typeof n.props.className === 'string' && n.props.className.includes('fg-wait')), '消除 .fg-track 内重复的 .fg-wait 堆叠');
    // M2 跨资源行无 baseline 且报工缺 actual_start -> marks=[]，不挂 canvas，但在冻结列保留“本次开工待补”。
    const crossActualRow = virtualRows.find(n => n.props['data-kind'] === 'actual' && h.text(n).includes('本次开工待补'));
    assert(crossActualRow, '跨资源缺开工时间的报工行在冻结列保留“本次开工待补”提示');
    assert(!h.walk(crossActualRow).some(n => n.type === 'canvas'), '空 marks 的跨资源行在 dense=true 下绝不挂载 DenseRow canvas');
    // M1 有 baseline mark -> dense=true 下挂载 canvas，且无 aria-disabled，tabIndex=0。
    const baselineActualRow = virtualRows.find(n => n.props['data-kind'] === 'actual' && n !== crossActualRow);
    const mountedCanvas = h.walk(baselineActualRow).find(n => n.type === 'canvas' && n.props['data-actual-canvas']);
    assert(mountedCanvas && mountedCanvas.props.tabIndex === 0 && mountedCanvas.props['aria-disabled'] === undefined, '有 marks 的行在 dense=true 下正常挂载可聚焦 DenseRow canvas');

    // 簇 4-A1：现场实际甘特本地搜索统一覆盖 business_code、原始含多空格 label 与去重标准展示名（不误吞 M10），与导出 CSV 100% 同源一致。
    const searchM1 = h.reference(561), searchM2 = h.reference(562), searchM10 = h.reference(563);
    const searchResources = [
      { kind: 'machine', ref: searchM1, business_code: 'M1', label: 'M1  车床' },
      { kind: 'machine', ref: searchM2, business_code: 'M2', label: '车床' },
      { kind: 'machine', ref: searchM10, business_code: 'M1', label: 'M10 磨床' },
    ];
    const mkSearchItem = (id, machineRef, reportMachineRef = null) => ({
      task: { ...tCross, task_ref: h.reference(id), operation_ref: h.reference(id + 1), batch_id: 'B-S-' + id, machine_ref: machineRef, operator_ref: null },
      execution: {
        execution_state: 'started', known_completed_quantity: 1, remaining_quantity: 1, confirmed_finish: null, completion_basis: null, data_gaps: [],
        reports: reportMachineRef ? [{ report_ref: h.reference(id + 2), report_no: 'R-' + id, actual_start: tCross.start, actual_end: tCross.end, completed_quantity: 1, effective_processing_hours: null, effective_processing_hours_exact: null, actual_machine_ref: reportMachineRef, actual_operator_ref: null, remark: '' }] : [],
      },
      deviation: { complete: false, finish_deviation_minutes: null, finish_late: false, unclosed: false },
    });
    const sItem1 = mkSearchItem(571, searchM1), sItem2 = mkSearchItem(574, searchM2), sItem3 = mkSearchItem(577, searchM10);
    const searchPrep = ActualGanttModel.prepare({ items: [sItem1, sItem2, sItem3], resources: searchResources, axis_span: { start: tCross.start, end: tCross.end } }, tCross.start);
    assert.deepEqual([searchPrep.labels.get(searchM1), searchPrep.labels.get(searchM2), searchPrep.labels.get(searchM10)],
      ['M1 · 车床', 'M2 · 车床', 'M1 · M10 磨床'], '泳道与悬停 labels 继续保持去重展示名且不误吞 M10');
    const searchGroup = ActualGanttModel.groupPrepared(searchPrep, 'machine');
    const matchedRefs = query => ActualGanttModel.selectPrepared(searchGroup, { query, late: 'all', feedback: 'all', onlySelected: false, selected: null }).items.map(item => item.task.task_ref);
    assert.deepEqual(matchedRefs('M1  车床'), [sItem1.task.task_ref], '含双空格原始 label 可被本地搜索命中');
    assert.deepEqual(matchedRefs('M1 · 车床'), [sItem1.task.task_ref], '标准展示名 M1 · 车床 命中 M1');
    assert.deepEqual(matchedRefs('M2'), [sItem2.task.task_ref], '仅按 business_code M2 命中 M2');
    assert.deepEqual(matchedRefs('M2 · 车床'), [sItem2.task.task_ref], '标准展示名 M2 · 车床 命中 M2');
    assert.deepEqual(matchedRefs('车床'), [sItem1.task.task_ref, sItem2.task.task_ref], '按名称车床命中两台车床');
    assert.deepEqual(matchedRefs('M1 · M10 磨床'), [sItem3.task.task_ref], 'M10 不被 M1 前缀误吞');
  }
  const mkFieldTask = (refId, src) => ({
    task_ref: h.reference(refId), plan_ref: h.reference(1), operation_ref: h.reference(refId + 10), batch_id: 'B-' + refId, part_name: '件', sequence: 10, operation_label: '10 工序',
    piece_id: null, quantity: 10, batch_quantity: 10, quantity_reason: null, source: src, processing_hours_applicable: src !== 'external',
    planned_machine_label: null, planned_operator_label: null, planned_start: '2026-05-11T08:00:00', planned_end: '2026-05-11T10:00:00',
    execution: { execution_state: 'started', known_completed_quantity: 2, remaining_quantity: 8, unknown_record_count: 0, data_quality: 'complete', open_pause: null, finish_estimate: null,
      write_context: { write_token: null, capabilities: {}, blocked_reasons: [] }, data_gaps: [],
      reports: [{ report_ref: h.reference(refId + 20), report_no: 'R-' + refId, recorded_plan_relation: 'current', completed_quantity: 2, actual_start: '2026-05-11T08:00:00', actual_end: null,
        effective_processing_hours: null, processing_hours_applicable: src !== 'external', actual_machine_label: null, actual_operator_label: null, remark: '',
        write_context: { write_token: null, capabilities: {}, blocked_reasons: [] }, correction_history: [] }],
      voided_reports: [{ void_fact: { void_fact_ref: h.reference(refId + 30), recorded_at: '2026-05-11T08:30:00', local_operator: '甲', declared_operator: '甲', reason: '错录' },
        report: { report_ref: h.reference(refId + 40), report_no: 'RV-' + refId, completed_quantity: 1, actual_start: '2026-05-11T08:00:00', actual_end: null,
          effective_processing_hours: null, processing_hours_applicable: src !== 'external', actual_machine_label: null, actual_operator_label: null, remark: '',
          recorded_at: '2026-05-11T08:10:00', local_operator: '甲', declared_operator: '甲', source: 'manual', revision_ref: h.reference(refId + 50), correction_history: [] } }] },
  });
  const ftExt = mkFieldTask(701, 'external'), ftInt = mkFieldTask(702, 'internal');
  const ftTree = h.render(FieldTable, { tasks: [ftExt, ftInt], loading: false, loaded: true, filtered: false, onClear() {}, error: null, onRetry() {}, opened: null, onOpen() {}, disabled: false, canCollapseOpened: false });
  const ftRowText = taskRef => h.text(h.walk(ftTree).find(n => n.type === 'tr' && n.props['data-field-task'] === taskRef).children[1]);
  assert.equal(ftRowText(ftExt.task_ref), '未指定外协供应商', 'FieldTable 外协计划执行主体写冻结的外协供应商（未记供应商写未指定外协供应商）');
  assert.equal(ftRowText(ftInt.task_ref), '未知未知', 'FieldTable 自制空计划人机保留未知');
  h.serve({
    'POST /api/workbench/v1/execution/tasks/*': call => h.route.envelope({ task: call.path.includes(ftExt.task_ref) ? ftExt : ftInt }, { snapshot_ref: 's'.repeat(32), as_of: '2026-05-11T09:00:00' }),
  });
  const fdProps = { scope: {}, returnContext: {}, snapshot: 's'.repeat(32), command: h.commandStub({ phase: 'idle', busy: false }), editor: null, retained: null,
    onTaskStatus() {}, onDraft() {}, onEdit() {}, onCloseEditor() {}, onNavigate() {}, nextDraft: null, onContinueReady() {}, onRefresh() {},
    isCurrentOfficial: false, refreshing: false, progress: { locked: false } };
  const allText = node => node == null || typeof node === 'boolean' ? '' : typeof node !== 'object' ? String(node) : Array.isArray(node) ? node.map(allText).join('') : allText(node.children);
  const fdExt = h.mount(FieldDetail, { ...fdProps, taskRef: ftExt.task_ref });
  const fdExtText = allText(await fdExt.settle());
  assert(fdExtText.includes('不适用不适用') && fdExtText.includes('原设备 / 人员不适用 / 不适用'), fdExtText);
  fdExt.unmount();
  const fdInt = h.mount(FieldDetail, { ...fdProps, taskRef: ftInt.task_ref });
  const fdIntText = allText(await fdInt.settle());
  assert(fdIntText.includes('未填写未填写') && fdIntText.includes('原设备 / 人员未填写 / 未填写'), fdIntText);
  fdInt.unmount();

  // B4 Bug 2 + C1/C2/C4/C6：ExpandableFrame 与 Modal 的生命周期绑定、焦点边界、打印隐藏保锁、反序双锁释放与 Escape 优先级协同
  {
    const ResourceControls = h.module('ResourceControls.jsx');
    const GanttPresentationUI = h.module('GanttPresentationUI.jsx');
    const RunCandidateWorkspaceMod = h.module('RunCandidateWorkspace.jsx').default;
    const TrialWorkspaceMod = h.module('TrialWorkspace.jsx').TrialWorkspaceSession;
    const w = h.runtime, doc = w.document;
    const prevSetAttr = doc.documentElement.setAttribute, prevRemoveAttr = doc.documentElement.removeAttribute, prevGetAttr = doc.documentElement.getAttribute;
    const prevAdd = doc.addEventListener, prevRemove = doc.removeEventListener, prevGetCS = w.getComputedStyle;
    const prevActive = doc.activeElement;
    const htmlAttrs = new Map(), listeners = new Map();
    doc.documentElement.setAttribute = (name, value) => htmlAttrs.set(name, String(value));
    doc.documentElement.removeAttribute = name => htmlAttrs.delete(name);
    doc.documentElement.getAttribute = name => (htmlAttrs.has(name) ? htmlAttrs.get(name) : null);
    doc.addEventListener = (type, fn) => { if (!listeners.has(type)) listeners.set(type, new Set()); listeners.get(type).add(fn); };
    doc.removeEventListener = (type, fn) => { if (listeners.has(type)) listeners.get(type).delete(fn); };
    w.getComputedStyle = () => ({ visibility: 'visible', getPropertyValue: () => '' });
    const dispatchDocKey = (key, extra = {}) => {
      let prevented = false;
      const event = {
        key, shiftKey: false, target: { closest: () => null }, ...extra,
        get defaultPrevented() { return prevented; },
        preventDefault() { prevented = true; },
        stopPropagation() {},
      };
      for (const fn of Array.from(listeners.get('keydown') || [])) fn(event);
      return event;
    };
    const dispatchDocFocusIn = target => {
      for (const fn of Array.from(listeners.get('focusin') || [])) fn({ target });
    };
    const isScrollLocked = () => doc.documentElement.getAttribute('data-wb-scroll-lock') === 'true';
    const makeFocusable = label => {
      const node = {
        label, isConnected: true, tabIndex: 0,
        matches: () => false, closest: () => null,
        getClientRects: () => [{ width: 80, height: 30 }],
        focus() { doc.activeElement = this; },
      };
      return node;
    };
    const firstBtn = { ...makeFocusable('first'), tagName: 'BUTTON' }, outsideBtn = { ...makeFocusable('outside'), tagName: 'BUTTON' };
    const closedDetails = { tagName: 'DETAILS', open: false, children: [], parentElement: null };
    const disclosureSummary = { ...makeFocusable('summary'), tagName: 'SUMMARY', parentElement: closedDetails };
    const hiddenDetailsBtn = { ...makeFocusable('hidden-inside-details'), tagName: 'BUTTON', parentElement: closedDetails };
    const innerClosedDetails = { tagName: 'DETAILS', open: false, children: [], parentElement: closedDetails };
    const nestedSummary = { ...makeFocusable('nested-summary'), tagName: 'SUMMARY', parentElement: innerClosedDetails };
    innerClosedDetails.children = [nestedSummary];
    closedDetails.children = [disclosureSummary, hiddenDetailsBtn, innerClosedDetails];
    const popupBtn = { ...makeFocusable('popup-option'), tagName: 'BUTTON', closest: sel => (sel.includes('.wb-control-popup') ? {} : null) };
    let modalOpenState = false, setModalOpenRef = null, showBoardState = true, setShowBoardRef = null, forceTickRef = null;
    let expandTriggerFocus = 0, toggleExpandRef = null, modalVisibleBox = true, dialogNode = null;
    const fakeTrigger = {
      ...makeFocusable('expand-trigger'), tagName: 'BUTTON',
      focus() { expandTriggerFocus++; doc.activeElement = fakeTrigger; },
    };
    const frameCandidates = [firstBtn, disclosureSummary, hiddenDetailsBtn, nestedSummary];
    const matchesSelector = (node, selector) => selector.split(',').map(part => part.trim()).some(part => {
      if (part === '[tabindex]') return node.hasTabIndexAttr === true;
      if (part === 'a[href]') return node.tagName === 'A' && Boolean(node.href);
      return node.tagName && node.tagName.toLowerCase() === part;
    });
    const frameNode = {
      isConnected: true, tabIndex: -1,
      contains: other => other === frameNode || frameCandidates.includes(other),
      querySelectorAll: selector => frameCandidates.filter(node => matchesSelector(node, selector)),
      focus() { doc.activeElement = frameNode; },
    };
    closedDetails.parentElement = frameNode;
    // 布局前为 dialog 与 ExpandableFrame 注入真实连接与几何桩，确保 Modal 首挂即持锁且 ExpandableFrame 可测焦点循环与打印隐藏。
    const origCreateElement = w.React.createElement;
    w.React.createElement = function (type, props, ...children) {
      if (type === 'div' && props && props.role === 'dialog' && props.ref && typeof props.ref === 'object' && !props.ref.current) {
        const node = {
          isConnected: true, getClientRects: () => (modalVisibleBox ? [{ width: 400, height: 300 }] : []),
          closest: () => null, matches: () => false, contains: other => other === node, querySelectorAll: () => [],
          focus() { doc.activeElement = this; },
        };
        dialogNode = node;
        props.ref.current = node;
      }
      if (type === 'div' && props && typeof props.className === 'string' && props.className.includes('test-expandable-frame') && props.ref && typeof props.ref === 'object') {
        props.ref.current = frameNode;
      }
      return origCreateElement.call(this, type, props, ...children);
    };
    function FullscreenModalHost() {
      const frameRef = w.React.useRef(null);
      const [showBoard, setShowBoard] = w.React.useState(true);
      const [modalOpen, setModalOpen] = w.React.useState(false);
      const [, setTick] = w.React.useState(0);
      showBoardState = showBoard;
      setShowBoardRef = setShowBoard;
      setModalOpenRef = setModalOpen;
      forceTickRef = () => setTick(n => n + 1);
      modalOpenState = modalOpen;
      return w.React.createElement('div', { 'data-show-board': showBoard ? 'true' : 'false' },
        showBoard && w.React.createElement(GanttPresentationUI.ExpandableFrame, {
          frameRef,
          className: 'test-expandable-frame wb-gantt-detail-layout',
          render: ({ expanded, toggle }) => {
            toggleExpandRef = toggle;
            return w.React.createElement('div', { 'data-expanded': expanded ? 'true' : 'false' },
              w.React.createElement('button', { type: 'button', 'data-expand-btn': 'true', onClick: toggle }, expanded ? '收起' : '展开'));
          },
        }),
        modalOpen && w.React.createElement(ResourceControls.Modal, { title: '全屏内弹窗', icon: 'check', onClose: () => setModalOpen(false), footer: null },
          w.React.createElement('p', null, '弹窗内容')));
    }
    const fm = h.mount(FullscreenModalHost, {});
    const frameDiv = () => h.walk(fm.tree).find(n => n.props && typeof n.props.className === 'string' && n.props.className.includes('test-expandable-frame'));
    const expandedAttr = () => {
      const box = h.walk(fm.tree).find(n => n.props && n.props['data-expanded'] !== undefined);
      return box ? box.props['data-expanded'] : null;
    };
    let hostFailed = false;
    try {
      await fm.settle();
      doc.activeElement = outsideBtn;
      assert.equal(isScrollLocked(), false, '初始未持有滚动锁');
      const expandBtn = () => h.walk(fm.tree).find(n => n.props && n.props['data-expand-btn'] === 'true');
      expandBtn().props.onClick({ currentTarget: fakeTrigger });
      await fm.settle();
      assert.equal(expandedAttr(), 'true', '点击展开进入全屏态');
      assert(frameDiv().props.className.includes('wb-gantt-expanded'), '展开后挂上 wb-gantt-expanded');
      assert.equal(isScrollLocked(), true, '进入全屏在根节点挂上 data-wb-scroll-lock="true"');
      assert.strictEqual(doc.activeElement, firstBtn, '展开时外部焦点迁入容器首个可聚焦元素');

      // 场景 1（A7+C2 全屏焦点边界）：<summary> 按真实选择器参与循环，单层/双层嵌套闭合 <details> 内部控件与内层 <summary> 均被排除；展开外层 <details> 后内层按钮与内层 <summary> 恢复可聚焦；独立弹层让位、背景 focusin 拉回。
      assert.equal(dispatchDocKey('Tab', { shiftKey: true }).defaultPrevented, true, '首个控件 Shift+Tab 被拦并回绕');
      assert.strictEqual(doc.activeElement, disclosureSummary, '外层 <details> 闭合时内部按钮与嵌套内层 <summary> 均不可聚焦，Shift+Tab 回绕到外层首个直接子 <summary>');
      assert.equal(dispatchDocKey('Tab', { shiftKey: false }).defaultPrevented, true, '末尾 <summary> Tab 被拦并回绕');
      assert.strictEqual(doc.activeElement, firstBtn, '外层 <details> 闭合时 Tab 从外层 <summary> 回绕到首个控件');
      closedDetails.open = true;
      assert.equal(dispatchDocKey('Tab', { shiftKey: true }).defaultPrevented, true);
      assert.strictEqual(doc.activeElement, nestedSummary, '展开外层 <details> 后内层闭合 <details> 的首个直接子 <summary> 进入焦点循环末尾');
      assert.equal(dispatchDocKey('Tab', { shiftKey: false }).defaultPrevented, true);
      assert.strictEqual(doc.activeElement, firstBtn);
      closedDetails.open = false;
      doc.activeElement = popupBtn;
      dispatchDocFocusIn(popupBtn);
      assert.strictEqual(doc.activeElement, popupBtn, '独立弹层 (.wb-control-popup) focusin 时 ExpandableFrame 让位不抢焦');
      doc.activeElement = outsideBtn;
      dispatchDocFocusIn(outsideBtn);
      assert.strictEqual(doc.activeElement, firstBtn, '背景元素 focusin 时焦点被拉回展开容器');

      // 场景 2（Escape 优先级与双锁协同）：全屏态下打开 Modal -> ExpandableFrame 让位 Tab/focusin/Escape -> 依次先关 Modal 再关全屏并清空监听。
      setModalOpenRef(true);
      await fm.settle();
      await Promise.resolve();
      assert.equal(ResourceControls.hasOpenModal(), true, 'Modal 挂载即进入活动弹窗栈');
      assert.equal(isScrollLocked(), true, '全屏 + Modal 两层持锁期间保持 data-wb-scroll-lock="true"');
      assert.strictEqual(doc.activeElement, dialogNode, '上层 Modal 挂载后真实接管焦点');
      dispatchDocFocusIn(dialogNode);
      assert.strictEqual(doc.activeElement, dialogNode, '上层 Modal 打开时 ExpandableFrame 不因 focusin 抢焦');
      doc.activeElement = firstBtn;
      dispatchDocKey('Tab', { shiftKey: true });
      assert.strictEqual(doc.activeElement, dialogNode, '上层 Modal 打开时 Tab 由 Modal 接管而不由 ExpandableFrame 劫持');

      dispatchDocKey('Escape');
      await fm.settle();
      await Promise.resolve();
      assert.equal(modalOpenState, false, '第一次 Escape 只关闭顶层 Modal');
      assert.equal(expandedAttr(), 'true', '存在 Modal 时 ExpandableFrame 不抢消费 Escape，全屏保持激活');
      assert.equal(ResourceControls.hasOpenModal(), false);
      assert.equal(isScrollLocked(), true, '关闭 Modal 后全屏仍持锁，保持 data-wb-scroll-lock="true"');

      dispatchDocKey('Escape');
      await fm.settle();
      assert.equal(expandedAttr(), 'false', '无活动 Modal 时 Escape 关闭全屏');
      assert.equal(isScrollLocked(), false, '退出全屏释放最后一把锁，移除 data-wb-scroll-lock');
      assert.equal(expandTriggerFocus, 1, '退出全屏归还焦点给仍在 DOM 的展开按钮');
      assert.equal((listeners.get('keydown') || new Set()).size, 0, '退出全屏后 keydown 监听完全移除');
      assert.equal((listeners.get('focusin') || new Set()).size, 0, '退出全屏后 focusin 监听完全移除');

      // 场景 3（C4 打印隐藏重渲染保锁）：Modal 打开期间打印 CSS 隐藏（getClientRects = []）触发重渲染，焦点不再落入隐藏弹窗，但滚动锁按生命周期保留。
      setModalOpenRef(true);
      await fm.settle();
      await Promise.resolve();
      assert.equal(ResourceControls.hasOpenModal(), true);
      assert.equal(isScrollLocked(), true);
      modalVisibleBox = false;
      forceTickRef();
      await fm.settle();
      await Promise.resolve();
      assert.equal(ResourceControls.hasOpenModal(), false, '打印隐藏时弹窗退出可见焦点栈');
      assert.equal(isScrollLocked(), true, '打印隐藏重渲染期间 Modal 仍按生命周期保有滚动锁，打印退出后不脱锁');
      modalVisibleBox = true;
      forceTickRef();
      await fm.settle();
      await Promise.resolve();
      assert.equal(ResourceControls.hasOpenModal(), true, '恢复屏幕态后弹窗重新回到活动焦点栈');
      dispatchDocKey('Escape');
      await fm.settle();
      await Promise.resolve();
      assert.equal(modalOpenState, false);
      assert.equal(isScrollLocked(), false, '关闭 Modal 后对称移除滚动锁');

      // 场景 4（反序双锁释放）：全屏与 Modal 同时持锁 -> 全屏先退出 -> Modal 仍独立持有第二把锁 -> Escape 关 Modal 后锁归零。
      expandBtn().props.onClick({ currentTarget: fakeTrigger });
      await fm.settle();
      setModalOpenRef(true);
      await fm.settle();
      await Promise.resolve();
      assert.equal(ResourceControls.hasOpenModal(), true);
      assert.equal(isScrollLocked(), true);
      toggleExpandRef({ currentTarget: fakeTrigger });
      await fm.settle();
      assert.equal(expandedAttr(), 'false', '全屏先退出');
      assert.equal(isScrollLocked(), true, '全屏先退后 Modal 仍持有第二把滚动锁');
      dispatchDocKey('Escape');
      await fm.settle();
      await Promise.resolve();
      assert.equal(modalOpenState, false, 'Escape 关闭剩余 Modal');
      assert.equal(isScrollLocked(), false, 'Modal 关闭后计数归零，对称移除 data-wb-scroll-lock');

      // 场景 5（C1 画板卸载随死不残留）：展开态下画板分支卸载（如切对象/读失败）且触发按钮已离线，锁立即清空且不向离线按钮归焦；画板重挂载后从收起态起步。
      expandBtn().props.onClick({ currentTarget: fakeTrigger });
      await fm.settle();
      assert.equal(isScrollLocked(), true);
      const focusBeforeUnmount = expandTriggerFocus;
      fakeTrigger.isConnected = false;
      setShowBoardRef(false);
      await fm.settle();
      assert.equal(showBoardState, false);
      assert.equal(isScrollLocked(), false, '画板分支卸载后立刻释放滚动锁，无失联残留');
      assert.equal(expandTriggerFocus, focusBeforeUnmount, '触发按钮已离屏/脱树时不误调用 focus()');
      fakeTrigger.isConnected = true;
      setShowBoardRef(true);
      await fm.settle();
      assert.equal(expandedAttr(), 'false', '画板重新挂载后以干净收起态起步，不复活旧全屏态');
      assert.equal(isScrollLocked(), false, '画板重挂载后不残存滚动锁');
    } catch (error) {
      hostFailed = true;
      throw error;
    } finally {
      fm.unmount();
      await Promise.resolve();
      w.React.createElement = origCreateElement;
      if (!hostFailed) assert.equal(isScrollLocked(), false, '宿主卸载后对称移除 data-wb-scroll-lock');
      doc.documentElement.setAttribute = prevSetAttr;
      doc.documentElement.removeAttribute = prevRemoveAttr;
      doc.documentElement.getAttribute = prevGetAttr;
      doc.addEventListener = prevAdd;
      doc.removeEventListener = prevRemove;
      w.getComputedStyle = prevGetCS;
      doc.activeElement = prevActive;
    }

    // 验证 TrialWorkspace 共享全屏容器仅包裹 [TrialGantt + TrialDetails]，TrialResults.Results 留在容器外部且同级 key 互异（A6）
    const prevTrialGantt = h.setStub('TrialGantt.jsx', props => w.React.createElement('div', { 'data-mock-trial-gantt': 'true', onClick: props.onToggleExpanded }));
    const TrialResultsStub = {
      Summary: () => w.React.createElement('div', { 'data-mock-trial-summary': 'true' }),
      Results: () => w.React.createElement('div', { 'data-mock-trial-results': 'true' }),
    };
    const prevTrialResults = h.setStub('TrialResults.jsx', TrialResultsStub);
    const prevTrialDetails = h.setStub('TrialDetails.jsx', () => w.React.createElement('aside', { 'data-mock-trial-details': 'true' }));
    const twSiblingKeys = { gantt: null, results: null };
    const origTwCreate = w.React.createElement;
    w.React.createElement = function (type, props, ...children) {
      if (type === GanttPresentationUI.ExpandableFrame && props && props.key !== undefined) twSiblingKeys.gantt = props.key;
      if (type === TrialResultsStub.Results && props && props.key !== undefined) twSiblingKeys.results = props.key;
      return origTwCreate.call(this, type, props, ...children);
    };
    let twMount = null;
    try {
      const twDraft = {
        draft_ref: h.reference(801), status: 'editing', base: { plan_ref: h.reference(802) },
        base_identity: { kind: 'official', plan_ref: h.reference(802), version: 1, display_name: '正式计划' },
        baseline: { plan_ref: h.reference(802), version: 1 },
        baseline_freshness: { current: true, baseline: { plan_ref: h.reference(802), version: 1 }, current_official: { plan_ref: h.reference(802), version: 1 }, message: null },
        scope: {}, task_count: 0, tasks: [],
        unplanned_operations: [], validation: { constraints_status: 'valid', issues: [] },
        time_scope: { start: '2026-05-11T08:00:00', end: '2026-05-11T12:00:00' },
        comparison: { delivery_summary: { state: 'complete', due_evaluation_count: 0, due_eligible_count: 0, known_due_count: 0, excluded_due_count: 0, invalid_due_count: 0, unknown_due_count: 0, closed_out_batch_count: 0, completed_actual_batch_count: 0, overdue_count: 0, known_overdue_count: 0, total_tardiness_hours: 0, known_tardiness_hours: 0 } },
        write_context: { write_token: 'w'.repeat(32), expires_at: new Date(Date.now() + 600000).toISOString(), capabilities: { 'trial.save': true, 'trial.discard': true }, blocked_reasons: [] },
      };
      h.serve({ 'GET /api/workbench/v1/trial/drafts/*': () => h.route.envelope(twDraft, { snapshot_ref: 't'.repeat(32), as_of: '2026-05-11T08:00:00' }) });
      twMount = h.mount(TrialWorkspaceMod, { initialTarget: { draft_ref: twDraft.draft_ref }, onNavigate() {}, onTargetChange() {}, renderAdoption: () => null });
      await twMount.settle();
      assert.equal(twSiblingKeys.gantt, 'gantt:draft:' + twDraft.draft_ref, 'TrialWorkspace ExpandableFrame 使用独立 gantt: 前缀 key');
      assert.equal(twSiblingKeys.results, 'results:draft:' + twDraft.draft_ref, 'TrialWorkspace TrialResults.Results 使用独立 results: 前缀 key');
      assert.notEqual(twSiblingKeys.gantt, twSiblingKeys.results, '同级 ExpandableFrame 与 TrialResults.Results 严禁共享重复 React key');
      const layoutNode = () => h.walk(twMount.tree).find(n => n.props && typeof n.props.className === 'string' && n.props.className.includes('wb-gantt-detail-layout'));
      assert(layoutNode(), 'TrialWorkspace 渲染共享 wb-gantt-detail-layout 容器');
      assert(!h.walk(layoutNode()).some(n => n.props && n.props['data-mock-trial-results'] === 'true'), 'TrialResults.Results 必须位于全屏容器外部');
      assert(h.walk(twMount.tree).some(n => n.props && n.props['data-mock-trial-results'] === 'true'), 'TrialResults.Results 仍在页面下方渲染');
      h.walk(layoutNode()).find(n => n.props && n.props['data-mock-trial-gantt'] === 'true').props.onClick({ currentTarget: fakeTrigger });
      await twMount.settle();
      assert(layoutNode().props.className.includes('wb-gantt-expanded'), '展开后共享布局层挂上 wb-gantt-expanded');
    } finally {
      if (twMount) twMount.unmount();
      w.React.createElement = origTwCreate;
      h.setStub('TrialGantt.jsx', undefined);
      h.setStub('TrialResults.jsx', undefined);
      h.setStub('TrialDetails.jsx', undefined);
    }

    // 验证 RunCandidateWorkspace 共享全屏容器仅包裹 [RunCandidateGantt + C.Detail]，底部明细 section 留在外部，
    // 且桌面宽屏从下方明细列表点击行内「详情」时展开右侧详情抽屉并将抽屉滚入视口
    const rcRef = h.reference(810), runRef = h.reference(811), rcRowRef = h.reference(812), rcOpRef = h.reference(813), rcBatchRef = h.reference(814), rcMachineRef = h.reference(815);
    const rcTask = {
      row_ref: rcRowRef, operation_ref: rcOpRef, batch_ref: rcBatchRef,
      batch_label: 'B-810', part_label: '端盖', sequence: 10, process_label: '车削', piece_id: null,
      quantity: 10, batch_quantity: 10, due_date: '2026-05-12', due_state: 'specified', due_issue: null,
      start: '2026-05-11T08:00:00', end: '2026-05-11T09:00:00',
      machine: { ref: rcMachineRef, label: '车床01' }, operator: null, supplier: null,
      occupied_segments: [], occupied_machine_refs: [rcMachineRef], occupied_operator_refs: [],
      source: 'internal', retention_reason: 'new', status: 'scheduled', reason: null, data_gaps: [],
      execution_at_generation: null,
      operation_effort: {
        state: 'standard', allocation_state: 'new', effort_basis: 'runtime_requirement_v1', requirement_role: 'new',
        setup_state: 'charged', setup_standard_hours: 0.5, processing_standard_hours: 0.5, required_standard_hours: 1,
        target_quantity: 10, quantity_basis: 'batch', execution_target_quantity: 10, execution_quantity_basis: 'batch',
        remaining_quantity: 10, evidence_source: null, source: 'internal', data_gaps: [],
        standard: { state: 'standard', setup_standard_hours: 0.5, unit_standard_hours: 0.05, standard_total_hours: 1, target_quantity: 10, remaining_quantity: 10, reason: null },
      },
    };
    const rcData = {
      candidate: { candidate_ref: rcRef, run_ref: runRef, label: '候选1', status: 'available' },
      time_scope: { range_start: '2026-05-11T08:00:00', range_end: '2026-05-11T12:00:00', time_basis: 'factory_local' },
      task_span: { start: '2026-05-11T08:00:00', end: '2026-05-11T12:00:00' },
      candidate_task_count: 1, task_count: 1, unplanned_operation_count: 0,
      tasks: [rcTask], unplanned_operations: [], blocked_reasons: [],
      delivery_risks: { summary: { state: 'not_applicable', batch_count: 0, overdue_count: 0, total_tardiness_hours: 0 }, items: [], issues: [] },
      gantt_graph: { state: 'unavailable', reason: 'none', scope: 'full_candidate', nodes: [], critical_task_refs: [], critical_edges: [] },
      generation: { run_ref: runRef, accepted_at: '2026-05-11T07:00:00', finished_at: '2026-05-11T07:01:00',
        algorithm: {
          mode_label: '标准', strategy_label: '默认', primary_objective: 'min_overdue', target_objectives: ['min_overdue'],
          first_found_seq: 12, representative_objectives: ['min_overdue'],
          origin: { search_objective: 'min_overdue', phase: 'construct', strategy: 'priority_first', dispatch_mode: 'sgs', dispatch_rule: 'slack' },
        },
        input: { start_date: '2026-05-11', end_date: '2026-05-12', search_depth_tier: 'standard', material_strategy: 'strict', ready_check: true, hold_window: null, missing_resource_policy: 'skip', completed_policy: 'keep' },
        baseline: { version: null, captured_task_count: 0, captured_at: null } },
    };
    const mockRcGantt = Object.assign(
      props => w.React.createElement('div', { 'data-mock-rc-gantt': 'true', onClick: props.onToggleExpanded }),
      {
        TaskList: ({ tasks, onDetails }) => w.React.createElement('div', { 'data-mock-rc-list': 'true' },
          tasks.map(t => w.React.createElement('button', { key: t.row_ref, type: 'button', 'data-mock-rc-row-detail': t.row_ref, onClick: () => onDetails(t) }, '详情')))
      }
    );
    h.setStub('RunCandidateGantt.jsx', mockRcGantt);
    h.setStub('RunCandidateAnalysis.jsx', { Overview: () => null, Batches: () => null, History: () => null });
    try {
      h.serve({
        'GET /api/workbench/v1/scheduling/runs/*/candidates': () => h.route.envelope({ candidates: [], page: { number: 1, size: 20, total: 0, pages: 1 } }, { snapshot_ref: 'c'.repeat(32), as_of: '2026-05-11T08:00:00' }),
        'GET /api/workbench/v1/scheduling/candidates/*/workspace': () => h.route.envelope(rcData, { snapshot_ref: 'w'.repeat(32), as_of: '2026-05-11T08:00:00' }),
        'GET /api/workbench/v1/scheduling/candidates/*/analysis': () => h.route.envelope({ candidate_ref: rcRef, run_ref: runRef, baseline: { comparison_available: false, reason: null }, operations: { changed_operation_refs: [] }, batches: [], batch_count: 0, summary: {} }, { snapshot_ref: 'a'.repeat(32), as_of: '2026-05-11T08:00:00' }),
      });
      const rcMount = h.mount(RunCandidateWorkspaceMod, {
        view: 'gantt', initialContext: { run_ref: runRef, candidate_ref: rcRef }, onNavigate() {},
        renderAdoption: () => null, renderTrial: () => null, navigation: null, runHistoryReturn: { view: 'analysis', context: {} },
      });
      for (const n of h.walk(rcMount.tree)) if (n && n.dom && !n.dom.contains) n.dom.contains = () => false;
      await rcMount.settle();
      const rcLayout = () => h.walk(rcMount.tree).find(n => n.props && typeof n.props.className === 'string' && n.props.className.includes('wb-gantt-detail-layout'));
      assert(rcLayout(), 'RunCandidateWorkspace 渲染共享 wb-gantt-detail-layout 容器');
      assert(!h.walk(rcLayout()).some(n => n.type === 'section' && n.props['aria-label'] === '候选明细'), '候选明细 section 必须位于全屏容器外部');
      assert(h.walk(rcMount.tree).some(n => n.type === 'section' && n.props['aria-label'] === '候选明细'), '候选明细 section 仍在页面下方渲染');
      h.walk(rcLayout()).find(n => n.props && n.props['data-mock-rc-gantt'] === 'true').props.onClick({ currentTarget: fakeTrigger });
      await rcMount.settle();
      assert(rcLayout().props.className.includes('wb-gantt-expanded'), '候选甘特展开后共享布局层挂上 wb-gantt-expanded');

      // 两栏并排（布局容器不堆叠）时从下方 TaskList 点击行内「详情」：展开抽屉、选中工序并将抽屉滚入视口
      const rowDetailBtn = h.walk(rcMount.tree).find(n => n.props && n.props['data-mock-rc-row-detail'] === rcRowRef);
      assert(rowDetailBtn, '下方明细列表渲染目标工序的详情按钮');
      rowDetailBtn.props.onClick();
      rcMount.update();
      const detailAside = h.walk(rcLayout()).find(n => n.type === 'aside' && n.props.id === 'candidate-gantt-detail');
      assert(detailAside && detailAside.dom, '点击明细行详情后渲染右侧候选详情抽屉');
      const detailScrollCalls = [];
      detailAside.dom.scrollIntoView = opts => detailScrollCalls.push(opts);
      await rcMount.settle();
      assert.equal(rcLayout().props['data-details-open'], true, '宽屏点击明细行详情后 data-details-open 为 true');
      assert(allText(detailAside).includes('B-810') && allText(detailAside).includes('车削'), '候选详情抽屉选中并展示目标工序');
      assert.deepEqual(detailScrollCalls, [{ block: 'nearest' }], '宽屏从下方明细列表点击详情触发候选详情抽屉 scrollIntoView({ block: "nearest" })');
      rowDetailBtn.props.onClick();
      await rcMount.settle();
      assert.deepEqual(detailScrollCalls, [{ block: 'nearest' }, { block: 'nearest' }], '详情已展开时再次从明细行点击详情也会将抽屉滚入视口');
      rcMount.unmount();
    } finally {
      h.setStub('RunCandidateGantt.jsx', undefined);
      h.setStub('RunCandidateAnalysis.jsx', undefined);
    }
  }
  // Pillar 5: 共享泳道合并排序（外协/零工时不按 row_ref 裂变）、屏幕折叠 vs 打印完整展开、共享绝对中心时间视口与现场甘特智能首访/报工快筛。
  {
    const RunCandidateModel = h.module('RunCandidateModel.js');
    const RunBaselineModel = h.module('RunBaselineModel.js');
    const GanttViewport = h.module('GanttViewport.js');
    const ActualGanttWindow = h.module('ActualGanttWindow.js');
    const ActualGanttModel = h.module('ActualGanttModel.js');
    const mReal = h.reference(901), rReal = h.reference(902), rExt1 = h.reference(903), rExt2 = h.reference(904), rZero1 = h.reference(905), rZero2 = h.reference(906);
    const rcPayload = {
      tasks: [
        { row_ref: rExt1, operation_ref: h.reference(911), batch_ref: h.reference(921), batch_label: 'B1', part_label: 'P1', sequence: 10, process_label: '外协热处理1', piece_id: null, source: 'external', status: 'scheduled', start: '2026-10-12T08:00:00', end: '2026-10-12T12:00:00', machine: null, operator: null, supplier: { ref: h.reference(930), label: '华东外协' }, occupied_segments: [], occupied_machine_refs: [], occupied_operator_refs: [], retention_reason: 'none', quantity: 5, batch_quantity: 5, data_gaps: [], execution_at_generation: {}, reason: null },
        { row_ref: rExt2, operation_ref: h.reference(912), batch_ref: h.reference(921), batch_label: 'B1', part_label: 'P1', sequence: 20, process_label: '外协电镀2', piece_id: null, source: 'external', status: 'scheduled', start: '2026-10-12T12:00:00', end: '2026-10-12T16:00:00', machine: null, operator: null, supplier: { ref: h.reference(930), label: '华东外协' }, occupied_segments: [], occupied_machine_refs: [], occupied_operator_refs: [], retention_reason: 'none', quantity: 5, batch_quantity: 5, data_gaps: [], execution_at_generation: {}, reason: null },
        { row_ref: rZero1, operation_ref: h.reference(913), batch_ref: h.reference(921), batch_label: 'B1', part_label: 'P1', sequence: 30, process_label: '零工时检验1', piece_id: null, source: 'internal', status: 'scheduled', start: '2026-10-12T10:00:00', end: '2026-10-12T10:00:00', event_kind: 'point', duration_seconds: 0, occupies_resources: false, machine: null, operator: null, supplier: null, occupied_segments: [], occupied_machine_refs: [], occupied_operator_refs: [], retention_reason: 'none', quantity: 5, batch_quantity: 5, data_gaps: [], execution_at_generation: {}, reason: null },
        { row_ref: rZero2, operation_ref: h.reference(914), batch_ref: h.reference(921), batch_label: 'B1', part_label: 'P1', sequence: 40, process_label: '零工时检验2', piece_id: null, source: 'internal', status: 'scheduled', start: '2026-10-12T14:00:00', end: '2026-10-12T14:00:00', event_kind: 'point', duration_seconds: 0, occupies_resources: false, machine: null, operator: null, supplier: null, occupied_segments: [], occupied_machine_refs: [], occupied_operator_refs: [], retention_reason: 'none', quantity: 5, batch_quantity: 5, data_gaps: [], execution_at_generation: {}, reason: null },
        { row_ref: rReal, operation_ref: h.reference(915), batch_ref: h.reference(921), batch_label: 'B1', part_label: 'P1', sequence: 50, process_label: '自制车削', piece_id: null, source: 'internal', status: 'scheduled', start: '2026-10-12T08:00:00', end: '2026-10-12T10:00:00', machine: { ref: mReal, label: 'M1' }, operator: null, supplier: null, occupied_segments: [], occupied_machine_refs: [mReal], occupied_operator_refs: [], retention_reason: 'none', quantity: 5, batch_quantity: 5, data_gaps: [], execution_at_generation: {}, reason: null },
      ],
      unplanned_operations: [],
      task_span: { start: '2026-10-12T08:00:00', end: '2026-10-12T16:00:00' },
      time_scope: { range_start: null, range_end: null, time_basis: 'factory_local' },
      delivery_risks: { summary: { closed_out_batch_count: 0, completed_actual_batch_count: 0 }, items: [] },
      gantt_graph: { state: 'unavailable', reason: 'test', nodes: [], critical_task_refs: [], critical_edges: [] },
    };
    const rcPrep = RunCandidateModel.prepare(rcPayload);
    const rcGrouped = RunCandidateModel.groupPrepared(rcPrep, 'machine', null);
    const rcSelected = RunCandidateModel.selectPrepared(rcGrouped, '', null);
    const rcCombined = RunBaselineModel.selectPrepared(rcSelected, null, '', null, false);
    assert.deepEqual(Array.from(rcCombined.groups.keys()), [mReal, 'external', 'zero'], 'Pillar 5: 候选甘特外协与零工时合并为单一泳道且按 真实资源→external→zero 排序，杜绝 missing:row_ref 裂变');
    const screenLayout = RunBaselineModel.layoutPrepared(rcCombined, 800, { collapsed: {}, printing: false });
    assert(screenLayout.rows.some(r => r.id === 'external' && r.collapsedGroup === true), 'Pillar 5: 屏幕投影默认折叠 external 汇总行');
    const printLayout = RunBaselineModel.layoutPrepared(rcCombined, 800, { collapsed: {}, printing: true });
    assert(printLayout.rows.some(r => r.id === 'external' && !r.collapsedGroup), 'Pillar 5: 打印投影永不折叠 external 行');

    // GanttViewport: 缩放与抽屉开关 resize 保持绝对中心时间不变
    const t0 = 1000, t1 = 1000 + 86400000;
    const centerBefore = GanttViewport.centerTimeAt({ scrollLeft: 600, viewport: 800, trackWidth: 3200, start: t0, end: t1 });
    const leftAfterZoom = GanttViewport.scrollLeftForCenterTime({ centerTime: centerBefore, viewport: 800, trackWidth: 6400, start: t0, end: t1 });
    const centerAfterZoom = GanttViewport.centerTimeAt({ scrollLeft: leftAfterZoom, viewport: 800, trackWidth: 6400, start: t0, end: t1 });
    assert(Math.abs(centerAfterZoom - centerBefore) < 1, 'Pillar 5: GanttViewport 缩放保持绝对中心时间');
    const leftAfterResize = GanttViewport.scrollLeftForCenterTime({ centerTime: centerBefore, viewport: 520, trackWidth: 6400, start: t0, end: t1 });
    const centerAfterResize = GanttViewport.centerTimeAt({ scrollLeft: leftAfterResize, viewport: 520, trackWidth: 6400, start: t0, end: t1 });
    assert(Math.abs(centerAfterResize - centerBefore) < 1, 'Pillar 5: GanttViewport 视口宽度变化保持绝对中心时间');

    // ActualGanttWindow: >14 天跨度优先聚焦最近有效报工窗口，无报工且 asOf 在轴内时聚焦今日；ActualGanttModel.filter 按 reported/unreported 同源筛选
    const longStart = Date.UTC(2026, 8, 1, 0, 0, 0), longEnd = Date.UTC(2026, 9, 15, 0, 0, 0);
    const recentAt = Date.UTC(2026, 9, 10, 10, 0, 0), todayAt = Date.UTC(2026, 9, 12, 9, 0, 0);
    const focusInit = ActualGanttWindow.initial({
      start: longStart, end: longEnd, asOf: todayAt,
      latestReport: { start: recentAt, end: recentAt + 3600000, taskRef: h.reference(941), reportRef: h.reference(943) },
    });
    assert(focusInit.zoom > 1 && focusInit.centerTime === recentAt + 1800000, 'Pillar 5: 长跨度首访聚焦最近可绘有效报工窗口');
    const todayInit = ActualGanttWindow.initial({ start: longStart, end: longEnd, asOf: todayAt, latestReport: null });
    assert(todayInit.zoom > 1 && todayInit.centerTime === todayAt, 'Pillar 5: 无报工且今日在轴内时聚焦今日窗口');
    const fbPrepared = ActualGanttModel.prepare({
      items: [
        { task: { task_ref: h.reference(941), batch_id: 'B1', process_label: '车削', sequence: 10, part_no: 'P1', part_name: '轴', piece_id: null, source: 'internal', start: '2026-10-12T08:00:00', end: '2026-10-12T10:00:00', machine_ref: null, operator_ref: null }, execution: { execution_state: 'partial', reports: [], data_gaps: [] }, deviation: { complete: false, finish_late: false, unclosed: false } },
        { task: { task_ref: h.reference(942), batch_id: 'B2', process_label: '铣削', sequence: 20, part_no: 'P2', part_name: '套', piece_id: null, source: 'internal', start: '2026-10-12T10:00:00', end: '2026-10-12T12:00:00', machine_ref: null, operator_ref: null }, execution: { execution_state: 'unreported', reports: [], data_gaps: [] }, deviation: { complete: false, finish_late: false, unclosed: false } },
      ],
      resources: [],
      axis_span: { start: '2026-10-12T08:00:00', end: '2026-10-12T12:00:00' },
    }, '2026-10-12T12:00:00');
    assert.deepEqual(ActualGanttModel.filter(fbPrepared, { query: '', late: 'all', feedback: 'reported', onlySelected: false, selected: null }).map(f => f.item.task.task_ref), [h.reference(941)]);
    assert.deepEqual(ActualGanttModel.filter(fbPrepared, { query: '', late: 'all', feedback: 'unreported', onlySelected: false, selected: null }).map(f => f.item.task.task_ref), [h.reference(942)]);
    assert.deepEqual(ActualGanttModel.filter(fbPrepared, { query: '', late: 'all', feedback: 'all', onlySelected: false, selected: null }).map(f => f.item.task.task_ref), [h.reference(941), h.reference(942)]);
  }
  // Stage 5.4b 分片 C 契约：统一零工时分组、折叠并集计数、ActualGanttWindow 协议清理与双轴聚焦、ActualGantt 打印零裁剪、TrialGantt 打印去缩放/二维热区/原安排可聚焦按钮/方向键 DOM 焦点。
  {
    const PlanGanttModel = h.module('PlanGanttModel.js');
    const RunCandidateModel = h.module('RunCandidateModel.js');
    const RunBaselineModel = h.module('RunBaselineModel.js');
    const ActualGanttModel = h.module('ActualGanttModel.js');
    const ActualGanttWindow = h.module('ActualGanttWindow.js');
    const ActualGanttRows = h.module('ActualGanttRows.jsx').default;
    const TrialGantt = h.module('TrialGantt.jsx').default;
    const SegmentLaneModel = h.module('SegmentLaneModel.js');

    // 1) 统一分组：PlanGanttModel 与 ActualGanttModel 均按 真实资源→external→zero→unbound，ActualGantt 仅开工无完工的报工点若有本厂资源事实仍归真实资源泳道。
    const planZeroData = h.fixture([['T-REAL', '2026-10-12T08:00:00', '2026-10-12T09:00:00']]);
    const opExtCurr = h.reference(951), opExtBase = h.reference(952), opZero = h.reference(953);
    planZeroData.tasks.push(
      { ...planZeroData.tasks[0], task_ref: h.reference(954), operation_ref: opExtCurr, source: 'external', machine_ref: null, operator_ref: null, machine_label: null, operator_label: null },
      { ...planZeroData.tasks[0], task_ref: h.reference(955), operation_ref: opZero, start: '2026-10-12T10:00:00', end: '2026-10-12T10:00:00', event_kind: 'point', duration_seconds: 0, occupies_resources: false, machine_ref: null, operator_ref: null, machine_label: null, operator_label: null },
    );
    planZeroData.projections.baseline = {
      state: 'available', items_complete: true,
      items: [
        { operation_ref: opExtCurr, change: 'unchanged', after_in_scope: true, after: { task_ref: h.reference(954) }, before: { ...planZeroData.tasks[1], task_ref: h.reference(956) } },
        { operation_ref: opExtBase, change: 'removed', after_in_scope: false, after: null, before: { ...planZeroData.tasks[1], task_ref: h.reference(957), operation_ref: opExtBase } },
      ],
    };
    const planPrep = h.prepare(PlanGanttModel, planZeroData);
    const planGrouped = PlanGanttModel.groupPrepared(planPrep, 'machine');
    const planBaseGrouped = PlanGanttModel.groupBaseline(planPrep, 'machine');
    const planSel = PlanGanttModel.selectPrepared(planGrouped, '', false, true, planPrep, planBaseGrouped);
    assert.deepEqual(planSel.groups.map(f => f.group.id), [planZeroData.tasks[0].machine_ref, 'external', 'zero'], 'PlanGanttModel 统一按 真实资源→external→zero 分组');
    const planCollapsedLayout = PlanGanttModel.layoutPrepared(planSel, 800, { collapsed: {}, printing: false });
    const planExtRow = planCollapsedLayout.rows.find(r => r.id === 'external' && r.collapsedGroup);
    assert.equal(planExtRow.taskCount, 2, 'PlanGanttModel 折叠外协组按同组永久工序并集计数（当前 1 道 + 仅原安排 1 道 = 2 道）');

    // RunBaselineModel 折叠组按同组永久工序并集计数
    const rcM = h.reference(960), rcOp1 = h.reference(961), rcOp2 = h.reference(962);
    const rcExtCurr = { row_ref: h.reference(963), operation_ref: rcOp1, batch_ref: h.reference(964), batch_label: 'B1', part_label: 'P1', sequence: 10, process_label: '外协1', piece_id: null, source: 'external', status: 'scheduled', start: '2026-10-12T08:00:00', end: '2026-10-12T10:00:00', machine: null, operator: null, supplier: null, occupied_segments: [], occupied_machine_refs: [], occupied_operator_refs: [], retention_reason: 'none', quantity: 5, batch_quantity: 5, data_gaps: [], execution_at_generation: {}, reason: null };
    const rcReal = { ...rcExtCurr, row_ref: h.reference(965), operation_ref: h.reference(966), sequence: 20, process_label: '车削', source: 'internal', machine: { ref: rcM, label: 'M1' }, occupied_machine_refs: [rcM] };
    const rcBaseOnly = { ...rcExtCurr, row_ref: h.reference(967), operation_ref: rcOp2, sequence: 30, process_label: '外协原' };
    const rcUnionData = { tasks: [rcReal, rcExtCurr], unplanned_operations: [], task_span: { start: '2026-10-12T08:00:00', end: '2026-10-12T10:00:00' }, time_scope: { range_start: null, range_end: null }, delivery_risks: { summary: { closed_out_batch_count: 0, completed_actual_batch_count: 0 }, items: [] }, gantt_graph: { state: 'unavailable', reason: 'test', nodes: [], critical_task_refs: [], critical_edges: [] } };
    const rcUnionPrep = RunCandidateModel.prepare(rcUnionData);
    const rcUnionCand = RunCandidateModel.selectPrepared(RunCandidateModel.groupPrepared(rcUnionPrep, 'machine', null), '', null);
    const rcUnionBase = RunBaselineModel.groupPrepared(RunBaselineModel.prepare({ comparisons: [
      { operation_ref: rcOp1, batch_ref: rcExtCurr.batch_ref, batch_label: 'B1', part_label: 'P1', sequence: 10, process_label: '外协1', piece_id: null, status: 'matched', comparison_available: true, candidate: rcExtCurr, baseline_segment: { ...rcExtCurr, row_ref: h.reference(968) }, delta: { machine_changed: false, operator_changed: false, supplier_changed: false }, data_gaps: [] },
      { operation_ref: rcOp2, batch_ref: rcExtCurr.batch_ref, batch_label: 'B1', part_label: 'P1', sequence: 30, process_label: '外协原', piece_id: null, status: 'baseline_only', comparison_available: false, candidate: null, baseline_segment: rcBaseOnly, delta: {}, data_gaps: [] },
    ] }), 'machine', null, null);
    const rcUnionLayout = RunBaselineModel.layoutPrepared(RunBaselineModel.selectPrepared(rcUnionCand, rcUnionBase, '', null, true), 800, { collapsed: {}, printing: false });
    assert.equal(rcUnionLayout.rows.find(r => r.id === 'external' && r.collapsedGroup).taskCount, 2, 'RunBaselineModel 折叠外协组按永久工序并集计数 = 2');

    // R9-A1：布局模型在折叠组遍历里直接登记 collapsedBarGroups（条身份 → 组号），与展开后同组条在 barLocations 里的身份一致；展开或打印时为空。
    const groupKeys = layout => Array.from(layout.collapsedBarGroups).sort();
    const expandedKeys = (layout, id) => Array.from(layout.barLocations).filter(([, loc]) => layout.rows[loc.row].id === id).map(([key]) => [key, id]).sort();
    const planExpanded = PlanGanttModel.layoutPrepared(planSel, 800, { collapsed: { external: false }, printing: false });
    assert.deepEqual(groupKeys(planCollapsedLayout), [
      [SegmentLaneModel.barKey(h.reference(954), null, false), 'external'],
      [SegmentLaneModel.barKey(h.reference(956), null, true), 'external'],
      [SegmentLaneModel.barKey(h.reference(957), null, true), 'external'],
    ].sort(), 'R9-A1 PlanGanttModel 折叠外协组登记当前安排与原安排叠层（含仅原安排）的整道身份');
    assert.deepEqual(groupKeys(planCollapsedLayout), expandedKeys(planExpanded, 'external'), 'R9-A1 PlanGanttModel 折叠登记与展开后定位表同组身份一致');
    assert.strictEqual(planExpanded.collapsedBarGroups.size, 0, 'R9-A1 PlanGanttModel 展开时 collapsedBarGroups 为空');
    assert.strictEqual(PlanGanttModel.layoutPrepared(planSel, 800, { collapsed: {}, printing: true }).collapsedBarGroups.size, 0, 'R9-A1 PlanGanttModel 打印时 collapsedBarGroups 为空');
    const rcUnionSel = RunBaselineModel.selectPrepared(rcUnionCand, rcUnionBase, '', null, true);
    const rcUnionExpanded = RunBaselineModel.layoutPrepared(rcUnionSel, 800, { collapsed: { external: false }, printing: false });
    assert.deepEqual(groupKeys(rcUnionLayout), [
      [SegmentLaneModel.barKey(rcExtCurr.row_ref, null, false), 'external'],
      [SegmentLaneModel.barKey(h.reference(968), null, true), 'external'],
      [SegmentLaneModel.barKey(rcBaseOnly.row_ref, null, true), 'external'],
    ].sort(), 'R9-A1 RunBaselineModel 折叠外协组登记候选条与原安排叠层（含仅原安排）的整道身份');
    assert.deepEqual(groupKeys(rcUnionLayout), expandedKeys(rcUnionExpanded, 'external'), 'R9-A1 RunBaselineModel 折叠登记与展开后定位表同组身份一致');
    assert.strictEqual(rcUnionExpanded.collapsedBarGroups.size, 0, 'R9-A1 RunBaselineModel 展开时 collapsedBarGroups 为空');
    assert.strictEqual(RunBaselineModel.layoutPrepared(rcUnionSel, 800, { collapsed: {}, printing: true }).collapsedBarGroups.size, 0, 'R9-A1 RunBaselineModel 打印时 collapsedBarGroups 为空');
    // 外协工序没有实占段（后端 arrangement_segments 只展开自制），分段身份的登记与定位表共用同一取法（representedKeys）：
    // 设备视图的分段条登记整道与这一段，批次视图有实占段的整道条登记整道与它代表的 segIndexes（窗外的段不登记）。
    const segRef = h.reference(990), segM1 = h.reference(991), segM2 = h.reference(992);
    const segSide = { start: '2026-10-12T08:00:00', end: '2026-10-12T12:00:00', occupied_segments: [
      { role: 'actual', start: '2026-10-12T08:00:00', end: '2026-10-12T10:00:00', machine: { ref: segM1, label: 'M1' }, operator: null },
      { role: 'planned', start: '2026-10-12T10:00:00', end: '2026-10-12T12:00:00', machine: { ref: segM2, label: 'M2' }, operator: null },
    ] };
    const segFact = SegmentLaneModel.laneFact(segSide, { task: segSide });
    const segWindow = { start: Date.parse('2026-10-12T08:00:00Z'), end: Date.parse('2026-10-12T10:00:00Z') };
    for (const [label, mode, range, expectedSegs] of [['设备视图分段条', 'machine', null, [0, 1]], ['批次视图整道条', 'batch', null, [0, 1]], ['批次视图日期窗内整道条', 'batch', segWindow, [0]]]) {
      const segBars = SegmentLaneModel.bars(segFact, mode, range, null), recorded = new Map(), placed = new Map();
      segBars.forEach((item, index) => {
        SegmentLaneModel.recordCollapsedBar(recorded, segRef, false, item, 'external');
        SegmentLaneModel.place(placed, segRef, false, { row: index, top: 0, item });
      });
      assert.deepEqual(Array.from(recorded.keys()).sort(), [SegmentLaneModel.barKey(segRef, null, false), ...expectedSegs.map(seg => SegmentLaneModel.barKey(segRef, seg, false))].sort(), 'R9-A1 ' + label + '登记整道与所代表段的身份');
      assert.deepEqual(Array.from(recorded.keys()).sort(), Array.from(placed.keys()).sort(), 'R9-A1 ' + label + '折叠登记与定位表同一组身份');
    }

    // ActualGanttModel: 仅开工无完工的报工点若有本厂资源事实仍归真实资源泳道，零工时无资源工序归 zero
    const mRealAct = h.reference(970), tActOpen = h.reference(971), tActZero = h.reference(972), tActExt = h.reference(973), rActOpen = h.reference(974), rActExt = h.reference(975);
    const actMultiData = {
      items: [
        { task: { task_ref: tActOpen, batch_id: 'B1', process_label: '车削', sequence: 10, piece_id: null, source: 'internal', start: '2026-10-12T08:00:00', end: '2026-10-12T10:00:00', machine_ref: mRealAct, operator_ref: null, quantity: 5, batch_quantity: 5 }, execution: { execution_state: 'partial', known_completed_quantity: 0, remaining_quantity: 5, reports: [{ report_ref: rActOpen, report_no: 'R-OPEN', actual_start: '2026-10-12T08:10:00', actual_end: null, actual_machine_ref: mRealAct, actual_operator_ref: null, completed_quantity: null, effective_processing_hours: null, effective_processing_hours_exact: null }], data_gaps: [] }, deviation: { complete: false, finish_late: false, unclosed: false, finish_deviation_minutes: null } },
        { task: { task_ref: tActZero, batch_id: 'B1', process_label: '零工时检验', sequence: 20, piece_id: null, source: 'internal', start: '2026-10-12T10:00:00', end: '2026-10-12T10:00:00', event_kind: 'point', duration_seconds: 0, occupies_resources: false, machine_ref: null, operator_ref: null, quantity: 5, batch_quantity: 5 }, execution: { execution_state: 'unreported', known_completed_quantity: 0, remaining_quantity: 5, reports: [], data_gaps: [] }, deviation: { complete: false, finish_late: false, unclosed: false, finish_deviation_minutes: null } },
        { task: { task_ref: tActExt, batch_id: 'B1', process_label: '外协热处理', sequence: 30, piece_id: null, source: 'external', start: '2026-10-12T10:00:00', end: '2026-10-14T10:00:00', machine_ref: null, operator_ref: null, quantity: 5, batch_quantity: 5 }, execution: { execution_state: 'partial', known_completed_quantity: 2, remaining_quantity: 3, reports: [{ report_ref: rActExt, report_no: 'R-EXT', actual_start: '2026-10-13T08:00:00', actual_end: '2026-10-13T12:00:00', actual_machine_ref: null, actual_operator_ref: null, completed_quantity: 2, effective_processing_hours: null, effective_processing_hours_exact: null }], data_gaps: [] }, deviation: { complete: false, finish_late: false, unclosed: false, finish_deviation_minutes: null } },
      ],
      resources: [{ kind: 'machine', ref: mRealAct, business_code: 'M1', label: '一号车床' }],
      axis_span: { start: '2026-09-01T00:00:00', end: '2026-10-20T00:00:00' },
    };
    const actPrep = ActualGanttModel.prepare(actMultiData, '2026-10-14T12:00:00');
    const actGrouped = ActualGanttModel.groupPrepared(actPrep, 'machine');
    assert.deepEqual(actGrouped.groups.map(g => g.id), [mRealAct, 'external', 'zero'], 'ActualGanttModel 仅开工无完工且有本厂资源的报工点归真实资源泳道，零工时归 zero');
    const actSel = ActualGanttModel.selectPrepared(actGrouped, { query: '', late: 'all', feedback: 'all', onlySelected: false, selected: null });
    assert.equal(actSel.latestReport.reportRef, rActExt, 'selectPrepared 识别最新可绘报工为外协报工');
    assert.equal(actSel.latestReport.groupId, 'external', 'latestReport 携带目标泳道 groupId=external');
    const actModel = ActualGanttModel.layoutPrepared(actSel, {}, { printing: false });
    const recent = ActualGanttWindow.recentFocus(actModel);
    assert.equal(recent.groupId, 'external', 'recentFocus 返回真实可绘最近报工的 groupId');
    assert.equal(recent.reportRef, rActExt, 'recentFocus 返回真实可绘最近报工的 reportRef');
    // ActualGanttWindow.hitMarks 二维 Y 轴热区列表（纵轴在条外返回空；报工带与计划带 Y 轴不重叠）
    const actHitRow = actModel.rows.find(r => r.group && r.group.id === mRealAct && r.kind !== 'group' && r.marks.some(m => m.kind === 'point'));
    const actScale = 800 / (actModel.end - actModel.start);
    const openMark = actHitRow.marks.find(m => m.kind === 'point');
    const openX = (openMark.start - actModel.start) * actScale;
    assert.deepEqual(ActualGanttWindow.hitMarks(actHitRow.marks, actModel, 800, 0, openX, 1), [], 'ActualGanttWindow.hitMarks 纵轴落在热区外（y=1）返回空数组');
    const pointHits = ActualGanttWindow.hitMarks(actHitRow.marks, actModel, 800, 0, openX, 31);
    assert.equal(pointHits.length, 1);
    assert.equal(pointHits[0].kind, 'point', 'ActualGanttWindow.hitMarks 纵轴命中报工点不混入计划条');
    // ActualGanttRows printing 模式取消 440px 虚拟切片，渲染全部行
    const actPrintModel = ActualGanttModel.layoutPrepared(actSel, {}, { printing: true });
    const printRowsTree = h.render(ActualGanttRows, {
      model: actPrintModel, view: { mode: 'machine', collapsed: {}, selected: null },
      width: 640, viewport: 640, left: 0, top: 0, height: 100, labelWidth: 160, dense: false,
      printing: true, printRowPaths: new Map(actPrintModel.rows.map(r => [r.key, []])), geometry: { paths: [], focused: false },
      active: { target: null, critical: new Set(), related: new Set() },
      onSelect() {}, onHover() {}, onOverlap() {}, onChainTarget() {}, onFocusMark() {}, onStep() {}, patch() {},
    });
    assert.equal(h.walk(printRowsTree).filter(n => n.props && typeof n.props.className === 'string' && n.props.className.includes('fg-virtual-row')).length, actPrintModel.rows.length, 'ActualGanttRows 打印模式零裁剪渲染全部行');

    // 2) TrialGantt：打印去缩放、原安排正时长条为可聚焦 button 且携带侧别、二维热区区分 current/original、方向键移动真实 DOM 焦点不触发 onInspect
    const tgInspected = [];
    const tgTask1 = { task_ref: h.reference(981), row_ref: h.reference(981), operation_ref: h.reference(982), batch_ref: h.reference(983), batch_id: 'B-TG', part_no: 'P-TG', part_name: '件TG', sequence: 10, process_label: '粗车', piece_id: null, source: 'internal', quantity: 5, batch_quantity: 5, machine_ref: mRealAct, operator_ref: null, machine_label: 'M1', operator_label: null, start: '2026-10-12T08:00:00', end: '2026-10-12T10:00:00', original: { row_ref: h.reference(984), machine_ref: mRealAct, operator_ref: null, machine_label: 'M1', operator_label: null, start: '2026-10-12T08:30:00', end: '2026-10-12T10:30:00' }, occupancy: [], issues: [], locked: false, changed: true };
    const tgTask2 = { ...tgTask1, task_ref: h.reference(985), row_ref: h.reference(985), operation_ref: h.reference(986), sequence: 20, process_label: '精车', start: '2026-10-12T10:00:00', end: '2026-10-12T12:00:00', original: { ...tgTask1.original, row_ref: h.reference(987), start: '2026-10-12T10:30:00', end: '2026-10-12T12:30:00' } };
    const tgData = { draft_ref: h.reference(988), scope: {}, task_count: 2, tasks: [tgTask1, tgTask2], resources: { machines: [{ ref: mRealAct, business_code: 'M1', label: '一号车床' }], operators: [] } };
    const tgMount = h.mount(TrialGantt, { data: tgData, selected: null, selectedSide: 'current', onInspect: (ref, opts) => tgInspected.push([ref, opts && opts.side]), detailsOpen: false, onToggleDetails() {}, expanded: false, onToggleExpanded() {} });
    await tgMount.settle();
    const tgBoard = h.walk(tgMount.tree).find(n => n.props && n.props.className === 'tt-board');
    tgBoard.dom.querySelector = h.query(tgMount);
    const baseBtn1 = h.walk(tgMount.tree).find(n => n.type === 'button' && n.props['data-baseline-ref'] === tgTask1.task_ref);
    assert(baseBtn1 && baseBtn1.props['data-trial-side'] === 'original', 'TrialGantt 正时长原安排对照条为可聚焦 button 且带 original 侧别');
    baseBtn1.props.onClick();
    assert.deepEqual(tgInspected.at(-1), [tgTask1.task_ref, 'original'], '点击原安排对照按钮传递 side=original');
    // 二维热区：点击 y=2（空白）不触发；y=20 命中 current；y=56 命中 original
    const tgTrack1 = h.walk(tgMount.tree).find(n => n.props && n.props.className === 'tt-track');
    const tgCountBefore = tgInspected.length;
    const trackEl = { getBoundingClientRect: () => ({ left: 0, top: 0, width: 1000, height: 72 }) };
    const mkTrackClick = (clientX, clientY) => ({ target: trackEl, currentTarget: trackEl, clientX, clientY });
    tgTrack1.props.onClick(mkTrackClick(200, 2));
    assert.equal(tgInspected.length, tgCountBefore, 'TrialGantt 二维热区：纵轴落在条外（y=2）不误命中');
    tgTrack1.props.onClick(mkTrackClick(200, 20));
    assert.deepEqual(tgInspected.at(-1), [tgTask1.task_ref, 'current'], 'TrialGantt 二维热区：y=20 命中 current 侧');
    tgTrack1.props.onClick(mkTrackClick(300, 56));
    assert.deepEqual(tgInspected.at(-1), [tgTask1.task_ref, 'original'], 'TrialGantt 二维热区：y=56 命中 original 侧');
    // 方向键移动真实 DOM 焦点，绝不触发 onInspect，也不把焦点留在旧按钮
    const tgSection = h.walk(tgMount.tree).find(n => n.type === 'section' && n.props['aria-label'] === '试调甘特');
    const barBtn1 = h.walk(tgMount.tree).find(n => n.type === 'button' && n.props['data-task-ref'] === tgTask1.task_ref);
    let focusedTrialNode = null;
    tgBoard.dom.querySelector = sel => {
      if (sel === '.tt-axis') return { offsetHeight: 52 };
      const m = /^\[data-trial-bar-key="([^"]+)"\]$/.exec(sel);
      if (!m) return null;
      const found = h.walk(tgMount.tree).find(n => n.props && n.props['data-trial-bar-key'] === m[1]);
      return found ? { node: found, focus() { focusedTrialNode = found; }, closest: () => null } : null;
    };
    const inspectedBeforeArrows = tgInspected.length;
    const fakeBar1El = { closest: s => s === '[data-trial-bar-key]' ? { getAttribute: k => k === 'data-trial-bar-key' ? barBtn1.props['data-trial-bar-key'] : null } : null };
    tgSection.props.onKeyDown({ key: 'ArrowDown', target: fakeBar1El, preventDefault() {}, defaultPrevented: false });
    await tgMount.settle();
    assert.equal(tgInspected.length, inspectedBeforeArrows, 'TrialGantt ArrowDown 不调用 onInspect（不自动开抽屉）');
    assert.equal(focusedTrialNode && focusedTrialNode.props['data-task-ref'], tgTask2.task_ref, 'TrialGantt ArrowDown 将真实 DOM 焦点移至下一行按钮');
    // TrialGantt 打印去屏幕缩放：先放大到 2x，再切到打印媒体态，轨道宽回落 100% 且关闭分页
    let printMediaListener = null;
    const origMatchMedia = h.runtime.matchMedia;
    h.runtime.matchMedia = q => ({
      media: String(q), matches: false,
      addEventListener(type, fn) { if (String(q) === 'print' && type === 'change') printMediaListener = fn; },
      removeEventListener() {},
    });
    const tgPrintMount = h.mount(TrialGantt, { data: tgData, selected: null, selectedSide: 'current', onInspect() {}, detailsOpen: false, onToggleDetails() {}, expanded: false, onToggleExpanded() {} });
    try {
      await tgPrintMount.settle();
      const tgPrintSection = h.walk(tgPrintMount.tree).find(n => n.type === 'section' && n.props['aria-label'] === '试调甘特');
      tgPrintSection.props.onKeyDown({ key: '+', target: { closest: () => null }, preventDefault() {}, defaultPrevented: false });
      await tgPrintMount.settle();
      const tgTimelineZoomed = h.walk(tgPrintMount.tree).find(n => n.props && n.props.className === 'tt-timeline');
      assert.notEqual(tgTimelineZoomed.props.style.width, '100%', 'TrialGantt 屏幕态 2x 缩放时时间轴宽度大于 100%');
      assert(printMediaListener, 'TrialGantt 注册了 print 媒体查询监听');
      printMediaListener({ matches: true });
      await tgPrintMount.settle();
      const tgTimelinePrint = h.walk(tgPrintMount.tree).find(n => n.props && n.props.className === 'tt-timeline');
      assert.equal(tgTimelinePrint.props.style.width, '100%', 'TrialGantt 打印态去除屏幕 zoom 缩放回到 100% 满幅');
    } finally {
      tgPrintMount.unmount();
      h.runtime.matchMedia = origMatchMedia;
    }
    tgMount.unmount();
  }
  await stage54bR2ShardCContracts(h, assert);
  await stage54bR3ShardCContracts(h, assert);
  await stage54bR4ShardCContracts(h, assert);
  await r6Cluster2Contracts(h, assert);
  return { overlap_pick_and_window_clip: true };
}
const overlapPick = spawnNodeSync([path.join(__dirname, '../_support/gantt_current_runtime.cjs')], {
  cwd: root, timeout: 30000, input: JSON.stringify({ root, program: `const stage54bR2ShardCContracts = ${stage54bR2ShardCContracts.toString()}; const stage54bR3ShardCContracts = ${stage54bR3ShardCContracts.toString()}; const stage54bR4ShardCContracts = ${stage54bR4ShardCContracts.toString()}; const r6Cluster2Contracts = ${r6Cluster2Contracts.toString()}; return (${overlapPickAndWindowClip.toString()})(h, assert);` })
}, 'Sub-pixel overlap picker, explicit window clipping and Stage 5.4b R2/R3/R4 + R6 Cluster 2 contract');
assert.deepEqual(JSON.parse(overlapPick.stdout).result, { overlap_pick_and_window_clip: true });

async function stage54bR2ShardCContracts(h, assert) {
  const React = h.runtime.React;
  const TrialGantt = h.module('TrialGantt.jsx').default;
  const TrialResults = h.module('TrialResults.jsx');
  const TrialEditSession = h.module('TrialEditSession.js');
  const PlanGantt = h.module('PlanGantt.jsx').default;
  const PlanGanttModel = h.module('PlanGanttModel.js');
  const RunCandidateGantt = h.module('RunCandidateGantt.jsx').default;
  const RunCandidateModel = h.module('RunCandidateModel.js');
  const ActualGanttModel = h.module('ActualGanttModel.js');
  const ActualGanttWindow = h.module('ActualGanttWindow.js');
  const ActualGanttWorkspace = h.module('ActualGanttWorkspace.jsx').default;
  const GanttGraph = h.module('GanttGraph.js');
  const SegmentLaneModel = h.module('SegmentLaneModel.js');
  const Hours = h.module('shared/hours.js');
  const SessionQuery = h.module('shared/session/query.js');
  const TrialViewState = h.module('TrialViewState.js');

  // 1) 试调 31 行原侧跨页定位：原安排在第 1 页（M1 ghost 行）、当前安排在第 2 页（M2），点击原侧不误跳第 2 页，快捷键 L / 定位按钮按所选侧解析
  {
    const m1 = h.reference(1101), m2 = h.reference(1102), d1 = h.reference(1103), b1 = h.reference(1104);
    const clickEvt = () => ({ type: 'click', target: {}, currentTarget: {}, preventDefault() {} });
  const pad2 = n => String(n).padStart(2, '0');
    const mkTask = (idx, machineRef, origMachineRef, startIso, endIso, origStartIso, origEndIso) => ({
      task_ref: h.reference(1200 + idx), row_ref: h.reference(1200 + idx), operation_ref: h.reference(1300 + idx),
      batch_ref: h.reference(1400 + idx), batch_id: 'B-' + pad2(idx + 1), part_no: 'P-' + pad2(idx + 1), part_name: '件' + (idx + 1),
      sequence: (idx + 1) * 10, process_label: '工序' + (idx + 1), piece_id: null, source: 'internal', quantity: 5, batch_quantity: 5,
      machine_ref: machineRef, operator_ref: null, machine_label: machineRef === m1 ? 'M1' : 'M2', operator_label: null,
      start: startIso, end: endIso,
      original: { row_ref: h.reference(1500 + idx), machine_ref: origMachineRef, operator_ref: null, machine_label: origMachineRef === m1 ? 'M1' : 'M2', operator_label: null, start: origStartIso, end: origEndIso },
      occupancy: [], issues: [], locked: false, changed: machineRef !== origMachineRef,
    });
    // T0 原安排在 M1（08:00-09:00，排第 1 页索引 0），当前移到 M2（15:00-16:00，排第 2 页索引 30）
    const movedTask = mkTask(0, m2, m1, '2026-10-12T15:00:00', '2026-10-12T16:00:00', '2026-10-12T08:00:00', '2026-10-12T09:00:00');
    const fillerTasks = Array.from({ length: 29 }, (_, i) => {
      const hour = 9 + Math.floor(i / 6), min = (i % 6) * 10;
      const s = '2026-10-12T' + pad2(hour) + ':' + pad2(min) + ':00';
      const e = '2026-10-12T' + pad2(hour) + ':' + pad2(min + 5) + ':00';
      return mkTask(i + 1, m1, m1, s, e, s, e);
    });
    const trialData = {
      draft_ref: d1, scope: {}, task_count: 30, tasks: [movedTask, ...fillerTasks],
      resources: {
        machines: [{ ref: m1, business_code: 'M1', label: '一号车床' }, { ref: m2, business_code: 'M2', label: '二号车床' }],
        operators: [],
      },
    };
    let setHostState = null;
    function TrialHost() {
      const [state, setState] = React.useState({ ref: null, side: 'current', focus: null });
      setHostState = setState;
      return React.createElement(TrialGantt, {
        data: trialData, targetKey: 'draft:' + d1, selected: state.ref, selectedSide: state.side,
        focusRequest: state.focus,
        onConsumeFocus: seq => setState(prev => (prev.focus && prev.focus.seq === seq ? { ...prev, focus: null } : prev)),
        onInspect: (ref, opts) => setState(prev => ({ ...prev, ref, side: (opts && opts.side) || 'current' })),
        detailsOpen: false, onToggleDetails() {}, expanded: false, onToggleExpanded() {},
      });
    }
    const mounted = h.mount(TrialHost, {});
    await mounted.settle();
    const trialQuery = m => sel => {
      if (sel === '.tt-corner') return { getBoundingClientRect: () => ({ width: 200 }) };
      if (sel === '.tt-axis') return { offsetHeight: 52 };
      const attr = /^\[([^=\]]+)="([^"]+)"\]$/.exec(sel);
      if (attr) {
        const found = h.walk(m.tree).find(n => n.props && String(n.props[attr[1]]) === attr[2]);
        const rowEl = { getBoundingClientRect: () => ({ top: 120, height: 56 }) };
        return found ? { ...(found.dom || {}), getBoundingClientRect: () => ({ top: 120, height: 56 }), closest: () => rowEl } : null;
      }
      return null;
    };
    const board = () => h.walk(mounted.tree).find(n => n.props && n.props.className === 'tt-board');
    board().dom.querySelector = trialQuery(mounted);
    const origBtn = h.walk(mounted.tree).find(n => n.type === 'button' && n.props['data-baseline-ref'] === movedTask.task_ref);
    assert(origBtn, '第 1 页渲染移机工序在 M1 的原安排条');
    assert(!h.walk(mounted.tree).some(n => n.type === 'button' && n.props['data-task-ref'] === movedTask.task_ref), '移机工序当前侧位于第 2 页');
    origBtn.props.onClick();
    await mounted.settle();
    const origBtnAfter = h.walk(mounted.tree).find(n => n.type === 'button' && n.props['data-baseline-ref'] === movedTask.task_ref);
    assert(origBtnAfter && origBtnAfter.props['aria-pressed'] === true, '点击第 1 页原安排条后仍停留在第 1 页，不误跳第 2 页当前侧');
    assert(!h.walk(mounted.tree).some(n => n.type === 'button' && n.props['data-task-ref'] === movedTask.task_ref), '点击原安排条后第 2 页当前条未替换当前页');
    // 快捷键 L 定位当前所选原侧条仍留在第 1 页
    const sec = h.walk(mounted.tree).find(n => n.type === 'section' && n.props['aria-label'] === '试调甘特');
    sec.props.onKeyDown({ key: 'l', target: { closest: () => null }, preventDefault() {}, defaultPrevented: false });
    await mounted.settle();
    assert(h.walk(mounted.tree).some(n => n.type === 'button' && n.props['data-baseline-ref'] === movedTask.task_ref), '快捷键 L 定位原侧停留第 1 页');
    // 仅改变 selected/selectedSide 不被动抢页码；显式 bar 定位请求才翻到第 2 页并高亮当前条
    setHostState(prev => ({ ...prev, ref: movedTask.task_ref, side: 'current' }));
    await mounted.settle();
    assert(!h.walk(mounted.tree).some(n => n.type === 'button' && n.props['data-task-ref'] === movedTask.task_ref), '仅改变选中状态绝不被动抢页码');
    setHostState(prev => ({ ...prev, focus: { kind: 'bar', targetKey: 'draft:' + d1, taskRef: movedTask.task_ref, side: 'current', seq: 1 } }));
    await mounted.settle();
    const curBtn = h.walk(mounted.tree).find(n => n.type === 'button' && n.props['data-task-ref'] === movedTask.task_ref);
    assert(curBtn && curBtn.props['aria-pressed'] === true, '显式 current 侧条定位请求翻到第 2 页并高亮当前条');
    mounted.unmount();

    // 2) 结果表同模式跨页重复定位、一次性消费、切草稿清理 & 资源占用表按可绘泳道模型控制定位按钮
    const d2 = h.reference(1105), mClosed = h.reference(1106);
    const batchTasks = Array.from({ length: 31 }, (_, i) => mkTask(i, m1, m1, '2026-10-12T08:00:00', '2026-10-12T09:00:00', '2026-10-12T08:00:00', '2026-10-12T09:00:00'));
    const batch31Ref = batchTasks[30].batch_ref;
    const dataDraft1 = { draft_ref: d1, scope: { resource_type: 'batch' }, task_count: 31, tasks: batchTasks, resources: trialData.resources };
    const dataDraft2 = { draft_ref: d2, scope: { resource_type: 'batch' }, task_count: 31, tasks: batchTasks, resources: trialData.resources };
    const consumedSeqs = [];
    let setFocusHostState = null;
    function FocusHost() {
      const [state, setState] = React.useState({ data: dataDraft1, targetKey: 'draft:' + d1, focus: null });
      setFocusHostState = setState;
      return React.createElement(TrialGantt, {
        key: state.targetKey,
        data: state.data, targetKey: state.targetKey, selected: null, selectedSide: 'current',
        focusRequest: state.focus,
        onConsumeFocus: seq => { consumedSeqs.push(seq); setState(prev => (prev.focus && prev.focus.seq === seq ? { ...prev, focus: null } : prev)); },
        onInspect() {}, detailsOpen: false, onToggleDetails() {}, expanded: false, onToggleExpanded() {},
      });
    }
    const fMount = h.mount(FocusHost, {});
    await fMount.settle();
    const fBoard = () => h.walk(fMount.tree).find(n => n.props && n.props.className === 'tt-board');
    fBoard().dom.querySelector = trialQuery(fMount);
    assert(!h.walk(fMount.tree).some(n => n.props && n.props['data-trial-group'] === batch31Ref), '初始第 1 页未展示第 31 个批次');
    // 第 1 次点击结果表同模式（batch）跨页批次 B-31
    setFocusHostState(prev => ({ ...prev, focus: { kind: 'group', targetKey: prev.targetKey, mode: 'batch', groupId: batch31Ref, seq: 1 } }));
    await fMount.settle();
    assert(h.walk(fMount.tree).some(n => n.props && n.props['data-trial-group'] === batch31Ref), '同模式第 1 次定位翻到第 2 页展示 B-31');
    assert.deepEqual(consumedSeqs, [1], '定位请求在展示目标行后立即消费');
    // 手动翻回第 1 页
    const prevPageBtn = h.walk(fMount.tree).find(n => n.type === 'button' && n.props['aria-label'] === '甘特上一页');
    prevPageBtn.props.onClick({ currentTarget: {}, preventDefault() {} });
    await fMount.settle();
    assert(!h.walk(fMount.tree).some(n => n.props && n.props['data-trial-group'] === batch31Ref), '手动翻回第 1 页后 B-31 不在当前页');
    // 第 2 次同模式点击同一跨页目标 B-31，递增 seq=2 仍翻回第 2 页并消费
    setFocusHostState(prev => ({ ...prev, focus: { kind: 'group', targetKey: prev.targetKey, mode: 'batch', groupId: batch31Ref, seq: 2 } }));
    await fMount.settle();
    assert(h.walk(fMount.tree).some(n => n.props && n.props['data-trial-group'] === batch31Ref), '同模式重复点击跨页目标 B-31 再次翻到第 2 页');
    assert.deepEqual(consumedSeqs, [1, 2], '第 2 次定位请求被立即消费');
    // 切换草稿至 d2 时，携带旧草稿 d1 targetKey 的残留请求被丢弃、不误翻页
    setFocusHostState({ data: dataDraft2, targetKey: 'draft:' + d2, focus: { kind: 'group', targetKey: 'draft:' + d1, mode: 'batch', groupId: batch31Ref, seq: 3 } });
    await fMount.settle();
    assert(consumedSeqs.includes(3), '旧草稿残留定位请求被丢弃消费');
    // 回到第 1 页验证 d2 未被旧请求窜台翻页（先重置到第 1 页再发旧 targetKey 请求）
    const prevPageBtn2 = h.walk(fMount.tree).find(n => n.type === 'button' && n.props['aria-label'] === '甘特上一页');
    if (prevPageBtn2 && !prevPageBtn2.props.disabled) { prevPageBtn2.props.onClick({ currentTarget: {}, preventDefault() {} }); await fMount.settle(); }
    setFocusHostState(prev => ({ ...prev, focus: { kind: 'group', targetKey: 'draft:' + d1, mode: 'batch', groupId: batch31Ref, seq: 4 } }));
    await fMount.settle();
    assert(!h.walk(fMount.tree).some(n => n.props && n.props['data-trial-group'] === batch31Ref), '切换草稿后旧 targetKey 定位请求不误翻新草稿页码');
    fMount.unmount();

    // 资源占用表可绘泳道一致性：m1/m2 在可绘泳道内渲染定位按钮，历史结案资源 mClosed 无甘特泳道不渲染按钮但保留容量数据
    const lanes = TrialGantt.drawableResourceLanes(trialData.tasks);
    assert(lanes.machine.has(m1) && lanes.machine.has(m2) && !lanes.machine.has(mClosed), 'drawableResourceLanes 仅包含当前与原侧真实资源泳道');
    const origUseView = TrialViewState.useView;
    TrialViewState.useView = () => ({ value: { mode: 'machine', baseline: true, only_changed: false, query: '', result_tab: 'capacity' }, error: null, pending: false, change: () => true, reset: () => true });
    try {
      const capFocusCalls = [];
      const mkRes = (ref, occupied) => ({
        resource_ref: ref, resource_type: 'machine', arranged_hours: occupied, overlap_hours: 0, outside_available_hours: 0, segments: [],
        window_metrics: { available_hours: 8, occupied_hours: occupied, utilization_ratio: occupied / 8, summed_load_hours: occupied, overlap_hours: 0, demand_ratio: occupied / 8, state: 'complete', unknown_days: 0, issues: [] },
        calendar: { windows: [], normal_effective_hours: 8, urgent_effective_hours: 8, downtime_windows: [] },
      });
      const resData = {
        draft_ref: d1, tasks: trialData.tasks,
        resources: { machines: [...trialData.resources.machines, { ref: mClosed, business_code: 'M-OLD', label: '历史结案机' }], operators: [] },
        impacts: [], change_history: [], unplanned_operations: [], validation: { constraints_status: 'valid', issues: [] },
        comparison: { preparation_common: { closed_out_operations: [] } },
        capacity: {
          start: '2026-10-12T08:00:00', end: '2026-10-12T16:00:00',
          resource_common: { machine: { state: 'complete', unknown_workload_count: 0, issues: [] }, operator: { state: 'complete', unknown_workload_count: 0, issues: [] } },
          resources: [mkRes(m1, 4), mkRes(mClosed, 2)],
        },
      };
      const capTree = h.render(TrialResults.Results, { data: resData, adoptions: 0, onSelect() {}, onFocusGantt: req => capFocusCalls.push(req), onNavigate() {} });
      const capTable = h.walk(capTree).find(n => n.type === 'table' && n.props['aria-label'] === '资源占用');
      const liveBtn = h.walk(capTable).find(n => n.type === 'button' && h.text(n).includes('一号车床'));
      const closedBtn = h.walk(capTable).find(n => n.type === 'button' && h.text(n).includes('历史结案机'));
      assert(liveBtn, '有甘特泳道的资源行渲染定位按钮');
      assert(liveBtn.props['data-wb-print-value'], '资源占用的资源按钮写的是资源名，打印时随表保留');
      assert(!closedBtn, '无甘特泳道的历史结案资源行不渲染无效定位按钮');
      assert(h.text(capTable).includes('历史结案机') && /25(\.0+)?%/.test(h.text(capTable)), '无泳道资源行仍完整展示名称与容量占用数据');
      liveBtn.props.onClick({ currentTarget: {}, preventDefault() {} });
      assert.deepEqual(capFocusCalls, [{ mode: 'machine', groupId: m1 }], '点击有效资源定位按钮透传目标泳道');
    } finally {
      TrialViewState.useView = origUseView;
    }
  }

  // 3) 三张密集画布单焦点游标同步（鼠标点击第 2 条后按 Enter 激活第 2 条，方向键仅移游标不开抽屉）+ ActualGanttCanvas >= 4px 最小画宽
  {
    const clock = minutes => '2026-05-11T' + String(Math.floor(minutes / 60)).padStart(2, '0') + ':' + String(minutes % 60).padStart(2, '0') + ':00';
    // 3a) PlanGantt 密集行（71 条，每条 6 分钟，彼此不重叠）
    const planSpecs = Array.from({ length: 71 }, (_, i) => ['P' + i, clock(480 + i * 6), clock(480 + i * 6 + 5)]);
    const planData = h.fixture(planSpecs);
    planData.plan_span = { start: clock(480), end: clock(960) };
    Object.assign(planData.time_scope, { range_start: clock(480), range_end: clock(960) });
    const planPrepared = h.prepare(PlanGanttModel, planData), planGraph = GanttGraph.create(planData.gantt_graph);
    const planActivations = [];
    function PlanCursorHost() {
      const [selected, setSelected] = React.useState(null);
      return React.createElement(PlanGantt, {
        data: planData, prepared: planPrepared, graph: planGraph, asOf: clock(600), query: '', selected, mode: 'machine',
        onModeChange() {}, baselineSlice: h.slice(), graphSlice: h.slice(), onQuery() {},
        onSelect: (task, before = false, locate = false, segIndex = null) => {
          planActivations.push(task.task_ref);
          setSelected({ task, before, segIndex, ...(locate ? { locate: true } : {}) });
        },
      });
    }
    const pMount = h.mount(PlanCursorHost, {});
    await pMount.settle();
    const pCanvas = () => h.walk(pMount.tree).find(n => n.type === 'canvas' && n.props['data-plan-dense-row']);
    assert(pCanvas(), '71 条计划工序渲染为 PlanGanttCanvas.DenseRow');
    assert.strictEqual(pCanvas().props['data-active-bar'], undefined, '未聚焦且未选中时不伪造初始游标');
    // 连按三次 ArrowRight：从 -1 落到第 1 条（P0）再步进至第 3 条（P2），再点第 2 条（P1）验证鼠标点击覆盖游标
    pCanvas().props.onKeyDown({ key: 'ArrowRight', preventDefault() {} });
    await pMount.settle();
    assert.equal(planActivations.length, 0, 'PlanGantt 密集画布方向键只移游标不触发选中');
    assert.equal(pCanvas().props['data-active-bar'], SegmentLaneModel.barKey(planData.tasks[0].task_ref, null), '首次 ArrowRight 落到首条 P0');
    pCanvas().props.onKeyDown({ key: 'ArrowRight', preventDefault() {} });
    await pMount.settle();
    assert.equal(pCanvas().props['data-active-bar'], SegmentLaneModel.barKey(planData.tasks[1].task_ref, null), '再按 ArrowRight 步进至 P1');
    pCanvas().props.onKeyDown({ key: 'ArrowRight', preventDefault() {} });
    await pMount.settle();
    assert.equal(pCanvas().props['data-active-bar'], SegmentLaneModel.barKey(planData.tasks[2].task_ref, null), '再按 ArrowRight 步进至 P2');
    // 计算第 2 条（P1，486~491 min，在 [480, 960] 480 分钟轴上的像素中点）
    const pWidth = pCanvas().props.style.width;
    const p2X = ((6 + 2.5) / 480) * pWidth;
    pCanvas().dom.getBoundingClientRect = () => ({ left: 0, top: 0, width: pWidth, height: 56 });
    pCanvas().props.onClick({ clientX: p2X, clientY: 20, currentTarget: pCanvas().dom });
    await pMount.settle();
    assert.equal(planActivations.at(-1), planData.tasks[1].task_ref, '鼠标点击 PlanGantt 密集画布第 2 条激活第 2 条');
    assert.equal(pCanvas().props['data-active-bar'], SegmentLaneModel.barKey(planData.tasks[1].task_ref, null), '鼠标点击同步更新 PlanGantt 键盘游标至第 2 条');
    pCanvas().props.onKeyDown({ key: 'Enter', preventDefault() {} });
    await pMount.settle();
    assert.equal(planActivations.at(-1), planData.tasks[1].task_ref, '鼠标点第 2 条后按 Enter 激活第 2 条而非旧游标第 3 条');
    pMount.unmount();

    // A6(PlanGanttCanvas): 放大并横向滚动越过前段条后（无选中、无先验游标），键盘焦点与 ArrowRight 从视口首条步进到下一条，不跳回 0
    {
      const denseSpecs = Array.from({ length: 160 }, (_, i) => ['D' + i, clock(480 + i * 3), clock(480 + i * 3 + 2)]);
      const densePlanData = h.fixture(denseSpecs);
      densePlanData.plan_span = { start: clock(480), end: clock(960) };
      Object.assign(densePlanData.time_scope, { range_start: clock(480), range_end: clock(960) });
      const densePlanPrepared = h.prepare(PlanGanttModel, densePlanData), densePlanGraph = GanttGraph.create(densePlanData.gantt_graph);
      const denseTasks = densePlanData.tasks;
      const scrolledActs = [];
      function PlanScrolledHost() {
        const [selected, setSelected] = React.useState(null);
        return React.createElement(PlanGantt, {
          data: densePlanData, prepared: densePlanPrepared, graph: densePlanGraph, asOf: clock(600), query: '', selected, mode: 'machine',
          onModeChange() {}, baselineSlice: h.slice(), graphSlice: h.slice(), onQuery() {},
          onSelect: (task, before = false, locate = false, segIndex = null) => {
            scrolledActs.push(task.task_ref);
            setSelected({ task, before, segIndex, ...(locate ? { locate: true } : {}) });
          },
        });
      }
      const sMount = h.mount(PlanScrolledHost, {});
      await sMount.settle();
      // 放大 2 倍并向右滚动，使视口内仍有 ~80 条保持密集画布且视口首条落在下标 > 0 的条上
      const sBoard = h.walk(sMount.tree).find(n => n.props && n.props['data-plan-scroll']);
      h.walk(sMount.tree).find(n => n.type === 'button' && n.props['aria-label'] === '放大时间轴').props.onClick({ currentTarget: {}, preventDefault() {} });
      await sMount.settle();
      const sCanvas = () => h.walk(sMount.tree).find(n => n.type === 'canvas' && n.props['data-plan-dense-row']);
      assert(sCanvas(), 'A6(Plan): 2x 缩放下 160 条仍保持密集画布');
      sBoard.dom.scrollLeft = 200;
      sBoard.props.onScroll();
      await new Promise(resolve => h.runtime.setTimeout(resolve, 10));
      await sMount.settle();
      assert.strictEqual(sCanvas().props['data-active-bar'], undefined, 'A6(Plan): 未聚焦时不伪造游标');
      sCanvas().props.onFocus({ currentTarget: { matches: s => s === ':focus-visible' } });
      await sMount.settle();
      const firstVisibleKey = sCanvas().props['data-active-bar'];
      const firstVisibleIdx = denseTasks.findIndex(t => SegmentLaneModel.barKey(t.task_ref, null) === firstVisibleKey);
      assert(firstVisibleIdx > 0, `A6(Plan): 横滚聚焦后视口首条下标应 > 0，实际=${firstVisibleIdx}`);
      sCanvas().props.onKeyDown({ key: 'ArrowRight', preventDefault() {} });
      await sMount.settle();
      const afterArrowKey = sCanvas().props['data-active-bar'];
      const afterArrowIdx = denseTasks.findIndex(t => SegmentLaneModel.barKey(t.task_ref, null) === afterArrowKey);
      assert.equal(afterArrowIdx, firstVisibleIdx + 1,
        `A6(Plan): 横向滚动后 ArrowRight 从视口首条(${firstVisibleIdx})步进到下一条(${firstVisibleIdx + 1})，实际=${afterArrowIdx}`);
      sCanvas().props.onKeyDown({ key: 'Enter', preventDefault() {} });
      await sMount.settle();
      assert.equal(scrolledActs.at(-1), denseTasks[firstVisibleIdx + 1].task_ref, 'A6(Plan): Enter 激活步进后的目标条');
      sMount.unmount();
    }

    // 3b) RunCandidateGantt 泳道画布
    const rcM = h.reference(1601), rcB = h.reference(1602);
    const rcTasks = [0, 1, 2].map(i => ({
      row_ref: h.reference(1610 + i), operation_ref: h.reference(1620 + i), batch_ref: rcB, batch_label: 'B-RC', part_label: 'P1',
      sequence: (i + 1) * 10, process_label: '工序' + i, piece_id: null, source: 'internal', status: 'scheduled',
      start: clock(480 + i * 60), end: clock(530 + i * 60), machine: { ref: rcM, label: 'M1' }, operator: null, supplier: null,
      occupied_segments: [], occupied_machine_refs: [rcM], occupied_operator_refs: [], retention_reason: 'none',
      quantity: 5, batch_quantity: 5, data_gaps: [], execution_at_generation: {}, reason: null,
    }));
    const rcData = {
      tasks: rcTasks, unplanned_operations: [], task_span: { start: clock(480), end: clock(660) },
      time_scope: { range_start: clock(480), range_end: clock(660), time_basis: 'factory_local' },
      delivery_risks: { summary: { closed_out_batch_count: 0, completed_actual_batch_count: 0 }, items: [] },
      gantt_graph: { state: 'unavailable', reason: 'test', nodes: [], critical_task_refs: [], critical_edges: [] }, reference: false,
      candidate: { label: '候选 1' },
      generation: { algorithm: { mode_label: '模式', strategy_label: '策略' }, baseline: { version: 1, captured_at: '2026-05-11T07:00:00' } },
    };
    const rcPrepared = h.prepare(RunCandidateModel, rcData);
    const rcActivations = [];
    const emptyBaseline = { enabled: false, result: null, retainedResult: null, error: null, busy: false, toggle() {}, retry() {} };
    function CandidateCursorHost() {
      const [selected, setSelected] = React.useState(null);
      return React.createElement(RunCandidateGantt, {
        data: rcData, prepared: rcPrepared, canCompare: false, changedOps: new Set(), baseline: emptyBaseline, changedOnly: false, onChangedOnlyChange() {}, query: '', onQuery() {}, selected, selectedSegment: null, baselineSelected: null, locateRequest: null, onConsumeLocate() {},
        onSelect: task => { if (task) rcActivations.push(task.row_ref); setSelected(task); }, onBaselineSelect() {}, expanded: false, onToggleExpanded() {}, subject: '候选',
      });
    }
    const rcMount = h.mount(CandidateCursorHost, {});
    await rcMount.settle();
    const rcCanvas = () => h.walk(rcMount.tree).find(n => n.type === 'canvas' && n.props['data-candidate-lane']);
    assert.strictEqual(rcCanvas().props['data-active-bar'], undefined, '候选画布未聚焦且未选中时不伪造初始游标');
    rcCanvas().props.onKeyDown({ key: 'ArrowRight', preventDefault() {} });
    await rcMount.settle();
    assert.equal(rcActivations.length, 0, 'RunCandidateGantt 方向键只移游标不触发选中');
    assert.equal(rcCanvas().props['data-active-bar'], SegmentLaneModel.barKey(rcTasks[0].row_ref, null, false), '候选画布首次 ArrowRight 落到第 1 条');
    rcCanvas().props.onKeyDown({ key: 'ArrowRight', preventDefault() {} });
    await rcMount.settle();
    assert.equal(rcCanvas().props['data-active-bar'], SegmentLaneModel.barKey(rcTasks[1].row_ref, null, false), '候选画布 ArrowRight 步进至第 2 条');
    rcCanvas().props.onKeyDown({ key: 'ArrowRight', preventDefault() {} });
    await rcMount.settle();
    assert.equal(rcCanvas().props['data-active-bar'], SegmentLaneModel.barKey(rcTasks[2].row_ref, null, false), '候选画布再按 ArrowRight 步进至第 3 条');
    const rcW = rcCanvas().props.style.width;
    rcCanvas().dom.getBoundingClientRect = () => ({ left: 0, top: 0, width: rcW, height: 54 });
    // 第 2 条位于 [540, 590]，在 [480, 660] 180 分钟轴上约 0.47 处
    rcCanvas().props.onClick({ clientX: rcW * 0.47, clientY: 20, currentTarget: rcCanvas().dom });
    await rcMount.settle();
    assert.equal(rcActivations.at(-1), rcTasks[1].row_ref, '鼠标点击候选画布第 2 条激活第 2 条');
    assert.equal(rcCanvas().props['data-active-bar'], SegmentLaneModel.barKey(rcTasks[1].row_ref, null, false), '鼠标点击同步更新候选画布游标至第 2 条');
    rcCanvas().props.onKeyDown({ key: 'Enter', preventDefault() {} });
    await rcMount.settle();
    assert.equal(rcActivations.at(-1), rcTasks[1].row_ref, '候选画布鼠标点第 2 条后按 Enter 激活第 2 条');
    rcMount.unmount();

    // A6(RunCandidateGantt): 放大并横向滚动越过第 1 条后，视口首条为第 2 条（index 1），按 ArrowRight 步进至第 3 条（index 2）而非跳回 0
    {
      const rcScrollActs = [];
      function CandidateScrolledHost() {
        const [selected, setSelected] = React.useState(null);
        return React.createElement(RunCandidateGantt, {
          data: rcData, prepared: rcPrepared, canCompare: false, changedOps: new Set(), baseline: emptyBaseline, changedOnly: false, onChangedOnlyChange() {}, query: '', onQuery() {}, selected, selectedSegment: null, baselineSelected: null, locateRequest: null, onConsumeLocate() {},
          onSelect: task => { if (task) rcScrollActs.push(task.row_ref); setSelected(task); }, onBaselineSelect() {}, expanded: false, onToggleExpanded() {}, subject: '候选',
        });
      }
      const rsMount = h.mount(CandidateScrolledHost, {});
      await rsMount.settle();
      const zoomInBtn = () => h.walk(rsMount.tree).find(n => n.type === 'button' && n.props['aria-label'] === '放大候选时间轴');
      zoomInBtn().props.onClick({ currentTarget: {}, preventDefault() {} });
      await rsMount.settle();
      zoomInBtn().props.onClick({ currentTarget: {}, preventDefault() {} });
      await rsMount.settle();
      const rsScroll = () => h.walk(rsMount.tree).find(n => n.props && n.props['data-candidate-gantt-scroll']);
      // C-01: 4x 缩放下按实际轨宽计算合法 scrollLeft，滚动越过第 1 条（[480,530]）落入第 2 条（[540,590]）起点之前
      const rsCanvas = () => h.walk(rsMount.tree).find(n => n.type === 'canvas' && n.props['data-candidate-lane']);
      const rsBarSpace = () => h.walk(rsMount.tree).find(n => n.props && n.props.className === 'rc-bar-space');
      const viewportW = rsCanvas().props.style.width;
      const trackW = rsBarSpace().props.style.width;
      assert.equal(trackW, viewportW * 4, 'C-01: 两次缩放后实际轨宽为 4x 视口宽');
      const targetScrollLeft = Math.round(trackW * (55 / 180));
      assert(targetScrollLeft > 0 && targetScrollLeft <= trackW - viewportW, 'C-01: 计算的 scrollLeft 落在合法轨道滚动范围内');
      rsScroll().dom.scrollLeft = targetScrollLeft;
      rsScroll().props.onScroll({ currentTarget: rsScroll().dom });
      await rsMount.settle();
      assert.strictEqual(rsCanvas().props['data-active-bar'], undefined, 'A6(Candidate): 未聚焦时不伪造游标');
      rsCanvas().props.onFocus({ currentTarget: { matches: s => s === ':focus-visible' } });
      await rsMount.settle();
      assert.equal(rsCanvas().props['data-active-bar'], SegmentLaneModel.barKey(rcTasks[1].row_ref, null, false), 'A6(Candidate): 横滚聚焦后有效游标落于视口首条（第 2 条）');
      rsCanvas().props.onKeyDown({ key: 'ArrowRight', preventDefault() {} });
      await rsMount.settle();
      assert.equal(rsCanvas().props['data-active-bar'], SegmentLaneModel.barKey(rcTasks[2].row_ref, null, false), 'A6(Candidate): 横滚后 ArrowRight 从第 2 条步进至第 3 条而非跳回 0');
      rsCanvas().props.onKeyDown({ key: 'Enter', preventDefault() {} });
      await rsMount.settle();
      assert.equal(rcScrollActs.at(-1), rcTasks[2].row_ref, 'A6(Candidate): Enter 激活第 3 条');
      rsMount.unmount();
    }

    // A-03: 候选甘特空白视口（该泳道当前视口内无可见条，聚焦后游标落回首条）按 Home / ArrowLeft 必须滚回首条而非同索引早退
    {
      const blankM1 = h.reference(1651), blankM2 = h.reference(1652), blankB = h.reference(1653);
      const blankTasks = [
        {
          row_ref: h.reference(1660), operation_ref: h.reference(1670), batch_ref: blankB, batch_label: 'B-BLANK', part_label: 'P1',
          sequence: 10, process_label: '首条工序', piece_id: null, source: 'internal', status: 'scheduled',
          start: clock(480), end: clock(510), machine: { ref: blankM1, label: 'M1' }, operator: null, supplier: null,
          occupied_segments: [], occupied_machine_refs: [blankM1], occupied_operator_refs: [], retention_reason: 'none',
          quantity: 5, batch_quantity: 5, data_gaps: [], execution_at_generation: {}, reason: null,
        },
        {
          row_ref: h.reference(1661), operation_ref: h.reference(1671), batch_ref: blankB, batch_label: 'B-BLANK', part_label: 'P1',
          sequence: 20, process_label: '次条工序', piece_id: null, source: 'internal', status: 'scheduled',
          start: clock(510), end: clock(540), machine: { ref: blankM1, label: 'M1' }, operator: null, supplier: null,
          occupied_segments: [], occupied_machine_refs: [blankM1], occupied_operator_refs: [], retention_reason: 'none',
          quantity: 5, batch_quantity: 5, data_gaps: [], execution_at_generation: {}, reason: null,
        },
        {
          row_ref: h.reference(1662), operation_ref: h.reference(1672), batch_ref: blankB, batch_label: 'B-BLANK', part_label: 'P1',
          sequence: 30, process_label: '远端工序', piece_id: null, source: 'internal', status: 'scheduled',
          start: clock(900), end: clock(960), machine: { ref: blankM2, label: 'M2' }, operator: null, supplier: null,
          occupied_segments: [], occupied_machine_refs: [blankM2], occupied_operator_refs: [], retention_reason: 'none',
          quantity: 5, batch_quantity: 5, data_gaps: [], execution_at_generation: {}, reason: null,
        },
      ];
      const blankData = {
        ...rcData,
        tasks: blankTasks,
        task_span: { start: clock(480), end: clock(960) },
        time_scope: { range_start: clock(480), range_end: clock(960), time_basis: 'factory_local' },
      };
      const blankPrepared = h.prepare(RunCandidateModel, blankData);
      for (const key of ['Home', 'ArrowLeft']) {
        function BlankHost() {
          const [selected, setSelected] = React.useState(null);
          return React.createElement(RunCandidateGantt, {
            data: blankData, prepared: blankPrepared, canCompare: false, changedOps: new Set(), baseline: emptyBaseline, changedOnly: false, onChangedOnlyChange() {}, query: '', onQuery() {}, selected, selectedSegment: null, baselineSelected: null, locateRequest: null, onConsumeLocate() {},
            onSelect: setSelected, onBaselineSelect() {}, expanded: false, onToggleExpanded() {}, subject: '候选',
          });
        }
        const bMount = h.mount(BlankHost, {});
        await bMount.settle();
        const zoomBtn = () => h.walk(bMount.tree).find(n => n.type === 'button' && n.props['aria-label'] === '放大候选时间轴');
        zoomBtn().props.onClick({ currentTarget: {}, preventDefault() {} });
        await bMount.settle();
        zoomBtn().props.onClick({ currentTarget: {}, preventDefault() {} });
        await bMount.settle();
        const bScroll = () => h.walk(bMount.tree).find(n => n.props && n.props['data-candidate-gantt-scroll']);
        const bM1Canvas = () => h.walk(bMount.tree).find(n => n.type === 'canvas' && n.props['data-candidate-lane'] && String(n.props['data-candidate-lane-key']).includes(blankM1));
        const bBarSpace = () => h.walk(bMount.tree).find(n => n.props && n.props.className === 'rc-bar-space');
        const vpW = bM1Canvas().props.style.width, trkW = bBarSpace().props.style.width;
        assert.equal(trkW, vpW * 4, `A-03(${key}): 4x 缩放轨宽确认`);
        const blankLeft = trkW - vpW;
        bScroll().dom.scrollLeft = blankLeft;
        bScroll().props.onScroll({ currentTarget: bScroll().dom });
        await bMount.settle();
        assert.strictEqual(bM1Canvas().props['data-active-bar'], undefined, `A-03(${key}): 未聚焦且未选中时 M1 泳道不伪造游标`);
        bM1Canvas().props.onFocus({ currentTarget: { matches: s => s === ':focus-visible' } });
        await bMount.settle();
        assert.equal(bM1Canvas().props['data-active-bar'], SegmentLaneModel.barKey(blankTasks[0].row_ref, null, false), `A-03(${key}): 空白视口聚焦后 M1 泳道游标落回首条`);
        bM1Canvas().props.onKeyDown({ key, preventDefault() {} });
        await bMount.settle();
        assert(bScroll().dom.scrollLeft < blankLeft / 4, `A-03(${key}): 空白视口按 ${key} 滚回首条（scrollLeft=${bScroll().dom.scrollLeft}, 原=${blankLeft}）`);
        assert.equal(bM1Canvas().props['data-active-bar'], SegmentLaneModel.barKey(blankTasks[0].row_ref, null, false), `A-03(${key}): 滚回后游标指向首条`);
        bMount.unmount();
      }
    }

    // 3c) ActualGanttCanvas 密集行（51 条报工 > 50 启用 Canvas）：鼠标点第 2 条同步父游标 + 极短报工绘制宽度 >= 4px
    const actM = h.reference(1701), actT = h.reference(1702), actPlan = h.reference(1703);
    const shortReports = Array.from({ length: 51 }, (_, i) => {
      const startMs = Date.UTC(2026, 9, 12, 8, 0, 0) + (i < 3 ? i * 4 * 3600000 : (12 + (i - 3) * 1.5) * 3600000);
      const endMs = startMs + (i === 0 ? 60000 : 1200000); // 第 1 条极短 1 分钟，在 5 天轴上原始宽 < 1px；前 3 条间隔 4 小时无热区重叠
      return {
        report_ref: h.reference(1710 + i), report_no: 'RG-' + (i + 1),
        actual_start: new Date(startMs).toISOString().slice(0, 19),
        actual_end: new Date(endMs).toISOString().slice(0, 19),
        actual_machine_ref: actM, actual_operator_ref: null,
        completed_quantity: 1, effective_processing_hours: 0.2, effective_processing_hours_exact: Hours.parseHours('0.2'),
        recorded_at: new Date(endMs).toISOString().slice(0, 19), revision_count: 0, remark: '',
      };
    });
    const actDensePayload = {
      meta: { as_of: '2026-10-15T12:00:00', snapshot_ref: 's'.repeat(32) },
      data: {
        plan: { plan_ref: actPlan, display_name: '正式计划', version: 1, is_current_official: true },
        scope: { plan_ref: actPlan },
        task_count: 1,
        execution_summary: { complete: 0, reported: 1, pending: 0, average_finish_deviation_minutes: null },
        axis_span: { start: '2026-10-12T00:00:00', end: '2026-10-17T00:00:00' },
        resources: [{ kind: 'machine', ref: actM, business_code: 'M1', label: '一号车床' }],
        gantt_graph: { state: 'unavailable', reason: 'none', scope: 'full_plan', nodes: [], critical_task_refs: [], critical_edges: [] },
        items: [{
          task: { source: 'internal',
            task_ref: actT, operation_ref: h.reference(1799), batch_id: 'B-ACT', sequence: 10, process_label: '精车',
            piece_id: null, quantity: 100, batch_quantity: 100, quantity_reason: null,
            machine_ref: actM, operator_ref: null, start: '2026-10-12T08:00:00', end: '2026-10-16T18:00:00',
            event_kind: 'interval', duration_seconds: 381600, occupies_resources: true,
          },
          execution: { execution_state: 'partial', known_completed_quantity: 51, remaining_quantity: 49, confirmed_finish: null, completion_basis: null, data_gaps: [], reports: shortReports },
          deviation: { complete: false, finish_late: false, unclosed: false, finish_deviation_minutes: null },
        }],
      },
    };
    const origUseQuery = SessionQuery.useQuery;
    SessionQuery.useQuery = () => ({ result: actDensePayload, shown: actDensePayload, loading: false, error: null, status: 'ready', reload() {} });
    try {
      const aMount = h.mount(ActualGanttWorkspace, { initialContext: { plan_ref: actPlan, scope: {} }, onNavigate() {} });
      await aMount.settle();
      const aCanvas = () => h.walk(aMount.tree).find(n => n.type === 'canvas' && n.props['data-actual-canvas']);
      assert(aCanvas(), '51 次报工启用 ActualGanttCanvas.DenseRow');
      // 核验极短 1 分钟报工在密集 Canvas 上绘制宽 >= 4px
      const drawnRects = [];
      let strokeRects = [];
      const origGetCtx = aCanvas().dom.getContext;
      aCanvas().dom.clientWidth = aCanvas().props.style.width;
      aCanvas().dom.clientHeight = 88;
      aCanvas().dom.getContext = type => {
        const ctx2d = origGetCtx.call(aCanvas().dom, type);
        return {
          ...ctx2d,
          save() {}, restore() {}, clearRect() { strokeRects = []; }, setTransform() {}, setLineDash() {},
          strokeRect(x, y, w, h) { strokeRects.push({ x, y, w, h, lineWidth: this.lineWidth }); },
          fillRect(x, y, w, h) { drawnRects.push({ x, y, w, h }); },
        };
      };
      // 触发重绘：先方向键聚焦到 plan / R0，并等待 requestAnimationFrame 绘制帧完成
      aCanvas().props.onFocus({ currentTarget: { matches: s => s === ':focus-visible' } });
      aCanvas().props.onKeyDown({ key: 'Home', preventDefault() {}, stopPropagation() {} });
      await aMount.settle();
      await new Promise(resolve => h.runtime.setTimeout(resolve, 10));
      const actualRects = drawnRects.filter(r => r.y === 14 && r.h === 38);
      assert(actualRects.length > 0 && actualRects.every(r => r.w >= SegmentLaneModel.MIN_BAR_PAINT_PX), 'ActualGanttCanvas 极短报工画宽保底 >= 4px');
      assert.equal(aCanvas().props['data-active-mark'], 'plan', 'Home 将父游标移至首项 plan');
      // 鼠标点击第 2 条报工（R1，下标 1，位于 12:00~12:20，与相邻报工无热区重叠）
      const aBoard = h.walk(aMount.tree).find(n => n.props && n.props['data-actual-scroll']);
      const ticksNode = h.walk(aMount.tree).find(n => n.props && n.props.className === 'fg-ticks');
      const trackWidth = ticksNode.props.style.width;
      const axisStart = Date.UTC(2026, 9, 12, 0, 0, 0), axisEnd = Date.UTC(2026, 9, 17, 0, 0, 0);
      const r1Mid = (Date.UTC(2026, 9, 12, 12, 0, 0) + Date.UTC(2026, 9, 12, 12, 20, 0)) / 2;
      const r1X = (r1Mid - axisStart) / (axisEnd - axisStart) * trackWidth - aBoard.dom.scrollLeft;
      aCanvas().dom.getBoundingClientRect = () => ({ left: 0, top: 0, width: aCanvas().props.style.width, height: 88, bottom: 88 });
      aCanvas().props.onClick({ clientX: r1X, clientY: 25 });
      await aMount.settle();
      assert.equal(aCanvas().props['data-active-mark'], shortReports[1].report_ref, '实际甘特密集画布鼠标点 R1 同步更新唯一父游标（不被旧 cursorMarkKey 覆盖）');
      // 按 Enter 激活当前游标指向的 R1，详情下拉选中值为 R1
      aCanvas().props.onKeyDown({ key: 'Enter', preventDefault() {}, stopPropagation() {} });
      await aMount.settle();
      const repSelect = h.walk(aMount.tree).find(n => n.type === 'select' && n.props['aria-label'] === '选择报工详情');
      assert.equal(repSelect && repSelect.props.value, shortReports[1].report_ref, '实际甘特鼠标点 R1 后按 Enter 激活 R1');
      // 按 ArrowRight 仅移动游标至 R2，不改变选中报工
      aCanvas().props.onKeyDown({ key: 'ArrowRight', preventDefault() {}, stopPropagation() {} });
      await aMount.settle();
      assert.equal(aCanvas().props['data-active-mark'], shortReports[2].report_ref, '实际甘特方向键移动游标至 R2');
      const repSelectAfterArrow = h.walk(aMount.tree).find(n => n.type === 'select' && n.props['aria-label'] === '选择报工详情');
      assert.equal(repSelectAfterArrow && repSelectAfterArrow.props.value, shortReports[1].report_ref, '实际甘特方向键不改变已选报工');
      await new Promise(resolve => h.runtime.setTimeout(resolve, 10));
      const selectedStrokes = strokeRects.filter(r => r.lineWidth === 2 && r.h === 36);
      const focusStrokes = strokeRects.filter(r => r.lineWidth === 2 && r.y === 12 && r.h === 42);
      const r1ExpectedBox = ActualGanttWindow.markBox({ kind: 'actual', start: Date.UTC(2026, 9, 12, 12, 0, 0), end: Date.UTC(2026, 9, 12, 12, 20, 0) }, { start: axisStart, end: axisEnd }, trackWidth, aBoard.dom.scrollLeft);
      const r2ExpectedBox = ActualGanttWindow.markBox({ kind: 'actual', start: Date.UTC(2026, 9, 12, 16, 0, 0), end: Date.UTC(2026, 9, 12, 16, 20, 0) }, { start: axisStart, end: axisEnd }, trackWidth, aBoard.dom.scrollLeft);
      assert.equal(selectedStrokes.length, 1, '选择一次报工只高亮对应色块，不连带同工序的其他报工');
      assert(Math.abs(selectedStrokes[0].x - (r1ExpectedBox.paintLeft - aBoard.dom.scrollLeft + 1)) < 1, '选中高亮框精确落在 R1 绘制坐标');
      assert.equal(focusStrokes.length, 1, '键盘焦点框仅绘制一处');
      assert(Math.abs(focusStrokes[0].x - (r2ExpectedBox.hitLeft - 2)) < 1, '键盘焦点框精确落在 R2 命中坐标');
      aMount.unmount();
    } finally {
      SessionQuery.useQuery = origUseQuery;
    }
  }

  // 4) 实际甘特 3 天短跨度首访聚焦最新报工（无 14 天门槛）+ 短窗无报工拟合计划范围 + 去除全局 latestReport + TrialEditSession O(1) 不重扫与死属性清理
  {
    const m1 = h.reference(1801), tReal = h.reference(1802), tExt = h.reference(1803), rExt = h.reference(1804), planRef = h.reference(1805);
    const shortData = {
      plan: { plan_ref: planRef, display_name: '短跨度计划', version: 1, is_current_official: true },
      scope: { plan_ref: planRef },
      task_count: 2,
      execution_summary: { complete: 0, reported: 1, pending: 1, average_finish_deviation_minutes: null },
      axis_span: { start: '2026-10-12T00:00:00', end: '2026-10-15T00:00:00' }, // 3 天短跨度（< 14 天）
      resources: [{ kind: 'machine', ref: m1, business_code: 'M1', label: '一号车床' }],
      gantt_graph: { state: 'unavailable', reason: 'none', scope: 'full_plan', nodes: [], critical_task_refs: [], critical_edges: [] },
      items: [
        {
          task: { source: 'internal', task_ref: tReal, operation_ref: h.reference(1810), batch_id: 'B1', sequence: 10, process_label: '车削', piece_id: null, quantity: 5, batch_quantity: 5, quantity_reason: null, machine_ref: m1, operator_ref: null, start: '2026-10-12T08:00:00', end: '2026-10-12T10:00:00', event_kind: 'interval', duration_seconds: 7200, occupies_resources: true },
          execution: { execution_state: 'unreported', known_completed_quantity: 0, remaining_quantity: 5, confirmed_finish: null, completion_basis: null, data_gaps: [], reports: [] },
          deviation: { complete: false, finish_late: false, unclosed: false, finish_deviation_minutes: null },
        },
        {
          task: { source: 'external', task_ref: tExt, operation_ref: h.reference(1811), batch_id: 'B1', sequence: 20, process_label: '外协电镀', piece_id: null, quantity: 5, batch_quantity: 5, quantity_reason: null, machine_ref: null, operator_ref: null, start: '2026-10-13T08:00:00', end: '2026-10-14T08:00:00', event_kind: 'interval', duration_seconds: 86400, occupies_resources: false },
          execution: {
            execution_state: 'partial', known_completed_quantity: 2, remaining_quantity: 3, confirmed_finish: null, completion_basis: null, data_gaps: [],
            reports: [{ report_ref: rExt, report_no: 'R-SHORT-EXT', actual_start: '2026-10-14T10:00:00', actual_end: '2026-10-14T14:00:00', actual_machine_ref: null, actual_operator_ref: null, completed_quantity: 2, effective_processing_hours: null, effective_processing_hours_exact: null, recorded_at: '2026-10-14T14:00:00', revision_count: 0, remark: '' }],
          },
          deviation: { complete: false, finish_late: false, unclosed: false, finish_deviation_minutes: null },
        },
      ],
    };
    const shortPrep = ActualGanttModel.prepare(shortData, '2026-10-14T16:00:00');
    const shortSel = ActualGanttModel.selectPrepared(ActualGanttModel.groupPrepared(shortPrep, 'machine'), { query: '', late: 'all', feedback: 'all', onlySelected: false, selected: null });
    const shortModel = ActualGanttModel.layoutPrepared(shortSel, {}, { printing: false });
    const shortInit = ActualGanttWindow.initial(shortModel);
    assert.equal(shortInit.reportRef, rExt, '3 天短跨度首访同样聚焦最新可绘报工（无 14 天门槛）');
    assert.equal(shortInit.groupId, 'external', '3 天短跨度首访携带所属分组 groupId=external');
    // 短窗无报工时拟合计划范围，不误定位今日
    const noReportShort = ActualGanttWindow.initial({
      start: Date.UTC(2026, 9, 12, 0, 0, 0), end: Date.UTC(2026, 9, 15, 0, 0, 0),
      asOf: Date.UTC(2026, 9, 14, 18, 0, 0), latestReport: null,
      dataRange: { start: Date.UTC(2026, 9, 12, 8, 0, 0), end: Date.UTC(2026, 9, 12, 12, 0, 0) },
    });
    assert.equal(noReportShort.reportRef, null);
    assert(noReportShort.centerTime < Date.UTC(2026, 9, 13, 0, 0, 0), '短窗无报工时拟合计划范围而非跳到今日');
    // 挂载真实 ActualGanttWorkspace 验证 3 天短跨度自动展开默认折叠的 external 分组
    const shortPayload = { meta: { as_of: '2026-10-14T16:00:00', snapshot_ref: 'e'.repeat(32) }, data: shortData };
    const origUseQuery = SessionQuery.useQuery;
    SessionQuery.useQuery = () => ({ result: shortPayload, shown: shortPayload, loading: false, error: null, status: 'ready', reload() {} });
    try {
      const wsMount = h.mount(ActualGanttWorkspace, { initialContext: { plan_ref: planRef, scope: {} }, onNavigate() {} });
      await wsMount.settle();
      const extGroup = h.walk(wsMount.tree).find(n => n.props && n.props['data-resource'] === 'external');
      const extToggle = extGroup && h.walk(extGroup).find(n => n.type === 'button');
      assert.strictEqual(extToggle && extToggle.props['aria-expanded'], true, '3 天短跨度首访自动展开最新报工所属外协分组');
      assert(h.walk(wsMount.tree).some(n => n.props && n.props['data-report-ref'] === rExt), '3 天短跨度首访渲染最新报工条');
      wsMount.unmount();
    } finally {
      SessionQuery.useQuery = origUseQuery;
    }

    // TrialEditSession：直接查 TrialContract.taskIndexes(tasks).byRef，切工序与连续输入 0 次线性 .find 扫描
    let taskFindCalls = 0;
    const rawTasks = [
      {
        task_ref: h.reference(1901), row_ref: h.reference(1901), operation_ref: h.reference(1911),
        source: 'internal', machine_ref: m1, operator_ref: null, start: '2026-10-12T08:00:00',
        original: { row_ref: h.reference(1921) },
        edit_context: { can_change: true, pause_constraint: null },
      },
      {
        task_ref: h.reference(1903), row_ref: h.reference(1903), operation_ref: h.reference(1913),
        source: 'internal', machine_ref: m1, operator_ref: null, start: '2026-10-12T10:00:00',
        original: { row_ref: h.reference(1923) },
        edit_context: { can_change: true, pause_constraint: null },
      },
    ];
    const trackedTasks = new Proxy(rawTasks, {
      get(target, prop, receiver) {
        if (prop === 'find') {
          return function(...args) { taskFindCalls++; return Array.prototype.find.apply(target, args); };
        }
        return Reflect.get(target, prop, receiver);
      },
    });
    const sessionData = { draft_ref: h.reference(1902), status: 'editing', tasks: trackedTasks, write_context: { write_token: 't'.repeat(32) } };
    let api = null;
    function EditSessionHost() {
      const commands = { busy: false, unconfirmed: null, blocked: false, clearRejection() {} };
      const writeState = TrialEditSession.useDraftWriteState({ basis: { usable: () => true }, data: sessionData, commands });
      api = TrialEditSession.useTrialEditSession({ data: sessionData, commands, guardOwner: 'r2-c-edit', writeState });
      return null;
    }
    const eMount = h.mount(EditSessionHost, {});
    await eMount.settle();
    api.open(rawTasks[0]);
    await eMount.settle();
    for (let i = 1; i <= 5; i++) {
      api.updateForm({ ...api.session.form, start: '2026-10-12T09:0' + i + ':00' });
      await eMount.settle();
    }
    api.open(rawTasks[1]);
    await eMount.settle();
    assert.equal(taskFindCalls, 0, 'TrialEditSession 打开、连续表单输入与切换工序全程 0 次线性 .find 扫描');
    eMount.unmount();
  }

  return { stage54b_r2_shard_c: true };
}

async function stage54bR3ShardCContracts(h, assert) {
  const React = h.runtime.React;
  const TrialGantt = h.module('TrialGantt.jsx').default;
  const TrialResults = h.module('TrialResults.jsx');
  const TrialDetails = h.module('TrialDetails.jsx').default;
  const TrialEditSession = h.module('TrialEditSession.js');
  const PlanGantt = h.module('PlanGantt.jsx').default;
  const PlanGanttModel = h.module('PlanGanttModel.js');
  const RunCandidateGantt = h.module('RunCandidateGantt.jsx').default;
  const RunCandidateModel = h.module('RunCandidateModel.js');
  const RunBaselineControls = h.module('RunBaselineControls.jsx');
  const ActualGanttWorkspace = h.module('ActualGanttWorkspace.jsx').default;
  const GanttGraph = h.module('GanttGraph.js');
  const SegmentLaneModel = h.module('SegmentLaneModel.js');
  const Hours = h.module('shared/hours.js');
  const SessionQuery = h.module('shared/session/query.js');
  const TrialViewState = h.module('TrialViewState.js');

  const clickEvt = () => ({ type: 'click', target: {}, currentTarget: {}, preventDefault() {} });
  const pad2 = n => String(n).padStart(2, '0');
  const mkTrialTask = (idx, mRef, origMRef, startIso, endIso, origStartIso, origEndIso, overrides = {}) => ({
    task_ref: h.reference(2200 + idx), row_ref: h.reference(2200 + idx), operation_ref: h.reference(2300 + idx),
    batch_ref: h.reference(2400 + idx), batch_id: 'BR3-' + pad2(idx + 1), part_no: 'PR3-' + pad2(idx + 1), part_name: '件R3-' + (idx + 1),
    sequence: (idx + 1) * 10, process_label: '工序R3-' + (idx + 1), piece_id: null, source: 'internal', quantity: 5, batch_quantity: 5,
    machine_ref: mRef, operator_ref: null, machine_label: 'M1', operator_label: null,
    start: startIso, end: endIso,
    original: { row_ref: h.reference(2500 + idx), machine_ref: origMRef, operator_ref: null, machine_label: 'M1', operator_label: null, start: origStartIso, end: origEndIso },
    occupancy: [], issues: [], data_gaps: [], predecessor_refs: [], predecessor_operation_refs: [],
    hours: { setup_hours: 0, unit_hours: 1, total_hours: 5, basis: 'effective_processing_hours' },
    edit_context: { can_change: false, blocked_reasons: [] },
    execution_anchor: null,
    execution_at_creation: { target_quantity: 5, known_completed_quantity: 0, remaining_quantity: 5, execution_state: 'not_started', data_quality: 'complete', target_basis: 'batch' },
    execution: { target_quantity: 5, known_completed_quantity: 0, remaining_quantity: 5, execution_state: 'not_started', data_quality: 'complete', target_basis: 'batch' },
    operation_effort: {
      before: { source: 'internal', state: 'complete', setup_standard_hours: 0, processing_standard_hours: 5, required_standard_hours: 5, allocation_state: 'new_schedule', setup_state: 'pending', requirement_role: 'new_schedule', quantity_basis: 'batch', target_quantity: 5, execution_quantity_basis: 'batch', execution_target_quantity: 5, remaining_quantity: 5, effort_basis: 'runtime_requirement_v1', evidence_source: null, data_gaps: [], standard: { setup_standard_hours: 0, unit_standard_hours: 1, standard_total_hours: 5, target_quantity: 5, remaining_quantity: 5, state: 'complete', reason: null } },
      after: { source: 'internal', state: 'complete', setup_standard_hours: 0, processing_standard_hours: 5, required_standard_hours: 5, allocation_state: 'new_schedule', setup_state: 'pending', requirement_role: 'new_schedule', quantity_basis: 'batch', target_quantity: 5, execution_quantity_basis: 'batch', execution_target_quantity: 5, remaining_quantity: 5, effort_basis: 'runtime_requirement_v1', evidence_source: null, data_gaps: [], standard: { setup_standard_hours: 0, unit_standard_hours: 1, standard_total_hours: 5, target_quantity: 5, remaining_quantity: 5, state: 'complete', reason: null } },
      frozen_reason: null,
    },
    locked: false, changed: mRef !== origMRef,
    ...overrides,
  });

  // 1) 旧选中非空时结果页跨页定位不回弹 + 试调原侧换型/重叠与抽屉关联定位侧别 + drawableResourceLanes.batch
  {
    const m1 = h.reference(2101), m2 = h.reference(2102), d1 = h.reference(2103);
    const batchTasks = Array.from({ length: 31 }, (_, i) => mkTrialTask(i, m1, m1, '2026-10-12T08:00:00', '2026-10-12T09:00:00', '2026-10-12T08:00:00', '2026-10-12T09:00:00'));
    const batch1Ref = batchTasks[0].batch_ref, batch31Ref = batchTasks[30].batch_ref;
    const trialData = {
      draft_ref: d1, scope: { resource_type: 'batch' }, task_count: 31, tasks: batchTasks,
      resources: { machines: [{ ref: m1, business_code: 'M1', label: '一号车床' }, { ref: m2, business_code: 'M2', label: '二号车床' }], operators: [] },
    };
    let setHostState = null;
    function NoBounceHost() {
      const [state, setState] = React.useState({
        selected: batchTasks[30].task_ref,
        selectedSide: 'current',
        focus: { kind: 'bar', targetKey: 'draft:' + d1, taskRef: batchTasks[30].task_ref, side: 'current', seq: 1 },
      });
      setHostState = setState;
      return React.createElement(TrialGantt, {
        data: trialData, targetKey: 'draft:' + d1, selected: state.selected, selectedSide: state.selectedSide,
        focusRequest: state.focus,
        onConsumeFocus: seq => setState(prev => (prev.focus && prev.focus.seq === seq ? { ...prev, focus: null } : prev)),
        onInspect: (ref, opts) => setState(prev => ({ ...prev, selected: ref, selectedSide: (opts && opts.side) || 'current' })),
        detailsOpen: false, onToggleDetails() {}, expanded: false, onToggleExpanded() {},
      });
    }
    const nbMount = h.mount(NoBounceHost, {});
    await nbMount.settle();
    const nbBoard = () => h.walk(nbMount.tree).find(n => n.props && n.props.className === 'tt-board');
    const nbIntoViewCalls = [];
    nbBoard().dom.clientHeight = 380;
    nbBoard().dom.scrollIntoView = opts => nbIntoViewCalls.push(opts);
    nbBoard().dom.querySelector = sel => sel === '.tt-corner'
      ? { getBoundingClientRect: () => ({ width: 200 }) }
      : sel === '.tt-axis'
        ? { offsetHeight: 52 }
        : { getBoundingClientRect: () => ({ top: 180, height: 28 }), closest: () => ({ getBoundingClientRect: () => ({ top: 180, height: 28 }) }) };
    assert(h.walk(nbMount.tree).some(n => n.props && n.props['data-trial-group'] === batch31Ref), '初始显式 bar 定位将页码翻到第 2 页并展示旧选中 B-31');
    // 保持第 2 页旧选中非空，从结果页发第 1 页批次分组定位请求：翻回第 1 页、滚动板内并揭示 .tt-board 至页面可视视口且不回弹
    setHostState(prev => ({ ...prev, focus: { kind: 'group', targetKey: 'draft:' + d1, mode: 'batch', groupId: batch1Ref, seq: 2 } }));
    await nbMount.settle();
    await nbMount.settle();
    assert(h.walk(nbMount.tree).some(n => n.props && n.props['data-trial-group'] === batch1Ref), '旧选中非空时结果页跨页定位翻到第 1 页且不回弹至第 2 页');
    assert(!h.walk(nbMount.tree).some(n => n.props && n.props['data-trial-group'] === batch31Ref), '第 2 页旧选中未把页码拽回第 2 页');
    assert.deepEqual(nbIntoViewCalls, [{ block: 'nearest', inline: 'nearest' }], '结果页跨页组定位同步将 .tt-board 滚回页面可视视口');
    assert(nbBoard().dom.scrollTop >= 0, '结果页跨页组定位同步完成板内纵向定位');
    nbMount.unmount();

    // 原安排换型事件与原安排重叠按钮显式传 { side: 'original' }；当前侧与抽屉关联工序显式传 { side: 'current' }
    const prepCalls = [];
    const tA = batchTasks[0], tB = batchTasks[1];
    const zeroMetric = { value: 0, state: 'complete', total_count: 1, known_subtotal: 0, unknown_count: 0 };
    const prepMetrics = Object.fromEntries(['pending_setup_hours', 'scheduled_setup_hours', 'unplanned_setup_hours', 'deferred_setup_hours', 'pending_processing_hours', 'scheduled_processing_hours', 'unplanned_processing_hours', 'deferred_processing_hours'].map(k => [k, zeroMetric]));
    const roleTotals = Object.fromEntries(['retained', 'execution', 'completed'].map(r => [r, { count: 0, setup_standard_hours: zeroMetric, processing_standard_hours: zeroMetric }]));
    const prepData = {
      draft_ref: d1, tasks: [tA, tB], unplanned_operations: [],
      comparison: {
        preparation_common: {
          before: prepMetrics, after: prepMetrics,
          deltas: Object.fromEntries(Object.keys(prepMetrics).map(k => [k, { value: 0, reason: null }])),
          role_totals: { before: roleTotals, after: roleTotals },
          closed_out_operations: [],
        },
        changeover_common: {
          before: {
            count: 1, known_count: 1, unknown_count: 0, changed_machine_count: 1, conflict_count: 1,
            issues: [{ code: 'arrangement_conflict', severity: 'blocker', message: '原安排设备重叠', machine_ref: m1, machine_label: 'M1', previous_row_ref: tA.original.row_ref, previous_operation_ref: tA.operation_ref, previous_start: tA.original.start, previous_end: tA.original.end, next_row_ref: tB.original.row_ref, next_operation_ref: tB.operation_ref, next_start: tB.original.start, next_end: tB.original.end }],
            events: [{ machine_ref: m1, machine_label: 'M1', sequence: 1, previous_row_ref: tA.original.row_ref, previous_operation_ref: tA.operation_ref, previous_type: '原前工种', next_row_ref: tB.original.row_ref, next_operation_ref: tB.operation_ref, next_type: '原后工种', previous_end: tA.original.end, next_start: tB.original.start, overlap: true }],
          },
          after: {
            count: 1, known_count: 1, unknown_count: 0, changed_machine_count: 1, conflict_count: 0,
            issues: [],
            events: [{ machine_ref: m1, machine_label: 'M1', sequence: 1, previous_row_ref: tA.row_ref, previous_operation_ref: tA.operation_ref, previous_type: '现前工种', next_row_ref: tB.row_ref, next_operation_ref: tB.operation_ref, next_type: '现后工种', previous_end: tA.end, next_start: tB.start, overlap: false }],
          },
        },
      },
    };
    const prepTree = h.render(TrialResults.Preparation, { data: prepData, onSelect: (ref, opts) => prepCalls.push([ref, opts && opts.side]) });
    // 准备页的按钮都写业务值（工序准备需求的批次 / 工序、换型事件的工种、设备重叠两端的工序），打印时随表保留。
    const prepButtons = h.walk(prepTree).filter(n => n.type === 'button');
    assert.deepEqual(prepButtons.filter(n => !n.props['data-wb-print-value']).map(n => h.text(n)), [], '准备页承载业务值的按钮都带打印保留标记');
    assert.deepEqual(['原前工种', '现前工种', tA.batch_id + ' · ' + tA.process_label + ' ' + tA.sequence].map(label => prepButtons.some(n => h.text(n) === label)), [true, true, true],
      '准备页的换型工种与工序准备需求按钮都在');
    assert(prepButtons.some(n => n.props['aria-label'] && n.props['aria-label'].startsWith('定位问题工序')), '设备重叠两端的工序按钮在准备页');
    h.walk(prepTree).find(n => n.type === 'button' && h.text(n) === '原前工种').props.onClick(clickEvt());
    h.walk(prepTree).find(n => n.type === 'button' && n.props['aria-label'] && n.props['aria-label'].includes('定位问题工序') && n.props['aria-label'].includes(tA.batch_id)).props.onClick(clickEvt());
    h.walk(prepTree).find(n => n.type === 'button' && h.text(n) === '现前工种').props.onClick(clickEvt());
    assert.deepEqual(prepCalls, [[tA.task_ref, 'original'], [tA.task_ref, 'original'], [tA.task_ref, 'current']], '原安排换型事件与原安排重叠按钮显式传 side=original，当前侧传 side=current');

    // 抽屉前序按钮与「定位关联工序」按钮均显式传 { side: 'current' }，按钮写的是工序名，打印时保留
    const detailCalls = [];
    const tWithRel = { ...tB, predecessor_refs: [tA.task_ref], issues: [{ code: 'overlap', severity: 'blocker', message: '资源冲突', task_ref: tB.task_ref, related_task_ref: tA.task_ref }] };
    const detailData = {
      draft_ref: d1, status: 'editing', base: { plan_ref: h.reference(2199) }, base_identity: { kind: 'official', plan_ref: h.reference(2199), version: 1, display_name: '正式计划' },
      write_context: { write_token: 'w'.repeat(32), expires_at: null, capabilities: {} },
      tasks: [tA, tWithRel], resources: { machines: [], operators: [], machines_by_op_type: {}, operators_by_op_type_machine: {} },
    };
    function DetailHost() {
      const commands = { busy: false, unconfirmed: null, blocked: false, clearRejection() {} };
      const writeState = TrialEditSession.useDraftWriteState({ basis: { usable: () => false }, data: detailData, commands });
      const editSession = TrialEditSession.useTrialEditSession({ data: detailData, commands, guardOwner: 'r3-det', writeState });
      return React.createElement(TrialDetails, {
        data: detailData, selected: tWithRel.task_ref, selectedSide: 'current',
        commands: { busy: false, unconfirmed: null, blocked: false },
        editSession, onSelect: (ref, opts) => detailCalls.push([ref, opts && opts.side]), onRecheck() {}, inspectFocus: { current: null }, onCollapse() {},
      });
    }
    const detMount = h.mount(DetailHost, {});
    await detMount.settle();
    assert.deepEqual(['前序', '定位关联工序'].map(prefix => h.walk(detMount.tree).find(n => n.type === 'button' && n.props['aria-label'] && n.props['aria-label'].startsWith(prefix)).props['data-wb-print-value']),
      [true, true], '抽屉的前序与关联工序按钮写的是工序名，打印时保留');
    h.walk(detMount.tree).find(n => n.type === 'button' && n.props['aria-label'] && n.props['aria-label'].startsWith('前序')).props.onClick(clickEvt());
    h.walk(detMount.tree).find(n => n.type === 'button' && n.props['aria-label'] && n.props['aria-label'].startsWith('定位关联工序')).props.onClick(clickEvt());
    assert.deepEqual(detailCalls, [[tA.task_ref, 'current'], [tA.task_ref, 'current']], '抽屉前序与「定位关联工序」显式传 side=current');
    detMount.unmount();

    // drawableResourceLanes 仅返回设备/人员真实资源泳道集合，不再携带生产零消费的 batch 字段
    const drawable = TrialGantt.drawableResourceLanes([tA]);
    assert.strictEqual(Object.prototype.hasOwnProperty.call(drawable, 'batch'), false, 'drawableResourceLanes 不再保留零消费的 batch 死字段');
    assert(drawable.machine.has(m1), 'drawableResourceLanes 正常收集可绘设备泳道');
  }

  // 2) 试调隐藏原安排点击「显示并定位选中工序」保持 original 侧（不因直接绑函数把 ClickEvent 传进 side 而退回 current）
  {
    const m1 = h.reference(2601), m2 = h.reference(2602), d1 = h.reference(2603);
    const movedTask = mkTrialTask(0, m2, m1, '2026-10-12T15:00:00', '2026-10-12T16:00:00', '2026-10-12T08:00:00', '2026-10-12T09:00:00');
    const fillerTasks = Array.from({ length: 29 }, (_, i) => {
      const hour = 9 + Math.floor(i / 6), min = (i % 6) * 10;
      const s = '2026-10-12T' + pad2(hour) + ':' + pad2(min) + ':00';
      const e = '2026-10-12T' + pad2(hour) + ':' + pad2(min + 5) + ':00';
      return mkTrialTask(i + 1, m1, m1, s, e, s, e);
    });
    const trialData = {
      draft_ref: d1, scope: {}, task_count: 30, tasks: [movedTask, ...fillerTasks],
      resources: { machines: [{ ref: m1, business_code: 'M1', label: '一号车床' }, { ref: m2, business_code: 'M2', label: '二号车床' }], operators: [] },
    };
    const origUseView = TrialViewState.useView;
    let prefState = { mode: 'machine', baseline: true, only_changed: false, query: '', result_tab: 'delivery' };
    let triggerViewRender = null;
    TrialViewState.useView = () => {
      const [, bump] = React.useReducer(n => n + 1, 0);
      triggerViewRender = bump;
      return { value: prefState, error: null, pending: false, change(patch) { prefState = { ...prefState, ...patch }; bump(); return true; }, reset() { return true; } };
    };
    try {
      const tgMount = h.mount(TrialGantt, {
        data: trialData, targetKey: 'draft:' + d1, selected: movedTask.task_ref, selectedSide: 'original',
        focusRequest: null, onConsumeFocus() {}, onInspect() {}, detailsOpen: false, onToggleDetails() {}, expanded: false, onToggleExpanded() {},
      });
      await tgMount.settle();
      const board = () => h.walk(tgMount.tree).find(n => n.props && n.props.className === 'tt-board');
      board().dom.querySelector = sel => sel === '.tt-corner'
        ? { getBoundingClientRect: () => ({ width: 200 }) }
        : sel === '.tt-axis'
          ? { offsetHeight: 52 }
          : { getBoundingClientRect: () => ({ top: 120, height: 56 }), closest: () => ({ getBoundingClientRect: () => ({ top: 120, height: 56 }) }) };
      // 关闭原安排对照（隐藏 original 侧条）
      const baselineBox = h.walk(tgMount.tree).find(n => n.type === 'input' && n.props.type === 'checkbox' && n.props.checked === true);
      baselineBox.props.onChange({ target: { checked: false } });
      await tgMount.settle();
      assert.equal(prefState.baseline, false, '已关闭对照原安排');
      const revealBtn = h.walk(tgMount.tree).find(n => n.type === 'button' && h.text(n).includes('显示并定位选中工序'));
      assert(revealBtn, '隐藏原安排后应显示「显示并定位选中工序」按钮');
      // 传入真实 React ClickEvent 对象模拟浏览器点击
      revealBtn.props.onClick({ type: 'click', target: {}, currentTarget: {}, preventDefault() {} });
      await tgMount.settle();
      assert.equal(prefState.baseline, true, '点击「显示并定位选中工序」恢复 baseline=true（未被 ClickEvent 误降级成 current）');
      const origBtn = h.walk(tgMount.tree).find(n => n.type === 'button' && n.props['data-baseline-ref'] === movedTask.task_ref);
      assert(origBtn && origBtn.props['aria-pressed'] === true, '恢复并定位到第 1 页 original 侧条');
      assert(!h.walk(tgMount.tree).some(n => n.type === 'button' && n.props['data-task-ref'] === movedTask.task_ref), '未误跳到第 2 页 current 侧条');
      tgMount.unmount();
    } finally {
      TrialViewState.useView = origUseView;
    }
  }

  // 3) 候选当前第 3 条选中后按 ↓ 进原安排按 Enter 激活对应原安排条（拔除 effectiveCursor 遮蔽）
  {
    const clock = minutes => '2026-05-11T' + pad2(Math.floor(minutes / 60)) + ':' + pad2(minutes % 60) + ':00';
    const rcM = h.reference(2701), rcB = h.reference(2702);
    const rcTasks = [0, 1, 2].map(i => ({
      row_ref: h.reference(2710 + i), operation_ref: h.reference(2720 + i), batch_ref: rcB, batch_label: 'B-RC3', part_label: 'P1',
      sequence: (i + 1) * 10, process_label: '工序' + i, piece_id: null, source: 'internal', status: 'scheduled',
      start: clock(480 + i * 60), end: clock(530 + i * 60), machine: { ref: rcM, label: 'M1' }, operator: null, supplier: null,
      occupied_segments: [], occupied_machine_refs: [rcM], occupied_operator_refs: [], retention_reason: 'none',
      quantity: 5, batch_quantity: 5, data_gaps: [], execution_at_generation: {}, reason: null,
    }));
    const baseSegs = [0, 1, 2].map(i => ({
      row_ref: h.reference(2730 + i), start: clock(480 + i * 60), end: clock(530 + i * 60), elapsed_hours: 50 / 60,
      machine: { ref: rcM, label: 'M1' }, operator: null, source: 'internal', supplier: null,
      effective_processing_hours: null, occupied_machine_refs: [rcM], occupied_operator_refs: [], occupied_segments: [],
    }));
    const baseComparisons = rcTasks.map((task, i) => ({
      operation_ref: task.operation_ref, row_ref: task.row_ref, batch_ref: rcB, batch_label: 'B-RC3', part_label: 'P1', piece_id: null,
      sequence: task.sequence, process_label: task.process_label, data_gaps: [], reasons: [], status: 'matched', comparison_available: true,
      delta: { start_hours: 0, end_hours: 0, elapsed_hours: 0, machine_changed: false, operator_changed: false, supplier_changed: false, effective_processing_hours: null },
      candidate: task, baseline_segment: baseSegs[i],
    }));
    const rcData = {
      tasks: rcTasks, unplanned_operations: [], task_span: { start: clock(480), end: clock(660) },
      time_scope: { range_start: clock(480), range_end: clock(660), time_basis: 'factory_local' },
      delivery_risks: { summary: { closed_out_batch_count: 0, completed_actual_batch_count: 0 }, items: [] },
      gantt_graph: { state: 'unavailable', reason: 'test', nodes: [], critical_task_refs: [], critical_edges: [] }, reference: false,
      candidate: { label: '候选 1' },
      generation: { algorithm: { mode_label: '模式', strategy_label: '策略' }, baseline: { version: 1, captured_at: '2026-05-11T07:00:00' } },
    };
    const rcPrepared = h.prepare(RunCandidateModel, rcData);
    const fakeBaselineResult = { warnings: [], data: { comparisons: baseComparisons, generation: { accepted_at: '2026-05-11T07:00:00' }, baseline: { captured_task_count: 3, reason: null }, execution_affected_count: 0, data_gaps: [] } };
    const controlledBaseline = { enabled: true, result: fakeBaselineResult, retainedResult: fakeBaselineResult, loading: false, busy: false, error: null, toggle() {}, retry() {} };
    const activatedBase = [];
    {
      function CandBaseHost() {
        const [selected, setSelected] = React.useState(rcTasks[2]);
        const [baselineSelected, setBaselineSelected] = React.useState(null);
        return React.createElement(RunCandidateGantt, {
          data: rcData, prepared: rcPrepared,
          canCompare: true, changedOps: new Set(),
          baseline: controlledBaseline, changedOnly: false, onChangedOnlyChange() {},
          query: '', onQuery() {}, selected, selectedSegment: null, baselineSelected, locateRequest: null, onConsumeLocate() {},
          onSelect: task => { setSelected(task); if (task) setBaselineSelected(null); },
          onBaselineSelect: item => { setBaselineSelected(item); if (item) { setSelected(null); activatedBase.push(item.segment.row_ref); } },
          expanded: false, onToggleExpanded() {}, subject: '候选',
        });
      }
      const cMount = h.mount(CandBaseHost, {});
      await cMount.settle();
      const candCanvas = () => h.walk(cMount.tree).find(n => n.type === 'canvas' && n.props['data-candidate-lane']);
      const baseCanvas = () => h.walk(cMount.tree).find(n => n.type === 'canvas' && n.props['data-baseline-lane']);
      assert(candCanvas() && baseCanvas(), '渲染候选行与原安排行双画布');
      assert.equal(candCanvas().props['data-active-bar'], SegmentLaneModel.barKey(rcTasks[2].row_ref, null, false), '当前选中第 3 条候选工序');
      candCanvas().props.onKeyDown({ key: 'ArrowDown', preventDefault() {} });
      await cMount.settle();
      const expectedBase3Key = SegmentLaneModel.barKey(baseSegs[2].row_ref, null, true);
      assert.equal(baseCanvas().props['data-active-bar'], expectedBase3Key, '按 ↓ 进入原安排行后父游标不被当前选中遮蔽，直接指向第 3 条原安排');
      baseCanvas().props.onKeyDown({ key: 'Enter', preventDefault() {} });
      await cMount.settle();
      assert.deepEqual(activatedBase, [baseSegs[2].row_ref], '在原安排行按 Enter 准确激活第 3 条原安排条而非误开第 1 条');
      cMount.unmount();
    }
  }

  // 3c) 工作区主读取进行中（busy，画板仍是上一次结果；发起读取的入口已清掉选中）：泳道点击 / Enter、重叠消歧、零工时点、
  //     原安排条与原安排对照选择、搜索框 Enter 与上一 / 下一匹配都不再按旧行身份选中；缩放与搜索输入照常；读回后恢复。
  //     打印时甘特把同一份打印态交给原安排对照，折叠着的对照明细随打印展开。
  {
    const day = (d, minutes) => '2026-05-' + pad2(d) + 'T' + pad2(Math.floor(minutes / 60)) + ':' + pad2(minutes % 60) + ':00';
    const busyM = h.reference(2751), busyB = h.reference(2752);
    const busyTask = (i, start, end, extra = {}) => ({
      row_ref: h.reference(2760 + i), operation_ref: h.reference(2770 + i), batch_ref: busyB, batch_label: 'B-BUSY', part_label: 'P1',
      sequence: (i + 1) * 10, process_label: '工序B' + i, piece_id: null, source: 'internal', status: 'scheduled', start, end,
      machine: { ref: busyM, label: 'M1' }, operator: null, supplier: null, occupied_segments: [], occupied_machine_refs: [busyM], occupied_operator_refs: [],
      retention_reason: 'none', quantity: 5, batch_quantity: 5, data_gaps: [], execution_at_generation: {}, reason: null, ...extra,
    });
    // 7 天窗口 600px 下相邻两道 1 分钟工序都按 1px 保底画在 x≈114.3 的同一像素上（重叠），1 小时工序在 x≈285.7 单独命中，另有一个零工时点。
    const busyTasks = [busyTask(0, day(12, 480), day(12, 481)), busyTask(1, day(12, 481), day(12, 482)), busyTask(2, day(14, 480), day(14, 540)),
      busyTask(3, day(15, 480), day(15, 480), { event_kind: 'point', duration_seconds: 0, occupies_resources: false, occupied_machine_refs: [] })];
    const busyData = {
      tasks: busyTasks, unplanned_operations: [], task_span: { start: day(12, 480), end: day(15, 480) },
      time_scope: { range_start: day(11, 0), range_end: day(18, 0), time_basis: 'factory_local' },
      delivery_risks: { summary: { closed_out_batch_count: 0, completed_actual_batch_count: 0 }, items: [] },
      gantt_graph: { state: 'unavailable', reason: 'test', nodes: [], critical_task_refs: [], critical_edges: [] }, reference: false,
      candidate: { label: '候选 1' }, generation: { algorithm: { mode_label: '模式', strategy_label: '策略' }, baseline: { version: 1, captured_at: '2026-05-11T07:00:00' } },
    };
    const busySeg = { row_ref: h.reference(2780), start: day(13, 480), end: day(13, 540), elapsed_hours: 1, machine: { ref: busyM, label: 'M1' }, operator: null, source: 'internal', supplier: null,
      effective_processing_hours: null, occupied_machine_refs: [busyM], occupied_operator_refs: [], occupied_segments: [] };
    const busyComparison = { operation_ref: busyTasks[2].operation_ref, row_ref: busyTasks[2].row_ref, batch_ref: busyB, batch_label: 'B-BUSY', part_label: 'P1', piece_id: null,
      sequence: 30, process_label: '工序B2', data_gaps: [], reasons: [], status: 'matched', comparison_available: true,
      delta: { start_hours: 24, end_hours: 24, elapsed_hours: 0, machine_changed: false, operator_changed: false, supplier_changed: false, effective_processing_hours: null },
      candidate: busyTasks[2], baseline_segment: busySeg };
    const busyBaselineResult = { warnings: [], data: { comparisons: [busyComparison], generation: { accepted_at: '2026-05-11T07:00:00' }, baseline: { captured_task_count: 1, reason: null }, execution_affected_count: 0, data_gaps: [] } };
    const busyBaseline = { enabled: true, result: busyBaselineResult, retainedResult: busyBaselineResult, loading: false, busy: false, error: null, toggle() {}, retry() {} };
    const busyPrepared = h.prepare(RunCandidateModel, busyData), picked = [], basePicked = [], queries = [];
    // busy 时按工作区真实契约不再带选中（刷新、换范围都先清掉选中）。
    const busyProps = busy => ({ data: busyData, prepared: busyPrepared, busy, canCompare: true, changedOps: new Set(), baseline: busyBaseline, changedOnly: false, onChangedOnlyChange() {},
      query: '', onQuery: value => queries.push(value), selected: busy ? null : busyTasks[2], selectedSegment: null, baselineSelected: null, locateRequest: null, onConsumeLocate() {}, onLocateCandidate() {},
      onSelect: task => picked.push(task && task.row_ref), onBaselineSelect: item => basePicked.push(item && item.segment.row_ref), expanded: false, onToggleExpanded() {}, subject: '候选' });
    const bMount = h.mount(RunCandidateGantt, busyProps(false));
    await bMount.settle();
    const lane = () => h.walk(bMount.tree).find(n => n.type === 'canvas' && n.props['data-candidate-lane']);
    const baseLane = () => h.walk(bMount.tree).find(n => n.type === 'canvas' && n.props['data-baseline-lane']);
    const pointMarker = () => h.walk(bMount.tree).find(n => n.type === 'button' && n.props['data-point-ref'] === busyTasks[3].row_ref);
    const listbox = () => h.walk(bMount.tree).find(n => n.props && n.props.role === 'listbox');
    const button = label => h.walk(bMount.tree).find(n => n.type === 'button' && n.props['aria-label'] === label);
    const searchBox = () => h.walk(bMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索候选工序');
    const compareButton = () => h.walk(h.walk(bMount.tree).find(n => n.props['data-baseline-operation'] === busyComparison.operation_ref)).find(n => n.type === 'button');
    const enter = { key: 'Enter', shiftKey: false, preventDefault() {} };
    lane().dom.getBoundingClientRect = () => ({ left: 0, top: 0 });
    h.walk(bMount.tree).find(n => n.type === 'details' && n.props.className === 'rb-panel').props.onToggle({ currentTarget: { open: true } });
    await bMount.settle();
    // 读取落定：各入口照常选中。
    assert.strictEqual(lane().props['aria-disabled'], undefined, '读取落定时候选泳道可激活');
    lane().props.onClick({ clientX: 287, clientY: 20, currentTarget: lane().dom }); await bMount.settle();
    lane().props.onKeyDown(enter); await bMount.settle();
    pointMarker().props.onClick(); await bMount.settle();
    baseLane().props.onKeyDown(enter); await bMount.settle();
    compareButton().props.onClick(clickEvt()); await bMount.settle();
    searchBox().props.onKeyDown(enter); await bMount.settle();
    assert.deepEqual([picked.length, basePicked.length, compareButton().props.disabled, button('下一匹配候选任务').props.disabled], [4, 2, false, false], '读取落定时泳道点击 / Enter、零工时点、原安排条与对照、搜索 Enter 都可选中');
    lane().props.onClick({ clientX: 114.5, clientY: 20, currentTarget: lane().dom }); await bMount.settle();
    assert(listbox(), '读取落定时点在重叠处列出消歧');
    h.walk(listbox()).find(n => n.props.role === 'option').props.onClick(); await bMount.settle();
    assert.equal(picked.length, 5, '读取落定时从重叠消歧选中');
    // 进入读取：画板仍是旧结果，旧行身份的新选中一律不生效。
    picked.length = 0; basePicked.length = 0;
    bMount.render(busyProps(true)); await bMount.settle();
    assert.deepEqual([lane().props['aria-disabled'], baseLane().props['aria-disabled'], pointMarker().props['aria-disabled']], [true, true, true], '读取进行中候选泳道、原安排条与零工时点标出不可激活');
    lane().props.onClick({ clientX: 287, clientY: 20, currentTarget: lane().dom }); await bMount.settle();
    lane().props.onClick({ clientX: 114.5, clientY: 20, currentTarget: lane().dom }); await bMount.settle();
    assert(!listbox(), '读取进行中点在重叠处不再列出消歧');
    lane().props.onKeyDown(enter); await bMount.settle();
    assert.strictEqual(pointMarker().props.onClick, undefined, '读取进行中零工时点不再接点击选中');
    baseLane().props.onKeyDown(enter); await bMount.settle();
    assert.strictEqual(compareButton().props.disabled, true, '读取进行中原安排对照的选择锁住');
    searchBox().props.onKeyDown(enter); await bMount.settle();
    assert.deepEqual([button('上一匹配候选任务').props.disabled, button('下一匹配候选任务').props.disabled, button('定位选中候选任务').props.disabled], [true, true, true], '读取进行中匹配步进与定位不可用');
    assert.deepEqual([picked, basePicked], [[], []], '读取进行中泳道点击 / Enter、重叠处点击与搜索 Enter 都不选中旧结果里的工序');
    // 纯查看照常：搜索输入、缩放。
    assert.strictEqual(button('放大候选时间轴').props.disabled, false, '读取进行中缩放照常');
    searchBox().props.onChange({ target: { value: 'B-BUSY' } });
    assert.deepEqual(queries, ['B-BUSY'], '读取进行中搜索输入照常');
    // 读回：恢复。
    bMount.render(busyProps(false)); await bMount.settle();
    lane().props.onKeyDown(enter); await bMount.settle();
    assert.deepEqual([lane().props['aria-disabled'], compareButton().props.disabled, picked.length], [undefined, false, 1], '读回当前结果后恢复选中');
    bMount.unmount();
    const PrintControls = h.module('WorkbenchControls.jsx'), printLayout = PrintControls.usePrintLayout;
    PrintControls.usePrintLayout = () => true;
    try {
      const printPanel = h.walk(h.render(RunCandidateGantt, busyProps(false))).find(n => n.type === 'details' && n.props.className === 'rb-panel');
      assert.equal(printPanel.props.open, true, '候选甘特把打印态交给原安排对照：屏幕上折叠着的对照明细随打印展开');
      assert(h.walk(printPanel).some(n => n.props['data-baseline-operation'] === busyComparison.operation_ref), '打印展开的对照明细列出对照行');
    } finally {
      PrintControls.usePrintLayout = printLayout;
    }
  }

  // 4) 实际甘特相邻短报工热区重叠弹出共享消歧列表（DOM 行与 Canvas 密集行双覆盖）
  {
    const actM = h.reference(2801), actT = h.reference(2802), actPlan = h.reference(2803);
    const mkShortReport = (idx, startMs, endMs) => ({
      report_ref: h.reference(2810 + idx), report_no: 'RG-OV-' + (idx + 1),
      actual_start: new Date(startMs).toISOString().slice(0, 19),
      actual_end: new Date(endMs).toISOString().slice(0, 19),
      actual_machine_ref: actM, actual_operator_ref: null,
      completed_quantity: 1, effective_processing_hours: 0.1, effective_processing_hours_exact: Hours.parseHours('0.1'),
      recorded_at: new Date(endMs).toISOString().slice(0, 19), revision_count: 0, remark: '',
    });
    const baseMs = Date.UTC(2026, 9, 12, 8, 0, 0);
    // 两条相邻 1 分钟短报工（仅隔 2 分钟），在 5 天轴上各自 12px 命中框必然重叠
    const pairReports = [
      mkShortReport(0, baseMs, baseMs + 60000),
      mkShortReport(1, baseMs + 180000, baseMs + 240000),
    ];
    const mkActPayload = reports => ({
      meta: { as_of: '2026-10-15T12:00:00', snapshot_ref: 'o'.repeat(32) },
      data: {
        plan: { plan_ref: actPlan, display_name: '正式计划', version: 1, is_current_official: true },
        scope: { plan_ref: actPlan },
        task_count: 1,
        execution_summary: { complete: 0, reported: 1, pending: 0, average_finish_deviation_minutes: null },
        axis_span: { start: '2026-10-12T00:00:00', end: '2026-10-17T00:00:00' },
        resources: [{ kind: 'machine', ref: actM, business_code: 'M1', label: '一号车床' }],
        gantt_graph: { state: 'unavailable', reason: 'none', scope: 'full_plan', nodes: [], critical_task_refs: [], critical_edges: [] },
        items: [{
          task: { source: 'internal',
            task_ref: actT, operation_ref: h.reference(2899), batch_id: 'B-OV', sequence: 10, process_label: '精车',
            piece_id: null, quantity: 100, batch_quantity: 100, quantity_reason: null,
            machine_ref: actM, operator_ref: null, start: '2026-10-12T08:00:00', end: '2026-10-16T18:00:00',
            event_kind: 'interval', duration_seconds: 381600, occupies_resources: true,
          },
          execution: { execution_state: 'partial', known_completed_quantity: reports.length, remaining_quantity: 100 - reports.length, confirmed_finish: null, completion_basis: null, data_gaps: [], reports },
          deviation: { complete: false, finish_late: false, unclosed: false, finish_deviation_minutes: null },
        }],
      },
    });
    const origUseQuery = SessionQuery.useQuery;
    try {
      // 4a) DOM 行重叠消歧
      const domPayload = mkActPayload(pairReports);
      SessionQuery.useQuery = () => ({ result: domPayload, shown: domPayload, loading: false, error: null, status: 'ready', reload() {} });
      const domMount = h.mount(ActualGanttWorkspace, { initialContext: { plan_ref: actPlan, scope: {} }, onNavigate() {} });
      await domMount.settle();
      const domBoard = h.walk(domMount.tree).find(n => n.props && n.props['data-actual-scroll']);
      domBoard.dom.querySelector = h.query(domMount);
      const domTicks = h.walk(domMount.tree).find(n => n.props && n.props.className === 'fg-ticks');
      const domTrackW = domTicks.props.style.width;
      const axisStart = Date.UTC(2026, 9, 12, 0, 0, 0), axisEnd = Date.UTC(2026, 9, 17, 0, 0, 0);
      const overlapX = (baseMs + 120000 - axisStart) / (axisEnd - axisStart) * domTrackW;
      const firstBar = h.walk(domMount.tree).find(n => n.type === 'button' && n.props['data-report-ref'] === pairReports[0].report_ref);
      assert(firstBar, 'DOM 行渲染相邻短报工按钮');
      const fakeTrack = { getBoundingClientRect: () => ({ left: 0, top: 0, width: domTrackW, height: 88 }) };
      const fakeBarEl = { closest: sel => (sel === '.fg-track' ? fakeTrack : null), focus() {}, getBoundingClientRect: () => ({ left: overlapX, right: overlapX + 12, top: 14, bottom: 52 }) };
      firstBar.props.onClick({ detail: 1, clientX: overlapX, clientY: 25, currentTarget: fakeBarEl });
      await domMount.settle();
      const listbox = h.walk(domMount.tree).find(n => n.props && n.props.role === 'listbox');
      assert(listbox, 'DOM 行点击相邻短报工 12px 重叠热区弹出共享 PickList 消歧列表');
      const options = h.walk(listbox).filter(n => n.props && n.props.role === 'option');
      assert.equal(options.length, 2, '消歧列表列出全部 2 条命中短报工');
      assert(h.text(options[0]).includes('RG-OV-1') && h.text(options[1]).includes('RG-OV-2'), '消歧选项标出两条报工号');
      options[1].props.onClick();
      await domMount.settle();
      assert(!h.walk(domMount.tree).some(n => n.props && n.props.role === 'listbox'), '选定第 2 条后关闭消歧列表');
      const selDetail = h.walk(domMount.tree).find(n => n.type === 'select' && n.props['aria-label'] === '选择报工详情');
      assert.equal(selDetail && selDetail.props.value, pairReports[1].report_ref, '选定消歧列表第 2 条后详情同步切到第 2 条报工');
      // 键盘聚焦某 DOM 标记按 Enter（detail=0）仍直接激活该标记而不弹消歧列表
      firstBar.props.onClick({ detail: 0, clientX: overlapX, clientY: 25, currentTarget: fakeBarEl });
      await domMount.settle();
      assert(!h.walk(domMount.tree).some(n => n.props && n.props.role === 'listbox'), '键盘激活明确聚焦 DOM 标记不弹消歧列表');
      assert.equal(h.walk(domMount.tree).find(n => n.type === 'select' && n.props['aria-label'] === '选择报工详情').props.value, pairReports[0].report_ref, '键盘直接激活聚焦标记');
      domMount.unmount();

      // 4b) Canvas 密集行（51 条报工，前两条重叠）
      const denseReports = [
        ...pairReports,
        ...Array.from({ length: 49 }, (_, i) => mkShortReport(i + 2, baseMs + (i + 2) * 3600000, baseMs + (i + 2) * 3600000 + 600000)),
      ];
      const densePayload = mkActPayload(denseReports);
      SessionQuery.useQuery = () => ({ result: densePayload, shown: densePayload, loading: false, error: null, status: 'ready', reload() {} });
      const denseMount = h.mount(ActualGanttWorkspace, { initialContext: { plan_ref: actPlan, scope: {} }, onNavigate() {} });
      await denseMount.settle();
      const aCanvas = () => h.walk(denseMount.tree).find(n => n.type === 'canvas' && n.props['data-actual-canvas']);
      const aBoard = h.walk(denseMount.tree).find(n => n.props && n.props['data-actual-scroll']);
      aBoard.dom.querySelector = h.query(denseMount);
      const denseTrackW = h.walk(denseMount.tree).find(n => n.props && n.props.className === 'fg-ticks').props.style.width;
      const denseOverlapX = (baseMs + 120000 - axisStart) / (axisEnd - axisStart) * denseTrackW - aBoard.dom.scrollLeft;
      aCanvas().dom.getBoundingClientRect = () => ({ left: 0, top: 0, width: aCanvas().props.style.width, height: 88, bottom: 88 });
      aCanvas().props.onClick({ clientX: denseOverlapX, clientY: 25, currentTarget: aCanvas().dom });
      await denseMount.settle();
      const canvasListbox = h.walk(denseMount.tree).find(n => n.props && n.props.role === 'listbox');
      assert(canvasListbox, 'Canvas 密集行点击相邻短报工重叠热区弹出共享 PickList 消歧列表');
      const canvasOpts = h.walk(canvasListbox).filter(n => n.props && n.props.role === 'option');
      assert.equal(canvasOpts.length, 2, 'Canvas 消歧列表列出全部 2 条命中报工');
      canvasOpts[1].props.onClick();
      await denseMount.settle();
      assert.equal(aCanvas().props['data-active-mark'], pairReports[1].report_ref, 'Canvas 消歧选定后同步更新行游标至第 2 条报工');
      assert.equal(h.walk(denseMount.tree).find(n => n.type === 'select' && n.props['aria-label'] === '选择报工详情').props.value, pairReports[1].report_ref, 'Canvas 消歧选定后详情同步更新至第 2 条报工');
      denseMount.unmount();
    } finally {
      SessionQuery.useQuery = origUseQuery;
    }
  }

  // 5) 四图搜索折叠用户主权：搜索非空下手动点「折叠外协」与「全部折叠」生效且不被渲染期覆写，清空保留折叠再搜重新展开
  {
    const mReal = h.reference(2901);
    // 5a) PlanGantt
    {
      const pData = h.fixture([['车削加工', '2026-10-12T08:00:00', '2026-10-12T10:00:00']]);
      pData.tasks.push({
        ...pData.tasks[0], task_ref: h.reference(2911), operation_ref: h.reference(2912),
        batch_id: 'B-EXT', process_label: '外协热处理', source: 'external',
        machine_ref: null, operator_ref: null, machine_label: null, operator_label: null,
      });
      const pPrep = h.prepare(PlanGanttModel, pData), pGraph = GanttGraph.create(pData.gantt_graph);
      let setQ = null;
      function PlanSearchHost() {
        const [query, setQuery] = React.useState('');
        setQ = setQuery;
        return React.createElement(PlanGantt, {
          data: pData, prepared: pPrep, graph: pGraph, asOf: '2026-10-12T09:00:00',
          selected: null, onSelect() {}, query, onQuery: setQuery, mode: 'machine', onModeChange() {},
          initialBaseline: false, baselineSlice: h.slice(), graphSlice: h.slice(),
        });
      }
      const pm = h.mount(PlanSearchHost, {});
      await pm.settle();
      assert(h.walk(pm.tree).some(n => n.props && n.props['data-gantt-row-kind'] === 'collapsed' && n.props['data-gantt-group'] === 'external'), 'PlanGantt 空搜索默认折叠外协');
      setQ('B');
      await pm.settle();
      assert(!h.walk(pm.tree).some(n => n.props && n.props['data-gantt-row-kind'] === 'collapsed'), 'PlanGantt 搜索从空进非空自动展开外协一次');
      const foldExtBtn = h.walk(pm.tree).find(n => n.type === 'button' && n.props['aria-label'] && n.props['aria-label'].startsWith('折叠 '));
      assert(foldExtBtn, 'PlanGantt 展开后存在手动折叠外协按钮');
      foldExtBtn.props.onClick(clickEvt());
      await pm.settle();
      assert(h.walk(pm.tree).some(n => n.props && n.props['data-gantt-row-kind'] === 'collapsed' && n.props['data-gantt-group'] === 'external'), 'PlanGantt 搜索非空下手动点折叠外协立即生效');
      setQ('B-');
      await pm.settle();
      assert(h.walk(pm.tree).some(n => n.props && n.props['data-gantt-row-kind'] === 'collapsed' && n.props['data-gantt-group'] === 'external'), 'PlanGantt 非空继续输入保持用户手动折叠');
      setQ('');
      await pm.settle();
      assert(h.walk(pm.tree).some(n => n.props && n.props['data-gantt-row-kind'] === 'collapsed' && n.props['data-gantt-group'] === 'external'), 'PlanGantt 清空搜索保留当前折叠');
      setQ('B');
      await pm.settle();
      assert(!h.walk(pm.tree).some(n => n.props && n.props['data-gantt-row-kind'] === 'collapsed'), 'PlanGantt 清空后再次从空进非空恢复自动展开');
      pm.unmount();
    }

    // 5b) RunCandidateGantt
    {
      const rcB = h.reference(2921);
      const rcTasks = [
        { row_ref: h.reference(2922), operation_ref: h.reference(2923), batch_ref: rcB, batch_label: 'B-RC-S', part_label: 'P1', sequence: 10, process_label: '车削', piece_id: null, source: 'internal', status: 'scheduled', start: '2026-10-12T08:00:00', end: '2026-10-12T10:00:00', machine: { ref: mReal, label: 'M1' }, operator: null, supplier: null, occupied_segments: [], occupied_machine_refs: [mReal], occupied_operator_refs: [], retention_reason: 'none', quantity: 5, batch_quantity: 5, data_gaps: [], execution_at_generation: {}, reason: null },
        { row_ref: h.reference(2924), operation_ref: h.reference(2925), batch_ref: rcB, batch_label: 'B-RC-S', part_label: 'P1', sequence: 20, process_label: '外协电镀', piece_id: null, source: 'external', status: 'scheduled', start: '2026-10-12T10:00:00', end: '2026-10-12T14:00:00', machine: null, operator: null, supplier: { ref: h.reference(2926), label: '外协厂' }, occupied_segments: [], occupied_machine_refs: [], occupied_operator_refs: [], retention_reason: 'none', quantity: 5, batch_quantity: 5, data_gaps: [], execution_at_generation: {}, reason: null },
      ];
      const rcData = { tasks: rcTasks, unplanned_operations: [], task_span: { start: '2026-10-12T08:00:00', end: '2026-10-12T14:00:00' }, time_scope: { range_start: null, range_end: null }, delivery_risks: { summary: { closed_out_batch_count: 0, completed_actual_batch_count: 0 }, items: [] }, gantt_graph: { state: 'unavailable', reason: 'test', nodes: [], critical_task_refs: [], critical_edges: [] }, reference: false };
      const rcPrep = h.prepare(RunCandidateModel, rcData);
      let setQ = null;
      const emptyBaseline = { enabled: false, result: null, retainedResult: null, error: null, busy: false, toggle() {}, retry() {} };
      function CandSearchHost() {
        const [query, setQuery] = React.useState('');
        setQ = setQuery;
        return React.createElement(RunCandidateGantt, {
          data: rcData, prepared: rcPrep, canCompare: false, changedOps: new Set(), baseline: emptyBaseline, changedOnly: false, onChangedOnlyChange() {}, query, onQuery: setQuery,
          selected: null, selectedSegment: null, baselineSelected: null, locateRequest: null, onConsumeLocate() {}, onSelect() {}, onBaselineSelect() {}, expanded: false, onToggleExpanded() {}, subject: '候选',
        });
      }
      const cm = h.mount(CandSearchHost, {});
      await cm.settle();
      assert(h.walk(cm.tree).some(n => n.props && n.props['data-gantt-row-kind'] === 'collapsed' && n.props['data-gantt-group'] === 'external'), 'RunCandidateGantt 空搜索默认折叠外协');
      setQ('B-RC');
      await cm.settle();
      assert(!h.walk(cm.tree).some(n => n.props && n.props['data-gantt-row-kind'] === 'collapsed'), 'RunCandidateGantt 搜索从空进非空自动展开外协一次');
      const foldExtBtn = h.walk(cm.tree).find(n => n.type === 'button' && n.props['aria-label'] && n.props['aria-label'].startsWith('折叠 '));
      foldExtBtn.props.onClick(clickEvt());
      await cm.settle();
      assert(h.walk(cm.tree).some(n => n.props && n.props['data-gantt-row-kind'] === 'collapsed' && n.props['data-gantt-group'] === 'external'), 'RunCandidateGantt 搜索非空下手动点折叠外协生效');
      setQ('B-RC-S');
      await cm.settle();
      assert(h.walk(cm.tree).some(n => n.props && n.props['data-gantt-row-kind'] === 'collapsed' && n.props['data-gantt-group'] === 'external'), 'RunCandidateGantt 非空继续输入保持手动折叠');
      cm.unmount();
    }

    // 5c) TrialGantt
    {
      const dExt = h.reference(2931);
      const tInt = mkTrialTask(40, mReal, mReal, '2026-10-12T08:00:00', '2026-10-12T10:00:00', '2026-10-12T08:00:00', '2026-10-12T10:00:00', { batch_id: 'B-TS', process_label: '车削' });
      const tExt = mkTrialTask(41, null, null, '2026-10-12T10:00:00', '2026-10-12T14:00:00', '2026-10-12T10:00:00', '2026-10-12T14:00:00', { batch_id: 'B-TS', process_label: '外协热处理', source: 'external', machine_label: null, original: { row_ref: h.reference(2932), machine_ref: null, operator_ref: null, machine_label: null, operator_label: null, start: '2026-10-12T10:00:00', end: '2026-10-12T14:00:00' } });
      const tgData = { draft_ref: dExt, scope: {}, task_count: 2, tasks: [tInt, tExt], resources: { machines: [{ ref: mReal, business_code: 'M1', label: '一号车床' }], operators: [] } };
      const origUseView = TrialViewState.useView;
      let pref = { mode: 'machine', baseline: false, only_changed: false, query: '', result_tab: 'delivery' };
      TrialViewState.useView = () => {
        const [, bump] = React.useReducer(n => n + 1, 0);
        return { value: pref, error: null, pending: false, change(patch) { pref = { ...pref, ...patch }; bump(); return true; }, reset() { return true; } };
      };
      try {
        const tm = h.mount(TrialGantt, { data: tgData, targetKey: 'draft:' + dExt, selected: null, selectedSide: 'current', focusRequest: null, onConsumeFocus() {}, onInspect() {}, detailsOpen: false, onToggleDetails() {}, expanded: false, onToggleExpanded() {} });
        await tm.settle();
        assert(h.walk(tm.tree).some(n => n.props && n.props['data-collapsed-group'] === 'external'), 'TrialGantt 空搜索默认折叠外协');
        const input = () => h.walk(tm.tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索试调工序');
        input().props.onChange({ target: { value: 'B-TS' } });
        await tm.settle();
        assert(!h.walk(tm.tree).some(n => n.props && n.props['data-collapsed-group'] === 'external'), 'TrialGantt 搜索从空进非空自动展开外协一次');
        const foldBtn = h.walk(tm.tree).find(n => n.type === 'button' && h.text(n) === '折叠外协');
        assert(foldBtn, 'TrialGantt 展开后渲染「折叠外协」按钮');
        foldBtn.props.onClick(clickEvt());
        await tm.settle();
        assert(h.walk(tm.tree).some(n => n.props && n.props['data-collapsed-group'] === 'external'), 'TrialGantt 搜索非空下点击「折叠外协」生效且不被 effect 覆写');
        input().props.onChange({ target: { value: 'B-TS ' } });
        await tm.settle();
        assert(h.walk(tm.tree).some(n => n.props && n.props['data-collapsed-group'] === 'external'), 'TrialGantt 非空继续输入保持手动折叠');
        tm.unmount();
      } finally {
        TrialViewState.useView = origUseView;
      }
    }

    // 5d) ActualGanttWorkspace：搜索非空下手动点「全部折叠」与单组折叠生效，工具栏按钮文案在「全部折叠」与「全部展开」间双向切换
    {
      const planRef = h.reference(2941);
      const actPayload = {
        meta: { as_of: '2026-10-12T12:00:00', snapshot_ref: 'f'.repeat(32) },
        data: {
          plan: { plan_ref: planRef, display_name: '正式计划', version: 1, is_current_official: true },
          scope: { plan_ref: planRef },
          task_count: 2,
          execution_summary: { complete: 0, reported: 0, pending: 2, average_finish_deviation_minutes: null },
          axis_span: { start: '2026-10-12T00:00:00', end: '2026-10-14T00:00:00' },
          resources: [{ kind: 'machine', ref: mReal, business_code: 'M1', label: '一号车床' }],
          gantt_graph: { state: 'unavailable', reason: 'none', scope: 'full_plan', nodes: [], critical_task_refs: [], critical_edges: [] },
          items: [
            {
              task: { source: 'internal', task_ref: h.reference(2942), operation_ref: h.reference(2943), batch_id: 'B-AS', sequence: 10, process_label: '车削', piece_id: null, quantity: 5, batch_quantity: 5, quantity_reason: null, machine_ref: mReal, operator_ref: null, start: '2026-10-12T08:00:00', end: '2026-10-12T10:00:00', event_kind: 'interval', duration_seconds: 7200, occupies_resources: true },
              execution: { execution_state: 'unreported', known_completed_quantity: 0, remaining_quantity: 5, confirmed_finish: null, completion_basis: null, data_gaps: [], reports: [] },
              deviation: { complete: false, finish_late: false, unclosed: false, finish_deviation_minutes: null },
            },
            {
              task: { source: 'external', task_ref: h.reference(2944), operation_ref: h.reference(2945), batch_id: 'B-AS', sequence: 20, process_label: '外协电镀', piece_id: null, quantity: 5, batch_quantity: 5, quantity_reason: null, machine_ref: null, operator_ref: null, start: '2026-10-12T10:00:00', end: '2026-10-13T10:00:00', event_kind: 'interval', duration_seconds: 86400, occupies_resources: false },
              execution: { execution_state: 'unreported', known_completed_quantity: 0, remaining_quantity: 5, confirmed_finish: null, completion_basis: null, data_gaps: [], reports: [] },
              deviation: { complete: false, finish_late: false, unclosed: false, finish_deviation_minutes: null },
            },
          ],
        },
      };
      const origUseQuery = SessionQuery.useQuery;
      SessionQuery.useQuery = () => ({ result: actPayload, shown: actPayload, loading: false, error: null, status: 'ready', reload() {} });
      try {
        const am = h.mount(ActualGanttWorkspace, { initialContext: { plan_ref: planRef, scope: {} }, onNavigate() {} });
        await am.settle();
        const extToggle = () => {
          const g = h.walk(am.tree).find(n => n.props && n.props['data-resource'] === 'external');
          return g && h.walk(g).find(n => n.type === 'button');
        };
        const searchBox = () => h.walk(am.tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索现场甘特');
        const foldAllBtn = () => h.walk(am.tree).find(n => n.type === 'button' && (n.props['aria-label'] === '全部折叠' || n.props['aria-label'] === '全部展开'));
        assert.strictEqual(extToggle().props['aria-expanded'], false, 'ActualGantt 空搜索默认折叠外协');
        searchBox().props.onChange({ target: { value: 'B-AS' } });
        await am.settle();
        assert.strictEqual(extToggle().props['aria-expanded'], true, 'ActualGantt 搜索从空进非空自动展开外协一次');
        // 搜索非空下点击单组折叠外协
        extToggle().props.onClick(clickEvt());
        await am.settle();
        assert.strictEqual(extToggle().props['aria-expanded'], false, 'ActualGantt 搜索非空下手动点单组折叠外协生效');
        // 搜索非空下点击工具栏「全部折叠」，全部组折叠且按钮切为「全部展开」
        assert.equal(foldAllBtn().props['aria-label'], '全部折叠');
        foldAllBtn().props.onClick(clickEvt());
        await am.settle();
        assert.equal(foldAllBtn().props['aria-label'], '全部展开', 'ActualGantt 搜索非空下点击「全部折叠」后按钮文案切换为「全部展开」');
        assert.strictEqual(extToggle().props['aria-expanded'], false, '全部折叠后外协组保持折叠');
        // 再次点击「全部展开」切回「全部折叠」
        foldAllBtn().props.onClick(clickEvt());
        await am.settle();
        assert.equal(foldAllBtn().props['aria-label'], '全部折叠', 'ActualGantt 点击「全部展开」后按钮文案切回「全部折叠」');
        assert.strictEqual(extToggle().props['aria-expanded'], true, '全部展开后外协组展开');
        // 再次折叠外协 -> 清空搜索保留折叠 -> 再搜索从空进非空恢复自动展开
        extToggle().props.onClick(clickEvt());
        await am.settle();
        searchBox().props.onChange({ target: { value: '' } });
        await am.settle();
        assert.strictEqual(extToggle().props['aria-expanded'], false, 'ActualGantt 清空搜索保留用户折叠状态');
        searchBox().props.onChange({ target: { value: 'B-AS' } });
        await am.settle();
        assert.strictEqual(extToggle().props['aria-expanded'], true, 'ActualGantt 清空后再次从空进非空恢复自动展开资格');
        am.unmount();
      } finally {
        SessionQuery.useQuery = origUseQuery;
      }
    }
  }

  return { stage54b_r3_shard_c: true };
}

async function stage54bR4ShardCContracts(h, assert) {
  const React = h.runtime.React;
  const TrialGantt = h.module('TrialGantt.jsx').default;
  const PlanGantt = h.module('PlanGantt.jsx').default;
  const PlanGanttModel = h.module('PlanGanttModel.js');
  const RunCandidateWorkspace = h.module('RunCandidateWorkspace.jsx').default;
  const RunCandidateGantt = h.module('RunCandidateGantt.jsx').default;
  const RunCandidateModel = h.module('RunCandidateModel.js');
  const RunBaselineControls = h.module('RunBaselineControls.jsx');
  const ActualGanttWorkspace = h.module('ActualGanttWorkspace.jsx').default;
  const GanttGraph = h.module('GanttGraph.js');
  const GanttViewport = h.module('GanttViewport.js');
  const SessionQuery = h.module('shared/session/query.js');
  const TrialViewState = h.module('TrialViewState.js');

  const clickEvt = () => ({ type: 'click', target: {}, currentTarget: {}, preventDefault() {} });
  const pad2 = n => String(n).padStart(2, '0');
  const mkTrialTask = (idx, mRef, origMRef, startIso, endIso, origStartIso, origEndIso, overrides = {}) => ({
    task_ref: h.reference(3200 + idx), row_ref: h.reference(3200 + idx), operation_ref: h.reference(3300 + idx),
    batch_ref: h.reference(3400 + idx), batch_id: 'BR4-' + pad2(idx + 1), part_no: 'PR4-' + pad2(idx + 1), part_name: '件R4-' + (idx + 1),
    sequence: (idx + 1) * 10, process_label: '工序R4-' + (idx + 1), piece_id: null, source: 'internal', quantity: 5, batch_quantity: 5,
    machine_ref: mRef, operator_ref: null, machine_label: 'M1', operator_label: null,
    start: startIso, end: endIso,
    original: { row_ref: h.reference(3500 + idx), machine_ref: origMRef, operator_ref: null, machine_label: 'M1', operator_label: null, start: origStartIso, end: origEndIso },
    occupancy: [], issues: [], locked: false, changed: true,
    ...overrides,
  });

  // 1) 试调甘特板内纵向定位坐标基准统一（非零板顶偏移 boardRect.top = 349，条定位 / 分组定位 / 键盘上下键共用板内相对坐标与真实行高/表头高）
  {
    const m1 = h.reference(3001), d1 = h.reference(3002);
    const t1 = mkTrialTask(0, m1, m1, '2026-10-12T08:00:00', '2026-10-12T09:00:00', '2026-10-12T08:00:00', '2026-10-12T09:00:00');
    const t2 = mkTrialTask(1, m1, m1, '2026-10-12T10:00:00', '2026-10-12T11:00:00', '2026-10-12T10:00:00', '2026-10-12T11:00:00');
    const trialData = {
      draft_ref: d1, scope: {}, task_count: 2, tasks: [t1, t2],
      resources: { machines: [{ ref: m1, business_code: 'M1', label: '一号车床' }], operators: [] },
    };
    const origUseView = TrialViewState.useView;
    let pref = { mode: 'machine', baseline: false, only_changed: false, query: '', result_tab: 'delivery' };
    TrialViewState.useView = () => {
      const [, bump] = React.useReducer(n => n + 1, 0);
      return { value: pref, error: null, pending: false, change(p) { pref = { ...pref, ...p }; bump(); return true; }, reset() { return true; } };
    };
    let setHostState = null;
    try {
      function GeomHost() {
        const [state, setState] = React.useState({ selected: t2.task_ref, focus: null });
        setHostState = setState;
        return React.createElement(TrialGantt, {
          key: 'draft:' + d1, data: trialData, targetKey: 'draft:' + d1,
          selected: state.selected, selectedSide: 'current', focusRequest: state.focus,
          onConsumeFocus: seq => setState(prev => (prev.focus && prev.focus.seq === seq ? { ...prev, focus: null } : prev)),
          onInspect() {}, detailsOpen: false, onToggleDetails() {}, expanded: false, onToggleExpanded() {},
        });
      }
      const gm = h.mount(GeomHost, {});
      await gm.settle();
      const boardNode = h.walk(gm.tree).find(n => n.props && n.props.className === 'tt-board');
      const boardDom = boardNode.dom;
      const BOARD_TOP = 349;
      boardDom.clientHeight = 380;
      boardDom.scrollTop = 0;
      boardDom.getBoundingClientRect = () => ({ left: 0, top: BOARD_TOP, width: 1000, height: 380 });
      const mkEl = (boardLocalTop, height, extras = {}) => ({
        offsetTop: BOARD_TOP + boardLocalTop, // 刻意制造 body 偏移，验证优先走 getBoundingClientRect 差值
        offsetHeight: height,
        getBoundingClientRect: () => ({ left: 0, top: BOARD_TOP + boardLocalTop - boardDom.scrollTop, width: 1000, height }),
        focus() {},
        ...extras,
      });
      const row1El = mkEl(80, 56);
      const row2El = mkEl(600, 56);
      const groupEl = mkEl(480, 28);
      const axisEl = { offsetHeight: 52 };
      const bar1Key = t1.task_ref + ':false:current';
      const bar2Key = t2.task_ref + ':false:current';
      boardDom.querySelector = sel => {
        if (sel === '.tt-corner') return { getBoundingClientRect: () => ({ width: 200 }) };
        if (sel === '.tt-axis') return axisEl;
        if (sel === '[data-trial-bar-key="' + bar1Key + '"]') return { closest: () => row1El, focus() {} };
        if (sel === '[data-trial-bar-key="' + bar2Key + '"]') return { closest: () => row2El, focus() {} };
        if (sel === '[data-trial-group="' + m1 + '"]') return groupEl;
        return null;
      };
      // 1a) 条定位（点工具栏定位按钮）：落在板内 600 - 52 对应坐标，绝不带 349px body 偏移
      const locateBtn = h.walk(gm.tree).find(n => n.type === 'button' && n.props['aria-label'] === '定位选中工序');
      locateBtn.props.onClick(clickEvt());
      await gm.settle();
      const expectedBarTop = GanttViewport.scrollTopForRow({ rowTop: 600 - 52, viewportHeight: 380, headerHeight: 52 });
      assert(Math.abs(boardDom.scrollTop - expectedBarTop) < 0.01, `条定位 scrollTop=${boardDom.scrollTop} 应等于板内基准 ${expectedBarTop}`);
      const barViewportY = 600 - boardDom.scrollTop;
      assert(barViewportY >= 52 && barViewportY + 56 <= 380, `条定位后纵坐标 ${barViewportY} 必须落在可见区内 [52, 324]`);

      // 1b) 分组定位：落在板内 480 - 52 对应坐标，并同步调用 .tt-board.scrollIntoView({ block: 'nearest', inline: 'nearest' })
      boardDom.scrollTop = 0;
      const intoViewCalls = [];
      boardDom.scrollIntoView = opts => intoViewCalls.push(opts);
      setHostState(prev => ({ ...prev, focus: { kind: 'group', targetKey: 'draft:' + d1, mode: 'machine', groupId: m1, seq: 1 } }));
      await gm.settle();
      const expectedGroupTop = GanttViewport.scrollTopForRow({ rowTop: 480 - 52, viewportHeight: 380, headerHeight: 52 });
      assert(Math.abs(boardDom.scrollTop - expectedGroupTop) < 0.01, `分组定位 scrollTop=${boardDom.scrollTop} 应等于板内基准 ${expectedGroupTop}`);
      assert.deepEqual(intoViewCalls, [{ block: 'nearest', inline: 'nearest' }], '分组定位同步调用 board.scrollIntoView({ block: nearest, inline: nearest }) 揭示甘特板');

      // 1c) 键盘上下键：可见行不乱滚，越界行滚入板内，被吸顶表头遮挡行向上滚出
      boardDom.scrollTop = 0;
      const sec = h.walk(gm.tree).find(n => n.type === 'section' && n.props['aria-label'] === '试调甘特');
      const fakeTarget = key => ({ closest: s => s === '[data-trial-bar-key]' ? { getAttribute: () => key } : null });
      sec.props.onKeyDown({ key: 'ArrowDown', target: fakeTarget(bar1Key), preventDefault() {}, defaultPrevented: false });
      await gm.settle();
      assert(Math.abs(boardDom.scrollTop - expectedBarTop) < 0.01, '键盘下移到板外第 2 行按板内坐标滚入视口');
      // 从 scrollTop=438 按 ArrowUp 回到 top=80（位于吸顶表头上方被遮挡）-> 滚回 0
      sec.props.onKeyDown({ key: 'ArrowUp', target: fakeTarget(bar2Key), preventDefault() {}, defaultPrevented: false });
      await gm.settle();
      assert.equal(boardDom.scrollTop, 0, '键盘上移到被吸顶表头遮挡的第 1 行应滚回板顶 0');
      gm.unmount();
    } finally {
      TrialViewState.useView = origUseView;
    }
  }

  // 2) 试调普通筛选按有效总页数夹紧留页（第 2 页筛选留页、缩为 1 页夹紧回第 1 页、切分组轴回第 1 页）+ 折叠文案无「（默认折叠）」
  {
    const m1 = h.reference(3011), d2 = h.reference(3012);
    const tasks = Array.from({ length: 40 }, (_, i) => mkTrialTask(
      10 + i, m1, m1,
      '2026-10-12T08:00:00', '2026-10-12T09:00:00', '2026-10-12T08:00:00', '2026-10-12T09:00:00',
      {
        batch_id: (i < 10 ? 'NARROW-' : 'WIDE-') + pad2(i + 1),
        process_label: 'COMMON-' + pad2(i + 1),
        changed: i < 35,
      }
    ));
    const scopedBatchRefs = tasks.slice(0, 35).map(t => t.batch_ref);
    const pageData = {
      draft_ref: d2, scope: { batch_refs: scopedBatchRefs }, task_count: 40, tasks,
      resources: { machines: [{ ref: m1, business_code: 'M1', label: '一号车床' }], operators: [] },
    };
    const origUseView = TrialViewState.useView;
    let pref = { mode: 'machine', baseline: false, only_changed: false, query: '', result_tab: 'delivery' };
    TrialViewState.useView = () => {
      const [, bump] = React.useReducer(n => n + 1, 0);
      return { value: pref, error: null, pending: false, change(p) { pref = { ...pref, ...p }; bump(); return true; }, reset() { return true; } };
    };
    try {
      const pm = h.mount(TrialGantt, {
        key: 'draft:' + d2, data: pageData, targetKey: 'draft:' + d2,
        selected: null, selectedSide: 'current', focusRequest: null, onConsumeFocus() {}, onInspect() {},
        detailsOpen: false, onToggleDetails() {}, expanded: false, onToggleExpanded() {},
      });
      await pm.settle();
      const pageInfo = () => h.text(h.walk(pm.tree).find(n => n.props && n.props.className === 'wb-pager'));
      const nextBtn = () => h.walk(pm.tree).find(n => n.type === 'button' && n.props['aria-label'] === '甘特下一页');
      nextBtn().props.onClick(clickEvt());
      await pm.settle();
      assert(pageInfo().includes('2 / 2'), '翻到第 2 页：' + pageInfo());
      // 勾选「仅变更」仍有 35 道（2 页）-> 留在第 2 页
      const checkboxByLabel = text => h.walk(pm.tree).find(n => n.type === 'label' && h.text(n).includes(text))
        && h.walk(h.walk(pm.tree).find(n => n.type === 'label' && h.text(n).includes(text))).find(n => n.type === 'input');
      checkboxByLabel('仅变更').props.onChange({ target: { checked: true } });
      await pm.settle();
      assert(pageInfo().includes('2 / 2'), '勾选「仅变更」结果仍有 2 页时保持在第 2 页：' + pageInfo());
      // 取消「原显示范围」仍有 35 道（2 页）-> 留在第 2 页
      checkboxByLabel('原显示范围').props.onChange({ target: { checked: false } });
      await pm.settle();
      assert(pageInfo().includes('2 / 2'), '切换「原显示范围」结果仍有 2 页时保持在第 2 页：' + pageInfo());
      // 搜索 COMMON 仍覆盖 35 道（2 页）-> 留在第 2 页
      const searchBox = () => h.walk(pm.tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索试调工序');
      searchBox().props.onChange({ target: { value: 'COMMON' } });
      await pm.settle();
      assert(pageInfo().includes('2 / 2'), '搜索结果仍有 2 页时保持在第 2 页：' + pageInfo());
      // 收窄搜索到 NARROW（仅 10 道 = 1 页）-> 自动夹紧回第 1 页
      searchBox().props.onChange({ target: { value: 'NARROW' } });
      await pm.settle();
      assert(pageInfo().includes('1 / 1'), '搜索结果缩为 1 页时自动夹紧到第 1 页：' + pageInfo());
      // 清空搜索回到 2 页，留在第 1 页；再翻回第 2 页后切分组轴回第 1 页
      searchBox().props.onChange({ target: { value: '' } });
      await pm.settle();
      assert(pageInfo().includes('1 / 2'), '夹紧后放宽搜索停在第 1 页：' + pageInfo());
      nextBtn().props.onClick(clickEvt());
      await pm.settle();
      assert(pageInfo().includes('2 / 2'), '再次翻到第 2 页');
      const batchTab = h.walk(pm.tree).find(n => n.type === 'button' && h.text(n) === '批次');
      batchTab.props.onClick(clickEvt());
      await pm.settle();
      assert(pageInfo().includes('1 / 2'), '切换分组轴（设备→批次）回到第 1 页：' + pageInfo());
      pm.unmount();
    } finally {
      TrialViewState.useView = origUseView;
    }
  }

  // 3) 候选工作区原安排单一事实源：选中原安排后关对照 / 调范围 / 刷新 / 重置范围 / 仅看变更排除，画布与右抽屉同步清空
  {
    const runRef = h.reference(3021), candRef = h.reference(3022), rcM = h.reference(3023), rcB = h.reference(3024);
    const clock = hStr => '2026-05-11T' + hStr + ':00';
    const rcTask = {
      row_ref: h.reference(3025), operation_ref: h.reference(3026), batch_ref: rcB, batch_label: 'B-WS', part_label: 'P1',
      sequence: 10, process_label: '车削', piece_id: null, source: 'internal', status: 'scheduled',
      start: clock('08:00'), end: clock('10:00'), machine: { ref: rcM, label: 'M1' }, operator: null, supplier: null,
      occupied_segments: [], occupied_machine_refs: [rcM], occupied_operator_refs: [], retention_reason: 'none',
      quantity: 5, batch_quantity: 5, due_date: '2026-05-12', due_state: 'specified', due_issue: null,
      data_gaps: [], execution_at_generation: null, reason: null,
      operation_effort: {
        state: 'standard', allocation_state: 'new', effort_basis: 'runtime_requirement_v1', requirement_role: 'new',
        setup_state: 'charged', setup_standard_hours: 0.5, processing_standard_hours: 0.5, required_standard_hours: 1,
        target_quantity: 5, quantity_basis: 'batch', execution_target_quantity: 5, execution_quantity_basis: 'batch',
        remaining_quantity: 5, evidence_source: null, source: 'internal', data_gaps: [],
        standard: { state: 'standard', setup_standard_hours: 0.5, unit_standard_hours: 0.1, standard_total_hours: 1, target_quantity: 5, remaining_quantity: 5, reason: null },
      },
    };
    const baseSeg = {
      row_ref: h.reference(3027), start: clock('08:00'), end: clock('10:00'), elapsed_hours: 2,
      machine: { ref: rcM, label: 'M1' }, operator: null, source: 'internal', supplier: null,
      effective_processing_hours: null, occupied_machine_refs: [rcM], occupied_operator_refs: [], occupied_segments: [],
    };
    const baseComparison = {
      operation_ref: rcTask.operation_ref, row_ref: rcTask.row_ref, batch_ref: rcB, batch_label: 'B-WS', part_label: 'P1', piece_id: null,
      sequence: 10, process_label: '车削', data_gaps: [], reasons: [], status: 'matched', comparison_available: true,
      delta: { start_hours: 0, end_hours: 0, elapsed_hours: 0, machine_changed: false, operator_changed: false, supplier_changed: false, effective_processing_hours: null },
      candidate: rcTask, baseline_segment: baseSeg,
    };
    const extSupRef = h.reference(3028);
    const extTask = {
      ...rcTask,
      row_ref: h.reference(3029), operation_ref: h.reference(3030),
      sequence: 20, process_label: '外协电镀', source: 'external',
      start: clock('10:00'), end: clock('14:00'),
      machine: null, operator: null, supplier: { ref: extSupRef, label: '外协厂' },
      occupied_machine_refs: [], occupied_operator_refs: [],
    };
    const extBaseSeg = {
      row_ref: h.reference(3031), start: clock('10:00'), end: clock('14:00'), elapsed_hours: 4,
      machine: null, operator: null, source: 'external', supplier: { ref: extSupRef, label: '外协厂' },
      effective_processing_hours: null, occupied_machine_refs: [], occupied_operator_refs: [], occupied_segments: [],
    };
    const extBaseComparison = {
      operation_ref: extTask.operation_ref, row_ref: extTask.row_ref, batch_ref: rcB, batch_label: 'B-WS', part_label: 'P1', piece_id: null,
      sequence: 20, process_label: '外协电镀', data_gaps: [], reasons: [], status: 'matched', comparison_available: true,
      delta: { start_hours: 0, end_hours: 0, elapsed_hours: 0, machine_changed: false, operator_changed: false, supplier_changed: false, effective_processing_hours: null },
      candidate: extTask, baseline_segment: extBaseSeg,
    };
    const mkWsPayload = snapIdx => ({
      meta: { as_of: '2026-05-11T12:00:00', snapshot_ref: String(snapIdx).padStart(32, 'b') },
      warnings: [],
      data: {
        candidate: { candidate_ref: candRef, run_ref: runRef, label: '候选 1', status: 'available' },
        tasks: [rcTask, extTask], unplanned_operations: [], blocked_reasons: [], task_count: 2, candidate_task_count: 2, unplanned_operation_count: 0,
        task_span: { start: clock('08:00'), end: clock('14:00') },
        time_scope: { range_start: null, range_end: null, time_basis: 'factory_local' },
        delivery_risks: { summary: { state: 'not_applicable', batch_count: 0, overdue_count: 0, total_tardiness_hours: 0, closed_out_batch_count: 0, completed_actual_batch_count: 0 }, items: [], issues: [] },
        gantt_graph: { state: 'unavailable', reason: 'test', scope: 'full_candidate', nodes: [], critical_task_refs: [], critical_edges: [] },
        reference: false,
        generation: {
          run_ref: runRef, accepted_at: '2026-05-11T07:00:00', finished_at: '2026-05-11T07:01:00',
          algorithm: {
            mode_label: '标准', strategy_label: '默认', primary_objective: 'min_overdue', target_objectives: ['min_overdue'],
            first_found_seq: 12, representative_objectives: ['min_overdue'],
            origin: { search_objective: 'min_overdue', phase: 'construct', strategy: 'priority_first', dispatch_mode: 'sgs', dispatch_rule: 'slack' },
          },
          input: { start_date: '2026-05-11', end_date: '2026-05-12', search_depth_tier: 'standard', material_strategy: 'strict', ready_check: true, hold_window: null, missing_resource_policy: 'skip', completed_policy: 'keep' },
          baseline: { version: 1, captured_task_count: 1, captured_at: '2026-05-11T07:00:00' },
        },
      },
    });
    const candidateListPayload = { data: { candidates: [], total: 0, page: 1, pages: 1 }, meta: { snapshot_ref: 'c'.repeat(32) } };
    const analysisPayload = {
      meta: { as_of: '2026-05-11T12:00:00', snapshot_ref: 'a'.repeat(32) },
      data: {
        candidate_ref: candRef, run_ref: runRef,
        baseline: { comparison_available: true },
        operations: { changed_operation_refs: [] },
        batches: [], summary: {},
      },
    };
    const baselinePayload = {
      warnings: [],
      data: {
        comparisons: [baseComparison, extBaseComparison],
        generation: { accepted_at: '2026-05-11T07:00:00' },
        baseline: { captured_task_count: 2, reason: null },
        execution_affected_count: 0, data_gaps: [],
      },
    };
    let wsSnap = 1;
    let currentWsPayload = mkWsPayload(wsSnap);
    const origUseQuery = SessionQuery.useQuery;
    const origUseBaseline = RunBaselineControls.useBaseline;
    SessionQuery.useQuery = (fn, deps, opts) => {
      const enabled = !opts || opts.enabled !== false;
      if (!enabled) return { result: null, shown: null, loading: false, error: null, reload() {} };
      if (deps && deps.length === 5) { // workspace read
        const payload = React.useMemo(() => mkWsPayload(++wsSnap), deps);
        currentWsPayload = payload;
        return { result: payload, shown: payload, loading: false, error: null, reload() {} };
      }
      if (deps && deps.length === 3 && typeof deps[2] === 'boolean') { // analysis read
        return { result: analysisPayload, shown: analysisPayload, loading: false, error: null, reload() {} };
      }
      return { result: candidateListPayload, shown: candidateListPayload, loading: false, error: null, reload() {} };
    };
    RunBaselineControls.useBaseline = (data, available) => {
      const [enabled, setEnabled] = React.useState(true);
      const active = enabled && available;
      return {
        retainedResult: baselinePayload, result: active ? baselinePayload : null,
        error: null, busy: false, enabled: active, toggle: setEnabled, retry() {},
      };
    };
    const RunCandidateAnalysis = h.module('RunCandidateAnalysis.jsx');
    const origOverview = RunCandidateAnalysis.Overview;
    RunCandidateAnalysis.Overview = () => null;
    try {
      const wsMount = h.mount(RunCandidateWorkspace, {
        view: 'gantt',
        initialContext: { run_ref: runRef, candidate_ref: candRef },
        onNavigate() {},
        renderAdoption: () => null,
        renderTrial: () => null,
        navigation: null,
        runHistoryReturn: { view: 'analysis', context: {} },
      });
      await wsMount.settle();
      const selectBaselineViaCanvas = async () => {
        const bCanvas = h.walk(wsMount.tree).find(n => n.type === 'canvas' && n.props['data-baseline-lane']);
        assert(bCanvas, '显示原安排叠层画布');
        bCanvas.props.onKeyDown({ key: 'Enter', preventDefault() {} });
        await wsMount.settle();
      };
      const hasBaselineDrawer = () => {
        const panel = h.walk(wsMount.tree).find(n => n.props && n.props.id === 'candidate-gantt-detail');
        return Boolean(panel && h.text(panel).includes('原安排'));
      };
      const hasBaselineCanvas = () => h.walk(wsMount.tree).some(n => n.type === 'canvas' && n.props['data-baseline-lane']);
      // 3a) 选中原安排 -> 右抽屉展示原安排；关闭「显示原安排」-> 同一次 React commit 画布与右抽屉同步清空
      await selectBaselineViaCanvas();
      assert(hasBaselineDrawer(), '选中原安排条后右抽屉展示原安排详情');
      const baselineToggle = () => h.walk(wsMount.tree).find(n => n.type === 'label' && h.text(n).includes('显示原安排'))
        && h.walk(h.walk(wsMount.tree).find(n => n.type === 'label' && h.text(n).includes('显示原安排'))).find(n => n.type === 'input');
      baselineToggle().props.onChange({ target: { checked: false } });
      wsMount.update();
      assert(!hasBaselineCanvas() && !hasBaselineDrawer(), '关闭「显示原安排」在同一次 React commit 中同步收起画布与右抽屉');
      await wsMount.settle();
      assert(!hasBaselineDrawer(), '关闭「显示原安排」settle 后右抽屉保持清空');

      // 3b) 重新打开并选中原安排 -> 点击「刷新候选方案」-> 同一次 React commit 同步清空
      baselineToggle().props.onChange({ target: { checked: true } });
      await wsMount.settle();
      await selectBaselineViaCanvas();
      assert(hasBaselineDrawer(), '重选原安排后右抽屉恢复');
      const refreshBtn = h.walk(wsMount.tree).find(n => n.type === 'button' && n.props['aria-label'] === '刷新候选方案');
      refreshBtn.props.onClick(clickEvt());
      wsMount.update();
      assert(!hasBaselineDrawer(), '点击「刷新候选方案」在同一次 React commit 中同步清空右抽屉');
      await wsMount.settle();
      assert(!hasBaselineDrawer(), '点击「刷新候选方案」后右抽屉原安排详情同步清空');

      // 3c) 再选原安排 -> 应用读取范围 -> 同一次 React commit 同步清空
      await selectBaselineViaCanvas();
      assert(hasBaselineDrawer(), '应用范围前右抽屉有原安排详情');
      const rangeToggle = h.walk(wsMount.tree).find(n => n.type === 'button' && h.text(n).includes('读取范围'));
      rangeToggle.props.onClick(clickEvt());
      await wsMount.settle();
      const startInput = h.walk(wsMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '候选读取开始');
      startInput.props.onChange({ target: { value: '2026-05-11 08:00' } });
      await wsMount.settle();
      const endInput = h.walk(wsMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '候选读取结束');
      endInput.props.onChange({ target: { value: '2026-05-11 10:00' } });
      await wsMount.settle();
      const rangeForm = h.walk(wsMount.tree).find(n => n.type === 'form' && n.props.className === 'rc-range');
      rangeForm.props.onSubmit({ preventDefault() {} });
      wsMount.update();
      assert(!hasBaselineDrawer(), '调整读取范围在同一次 React commit 中同步清空右抽屉');
      await wsMount.settle();
      assert(!hasBaselineDrawer(), '调整读取范围后右抽屉原安排详情同步清空');

      // 3d) 再选原安排 -> 点击「完整候选」（resetScope）-> 同一次 React commit 同步清空
      await selectBaselineViaCanvas();
      assert(hasBaselineDrawer(), '重置范围前右抽屉有原安排详情');
      const resetBtn = h.walk(wsMount.tree).find(n => n.type === 'button' && h.text(n).includes('完整候选'));
      resetBtn.props.onClick(clickEvt());
      wsMount.update();
      assert(!hasBaselineDrawer(), '点击「完整候选」在同一次 React commit 中同步清空右抽屉');
      await wsMount.settle();
      assert(!hasBaselineDrawer(), '点击「完整候选」重置范围后右抽屉原安排详情同步清空');

      // 3e) 再选未变更原安排 -> 勾选「只看有变化的工序」-> 同一次 React commit 画布与右抽屉同步清空
      await selectBaselineViaCanvas();
      assert(hasBaselineDrawer(), '开启仅看变化前右抽屉有原安排详情');
      const changedBox = () => h.walk(wsMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '只看有变化的工序');
      changedBox().props.onChange({ target: { checked: true } });
      wsMount.update();
      assert(!hasBaselineCanvas() && !hasBaselineDrawer(), '勾选「只看有变化的工序」在同一次 React commit 中同步收起画布与右抽屉');
      await wsMount.settle();
      assert(!hasBaselineDrawer(), '勾选「只看有变化的工序」排除未变更原安排后右抽屉同步清空');

      // 3f) 外协原安排在临时搜索词排除再搜回时保留选中与手动折叠；但在搜索隐藏期间勾选「只看有变化的工序」排除未变更项仍单次 commit 立即清空
      changedBox().props.onChange({ target: { checked: false } });
      await wsMount.settle();
      const searchInput = () => h.walk(wsMount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索候选工序');
      const isExtCollapsed = () => h.walk(wsMount.tree).some(n => n.props && n.props['data-gantt-row-kind'] === 'collapsed' && n.props['data-gantt-group'] === 'external');
      const locateBtn = () => h.walk(wsMount.tree).find(n => n.type === 'button' && n.props['aria-label'] === '定位选中候选任务');
      const drawerHasExtBaseline = () => {
        const panel = h.walk(wsMount.tree).find(n => n.props && n.props.id === 'candidate-gantt-detail');
        return Boolean(panel && h.text(panel).includes('原安排') && h.text(panel).includes('外协电镀'));
      };
      // 进入搜索态展开外协 -> 选中外协原安排 -> 手动折叠外协
      searchInput().props.onChange({ target: { value: 'B-WS' } });
      await wsMount.settle();
      assert(!isExtCollapsed(), '搜索从空进非空展开外协以选中外协原安排');
      const extBaseCanvas = () => h.walk(wsMount.tree).find(n => n.type === 'canvas' && n.props['data-baseline-lane'] && String(n.props['data-candidate-lane-key']).startsWith('baseline:external:'));
      assert(extBaseCanvas(), '外协原安排叠层画布可见');
      extBaseCanvas().props.onKeyDown({ key: 'Enter', preventDefault() {} });
      await wsMount.settle();
      assert(drawerHasExtBaseline(), '选中外协原安排后右抽屉展示该外协原安排');
      assert.strictEqual(extBaseCanvas().props['data-active-bar'], 'baseline:' + extBaseSeg.row_ref, '外协原安排画布 pick 命中该条');
      const foldExtBtn = h.walk(wsMount.tree).find(n => n.type === 'button' && n.props['aria-label'] && n.props['aria-label'].startsWith('折叠 '));
      assert(foldExtBtn, '存在手动折叠外协按钮');
      foldExtBtn.props.onClick(clickEvt());
      await wsMount.settle();
      assert(isExtCollapsed(), '选中外协原安排后手动折叠外协生效');
      assert(drawerHasExtBaseline(), '手动折叠外协不销毁外协原安排选中');
      // 输入不匹配搜索词暂时排除外协原安排 -> 画布隐藏 chosen 但不销毁 baselineSelected / 右抽屉
      searchInput().props.onChange({ target: { value: '车削' } });
      await wsMount.settle();
      assert(drawerHasExtBaseline(), '临时搜索词排除外协原安排时右抽屉保留原安排选中');
      assert(locateBtn().props.disabled, '被搜索词临时排除时画布 chosen 隐藏且定位按钮禁用');
      // 改回匹配词搜回外协原安排 -> pick / 右抽屉仍在且外协组保持手动折叠不被重开
      searchInput().props.onChange({ target: { value: 'B-WS' } });
      await wsMount.settle();
      assert(isExtCollapsed(), '搜回外协原安排后外协组保持手动折叠不被重开');
      assert(drawerHasExtBaseline(), '搜回外协原安排后右抽屉仍为该外协原安排');
      assert(!locateBtn().props.disabled, '搜回外协原安排后 pick 恢复且定位按钮重新可点');
      const activeBaselineRow = h.walk(wsMount.tree).find(n => n.props && n.props['data-baseline-operation'] === extTask.operation_ref && n.props['aria-current'] === 'true');
      assert(activeBaselineRow, '搜回外协原安排后对照列表 aria-current 恢复选中该外协原安排');
      // 显式点定位展开外协后确认画布 pick 仍指向该外协原安排，再手动折回
      locateBtn().props.onClick(clickEvt());
      await wsMount.settle();
      assert(!isExtCollapsed(), '点定位显式展开外协组');
      assert.strictEqual(extBaseCanvas().props['data-active-bar'], 'baseline:' + extBaseSeg.row_ref, '展开后画布 pick 仍精确指向该外协原安排');
      h.walk(wsMount.tree).find(n => n.type === 'button' && n.props['aria-label'] && n.props['aria-label'].startsWith('折叠 ')).props.onClick(clickEvt());
      await wsMount.settle();
      assert(isExtCollapsed(), '再次手动折叠外协');
      // 临时被搜索词隐藏期间勾选「只看有变化的工序」排除未变更项 -> 单次 React commit 立即清空 baselineSelected 与右抽屉
      searchInput().props.onChange({ target: { value: '车削' } });
      await wsMount.settle();
      assert(drawerHasExtBaseline(), '再次被搜索词隐藏时右抽屉仍在');
      changedBox().props.onChange({ target: { checked: true } });
      wsMount.update();
      assert(!hasBaselineDrawer(), '被搜索词隐藏期间勾选「只看有变化的工序」在同一次 React commit 立即清空右抽屉');
      await wsMount.settle();
      changedBox().props.onChange({ target: { checked: false } });
      searchInput().props.onChange({ target: { value: '' } });
      await wsMount.settle();
      assert(!hasBaselineDrawer(), '取消「只看有变化的工序」并清空搜索后原安排选中不会复活');

      // 3g) R5-A6a 回归 ①：changedOnly 开启 + 外协组折叠时，从下方任务表点击未变化外协工序「详情」，父层一步解除 changedOnly、展开外协并滚到目标坐标
      assert(isExtCollapsed(), '3g 前外协组处于折叠状态');
      changedBox().props.onChange({ target: { checked: true } });
      await wsMount.settle();
      assert.strictEqual(changedBox().props.checked, true, '已开启「只看有变化的工序」');
      const ganttScrollDom = h.walk(wsMount.tree).find(n => n.props && n.props['data-candidate-gantt-scroll']).dom;
      ganttScrollDom.clientHeight = 40;
      ganttScrollDom.scrollTop = 0;
      const extTaskListBtn = h.walk(wsMount.tree).find(n => n.type === 'button' && n.props['aria-label'] && n.props['aria-label'].includes('外协电镀'));
      assert(extTaskListBtn, '下方任务表存在未变化的外协电镀「详情」按钮');
      extTaskListBtn.props.onClick(clickEvt());
      wsMount.update();
      assert.strictEqual(changedBox().props.checked, false, '父层定位动作同一次提交直接解除 changedOnly');
      await wsMount.settle();
      assert(!isExtCollapsed(), '定位未变化外协条后展开所属 external 折叠组');
      assert(ganttScrollDom.scrollTop > 0, '展开外协组后纵向滚到目标外协条坐标（scrollTop=' + ganttScrollDom.scrollTop + '）');
      wsMount.unmount();

      // 3h) R5-A6a 回归 ②：显式时间窗下候选外协入窗而原安排外协在窗外，外协组折叠时点击原安排对照表窗外原安排行，只打开右抽屉、绝不误展开外协组
      const outOfWindowExtSeg = {
        ...extBaseSeg,
        row_ref: h.reference(3039),
        start: '2026-05-09T08:00:00',
        end: '2026-05-09T12:00:00',
      };
      const outOfWindowBaselinePayload = {
        warnings: [],
        data: {
          comparisons: [
            baseComparison,
            { ...extBaseComparison, baseline_segment: outOfWindowExtSeg },
          ],
          generation: { accepted_at: '2026-05-11T07:00:00' },
          baseline: { captured_task_count: 2, reason: null },
          execution_affected_count: 0, data_gaps: [],
        },
      };
      const scopedWsPayload = mkWsPayload(++wsSnap);
      scopedWsPayload.data.time_scope = { range_start: clock('08:00'), range_end: clock('14:00'), time_basis: 'factory_local' };
      SessionQuery.useQuery = (fn, deps, opts) => {
        const enabled = !opts || opts.enabled !== false;
        if (!enabled) return { result: null, shown: null, loading: false, error: null, reload() {} };
        if (deps && deps.length === 5) return { result: scopedWsPayload, shown: scopedWsPayload, loading: false, error: null, reload() {} };
        if (deps && deps.length === 3 && typeof deps[2] === 'boolean') return { result: analysisPayload, shown: analysisPayload, loading: false, error: null, reload() {} };
        return { result: candidateListPayload, shown: candidateListPayload, loading: false, error: null, reload() {} };
      };
      RunBaselineControls.useBaseline = (data, available) => {
        const [enabled, setEnabled] = React.useState(true);
        const active = enabled && available;
        return {
          retainedResult: outOfWindowBaselinePayload, result: active ? outOfWindowBaselinePayload : null,
          error: null, busy: false, enabled: active, toggle: setEnabled, retry() {},
        };
      };
      const oowMount = h.mount(RunCandidateWorkspace, {
        view: 'gantt',
        initialContext: { run_ref: runRef, candidate_ref: candRef, range_start: clock('08:00'), range_end: clock('14:00') },
        onNavigate() {},
        renderAdoption: () => null,
        renderTrial: () => null,
        navigation: null,
        runHistoryReturn: { view: 'analysis', context: {} },
      });
      await oowMount.settle();
      const oowExtCollapsed = () => h.walk(oowMount.tree).some(n => n.props && n.props['data-gantt-row-kind'] === 'collapsed' && n.props['data-gantt-group'] === 'external');
      assert(oowExtCollapsed(), '显式时间窗下候选外协组默认处于折叠态');
      const rbPanel = h.walk(oowMount.tree).find(n => n.type === 'details' && n.props.className === 'rb-panel');
      rbPanel.props.onToggle({ currentTarget: { open: true } });
      await oowMount.settle();
      const oowRow = h.walk(oowMount.tree).find(n => n.props && n.props['data-baseline-operation'] === extTask.operation_ref);
      assert(oowRow, '原安排对照表列出候选入窗、原安排窗外的外协行');
      h.walk(oowRow).find(n => n.type === 'button').props.onClick(clickEvt());
      await oowMount.settle();
      const oowDrawer = h.walk(oowMount.tree).find(n => n.props && n.props.id === 'candidate-gantt-detail');
      assert(oowDrawer && h.text(oowDrawer).includes('原安排详情') && h.text(oowDrawer).includes('外协电镀'), '点击窗外原安排对照行正常打开右侧原安排详情抽屉');
      assert(oowExtCollapsed(), '窗外原安排在当前时间窗画布无条，绝不误展开候选侧已折叠的 external 外协组');
      oowMount.unmount();
    } finally {
      RunCandidateAnalysis.Overview = origOverview;
      SessionQuery.useQuery = origUseQuery;
      RunBaselineControls.useBaseline = origUseBaseline;
    }
  }

  // 4) 四图外协折叠「状态 × 事件」统一状态机：
  //    选中外协后手动折叠 -> 刷新 / 搜索排除再搜回 / 设备→批次→人员/设备 / 调整读取范围均保持折叠；
  //    显式点「定位」/ L 键展开并滚动到位；切换新查看对象重置为新对象默认。
  {
    const mReal = h.reference(3051);

    // 4a) PlanGantt
    {
      const oReal = h.reference(3050);
      const mkPlanData = (planRef) => {
        const d = h.fixture([['车削加工', '2026-10-12T08:00:00', '2026-10-12T10:00:00']]);
        d.plan = { ...d.plan, plan_ref: planRef };
        d.tasks[0] = { ...d.tasks[0], operator_ref: oReal, operator_label: 'O1' };
        d.tasks.push({
          ...d.tasks[0], task_ref: h.reference(3052), operation_ref: h.reference(3053),
          batch_id: 'B-PEXT', process_label: '外协热处理', source: 'external',
          machine_ref: null, operator_ref: null, machine_label: null, operator_label: null,
        });
        return d;
      };
      const planRef1 = h.reference(3054), planRef2 = h.reference(3055);
      const pData1 = mkPlanData(planRef1), pData1Refreshed = mkPlanData(planRef1), pData2 = mkPlanData(planRef2);
      const extTask = pData1.tasks[1];
      let setState = null;
      function PlanFoldHost() {
        const [st, setSt] = React.useState({ data: pData1, mode: 'machine', query: '', selected: { task: extTask, before: false, segIndex: null } });
        setState = setSt;
        const prep = React.useMemo(() => h.prepare(PlanGanttModel, st.data), [st.data]);
        const graph = React.useMemo(() => GanttGraph.create(st.data.gantt_graph), [st.data]);
        return React.createElement(PlanGantt, {
          key: st.data.plan.plan_ref,
          data: st.data, prepared: prep, graph, asOf: '2026-10-12T09:00:00',
          selected: st.selected, onSelect: (task, before = false, locate = false, segIndex = null) => setSt(p => ({ ...p, selected: task ? { task, before, segIndex, ...(locate ? { locate: true } : {}) } : null })),
          query: st.query, onQuery: query => setSt(p => ({ ...p, query })),
          mode: st.mode, onModeChange: mode => setSt(p => ({ ...p, mode })),
          initialBaseline: false, baselineSlice: h.slice(), graphSlice: h.slice(),
        });
      }
      const pm = h.mount(PlanFoldHost, {});
      await pm.settle();
      const isCollapsed = () => h.walk(pm.tree).some(n => n.props && n.props['data-gantt-row-kind'] === 'collapsed' && n.props['data-gantt-group'] === 'external');
      assert(isCollapsed(), 'PlanGantt 选中外协不靠被动 useEffect 强行展开默认折叠的外协组');
      // 显式展开 -> 手动折叠外协
      h.walk(pm.tree).find(n => n.props && n.props['data-gantt-group'] === 'external').children[1].props.onClick(clickEvt());
      await pm.settle();
      assert(!isCollapsed(), 'PlanGantt 手动展开外协');
      h.walk(pm.tree).find(n => n.type === 'button' && n.props['aria-label'] && n.props['aria-label'].startsWith('折叠 ')).props.onClick(clickEvt());
      await pm.settle();
      assert(isCollapsed(), 'PlanGantt 选中外协后手动折叠外协立即生效');
      // 原地刷新（同 plan_ref 新数据）-> 保持折叠
      setState(p => ({ ...p, data: pData1Refreshed }));
      await pm.settle();
      assert(isCollapsed(), 'PlanGantt 原地刷新保持外协手动折叠');
      // 搜索非空下手动折叠 -> 收窄暂时排除外协 -> 放宽搜回 -> 清空搜索，全程保持折叠
      setState(p => ({ ...p, query: 'B' }));
      await pm.settle();
      h.walk(pm.tree).find(n => n.type === 'button' && n.props['aria-label'] && n.props['aria-label'].startsWith('折叠 ')).props.onClick(clickEvt());
      await pm.settle();
      assert(isCollapsed(), 'PlanGantt 搜索态下手动折叠外协生效');
      setState(p => ({ ...p, query: '车削' }));
      await pm.settle();
      setState(p => ({ ...p, query: 'B' }));
      await pm.settle();
      assert(isCollapsed(), 'PlanGantt 搜索暂时排除外协再放宽搜回仍保持手动折叠');
      setState(p => ({ ...p, query: '' }));
      await pm.settle();
      assert(isCollapsed(), 'PlanGantt 清空搜索仍保持手动折叠');
      // 切换模式：machine -> batch -> operator -> machine -> 保持外协折叠
      setState(p => ({ ...p, mode: 'batch' }));
      await pm.settle();
      assert(!isCollapsed(), 'PlanGantt 批次轴暂停折叠外协');
      setState(p => ({ ...p, mode: 'operator' }));
      await pm.settle();
      assert(isCollapsed(), 'PlanGantt 切回人员轴恢复外协手动折叠');
      setState(p => ({ ...p, mode: 'machine' }));
      await pm.settle();
      assert(isCollapsed(), 'PlanGantt 切回设备轴保持外协手动折叠');
      // 显式点工具栏「定位选中任务」按钮（未禁用）-> 立即展开外协并滚到位
      const pLocateBtn = h.walk(pm.tree).find(n => n.type === 'button' && n.props['aria-label'] === '定位选中任务');
      assert(pLocateBtn && !pLocateBtn.props.disabled, 'PlanGantt 折叠外协后「定位选中任务」仍可点');
      pLocateBtn.props.onClick(clickEvt());
      await pm.settle();
      assert(!isCollapsed(), 'PlanGantt 点「定位选中任务」展开外协并定位');
      // 切换新查看对象 planRef2 + 非空搜索 -> 重置为新对象默认（搜索非空展开，空搜索折叠）
      setState(p => ({ ...p, data: pData2, query: '' }));
      await pm.settle();
      assert(isCollapsed(), 'PlanGantt 切换新 plan_ref 重置为默认折叠');
      pm.unmount();
    }

    // 4b) RunCandidateGantt
    {
      const rcB = h.reference(3061), cand1 = h.reference(3062), cand2 = h.reference(3063), oReal = h.reference(3069);
      const mkCandData = cRef => ({
        candidate: { candidate_ref: cRef, label: '候选' },
        tasks: [
          { row_ref: h.reference(3064), operation_ref: h.reference(3065), batch_ref: rcB, batch_label: 'B-CEXT', part_label: 'P1', sequence: 10, process_label: '车削', piece_id: null, source: 'internal', status: 'scheduled', start: '2026-10-12T08:00:00', end: '2026-10-12T10:00:00', machine: { ref: mReal, label: 'M1' }, operator: { ref: oReal, label: 'O1' }, supplier: null, occupied_segments: [], occupied_machine_refs: [mReal], occupied_operator_refs: [oReal], retention_reason: 'none', quantity: 5, batch_quantity: 5, data_gaps: [], execution_at_generation: {}, reason: null },
          { row_ref: h.reference(3066), operation_ref: h.reference(3067), batch_ref: rcB, batch_label: 'B-CEXT', part_label: 'P1', sequence: 20, process_label: '外协电镀', piece_id: null, source: 'external', status: 'scheduled', start: '2026-10-12T10:00:00', end: '2026-10-12T14:00:00', machine: null, operator: null, supplier: { ref: h.reference(3068), label: '外协厂' }, occupied_segments: [], occupied_machine_refs: [], occupied_operator_refs: [], retention_reason: 'none', quantity: 5, batch_quantity: 5, data_gaps: [], execution_at_generation: {}, reason: null },
        ],
        unplanned_operations: [], task_span: { start: '2026-10-12T08:00:00', end: '2026-10-12T14:00:00' },
        time_scope: { range_start: null, range_end: null },
        delivery_risks: { summary: { closed_out_batch_count: 0, completed_actual_batch_count: 0 }, items: [] },
        gantt_graph: { state: 'unavailable', reason: 'test', nodes: [], critical_task_refs: [], critical_edges: [] }, reference: false,
      });
      const d1 = mkCandData(cand1), d1Refresh = mkCandData(cand1), d2 = mkCandData(cand2);
      let setSt = null;
      const emptyBaseline = { enabled: false, result: null, retainedResult: null, error: null, busy: false, toggle() {}, retry() {} };
      function CandFoldHost() {
        const [st, setState] = React.useState({ data: d1, query: '', selected: d1.tasks[1], locateRequest: null });
        const seqRef = React.useRef(0);
        setSt = setState;
        const prep = React.useMemo(() => h.prepare(RunCandidateModel, st.data), [st.data]);
        return React.createElement(RunCandidateGantt, {
          key: st.data.candidate.candidate_ref,
          data: st.data, prepared: prep, canCompare: false, changedOps: new Set(), baseline: emptyBaseline, changedOnly: false, onChangedOnlyChange() {}, query: st.query, onQuery: query => setState(p => ({ ...p, query })),
          selected: st.selected, selectedSegment: null, baselineSelected: null, locateRequest: st.locateRequest,
          onConsumeLocate: seq => setState(p => (p.locateRequest && p.locateRequest.seq === seq ? { ...p, locateRequest: null } : p)),
          onLocateCandidate: (rowRef, segIndex) => { seqRef.current += 1; setState(p => ({ ...p, locateRequest: { side: 'candidate', rowRef, segIndex, revealPage: true, crossPage: false, seq: seqRef.current } })); },
          onSelect: task => setState(p => ({ ...p, selected: task })), onBaselineSelect() {}, expanded: false, onToggleExpanded() {}, subject: '候选',
        });
      }
      const cm = h.mount(CandFoldHost, {});
      await cm.settle();
      const isCollapsed = () => h.walk(cm.tree).some(n => n.props && n.props['data-gantt-row-kind'] === 'collapsed' && n.props['data-gantt-group'] === 'external');
      assert(isCollapsed(), 'RunCandidateGantt 选中外协后不靠被动 effect 强行展开');
      // 手动展开 -> 手动折叠
      h.walk(cm.tree).find(n => n.props && n.props['data-gantt-group'] === 'external').children[1].props.onClick(clickEvt());
      await cm.settle();
      h.walk(cm.tree).find(n => n.type === 'button' && n.props['aria-label'] && n.props['aria-label'].startsWith('折叠 ')).props.onClick(clickEvt());
      await cm.settle();
      assert(isCollapsed(), 'RunCandidateGantt 选中外协下手动折叠生效');
      // 原地刷新保持折叠
      setSt(p => ({ ...p, data: d1Refresh }));
      await cm.settle();
      assert(isCollapsed(), 'RunCandidateGantt 原地刷新保持手动折叠');
      // 搜索非空下手动折叠 -> 收窄暂时排除外协 -> 放宽搜回 -> 清空搜索，全程保持折叠
      setSt(p => ({ ...p, query: 'B-CEXT' }));
      await cm.settle();
      h.walk(cm.tree).find(n => n.type === 'button' && n.props['aria-label'] && n.props['aria-label'].startsWith('折叠 ')).props.onClick(clickEvt());
      await cm.settle();
      assert(isCollapsed(), 'RunCandidateGantt 搜索态下手动折叠外协生效');
      setSt(p => ({ ...p, query: '车削' }));
      await cm.settle();
      setSt(p => ({ ...p, query: 'B-CEXT' }));
      await cm.settle();
      assert(isCollapsed(), 'RunCandidateGantt 搜索暂时排除外协再放宽搜回保持手动折叠');
      setSt(p => ({ ...p, query: '' }));
      await cm.settle();
      assert(isCollapsed(), 'RunCandidateGantt 清空搜索仍保持手动折叠');
      // 切到批次 -> 切到人员 -> 保持外协折叠
      h.walk(cm.tree).find(n => n.type === 'button' && h.text(n) === '批次').props.onClick(clickEvt());
      await cm.settle();
      assert(!isCollapsed(), 'RunCandidateGantt 批次轴暂停折叠外协');
      h.walk(cm.tree).find(n => n.type === 'button' && h.text(n) === '人员').props.onClick(clickEvt());
      await cm.settle();
      assert(isCollapsed(), 'RunCandidateGantt 切到人员轴恢复外协手动折叠');
      // 按 L 键显式定位 -> 展开外协
      const cLocateBtn = h.walk(cm.tree).find(n => n.type === 'button' && n.props['aria-label'] === '定位选中候选任务');
      assert(cLocateBtn && !cLocateBtn.props.disabled, 'RunCandidateGantt 外协折叠时定位按钮仍可点');
      h.walk(cm.tree).find(n => n.type === 'section' && n.props['aria-label'] === '候选甘特图').props.onKeyDown({ key: 'l', target: { closest: () => null }, preventDefault() {}, defaultPrevented: false });
      await cm.settle();
      assert(!isCollapsed(), 'RunCandidateGantt 按 L 键显式定位展开外协');
      // 切换新 candidate_ref -> 重置回默认折叠
      setSt(p => ({ ...p, data: d2, query: '' }));
      await cm.settle();
      assert(isCollapsed(), 'RunCandidateGantt 切换新 candidate_ref 重置默认折叠');
      cm.unmount();
    }

    // 4c) TrialGantt
    {
      const dExt = h.reference(3071);
      const tInt = mkTrialTask(70, mReal, mReal, '2026-10-12T08:00:00', '2026-10-12T10:00:00', '2026-10-12T08:00:00', '2026-10-12T10:00:00', { batch_id: 'B-TEXT', process_label: '车削' });
      const tExt = mkTrialTask(71, null, null, '2026-10-12T10:00:00', '2026-10-12T14:00:00', '2026-10-12T10:00:00', '2026-10-12T14:00:00', { batch_id: 'B-TEXT', process_label: '外协热处理', source: 'external', machine_label: null, original: { row_ref: h.reference(3072), machine_ref: null, operator_ref: null, machine_label: null, operator_label: null, start: '2026-10-12T10:00:00', end: '2026-10-12T14:00:00' } });
      const tgData = { draft_ref: dExt, scope: {}, task_count: 2, tasks: [tInt, tExt], resources: { machines: [{ ref: mReal, business_code: 'M1', label: '一号车床' }], operators: [] } };
      const origUseView = TrialViewState.useView;
      let pref = { mode: 'machine', baseline: false, only_changed: false, query: '', result_tab: 'delivery' };
      TrialViewState.useView = () => {
        const [, bump] = React.useReducer(n => n + 1, 0);
        return { value: pref, error: null, pending: false, change(p) { pref = { ...pref, ...p }; bump(); return true; }, reset() { return true; } };
      };
      try {
        const tm = h.mount(TrialGantt, {
          key: 'draft:' + dExt, data: tgData, targetKey: 'draft:' + dExt,
          selected: tExt.task_ref, selectedSide: 'current', focusRequest: null, onConsumeFocus() {}, onInspect() {},
          detailsOpen: false, onToggleDetails() {}, expanded: false, onToggleExpanded() {},
        });
        await tm.settle();
        const collapsedBanner = () => h.walk(tm.tree).find(n => n.props && n.props['data-collapsed-group'] === 'external');
        assert(collapsedBanner(), 'TrialGantt 选中外协不靠被动 effect 强行展开');
        assert(!h.text(collapsedBanner()).includes('默认折叠'), 'TrialGantt 折叠横幅文案不含失真的「默认折叠」：' + h.text(collapsedBanner()));
        // 展开 -> 手动折叠 -> 切批次再切人员仍保持折叠 -> 点「定位」展开
        h.walk(collapsedBanner()).find(n => n.type === 'button').props.onClick(clickEvt());
        await tm.settle();
        h.walk(tm.tree).find(n => n.type === 'button' && h.text(n) === '折叠外协').props.onClick(clickEvt());
        await tm.settle();
        assert(collapsedBanner(), 'TrialGantt 选中外协下手动折叠生效');
        h.walk(tm.tree).find(n => n.type === 'button' && h.text(n) === '批次').props.onClick(clickEvt());
        await tm.settle();
        assert(!collapsedBanner(), 'TrialGantt 批次轴暂停折叠外协');
        h.walk(tm.tree).find(n => n.type === 'button' && h.text(n) === '人员').props.onClick(clickEvt());
        await tm.settle();
        assert(collapsedBanner(), 'TrialGantt 切回人员轴保留用户外协折叠偏好');
        h.walk(tm.tree).find(n => n.type === 'button' && n.props['aria-label'] === '定位选中工序').props.onClick(clickEvt());
        await tm.settle();
        assert(!collapsedBanner(), 'TrialGantt 点「定位」显式展开外协并定位');
        tm.unmount();
      } finally {
        TrialViewState.useView = origUseView;
      }
    }

    // 4d) ActualGanttWorkspace
    {
      const planRef1 = h.reference(3081), tIntRef = h.reference(3082), tExtRef = h.reference(3083), rExtRef = h.reference(3084);
      const mkActPayload = (planRef, isCurrent = true) => ({
        meta: { as_of: '2026-10-14T16:00:00', snapshot_ref: 'g'.repeat(32) },
        data: {
          plan: { plan_ref: planRef, display_name: '正式计划', version: isCurrent ? 2 : 1, is_current_official: isCurrent },
          scope: { plan_ref: planRef },
          task_count: 2,
          execution_summary: { complete: 0, reported: 1, pending: 1, average_finish_deviation_minutes: null },
          axis_span: { start: '2026-10-12T00:00:00', end: '2026-10-15T00:00:00' },
          resources: [{ kind: 'machine', ref: mReal, business_code: 'M1', label: '一号车床' }],
          gantt_graph: { state: 'unavailable', reason: 'none', scope: 'full_plan', nodes: [], critical_task_refs: [], critical_edges: [] },
          items: [
            {
              task: { source: 'internal', task_ref: tIntRef, operation_ref: h.reference(3085), batch_id: 'B-AEXT', sequence: 10, process_label: '车削', piece_id: null, quantity: 5, batch_quantity: 5, quantity_reason: null, machine_ref: mReal, operator_ref: null, start: '2026-10-12T08:00:00', end: '2026-10-12T10:00:00', event_kind: 'interval', duration_seconds: 7200, occupies_resources: true },
              execution: { execution_state: 'unreported', known_completed_quantity: 0, remaining_quantity: 5, confirmed_finish: null, completion_basis: null, data_gaps: [], reports: [] },
              deviation: { complete: false, finish_late: false, unclosed: false, finish_deviation_minutes: null },
            },
            {
              task: { source: 'external', task_ref: tExtRef, operation_ref: h.reference(3086), batch_id: 'B-AEXT', sequence: 20, process_label: '外协电镀', piece_id: null, quantity: 5, batch_quantity: 5, quantity_reason: null, machine_ref: null, operator_ref: null, start: '2026-10-13T08:00:00', end: '2026-10-14T08:00:00', event_kind: 'interval', duration_seconds: 86400, occupies_resources: false },
              execution: {
                execution_state: 'partial', known_completed_quantity: 2, remaining_quantity: 3, confirmed_finish: null, completion_basis: null, data_gaps: [],
                reports: [{ report_ref: rExtRef, report_no: 'R-AEXT', actual_start: '2026-10-14T10:00:00', actual_end: '2026-10-14T14:00:00', actual_machine_ref: null, actual_operator_ref: null, completed_quantity: 2, effective_processing_hours: null, effective_processing_hours_exact: null, recorded_at: '2026-10-14T14:00:00', revision_count: 0, remark: '' }],
              },
              deviation: { complete: false, finish_late: false, unclosed: false, finish_deviation_minutes: null },
            },
          ],
        },
      });
      const payload1 = mkActPayload(planRef1, true);
      const origUseQuery = SessionQuery.useQuery;
      SessionQuery.useQuery = () => ({ result: payload1, shown: payload1, loading: false, error: null, status: 'ready', reload() {} });
      try {
        const am = h.mount(ActualGanttWorkspace, { initialContext: { plan_ref: planRef1, scope: {} }, onNavigate() {} });
        await am.settle();
        const extToggle = () => {
          const g = h.walk(am.tree).find(n => n.props && n.props['data-resource'] === 'external');
          return g && h.walk(g).find(n => n.type === 'button');
        };
        // 短窗首访因默认折叠态（undefined）自动展开外协最新报工
        assert.strictEqual(extToggle().props['aria-expanded'], true, 'ActualGantt 首访默认折叠态下短窗自动展开最新外协报工');
        // 选中外协条后手动折叠外协 -> 保持折叠
        const extRowBtn = h.walk(am.tree).find(n => n.type === 'button' && n.props.className === 'fg-task-select' && h.text(n).includes('外协电镀'));
        extRowBtn.props.onClick(clickEvt());
        await am.settle();
        extToggle().props.onClick(clickEvt());
        await am.settle();
        assert.strictEqual(extToggle().props['aria-expanded'], false, 'ActualGantt 选中外协后手动折叠外协生效（不被被动 effect 覆写）');
        // 切换模式：设备 → 批次 → 人员 → 保持外协折叠
        h.walk(am.tree).find(n => n.type === 'button' && h.text(n) === '批次').props.onClick(clickEvt());
        await am.settle();
        h.walk(am.tree).find(n => n.type === 'button' && h.text(n) === '人员').props.onClick(clickEvt());
        await am.settle();
        assert.strictEqual(extToggle().props['aria-expanded'], false, 'ActualGantt 设备→批次→人员切回保留外协手动折叠');
        // 调整读取范围（apply）后仍尊重用户显式 collapsed.external=true（即使最新报工在外协）
        const rangeForm = h.walk(am.tree).find(n => n.type === 'form' && n.props.className === 'fg-range');
        rangeForm.props.onSubmit({ preventDefault() {} });
        await am.settle();
        assert.strictEqual(extToggle().props['aria-expanded'], false, 'ActualGantt apply 调整范围保留外协手动折叠且短窗自动对焦不覆写显式 true');
        // 点击工具栏「定位选中工序」-> 显式展开外协
        const locateBtn = h.walk(am.tree).find(n => n.type === 'button' && n.props['aria-label'] === '定位选中工序');
        locateBtn.props.onClick(clickEvt());
        await am.settle();
        assert.strictEqual(extToggle().props['aria-expanded'], true, 'ActualGantt 点「定位选中工序」显式展开外协');

        // R5-A6b 回归：手动折叠 external 后，① 报工状态筛选隐藏 external 时点全部折叠/展开只合并当前组不抹掉 external 折叠记忆；
        // ② 定位隐藏自制工序仅放宽遮挡筛选并展开该自制目标组，external 保持折叠
        extToggle().props.onClick(clickEvt());
        await am.settle();
        assert.strictEqual(extToggle().props['aria-expanded'], false, '重新手动折叠 external 外协组');
        const fbSelect = () => h.walk(am.tree).find(n => n.type === 'select' && n.props['aria-label'] === '报工状态筛选');
        const foldAllBtn = () => h.walk(am.tree).find(n => n.type === 'button' && (n.props['aria-label'] === '全部折叠' || n.props['aria-label'] === '全部展开'));
        // 筛「待报工」隐藏已报工的 external，仅剩 M1 自制组
        fbSelect().props.onChange({ target: { value: 'unreported' } });
        await am.settle();
        assert(!extToggle(), '筛「待报工」时 external 暂时不在当前视图中');
        foldAllBtn().props.onClick(clickEvt());
        await am.settle();
        foldAllBtn().props.onClick(clickEvt());
        await am.settle();
        fbSelect().props.onChange({ target: { value: 'all' } });
        await am.settle();
        assert.strictEqual(extToggle().props['aria-expanded'], false, '外协组暂不在视图时点击全部折叠/展开，不抹掉 external 折叠记忆');
        am.unmount();

        // 独立构造带工艺路线图的 ActualGanttWorkspace 回归：外协手动折叠 + M1 手动折叠 + 报工筛选隐藏 M1 自制工序 -> 路线点击定位 M1，仅放宽报工筛选与展开 M1，external 保持折叠
        const graphPayload = {
          ...payload1,
          data: {
            ...payload1.data,
            gantt_graph: {
              state: 'available', reason: null, scope: 'full_plan',
              nodes: [
                { task_ref: tIntRef, operation_ref: payload1.data.items[0].task.operation_ref, batch_id: 'B-AEXT', piece_id: null, sequence: 10, process_label: '车削', start: '2026-10-12T08:00:00', end: '2026-10-12T10:00:00', predecessor_operation_refs: [] },
                { task_ref: tExtRef, operation_ref: payload1.data.items[1].task.operation_ref, batch_id: 'B-AEXT', piece_id: null, sequence: 20, process_label: '外协电镀', start: '2026-10-13T08:00:00', end: '2026-10-14T08:00:00', predecessor_operation_refs: [payload1.data.items[0].task.operation_ref] },
              ],
              critical_task_refs: [], critical_edges: [],
            },
          },
        };
        SessionQuery.useQuery = () => ({ result: graphPayload, shown: graphPayload, loading: false, error: null, status: 'ready', reload() {} });
        const am2 = h.mount(ActualGanttWorkspace, { initialContext: { plan_ref: planRef1, scope: {} }, onNavigate() {} });
        await am2.settle();
        const extToggle2 = () => {
          const g = h.walk(am2.tree).find(n => n.props && n.props['data-resource'] === 'external');
          return g && h.walk(g).find(n => n.type === 'button');
        };
        const m1Toggle2 = () => {
          const g = h.walk(am2.tree).find(n => n.props && n.props['data-resource'] === mReal);
          return g && h.walk(g).find(n => n.type === 'button');
        };
        // 选中外协工序打开详情 -> 手动折叠 external 和 M1 -> 筛「有报工」隐藏 M1 -> 从工艺路线定位隐藏的 M1 自制工序
        h.walk(am2.tree).find(n => n.type === 'button' && n.props.className === 'fg-task-select' && h.text(n).includes('外协电镀')).props.onClick(clickEvt());
        await am2.settle();
        extToggle2().props.onClick(clickEvt());
        await am2.settle();
        m1Toggle2().props.onClick(clickEvt());
        await am2.settle();
        assert.strictEqual(extToggle2().props['aria-expanded'], false, '定位前 external 手动折叠');
        assert.strictEqual(m1Toggle2().props['aria-expanded'], false, '定位前 M1 手动折叠');
        h.walk(am2.tree).find(n => n.type === 'select' && n.props['aria-label'] === '报工状态筛选').props.onChange({ target: { value: 'reported' } });
        await am2.settle();
        assert(!m1Toggle2(), '「有报工」筛选隐藏待报工的自制工序 M1');
        const hiddenRouteNode = h.walk(am2.tree).find(n => n.props && n.props['data-gantt-route-node'] === tIntRef);
        assert(hiddenRouteNode, '工艺路线列出隐藏的自制工序');
        h.walk(hiddenRouteNode).find(n => n.type === 'button' && String(n.props['aria-label']).startsWith('定位工序')).props.onClick(clickEvt());
        await am2.settle();
        assert.strictEqual(m1Toggle2().props['aria-expanded'], true, '定位隐藏自制工序后放宽遮挡筛选并展开其所属 M1 组');
        assert.strictEqual(extToggle2().props['aria-expanded'], false, '定位隐藏自制工序绝不破坏已手动折叠的 external 外协组');
        am2.unmount();
      } finally {
        SessionQuery.useQuery = origUseQuery;
      }
    }
  }

  // 候选明细列表退出打印：打印换成分组表格时滚动区卸载，退出打印重新挂载的滚动区（浏览器给的是滚动位置为 0 的新节点）回到原来的纵横位置，
  //   表头跟着横移，虚拟行窗口按恢复后的位置画出可视区里的行，不出现空白可视区。
  {
    let printListener = null;
    const origMatchMedia = h.runtime.matchMedia;
    h.runtime.matchMedia = q => ({ media: String(q), matches: false,
      addEventListener(type, fn) { if (String(q) === 'print' && type === 'change') printListener = fn; }, removeEventListener() {} });
    const listMachine = h.reference(6098), listBatch = h.reference(6099);
    const listTask = i => ({
      row_ref: h.reference(6100 + i), operation_ref: h.reference(6200 + i), batch_ref: listBatch, batch_label: 'B-LIST', part_label: 'P1',
      sequence: (i + 1) * 10, process_label: '车削' + (i + 1), piece_id: null, source: 'internal', status: 'scheduled',
      start: '2026-05-11T08:00:00', end: '2026-05-11T09:00:00', machine: { ref: listMachine, label: 'M1' }, operator: null, supplier: null,
      occupied_segments: [], occupied_machine_refs: [listMachine], occupied_operator_refs: [], retention_reason: 'none',
      quantity: 5, batch_quantity: 5, due_date: '2026-05-12', due_state: 'specified', due_issue: null,
      data_gaps: [], execution_at_generation: null, reason: null,
    });
    const list = h.mount(RunCandidateGantt.TaskList, { tasks: Array.from({ length: 40 }, (_, i) => listTask(i)), selected: null, busy: false, onDetails() {}, planned: true, subject: '候选' });
    try {
      await list.settle();
      const scroller = () => h.walk(list.tree).find(n => n.props && n.props.className === 'rc-list');
      const header = () => h.walk(list.tree).find(n => n.props && n.props.className === 'rc-list-head');
      const rowTops = () => h.walk(scroller()).filter(n => n.props && n.props.className === 'rc-list-row').map(n => n.props.style.top);
      const box = scroller().dom, headBox = header().dom;
      box.scrollTop = 880; box.scrollLeft = 60;
      scroller().props.onScroll({ currentTarget: box });
      await list.settle();
      assert.equal(headBox.scrollLeft, 60, '明细横向滚动时表头跟着横移');
      assert(rowTops().some(top => top >= 880 && top < 880 + box.clientHeight), '滚到 880px 时可视区里有行');
      assert(printListener, '明细列表注册了打印媒体查询监听');
      printListener({ matches: true });
      await list.settle();
      assert.deepEqual([!scroller(), h.walk(list.tree).find(n => n.props && n.props['data-print-row-count'] !== undefined).props['data-print-row-count']], [true, 40],
        '打印时滚动区卸载，换成写全 40 道安排的分组表格');
      box.scrollTop = 0; box.scrollLeft = 0; headBox.scrollLeft = 0;
      printListener({ matches: false });
      await list.settle();
      assert.deepEqual([box.scrollTop, box.scrollLeft, headBox.scrollLeft], [880, 60, 60], '退出打印后重新挂载的滚动区回到原来的纵横位置，表头跟着横移');
      const visible = rowTops().filter(top => top >= box.scrollTop && top < box.scrollTop + box.clientHeight);
      assert(visible.length > 0, '退出打印后虚拟行窗口对齐恢复后的滚动位置，可视区里有行：' + JSON.stringify(rowTops()));
    } finally {
      list.unmount();
      h.runtime.matchMedia = origMatchMedia;
    }
  }

  return { stage54b_r4_shard_c: true };
}

async function r6Cluster2Contracts(h, assert) {
  const React = h.runtime.React;
  // 详情两栏并排预算由 shared/ui/detail-stack.js 按布局容器实测；沙盒的 ref 替身没有父链与计算样式。detailStack(width) 模拟一种容器宽度：
  // 计算样式给出 00-tokens.css 的两个预算 token 与甘特布局的实际间距 12px（并排至少 720 + 320 + 12 = 1052），每棵挂载树 settle 后把其中的甘特详情布局容器
  // （.wb-gantt-detail-layout / .plan-main）替身改成自认 closest、按 width 量宽：在绘出树之后、提交 effect 之前补上，Hook 在容器挂载那次提交就实测到它，
  // 与浏览器一致（沙盒宿主把 layout effect 当普通 effect 按子先父后执行，不能等打开详情那次提交才解析）。width 可以是返回宽度的函数。
  function detailStack(width) {
    const tokens = { '--wb-main-min': '720px', '--wb-detail-w': '320px' }, measure = typeof width === 'function' ? width : () => width;
    const prevStyle = h.runtime.getComputedStyle, prevMount = h.mount, containers = new Set();
    h.runtime.getComputedStyle = node => containers.has(node) ? { getPropertyValue: name => tokens[name], columnGap: '12px',
      borderLeftWidth: '0px', borderRightWidth: '0px', paddingLeft: '0px', paddingRight: '0px' } : prevStyle(node);
    const attach = tree => h.walk(tree).forEach(node => {
      const names = node.dom && node.props && typeof node.props.className === 'string' ? node.props.className.split(' ') : [];
      if (!(names.includes('wb-gantt-detail-layout') || names.includes('plan-main')) || containers.has(node.dom)) return;
      containers.add(node.dom);
      Object.assign(node.dom, { closest: () => node.dom, setAttribute() {}, removeAttribute() {}, getBoundingClientRect: () => ({ left: 0, top: 0, width: measure(), height: 440 }) });
    });
    // 每次绘出树后、提交 effect 之前补上替身：挂载、update 与 settle 之后各补一次。
    h.mount = (...args) => {
      const mounted = prevMount(...args), { update, settle } = mounted;
      attach(mounted.tree);
      mounted.update = () => { const tree = update(); attach(tree); return tree; };
      mounted.settle = async (...rest) => { const tree = await settle.apply(mounted, rest); attach(tree); return tree; };
      return mounted;
    };
    return { restore() { h.runtime.getComputedStyle = prevStyle; h.mount = prevMount; } };
  }
  const PlanWorkspace = h.module('PlanWorkspace.jsx').default;
  const RunCandidateWorkspace = h.module('RunCandidateWorkspace.jsx').default;
  const TrialWorkspace = h.module('TrialWorkspace.jsx').default;
  const TrialGantt = h.module('TrialGantt.jsx').default;
  const TrialViewState = h.module('TrialViewState.js');
  const ActualGanttWorkspace = h.module('ActualGanttWorkspace.jsx').default;
  const ActualGanttModel = h.module('ActualGanttModel.js');
  const SessionQuery = h.module('shared/session/query.js');
  const WorkbenchPageContext = h.module('WorkbenchPageContext.jsx');
  const clickEvt = () => ({ currentTarget: {}, preventDefault() {}, stopPropagation() {} });
  const keyEvt = key => ({ key, target: { closest: () => null }, preventDefault() {}, stopPropagation() {}, defaultPrevented: false });

  // 1) 候选甘特（RunCandidateWorkspace + RunCandidateGantt）：
  //    - 关原安排不误清独立「只看有变化的工序」筛选，切换候选时才重置；
  //    - lastOperation（交付末端/相关工序）仅在目标不匹配当前 query 时才清 query；
  //    - 窄屏显式定位触发板内滚动 + 画板 scrollIntoView 且不让抽屉抢滚；TaskList「详情」与 ComparisonList 留给抽屉，画板不抢滚。
  {
    const runRef = h.reference(4100), candA = h.reference(4101), candB = h.reference(4102);
    const batch1 = h.reference(4103), batch2 = h.reference(4104);
    const mRefs = Array.from({ length: 6 }, (_, i) => ({ ref: h.reference(4110 + i), label: '0-车床' + (i + 1) }));
    const oRef = { ref: h.reference(4120), label: '操作工甲' };
    const mkTask = (idx, batchRef, batchLabel, seq, proc, start, end, machine) => ({
      row_ref: h.reference(4130 + idx), operation_ref: h.reference(4140 + idx),
      batch_ref: batchRef, batch_label: batchLabel, part_label: '零件' + batchLabel,
      sequence: seq, process_label: proc, piece_id: null, source: 'internal', status: 'scheduled',
      start, end, machine, operator: oRef, supplier: null,
      occupied_segments: [], occupied_machine_refs: [machine.ref], occupied_operator_refs: [oRef.ref],
      retention_reason: 'none', quantity: 5, batch_quantity: 5, data_gaps: [],
      due_date: '2026-10-15', due_state: 'specified', due_issue: null,
      execution_at_generation: {
        target_quantity: 5, known_completed_quantity: 0, remaining_quantity: 5,
        execution_state: 'unreported', data_quality: 'complete', target_basis: 'batch',
        first_actual_start: null, confirmed_finish: null, unknown_record_count: 0,
        records_complete: true, quantity_complete: true, completion_basis: null,
      },
      operation_effort: {
        source: 'internal', quantity_basis: 'batch', target_quantity: 5, execution_quantity_basis: 'batch',
        execution_target_quantity: 5, remaining_quantity: 5, setup_standard_hours: 0.5, processing_standard_hours: 1.5,
        required_standard_hours: 2, setup_state: 'pending', requirement_role: 'new_schedule',
        external_cycle_days: null, external_group_id: null, external_merge_mode: null, effort_basis: 'runtime_requirement_v1',
        data_gaps: [], state: 'complete', allocation_state: 'new_schedule',
        evidence_source: { kind: 'run', run_ref: runRef },
        standard: { basis: 'archived_operation_standard', setup_standard_hours: 0.5, unit_standard_hours: 0.3, target_quantity: 5, remaining_quantity: 5, standard_total_hours: 2, state: 'complete', reason: null, evidence_source: { kind: 'admission', run_ref: runRef } },
      },
      reason: null,
    });
    const t1 = mkTask(1, batch1, 'B-ALPHA', 10, '粗车', '2026-10-12T08:00:00', '2026-10-12T09:00:00', mRefs[0]);
    const t2 = mkTask(2, batch1, 'B-ALPHA', 20, '精车', '2026-10-12T09:00:00', '2026-10-12T10:00:00', mRefs[5]);
    const t3 = mkTask(3, batch2, 'B-BETA', 10, '铣削', '2026-10-12T10:00:00', '2026-10-12T11:00:00', mRefs[1]);
    const t4 = mkTask(4, batch2, 'B-BETA', 20, '磨削', '2026-10-12T11:00:00', '2026-10-12T12:00:00', mRefs[2]);
    const t5 = mkTask(5, batch2, 'B-BETA', 30, '钻孔', '2026-10-12T12:00:00', '2026-10-12T13:00:00', mRefs[3]);
    const t6 = mkTask(6, batch2, 'B-BETA', 40, '镗孔', '2026-10-12T13:00:00', '2026-10-12T14:00:00', mRefs[4]);
    const allTasks = [t1, t3, t4, t5, t6, t2];
    const minOverdueFields = ['failed_ops', 'overdue_count', 'weighted_tardiness_hours', 'total_tardiness_hours', 'makespan_hours', 'changeover_count'];
    const businessFields = {
      representative_objectives: ['min_overdue'],
      evaluations: { min_overdue: { field_order: minOverdueFields, score: [0, 0, 0, 0, 6, 0], scoring_scope: { scheduled_operation_count: 6, complete_batch_count: 2, objective_scope: 'all_batches', components_known: true, is_complete: true } } },
      origin: { search_objective: 'min_overdue', phase: 'construct', origin: 'greedy', dispatch_mode: null, dispatch_rule: null, strategy: 'priority_first', repair_decision: null },
      first_found_seq: 10,
    };
    const mkCandPayload = (cRef, label) => ({
      meta: { as_of: '2026-10-12T07:00:00', snapshot_ref: 's'.repeat(32) },
      warnings: [],
      data: {
        candidate: { candidate_ref: cRef, run_ref: runRef, label, status: 'completed', task_count: allTasks.length, completeness: 'complete', metrics: {}, ...businessFields },
        generation: {
          run_ref: runRef, accepted_at: '2026-10-12T07:00:00', finished_at: '2026-10-12T07:01:00',
          metadata_basis: 'captured_at_run_admission', execution_basis: 'captured_at_run_admission',
          input: { start_date: '2026-10-12', end_date: '2026-10-15', ready_check: false, missing_resource_policy: 'exclude', completed_policy: 'preserve_actuals', material_strategy: 'strict', search_depth_tier: 'standard' },
          algorithm: { mode: 'greedy', mode_label: '快速计算', strategy: 'priority_first', strategy_label: '优先级优先', primary_objective: 'min_overdue', target_objectives: ['min_overdue'], ...businessFields },
          baseline: { baseline_ref: h.reference(4190), version: 1, kind: 'admission_official', captured_at: '2026-10-12T07:00:00', captured_task_count: 6 },
        },
        reference: null, batch_ref: null, tasks: allTasks, task_count: allTasks.length, candidate_task_count: allTasks.length, tasks_complete: true,
        unplanned_operations: [], unplanned_operation_count: 0,
        task_span: { start: '2026-10-12T08:00:00', end: '2026-10-12T14:00:00' },
        time_scope: { range_start: null, range_end: null, time_basis: 'factory_local' },
        blocked_reasons: [],
        delivery_risks: {
          summary: { state: 'available', overdue_count: 0, total_tardiness_hours: 0, known_overdue_count: 0, known_tardiness_hours: 0, known_due_count: 2, batch_count: 2, closed_out_batch_count: 0, completed_actual_batch_count: 0 },
          issues: [], items_complete: true,
          items: [
            { batch_ref: batch1, batch_id: 'B-ALPHA', part_no: 'P1', part_label: '零件B-ALPHA', quantity: 5, operation_count: 2, scheduled_operation_count: 2, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, due_date: '2026-10-15', due_state: 'specified', due_issue: null, planned_finish: t2.end, partial_planned_finish: null, completion_state: 'complete', risk: 'on_time', delivery_source: 'planned', delay_hours: 0, issues: [], last_operations: [t2] },
          ],
        },
        gantt_graph: {
          state: 'available', reason: null, scope: 'full_candidate',
          nodes: [
            { task_ref: t1.row_ref, operation_ref: t1.operation_ref, batch_id: 'B-ALPHA', piece_id: null, sequence: 10, process_label: '粗车', start: t1.start, end: t1.end, predecessor_operation_refs: [] },
            { task_ref: t2.row_ref, operation_ref: t2.operation_ref, batch_id: 'B-ALPHA', piece_id: null, sequence: 20, process_label: '精车', start: t2.start, end: t2.end, predecessor_operation_refs: [t1.operation_ref] },
          ],
          critical_task_refs: [t1.row_ref, t2.row_ref],
          critical_edges: [{ from_task_ref: t1.row_ref, to_task_ref: t2.row_ref, edge_type: 'process' }],
        },
      },
    });
    const zeroMetric = { state: 'available', value: 0, known_subtotal: 0, unknown_count: 0, total_count: 2, reason: null, closed_out_batch_count: 0, completed_actual_batch_count: 0 };
    const oneMetric = { state: 'available', value: 1, known_subtotal: 1, unknown_count: 0, total_count: 6, reason: null, closed_out_batch_count: 0, completed_actual_batch_count: 0 };
    const batchFinish = { last_operations: [t2], delivery_source: 'planned', risk: 'on_time', planned_finish: t2.end, partial_planned_finish: null, delay_hours: 0, scheduled_operation_count: 2, operation_count: 2, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, completion_state: 'complete', due_date: '2026-10-15', due_state: 'specified', due_issue: null, issues: [] };
    const analysisPayload = cRef => ({
      meta: { as_of: '2026-10-12T07:00:00', snapshot_ref: 's'.repeat(32) },
      warnings: [],
      data: {
        run_ref: runRef, candidate_ref: cRef, batch_count: 2,
        baseline: { available: true, comparison_available: true, reason: null },
        operations: { operation_count: 6, changed_operation_refs: [t2.operation_ref] },
        metrics: { overdue_count: zeroMetric, total_tardiness_hours: zeroMetric, changed_operation_count: oneMetric, machine_change_count: zeroMetric },
        before_metrics: { overdue_count: zeroMetric, total_tardiness_hours: zeroMetric },
        delivery_metric_deltas: { overdue_count: { state: 'available', value: 0, reason: null }, total_tardiness_hours: { state: 'available', value: 0, reason: null } },
        batches: [
          { batch_ref: batch1, batch_id: 'B-ALPHA', part_label: '零件B-ALPHA', after: batchFinish, before: batchFinish, delay_delta_hours: 0, delivery_comparable: true },
        ],
      },
    });
    const baselineComparisonRow = {
      operation_ref: t2.operation_ref, row_ref: t2.row_ref, batch_ref: t2.batch_ref, batch_label: t2.batch_label, part_label: t2.part_label,
      piece_id: null, sequence: 20, process_label: '精车', status: 'matched', comparison_available: true,
      candidate: { row_ref: t2.row_ref, start: t2.start, end: t2.end, elapsed_hours: 1, machine: t2.machine, operator: t2.operator, source: 'internal', supplier: null, effective_processing_hours: null, occupied_machine_refs: t2.occupied_machine_refs, occupied_operator_refs: t2.occupied_operator_refs, occupied_segments: [], retention_reason: 'none', data_gaps: [] },
      baseline_segment: { row_ref: h.reference(4199), start: '2026-10-12T08:30:00', end: '2026-10-12T09:30:00', elapsed_hours: 1, machine: t2.machine, operator: t2.operator, source: 'internal', supplier: null, effective_processing_hours: null, occupied_machine_refs: t2.occupied_machine_refs, occupied_operator_refs: t2.occupied_operator_refs, occupied_segments: [] },
      delta: { start_hours: 0.5, end_hours: 0.5, elapsed_hours: 0, machine_changed: false, operator_changed: false, supplier_changed: false, effective_processing_hours: null },
      execution_at_generation: t2.execution_at_generation, execution_affected: false, reasons: [], data_gaps: [],
    };
    const baselineEnvelope = {
      meta: { as_of: '2026-10-12T07:00:00', snapshot_ref: 's'.repeat(32) }, warnings: [],
      data: { comparisons: [baselineComparisonRow], generation: { accepted_at: '2026-10-12T07:00:00' }, baseline: { captured_task_count: 1, reason: null }, execution_affected_count: 0, data_gaps: [] },
    };
    const catalogPayload = {
      meta: { as_of: '2026-10-12T07:00:00', snapshot_ref: 's'.repeat(32) }, warnings: [],
      data: {
        candidate_count: 2, catalog_complete: true, page: { number: 1, pages: 1 },
        candidates: [
          { candidate_ref: candA, run_ref: runRef, label: '候选A', status: 'completed', task_count: 6, metrics: { overdue_count: { value: 0 }, total_tardiness_hours: { value: 0 }, makespan_hours: { value: 6 } } },
          { candidate_ref: candB, run_ref: runRef, label: '候选B', status: 'completed', task_count: 6, metrics: { overdue_count: { value: 0 }, total_tardiness_hours: { value: 0 }, makespan_hours: { value: 6 } } },
        ],
      },
    };
    const origUseQuery = SessionQuery.useQuery;
    const origUseSnapshot = WorkbenchPageContext.useSnapshot;
    const RunCandidateAPI = h.module('RunCandidateAPI.js');
    const RunCandidateAnalysisAPI = h.module('RunCandidateAnalysisAPI.js');
    const origCatalog = RunCandidateAPI.catalog, origWorkspace = RunCandidateAPI.workspace, origAnalysis = RunCandidateAnalysisAPI.analysis;
    const stack = detailStack(900);
    WorkbenchPageContext.useSnapshot = () => {};
    RunCandidateAPI.catalog = async () => catalogPayload;
    RunCandidateAPI.workspace = async cRef => mkCandPayload(cRef, cRef === candB ? '候选B' : '候选A');
    RunCandidateAnalysisAPI.analysis = async cRef => analysisPayload(cRef);
    h.serve({
      ['GET /api/workbench/v1/scheduling/candidates/' + candA + '/baseline']: () => h.route.envelope(baselineEnvelope.data),
      ['GET /api/workbench/v1/scheduling/candidates/' + candB + '/baseline']: () => h.route.envelope(baselineEnvelope.data),
    });
    const scrollLog = [];
    const bindBoardSpy = tree => {
      const board = h.walk(tree).find(n => n.props && n.props['data-candidate-gantt-scroll']);
      board.dom.clientWidth = 756;
      board.dom.clientHeight = 160;
      board.dom.scrollIntoView = opts => scrollLog.push({ who: 'board', opts });
      return board.dom;
    };
    const bindDetailSpy = tree => {
      const aside = h.walk(tree).find(n => n.type === 'aside' && n.props && n.props['aria-label'] === '候选工序详情');
      if (aside && aside.dom) aside.dom.scrollIntoView = opts => scrollLog.push({ who: 'detail', opts });
      return aside && aside.dom;
    };
    try {
      const cw = h.mount(RunCandidateWorkspace, {
        view: 'gantt',
        initialContext: { run_ref: runRef, candidate_ref: candA },
        onNavigate() {}, renderAdoption: () => null, renderTrial: () => null, navigation: null,
        runHistoryReturn: { view: 'analysis', context: {} },
      });
      await cw.settle();
      const boardDom = bindBoardSpy(cw.tree);
      // 1a) 开启显示原安排与只看有变化的工序 -> 关原安排保持只看有变化的工序
      const baselineBox = () => h.walk(cw.tree).find(n => n.type === 'input' && n.props.type === 'checkbox' && !n.props['aria-label']);
      const changedBox = () => h.walk(cw.tree).find(n => n.type === 'input' && n.props['aria-label'] === '只看有变化的工序');
      baselineBox().props.onChange({ target: { checked: true } });
      await cw.settle();
      changedBox().props.onChange({ target: { checked: true } });
      await cw.settle();
      assert.strictEqual(changedBox().props.checked, true, '候选甘特已勾选只看有变化的工序');
      assert.strictEqual(h.walk(cw.tree).filter(n => n.type === 'canvas' && n.props['data-candidate-lane']).length, 1, '仅展示 1 条变更工序所在泳道');
      baselineBox().props.onChange({ target: { checked: false } });
      await cw.settle();
      assert.strictEqual(changedBox().props.checked, true, '关闭原安排叠层绝不误清独立「只看有变化的工序」筛选');
      assert.strictEqual(h.walk(cw.tree).filter(n => n.type === 'canvas' && n.props['data-candidate-lane']).length, 1, '关原安排后仍维持只看有变化的工序');
      // 关掉 changedOnly 恢复全部 6 泳道，准备测试 query 最小放宽与双层定位
      changedBox().props.onChange({ target: { checked: false } });
      await cw.settle();
      const searchInput = () => h.walk(cw.tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索候选工序');
      // 1b) 窄屏 TaskList 点「详情」：抽屉 scrollIntoView，画板不抢滚
      scrollLog.length = 0;
      const t1DetailBtn = h.walk(cw.tree).find(n => n.type === 'button' && String(n.props['aria-label']).includes('B-ALPHA 10'));
      t1DetailBtn.props.onClick(clickEvt());
      cw.update();
      bindDetailSpy(cw.tree);
      await cw.settle();
      assert(scrollLog.some(e => e.who === 'detail'), '候选 TaskList「详情」在窄屏揭示详情抽屉');
      assert(!scrollLog.some(e => e.who === 'board'), '候选 TaskList「详情」绝不让画板抢滚覆盖抽屉');
      // 1c) 已设匹配 query="B-ALPHA" 下从详情抽屉点 onRelated（精车 t2）：保留 query + 板内滚动 + 画板 scrollIntoView + 抽屉不抢滚
      searchInput().props.onChange({ target: { value: 'B-ALPHA' } });
      await cw.settle();
      scrollLog.length = 0;
      boardDom.scrollTop = 0;
      const routeT2Btn = h.walk(cw.tree).find(n => n.props && n.props['data-gantt-route-node'] === t2.row_ref);
      assert.strictEqual(h.walk(routeT2Btn).find(n => n.type === 'button').props['data-wb-print-value'], true, '工艺路线的工序按钮写的是工序与起止，打印时保留');
      h.walk(routeT2Btn).find(n => n.type === 'button').props.onClick(clickEvt());
      await cw.settle();
      assert.strictEqual(searchInput().props.value, 'B-ALPHA', 'onRelated 目标匹配当前搜索词时保留 query');
      assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], 'onRelated 仅揭示画板且不触发抽屉抢滚');
      // 1d) 设不匹配 t2 的 query="B-BETA" 下点交付风险 tab 的 onLast（t2）：清空 query + 画板 scrollIntoView + 抽屉不抢滚
      searchInput().props.onChange({ target: { value: 'B-BETA' } });
      await cw.settle();
      h.walk(cw.tree).find(n => n.props && n.props.id === 'rc-detail-tab-delivery').props.onClick(clickEvt());
      await cw.settle();
      scrollLog.length = 0;
      boardDom.scrollTop = 0;
      const onLastBtn = h.walk(cw.tree).find(n => n.type === 'button' && String(n.props['aria-label']).startsWith('定位末端工序 B-ALPHA'));
      assert.deepEqual([onLastBtn.props['data-wb-print-value'], h.walk(cw.tree).find(n => n.type === 'button' && n.props['aria-label'] === '查看批次甘特 B-ALPHA').props['data-wb-print-value']], [true, undefined],
        '批次交付对照的末端工序按钮写的是工序，打印时保留；「批次甘特」是纯操作，打印时照常隐藏');
      onLastBtn.props.onClick(clickEvt());
      await cw.settle();
      assert.strictEqual(searchInput().props.value, '', 'onLast 目标被 query 遮挡时清空 query');
      assert(boardDom.scrollTop > 0, 'onLast 将底部第 6 泳道滚入画板视口');
      assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], 'onLast 仅揭示画板且抽屉不抢滚');
      // 1e) 工具栏「定位」按钮与 L 键同样完成板内 + 画板 scrollIntoView
      scrollLog.length = 0;
      boardDom.scrollTop = 0;
      h.walk(cw.tree).find(n => n.type === 'button' && n.props['aria-label'] === '定位选中候选任务').props.onClick(clickEvt());
      await cw.settle();
      assert(boardDom.scrollTop > 0, '工具栏定位按钮完成板内滚动');
      assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], '工具栏定位按钮揭示画板');
      scrollLog.length = 0;
      boardDom.scrollTop = 0;
      h.walk(cw.tree).find(n => n.type === 'section' && n.props['aria-label'] === '候选甘特图').props.onKeyDown(keyEvt('l'));
      await cw.settle();
      assert(boardDom.scrollTop > 0, 'L 键完成板内滚动');
      assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], 'L 键揭示画板');
      // 1f) ComparisonList 点原安排查看详情：不抢滚画板
      baselineBox().props.onChange({ target: { checked: true } });
      await cw.settle();
      h.walk(cw.tree).find(n => n.type === 'details' && n.props.className === 'rb-panel').props.onToggle({ currentTarget: { open: true } });
      await cw.settle();
      scrollLog.length = 0;
      const cmpRow = h.walk(cw.tree).find(n => n.props && n.props['data-baseline-operation'] === t2.operation_ref);
      h.walk(cmpRow).find(n => n.type === 'button').props.onClick(clickEvt());
      await cw.settle();
      assert(!scrollLog.some(e => e.who === 'board'), 'ComparisonList 点击查看原安排详情不抢滚画板');
      // 1g) 切换候选时重置 changedOnly 为 false
      changedBox().props.onChange({ target: { checked: true } });
      await cw.settle();
      assert.strictEqual(changedBox().props.checked, true);
      const switchB = h.walk(cw.tree).find(n => n.type === 'button' && n.props['aria-label'] === '查看候选 候选B');
      switchB.props.onClick(clickEvt());
      await cw.settle();
      assert.strictEqual(changedBox().props.checked, false, '切换候选后重置只看有变化的工序');
      cw.unmount();
      // 1h) 候选交付风险页（view=delay）：刷新读取进行中交付风险表保留上一次结果，「定位末端工序」保留位置但锁住，读回后恢复；
      //     末端工序按钮写的是业务值，打印时保留（data-wb-print-value）。
      {
        const held = [];
        RunCandidateAPI.workspace = cRef => new Promise(resolve => held.push(() => resolve(mkCandPayload(cRef, '候选A'))));
        const delay = h.mount(RunCandidateWorkspace, { view: 'delay', initialContext: { run_ref: runRef, candidate_ref: candA }, onNavigate() {}, renderAdoption: () => null, renderTrial: () => null,
          navigation: null, runHistoryReturn: { view: 'analysis', context: {} } });
        await delay.settle(); held.shift()(); await delay.settle();
        const lastButtons = () => h.walk(delay.tree).filter(n => n.type === 'button' && String(n.props['aria-label']).startsWith('定位末端工序 '));
        const riskFrame = () => h.walk(delay.tree).find(n => n.props && String(n.props.className).includes('wb-table-frame') && h.walk(n).some(c => c.props && c.props['aria-label'] === '候选交付风险列表'));
        assert.deepEqual([lastButtons().length, lastButtons().every(n => n.props['data-wb-print-value'] === true && !n.props.disabled), riskFrame().props['aria-busy']], [1, true, undefined], '读取落定时交付风险的末端工序可定位，按钮在打印时保留');
        const routeNodes = () => h.walk(delay.tree).filter(n => n.props && n.props['data-gantt-route-node']);
        const locateSelected = () => h.walk(delay.tree).find(n => n.type === 'button' && n.props['aria-label'] === '定位选中候选任务');
        h.walk(delay.tree).find(n => n.type === 'button' && String(n.props['aria-label']).startsWith('工序详情 B-ALPHA 10')).props.onClick(clickEvt());
        await delay.settle();
        assert.deepEqual([routeNodes().length > 0, locateSelected().props.disabled], [true, false], '读取落定时选中工序：详情带完整工艺路线，可定位');
        h.walk(delay.tree).find(n => n.type === 'button' && n.props['aria-label'] === '刷新候选方案').props.onClick(clickEvt());
        await delay.settle();
        assert.equal(held.length, 1, '刷新发起新读取');
        assert.deepEqual([lastButtons().length, lastButtons().every(n => n.props.disabled === true), riskFrame().props['aria-busy']], [1, true, true], '刷新读取进行中交付风险保留显示，定位末端工序锁住');
        // 发起读取先清掉选中：读取期间详情里没有工序（没有可跳转的工艺路线），也没有可定位的选中。
        assert.deepEqual([routeNodes().length, locateSelected().props.disabled, h.text(h.walk(delay.tree).find(n => n.type === 'aside' && n.props['aria-label'] === '候选工序详情')).includes('尚未选择工序')], [0, true, true],
          '刷新读取进行中详情没有旧工序与工艺路线，定位选中任务不可用');
        held.shift()(); await delay.settle();
        assert.deepEqual([lastButtons().length, lastButtons().every(n => !n.props.disabled), riskFrame().props['aria-busy']], [1, true, undefined], '读回当前结果后定位末端工序恢复');
        delay.unmount();
      }
    } finally {
      stack.restore();
      SessionQuery.useQuery = origUseQuery;
      WorkbenchPageContext.useSnapshot = origUseSnapshot;
      RunCandidateAPI.catalog = origCatalog;
      RunCandidateAPI.workspace = origWorkspace;
      RunCandidateAnalysisAPI.analysis = origAnalysis;
    }
  }

  // 2) 现场实际甘特（ActualGanttWorkspace + ActualGanttModel + ActualGanttControls）：
  //    - onlySelected=true 下从工艺路线定位另一道工序保持 onlySelected=true（1/3 视图不扩大到 3/3）；
  //    - 横向平移后再次点工具栏定位 / L 键 / 定位本次报工 / 路线当前项立即滚回并触发 board.scrollIntoView；
  //    - 窄屏抽屉揭示与显式画板定位正交；
  //    - B 档：model.groups 直接带 collapsed，taskLaneId 直接消费报工对象。
  {
    const planRef = h.reference(4200), m1 = h.reference(4201), m2 = h.reference(4202), m3 = h.reference(4203), o1 = h.reference(4204);
    const t1Ref = h.reference(4211), t2Ref = h.reference(4212), t3Ref = h.reference(4213);
    const op1Ref = h.reference(4221), op2Ref = h.reference(4222), op3Ref = h.reference(4223);
    const r1Ref = h.reference(4231);
    const payload = {
      meta: { as_of: '2026-10-14T16:00:00', snapshot_ref: 'a'.repeat(32) },
      data: {
        plan: { plan_ref: planRef, display_name: '正式计划', version: 2, is_current_official: true },
        scope: { plan_ref: planRef },
        task_count: 3,
        execution_summary: { complete: 0, reported: 1, pending: 2, average_finish_deviation_minutes: null },
        axis_span: { start: '2026-10-12T00:00:00', end: '2026-10-16T00:00:00' },
        resources: [
          { kind: 'machine', ref: m1, business_code: 'M1', label: '车床1' },
          { kind: 'machine', ref: m2, business_code: 'M2', label: '车床2' },
          { kind: 'machine', ref: m3, business_code: 'M3', label: '车床3' },
          { kind: 'operator', ref: o1, business_code: 'O1', label: '张三' },
        ],
        gantt_graph: {
          state: 'available', reason: null, scope: 'full_plan',
          nodes: [
            { task_ref: t1Ref, operation_ref: op1Ref, batch_id: 'B-ACT', piece_id: null, sequence: 10, process_label: '粗车', start: '2026-10-12T08:00:00', end: '2026-10-12T10:00:00', predecessor_operation_refs: [], basis_kind: 'planned', segments: [], reservation: { start: '2026-10-12T08:00:00', end: '2026-10-12T10:00:00', machine_ref: m1, operator_ref: o1 } },
            { task_ref: t2Ref, operation_ref: op2Ref, batch_id: 'B-ACT', piece_id: null, sequence: 20, process_label: '精车', start: '2026-10-14T08:00:00', end: '2026-10-14T10:00:00', predecessor_operation_refs: [op1Ref], basis_kind: 'planned', segments: [], reservation: { start: '2026-10-14T08:00:00', end: '2026-10-14T10:00:00', machine_ref: m2, operator_ref: o1 } },
            { task_ref: t3Ref, operation_ref: op3Ref, batch_id: 'B-ACT', piece_id: null, sequence: 30, process_label: '磨削', start: '2026-10-15T08:00:00', end: '2026-10-15T10:00:00', predecessor_operation_refs: [op2Ref], basis_kind: 'planned', segments: [], reservation: { start: '2026-10-15T08:00:00', end: '2026-10-15T10:00:00', machine_ref: m3, operator_ref: o1 } },
          ],
          critical_task_refs: [t1Ref, t2Ref, t3Ref],
          critical_edges: [
            { from_task_ref: t1Ref, to_task_ref: t2Ref, edge_type: 'process' },
            { from_task_ref: t2Ref, to_task_ref: t3Ref, edge_type: 'process' },
          ],
        },
        items: [
          {
            task: { source: 'internal', task_ref: t1Ref, operation_ref: op1Ref, batch_id: 'B-ACT', sequence: 10, process_label: '粗车', piece_id: null, quantity: 5, batch_quantity: 5, quantity_reason: null, machine_ref: m1, operator_ref: o1, start: '2026-10-12T08:00:00', end: '2026-10-12T10:00:00', event_kind: 'interval', duration_seconds: 7200, occupies_resources: true },
            execution: {
              execution_state: 'partial', known_completed_quantity: 2, remaining_quantity: 3, confirmed_finish: null, completion_basis: null, data_gaps: [],
              reports: [{ report_ref: r1Ref, report_no: 'R-ACT-1', actual_start: '2026-10-14T10:00:00', actual_end: '2026-10-14T12:00:00', actual_machine_ref: m2, actual_operator_ref: o1, completed_quantity: 2, effective_processing_hours: 2, effective_processing_hours_exact: h.module('shared/hours.js').parseHours('2'), recorded_at: '2026-10-14T12:00:00', revision_count: 0, remark: '' }],
            },
            deviation: { complete: false, finish_late: false, unclosed: false, finish_deviation_minutes: null },
          },
          {
            task: { source: 'internal', task_ref: t2Ref, operation_ref: op2Ref, batch_id: 'B-ACT', sequence: 20, process_label: '精车', piece_id: null, quantity: 5, batch_quantity: 5, quantity_reason: null, machine_ref: m2, operator_ref: o1, start: '2026-10-14T08:00:00', end: '2026-10-14T10:00:00', event_kind: 'interval', duration_seconds: 7200, occupies_resources: true },
            execution: { execution_state: 'unreported', known_completed_quantity: 0, remaining_quantity: 5, confirmed_finish: null, completion_basis: null, data_gaps: [], reports: [] },
            deviation: { complete: false, finish_late: false, unclosed: false, finish_deviation_minutes: null },
          },
          {
            task: { source: 'internal', task_ref: t3Ref, operation_ref: op3Ref, batch_id: 'B-ACT', sequence: 30, process_label: '磨削', piece_id: null, quantity: 5, batch_quantity: 5, quantity_reason: null, machine_ref: m3, operator_ref: o1, start: '2026-10-15T08:00:00', end: '2026-10-15T10:00:00', event_kind: 'interval', duration_seconds: 7200, occupies_resources: true },
            execution: { execution_state: 'unreported', known_completed_quantity: 0, remaining_quantity: 5, confirmed_finish: null, completion_basis: null, data_gaps: [], reports: [] },
            deviation: { complete: false, finish_late: false, unclosed: false, finish_deviation_minutes: null },
          },
        ],
      },
    };
    // 2a) B 档模型直测：taskLaneId 直接消费报工对象，layoutPrepared 在 groups 上直带 collapsed
    const prep = ActualGanttModel.prepare(payload.data, payload.meta.as_of);
    assert.strictEqual(ActualGanttModel.taskLaneId(prep.taskIndex.get(t1Ref), 'machine', prep.taskIndex.get(t1Ref).reports[0]), m2, 'taskLaneId 直接读取报工 actual_machine_ref');
    const laidOut = ActualGanttModel.layoutPrepared(ActualGanttModel.selectPrepared(ActualGanttModel.groupPrepared(prep, 'machine'), { query: '', late: 'all', feedback: 'all', onlySelected: false, selected: null }), { [m1]: true });
    assert.strictEqual(laidOut.groups.find(g => g.id === m1).collapsed, true, 'layoutPrepared 将折叠态直接挂在 model.groups 上');
    assert.strictEqual(laidOut.groups.find(g => g.id === m2).collapsed, false);

    const origUseQuery = SessionQuery.useQuery;
    const origUseSnapshot = WorkbenchPageContext.useSnapshot;
    SessionQuery.useQuery = () => ({ result: payload, shown: payload, loading: false, error: null, status: 'ready', reload() {} });
    WorkbenchPageContext.useSnapshot = () => {};
    const stack = detailStack(900);
    const scrollLog = [];
    try {
      const am = h.mount(ActualGanttWorkspace, { initialContext: { plan_ref: planRef, scope: {} }, onNavigate() {} });
      await am.settle();
      const boardNode = h.walk(am.tree).find(n => n.props && n.props['data-actual-scroll']);
      boardNode.dom.clientWidth = 1000;
      boardNode.dom.clientHeight = 200;
      boardNode.dom.scrollIntoView = opts => scrollLog.push({ who: 'board', opts });
      // 2b) 窄屏点画布工序行打开详情：只触发 detail scrollIntoView，画板不抢滚
      const t1RowBtn = h.walk(am.tree).find(n => n.type === 'button' && n.props.className === 'fg-task-select' && h.text(n).includes('粗车'));
      t1RowBtn.props.onClick(clickEvt());
      am.update();
      const detailAside = h.walk(am.tree).find(n => n.type === 'aside' && n.props && n.props.id === 'actual-gantt-detail');
      detailAside.dom.scrollIntoView = opts => scrollLog.push({ who: 'detail', opts });
      await am.settle();
      assert.deepEqual(scrollLog, [{ who: 'detail', opts: { block: 'nearest' } }], '实际甘特点击工序打开详情只滚向抽屉，不抢滚画板');
      // 2c) 开启「只看选中」后（1 / 3），从完整工艺路线点精车 t2 -> 保持 onlySelected=true（仍是 1 / 3）且滚向画板
      const onlySelBox = () => h.walk(am.tree).find(n => n.type === 'input' && n.props.type === 'checkbox' && h.text(h.walk(am.tree).find(p => p.type === 'label' && p.props.className === 'fg-chain-toggle')) === '只看选中');
      onlySelBox().props.onChange({ target: { checked: true } });
      await am.settle();
      const countText = () => h.text(h.walk(am.tree).find(n => n.props && n.props['data-actual-count']));
      assert(countText().includes('1 / 3 道工序'), '开启只看选中显示 1 / 3 道工序：' + countText());
      scrollLog.length = 0;
      const routeT2 = h.walk(am.tree).find(n => n.props && n.props['data-gantt-route-node'] === t2Ref);
      h.walk(routeT2).find(n => n.type === 'button').props.onClick(clickEvt());
      await am.settle();
      assert.strictEqual(onlySelBox().props.checked, true, '开启只看选中时从工艺路线切换定位工序仍保持 onlySelected=true');
      assert(countText().includes('1 / 3 道工序'), '切换定位后仍保持 1 / 3 视图与导出范围：' + countText());
      assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], '工艺路线定位仅滚向画板，不抢滚抽屉');
      // 2d) 放大后手动横向平移 scrollLeft = 0 -> 再次点工具栏「定位选中工序」/ L 键 / 路线当前项 / 定位本次报工 -> 立即滚回且触发 board.scrollIntoView
      h.walk(am.tree).find(n => n.type === 'button' && n.props['aria-label'] === '放大时间轴').props.onClick(clickEvt());
      await am.settle();
      h.walk(am.tree).find(n => n.type === 'button' && n.props['aria-label'] === '放大时间轴').props.onClick(clickEvt());
      await am.settle();
      boardNode.dom.scrollLeft = 0;
      scrollLog.length = 0;
      h.walk(am.tree).find(n => n.type === 'button' && n.props['aria-label'] === '定位选中工序').props.onClick(clickEvt());
      await am.settle();
      assert(boardNode.dom.scrollLeft > 0, '平移后再次点击工具栏「定位选中工序」立即滚回同一任务位置');
      assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], '工具栏重复定位揭示画板');
      boardNode.dom.scrollLeft = 0;
      scrollLog.length = 0;
      const routeT2Again = h.walk(am.tree).find(n => n.props && n.props['data-gantt-route-node'] === t2Ref);
      h.walk(routeT2Again).find(n => n.type === 'button').props.onClick(clickEvt());
      await am.settle();
      assert(boardNode.dom.scrollLeft > 0, '平移后再次点击工艺路线当前项立即滚回目标位置');
      assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], '工艺路线重复定位揭示画板');
      // 选回 t1 并选中报工 R-ACT-1，平移后点「定位本次报工」与顶栏「定位最近报工」均滚回且揭示画板
      onlySelBox().props.onChange({ target: { checked: false } });
      await am.settle();
      const routeT1 = h.walk(am.tree).find(n => n.props && n.props['data-gantt-route-node'] === t1Ref);
      h.walk(routeT1).find(n => n.type === 'button').props.onClick(clickEvt());
      await am.settle();
      h.walk(am.tree).find(n => n.type === 'select' && n.props['aria-label'] === '选择报工详情').props.onChange({ target: { value: r1Ref } });
      await am.settle();
      boardNode.dom.scrollLeft = 0;
      scrollLog.length = 0;
      h.walk(am.tree).find(n => n.type === 'button' && h.text(n) === '定位本次报工').props.onClick(clickEvt());
      await am.settle();
      assert(boardNode.dom.scrollLeft > 0, '平移后点「定位本次报工」立即滚回目标报工位置');
      assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], '「定位本次报工」揭示画板且不抢滚抽屉');
      scrollLog.length = 0;
      h.walk(am.tree).find(n => n.type === 'button' && n.props['aria-label'] && n.props['aria-label'].includes('定位最近报工')).props.onClick(clickEvt());
      await am.settle();
      assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], '顶栏「定位最近报工」揭示画板');
      // 关键链点击定位揭示画板
      const chainDetails = h.walk(am.tree).find(n => n.type === 'details' && h.text(n).includes('计划关键链'));
      chainDetails.props.onToggle({ currentTarget: { open: true } });
      await am.settle();
      scrollLog.length = 0;
      boardNode.dom.scrollLeft = 0;
      const chainBtn3 = h.walk(am.tree).find(n => n.type === 'button' && n.props['data-chain-node'] === t3Ref);
      chainBtn3.props.onClick(clickEvt());
      await am.settle();
      assert(boardNode.dom.scrollLeft > 0, '关键链节点定位滚到目标位置');
      assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], '关键链定位揭示画板且不抢滚抽屉');
      am.unmount();
      // 2e) 详情正文的滚动位置归壳层按 data-wb-scroll-key 恢复：带着所选工序与展开的详情恢复（F5、前进后退）时，第一次显示所选不把恢复的位置清零；
      //     页内换到另一道工序或同一道工序的另一次报工才滚回顶部。
      const restored = h.mount(ActualGanttWorkspace, { initialContext: { plan_ref: planRef, task_ref: t1Ref, scope: {}, actual_view: {
        view: { mode: 'machine', query: '', late: 'all', feedback: 'all', collapsed: {}, onlySelected: false, details: true, chain: false },
        zoom: 1, position: { top: 0, windowSpan: 4 * 86400000, centerAt: Date.parse('2026-10-14T00:00:00') } } }, onNavigate() {} });
      const detailBody = () => h.walk(restored.tree).find(n => n.props && n.props['data-wb-scroll-key'] === 'actual-gantt-detail');
      assert(detailBody() && detailBody().props.className === 'wb-gantt-detail-body', '实际甘特详情正文带壳层滚动记忆键');
      detailBody().dom.scrollTop = 120;
      await restored.settle();
      assert.strictEqual(detailBody().dom.scrollTop, 120, '恢复的所选工序第一次显示时不清零壳层恢复的详情滚动位置');
      detailBody().dom.scrollTop = 80;
      h.walk(h.walk(restored.tree).find(n => n.props && n.props['data-gantt-route-node'] === t2Ref)).find(n => n.type === 'button').props.onClick(clickEvt());
      await restored.settle();
      assert.strictEqual(detailBody().dom.scrollTop, 0, '页内换到另一道工序时详情滚回顶部');
      h.walk(h.walk(restored.tree).find(n => n.props && n.props['data-gantt-route-node'] === t1Ref)).find(n => n.type === 'button').props.onClick(clickEvt());
      await restored.settle();
      detailBody().dom.scrollTop = 60;
      h.walk(restored.tree).find(n => n.type === 'select' && n.props['aria-label'] === '选择报工详情').props.onChange({ target: { value: r1Ref } });
      await restored.settle();
      assert.strictEqual(detailBody().dom.scrollTop, 0, '同一道工序换到另一次报工时详情滚回顶部');
      restored.unmount();
    } finally {
      SessionQuery.useQuery = origUseQuery;
      WorkbenchPageContext.useSnapshot = origUseSnapshot;
      stack.restore();
    }
  }

  // 3) 试调甘特（TrialGantt + TrialWorkspace + TrialDetails）：
  //    - 组定位按确定性顺序最小放宽（limit -> only_changed -> query -> baseline）：先按「仅变更」留下可见成员，再按留下的成员判断要不要开对照、搜索词按什么口径匹配；
  //    - 窄屏双层视口揭示 + 抽屉正交：结果表点击工序定位抑制抽屉抢滚，仅画板 scrollIntoView；点击画布条恢复抽屉聚焦 + scrollIntoView。
  {
    const draftRef = h.reference(4300), planRef = h.reference(4301);
    const m1 = h.reference(4311), m2 = h.reference(4312), mOrig = h.reference(4313), mOut = h.reference(4314);
    const o1 = h.reference(4315);
    const b1 = h.reference(4321), b2 = h.reference(4322);
    const mkEffort = () => ({
      source: 'internal', quantity_basis: 'batch', target_quantity: 5, execution_quantity_basis: 'batch', execution_target_quantity: 5, remaining_quantity: 5,
      setup_standard_hours: 0.5, processing_standard_hours: 1.5, required_standard_hours: 2, setup_state: 'pending', requirement_role: 'new_schedule',
      external_cycle_days: null, external_group_id: null, external_merge_mode: null, effort_basis: 'runtime_requirement_v1', data_gaps: [], state: 'complete',
      allocation_state: 'new_schedule', evidence_source: { kind: 'plan', plan_ref: planRef },
      standard: { basis: 'archived_operation_standard', setup_standard_hours: 0.5, unit_standard_hours: 0.3, target_quantity: 5, remaining_quantity: 5, standard_total_hours: 2, state: 'complete', reason: null, evidence_source: { kind: 'plan', plan_ref: planRef } },
    });
    const execSnap = { target_quantity: 5, known_completed_quantity: 0, remaining_quantity: 5, execution_state: 'unreported', data_quality: 'complete', target_basis: 'batch' };
    const mkTrialOp = (idx, batchRef, batchId, proc, start, end, mRef, mLabel, origStart, origEnd, origMRef, origMLabel, changed) => ({
      task_ref: h.reference(4330 + idx), row_ref: h.reference(4340 + idx), source_task_ref: h.reference(4350 + idx), source_row_ref: h.reference(4360 + idx),
      operation_ref: h.reference(4370 + idx), batch_ref: batchRef, batch_id: batchId, part_no: 'P' + idx, part_name: '零件' + idx,
      sequence: idx * 10, process_label: proc, piece_id: null, quantity: 5, batch_quantity: 5, priority: 1,
      due_date: '2026-10-15', due_state: 'specified', due_issue: null, source: 'internal', supplier_label: null, external_group: null,
      machine_ref: mRef, machine_label: mLabel, operator_ref: o1, operator_label: '张三',
      start, end, changed, change_kind: changed ? 'trial_edit' : 'unchanged', machine_change_pending: false, locked: false, issues: [], data_gaps: [],
      occupancy: [{ start, end, machine_ref: mRef, operator_ref: o1 }],
      original: { row_ref: h.reference(4380 + idx), machine_ref: origMRef, operator_ref: o1, machine_label: origMLabel, operator_label: '张三', start: origStart, end: origEnd },
      edit_context: { can_change: false, blocked_reasons: [], pause_constraint: null },
      execution_anchor: null, predecessor_refs: [], predecessor_operation_refs: [],
      hours: { setup_hours: 0.5, unit_hours: 0.3, total_hours: 2, days: null, basis: 'effective_processing_hours' },
      operation_effort: { before: mkEffort(), after: mkEffort() },
      execution_at_creation: execSnap, execution: execSnap,
    });
    // tM1: B1 在 sourceFilter 内，已变更，现 M1 原 M_orig
    const tM1 = mkTrialOp(1, b1, 'B1', '精车', '2026-10-12T08:00:00', '2026-10-12T10:00:00', m1, 'M1车床', '2026-10-12T08:00:00', '2026-10-12T10:00:00', mOrig, 'M_orig旧床', true);
    // tM2: B1 在 sourceFilter 内，未变更，现 M2
    const tM2 = mkTrialOp(2, b1, 'B1', '精车', '2026-10-12T10:00:00', '2026-10-12T12:00:00', m2, 'M2车床', '2026-10-12T10:00:00', '2026-10-12T12:00:00', m2, 'M2车床', false);
    // tMOut: B2 不在 sourceFilter 内（sourceFilter 只放行 b1），但匹配 query='精车' 且已变更，仍在 M_out，现 12:00 原 14:00
    const tMOut = mkTrialOp(3, b2, 'B2', '精车', '2026-10-12T12:00:00', '2026-10-12T14:00:00', mOut, 'M_out床', '2026-10-12T14:00:00', '2026-10-12T16:00:00', mOut, 'M_out床', true);
    const trialResources = {
      machines: [
        { ref: m1, business_code: 'M1', label: 'M1车床' },
        { ref: m2, business_code: 'M2', label: 'M2车床' },
        { ref: mOrig, business_code: 'M0', label: 'M_orig旧床' },
        { ref: mOut, business_code: 'M9', label: 'M_out床' },
      ],
      operators: [{ ref: o1, business_code: 'O1', label: '张三' }],
      machines_by_op_type: {}, operators_by_op_type_machine: {},
    };
    const tgData = {
      draft_ref: draftRef, status: 'editing', name: '试调草稿',
      scope: { batch_refs: [b1] }, task_count: 3, tasks: [tM1, tM2, tMOut],
      resources: trialResources,
    };
    // 3a) TrialGantt 组定位最小放宽三场景
    const origUseView = TrialViewState.useView;
    try {
      const runGroupFocus = async (initialPref, groupId, data = tgData) => {
        let pref = { ...initialPref };
        TrialViewState.useView = () => {
          const [, bump] = React.useReducer(n => n + 1, 0);
          return { value: pref, error: null, pending: false, change(p) { pref = { ...pref, ...p }; bump(); return true; }, reset() { return true; } };
        };
        let req = { kind: 'group', targetKey: 'draft:' + draftRef, mode: 'machine', groupId, seq: 1 };
        const tm = h.mount(TrialGantt, {
          key: 'draft:' + draftRef, data, targetKey: 'draft:' + draftRef,
          selected: null, selectedSide: 'current', focusRequest: req, onConsumeFocus() { req = null; }, onInspect() {},
          detailsOpen: false, onToggleDetails() {}, expanded: false, onToggleExpanded() {},
        });
        await tm.settle();
        const limitBox = h.walk(tm.tree).find(n => n.type === 'input' && n.props.type === 'checkbox' && h.text(h.walk(tm.tree).find(l => l.type === 'label' && l.children && l.children.includes(n))) === '原显示范围');
        const result = { pref: { ...pref }, limit: limitBox ? limitBox.props.checked : null };
        tm.unmount();
        return result;
      };
      // 场景 1：定位 M2（在 sourceFilter 内、匹配 query='精车'、未变更）-> 仅关 only_changed，保留 limit=true 与 query='精车'
      const r1 = await runGroupFocus({ mode: 'machine', baseline: false, only_changed: true, query: '精车', result_tab: 'capacity' }, m2);
      assert.strictEqual(r1.limit, true, '组定位 M2 保留原显示范围 limit');
      assert.strictEqual(r1.pref.query, '精车', '组定位 M2 保留匹配的 query');
      assert.strictEqual(r1.pref.only_changed, false, '组定位 M2 仅放宽遮挡的 only_changed');
      assert.strictEqual(r1.pref.baseline, false, '组定位 M2 当前侧有成员时不开 baseline');
      // 场景 2：定位 M_orig（仅原侧有在 sourceFilter 内、匹配 query='精车'、已变更的成员）-> 仅开 baseline，保留 limit/query/only_changed
      const r2 = await runGroupFocus({ mode: 'machine', baseline: false, only_changed: true, query: '精车', result_tab: 'capacity' }, mOrig);
      assert.strictEqual(r2.limit, true, '组定位 M_orig 保留 limit');
      assert.strictEqual(r2.pref.query, '精车', '组定位 M_orig 保留 query');
      assert.strictEqual(r2.pref.only_changed, true, '组定位 M_orig 保留 only_changed');
      assert.strictEqual(r2.pref.baseline, true, '组定位 M_orig 仅开启 baseline 露出原资源泳道');
      // 场景 3：定位 M_out（成员在 sourceFilter 外，但匹配 query='精车' 且已变更）-> 仅关 limit，保留 query 与 only_changed
      const r3 = await runGroupFocus({ mode: 'machine', baseline: false, only_changed: true, query: '精车', result_tab: 'capacity' }, mOut);
      assert.strictEqual(r3.limit, false, '组定位 M_out 仅放宽遮挡的 limit');
      assert.strictEqual(r3.pref.query, '精车', '组定位 M_out 保留 query');
      assert.strictEqual(r3.pref.only_changed, true, '组定位 M_out 保留 only_changed');
      // 场景 4：搜原设备名定位 M_orig（成员只在原侧、搜索词只命中原侧执行主体）-> 要开 baseline，搜索词按含原侧的口径判断，命中就保留
      const r4 = await runGroupFocus({ mode: 'machine', baseline: false, only_changed: true, query: 'M_orig旧床', result_tab: 'capacity' }, mOrig);
      assert.strictEqual(r4.pref.baseline, true, '组定位 M_orig 开启 baseline 露出原资源泳道');
      assert.strictEqual(r4.pref.query, 'M_orig旧床', '组定位要开 baseline 时，只命中原侧执行主体的搜索词不被清空');
      assert.strictEqual(r4.pref.only_changed, true, '组定位 M_orig 保留 only_changed');
      // 场景 5：混合组 M2——tM2 当前侧在 M2、没变更；tX 只有原侧在 M2、已变更，原侧操作工是李四。勾着「仅变更」搜李四定位 M2：
      //   先按仅变更留下 tX（只在原侧），要开对照，搜索词按含原侧执行主体的口径命中李四，搜索词保留，只开 baseline。
      const o2 = h.reference(4316);
      const tX = mkTrialOp(4, b1, 'B1', '精车', '2026-10-12T14:00:00', '2026-10-12T16:00:00', m1, 'M1车床', '2026-10-12T14:00:00', '2026-10-12T16:00:00', m2, 'M2车床', true);
      tX.original = { ...tX.original, operator_ref: o2, operator_label: '李四' };
      const mixedData = { ...tgData, task_count: 4, tasks: [...tgData.tasks, tX],
        resources: { ...trialResources, operators: [...trialResources.operators, { ref: o2, business_code: 'O2', label: '李四' }] } };
      const r5 = await runGroupFocus({ mode: 'machine', baseline: false, only_changed: true, query: '李四', result_tab: 'capacity' }, m2, mixedData);
      assert.deepEqual([r5.pref.query, r5.pref.baseline, r5.pref.only_changed, r5.limit], ['李四', true, true, true],
        '混合组勾着仅变更定位：留下的变更成员只在原侧，搜索词按打开对照后的口径命中原侧执行主体，不被误清，只开 baseline');
    } finally {
      TrialViewState.useView = origUseView;
    }

    // 3b) TrialWorkspace 窄屏双层视口揭示 + 抽屉正交（结果表点击工序抑制抽屉抢滚，画布点击正常聚焦抽屉）
    const origUseQuery = SessionQuery.useQuery;
    const reqSummary = { value: 2, known_subtotal: 2, unknown_count: 0, total_count: 3 };
    const zeroDelta = { value: 0, reason: null };
    const trialWorkspaceData = {
      ...tgData,
      base: { plan_ref: planRef },
      base_identity: { kind: 'official', plan_ref: planRef, display_name: '正式计划', version: 2 },
      baseline: { version: 2 },
      baseline_freshness: { current: true, current_official: { version: 2 } },
      time_scope: { start: '2026-10-12T08:00:00', end: '2026-10-12T14:00:00' },
      derivation: null,
      write_context: { write_token: 'w'.repeat(32), expires_at: '2099-01-01T00:00:00Z', capabilities: { 'trial.save': true, 'trial.discard': true } },
      validation: { constraints_status: 'valid', issues: [] },
      unplanned_operations: [],
      change_history: [],
      impacts: [],
      impact_summary: { total_batches: 0, improved: 0, degraded: 0, unchanged: 0, newly_overdue: 0, still_overdue: 0 },
      capacity: {
        start: '2026-10-12T08:00:00', end: '2026-10-12T14:00:00',
        resource_common: { machine: { state: 'available', issues: [], unknown_workload_count: 0 }, operator: { state: 'available', issues: [], unknown_workload_count: 0 } },
        resources: [{ resource_type: 'machine', resource_ref: m1, arranged_hours: 2, overlap_hours: 0, outside_available_hours: 0, segments: [], window_metrics: { state: 'available', available_hours: 8, occupied_hours: 2, summed_load_hours: 2, overlap_hours: 0, utilization_ratio: 0.25, demand_ratio: 0.25, unknown_days: 0, issues: [] }, calendar: { windows: [], downtime_windows: [], normal_effective_hours: 8, urgent_effective_hours: 8 } }],
      },
      comparison: {
        delivery_summary: { state: 'available', overdue_count: 0, total_tardiness_hours: 0, known_overdue_count: 0, known_tardiness_hours: 0, unknown_due_count: 0, closed_out_batch_count: 0, completed_actual_batch_count: 0 },
        before_delivery_summary: { state: 'available', overdue_count: 0, total_tardiness_hours: 0, known_overdue_count: 0, known_tardiness_hours: 0, unknown_due_count: 0, closed_out_batch_count: 0, completed_actual_batch_count: 0 },
        changed_operations: 2, moved_operations: 1, changeovers: 0, changeover_reason: null,
        preparation_common: {
          before: { scheduled_setup_hours: reqSummary, unplanned_setup_hours: reqSummary, deferred_setup_hours: reqSummary, pending_setup_hours: reqSummary, scheduled_processing_hours: reqSummary, unplanned_processing_hours: reqSummary, deferred_processing_hours: reqSummary, pending_processing_hours: reqSummary },
          after: { scheduled_setup_hours: reqSummary, unplanned_setup_hours: reqSummary, deferred_setup_hours: reqSummary, pending_setup_hours: reqSummary, scheduled_processing_hours: reqSummary, unplanned_processing_hours: reqSummary, deferred_processing_hours: reqSummary, pending_processing_hours: reqSummary },
          deltas: { scheduled_setup_hours: zeroDelta, unplanned_setup_hours: zeroDelta, deferred_setup_hours: zeroDelta, pending_setup_hours: zeroDelta, scheduled_processing_hours: zeroDelta, unplanned_processing_hours: zeroDelta, deferred_processing_hours: zeroDelta, pending_processing_hours: zeroDelta },
          role_totals: { before: { retained: { count: 0 }, execution: { count: 0 }, completed: { count: 0 } }, after: { retained: { count: 0, setup_standard_hours: reqSummary, processing_standard_hours: reqSummary }, execution: { count: 0, setup_standard_hours: reqSummary, processing_standard_hours: reqSummary }, completed: { count: 0, setup_standard_hours: reqSummary, processing_standard_hours: reqSummary } } },
          closed_out_operations: [],
        },
        changeover_common: { before: { count: 0, known_count: 0, unknown_count: 0, changed_machine_count: 0, conflict_count: 0, issues: [], events: [] }, after: { count: 0, known_count: 0, unknown_count: 0, changed_machine_count: 0, conflict_count: 0, issues: [], events: [] } },
      },
    };
    const trialResult = { meta: { as_of: '2026-10-12T07:00:00', snapshot_ref: 't'.repeat(32) }, data: trialWorkspaceData, warnings: [] };
    let trialPref = { mode: 'machine', baseline: false, only_changed: false, query: '', result_tab: 'tasks' };
    TrialViewState.useView = () => {
      const [, bump] = React.useReducer(n => n + 1, 0);
      return { value: trialPref, error: null, pending: false, change(p) { trialPref = { ...trialPref, ...p }; bump(); return true; }, reset() { return true; } };
    };
    SessionQuery.useQuery = () => ({ result: trialResult, shown: trialResult, loading: false, error: null, reload() {}, reloadAndWait: async () => trialResult });
    const scrollLog = [];
    try {
      const tw = h.mount(TrialWorkspace, {
        initialTarget: { draft_ref: draftRef },
        onNavigate() {}, renderAdoption: () => null, onTargetChange() {},
      });
      await tw.settle();
      const ttBoard = h.walk(tw.tree).find(n => n.props && n.props.className === 'tt-board');
      ttBoard.dom.clientWidth = 1000;
      ttBoard.dom.clientHeight = 200;
      ttBoard.dom.scrollIntoView = opts => scrollLog.push({ who: 'board', opts });
      ttBoard.dom.querySelector = selector => {
        if (selector === '.tt-corner') return { getBoundingClientRect: () => ({ width: 160 }) };
        if (selector === '.tt-axis') return { offsetHeight: 52 };
        if (selector.startsWith('[data-trial-bar-key="') || selector.startsWith('[data-trial-group="')) {
          return {
            offsetTop: 260, offsetHeight: 56,
            getBoundingClientRect: () => ({ top: 260, height: 56 }),
            closest: () => ({ offsetTop: 260, offsetHeight: 56, getBoundingClientRect: () => ({ top: 260, height: 56 }) }),
          };
        }
        return null;
      };
      // 从结果表「全部安排」点击 tM1 -> 抽屉挂载但被抑制 scrollIntoView & focus，仅 .tt-board 完成板内 + 页面揭示
      scrollLog.length = 0;
      const resultBtn = h.walk(tw.tree).find(n => n.type === 'button' && h.text(n) === 'B1 · 精车 10');
      resultBtn.props.onClick(clickEvt());
      await new Promise(resolve => setImmediate(resolve));
      tw.update();
      const detailAside = h.walk(tw.tree).find(n => n.type === 'aside' && n.props && n.props.id === 'trial-gantt-detail');
      assert(detailAside, '结果表点击工序后详情抽屉已打开');
      detailAside.dom.scrollIntoView = opts => scrollLog.push({ who: 'detail', opts });
      const detailHeading = h.walk(detailAside).find(n => n.type === 'h3');
      detailHeading.dom.focus = () => scrollLog.push({ who: 'detail-focus' });
      await tw.settle();
      assert(ttBoard.dom.scrollTop > 0, 'TrialResults 点击工序完成 .tt-board 板内纵向定位');
      assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], 'TrialResults 点击工序仅揭示画板，抑制同次抽屉抢滚');
      // 工具栏「定位」按钮与 L 键同样揭示画板，不触发抽屉抢滚
      scrollLog.length = 0;
      ttBoard.dom.scrollTop = 0;
      h.walk(tw.tree).find(n => n.type === 'button' && n.props['aria-label'] === '定位选中工序').props.onClick(clickEvt());
      await tw.settle();
      assert(ttBoard.dom.scrollTop > 0, '试调工具栏「定位」完成板内滚动');
      assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], '试调工具栏「定位」仅揭示画板');
      scrollLog.length = 0;
      ttBoard.dom.scrollTop = 0;
      h.walk(tw.tree).find(n => n.type === 'section' && n.props['aria-label'] === '试调甘特').props.onKeyDown(keyEvt('l'));
      await tw.settle();
      assert(ttBoard.dom.scrollTop > 0, '试调 L 键完成板内滚动');
      assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], '试调 L 键仅揭示画板');
      // 搜索藏住选中工序 -> 点「显示并定位选中工序」按钮揭示画板且不抢滚抽屉
      h.walk(tw.tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索试调工序').props.onChange({ target: { value: 'NO-MATCH' } });
      await tw.settle();
      scrollLog.length = 0;
      ttBoard.dom.scrollTop = 0;
      h.walk(tw.tree).find(n => n.type === 'button' && h.text(n) === '显示并定位选中工序').props.onClick(clickEvt());
      await tw.settle();
      assert(ttBoard.dom.scrollTop > 0, '「显示并定位选中工序」完成板内滚动');
      assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], '「显示并定位选中工序」仅揭示画板');
      // 点击甘特画布柱条 -> 恢复既有抽屉聚焦 + scrollIntoView 契约，画板不抢滚
      scrollLog.length = 0;
      const barBtn = h.walk(tw.tree).find(n => n.type === 'button' && n.props['data-task-ref'] === tM1.task_ref);
      barBtn.props.onClick(clickEvt());
      await tw.settle();
      assert.deepEqual(scrollLog, [{ who: 'detail-focus' }, { who: 'detail', opts: { block: 'nearest' } }], '试调甘特点击柱条查看详情保持抽屉聚焦与揭示，画板不抢滚');
      // 切到「资源占用」点组定位 -> 仅画板 scrollIntoView
      h.walk(tw.tree).find(n => n.props && n.props.id === 'tt-result-tab-capacity').props.onClick(clickEvt());
      await tw.settle();
      scrollLog.length = 0;
      ttBoard.dom.scrollTop = 0;
      const capGroupBtn = h.walk(tw.tree).find(n => n.type === 'button' && h.text(n).includes('M1车床'));
      capGroupBtn.props.onClick(clickEvt());
      await tw.settle();
      assert(ttBoard.dom.scrollTop > 0, '资源占用表组定位完成板内滚动');
      assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], '资源占用表组定位仅揭示画板');
      tw.unmount();
    } finally {
      TrialViewState.useView = origUseView;
      SessionQuery.useQuery = origUseQuery;
    }
  }

  // 4) 计划甘特（PlanWorkspace + PlanGantt）：
  //    - 窄屏点击柱条仅触发抽屉 scrollIntoView，画板不抢滚；
  //    - 工具栏「定位选中任务」、L 键、详情抽屉完整工艺路线定位均完成板内滚动 + 画板 scrollIntoView，抽屉不抢滚。
  {
    const planData = h.processFixture();
    const baseTask = planData.tasks[0];
    const fillers = [];
    for (let i = 1; i <= 5; i++) {
      const mRef = h.reference(4410 + i);
      planData.resources.push({ ref: mRef, business_code: '0-M' + i, label: '0-Machine ' + i });
      fillers.push({ ...baseTask, task_ref: h.reference(4420 + i), operation_ref: h.reference(4430 + i), machine_ref: mRef, machine_label: '0-Machine ' + i, batch_id: 'B-FILL-' + i });
    }
    planData.tasks = [...fillers, ...planData.tasks];
    planData.task_count = planData.tasks.length;
    const targetOp1 = planData.tasks[5], targetOp2 = planData.tasks[6];
    const planResult = { data: planData, meta: { as_of: '2026-05-11T12:00:00', snapshot_ref: 'p'.repeat(32) }, warnings: [] };
    const origUseQuery = SessionQuery.useQuery;
    const origUseSnapshot = WorkbenchPageContext.useSnapshot;
    SessionQuery.useQuery = (_read, deps) => {
      const res = deps[0] === planData.plan.plan_ref ? planResult : { data: { plans: [planData.plan], page: { has_more: false } }, warnings: [] };
      return { loading: false, error: null, reload() {}, result: res, shown: res };
    };
    WorkbenchPageContext.useSnapshot = () => {};
    const stack = detailStack(900);
    const scrollLog = [];
    try {
      const pw = h.mount(PlanWorkspace, {
        view: 'gantt', initialContext: { plan_ref: planData.plan.plan_ref }, onNavigate() {}, renderTrial: () => null,
      });
      await pw.settle();
      const boardNode = h.walk(pw.tree).find(n => n.props && n.props['data-plan-scroll']);
      boardNode.dom.clientWidth = 1000;
      boardNode.dom.clientHeight = 160;
      boardNode.dom.scrollIntoView = opts => scrollLog.push({ who: 'board', opts });
      // 4a) 点击画布柱条 -> 窄屏下抽屉挂载并仅触发抽屉 scrollIntoView，画板不抢滚
      const op1Bar = h.walk(pw.tree).find(n => n.type === 'button' && n.props['data-plan-task'] === targetOp1.task_ref);
      op1Bar.props.onClick(clickEvt());
      pw.update();
      const detailAside = h.walk(pw.tree).find(n => n.type === 'aside' && n.props && n.props.id === 'plan-gantt-detail');
      assert(detailAside, '计划甘特点击柱条打开详情抽屉');
      detailAside.dom.scrollIntoView = opts => scrollLog.push({ who: 'detail', opts });
      await pw.settle();
      assert.deepEqual(scrollLog, [{ who: 'detail', opts: { block: 'nearest' } }], '计划甘特点击柱条查看详情仅滚向抽屉，画板不抢滚');
      // 4b) 点工具栏「定位选中任务」、按 L 键、点详情抽屉完整工艺路线 -> 均完成板内滚动 + 画板 scrollIntoView，抽屉不抢滚
      scrollLog.length = 0;
      boardNode.dom.scrollTop = 0;
      h.walk(pw.tree).find(n => n.type === 'button' && n.props['aria-label'] === '定位选中任务').props.onClick(clickEvt());
      await pw.settle();
      assert(boardNode.dom.scrollTop > 0, '计划甘特工具栏「定位选中任务」完成板内滚动');
      assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], '计划甘特工具栏定位揭示画板');
      scrollLog.length = 0;
      boardNode.dom.scrollTop = 0;
      h.walk(pw.tree).find(n => n.props && n.props['data-plan-gantt']).props.onKeyDown(keyEvt('l'));
      await pw.settle();
      assert(boardNode.dom.scrollTop > 0, '计划甘特 L 键完成板内滚动');
      assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], '计划甘特 L 键揭示画板');
      scrollLog.length = 0;
      boardNode.dom.scrollTop = 0;
      const routeOp2 = h.walk(pw.tree).find(n => n.props && n.props['data-gantt-route-node'] === targetOp2.task_ref);
      h.walk(routeOp2).find(n => n.type === 'button').props.onClick(clickEvt());
      await pw.settle();
      assert(boardNode.dom.scrollTop > 0, '计划甘特工艺路线定位完成板内滚动');
      assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], '计划甘特工艺路线定位仅揭示画板，不抢滚抽屉');
      pw.unmount();
    } finally {
      SessionQuery.useQuery = origUseQuery;
      WorkbenchPageContext.useSnapshot = origUseSnapshot;
      stack.restore();
    }
  }

  // 5) R7-A3 / R7-A4 / Task C 回归：
  //    - 候选甘特：resourceFocus 提升为状态，点击跨资源 onRelated 清除 resourceFocus 并同步删除 remembered 中的 resource_kind/resource_ref；
  //      范围外 lastOperation 不提前清空 query，待重读到达确认被遮挡时才清，匹配时保留；切候选清除 resourceFocus；
  //    - 正式计划甘特：selectRelated 匹配 query 时保留，不匹配时才清；
  //    - 现场实际甘特：工具栏「定位选中工序」与 L 键按未筛选 taskIndex 准入，隐藏于「待报工」筛选下可直接点击或按 L 最小放宽定位；
  //    - 跨页显式定位（ActualGanttWorkspace / PlanWorkspace / RunCandidateWorkspace）：等待 scrollRestored === true 后才触发一次 revealBoardInPage 并 consumeLocateBoard，
  //      且抑制同次窄屏详情抽屉首次挂载抢滚；
  //    - B 档：ActualGanttModel 组标题行不重复挂 collapsed 字段。
  {
    const WorkbenchPageContext = h.module('WorkbenchPageContext.jsx');
    const RunCandidateAPI = h.module('RunCandidateAPI.js');
    const RunCandidateAnalysisAPI = h.module('RunCandidateAnalysisAPI.js');
    const ActualGanttModel = h.module('ActualGanttModel.js');
    const clickEvt = () => ({ preventDefault() {}, stopPropagation() {} });
    const keyEvt = key => ({ key, defaultPrevented: false, ctrlKey: false, metaKey: false, altKey: false, target: { closest: () => null }, preventDefault() {}, stopPropagation() {} });
    // 首挂前安装 scrollIntoView spy（早于任何 useLayoutEffect / useEffect），确保首次挂载抽屉或画板若抢滚必被当场捕获。
    const installScrollSpy = (match, log, boardBox = { clientWidth: 756, clientHeight: 160 }) => {
      const origCreate = React.createElement;
      const hooked = new WeakSet();
      React.createElement = function (type, props, ...children) {
        if (props && props.ref && typeof props.ref === 'object' && !hooked.has(props.ref)) {
          const who = match(type, props);
          if (who) {
            hooked.add(props.ref);
            let current = props.ref.current;
            const patch = node => {
              if (node && !node.__r8ScrollSpied) {
                node.__r8ScrollSpied = true;
                if (who === 'board') { node.clientWidth = boardBox.clientWidth; node.clientHeight = boardBox.clientHeight; }
                node.scrollIntoView = opts => log.push({ who, opts });
              }
            };
            patch(current);
            Object.defineProperty(props.ref, 'current', {
              configurable: true,
              get: () => current,
              set: value => { current = value; patch(value); },
            });
          }
        }
        return origCreate.call(this, type, props, ...children);
      };
      return () => { React.createElement = origCreate; };
    };

    // 5a) 候选甘特 R7-A3 + R7-A4
    {
      const runRef = h.reference(4500), candA = h.reference(4501), candB = h.reference(4502);
      const b1 = h.reference(4510), b2 = h.reference(4511);
      const m1 = h.reference(4520), m2 = h.reference(4521), o1 = h.reference(4522);
      const mkTask = (idx, batchRef, batchLabel, proc, mRef, mLabel, start, end) => ({
        row_ref: h.reference(4530 + idx), operation_ref: h.reference(4540 + idx),
        batch_ref: batchRef, batch_label: batchLabel, part_label: '轴', sequence: idx * 10, process_label: proc, piece_id: null,
        quantity: 5, batch_quantity: 5, quantity_reason: null, quantity_basis: 'batch',
        start, end, source: 'internal', retention_reason: 'none', status: 'scheduled',
        machine: { ref: mRef, label: mLabel }, operator: { ref: o1, label: '张三' }, supplier: null,
        occupied_machine_refs: [mRef], occupied_operator_refs: [o1], occupied_segments: [], data_gaps: [],
        execution_at_generation: { target_quantity: 5, known_completed_quantity: 0, remaining_quantity: 5, execution_state: 'unreported', data_quality: 'complete', target_basis: 'batch', first_actual_start: null, confirmed_finish: null, unknown_record_count: 0, records_complete: true, quantity_complete: true, completion_basis: null },
        operation_effort: {
          source: 'internal', quantity_basis: 'batch', target_quantity: 5, execution_quantity_basis: 'batch',
          execution_target_quantity: 5, remaining_quantity: 5, setup_standard_hours: 0.5, processing_standard_hours: 1.5,
          required_standard_hours: 2, setup_state: 'pending', requirement_role: 'new_schedule',
          external_cycle_days: null, external_group_id: null, external_merge_mode: null, effort_basis: 'runtime_requirement_v1',
          data_gaps: [], state: 'complete', allocation_state: 'new_schedule',
          evidence_source: { kind: 'run', run_ref: runRef },
          standard: { basis: 'archived_operation_standard', setup_standard_hours: 0.5, unit_standard_hours: 0.3, target_quantity: 5, remaining_quantity: 5, standard_total_hours: 2, state: 'complete', reason: null, evidence_source: { kind: 'admission', run_ref: runRef } },
        },
        reason: null,
      });
      const t1 = mkTask(1, b1, 'B-FOCUS', '粗车', m1, '1号车床', '2026-10-12T08:00:00', '2026-10-12T10:00:00');
      const t2 = mkTask(2, b1, 'B-FOCUS', '精车', m2, '2号车床', '2026-10-12T10:00:00', '2026-10-12T12:00:00');
      const mkRes = (cRef, tasks, scope = { range_start: null, range_end: null }) => ({
        meta: { as_of: '2026-10-12T07:00:00', snapshot_ref: 'f'.repeat(32) },
        warnings: [],
        data: {
          candidate: { candidate_ref: cRef, run_ref: runRef, label: cRef === candB ? '候选B' : '候选A', status: 'completed', task_count: tasks.length },
          generation: {
            run_ref: runRef, accepted_at: '2026-10-12T06:00:00', finished_at: '2026-10-12T06:01:00',
            input: { start_date: '2026-10-12', end_date: '2026-10-14', search_depth_tier: 'standard', material_strategy: 'soft', ready_check: true, missing_resource_policy: 'auto_assign', completed_policy: 'keep', hold_window: null },
            algorithm: { mode_label: '混合', strategy_label: '默认', primary_objective: 'min_overdue', target_objectives: ['min_overdue'], origin: { search_objective: 'min_overdue', phase: 'construct', strategy: 'priority_first', dispatch_mode: 'sgs', dispatch_rule: 'slack' }, representative_objectives: ['min_overdue'], first_found_seq: 10 },
            baseline: { version: 1, captured_at: '2026-10-12T06:00:00', captured_task_count: tasks.length },
          },
          blocked_reasons: [],
          time_scope: scope,
          task_span: { start: '2026-10-12T08:00:00', end: '2026-10-12T12:00:00' },
          candidate_task_count: 2,
          task_count: tasks.length,
          unplanned_operation_count: 0,
          tasks,
          unplanned_operations: [],
          delivery_risks: {
            summary: { state: 'available', overdue_count: 0, total_tardiness_hours: 0, known_overdue_count: 0, known_tardiness_hours: 0, known_due_count: 1, batch_count: 1, closed_out_batch_count: 0, completed_actual_batch_count: 0 },
            issues: [],
            items: [{ batch_ref: b1, batch_id: 'B-FOCUS', part_no: 'P1', part_label: '轴', quantity: 5, operation_count: 2, scheduled_operation_count: 2, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, completion_state: 'complete', due_date: '2026-10-15', due_state: 'specified', due_issue: null, planned_finish: '2026-10-12T12:00:00', risk: 'on_time', delay_hours: 0, delivery_source: 'planned', last_operations: [{ row_ref: t2.row_ref, sequence: 20, process_label: '精车', piece_id: null }], issues: [] }],
            items_complete: true,
          },
          gantt_graph: {
            state: 'available', reason: null, scope: 'full_candidate',
            nodes: [
              { task_ref: t1.row_ref, operation_ref: t1.operation_ref, batch_id: 'B-FOCUS', piece_id: null, sequence: 10, process_label: '粗车', start: t1.start, end: t1.end, predecessor_operation_refs: [] },
              { task_ref: t2.row_ref, operation_ref: t2.operation_ref, batch_id: 'B-FOCUS', piece_id: null, sequence: 20, process_label: '精车', start: t2.start, end: t2.end, predecessor_operation_refs: [t1.operation_ref] },
            ],
            critical_task_refs: [t1.row_ref, t2.row_ref],
            critical_edges: [{ from_task_ref: t1.row_ref, to_task_ref: t2.row_ref, edge_type: 'process' }],
          },
        },
      });
      const origCatalog = RunCandidateAPI.catalog, origWorkspace = RunCandidateAPI.workspace, origAnalysis = RunCandidateAnalysisAPI.analysis;
      const stack = detailStack(900);
      let holdScopeRead = null;
      RunCandidateAPI.catalog = async () => ({ meta: { snapshot_ref: 'c'.repeat(32) }, warnings: [], data: { candidate_count: 2, catalog_complete: true, page: { number: 1, pages: 1 }, candidates: [{ candidate_ref: candA, label: '候选A', status: 'completed', task_count: 2, metrics: { overdue_count: { value: 0 }, total_tardiness_hours: { value: 0 }, makespan_hours: { value: 4 } } }, { candidate_ref: candB, label: '候选B', status: 'completed', task_count: 2, metrics: { overdue_count: { value: 0 }, total_tardiness_hours: { value: 0 }, makespan_hours: { value: 4 } } }] } });
      RunCandidateAPI.workspace = async (cRef, scope) => {
        if (scope && scope.range_start) return mkRes(cRef, [t1], scope);
        if (holdScopeRead) return new Promise(resolve => { const fn = holdScopeRead; holdScopeRead = null; fn(() => resolve(mkRes(cRef, [t1, t2]))); });
        return mkRes(cRef, [t1, t2]);
      };
      const zMetric = { state: 'available', value: 0, known_subtotal: 0, unknown_count: 0, total_count: 1, reason: null, closed_out_batch_count: 0, completed_actual_batch_count: 0 };
      const bFinish = { last_operations: [t2], delivery_source: 'planned', risk: 'on_time', planned_finish: t2.end, partial_planned_finish: null, delay_hours: 0, scheduled_operation_count: 2, operation_count: 2, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, completion_state: 'complete', due_date: '2026-10-15', due_state: 'specified', due_issue: null, issues: [] };
      RunCandidateAnalysisAPI.analysis = async cRef => ({
        meta: { snapshot_ref: 'a'.repeat(32) }, warnings: [],
        data: {
          candidate_ref: cRef, run_ref: runRef, batch_count: 1,
          baseline: { available: true, comparison_available: true, reason: null },
          operations: { operation_count: 2, changed_operation_refs: [t1.operation_ref] },
          metrics: { overdue_count: zMetric, total_tardiness_hours: zMetric, changed_operation_count: zMetric, machine_change_count: zMetric },
          before_metrics: { overdue_count: zMetric, total_tardiness_hours: zMetric },
          delivery_metric_deltas: { overdue_count: { state: 'available', value: 0, reason: null }, total_tardiness_hours: { state: 'available', value: 0, reason: null } },
          batches: [{ batch_ref: b1, batch_id: 'B-FOCUS', part_label: '轴', after: bFinish, before: bFinish, delay_delta_hours: 0, delivery_comparable: true }],
        },
      });
      const remembered = [], scrollLog = [];
      // 入口定位、跨页揭示与刷新重试都不是用户改侧栏记忆键：整段不解开侧栏锁。
      let consumed = 0, unlocked = 0, setHostLocate;
      const countUnlock = () => { unlocked += 1; };
      function CandidateLocateHost({ initialContext }) {
        const [loc, setLoc] = React.useState({ scrollRestored: false, locateBoard: true });
        setHostLocate = setLoc;
        const consume = React.useCallback(() => { consumed += 1; setLoc(p => ({ ...p, locateBoard: false })); }, []);
        return React.createElement(WorkbenchPageContext.Provider, { remember: v => remembered.push(JSON.parse(JSON.stringify(v))), scrollRestored: loc.scrollRestored, savedScroll: () => false, locateBoard: loc.locateBoard, consumeLocateBoard: consume, unlockSidebar: countUnlock },
          React.createElement(RunCandidateWorkspace, {
            view: 'gantt', initialContext, onNavigate() {}, renderAdoption: () => null, renderTrial: () => null, navigation: null,
            runHistoryReturn: { view: 'analysis', context: {} },
          }));
      }
      const restoreCandSpy = installScrollSpy((type, props) => (
        props['data-candidate-gantt-scroll'] ? 'board'
          : type === 'aside' && props['aria-label'] === '候选工序详情' ? 'detail' : null
      ), scrollLog, { clientWidth: 756, clientHeight: 40 });
      try {
        const cm = h.mount(CandidateLocateHost, { initialContext: { run_ref: runRef, candidate_ref: candA, resource_kind: 'machine', resource_ref: m1, selected_row_ref: t1.row_ref, operation_ref: t1.operation_ref } });
        await cm.settle();
        const board = h.walk(cm.tree).find(n => n.props && n.props['data-candidate-gantt-scroll']);
        const aside = h.walk(cm.tree).find(n => n.type === 'aside' && n.props && n.props['aria-label'] === '候选工序详情');
        assert(aside, 'R8-B6 候选甘特：跨页定位目标详情抽屉已挂载');
        assert.deepEqual(scrollLog, [], 'R7-A4 候选甘特：scrollRestored=false 前不揭示画板且窄屏抽屉首挂不抢滚');
        assert.strictEqual(board.dom.scrollTop, 0, 'R8-A5 候选甘特：scrollRestored=false 前画板 scrollTop 未被提前改写');
        assert.strictEqual(board.dom.scrollLeft, 0, 'R8-A5 候选甘特：scrollRestored=false 前画板 scrollLeft 未被提前改写');
        assert.strictEqual(consumed, 0, 'R7-A4 候选甘特：scrollRestored=false 前不消费 locateBoard');
        assert.strictEqual(remembered.at(-1).resource_kind, 'machine');
        assert.strictEqual(remembered.at(-1).resource_ref, m1);
        setHostLocate(p => ({ ...p, scrollRestored: true }));
        await cm.settle();
        assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], 'R7-A4 候选甘特：scrollRestored=true 后揭示画板一次且抽屉未抢滚');
        assert.strictEqual(consumed, 1, 'R7-A4 候选甘特：locateBoard 一次性消费');
        assert.strictEqual(unlocked, 0, '候选甘特入口定位与 scrollRestored 后揭示画板不解开侧栏锁');
        // 点击工艺路线中占用 m2 的 t2 -> 自动清除 resourceFocus（记住的快照也删除 resource_kind / resource_ref）
        scrollLog.length = 0;
        const routeT2 = h.walk(cm.tree).find(n => n.props && n.props['data-gantt-route-node'] === t2.row_ref);
        h.walk(routeT2).find(n => n.type === 'button').props.onClick(clickEvt());
        await cm.settle();
        assert.strictEqual(remembered.at(-1).resource_kind, undefined, 'R7-A3 候选甘特跨资源 onRelated 清除 remembered.resource_kind');
        assert.strictEqual(remembered.at(-1).resource_ref, undefined, 'R7-A3 候选甘特跨资源 onRelated 清除 remembered.resource_ref');
        assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], 'R7-A3 候选甘特跨资源 onRelated 放宽后完成画板揭示');
        assert(board.dom.scrollTop > 0, 'R8-B6 候选甘特跨资源 onRelated 画板滚到第 2 台设备行');
        assert.strictEqual(unlocked, 0, '候选甘特跨资源 onRelated 只放宽资源焦点（不是侧栏记忆键）、没清搜索词，不解开侧栏锁');
        cm.unmount();

        // 范围外 lastOperation：未读回前不提前清 query；读回后匹配则保留，不匹配则清
        const oow = h.mount(RunCandidateWorkspace, {
          view: 'delay',
          initialContext: { run_ref: runRef, candidate_ref: candA, range_start: '2026-10-12T08:00:00', range_end: '2026-10-12T09:30:00', query: 'B-FOCUS' },
          onNavigate() {}, renderAdoption: () => null, renderTrial: () => null, navigation: null,
          runHistoryReturn: { view: 'analysis', context: {} },
        });
        await oow.settle();
        const searchVal = () => h.walk(oow.tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索候选工序').props.value;
        assert.strictEqual(searchVal(), 'B-FOCUS');
        let releaseRead = null;
        holdScopeRead = fn => { releaseRead = fn; };
        h.walk(oow.tree).find(n => n.type === 'button' && String(n.props['aria-label']).startsWith('定位末端工序 B-FOCUS')).props.onClick(clickEvt());
        await oow.settle();
        assert(releaseRead, '范围外 lastOperation 发起完整范围重读');
        assert.strictEqual(searchVal(), 'B-FOCUS', 'R7-A3 范围外 lastOperation 重读未返回前绝不提前清空 query');
        releaseRead();
        await oow.settle();
        assert.strictEqual(searchVal(), 'B-FOCUS', 'R7-A3 重读返回后目标匹配 query 时保留 query');
        oow.unmount();

        // R10-A1：首读报错后点刷新重试，入口的跨页定位留到读回后结算：报错期间不消费 locateBoard，读回并在 scrollRestored 后揭示画板一次。
        const failure = h.module('shared/contract/kit.js').failure, readsOk = RunCandidateAPI.workspace;
        let failFirstRead = true;
        RunCandidateAPI.workspace = async (cRef, scope) => {
          if (failFirstRead) { failFirstRead = false; throw failure('候选方案读取失败。'); }
          return readsOk(cRef, scope);
        };
        consumed = 0; scrollLog.length = 0;
        const retry = h.mount(CandidateLocateHost, { initialContext: { run_ref: runRef, candidate_ref: candA, selected_row_ref: t1.row_ref, operation_ref: t1.operation_ref } });
        await retry.settle();
        assert(h.text(retry.tree).includes('候选方案读取失败'), 'R10-A1 候选甘特：首读报错');
        assert.strictEqual(consumed, 0, 'R10-A1 候选甘特：首读报错期间不消费 locateBoard');
        h.walk(retry.tree).find(n => n.type === 'button' && n.props['aria-label'] === '刷新候选方案').props.onClick(clickEvt());
        await retry.settle();
        assert.strictEqual(remembered.at(-1).selected_row_ref, t1.row_ref, 'R10-A1 候选甘特：刷新重试读回后选中入口工序');
        assert.deepEqual(scrollLog, [], 'R10-A1 候选甘特：scrollRestored=false 前不揭示画板');
        assert.strictEqual(consumed, 0, 'R10-A1 候选甘特：scrollRestored=false 前不消费 locateBoard');
        setHostLocate(p => ({ ...p, scrollRestored: true }));
        await retry.settle();
        assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], 'R10-A1 候选甘特：刷新重试读回后揭示画板一次');
        assert.strictEqual(consumed, 1, 'R10-A1 候选甘特：刷新重试读回后 locateBoard 一次性消费');
        assert.strictEqual(unlocked, 0, 'R10-A1 候选甘特：刷新重试与入口定位不解开侧栏锁');
        retry.unmount();
      } finally {
        restoreCandSpy();
        RunCandidateAPI.catalog = origCatalog;
        RunCandidateAPI.workspace = origWorkspace;
        RunCandidateAnalysisAPI.analysis = origAnalysis;
        stack.restore();
      }
    }

    // 5b) 正式计划甘特 R7-A3 (selectRelated query 最小放宽) + R7-A4 (scrollRestored 后 reveal + 抑制窄屏抽屉首次挂载抢滚)
    {
      const planData = h.processFixture();
      const targetOp1 = planData.tasks[0], targetOp2 = planData.tasks[1];
      const planResult = { data: planData, meta: { as_of: '2026-05-11T12:00:00', snapshot_ref: 'q'.repeat(32) }, warnings: [] };
      const origUseQuery = SessionQuery.useQuery;
      SessionQuery.useQuery = (_read, deps) => {
        const res = deps[0] === planData.plan.plan_ref ? planResult : { data: { plans: [planData.plan], page: { has_more: false } }, warnings: [] };
        return { loading: false, error: null, reload() {}, result: res, shown: res };
      };
      const stack = detailStack(900);
      const scrollLog = [];
      // 入口带未固定的外来 plan_ref（跨页钻取）：页内搜索与定位放宽搜索词都不解开侧栏锁。
      let consumed = 0, unlocked = 0, setPlanLocate;
      const countUnlock = () => { unlocked += 1; };
      function PlanLocateHost() {
        const [loc, setLoc] = React.useState({ scrollRestored: false, locateBoard: true });
        setPlanLocate = setLoc;
        const consume = React.useCallback(() => { consumed += 1; setLoc(p => ({ ...p, locateBoard: false })); }, []);
        return React.createElement(WorkbenchPageContext.Provider, { remember() {}, scrollRestored: loc.scrollRestored, savedScroll: () => false, locateBoard: loc.locateBoard, consumeLocateBoard: consume, unlockSidebar: countUnlock },
          React.createElement(PlanWorkspace, { view: 'gantt', initialContext: { plan_ref: planData.plan.plan_ref, selected_task_ref: targetOp1.task_ref }, onNavigate() {}, renderTrial: () => null }));
      }
      const restorePlanSpy = installScrollSpy((type, props) => (
        props['data-plan-scroll'] ? 'board'
          : type === 'aside' && props.id === 'plan-gantt-detail' ? 'detail' : null
      ), scrollLog, { clientWidth: 1000, clientHeight: 160 });
      try {
        const pm = h.mount(PlanLocateHost, {});
        await pm.settle();
        const board = h.walk(pm.tree).find(n => n.props && n.props['data-plan-scroll']);
        const detail = h.walk(pm.tree).find(n => n.type === 'aside' && n.props && n.props.id === 'plan-gantt-detail');
        assert(detail, 'R8-B6 计划甘特：跨页定位目标详情抽屉已挂载');
        assert.deepEqual(scrollLog, [], 'R7-A4 计划甘特：scrollRestored=false 前画板未揭示且抽屉首挂未抢滚');
        assert.strictEqual(board.dom.scrollTop, 0, 'R8-B6 计划甘特：scrollRestored=false 前画板 scrollTop 未被提前改写');
        assert.strictEqual(board.dom.scrollLeft, 0, 'R8-B6 计划甘特：scrollRestored=false 前画板 scrollLeft 未被提前改写');
        assert.strictEqual(consumed, 0);
        setPlanLocate(p => ({ ...p, scrollRestored: true }));
        await pm.settle();
        assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], 'R7-A4 计划甘特：scrollRestored=true 后揭示画板一次且抽屉未抢滚');
        assert.strictEqual(consumed, 1);
        // R7-A3: query 匹配目标工序时，点工艺路线 onRelated 保留 query；不匹配时才清空
        const searchInput = () => h.walk(pm.tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索批次、工序、设备、人员、外协供应商');
        searchInput().props.onChange({ target: { value: targetOp2.batch_id } });
        await pm.settle();
        const routeOp2 = h.walk(pm.tree).find(n => n.props && n.props['data-gantt-route-node'] === targetOp2.task_ref);
        h.walk(routeOp2).find(n => n.type === 'button').props.onClick(clickEvt());
        await pm.settle();
        assert.strictEqual(searchInput().props.value, targetOp2.batch_id, 'R7-A3 计划甘特 selectRelated 目标匹配 query 时保留 query');
        searchInput().props.onChange({ target: { value: 'NOMATCH-QUERY' } });
        await pm.settle();
        const routeOp1 = h.walk(pm.tree).find(n => n.props && n.props['data-gantt-route-node'] === targetOp1.task_ref);
        h.walk(routeOp1).find(n => n.type === 'button').props.onClick(clickEvt());
        await pm.settle();
        assert.strictEqual(searchInput().props.value, '', 'R7-A3 计划甘特 selectRelated 目标被 query 遮挡时最小清空 query');
        assert.strictEqual(unlocked, 0, '计划甘特停在未固定的外来版本里时，页内搜索与定位放宽搜索词都不解开侧栏锁');
        pm.unmount();
      } finally {
        restorePlanSpy();
        SessionQuery.useQuery = origUseQuery;
        stack.restore();
      }
    }

    // 5c) 现场实际甘特 R7-A3 (工具栏定位与 L 键按未筛选 taskIndex 准入) + R7-A4 (scrollRestored 后 reveal) + Task C (group row 无重复 collapsed)
    {
      const planRef = h.reference(4600), m1 = h.reference(4601), o1 = h.reference(4602);
      const t1Ref = h.reference(4611), t2Ref = h.reference(4612), r1Ref = h.reference(4621);
      const payload = {
        meta: { as_of: '2026-10-14T16:00:00', snapshot_ref: 'a'.repeat(32) },
        data: {
          plan: { plan_ref: planRef, display_name: '正式计划', version: 2, is_current_official: true },
          scope: { plan_ref: planRef }, task_count: 2,
          execution_summary: { complete: 0, reported: 1, pending: 1, average_finish_deviation_minutes: null },
          axis_span: { start: '2026-10-12T00:00:00', end: '2026-10-16T00:00:00' },
          resources: [{ kind: 'machine', ref: m1, business_code: 'M1', label: '车床1' }, { kind: 'operator', ref: o1, business_code: 'O1', label: '张三' }],
          gantt_graph: { state: 'available', reason: null, scope: 'full_plan', nodes: [], critical_task_refs: [], critical_edges: [] },
          items: [
            {
              task: { source: 'internal', task_ref: t1Ref, operation_ref: h.reference(4631), batch_id: 'B-R7', sequence: 10, process_label: '粗车', piece_id: null, quantity: 5, batch_quantity: 5, quantity_reason: null, machine_ref: m1, operator_ref: o1, start: '2026-10-12T08:00:00', end: '2026-10-12T10:00:00', event_kind: 'interval', duration_seconds: 7200, occupies_resources: true },
              execution: { execution_state: 'partial', known_completed_quantity: 2, remaining_quantity: 3, confirmed_finish: null, completion_basis: null, data_gaps: [], reports: [{ report_ref: r1Ref, report_no: 'R-R7-1', actual_start: '2026-10-14T10:00:00', actual_end: '2026-10-14T12:00:00', actual_machine_ref: m1, actual_operator_ref: o1, completed_quantity: 2, effective_processing_hours: 2, effective_processing_hours_exact: h.module('shared/hours.js').parseHours('2'), recorded_at: '2026-10-14T12:00:00', revision_count: 0, remark: '' }] },
              deviation: { complete: false, finish_late: false, unclosed: false, finish_deviation_minutes: null },
            },
            {
              task: { source: 'internal', task_ref: t2Ref, operation_ref: h.reference(4632), batch_id: 'B-R7', sequence: 20, process_label: '精车', piece_id: null, quantity: 5, batch_quantity: 5, quantity_reason: null, machine_ref: m1, operator_ref: o1, start: '2026-10-15T08:00:00', end: '2026-10-15T10:00:00', event_kind: 'interval', duration_seconds: 7200, occupies_resources: true },
              execution: { execution_state: 'unreported', known_completed_quantity: 0, remaining_quantity: 5, confirmed_finish: null, completion_basis: null, data_gaps: [], reports: [] },
              deviation: { complete: false, finish_late: false, unclosed: false, finish_deviation_minutes: null },
            },
          ],
        },
      };
      const prep = ActualGanttModel.prepare(payload.data, payload.meta.as_of);
      const layout = ActualGanttModel.layoutPrepared(ActualGanttModel.selectPrepared(ActualGanttModel.groupPrepared(prep, 'machine'), { query: '', late: 'all', feedback: 'all', onlySelected: false, selected: null }), {});
      const grpRow = layout.rows.find(r => r.kind === 'group');
      assert(!Object.prototype.hasOwnProperty.call(grpRow, 'collapsed'), 'Task C: 组标题行不再重复拷贝 collapsed 字段');
      assert.strictEqual(grpRow.group.collapsed, false, 'Task C: 组折叠态由 row.group.collapsed 单一持有');

      const origUseQuery = SessionQuery.useQuery;
      SessionQuery.useQuery = () => ({ result: payload, shown: payload, loading: false, error: null, status: 'ready', reload() {} });
      const scrollLog = [];
      let consumed = 0, unlocked = 0, setActLocate;
      const countUnlock = () => { unlocked += 1; };
      function ActualLocateHost() {
        const [loc, setLoc] = React.useState({ scrollRestored: false, locateBoard: true });
        setActLocate = setLoc;
        const consume = React.useCallback(() => { consumed += 1; setLoc(p => ({ ...p, locateBoard: false })); }, []);
        return React.createElement(WorkbenchPageContext.Provider, { remember() {}, scrollRestored: loc.scrollRestored, savedScroll: () => false, locateBoard: loc.locateBoard, consumeLocateBoard: consume, unlockSidebar: countUnlock },
          React.createElement(ActualGanttWorkspace, { initialContext: { plan_ref: planRef, task_ref: t1Ref, scope: { plan_ref: planRef } }, onNavigate() {} }));
      }
      try {
        const am = h.mount(ActualLocateHost, {});
        await am.settle();
        const board = h.walk(am.tree).find(n => n.props && n.props['data-actual-scroll']);
        board.dom.clientWidth = 1000; board.dom.clientHeight = 200;
        board.dom.scrollIntoView = opts => scrollLog.push({ who: 'board', opts });
        assert.deepEqual(scrollLog, [], 'R7-A4 现场实际甘特：scrollRestored=false 前不揭示画板');
        assert.strictEqual(consumed, 0);
        setActLocate(p => ({ ...p, scrollRestored: true }));
        await am.settle();
        assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], 'R7-A4 现场实际甘特：scrollRestored=true 后揭示画板一次');
        assert.strictEqual(consumed, 1);
        assert.strictEqual(unlocked, 0, '现场实际甘特入口定位与揭示画板不解开侧栏锁');
        // R7-A3: 选中已报工 t1，切到「待报工」隐藏 t1 -> 工具栏定位按钮仍可点且点击放宽 feedback；再切回待报工按 L 键同样放宽
        const feedbackSelect = () => h.walk(am.tree).find(n => n.type === 'select' && n.props['aria-label'] === '报工状态筛选');
        const locateBtn = () => h.walk(am.tree).find(n => n.type === 'button' && n.props['aria-label'] === '定位选中工序');
        feedbackSelect().props.onChange({ target: { value: 'unreported' } });
        await am.settle();
        assert.strictEqual(feedbackSelect().props.value, 'unreported');
        assert.strictEqual(unlocked, 0, '入口只带计划与来源任务时进单任务钻取态（scope.task_ref）：其中改报工状态筛选不解开侧栏锁');
        assert.strictEqual(locateBtn().props.disabled, false, 'R7-A3 选中工序被报工状态筛选隐藏时，工具栏「定位选中工序」仍可点');
        scrollLog.length = 0;
        locateBtn().props.onClick(clickEvt());
        await am.settle();
        assert.strictEqual(feedbackSelect().props.value, 'all', 'R7-A3 点击工具栏「定位选中工序」最小放宽遮挡的报工状态筛选');
        assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }]);
        feedbackSelect().props.onChange({ target: { value: 'unreported' } });
        await am.settle();
        scrollLog.length = 0;
        h.walk(am.tree).find(n => n.type === 'section' && n.props['aria-label'] === '现场实际甘特工作区').props.onKeyDown(keyEvt('l'));
        await am.settle();
        assert.strictEqual(feedbackSelect().props.value, 'all', 'R7-A3 快捷键 L 在筛选隐藏态下直接触发最小放宽定位');
        assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }]);
        am.unmount();

        // R10-A1：首次读取报错、甘特还没读出画面时点「刷新」重试，保留入口的待定位：报错期间不消费 locateBoard，
        // 读回并在 scrollRestored 后揭示画板一次。读取按刷新轮次（依赖里的 refresh）先报错、再读回。
        const readFailed = h.module('shared/contract/kit.js').failure('计划与现场记录读取失败。');
        SessionQuery.useQuery = (_load, deps) => deps[1] === 0
          ? { result: null, shown: null, loading: false, error: readFailed, status: 'error', reload() {} }
          : { result: payload, shown: payload, loading: false, error: null, status: 'ready', reload() {} };
        consumed = 0; scrollLog.length = 0;
        const retry = h.mount(ActualLocateHost, {});
        await retry.settle();
        assert(h.text(retry.tree).includes('现场实际甘特未读取成功'), 'R10-A1 现场实际甘特：首读报错');
        assert.strictEqual(consumed, 0, 'R10-A1 现场实际甘特：首读报错期间不消费 locateBoard');
        h.walk(retry.tree).find(n => n.type === 'button' && h.text(n) === '刷新').props.onClick(clickEvt());
        await retry.settle();
        const retryBoard = h.walk(retry.tree).find(n => n.props && n.props['data-actual-scroll']);
        retryBoard.dom.clientWidth = 1000; retryBoard.dom.clientHeight = 200;
        retryBoard.dom.scrollIntoView = opts => scrollLog.push({ who: 'board', opts });
        assert.deepEqual(scrollLog, [], 'R10-A1 现场实际甘特：scrollRestored=false 前不揭示画板');
        assert.strictEqual(consumed, 0, 'R10-A1 现场实际甘特：scrollRestored=false 前不消费 locateBoard');
        setActLocate(p => ({ ...p, scrollRestored: true }));
        await retry.settle();
        assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], 'R10-A1 现场实际甘特：刷新重试读回后揭示画板一次');
        assert.strictEqual(consumed, 1, 'R10-A1 现场实际甘特：刷新重试读回后 locateBoard 一次性消费');
        retry.unmount();
      } finally {
        SessionQuery.useQuery = origUseQuery;
      }
    }

    // 6) R8-A3 / R8-A4 / R8-A5 回归：
    //    6a) PlanGantt 当前侧选中被 query / changedOnly 遮挡及落入折叠外协组时工具栏定位与 L 键按需放宽并滚入视口；窗外任务保持禁用；
    //    6b) RunCandidateGantt 勾选 changedOnly 不清当前侧 chosen，query / changedOnly / 多段实占 resourceFocus（同工序另一段占聚焦资源）按需放宽，unplanned 保持禁用；
    //    6c) RunCandidateWorkspace 窗外 lastOperation 原子清除陈旧 rangeError；
    //    6d) DashboardWorkspace selected_batch_ref -> PlanWorkspace 跨页定位（命中首道已排工序 / 整批无已排工序）与 RunCandidateWorkspace operation_ref 命中未安排工序切页签+消费+窄屏揭示抽屉（宽屏不抢滚）。
    {
      const DashboardWorkspace = h.module('DashboardWorkspace.jsx').default;
      const DashboardContract = h.module('DashboardContract.js');
      // 6a) PlanGantt R8-A3 + 6d 正式甘特 selected_batch_ref 跨页定位
      {
        const baseFix = h.processFixture();
        const planRef = baseFix.plan.plan_ref;
        const tMain = baseFix.tasks[0];
        const extTask = {
          ...baseFix.tasks[1],
          task_ref: h.reference(4711), operation_ref: h.reference(4721),
          batch_id: 'B-EXT-R8', process_label: '外协热处理', sequence: 20,
          source: 'external', machine_ref: null, machine_label: null, operator_ref: null, operator_label: null,
          supplier_ref: h.reference(4730), supplier_label: '外协热处理厂',
          occupied_segments: [],
        };
        const outOfScopeTask = {
          ...baseFix.tasks[1],
          task_ref: h.reference(4712), operation_ref: h.reference(4722),
          batch_id: 'B-OOS-R8', process_label: '窗外精磨', sequence: 30,
          start: '2026-05-15T08:00:00', end: '2026-05-15T10:00:00', occupied_segments: [],
        };
        const bMainRef = h.reference(4739);
        const bUnschedRef = h.reference(4740);
        const mkRiskRow = (batchRef, batchId, scheduledCount, riskState, finish) => ({
          batch_ref: batchRef, batch_id: batchId, part_no: 'P-R8', part_label: '零件R8',
          due_date: '2026-05-15', due_state: 'specified', due_issue: null,
          completion_state: scheduledCount > 0 ? 'complete' : 'unscheduled',
          planned_finish: finish, partial_planned_finish: null,
          risk: riskState, delay_hours: 0, delivery_source: 'planned',
          unscheduled_operation_count: scheduledCount > 0 ? 0 : 1,
          ordinary_unscheduled_operation_count: scheduledCount > 0 ? 0 : 1,
          deferred_operation_count: 0, issues: [],
        });
        const planData = {
          ...baseFix,
          tasks: [tMain, extTask],
          task_count: 2,
          projections: {
            ...baseFix.projections,
            delivery_risks: {
              state: 'available',
              summary: { closed_out_batch_count: 0, completed_actual_batch_count: 0 },
              issues: [],
              items: [
                mkRiskRow(bMainRef, tMain.batch_id, 1, 'on_time', tMain.end),
                mkRiskRow(bUnschedRef, 'B-UNSCHED-R8', 0, 'unknown', null),
              ],
            },
            baseline: {
              state: 'available',
              baseline_plan: { plan_ref: h.reference(4700), display_name: '原正式计划', version: 1, is_current_official: false },
              items_complete: true,
              item_count: 3,
              items: [
                { operation_ref: tMain.operation_ref, change: 'changed', changed_fields: ['start'], before_in_scope: true, after_in_scope: true, before: { ...tMain, task_ref: h.reference(4751) }, after: { task_ref: tMain.task_ref } },
                { operation_ref: extTask.operation_ref, change: 'unchanged', changed_fields: [], before_in_scope: true, after_in_scope: true, before: { ...extTask, task_ref: h.reference(4752) }, after: { task_ref: extTask.task_ref } },
                { operation_ref: outOfScopeTask.operation_ref, change: 'changed', changed_fields: ['start'], before_in_scope: false, after_in_scope: false, before: null, after: outOfScopeTask },
              ],
            },
          },
        };
        const planResult = { data: planData, meta: { as_of: '2026-05-11T12:00:00', snapshot_ref: 'r'.repeat(32) }, warnings: [] };
        const origUseQuery = SessionQuery.useQuery;
        SessionQuery.useQuery = (_read, deps) => {
          const res = deps[0] === planRef ? planResult : { data: { plans: [planData.plan], page: { has_more: false } }, warnings: [] };
          return { loading: false, error: null, reload() {}, result: res, shown: res };
        };
        const stack = detailStack(900);
        const scrollLog = [];
        const restoreSpy = installScrollSpy((type, props) => (
          props['data-plan-scroll'] ? 'board'
            : type === 'aside' && props.id === 'plan-gantt-detail' ? 'detail' : null
        ), scrollLog, { clientWidth: 1000, clientHeight: 160 });
        try {
          // 6a-1: 选中未变化且位于默认折叠外协组的 extTask；同时开启 changedOnly 与不匹配 query，按钮仍启用，点击定位按钮一次放宽两者并展开外协滚入视口；再被 query 遮挡按 L 键同样放宽。
          const pm = h.mount(PlanWorkspace, {
            view: 'gantt',
            initialContext: { plan_ref: planRef, selected_task_ref: extTask.task_ref },
            onNavigate() {}, renderTrial: () => null,
          });
          await pm.settle();
          const locateBtn = () => h.walk(pm.tree).find(n => n.type === 'button' && n.props['aria-label'] === '定位选中任务');
          const searchInput = () => h.walk(pm.tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索批次、工序、设备、人员、外协供应商');
          const changedBox = () => h.walk(pm.tree).find(n => n.type === 'input' && n.props['aria-label'] === '只看有变化的工序');
          const isExtCollapsed = () => h.walk(pm.tree).some(n => n.props && n.props['data-gantt-row-kind'] === 'collapsed' && n.props['data-gantt-group'] === 'external');
          const ganttRoot = () => h.walk(pm.tree).find(n => n.props && n.props['data-plan-gantt']);
          // 手动折回外协并同时加上 changedOnly 与不匹配 query
          const foldExt = h.walk(pm.tree).find(n => n.type === 'button' && n.props['aria-label'] && n.props['aria-label'].startsWith('折叠 '));
          if (foldExt) { foldExt.props.onClick(clickEvt()); await pm.settle(); }
          assert(isExtCollapsed(), 'R8-A3 PlanGantt：外协组处于折叠态');
          changedBox().props.onChange({ target: { checked: true } });
          searchInput().props.onChange({ target: { value: 'NOMATCH-R8' } });
          await pm.settle();
          assert.strictEqual(changedBox().props.checked, true);
          assert.strictEqual(searchInput().props.value, 'NOMATCH-R8');
          assert.strictEqual(locateBtn().props.disabled, false, 'R8-A3 PlanGantt：当前侧被 query + changedOnly 遮挡时工具栏定位按钮仍启用');
          scrollLog.length = 0;
          locateBtn().props.onClick(clickEvt());
          await pm.settle();
          assert.strictEqual(searchInput().props.value, '', 'R8-A3 PlanGantt：点定位按钮放宽遮挡 query');
          assert.strictEqual(changedBox().props.checked, false, 'R8-A3 PlanGantt：点定位按钮放宽遮挡 changedOnly');
          assert(!isExtCollapsed(), 'R8-A3 PlanGantt：点定位按钮展开目标外协折叠组');
          assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], 'R8-A3 PlanGantt：放宽展开后揭示画板');
          // 再次用 query 遮挡并按 L 键定位
          searchInput().props.onChange({ target: { value: 'NOMATCH-L-KEY' } });
          await pm.settle();
          scrollLog.length = 0;
          ganttRoot().props.onKeyDown(keyEvt('l'));
          await pm.settle();
          assert.strictEqual(searchInput().props.value, '', 'R8-A3 PlanGantt：快捷键 L 放宽遮挡 query');
          assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], 'R8-A3 PlanGantt：快捷键 L 完成画板揭示');
          // R9-A1：没有筛选遮挡、只把外协组折回时，L 键按布局模型记下的折叠组（collapsedBarGroups）展开并定位到选中的外协条
          h.walk(pm.tree).find(n => n.type === 'button' && n.props['aria-label'] && n.props['aria-label'].startsWith('折叠 ')).props.onClick(clickEvt());
          await pm.settle();
          assert(isExtCollapsed(), 'R9-A1 PlanGantt：外协组折回');
          scrollLog.length = 0;
          ganttRoot().props.onKeyDown(keyEvt('l'));
          await pm.settle();
          assert(!isExtCollapsed(), 'R9-A1 PlanGantt：L 键展开选中所在的折叠外协组');
          assert(h.walk(pm.tree).some(n => n.type === 'button' && n.props['data-plan-bar'] === extTask.task_ref && n.props['aria-pressed'] === true), 'R9-A1 PlanGantt：选中的外协条画在展开的外协泳道上');
          assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], 'R9-A1 PlanGantt：展开后滚到选中并揭示画板');
          pm.unmount();

          // 6a-2: 窗外当前安排（after_in_scope === false）工具栏定位按钮保持禁用
          const oosMount = h.mount(PlanWorkspace, {
            view: 'gantt',
            initialContext: { plan_ref: planRef, selected_task_ref: outOfScopeTask.task_ref },
            onNavigate() {}, renderTrial: () => null,
          });
          await oosMount.settle();
          const oosLocateBtn = h.walk(oosMount.tree).find(n => n.type === 'button' && n.props['aria-label'] === '定位选中任务');
          assert.strictEqual(oosLocateBtn.props.disabled, true, 'R8-A3 PlanGantt：窗外当前侧任务（after_in_scope=false）定位按钮保持禁用');
          oosMount.unmount();

          // 6d-1: 值班台交付风险 selected_batch_ref 跨页跳正式甘特 -> 命中首道已排工序（含不匹配 query 放宽 + scrollRestored 门控）
          scrollLog.length = 0;
          let batchConsumed = 0, setBatchLocate;
          function PlanBatchLocateHost({ batchRef, extraQuery = '' }) {
            const [loc, setLoc] = React.useState({ scrollRestored: false, locateBoard: true });
            setBatchLocate = setLoc;
            const consume = React.useCallback(() => { batchConsumed += 1; setLoc(p => ({ ...p, locateBoard: false })); }, []);
            return React.createElement(WorkbenchPageContext.Provider, { remember() {}, scrollRestored: loc.scrollRestored, savedScroll: () => false, locateBoard: loc.locateBoard, consumeLocateBoard: consume, unlockSidebar() {} },
              React.createElement(PlanWorkspace, { view: 'gantt', initialContext: { plan_ref: planRef, selected_batch_ref: batchRef, ...(extraQuery ? { query: extraQuery } : {}) }, onNavigate() {}, renderTrial: () => null }));
          }
          const bm = h.mount(PlanBatchLocateHost, { batchRef: bMainRef, extraQuery: 'BLOCK-BATCH-QUERY' });
          await bm.settle();
          assert.deepEqual(scrollLog, [], 'R8-A5 批次跨页定位：scrollRestored=false 前不滚画板且抽屉不抢滚');
          assert.strictEqual(batchConsumed, 0, 'R8-A5 批次跨页定位：scrollRestored=false 前不消费 locateBoard');
          assert.strictEqual(h.walk(bm.tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索批次、工序、设备、人员、外协供应商').props.value, '', 'R8-A5 批次跨页定位：遮挡首道已排工序的 query 被放宽');
          setBatchLocate(p => ({ ...p, scrollRestored: true }));
          await bm.settle();
          assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], 'R8-A5 批次跨页定位：scrollRestored=true 后定位首道已排工序并揭示画板');
          assert.strictEqual(batchConsumed, 1, 'R8-A5 批次跨页定位：locateBoard 一次性消费');
          bm.unmount();

          // 6d-2: 整批无已排工序的 selected_batch_ref -> 立即消费 locateBoard 并展示范围错误提示
          scrollLog.length = 0;
          batchConsumed = 0;
          const um = h.mount(PlanBatchLocateHost, { batchRef: bUnschedRef });
          await um.settle();
          assert.strictEqual(batchConsumed, 1, 'R8-A5 整批无已排工序：立即消费 locateBoard');
          assert(h.text(um.tree).includes('该批次在这份计划里没有已排工序，没有改选其他工序。'), 'R8-A5 整批无已排工序：展示既有范围提示');
          assert.deepEqual(scrollLog, [], 'R8-A5 整批无已排工序：不触发画板或抽屉抢滚');
          um.unmount();
        } finally {
          restoreSpy();
          SessionQuery.useQuery = origUseQuery;
          stack.restore();
        }
      }

      // 6d-0: DashboardWorkspace 交付风险带 selected_batch_ref 跳转 gantt 时向 onNavigate 传入 { locateBoard: true }
      {
        const bRef = h.reference(4760), pRef = h.reference(4761), itemRef = h.reference(4762);
        const navCalls = [];
        const origList = DashboardContract.list, origDetail = DashboardContract.detail;
        const dashItem = {
          item_ref: itemRef, category: 'delivery', subject: 'B-RISK-R8', source_state: 'current',
          risk: { code: 'overdue', active: true, message: '预计超期 2 小时' },
          handling: { status: 'new', history_count: 0, owner: null, deadline: null, deadline_overdue: false, evidence_ref: null, action_summary: null, remark: null, completed_at: null },
          source: { kind: 'delivery', batch_ref: bRef, batch_id: 'B-RISK-R8' },
          navigation: [{ view: 'gantt', context: { plan_ref: pRef, selected_batch_ref: bRef }, enabled: true, reason: null }],
        };
        const catOk = { state: 'available', risk_count: 0, known_risk_count: 0, closed_count: 0, issues: [], evaluation_gaps: [] };
        DashboardContract.list = async () => ({
          meta: { snapshot_ref: 'd'.repeat(32), as_of: '2026-10-12T08:00:00' },
          data: {
            as_of: '2026-10-12T08:00:00',
            plan: { kind: 'official', plan_ref: pRef, display_name: '正式计划', version: 1, is_current_official: true },
            categories: { delivery: { ...catOk, risk_count: 1, known_risk_count: 1, due_evaluation_count: 1, assessed_count: 1, unknown_count: 0 }, actual: catOk, external: { ...catOk, awaiting_return_count: 0, overdue_count: 0, awaiting_confirmation_count: 0, unregistered_due_count: 0, receipt_count: 0, current_receipt_count: 0, returned_count: 0, handling_count: 0, unregistered_due_items: [], evaluation_gap_groups: [] }, downtime: catOk, material: catOk },
            items: [dashItem],
            page: { number: 1, size: 20, total: 1, pages: 1 },
            candidate_catalog: { state: 'available', runs: [], issues: [], page: { total: 0, has_more: false } },
            analysis: null, analysis_error: null,
          },
        });
        DashboardContract.detail = async () => ({
          meta: { snapshot_ref: 'd'.repeat(32), as_of: '2026-10-12T08:00:00' },
          data: { item: dashItem, write_context: { write_token: 'w'.repeat(32), capabilities: {} } },
        });
        try {
          const dm = h.mount(DashboardWorkspace, {
            initialContext: { scope: { category: 'delivery' }, tab: 'items', item_ref: itemRef },
            onNavigate: (view, ctx, opts) => navCalls.push({ view, ctx, opts }),
          });
          await dm.settle();
          const goGantt = h.walk(dm.tree).find(n => n.type === 'button' && h.text(n) === '计划甘特');
          assert(goGantt, 'R8-A5 DashboardWorkspace：交付风险详情展示「计划甘特」跳转按钮');
          goGantt.props.onClick(clickEvt());
          await dm.settle();
          assert.strictEqual(navCalls.length, 1);
          assert.strictEqual(navCalls[0].view, 'gantt');
          assert.strictEqual(navCalls[0].ctx.selected_batch_ref, bRef);
          assert.deepEqual(navCalls[0].opts, { locateBoard: true }, 'R8-A5 DashboardWorkspace：selected_batch_ref 跳 gantt 传 { locateBoard: true }');
          dm.unmount();
        } finally {
          DashboardContract.list = origList;
          DashboardContract.detail = origDetail;
        }
      }

      // 6b) RunCandidateGantt R8-A3 (changedOnly 保选 + query / 多段实占 resourceFocus 精确放宽 + unplanned 禁用) + 6c) R8-A4 窗外 lastOperation 原子清 rangeError + 6d-3) R8-A5 跨页命中未安排工序切 unplanned + 消费 locateBoard + 窄屏恢复后揭示抽屉 / 宽屏不抢滚
      {
        const runRef = h.reference(4800), candA = h.reference(4801), b1 = h.reference(4810);
        const m1 = h.reference(4820), m2 = h.reference(4821), o1 = h.reference(4822), o2 = h.reference(4823), s1 = h.reference(4824);
        const baseEffort = {
          source: 'internal', quantity_basis: 'batch', target_quantity: 5, execution_quantity_basis: 'batch',
          execution_target_quantity: 5, remaining_quantity: 5, setup_standard_hours: 0.5, processing_standard_hours: 1.5,
          required_standard_hours: 2, setup_state: 'pending', requirement_role: 'new_schedule',
          external_cycle_days: null, external_group_id: null, external_merge_mode: null, effort_basis: 'runtime_requirement_v1',
          data_gaps: [], state: 'complete', allocation_state: 'new_schedule',
          evidence_source: { kind: 'run', run_ref: runRef },
          standard: { basis: 'archived_operation_standard', setup_standard_hours: 0.5, unit_standard_hours: 0.3, target_quantity: 5, remaining_quantity: 5, standard_total_hours: 2, state: 'complete', reason: null, evidence_source: { kind: 'admission', run_ref: runRef } },
        };
        const baseExec = { target_quantity: 5, known_completed_quantity: 0, remaining_quantity: 5, execution_state: 'unreported', data_quality: 'complete', target_basis: 'batch', first_actual_start: null, confirmed_finish: null, unknown_record_count: 0, records_complete: true, quantity_complete: true, completion_basis: null };
        const multiSegTask = {
          row_ref: h.reference(4831), operation_ref: h.reference(4841),
          batch_ref: b1, batch_label: 'B-R8', part_label: '齿轮', sequence: 10, process_label: '多段精车', piece_id: null,
          quantity: 5, batch_quantity: 5, quantity_reason: null, quantity_basis: 'batch',
          start: '2026-10-12T08:00:00', end: '2026-10-12T12:00:00', source: 'internal', retention_reason: 'none', status: 'scheduled',
          machine: { ref: m1, label: '1号车床' }, operator: { ref: o1, label: '张三' }, supplier: null,
          occupied_machine_refs: [m1, m2], occupied_operator_refs: [o1, o2],
          occupied_segments: [
            { role: 'actual', start: '2026-10-12T08:00:00', end: '2026-10-12T10:00:00', machine: { ref: m1, label: '1号车床' }, operator: { ref: o1, label: '张三' } },
            { role: 'planned', start: '2026-10-12T10:00:00', end: '2026-10-12T12:00:00', machine: { ref: m2, label: '2号车床' }, operator: { ref: o2, label: '李四' } },
          ],
          data_gaps: [], execution_at_generation: baseExec, operation_effort: baseEffort, reason: null,
        };
        const extTask = {
          row_ref: h.reference(4832), operation_ref: h.reference(4842),
          batch_ref: b1, batch_label: 'B-R8', part_label: '齿轮', sequence: 20, process_label: '外协发黑', piece_id: null,
          quantity: 5, batch_quantity: 5, quantity_reason: null, quantity_basis: 'batch',
          start: '2026-10-12T12:00:00', end: '2026-10-12T15:00:00', source: 'external', retention_reason: 'none', status: 'scheduled',
          machine: null, operator: null, supplier: { ref: s1, label: '发黑厂' },
          occupied_machine_refs: [], occupied_operator_refs: [], occupied_segments: [],
          data_gaps: [], execution_at_generation: baseExec, operation_effort: { ...baseEffort, source: 'external' }, reason: null,
        };
        const unschedOp = {
          row_ref: null, operation_ref: h.reference(4843),
          batch_ref: b1, batch_label: 'B-R8', part_label: '齿轮', sequence: 30, process_label: '待料检验', piece_id: null,
          quantity: 5, batch_quantity: 5, quantity_reason: null, quantity_basis: 'batch',
          start: null, end: null, source: 'internal', retention_reason: 'none', status: 'unscheduled',
          machine: null, operator: null, supplier: null,
          occupied_machine_refs: [], occupied_operator_refs: [], occupied_segments: [],
          data_gaps: [], execution_at_generation: baseExec, operation_effort: baseEffort,
          reason: { code: 'material_not_ready', message: '物料未齐套' },
        };
        const mkRes = (tasks, scope = { range_start: null, range_end: null }) => ({
          meta: { as_of: '2026-10-12T07:00:00', snapshot_ref: 'x'.repeat(32) },
          warnings: [],
          data: {
            candidate: { candidate_ref: candA, run_ref: runRef, label: '候选R8', status: 'partial', task_count: tasks.length },
            generation: {
              run_ref: runRef, accepted_at: '2026-10-12T06:00:00', finished_at: '2026-10-12T06:01:00',
              input: { start_date: '2026-10-12', end_date: '2026-10-14', search_depth_tier: 'standard', material_strategy: 'soft', ready_check: true, missing_resource_policy: 'auto_assign', completed_policy: 'keep', hold_window: null },
              algorithm: { mode_label: '混合', strategy_label: '默认', primary_objective: 'min_overdue', target_objectives: ['min_overdue'], origin: { search_objective: 'min_overdue', phase: 'construct', strategy: 'priority_first', dispatch_mode: 'sgs', dispatch_rule: 'slack' }, representative_objectives: ['min_overdue'], first_found_seq: 10 },
              baseline: { version: 1, captured_at: '2026-10-12T06:00:00', captured_task_count: tasks.length },
            },
            blocked_reasons: [],
            time_scope: scope,
            task_span: { start: '2026-10-12T08:00:00', end: '2026-10-12T15:00:00' },
            candidate_task_count: 2,
            task_count: tasks.length,
            unplanned_operation_count: 1,
            tasks,
            unplanned_operations: [unschedOp],
            delivery_risks: {
              summary: { state: 'available', overdue_count: 0, total_tardiness_hours: 0, known_overdue_count: 0, known_tardiness_hours: 0, known_due_count: 1, batch_count: 1, closed_out_batch_count: 0, completed_actual_batch_count: 0 },
              issues: [],
              items: [{ batch_ref: b1, batch_id: 'B-R8', part_no: 'P8', part_label: '齿轮', quantity: 5, operation_count: 3, scheduled_operation_count: 2, ordinary_unscheduled_operation_count: 1, deferred_operation_count: 0, completion_state: 'partial', due_date: '2026-10-15', due_state: 'specified', due_issue: null, planned_finish: null, partial_planned_finish: '2026-10-12T15:00:00', risk: 'unknown', delay_hours: null, delivery_source: 'planned', last_operations: [{ row_ref: extTask.row_ref, sequence: 20, process_label: '外协发黑', piece_id: null }], issues: [] }],
              items_complete: true,
            },
            gantt_graph: {
              state: 'available', reason: null, scope: 'full_candidate',
              nodes: [
                { task_ref: multiSegTask.row_ref, operation_ref: multiSegTask.operation_ref, batch_id: 'B-R8', piece_id: null, sequence: 10, process_label: '多段精车', start: multiSegTask.start, end: multiSegTask.end, predecessor_operation_refs: [] },
                { task_ref: extTask.row_ref, operation_ref: extTask.operation_ref, batch_id: 'B-R8', piece_id: null, sequence: 20, process_label: '外协发黑', start: extTask.start, end: extTask.end, predecessor_operation_refs: [multiSegTask.operation_ref] },
              ],
              critical_task_refs: [multiSegTask.row_ref, extTask.row_ref],
              critical_edges: [{ from_task_ref: multiSegTask.row_ref, to_task_ref: extTask.row_ref, edge_type: 'process' }],
            },
          },
        });
        const origCatalog = RunCandidateAPI.catalog, origWorkspace = RunCandidateAPI.workspace, origAnalysis = RunCandidateAnalysisAPI.analysis;
        let narrow = true;
        const stack = detailStack(() => narrow ? 900 : 1400);
        let holdFullRead = null;
        RunCandidateAPI.catalog = async () => ({ meta: { snapshot_ref: 'c'.repeat(32) }, warnings: [], data: { candidate_count: 1, catalog_complete: true, page: { number: 1, pages: 1 }, candidates: [{ candidate_ref: candA, label: '候选R8', status: 'partial', task_count: 2, metrics: { overdue_count: { value: 0 }, total_tardiness_hours: { value: 0 }, makespan_hours: { value: 7 } } }] } });
        RunCandidateAPI.workspace = async (_cRef, scope) => {
          if (scope && scope.range_start) return mkRes([multiSegTask], scope);
          if (holdFullRead) return new Promise(resolve => { const fn = holdFullRead; holdFullRead = null; fn(() => resolve(mkRes([multiSegTask, extTask]))); });
          return mkRes([multiSegTask, extTask]);
        };
        const zMetric = { state: 'available', value: 0, known_subtotal: 0, unknown_count: 0, total_count: 1, reason: null, closed_out_batch_count: 0, completed_actual_batch_count: 0 };
        const bFinish = { last_operations: [extTask], delivery_source: 'planned', risk: 'unknown', planned_finish: null, partial_planned_finish: extTask.end, delay_hours: null, scheduled_operation_count: 2, operation_count: 3, ordinary_unscheduled_operation_count: 1, deferred_operation_count: 0, completion_state: 'partial', due_date: '2026-10-15', due_state: 'specified', due_issue: null, issues: [] };
        RunCandidateAnalysisAPI.analysis = async () => ({
          meta: { snapshot_ref: 'a'.repeat(32) }, warnings: [],
          data: {
            candidate_ref: candA, run_ref: runRef, batch_count: 1,
            baseline: { available: true, comparison_available: true, reason: null },
            // 仅 multiSegTask 发生变化；extTask 未变化
            operations: { operation_count: 3, changed_operation_refs: [multiSegTask.operation_ref] },
            metrics: { overdue_count: zMetric, total_tardiness_hours: zMetric, changed_operation_count: zMetric, machine_change_count: zMetric },
            before_metrics: { overdue_count: zMetric, total_tardiness_hours: zMetric },
            delivery_metric_deltas: { overdue_count: { state: 'available', value: 0, reason: null }, total_tardiness_hours: { state: 'available', value: 0, reason: null } },
            batches: [{ batch_ref: b1, batch_id: 'B-R8', part_label: '齿轮', after: bFinish, before: bFinish, delay_delta_hours: 0, delivery_comparable: true }],
          },
        });
        const scrollLog = [];
        const restoreSpy = installScrollSpy((type, props) => (
          props['data-candidate-gantt-scroll'] ? 'board'
            : type === 'aside' && props['aria-label'] === '候选工序详情' ? 'detail' : null
        ), scrollLog, { clientWidth: 756, clientHeight: 40 });
        try {
          // 6b-1: 选中未变化外协工序 extTask -> 勾选 changedOnly 保留当前侧 chosen 不清选，叠加不匹配 query -> 工具栏定位按钮仍启用 -> 按 L 键一次放宽 changedOnly + query 并展开外协滚入视口
          const gm = h.mount(RunCandidateWorkspace, {
            view: 'gantt',
            initialContext: { run_ref: runRef, candidate_ref: candA, selected_row_ref: extTask.row_ref, operation_ref: extTask.operation_ref },
            onNavigate() {}, renderAdoption: () => null, renderTrial: () => null, navigation: null,
            runHistoryReturn: { view: 'analysis', context: {} },
          });
          await gm.settle();
          const locateBtn = () => h.walk(gm.tree).find(n => n.type === 'button' && n.props['aria-label'] === '定位选中候选任务');
          const changedBox = () => h.walk(gm.tree).find(n => n.type === 'input' && n.props['aria-label'] === '只看有变化的工序');
          const searchInput = () => h.walk(gm.tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索候选工序');
          const ganttSection = () => h.walk(gm.tree).find(n => n.type === 'section' && n.props['aria-label'] === '候选甘特图');
          const detailText = () => { const a = h.walk(gm.tree).find(n => n.type === 'aside' && n.props['aria-label'] === '候选工序详情'); return a ? h.text(a) : ''; };
          const isExtCollapsed = () => h.walk(gm.tree).some(n => n.props && n.props['data-gantt-row-kind'] === 'collapsed' && n.props['data-gantt-group'] === 'external');
          assert(detailText().includes('外协发黑'), '6b-1 初始选中 extTask');
          // 手动折回外协
          const foldBtn = h.walk(gm.tree).find(n => n.type === 'button' && n.props['aria-label'] && n.props['aria-label'].startsWith('折叠 '));
          if (foldBtn) { foldBtn.props.onClick(clickEvt()); await gm.settle(); }
          changedBox().props.onChange({ target: { checked: true } });
          await gm.settle();
          assert(detailText().includes('外协发黑'), 'R8-A3 RunCandidateWorkspace：勾选 changedOnly 保留当前侧 chosen 不清选');
          assert.strictEqual(locateBtn().props.disabled, false, 'R8-A3 RunCandidateGantt：被 changedOnly 遮挡时工具栏定位按钮仍启用');
          searchInput().props.onChange({ target: { value: 'NOMATCH-R8' } });
          await gm.settle();
          assert.strictEqual(locateBtn().props.disabled, false, 'R8-A3 RunCandidateGantt：被 changedOnly + query 遮挡时工具栏定位按钮仍启用');
          scrollLog.length = 0;
          ganttSection().props.onKeyDown(keyEvt('l'));
          await gm.settle();
          assert.strictEqual(changedBox().props.checked, false, 'R8-A3 RunCandidateGantt：L 键放宽遮挡 changedOnly');
          assert.strictEqual(searchInput().props.value, '', 'R8-A3 RunCandidateGantt：L 键放宽遮挡 query');
          assert(!isExtCollapsed(), 'R8-A3 RunCandidateGantt：L 键展开目标外协折叠组');
          assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], 'R8-A3 RunCandidateGantt：放宽展开后揭示画板');
          gm.unmount();

          // 6b-1b) R9-A1：候选同时有自制、已变化外协 extChanged 与未变化外协 extTask。选中 extTask 且外协组折叠时勾「只看有变化的工序」：
          //   extChanged 仍让外协组以折叠行出现，选中被筛掉，不抛错且保留选中；按 L 键或点「定位」放宽「只看有变化」、展开外协组并滚到位。
          const extChanged = {
            ...extTask, row_ref: h.reference(4833), operation_ref: h.reference(4844), sequence: 25, process_label: '外协镀锌',
            start: '2026-10-12T13:00:00', end: '2026-10-12T15:00:00', supplier: { ref: s1, label: '发黑厂' },
          };
          const mkChangedExtRes = () => {
            const res = mkRes([multiSegTask, extTask, extChanged]);
            res.data.candidate_task_count = 3;
            res.data.gantt_graph.nodes.push({ task_ref: extChanged.row_ref, operation_ref: extChanged.operation_ref, batch_id: 'B-R8', piece_id: null, sequence: 25, process_label: '外协镀锌', start: extChanged.start, end: extChanged.end, predecessor_operation_refs: [multiSegTask.operation_ref] });
            return res;
          };
          const r8Workspace = RunCandidateAPI.workspace, r8Analysis = RunCandidateAnalysisAPI.analysis;
          RunCandidateAPI.workspace = async () => mkChangedExtRes();
          RunCandidateAnalysisAPI.analysis = async (...args) => {
            const res = await r8Analysis(...args);
            res.data.operations = { operation_count: 4, changed_operation_refs: [multiSegTask.operation_ref, extChanged.operation_ref] };
            return res;
          };
          try {
            const cm = h.mount(RunCandidateWorkspace, {
              view: 'gantt',
              initialContext: { run_ref: runRef, candidate_ref: candA, selected_row_ref: extTask.row_ref, operation_ref: extTask.operation_ref },
              onNavigate() {}, renderAdoption: () => null, renderTrial: () => null, navigation: null,
              runHistoryReturn: { view: 'analysis', context: {} },
            });
            await cm.settle();
            const cmChangedBox = () => h.walk(cm.tree).find(n => n.type === 'input' && n.props['aria-label'] === '只看有变化的工序');
            const cmLocateBtn = () => h.walk(cm.tree).find(n => n.type === 'button' && n.props['aria-label'] === '定位选中候选任务');
            const cmDetail = () => { const a = h.walk(cm.tree).find(n => n.type === 'aside' && n.props['aria-label'] === '候选工序详情'); return a ? h.text(a) : ''; };
            const cmExtCollapsed = () => h.walk(cm.tree).some(n => n.props && n.props['data-gantt-row-kind'] === 'collapsed' && n.props['data-gantt-group'] === 'external');
            const extTaskBar = h.module('SegmentLaneModel.js').barKey(extTask.row_ref, null, false);
            const cmSelectedLane = () => h.walk(cm.tree).find(n => n.type === 'canvas' && n.props['data-active-bar'] === extTaskBar);
            const foldExternal = async () => {
              const fold = h.walk(cm.tree).find(n => n.type === 'button' && n.props['aria-label'] && n.props['aria-label'].startsWith('折叠 '));
              if (fold) { fold.props.onClick(clickEvt()); await cm.settle(); }
              assert(cmExtCollapsed(), 'R9-A1 RunCandidateGantt：外协组处于折叠态');
            };
            const filterChanged = async () => {
              cmChangedBox().props.onChange({ target: { checked: true } });
              await cm.settle();
              assert.strictEqual(cmChangedBox().props.checked, true);
              assert(cmExtCollapsed(), 'R9-A1 RunCandidateGantt：已变化外协让外协组仍以折叠行出现');
              assert(cmDetail().includes('外协发黑'), 'R9-A1 RunCandidateGantt：勾「只看有变化的工序」不抛错且保留未变化外协的选中');
              assert.strictEqual(cmLocateBtn().props.disabled, false, 'R9-A1 RunCandidateGantt：选中被「只看有变化」遮挡时定位按钮仍启用');
            };
            const assertLocated = how => {
              assert.strictEqual(cmChangedBox().props.checked, false, 'R9-A1 RunCandidateGantt：' + how + '放宽「只看有变化的工序」');
              assert(!cmExtCollapsed(), 'R9-A1 RunCandidateGantt：' + how + '展开外协组');
              assert(cmSelectedLane(), 'R9-A1 RunCandidateGantt：' + how + '后选中的未变化外协画在展开的外协泳道上');
              assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], 'R9-A1 RunCandidateGantt：' + how + '滚到选中并揭示画板');
            };
            assert(cmDetail().includes('外协发黑'), 'R9-A1 初始选中未变化外协 extTask');
            await foldExternal();
            await filterChanged();
            scrollLog.length = 0;
            h.walk(cm.tree).find(n => n.type === 'section' && n.props['aria-label'] === '候选甘特图').props.onKeyDown(keyEvt('l'));
            await cm.settle();
            assertLocated('L 键');
            await foldExternal();
            await filterChanged();
            scrollLog.length = 0;
            cmLocateBtn().props.onClick(clickEvt());
            await cm.settle();
            assertLocated('点「定位」按钮');
            cm.unmount();
          } finally {
            RunCandidateAPI.workspace = r8Workspace;
            RunCandidateAnalysisAPI.analysis = r8Analysis;
          }

          // 6b-2: 多段实占工序段 0 占 M1、段 1 占 M2，聚焦 resourceFocus=M1：
          //   - 选中段 0 时，定位保留 resourceFocus=M1；
          //   - 选中段 1 时，同工序另一段虽占 M1 但段 1 占 M2 -> 工具栏定位启用，点击后准确清除 resourceFocus=M1 并定位段 1！
          const rememberedSeg0 = [];
          let segUnlocked = 0;
          const countSegUnlock = () => { segUnlocked += 1; };
          const SegFocusHost = ({ segIndex }) => React.createElement(
            WorkbenchPageContext.Provider,
            { remember: v => rememberedSeg0.push(JSON.parse(JSON.stringify(v))), scrollRestored: true, savedScroll: () => false, locateBoard: false, consumeLocateBoard() {}, unlockSidebar: countSegUnlock },
            React.createElement(RunCandidateWorkspace, {
              view: 'gantt',
              initialContext: { run_ref: runRef, candidate_ref: candA, resource_kind: 'machine', resource_ref: m1, selected_row_ref: multiSegTask.row_ref, selected_segment_index: segIndex, operation_ref: multiSegTask.operation_ref },
              onNavigate() {}, renderAdoption: () => null, renderTrial: () => null, navigation: null,
              runHistoryReturn: { view: 'analysis', context: {} },
            }),
          );
          const seg0Mount = h.mount(SegFocusHost, { segIndex: 0 });
          await seg0Mount.settle();
          assert.strictEqual(rememberedSeg0.at(-1).resource_ref, m1, 'R8-A3 多段实占段 0 在聚焦 M1 上：保留 resourceFocus');
          // 叠加不匹配 query 后点工具栏定位按钮：清空遮挡 query，同时继续保留匹配段 0 的 resourceFocus=M1
          h.walk(seg0Mount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索候选工序').props.onChange({ target: { value: 'NOMATCH-SEG0' } });
          await seg0Mount.settle();
          const seg0LocateBtn = h.walk(seg0Mount.tree).find(n => n.type === 'button' && n.props['aria-label'] === '定位选中候选任务');
          assert.strictEqual(seg0LocateBtn.props.disabled, false, 'R8-A3 段 0 被 query 遮挡时工具栏定位按钮仍启用');
          assert.strictEqual(segUnlocked, 1, '候选甘特用户改搜索词解开侧栏锁一次（入口定位不算）');
          scrollLog.length = 0;
          seg0LocateBtn.props.onClick(clickEvt());
          await seg0Mount.settle();
          assert.strictEqual(h.walk(seg0Mount.tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索候选工序').props.value, '', 'R8-A3 点工具栏定位按钮清空遮挡 query');
          assert.strictEqual(segUnlocked, 2, '用户点工具栏定位为露出工序清掉了搜索词：再解开侧栏锁一次');
          assert.strictEqual(rememberedSeg0.at(-1).resource_ref, m1, 'R8-A3 点工具栏定位按钮保留不遮挡段 0 的 resourceFocus=M1');
          assert.deepEqual(scrollLog, [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }], 'R8-A3 工具栏定位按钮完成画板揭示');
          seg0Mount.unmount();

          // 以聚焦 M1 + 段 1 挂载：精准识别段 1（占 M2）被 M1 遮挡并放宽 resourceFocus
          rememberedSeg0.length = 0;
          const seg1Mount = h.mount(SegFocusHost, { segIndex: 1 });
          await seg1Mount.settle();
          assert.strictEqual(rememberedSeg0.at(-1).resource_ref, undefined, 'R8-A3 多段实占段 1（占 M2）虽同工序段 0 占 M1，仍识别段 1 被 resourceFocus(M1) 遮挡并放宽');
          seg1Mount.unmount();
          const RunCandidateModel = h.module('RunCandidateModel.js');
          const segPrep = h.prepare(RunCandidateModel, mkRes([multiSegTask, extTask]).data);
          const segFact = segPrep.taskIndex.get(multiSegTask.row_ref);
          assert.strictEqual(RunCandidateModel.occupies(segFact, multiSegTask, { kind: 'machine', ref: m1 }, null, 0), true, 'R8-A3 occupies 核验段 0 命中 M1');
          assert.strictEqual(RunCandidateModel.occupies(segFact, multiSegTask, { kind: 'machine', ref: m1 }, null, 1), false, 'R8-A3 occupies 核验段 1 不命中 M1');
          assert.strictEqual(RunCandidateModel.hasWindowBar(segPrep, multiSegTask, 1, 'machine'), true, 'R8-A3 hasWindowBar 窗内段 1 为 true');
          assert.strictEqual(RunCandidateModel.hasWindowBar(segPrep, unschedOp, null, 'machine'), false, 'R8-A3 hasWindowBar 未安排工序为 false');

          // 切到「未安排明细」点击未安排工序详情 -> 工具栏定位按钮保持禁用
          const swm = h.mount(RunCandidateWorkspace, {
            view: 'gantt',
            initialContext: { run_ref: runRef, candidate_ref: candA },
            onNavigate() {}, renderAdoption: () => null, renderTrial: () => null, navigation: null,
            runHistoryReturn: { view: 'analysis', context: {} },
          });
          await swm.settle();
          const unplannedTab = h.walk(swm.tree).find(n => n.type === 'button' && h.text(n) === '未安排明细');
          unplannedTab.props.onClick(clickEvt());
          await swm.settle();
          const unpBtn = h.walk(swm.tree).find(n => n.type === 'button' && String(n.props['aria-label'] || '').startsWith('工序详情 B-R8 30'));
          unpBtn.props.onClick(clickEvt());
          await swm.settle();
          const unpLocateBtn = h.walk(swm.tree).find(n => n.type === 'button' && n.props['aria-label'] === '定位选中候选任务');
          assert.strictEqual(unpLocateBtn.props.disabled, true, 'R8-A3 RunCandidateGantt：选中未安排工序（unplanned）工具栏定位按钮保持禁用');
          swm.unmount();

          // 6c) R8-A4: 缩窄窗内先提交倒置日期产生 rangeError，再点交付风险表窗外「定位末端工序」，重读未返回前即清除旧 rangeError
          const a4m = h.mount(RunCandidateWorkspace, {
            view: 'delay',
            initialContext: { run_ref: runRef, candidate_ref: candA, range_start: '2026-10-12T08:00:00', range_end: '2026-10-12T10:00:00' },
            onNavigate() {}, renderAdoption: () => null, renderTrial: () => null, navigation: null,
            runHistoryReturn: { view: 'analysis', context: {} },
          });
          await a4m.settle();
          h.walk(a4m.tree).find(n => n.type === 'button' && h.text(n) === '读取范围').props.onClick(clickEvt());
          await a4m.settle();
          h.walk(a4m.tree).find(n => n.type === 'input' && n.props['aria-label'] === '候选读取开始').props.onChange({ target: { value: '2026-10-12 18:00' } });
          h.walk(a4m.tree).find(n => n.type === 'input' && n.props['aria-label'] === '候选读取结束').props.onChange({ target: { value: '2026-10-12 08:00' } });
          await a4m.settle();
          h.walk(a4m.tree).find(n => n.type === 'form' && n.props.className === 'rc-range').props.onSubmit({ preventDefault() {} });
          await a4m.settle();
          assert(h.walk(a4m.tree).some(n => n.props && n.props.role === 'alert'), 'R8-A4 前置：倒置日期产生 rangeError 横幅');
          let releaseA4 = null;
          holdFullRead = fn => { releaseA4 = fn; };
          h.walk(a4m.tree).find(n => n.type === 'button' && String(n.props['aria-label'] || '').startsWith('定位末端工序 B-R8')).props.onClick(clickEvt());
          await a4m.settle();
          assert(releaseA4, 'R8-A4 窗外 lastOperation 发起全范围重读');
          assert(!h.walk(a4m.tree).some(n => n.props && n.props.role === 'alert'), 'R8-A4 窗外 lastOperation 在全范围重读返回前已原子清除陈旧 rangeError');
          releaseA4();
          await a4m.settle();
          assert(h.text(h.walk(a4m.tree).find(n => n.type === 'aside' && n.props['aria-label'] === '候选工序详情')).includes('外协发黑'), 'R8-A4 全范围重读完成后选中并定位末道工序');
          a4m.unmount();

          // 6d-3) R8-A5: 方案对比带 operation_ref 跳候选甘特，命中未安排工序 -> 切 unplanned 页签 + 消费 locateBoard + 窄屏在 scrollRestored 后揭示抽屉一次（宽屏不抢滚）
          for (const isNarrow of [true, false]) {
            narrow = isNarrow;
            scrollLog.length = 0;
            let unpConsumed = 0, unpUnlocked = 0, setUnpLocate;
            const countUnpUnlock = () => { unpUnlocked += 1; };
            function UnplannedCrossPageHost() {
              const [loc, setLoc] = React.useState({ scrollRestored: false, locateBoard: true });
              setUnpLocate = setLoc;
              const consume = React.useCallback(() => { unpConsumed += 1; setLoc(p => ({ ...p, locateBoard: false })); }, []);
              return React.createElement(WorkbenchPageContext.Provider, { remember() {}, scrollRestored: loc.scrollRestored, savedScroll: () => false, locateBoard: loc.locateBoard, consumeLocateBoard: consume, unlockSidebar: countUnpUnlock },
                React.createElement(RunCandidateWorkspace, {
                  view: 'gantt',
                  initialContext: { run_ref: runRef, candidate_ref: candA, operation_ref: unschedOp.operation_ref },
                  onNavigate() {}, renderAdoption: () => null, renderTrial: () => null, navigation: null,
                  runHistoryReturn: { view: 'analysis', context: {} },
                }));
            }
            const upm = h.mount(UnplannedCrossPageHost, {});
            await upm.settle();
            const activeTab = h.walk(upm.tree).find(n => n.type === 'button' && n.props.role === 'tab' && n.props['aria-selected'] === true);
            assert.strictEqual(activeTab && activeTab.props.id, 'rc-detail-tab-unplanned', 'R8-A5 命中未安排工序切到 unplanned 页签');
            assert.strictEqual(unpConsumed, 1, 'R8-A5 命中未安排工序立即消费 locateBoard');
            assert(h.walk(upm.tree).find(n => n.type === 'aside' && n.props['aria-label'] === '候选工序详情'), 'R8-A5 命中未安排工序打开详情抽屉');
            assert.deepEqual(scrollLog, [], 'R8-A5 未安排工序：scrollRestored=false 前绝不抢滚');
            setUnpLocate(p => ({ ...p, scrollRestored: true }));
            await upm.settle();
            assert.deepEqual(
              scrollLog,
              isNarrow ? [{ who: 'detail', opts: { block: 'nearest' } }] : [],
              isNarrow ? 'R8-A5 窄屏恢复完成后揭示详情抽屉一次且画板不抢滚' : 'R8-A5 宽屏恢复完成后不额外滚页',
            );
            assert.strictEqual(unpUnlocked, 0, 'R8-A5 入口命中未安排工序：切到未安排页签是入口定位，不解开侧栏锁');
            upm.unmount();
          }
        } finally {
          restoreSpy();
          RunCandidateAPI.catalog = origCatalog;
          RunCandidateAPI.workspace = origWorkspace;
          RunCandidateAnalysisAPI.analysis = origAnalysis;
          stack.restore();
        }
      }
    }

    // 7) R10-A1 / R10-A2 回归：
    //    7a) 正式计划甘特首次主读取消或报错后点「刷新重试」：取消、报错期间不消费 locateBoard；重试读通后按入口焦点（批次焦点、原安排焦点）
    //        精确选中，在 scrollRestored 后揭示画板一次；原安排焦点被入口搜索词遮挡时，按需读到完整对照的同一轮清空搜索词。
    //    7b) 正式甘特设备视图里外协组只剩原安排行（当前安排移出日期窗、两条重叠的原安排在窗内）：展开后只有首行带「折叠」按钮，
    //        次行只写「原安排 · 重叠子行 2/2」不重复组名，悬浮提示不重复组名；点按钮折回外协汇总行。
    {
      const PlanAPI = h.module('PlanAPI.js'), PlanGantt = h.module('PlanGantt.jsx').default, M = h.module('PlanGanttModel.js');
      const GanttGraph = h.module('GanttGraph.js'), failure = h.module('shared/contract/kit.js').failure;
      // 7a) 计划甘特首读取消 / 报错后刷新重试
      {
        const base = h.processFixture();
        const planRef = base.plan.plan_ref, [tA, tB] = base.tasks;
        const batchRef = h.reference(4901), beforeRef = h.reference(4902);
        const beforeTask = { ...tB, plan_ref: h.reference(4903), task_ref: beforeRef, start: '2026-05-11T09:30:00', end: '2026-05-11T10:30:00' };
        const baselineItems = [{ operation_ref: tB.operation_ref, change: 'changed', changed_fields: ['start', 'end'], before_in_scope: true, after_in_scope: true,
          before: beforeTask, after: { task_ref: tB.task_ref } }];
        const planData = { ...base, projections: { ...base.projections,
          delivery_risks: { state: 'available', summary: { closed_out_batch_count: 0, completed_actual_batch_count: 0 }, issues: [], items: [{
            batch_ref: batchRef, batch_id: tA.batch_id, part_no: 'P-R10', part_label: '零件R10', due_date: '2026-05-15', due_state: 'specified', due_issue: null,
            completion_state: 'complete', planned_finish: base.tasks[2].end, partial_planned_finish: null, risk: 'on_time', delay_hours: 0, delivery_source: 'planned',
            unscheduled_operation_count: 0, ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, issues: [] }] },
          baseline: { state: 'available', baseline_plan: { plan_ref: beforeTask.plan_ref, display_name: '原正式计划', version: 4, is_current_official: false },
            items: [], item_count: baselineItems.length, items_complete: false } } };
        const planResult = { data: planData, meta: { as_of: '2026-05-11T12:00:00', snapshot_ref: 'p'.repeat(32) }, warnings: [] };
        const catalogResult = { data: { plans: [planData.plan], page: { has_more: false } }, warnings: [] };
        const readFailed = failure('计划读取失败，请刷新重试。');
        // 主读按读取轮次走剧本（planScript）：每次 reload 进入下一轮；取消（enabled 为 false）时停在“已取消”。
        let planScript = [];
        const origUseQuery = SessionQuery.useQuery, origBaseline = PlanAPI.baseline;
        SessionQuery.useQuery = (_load, deps, options = {}) => {
          const [round, setRound] = React.useState(0);
          const reload = () => setRound(value => value + 1);
          if (deps[0] !== planRef) return { loading: false, error: null, result: catalogResult, shown: catalogResult, reload };
          const phase = options.enabled === false ? 'paused' : planScript[Math.min(round, planScript.length - 1)];
          const state = phase === 'ok' ? { loading: false, error: null, result: planResult }
            : phase === 'error' ? { loading: false, error: readFailed, result: null }
              : { loading: phase === 'loading', error: null, result: null };
          return { ...state, shown: state.result, reload };
        };
        const baselineReads = [];
        PlanAPI.baseline = async (_ref, scope) => { baselineReads.push(scope); return { data: { ...planData.projections.baseline, items: baselineItems, items_complete: true } }; };
        const scrollLog = [];
        let consumed = 0, setLocate;
        function PlanRetryHost({ initialContext }) {
          const [loc, setLoc] = React.useState({ scrollRestored: false, locateBoard: true });
          setLocate = setLoc;
          const consume = React.useCallback(() => { consumed += 1; setLoc(p => ({ ...p, locateBoard: false })); }, []);
          return React.createElement(WorkbenchPageContext.Provider, { remember() {}, scrollRestored: loc.scrollRestored, savedScroll: () => false, locateBoard: loc.locateBoard, consumeLocateBoard: consume, unlockSidebar() {} },
            React.createElement(PlanWorkspace, { view: 'gantt', initialContext, onNavigate() {}, renderTrial: () => null }));
        }
        const restoreSpy = installScrollSpy((type, props) => (
          props['data-plan-scroll'] ? 'board' : type === 'aside' && props.id === 'plan-gantt-detail' ? 'detail' : null
        ), scrollLog, { clientWidth: 1000, clientHeight: 160 });
        const pressedBar = (tree, taskRef, before) => h.walk(tree).some(n => n.type === 'button' && n.props['data-plan-task'] === taskRef
          && !!n.props['data-before'] === before && n.props['aria-pressed'] === true);
        const retryButton = tree => h.walk(tree).find(n => n.type === 'button' && h.text(n) === '刷新重试');
        const boardReveal = [{ who: 'board', opts: { block: 'nearest', inline: 'nearest' } }];
        try {
          // 7a-1 批次焦点：首读进行中点「取消计划读取」，再点「刷新重试」读通。
          planScript = ['loading', 'ok'];
          const cancelled = h.mount(PlanRetryHost, { initialContext: { plan_ref: planRef, selected_batch_ref: batchRef } });
          await cancelled.settle();
          h.walk(cancelled.tree).find(n => n.type === 'button' && n.props['aria-label'] === '取消计划读取').props.onClick(clickEvt());
          await cancelled.settle();
          assert(h.text(cancelled.tree).includes('计划读取已取消。'), 'R10-A1 计划甘特：首读取消');
          assert.strictEqual(consumed, 0, 'R10-A1 计划甘特：首读取消期间不消费 locateBoard');
          retryButton(cancelled.tree).props.onClick(clickEvt());
          await cancelled.settle();
          assert.deepEqual(scrollLog, [], 'R10-A1 计划甘特：取消后重试读通，scrollRestored=false 前不揭示画板');
          assert.strictEqual(consumed, 0, 'R10-A1 计划甘特：取消后重试读通，scrollRestored=false 前不消费 locateBoard');
          setLocate(p => ({ ...p, scrollRestored: true }));
          await cancelled.settle();
          assert(pressedBar(cancelled.tree, tA.task_ref, false), 'R10-A1 计划甘特：取消后重试按批次焦点选中首道已排工序');
          assert.deepEqual(scrollLog, boardReveal, 'R10-A1 计划甘特：取消后重试揭示画板一次');
          assert.strictEqual(consumed, 1, 'R10-A1 计划甘特：取消后重试 locateBoard 一次性消费');
          cancelled.unmount();

          // 7a-2 原安排焦点，入口搜索词遮挡它：首读报错后点「刷新重试」读通，按需读到完整对照的同一轮恢复焦点并清空搜索词。
          planScript = ['error', 'ok'];
          consumed = 0; scrollLog.length = 0; baselineReads.length = 0;
          const failed = h.mount(PlanRetryHost, { initialContext: { plan_ref: planRef, selected_task_ref: beforeRef, selected_task_side: 'before', query: 'NOMATCH-R10' } });
          await failed.settle();
          assert(h.text(failed.tree).includes('计划读取失败，请刷新重试。'), 'R10-A1 计划甘特：首读报错');
          assert.strictEqual(consumed, 0, 'R10-A1 计划甘特：首读报错期间不消费 locateBoard');
          assert.strictEqual(baselineReads.length, 0, 'R10-A1 计划甘特：首读报错时不读对照');
          retryButton(failed.tree).props.onClick(clickEvt());
          await failed.settle();
          assert.strictEqual(baselineReads.length, 1, 'R10-A1 计划甘特：重试读通后为等对照的原安排焦点读一次完整对照');
          const searchValue = h.walk(failed.tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索批次、工序、设备、人员、外协供应商').props.value;
          assert.strictEqual(searchValue, '', 'R10-A1 计划甘特：按需对照恢复原安排焦点时清空遮挡它的入口搜索词');
          assert.deepEqual(scrollLog, [], 'R10-A1 计划甘特：报错后重试读通，scrollRestored=false 前不揭示画板');
          assert.strictEqual(consumed, 0, 'R10-A1 计划甘特：报错后重试读通，scrollRestored=false 前不消费 locateBoard');
          setLocate(p => ({ ...p, scrollRestored: true }));
          await failed.settle();
          assert(pressedBar(failed.tree, beforeRef, true), 'R10-A1 计划甘特：报错后重试精确选中原安排');
          assert.deepEqual(scrollLog, boardReveal, 'R10-A1 计划甘特：报错后重试揭示画板一次');
          assert.strictEqual(consumed, 1, 'R10-A1 计划甘特：报错后重试 locateBoard 一次性消费');
          failed.unmount();
        } finally {
          restoreSpy();
          SessionQuery.useQuery = origUseQuery; PlanAPI.baseline = origBaseline;
        }
      }
      // 7b) 外协组只剩原安排行时的折叠按钮与子行说明
      {
        const data = h.fixture(), range = { range_start: '2026-05-11T08:00:00', range_end: '2026-05-11T12:00:00' };
        Object.assign(data.scope, range); Object.assign(data.time_scope, range);
        const supplier = h.reference(4930);
        const externalSide = (index, start, end) => ({ ...data.tasks[0], plan_ref: h.reference(4910), task_ref: h.reference(4920 + index), operation_ref: h.reference(4940 + index),
          sequence: 30 + index * 10, process_label: '外协电镀' + index, source: 'external', machine_ref: null, machine_label: null, operator_ref: null, operator_label: null,
          supplier_ref: supplier, supplier_label: '电镀厂', start, end, occupied_segments: [] });
        // 两道外协工序的当前安排都移出了读取范围（after_in_scope 为 false），原安排在窗内且互相重叠。
        const moved = side => ({ ...side, plan_ref: data.plan.plan_ref, task_ref: h.reference(4960 + side.sequence), start: '2026-05-13T08:00:00', end: '2026-05-13T10:00:00' });
        const before1 = externalSide(1, '2026-05-11T09:00:00', '2026-05-11T10:30:00'), before2 = externalSide(2, '2026-05-11T09:30:00', '2026-05-11T11:00:00');
        data.projections.baseline = { state: 'available', baseline_plan: { plan_ref: h.reference(4910), display_name: '原正式计划', version: 4, is_current_official: false },
          items_complete: true, item_count: 2, items: [before1, before2].map(before => ({ operation_ref: before.operation_ref, change: 'changed', changed_fields: ['start', 'end'],
            before_in_scope: true, after_in_scope: false, before, after: moved(before) })) };
        const label = '外协供应商', foldLabel = '折叠 ' + label;
        const gm = h.mount(PlanGantt, { data, prepared: h.prepare(M, data), graph: GanttGraph.create(data.gantt_graph), asOf: '2026-05-11T12:00:00', query: '', selected: null,
          mode: 'machine', onModeChange() {}, initialBaseline: true, baselineSlice: h.slice(), graphSlice: h.slice(), onSelect() {}, onQuery() {},
          scrollRestored: true, onConsumeCrossPageLocate() {} });
        await gm.settle();
        const collapsedExternal = () => h.walk(gm.tree).find(n => n.props && n.props['data-gantt-row-kind'] === 'collapsed' && n.props['data-gantt-group'] === 'external');
        const originalLanes = () => h.walk(gm.tree).filter(n => n.props && n.props['data-gantt-row-kind'] === 'original');
        assert(collapsedExternal(), 'R10-A2 计划甘特：同时有本厂设备与外协组时外协组默认折叠');
        h.walk(collapsedExternal()).find(n => n.type === 'button').props.onClick(clickEvt());
        await gm.settle();
        assert(!collapsedExternal(), 'R10-A2 计划甘特：点外协汇总行展开');
        const lanes = originalLanes();
        assert.strictEqual(lanes.length, 2, 'R10-A2 计划甘特：外协组展开后是两条重叠的原安排行');
        const foldButtons = h.walk(gm.tree).filter(n => n.type === 'button' && n.props['aria-label'] === foldLabel);
        assert.strictEqual(foldButtons.length, 1, 'R10-A2 计划甘特：只剩原安排的外协组展开后只有一个收起按钮');
        assert(h.walk(lanes[0]).includes(foldButtons[0]), 'R10-A2 计划甘特：收起按钮挂在外协组首行');
        const meta = lane => h.text(h.walk(lane).find(n => n.props && n.props.className === 'plan-resource-meta'));
        const resourceTitle = lane => h.walk(lane).find(n => n.props && n.props.className === 'plan-resource').props.title;
        assert.strictEqual(meta(lanes[0]), label + ' · 原安排 · 重叠子行 1/2', 'R10-A2 计划甘特：首行写组名与原安排子行序号');
        assert.strictEqual(meta(lanes[1]), '原安排 · 重叠子行 2/2', 'R10-A2 计划甘特：次行不重复组名');
        assert.strictEqual(resourceTitle(lanes[0]), label + ' · 原安排 · 重叠子行 1/2', 'R10-A2 计划甘特：首行悬浮提示不重复组名');
        assert.strictEqual(resourceTitle(lanes[1]), label + ' · 原安排 · 重叠子行 2/2', 'R10-A2 计划甘特：次行悬浮提示带上组名');
        foldButtons[0].props.onClick(clickEvt());
        await gm.settle();
        assert(collapsedExternal(), 'R10-A2 计划甘特：点收起按钮折回外协汇总行');
        assert.strictEqual(originalLanes().length, 0, 'R10-A2 计划甘特：折回后外协原安排行不再展开');
        gm.unmount();
      }
    }
  }

  return { r6_cluster2_contracts: true };
}
console.log('Gantt graph contracts passed: source boundary, full piece routes, shared branches, zero duration, visibility and current-only geometry');
