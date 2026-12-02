import React from './shared/runtime/react.js';
import { Scope, Tabs, Sort, Page, Button, ErrorBox } from './ReportControls.jsx';
import { useQuery } from './shared/session/query.js';
import { readPagedPage } from './shared/session/paged-read.js';
import { Table, Metrics } from './ReportTable.jsx';
import ReportAPI from './ReportAPI.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchCaption from './WorkbenchCaption.jsx';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import ReviewCharts from './ReviewCharts.jsx';
import { NoFeedback } from './ReportEvidence.jsx';
import ReportDetail from './ReportDetail.jsx';
import ReportCatalog, { useExport } from './ReportCatalog.jsx';
import { EmptyState } from './ResourceControls.jsx';
import { failure, object, ref48 } from './shared/contract/kit.js';

let pendingViewFocus = null;

function admitResourceView(value) {
  if (value === undefined) return { kind: 'machine', page: 1 };
  if (!object(value) || Object.keys(value).some(key => key !== 'kind' && key !== 'page'))
    throw failure('资源工时查看状态无效，未改选其他资源。');
  const kind = value.kind === undefined ? 'machine' : value.kind;
  const page = value.page === undefined ? 1 : value.page;
  if (!['machine', 'operator'].includes(kind) || !Number.isSafeInteger(page) || page < 1)
    throw failure('资源工时查看状态无效，未改选其他资源。');
  return { kind, page };
}

function admitDetailView(detail) {
  if (detail === undefined) return { page: 1, size: 10 };
  if (!object(detail) || Object.keys(detail).some(key => key !== 'page' && key !== 'size'))
    throw failure('报表记录详情分页无效，未改选其他记录。');
  const page = detail.page === undefined ? 1 : detail.page;
  const size = detail.size === undefined ? 10 : detail.size;
  if (!Number.isSafeInteger(page) || page < 1 || ![10, 20, 50].includes(size))
    throw failure('报表记录详情分页无效，未改选其他记录。');
  return { page, size };
}

function Workspace({ mode = 'reports', initialContext, initialScope, initialState, initialResourceView, initialDetailView, onNav }) {
  const [scope, setScope] = React.useState(initialScope);
  const [state, setState] = React.useState(initialState);
  const [revision, refresh] = React.useReducer(value => value + 1, 0), [selected, setSelected] = React.useState(initialContext.selected === undefined ? null : initialContext.selected),
    [format, setFormat] = React.useState('csv'),
    [catalog, setCatalog] = React.useState(!!initialContext.catalogOpen), [chartsOpen, setChartsOpen] = React.useState(!!initialContext.chartsOpen);
  // 导出归属绑查询身份：范围（每次提交、刷新都换新对象）、专题与刷新次数，任一项换了就放弃在途导出并撤下提示；
  // 翻页、排序不改导出范围，在途导出照常结束。
  const exported = useExport([scope, state.topic, revision]);
  const root = React.useRef(null), restored = React.useRef(false);
  const [scroll, setScroll] = React.useState(initialContext.scroll === undefined ? {} : initialContext.scroll);
  const [resourceView, setResourceView] = React.useState(initialResourceView);
  const [detailView, setDetailView] = React.useState(initialDetailView);
  const [lastChoices, setLastChoices] = React.useState({});
  const lastScope = React.useRef(initialScope);
  const hasPlanIdentity = React.useRef(Boolean(initialScope.plan_ref));
  const input = { ...scope, ...state };
  const settled = React.useRef(null);
  const inputKey = JSON.stringify(input);
  // 换页、排序、刷新期间已打开的工序详情继续按上一次读到的快照显示；换范围时 changeScope 先收起详情。
  const request = useQuery(async signal => {
    if (settled.current && settled.current.scope === scope && settled.current.key === inputKey && settled.current.revision === revision) {
      const hit = settled.current.response;
      settled.current = null;
      return hit;
    }
    const { response, page: resolvedPage } = await readPagedPage({
      page: state.page,
      snapshotRef: state.snapshot_ref,
      load: (targetPage, snapshotRef) => ReportAPI.read(
        { ...scope, ...state, page: targetPage, ...(snapshotRef ? { snapshot_ref: snapshotRef } : {}) },
        signal
      )
    });
    if (!signal.aborted && resolvedPage !== state.page) {
      const nextState = { ...state, page: resolvedPage };
      settled.current = { scope, key: JSON.stringify({ ...scope, ...nextState }), revision, response };
      setState(nextState);
    }
    return response;
  }, [scope, inputKey, revision], { keep: 'read' });
  const response = request.result, data = response && response.data, shown = request.shown;
  const boundScope = data ? ReportAPI.requestScope(data.scope) : null;
  if (boundScope) { lastScope.current = boundScope; hasPlanIdentity.current = true; }
  const activeScope = boundScope || lastScope.current;
  // 其他报表子表绑这张票：同票翻页、排序时 state 钉住上一张票，读取期间 result 暂空，沿用保留结果的同一张票，同票读回后子表不再重查；
  // 换范围、刷新放弃旧票，保留值也随读取失败断开，这些时候不沿用。
  const catalogTicket = response ? response.meta.snapshot_ref : shown && state.snapshot_ref === shown.meta.snapshot_ref ? shown.meta.snapshot_ref : undefined;
  const captionPlan = !request.loading && !request.error && data && data.plan;
  WorkbenchCaption.useCaption(captionPlan ? {
    reference: captionPlan.plan_ref, label: mode === 'review' ? '复盘计划' : '报表计划', name: captionPlan.display_name, status: WorkbenchTerms.current_official,
    version: Number.isSafeInteger(captionPlan.version) ? WorkbenchTerms.plan_version(captionPlan.version) : undefined,
    range: data.scope.plan_finish_date_from && data.scope.plan_finish_date_to ? '计划完工 ' + data.scope.plan_finish_date_from + ' 至 ' + data.scope.plan_finish_date_to : undefined
  } : null);
  // 跟随当前正式计划进入时（scope.plan_ref 为空）不在页面快照、标签切换或刷新时锁死旧计划版本；明确带计划版本进入时保留显式 plan_ref。
  function savedScope() {
    if (scope.plan_ref) return boundScope;
    const { plan_ref: _planRef, ...followScope } = boundScope;
    return followScope;
  }
  function pageContext(currentScroll = scroll) {
    return {
      scope: savedScope(), topic: data.topic,
      table: {
        topic: data.topic, page: data.page.number, size: data.page.size, sort: data.page.sort[0].field,
        direction: data.page.sort[0].direction
      }, selected, chartsOpen,
      catalogOpen: catalog, scroll: currentScroll, resourceView, detailView,
      ...(initialContext.return_to !== undefined ? { return_to: initialContext.return_to } : {})
    };
  }
  WorkbenchPageContext.useSnapshot(data ? pageContext() : null, !!data && !request.loading && !request.error);
  React.useEffect(() => {
    let frame = 0;
    const remember = event => {
      const node = root.current, main = document.querySelector('.main-content'), table = node && (node.querySelector('.rw-primary-table') || node.querySelector('.rw-table-scroll'));
      if (event.target !== document && event.target !== window && event.target !== main && (!table || event.target !== table)) return;
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        const current = root.current; if (!current) return;
        const activeMain = document.querySelector('.main-content'), activeTable = current.querySelector('.rw-primary-table') || current.querySelector('.rw-table-scroll');
        const next = {
          mainTop: activeMain ? activeMain.scrollTop : 0, windowTop: pageYOffset,
          tableLeft: activeTable ? activeTable.scrollLeft : 0, tableTop: activeTable ? activeTable.scrollTop : 0
        };
        setScroll(old => old && old.mainTop === next.mainTop && old.windowTop === next.windowTop && old.tableLeft === next.tableLeft && old.tableTop === next.tableTop ? old : next);
      });
    };
    document.addEventListener('scroll', remember, true);
    return () => { cancelAnimationFrame(frame); document.removeEventListener('scroll', remember, true); };
  }, []);
  React.useEffect(() => { if (data) setLastChoices(data.choices); }, [response]);
  React.useEffect(() => {
    if (!data || restored.current) return;
    restored.current = true;
    if (!initialContext.scroll) return;
    const frame = requestAnimationFrame(() => {
      const node = root.current; if (!node) return;
      const table = node.querySelector('.rw-primary-table') || node.querySelector('.rw-table-scroll');
      if (table) { table.scrollLeft = initialContext.scroll.tableLeft || 0; table.scrollTop = initialContext.scroll.tableTop || 0; }
    });
    return () => cancelAnimationFrame(frame);
  }, [response]);
  const changeScope = next => { setScope(next); setState(old => ({ ...old, page: 1, snapshot_ref: undefined })); setSelected(null); setCatalog(false); };
  const changePage = patch => { setState(old => ({ ...old, ...patch, snapshot_ref: response ? response.meta.snapshot_ref : old.snapshot_ref })); setSelected(null); };
  const changeTopic = topic => changePage({ topic, sort: ReportAPI.sorts[topic][0], page: 1 });
  function reload() { setScope(current => ({ ...current })); setState(old => ({ ...old, page: 1, snapshot_ref: undefined })); refresh(); }
  function download() {
    const total = data.page.total;
    return exported.run(signal => ReportAPI.download(data.exports.url, { ...boundScope, ...state, topic: data.topic, snapshot_ref: response.meta.snapshot_ref, format }, signal),
      result => WorkbenchTerms.download_started(result.filename) + '（当前筛选全部 ' + total + ' 项）。');
  }
  // 执行复盘以图表分析为主体：图表直接展开放最前，不显示报表子页签和导出范围，表格放在后面；报表中心保持原样。
  const review = mode === 'review';
  const title = review ? '执行复盘' : '报表中心';
  React.useLayoutEffect(() => {
    if (pendingViewFocus !== mode) return;
    const tab = document.getElementById('analytics-view-' + mode);
    if (tab && !tab.disabled) { tab.focus(); pendingViewFocus = null; }
  }, [mode, !!data]);
  function currentContext() {
    const node = root.current, main = document.querySelector('.main-content'), table = node && (node.querySelector('.rw-primary-table') || node.querySelector('.rw-table-scroll'));
    return pageContext({ mainTop: main ? main.scrollTop : 0, windowTop: pageYOffset, tableLeft: table ? table.scrollLeft : 0, tableTop: table ? table.scrollTop : 0 });
  }
  const go = (target, resume = false) => {
    if (!resume && initialContext.return_to && initialContext.return_to.view === target) return onNav(target, initialContext.return_to.context);
    const context = { scope: savedScope(), topic: state.topic };
    onNav(target, { ...context, return_to: { view: mode, context: currentContext() } }, resume);
  };
  function drill(topic, patch) {
    onNav('reports', { topic, scope: { ...savedScope(), ...patch }, return_to: { view: mode, context: currentContext() } });
  }
  // 工序详情只在本页读回当前结果、详情也读回之后才放开跳转。
  function navigateOperation(operationRef, row, target, reportRef = null) {
    // 跳转身份随行给出：工序仍在当前正式计划里就是当前计划的任务，批次整批结案退出后是它最后排入的那份计划的任务。
    // 跳现场记录只带计划、按（计划、任务、工序）定位；跳现场实际甘特直接按单任务（plan_ref + task_ref）下推，避免整版报工超限打不开目标任务。
    // 报表按计划基准筛的完工日期和资源不带过去；原报表筛选完整留在 return_to 里，返回时照原样恢复。
    const targetPlanRef = row.task_plan_ref;
    const targetScope = target === 'fieldgantt' ? { plan_ref: targetPlanRef, task_ref: row.task_ref } : { plan_ref: targetPlanRef };
    onNav(target, {
      plan_ref: targetPlanRef, task_ref: row.task_ref, operation_ref: operationRef, scope: targetScope,
      ...(reportRef ? { report_ref: reportRef } : {}), return_to: { view: mode, context: currentContext() }
    });
  }
  return <section ref={root} className={review ? 'er-workbench rw-workbench' : 'rw-workbench'} aria-label={title} data-source="production" data-ready={!!data}>
    <header className="rw-header"><div><h2 className="wb-page-title">{title}</h2><p className="wb-page-context">{data ? data.plan.display_name + ' · 当前正式计划与报工记录' : '当前正式计划'}{response && <span className="rw-asof">{WorkbenchTerms.data_as_of(WorkbenchFormat.dateTime(response.meta.as_of))}</span>}</p></div>
      <div className="rw-actions">{initialContext.return_to && initialContext.return_to.view === 'calib' && <Button icon="arrow-left"
        onClick={() => go('calib')}>返回工时校准</Button>}
        {initialContext.return_to && ['reports', 'review'].includes(initialContext.return_to.view) && <Button icon="arrow-left"
          onClick={() => go(initialContext.return_to.view)}>返回来源</Button>}
        <Button icon="refresh-cw" aria-label="刷新报表" busy={request.loading} onClick={reload} /></div></header>
    <div className="rw-query wb-surface"><div className="wb-view-tabs" role="tablist" aria-label="统计分析视图">
      {[['reports', '报表中心'], ['review', '执行复盘']].map(([target, label], index) => <button type="button" key={target} role="tab" id={'analytics-view-' + target}
        aria-selected={mode === target} aria-controls="analytics-view-panel" tabIndex={mode === target ? 0 : -1} disabled={!data}
        onClick={() => target !== mode && go(target, true)} onKeyDown={event => {
          if (event.altKey || event.ctrlKey || event.metaKey) return;
          if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
          event.preventDefault(); const next = event.key === 'Home' ? 'reports' : event.key === 'End' ? 'review' : index === 0 ? 'review' : 'reports';
          const button = document.getElementById('analytics-view-' + next); if (button && !button.disabled) { button.focus(); if (next !== mode) { pendingViewFocus = next; go(next, true); } }
        }}>{label}</button>)}
    </div>
      <Scope value={scope} onChange={changeScope} choices={lastChoices} busy={request.loading} /></div>
    <div id="analytics-view-panel" role="tabpanel" aria-labelledby={'analytics-view-' + mode}>
      {review && <ReviewCharts data={data} loading={request.loading && !data} expanded resourceView={resourceView} onResourceView={setResourceView} onDrill={drill} />}
      <div className="rw-results wb-surface">
        {!review && <Tabs topic={state.topic} onChange={changeTopic} />}
        <ErrorBox error={request.error || exported.error} />{(request.error || exported.stale) && <Button icon="refresh-cw" onClick={reload}>刷新报表数据</Button>}
        {exported.notice && <p className="rw-notice" role="status">{exported.notice}</p>}
        {request.loading && <EmptyState kind="loading" title="正在读取当前范围" />}
        <div id="report-topic-panel" role={review ? undefined : 'tabpanel'} aria-labelledby={review ? undefined : 'report-tab-' + state.topic}>
          {data && <div className="rw-summary"><Metrics summary={data.summary} topic={state.topic} />
            <NoFeedback summary={data.summary} /></div>}
          <div className="rw-table-heading wb-surface-row wb-surface-divider"><div className="rw-table-title"><h3>{state.topic === 'records' ? '逐次报工记录' : ['machines', 'people'].includes(state.topic) ? '实际资源记录' : '范围内工序'}</h3>{data && <span>{data.page.total} 项</span>}</div>
            <div className="rw-filters"><Sort topic={state.topic} state={state} onChange={changePage} />
              {!review && <><label>格式<select aria-label="导出格式" value={format} disabled={request.loading || !data || exported.busy} onChange={event => { if (!exported.busy) setFormat(event.target.value); }}><option value="csv">CSV</option><option value="xlsx">XLSX</option></select></label>
                <Button transfer="export" busy={exported.busy} disabled={request.loading || !data || exported.stale} reasonDisplay="inline" reason={exported.stale ? '当前报表数据已更新，请先刷新报表数据后再导出。' : data && !data.page.total ? '当前范围没有可导出的结果。' : ''} onClick={download}>导出范围</Button></>}</div></div>
          <div className={'rw-result-content' + (selected && shown ? ' wb-detail-layout' : '')}><div className="rw-list-pane">
            {data && <Table data={data} title={data.topic === 'records' ? '逐次报工记录' : '当前筛选范围的' + ReportAPI.topicLabels[data.topic]} onDetail={ref => { setSelected(ref); setDetailView({ page: 1, size: 10 }); }} busy={request.loading} primary />}
            <Page page={data ? data.page : { number: state.page, size: state.size }} onChange={changePage} busy={request.loading || !data} /></div>
            {selected && shown && <ReportDetail operationRef={selected} input={{ ...activeScope, ...state, topic: data ? data.topic : state.topic, snapshot_ref: shown.meta.snapshot_ref }} busy={request.loading || !data} onClose={() => setSelected(null)}
              view={detailView} onView={setDetailView} onOpenOperation={navigateOperation} />}</div>
        </div>
      </div>
      {!review && <ReviewCharts data={data} loading={request.loading && !data} open={chartsOpen} onChange={setChartsOpen} resourceView={resourceView} onResourceView={setResourceView} onDrill={drill} />}
      <div className="rw-support"><details className="rw-limitations"><summary>统计说明与待补资料</summary>{data ? <ul>{data.data_gaps.map(text => <li key={text}>{text}</li>)}</ul> : <p className="rw-muted">正在读取统计说明与待补资料。</p>}</details>
        <details className="rw-catalog" open={catalog} onToggle={event => setCatalog(event.currentTarget.open)}><summary>其他报表</summary>
          {catalog && (hasPlanIdentity.current ? <ReportCatalog scope={activeScope} snapshot={catalogTicket} /> : <p className="rw-muted" role="status">正在读取当前正式计划…</p>)}</details></div>
    </div>
  </section>;
}

// 侧栏直接进入时 main.jsx 传空对象作为定位上下文。
function GuardedWorkspace({ initialContext, ...props }) {
  let initialScope, initialState, initialResourceView, initialDetailView;
  try {
    initialScope = ReportAPI.scope(initialContext.scope);
    const topic = props.mode === 'review' || initialContext.topic === undefined ? 'delivery' : initialContext.topic;
    if (!ReportAPI.topics.includes(topic)) throw failure('原报表专题无效，未改用默认专题。');
    initialState = ReportAPI.table(initialContext.table, topic);
    if (initialContext.selected !== undefined && initialContext.selected !== null && !ref48(initialContext.selected))
      throw failure('原工序编号无效，没有改选其他工序。');
    initialResourceView = admitResourceView(initialContext.resourceView);
    initialDetailView = admitDetailView(initialContext.detailView);
  }
  catch (error) { return <section className="rw-workbench"><h2 className="wb-page-title">{props.mode === 'review' ? '执行复盘' : '报表中心'}</h2><ErrorBox error={error} /></section>; }
  return <Workspace {...props} initialContext={initialContext} initialScope={initialScope} initialState={initialState}
    initialResourceView={initialResourceView} initialDetailView={initialDetailView} />;
}

const ReportWorkspace = GuardedWorkspace;

export { ReportWorkspace, GuardedWorkspace, Workspace };
export default ReportWorkspace;
