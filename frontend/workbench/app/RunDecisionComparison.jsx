import React from './shared/runtime/react.js';
import A from './RunCandidateAPI.js';
import N from './RunCandidateAnalysisAPI.js';
import D from './RunDecisionAPI.js';
import C from './RunCandidateControls.jsx';
import { Button } from './ResourceControls.jsx';
import M from './RunCandidateModel.js';
import { instant } from './PointGanttModel.js';
import G from './RunGenerationContract.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import { useQuery } from './shared/session/query.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import WorkbenchCaption from './WorkbenchCaption.jsx';
import WorkbenchDatePickerModel from './WorkbenchDatePickerModel.js';
import RunPresentation from './RunPresentation.js';
import { Reasons } from './RunReasons.jsx';
import { Export } from './RunDecisionExport.jsx';
import { Metric, deltaDirectionText, formatMetricNumber, formatMetricValue, metricCoverage, referenceNotice } from './RunDecisionMetrics.jsx';
import RunDecisionRecommendation from './RunDecisionRecommendation.jsx';
import RunDecisionProcess from './RunDecisionProcess.jsx';
import RunDecisionCompletion from './RunDecisionCompletion.jsx';
import RunDecisionResources from './RunDecisionResources.jsx';
import RunDecisionPreparation from './RunDecisionPreparation.jsx';
import RunDecisionDetails from './RunDecisionDetails.jsx';
import RunCandidateAnalysis from './RunCandidateAnalysis.jsx';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import { ref48 } from './shared/contract/kit.js';

const roles = { recommended: '计算时推荐', algorithm_baseline: '原算法', raw_score_best: '目标最优', health_reference: '健康比较原方案' };
const groups = { completeness: '工序安排', delivery: '批次交付', time: '时间与目标', preparation: '准备与工种切换', resources: '设备与人员', stability: '安排变化' };
const metricSources = { archived_delivery: '保存的交付计算', saved_algorithm: '计算时保存的统计', candidate_comparison: '保存的安排对照', archived_resource_calendar: '排产时的班表', runtime_operation_effort: '排产时保存的工时需求', archived_changeover_events: '设备工种切换记录', admission: '本次选中的工序', candidate_tasks: '保存的候选安排' };
const countText = value => value === null || value === undefined ? '资料未记录' : M.number(value);
// RunDecisionAPI.scope 只保留非空的范围键；未设置范围时输入框显示为空。
const rangeDraft = value => ({ start: value.range_start === undefined ? '' : value.range_start, end: value.range_end === undefined ? '' : value.range_end });
const comparisonTabs = [['delivery', '交期与未排'], ['differences', '方案差异'], ['resources', '资源占用'], ['process', '计算过程'], ['preparation', '准备与切换']];
const secondaryTabs = [['metrics', '全部指标'], ['completion', '工序安排']];
// 后端甘特/明细定位用 batches、operations 命名页签，这里换成本页的交付与差异页签。
const tabAliases = { batches: 'delivery', operations: 'differences' };
// 明细面板所属的页签：工种切换在准备与切换页签下，其余面板各有同名页签（全部指标、工序安排是「更多结果」里的同名按钮）。
const panelTab = panel => panel === 'changeovers' ? 'preparation' : panel;
function CandidateBasis({ candidate, definitions, onCompletion, onProcess }) {
  return <details className="rd-candidate-basis"><summary aria-label={candidate.label + '指标依据'}>指标依据</summary><div><Button className="btn link" aria-label={candidate.label + '批次工序安排'} onClick={() => onCompletion(candidate)}>查看批次工序安排</Button><Button className="btn link" aria-label={candidate.label + '优化过程'} onClick={() => onProcess(candidate)}>优化过程</Button>{definitions.map(definition => <div key={definition.key}><strong>{definition.label}</strong><Metric metric={candidate.metrics[definition.key]} definition={definition} delta={candidate.deltas[definition.key]} /></div>)}</div></details>;
}
function Coverage({ candidate }) {
  const { schedulable, delivery } = candidate.coverage;
  const missing = WorkbenchTerms.missing_arrangements(schedulable.missing_count, schedulable.deferred_count);
  const closedOut = delivery.closed_out_batch_count;
  const schedulableBatches = delivery.batch_count - closedOut;
  return <div className="rd-coverage"><span>已安排 <strong>{countText(schedulable.scheduled_count)} / {countText(schedulable.expected_count)}</strong> 道</span>
    {missing && <span>{missing}</span>}<span>工序已排齐 <strong>{countText(delivery.complete_batch_count)} / {countText(schedulableBatches)}</strong> 批</span>
    {closedOut > 0 && <span>已结案退出 <strong>{countText(closedOut)}</strong> 批</span>}</div>;
}
function RunCoverage({ data }) {
  return data.candidates.length ? <span className="rd-run-coverage">共保存 {countText(data.candidates.length)} 个候选方案</span> : null;
}
function CandidateTable({ data, selectedRef, referenceRef, onSelect, busy }) {
  const weighted = data.selection_basis.primary_objective === 'min_weighted_tardiness';
  const definitions = (weighted ? ['weighted_tardiness_hours', 'overdue_count', 'total_tardiness_hours'] : ['overdue_count', 'total_tardiness_hours']).map(key => data.metric_definitions.find(row => row.key === key));
  return <div className="rd-candidate-grid" data-unified-candidates={data.candidates.length} aria-label="本次全部候选方案">{data.candidates.map(candidate => {
    const { schedulable } = candidate.coverage, missing = WorkbenchTerms.missing_arrangements(schedulable.missing_count, schedulable.deferred_count);
    const cardMetrics = definitions.map(definition => {
      const metric = candidate.metrics[definition.key];
      return { definition, metric, coverage: metricCoverage(metric, definition) };
    });
    const pending = [...new Set(cardMetrics.filter(({ metric }) => metric.value === null && metric.state !== 'not_applicable').map(({ coverage }) => coverage.pending))].join('；');
    const fixed = data.scope.comparison_mode === 'candidates' && candidate.candidate_ref === referenceRef, recommended = candidate.selection_role.includes('recommended');
    const knownPending = cardMetrics.some(({ metric }) => metric.value === null && metric.known_count > 0 && metric.unknown_count > 0);
    const completion = '已排 ' + countText(schedulable.scheduled_count) + ' / ' + countText(schedulable.expected_count) + ' 道' + (missing ? ' · ' + missing : '') + (pending ? ' · ' + (knownPending ? '另有 ' : '') + pending : '');
    return <section className="rd-candidate-card" key={candidate.candidate_ref} data-decision-candidate={candidate.candidate_ref} data-selected={candidate.candidate_ref === selectedRef || undefined}>
    <Button className="rd-candidate-choice" aria-label={'查看' + candidate.label} aria-pressed={candidate.candidate_ref === selectedRef} disabled={busy} onClick={() => onSelect(candidate)}>
      <span className="rd-candidate-choice-heading"><strong>{candidate.representative_objectives.length ? candidate.representative_objectives.map(G.objectiveLabel).join(' · ') : candidate.label}</strong>{(fixed || recommended) && <span className="rd-candidate-identities">
        {fixed && <span className="rd-badge rd-reference">对照</span>}{recommended && <span className="rd-badge rd-recommended">推荐</span>}</span>}</span>
      <span className="rd-candidate-card-metrics">{cardMetrics.map(({ definition, metric, coverage }) => {
        const known = metric.value === null && metric.known_count > 0 && metric.known_subtotal !== null;
        const label = known ? definition.key === 'overdue_count' ? '已知超期' : definition.key === 'weighted_tardiness_hours' ? '已知加权拖期' : '已知拖期' : definition.label;
        const value = known ? metric.known_subtotal : metric.value;
        return <span key={definition.key} data-card-metric={definition.key}><span className="rd-candidate-metric-label">{label}</span><span className="rd-card-metric-value" data-metric-state={metric.state}><strong title={coverage.title + '；保存小计 ' + (coverage.subtotal === null ? '未记录' : coverage.subtotal)}>{value === null ? metric.state === 'not_applicable' ? '不适用' : '未知' : <>{formatMetricNumber(value, definition)}<span className="rd-card-unit">{definition.unit}</span></>}</strong></span>{weighted && definition.key === 'weighted_tardiness_hours' && <small className="rd-weighted-basis">按计算时保存的批次优先级加权 · 已知 {countText(metric.known_count)} / {countText(metric.total_count)} 批{metric.unknown_count > 0 && ' · ' + countText(metric.unknown_count) + ' 批待确认'}</small>}</span>;
      })}</span>
      <span className="rd-card-completion">{completion}</span>
    </Button>
  </section>; })}</div>;
}
function CandidateFacts({ data, candidate, onCompletion, onProcess }) {
  return candidate ? <section className="rd-candidate-facts" aria-label="当前候选的完整保存依据"><h3>{candidate.label} · 保存依据</h3>
    <p>{candidate.selection_role.map(role => roles[role] || (G.objective(role) ? G.objectiveLabel(role) + '代表方案' : null)).filter(Boolean).join(' · ')}</p>
    <C.GenerationMetadata value={candidate} runRef={data.run.run_ref} />
    <Coverage candidate={candidate} />
    {candidate.representative_objectives.map(name => <div key={name} className="rd-saved-score-scope"><strong>{G.objectiveLabel(name)}的保存评价范围</strong><C.ScoringScope value={candidate.evaluations[name].scoring_scope} /></div>)}
    <CandidateBasis candidate={candidate} definitions={data.metric_definitions} onCompletion={onCompletion} onProcess={onProcess} />
  </section> : null;
}
function Details({ data, selectedRef }) {
  return <section aria-label="全部候选详细指标比较" className="rd-details"><div className="rc-heading"><h3>详细比较</h3><span className="rc-muted">差值 = 各方案 − 对照方案</span></div>
    <div className="rc-table wb-table-frame" data-sticky-head><table className="wb-table rd-metric-table" aria-label="全部候选详细指标比较"><caption className="wb-visually-hidden">同次全部候选的完成性与业务指标</caption>
      <thead><tr><th scope="col">指标</th>{data.candidates.map(candidate => <th scope="col" key={candidate.candidate_ref} data-selected={candidate.candidate_ref === selectedRef || undefined}>{candidate.label}{candidate.selection_role.includes('recommended') && <small>计算时推荐</small>}{candidate.candidate_ref === data.scope.reference.candidate_ref && <small>当前比较基准</small>}</th>)}</tr></thead>
      <tbody>{data.metric_definitions.map((definition, index) => <tr key={definition.key} data-metric-key={definition.key} className={index === 0 || data.metric_definitions[index - 1].group !== definition.group ? 'rd-group-start' : ''}>
        <th scope="row"><strong>{definition.label}</strong><details><summary>指标说明</summary><small>{groups[definition.group]} · {metricSources[definition.source]}</small><small>{WorkbenchTerms.metric_scopes[definition.scope]}</small></details></th>
        {data.candidates.map(candidate => <td key={candidate.candidate_ref} data-selected={candidate.candidate_ref === selectedRef || undefined}><Metric metric={candidate.metrics[definition.key]} definition={definition} delta={candidate.deltas[definition.key]} /></td>)}</tr>)}</tbody>
    </table></div>
  </section>;
}
function FullReadStatus({ read, paused, onCancel, onReload }) {
  return <><div className="rc-tools"><Button icon="refresh-cw" aria-label="刷新全部方案指标" disabled={read.loading} onClick={onReload} />
    {read.loading && <><span role="status">正在读取全部方案指标。</span><Button icon="x" onClick={onCancel}>取消读取</Button></>}</div>
    <C.ErrorBox error={read.error} />{paused && <p className="rc-muted" role="status">全部方案指标读取已取消，点击刷新继续。</p>}</>;
}
// 方案对比页状态总带本次 run_ref；返回链接指回它时，候选甘特显示「返回方案对比」，方案对比显示「返回原比较」。
function comparisonReturn(context) {
  const back = context.return_to;
  return back !== undefined && back.view === 'analysis' && back.context !== undefined && back.context.run_ref !== undefined ? back : null;
}
function comparisonContext(data, original = {}) {
  const value = { ...original, run_ref: data.run.run_ref, candidate_ref: data.scope.selected_candidate_ref, comparison_mode: data.scope.comparison_mode, resource_view: data.scope.resource_view };
  delete value.batch_ref; delete value.selected_row_ref; delete value.selected_segment_index;
  ['reference_candidate_ref', 'range_start', 'range_end'].forEach(key => delete value[key]);
  if (data.scope.comparison_mode === 'candidates' && data.scope.reference_state === 'available') value.reference_candidate_ref = data.scope.reference.candidate_ref;
  if (data.scope.range_start && data.scope.range_end) { value.range_start = data.scope.range_start; value.range_end = data.scope.range_end; }
  for (const key of Object.keys(value)) if (value[key] === undefined) delete value[key];
  return value;
}
function freshDetailQueries(values, resetComparisonResources = false) {
  return Object.fromEntries(Object.entries(values).map(([key, value]) => {
    const next = { ...value, page: 1 }; delete next.snapshot_ref;
    if (key === 'resources') { next.heatmap_page = 1; next.day_page = 1; delete next.day_snapshot_ref; }
    if (resetComparisonResources) {
      if (key === 'difference-chain') delete next.resource_ref;
      if (key === 'preparation' || key === 'changeovers') delete next.machine_ref;
    }
    return [key, next];
  }));
}
function DifferenceSummary({ data }) {
  const summary = data.difference_summary;
  if (summary.items.every(item => item.value === 0)) return null;
  const numeric = item => item.value === null ? '待确认' : item.value !== 0 && Number(Math.abs(item.value).toFixed(item.precision)) === 0 ? (item.value > 0 ? '+' : '−') + '<' + WorkbenchFormat.number(Math.pow(10, -item.precision), { digits: item.precision, trim: true }) : (item.value > 0 ? '+' : '') + WorkbenchFormat.number(item.value, { digits: item.precision, trim: true });
  return <div className="rd-difference-summary" aria-label="当前方案相对固定对照的三项变化">{summary.items.map(item => <div key={item.key} data-summary-metric={item.key} className={'rd-summary-metric rd-' + item.direction}>
    <span>{item.label}</span><strong title={item.value === null ? '完整差值未确认' : String(item.value)}>{numeric(item)}<small>{item.value === null ? '' : item.unit}</small></strong>
    <span>{deltaDirectionText(item)}</span>
    <details><summary>数值与范围</summary><small>{WorkbenchTerms.metric_scopes[item.scope]}</small><small>固定对照 {item.reference_value === null ? '待确认' : formatMetricValue(item.reference_value, item)} → 当前查看 {item.selected_value === null ? '待确认' : formatMetricValue(item.selected_value, item)}</small>{[['reference_coverage', '固定对照'], ['selected_coverage', '当前查看']].map(([key, label]) => <small key={key}>{label}：已知 {countText(item[key].known_count)} / {countText(item[key].total_count)}；待确认 {countText(item[key].unknown_count)}{item[key].known_subtotal !== null && '；保存小计 ' + formatMetricValue(item[key].known_subtotal, item)}</small>)}</details>
  </div>)}</div>;
}
function Workspace({ initialContext, onNavigate, renderAdoption, renderTrial, navigation, runHistoryReturn, headerTitle = '方案对比', runStatus, runTiming }) {
  const [runRef, setRunRef] = React.useState(initialContext.run_ref === undefined ? null : initialContext.run_ref), [query, setQuery] = React.useState(() => {
    const value = { comparison_mode: initialContext.comparison_mode === 'admission_official' ? 'admission_official' : 'candidates', resource_view: initialContext.resource_view === 'full_candidate' ? 'full_candidate' : 'selected_batches' }; ['range_start', 'range_end', ...(value.comparison_mode === 'candidates' ? ['reference_candidate_ref'] : [])].forEach(key => { if (initialContext[key]) value[key] = initialContext[key]; });
    if (initialContext.candidate_ref) value.selected_candidate_ref = initialContext.candidate_ref; return value;
  });
  const [revision, refresh] = React.useReducer(value => value + 1, 0), [rangeOpen, setRangeOpen] = React.useState(false), [range, setRange] = React.useState(() => rangeDraft(query));
  const [rangeError, setRangeError] = React.useState(null), [historyOpen, setHistoryOpen] = React.useState(false);
  const [sourceOpen, setSourceOpen] = React.useState(false), [fullPaused, setFullPaused] = React.useState(false);
  const workspaceRef = React.useRef(null), rangeReturnFocus = React.useRef(null), referenceChoice = React.useRef(null), focusOwner = React.useRef(null);
  const initialDetails = initialContext.detail_queries === undefined ? {} : initialContext.detail_queries;
  const [tab, updateTab] = React.useState(() => { const requested = tabAliases[initialContext.comparison_tab] || initialContext.comparison_tab;
    return [...comparisonTabs, ...secondaryTabs, ['changeovers']].some(row => row[0] === requested) ? requested : 'delivery'; });
  const [visitedPanels, setVisitedPanels] = React.useState(() => [tab]);
  function setTab(value) { updateTab(value); setVisitedPanels(current => current.includes(value) ? current : [...current, value]); }
  const [selectedBatchRef, setSelectedBatchRef] = React.useState(initialContext.selected_batch_ref !== undefined ? initialContext.selected_batch_ref : initialContext.batch_ref !== undefined ? initialContext.batch_ref : null);
  const [detailQueries, setDetailQueries] = React.useState(() => { const initial = initialDetails, resources = { ...(initialContext.resource_kind ? { resource_kind: initialContext.resource_kind } : {}), ...(initialContext.resource_ref ? { resource_ref: initialContext.resource_ref } : {}), ...initial.resources };
    const machine = initialContext.resource_kind === 'machine' && initialContext.resource_ref ? { machine_ref: initialContext.resource_ref } : {};
    return { ...initial, ...(Object.keys(resources).length ? { resources } : {}), ...(Object.keys(machine).length ? { preparation: { ...machine, ...initial.preparation }, changeovers: { ...machine, ...initial.changeovers } } : {}) }; });
  // 各明细分区的查询条件按需出现；还没打开过的分区按空条件读取。
  const leafQuery = key => detailQueries[key] === undefined ? {} : detailQueries[key];
  const lookup = useQuery(signal => A.identity(initialContext.candidate_ref, signal), [initialContext.candidate_ref], { enabled: !runRef && ref48(initialContext.candidate_ref) });
  React.useEffect(() => { if (lookup.result) setRunRef(lookup.result.data.run_ref); }, [lookup.result]);
  const read = useQuery(signal => tab === 'resources'
    ? D.resourceWorkspace(runRef, query, leafQuery('resources'), signal) : D.decisionSummary(runRef, query, signal),
  [runRef, query, revision], { enabled: ref48(runRef), keep: runRef });
  // result、data、selected 是展示值（read.shown）：换候选、对照、时间窗或刷新的读取进行中继续显示上一次结果，免得整页闪空。
  // 跳转、导出、新读取和新发起的采用只认当前读取的结果 liveData / liveSelected：read.result 在读取身份一变时就是 null，新结果到了才有值，
  // 有值时它就是 read.shown，直接沿用同一次查找。
  const result = read.shown, data = result && result.data, selected = data && data.candidates.find(row => row.candidate_ref === data.scope.selected_candidate_ref);
  const liveData = read.result && data, liveSelected = read.result && selected;
  // 交给各明细：为真时明细拿到的 result 只是过渡展示值，明细不发起新读取，导出、翻页沿用快照和定位甘特都不可用。
  const stale = !liveData;
  const fullQuery = liveData && { comparison_mode: liveData.scope.comparison_mode, resource_view: liveData.scope.resource_view,
    selected_candidate_ref: liveData.scope.selected_candidate_ref, range_start: liveData.scope.range_start, range_end: liveData.scope.range_end, snapshot_ref: read.result.meta.snapshot_ref,
    ...(liveData.scope.comparison_mode === 'candidates' ? { reference_candidate_ref: liveData.scope.reference.candidate_ref } : {}) };
  const fullRead = useQuery(signal => D.decision(runRef, fullQuery, signal),
    [runRef, JSON.stringify(query), JSON.stringify(fullQuery), revision], { enabled: !!liveData && (tab === 'metrics' || sourceOpen) && !fullPaused });
  const fullData = fullRead.result && fullRead.result.data, fullSelected = fullData && fullData.candidates.find(row => row.candidate_ref === data.scope.selected_candidate_ref);
  React.useLayoutEffect(() => {
    const root = workspaceRef.current; if (!root) return undefined;
    // focusOwner 记工作区里最后获得焦点的元素，焦点移到工作区外或用户主动点击其他区域就清空。focusin 落到 body 是控件暂置 disabled 让焦点丢了、不是主动移走：不改写 focusOwner，也不取消时间窗回焦。
    const moved = event => {
      if (event.type === 'focusin') { if (event.target === root.ownerDocument.body) return; focusOwner.current = root.contains(event.target) ? event.target : null; }
      else if (event.type === 'pointerdown' && focusOwner.current && (!root.contains(event.target) || !focusOwner.current.contains(event.target))) { focusOwner.current = null; }
      const intent = rangeReturnFocus.current; if (intent && event.target !== intent.entry) rangeReturnFocus.current = null;
    };
    root.ownerDocument.addEventListener('focusin', moved); root.ownerDocument.addEventListener('pointerdown', moved);
    return () => { root.ownerDocument.removeEventListener('focusin', moved); root.ownerDocument.removeEventListener('pointerdown', moved); };
  }, []);
  React.useEffect(() => {
    const intent = rangeReturnFocus.current; if (!intent) return;
    if (intent.tab !== tab || read.error) { rangeReturnFocus.current = null; return; }
    if (data && workspaceRef.current) { const entry = workspaceRef.current.querySelector('[data-resource-range-entry]'); rangeReturnFocus.current = null; if (entry) entry.focus(); }
  }, [data, read.error, tab]);
  const history = useQuery(signal => N.adoptions(liveSelected.candidate_ref, signal), [liveSelected && liveSelected.candidate_ref, revision, read.result && read.result.meta.snapshot_ref], { enabled: !!liveSelected && historyOpen });
  const processQuery = leafQuery('process');
  const remembered = data ? comparisonContext(data, { ...initialContext, comparison_tab: tab, ...(selectedBatchRef !== undefined ? { selected_batch_ref: selectedBatchRef } : {}), detail_queries: detailQueries }) : initialContext;
  WorkbenchPageContext.useSnapshot(remembered, !!data);
  WorkbenchCaption.useCaption(data && selected ? { reference: runRef, label: '当前比较', name: selected.label, status: '同次候选 · ' + data.candidates.length + ' 项' } : null);
  function resetDetailQueries(resetComparisonResources = false) { setDetailQueries(values => freshDetailQueries(values, resetComparisonResources)); setFullPaused(false); }
  function choose(candidate) {
    if (data && candidate.candidate_ref === data.scope.selected_candidate_ref) return;
    setQuery(value => ({ ...value, selected_candidate_ref: candidate.candidate_ref }));
    setRangeOpen(false); setRangeError(null); setHistoryOpen(false);
    resetDetailQueries();
  }
  function reference(candidate) { setQuery(value => ({ ...value, comparison_mode: 'candidates', reference_candidate_ref: candidate.candidate_ref })); resetDetailQueries(true); }
  function mode(value) { setQuery(current => { const next = { ...current, comparison_mode: value }; delete next.reference_candidate_ref; return next; }); resetDetailQueries(true); }
  function resourceView(value) { setQuery(current => ({ ...current, resource_view: value })); resetDetailQueries(); }
  // 从本页打开的页面都以本页当前状态为返回链接；历史走势这类根返回入口沿返回链往上找。
  const back = { view: 'analysis', context: remembered }, comparison = comparisonReturn(initialContext);
  function gantt() {
    const scope = liveData.scope;
    onNavigate('gantt', { run_ref: runRef, candidate_ref: liveSelected.candidate_ref, comparison_mode: scope.comparison_mode, resource_view: scope.resource_view, ...(scope.comparison_mode === 'candidates' ? { reference_candidate_ref: scope.reference.candidate_ref } : {}), ...(scope.range_start ? { range_start: scope.range_start, range_end: scope.range_end } : {}), return_to: back });
  }
  // 定位甘特和依据跳转都带当前结果的范围；推荐说明和各明细在过渡展示期间不交出定位与依据链接（见 stale）。
  function drill(context) { onNavigate('gantt', { resource_view: liveData.scope.resource_view, ...context, return_to: back }); }
  function support(target) {
    const context = target.drill, pane = tabAliases[context.comparison_tab] || context.comparison_tab;
    if (!pane) { drill(context); return; }
    const detail = pane === 'differences' && context.comparison_tab === 'operations' ? { batch_ref: context.batch_ref || context.detail_query && context.detail_query.batch_ref, change_kind: 'changed', delivery_filter: 'all', sort: 'current_priority', order: 'asc', page: 1 } : { ...context.detail_query, page: 1 };
    onNavigate('analysis', { ...comparisonContext(liveData), ...context, comparison_tab: pane, selected_batch_ref: context.batch_ref || selectedBatchRef,
      detail_queries: { ...freshDetailQueries(detailQueries), [pane]: detail, ...(context.comparison_tab === 'operations' ? { 'difference-chain': { ...context.detail_query, page: 1 } } : {}) },
      return_to: back });
  }
  function selectBatch(ref) {
    if (ref === selectedBatchRef) return;
    setSelectedBatchRef(ref);
    setDetailQueries(queries => {
      if ((!queries.delivery || queries.delivery.snapshot_ref === undefined) && (!queries.differences || queries.differences.snapshot_ref === undefined)) return queries;
      const next = { ...queries };
      for (const key of ['delivery', 'differences']) if (next[key] && next[key].snapshot_ref !== undefined) {
        next[key] = { ...next[key] }; delete next[key].snapshot_ref;
      }
      return next;
    });
  }
  function detailQuery(section, value) { setDetailQueries(queries => ({ ...queries, [section]: value })); }
  function chainQuery(section, value) { setDetailQueries(queries => ({ ...queries, [section === 'differences' ? 'difference-chain' : 'delivery-chain']: value })); }
  const completionQuery = leafQuery('completion-batches');
  function completionQueryChange(value) { setDetailQueries(queries => ({ ...queries, 'completion-batches': value })); }
  function openCompletion(candidate, filter) { choose(candidate); setDetailQueries(queries => {
    const next = { ...queries['completion-batches'] };
    if (filter && filter !== next.completion_filter) { next.completion_filter = filter; next.page = 1; delete next.snapshot_ref; }
    return { ...queries, 'completion-batches': next };
  }); setTab('completion'); }
  function processQueryChange(value) { setDetailQueries(queries => ({ ...queries, process: value })); }
  function openProcess(candidate) { setDetailQueries(queries => {
    const next = { ...queries.process, page: 1, process_candidate_ref: candidate.candidate_ref }; delete next.snapshot_ref;
    return { ...queries, process: next };
  }); setTab('process'); }
  function reload() { resetDetailQueries(); refresh(); }
  function changeRange(nextRange) {
    const value = { ...query, ...nextRange };
    if (value.range_start === undefined) delete value.range_start;
    if (value.range_end === undefined) delete value.range_end;
    const root = workspaceRef.current, entry = root && root.ownerDocument.activeElement;
    if (entry && entry.matches('[data-resource-range-entry]')) rangeReturnFocus.current = { tab, entry };
    setQuery(value); setRange(rangeDraft(value)); setRangeError(null);
    setFullPaused(false);
    setDetailQueries(values => { const next = freshDetailQueries(values), resource = next.resources;
      if (resource) { const start = instant(value.range_start), end = instant(value.range_end), focus = resource.heatmap_focus;
        if (!value.range_start || !value.range_end || resource.display_start && instant(resource.display_start) < start || resource.display_end && instant(resource.display_end) > end || focus && (instant(focus.start) < start || instant(focus.end) > end)) {
          ['display_start', 'display_end', 'day_bucket_start', 'day_bucket_end', 'day_grain', 'heatmap_focus'].forEach(key => delete resource[key]);
        }
      } return next; });
  }
  function applyRange(event, useDefault = false) {
    event.preventDefault();
    try {
      const time = WorkbenchDatePickerModel.factoryTime;
      let next = { range_start: undefined, range_end: undefined };
      if (!useDefault) {
        const range_start = time(range.start), range_end = time(range.end);
        if (range_start || range_end) {
          A.check(Boolean(range_start && range_end) && range_start < range_end, '请同时填写开始和结束时间，结束须晚于开始。');
          next = { range_start, range_end };
        }
      }
      const entry = workspaceRef.current && workspaceRef.current.querySelector('[data-resource-range-entry]');
      if (entry) entry.focus();
      changeRange(next);
      setRangeOpen(false);
    }
    catch (problem) { setRangeError(problem); }
  }
  const windowRange = data && WorkbenchFormat.rangeParts(data.scope.range_start, data.scope.range_end);
  const windowTitle = windowRange && '统计时间：开始（包含）' + windowRange.startExact + '，结束（不含）' + windowRange.endExact;
  const primaryTab = panelTab(tab);
  const sameCandidate = data && data.scope.comparison_mode === 'candidates' && data.scope.selected_candidate_ref === data.scope.reference.candidate_ref;
  // 明细面板的身份：当前查看的候选和比较基准（同次候选按候选编号，正式计划按基线编号）；任一变了，面板整块重建。
  const panelIdentity = data && [data.scope.selected_candidate_ref, data.scope.comparison_mode,
    data.scope.comparison_mode === 'candidates' ? data.scope.reference.candidate_ref : data.scope.reference.baseline_ref].join(':');
  // 面板身份变了，旧面板整块重建；读取失败时比较区随 data 整块卸载，时间窗按钮、候选卡片、比较基准、页签与面板一起摘掉。
  // 焦点所在的元素若已随旧内容摘掉（摘掉元素不发 focusin，focusOwner 仍指着它），浏览器只会把焦点丢到页面开头：
  // 比较区还在就交给当前明细页签，比较区卸载了就交给顶栏常驻的刷新按钮；焦点在留下的元素上或工作区外时不动。
  React.useLayoutEffect(() => {
    const owner = focusOwner.current;
    if (owner && !owner.isConnected) owner.ownerDocument.getElementById(data ? 'rd-tab-' + primaryTab : 'rd-refresh').focus({ preventScroll: true });
  }, [panelIdentity]);
  // 键盘在刷新按钮、候选卡片等读取期间暂置 disabled 的控件上触发读取时，浏览器会把焦点暂落回 body；
  // 读取结束且该控件仍留在工作区并恢复可点时，把焦点归还给它。
  React.useLayoutEffect(() => {
    if (read.loading) return;
    const owner = focusOwner.current;
    if (owner && owner.isConnected && !owner.disabled && owner.ownerDocument.activeElement === owner.ownerDocument.body) {
      owner.focus({ preventScroll: true });
    }
  }, [read.loading]);
  return <div className="plana run-candidate-workspace rd-workspace" ref={workspaceRef} data-run-decision-workspace><div className="rc-heading rd-heading scheduling-page-tools"><div className="rd-page-heading"><h2 className="rd-page-title">{headerTitle}</h2>{(runStatus || data && data.run.state) && <span className="rd-run-state">{WorkbenchTerms.run_status(runStatus || data.run.state)}</span>}{runTiming && <span className="rd-run-state">处理用时 {RunPresentation.elapsed(runTiming)}</span>}</div><div className="rc-tools rd-header-tools">{navigation}<div className="rc-tools rd-return-tools">
    <Button icon="chevron-left" className="btn link" onClick={() => onNavigate(runHistoryReturn.view, runHistoryReturn.context)}>返回排产记录</Button>
    {comparison && <Button icon="chevron-left" className="btn link" onClick={() => onNavigate(comparison.view, comparison.context)}>返回原比较</Button>}
    </div><div className="rc-tools rd-scope-tools">
    {data && <Export key={read.result ? read.result.meta.snapshot_ref : 'unavailable'} result={read.result} initialSection="overview" filterQuery={{}} onRefresh={reload} />}<Button icon="refresh-cw" id="rd-refresh" aria-label="刷新方案对比" disabled={!runRef} busy={read.loading} onClick={reload} /></div></div></div>
    <C.ErrorBox error={lookup.error || read.error} />{(read.loading || lookup.loading) && <p className="rc-muted" role="status">正在读取本次全部候选及推荐依据。</p>}
    {!runRef && !initialContext.candidate_ref && <p className="rc-empty">请从排产记录打开需要比较的候选方案。</p>}
    {data && <><div className="rd-candidate-strip-heading">{tab !== 'resources' ? <Button icon="calendar-days" data-resource-range-entry aria-label={windowTitle} title={windowTitle} aria-expanded={rangeOpen} onClick={() => { if (!rangeOpen) setRange({ start: data.scope.range_start, end: data.scope.range_end }); setRangeOpen(!rangeOpen); }}><span className="rd-window-value">{windowRange.text}</span></Button> : <span title={windowTitle}>{windowRange.text}</span>}<span>{data.scope.batch_count} 批 / {data.scope.operation_count} 道工序 · {data.candidates.length} 个候选</span></div>
      {rangeOpen && tab !== 'resources' && <form className="rc-range" onSubmit={applyRange}><label>开始（包含）<input type="text" data-picker-type="factory-local" aria-label="资源比较时间窗开始" value={range.start} onChange={event => setRange({ ...range, start: event.target.value })} /></label><label>结束（不含）<input type="text" data-picker-type="factory-local" aria-label="资源比较时间窗结束" value={range.end} onChange={event => setRange({ ...range, end: event.target.value })} /></label><Button icon="check" type="submit">应用时间窗</Button><Button onClick={event => applyRange(event, true)}>默认时间窗</Button></form>}
      <C.ErrorBox error={rangeError} /><Reasons rows={result.warnings} />{!data.catalog_complete && <p className="rc-notice">排产正在运行，已保存 {data.candidates.length} 个候选。刷新查看新增候选。</p>}
      <CandidateTable data={data} selectedRef={data.scope.selected_candidate_ref} referenceRef={data.scope.reference.candidate_ref} onSelect={choose} busy={read.loading} />
      <RunDecisionRecommendation.Panel data={data} stale={stale} onSelect={choose} onSupport={support} /></>}
    {/* 采用入口在整个比较页只挂载一次，位置不随读取状态变化：首读进行中、读取失败、换候选的读取进行中都不重建，打开的采用对话框不中断。 */}
    <div className={data ? 'rd-choice' : undefined}>{data && <div className="rd-current-context">{selected && <div className="rd-selected-name"><span className="rc-muted">查看：</span><strong>{selected.label}</strong></div>}
        <label className="rd-reference-choice" ref={referenceChoice}>对照方案<select aria-label="候选比较基准" value={data.scope.comparison_mode === 'admission_official' ? 'admission_official' : data.scope.reference_state === 'available' ? data.scope.reference.candidate_ref : data.candidates.length ? '' : 'candidates'} onChange={event => event.target.value === 'admission_official' ? mode('admission_official') : event.target.value === 'candidates' ? mode('candidates') : reference(data.candidates.find(row => row.candidate_ref === event.target.value))}>
          {data.scope.comparison_mode === 'candidates' && data.scope.reference_state === 'selection_required' && data.candidates.length > 0 && <option value="">请选择对照方案</option>}{data.candidates.length === 0 && <option value="candidates">同次候选</option>}{data.candidates.map(row => <option key={row.candidate_ref} value={row.candidate_ref}>{row.label}</option>)}<option value="admission_official">{data.scope.comparison_mode === 'admission_official' && data.scope.reference_state === 'available' ? data.baseline.label : '排产时的正式计划'}</option></select></label>
        {data.scope.comparison_mode === 'admission_official' && data.scope.reference_state !== 'available' && <span className="rd-official-baseline">{referenceNotice(data)}</span>}</div>}<div className="rc-tools rd-current-actions">
        {/* 看甘特、试调与采用入口随展示值保留位置，读取进行中不可点（试调的实参在渲染时就要算出，只有可点时才等于当前结果）。 */}
        {selected && <><Button icon="chart-gantt" disabled={!liveSelected} onClick={gantt}>看甘特</Button>{renderTrial({ candidateRef: selected.candidate_ref, scope: data.scope, query: '', disabled: !liveSelected, back })}</>}
        {selected && <div className="rd-adoption-status">{renderAdoption(liveSelected ? liveSelected.candidate_ref : null, { candidateDisplay: liveSelected ? { candidate_ref: liveSelected.candidate_ref, label: liveSelected.label, batch_count: liveData.scope.batch_count, operation_count: liveData.scope.operation_count } : undefined, candidateCatalog: data.candidates, onAdopted: history.reload })}</div>}</div></div>
    {data && <><section className="rd-candidate-section" aria-label="方案对比结果"><div className="rc-heading rd-result-nav">
        <div className="rc-tabs rd-result-tabs" role="tablist" aria-label="方案对比明细" onKeyDown={event => {
          const index = Math.max(0, comparisonTabs.findIndex(row => row[0] === primaryTab)), next = event.key === 'ArrowRight' ? (index + 1) % comparisonTabs.length : event.key === 'ArrowLeft' ? (index + comparisonTabs.length - 1) % comparisonTabs.length : event.key === 'Home' ? 0 : event.key === 'End' ? comparisonTabs.length - 1 : null;
          if (next !== null) { event.preventDefault(); setTab(comparisonTabs[next][0]); event.currentTarget.querySelector('#rd-tab-' + comparisonTabs[next][0]).focus(); }
        }}>{comparisonTabs.map(([value, label]) => <Button key={value} role="tab" id={'rd-tab-' + value} aria-selected={primaryTab === value} aria-controls="rd-result-panel" tabIndex={primaryTab === value ? 0 : -1} onClick={() => setTab(value === 'preparation' && primaryTab === 'preparation' ? tab : value)}>{label}</Button>)}</div>
        <div className="rc-tools rd-secondary-views" role="group" aria-label="更多结果">{secondaryTabs.map(([value, label]) => <Button key={value} className="btn link" id={'rd-tab-' + value} aria-pressed={tab === value} aria-controls="rd-result-panel" onClick={() => { setTab(value); if (value === 'metrics') setFullPaused(false); }}>{label}</Button>)}</div>
      </div><div id="rd-result-panel" role="tabpanel" aria-labelledby={'rd-tab-' + primaryTab}>
        {primaryTab === 'preparation' && <div className="rc-tabs rd-preparation-tabs" role="group" aria-label="准备与切换内容">{[['preparation', '准备需求'], ['changeovers', '工种切换']].map(([value, label]) => <Button key={value} aria-pressed={tab === value} onClick={() => setTab(value)}>{label}</Button>)}</div>}
        {tab === 'differences' && !sameCandidate && <DifferenceSummary data={data} />}
        {[...comparisonTabs, ...secondaryTabs, ['changeovers']].filter(([panel]) => visitedPanels.includes(panel)).map(([panel]) => <div key={panel + ':' + panelIdentity} hidden={tab !== panel} data-decision-panel={panel}>
          {panel === 'metrics' ? <><FullReadStatus read={fullRead} paused={fullPaused} onCancel={() => setFullPaused(true)} onReload={reload} />{fullData && <Details data={fullData} selectedRef={data.scope.selected_candidate_ref} />}</>
            : panel === 'process' ? <RunDecisionProcess.Pane result={result} stale={stale} query={processQuery} onQuery={processQueryChange} enabled={tab === panel} />
            : panel === 'completion' ? selected ? <RunDecisionCompletion.Pane result={result} stale={stale} query={completionQuery} onQuery={completionQueryChange} onSupport={support} enabled={tab === panel} /> : <p className="rc-empty">选择当前方案查看工序安排。</p>
            : selected ? panel === 'resources' ? <RunDecisionResources.Pane result={result} stale={stale} query={leafQuery(panel)} onQuery={value => detailQuery(panel, value)} onView={resourceView} onRange={changeRange} onDrill={drill} enabled={tab === panel} />
              : ['preparation', 'changeovers'].includes(panel) ? <RunDecisionPreparation.Pane result={result} stale={stale} section={panel} query={leafQuery(panel)} onQuery={value => detailQuery(panel, value)} onDrill={drill} enabled={tab === panel} />
                : <RunDecisionDetails.Pane result={result} stale={stale} section={panel === 'differences' ? 'differences' : 'delivery'} query={leafQuery(panel)} onQuery={value => detailQuery(panel, value)} selectedBatchRef={selectedBatchRef} onSelectBatch={selectBatch} chainQuery={leafQuery(panel === 'differences' ? 'difference-chain' : 'delivery-chain')} onChainQuery={value => chainQuery(panel, value)} onDrill={drill} onChooseReference={() => { const target = referenceChoice.current && referenceChoice.current.querySelector('select'); if (target) target.focus(); }} enabled={tab === panel} />
              : <div className="rc-empty"><p>请选择候选查看明细。</p></div>}
        </div>)}
      </div></section>
      {selected && <details className="rd-official" open={historyOpen} onToggle={event => setHistoryOpen(event.currentTarget.open)}><summary>此方案的采用记录</summary><C.ErrorBox error={history.error} />{history.loading && <p role="status">正在读取此方案的采用记录。</p>}{history.result && <RunCandidateAnalysis.History data={history.result.data} onPlan={plan => onNavigate('analysis', { plan_ref: plan.plan_ref, return_to: back })} />}</details>}
      <details className="rd-official rd-data-source" open={sourceOpen} onToggle={event => { setSourceOpen(event.currentTarget.open); if (event.currentTarget.open) setFullPaused(false); }}><summary>数据来源</summary>{sourceOpen && <><FullReadStatus read={fullRead} paused={fullPaused} onCancel={() => setFullPaused(true)} onReload={reload} />{fullSelected && <CandidateFacts data={fullData} candidate={fullSelected} onCompletion={openCompletion} onProcess={openProcess} />}</>}<dl className="rc-meta"><div><dt>开始计算</dt><dd>{M.timeLabel(data.run.accepted_at)}</dd></div><div><dt>计算结束</dt><dd>{M.timeLabel(data.run.finished_at)}</dd></div><div><dt>候选搜索</dt><dd><RunCoverage data={data} /></dd></div><div><dt>资料依据</dt><dd>排产时选中的批次和工序、保存的候选安排与推荐原因</dd></div><div><dt>资源和切换比较范围</dt><dd>{windowTitle}</dd></div><div><dt>本次刷新时间</dt><dd>{WorkbenchFormat.dateTime(result.meta.as_of, { seconds: true, fractions: true })}</dd></div></dl><WorkbenchReference entries={{ '排产记录': runRef, '当前查看候选': data.scope.selected_candidate_ref, '比较基准': data.scope.reference.candidate_ref }} /></details>
    </>}</div>;
}
const RunDecisionComparison = { Workspace, CandidateTable, CandidateFacts, DifferenceSummary, Details, Coverage, RunCoverage, comparisonContext, comparisonReturn };
export { RunDecisionComparison, Workspace, CandidateTable, CandidateFacts, DifferenceSummary, Details, Coverage, RunCoverage, comparisonContext, comparisonReturn };
export default RunDecisionComparison;
