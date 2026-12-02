import React from './shared/runtime/react.js';
import { Button, ErrorBox } from './PreflightControls.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import ResourceControls, { EmptyState, Pager } from './ResourceControls.jsx';
import { rawDateEntry } from './BatchControls.jsx';
import APSBatchContract from './BatchContract.js';
import { useQuery } from './shared/session/query.js';
import APSBatchAPI from './BatchAPI.js';

// 默认可选未开工和加工中的批次；带上本次排产开始日期后，已完成批次中完工晚于当天 0 点、仍在当前正式计划里的还没结案，后端照常列入。
const startDay = value => /^\d{4}-\d{2}-\d{2}$/.test(value) ? value : undefined;
const baseScope = day => ({ query: '', page: 1, size: 20, sort: 'business_code', direction: 'asc', column_filters: { status: ['pending', 'processing'] }, active_for_start_date: day });
function DueDate({ value }) {
  const formatted = WorkbenchTerms.due_date(value);
  const rawEntry = rawDateEntry('due_date', value);
  return <span>交期：{formatted}{rawEntry && <WorkbenchReference entries={rawEntry} />}</span>;
}
const HIDDEN_PAGE_SIZE = 20;
function PreflightBatchPicker({ selected, onChange, disabled, startDate, knownCodes, onRememberCodes, splitChild }) {
  const day = startDay(startDate);
  const [scope, setScope] = React.useState(() => baseScope(day)), [query, setQuery] = React.useState('');
  // error 只放选择动作（勾选、快捷全选）的错误；批次列表的读取错误是 read.error。换范围就是一次新读取，同时撤下上一次动作的错误。
  const [error, setError] = React.useState(null), [selecting, setSelecting] = React.useState(false);
  const [hiddenOpen, setHiddenOpen] = React.useState(false), [hiddenPage, setHiddenPage] = React.useState(1);
  const serial = React.useRef(0), selectionController = React.useRef(null), disabledRef = React.useRef(disabled);
  disabledRef.current = disabled;
  const read = useQuery(signal => APSBatchAPI.list(scope, signal), [scope], { keep: 'preflight-picker' });
  // 作废在途的快捷全选：中止它的请求，晚到的应答也因编号过期不再改选择。
  function cancelSelection() {
    serial.current++;
    if (selectionController.current) { selectionController.current.abort(); selectionController.current = null; }
  }
  React.useEffect(() => cancelSelection, []);
  React.useEffect(() => {
    if (disabled) { cancelSelection(); setSelecting(false); }
  }, [disabled]);
  const result = read.result, loading = read.loading;
  const data = result && result.data, snapshot = result && result.meta.snapshot_ref, chosen = new Set(selected);
  React.useEffect(() => {
    if (data) onRememberCodes(data.entities.map(row => [row.ref, row.business_code]));
  }, [data, onRememberCodes]);
  const busy = disabled || loading || selecting;
  // 换范围（搜索、齐套筛选、翻页、换排产开始日期）同时作废在途的快捷全选：旧日期、旧筛选的全选结果不能盖掉新范围下的选择。
  function rescope(next) { cancelSelection(); setSelecting(false); setError(null); setScope(next); }
  function filter(patch) { rescope(old => ({ ...old, ...patch, page: 1, snapshot_ref: undefined })); }
  // 换排产开始日期就换了可选范围；展开期间确认拆出新子批，列表里多了子批、母批数量也变了：两者都回到第一页无票重读，
  // 筛选、每页条数和搜索框里的词保留。挂载时记下当时的子批，展开本身不为它多读一次。
  const seenChild = React.useRef(splitChild);
  React.useEffect(() => {
    if (scope.active_for_start_date === day && seenChild.current === splitChild) return;
    seenChild.current = splitChild;
    filter({ active_for_start_date: day });
  }, [day, splitChild]);
  function toggle(ref) {
    if (busy) return;
    onChange(chosen.has(ref) ? selected.filter(item => item !== ref) : selected.concat(ref));
  }
  function clearHidden() {
    if (busy) return;
    onChange(selected.filter(ref => classifiedVisible.has(ref)));
  }
  async function select(mode) {
    if (busy || mode === 'filtered' && !snapshot) return;
    cancelSelection();
    const id = ++serial.current, controller = new AbortController(); selectionController.current = controller;
    setSelecting(true); setError(null);
    try {
      // 全选按数据版本核对范围，数据版本钉在读出它的列表范围上（每页条数也算在内，页码不算）。
      // 快捷范围与当前筛选相同（搜索词、齐套筛选、开始日期一致；排序与状态列筛选本组件不改）时，
      // 直接按当前筛选和已读到的数据版本全选，不为它再读一次列表；不同才先按快捷范围读出数据版本。
      const next = mode === 'filtered' ? scope : { ...baseScope(day), ...(mode === 'ready' ? { ready_status: 'yes' } : {}) };
      const current = snapshot && next.query === scope.query && next.ready_status === scope.ready_status && next.active_for_start_date === scope.active_for_start_date;
      let requestScope = { ...scope, snapshot_ref: snapshot };
      if (!current) {
        const listed = await APSBatchAPI.list(next, controller.signal);
        requestScope = { ...next, snapshot_ref: listed.meta.snapshot_ref };
      }
      const refs = (await APSBatchAPI.selection(requestScope, controller.signal)).data.refs;
      if (id === serial.current && !controller.signal.aborted && !disabledRef.current) onChange(refs);
    } catch (problem) {
      if (id === serial.current && !controller.signal.aborted && problem.name !== 'AbortError') setError(problem);
    } finally {
      if (selectionController.current === controller) selectionController.current = null;
      if (id === serial.current) setSelecting(false);
    }
  }
  const visible = data ? data.entities : [];
  const shownData = read.shown && read.shown.data;
  const hasVisiblePage = Boolean(shownData);
  const classifiedVisible = hasVisiblePage ? new Set(shownData.entities.map(row => row.ref)) : null;
  const unlistedRefs = hasVisiblePage ? selected.filter(ref => !classifiedVisible.has(ref)) : read.error ? selected : [];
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
  const hiddenSlice = hiddenOpen ? unlistedRefs.slice((currentHiddenPage - 1) * HIDDEN_PAGE_SIZE, currentHiddenPage * HIDDEN_PAGE_SIZE) : [];
  return <section className="pf-picker" aria-label="选择排产批次">
    <form className="pf-tools" onSubmit={event => { event.preventDefault(); if (!busy) filter({ query }); }}>
      <ResourceControls.Search aria-label="搜索排产批次" placeholder="批次号、图号、零件名" value={query} disabled={busy} onChange={event => setQuery(event.target.value)} />
      <Button icon="search" type="submit" disabled={busy}>搜索</Button>
      <label className="wb-inline-filter"><span>齐套</span><select aria-label="批次齐套筛选" disabled={busy} value={scope.ready_status || ''} onChange={event => filter({ ready_status: event.target.value || undefined })}>
        <option value="">全部</option>{APSBatchContract.ready.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
      </select></label><Button icon="refresh-cw" aria-label="刷新批次范围" disabled={busy} onClick={() => filter({})}>刷新范围</Button>
    </form>
    <div className="pf-tools"><Button disabled={busy} onClick={() => select('all')}>全部可选</Button><Button disabled={busy} onClick={() => select('ready')}>仅齐套</Button>
      <Button disabled={busy || !snapshot} onClick={() => select('filtered')}>全选当前筛选</Button><Button icon="x" disabled={disabled || selecting || !selected.length} onClick={() => onChange([])}>清除选择</Button>
      <span aria-live="polite">已选 {selected.length} 批{hasVisiblePage && unlistedRefs.length > 0 ? ' · 含非当前页 ' + unlistedRefs.length + ' 批' : ''}</span></div>
    {unlistedRefs.length > 0 && <div className="pf-hidden-selected" data-pf-hidden-selected>
      <div className="pf-tools">
        <Button icon={hiddenOpen ? 'chevron-up' : 'chevron-down'} aria-expanded={hiddenOpen} onClick={() => setHiddenOpen(open => !open)}>
          {hasVisiblePage
            ? (hiddenOpen ? '收起非当前页已选' : '查看非当前页已选（' + unlistedRefs.length + ' 批）')
            : (hiddenOpen ? '收起已选批次' : '查看已选批次（' + unlistedRefs.length + ' 批）')}
        </Button>
        {hasVisiblePage && <Button icon="x" disabled={busy} onClick={clearHidden}>清除非当前页已选</Button>}
      </div>
      {hiddenOpen && <div className="pf-hidden-selected-list" data-pf-hidden-list>
        <div className="pf-tools">{hiddenSlice.map(ref => {
          const label = knownCodes.get(ref) || ('批次 ' + ref.slice(0, 8));
          return <Button key={ref} icon="x" className="mini" disabled={busy} title={ref} aria-label={'取消选择 ' + label} onClick={() => toggle(ref)}>{label}</Button>;
        })}</div>
        {hiddenPages > 1 && <Pager page={currentHiddenPage} pages={hiddenPages} total={unlistedRefs.length} size={HIDDEN_PAGE_SIZE} unit="批" label={hasVisiblePage ? '非当前页已选批次' : '已选批次'} onPage={setHiddenPage} />}
      </div>}
    </div>}
    <ErrorBox error={read.error} /><ErrorBox error={error} />{(read.error || error) && <Button icon="refresh-cw" disabled={disabled || loading || selecting} onClick={() => filter({})}>刷新批次</Button>}
    {loading || selecting ? <EmptyState kind="loading" title={selecting ? '正在核对全部选择范围' : '正在读取批次'} /> : data && !visible.length ? <EmptyState kind="filtered" title="当前筛选没有可选批次" hint="调整关键词或齐套筛选后再试。" action={<Button onClick={() => { setQuery(''); rescope(baseScope(day)); }}>清除筛选</Button>} /> : null}
    {!loading && data && <div className="pf-picker-list">{visible.map(row => <label className="pf-picker-row" key={row.ref}>
      <input type="checkbox" aria-label={'选择 ' + row.business_code} checked={chosen.has(row.ref)} disabled={busy} onChange={() => toggle(row.ref)} />
      <strong>{row.business_code}</strong><span>{row.relationships.part_no} · {row.label}</span><span>{row.relationships.operation_count} 道工序</span>
      <DueDate value={row.fields.due_date} /><span>优先级：{APSBatchContract.label('priority', row.fields.priority)}</span>
      <span>{APSBatchContract.label('status', row.status)} · {APSBatchContract.readyLabel(row.display_ready_status)}</span>
    </label>)}</div>}
    {data && <Pager page={data.page} size={scope.size} sizes={[20, 50, 100]} unit="批" label="批次" busy={busy}
      onSize={size => filter({ size })} onPage={page => rescope(old => ({ ...old, page, snapshot_ref: snapshot }))} />}
  </section>;
}
export { PreflightBatchPicker };
export default PreflightBatchPicker;
