import React from './shared/runtime/react.js';
import M from './ActualGanttModel.js';
import C from './ActualGanttContract.js';
import W from './ActualGanttWindow.js';
import ResourceControls, { Button, ErrorBox, Modal } from './ResourceControls.jsx';
import { Toolbar, Range, Chain } from './ActualGanttControls.jsx';
import APSPlanAPI from './PlanAPI.js';
import PlanSelectionModel from './PlanSelectionModel.js';
import ActualGanttAPI from './ActualGanttAPI.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchCaption from './WorkbenchCaption.jsx';
import GanttGraph from './GanttGraph.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import GanttPresentation from './GanttPresentation.js';
import APSWorkbenchTransport from './shared/network/transport.js';
import WorkbenchControls from './WorkbenchControls.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import GanttGraphLayer from './GanttGraphLayer.jsx';
import GanttPresentationUI from './GanttPresentationUI.jsx';
import ActualGanttRows from './ActualGanttRows.jsx';
import GanttRouteList from './GanttRouteList.jsx';
import { failure, ref48 } from './shared/contract/kit.js';
import { useQuery } from './shared/session/query.js';

function savedView(value) {
  if (value === undefined) return null;
  const object = item => item !== null && typeof item === 'object' && !Array.isArray(item);
  const reference = item => item === null || ref48(item);
  const valid = object(value) && object(value.view) && object(value.position) && Number.isFinite(value.zoom) && value.zoom >= 1 && value.zoom <= 1024;
  if (!valid) throw failure('现场实际甘特的查看状态无效，没有改选其他工序。');
  const v = value.view;
  // “剩余安排预计晚完成”筛选已随剩余安排退役：浏览器里记住的旧查看状态按全部工序恢复，不让旧状态卡住首屏；其他未知筛选照常拒绝。
  const late = v.late === 'forecastLate' ? 'all' : v.late;
  if (!Object.prototype.hasOwnProperty.call(M.views, v.mode) || !Object.prototype.hasOwnProperty.call(M.lateLabels, late)
    || typeof v.query !== 'string' || v.query.length > 200 || !reference(v.selected) || !reference(v.report)
    || !['onlySelected', 'details', 'chain'].every(key => typeof v[key] === 'boolean')
    || !object(v.collapsed) || !Object.values(v.collapsed).every(item => typeof item === 'boolean')
    || !Number.isFinite(value.position.centerAt) || !Number.isFinite(value.position.windowSpan) || value.position.windowSpan <= 0
    || !Number.isFinite(value.position.top) || value.position.top < 0)
    throw failure('现场实际甘特的查看状态无效，没有改选其他工序。');
  return late === v.late ? value : { ...value, view: { ...v, late } };
}
// 顶层键集与 return_to 已由 WorkbenchNavigation.admit 按受控导航声明准入；查看范围只在 scope 里，这里核对范围与定位取值。
function initial(context) {
  const input = { ...context.scope }, scope = {};
  const taskRef = context.task_ref;
  const allowed = ['plan_ref', 'source', 'range_start', 'range_end', 'plan_finish_date_from', 'plan_finish_date_to', 'resource_type', 'resource_ref', 'batch_ids', 'task_ref', 'query', 'focus', 'as_of', 'snapshot_ref', 'kind', 'baseline_ref'];
  let issue = Object.keys(input).some(key => !allowed.includes(key)) ? '查询条件无效，请清除筛选后重试。' : null;
  if (input.baseline_ref && input.baseline_ref !== (context.plan_ref || input.plan_ref)) issue = '现场实际甘特以所选计划为对比基准，没有换成另一个计划版本。';
  if (input.query !== undefined && (typeof input.query !== 'string' || input.query.length > 200)) issue = '来源搜索条件无效。';
  if (taskRef !== undefined && taskRef !== null && !ref48(taskRef)) issue = '来源任务编号无效，请从来源页面重新打开。';
  if (context.report_ref !== undefined && !ref48(context.report_ref)) issue = '来源报工编号无效，请从现场记录重新打开。';
  if (context.report_ref !== undefined && !ref48(taskRef)) issue = '报工关联的任务资料缺失，请刷新后重选。';
  for (const key of ['plan_ref', 'source', 'range_start', 'range_end', 'plan_finish_date_from', 'plan_finish_date_to', 'resource_type', 'resource_ref', 'batch_ids', 'task_ref'])
    if (input[key] !== undefined && input[key] !== null && input[key] !== '') scope[key] = input[key];
  if (context.plan_ref) scope.plan_ref = context.plan_ref;
  if (!context.actual_view && taskRef !== undefined && taskRef !== null && !scope.task_ref
    && Object.keys(scope).every(key => key === 'plan_ref' || key === 'source' || key === 'task_ref'))
    scope.task_ref = taskRef;
  let persisted = null;
  try { persisted = savedView(context.actual_view); } catch (failure) { issue = failure.message; }
  let admittedScope = scope;
  if (!issue && scope.plan_ref) {
    try { admittedScope = C.scope(scope); } catch (failure) { issue = failure.message; }
  }
  return { scope: admittedScope, issue, persisted, query: typeof input.query === 'string' ? input.query : '',
    selected: taskRef === undefined ? null : taskRef, report: context.report_ref === undefined ? null : context.report_ref };
}
function Content({ onNavigate, initialContext }) {
  const seed = React.useMemo(() => initial(initialContext), []);
  const [scope, setScope] = React.useState(seed.scope), [refresh, setRefresh] = React.useState(0), [rangeError, setRangeError] = React.useState(null);
  const [view, setView] = React.useState(seed.persisted ? seed.persisted.view : { mode: seed.scope.resource_type || 'machine', query: seed.query, selected: seed.selected,
    report: seed.report, late: 'all', collapsed: {}, onlySelected: false, details: false, chain: false });
  const [zoom, setZoom] = React.useState(seed.persisted ? seed.persisted.zoom : 1), [position, setPosition] = React.useState({ left: 0, top: 0, width: 1000, height: 480 });
  const [hover, setHover] = React.useState(null), [exporting, setExporting] = React.useState(false), [exportBusy, setExportBusy] = React.useState(false);
  const [chainTarget, setChainTarget] = React.useState(null);
  const [locateNotice, setLocateNotice] = React.useState(''), [navigationNotice, setNavigationNotice] = React.useState(null);
  const [exportError, setExportError] = React.useState(null), [exportNotice, setExportNotice] = React.useState(''), [staleSnapshot, setStaleSnapshot] = React.useState(null), [restore, setRestore] = React.useState(seed.persisted ? seed.persisted.position : null);
  const [chainOpen, setChainOpen] = React.useState(false);
  const board = React.useRef(null), detailsPanel = React.useRef(null), frame = React.useRef(null), pending = React.useRef(!seed.persisted && seed.selected ? { task: seed.selected } : null), downloadController = React.useRef(null);
  const initialJump = React.useRef(!seed.persisted && Boolean(seed.selected));
  const defaultWindowApplied = React.useRef(!!seed.persisted);
  const measuredWidth = React.useRef(null), zoomRef = React.useRef(zoom), restoreRef = React.useRef(restore);
  zoomRef.current = zoom; restoreRef.current = restore;
  const { labelWidth, viewport } = W.dimensions(position.width);
  const patch = change => setView(previous => ({ ...previous, ...change }));
  React.useEffect(() => {
    if (view.details && detailsPanel.current && window.innerWidth <= 1050) detailsPanel.current.scrollIntoView({ block: 'nearest' });
  }, [view.details]);
  function collapseDetails() {
    patch({ details: false });
    const button = document.querySelector('[aria-controls="actual-gantt-detail"]');
    if (button) button.focus();
  }
  // 没选计划时先读当前正式计划，找到后换成按它读取；同一计划刷新、换范围期间继续显示上一次读到的甘特（保留键是计划），导出只认当前结果。
  const read = useQuery(async signal => {
    if (seed.issue) throw failure(seed.issue);
    if (!scope.plan_ref) {
      if (Object.keys(scope).some(k => k !== 'source')) throw failure('来源范围缺少计划，请选择计划。');
      const catalog = await APSPlanAPI.catalog({ collection: 'history', size: 1 }, signal);
      const current = PlanSelectionModel.defaultPlan(catalog.data.plans);
      if (!current) throw failure('没有可读取的当前正式计划，请先选择计划。');
      if (!signal.aborted) setScope(C.scope({ plan_ref: current.plan_ref }));
      return null;
    }
    const response = await ActualGanttAPI.load(scope, signal);
    if (seed.selected && (scope.task_ref === seed.selected || initialContext.operation_ref)) {
      const item = response.data.items.find(row => row.task.task_ref === seed.selected);
      if (initialJump.current && scope.task_ref === seed.selected && !item) throw failure('当前范围里找不到来源任务，请清除来源范围或从来源页面刷新后重新打开。');
      if (item && initialContext.operation_ref && item.task.operation_ref !== initialContext.operation_ref) throw failure('来源工序与所选计划任务不一致，请重新选择工序。');
    }
    if (!signal.aborted) initialJump.current = false;
    return response;
  }, [scope, refresh], { keep: scope.plan_ref });
  const result = read.result, loading = read.loading, error = rangeError || read.error;
  React.useEffect(() => () => { if (downloadController.current) downloadController.current.abort(); cancelAnimationFrame(frame.current); }, []);
  const displayResult = read.shown;
  const data = displayResult && displayResult.data;
  const captionPlan = !loading && !error && data && data.plan;
  const captionStatus = captionPlan && (captionPlan.is_current_official ? WorkbenchTerms.current_official : WorkbenchTerms.historical_official);
  WorkbenchCaption.useCaption(captionStatus ? {
    reference: captionPlan.plan_ref, label: '对照计划', name: captionPlan.display_name, status: captionStatus,
    version: WorkbenchTerms.plan_version(captionPlan.version),
    range: data.scope.plan_finish_date_from && data.scope.plan_finish_date_to ? '计划完工 ' + data.scope.plan_finish_date_from + ' 至 ' + data.scope.plan_finish_date_to : undefined
  } : null);
  const selectedFilter = view.onlySelected ? view.selected : null;
  const prepared = React.useMemo(() => {
    if (!data) return null;
    const facts = M.prepare(data, displayResult.meta.as_of); facts.graph = GanttGraph.create(data.gantt_graph); return facts;
  }, [data, displayResult && displayResult.meta.as_of]);
  const grouped = React.useMemo(() => prepared ? M.groupPrepared(prepared, view.mode) : null, [prepared, view.mode]);
  const visible = React.useMemo(() => grouped ? M.selectPrepared(grouped, view) : null,
    [grouped, view.query, view.late, view.onlySelected, selectedFilter]);
  const model = React.useMemo(() => visible ? M.layoutPrepared(visible, view.collapsed) : null, [visible, view.collapsed]);
  const stats = React.useMemo(() => data ? M.metrics(data) : null, [data]);
  const taskIndex = prepared && prepared.taskIndex;
  const snapshotPosition = model ? W.capture(position, viewport, model, zoom) : null;
  function pageContext() {
    return {
      plan_ref: scope.plan_ref, task_ref: view.selected, scope: { ...scope, query: view.query },
      ...(snapshotPosition ? { actual_view: { view, zoom, position: snapshotPosition } } : {}),
      ...(initialContext.return_to ? { return_to: initialContext.return_to } : {})
    };
  }
  WorkbenchPageContext.useSnapshot(data ? pageContext() : null, !!data && !loading && !error && !seed.issue && !restore);
  const measure = () => {
    const node = board.current; if (!node) return;
    const previousWidth = measuredWidth.current;
    if (previousWidth !== null && previousWidth !== node.clientWidth && defaultWindowApplied.current && !restoreRef.current && !pending.current) {
      const previousViewport = W.dimensions(previousWidth).viewport;
      pending.current = { center: (node.scrollLeft + previousViewport / 2) / (previousViewport * zoomRef.current) };
    }
    measuredWidth.current = node.clientWidth;
    setPosition({ left: node.scrollLeft, top: node.scrollTop, width: node.clientWidth, height: node.clientHeight });
  };
  React.useLayoutEffect(() => {
    if (!board.current) return;
    measure(); const resize = new ResizeObserver(measure); resize.observe(board.current);
    return () => resize.disconnect();
  }, [data]);
  const width = viewport * zoom;
  React.useLayoutEffect(() => {
    const node = board.current; if (!node || !model || loading) return;
    if (!defaultWindowApplied.current) {
      defaultWindowApplied.current = true;
      const next = W.initial(model);
      if (!pending.current) pending.current = { center: next.center };
      setZoom(next.zoom);
      if (next.zoom !== zoom) return;
    }
    // Restore only after the measured width is rendered; the initial width can clamp scrollLeft.
    if (restore && position.width !== node.clientWidth) { measure(); return; }
    if (restore) {
      const nextZoom = W.restoreZoom(restore, model);
      if (nextZoom !== zoom) { setZoom(nextZoom); return; }
      node.scrollLeft = W.restoreLeft(restore, viewport, model, zoom); node.scrollTop = restore.top; setRestore(null);
    }
    if (pending.current) {
      if (pending.current.task) {
        const targetReport = pending.current.report !== undefined ? pending.current.report : view.report;
        const reportRow = model.reportLocations.get(targetReport);
        const row = reportRow && reportRow.item.task.task_ref === pending.current.task ? reportRow : model.locations.get(pending.current.task);
        if (row) { const fact = model.taskIndex.get(pending.current.task), report = fact.reportIndex.get(targetReport), at = report && Number.isFinite(report.start) ? report.start : fact.baseline.start;
          node.scrollTop = Math.max(0, row.top - node.clientHeight / 3); node.scrollLeft = (at - model.start) / (model.end - model.start) * width - viewport / 3; }
      } else node.scrollLeft = pending.current.center * width - viewport / 2;
      pending.current = null;
    }
    measure();
  }, [width, model, restore, position.width, loading]);
  React.useEffect(() => { setHover(null); setChainTarget(null); }, [view, position.top, position.left]);
  // 计划甘特的确认提示连同跳转目标在点击时算定；范围（换范围、刷新）、选中工序或搜索词一变，旧提示就作废。
  React.useEffect(() => { setNavigationNotice(null); }, [scope, view.selected, view.query]);
  function zoomTo(next) { pending.current = { center: W.anchor(model, view.selected, view.report) }; setZoom(Math.max(1, Math.min(1024, next))); }
  function fitView() { pending.current = { center: .5 }; setZoom(1); pan(0); }
  function zoomKeys(event) {
    const action = ResourceControls.timelineZoomKey(event);
    if (!action) return;
    event.preventDefault();
    if (action === 'fit') fitView(); else zoomTo(ResourceControls.timelineZoomStep(zoom, action === 'in' ? 1 : -1, 1024));
  }
  function pan(left) { if (board.current) { board.current.scrollLeft = Math.max(0, left); measure(); } }
  function locate(taskRef = view.selected, segIndex = null) {
    if (!model) return;
    if (!taskIndex.has(taskRef)) {
      setLocateNotice('这道工序不在当前日期、资源或批次范围内，请调整范围后定位。'); return;
    }
    const fact = taskIndex.get(taskRef);
    let targetReport = taskRef === view.selected ? view.report : null;
    let laneId = null;
    if (segIndex !== null) {
      const seg = graph.nodes.get(taskRef).segments[segIndex];
      const reportFact = fact.reportIndex.get(seg.report_ref);
      if (!reportFact) {
        setLocateNotice('关键链对应的冻结报工已作废或不在当前报工记录中，无法定位到该段报工。'); return;
      }
      if (!reportFact.mark) {
        setLocateNotice('关键链对应的报工缺少实际开工时间，当前甘特无对应标记可定位。'); return;
      }
      targetReport = seg.report_ref;
      laneId = view.mode === 'batch'
        ? fact.item.task.batch_id
        : (reportFact['actual_' + view.mode + '_ref'] || 'unbound');
    }
    setLocateNotice('');
    const hidden = !model.shownRefs.has(taskRef);
    const collapsed = { ...view.collapsed };
    if (laneId !== null) delete collapsed[laneId];
    else model.groups.filter(g => g.members.has(taskRef)).forEach(g => delete collapsed[g.id]);
    pending.current = { task: taskRef, report: targetReport };
    patch({ selected: taskRef, report: targetReport, collapsed: hidden ? {} : collapsed,
      ...(hidden ? { query: '', late: 'all', onlySelected: false } : {}) });
  }
  function abortExport() {
    if (downloadController.current) {
      downloadController.current.abort();
      downloadController.current = null;
    }
    setExportBusy(false);
  }
  function closeExport() {
    abortExport();
    setExporting(false);
  }
  function apply(next) {
    try {
      const nextScope = C.scope(next);
      closeExport();
      initialJump.current = false; defaultWindowApplied.current = false; pending.current = null; setRestore(null);
      setScope(nextScope); patch({ collapsed: {} }); setRangeError(null); setExportNotice('');
    } catch (failure) { setRangeError(failure); }
  }
  function reload({ keepExport = false } = {}) {
    abortExport();
    if (!keepExport) setExporting(false);
    if (snapshotPosition) setRestore(snapshotPosition);
    pending.current = null;
    setNavigationNotice(null); setRefresh(n => n + 1); setRangeError(null); setExportNotice('');
  }
  function select(item, report) { setLocateNotice(''); patch({ selected: item.task.task_ref, report: report ? report.report_ref : null }); }
  const selectedFact = taskIndex && taskIndex.get(view.selected), selected = selectedFact && selectedFact.item;
  const report = selectedFact && view.report ? selectedFact.reportIndex.get(view.report)?.report || null : null;
  const selectedLines = React.useMemo(
    () => view.details && selected && model ? M.describe(selected, model.labels, report).map((line, i) => <p key={i}>{line}</p>) : null,
    [view.details, selected, model && model.labels, report]
  );
  const reportOptions = React.useMemo(
    () => view.details && selected ? selected.execution.reports.map(r => <option key={r.report_ref} value={r.report_ref}>{r.report_no}</option>) : null,
    [view.details, selected && selected.execution.reports]
  );
  const gapReportButtons = React.useMemo(
    () => view.details && selectedFact ? selectedFact.gapReports.map(row => <Button key={row.report_ref} icon="search"
      onClick={() => patch({ report: row.report_ref })}>查看待补报工 {row.report_no}</Button>) : null,
    [view.details, selectedFact && selectedFact.gapReports]
  );
  const hoverTip = React.useMemo(
    () => !hover || !model ? '' : hover.title || M.describe(hover.item, model.labels, hover.report).join('\n'),
    [hover && hover.title, hover && hover.item, hover && hover.report, model && model.labels]
  );
  const graph = prepared && prepared.graph;
  const targetRef = chainTarget && chainTarget[0] || view.selected;
  const active = React.useMemo(() => graph ? GanttGraph.selection(graph, { enabled: view.chain, targetRef }) : null, [graph, view.chain, targetRef]);
  const graphLocations = React.useMemo(() => model ? M.graphLocations(model, graph) : null, [model, graph]);
  const locationIndex = React.useMemo(() => graphLocations ? GanttGraph.locationIndex(graphLocations) : null, [graphLocations]);
  // 行坐标从 52px 吸顶时间轴下方算起：可见行是 [scrollTop, scrollTop + 视口高 - 52)。
  const geometry = React.useMemo(() => model ? GanttGraph.paths(active, model, width, {
    top: position.top, height: position.height - 52, left: position.left, width: viewport
  }, { locationIndex }) : null, [active, model, width, position.top, position.left, position.height, viewport, locationIndex]);
  const axis = React.useMemo(() => model ? GanttPresentation.axis({ start: model.start, end: model.end, width, left: position.left, viewport }) : null,
    [model && model.start, model && model.end, width, position.left, viewport]);
  function clearTarget() { setHover(null); setChainTarget(null); patch({ selected: null, report: null, onlySelected: false }); }
  const hoverMark = value => { setHover(value); setChainTarget(value && value.item ? [value.item.task.task_ref] : null); };
  const exportOptions = () => ({ snapshot_ref: result.meta.snapshot_ref, format: 'csv', local_query: view.query.trim(), late_filter: view.late,
    ...(view.onlySelected ? { selected_task_ref: view.selected } : {}) });
  const exportStale = Boolean(result && staleSnapshot === result.meta.snapshot_ref);
  React.useEffect(() => { setExportError(null); }, [result && result.meta.snapshot_ref]);
  async function download() {
    if (exportBusy || exportStale || !result) return;
    if (downloadController.current) downloadController.current.abort();
    const controller = new AbortController(); downloadController.current = controller; setExportBusy(true); setExportError(null);
    try {
      const output = await ActualGanttAPI.export(scope, exportOptions(), controller.signal);
      if (controller.signal.aborted || downloadController.current !== controller) return;
      APSWorkbenchTransport.saveBlob(output.filename, output.blob);
      setExporting(false); setExportNotice(WorkbenchTerms.download_started(output.filename));
    } catch (failure) {
      if (!controller.signal.aborted && downloadController.current === controller && failure.name !== 'AbortError') {
        if (failure.code === 'snapshot_stale') setStaleSnapshot(result.meta.snapshot_ref);
        setExportError(failure);
      }
    }
    finally { if (downloadController.current === controller) { downloadController.current = null; setExportBusy(false); } }
  }
  function returnTarget() {
    return { view: 'fieldgantt', context: pageContext() };
  }
  // 跨页定位只认当前范围的读取结果 result：换范围的读取进行中（result 为 null，屏上是上一范围的过渡图），
  // 旧图上的选中工序不拼进新范围，现场记录和计划甘特都只按新范围打开。
  // 定位与搜索词只带一样，和 openPlan 相同：所选工序落在当前搜索里就只带定位、不带搜索词；没有可定位的工序（未选中或不在搜索里）时才带非空搜索词。
  // 有可定位的工序时，现场记录按（计划、任务、工序）在整份计划里定位它，范围只带计划：这里按计划基准筛的完工日期、资源等条件，
  // 和现场记录按排程行定位的口径不同，带过去会把要定位的工序筛掉；原实际甘特的完整筛选留在 return_to 里，返回时照原样恢复。
  function locatedTask() {
    const query = view.query.trim().toLowerCase();
    return result && selectedFact && selectedFact.search.includes(query) ? selectedFact.item.task : null;
  }
  function openField() {
    const task = locatedTask();
    if (task) {
      onNavigate('field', { plan_ref: scope.plan_ref, task_ref: task.task_ref, operation_ref: task.operation_ref,
        scope: { plan_ref: scope.plan_ref }, return_to: returnTarget() });
      return;
    }
    const destinationScope = { ...scope, ...(view.query ? { query: view.query } : {}) };
    // Actual uses [] for all batches; Field represents that scope by omission.
    if (destinationScope.batch_ids !== undefined && destinationScope.batch_ids.length === 0) delete destinationScope.batch_ids;
    delete destinationScope.task_ref;
    onNavigate('field', { plan_ref: scope.plan_ref, scope: destinationScope, return_to: returnTarget() });
  }
  // 正式计划甘特按计划排程时段读取：未选中具体工序时透传当前时段，完工日期、资源和非空批次带不过去；
  // 选中了具体工序时，原计划基准时段可能不包含所选正式版里已移至后续完工日的执行种子，因此不带 range_start/range_end，提示后按完整计划打开并定位所选工序。
  // 有选中工序时只带定位、不带搜索词（计划页定位即清空搜索）；空 batch_ids 表示全部批次，不算受限。
  // 跳转目标在点击时一次算定，确认提示与它一起保存：确认只打开提示里说的那个目标，不等读取完成后重算。
  function openPlan() {
    const task = locatedTask(), located = task ? task.task_ref : null, limits = [
      ...(located && scope.range_start ? ['当前计划时段 ' + scope.range_start + ' 至 ' + scope.range_end] : []),
      ...(scope.plan_finish_date_from ? ['计划完工日期 ' + scope.plan_finish_date_from + ' 至 ' + scope.plan_finish_date_to] : []),
      ...(scope.resource_ref ? ['指定' + M.views[scope.resource_type]] : []),
      ...(scope.batch_ids && scope.batch_ids.length ? ['指定的 ' + scope.batch_ids.length + ' 个批次'] : []),
    ];
    const destination = located
      ? { plan_ref: scope.plan_ref, selected_task_ref: located, return_to: returnTarget() }
      : { plan_ref: scope.plan_ref, ...(scope.range_start ? { range_start: scope.range_start, range_end: scope.range_end } : {}),
        ...(view.query ? { query: view.query } : {}), return_to: returnTarget() };
    if (!limits.length) { onNavigate('gantt', destination); return; }
    setNavigationNotice({ message: (located ? '为避免执行安排跨出当前计划时段导致定位不到，按完整计划定位所选工序，不沿用这些条件：' : '计划甘特只按计划时段读取，带不过去这些条件：')
      + limits.join('、') + '。确认后按' + (!located && scope.range_start ? '当前时段' : '完整计划') + '打开' + (located ? '，并定位所选工序' : '') + '。', destination });
  }
  return <div className="plana fg-page fg-live" data-actual-gantt>
    <div className="fg-heading"><div><h2 className="wb-page-title">现场实际甘特</h2><span className="fg-muted wb-page-context">{result ? data.plan.display_name + ' · ' + WorkbenchTerms.data_as_of(M.time(result.meta.as_of)) : loading ? '正在读取计划与现场记录' : '计划与现场记录'}</span><small className="fg-muted">计划条按原计划安排对照报工，工序路线与关键链对应当前所选正式版本的保存排程时刻。</small></div>
      <div className="wb-actions"><Button icon="refresh-cw" aria-label="刷新实际甘特" busy={loading} onClick={() => reload()} />
        <Button icon="chart-gantt" onClick={openPlan}>计划甘特</Button><Button icon="arrow-right" onClick={openField}>现场记录</Button>
        {initialContext.return_to && <Button icon="chevron-left" onClick={() => onNavigate(initialContext.return_to.view, initialContext.return_to.context)}>返回</Button>}</div></div>
    <ErrorBox error={error} />{navigationNotice && <><p className="fg-note" role="status">{navigationNotice.message}</p><span className="wb-actions">
      <Button icon="chart-gantt" onClick={() => { setNavigationNotice(null); onNavigate('gantt', navigationNotice.destination); }}>确认打开计划甘特</Button><Button icon="x" onClick={() => setNavigationNotice(null)}>取消</Button></span></>}
    {scope.plan_ref && <Range scope={scope} resources={data ? data.resources : null} onApply={apply} busy={loading} />}
    {!data && <WorkbenchControls.EmptyState kind={loading ? 'loading' : error ? 'error' : 'empty'} title={loading ? '正在读取计划与现场记录…' : error ? '现场实际甘特未读取成功' : '暂无现场实际甘特数据'}
      action={error && !loading ? <Button icon="refresh-cw" onClick={() => reload()}>刷新</Button> : undefined} />}
    {!data && !loading && <Button icon="chart-gantt" onClick={() => onNavigate('analysis', {})}>选择计划</Button>}
    {data && <><dl className="fg-metrics" aria-label="当前范围概况"><div><dt>整道已完工</dt><dd>{stats.complete}</dd></div>
        <div><dt>已报工 · 未整道完工</dt><dd>{stats.reported}</dd></div>
        <div><dt>待报工</dt><dd>{stats.pending}</dd></div>
        <div title="仅统计有确认完工时间的已完工工序"><dt>平均整道完工偏差</dt><dd>{stats.average === null ? (stats.complete ? '完工时间待核对' : '尚无已完工工序') : (stats.average > 0 ? '+' : '') + WorkbenchFormat.number(Math.round(stats.average) + 0, { digits: 0 }) + ' 分钟'}</dd></div></dl>
      {exportNotice && <p className="fg-note" role="status">{exportNotice}</p>}
      <div className="wb-gantt-detail-layout" data-details-open={view.details}><div className="wb-gantt-main-column"><section className="gb-workspace fg-workspace" aria-label="现场实际甘特工作区" onKeyDown={zoomKeys}><Toolbar {...{ view, patch, model, data, zoom, width }} onZoom={zoomTo}
        onFit={fitView} onLocate={() => locate()} onExport={() => { if (!exportStale) setExportError(null); setExportNotice(''); setExporting(true); }} exportReady={!!result} busy={exportBusy} />
        <GanttGraphLayer.Controls graph={data.gantt_graph} enabled={view.chain} onChange={chain => patch({ chain })}
          active={active} geometry={geometry} onClear={clearTarget} />
        {locateNotice && <p className="fg-note" role="status">{locateNotice}</p>}
        {view.selected && !model.shownRefs.has(view.selected) && <div role="status" className="fg-note">选中工序在当前筛选范围外，请调整筛选。</div>}
        {view.report && selected && !report && <div role="alert" className="fg-note">原报工记录不在所选工序中，未改指其他记录。</div>}
        <div className="fg-board" ref={board} data-actual-scroll tabIndex={0} aria-label="分次报工甘特" style={{ '--fg-label': labelWidth + 'px' }} onScroll={() => { cancelAnimationFrame(frame.current); frame.current = requestAnimationFrame(measure); }}>
          <div className="fg-board-inner" style={{ width: labelWidth + width, height: model.height + 52 }}><div className="fg-axis"><div className="fg-corner">{M.views[view.mode]} / 工序<small className="fg-muted fg-corner-note">含夜间</small></div>
            <div className="fg-ticks" style={{ width }}><GanttPresentationUI.Axis axis={axis} width={width} />
              <i className="fg-clock" style={{ left: (model.asOf - model.start) / (model.end - model.start) * width }} title={'数据截至 ' + M.time(displayResult.meta.as_of)} aria-hidden="true" /></div></div>
            <ActualGanttRows {...{ model, view, width, viewport, labelWidth, patch }} left={position.left} top={position.top} height={position.height} dense={data.task_count >= 1000}
              onSelect={select} onHover={hoverMark} onChainTarget={setChainTarget} active={active} />
            <GanttGraphLayer.Lines geometry={geometry} width={width} height={model.height} labelWidth={labelWidth} top={52} />
            {!model.items.length && <WorkbenchControls.EmptyState kind={view.query || view.late !== 'all' || view.onlySelected ? 'filtered' : 'empty'} title="当前范围没有匹配的工序。"
              action={view.query || view.late !== 'all' || view.onlySelected ? <Button onClick={() => patch({ query: '', late: 'all', onlySelected: false })}>清除筛选</Button> : undefined} />}</div></div>
        <div className="fg-foot"><span>{M.time(M.wire(model.start))}</span><input type="range" aria-label="时间轴水平位置" min={0} max={Math.max(0, width - viewport)} value={Math.min(position.left, width - viewport)} step="any" onChange={e => pan(Number(e.target.value))} disabled={zoom === 1} /><span>{M.time(M.wire(model.end))}</span></div>
      </section></div>{view.details && <aside ref={detailsPanel} className="wb-gantt-detail-panel fg-detail-panel" id="actual-gantt-detail" aria-label="工序详情">
        <header className="wb-gantt-detail-header"><h3>工序详情</h3><Button icon="x" aria-label="收起工序详情" onClick={collapseDetails} /></header>
        <div className="wb-gantt-detail-body">{selected ? <>
          <details className="wb-gantt-detail-section" open><summary>执行与完工偏差</summary><div className="wb-gantt-detail-section-body fg-detail-facts">
            {selectedLines}
            <label className="fg-report-selector">逐次报工 <select aria-label="选择报工详情" value={view.report === null ? '' : view.report} onChange={e => patch({ report: e.target.value === '' ? null : e.target.value })}><option value="">整道工序</option>{reportOptions}</select></label>
            <Button icon="search" disabled={!report || !report.actual_start} onClick={() => locate()}>定位本次报工</Button>
            {gapReportButtons}
            {report && <p>登记：{M.time(report.recorded_at)} · 历史版本 {report.revision_count} 条</p>}
            <Button icon="arrow-right" onClick={openField}>到现场记录核对或补齐</Button>
          </div></details>
          <details className="wb-gantt-detail-section" open><summary>完整工艺路线</summary><div className="wb-gantt-detail-section-body">
            <GanttRouteList index={graph} targetRef={selected.task.task_ref} loadedRefs={model.taskIndex}
              onSelect={ref => { locate(ref); }} />
          </div></details>
          {data.gantt_graph.state === 'available' && data.gantt_graph.critical_task_refs.length > 0 && <details className="wb-gantt-detail-section" open={chainOpen} onToggle={e => setChainOpen(e.currentTarget.open)}><summary>计划关键链</summary>{chainOpen && <div className="wb-gantt-detail-section-body">
            <Chain index={graph} model={model} onLocate={locate} /></div>}</details>}
        </> : <p className="fg-muted">点击工序查看详情与完整工艺路线。</p>}</div>
      </aside>}</div></>}
    {hover && model && <div className="fg-tip" role="tooltip" style={{ left: Math.max(8, Math.min(hover.x + 12, window.innerWidth - 368)), top: Math.max(8, Math.min(hover.y + 12, window.innerHeight - 360)) }}>{hoverTip}</div>}
    {exporting && result && <Modal title="导出现场实际甘特" icon="download" onClose={closeExport} footer={<><Button onClick={closeExport}>{exportBusy ? '取消导出' : '取消'}</Button>
      {exportStale && <Button icon="refresh-cw" onClick={() => { setExportError(null); reload({ keepExport: true }); }}>刷新后重新核对</Button>}
      <Button transfer="export" busy={exportBusy} disabled={exportStale} reason={exportStale ? '现场数据已更新，请先刷新后重新核对导出条数。' : ''} onClick={download}>下载 CSV</Button></>}>
      <div className="modal-b"><p>按当前查询范围和本次读取的数据导出全部 {model.items.length} 道匹配工序及其逐次报工，不受滚动、折叠和详情开关影响。</p>
        <p>本地搜索：{view.query.trim() || '无'}；{WorkbenchTerms.overdue}：{M.lateLabels[view.late]}；仅选中：{view.onlySelected ? '是' : '否'}。</p>
        <p>计划完工日期：{scope.plan_finish_date_from || '不限'} 至 {scope.plan_finish_date_to || '不限'}；数据截至 {M.time(result.meta.as_of)}。数据变化时下载会要求刷新。</p><ErrorBox error={exportError} /></div></Modal>}
  </div>;
}
// 侧栏直接进入时 main.jsx 传空对象作为定位上下文。
function ActualGanttWorkspace({ initialContext, ...props }) { return <Content key={JSON.stringify(initialContext)} {...props} initialContext={initialContext} />; }
export { ActualGanttWorkspace, Content as ActualGanttSession };
export default ActualGanttWorkspace;
