import React from './shared/runtime/react.js';
import C from './DashboardContract.js';
import S from './DashboardSession.js';
import P from './DashboardPanels.jsx';
import { Button, ErrorBox, EmptyState } from './ResourceControls.jsx';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import WorkbenchCaption from './WorkbenchCaption.jsx';
import { WorkbenchReference, WorkbenchError } from './WorkbenchReferences.jsx';
import OutsourcingWorkspace from './OutsourcingWorkspace.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import DashboardAnalysisPanels from './DashboardAnalysisPanels.jsx';
import DashboardCandidates from './DashboardCandidates.jsx';
import DashboardHistory from './DashboardHistory.jsx';
import DashboardHandling from './DashboardHandling.jsx';
import DashboardCandidateComparisonAPI from './DashboardCandidateComparisonAPI.js';
import { ref48 } from './shared/contract/kit.js';
import { useQuery } from './shared/session/query.js';
import { readPagedPage } from './shared/session/paged-read.js';
import { useWriteBasis } from './shared/session/write-basis.js';

function durableScope(query) { const result = { ...query }; delete result.snapshot_ref; return result; }

function Content({ start, onNavigate }) {
  const command = S.useCommand();
  const [q, setQuery] = React.useState(start.q), [tab, setTab] = React.useState(start.tab), [selected, setSelected] = React.useState(start.selected);
  const [historyPage, setHistoryPage] = React.useState(start.historyPage), [revision, refresh] = React.useReducer(n => n + 1, 0);
  const [dialog, setDialog] = React.useState(null), [navError, setNavError] = React.useState(null);
  const [navigationConfirmation, setNavigationConfirmation] = React.useState(null);
  const [outsourcing, setOutsourcing] = React.useState(null), [registrationChanged, setRegistrationChanged] = React.useState(false);
  const [analysisBatch, setAnalysisBatch] = React.useState(start.analysisBatch);
  const [candidateBatch, setCandidateBatch] = React.useState(() => start.hasComparison ? (start.comparison.batch_ref || null) : undefined);
  const [comparisonState, setComparisonState] = React.useState({ context: start.comparison, caption: null });
  const onComparisonState = React.useCallback(value => setComparisonState(previous => C.equal(previous, value) ? previous : value), []);
  // 用 ref 跟踪最新选中项与定位批次但不进入列表读取依赖：点选不重拉列表，自然列表刷新时附带 check_item_ref / check_batch_ref 由后端权威结算。
  const selectedRef = React.useRef(selected), analysisBatchRef = React.useRef(analysisBatch);
  selectedRef.current = selected; analysisBatchRef.current = analysisBatch;
  const listSettled = React.useRef(null), historySettled = React.useRef(null), historyBound = React.useRef(null);
  const listKey = JSON.stringify([q, revision]);
  const list = useQuery(async signal => {
    if (listSettled.current && listSettled.current.key === listKey) {
      const hit = listSettled.current.response;
      listSettled.current = null;
      return hit;
    }
    const { response, page: resolvedPage } = await readPagedPage({
      page: q.page,
      snapshotRef: q.snapshot_ref,
      load: (targetPage, snapshotRef) => {
        const nextQ = { ...durableScope(q), page: targetPage, ...(snapshotRef ? { snapshot_ref: snapshotRef } : {}) };
        return C.list(nextQ, signal, selectedRef.current, undefined, analysisBatchRef.current);
      }
    });
    if (!signal.aborted && resolvedPage !== q.page) {
      const nextQ = { ...durableScope(q), page: resolvedPage };
      listSettled.current = { key: JSON.stringify([nextQ, revision]), response };
      setQuery(nextQ);
    }
    return response;
  }, [listKey], { keep: q.category });
  const result = list.result, data = result && result.data, snapshot = result && result.meta.snapshot_ref;
  const displayResult = list.shown, displayData = displayResult && displayResult.data;
  const verifiedSelected = selected && data && (
    data.items.some(row => row.item_ref === selected)
    || Boolean(data.checked_item && data.checked_item.item_ref === selected && data.checked_item.in_scope)
  ) ? selected : null;
  const batchOutOfPlan = Boolean(
    analysisBatch && data && data.checked_batch
    && data.checked_batch.batch_ref === analysisBatch
    && !data.checked_batch.in_plan
  );
  const officialAnalysisBatch = batchOutOfPlan ? null : analysisBatch;
  const analysisData = data && data.analysis;
  const analysisRead = { loading: list.loading, error: data && data.analysis_error };
  const detailQuery = React.useMemo(() => ({ ...q, snapshot_ref: snapshot }), [q, snapshot]);
  const external = q.category === 'external';
  const currentSummary = data && q.category !== 'all' && data.categories[q.category];
  const historyScopeKey = verifiedSelected && snapshot ? verifiedSelected + ':' + snapshot : null;
  const historyKey = JSON.stringify([verifiedSelected, detailQuery, historyPage]);
  const history = useQuery(async signal => {
    if (historySettled.current && historySettled.current.key === historyKey) {
      const hit = historySettled.current.response;
      historySettled.current = null;
      return hit;
    }
    const bound = historyScopeKey !== null && historyBound.current === historyScopeKey;
    const { response, page: resolvedPage } = await readPagedPage({
      page: historyPage,
      snapshotRef: bound ? snapshot : null,
      readPages: res => res.data.history.page.pages,
      load: targetPage => C.detail(verifiedSelected, detailQuery, targetPage, signal)
    });
    if (!signal.aborted) {
      historyBound.current = historyScopeKey;
      if (resolvedPage !== historyPage) {
        historySettled.current = { key: JSON.stringify([verifiedSelected, detailQuery, resolvedPage]), response };
        setHistoryPage(resolvedPage);
      }
    }
    return response;
  }, [historyKey], { enabled: tab === 'records' && !!verifiedSelected && !!snapshot, keep: verifiedSelected });
  const detail = useQuery(signal => C.detail(verifiedSelected, detailQuery, undefined, signal), [verifiedSelected, detailQuery], { enabled: tab !== 'records' && !!verifiedSelected && !!snapshot && !history.result });
  // 选中条目在当前筛选下的读取持有者：清单详情与处置历史是它的来源，处置弹窗内的重读向它发布；
  // 清单详情、处置历史页的当前状态与按钮、处置弹窗都从它取条目与写票，弹窗关了重开也接着用最新发布、拒绝事实与刷新失败标记。
  const basis = useWriteBasis(command.ledger, history.result || detail.result);
  const item = basis.current && basis.current.data.item;
  const handlingOpen = Boolean(dialog && (command.saved || dialog.itemRef));
  function choose(ref) { setSelected(ref); setHistoryPage(1); if (ref) setCandidateBatch(undefined); }
  // 最新列表响应到达后，若当前选中项未通过新快照在界核验（不在本页且后端未确认 in_scope），在 effect 中清选；
  // 严禁在 render 期直接 setState，也不因列表刷新暂空强行关闭已打开的处置弹窗（弹窗自持打开时的条目快照）。
  React.useEffect(() => {
    if (selected && data && !verifiedSelected) choose(null);
  }, [selected, data, verifiedSelected]);
  function change(patch, paging = false) {
    const next = { ...q, ...patch, page: paging ? patch.page : 1 }; delete next.snapshot_ref;
    if (paging) next.snapshot_ref = snapshot;
    setQuery(C.scope(next)); if (!paging) { choose(null); setDialog(null); } refresh();
  }
  function openHandling() {
    command.clearRejection();
    if (!item && !command.saved) return;
    setDialog({ itemRef: item ? item.item_ref : null, scope: durableScope(q) });
  }
  function reload() {
    command.clearRejection();
    setQuery(prev => { const next = { ...prev, page: 1 }; delete next.snapshot_ref; return next; });
    setHistoryPage(1); setRegistrationChanged(false); refresh();
  }
  function category(k) { command.clearRejection(); change({ category: k }); setAnalysisBatch(null); setCandidateBatch(undefined); setComparisonState({ context: {}, caption: null }); setTab(k === 'candidate' ? 'compare' : 'items'); }
  function showAnalysis(k) { category(k); setTab('analysis'); }
  function readContext() {
    return {
      scope: durableScope(q), tab,
      ...(verifiedSelected ? { item_ref: verifiedSelected, history_page: historyPage } : {}), ...(analysisBatch ? { analysis_batch_ref: analysisBatch } : {}),
      ...(Object.keys(comparisonState.context).length ? { comparison: comparisonState.context } : {})
    };
  }
  function openTarget(n, current) {
    const context = { ...n.context, return_to: { view: 'dashboard', context: current } };
    if (n.view === 'outsourcing') { setOutsourcing(context); return; }
    if (n.view === 'batches' && context.batch_ref) context.entity_ref = context.batch_ref;
    onNavigate(n.view, context);
  }
  function navigate(n, origin) {
    try {
      setNavError(null);
      const label = P.navigationTarget(n), current = readContext();
      if (!n.enabled) {
        C.check(origin && origin === item && origin.item_ref === verifiedSelected && origin.navigation.includes(n), '这条记录的来源和详情对不上，页面没有跳转。请刷新后重试。');
        setNavigationConfirmation({ navigation: n, item: origin, current, label });
      } else openTarget(n, current);
    } catch (error) { setNavError(error); }
  }
  function confirmNavigation() {
    try {
      openTarget(navigationConfirmation.navigation, navigationConfirmation.current);
      setNavigationConfirmation(null);
    } catch (error) { setNavError(error); }
  }
  function complete() {
    setDialog(null);
    reload();
  }
  function finish() { if (command.finish()) complete(); }
  const activeTabs = external ? { items: '处置清单', records: '处置历史' } : S.tabs;
  const activeTab = Object.prototype.hasOwnProperty.call(activeTabs, tab) ? tab : 'items', tabKeys = Object.keys(activeTabs);
  WorkbenchPageContext.useSnapshot(readContext(), !!data && !list.loading && !list.error && !detail.error);
  const comparing = !external && activeTab === 'compare', showingAnalysis = !external && activeTab === 'analysis';
  const plan = !list.loading && !list.error && !outsourcing && !comparing && (showingAnalysis ? analysisData && analysisData.plan : data && data.plan);
  const caption = comparing ? !list.loading && !list.error && !outsourcing ? comparisonState.caption : null : plan && plan.kind === 'official' && plan.is_current_official === true ? {
    reference: plan.plan_ref, label: '正式计划', name: plan.display_name, status: '当前正式',
    ...(Number.isSafeInteger(plan.version) && plan.version > 0 ? { version: '正式 v' + plan.version } : {})
  } : null;
  WorkbenchCaption.useCaption(caption);
  if (outsourcing) return <div className="plana dashboard-live" data-dashboard-outsourcing data-return-item={outsourcing.return_to.context.item_ref}>
    <header className="dy-heading"><h2>外协物流登记</h2><Button icon="arrow-left" onClick={async () => { if (await WorkbenchGuards.confirmLeave()) setOutsourcing(null); }}>返回值班台条目</Button></header>
    <div className="dy-note">外协物流登记概览</div><WorkbenchReference entries={{ '登记编号': outsourcing.outsourcing_ref }} />
    <OutsourcingWorkspace outsourcingRef={outsourcing.outsourcing_ref} onUpdated={() => setRegistrationChanged(true)} />
  </div>;
  return <div className="plana dashboard-live" data-dashboard-workspace data-ready={!!data} data-analysis-ready={!!analysisData && !list.loading} aria-busy={list.loading}>
    <h2 className="wb-page-title">值班台</h2><header className="dy-page-toolbar"><div className="dy-tools"><Button icon="refresh-cw" aria-label="刷新值班台" busy={list.loading} disabled={command.busy} onClick={reload}>刷新</Button>
      {command.saved && <Button icon="history" onClick={openHandling}>查看已确认的结果</Button>}</div>
      {data && <span className="dy-page-updated">更新于 {WorkbenchFormat.dateTime(data.as_of, { seconds: true, fractions: true })}</span>}</header>
    <details className="dy-page-evidence"><summary>页面详情</summary>{data && <div className="dy-page-evidence-body"><dl className="dy-page-facts">
      <div><dt>资料来源</dt><dd>正式计划、报工记录、资源班表、齐套记录、外协登记</dd></div>
      {data.categories.delivery.due_evaluation_count !== undefined && <div><dt>交期统计</dt><dd>{WorkbenchTerms.delivery_coverage({ ...data.categories.delivery, known_due_count: data.categories.delivery.assessed_count, unknown_due_count: data.categories.delivery.unknown_count })}</dd></div>}
    </dl>{data.plan && <WorkbenchReference entries={{ '正式计划编号': data.plan.plan_ref }} />}</div>}</details>

    {registrationChanged && <div className="dy-note warning" role="status">外协物流登记已更新。当前仍显示离开前的筛选和条目，请点「刷新值班台」更新风险与处置。</div>}
    {!dialog && command.saved && <div className="dy-note success">上次处置结果已确认，点「完成」后更新风险与处置。</div>}
    <P.Overview data={data} analysis={analysisData} loading={list.loading} error={list.error}
      analysisLoading={analysisRead.loading} analysisError={analysisRead.error} onCategory={category} onAnalysis={showAnalysis} /><WorkbenchError error={analysisRead.error} fallback="影响分析读取失败，请刷新后重试。" />
    <div className="dy-work"><P.Rail data={data} category={q.category} onCategory={category} /><div className="dy-main">
      <div className="dy-section-head"><h3>{C.categories[q.category]}</h3>{currentSummary && q.category !== 'candidate' && <P.CategoryState summary={currentSummary} />}
        <label className="dy-category-picker">异常类别<select aria-label="异常类别" value={q.category} onChange={event => category(event.target.value)}>
          {Object.entries(C.categories).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select></label></div>
      <div className="dy-tabs" role="tablist" aria-label="问题详情视图">{Object.entries(activeTabs).map(([key, label], index) => <button type="button" key={key} id={'dy-tab-' + key} role="tab" className="dy-tab" aria-controls="dy-content" aria-selected={activeTab === key} tabIndex={activeTab === key ? 0 : -1}
        onClick={() => setTab(key)} onKeyDown={e => {
          if (e.altKey || e.ctrlKey || e.metaKey) return; let next; if (e.key === 'ArrowRight') next = (index + 1) % tabKeys.length; if (e.key === 'ArrowLeft') next = (index + tabKeys.length - 1) % tabKeys.length;
          if (e.key === 'Home') next = 0; if (e.key === 'End') next = tabKeys.length - 1; if (next !== undefined) { e.preventDefault(); setTab(tabKeys[next]); document.getElementById('dy-tab-' + tabKeys[next]).focus(); }
        }}>{label}</button>)}</div>
      <div className="dy-panel" role="tabpanel" id="dy-content" aria-labelledby={'dy-tab-' + activeTab}>
        <ErrorBox error={list.error || navError} />{list.error && <Button icon="refresh-cw" onClick={reload}>刷新当前筛选</Button>}{list.loading && <EmptyState kind="loading" title="正在读取风险、资源与候选方案列表" />}
        {external && <P.ExternalRegistration summary={currentSummary} onUpdated={reload} />}
        {data && <><P.Gaps categories={data.categories} selected={q.category} analysis={showingAnalysis ? analysisData : null} />
          {external && <P.ExternalHandlingState summary={currentSummary} />}</>}
        {activeTab === 'items' && <div className={item ? 'wb-detail-layout dy-detail-layout' : ''}><div><P.Filters query={q} busy={list.loading} onChange={change} />{data && <P.List data={data} selected={verifiedSelected} onSelect={choose} query={q} onClear={() => change({ query: '', status: 'all' })} />}
          <P.Pager page={data ? data.page : { number: q.page, size: q.size }} busy={list.loading || !data} onPage={page => change({ page }, true)} onSize={size => change({ size })} />
          <ErrorBox error={detail.error} />{detail.loading && <EmptyState kind="loading" title="正在读取这条记录的详情" />}
        </div>{item && <P.Detail item={item} onClose={() => choose(null)} onHandle={openHandling} onHistory={() => setTab('records')} navigate={navigate} />}</div>}
        {!external && tab === 'analysis' && <>
          {analysisRead.loading && <p role="status">正在读取同一正式计划的分析依据。</p>}
          {analysisRead.error && <Button icon="refresh-cw" onClick={reload}>刷新分析</Button>}
          {/* 顶部汇总（P.Gaps）已列出概览分析的读取说明，各分区只补列自己新增的说明；列表读取进行中顶部汇总不显示，分区照常列出。 */}
          {displayData && displayData.analysis && <DashboardAnalysisPanels.Workspace key={(displayData.plan ? displayData.plan.plan_ref : 'no-plan') + q.category}
            data={displayData} snapshotRef={displayResult && displayResult.meta ? displayResult.meta.snapshot_ref : null} category={q.category} selected={officialAnalysisBatch} onSelect={batch => { setAnalysisBatch(batch); setCandidateBatch(undefined); }} onCompare={() => { setCandidateBatch(undefined); setTab('compare'); }}
            navigate={navigate} ownedIssues={analysisData ? analysisData.issues : []} />}
        </>}
        {!external && tab === 'compare' && (['candidate', 'delivery', 'all'].includes(q.category) ? <>
          <DashboardCandidates key={q.category} catalog={displayData ? displayData.candidate_catalog : { state: 'unavailable', runs: [], issues: [] }} initialContext={comparisonState.context} onState={onComparisonState}
            selectedBatch={candidateBatch || null} onSelectBatch={setCandidateBatch}
            issueBatchRef={candidateBatch !== undefined ? candidateBatch : (q.category === 'delivery' ? officialAnalysisBatch || item && item.source.batch_ref || null : null)} />
          {displayData && <P.Candidates data={displayData} navigate={navigate} />}
        </> : <section aria-label="本问题候选状态"><h3>这个问题还没有单独的候选方案</h3>
          <Button icon="git-compare-arrows" onClick={() => category('candidate')}>查看现有候选方案</Button></section>)}
        {activeTab === 'records' && <DashboardHistory read={history} item={item} selected={selected} rows={data ? data.items : []} busy={list.loading || !data} onPage={setHistoryPage} onSelect={choose} onHandle={openHandling} />}
      </div></div></div>
    {handlingOpen && <DashboardHandling key={dialog.itemRef || command.saved.receipt.receipt_ref} basis={basis} scope={dialog.scope} command={command} onClose={() => setDialog(null)} onFinish={finish} />}
    {navigationConfirmation && <P.NavigationConfirmation entry={navigationConfirmation} error={navError}
      onClose={() => setNavigationConfirmation(null)} onConfirm={confirmNavigation} />}
  </div>;
}

function WorkbenchDashboardWorkspace({ initialContext, onNavigate }) {
  let start; try {
    const { analysis_batch_ref, comparison, ...base } = initialContext;
    C.check(analysis_batch_ref === undefined || ref48(analysis_batch_ref));
    start = {
      ...S.context(base), analysisBatch: analysis_batch_ref || null,
      hasComparison: comparison !== undefined,
      comparison: DashboardCandidateComparisonAPI.context(comparison === undefined ? {} : comparison)
    };
    start.q = durableScope(start.q);
  } catch (error) { return <div className="plana dashboard-live"><h2 className="wb-page-title">值班台</h2><ErrorBox error={error} /></div>; }
  return <Content key={JSON.stringify(start)} start={start} onNavigate={onNavigate} />;
}

const DashboardWorkspace = WorkbenchDashboardWorkspace;

export { WorkbenchDashboardWorkspace, DashboardWorkspace, Content };
export default WorkbenchDashboardWorkspace;
