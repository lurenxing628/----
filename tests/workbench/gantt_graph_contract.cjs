'use strict';
const assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const { compile } = require('../../scripts/workbench/compile.cjs');
const { spawnNodeSync } = require('../_support/spawn_node.cjs');
const root = path.resolve(__dirname, '../..'), window = {};
const context = vm.createContext({ window, Date, Number, Map, Set });
const initialFiles = ['WorkbenchFormat.js', 'WorkbenchTerms.js', 'FieldContract.js', 'PointContract.js', 'PointGanttModel.js', 'PlanGanttModel.js', 'GanttPresentation.js', 'RunCandidateModel.js', 'RunBaselineModel.js', 'GanttGraph.js', 'shared/hours.js', 'ActualGanttModel.js'];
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
const ActualGanttModel = getMod('ActualGanttModel.js');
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
  plan_span: { start: at(7), end: at(12) }, task_span: { start: at(7), end: at(12) }, time_scope: { range_start: at(7), range_end: at(12) },
  projections: { calendar: { resources: [] }, occupancy: { resources: [] }, baseline: { state: 'unavailable', items: [] } } };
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
  const candidate = M.selectPrepared(M.groupPrepared(M.prepare(value), mode), query, operationRefs, null);
  return B.layoutPrepared(B.selectPrepared(candidate, B.groupPrepared(B.prepare(null), mode), query, operationRefs, false), width);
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
  const beforeRows = split.rows.filter(row => row.before), segLabels = item => ['machine', 'operator'].map(kind => PlanGanttModel.barLabel(item, kind, split.baselineLabels));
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
    const shown = M.selectPrepared(M.groupPrepared(M.prepare(value), mode), '', null, focus);
    const model = B.layoutPrepared(B.selectPrepared(shown, B.groupPrepared(B.prepare(null), mode), '', null, false), width);
    const points = G.locations(model, { candidate: true });
    return { model, points, ...G.paths(linked, model, width, { left: 0, top: 0, width, height: model.height }, { locationIndex: G.locationIndex(points) }) };
  };
  assert.deepEqual(SegmentLaneModel.bars(RunCandidateModel.prepare(split).items[1], 'machine').map(bar => [bar.segIndex, bar.entry, bar.exit]), [[0, true, false], [1, false, true]],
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
    const shown = M.selectPrepared(M.groupPrepared(M.prepare(value), mode), '', null, focus);
    const model = B.layoutPrepared(B.selectPrepared(shown, B.groupPrepared(B.prepare(null), mode), '', null, false), width);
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
  // A1 ③：正式计划超 execution_report_limit 回退整道包络条（occupied_segments 为空，split: false），独立 gantt_graph 仍带段序号时，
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
// 现场报工允许重叠：08-12 包裹 09-10 时，related 工艺路线入边落在最早开工、出边起于最晚完工的同一条 08-12（ActualGanttModel.anchorKeys）。
// 视口只露出 09-10 所在的泳道，或单资源只看 M2 时，这道工序仍计为可见，但端点条不在画面里，不画连向屏外的悬空边。
// 点标记的 24px 高只是点击命中框，连线端点取画布实绘菱形的上下沿（中心 mark.y + 12，上下各 7px）。
{
  const instant = PointGanttModel.instant, M1 = ref(220), M2 = ref(221);
  const task = id => ({ task: { task_ref: ref(id) } });
  const plan = (start, end) => ({ key: 'plan', kind: 'plan', start: instant(at(start)), end: instant(at(end)), y: 74, height: 7 });
  const report = (key, start, end, machine = null, operator = null) => ({ key, kind: 'actual', start: instant(at(start)), end: instant(at(end)), y: 14, height: 38,
    report: { actual_machine_ref: machine, actual_operator_ref: operator } });
  const row = (id, top, group, marks) => ({ kind: 'actual', group, top, height: 88, item: task(id), marks });
  const anchors = (entry, exit) => ({ anchors: { entry, exit } });
  const rows = [row(32, 0, M1, [report('outer', 8, 12, M1)]), row(31, 88, M2, [plan(6, 7)]), row(32, 176, M2, [report('inner', 9, 10, M2)]),
    row(33, 264, M2, [plan(13, 14)])];
  const taskIndex = new Map([[ref(31), anchors('plan', 'plan')], [ref(32), anchors('outer', 'outer')], [ref(33), anchors('plan', 'plan')]]);
  const model = { mode: 'machine', start: instant(at(6)), end: instant(at(14)), rows, taskIndex, height: 352 };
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
  const m2Only = draw({ ...model, rows: rows.filter(value => value.group === M2) }, { top: 0, height: model.height });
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
    [ref(51), anchors('r1', 'r2')],
    [ref(52), anchors('plan', 'plan')],
    [ref(53), anchors('plan', 'plan')],
  ]);
  const postModel = { mode: 'machine', start: instant(at(8)), end: instant(at(16)), rows: postRows, taskIndex: postTaskIndex, height: 352 };
  const postGraph = G.create({
    state: 'available', reason: null, scope: 'full_plan',
    nodes: [
      { task_ref: ref(51), operation_ref: ref(151), batch_id: 'B1', piece_id: null, sequence: 10, process_label: 'A', start: at(8), end: at(11), basis_kind: 'planned', predecessor_operation_refs: [] },
      { task_ref: ref(52), operation_ref: ref(152), batch_id: 'B1', piece_id: null, sequence: 20, process_label: 'B', start: at(11), end: at(13), basis_kind: 'planned', predecessor_operation_refs: [ref(151)] },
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
  const postM2Model = { ...postModel, rows: postRows.filter(value => value.group === M2) };
  const postM2Points = ActualGanttModel.graphLocations(postM2Model, postGraph);
  assert.equal(postM2Points.get(ref(51)).criticalOut, null, 'M2-only view hides A plan bar on M1');
  assert.equal(G.paths(G.selection(postGraph, { enabled: true }), postM2Model, width, { left: 0, top: 0, width, height: postM2Model.height }, { locationIndex: G.locationIndex(postM2Points) }).paths.length, 0,
    'Filtering to M2 omits M1 planned critical edge');

  const pointRows = [row(41, 0, M1, [plan(8, 9)]), row(42, 144, M1, [{ key: 'point', kind: 'point', start: instant(at(10)), end: instant(at(10)), y: 20, height: 24 }]),
    row(43, 300, M1, [{ key: 'plan', kind: 'plan-point', start: instant(at(11)), end: instant(at(11)), y: 64, height: 24 }])];
  const pointModel = { mode: 'machine', start: instant(at(6)), end: instant(at(14)), rows: pointRows, height: 388,
    taskIndex: new Map([[ref(41), anchors('plan', 'plan')], [ref(42), anchors('point', 'point')], [ref(43), anchors('plan', 'plan')]]) };
  const pointGraph = G.create({
    state: 'available', reason: null, scope: 'full_plan',
    nodes: [
      { task_ref: ref(41), operation_ref: ref(141), batch_id: 'B1', piece_id: null, sequence: 10, process_label: 'P1', start: at(8), end: at(9), basis_kind: 'planned', predecessor_operation_refs: [] },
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
const candidateGroups = RunCandidateModel.groupPrepared(candidateFacts, 'machine');
const preparedCandidate = RunCandidateModel.selectPrepared(candidateGroups, '', null, null);
// 原安排段按后端真实形状（core/services/workbench/facts/candidate_baseline.py 的 segment）：区间、资源、来源与实占，点事件另带点标记；
// 没有候选独有的字段（锁定、缺口列表、批次标签等）。这里的工序都是本厂设备、无人员、无实绩分段。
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
const baselineGroups = RunBaselineModel.groupPrepared(RunBaselineModel.prepare(baseline), 'machine');
const prepared = RunBaselineModel.selectPrepared(preparedCandidate, baselineGroups, '', null, true);
const sorts = [context.__normalSorts, context.__baselineSorts, context.__pointSorts], pointCalls = [], layoutTracks = PointGanttModel.layoutTracks;
PointGanttModel.layoutTracks = (...args) => { pointCalls.push({ start: args[1], end: args[2], width: args[3] }); return layoutTracks(...args); };
const compact = RunBaselineModel.layoutPrepared(prepared, 640), wide = RunBaselineModel.layoutPrepared(prepared, 10000);
assert.deepEqual([context.__normalSorts, context.__baselineSorts, context.__pointSorts], sorts);
assert.equal(pointCalls.length, 4, 'Each final width lays out current and baseline points once');
assert(pointCalls.every(call => call.start === prepared.start && call.end === prepared.end));
assert(compact.rows.filter(row => row.point).length > wide.rows.filter(row => row.point).length);
assert.deepEqual(clone(compact.rows.filter(row => !row.point && !row.baseline).map(row => row.items.map(item => [item.task.row_ref, item.start, item.end, item.overlap]))),
  clone(wide.rows.filter(row => !row.point && !row.baseline).map(row => row.items.map(item => [item.task.row_ref, item.start, item.end, item.overlap]))));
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
// 计划分析页点 Machine 2 或 Operator 1 的负荷行：跳到甘特时带上任务、资源、按资源类别的分组轴和读取范围内那一段的段序号，
// 甘特只高亮这一段（Operator 1 泳道里窗外的第一段不高亮）；普通入口选中第二段再换分组轴，页面快照重进后精确恢复这一段与分组轴。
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

  // 模型：设备维度下 B1 两段各落在自己设备的泳道；这一段的身份落在 Machine 2，整道身份也优先落在窗口内的这一段。
  const facts = M.combinePrepared(M.prepareTasks(data), M.prepareBaseline(data, M.prepareTasks(data)), M.prepareOccupancy(data, null));
  const layout = M.layoutPrepared(M.selectPrepared(M.groupPrepared(facts, 'machine')), 1000);
  const laneOf = key => layout.rows[layout.barLocations.get(key).row].id;
  assert.deepEqual([laneOf(L.barKey(split.task_ref, 0)), laneOf(L.barKey(split.task_ref, 1)), laneOf(L.barKey(split.task_ref, null))], [m1, m2, m2]);
  assert.deepEqual(layout.rows.map(row => [row.id, row.taskCount]), [[m1, 2], [m2, 1]], 'Machine 1 carries B1 segment 1 and B; Machine 2 only B1 segment 2');
  // 同一人员上的两段：读取范围内的第二段优先，不取这名人员的第一段；范围内没有这台资源的段时取它的第一段。取段读甘特事实
  // 已解析的实占段（SegmentLaneModel.parse 的结果），不再解析一遍时间。
  const parsed = task => facts.taskIndex.get(task.task_ref).segments;
  assert.deepEqual([L.resourceSegment(parsed(split), 'operator', o1, facts.scope), L.resourceSegment(parsed(split), 'machine', m1, facts.scope),
    L.resourceSegment(parsed(split), 'machine', h.reference(299), facts.scope), L.resourceSegment(parsed(whole), 'machine', m1, facts.scope)], [1, 0, null, null]);

  const result = { data, meta: { as_of: at('12:00:00'), snapshot_ref: 'narrow-read' }, warnings: [] };
  const oldQuery = SessionQuery.useQuery, oldSnapshot = PageContext.useSnapshot, navigated = [], remembered = [];
  const click = node => node.props.onClick({ currentTarget: {}, preventDefault() {} });
  const openGantt = async context => {
    const mounted = h.mount(PlanWorkspace, { view: 'gantt', initialContext: context, onNavigate() {}, renderTrial: () => null });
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
    assert.deepEqual(splitBars(gantt), [[1, false, 'Machine 1'], [2, true, 'Machine 2']], 'Only the second segment on Machine 2 is highlighted');
    const locateButton = () => gantt.nodes.find(node => node.props['aria-label'] === '定位选中任务');
    assert(!locateButton().props.disabled);
    // 详情面板的资源总负荷列 B1 在读取范围内实际占用的资源：第二段的 Machine 2 与 Operator 1，不列只在范围外第一段用到的 Machine 1。
    const loadSection = gantt.nodes.find(node => node.type === 'details' && h.walk(node).some(child => child.type === 'summary' && h.text(child) === '资源总负荷'));
    assert.equal(JSON.stringify(h.walk(loadSection).filter(node => node.type === 'strong').map(node => h.text(node))), JSON.stringify(['Machine 2', 'Operator 1']),
      'The detail lists the resources B1 occupies inside the window');
    // 放大后时间轴比视口宽（真实的横向溢出），定位把 09:30-11:00 这一段滚进视口，滚动量在溢出范围之内。
    click(gantt.nodes.find(node => node.props['aria-label'] === '放大时间轴')); await gantt.settle();
    click(locateButton()); await gantt.settle();
    const board = gantt.nodes.find(node => node.props['data-plan-scroll']).dom;
    const overflow = gantt.nodes.find(node => node.props.className === 'plan-board-inner').props.style.width - board.clientWidth;
    assert(overflow > 0 && board.scrollLeft > 0 && board.scrollLeft <= overflow,
      'Locating at 2x zoom scrolls the 09:30-11:00 segment into view within the real horizontal overflow: ' + board.scrollLeft + ' / ' + overflow);
    assert.deepEqual(['selected_task_ref', 'selected_segment_index', 'gantt_mode'].map(key => remembered.at(-1)[key]), [split.task_ref, 1, 'machine'],
      'The gantt snapshot keeps the exact segment and the grouping axis so Back lands on the same segment');
    gantt.unmount();

    const operatorGantt = await openGantt(operatorJump);
    assert.equal(axis(operatorGantt), '人员甘特时间轴');
    assert.deepEqual(splitBars(operatorGantt), [[1, false, 'Operator 1'], [2, true, 'Operator 1']],
      'On the shared operator lane only the in-window second segment is highlighted');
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
    assert.deepEqual(splitBars(restored), [[1, false, 'Operator 1'], [2, true, 'Operator 1']], 'The remembered second segment comes back exactly');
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

    // 1a) 读取范围内的普通 planned 工序（data.tasks[1]，fact.segments === null）携带资源焦点恢复：'segments' in found 命中缓存 null，不二次调 parse。
    parseCalls = 0;
    const inScopePlanned = open({ selected_task_ref: data.tasks[1].task_ref, selected_task_side: 'current', resource_kind: 'machine', resource_ref: m1 });
    await inScopePlanned.settle();
    assert.equal(parseCalls, 2, 'focusSegment reuses found.segments === null via `in` instead of reparsing empty occupied_segments');
    inScopePlanned.unmount();

    // 1b) 已完成 execution_seed 的原安排带两段实占（现行保持 unchanged）：等待对照期间快照保留段序号，读到后精确恢复第 2 段。
    data.projections.baseline = { state: 'available', reason_code: null, reason: null, basis: 'candidate_adoption',
      baseline_plan: { ...data.plan, plan_ref: origSeeded.plan_ref, version: 4, is_current_official: false }, items: [], item_count: 2, items_complete: false };
    parseCalls = 0;
    const seededBefore = open({ selected_task_ref: origSeeded.task_ref, selected_task_side: 'before', selected_segment_index: 1 });
    assert.deepEqual(focus(remembered.at(-1)), [origSeeded.task_ref, 'before', 1], 'While the comparison loads the snapshot keeps the saved focus and segment');
    await seededBefore.settle();
    assert.equal(baselineReads.length, 1, 'The saved original focus reads the complete comparison once');
    assert.equal(parseCalls, 4, 'Only prepareTasks (2 current tasks) and prepareBaseline (2 original tasks) parse segments; focusTarget parses 0 times');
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
    assert.equal(parseCalls, 3, 'Restoring an out-of-range arrangement without resource focus only parses in prepareTasks (2) and prepareBaseline (1)');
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
  printData.resources[0].label = longMachine;
  printData.resources.push({ ref: m2, label: 'Machine 2', business_code: 'M2' });
  split.occupied_segments = [segment('08:00:00', '08:30:00', m1, longMachine), segment('08:30:00', '09:00:00', m2, 'Machine 2')];
  const pointTask = { ...whole, task_ref: h.reference(4), operation_ref: h.reference(24), sequence: 30, process_label: 'C-Point',
    start: at('10:30:00'), end: at('10:30:00'), machine_ref: m1, operator_ref: null, event_kind: 'point', duration_seconds: 0, occupies_resources: false };
  printData.tasks.push(pointTask); printData.task_count = printData.tasks.length;
  const origWhole = { ...whole, plan_ref: h.reference(99), task_ref: h.reference(302), start: at('09:00:00'), end: at('09:45:00'), machine_ref: m2 };
  const origPoint = { ...pointTask, plan_ref: h.reference(99), task_ref: h.reference(304), start: at('09:45:00'), end: at('09:45:00'), machine_ref: m2 };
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
    const origOnlyM2 = { ...shortCur, plan_ref: h.reference(99), task_ref: h.reference(307), operation_ref: h.reference(37), machine_ref: m2, start: '2026-05-11T10:00:00', end: '2026-05-11T10:10:00' };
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
      machine_ref: m2, operator_ref: null, occupied_segments: [],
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
        deliveryRisks: sevenFacts.deliveryRisks, onSelect() {}, onHover() {} });
      await dense.settle();
      dense.unmount();
    } finally {
      L.taskCount = origRowTaskCount;
    }
    assert.equal(denseTaskCountCalls, 0, 'DenseRow reads precomputed row.taskCount without calling SegmentLaneModel.taskCount during render');

    // 打印态零工时点工序（row.point）：最右端点翻转到左侧不越界 [0, 640]，同轨相邻点工序分层避让不重叠且不压点菱形。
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
      mkPoint(504, 120, '2026-05-18T00:00:00'),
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
      const denseSelected = [], denseHovered = [];
      const dense = h.mount(DenseRow, { row: shortModel.rows[0], items: shortModel.rows[0].items, model: shortModel, width: 640, viewport: 640, left: 0,
        selectedRef: null, selectedBefore: false, selectedSegment: null, active: { related: new Set(), critical: new Set(), target: null },
        deliveryRisks: shortFacts.deliveryRisks, onSelect: (task, before, seg) => denseSelected.push([task.task_ref, before, seg]), onHover: info => denseHovered.push(info) });
      await dense.settle();
      const denseCanvas = h.walk(dense.tree).find(n => n.type === 'canvas');
      denseCanvas.dom.getBoundingClientRect = () => ({ left: 0, top: 0 });
      // W4 R12 MINOR 3：7 天 640px 下 1 分钟短条位于 [121.90, 122.90)，点击/悬停 x=122 精确命中，x=123 未命中。
      denseCanvas.props.onClick({ clientX: 122, clientY: 20 });
      denseCanvas.props.onMouseMove({ clientX: 122, clientY: 20 });
      denseCanvas.props.onMouseMove({ clientX: 123, clientY: 20 });
      assert.deepEqual(denseSelected, [[tinyTask.task_ref, false, null]], 'DenseRow click at x=122 hits 1px-clamped 1-minute bar');
      assert.strictEqual(denseHovered[0] && denseHovered[0].task.task_ref, tinyTask.task_ref, 'DenseRow hover at x=122 hits 1px-clamped 1-minute bar');
      assert.strictEqual(denseHovered[1], null, 'DenseRow hover at x=123 outside 1px bar misses');
      dense.unmount();
      assert.strictEqual(paintCalls.length, 2);
      const scale = 640 / (shortModel.end - shortModel.start);
      const tinyItem = shortModel.rows[0].items[0], wideItem = shortModel.rows[0].items[1];
      const tinyX = (tinyItem.start - shortModel.start) * scale;
      const wideX = (wideItem.start - shortModel.start) * scale, wideW = (wideItem.end - wideItem.start) * scale;
      const wideInset = Math.min(2, wideW * 0.1);
      assert.strictEqual(paintCalls[0].x, tinyX, 'DenseRow uses inset=0 when barWidth < 2');
      assert.strictEqual(paintCalls[0].width, 1, 'DenseRow paints at least 1px when barWidth < 1');
      assert(Math.abs(paintCalls[1].x - (wideX + wideInset)) < 1e-9, 'DenseRow preserves inset formula when barWidth >= 2');
      assert(Math.abs(paintCalls[1].width - (wideW - wideInset * 2)) < 1e-9, 'DenseRow preserves painted width formula when barWidth >= 2');
      // 验证滚动偏移与宽条内缩边界：与绘制几何共用 barGeometry/hitPaintedBar。
      const scrolledSelected = [];
      const scrolledDense = h.mount(DenseRow, { row: shortModel.rows[0], items: shortModel.rows[0].items, model: shortModel, width: 640, viewport: 200, left: 100,
        selectedRef: null, selectedBefore: false, selectedSegment: null, active: { related: new Set(), critical: new Set(), target: null },
        deliveryRisks: shortFacts.deliveryRisks, onSelect: task => scrolledSelected.push(task.task_ref), onHover() {} });
      await scrolledDense.settle();
      const scrolledCanvas = h.walk(scrolledDense.tree).find(n => n.type === 'canvas');
      scrolledCanvas.dom.getBoundingClientRect = () => ({ left: 10, top: 0 });
      scrolledCanvas.props.onClick({ clientX: 32, clientY: 20 }); // 32 - 10 + 100 = 122
      scrolledCanvas.props.onClick({ clientX: Math.floor(wideX + wideInset + 2) - 100 + 10, clientY: 20 });
      scrolledDense.unmount();
      assert.deepEqual(scrolledSelected, [tinyTask.task_ref, mediumTask.task_ref], 'DenseRow scrolled hit matches painted bar coordinates');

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
          occupied_operator_refs: [], locked: false, quantity: 1, batch_quantity: 1, data_gaps: [],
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
        const rcMounted = h.mount(RunCandidateGanttMod, { data: rcShort, prepared: h.prepare(RunCandidateModelMod, rcShort),
          comparison: null, query: '', onQuery() {}, selected: null, selectedSegment: null, onSelect: task => rcSelected.push(task && task.row_ref), subject: '候选' });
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
      assert.strictEqual(GanttPresentationMod.hitPaintedBar(visibleAt244Inset, 244.5, model1280.start, scale1280, true).task.task_ref, tinyTask.task_ref,
        'hitPaintedBar hits the same 1px bar at pointerX=244.5');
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
          occupied_operator_refs: [], locked: false, quantity: 1, batch_quantity: 1, data_gaps: [], execution_at_generation: {}, reason: null },
        { row_ref: h.reference(983), operation_ref: h.reference(984), batch_ref: h.reference(982), batch_label: 'B-P',
          part_label: 'P1', sequence: 20, process_label: 'Op2', piece_id: null, source: 'internal', status: 'scheduled',
          start: '2026-05-11T10:00:00', end: '2026-05-11T12:00:00', event_kind: 'interval', duration_seconds: 7200, occupies_resources: true,
          machine: { ref: m2, label: 'M2' }, operator: null, supplier: null, occupied_segments: [], occupied_machine_refs: [m2],
          occupied_operator_refs: [], locked: false, quantity: 1, batch_quantity: 1, data_gaps: [], execution_at_generation: {}, reason: null },
        { row_ref: h.reference(985), operation_ref: h.reference(986), batch_ref: h.reference(987), batch_label: 'B-Q',
          part_label: 'P2', sequence: 10, process_label: 'Op3', piece_id: null, source: 'internal', status: 'scheduled',
          start: '2026-05-11T08:00:00', end: '2026-05-11T12:00:00', event_kind: 'interval', duration_seconds: 14400, occupies_resources: true,
          machine: { ref: m3, label: 'M3' }, operator: null, supplier: null, occupied_segments: [], occupied_machine_refs: [m3],
          occupied_operator_refs: [], locked: false, quantity: 1, batch_quantity: 1, data_gaps: [], execution_at_generation: {}, reason: null },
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
      const rcPrintTree = h.render(RunCandidateGanttMod, { data: rcPrint, prepared: h.prepare(RunCandidateModelMod, rcPrint),
        comparison: null, query: '', onQuery() {}, selected: rcPrint.tasks[0], selectedSegment: null, onSelect() {}, subject: '候选' });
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
  const actualModel = ActualGanttModel.layoutPrepared(ActualGanttModel.selectPrepared(ActualGanttModel.groupPrepared(actualPrepared, 'machine'), { query: '', late: 'all', onlySelected: false, selected: null }), {});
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
      occupied_operator_refs: [], locked: false, quantity: 1, batch_quantity: 1, data_gaps: [],
      execution_at_generation: {}, reason: null,
    }],
    unplanned_operations: [],
    task_span: { start: at('08:00:00'), end: at('08:00:00') },
    time_scope: { range_start: at('08:00:00'), range_end: at('08:00:00') },
  });
  const rcGrouped = RunCandidateModel.groupPrepared(rcPrepared, 'machine');
  assert.strictEqual('items' in rcGrouped.groups.get(m1), false, 'RunCandidateModel.groupPrepared omits unused group.items');
  const rcSelected = RunCandidateModel.selectPrepared(rcGrouped, '', null, null);
  const rcGroup = rcSelected.groups.get(m1);
  assert.strictEqual('items' in rcGroup, false, 'RunCandidateModel.selectPrepared omits unused group.items');
  assert.equal(RunCandidateModel.groupRows(rcGroup, rcSelected.start, rcSelected.end, 640).length, 1, 'Point rows are laid out from full group.points and filtered by shownPoints');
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
    const segModel = ActualGanttModel.layoutPrepared(ActualGanttModel.selectPrepared(ActualGanttModel.groupPrepared(segPrepared, 'machine'), { query: '', late: 'all', onlySelected: false, selected: null }), {});
    const critEdges = [
      { from_task_ref: tA, from_segment: 0, to_task_ref: tB, edge_type: 'machine' },
      { from_task_ref: tB, to_task_ref: tC, edge_type: 'process' },
      { from_task_ref: tC, to_task_ref: tA, to_segment: 1, edge_type: 'machine' },
      { from_task_ref: tA, from_segment: 1, to_task_ref: tD, edge_type: 'operator' },
    ];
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
        { ...mkTask(tB, 20, '09', '10', m1r, o1r), basis_kind: 'planned', predecessor_operation_refs: [] },
        { ...mkTask(tC, 30, '10', '11', m2r, o2r), basis_kind: 'planned', predecessor_operation_refs: [h.reference(980 + 20)] },
        { ...mkTask(tD, 40, '12', '13', m2r, o2r), basis_kind: 'planned', predecessor_operation_refs: [] },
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
    const chainTree = h.render(ActualGanttControls.Chain, { index: segIndex, model: segModel, onLocate: (ref, segIndex) => locatedCalls.push([ref, segIndex]) });
    const chainNodes = h.walk(chainTree).filter(node => node.props['data-chain-node']);
    const chainReasons = h.walk(chainTree).filter(node => node.props['data-chain-edge-reason']);
    assert.deepEqual(chainNodes.map(n => n.props['data-chain-node']), [tA, tB, tC, tA, tD], 'A1: Chain lists all 5 ordered step nodes including revisited segmented task');
    assert.deepEqual(chainNodes.map(n => n.props['data-chain-segment']), [0, undefined, undefined, 1, undefined], 'A1: Chain annotates segment steps on multi-segment execution_seed');
    assert(h.text(chainNodes[0]).includes('第 1 / 2 段实占') && h.text(chainNodes[3]).includes('第 2 / 2 段实占'), 'A1: Chain displays segment ordinal text');
    assert.strictEqual(chainReasons.length, 4, 'A1: Chain shows all 4 edge reasons');
    assert(h.text(chainTree).includes('当前显示 4 / 4 道关键工序'), 'A1: Chain footer counts unique critical_task_refs');
    chainNodes.forEach(node => node.props.onClick({ currentTarget: {} }));
    assert.deepEqual(locatedCalls, [[tA, 0], [tB, null], [tC, null], [tA, 1], [tD, null]], 'MINOR 6: Chain click forwards (taskRef, segIndex) to onLocate');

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
          task: { ...mkTask(tExt, 20, '08', '12', null, null), machine_ref: null, operator_ref: null },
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
    const extModel = ActualGanttModel.layoutPrepared(ActualGanttModel.selectPrepared(ActualGanttModel.groupPrepared(extPrepared, 'machine'), { query: '', late: 'all', onlySelected: false, selected: null }), {});
    const extGraph = GanttGraphMod.create({
      state: 'available',
      nodes: [
        { ...mkTask(tPrev, 10, '07', '08', m1r, o1r), basis_kind: 'planned', predecessor_operation_refs: [] },
        { ...mkTask(tExt, 20, '08', '12', null, null), basis_kind: 'execution_seed', entry_report_ref: extR1, exit_report_ref: extR2, predecessor_operation_refs: [h.reference(990)] },
        { ...mkTask(tNext, 30, '12', '13', m1r, o1r), basis_kind: 'planned', predecessor_operation_refs: [h.reference(1000)] },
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
    const ptGrouped = ActualGanttModel.selectPrepared(ActualGanttModel.groupPrepared(ptPrepared, 'machine'), { query: '', late: 'all', onlySelected: false, selected: null });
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
    const singleTree = h.render(ActualGanttControls.Chain, { index: singleIndex, model: segModel, onLocate: () => {} });
    assert.deepEqual(h.walk(singleTree).filter(node => node.props['data-chain-node']).map(n => n.props['data-chain-node']), [tA], 'A1: 0-edge chain falls back to critical_task_refs');
    assert.strictEqual(h.walk(singleTree).filter(node => node.props['data-chain-edge-reason']).length, 0);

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
      index: dualGraph, model: segModel, onLocate: (taskRef, segIdx) => dualClicks.push([taskRef, segIdx]),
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
      machine_ref: m1r, operator_ref: o1r, duration_hours: 3, event_kind: 'interval', occupies_resources: true,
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
    const detailTree = h.render(PlanDetailsUI.TaskDetail, {
      data: secData, prepared: secPrepared, graph: secGraph, selected: { task: secTask, before: false },
      onSelect() {}, onRelated() {}, onCollapse: null, renderTrial: () => null, scope: {}, query: '', disabled: false,
      baselineSlice: { loading: false, error: null }, graphSlice: { loading: false, error: null },
    });
    const detailText = h.text(detailTree);
    assert(detailText.includes('设备变化（含后续实占段）') && detailText.includes('M1 ⇒ M1 → M2'), 'R3 MINOR 2: secondary-segment machine change displayed: ' + detailText);
    assert(detailText.includes('人员变化（含后续实占段）') && detailText.includes('O1 ⇒ O1 → O2'), 'R3 MINOR 2: secondary-segment operator change displayed: ' + detailText);
  }
  return { out_of_scope_focus_print_and_occupancy: true };
}
const focusPrint = spawnNodeSync([path.join(__dirname, '../_support/gantt_current_runtime.cjs')], {
  cwd: root, timeout: 30000, input: JSON.stringify({ root, program: `return (${outOfScopeFocusPrintAndOccupancy.toString()})(h, assert);` })
}, 'Out-of-range focus, print segments and occupancy reasons contract');
assert.deepEqual(JSON.parse(focusPrint.stdout).result, { out_of_scope_focus_print_and_occupancy: true });
console.log('Gantt graph contracts passed: source boundary, full piece routes, shared branches, zero duration, visibility and current-only geometry');
