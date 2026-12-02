import React from './shared/runtime/react.js';
import P from './PlanContract.js';
import { useQuery } from './shared/session/query.js';
import { useResultSlice } from './shared/session/result-slice.js';
import { Button, ErrorBox, Issues } from './ResourceControls.jsx';
import { Catalog, useCatalog } from './PlanCatalogUI.jsx';
import M from './PlanGanttModel.js';
import SegmentLaneModel from './SegmentLaneModel.js';
import F from './WorkbenchFormat.js';
import PlanDetailsUI, { TaskDetail, ProjectionTables, Conflicts } from './PlanDetailsUI.jsx';
import APSPlanAPI from './PlanAPI.js';
import GanttGraph from './GanttGraph.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import WorkbenchDatePickerModel from './WorkbenchDatePickerModel.js';
import WorkbenchCaption from './WorkbenchCaption.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';
import PlanExportUI from './PlanExportUI.jsx';
import PlanGantt, { PlanGanttSource } from './PlanGantt.jsx';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import WorkbenchControls from './WorkbenchControls.jsx';
import { failure } from './shared/contract/kit.js';

// The three plan-centre tabs share the heading and task detail; the body differs: analysis = projection tables,
// gantt = the gantt board, delay = projection tables plus resource overlap. Selecting a batch or a related task on a
// tab without the gantt only selects it for the task detail; the gantt locates it when that tab is shown.
// The initial focus comes from the navigation context (WorkbenchNavigation.admit, then APSPlanNavigation): a task focus is selected_task_ref/side; a batch
// focus is selected_batch_ref, resolved exactly through delivery_risks to that batch's first scheduled task.
// 任务焦点可再带 selected_segment_index（这道工序的实占段序号，负荷行跳转与页面快照写入）选中那一段；只带 resource_ref
// （与 resource_kind 成对出现）时选中这道工序落在该资源上的那一段。甘特分组轴 ganttMode 由 WorkspacePage 持有，记作 gantt_mode。
// 当前一侧的焦点不在读取范围内时，可能是原安排对照里移出读取范围的那道当前安排：等完整对照读到后恢复（focusTarget）。
// 选中 selected = { task, before, result, segIndex, locate? }：segIndex 为 null 是整道工序，否则是这道工序的实占段序号。
// 一个会话只属于一份计划（initialContext.plan_ref）：换计划由 WorkspacePage 按计划身份整份重建会话。
function WorkspaceSession({ view, initialContext, renderTrial, navigation, onNavigate, catalog, projectionTab, onProjectionTab, ganttMode, onGanttMode }) {
  const planRef = initialContext.plan_ref;
  const [scope, setScope] = React.useState(() => {
    const result = {};
    for (const key of ['range_start', 'range_end']) if (initialContext[key] !== undefined) result[key] = initialContext[key];
    return result;
  });
  const [range, setRange] = React.useState({ start: scope.range_start || '', end: scope.range_end || '' });
  const [rangeOpen, setRangeOpen] = React.useState(false), [rangeError, setRangeError] = React.useState(null), [paused, setPaused] = React.useState(false);
  const [query, setQuery] = React.useState(initialContext.query === undefined ? '' : initialContext.query), [selected, setSelected] = React.useState(null);
  const [projectionPage, setProjectionPage] = React.useState(initialContext.projection_page || 0);
  const [relatedRef, setRelatedRef] = React.useState(null);
  const [detailsOpen, setDetailsOpen] = React.useState(initialContext.selected_task_ref !== undefined || initialContext.selected_batch_ref !== undefined);
  const detailsToggle = React.useRef(null);
  const initialFocus = React.useRef(initialContext.selected_task_ref !== undefined
    ? { ref: initialContext.selected_task_ref, side: initialContext.selected_task_side === 'before' ? 'before' : 'current',
      ...(initialContext.selected_segment_index !== undefined ? { segIndex: initialContext.selected_segment_index } : {}),
      ...(initialContext.resource_ref !== undefined ? { resource: { kind: initialContext.resource_kind, ref: initialContext.resource_ref } } : {}) }
    : initialContext.selected_batch_ref !== undefined ? { batch: initialContext.selected_batch_ref } : null);
  // 焦点带段序号时恢复这一段（数据变了、序号超出这道工序的实占段就是整道工序）；只带资源时落到这道工序在该资源上的那一段
  // （SegmentLaneModel.resourceSegment，与负荷行跳转同一取法，仅在需要按资源选段时解析实占段）；都不带、或没有实占段的工序是整道工序。
  function focusSegment(found, focus) {
    if (focus.segIndex !== undefined) return focus.segIndex < found.task.occupied_segments.length ? focus.segIndex : null;
    if (focus.resource === undefined) return null;
    const segments = 'segments' in found ? found.segments : SegmentLaneModel.parse(found.task.occupied_segments);
    return SegmentLaneModel.resourceSegment(segments, focus.resource.kind, focus.resource.ref, taskFacts.scope);
  }
  // 要恢复的焦点在哪：原安排在对照明细的 before 里；当前安排先找读取范围内的工作区安排，不在范围内时找对照明细里移出读取范围
  // 的那道当前安排（after_in_scope 为 false 的 after），它只在详情里展示、甘特上不定位。
  function focusTarget(target, items) {
    if (target.side === 'before') {
      const original = items.find(row => row.before && row.before.task_ref === target.ref);
      return original && { task: original.before, before: true, inScope: original.before_in_scope };
    }
    const fact = taskFacts.taskIndex.get(target.ref);
    if (fact) return { task: fact.task, segments: fact.segments, before: false, inScope: true };
    const moved = items.find(row => !row.after_in_scope && row.after && row.after.task_ref === target.ref);
    return moved && { task: moved.after, before: false, inScope: false };
  }
  // related 是工序衔接里的相关工序（总要定位）；页面恢复的焦点在甘特页、且在读取范围内时定位。
  function restoreFocus(target, items, related) {
    const found = focusTarget(target, items);
    if (found) setSelected({ task: found.task, before: found.before, result, segIndex: focusSegment(found, target), ...(related || view === 'gantt' && found.inScope ? { locate: true } : {}) });
    else setRangeError(failure(related ? '此计划中未找到相关工序。'
      : target.side === 'before' ? '要恢复的原安排已不存在。' : '要恢复的工序不在当前范围内。'));
  }
  // APSPlanAPI.workspace 自己校验读取范围（PlanContract.workspaceScope）。同一计划重读期间 shown 继续给上一份结果；
  // 导出、写入和按结果身份做的事只读当前 result。
  const read = useQuery(signal => APSPlanAPI.workspace(planRef, scope, signal), [planRef, scope], { enabled: !!planRef && !paused, keep: planRef });
  const result = read.result, data = result && result.data;
  const displayResult = read.shown, displayData = displayResult && displayResult.data;
  function batchTask(batchId) { return displayData.tasks.find(row => row.batch_id === batchId); }
  const taskFacts = React.useMemo(() => displayData ? M.prepareTasks(displayData) : null, [displayData]);
  const baseGraph = React.useMemo(() => displayData ? GanttGraph.create(displayData.gantt_graph) : null, [displayData]);
  const baseOccupancy = React.useMemo(() => displayData ? M.prepareOccupancy(displayData, null) : null, [displayData]);
  const chosen = selected && selected.result === displayResult ? selected : null;
  // 首屏对照不带明细：原安排一侧的焦点、或不在读取范围内的当前安排焦点，要等按需读到完整对照再恢复。
  const pendingBaselineFocus = Boolean(data && initialFocus.current && !initialFocus.current.batch
    && (initialFocus.current.side === 'before' || !taskFacts.taskIndex.has(initialFocus.current.ref))
    && data.projections.baseline.state === 'available' && data.projections.baseline.items_complete === false
    && data.projections.baseline.item_count > 0);
  React.useEffect(() => {
    if (!data || read.loading || read.error) return;
    const target = relatedRef ? { ref: relatedRef, side: 'current' } : initialFocus.current;
    if (!relatedRef && pendingBaselineFocus) return;
    // The saved focus belongs to this session's first successful read only.
    initialFocus.current = null;
    if (!target) return;
    if (target.batch) {
      const risk = data.projections.delivery_risks.items.find(row => row.batch_ref === target.batch);
      const task = risk && batchTask(risk.batch_id);
      if (task) setSelected({ task, before: false, result, segIndex: null, ...(view === 'gantt' ? { locate: true } : {}) });
      else setRangeError(failure(risk ? '该批次在这份计划里没有已排工序，没有改选其他工序。' : '这份计划里找不到该批次，没有改选其他工序。'));
      return;
    }
    restoreFocus(target, data.projections.baseline.items, !!relatedRef);
    if (relatedRef) setRelatedRef(null);
  }, [relatedRef, result, read.loading, read.error]);
  // 页面状态里选中以外的部分：读取范围、搜索、分析页签与分页、甘特分组；负荷行跳转在它上面写新的选中。
  const pageState = { ...initialContext, query, projection_tab: projectionTab, projection_page: projectionPage, gantt_mode: ganttMode };
  for (const key of ['range_start', 'range_end', 'selected_task_ref', 'selected_task_side', 'selected_segment_index', 'selected_batch_ref', 'resource_kind', 'resource_ref']) delete pageState[key];
  Object.assign(pageState, scope);
  // 选中的实占段记成段序号，返回时按分组轴精确落回这一段；还在等原安排对照的焦点原样记下。
  const remembered = chosen ? { ...pageState, selected_task_ref: chosen.task.task_ref, selected_task_side: chosen.before ? 'before' : 'current',
      ...(chosen.segIndex !== null ? { selected_segment_index: chosen.segIndex } : {}) }
    : pendingBaselineFocus ? { ...pageState, selected_task_ref: initialFocus.current.ref, selected_task_side: initialFocus.current.side,
      ...(initialFocus.current.segIndex !== undefined ? { selected_segment_index: initialFocus.current.segIndex } : {}),
      ...(initialFocus.current.resource !== undefined ? { resource_kind: initialFocus.current.resource.kind, resource_ref: initialFocus.current.resource.ref } : {}) } : pageState;
  WorkbenchPageContext.useSnapshot(remembered, !!data && !read.loading && !read.error && !paused);
  // 试调以本页当前状态为返回链接（历史走势这类根返回入口沿返回链往上找）。
  const trial = value => renderTrial({ ...value, back: { view, context: remembered } });
  function refresh() {
    initialFocus.current = null;
    setRangeError(null); setPaused(false); setSelected(null); setRelatedRef(null); read.reload();
  }
  const live = Boolean(result && result === displayResult && !read.loading);
  function selectTask(task, before = false, locate = false, segIndex = null) { initialFocus.current = null; setSelected(task ? { task, before, result: displayResult, segIndex, ...(locate ? { locate: true } : {}) } : null); }
  // 负荷或班表行跳到甘特：负荷投影与班表投影的资源集合一致，统一从已准备的资源占用里取该资源在读取范围内的第一道安排
  // （负荷投影已按实占段拆到各段资源上），并带上这道安排落在该资源上、读取范围内的那一段（SegmentLaneModel.resourceSegment，
  // 与恢复资源焦点同一取法）；没有实占段的安排整道就在自己的资源上，不带段序号。
  function openResource(resource) {
    if (!live) return;
    const first = taskFacts.taskIndex.get(effectivePrepared.occupancy.get(resource.resource_ref).resource.task_refs[0]);
    const segIndex = SegmentLaneModel.resourceSegment(first.segments, resource.kind, resource.resource_ref, taskFacts.scope);
    onNavigate('gantt', { ...pageState, query: '', gantt_mode: resource.kind, resource_kind: resource.kind, resource_ref: resource.resource_ref,
      selected_task_ref: first.task.task_ref, selected_task_side: 'current', ...(segIndex !== null ? { selected_segment_index: segIndex } : {}) });
  }
  function collapseDetails() { setDetailsOpen(false); const button = detailsToggle.current && detailsToggle.current.querySelector('button'); if (button) button.focus(); }
  function toggleRange() {
    if (!rangeOpen && data) setRange({ start: scope.range_start || data.time_scope.range_start, end: scope.range_end || data.time_scope.range_end });
    setRangeOpen(!rangeOpen);
  }
  function changeScope(next) {
    const changed = scope.range_start !== next.range_start || scope.range_end !== next.range_end;
    initialFocus.current = null;
    setScope(next); setRange({ start: next.range_start || '', end: next.range_end || '' });
    if (changed) setProjectionPage(0);
    setRangeOpen(false); setRangeError(null); setPaused(false); setSelected(null); read.reload();
  }
  function selectRelated(ref) {
    initialFocus.current = null;
    const fact = taskFacts.taskIndex.get(ref), task = fact && fact.task;
    setQuery(''); setRangeError(null);
    if (task) setSelected({ task, before: false, result, segIndex: null, locate: true });
    else {
      const node = effectiveGraph.nodes.get(ref);
      if (!node) return;
      setRelatedRef(ref); changeScope({ range_start: node.start,
        range_end: node.start === node.end ? WorkbenchDatePickerModel.nextInstant(node.end) : node.end });
    }
  }
  function applyRange(event) {
    event.preventDefault();
    if (!planRef) return;
    try {
      const time = WorkbenchDatePickerModel.factoryTime;
      const start = time(range.start), end = time(range.end);
      const unchanged = data && start === time(data.time_scope.range_start) && end === time(data.time_scope.range_end);
      let next = scope;
      if (!unchanged) {
        P.checkRange({ range_start: start, range_end: end });
        next = { ...scope, range_start: start, range_end: end };
      }
      changeScope(next);
    } catch (error) { setRangeError(error); }
  }
  const risks = data && data.projections.delivery_risks.items;
  const ready = !!data;
  const scopeWindow = data ? M.scopeWindow(data) : null;
  const scopeCaption = scopeWindow ? scopeWindow.caption : '';
  WorkbenchCaption.useCaption(data && !read.loading && !read.error && !paused ? {
    reference: data.plan.plan_ref, label: '正式计划', name: data.plan.display_name,
    status: data.plan.is_current_official ? WorkbenchTerms.current_official : WorkbenchTerms.historical_official,
    version: WorkbenchTerms.plan_version(data.plan.version),
  } : null);
  // 三份按需子读取都依附这次读取的结果身份（useResultSlice），各自只表达触发条件和产出：原安排对照要有人要（request、
  // 打开详情、恢复等对照的焦点）才读，读到后在同一轮恢复等对照的焦点；工序衔接图读到后建索引；班表时段一次给出班表与负荷。
  const snapshotScope = () => ({ ...scope, snapshot_ref: result.meta.snapshot_ref });
  const baselineSlice = useResultSlice(read, {
    when: requested => data.projections.baseline.state === 'available' && data.projections.baseline.items_complete === false
      && data.projections.baseline.item_count > 0
      && (requested || chosen && (view !== 'gantt' || detailsOpen) || pendingBaselineFocus),
    load: signal => APSPlanAPI.baseline(data.plan.plan_ref, snapshotScope(), signal).then(response => {
      const { items } = response.data;
      // 首轮读取恢复焦点时（主 effect）已清掉不等对照的焦点，读到对照时还留着的就是等对照的那个。
      if (!signal.aborted && initialFocus.current) {
        const target = initialFocus.current;
        initialFocus.current = null;
        restoreFocus(target, items, false);
      }
      return items;
    })
  });
  const restoringFocus = pendingBaselineFocus && Boolean(baselineSlice.loading || baselineSlice.error);
  const graphSlice = useResultSlice(read, {
    when: () => data.gantt_graph.state === 'available' && data.gantt_graph.nodes_complete === false
      && (view === 'gantt' || chosen && !chosen.before || relatedRef),
    load: signal => APSPlanAPI.ganttGraph(data.plan.plan_ref, snapshotScope(), signal).then(response => GanttGraph.create(response.data.gantt_graph))
  });
  const capacitySlice = useResultSlice(read, {
    when: () => data.projections.calendar.state !== 'unavailable' && data.projections.calendar.windows_complete === false
      && view !== 'gantt' && projectionTab === 'calendar',
    load: signal => APSPlanAPI.capacity(data.plan.plan_ref, snapshotScope(), signal).then(response => response.data)
  });
  const effectiveData = React.useMemo(() => {
    if (!displayData || baselineSlice.value === null && graphSlice.value === null && capacitySlice.value === null) return displayData;
    return {
      ...displayData,
      ...(graphSlice.value !== null ? { gantt_graph: graphSlice.value.graph } : {}),
      projections: {
        ...displayData.projections,
        ...(baselineSlice.value !== null ? { baseline: { ...displayData.projections.baseline, items: baselineSlice.value, items_complete: true } } : {}),
        ...(capacitySlice.value !== null ? { calendar: capacitySlice.value.calendar, occupancy: capacitySlice.value.occupancy } : {})
      }
    };
  }, [displayResult, baselineSlice.value, graphSlice.value, capacitySlice.value]);
  const baselineFacts = React.useMemo(() => displayData ? M.prepareBaseline(displayData, taskFacts, baselineSlice.value) : null, [displayData, taskFacts, baselineSlice.value]);
  const occupancyFacts = React.useMemo(() => !displayData ? null : capacitySlice.value !== null ? M.prepareOccupancy(displayData, capacitySlice.value.occupancy) : baseOccupancy,
    [displayData, baseOccupancy, capacitySlice.value]);
  const effectiveGraph = graphSlice.value || baseGraph;
  const effectivePrepared = React.useMemo(() => taskFacts ? M.combinePrepared(taskFacts, baselineFacts, occupancyFacts) : null, [taskFacts, baselineFacts, occupancyFacts]);
  return <div className="plana plan-workspace" data-plan-workspace>
    <section className="plan-scope wb-surface" aria-label="方案与范围">
    <Catalog catalog={catalog} selectedRef={planRef} navigation={navigation}
      actions={<>
        <Button icon="calendar-days" aria-label={data ? '编辑计划时间范围：' + scopeCaption : '编辑计划时间范围'} title={scopeCaption} aria-expanded={rangeOpen} onClick={toggleRange} disabled={!planRef}>
          {scopeWindow ? scopeWindow.text : '时间范围'}</Button>
        {trial({ planRef, scope, query, disabled: !ready || read.loading })}
        <PlanExportUI key={result ? result.meta.snapshot_ref : 'unavailable'} result={result} query={query} disabled={!ready} />
        <Button icon="refresh-cw" className="btn plan-icon" aria-label="刷新所选计划" disabled={!planRef} busy={read.loading} onClick={refresh} />
        {read.loading && <Button icon="x" aria-label="取消计划读取" onClick={() => setPaused(true)}>取消读取</Button>}
      </>} />
    {rangeOpen && <form className="plan-range wb-surface-body wb-surface-divider" onSubmit={applyRange}>
      <label className="field"><span>开始（包含）</span><input type="text" data-picker-type="factory-local" placeholder="2026-10-12 08:30" spellCheck={false} aria-label="读取开始时间" value={range.start} onChange={event => setRange({ ...range, start: event.target.value })} /></label>
      <label className="field"><span>结束（不含）</span><input type="text" data-picker-type="factory-local" placeholder="2026-10-14 18:00" spellCheck={false} aria-label="读取结束时间" value={range.end} onChange={event => setRange({ ...range, end: event.target.value })} /></label>
      <Button type="submit" icon="check" disabled={read.loading}>应用范围</Button><Button icon="chart-gantt" disabled={read.loading} onClick={() => changeScope({})}>完整计划</Button>
      <p className="plan-muted plan-range-help">可保留秒和小数秒。结束时刻不计入所选范围；完整计划可包含末端零工时工序。</p>
    </form>}
    <details className="plan-record-details"><summary>计划资料</summary>{data && <div className="plan-record-body">
      <p>{scopeCaption}</p><p>本次刷新时间：{F.dateTime(result.meta.as_of, { seconds: true, fractions: true })}</p>
      <PlanGanttSource data={data} />
      <PlanDetailsUI.Facts items={[
        ...(data.provenance.accepted_at ? [[data.provenance.source_kind === 'trial_adoption' ? '试调创建时间' : '排产提交时间', F.dateTime(data.provenance.accepted_at, { seconds: true, fractions: true })]] : []),
        ...(data.provenance.finished_at ? [[data.provenance.source_kind === 'trial_adoption' ? '试调保存时间' : '排产结束时间', F.dateTime(data.provenance.finished_at, { seconds: true, fractions: true })]] : []),
        ...(data.provenance.adopted_at ? [['采用时间', F.dateTime(data.provenance.adopted_at, { seconds: true, fractions: true })]] : [])
      ]} />
      <WorkbenchReference entries={{ '计划编号': data.plan.plan_ref, '来源编号': data.provenance.source_ref, '排产记录编号': data.provenance.run_ref, '数据版本编号': result.meta.snapshot_ref }} />
    </div>}</details>
    {(rangeError || read.error || restoringFocus || result && result.warnings.length > 0 || !data || paused) && <div className="wb-surface-body plan-read-state">
    <ErrorBox error={rangeError} /><ErrorBox error={read.error} />{restoringFocus && <ErrorBox error={baselineSlice.error} />}
    {restoringFocus && baselineSlice.loading && !baselineSlice.error && <p className="plan-muted">正在加载原安排对照…</p>}
    {result && <Issues issues={result.warnings} />}
    {!data && !read.error && <WorkbenchControls.EmptyState kind={read.loading ? 'loading' : 'empty'} title={read.loading ? '正在读取所选计划、工序安排和分析结果…' : paused ? '计划读取已取消。' : '请在计划列表里选一个可查看的计划。'} />}
    {restoringFocus && baselineSlice.error && <Button icon="refresh-cw" onClick={baselineSlice.request}>重试加载原安排</Button>}
    {(read.error || paused) && <Button icon="refresh-cw" onClick={refresh}>刷新重试</Button>}</div>}
    {data && <div className="statline wb-metrics" style={{ '--wb-columns': 4 }}>
        {[[data.task_count, '已安排工序', 'primary'], [risks.length, '关联批次', 'primary'], [risks.filter(row => row.risk === 'overdue').length, WorkbenchTerms.overdue_label(WorkbenchTerms.has_actual_delivery(data.projections.delivery_risks.summary)), 'warn'], [risks.filter(row => row.risk === 'unknown').length, '交付待确认批次', 'warn']].map(([value, label, tone]) =>
          <div className="stat wb-metric" key={label} data-tone={tone === 'warn' && value === 0 ? 'neutral' : tone}><span className="sl wb-metric-label">{label}</span><span className="sv wb-metric-value">{value}</span></div>)}
      </div>}</section>
    {displayResult && <div className={'plan-main' + (view === 'gantt' ? ' wb-gantt-detail-layout' : '')} data-details-open={(view === 'gantt' ? detailsOpen : !!chosen) || undefined}><div className={view === 'gantt' ? 'wb-gantt-main-column' : undefined}>
        {view === 'gantt' && <PlanGantt data={effectiveData} prepared={effectivePrepared} graph={effectiveGraph} asOf={displayResult.meta.as_of} selected={chosen} onSelect={selectTask} query={query} onQuery={setQuery} mode={ganttMode} onModeChange={onGanttMode} initialBaseline={!!initialFocus.current && initialFocus.current.side === 'before'}
          baselineSlice={baselineSlice} graphSlice={graphSlice}
          toolbarActions={<span ref={detailsToggle}><Button icon={detailsOpen ? 'panel-right-close' : 'panel-right-open'} aria-expanded={detailsOpen} aria-controls="plan-gantt-detail" onClick={() => setDetailsOpen(!detailsOpen)}>{detailsOpen ? '收起详情' : '详情'}</Button></span>} />}
        {view !== 'gantt' && <ProjectionTables prepared={effectivePrepared} data={effectiveData} tab={projectionTab} onTab={onProjectionTab} page={projectionPage} onPage={setProjectionPage} onResource={live ? openResource : null} onBatch={batch => { setQuery(batch); const task = batchTask(batch); if (task) selectTask(task, false, true); }} capacitySlice={capacitySlice} />}
        {view === 'delay' && <Conflicts prepared={effectivePrepared} data={effectiveData} />}
      </div>{(view === 'gantt' ? detailsOpen : !!chosen) && <TaskDetail data={effectiveData} prepared={effectivePrepared} graph={effectiveGraph} selected={chosen} onSelect={selectTask} onRelated={selectRelated}
        onCollapse={view === 'gantt' ? collapseDetails : undefined}
        renderTrial={trial} scope={scope} query={query} disabled={!ready || read.loading || !!read.error}
        baselineSlice={baselineSlice} graphSlice={graphSlice} />}</div>}
  </div>;
}
// 页面上下文里属于某一份计划的键：换计划时随原计划丢弃；其余键（返回链、分析页签与甘特分组等）原样带给新会话。
const planKeys = ['range_start', 'range_end', 'query', 'projection_page', 'selected_task_ref', 'selected_task_side', 'selected_segment_index', 'selected_batch_ref', 'resource_kind', 'resource_ref'];
// 换计划按计划身份重建会话：这一层持有跨计划保留的目录状态、分析页签和甘特分组轴；内层会话以 plan_ref 为 key，换计划时整份重建
// （范围、搜索、选中、分页、按需子读取一并回到初始），新会话以页面上下文去掉原计划的键、换上新 plan_ref 为种子。
// 刷新与换范围仍在会话内部按各自语义保留或复位（refresh、changeScope）。
function WorkspacePage(props) {
  const { initialContext } = props;
  const [context, setContext] = React.useState(initialContext);
  const [projectionTab, setProjectionTab] = React.useState(initialContext.projection_tab || 'risk');
  // 没记下分组轴时按负荷跳转的资源类别分组，再默认按设备。
  const [ganttMode, setGanttMode] = React.useState(initialContext.gantt_mode || initialContext.resource_kind || 'machine');
  const catalog = useCatalog({ selectedRef: context.plan_ref, autoSelect: Object.keys(initialContext).length === 0, onSelect: choose });
  function choose(plan) {
    const next = { ...initialContext, plan_ref: plan.plan_ref };
    for (const key of planKeys) delete next[key];
    setContext(next);
  }
  return <WorkspaceSession {...props} key={context.plan_ref} initialContext={context} catalog={catalog} projectionTab={projectionTab} onProjectionTab={setProjectionTab} ganttMode={ganttMode} onGanttMode={setGanttMode} />;
}
function PlanWorkspace(props) {
  const context = props.initialContext;
  const navigation = [context.plan_ref, context.range_start, context.range_end];
  return <WorkspacePage {...props} key={JSON.stringify(navigation)} />;
}
export { PlanWorkspace };
export default PlanWorkspace;
