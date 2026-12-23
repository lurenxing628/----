import React from './shared/runtime/react.js';
import { Button, ErrorBox } from './PreflightControls.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import ResourceControls, { EmptyState, Pager } from './ResourceControls.jsx';
import { rawDateEntry } from './BatchControls.jsx';
import APSBatchContract from './BatchContract.js';
import { useQuery } from './shared/session/query.js';
import APSBatchAPI from './BatchAPI.js';
import PreflightAPI from './PreflightAPI.js';

// 默认可选未开工和加工中的批次；带上本次排产开始日期后，已完成批次中完工晚于当天 0 点、仍在当前正式计划里的还没结案，后端照常列入。
const startDay = (value) => (/^\d{4}-\d{2}-\d{2}$/.test(value) ? value : undefined);
const baseScope = (day) => ({
  query: '',
  page: 1,
  size: 20,
  sort: 'business_code',
  direction: 'asc',
  column_filters: { status: ['pending', 'processing'] },
  active_for_start_date: day,
});
function DueDate({ value }) {
  const formatted = WorkbenchTerms.due_date(value);
  const rawEntry = rawDateEntry('due_date', value);
  return (
    <span className="pf-picker-due">
      交期：{formatted}
      {rawEntry && <WorkbenchReference entries={rawEntry} />}
    </span>
  );
}
const HIDDEN_PAGE_SIZE = 20;
function PreflightBatchPicker({
  selected,
  onChange,
  disabled,
  startDate,
  knownCodes,
  onRememberCodes,
  splitChild,
  chassisRefs,
}) {
  const day = startDay(startDate);
  const [scope, setScope] = React.useState(() => baseScope(day)),
    [query, setQuery] = React.useState('');
  // error 只放选择动作（勾选、快捷全选）的错误；批次列表的读取错误是 read.error。换范围就是一次新读取，同时撤下上一次动作的错误。
  const [error, setError] = React.useState(null),
    [selecting, setSelecting] = React.useState(false);
  const [hiddenOpen, setHiddenOpen] = React.useState(false),
    [hiddenPage, setHiddenPage] = React.useState(1);
  const serial = React.useRef(0),
    selectionController = React.useRef(null),
    disabledRef = React.useRef(disabled);
  disabledRef.current = disabled;
  const read = useQuery((signal) => APSBatchAPI.list(scope, signal), [scope], { keep: 'preflight-picker' });
  // 作废在途的快捷全选：中止它的请求，晚到的应答也因编号过期不再改选择。
  function cancelSelection() {
    serial.current++;
    if (selectionController.current) {
      selectionController.current.abort();
      selectionController.current = null;
    }
  }
  React.useEffect(() => cancelSelection, []);
  React.useEffect(() => {
    if (disabled) {
      cancelSelection();
      setSelecting(false);
    }
  }, [disabled]);
  // 换范围、翻页、刷新的读取进行中继续显示上一次列表（read.shown，表框标 aria-busy）；勾选、全选、翻页只认当前读取的 result 与它的数据版本。
  const result = read.result,
    loading = read.loading,
    shownData = read.shown && read.shown.data;
  const data = result && result.data,
    snapshot = result && result.meta.snapshot_ref,
    chosen = new Set(selected);
  const chassisSet = React.useMemo(() => new Set(chassisRefs), [chassisRefs]);
  React.useEffect(() => {
    if (data) onRememberCodes(data.entities.map((row) => [row.ref, row.business_code]));
  }, [data, onRememberCodes]);
  const busy = disabled || loading || selecting;
  // 换范围（搜索、齐套筛选、翻页、换排产开始日期）同时作废在途的快捷全选：旧日期、旧筛选的全选结果不能盖掉新范围下的选择。
  function rescope(next) {
    cancelSelection();
    setSelecting(false);
    setError(null);
    setScope(next);
  }
  function filter(patch) {
    rescope((old) => ({ ...old, ...patch, page: 1, snapshot_ref: undefined }));
  }
  // 换排产开始日期就换了可选范围；展开期间确认拆出新子批，列表里多了子批、母批数量也变了：两者都回到第一页无票重读，
  // 筛选、每页条数和搜索框里的词保留。挂载时记下当时的子批，展开本身不为它多读一次。
  const seenChild = React.useRef(splitChild);
  React.useEffect(() => {
    if (scope.active_for_start_date === day && seenChild.current === splitChild) return;
    seenChild.current = splitChild;
    filter({ active_for_start_date: day });
  }, [day, splitChild]);
  function toggle(ref) {
    if (busy || chassisSet.has(ref)) return;
    onChange({ batch_refs: chosen.has(ref) ? selected.filter((item) => item !== ref) : selected.concat(ref) });
  }
  function clearHidden() {
    if (busy) return;
    onChange({ batch_refs: selected.filter((ref) => classifiedVisible.has(ref)) });
  }
  async function select(mode) {
    if (busy || (mode === 'filtered' && !snapshot)) return;
    cancelSelection();
    const id = ++serial.current,
      controller = new AbortController();
    selectionController.current = controller;
    setSelecting(true);
    setError(null);
    try {
      // 全选按数据版本核对范围，数据版本钉在读出它的列表范围上（每页条数也算在内，页码不算）。
      // 快捷范围与当前筛选相同（搜索词、齐套筛选、开始日期一致；排序与状态列筛选本组件不改）时，
      // 直接按当前筛选和已读到的数据版本全选，不为它再读一次列表；不同才先按快捷范围读出数据版本。
      const next =
        mode === 'filtered' ? scope : { ...baseScope(day), ...(mode === 'ready' ? { ready_status: 'yes' } : {}) };
      const current =
        snapshot &&
        next.query === scope.query &&
        next.ready_status === scope.ready_status &&
        next.active_for_start_date === scope.active_for_start_date;
      let requestScope = { ...scope, snapshot_ref: snapshot };
      if (!current) {
        const listed = await APSBatchAPI.list(next, controller.signal);
        requestScope = { ...next, snapshot_ref: listed.meta.snapshot_ref };
      }
      const [selectionResponse, prefResponse] = await Promise.all([
        APSBatchAPI.selection(requestScope, controller.signal),
        PreflightAPI.preferences(controller.signal),
      ]);
      const refs = selectionResponse.data.refs;
      const latestChassis = prefResponse.data.chassis_batch_refs;
      const latestChassisSet = new Set(latestChassis);
      const manualRefs = latestChassisSet.size ? refs.filter((ref) => !latestChassisSet.has(ref)) : refs;
      if (id === serial.current && !controller.signal.aborted && !disabledRef.current) {
        onChange({ batch_refs: manualRefs, chassis_refs: latestChassis });
      }
    } catch (problem) {
      if (id === serial.current && !controller.signal.aborted && problem.name !== 'AbortError') setError(problem);
    } finally {
      if (selectionController.current === controller) selectionController.current = null;
      if (id === serial.current) setSelecting(false);
    }
  }
  const visible = shownData ? shownData.entities : [];
  const hasVisiblePage = Boolean(shownData);
  // 列表读取或快捷全选核对进行中的说明：已有可见页时作为列表上方的状态行，没有可见页时作为空态标题。
  const pendingTitle = selecting ? '正在核对全部选择范围' : loading ? '正在读取批次' : null;
  const classifiedVisible = hasVisiblePage ? new Set(shownData.entities.map((row) => row.ref)) : null;
  const unlistedRefs = hasVisiblePage
    ? selected.filter((ref) => !classifiedVisible.has(ref))
    : read.error
      ? selected
      : [];
  const hiddenPages = Math.max(1, Math.ceil(unlistedRefs.length / HIDDEN_PAGE_SIZE));
  const currentHiddenPage = Math.min(hiddenPage, hiddenPages);
  React.useEffect(() => {
    if (unlistedRefs.length === 0) {
      if (hiddenOpen) setHiddenOpen(false);
      if (hiddenPage !== 1) setHiddenPage(1);
    } else if (hiddenPage > hiddenPages) {
      setHiddenPage(hiddenPages);
    }
  }, [unlistedRefs.length, hiddenOpen, hiddenPage, hiddenPages]);
  const hiddenSlice = hiddenOpen
    ? unlistedRefs.slice((currentHiddenPage - 1) * HIDDEN_PAGE_SIZE, currentHiddenPage * HIDDEN_PAGE_SIZE)
    : [];
  return (
    <section className="pf-picker" aria-label="选择排产批次">
      <form
        className="pf-tools"
        onSubmit={(event) => {
          event.preventDefault();
          if (!busy) filter({ query });
        }}
      >
        <ResourceControls.Search
          aria-label="搜索排产批次"
          placeholder="批次号、图号、零件名"
          value={query}
          disabled={busy}
          onChange={(event) => setQuery(event.target.value)}
        />
        <Button icon="search" type="submit" disabled={busy}>
          搜索
        </Button>
        <label className="wb-inline-filter">
          <span>齐套</span>
          <select
            aria-label="批次齐套筛选"
            disabled={busy}
            value={scope.ready_status || ''}
            onChange={(event) => filter({ ready_status: event.target.value || undefined })}
          >
            <option value="">全部</option>
            {APSBatchContract.ready.map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </label>
        <Button icon="refresh-cw" aria-label="刷新批次范围" disabled={busy} onClick={() => filter({})}>
          刷新范围
        </Button>
      </form>
      <div className="pf-tools">
        <Button disabled={busy} onClick={() => select('all')}>
          全部可选
        </Button>
        <Button disabled={busy} onClick={() => select('ready')}>
          仅齐套
        </Button>
        <Button disabled={busy || !snapshot} onClick={() => select('filtered')}>
          全选当前筛选
        </Button>
        <Button
          icon="x"
          disabled={disabled || selecting || !selected.length}
          onClick={() => onChange({ batch_refs: [] })}
        >
          清除选择
        </Button>
        <span aria-live="polite">
          {chassisRefs.length ? '新增手选 ' : '已选 '}
          {selected.length} 批
          {hasVisiblePage && unlistedRefs.length > 0 ? ' · 含非当前页 ' + unlistedRefs.length + ' 批' : ''}
        </span>
        {hasVisiblePage && pendingTitle && (
          <span className="pf-muted" role="status">
            {pendingTitle}
          </span>
        )}
      </div>
      {unlistedRefs.length > 0 && (
        <div className="pf-hidden-selected" data-pf-hidden-selected>
          <div className="pf-tools">
            <Button
              icon={hiddenOpen ? 'chevron-up' : 'chevron-down'}
              aria-expanded={hiddenOpen}
              onClick={() => setHiddenOpen((open) => !open)}
            >
              {hasVisiblePage
                ? hiddenOpen
                  ? '收起非当前页已选'
                  : '查看非当前页已选（' + unlistedRefs.length + ' 批）'
                : hiddenOpen
                  ? '收起已选批次'
                  : '查看已选批次（' + unlistedRefs.length + ' 批）'}
            </Button>
            {hasVisiblePage && (
              <Button icon="x" disabled={busy} onClick={clearHidden}>
                清除非当前页已选
              </Button>
            )}
          </div>
          {hiddenOpen && (
            <div className="pf-hidden-selected-list" data-pf-hidden-list>
              <div className="pf-tools">
                {hiddenSlice.map((ref) => {
                  const label = knownCodes.get(ref) || '批次 ' + ref.slice(0, 8);
                  return (
                    <Button
                      key={ref}
                      data-wb-print-value
                      icon="x"
                      className="mini"
                      disabled={busy}
                      title={ref}
                      aria-label={'取消选择 ' + label}
                      onClick={() => toggle(ref)}
                    >
                      {label}
                    </Button>
                  );
                })}
              </div>
              {hiddenPages > 1 && (
                <Pager
                  page={currentHiddenPage}
                  pages={hiddenPages}
                  total={unlistedRefs.length}
                  size={HIDDEN_PAGE_SIZE}
                  unit="批"
                  label={hasVisiblePage ? '非当前页已选批次' : '已选批次'}
                  onPage={setHiddenPage}
                />
              )}
            </div>
          )}
        </div>
      )}
      <ErrorBox error={read.error} />
      <ErrorBox error={error} />
      {(read.error || error) && (
        <Button icon="refresh-cw" disabled={disabled || loading || selecting} onClick={() => filter({})}>
          刷新批次
        </Button>
      )}
      {!hasVisiblePage
        ? pendingTitle && <EmptyState kind="loading" title={pendingTitle} />
        : !visible.length && (
            <EmptyState
              kind="filtered"
              title="当前筛选没有可选批次"
              hint="调整关键词或齐套筛选后再试。"
              action={
                <Button
                  disabled={busy}
                  onClick={() => {
                    setQuery('');
                    rescope(baseScope(day));
                  }}
                >
                  清除筛选
                </Button>
              }
            />
          )}
      {hasVisiblePage && (
        <div
          className="pf-picker-list wb-table-frame"
          role="region"
          aria-label="可选排产批次列表"
          tabIndex={0}
          aria-busy={loading || selecting}
        >
          {visible.map((row) => {
            const chassis = chassisSet.has(row.ref),
              checked = chassis || chosen.has(row.ref);
            return (
              <label
                className="pf-picker-row"
                key={row.ref}
                data-selected={checked}
                data-pf-chassis={chassis || undefined}
              >
                <input
                  type="checkbox"
                  aria-label={'选择 ' + row.business_code}
                  checked={checked}
                  disabled={busy || chassis}
                  onChange={() => toggle(row.ref)}
                />
                <span className="pf-picker-code">
                  <strong>{row.business_code}</strong>
                  {chassis && (
                    <span className="pill ok" data-pf-chassis-badge>
                      在用计划 · 自动带入
                    </span>
                  )}
                  {row.pinned && (
                    <span className="pill warn" data-pf-pinned-badge>
                      已钉死
                    </span>
                  )}
                </span>
                <span className="pf-picker-part">
                  {row.relationships.part_no} · {row.label}
                </span>
                <span className="pf-picker-ops">{row.relationships.operation_count} 道工序</span>
                <DueDate value={row.fields.due_date} />
                <span className="pf-picker-priority">
                  优先级：{APSBatchContract.label('priority', row.fields.priority)}
                </span>
                <span className="pf-picker-status">
                  {APSBatchContract.label('status', row.status)} ·{' '}
                  {APSBatchContract.readyLabel(row.display_ready_status)}
                </span>
              </label>
            );
          })}
        </div>
      )}
      {hasVisiblePage && (
        <Pager
          page={shownData.page}
          size={scope.size}
          sizes={[20, 50, 100]}
          unit="批"
          label="批次"
          busy={busy}
          onSize={(size) => filter({ size })}
          onPage={(page) => rescope((old) => ({ ...old, page, snapshot_ref: snapshot }))}
        />
      )}
    </section>
  );
}
export { PreflightBatchPicker };
export default PreflightBatchPicker;
