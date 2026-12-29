import React from './shared/runtime/react.js';
import A from './DecisionHistoryAPI.js';
import C, { EmptyState, Pager } from './ResourceControls.jsx';
import F from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchDatePickerModel from './WorkbenchDatePickerModel.js';
import APSWorkbenchTransport from './shared/network/transport.js';
import { useQuery } from './shared/session/query.js';
import { useAsyncAction } from './shared/session/async-action.js';
import { watchUserInterrupt } from './shared/ui/user-interrupt.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import DecisionHistoryChart from './DecisionHistoryChart.jsx';
import DecisionHistoryDetails from './DecisionHistoryDetails.jsx';
import { WorkbenchError } from './WorkbenchReferences.jsx';

const clearEventFilters = { date_from: null, date_to: null, state: 'all', page: 1 };
const OVERLAY_SELECTOR = '[role="dialog"][aria-modal="true"],[data-wb-table-filter],.wb-control-popup';
function ErrorBox({ error }) {
  if (!error) return null;
  return (
    <>
      {error.code === 'snapshot_stale' && <strong>历史记录已更新。</strong>}
      <WorkbenchError error={error} fallback="历史记录读取失败，请重试。" />
    </>
  );
}
function Filters({ query, busy, onApply }) {
  const fields = (value) => ({
    date_from: value.date_from,
    date_to: value.date_to,
    state: value.state,
    order: value.order,
  });
  const [draft, setDraft] = React.useState(() => fields(query)),
    [error, setError] = React.useState(null);
  React.useEffect(() => {
    setDraft(fields(query));
    setError(null);
  }, [query]);
  function set(patch) {
    setDraft((old) => ({ ...old, ...patch }));
    setError(null);
  }
  function apply(event) {
    event.preventDefault();
    try {
      onApply({
        ...query,
        ...draft,
        page: 1,
        condition_page: 1,
        date_from: draft.date_from === '' ? null : draft.date_from,
        date_to: draft.date_to === '' ? null : draft.date_to,
      });
      setError(null);
    } catch (problem) {
      setError(problem);
    }
  }
  return (
    <form className="dh-event-filter" aria-label="历史走势筛选" onSubmit={apply} noValidate>
      <div className="dh-filters">
        <label>
          来源
          <select
            aria-label="历史记录来源"
            value={query.timeline}
            aria-disabled={busy || undefined}
            onChange={(event) => {
              if (busy) return;
              onApply({
                ...query,
                timeline: event.target.value,
                selected_entry_ref: null,
                page: 1,
                condition_page: 1,
              });
            }}
          >
            <option value="run">历次排产</option>
            <option value="official">已采用方案</option>
          </select>
        </label>
        <label>
          起日
          <input
            type="date"
            aria-label="历史发生起日"
            value={draft.date_from === null ? '' : draft.date_from}
            disabled={busy}
            onChange={(event) => set({ date_from: event.target.value })}
          />
        </label>
        <label>
          止日
          <input
            type="date"
            aria-label="历史发生止日"
            value={draft.date_to === null ? '' : draft.date_to}
            disabled={busy}
            onChange={(event) => set({ date_to: event.target.value })}
          />
        </label>
        <label>
          状态
          <select
            aria-label="历史记录状态"
            value={draft.state}
            disabled={busy}
            onChange={(event) => set({ state: event.target.value })}
          >
            {A.states.map((state) => (
              <option key={state} value={state}>
                {A.stateLabel(state)}
              </option>
            ))}
          </select>
        </label>
        <div className="dh-actions">
          <C.Button type="submit" icon="search" disabled={busy}>
            查询
          </C.Button>
          <C.Button
            icon="x"
            aria-label="清除历史日期与状态筛选"
            disabled={busy}
            onClick={() => onApply({ ...query, ...clearEventFilters })}
          />
          <details className="dh-more-filter">
            <summary>{query.order === 'asc' ? '更多 · 从旧到新' : '更多'}</summary>
            <label>
              顺序
              <select
                aria-label="历史时间顺序"
                value={draft.order}
                disabled={busy}
                onChange={(event) => set({ order: event.target.value })}
              >
                <option value="desc">从新到旧</option>
                <option value="asc">从旧到新</option>
              </select>
            </label>
          </details>
        </div>
      </div>
      <ErrorBox error={error} />
    </form>
  );
}
function MetricControls({ query, definitions, metricKey, page, busy, onMetric, onQuery }) {
  const fields = (value) => ({
    range_start: value.range_start,
    range_end: value.range_end,
    resource_window_days: value.resource_window_days,
  });
  const [draft, setDraft] = React.useState(() => fields(query)),
    [error, setError] = React.useState(null);
  React.useEffect(() => {
    setDraft(fields(query));
    setError(null);
  }, [query]);
  const needsWindow = definitions.some((value) => query.metric_keys.includes(value.key) && A.windowMetric(value));
  function apply(event) {
    event.preventDefault();
    try {
      const next = { range_start: null, range_end: null, resource_window_days: draft.resource_window_days };
      if (draft.range_start !== null) {
        const time = WorkbenchDatePickerModel.factoryTime;
        next.range_start = time(draft.range_start);
        next.range_end = time(draft.range_end);
      }
      onQuery({ ...next, condition_page: 1 });
      setError(null);
    } catch (problem) {
      setError(problem);
    }
  }
  return (
    <div className="dh-metric-tools">
      <div className="dh-heading">
        <label className="dh-chart-metric">
          指标{' '}
          <select
            aria-label="历史走势指标"
            value={metricKey}
            aria-disabled={busy || undefined}
            onChange={(event) => {
              if (!busy) onMetric(event.target.value);
            }}
          >
            {query.metric_keys.map((key) => {
              const def = definitions.find((value) => value.key === key);
              return (
                <option key={key} value={key}>
                  {def ? def.label : key}
                </option>
              );
            })}
          </select>
        </label>
        {page && (
          <span className="dh-muted">
            本页 {page.count} 条 · 共 {page.total} 条
          </span>
        )}
        <details className="dh-metric-filter">
          <summary>表格指标 · {query.metric_keys.length} 项</summary>
          <div className="dh-metric-options">
            {definitions.map((definition) => (
              <label key={definition.key}>
                <input
                  type="checkbox"
                  checked={query.metric_keys.includes(definition.key)}
                  disabled={busy || (query.metric_keys.length === 1 && query.metric_keys[0] === definition.key)}
                  onChange={(event) =>
                    onQuery({
                      metric_keys: event.target.checked
                        ? [...query.metric_keys, definition.key]
                        : query.metric_keys.filter((key) => key !== definition.key),
                      condition_page: 1,
                    })
                  }
                />
                {definition.label}
              </label>
            ))}
          </div>
        </details>
      </div>
      {needsWindow && (
        <form className="dh-resource-filter" aria-label="历史资源时间范围" onSubmit={apply} noValidate>
          <div className="dh-window">
            <label>
              统计时段
              <select
                aria-label="资源统计时段方式"
                value={draft.range_start !== null ? 'absolute' : 'fixed_days'}
                disabled={busy}
                onChange={(event) =>
                  setDraft((old) => ({
                    ...old,
                    range_start:
                      event.target.value === 'absolute' ? (query.range_start === null ? '' : query.range_start) : null,
                    range_end:
                      event.target.value === 'absolute' ? (query.range_end === null ? '' : query.range_end) : null,
                  }))
                }
              >
                <option value="fixed_days">各次排产开始后 {draft.resource_window_days} 天</option>
                <option value="absolute">统一统计时段</option>
              </select>
            </label>
            {draft.range_start === null ? (
              <label>
                天数
                <input
                  type="number"
                  aria-label="统计天数"
                  min="1"
                  max="366"
                  step="1"
                  value={draft.resource_window_days}
                  disabled={busy}
                  onChange={(event) =>
                    setDraft((old) => ({ ...old, resource_window_days: Number(event.target.value) }))
                  }
                />
              </label>
            ) : (
              <>
                <label>
                  开始
                  <input
                    type="text"
                    data-picker-type="factory-local"
                    aria-label="统一统计时段开始"
                    value={draft.range_start}
                    disabled={busy}
                    onChange={(event) => setDraft((old) => ({ ...old, range_start: event.target.value }))}
                  />
                </label>
                <label>
                  结束
                  <input
                    type="text"
                    data-picker-type="factory-local"
                    aria-label="统一统计时段结束"
                    value={draft.range_end}
                    disabled={busy}
                    onChange={(event) => setDraft((old) => ({ ...old, range_end: event.target.value }))}
                  />
                </label>
              </>
            )}
            <C.Button type="submit" disabled={busy}>
              应用时间
            </C.Button>
          </div>
          <ErrorBox error={error} />
        </form>
      )}
    </div>
  );
}
function Table({ data, metricKey, selectedEntryRef, onSelect, onReference, busy }) {
  const frame = React.useRef(null),
    definitions = data.filters.metric_keys.map((key) => data.metric_definitions.find((row) => row.key === key));
  const marked = data.trend.points.filter((point) => point.range_changed).map((point) => point.entry_ref);
  function move(event, index) {
    if (busy) return;
    const next =
      event.key === 'ArrowDown' || event.key === 'ArrowRight'
        ? Math.min(index + 1, data.entries.length - 1)
        : event.key === 'ArrowUp' || event.key === 'ArrowLeft'
          ? Math.max(index - 1, 0)
          : event.key === 'Home'
            ? 0
            : event.key === 'End'
              ? data.entries.length - 1
              : null;
    if (next !== null) {
      event.preventDefault();
      const entry = data.entries[next];
      frame.current.querySelector('[data-dh-row-choice="' + entry.entry_ref + '"]').focus();
      onSelect(entry, false);
    }
  }
  return (
    <div
      ref={frame}
      className="dh-history-table wb-table-frame"
      data-sticky-head
      data-sticky-actions
      data-wb-scroll-key="decision-history-table"
      tabIndex={0}
      aria-label="历史数值表滚动区域"
      aria-busy={busy}
    >
      <table className="wb-table" aria-label="历史走势数值表">
        <caption className="wb-visually-hidden">与当前页历史走势图同源的数值</caption>
        <thead>
          <tr>
            <th scope="col" className="wb-col-key">
              发生时间 / 记录
            </th>
            <th scope="col">来源与状态</th>
            <th scope="col">业务范围</th>
            {definitions.map((definition) => (
              <th
                key={definition.key}
                scope="col"
                className="dh-number"
                data-metric-key={definition.key}
                data-active-metric={definition.key === metricKey || undefined}
              >
                {definition.label}
              </th>
            ))}
            <th scope="col" className="wb-col-actions">
              对比
            </th>
          </tr>
        </thead>
        <tbody>
          {data.entries.map((entry, index) => (
            <tr
              key={entry.entry_ref}
              data-history-entry={entry.entry_ref}
              data-selected={entry.entry_ref === selectedEntryRef || undefined}
            >
              <td className="wb-col-key">
                <C.Button
                  className="btn link dh-row-choice"
                  data-wb-print-value
                  data-dh-row-choice={entry.entry_ref}
                  aria-pressed={entry.entry_ref === selectedEntryRef}
                  disabled={busy}
                  tabIndex={
                    entry.entry_ref === selectedEntryRef ||
                    (index === 0 && !data.entries.some((row) => row.entry_ref === selectedEntryRef))
                      ? 0
                      : -1
                  }
                  onKeyDown={(event) => move(event, index)}
                  onClick={() => onSelect(entry, true)}
                >
                  {entry.occurred_at ? F.dateTime(entry.occurred_at) : '时间未记录'}
                  <small>{entry.label}</small>
                </C.Button>
              </td>
              <td>
                {A.sourceLabel(entry)}
                <small>{A.stateLabel(entry.state)}</small>
              </td>
              <td>
                {F.number(entry.scope.batch_count, { digits: 0 })} 批 ·{' '}
                {F.number(entry.scope.operation_count, { digits: 0 })} 道工序
                {marked.includes(entry.entry_ref) && <small className="dh-range-change">统计范围有变化</small>}
              </td>
              {definitions.map((definition) => {
                const metric = entry.metrics[definition.key];
                return (
                  <td
                    key={definition.key}
                    className="dh-number"
                    data-metric-key={definition.key}
                    data-metric-value={metric.value === null ? '' : metric.value}
                    data-value-state={metric.state}
                    title={metric.reason ? metric.reason.message : undefined}
                  >
                    {A.metricText(metric, definition)}
                    {metric.value === null && metric.known_count > 0 && metric.known_subtotal !== null && (
                      <small>
                        已统计部分：{A.numberText(metric.known_subtotal, metric.unit, definition.precision)}
                      </small>
                    )}
                    {metric.unknown_count > 0 && (
                      <small>
                        {metric.unknown_count} {WorkbenchTerms.member_units[metric.member_unit]}待确认
                      </small>
                    )}
                  </td>
                );
              })}
              <td className="wb-col-actions">
                {entry.identity.run_ref ? (
                  <>
                    <C.Button
                      disabled={busy}
                      aria-label={'将 ' + entry.label + ' 设为对比基准'}
                      title={
                        entry.source_kind === 'candidate_adoption' ? '按原排产设为对比基准：' + entry.label : undefined
                      }
                      onClick={() => onReference(entry)}
                    >
                      {data.selection.reference && data.selection.reference.identity.run_ref === entry.identity.run_ref
                        ? '当前对比基准'
                        : '设为对比基准'}
                    </C.Button>
                    {entry.source_kind === 'candidate_adoption' && (
                      <small>
                        按原排产对比
                        {data.selection.reference &&
                        data.selection.reference.identity.run_ref === entry.identity.run_ref
                          ? '：' + data.selection.reference.label
                          : ''}
                      </small>
                    )}
                  </>
                ) : (
                  <span className="dh-muted">试调方案不可作对比基准</span>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
function Export({ result, query, busy: reading, onRefresh }) {
  const [format, setFormat] = React.useState(null),
    [section, setSection] = React.useState('entries');
  const exported = useAsyncAction();
  const stale = Boolean(exported.error && exported.error.code === 'snapshot_stale');
  function cancel() {
    exported.cancel();
    setFormat(null);
  }
  function save() {
    if (exported.busy || !format || stale) return;
    return exported.run(async (signal, isCurrent) => {
      const file = await A.historyExport(query, result.meta.as_of, result.meta.source_stamp, format, signal, section);
      if (!isCurrent()) return;
      APSWorkbenchTransport.saveBlob(file.filename, file.blob);
      setFormat(null);
      return WorkbenchTerms.download_started(file.filename) + ' · ' + file.row_count + ' 条记录';
    });
  }
  return (
    <>
      <C.Button
        transfer="export"
        disabled={reading || exported.busy}
        onClick={() => {
          setFormat('xlsx');
          setSection('entries');
          if (!stale) exported.clear();
        }}
      >
        导出历史
      </C.Button>
      {exported.notice && <span role="status">{exported.notice}</span>}
      {format && (
        <C.Modal
          title="导出历史走势"
          icon="file-output"
          onClose={cancel}
          footer={
            <>
              <C.Button onClick={cancel}>{exported.busy ? '取消导出' : '取消'}</C.Button>
              {stale && (
                <C.Button
                  icon="refresh-cw"
                  onClick={() => {
                    cancel();
                    onRefresh();
                  }}
                >
                  刷新数据
                </C.Button>
              )}
              <C.Button
                transfer="export"
                className="btn primary"
                busy={exported.busy}
                disabled={stale}
                reason={stale ? '数据已更新，请先刷新后再导出。' : ''}
                onClick={save}
              >
                下载 {format.toUpperCase()}
              </C.Button>
            </>
          }
        >
          <div className="modal-b dh-export-fields">
            <label>
              文件格式
              <select
                aria-label="历史导出文件格式"
                value={format}
                disabled={exported.busy || stale}
                onChange={(event) => {
                  setFormat(event.target.value);
                  if (event.target.value === 'csv' && section === 'all') setSection('entries');
                }}
              >
                <option value="xlsx">XLSX</option>
                <option value="csv">CSV</option>
              </select>
            </label>
            <label>
              导出内容
              <select
                aria-label="历史导出内容"
                value={section}
                disabled={exported.busy || stale}
                onChange={(event) => setSection(event.target.value)}
              >
                <option value="entries">当前筛选的全部历史记录</option>
                <option value="conditions">当前记录与对比基准的生产条件</option>
                <option value="configurations">当前记录与对比基准的排产算法设置</option>
                {format === 'xlsx' && <option value="all">全部内容（含记录、条件、设置及说明）</option>}
              </select>
            </label>
            <p>
              导出包含当前筛选下的全部记录（含成员明细，不只当前页）。生产条件与排产算法设置仅导出当前正在对比的两条记录。
            </p>
            <ErrorBox error={exported.error} />
          </div>
        </C.Modal>
      )}
    </>
  );
}
function Session({ start, pageContext, navigation, onNavigate, renderTopics }) {
  const { unlockSidebar } = WorkbenchPageContext.usePageLocate();
  const [query, setQuery] = React.useState(start.query),
    [metricKey, setMetricKey] = React.useState(start.metric_key),
    [revision, refresh] = React.useReducer((value) => value + 1, 0),
    [paused, setPaused] = React.useState(false),
    [conditionsOpen, setConditionsOpen] = React.useState(false),
    [missingOpen, setMissingOpen] = React.useState(false);
  const workspace = React.useRef(null),
    pendingFocus = React.useRef(null),
    pendingFocusCleanup = React.useRef(null),
    lastDefs = React.useRef([]);
  function clearPendingFocus() {
    pendingFocus.current = null;
    if (pendingFocusCleanup.current) {
      pendingFocusCleanup.current();
      pendingFocusCleanup.current = null;
    }
  }
  function armPendingFocus(intent) {
    clearPendingFocus();
    const opener = document.activeElement && document.activeElement !== document.body ? document.activeElement : null;
    pendingFocus.current = intent;
    pendingFocusCleanup.current = watchUserInterrupt(clearPendingFocus, (target) =>
      Boolean(opener && (target === opener || opener.contains(target))),
    );
  }
  React.useEffect(() => clearPendingFocus, []);
  const serialized = JSON.stringify(query);
  // 同一时间线内翻页、筛选、选记录、换对照和刷新的读取进行中，图、表、详情继续显示上一次结果（read.shown，标 aria-busy）；换时间线清空。
  // 选记录、用作对照、翻页、导出等依赖当前快照与行身份的动作只认当前读取的 result，读取进行中或没有结果时一律不可用（locked）。
  const read = useQuery((signal) => A.read(query, signal), [serialized, revision, paused], {
      enabled: !paused,
      keep: query.timeline,
    }),
    result = read.result,
    data = result && result.data;
  const displayResult = read.shown,
    displayData = displayResult && displayResult.data,
    locked = read.loading || !result;
  // 指标定义比展示保留活得久：出错、取消读取、换时间线后指标选择器仍按上一次读到的定义显示。
  if (data) lastDefs.current = data.metric_definitions;
  // 页面记忆（历史条目、侧栏记忆与返回链）：读取落定后才发布，还没读到的时间线和筛选不顶掉已生效的历史走势。
  const remembered = {
    query,
    selected_entry_ref: query.selected_entry_ref,
    ...(query.reference_run_ref ? { reference_entry_ref: 'run:' + query.reference_run_ref } : {}),
    metric_key: metricKey,
    detail_queries: { ...start.detail_queries, conditions: { page: query.condition_page, size: query.condition_size } },
  };
  const historyContext = {
    ...pageContext,
    source: 'run_history',
    history_topic: 'decision_history',
    decision_history_context: remembered,
  };
  WorkbenchPageContext.useSnapshot(historyContext, result !== null);
  // 最近一次已落定的页面状态：切专题和打开下钻写进新条目与返回链的都是它，在途或读取失败的条件不带出去。首读落定前是进入时准入的条件。
  const settled = React.useRef(historyContext);
  if (result !== null) settled.current = historyContext;
  // 图、表与空态画屏上展示的这份结果（displayData）：重读期间的高亮记录与时间线随它走，与中间的记录详情同源，不抢先显示还没读回的新选择。
  const shownEntryRef = displayData && displayData.selection.entry ? displayData.selection.entry.entry_ref : null;
  React.useLayoutEffect(() => {
    if (read.error) {
      clearPendingFocus();
      return;
    }
    const intent = pendingFocus.current;
    if (!data || !intent || !workspace.current) return;
    if (document.querySelector(OVERLAY_SELECTOR)) {
      clearPendingFocus();
      return;
    }
    if (intent.source === 'chart') {
      workspace.current.querySelectorAll('.dh-chart-series[data-metric-unit]').forEach((series) => {
        const saved = intent.scrolls.find((value) => value.unit === series.getAttribute('data-metric-unit'));
        if (saved) series.querySelector('.dh-chart-scroll').scrollLeft = saved.left;
      });
      const point = workspace.current.querySelector('.dh-chart-entry[data-entry-ref="' + intent.entryRef + '"]');
      if (point) {
        const scroll = point.closest('.dh-chart-scroll'),
          item = point.getBoundingClientRect(),
          viewport = scroll.getBoundingClientRect();
        if (item.left < viewport.left) scroll.scrollLeft += item.left - viewport.left;
        else if (item.right > viewport.right) scroll.scrollLeft += item.right - viewport.right;
      }
    }
    const pager = intent.source === 'conditions' && workspace.current.querySelector('[data-history-condition-pager]');
    const target =
      intent.source === 'conditions'
        ? pager &&
          ((intent.label && pager.querySelector('[aria-label="' + intent.label + '"]:not(:disabled)')) || pager)
        : intent.reveal || intent.source === 'detail'
          ? workspace.current.querySelector('[data-history-detail-title]')
          : intent.source === 'chart'
            ? workspace.current.querySelector('.dh-chart-keyboard')
            : workspace.current.querySelector('[data-dh-row-choice="' + intent.entryRef + '"]');
    if (target) {
      target.focus({ preventScroll: true });
      if (intent.reveal) target.scrollIntoView({ block: 'start' });
    }
    clearPendingFocus();
  }, [result, read.loading, read.error]);
  // 改时间线、筛选、指标列、翻页、选记录与换对照都经 apply：用户改了历史条件，解开回看或钻取进入时锁住的侧栏记忆。
  function apply(next, { keepFocus = false } = {}) {
    const value = A.scope(next);
    if (!keepFocus) clearPendingFocus();
    unlockSidebar();
    if (
      value.timeline !== query.timeline ||
      value.page !== query.page ||
      value.size !== query.size ||
      !value.metric_keys.includes(metricKey)
    ) {
      setMissingOpen(false);
    }
    if (value.selected_entry_ref !== query.selected_entry_ref || value.reference_run_ref !== query.reference_run_ref) {
      setConditionsOpen(false);
    }
    setPaused(false);
    setQuery(value);
    if (!value.metric_keys.includes(metricKey)) setMetricKey(value.metric_keys[0]);
    refresh();
  }
  function change(patch, paging = false, { keepFocus = false } = {}) {
    let keep = keepFocus;
    if (paging && ('condition_page' in patch || 'condition_size' in patch)) {
      const trigger = document.activeElement;
      armPendingFocus({
        source: 'conditions',
        label: trigger && trigger.getAttribute('aria-label'),
        reveal: false,
      });
      keep = true;
    }
    apply({ ...query, ...patch }, { keepFocus: keep });
  }
  function chooseMetric(key) {
    if (key === metricKey) return;
    unlockSidebar();
    setMissingOpen(false);
    setMetricKey(key);
  }
  function reload() {
    clearPendingFocus();
    setPaused(false);
    refresh();
  }
  function select(entry, source, reveal = false) {
    armPendingFocus({
      source,
      entryRef: entry.entry_ref,
      reveal,
      ...(source === 'chart'
        ? {
            scrolls: workspace.current
              ? Array.from(workspace.current.querySelectorAll('.dh-chart-series[data-metric-unit]'), (series) => ({
                  unit: series.getAttribute('data-metric-unit'),
                  left: series.querySelector('.dh-chart-scroll').scrollLeft,
                }))
              : [],
          }
        : {}),
    });
    change({ selected_entry_ref: entry.entry_ref, condition_page: 1 }, false, { keepFocus: true });
  }
  function reference(entry) {
    armPendingFocus({ source: 'detail', reveal: true });
    change(
      {
        reference_run_ref: entry.identity.run_ref,
        selected_entry_ref:
          query.selected_entry_ref === 'run:' + entry.identity.run_ref ? null : query.selected_entry_ref,
        comparison: 'same_conditions',
        condition_page: 1,
      },
      false,
      { keepFocus: true },
    );
  }
  function endComparison() {
    armPendingFocus({ source: 'detail', reveal: false });
    change({ reference_run_ref: null, comparison: 'observed' }, false, { keepFocus: true });
  }
  function open(target) {
    if (target.enabled)
      onNavigate(target.view, { ...target.context, return_to: { view: 'analysis', context: settled.current } });
  }
  return (
    <div
      ref={workspace}
      className="plana run-history-workspace decision-history-workspace"
      data-decision-history-workspace
      aria-busy={read.loading}
    >
      <h2 className="wb-page-title">排产记录</h2>
      <header className="dh-heading scheduling-page-tools">
        {navigation}
        <div className="dh-actions">
          {displayResult && (
            <Export
              key={result ? result.meta.as_of + ':' + result.meta.source_stamp : 'unavailable'}
              result={result}
              query={query}
              busy={locked}
              onRefresh={reload}
            />
          )}
          <C.Button icon="refresh-cw" disabled={read.loading} aria-label="刷新历史走势" onClick={reload} />
          {read.loading && displayData && <span role="status">正在更新历史走势…</span>}
          {read.loading && (
            <C.Button
              onClick={() => {
                clearPendingFocus();
                setPaused(true);
              }}
            >
              取消读取
            </C.Button>
          )}
        </div>
      </header>
      {renderTopics(settled.current)}
      <div id="dh-history-content" role="tabpanel" aria-labelledby="dh-topic-decision_history">
        <Filters query={query} busy={read.loading} onApply={apply} />
        <ErrorBox error={read.error} />
        {read.error && (
          <C.Button icon="refresh-cw" onClick={reload}>
            刷新当前条件
          </C.Button>
        )}
        {paused && (
          <div className="dh-notice" role="status">
            读取已取消。<C.Button onClick={reload}>继续读取</C.Button>
          </div>
        )}
        <MetricControls
          query={query}
          definitions={displayData ? displayData.metric_definitions : lastDefs.current}
          metricKey={metricKey}
          page={displayData ? { count: displayData.entries.length, total: displayData.page.total } : null}
          busy={locked}
          onMetric={chooseMetric}
          onQuery={change}
        />
        {displayData &&
          (displayData.entries.length ? (
            <DecisionHistoryChart.Chart
              data={displayData}
              metricKey={metricKey}
              selectedEntryRef={shownEntryRef}
              onSelect={(entry, reveal) => select(entry, 'chart', reveal)}
              busy={locked}
              missingOpen={missingOpen}
              onMissingToggle={setMissingOpen}
            />
          ) : (
            <EmptyState
              kind={displayData.totals[displayData.filters.timeline] === 0 ? 'empty' : 'filtered'}
              title={
                displayData.totals[displayData.filters.timeline] === 0
                  ? '暂无历史记录'
                  : displayData.page.total === 0
                    ? '当前筛选没有匹配记录'
                    : '当前页没有记录'
              }
              hint={
                displayData.totals[displayData.filters.timeline] === 0
                  ? '完成排产或采用正式计划后，记录会自动显示在这里。'
                  : '请放宽日期或状态筛选后重试。'
              }
              action={
                displayData.page.total > 0 ? (
                  <C.Button disabled={locked} onClick={() => change({ page: 1 }, true)}>
                    返回第 1 页
                  </C.Button>
                ) : displayData.totals[displayData.filters.timeline] > 0 ? (
                  <C.Button icon="x" disabled={locked} onClick={() => change(clearEventFilters)}>
                    清除日期与状态筛选
                  </C.Button>
                ) : null
              }
            />
          ))}
        {displayData && (
          <DecisionHistoryDetails.Details
            data={displayData}
            onQuery={change}
            onOpen={open}
            busy={locked}
            conditionsOpen={conditionsOpen}
            onConditionsToggle={setConditionsOpen}
            onEndComparison={endComparison}
          />
        )}
        {displayData && displayData.entries.length > 0 && (
          <>
            <h3 className="dh-list-title">历史记录</h3>
            <Table
              data={displayData}
              metricKey={metricKey}
              selectedEntryRef={shownEntryRef}
              onSelect={(entry, reveal) => select(entry, 'table', reveal)}
              onReference={reference}
              busy={locked}
            />
          </>
        )}
        {read.loading && !displayData && <EmptyState kind="loading" title="正在加载历史走势…" />}
        <div className="dh-page">
          <Pager
            page={displayData ? displayData.page : { number: query.page, size: query.size }}
            sizes={[20, 50]}
            unit="条"
            label="历史记录"
            sizeLabel="历史每页条数"
            busy={locked}
            onPage={(number) => change({ page: number }, true)}
            onSize={(size) => change({ page: 1, size }, true)}
          />
        </div>
        <DecisionHistoryDetails.Sources data={displayData} result={displayResult} />
      </div>
    </div>
  );
}
function Workspace({ initialContext, pageContext, navigation, onNavigate, renderTopics }) {
  let start;
  try {
    start = A.context(initialContext);
  } catch (error) {
    return (
      <div className="plana run-history-workspace decision-history-workspace">
        <h2 className="wb-page-title">排产记录</h2>
        {navigation}
        <ErrorBox error={error} />
      </div>
    );
  }
  return (
    <Session
      key={JSON.stringify(start)}
      start={start}
      pageContext={pageContext}
      navigation={navigation}
      onNavigate={onNavigate}
      renderTopics={renderTopics}
    />
  );
}
const DecisionHistoryWorkspace = Workspace;
export { DecisionHistoryWorkspace };
export default DecisionHistoryWorkspace;
