import React from './shared/runtime/react.js';
import A from './RunCandidateAPI.js';
import N from './RunCandidateAnalysisAPI.js';
import D from './RunDecisionAPI.js';
import C from './RunCandidateControls.jsx';
import { useQuery } from './shared/session/query.js';
import APSWorkbenchTransport from './shared/network/transport.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import ResourceControls, { Button } from './ResourceControls.jsx';
import RunCandidateModel from './RunCandidateModel.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import RunCandidateAnalysis from './RunCandidateAnalysis.jsx';
import WorkbenchCaption from './WorkbenchCaption.jsx';
import GanttGraph from './GanttGraph.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import WorkbenchDatePickerModel from './WorkbenchDatePickerModel.js';
import { WorkbenchReference, WorkbenchError } from './WorkbenchReferences.jsx';
import RunCandidateGantt from './RunCandidateGantt.jsx';
import RunDecisionComparison from './RunDecisionComparison.jsx';
import { Reasons } from './RunReasons.jsx';
import { failure, ref48 } from './shared/contract/kit.js';

// One 导出 button opens the format dialog, the same walk as the plan, trial and actual-gantt exports.
// result 只收当前读取结果：刷新期间是 null，导出按钮保留但不可点；调用方按快照 key 重建本组件，打开的对话框随之收起。
function Export({ result, scope, query, onRefresh }) {
  const [busy, setBusy] = React.useState(false), [error, setError] = React.useState(null), [done, setDone] = React.useState(''), [format, setFormat] = React.useState(null);
  const active = React.useRef(null);
  const stale = Boolean(error && error.code === 'snapshot_stale');
  React.useEffect(() => () => { if (active.current) active.current.abort(); }, []);
  const d = result && result.data;
  function cancel() { if (active.current) active.current.abort(); active.current = null; setBusy(false); setFormat(null); }
  async function save() {
    if (!d || active.current || !format || stale) return;
    const fmt = format, controller = new AbortController(); active.current = controller; setBusy(true); setError(null); setDone('');
    try {
      const file = A.download(await A.export(d.candidate.candidate_ref, scope, result.meta.snapshot_ref, fmt, controller.signal), result);
      if (controller.signal.aborted || active.current !== controller) return;
      APSWorkbenchTransport.saveBlob(file.filename, file.blob);
      setDone(WorkbenchTerms.download_started(file.filename) + '，共 ' + file.row_count + ' 条记录（安排 ' + d.task_count + '，未安排 ' + d.unplanned_operation_count + '）。');
      setFormat(null);
    } catch (e) {
      if (!controller.signal.aborted && active.current === controller && e.name !== 'AbortError') {
        setError(e);
      }
    }
    finally { if (active.current === controller) { active.current = null; setBusy(false); } }
  }
  return <div><div className="rc-tools"><Button transfer="export" busy={busy} disabled={!d} onClick={() => { setFormat('csv'); if (!stale) setError(null); setDone(''); }}>导出</Button></div>
    {query.trim() && <small>搜索不改变导出范围</small>}{done && <small role="status">{done}</small>}
    {format && <ResourceControls.Modal title="导出候选方案" icon="download" onClose={cancel} footer={<>
      <Button onClick={cancel}>{busy ? '取消导出' : '取消'}</Button>
      {stale && <Button icon="refresh-cw" onClick={() => { cancel(); onRefresh(); }}>刷新后重新核对</Button>}
      <Button transfer="export" className="btn primary" busy={busy} disabled={stale} reason={stale ? '候选数据已更新，请先刷新后重新核对导出条数。' : ''} onClick={save}>下载 {format.toUpperCase()}</Button></>}>
      <div className="modal-b rc-export-summary"><div role="radiogroup" aria-label="候选导出格式" className="rc-export-format">{[['csv', 'CSV'], ['xlsx', 'XLSX']].map(([key, text]) =>
        <label key={key}><input type="radio" name="rc-export-format" value={key} checked={format === key} disabled={busy || stale} onChange={() => setFormat(key)} />{text}</label>)}</div>
        <p><strong>{d.candidate.label}</strong></p>
        <p>导出当前读取范围全部安排与未安排记录：安排 {d.task_count} 道，未安排 {d.unplanned_operation_count} 道。搜索不改变导出范围。</p>
        <C.ErrorBox error={error} /></div></ResourceControls.Modal>}
  </div>;
}
function Session({ view, initialContext, onNavigate, renderAdoption, renderTrial, navigation, runHistoryReturn }) {
  const M = RunCandidateModel, F = WorkbenchFormat, Analysis = RunCandidateAnalysis;
  const isReference = initialContext.reference_view === true;
  const invalid = initialContext.run_ref !== undefined && !ref48(initialContext.run_ref) || initialContext.candidate_ref !== undefined && !ref48(initialContext.candidate_ref) || isReference && !ref48(initialContext.run_ref);
  const [runRef, setRunRef] = React.useState(initialContext.run_ref === undefined ? null : initialContext.run_ref), [candidateRef, setCandidateRef] = React.useState(initialContext.candidate_ref === undefined ? null : initialContext.candidate_ref);
  const [catalogQuery, setCatalogQuery] = React.useState({}), [scope, setScope] = React.useState(() => {
    const value = {}; for (const key of ['range_start', 'range_end', 'batch_ref', 'sort', 'order']) if (initialContext[key] !== undefined) value[key] = initialContext[key]; return value;
  });
  const [range, setRange] = React.useState({ start: scope.range_start === undefined ? '' : scope.range_start, end: scope.range_end === undefined ? '' : scope.range_end }), [rangeOpen, setRangeOpen] = React.useState(false);
  const [rangeError, setRangeError] = React.useState(null), [query, setQuery] = React.useState(typeof initialContext.query === 'string' ? initialContext.query : ''), [selected, setSelected] = React.useState(null);
  const [pendingRow, setPendingRow] = React.useState(ref48(initialContext.selected_row_ref) ? initialContext.selected_row_ref : null);
  // 多段实绩工序的实占段序号跟着所选安排行恢复，定位到这一段；没有安排行时不单独生效。
  const [pendingSegment, setPendingSegment] = React.useState(ref48(initialContext.selected_row_ref) && Number.isSafeInteger(initialContext.selected_segment_index) && initialContext.selected_segment_index >= 0 ? initialContext.selected_segment_index : null);
  const [pendingOperation, setPendingOperation] = React.useState(ref48(initialContext.operation_ref) ? initialContext.operation_ref : null);
  const [tab, setTab] = React.useState((view === 'delay' ? ['tasks', 'unplanned'] : ['tasks', 'unplanned', 'delivery', 'history']).includes(initialContext.candidate_tab) ? initialContext.candidate_tab : 'tasks'), [revision, refresh] = React.useReducer(v => v + 1, 0);
  const [analysisPaused, setAnalysisPaused] = React.useState(false), [historyPaused, setHistoryPaused] = React.useState(false);
  const [detailsOpen, setDetailsOpen] = React.useState(view === 'gantt' && (ref48(initialContext.operation_ref) || ref48(initialContext.selected_row_ref)));
  const detailsToggle = React.useRef(null);
  function resetScope() { setScope({}); setRange({ start: '', end: '' }); setRangeError(null); }
  // 正式参考与候选的读取范围和读屏名称只在这一处分说法：正式读取不带起止时按本次排产日期范围（受理窗）筛选，找不到工序只能调整读取范围再定位；
  // 候选读取不带起止和批次时就是完整保存范围，找不到工序可回到完整保存范围定位。
  const rangeSide = isReference
    ? { readsAll: false, subject: '正式计划', refresh: '刷新排产时的正式计划', unscoped: { text: '本次排产日期范围', title: '本次排产日期范围' }, reset: '恢复本次排产范围', notesTitle: '读取范围说明', exportNote: '', readFailed: '排产时的正式计划读取失败',
      outside: '当前读取范围内未找到这道工序，请调整读取范围后定位。', locate: '调整读取范围', onLocate: () => setRangeOpen(true) }
    : { readsAll: !scope.range_start && !scope.batch_ref, subject: '候选', refresh: '刷新候选方案', unscoped: { text: '全部时间', title: '全部保存时间' }, reset: '完整候选', notesTitle: '范围与导出说明', exportNote: '导出当前读取范围的全部安排与未安排记录。', readFailed: '候选方案读取失败',
      outside: '这道工序位于当前查看范围之外，请打开完整保存范围定位。', locate: '完整保存范围定位', onLocate: resetScope };
  const directory = useQuery(signal => A.catalog(runRef, catalogQuery, signal),
    [runRef, catalogQuery, revision], { enabled: !!runRef && !invalid && !isReference });
  const read = useQuery(signal => isReference ? D.referenceWorkspace(runRef, { ...scope, selected_candidate_ref: candidateRef, comparison_mode: 'admission_official', resource_view: initialContext.resource_view }, signal) : A.workspace(candidateRef, scope, signal),
    [candidateRef, scope, revision, isReference, isReference ? runRef : null], { enabled: !!candidateRef && !invalid, keep: candidateRef });
  const result = read.shown, data = result && result.data;
  React.useEffect(() => { if (data && !runRef) setRunRef(data.candidate.run_ref); }, [data, runRef]);
  const shown = data || null;
  // shown 是展示值：同一候选换范围的读取进行中继续显示上一次结果。新的采用预检和试调只认主读取当前确认可查看的结果 liveShown，
  // 读取进行中、失败或编号无效时是 null（同方案对比页的 liveSelected）。
  const liveShown = read.result ? read.result.data : null;
  // 子读取等主结果就绪后才发起。
  const analysisRead = useQuery(signal => N.analysis(candidateRef, signal),
    [candidateRef, revision, analysisPaused], { enabled: !!shown && !analysisPaused && !isReference });
  const historyRead = useQuery(signal => N.adoptions(candidateRef, signal),
    [candidateRef, revision, result && result.meta.snapshot_ref], { enabled: !!shown && tab === 'history' && !historyPaused && !isReference });
  const analysis = shown && !analysisPaused && analysisRead.result ? analysisRead.result.data : null;
  WorkbenchCaption.useCaption(shown && !read.loading && !read.error && shown.candidate.label ? {
    reference: isReference ? shown.plan_ref || shown.reference.baseline_ref : shown.candidate.candidate_ref, label: isReference ? '排产时的正式计划' : '当前候选', name: shown.candidate.label,
    status: isReference ? '已保存的正式安排 · 只读' : WorkbenchTerms.candidate + ' · ' + WorkbenchTerms.candidate_status(shown.candidate.status),
  } : null);
  const resourceFocus = ref48(initialContext.resource_ref) ? { ref: initialContext.resource_ref, kind: initialContext.resource_kind === 'operator' ? 'operator' : 'machine' } : null;
  const prepared = React.useMemo(() => {
    if (!shown) return null;
    const facts = M.prepare(shown); facts.graph = GanttGraph.create(shown.gantt_graph); return facts;
  }, [shown]);
  const tasks = React.useMemo(() => prepared ? M.matching(prepared, query, resourceFocus) : [], [prepared, query, resourceFocus && resourceFocus.ref, resourceFocus && resourceFocus.kind]);
  const unplanned = React.useMemo(() => prepared ? M.matching(prepared, query, resourceFocus, true) : [], [prepared, query, resourceFocus && resourceFocus.ref, resourceFocus && resourceFocus.kind]);
  const filteredView = !!(scope.range_start || scope.batch_ref || resourceFocus || query.trim());
  const chosen = selected && selected.result === result ? selected.task : null, chosenSegment = chosen ? selected.segment : null;
  React.useEffect(() => {
    if (!read.result || !shown || !pendingRow && !pendingOperation) return;
    const pendingFact = pendingRow && prepared.taskIndex.get(pendingRow);
    const exact = pendingFact && (!pendingOperation || pendingFact.task.operation_ref === pendingOperation) && pendingFact.task;
    const task = exact || pendingOperation && shown.tasks.find(row => row.operation_ref === pendingOperation);
    const unplannedTask = !task && pendingOperation && shown.unplanned_operations.find(row => row.operation_ref === pendingOperation);
    if (task || unplannedTask) { setSelected({ task: task || unplannedTask, result: read.result, segment: exact ? pendingSegment : null }); setPendingRow(null); setPendingSegment(null); setPendingOperation(null); setDetailsOpen(true); if (unplannedTask) setTab('unplanned'); }
    else if (rangeSide.readsAll) { setRangeError(failure('完整保存范围中缺少这道工序，请核对明细中的定位编号。')); setPendingRow(null); setPendingSegment(null); setPendingOperation(null); }
    else setRangeError(failure(rangeSide.outside));
  }, [read.result, pendingRow, pendingOperation]);
  const remembered = { ...initialContext, ...(runRef ? { run_ref: runRef } : {}), ...(candidateRef ? { candidate_ref: candidateRef } : {}), query, candidate_tab: tab };
  for (const key of ['range_start', 'range_end', 'batch_ref', 'sort', 'order', 'snapshot_ref', 'selected_row_ref', 'selected_segment_index', 'operation_ref']) delete remembered[key];
  Object.assign(remembered, scope, chosen ? { operation_ref: chosen.operation_ref, ...(chosen.row_ref ? { selected_row_ref: chosen.row_ref, ...(chosenSegment !== null ? { selected_segment_index: chosenSegment } : {}) } : {}) } : {});
  for (const key of Object.keys(remembered)) if (remembered[key] === undefined) delete remembered[key];
  WorkbenchPageContext.useSnapshot(remembered, !!shown && !read.loading && !read.error && !invalid);
  // 从本页打开的页面以本页当前状态为返回链接；「返回方案对比」优先回到返回链接指的方案对比，地址深链没有时按基准推出。
  const back = { view, context: remembered }, comparison = RunDecisionComparison.comparisonReturn(initialContext);
  function choose(candidate) { setCandidateRef(candidate.candidate_ref); setScope({}); setRange({ start: '', end: '' }); setRangeError(null); setQuery(''); setSelected(null); setPendingRow(null); setPendingSegment(null); setPendingOperation(null); setAnalysisPaused(false); setHistoryPaused(false); }
  // segment 是实占段序号，null 表示整道工序；在批次视图点整道条或从明细表选中都是整道工序。
  function select(task, segment) { setSelected({ task, result, segment }); }
  function collapseDetails() { setDetailsOpen(false); const button = detailsToggle.current && detailsToggle.current.querySelector('button'); if (button) button.focus(); }
  function lastOperation(task) {
    setQuery('');
    const fact = prepared.taskIndex.get(task.row_ref), visible = fact && fact.task;
    if (visible) select(visible, null);
    else { setPendingRow(task.row_ref); setPendingSegment(null); setScope({}); setRange({ start: '', end: '' }); setSelected(null); }
  }
  function reload() { setCatalogQuery(q => { const value = { ...q }; delete value.snapshot_ref; return value; }); setSelected(null); setAnalysisPaused(false); setHistoryPaused(false); refresh(); }
  function rangeSubmit(e) {
    e.preventDefault();
    try {
      const time = WorkbenchDatePickerModel.factoryTime;
      const range_start = time(range.start), range_end = time(range.end);
      A.checkRange({ range_start, range_end });
      setScope({ ...scope, range_start, range_end }); setRangeError(null); setSelected(null);
    } catch (error) { setRangeError(error); }
  }
  const historyError = tab === 'history' && !historyPaused ? historyRead.error : null;
  // 页头与折叠说明共用一份读取范围：有展示结果时读结果的 time_scope，首次尚无结果时读请求的显式范围；都没有起止时按本侧的不带起止读法取词。
  const timeScope = shown ? shown.time_scope : scope, scopeRange = timeScope.range_start ? F.rangeWithTitle(timeScope.range_start, timeScope.range_end) : null;
  const rangeLabel = scopeRange ? { text: scopeRange.text, title: scopeRange.title + '（不含结束时刻）' } : rangeSide.unscoped;
  return <div className="plana run-candidate-workspace" data-run-candidate-workspace>
    <h2 className="wb-page-title">{isReference ? '排产时的正式计划甘特' : view === 'delay' ? '候选交付风险' : view === 'gantt' ? '候选甘特' : '候选排产结果'}</h2>
    <div className="rc-heading scheduling-page-tools">{navigation}<div className="rc-tools">
      <div className="rc-nav">
        {(comparison || initialContext.reference_candidate_ref || initialContext.comparison_mode) && <Button icon="chevron-left" className="btn link" onClick={() => comparison ? onNavigate(comparison.view, comparison.context) : onNavigate('analysis', { run_ref: runRef, candidate_ref: candidateRef, reference_candidate_ref: initialContext.reference_candidate_ref, comparison_mode: initialContext.comparison_mode || 'candidates', ...scope })}>返回方案对比</Button>}
        <Button icon="chevron-left" className="btn link" onClick={() => onNavigate(runHistoryReturn.view, runHistoryReturn.context)}>返回排产记录</Button></div>
      <div className="rc-actions">
        {!isReference && shown && renderAdoption(liveShown ? candidateRef : null, { candidateDisplay: shown.candidate.candidate_ref === candidateRef ? { candidate_ref: candidateRef, label: shown.candidate.label } : undefined, candidateCatalog: directory.result ? directory.result.data.candidates : [], onAdopted: historyRead.reload })}
        {!isReference && renderTrial({ candidateRef, scope, query, disabled: !liveShown, back })}
        <Button icon="refresh-cw" aria-label={rangeSide.refresh} disabled={invalid || !runRef && !candidateRef} busy={read.loading || directory.loading} onClick={reload} /></div></div></div>
    {invalid && <C.ErrorBox error={failure('记录编号无效，请从排产记录重新打开。')} />}
    {!runRef && !candidateRef && <div className="rc-empty" role="status">请从排产记录里打开候选方案。</div>}
    {runRef && !isReference && <><C.ErrorBox error={directory.error} /><C.Catalog result={directory.result} selectedRef={candidateRef} busy={directory.loading} query={catalogQuery}
      onQuery={(change, paging) => setCatalogQuery(q => ({ ...q, ...change, page: paging ? change.page : 1, snapshot_ref: paging ? directory.result.meta.snapshot_ref : undefined }))} onSelect={choose} /></>}
    <WorkbenchError error={read.error} fallback={rangeSide.readFailed + '，请刷新后重试。'} />{(read.loading || directory.loading) && <p className="rc-muted" role="status">{isReference ? '正在读取排产时的正式计划。' : '正在读取这个候选方案。'}</p>}
    {read.error && <div className="rc-empty">{rangeSide.readFailed}，可通过“读取范围”调整日期后重新读取，或点击刷新重试。</div>}
    {(analysisRead.loading || historyRead.loading) && <div className="rc-tools"><span role="status">正在核对这个候选方案的完整依据。</span><Button icon="x" aria-label="取消候选比较读取" onClick={() => { if (analysisRead.loading) setAnalysisPaused(true); if (historyRead.loading) setHistoryPaused(true); }}>取消读取</Button></div>}
    {(analysisPaused || tab === 'history' && historyPaused) && <div className="rc-tools"><span role="status">候选比较读取已取消。</span><Button icon="refresh-cw" onClick={reload}>刷新候选比较</Button></div>}
    {runRef && !candidateRef && <div className="rc-empty">尚未选择这次排产里的候选方案。</div>}
    {initialContext.drill_range_adjusted && <p className="rc-muted" role="status">定位时间窗已覆盖目标安排；返回方案对比后恢复原查看窗。</p>}
    {resourceFocus && <p className="rc-muted" role="status">当前按指定{M.kindLabels[resourceFocus.kind]}查看安排。<WorkbenchReference value={resourceFocus.ref} /></p>}
    {shown && <>{isReference ? <details className="rc-reasons"><summary>来源与记录编号</summary><div>提交试排时保存的正式计划：{shown.candidate.label}</div><div>本次刷新：{M.timeLabel(result.meta.as_of)}</div><WorkbenchReference entries={{ '正式计划编号': shown.plan_ref || shown.reference.baseline_ref, '来源候选': shown.reference.source_candidate_ref }} /></details> : <C.Generation key={shown.candidate.candidate_ref} data={shown} analysis={analysis} meta={result.meta} />}<Reasons rows={result.warnings} />
      <C.ErrorBox error={analysisPaused ? null : analysisRead.error} /></>}
    {ref48(candidateRef) && !invalid && <>
      <div className="rc-heading"><span><span title={rangeLabel.title}>查看范围：{rangeLabel.text}{scope.batch_ref && ' · 指定批次'}</span>
        {shown && ' · 当前显示 ' + tasks.length + ' 道安排'}</span>
      <div className="rc-tools"><Button icon="calendar-days" aria-expanded={rangeOpen} onClick={() => setRangeOpen(!rangeOpen)}>读取范围</Button>
        {shown && !isReference && <Export key={read.result ? read.result.meta.snapshot_ref : 'unavailable'} result={read.result} scope={scope} query={query} onRefresh={reload} />}</div></div>
      {rangeOpen && <form className="rc-range" onSubmit={rangeSubmit}><label>开始（包含）<input type="text" data-picker-type="factory-local" placeholder="2026-10-12 08:30" spellCheck={false} aria-label={rangeSide.subject + '读取开始'} value={range.start} onChange={e => setRange({ ...range, start: e.target.value })} /></label>
        <label>结束（不含）<input type="text" data-picker-type="factory-local" placeholder="2026-10-14 18:00" spellCheck={false} aria-label={rangeSide.subject + '读取结束'} value={range.end} onChange={e => setRange({ ...range, end: e.target.value })} /></label>
        <Button icon="check" type="submit">应用范围</Button><Button icon="chart-gantt" onClick={resetScope}>{rangeSide.reset}</Button></form>}
      <C.ErrorBox error={rangeError} />{rangeError && (pendingRow || pendingOperation) && <Button onClick={rangeSide.onLocate}>{rangeSide.locate}</Button>}
    </>}
    {shown && <><details className="rc-reasons"><summary>{rangeSide.notesTitle}</summary><div>全方案共 {shown.candidate_task_count} 道安排；当前读取范围 {shown.task_count} 道安排。</div>
        <div>未安排工序：{shown.unplanned_operation_count} 道。这些工序没有时间区间，按批次范围读取，保留在未安排明细。</div>
        <div>时间边界：{rangeLabel.title}。时间筛选保留相交安排的完整起止。零工时工序按发生时刻筛选，结束边界不包含。</div>
        {scope.batch_ref && <WorkbenchReference entries={{ '筛选批次编号': scope.batch_ref }} />}<div>{rangeSide.exportNote}搜索和指定资源只筛选页面显示。</div></details>
      {view === 'delay' && <C.Delivery data={shown.delivery_risks} onLast={lastOperation} />}
      <div className={'rc-main' + (view === 'gantt' ? ' wb-gantt-detail-layout' : '')} data-details-open={view === 'gantt' && detailsOpen && !['delivery', 'history'].includes(tab) || undefined}
        data-single-column={['delivery', 'history'].includes(tab) || view === 'gantt' && !detailsOpen ? 'true' : undefined}><div className={view === 'gantt' ? 'wb-gantt-main-column' : undefined}>
        <RunCandidateGantt key={shown.candidate.candidate_ref} data={shown} prepared={prepared} comparison={analysis} query={query} onQuery={setQuery} selected={chosen} selectedSegment={chosenSegment} onSelect={select} resourceFocus={resourceFocus} subject={rangeSide.subject}
          toolbarActions={view === 'gantt' && !['delivery', 'history'].includes(tab) && <span ref={detailsToggle}><Button icon={detailsOpen ? 'panel-right-close' : 'panel-right-open'} aria-expanded={detailsOpen} aria-controls="candidate-gantt-detail" onClick={() => setDetailsOpen(!detailsOpen)}>{detailsOpen ? '收起详情' : '详情'}</Button></span>} />
        <section aria-label={rangeSide.subject + '明细'}><div className="rc-heading"><div role="tablist" className="rc-tabs" aria-label={rangeSide.subject + '明细类别'} onKeyDown={event => {
          if (event.altKey || event.ctrlKey || event.metaKey) return;
          const tabs = Array.from(event.currentTarget.querySelectorAll('[role="tab"]')), index = tabs.indexOf(document.activeElement);
          const target = event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1 : event.key === 'ArrowRight' ? (index + 1) % tabs.length : event.key === 'ArrowLeft' ? (index + tabs.length - 1) % tabs.length : -1;
          if (target >= 0) { event.preventDefault(); tabs[target].focus(); tabs[target].click(); }
        }}>
          {['tasks', 'unplanned', ...(view === 'delay' || isReference ? [] : ['delivery', 'history'])].map(t => <Button key={t} role="tab" id={'rc-detail-tab-' + t} aria-controls="rc-detail-panel" tabIndex={tab === t ? 0 : -1} icon={t === 'tasks' ? 'chart-gantt' : t === 'history' ? 'history' : 'circle-alert'} aria-selected={tab === t} onClick={() => setTab(t)}>{t === 'tasks' ? '任务安排' : t === 'delivery' ? '交付风险' : t === 'history' ? '采用记录' : '未安排明细'}</Button>)}</div></div>
          <div role="tabpanel" id="rc-detail-panel" aria-labelledby={'rc-detail-tab-' + tab}>{tab === 'history' ? <><C.ErrorBox error={historyError} />{!historyPaused && historyRead.result && !historyError && <Analysis.History data={historyRead.result.data}
            onPlan={plan => onNavigate('analysis', { plan_ref: plan.plan_ref, return_to: back })} />}</> :
            tab === 'delivery' ? analysis && <Analysis.Batches key={analysis.candidate_ref} data={analysis} onLast={task => { lastOperation(task); setTab('tasks'); }}
              onBatch={row => onNavigate('gantt', { run_ref: analysis.run_ref, candidate_ref: analysis.candidate_ref, batch_ref: row.batch_ref, candidate_tab: 'tasks', return_to: back })} /> :
            <RunCandidateGantt.TaskList key={tab + ':' + query + ':' + result.meta.snapshot_ref} tasks={tab === 'tasks' ? tasks : unplanned} selected={chosen}
              onDetails={task => { select(task, null); setDetailsOpen(true); }} planned={tab === 'tasks'} subject={rangeSide.subject} />}</div></section>
      </div>{!['delivery', 'history'].includes(tab) && (view !== 'gantt' || detailsOpen) && <C.Detail task={chosen} segmentIndex={chosenSegment} data={shown} prepared={prepared} onRelated={taskRef => lastOperation({ row_ref: taskRef })}
        onCollapse={view === 'gantt' ? collapseDetails : undefined} onClose={() => setSelected(null)} />}</div>
      {analysis && (filteredView ? <details className="rc-reasons"><summary>全方案交付与变化</summary><Analysis.Overview data={analysis} /></details> : <Analysis.Overview data={analysis} />)}</>}
  </div>;
}
function RunCandidateWorkspace(props) {
  const context = props.initialContext, identity = [context.run_ref, context.candidate_ref, context.range_start, context.range_end, context.batch_ref, context.operation_ref, context.selected_row_ref, context.selected_segment_index, context.reference_view, context.plan_ref, context.comparison_mode, context.resource_view, context.resource_kind, context.resource_ref];
  return props.view === 'analysis' ? <RunDecisionComparison.Workspace key={JSON.stringify(identity)} {...props} />
    : <Session key={JSON.stringify(identity)} {...props} />;
}
export { RunCandidateWorkspace };
export default RunCandidateWorkspace;
