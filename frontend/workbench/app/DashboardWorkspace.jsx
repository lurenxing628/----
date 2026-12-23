import React from './shared/runtime/react.js';
import C from './DashboardContract.js';
import S from './DashboardSession.js';
import P from './DashboardPanels.jsx';
import { Button, ErrorBox, EmptyState } from './ResourceControls.jsx';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import WorkbenchCaption from './WorkbenchCaption.jsx';
import { WorkbenchReference, WorkbenchError } from './WorkbenchReferences.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import DashboardAnalysisPanels from './DashboardAnalysisPanels.jsx';
import DashboardCandidates from './DashboardCandidates.jsx';
import DashboardHistory from './DashboardHistory.jsx';
import DashboardHandling, { receiptText } from './DashboardHandling.jsx';
import DashboardCandidateComparisonAPI from './DashboardCandidateComparisonAPI.js';
import { ref48 } from './shared/contract/kit.js';
import { useQuery } from './shared/session/query.js';
import { readPagedPage } from './shared/session/paged-read.js';
import { useWriteBasis } from './shared/session/write-basis.js';
import { useWriteSettlement } from './shared/session/write-settlement.js';

function durableScope(query) {
  const result = { ...query };
  delete result.snapshot_ref;
  return result;
}

// entryContext 是本页准入时的页面状态：首读落定前，跳转带出的返回链接回到它。
function Content({ start, entryContext, onNavigate }) {
  const command = S.useCommand();
  const [q, setQuery] = React.useState(start.q),
    [tab, setTab] = React.useState(start.tab),
    [selected, setSelected] = React.useState(start.selected);
  const [historyPage, setHistoryPage] = React.useState(start.historyPage),
    [revision, refresh] = React.useReducer((n) => n + 1, 0);
  const [dialog, setDialog] = React.useState(null),
    [navError, setNavError] = React.useState(null);
  const [navigationConfirmation, setNavigationConfirmation] = React.useState(null);
  // notice 是处置确收、值班台读回后关窗显示的处置结果提示，用户可关闭。
  const [notice, setNotice] = React.useState(null);
  const [analysisBatch, setAnalysisBatch] = React.useState(start.analysisBatch);
  // 方案对比的比较批次由值班台持有（candidateBatch：undefined 表示用户没在方案对比里选过，null 表示选过「全部批次」）；
  // comparisonState.context 只是候选比较面板自己的选择（排产、候选、比较范围），写页面快照时才拼上当前生效的比较批次。
  const [candidateBatch, setCandidateBatch] = React.useState(start.candidateBatch);
  const [comparisonState, setComparisonState] = React.useState({ context: start.comparison, caption: null });
  const onComparisonState = React.useCallback(
    (value) => setComparisonState((previous) => (C.equal(previous, value) ? previous : value)),
    [],
  );
  // 改变侧栏记忆键（筛选与分页、页签、所选条目与处置历史页、分析批次、方案对比）的用户操作同步解开本条目的侧栏锁；
  // 点当前页签、在没有方案对比批次时点已选的分析批次、读回后退选、读回收页码、刷新与处置写后重读不解锁。方案对比里换排产、候选与范围由 DashboardCandidates 自己解锁。
  const { unlockSidebar } = WorkbenchPageContext.usePageLocate();
  // 用 ref 跟踪最新选中项与定位批次但不进入列表读取依赖：点选不重拉列表，自然列表刷新时附带 check_item_ref / check_batch_ref 由后端权威结算。
  const selectedRef = React.useRef(selected),
    analysisBatchRef = React.useRef(analysisBatch);
  selectedRef.current = selected;
  analysisBatchRef.current = analysisBatch;
  const listSettled = React.useRef(null),
    historySettled = React.useRef(null),
    historyBound = React.useRef(null);
  // 刷新与处置写后重读要把处置历史交接回第 1 页：由下一次读回的列表在接纳时一并改页码，与新读票同一次渲染生效，
  // 不在请求发出前先改（那样会拿屏上的旧读票先读一次第 1 页）。
  const historyHandover = React.useRef(false);
  const listKey = JSON.stringify([q, revision]);
  // 按给定查询读列表：自然刷新读当前 q；处置确收后的重读带上要切到的查询，等这次读取结果再决定关窗。
  async function readList(query, signal) {
    if (listSettled.current && listSettled.current.key === JSON.stringify([query, revision])) {
      const hit = listSettled.current.response;
      listSettled.current = null;
      return hit;
    }
    const { response, page: resolvedPage } = await readPagedPage({
      page: query.page,
      snapshotRef: query.snapshot_ref,
      load: (targetPage, snapshotRef) => {
        const nextQ = {
          ...durableScope(query),
          page: targetPage,
          ...(snapshotRef ? { snapshot_ref: snapshotRef } : {}),
        };
        return C.list(nextQ, signal, selectedRef.current, undefined, analysisBatchRef.current);
      },
    });
    if (!signal.aborted) {
      if (historyHandover.current) {
        historyHandover.current = false;
        setHistoryPage(1);
      }
      if (resolvedPage !== query.page) {
        const nextQ = { ...durableScope(query), page: resolvedPage };
        listSettled.current = { key: JSON.stringify([nextQ, revision]), response };
        setQuery(nextQ);
      }
    }
    return response;
  }
  // result / data / snapshot 只属于当前这次列表读取：翻页带的读票、清选核验与发布页面状态只认它们。
  // 页面展示读 shown：同一异常类别里翻页、改筛选、刷新的读取进行中继续显示上一次的列表、汇总与分析，不塌成空白；
  // 这期间行点击、详情动作、分析钻取与翻页按 listBusy 禁用，等新一页读回再接着操作。
  const list = useQuery((signal) => readList(q, signal), [listKey], { keep: q.category });
  const result = list.result,
    data = result && result.data,
    snapshot = result && result.meta.snapshot_ref;
  const displayResult = list.shown,
    displayData = displayResult && displayResult.data,
    displaySnapshot = displayResult && displayResult.meta.snapshot_ref;
  const listBusy = list.loading || !result;
  // 选中条目按屏上这份列表核验：同类别重读期间它和读票都沿用上一次读回的，详情与处置历史不断开；新列表读回后按新票重读。
  const verifiedSelected =
    selected &&
    displayData &&
    (displayData.items.some((row) => row.item_ref === selected) ||
      Boolean(
        displayData.checked_item && displayData.checked_item.item_ref === selected && displayData.checked_item.in_scope,
      ))
      ? selected
      : null;
  const batchOutOfPlan = Boolean(
    analysisBatch &&
      displayData &&
      displayData.checked_batch &&
      displayData.checked_batch.batch_ref === analysisBatch &&
      !displayData.checked_batch.in_plan,
  );
  const officialAnalysisBatch = batchOutOfPlan ? null : analysisBatch;
  const analysisData = displayData && displayData.analysis;
  const analysisRead = { loading: list.loading, error: displayData && displayData.analysis_error };
  // 条目详情只按筛选范围与读票读取（后端核对的范围不含列表页码）：同一范围翻页、刷新列表不让详情重读。
  const { page: _listPage, snapshot_ref: _listSnapshot, ...detailScope } = q,
    detailScopeKey = JSON.stringify(detailScope);
  const detailQuery = React.useMemo(
    () => ({ ...detailScope, snapshot_ref: displaySnapshot }),
    [detailScopeKey, displaySnapshot],
  );
  const external = q.category === 'external';
  const activeTabs = external ? { items: '处置清单', records: '处置历史' } : S.tabs;
  const activeTab = Object.prototype.hasOwnProperty.call(activeTabs, tab) ? tab : 'items',
    tabKeys = Object.keys(activeTabs);
  const currentSummary = displayData && q.category !== 'all' && displayData.categories[q.category];
  const historyScopeKey = verifiedSelected && displaySnapshot ? verifiedSelected + ':' + displaySnapshot : null;
  const historyKey = JSON.stringify([verifiedSelected, detailQuery, historyPage]);
  const history = useQuery(
    async (signal) => {
      if (historySettled.current && historySettled.current.key === historyKey) {
        const hit = historySettled.current.response;
        historySettled.current = null;
        return hit;
      }
      const bound = historyScopeKey !== null && historyBound.current === historyScopeKey;
      const { response, page: resolvedPage } = await readPagedPage({
        page: historyPage,
        snapshotRef: bound ? displaySnapshot : null,
        readPages: (res) => res.data.history.page.pages,
        load: (targetPage) => C.detail(verifiedSelected, detailQuery, targetPage, signal),
      });
      if (!signal.aborted) {
        historyBound.current = historyScopeKey;
        if (resolvedPage !== historyPage) {
          historySettled.current = { key: JSON.stringify([verifiedSelected, detailQuery, resolvedPage]), response };
          setHistoryPage(resolvedPage);
        }
      }
      return response;
    },
    [historyKey],
    { enabled: activeTab === 'records' && !!verifiedSelected && !!displaySnapshot, keep: verifiedSelected },
  );
  // 清单详情的屏上保留由 lastItem 负责（见下），这里不另设展示保留。
  const detail = useQuery(
    (signal) => C.detail(verifiedSelected, detailQuery, undefined, signal),
    [verifiedSelected, detailQuery],
    { enabled: activeTab !== 'records' && !!verifiedSelected && !!displaySnapshot },
  );
  // 选中条目的活动读取只由当前页签决定：处置历史页签读处置历史，其余页签读清单详情。写入依据、屏上条目的撤下与页面快照只认这一路，
  // 另一路停用后留着的结果不抢占。
  const activeRead = activeTab === 'records' ? history : detail;
  // 选中条目在当前筛选下的读取持有者：活动读取是它的来源，处置弹窗内的重读向它发布；
  // 处置、看历史与跳转的按钮和处置弹窗都从它取条目与写票（item，只认这次读取），弹窗关了重开也接着用最新发布、拒绝事实与刷新失败标记。
  const basis = useWriteBasis(command.ledger, activeRead.result);
  const item = basis.current && basis.current.data.item;
  // 屏上的条目（shownItem）：同一条目切页签、换票重读而活动读取还在途时，接着显示它最近一次读回的条目，只作展示，
  // 这期间依赖条目的动作按 itemBusy 禁用；换条目或活动读取失败就撤下。
  const lastItem = React.useRef(null);
  if (item) lastItem.current = item;
  else if (lastItem.current && (lastItem.current.item_ref !== verifiedSelected || activeRead.error))
    lastItem.current = null;
  const shownItem = item || lastItem.current;
  const itemBusy = listBusy || !item;
  function choose(ref) {
    setSelected(ref);
    setHistoryPage(1);
    if (ref) setCandidateBatch(undefined);
  }
  function select(ref) {
    unlockSidebar();
    choose(ref);
  }
  function selectTab(key) {
    if (key !== activeTab) unlockSidebar();
    setTab(key);
  }
  function turnHistory(page) {
    unlockSidebar();
    setHistoryPage(page);
  }
  function selectAnalysisBatch(batch) {
    if (batch !== analysisBatch || candidateBatch !== undefined) unlockSidebar();
    setAnalysisBatch(batch);
    setCandidateBatch(undefined);
  }
  function selectCandidateBatch(batch) {
    unlockSidebar();
    setCandidateBatch(batch);
  }
  // 最新列表响应到达后，若当前选中项未通过新快照在界核验（不在本页且后端未确认 in_scope），在 effect 中清选；
  // 严禁在 render 期直接 setState，也不因列表刷新暂空强行关闭已打开的处置弹窗（弹窗自持打开时的条目快照）。
  React.useEffect(() => {
    if (selected && data && !verifiedSelected) choose(null);
  }, [selected, data, verifiedSelected]);
  function change(patch, paging = false) {
    unlockSidebar();
    const next = { ...q, ...patch, page: paging ? patch.page : 1 };
    delete next.snapshot_ref;
    if (paging) next.snapshot_ref = snapshot;
    setQuery(C.scope(next));
    if (!paging) {
      choose(null);
      setDialog(null);
    }
    refresh();
  }
  function openHandling() {
    command.clearRejection();
    if (!item) return;
    setDialog({ itemRef: item.item_ref, scope: durableScope(q) });
  }
  function reload() {
    command.clearRejection();
    setQuery((prev) => {
      const next = { ...prev, page: 1 };
      delete next.snapshot_ref;
      return next;
    });
    historyHandover.current = true;
    refresh();
  }
  // 交付这张已确收的处置回执：清掉已确认结果、关窗，并在值班台留下处置结果提示。
  function deliverSaved() {
    const saved = command.finish();
    setDialog(null);
    setNotice(receiptText(saved));
  }
  // 处置确收后按这次回执重读第 1 页（丢掉旧读快照）：读回成功自动交付；读回进行中处置窗锁住关闭；
  // 读回失败时窗口保持已确认的结果与「刷新保存结果」（只重读不重提交），被别的读取取代同样等用户再刷新，用户这时关窗经 dismiss 补交一次。
  const settlement = useWriteSettlement(command.saved ? command.saved.receipt.receipt_ref : null, {
    read: () => {
      const next = { ...q, page: 1 };
      delete next.snapshot_ref;
      setQuery(next);
      historyHandover.current = true;
      return list.reloadAndWait((signal) => readList(next, signal));
    },
    onSettled: deliverSaved,
  });
  function closeHandling() {
    if (command.saved) settlement.dismiss(deliverSaved);
    else setDialog(null);
  }
  function category(k) {
    command.clearRejection();
    change({ category: k });
    setAnalysisBatch(null);
    setCandidateBatch(undefined);
    setComparisonState({ context: {}, caption: null });
    setTab(k === 'candidate' ? 'compare' : 'items');
  }
  function showAnalysis(k) {
    category(k);
    setTab('analysis');
  }
  // 当前生效的比较批次只有这一条规则：用户在方案对比里选过（含清除）就用它；否则交期类别沿用正式分析批次，没有再用条目的来源批次。
  // 候选比较面板按它读取、提示与高亮，页面快照把它拼进方案对比条件；快照只在下面的落定时刻发布，那时屏上的列表与条目就是已落定的。
  const comparisonBatchRef =
    candidateBatch !== undefined
      ? candidateBatch
      : q.category === 'delivery'
        ? officialAnalysisBatch || (shownItem && shownItem.source.batch_ref) || null
        : null;
  const pageContext = {
    scope: durableScope(q),
    tab,
    ...(verifiedSelected ? { item_ref: verifiedSelected, history_page: historyPage } : {}),
    ...(analysisBatch ? { analysis_batch_ref: analysisBatch } : {}),
    ...(Object.keys(comparisonState.context).length
      ? { comparison: { ...comparisonState.context, ...(comparisonBatchRef ? { batch_ref: comparisonBatchRef } : {}) } }
      : {}),
  };
  // 页面快照只发布已落定的状态：列表读完，选中条目时它的活动读取（清单详情或处置历史）也读完并拿到条目。
  // 跳转带出的返回链接用最近一次落定的状态，翻页、换条目在途或读取失败时的草稿条件不混进返回链；首读落定前回到准入时的状态。
  const settled =
    !!data && !list.loading && !list.error && !activeRead.loading && !activeRead.error && (!verifiedSelected || !!item);
  const settledContext = React.useRef(entryContext);
  if (settled) settledContext.current = pageContext;
  function openTarget(n, current) {
    const context = { ...n.context, return_to: { view: 'dashboard', context: current } };
    if (n.view === 'batches' && context.batch_ref) context.entity_ref = context.batch_ref;
    const locateBoard =
      (n.view === 'gantt' && Boolean(context.selected_task_ref || context.selected_batch_ref)) ||
      (n.view === 'fieldgantt' && Boolean(context.task_ref));
    if (locateBoard) onNavigate(n.view, context, { locateBoard: true });
    else onNavigate(n.view, context);
  }
  function navigate(n, origin) {
    try {
      setNavError(null);
      const label = P.navigationTarget(n),
        current = settledContext.current;
      if (!n.enabled) {
        C.check(
          origin && origin === item && origin.item_ref === verifiedSelected && origin.navigation.includes(n),
          '这条记录的来源和详情对不上，页面没有跳转。请刷新后重试。',
        );
        setNavigationConfirmation({ navigation: n, item: origin, current, label });
      } else openTarget(n, current);
    } catch (error) {
      setNavError(error);
    }
  }
  function confirmNavigation() {
    try {
      openTarget(navigationConfirmation.navigation, navigationConfirmation.current);
      setNavigationConfirmation(null);
    } catch (error) {
      setNavError(error);
    }
  }
  WorkbenchPageContext.useSnapshot(pageContext, settled);
  const comparing = !external && activeTab === 'compare',
    showingAnalysis = !external && activeTab === 'analysis';
  const plan =
    !list.loading &&
    !list.error &&
    !comparing &&
    (showingAnalysis ? analysisData && analysisData.plan : data && data.plan);
  const caption = comparing
    ? !list.loading && !list.error
      ? comparisonState.caption
      : null
    : plan && plan.kind === 'official' && plan.is_current_official === true
      ? {
          reference: plan.plan_ref,
          label: '正式计划',
          name: plan.display_name,
          status: '当前正式',
          ...(Number.isSafeInteger(plan.version) && plan.version > 0 ? { version: '正式 v' + plan.version } : {}),
        }
      : null;
  WorkbenchCaption.useCaption(caption);
  return (
    <div
      className="plana dashboard-live"
      data-dashboard-workspace
      data-ready={!!data}
      data-analysis-ready={!!analysisData && !list.loading}
      aria-busy={list.loading}
    >
      <h2 className="wb-page-title">值班台</h2>
      <header className="dy-page-toolbar">
        <div className="dy-tools">
          <Button
            icon="refresh-cw"
            aria-label="刷新值班台"
            busy={list.loading}
            disabled={command.busy}
            onClick={reload}
          >
            刷新
          </Button>
        </div>
        {displayData && (
          <span className="dy-page-updated">
            更新于 {WorkbenchFormat.dateTime(displayData.as_of, { seconds: true, fractions: true })}
          </span>
        )}
      </header>
      <details className="dy-page-evidence">
        <summary>页面详情</summary>
        {displayData && (
          <div className="dy-page-evidence-body">
            <dl className="dy-page-facts">
              <div>
                <dt>资料来源</dt>
                <dd>正式计划、报工记录、资源班表、齐套记录、外协登记</dd>
              </div>
              {displayData.categories.delivery.due_evaluation_count !== undefined && (
                <div>
                  <dt>交期统计</dt>
                  <dd>
                    {WorkbenchTerms.delivery_coverage({
                      ...displayData.categories.delivery,
                      known_due_count: displayData.categories.delivery.assessed_count,
                      unknown_due_count: displayData.categories.delivery.unknown_count,
                    })}
                  </dd>
                </div>
              )}
            </dl>
            {displayData.plan && <WorkbenchReference entries={{ 正式计划编号: displayData.plan.plan_ref }} />}
          </div>
        )}
      </details>

      {notice && (
        <div className="dy-note success" role="status" data-saved-notice>
          {notice}
          <Button icon="x" aria-label="关闭处置结果提示" onClick={() => setNotice(null)} />
        </div>
      )}
      <P.Overview
        data={displayData}
        analysis={analysisData}
        loading={list.loading}
        error={list.error}
        analysisLoading={analysisRead.loading}
        analysisError={analysisRead.error}
        onCategory={category}
        onAnalysis={showAnalysis}
      />
      <WorkbenchError error={analysisRead.error} fallback="影响分析读取失败，请刷新后重试。" />
      <div className="dy-work">
        <P.Rail data={displayData} category={q.category} onCategory={category} />
        <div className="dy-main">
          <div className="dy-section-head">
            <h3>{C.categories[q.category]}</h3>
            {currentSummary && q.category !== 'candidate' && <P.CategoryState summary={currentSummary} />}
            <label className="dy-category-picker">
              异常类别
              <select aria-label="异常类别" value={q.category} onChange={(event) => category(event.target.value)}>
                {Object.entries(C.categories).map(([key, label]) => (
                  <option key={key} value={key}>
                    {label}
                  </option>
                ))}
              </select>
            </label>
          </div>
          <div className="dy-tabs" role="tablist" aria-label="问题详情视图">
            {Object.entries(activeTabs).map(([key, label], index) => (
              <button
                type="button"
                key={key}
                id={'dy-tab-' + key}
                role="tab"
                className="dy-tab"
                aria-controls="dy-content"
                aria-selected={activeTab === key}
                tabIndex={activeTab === key ? 0 : -1}
                onClick={() => selectTab(key)}
                onKeyDown={(e) => {
                  if (e.altKey || e.ctrlKey || e.metaKey) return;
                  let next;
                  if (e.key === 'ArrowRight') next = (index + 1) % tabKeys.length;
                  if (e.key === 'ArrowLeft') next = (index + tabKeys.length - 1) % tabKeys.length;
                  if (e.key === 'Home') next = 0;
                  if (e.key === 'End') next = tabKeys.length - 1;
                  if (next !== undefined) {
                    e.preventDefault();
                    selectTab(tabKeys[next]);
                    document.getElementById('dy-tab-' + tabKeys[next]).focus();
                  }
                }}
              >
                {label}
              </button>
            ))}
          </div>
          <div className="dy-panel" role="tabpanel" id="dy-content" aria-labelledby={'dy-tab-' + activeTab}>
            <ErrorBox error={list.error || navError} />
            {list.error && (
              <Button icon="refresh-cw" onClick={reload}>
                刷新当前筛选
              </Button>
            )}
            {list.loading && !displayData && <EmptyState kind="loading" title="正在读取风险、资源与候选方案列表" />}
            {external && <P.ExternalRegistration summary={currentSummary} busy={listBusy} navigate={navigate} />}
            {displayData && (
              <>
                <P.Gaps
                  categories={displayData.categories}
                  selected={q.category}
                  analysis={showingAnalysis ? analysisData : null}
                />
                {external && <P.ExternalHandlingState summary={currentSummary} />}
              </>
            )}
            {activeTab === 'items' && (
              <div className={shownItem ? 'wb-detail-layout dy-detail-layout' : ''}>
                <div>
                  <P.Filters query={q} busy={list.loading} onChange={change} />
                  {displayData && (
                    <P.List
                      data={displayData}
                      selected={verifiedSelected}
                      busy={listBusy}
                      onSelect={select}
                      query={q}
                      onClear={() => change({ query: '', status: 'all' })}
                    />
                  )}
                  <P.Pager
                    page={displayData ? displayData.page : { number: q.page, size: q.size }}
                    busy={listBusy}
                    onPage={(page) => change({ page }, true)}
                    onSize={(size) => change({ size })}
                  />
                  <ErrorBox error={detail.error} />
                  {detail.loading && !shownItem && <EmptyState kind="loading" title="正在读取这条记录的详情" />}
                </div>
                {shownItem && (
                  <P.Detail
                    item={shownItem}
                    busy={itemBusy}
                    onClose={() => select(null)}
                    onHandle={openHandling}
                    onHistory={() => selectTab('records')}
                    navigate={navigate}
                  />
                )}
              </div>
            )}
            {!external && tab === 'analysis' && (
              <>
                {analysisRead.loading && <p role="status">正在读取同一正式计划的分析依据。</p>}
                {analysisRead.error && (
                  <Button icon="refresh-cw" onClick={reload}>
                    刷新分析
                  </Button>
                )}
                {/* 顶部汇总（P.Gaps）已列出概览分析的读取说明，各分区只补列自己新增的说明；列表读取进行中顶部汇总不显示，分区照常列出。 */}
                {displayData && displayData.analysis && (
                  <DashboardAnalysisPanels.Workspace
                    key={(displayData.plan ? displayData.plan.plan_ref : 'no-plan') + q.category}
                    data={displayData}
                    snapshotRef={displaySnapshot}
                    category={q.category}
                    disabled={listBusy}
                    selected={officialAnalysisBatch}
                    onSelect={selectAnalysisBatch}
                    onCompare={() => {
                      setCandidateBatch(undefined);
                      selectTab('compare');
                    }}
                    navigate={navigate}
                    ownedIssues={analysisData ? analysisData.issues : []}
                  />
                )}
              </>
            )}
            {!external &&
              tab === 'compare' &&
              (['candidate', 'delivery', 'all'].includes(q.category) ? (
                <>
                  <DashboardCandidates
                    key={q.category}
                    catalog={
                      displayData ? displayData.candidate_catalog : { state: 'unavailable', runs: [], issues: [] }
                    }
                    initialContext={comparisonState.context}
                    onState={onComparisonState}
                    selectedBatch={candidateBatch || null}
                    onSelectBatch={selectCandidateBatch}
                    disabled={listBusy}
                    issueBatchRef={comparisonBatchRef}
                  />
                  {displayData && <P.Candidates data={displayData} busy={listBusy} navigate={navigate} />}
                </>
              ) : (
                <section aria-label="本问题候选状态">
                  <h3>这个问题还没有单独的候选方案</h3>
                  <Button icon="git-compare-arrows" onClick={() => category('candidate')}>
                    查看现有候选方案
                  </Button>
                </section>
              ))}
            {/* 历史条目下拉是可选的条目：只给这次列表读取的行（重读期间下拉禁用、只留当前选中项），不沿用上一份快照的选项。 */}
            {activeTab === 'records' && (
              <DashboardHistory
                read={history}
                item={shownItem}
                selected={selected}
                rows={data ? data.items : []}
                busy={listBusy}
                onPage={turnHistory}
                onSelect={select}
                onHandle={openHandling}
              />
            )}
          </div>
        </div>
      </div>
      {dialog && (
        <DashboardHandling
          key={dialog.itemRef}
          basis={basis}
          scope={dialog.scope}
          command={command}
          onClose={closeHandling}
          settlement={settlement}
        />
      )}
      {navigationConfirmation && (
        <P.NavigationConfirmation
          entry={navigationConfirmation}
          error={navError}
          onClose={() => setNavigationConfirmation(null)}
          onConfirm={confirmNavigation}
        />
      )}
    </div>
  );
}

function WorkbenchDashboardWorkspace({ initialContext, onNavigate }) {
  let start;
  try {
    const { analysis_batch_ref, comparison, ...base } = initialContext;
    C.check(analysis_batch_ref === undefined || ref48(analysis_batch_ref));
    // 方案对比条件里的 batch_ref 归值班台的比较批次，其余键是候选比较面板自己的选择。
    const { batch_ref: entryBatch, ...comparisonChoice } = DashboardCandidateComparisonAPI.context(
      comparison === undefined ? {} : comparison,
    );
    start = {
      ...S.context(base),
      analysisBatch: analysis_batch_ref || null,
      candidateBatch: comparison === undefined ? undefined : entryBatch || null,
      comparison: comparisonChoice,
    };
    start.q = durableScope(start.q);
  } catch (error) {
    return (
      <div className="plana dashboard-live">
        <h2 className="wb-page-title">值班台</h2>
        <ErrorBox error={error} />
      </div>
    );
  }
  return <Content key={JSON.stringify(start)} start={start} entryContext={initialContext} onNavigate={onNavigate} />;
}

const DashboardWorkspace = WorkbenchDashboardWorkspace;

export { WorkbenchDashboardWorkspace, DashboardWorkspace, Content };
export default WorkbenchDashboardWorkspace;
