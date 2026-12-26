import ArrangementExecutor from './ArrangementExecutor.js';
import C from './DashboardContract.js';
import DashboardEvidence from './DashboardEvidence.jsx';
import { Pager as BasePager, Button, EmptyState, ErrorBox, Issues, MetricValue, Modal } from './ResourceControls.jsx';
import { object } from './shared/contract/kit.js';
import React from './shared/runtime/react.js';
import { DelayDiagnosisPanel } from './WorkbenchDelayDiagnosis.jsx';
import WorkbenchDetailPanel from './WorkbenchDetailPanel.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import T from './WorkbenchTerms.js';

// 跳转标签与侧栏视图标题保持同名（web/routes/workbench/navigation_metadata.py VIEW_TITLES）；外协收发在侧栏「现场」组里。
const navigationLabels = {
  gantt: '计划甘特',
  fieldgantt: '现场实际甘特',
  batches: '批次管理',
  analysis: '选择排产方案',
  field: '现场记录',
  run: '执行排产',
  outsourcing: '外协收发',
  process: '基础资料',
};

function navigationTarget(n) {
  C.check(
    object(n) && Object.hasOwn(navigationLabels, n.view) && object(n.context) && typeof n.enabled === 'boolean',
    '这条记录的跳转目标无效，请刷新后重试。',
  );
  C.check(
    n.enabled || (typeof n.reason === 'string' && n.reason.trim().length > 0),
    '这条记录暂时打不开，请刷新后重试。',
  );
  return navigationLabels[n.view];
}

const value = (v) =>
  v === null || v === undefined || v === '' ? '未填写' : typeof v === 'boolean' ? (v ? '是' : '否') : String(v);
const dateOnly = (v) => (v === null || v === undefined || v === '' ? '未填写' : WorkbenchFormat.date(v));
const isCalendarLimitIssue = (issue) => issue.code === 'calendar_range_limit' || issue.code === 'calendar_fact_limit';

function Risk({ risk }) {
  return (
    <span
      className={
        'dy-badge ' +
        (risk.code === 'due_not_applicable'
          ? 'neutral'
          : risk.active === true
            ? 'danger'
            : risk.active === false
              ? 'success'
              : 'warning')
      }
    >
      {risk.code === 'due_not_applicable'
        ? '交期风险不适用'
        : risk.active === true
          ? '风险仍在'
          : risk.active === false
            ? '当前无风险'
            : '风险未知'}
    </span>
  );
}
function Status({ handling }) {
  return (
    <span
      className={
        'dy-badge ' +
        { new: 'neutral', following: 'info', awaiting_verification: 'warning', closed: 'success' }[handling.status]
      }
    >
      {C.statuses[handling.status]}
    </span>
  );
}

function CategoryState({ summary }) {
  if (!summary) return <span>未读取</span>;
  return (
    <>
      <span>
        {summary.state === 'not_applicable'
          ? '未指定交期，交期风险不适用'
          : C.states[summary.state] +
            (summary.risk_count === null ? ' · 总风险未知' : ' · ' + summary.risk_count + ' 项风险')}
      </span>
      {summary.risk_count === null && summary.known_risk_count > 0 && (
        <small>已确认 {summary.known_risk_count} 项风险</small>
      )}
    </>
  );
}

const overviewScopes = {
  delivery: '当前正式计划',
  pressure: '当前正式计划',
  actual: '当前正式计划',
  external: '当前正式计划 · 已登记外协单',
  downtime: '当前正式计划',
  material: '全部未结案批次',
  pending: '全部未结案批次',
};

function Overview({
  data,
  analysis,
  loading = false,
  error = null,
  analysisLoading = false,
  analysisError = null,
  onCategory,
  onAnalysis,
}) {
  return (
    <div className="dy-metrics" role="region" aria-label="风险概览" aria-busy={loading || analysisLoading}>
      {(loading || analysisLoading) && (
        <span className="wb-visually-hidden" role="status">
          正在读取风险概览
        </span>
      )}
      {['delivery', 'pressure', 'actual', 'external', 'downtime', 'material', 'pending'].map((k) => {
        if (k === 'pressure' || k === 'pending') {
          const p = analysis && analysis[k === 'pressure' ? 'pressure' : 'pending'];
          const pending = !p && (loading || analysisLoading),
            failure = !p && (error || analysisError);
          const pressureUnavailable = k === 'pressure' && p && p.state === 'unavailable';
          return (
            <button
              type="button"
              className="dy-metric"
              key={k}
              aria-busy={pending && !failure}
              onClick={() => onAnalysis(k === 'pressure' ? 'delivery' : 'material')}
            >
              <span>{k === 'pressure' ? '资源压力' : '待排批次'}</span>
              <strong>
                <MetricValue pending={pending} error={failure}>
                  {!p ? '未读取' : p.count === null ? '未知' : p.count}
                </MetricValue>
              </strong>
              <small data-overview-scope={k}>{overviewScopes[k]}</small>
              <small>
                {k === 'pressure' ? (pressureUnavailable ? '暂无法计算' : '单日最高占用率 ≥ 90%') : '全部待排批次'}
              </small>
              {p &&
                k === 'pressure' &&
                !pressureUnavailable &&
                (p.unknown_resources > 0 || p.zero_capacity_resources > 0) && (
                  <small>
                    {[
                      p.unknown_resources > 0 &&
                        (analysis.issues.some(isCalendarLimitIssue) ? '班表未读取 ' : '未配班表 ') +
                          p.unknown_resources +
                          ' 项',
                      p.zero_capacity_resources > 0 && '可用工时为 0（' + p.zero_capacity_resources + ' 项）',
                    ]
                      .filter(Boolean)
                      .join(' · ')}
                  </small>
                )}
            </button>
          );
        }
        const s = data && data.categories[k],
          pending = !s && loading,
          failure = !s && error;
        return (
          <button
            type="button"
            className="dy-metric"
            key={k}
            aria-busy={pending && !failure}
            onClick={() => onCategory(k)}
          >
            <span>{C.categories[k]}</span>
            <strong className={s && s.risk_count > 0 ? 'dy-danger' : 'dy-muted'}>
              <MetricValue pending={pending} error={failure}>
                {!s
                  ? '未读取'
                  : k === 'delivery' && s.state === 'not_applicable'
                    ? '不适用'
                    : s.risk_count === null
                      ? C.states[s.state] === '已读取'
                        ? '未知'
                        : C.states[s.state]
                      : s.risk_count}
              </MetricValue>
            </strong>
            <small data-overview-scope={k}>{overviewScopes[k]}</small>
            <small>
              <MetricValue pending={pending && !failure} kind="helper">
                {failure
                  ? '请刷新重试'
                  : !s
                    ? '未读取'
                    : k === 'delivery' && s.due_evaluation_count !== undefined
                      ? s.unknown_count > 0
                        ? s.unknown_count + ' 批交付待确认'
                        : ''
                      : k === 'external'
                        ? [
                            s.awaiting_return_count > 0 && '待回厂 ' + s.awaiting_return_count,
                            s.overdue_count > 0 && '超期 ' + s.overdue_count,
                            s.awaiting_confirmation_count > 0 && '待确认 ' + s.awaiting_confirmation_count,
                            s.unregistered_due_count > 0 && '到期未登记 ' + s.unregistered_due_count,
                          ]
                            .filter(Boolean)
                            .join(' · ')
                        : s.risk_count === null
                          ? s.known_risk_count > 0
                            ? '已确认风险 ' + s.known_risk_count + ' 项'
                            : '总风险未评估'
                          : s.closed_count > 0
                            ? '已关闭处置 ' + s.closed_count + ' 项'
                            : ''}
              </MetricValue>
            </small>
          </button>
        );
      })}
    </div>
  );
}

function Rail({ data, category, onCategory }) {
  return (
    <aside className="dy-rail" aria-label="风险类别">
      <h3>需要关注</h3>
      {Object.entries(C.categories).map(([k, label]) => (
        <button
          type="button"
          className="dy-category"
          key={k}
          aria-pressed={category === k}
          onClick={() => onCategory(k)}
        >
          <b>{label}</b>
          <small>
            {k === 'all' ? (
              ''
            ) : k === 'candidate' ? (
              data ? (
                C.states[data.candidate_catalog.state]
              ) : (
                '未读取'
              )
            ) : (
              <CategoryState summary={data && data.categories[k]} />
            )}
          </small>
        </button>
      ))}
    </aside>
  );
}

function Filters({ query, busy, onChange }) {
  const [draft, setDraft] = React.useState(query.query);
  React.useEffect(() => setDraft(query.query), [query.query]);
  return (
    <form
      className="dy-filters"
      onSubmit={(e) => {
        e.preventDefault();
        onChange({ query: draft });
      }}
    >
      <label className="dy-search">
        条目搜索
        <input
          type="search"
          aria-label="搜索条目、责任人、行动或备注"
          value={draft}
          maxLength={200}
          onChange={(e) => setDraft(e.target.value)}
        />
      </label>
      <label>
        处置状态
        <select aria-label="处置状态" value={query.status} onChange={(e) => onChange({ status: e.target.value })}>
          <option value="all">全部状态</option>
          <option value="open">未关闭</option>
          {Object.entries(C.statuses).map(([k, label]) => (
            <option value={k} key={k}>
              {label}
            </option>
          ))}
        </select>
      </label>
      <label>
        排序
        <select aria-label="排序" value={query.sort} onChange={(e) => onChange({ sort: e.target.value })}>
          {[
            ['subject', '涉及记录'],
            ['category', '风险类别'],
            ['status', '处置状态'],
            ['deadline', '责任期限'],
          ].map(([k, label]) => (
            <option key={k} value={k}>
              {label}
            </option>
          ))}
        </select>
      </label>
      <Button
        reasonDisplay="inline"
        icon="chevron-down"
        className={'btn dy-sort-' + query.direction}
        aria-label={query.direction === 'asc' ? '改为降序' : '改为升序'}
        onClick={() => onChange({ direction: query.direction === 'asc' ? 'desc' : 'asc' })}
      />
      <Button reasonDisplay="inline" type="submit" icon="search" aria-label="执行条目搜索" busy={busy} />
      <Button
        reasonDisplay="inline"
        icon="x"
        aria-label="清除条目筛选"
        onClick={() => {
          setDraft('');
          onChange({ query: '', status: 'all' });
        }}
      />
    </form>
  );
}

function Pager({ page, busy, onPage, onSize, label = '清单' }) {
  return (
    <BasePager
      page={page}
      sizes={[10, 20, 50, 100]
        .concat([page.size])
        .filter((v, i, a) => a.indexOf(v) === i)
        .sort((a, b) => a - b)}
      busy={busy}
      onPage={onPage}
      onSize={onSize}
      label={label}
      sizeLabel="每页条数"
      unit="项"
    />
  );
}

// busy：列表正在重读（屏上是上一次读回的清单），这期间不能点开条目。
function List({ data, selected, busy, onSelect, query, onClear }) {
  const filtered = !!query && (query.query !== '' || query.status !== 'all');
  if (!data.items.length)
    return (
      <EmptyState
        kind={filtered ? 'filtered' : 'empty'}
        title={data.page.total === 0 ? '当前筛选没有条目。' : '当前页没有条目。'}
        action={
          filtered ? (
            <Button reasonDisplay="inline" icon="x" onClick={onClear}>
              清除筛选并查看处置清单
            </Button>
          ) : null
        }
      />
    );
  return (
    <div className="wb-table-frame dy-scroll" data-sticky-head data-sticky-actions aria-busy={busy}>
      <table className="wb-table dy-table">
        <caption className="wb-sr-only">值班台风险与处置清单</caption>
        <thead>
          <tr>
            <th scope="col" className="wb-col-key">
              涉及记录 / 类别
            </th>
            <th scope="col">风险说明</th>
            <th scope="col">处置状态</th>
            <th scope="col">责任人 / 期限</th>
            <th scope="col" className="wb-col-actions">
              操作
            </th>
          </tr>
        </thead>
        <tbody>
          {data.items.map((row) => (
            <tr
              key={row.item_ref}
              data-item-ref={row.item_ref}
              data-category={row.category}
              data-selected={selected === row.item_ref}
            >
              <td className="wb-col-key">
                <b>{row.subject}</b>
                <div className="dy-muted">{C.categories[row.category]}</div>
              </td>
              <td>
                <Risk risk={row.risk} />
                <div>{row.risk.message}</div>
              </td>
              <td>
                <Status handling={row.handling} />
                <div className="dy-muted">历史 {row.handling.history_count} 条</div>
              </td>
              <td>
                {value(row.handling.owner)}
                <div className={row.handling.deadline_overdue ? 'dy-danger' : 'dy-muted'}>
                  {dateOnly(row.handling.deadline)}
                  {row.handling.deadline_overdue ? ' · 处置超期' : ''}
                </div>
              </td>
              <td className="wb-col-actions">
                <Button
                  reasonDisplay="inline"
                  className="mini"
                  icon="search"
                  aria-label={'查看 ' + row.subject + ' ' + C.categories[row.category]}
                  disabled={busy}
                  onClick={() => onSelect(row.item_ref)}
                >
                  详情
                </Button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function groupEvaluationGaps(items) {
  const groups = new Map();
  items.forEach((gap) => {
    const reason = JSON.stringify([gap.code, gap.message]);
    if (!groups.has(reason)) groups.set(reason, { message: gap.message, items: [] });
    groups.get(reason).items.push(gap);
  });
  return Array.from(groups);
}

function renderGapReasonGroups(items, label, operations) {
  return groupEvaluationGaps(items).map(([reason, group]) => (
    <div key={reason} className="dy-gap-group">
      <p className="dy-gap-reason">{group.message}</p>
      <div className="dy-gap-table-scroll" tabIndex={0} role="region" aria-label={label + '问题明细'}>
        <table className="dy-gap-table">
          <thead>
            <tr>
              {operations ? (
                <>
                  <th scope="col">工序编号</th>
                  <th scope="col">工序名称</th>
                </>
              ) : (
                <th scope="col">相关记录</th>
              )}
            </tr>
          </thead>
          <tbody>
            {group.items.map((gap) => (
              <tr key={gap.source_ref} data-gap-source={gap.source_ref}>
                {operations ? (
                  <>
                    <td title={gap.operation.code || undefined}>{gap.operation.code || '—'}</td>
                    <td title={gap.operation.name || undefined}>{gap.operation.name || '—'}</td>
                  </>
                ) : (
                  <td title={gap.subject}>{gap.subject}</td>
                )}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  ));
}

function usePagedDetail({ path, params, initialItems, initialPage, resetKey, onStale }) {
  const [state, setState] = React.useState({
    key: resetKey,
    items: null,
    page: null,
    loading: false,
    error: null,
  });
  const controllerRef = React.useRef(null);
  const seqRef = React.useRef(0);
  const onStaleRef = React.useRef(onStale);
  onStaleRef.current = onStale;

  React.useEffect(() => {
    seqRef.current += 1;
    if (controllerRef.current) {
      controllerRef.current.abort();
      controllerRef.current = null;
    }
    setState((prev) =>
      prev.key === resetKey ? prev : { key: resetKey, items: null, page: null, loading: false, error: null },
    );
    return () => {
      seqRef.current += 1;
      if (controllerRef.current) {
        controllerRef.current.abort();
        controllerRef.current = null;
      }
    };
  }, [resetKey]);

  const active = state.key === resetKey ? state : null;
  const currentPage = active && active.page ? active.page : initialPage;
  const snapshotRef = initialPage.snapshot_ref;

  async function load(nextPage, nextSize) {
    seqRef.current += 1;
    const seq = seqRef.current;
    if (controllerRef.current) controllerRef.current.abort();
    const controller = new AbortController();
    controllerRef.current = controller;
    setState((prev) => ({
      key: resetKey,
      items: prev.key === resetKey ? prev.items : null,
      page: prev.key === resetKey ? prev.page : null,
      loading: true,
      error: null,
    }));
    try {
      const res = await C.read(
        path,
        {
          ...params,
          page: nextPage,
          size: nextSize,
          snapshot_ref: snapshotRef,
        },
        controller.signal,
      );
      if (seq !== seqRef.current || controller.signal.aborted) return;
      setState({
        key: resetKey,
        items: res.data.items,
        page: res.data.page,
        loading: false,
        error: null,
      });
    } catch (err) {
      if (seq !== seqRef.current || controller.signal.aborted) return;
      if (err && err.code === 'snapshot_stale') {
        setState((prev) => (prev.key === resetKey ? { ...prev, loading: false, error: null } : prev));
        onStaleRef.current();
        return;
      }
      setState((prev) => ({
        key: resetKey,
        items: prev.key === resetKey ? prev.items : null,
        page: prev.key === resetKey ? prev.page : null,
        loading: false,
        error: err,
      }));
    }
  }

  return {
    items: active && active.items ? active.items : initialItems,
    page: currentPage,
    canPage: initialPage.pages > 1,
    loading: active ? active.loading : false,
    error: active ? active.error : null,
    onPage: (nextPage) => load(nextPage, currentPage.size),
    onSize: (nextSize) => load(1, nextSize),
  };
}

function PagedGapList({ category, kind, label, operations, initialItems, initialPage, resetKey, busy, onStale }) {
  const params = React.useMemo(() => (kind ? { category, kind } : { category }), [category, kind]);
  const paged = usePagedDetail({
    path: '/api/workbench/v1/dashboard/gaps',
    params,
    initialItems,
    initialPage,
    resetKey,
    onStale,
  });
  return (
    <>
      <ErrorBox error={paged.error} />
      {renderGapReasonGroups(paged.items, label, operations)}
      {paged.canPage && (
        <Pager
          page={paged.page}
          busy={busy || paged.loading}
          onPage={paged.onPage}
          onSize={paged.onSize}
          label={label + '缺口'}
        />
      )}
    </>
  );
}

function Gaps({ categories, selected, analysis, busy, onStale }) {
  const rows = Object.entries(categories).filter(([key]) => selected === 'all' || key === selected),
    seen = new Set(),
    issues = [];
  let count = 0;
  const include = (issue) => {
    count += 1;
    const key = JSON.stringify(issue);
    if (!seen.has(key)) {
      seen.add(key);
      issues.push(issue);
    }
  };
  // The analysis already carries the plan, execution, downtime and pressure sources.
  // This panel owns those notices; category-specific evidence below still keeps its own records.
  rows.forEach(([key, summary]) => {
    const analysisSource =
      analysis &&
      (['delivery', 'actual', 'downtime'].includes(key) ||
        (key === 'material' && selected === 'material' && analysis.pending.state === 'unavailable'));
    if (!analysisSource) summary.issues.forEach(include);
  });
  if (analysis) {
    analysis.issues.forEach(include);
    if (selected === 'material') analysis.pending.issues.forEach(include);
  }
  return (
    <>
      <Issues issues={issues} />
      {count > issues.length && (
        <details className="dy-evidence">
          <summary>查看各来源读取状态</summary>
          <dl className="dy-facts">
            {rows
              .filter(([, summary]) => summary.issues.length)
              .map(([key, summary]) => (
                <div key={key}>
                  <dt>{C.categories[key]}</dt>
                  <dd>
                    <CategoryState summary={summary} />
                  </dd>
                </div>
              ))}
          </dl>
        </details>
      )}
      {rows.map(([key, summary]) => {
        if (key === 'external') {
          const gapGroups = summary.evaluation_gap_groups;
          if (!gapGroups.length) return null;
          const heading = gapGroups.map((group) => group.label + ' ' + group.count + ' ' + group.unit).join(' · ');
          return (
            <details key={key} className="dy-evidence dy-gap-evidence">
              <summary>
                {C.categories[key]}暂无法评估 · {heading}
              </summary>
              {gapGroups.map((group) => (
                <section key={group.kind} data-gap-kind={group.kind}>
                  <h4>
                    {group.label} · {group.count} {group.unit}
                  </h4>
                  <PagedGapList
                    category="external"
                    kind={group.kind}
                    label={group.label}
                    operations={group.kind === 'completed_unregistered'}
                    initialItems={summary.evaluation_gaps.filter((gap) => gap.kind === group.kind)}
                    initialPage={group.page}
                    resetKey={summary}
                    busy={busy}
                    onStale={onStale}
                  />
                </section>
              ))}
            </details>
          );
        }
        const gapPage = summary.evaluation_gap_page;
        if (!gapPage.total) return null;
        return (
          <details key={key} className="dy-evidence dy-gap-evidence">
            <summary>
              {C.categories[key]}暂无法评估 · {gapPage.total} 项
            </summary>
            <PagedGapList
              category={key}
              kind={null}
              label={C.categories[key]}
              operations={false}
              initialItems={summary.evaluation_gaps}
              initialPage={gapPage}
              resetKey={summary}
              busy={busy}
              onStale={onStale}
            />
          </details>
        );
      })}
    </>
  );
}

function Facts({ handling }) {
  return (
    <dl className="dy-facts">
      {['status', ...C.fields].map((k) => (
        <div key={k}>
          <dt>{C.labels[k]}</dt>
          <dd>
            {k === 'status'
              ? C.statuses[handling.status]
              : k === 'completed_at'
                ? WorkbenchFormat.dateTime(handling[k])
                : k === 'deadline'
                  ? dateOnly(handling[k])
                  : value(handling[k])}
          </dd>
        </div>
      ))}
    </dl>
  );
}

function Evidence({ source }) {
  return <DashboardEvidence.Evidence source={source} />;
}

// busy：列表正在重读，或这条条目换票重读还没读回（屏上是上一次读回的条目），处置、看历史与跳转等读回后再做；关闭照常可用。
function Detail({ item, busy, onHandle, onHistory, navigate, onClose }) {
  return (
    <WorkbenchDetailPanel
      title="风险条目详情"
      subtitle={item.subject + ' · ' + C.categories[item.category]}
      detailKey={item.item_ref}
      onClose={onClose}
    >
      <section className="dy-detail" aria-label="条目详情" data-detail-ref={item.item_ref} aria-busy={busy}>
        <div className="dy-heading">
          <div className="dy-tools">
            <Risk risk={item.risk} />
            <Status handling={item.handling} />
          </div>
        </div>
        <p>{item.risk.message}</p>
        <Facts handling={item.handling} />
        {item.category === 'delivery' && item.delay_diagnosis && (
          <DelayDiagnosisPanel
            diagnosis={item.delay_diagnosis}
            onNavigateTarget={(target) => navigate(target, item)}
            disabled={busy}
          />
        )}
        <Evidence source={item.source} />
        <div className="dy-tools">
          <Button
            reasonDisplay="inline"
            icon={item.handling.status === 'closed' ? 'refresh-cw' : 'square-pen'}
            disabled={busy}
            onClick={onHandle}
          >
            {item.handling.status === 'closed' ? '重新打开处置' : '登记处置'}
          </Button>
          <Button reasonDisplay="inline" icon="history" disabled={busy} onClick={onHistory}>
            查看处置历史
          </Button>
          {item.navigation.map((n, i) => (
            <Button reasonDisplay="inline" key={i} icon="arrow-right" disabled={busy} onClick={() => navigate(n, item)}>
              {navigationLabels[n.view]}
            </Button>
          ))}
        </div>
      </section>
    </WorkbenchDetailPanel>
  );
}

function NavigationConfirmation({ entry, error, onClose, onConfirm }) {
  const { item, navigation, label } = entry;
  return (
    <Modal
      title="这条记录暂时打不开"
      icon="circle-alert"
      onClose={onClose}
      footer={
        <>
          <Button reasonDisplay="inline" icon="x" onClick={onClose}>
            取消
          </Button>
          <Button reasonDisplay="inline" icon="arrow-right" onClick={onConfirm}>
            打开{label}概览
          </Button>
        </>
      }
    >
      <div className="modal-b scroll dy-wrap">
        <h3>
          {item.subject} · {C.categories[item.category]}
        </h3>
        <p role="status">{navigation.reason}</p>
        {item.source_state !== 'current' && <div className="dy-context">该记录已不在当前正式计划或当前范围内。</div>}
        <Evidence source={item.source} />
        <ErrorBox error={error} />
      </div>
    </Modal>
  );
}

function Candidates({ data, busy, navigate }) {
  const c = data.candidate_catalog;
  return (
    <section aria-label="候选方案列表">
      <div className="dy-heading">
        <h3>候选方案列表</h3>
        <div className="dy-tools">
          <Button
            reasonDisplay="inline"
            icon="history"
            disabled={busy}
            onClick={() => navigate({ view: 'analysis', context: { source: 'run_history' }, enabled: true })}
          >
            排产记录
          </Button>
          <Button
            reasonDisplay="inline"
            icon="play"
            disabled={busy}
            onClick={() => navigate({ view: 'run', context: {}, enabled: true })}
          >
            {navigationLabels.run}
          </Button>
        </div>
      </div>
      <Issues issues={c.issues} />
      {c.state === 'unavailable' ? (
        <EmptyState kind="empty" title="候选方案列表暂时无法读取。" hint="请点页面顶部的「刷新」按钮重试。" />
      ) : !c.runs.length ? (
        <EmptyState kind="empty" title="还没有排产记录。" />
      ) : (
        <>
          <div className="wb-table-frame dy-scroll" data-sticky-head>
            <table className="wb-table">
              <caption className="wb-sr-only">候选方案排产记录</caption>
              <thead>
                <tr>
                  <th scope="col">排产提交时间</th>
                  <th scope="col">计算状态</th>
                  <th scope="col">候选数量</th>
                  <th scope="col">范围</th>
                  <th scope="col">操作</th>
                </tr>
              </thead>
              <tbody>
                {c.runs.map((r) => (
                  <tr key={r.run_ref} data-run-ref={r.run_ref}>
                    <td>{WorkbenchFormat.dateTime(r.accepted_at)}</td>
                    <td>{T.run_status(r.state)}</td>
                    <td>{r.candidate_count}</td>
                    <td>{r.scope_summary ? value(r.scope_summary.batch_count) + ' 个批次' : '范围未知'}</td>
                    <td>
                      <Button
                        reasonDisplay="inline"
                        icon="arrow-right"
                        disabled={busy}
                        onClick={() => navigate({ view: 'analysis', context: { run_ref: r.run_ref }, enabled: true })}
                      >
                        查看候选
                      </Button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="dy-pager">
            排产记录 {c.page.total} 次 · 当前显示 {c.runs.length} 次
            {c.page.has_more ? ' · 还有更多，请点「排产记录」查看' : ''}
          </div>
        </>
      )}
    </section>
  );
}

// 外协登记在独立的「外协收发」页办理；值班台展示已登记外协单汇总与当前正式计划到期未登记可跳转待办，来源待核对与已完工未见单归下方缺口区展示。
// 到期待办的外协供应商是当前正式计划冻结的 supplier_label，经 ArrangementExecutor 展示。
function dueOperationLabel(row) {
  return ['工序 ' + row.seq, row.piece_id !== null ? '分件 ' + row.piece_id : null, row.op_type_name, row.op_code]
    .filter(Boolean)
    .join(' · ');
}

const EMPTY_DUE_PAGE = { number: 1, size: 20, total: 0, pages: 1 };
const EMPTY_PARAMS = {};

function ExternalRegistration({ summary, busy, navigate, onStale }) {
  const totalCount = summary ? summary.unregistered_due_count : 0;
  const due = usePagedDetail({
    path: '/api/workbench/v1/dashboard/external/unregistered-due',
    params: EMPTY_PARAMS,
    initialItems: summary ? summary.unregistered_due_items : [],
    initialPage: summary ? summary.unregistered_due_page : EMPTY_DUE_PAGE,
    resetKey: summary,
    onStale,
  });
  return (
    <section aria-label="外协汇总">
      {summary && (
        <>
          <dl className="dy-facts">
            {[
              ['receipt_count', '全部登记'],
              ['current_receipt_count', '有效外协单'],
              ['awaiting_return_count', '待回厂'],
              ['overdue_count', '超期未回'],
              ['returned_count', '已回厂'],
              ['awaiting_confirmation_count', '待确认'],
            ].map(([k, label]) => (
              <div key={k}>
                <dt>{label}</dt>
                <dd data-external-count={k}>{summary[k]}</dd>
              </div>
            ))}
          </dl>
          <div className="dy-context">
            已确认风险 {summary.known_risk_count} 项
            {summary.unregistered_due_count > 0 ? ' · 到期未登记 ' + summary.unregistered_due_count + ' 道' : ''}
            {summary.risk_count === null ? ' · 总风险未知' : ''}
          </div>
        </>
      )}
      <Button
        reasonDisplay="inline"
        icon="arrow-right"
        disabled={busy}
        onClick={() => navigate({ view: 'outsourcing', context: {}, enabled: true })}
      >
        去{navigationLabels.outsourcing}
      </Button>
      {totalCount > 0 && (
        <div className="dy-external-due" data-external-due-group>
          <h4>到期未见发出登记 · {totalCount} 道</h4>
          <p className="dy-muted">
            以下外协工序在当前正式计划中已到计划开工时间，但尚未登记外协发出；请前往外协收发新增登记。
          </p>
          <ErrorBox error={due.error} />
          <div className="wb-table-frame dy-scroll" data-sticky-head data-sticky-actions aria-busy={due.loading}>
            <table className="wb-table">
              <caption className="wb-sr-only">到期未见发出登记外协工序</caption>
              <thead>
                <tr>
                  <th scope="col" className="wb-col-key">
                    批次 / 工序
                  </th>
                  <th scope="col">{ArrangementExecutor.terms.supplier}</th>
                  <th scope="col">计划开工</th>
                  <th scope="col">状态</th>
                  <th scope="col" className="wb-col-actions">
                    操作
                  </th>
                </tr>
              </thead>
              <tbody>
                {due.items.map((row) => {
                  const operationLabel = dueOperationLabel(row);
                  return (
                    <tr key={row.operation_ref} data-unregistered-due={row.operation_ref}>
                      <td className="wb-col-key">
                        <b>{row.batch_code}</b>
                        <div className="dy-muted">{operationLabel}</div>
                      </td>
                      <td>{ArrangementExecutor.supplierName(row.supplier_label)}</td>
                      <td>{WorkbenchFormat.dateTime(row.planned_start, { seconds: true })}</td>
                      <td>
                        <span className={'dy-badge ' + (row.overdue_end ? 'danger' : 'warning')}>
                          {row.overdue_end ? '已过计划完工' : '已到计划开工'}
                        </span>
                      </td>
                      <td className="wb-col-actions">
                        <Button
                          reasonDisplay="inline"
                          className="mini"
                          icon="arrow-right"
                          aria-label={'去新增登记 ' + row.batch_code + ' ' + operationLabel}
                          disabled={busy || due.loading}
                          onClick={() =>
                            navigate({
                              view: 'outsourcing',
                              context: { batch_ref: row.batch_ref, operation_ref: row.operation_ref },
                              enabled: true,
                            })
                          }
                        >
                          去新增登记
                        </Button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          {due.canPage && (
            <Pager
              page={due.page}
              busy={busy || due.loading}
              onPage={due.onPage}
              onSize={due.onSize}
              label="到期未见发出登记"
            />
          )}
        </div>
      )}
    </section>
  );
}

function ExternalHandlingState({ summary }) {
  return (
    <section aria-label="外协风险处置">
      <h3>外协风险处置</h3>
      <div className="dy-context">
        已登记处置 {summary.handling_count} 项 · 已关闭处置 {summary.closed_count} 项
      </div>
    </section>
  );
}

const DashboardPanels = {
  Overview,
  Rail,
  Filters,
  Pager,
  List,
  Gaps,
  Facts,
  Evidence,
  Detail,
  NavigationConfirmation,
  navigationTarget,
  Candidates,
  Risk,
  Status,
  CategoryState,
  value,
  isCalendarLimitIssue,
  ExternalRegistration,
  ExternalHandlingState,
};

export {
  DashboardPanels,
  Overview,
  Rail,
  Filters,
  Pager,
  List,
  Gaps,
  Facts,
  Evidence,
  Detail,
  NavigationConfirmation,
  navigationTarget,
  Candidates,
  Risk,
  Status,
  CategoryState,
  value,
  isCalendarLimitIssue,
  ExternalRegistration,
  ExternalHandlingState,
};
export default DashboardPanels;
