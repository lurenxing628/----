import React from './shared/runtime/react.js';
import { Button, ErrorBox, Page } from './ReportControls.jsx';
import { useQuery } from './shared/session/query.js';
import ReportAPI from './ReportAPI.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import { Table } from './ReportTable.jsx';

const options = [['overdue', '超期批次'], ['utilization', '资源负荷 / 利用率'], ['downtime', '停机影响'], ['official-review', '正式执行复盘 / Excel']];
const optionLabels = Object.freeze(Object.fromEntries(options));

const idle = identity => ({ identity, owner: null, notice: '', error: null });

// 报表导出的归属，报表中心与其他报表共用：导出会话与调用方给的查询身份同生共死。dependencies 是决定导出范围的那几项查询条件，
// 任一项换了（逐项按 Object.is 比较）就是新查询：上一次的导出中状态、旧票锁与完成、失败提示随旧会话一起作废。
// 发起新导出也先放弃上一次；在途导出结束时只写回发起它的那次会话，会话已换就丢弃，不改写新查询的提示和导出中状态。
function useExport(dependencies) {
  const identity = React.useMemo(() => ({}), dependencies);
  const [session, setSession] = React.useState(() => idle(null));
  const active = React.useRef(null);
  React.useEffect(() => () => {
    if (active.current) { active.current.abort(); active.current = null; }
  }, [identity]);
  const current = session.identity === identity ? session : idle(identity);
  const stale = Boolean(current.error && current.error.code === 'snapshot_stale');
  async function run(task, describe) {
    if (stale) return;
    if (active.current) active.current.abort();
    const controller = new AbortController();
    active.current = controller;
    const owner = {};
    setSession({ ...idle(identity), owner });
    let outcome;
    try {
      const result = await task(controller.signal);
      if (controller.signal.aborted || active.current !== controller) return;
      outcome = { notice: describe(result), error: null };
    } catch (failure) {
      if (controller.signal.aborted || active.current !== controller || failure.name === 'AbortError') return;
      outcome = { notice: '', error: failure };
    } finally {
      if (active.current === controller) active.current = null;
    }
    setSession(old => old.owner === owner ? { ...old, ...outcome, owner: null } : old);
  }
  return { notice: current.notice, error: current.error, busy: current.owner !== null, stale, run };
}

// 查询身份：报表种类、已提交的筛选条件（每次提交都存成新对象，同条件再提交也是一次新查询）、计划，
// 正式执行复盘另绑父报表的票（同票翻页不换票，刷新换票）。读取和导出归属都跟它走；同票翻页、排序不换身份。
// 父级换范围会收起并卸载本表，新范围重新挂载时导出状态从头开始，不另做范围比对。
function Catalog({ scope, snapshot }) {
  const planRef = scope.plan_ref;
  const [kind, setKind] = React.useState('overdue'), [draft, setDraft] = React.useState({}), [filter, setFilter] = React.useState({}),
    [table, setTable] = React.useState(() => ({ planRef, page: 1, size: 10 })), [reloadEpoch, triggerReload] = React.useReducer(value => value + 1, 0);
  const exported = useExport([kind, filter, planRef, kind === 'official-review' ? snapshot : null, reloadEpoch]);
  const lastColumns = React.useRef([]), lastSort = React.useRef({ field: '', direction: 'asc' });
  const prevPlanRef = React.useRef(planRef), prevSnapshot = React.useRef(snapshot || null);
  React.useEffect(() => {
    if (prevPlanRef.current !== planRef) {
      prevPlanRef.current = planRef;
      prevSnapshot.current = snapshot || null;
      setTable(old => old.planRef === planRef ? old : { planRef, page: 1, size: old.size });
      return;
    }
    if (!snapshot) return;
    if (prevSnapshot.current === null) { prevSnapshot.current = snapshot; return; }
    if (prevSnapshot.current === snapshot) return;
    prevSnapshot.current = snapshot;
    if (kind !== 'official-review') {
      setTable(old => ({ ...old, planRef, page: 1, snapshot_ref: undefined }));
      triggerReload();
    }
  }, [planRef, snapshot, kind]);
  const effectiveTable = table.planRef === planRef ? table : { planRef, page: 1, size: table.size };
  const { planRef: _planRef, ...tableQuery } = effectiveTable;
  const reviewPage = effectiveTable.review_snapshot === snapshot ? effectiveTable.page : 1;
  const input = kind === 'official-review'
    ? { ...scope, page: reviewPage, size: effectiveTable.size, snapshot_ref: snapshot, topic: 'delivery' }
    : { source: 'production', plan_ref: planRef, ...filter, ...tableQuery };
  const request = useQuery(signal => ReportAPI.catalog(kind, input, signal), [kind, JSON.stringify(input), filter, reloadEpoch],
    { enabled: kind !== 'official-review' || Boolean(snapshot) });
  const response = request.result;
  if (response) { lastColumns.current = response.data.columns; lastSort.current = response.data.page.sort[0]; }
  const columns = response ? response.data.columns : lastColumns.current;
  function choose(next) { lastColumns.current = []; lastSort.current = { field: '', direction: 'asc' }; setKind(next); setFilter({}); setDraft({}); setTable({ planRef, page: 1, size: 10 }); }
  function submitFilter() { setFilter({ ...draft }); setTable({ ...effectiveTable, planRef, page: 1, snapshot_ref: undefined }); }
  function reload() { setTable(old => ({ ...old, planRef, page: 1, snapshot_ref: undefined })); triggerReload(); }
  function download() {
    return exported.run(signal => ReportAPI.download('/api/workbench/v1/reports/' + kind + '/export', { ...input, snapshot_ref: response.meta.snapshot_ref, format: 'xlsx' }, signal),
      result => WorkbenchTerms.download_started(result.filename) + '（完整范围）。');
  }
  const empty = { title: '当前范围没有结果', hint: kind === 'official-review' ? '当前正式计划里没有符合范围的工序。' : '调整统计日期或搜索条件后重新查询。' };
  return <section aria-label="其他报表列表"><div className="rw-table-heading"><div className="rw-filters rw-filters-start">
    <label>报表<select aria-label="其他报表" value={kind} onChange={event => choose(event.target.value)}>{options.map(([key, label]) => <option value={key} key={key}>{label}</option>)}</select></label>
    {['utilization', 'downtime'].includes(kind) && <><label>统计起日<input type="date" aria-label="统计起日" value={draft.window_date_from || ''} onChange={event => setDraft(old => ({ ...old, window_date_from: event.target.value }))} /></label>
      <label>止日<input type="date" aria-label="统计止日" value={draft.window_date_to || ''} onChange={event => setDraft(old => ({ ...old, window_date_to: event.target.value }))} /></label>
      <Button icon="search" aria-label="读取报表范围" onClick={submitFilter} /></>}
    {kind !== 'official-review' && <><label>搜索<input type="search" aria-label="搜索报表" value={draft.query || ''} onChange={event => setDraft(old => ({ ...old, query: event.target.value }))} onKeyDown={event => { if (event.key === 'Enter') submitFilter(); }} /></label>
      <Button icon="search" aria-label="搜索报表结果" onClick={submitFilter} />
      <label>排序<select aria-label="报表排序列" value={effectiveTable.sort || lastSort.current.field} disabled={request.loading || !response} onChange={event => setTable(old => ({ ...old, planRef, page: 1, sort: event.target.value, snapshot_ref: response.meta.snapshot_ref }))}>{columns.map(column => <option key={column.key} value={column.key}>{column.label}</option>)}</select></label>
      <label>顺序<select aria-label="报表排序方向" value={effectiveTable.direction || lastSort.current.direction} disabled={request.loading || !response} onChange={event => setTable(old => ({ ...old, planRef, page: 1, direction: event.target.value, snapshot_ref: response.meta.snapshot_ref }))}><option value="asc">升序</option><option value="desc">降序</option></select></label></>}
    {kind !== 'official-review' && <Button icon="refresh-cw" aria-label="刷新其他报表" busy={request.loading} onClick={reload} />}
    <Button transfer="export" busy={exported.busy} disabled={!response || request.loading || exported.stale} reason={exported.stale ? '当前报表数据已更新，请先刷新后再导出。' : response && !response.data.page.total ? '当前范围没有可导出的结果。' : ''} onClick={download}>导出 XLSX</Button></div></div>
    <ErrorBox error={request.error || exported.error} />{kind !== 'official-review' && (request.error || exported.error) && <Button icon="refresh-cw" onClick={reload}>刷新报表</Button>}{exported.notice && <p role="status">{exported.notice}</p>}{request.loading && <p role="status">正在读取报表…</p>}
    {response && <><p>{response.data.data_gaps.join(' ')}{response.data.scope.window_date_from ? ' 统计范围：' + response.data.scope.window_date_from + ' 至 ' + response.data.scope.window_date_to : ''}</p>
      <Table data={response.data} title={'当前筛选范围的' + optionLabels[kind]} empty={empty} /></>}
    <Page page={response ? response.data.page : { number: kind === 'official-review' ? reviewPage : effectiveTable.page, size: effectiveTable.size }} onChange={patch => setTable(old => kind === 'official-review' ? { ...old, planRef, ...patch, review_snapshot: snapshot } : { ...old, planRef, ...patch, snapshot_ref: response.meta.snapshot_ref })} busy={request.loading || !response} />
  </section>;
}

export { useExport };
export default Catalog;
