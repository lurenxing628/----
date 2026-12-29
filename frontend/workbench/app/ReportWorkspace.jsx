import React from './shared/runtime/react.js';
import { Scope, Tabs, Sort, Page } from './ReportControls.jsx';
import { useQuery } from './shared/session/query.js';
import { useAsyncAction } from './shared/session/async-action.js';
import { Table, Metrics } from './ReportTable.jsx';
import ReportAPI from './ReportAPI.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchCaption from './WorkbenchCaption.jsx';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import ReviewCharts from './ReviewCharts.jsx';
import { NoFeedback } from './ReportEvidence.jsx';
import ReportDetail from './ReportDetail.jsx';
import ReportCatalog from './ReportCatalog.jsx';
import { Button, ErrorBox, EmptyState } from './ResourceControls.jsx';
import { failure, object, ref48 } from './shared/contract/kit.js';
import { watchUserInterrupt } from './shared/ui/user-interrupt.js';

let pendingViewFocus = null;
const EMPTY_SELECTION = { selected: null, selectedReport: null };
const normalizeSelection = (selected, selectedReport = null) =>
  selected ? { selected, selectedReport: selectedReport ?? null } : EMPTY_SELECTION;

function admitResourceView(value) {
  if (value === undefined) return { kind: 'machine', page: 1 };
  if (!object(value) || Object.keys(value).some((key) => key !== 'kind' && key !== 'page'))
    throw failure('资源工时查看状态无效，请重新选择。');
  const kind = value.kind === undefined ? 'machine' : value.kind;
  const page = value.page === undefined ? 1 : value.page;
  if (!['machine', 'operator'].includes(kind) || !Number.isSafeInteger(page) || page < 1)
    throw failure('资源工时查看状态无效，请重新选择。');
  return { kind, page };
}

function admitDetailView(detail) {
  if (detail === undefined) return { page: 1, size: 10 };
  if (!object(detail) || Object.keys(detail).some((key) => key !== 'page' && key !== 'size'))
    throw failure('报表记录详情分页无效，请重新选择。');
  const page = detail.page === undefined ? 1 : detail.page;
  const size = detail.size === undefined ? 10 : detail.size;
  if (!Number.isSafeInteger(page) || page < 1 || ![10, 20, 50].includes(size))
    throw failure('报表记录详情分页无效，请重新选择。');
  return { page, size };
}

function Workspace({
  mode = 'reports',
  initialContext,
  initialScope,
  initialState,
  initialResourceView,
  initialDetailView,
  onNav,
}) {
  const [scope, setScope] = React.useState(initialScope);
  const [state, setState] = React.useState(initialState);
  const [revision, refresh] = React.useReducer((value) => value + 1, 0),
    [{ selected, selectedReport }, setSelection] = React.useState(() =>
      normalizeSelection(initialContext.selected, initialContext.selectedReport),
    ),
    [format, setFormat] = React.useState('csv'),
    [catalog, setCatalog] = React.useState(!!initialContext.catalogOpen),
    [chartsOpen, setChartsOpen] = React.useState(!!initialContext.chartsOpen);
  // 导出归属绑查询身份：范围（每次提交都换新对象）、专题与刷新次数，任一项换了就放弃在途导出并撤下提示；
  // 翻页、排序不改导出范围，在途导出照常结束。
  const exported = useAsyncAction([scope, state.topic, revision]);
  const exportStale = Boolean(exported.error && exported.error.code === 'snapshot_stale');
  const [resourceView, setResourceView] = React.useState(initialResourceView);
  const [detailView, setDetailView] = React.useState(initialDetailView);
  const [detailNotice, setDetailNotice] = React.useState(null);
  const [lastChoices, setLastChoices] = React.useState({});
  const [detailFocus, setDetailFocus] = React.useState(false);
  const listPaneRef = React.useRef(null),
    openerRef = React.useRef(null),
    clearViewFocusRef = React.useRef(null);
  // 改变侧栏记忆键（范围、专题、查看状态、所选工序、图表与目录开合、资源工时与详情分页）的用户操作同步解开本条目的侧栏锁。
  const { unlockSidebar } = WorkbenchPageContext.usePageLocate();
  const input = { ...scope, ...state };
  const inputKey = JSON.stringify(input);
  // 同一专题内翻页、排序、改筛选、刷新的读取期间，主表、指标条和已展开的图表继续显示上一次读回的结果（request.shown），
  // 已打开的工序详情按其版本戳与截至时间继续显示；换专题清空上一专题的画面。换范围时 changeScope 先收起详情。
  const request = useQuery((signal) => ReportAPI.read(input, signal), [scope, inputKey, revision], {
    keep: state.topic,
  });
  // response / data 是当前读取身份的结果：翻页、排序、换专题、导出、钻取、行详情、资源工时筛选与翻页都只消费它，
  // 读取进行中或还没有结果（locked）时一律禁用。view 只给静态画面显示用。
  const response = request.result,
    data = response && response.data,
    shown = request.shown,
    view = shown && shown.data;
  const settledTable = data
    ? {
        topic: data.topic,
        page: data.page.number,
        size: data.page.size,
        sort: data.page.sort[0].field,
        direction: data.page.sort[0].direction,
      }
    : null;
  const effectiveTable = settledTable || state;
  // 同一道工序可以有多条报工。详情按工序查询；逐次报工专题必须按报工编号精准匹配，没有报工编号时不误标首条。
  const selectedRow =
    selected &&
    view &&
    (view.topic === 'records'
      ? selectedReport
        ? view.rows.find((row) => row.operation_ref === selected && row.report_ref === selectedReport)
        : null
      : view.rows.find((row) => row.operation_ref === selected));
  const locked = request.loading || !response;
  // 其他报表绑主表最近一次落定的读取（所读范围、截至时间与版本戳），不跟专题保留值走：只切专题、翻页、排序或原地刷新的读取期间
  // 沿用上一次落定的那次，目录不卸载、画面原地不动，只随 parentBusy 锁住动作；读取失败或换范围（changeScope）时放弃。
  // 当前结果就是最新的落定读取，渲染时就地取用；状态只把它记下，供下一轮读取期间沿用。
  const [catalogRead, setCatalogRead] = React.useState(null);
  const catalogBasis = response || (request.error ? null : catalogRead);
  if (catalogBasis !== catalogRead) setCatalogRead(catalogBasis);
  const captionPlan = data && data.plan;
  WorkbenchCaption.useCaption(
    captionPlan
      ? {
          reference: captionPlan.plan_ref,
          label: mode === 'review' ? '复盘计划' : '报表计划',
          name: captionPlan.display_name,
          status: WorkbenchTerms.current_official,
          version: Number.isSafeInteger(captionPlan.version)
            ? WorkbenchTerms.plan_version(captionPlan.version)
            : undefined,
          range:
            data.scope.plan_finish_date_from && data.scope.plan_finish_date_to
              ? '计划完工 ' + data.scope.plan_finish_date_from + ' 至 ' + data.scope.plan_finish_date_to
              : undefined,
        }
      : null,
  );
  // 页面快照、切换视图与钻取只带筛选条件，不带所读计划版本：再次进入照样跟随最新正式计划。
  const savedScope = () => ReportAPI.filterScope(data.scope);
  // 报表主表滚动由壳层按 data-wb-scroll-key="report-primary-table" 记录与恢复，不进页面状态。
  function pageContext() {
    return {
      scope: savedScope(),
      topic: settledTable.topic,
      table: settledTable,
      selected,
      ...(selectedReport ? { selectedReport } : {}),
      chartsOpen,
      catalogOpen: catalog,
      resourceView,
      detailView,
      ...(initialContext.return_to !== undefined ? { return_to: initialContext.return_to } : {}),
    };
  }
  WorkbenchPageContext.useSnapshot(data ? pageContext() : null, !!data);
  React.useEffect(() => {
    if (data) setLastChoices(data.choices);
  }, [response]);
  React.useLayoutEffect(() => {
    if (!selected) {
      openerRef.current = null;
      return;
    }
    if (openerRef.current && openerRef.current.isConnected) return;
    openerRef.current =
      (listPaneRef.current && listPaneRef.current.querySelector('tr[data-selected="true"] .wb-col-actions button')) ||
      null;
  }, [selected, selectedRow]);
  const changeScope = (next) => {
    unlockSidebar();
    setDetailFocus(false);
    setScope(next);
    setState((old) => ({ ...(settledTable || old), page: 1 }));
    setSelection(EMPTY_SELECTION);
    setDetailNotice(null);
    setCatalog(false);
    setCatalogRead(null);
  };
  const changePage = (patch) => {
    unlockSidebar();
    setDetailFocus(false);
    setState((old) => ({ ...(settledTable || old), ...patch }));
    setSelection(EMPTY_SELECTION);
    setDetailNotice(null);
  };
  const selectOperation = (nextSelected, nextReport = null) => {
    unlockSidebar();
    if (nextSelected !== null) {
      const active = document.activeElement;
      openerRef.current = active && listPaneRef.current && listPaneRef.current.contains(active) ? active : null;
      setDetailFocus(true);
    } else {
      setDetailFocus(false);
    }
    setSelection(normalizeSelection(nextSelected, nextReport));
    setDetailNotice(null);
    if (nextSelected !== null) setDetailView({ page: 1, size: 10 });
  };
  const handleDetailOutOfScope = React.useCallback((message) => {
    setDetailFocus(false);
    setSelection(EMPTY_SELECTION);
    setDetailNotice(message || '这道工序不在当前筛选结果里，请刷新列表或调整筛选条件后重新选择。');
  }, []);
  const toggleCharts = (open) => {
    unlockSidebar();
    setChartsOpen(open);
  };
  const changeResourceView = (next) => {
    unlockSidebar();
    setResourceView(next);
  };
  // 目录开合的 toggle 事件在 open 由渲染设定时（恢复展开、换范围收起）也会触发，只有与当前状态不同的才是用户点开或收起。
  const toggleCatalog = (event) => {
    const open = event.currentTarget.open;
    if (open !== catalog) {
      unlockSidebar();
      setCatalog(open);
    }
  };
  const changeTopic = (topic) => changePage({ topic, sort: ReportAPI.sorts[topic][0], page: 1 });
  function reload() {
    setDetailNotice(null);
    setState((old) => ({ ...(settledTable || old), page: 1 }));
    refresh();
  }
  // 导出按当前结果读回的范围（requestScope，含所读计划）、实返分页排序（settledTable）与版本戳绑定所读版本；
  // 工序详情绑屏上那次结果（shown），其他报表绑最近一次落定的读取（catalogBasis）。
  function download(exportFormat) {
    if (exportStale) return;
    const total = data.page.total;
    return exported.run(async (signal) => {
      const result = await ReportAPI.download(
        data.exports.url,
        {
          ...ReportAPI.requestScope(data.scope),
          ...settledTable,
          as_of: response.meta.as_of,
          source_stamp: response.meta.source_stamp,
          format: exportFormat,
        },
        signal,
      );
      return WorkbenchTerms.download_started(result.filename) + '（当前筛选全部 ' + total + ' 项）。';
    });
  }
  // 执行复盘以图表分析为主体：图表直接展开放最前，不显示报表子页签和导出范围，表格放在后面；报表中心保持原样。
  const review = mode === 'review';
  const title = review ? '执行复盘' : '报表中心';
  React.useLayoutEffect(() => {
    const claimed = pendingViewFocus === mode;
    pendingViewFocus = null;
    if (!claimed) {
      clearViewFocusRef.current = null;
      return;
    }
    const stop = () => {
      if (clearViewFocusRef.current === stop) clearViewFocusRef.current = null;
      dispose();
    };
    const dispose = watchUserInterrupt(
      stop,
      (target) => target instanceof Element && Boolean(target.closest('.wb-view-tabs')),
    );
    clearViewFocusRef.current = stop;
    return stop;
  }, [mode]);
  React.useLayoutEffect(() => {
    const stop = clearViewFocusRef.current;
    if (!stop) return;
    if (
      request.error ||
      document.querySelector('[role="dialog"][aria-modal="true"],[data-wb-table-filter],.wb-control-popup')
    ) {
      stop();
      return;
    }
    if (!data) return;
    const tab = document.getElementById('analytics-view-' + mode);
    if (tab && !tab.disabled) tab.focus({ preventScroll: true });
    stop();
  }, [mode, !!data, !!request.error]);
  const go = (target, resume = false) => {
    if (!resume && initialContext.return_to && initialContext.return_to.view === target)
      return onNav(target, initialContext.return_to.context);
    const context = { scope: savedScope(), topic: effectiveTable.topic };
    onNav(target, { ...context, return_to: { view: mode, context: pageContext() } }, resume);
  };
  function drill(topic, patch) {
    onNav('reports', {
      topic,
      scope: ReportAPI.scope({ ...savedScope(), ...patch }),
      return_to: { view: mode, context: pageContext() },
    });
  }
  function drillActualResource(patch) {
    if (review) {
      changeScope(ReportAPI.scope({ ...savedScope(), ...patch }));
      return;
    }
    drill('records', patch);
  }
  // 工序详情只在本页读回当前结果、详情也读回之后才放开跳转。
  function navigateOperation(operationRef, row, target, reportRef = null) {
    // 跳转身份随行给出：工序仍在当前正式计划里就是当前计划的任务，批次整批结案退出后是它最后排入的那份计划的任务。
    // 跳现场记录只带计划、按（计划、任务、工序）定位；跳现场实际甘特直接按单任务（plan_ref + task_ref）下推，避免整版报工超限打不开目标任务。
    // 报表按计划基准筛的完工日期和资源不带过去；原报表筛选完整留在 return_to 里，返回时照原样恢复。
    const targetPlanRef = row.task_plan_ref;
    const targetScope =
      target === 'fieldgantt' ? { plan_ref: targetPlanRef, task_ref: row.task_ref } : { plan_ref: targetPlanRef };
    const nextContext = {
      plan_ref: targetPlanRef,
      task_ref: row.task_ref,
      operation_ref: operationRef,
      scope: targetScope,
      ...(reportRef ? { report_ref: reportRef } : {}),
      return_to: { view: mode, context: pageContext() },
    };
    if (target === 'fieldgantt') onNav(target, nextContext, { locateBoard: true });
    else onNav(target, nextContext);
  }
  function navigateDiagnosisTarget(target) {
    onNav(
      target.view,
      { ...target.context, return_to: { view: mode, context: pageContext() } },
      target.locate_board ? { locateBoard: true } : undefined,
    );
  }
  const charts = view && (
    <ReviewCharts
      data={view}
      expanded={review}
      disabled={locked}
      open={chartsOpen}
      onChange={toggleCharts}
      resourceView={resourceView}
      onResourceView={changeResourceView}
      onDrill={drill}
      onActualResource={drillActualResource}
    />
  );
  return (
    <section
      className={review ? 'er-workbench rw-workbench' : 'rw-workbench'}
      aria-label={title}
      data-source="production"
      data-ready={!!data}
    >
      <header className="rw-header">
        <div>
          <h2 className="wb-page-title">{title}</h2>
          <p className="wb-page-context">
            {view
              ? (Number.isSafeInteger(view.plan.version)
                  ? '正式计划第 ' + view.plan.version + ' 版'
                  : view.plan.display_name) + ' · 当前正式计划与报工记录'
              : '当前正式计划'}
            {shown && (
              <span className="rw-asof">{WorkbenchTerms.data_as_of(WorkbenchFormat.dateTime(shown.meta.as_of))}</span>
            )}
          </p>
        </div>
        <div className="rw-actions">
          {initialContext.return_to && initialContext.return_to.view === 'calib' && (
            <Button icon="arrow-left" onClick={() => go('calib')}>
              返回工时校准
            </Button>
          )}
          {initialContext.return_to && ['reports', 'review'].includes(initialContext.return_to.view) && (
            <Button icon="arrow-left" onClick={() => go(initialContext.return_to.view)}>
              返回来源
            </Button>
          )}
          {request.loading && view && <span role="status">正在读取当前范围…</span>}
          <Button icon="refresh-cw" aria-label="刷新报表" disabled={request.loading} onClick={reload} />
        </div>
      </header>
      <div className="rw-query wb-surface">
        <div className="wb-view-tabs wb-tabs" role="tablist" aria-label="统计分析视图">
          {[
            ['reports', '报表中心'],
            ['review', '执行复盘'],
          ].map(([target, label], index) => (
            <button
              type="button"
              key={target}
              role="tab"
              id={'analytics-view-' + target}
              aria-selected={mode === target}
              aria-controls="analytics-view-panel"
              tabIndex={mode === target ? 0 : -1}
              disabled={!data}
              onClick={() => target !== mode && go(target, true)}
              onKeyDown={(event) => {
                if (event.altKey || event.ctrlKey || event.metaKey) return;
                if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
                event.preventDefault();
                const next =
                  event.key === 'Home'
                    ? 'reports'
                    : event.key === 'End'
                      ? 'review'
                      : index === 0
                        ? 'review'
                        : 'reports';
                const button = document.getElementById('analytics-view-' + next);
                if (button && !button.disabled) {
                  button.focus();
                  if (next !== mode) {
                    pendingViewFocus = next;
                    go(next, true);
                  }
                }
              }}
            >
              {label}
            </button>
          ))}
        </div>
        <Scope value={scope} onChange={changeScope} choices={lastChoices} busy={request.loading} />
      </div>
      <div id="analytics-view-panel" role="tabpanel" aria-labelledby={'analytics-view-' + mode}>
        {review && charts}
        <div className="rw-results wb-surface">
          {!review && <Tabs topic={state.topic} onChange={changeTopic} disabled={locked} />}
          <ErrorBox error={request.error || exported.error} />
          {(request.error || exportStale) && (
            <Button icon="refresh-cw" onClick={reload}>
              刷新报表数据
            </Button>
          )}
          {exported.notice && (
            <p className="rw-notice" role="status">
              {exported.notice}
            </p>
          )}
          {detailNotice && (
            <p className="rw-notice">
              <output>{detailNotice}</output>
            </p>
          )}
          {request.loading && !shown && <EmptyState kind="loading" title="正在读取当前范围" />}
          <div
            id="report-topic-panel"
            role={review ? undefined : 'tabpanel'}
            aria-labelledby={review ? undefined : 'report-tab-' + state.topic}
          >
            {view && (
              <>
                <div className="rw-summary">
                  <Metrics summary={view.summary} topic={view.topic} />
                  <NoFeedback summary={view.summary} />
                </div>
                <div className="rw-table-heading wb-surface-row wb-surface-divider">
                  <div className="rw-table-title">
                    <h3>
                      {state.topic === 'records'
                        ? '逐次报工记录'
                        : ['machines', 'people'].includes(state.topic)
                          ? '实际资源记录'
                          : '范围内工序'}
                    </h3>
                    <span>{view.page.total} 项</span>
                  </div>
                  <div className="rw-filters">
                    <Sort topic={effectiveTable.topic} state={effectiveTable} onChange={changePage} disabled={locked} />
                    {!review && (
                      <label>
                        格式
                        <select
                          aria-label="导出格式"
                          value={format}
                          disabled={locked || exported.busy}
                          onChange={(event) => {
                            if (!exported.busy) setFormat(event.target.value);
                          }}
                        >
                          <option value="csv">CSV</option>
                          <option value="xlsx">XLSX</option>
                        </select>
                      </label>
                    )}
                    <Button
                      transfer="export"
                      busy={exported.busy}
                      disabled={locked || exportStale}
                      reasonDisplay="tooltip"
                      reason={
                        exportStale
                          ? '当前报表数据已更新，请先刷新报表数据后再导出。'
                          : data && !data.page.total
                            ? '当前范围没有可导出的结果。'
                            : ''
                      }
                      onClick={() => download(review ? 'xlsx' : format)}
                    >
                      {review ? '导出 XLSX' : '导出范围'}
                    </Button>
                  </div>
                </div>
                <div className={'rw-result-content' + (selected ? ' wb-detail-layout' : '')}>
                  <div className="rw-list-pane" ref={listPaneRef}>
                    <Table
                      data={view}
                      title={
                        view.topic === 'records' ? '逐次报工记录' : '当前筛选范围的' + ReportAPI.topicLabels[view.topic]
                      }
                      selectedRow={selectedRow}
                      onDetail={selectOperation}
                      busy={locked}
                      primary
                    />
                    <Page page={view.page} onChange={changePage} busy={locked} />
                  </div>
                  {selected && (
                    <ReportDetail
                      operationRef={selected}
                      detailKey={selectedReport ? selected + ':' + selectedReport : selected}
                      input={{
                        ...ReportAPI.requestScope(view.scope),
                        topic: view.topic,
                        as_of: shown.meta.as_of,
                        source_stamp: shown.meta.source_stamp,
                      }}
                      busy={locked}
                      onClose={() => selectOperation(null)}
                      onOutOfScope={handleDetailOutOfScope}
                      view={detailView}
                      onView={setDetailView}
                      onOpenOperation={navigateOperation}
                      triggerRef={openerRef}
                      autoFocus={detailFocus}
                      onFocused={() => setDetailFocus(false)}
                    />
                  )}
                </div>
              </>
            )}
          </div>
        </div>
        {!review && charts}
        <div className="rw-support">
          <details className="rw-limitations">
            <summary>统计说明与待补资料</summary>
            {view ? (
              <ul>
                {view.data_gaps.map((text) => (
                  <li key={text}>{text}</li>
                ))}
              </ul>
            ) : (
              <p className="rw-muted">
                {request.loading ? '正在读取统计说明与待补资料。' : '报表读取失败，统计说明与待补资料暂无法显示。'}
              </p>
            )}
          </details>
          <details className="rw-catalog" open={catalog} onToggle={toggleCatalog}>
            <summary>其他报表</summary>
            {catalog &&
              (catalogBasis ? (
                <ReportCatalog
                  scope={ReportAPI.requestScope(catalogBasis.data.scope)}
                  asOf={catalogBasis.meta.as_of}
                  sourceStamp={catalogBasis.meta.source_stamp}
                  parentBusy={locked}
                  onNavigate={navigateDiagnosisTarget}
                />
              ) : request.loading ? (
                <p className="rw-muted" role="status">
                  正在读取当前正式计划…
                </p>
              ) : (
                <p className="rw-muted">当前正式计划读取失败，其他报表暂无法打开；请先刷新报表数据。</p>
              ))}
          </details>
        </div>
      </div>
    </section>
  );
}

// 侧栏直接进入时 main.jsx 传空对象作为定位上下文。
function GuardedWorkspace({ initialContext, ...props }) {
  let initialScope, initialState, initialResourceView, initialDetailView;
  try {
    initialScope = ReportAPI.scope(initialContext.scope);
    const topic =
      props.mode === 'review' || initialContext.topic === undefined ? ReportAPI.defaultTopic : initialContext.topic;
    if (!ReportAPI.topics.includes(topic)) throw failure('原报表专题无效，请重新选择。');
    initialState = ReportAPI.table(initialContext.table, topic);
    if (initialContext.selected !== undefined && initialContext.selected !== null && !ref48(initialContext.selected))
      throw failure('原工序无效，请重新选择。');
    if (
      initialContext.selectedReport !== undefined &&
      initialContext.selectedReport !== null &&
      (!initialContext.selected || !ref48(initialContext.selectedReport))
    )
      throw failure('原报工单无效，请重新选择。');
    initialResourceView = admitResourceView(initialContext.resourceView);
    initialDetailView = admitDetailView(initialContext.detailView);
  } catch (error) {
    pendingViewFocus = null;
    return (
      <section className="rw-workbench">
        <h2 className="wb-page-title">{props.mode === 'review' ? '执行复盘' : '报表中心'}</h2>
        <ErrorBox error={error} />
      </section>
    );
  }
  return (
    <Workspace
      {...props}
      initialContext={initialContext}
      initialScope={initialScope}
      initialState={initialState}
      initialResourceView={initialResourceView}
      initialDetailView={initialDetailView}
    />
  );
}

const ReportWorkspace = GuardedWorkspace;

export { ReportWorkspace, GuardedWorkspace, Workspace };
export default ReportWorkspace;
