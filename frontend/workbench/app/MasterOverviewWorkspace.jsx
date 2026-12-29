import React from './shared/runtime/react.js';
import C from './MasterOverviewContract.js';
import { Button, ErrorBox, MetricValue } from './ResourceControls.jsx';
import { Table, Tabs, Pager } from './MasterOverviewTable.jsx';
import APSMasterOverviewAPI from './MasterOverviewAPI.js';
import APSWorkbenchTransport from './shared/network/transport.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import MasterOverviewDetail from './MasterOverviewDetail.jsx';
import { ref48, failure, nonempty } from './shared/contract/kit.js';
import { useQuery } from './shared/session/query.js';
import { useAsyncAction } from './shared/session/async-action.js';
import { watchUserInterrupt } from './shared/ui/user-interrupt.js';

// 键集、定位与恢复浏览的互斥已由 WorkbenchNavigation.admit 按受控导航声明准入，这里核对取值。
function readContext(context) {
  const empty = { scope: C.scope({}), page: 1, selected: null, section: 'issues', detailPage: 1 };
  // 侧栏直接进入时 main.jsx 传空对象，按“无定位”处理。
  if (!Object.keys(context).length) return empty;
  if (context.read_view === undefined) {
    if (!ref48(context.entity_ref) || !C.domains.some((row) => row[0] === context.domain))
      throw failure('定位条件缺少资料类别或记录编号，请刷新后重试。');
    return { ...empty, locate: { domain: context.domain, entity_ref: context.entity_ref } };
  }
  const view = context.read_view;
  if (
    !view ||
    typeof view !== 'object' ||
    Array.isArray(view) ||
    Object.keys(view).some((key) => !['scope', 'page', 'selected', 'section', 'detail_page'].includes(key))
  )
    throw failure('上次浏览位置信息异常，请刷新后重试。');
  const scope = C.scope(view.scope);
  if (
    !Number.isSafeInteger(view.page) ||
    view.page < 1 ||
    !Number.isSafeInteger(view.detail_page) ||
    view.detail_page < 1 ||
    !['issues', 'relations', 'fields'].includes(view.section)
  )
    throw failure('上次浏览的页码或页签无效，请刷新后重试。');
  const selected = view.selected;
  if (
    selected !== null &&
    (!selected ||
      typeof selected !== 'object' ||
      Array.isArray(selected) ||
      Object.keys(selected).some((key) => !['domain', 'entity_ref', 'issue_ref'].includes(key)) ||
      !ref48(selected.entity_ref) ||
      !C.domains.some((row) => row[0] === selected.domain) ||
      (selected.issue_ref !== undefined && !nonempty(selected.issue_ref)))
  )
    throw failure('上次查看的资料编号无效，请刷新后重试。');
  return { scope, page: view.page, selected, section: view.section, detailPage: view.detail_page, restored: true };
}
const closedDetail = { view: null, selected: null, section: 'issues', page: 1, captured: null };
// 收起详情（主动关闭与读回后原选中项已不在清单里的被动收起）都在这一页上把详情页签与页码复位到待维护项第 1 页。
const closedAt = (view) => ({ ...closedDetail, view });
const same = (item, target) =>
  (item.entity_ref || item.ref) === target.entity_ref &&
  item.domain === target.domain &&
  (!target.issue_ref || item.issue_ref === target.issue_ref);
function selection(row) {
  return { ...row, entity_ref: row.entity_ref || row.ref };
}
function capturedDetail(view, row, section, page) {
  return row &&
    view.captured &&
    row.domain === view.captured.data.entity.domain &&
    (row.entity_ref || row.ref) === view.captured.data.entity.ref &&
    section === 'issues' &&
    page === 1
    ? view.captured
    : null;
}
// 页头「维护基础资料」的目标页状态。工种要带分类：取当前视图里选中的工种行；没有选中时取当前视图已读回清单给出的默认分类
// （data 只属于当前筛选：换筛选、恢复或搜索读取挂起期间与读取失败时为 null，原地刷新与同一筛选翻页期间是同一筛选的上次结果）。
// 两者都没有时分类未知，返回 null，按钮等清单读回后再可用。
function maintainContext(domain, selected, data) {
  if (domain === 'calendar') {
    const now = new Date();
    return {
      source: 'production',
      kind: 'calendar',
      month: now.getFullYear() + '-' + String(now.getMonth() + 1).padStart(2, '0'),
    };
  }
  if (domain === 'opType') {
    if (selected && selected.domain === 'opType')
      return { source: 'production', kind: 'op_type', category: selected.target.context.category };
    return data ? { source: 'production', kind: 'op_type', category: data.default_op_type_category } : null;
  }
  const byDomain = {
    part: { source: 'production', kind: 'part' },
    route: { source: 'production', kind: 'part' },
    equipment: { source: 'production', kind: 'machine' },
    personnel: { source: 'production', kind: 'operator' },
    material: { source: 'production', kind: 'material' },
    supplier: { source: 'production', kind: 'supplier' },
  };
  return byDomain[domain] || { source: 'production' };
}
// 读回一页清单后，详情选择跟到这一页：恢复浏览用保存的选中项、页签和页码（原项已变更/修复时自然收起）；
// 显式定位打开目标资料；普通首访/筛选不强弹首行抽屉。收起时与主动关闭一样复位页签与页码（closedAt）。
function follow(view, request) {
  const data = view.list.data,
    restore = request.restore,
    focus = data.selected;
  const row = restore
    ? view.restoredRow
    : focus
      ? data.rows.find((item) => item.ref === focus.entity_ref && item.domain === focus.domain)
      : null;
  if (!row) return closedAt(view);
  const section = restore ? restore.section : 'issues';
  const page = restore ? restore.detailPage : 1;
  return { view, selected: selection(row), section, page, captured: capturedDetail(view, row, section, page) };
}
function Statistics({ overview, pending, error, scope, domainsId, onDomain }) {
  const metrics = overview && overview.stats,
    loading = !overview && pending,
    failure = !overview && error;
  return (
    <>
      <div className="wb-metrics mo-metrics" aria-label="总览状态" aria-busy={pending}>
        {[
          ['entities', '资料条数'],
          ['issues', '待维护项'],
          ['affected', '涉及资料'],
          ['relations', '关联数量'],
        ].map(([key, label]) => (
          <div className="wb-metric" key={key} data-tone={key === 'issues' ? 'warn' : undefined}>
            <span className="wb-metric-label">{label}</span>
            <strong className="wb-metric-value">
              <MetricValue pending={loading} error={failure}>
                {metrics ? metrics[key] : '未读取'}
              </MetricValue>
            </strong>
          </div>
        ))}
      </div>
      <div className="wb-metrics mo-domains" aria-label="资料类别数量" aria-busy={pending}>
        {C.domains.map(([id, label], index) => {
          const countId = domainsId + '-' + id;
          return (
            <button
              type="button"
              className="wb-metric mo-domain"
              key={id}
              aria-pressed={scope.domain === id}
              aria-label={'查看资料类别 ' + label}
              aria-describedby={countId + '-count ' + countId + '-helper'}
              onClick={() => onDomain(scope.domain === id ? 'all' : id)}
            >
              <span className="wb-metric-label">{label}</span>
              <strong className="wb-metric-value" id={countId + '-count'}>
                <MetricValue pending={loading} error={failure}>
                  {overview ? overview.domains[index].count : '未读取'}
                </MetricValue>
              </strong>
              <span className="wb-metric-helper" id={countId + '-helper'}>
                <MetricValue pending={loading && !failure} kind="helper">
                  {failure
                    ? '请刷新重试'
                    : overview
                      ? overview.domains[index].attention +
                        ' 条需维护' +
                        (overview.domains[index].unknown ? ' · ' + overview.domains[index].unknown + ' 条未检查' : '')
                      : '未读取'}
                </MetricValue>
              </span>
            </button>
          );
        })}
      </div>
    </>
  );
}
function ListTabs({ scope, metrics, pending, error, onChange }) {
  const count = (key) => (
    <MetricValue pending={!metrics && pending} error={!metrics && error} kind="count">
      {metrics ? metrics[key] : '未读取'}
    </MetricValue>
  );
  return (
    <Tabs
      label="清单类型"
      value={scope.view}
      onChange={onChange}
      values={[
        ['issues', '待维护项', count('issues')],
        ['entities', '资料清单', count('entities')],
      ]}
    />
  );
}
function MasterOverviewWorkspace({ onNavigate, initialContext }) {
  const api = APSMasterOverviewAPI;
  const [initial] = React.useState(() => {
    try {
      return readContext(initialContext);
    } catch (error) {
      return { ...readContext({}), error };
    }
  });
  const [request, setRequest] = React.useState(() => ({
    scope: initial.scope,
    page: initial.page,
    locate: initial.locate,
    restore: initial.restored ? initial : null,
  }));
  const [search, setSearch] = React.useState(initial.scope.query),
    [column, setColumn] = React.useState(null),
    [columnText, setColumnText] = React.useState('');
  const [actionError, setActionError] = React.useState(null);
  const opener = React.useRef(null),
    listRef = React.useRef(null),
    columnOpenerRef = React.useRef(null),
    columnReturnKeyRef = React.useRef(null),
    clearColumnReturnRef = React.useRef(null),
    clearLocateFocusRef = React.useRef(null);
  const exported = useAsyncAction([request]);
  const domainsId = React.useId();
  // 侧栏记住整份浏览位置（read_view：筛选、翻页、选中资料、详情页签与详情页码）：用户主动改这些时解除当前条目的侧栏锁；
  // 「刷新资料」只在它真的挪动了记住的位置时解除。
  const { unlockSidebar } = WorkbenchPageContext.usePageLocate();
  const [detailFocus, setDetailFocus] = React.useState(!!initial.locate);
  // 一次读取得到一页清单（显式定位时随页带回该条详情）。统计是整份快照的统计、与筛选无关，接续读取期间一直显示上一次结果（keep 不变）；
  // 清单在同一筛选翻页时继续显示上一次结果（表格标 aria-busy，行内按钮与翻页在读取期间不可用），换筛选、定位与恢复先清空。导出与翻页只读当前结果。
  const read = useQuery((signal) => readPage(request, signal), [request], { keep: 'master-overview' });
  const view = request.paging ? read.shown : read.result,
    data = view && view.list.data,
    scope = data ? data.scope : request.scope;
  const pending = read.loading,
    readError = read.error,
    latest = read.shown,
    overview = latest && latest.list.data.overview,
    metrics = overview && overview.stats;
  // 详情选择记在它所属的那一页上；新读回的当前结果先按 follow 定下选择再渲染，这一页不在屏幕上时详情收起。
  const [chosen, setChosen] = React.useState(closedDetail);
  const followed = read.result !== null && chosen.view !== read.result ? follow(read.result, request) : null;
  if (followed) setChosen(followed);
  const detailState = followed || (chosen.view === view ? chosen : closedDetail),
    { selected, section, page: detailPage, captured } = detailState;
  const detailRead = useQuery(
    (signal) => api.detail(read.result.list.data.scope, selected, section, detailPage, signal),
    [view, selected && selected.domain, selected && selected.entity_ref, section, detailPage],
    { enabled: Boolean(read.result && selected) && !captured },
  );
  const currentDetail = selected ? captured || detailRead.result : null;
  const effectiveDetailPage = currentDetail ? currentDetail.data.page.number : detailPage;
  const detailPending = Boolean(selected) && !captured && (detailRead.loading || (!read.result && !detailRead.result)),
    currentDetailError = detailRead.error;
  const currentScope = React.useRef(scope);
  currentScope.current = scope;
  function columnFilterButton(key) {
    if (!key || !listRef.current) return null;
    return listRef.current.querySelector(`th[data-column="${key}"] button.wb-column-filter`);
  }
  function cancelColumnReturn() {
    columnReturnKeyRef.current = null;
    if (clearColumnReturnRef.current) {
      clearColumnReturnRef.current();
      clearColumnReturnRef.current = null;
    }
  }
  function armColumnReturn(key) {
    cancelColumnReturn();
    if (!key) return;
    columnReturnKeyRef.current = key;
    clearColumnReturnRef.current = watchUserInterrupt(
      cancelColumnReturn,
      (target) => target === columnFilterButton(columnReturnKeyRef.current),
    );
  }
  function cancelLocateFocus() {
    if (clearLocateFocusRef.current) {
      clearLocateFocusRef.current();
      clearLocateFocusRef.current = null;
    }
  }
  React.useEffect(() => cancelColumnReturn, []);
  React.useEffect(() => {
    if (!detailFocus || !request.locate) {
      cancelLocateFocus();
      return;
    }
    if (readError || (!pending && !selected)) {
      cancelLocateFocus();
      setDetailFocus(false);
      return;
    }
    if (!pending) {
      cancelLocateFocus();
      return;
    }
    cancelLocateFocus();
    clearLocateFocusRef.current = watchUserInterrupt(() => {
      clearLocateFocusRef.current = null;
      setDetailFocus(false);
    });
    return cancelLocateFocus;
  }, [detailFocus, request.locate, !!readError, pending, !!selected]);
  React.useLayoutEffect(() => {
    if (!selected) {
      opener.current = null;
      return;
    }
    if (opener.current && opener.current.isConnected) return;
    opener.current = (listRef.current && listRef.current.querySelector('tr[aria-selected="true"] button.lnk')) || null;
  }, [selected, data]);
  React.useLayoutEffect(() => {
    const key = columnReturnKeyRef.current;
    if (!key) return;
    if (
      readError ||
      document.querySelector('[role="dialog"][aria-modal="true"],[data-wb-table-filter],.wb-control-popup')
    ) {
      cancelColumnReturn();
      return;
    }
    if (pending) return;
    const button = columnFilterButton(key);
    cancelColumnReturn();
    if (button && button.isConnected && !button.disabled && button.getClientRects().length)
      button.focus({ preventScroll: true });
  }, [pending, !!readError, scope.view]);
  async function readPage(next, signal) {
    if (initial.error) throw initial.error;
    const list = next.locate
      ? await api.locate(next.scope, next.locate, signal)
      : await api.list(next.scope, next.page, signal);
    const restored = next.restore && next.restore.selected,
      restoredRow = restored ? list.data.rows.find((item) => same(item, restored)) : null;
    const restoredMissing = Boolean(restored && !restoredRow);
    // 显式定位时后端随这一页清单在同一快照里返回 selected_detail，直接作为详情展示；普通首访按需点击再读。
    const captured = list.data.selected_detail && { data: list.data.selected_detail };
    return { list, restoredRow, restoredMissing, captured };
  }
  // 每次新读取先撤下上一次的提示，并停掉进行中的导出。
  function reread(next) {
    setActionError(null);
    exported.cancel();
    setRequest(next);
  }
  // 「刷新资料」（含读取失败后的重试）回到第 1 页并收起详情：原先不在第 1 页、或详情开着时才改了记住的位置，才解除侧栏锁
  // （关详情时已把详情页签与页码复位到待维护项第 1 页）；已在第 1 页且没有打开详情时原地刷新，保锁。
  const refresh = () => {
    if ((data ? data.page.number : request.page) !== 1 || selected) unlockSidebar();
    cancelColumnReturn();
    cancelLocateFocus();
    setDetailFocus(false);
    reread({ scope: currentScope.current, page: 1 });
  };
  const shownMessage =
    exported.notice ||
    (read.result && read.result.restoredMissing ? '原查看的资料已变更或不在当前筛选范围内，已自动收起详情。' : '');
  WorkbenchPageContext.useSnapshot(
    {
      read_view: {
        scope,
        page: data ? data.page.number : 1,
        selected: selected
          ? {
              domain: selected.domain,
              entity_ref: selected.entity_ref,
              ...(selected.issue_ref ? { issue_ref: selected.issue_ref } : {}),
            }
          : null,
        section,
        detail_page: effectiveDetailPage,
      },
    },
    !!data && !pending && !detailPending && !currentDetailError && (!selected || !!currentDetail),
  );
  function filter(patch, returnColumn = null) {
    unlockSidebar();
    cancelLocateFocus();
    setDetailFocus(false);
    if (returnColumn) armColumnReturn(returnColumn);
    else cancelColumnReturn();
    reread({ scope: C.scope({ ...scope, ...patch }), page: 1 });
    setColumn(null);
  }
  function closeColumnFilter() {
    const target =
      (columnOpenerRef.current && columnOpenerRef.current.isConnected ? columnOpenerRef.current : null) ||
      columnFilterButton(column);
    cancelColumnReturn();
    columnOpenerRef.current = null;
    setColumn(null);
    queueMicrotask(() => {
      if (
        target &&
        target.isConnected &&
        !target.disabled &&
        target.getClientRects().length &&
        !document.querySelector('[role="dialog"][aria-modal="true"]')
      )
        target.focus({ preventScroll: true });
    });
  }
  function select(row, button) {
    unlockSidebar();
    cancelColumnReturn();
    cancelLocateFocus();
    const next = selection(row),
      hit = capturedDetail(view, next, 'issues', 1);
    opener.current = button;
    setDetailFocus(true);
    if (
      !hit &&
      selected &&
      selected.domain === next.domain &&
      selected.entity_ref === next.entity_ref &&
      section === 'issues' &&
      detailPage === 1 &&
      currentDetailError
    )
      detailRead.reload();
    setChosen({ view, selected: next, section: 'issues', page: 1, captured: hit });
  }
  // 详情换到 section 页签的第 page 页：只有真的换了页签或页码才改了记住的位置，才解除侧栏锁。
  function moveDetail(nextSection, nextPage) {
    if (!read.result) return;
    const shownPage = currentDetail ? currentDetail.data.page.number : chosen.page;
    if (chosen.section === nextSection && shownPage === nextPage) return;
    unlockSidebar();
    setChosen({
      view,
      selected: chosen.selected,
      section: nextSection,
      page: nextPage,
      captured: capturedDetail(view, chosen.selected, nextSection, nextPage),
    });
  }
  function clearFilters() {
    setSearch('');
    filter({ domain: 'all', status: 'all', query: '', column_filters: {} });
  }
  function closeDetail() {
    unlockSidebar();
    cancelLocateFocus();
    setDetailFocus(false);
    setChosen(closedAt(view));
    if (!(opener.current && opener.current.isConnected) && listRef.current)
      listRef.current.focus({ preventScroll: true });
  }
  function locate(target) {
    unlockSidebar();
    cancelColumnReturn();
    cancelLocateFocus();
    setDetailFocus(true);
    setSearch('');
    setColumn(null);
    reread({ scope: data.scope, locate: target, page: 1 });
  }
  async function navigate(target) {
    try {
      C.target(target);
      if (target.unavailable_reason) throw failure(target.unavailable_reason);
      await onNavigate(target.view, target.context);
    } catch (failure) {
      setActionError(failure);
    }
  }
  const exportStale = Boolean(read.result && exported.error && exported.error.code === 'snapshot_stale');
  function exportRows() {
    const current = read.result;
    if (!current || exported.busy || exportStale) return;
    setActionError(null);
    return exported.run(async (signal, isCurrent) => {
      const file = await api.export(
        current.list.data.scope,
        current.list.meta.as_of,
        current.list.meta.source_stamp,
        signal,
      );
      if (!isCurrent()) return;
      APSWorkbenchTransport.saveBlob(file.filename, file.blob);
      return WorkbenchTerms.download_started(file.filename) + '（共 ' + file.count + ' 条）。';
    });
  }
  const maintainTarget = maintainContext(scope.domain, selected, data);
  const maintainReason = maintainTarget
    ? ''
    : pending
      ? '正在读取工种分类，请稍候。'
      : '工种列表读取失败，请先刷新资料后再进入维护。';
  const empty = { scope, rows: [] };
  return (
    <section className="plana master-overview" aria-label="资料总览">
      <header className="mo-heading">
        <div>
          <h2 className="wb-page-title">资料总览</h2>
          <p className="wb-page-context">
            {latest
              ? '基础资料 · ' + WorkbenchTerms.data_as_of(WorkbenchFormat.dateTime(latest.list.meta.as_of))
              : '基础资料'}
            <span role="status">
              {pending ? (latest ? ' · 正在更新统计' : ' · 正在读取资料') : readError ? ' · 读取失败' : ''}
            </span>
          </p>
        </div>
        <div className="mo-actions">
          <Button icon="refresh-cw" aria-label="刷新资料" onClick={refresh} />
          <Button
            transfer="export"
            disabled={!read.result}
            busy={exported.busy}
            reason={exportStale ? '资料数据已更新，请先点「刷新资料」后再导出。' : ''}
            onClick={exportRows}
          >
            导出筛选结果
          </Button>
          <Button
            className="btn primary"
            reason={maintainReason}
            onClick={async () => {
              try {
                await onNavigate('process', maintainTarget);
              } catch (failure) {
                setActionError(failure);
              }
            }}
          >
            维护基础资料
          </Button>
        </div>
      </header>
      <Statistics
        overview={overview}
        pending={pending}
        error={readError}
        scope={scope}
        domainsId={domainsId}
        onDomain={(domain) => filter({ domain })}
      />
      <ErrorBox error={readError || actionError || exported.error} />
      {shownMessage && (
        <div className="mo-message" role="status">
          {shownMessage}
        </div>
      )}
      <section className="mo-controls" aria-label="资料清单筛选">
        <ListTabs
          scope={scope}
          metrics={metrics}
          pending={pending}
          error={readError}
          onChange={(view) => filter({ view, status: 'all', column_filters: {} })}
        />
        <form
          className="mo-tools"
          onSubmit={(event) => {
            event.preventDefault();
            filter({ query: search });
          }}
        >
          <label>
            资料类别
            <select
              aria-label="筛选资料类别"
              value={scope.domain}
              onChange={(event) => filter({ domain: event.target.value })}
            >
              <option value="all">全部资料类别</option>
              {C.domains.map(([id, label]) => (
                <option key={id} value={id}>
                  {label}
                </option>
              ))}
            </select>
          </label>
          <label>
            状态
            <select
              aria-label="筛选检查状态"
              value={scope.status}
              onChange={(event) => filter({ status: event.target.value })}
            >
              <option value="all">全部状态</option>
              {Object.entries(C.statuses).map(([id, label]) => (
                <option key={id} value={id}>
                  {label}
                </option>
              ))}
            </select>
          </label>
          <label className="mo-search">
            <input
              type="search"
              aria-label="搜索基础资料"
              placeholder="编号、名称或待维护项"
              value={search}
              maxLength={1000}
              onChange={(event) => setSearch(event.target.value)}
            />
          </label>
          <Button type="submit" icon="search" aria-label="执行基础资料搜索" />
          <label>
            排序
            <select
              aria-label="基础资料排序"
              value={scope.sort}
              onChange={(event) =>
                filter({
                  sort: event.target.value,
                  direction: ['label', 'business_code'].includes(event.target.value) ? 'asc' : 'desc',
                })
              }
            >
              <option value="issue_count">待维护项</option>
              <option value="business_code">编号</option>
              <option value="label">名称</option>
              <option value="relation_count">关联项</option>
            </select>
          </label>
          <Button
            icon="chevron-down"
            className={'btn' + (scope.direction === 'asc' ? ' mo-sort-asc' : '')}
            aria-label={scope.direction === 'asc' ? '切换为降序' : '切换为升序'}
            onClick={() => filter({ direction: scope.direction === 'asc' ? 'desc' : 'asc' })}
          />
          <Button icon="x" aria-label="清除基础资料筛选" onClick={clearFilters} />
        </form>
        {column && (
          <form
            className="mo-filter-band"
            onSubmit={(event) => {
              event.preventDefault();
              const filters = { ...scope.column_filters };
              if (columnText) filters[column] = columnText;
              else delete filters[column];
              filter({ column_filters: filters }, column);
            }}
          >
            <label>
              {C.columns[scope.view].find((row) => row[0] === column)[1]}
              <input
                aria-label="列包含文字"
                autoFocus
                value={columnText}
                maxLength={1000}
                onChange={(event) => setColumnText(event.target.value)}
              />
            </label>
            <Button type="submit" icon="search">
              应用列筛选
            </Button>
            <Button icon="x" aria-label="关闭列筛选" onClick={closeColumnFilter} />
          </form>
        )}
        {Object.keys(scope.column_filters).length > 0 && (
          <p className="mo-muted">已启用 {Object.keys(scope.column_filters).length} 项列筛选</p>
        )}
      </section>
      <div className={selected ? 'mo-workspace wb-detail-layout' : 'mo-workspace'}>
        <div className="mo-list" ref={listRef} tabIndex={-1}>
          <Table
            data={data || empty}
            selected={selected}
            onSelect={select}
            onMaintain={navigate}
            onClear={clearFilters}
            onRetry={refresh}
            loading={pending}
            error={readError}
            onFilter={(key) => {
              cancelColumnReturn();
              columnOpenerRef.current = columnFilterButton(key);
              setColumn(key);
              setColumnText(scope.column_filters[key] === undefined ? '' : scope.column_filters[key]);
            }}
          />
          <Pager
            page={data ? data.page : { number: request.page, size: scope.size }}
            disabled={pending || !read.result}
            onSize={(size) => filter({ size })}
            onPage={(page) => {
              unlockSidebar();
              cancelLocateFocus();
              setDetailFocus(false);
              reread({
                scope: read.result.list.data.scope,
                page,
                paging: true,
              });
            }}
          />
        </div>
        <MasterOverviewDetail
          result={currentDetail}
          selected={selected}
          section={section}
          page={effectiveDetailPage}
          onSection={(value) => moveDetail(value, 1)}
          onPage={(page) => moveDetail(chosen.section, page)}
          onLocate={read.result ? locate : null}
          onMaintain={navigate}
          onBack={closeDetail}
          loading={detailPending}
          error={currentDetailError}
          triggerRef={opener}
          autoFocus={detailFocus}
          onFocused={() => {
            cancelLocateFocus();
            setDetailFocus(false);
          }}
        />
      </div>
    </section>
  );
}
export { MasterOverviewWorkspace };
export default MasterOverviewWorkspace;
