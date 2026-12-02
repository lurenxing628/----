import React from './shared/runtime/react.js';
import B from './BatchContract.js';
import S from './shared/session/command-session.js';
import APSBatchAPI from './BatchAPI.js';
import { useQuery, useSnapshotTicket } from './shared/session/query.js';
import { useWriteBasis } from './shared/session/write-basis.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import { isEntityNotFound, useSubjectLifecycle } from './shared/session/subject-lifecycle.js';
import { Button, Modal, ErrorBox, Icon, Pager, Field } from './ResourceControls.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import BatchDetail from './BatchDetail.jsx';
import BatchTable from './BatchTable.jsx';
import BatchForms from './BatchForms.jsx';
import BatchOperationEditor from './BatchOperationEditor.jsx';
import BatchMaterialEditor from './BatchMaterialEditor.jsx';
import BatchFiles from './BatchFiles.jsx';
import { failure, object, ref48 } from './shared/contract/kit.js';

const defaults = { query: '', page: 1, size: 20, sort: 'business_code', direction: 'asc', column_filters: {} };
const emptyBulk = { priority: '', due_date: '', remark: '' };
const scopeKeys = ['query', 'page', 'size', 'sort', 'direction', 'column_filters', 'status', 'ready_status', 'focus', 'batch_ids'];
// 查看范围读不进来时页面会退回默认范围，提示按“发生了什么 → 哪些没变 → 点哪里”写。
const refilter = '请点「清除全部筛选」重新查询。', fallbackList = '，已按默认范围显示批次列表。';
function readScope(value) {
  if (!object(value) || Object.keys(value).some(key => !scopeKeys.includes(key))) throw failure('查看范围里有不支持的项。' + refilter);
  const scope = { ...defaults, ...value };
  const sorts = B.columns.map(row => row[0]).filter(key => key !== 'progress');
  if (typeof scope.query !== 'string' || scope.query.length > 200 || !Number.isSafeInteger(scope.page) || scope.page < 1 || scope.page > 1000000
      || !Number.isSafeInteger(scope.size) || scope.size < 1 || scope.size > 100 || !sorts.includes(scope.sort) || !['asc', 'desc'].includes(scope.direction)
      || ![undefined, null, '', ...B.statuses.map(row => row[0])].includes(scope.status)
      || ![undefined, null, '', ...B.ready.map(row => row[0])].includes(scope.ready_status)
      || ![undefined, null, '', 'gaps', 'unready'].includes(scope.focus)) throw failure('查看范围或页码不正确。' + refilter);
  if (scope.batch_ids != null && (!Array.isArray(scope.batch_ids) || scope.batch_ids.some(key => typeof key !== 'string' || !key)))
    throw failure('要定位的批次清单不正确。' + refilter);
  if (!object(scope.column_filters) || Object.keys(scope.column_filters).some(key => !sorts.includes(key))) throw failure('列筛选条件里有不支持的列。' + refilter);
  for (const values of Object.values(scope.column_filters)) {
    if (!Array.isArray(values) || values.length > 5000 || values.some(value => value !== null && typeof value !== 'string'
        && !(typeof value === 'number' && Number.isFinite(value) && Math.abs(value) <= Number.MAX_SAFE_INTEGER))) throw failure('列筛选的取值不正确。' + refilter);
  }
  const result = {};
  for (const [key, item] of Object.entries(scope)) {
    if (item !== undefined) result[key] = item;
  }
  return result;
}
// 键集、定位与恢复查看的互斥、return_to 信封已由 WorkbenchNavigation.admit 按受控导航声明准入；这里核对取值。
// 返回入口和其他页面一样放在顶层 return_to：排产检查只带 view（回去时恢复排产页自己的状态），值班台带上离开时的 context。
function readContext(context) {
  // 侧栏直接进入时 main.jsx 传空对象，按默认范围显示。
  if (!Object.keys(context).length) return { scope: { ...defaults }, selected: [], opened: null, sort: null, returnTarget: null };
  if (context.entity_ref !== undefined && !ref48(context.entity_ref)) throw failure('要打开的批次已失效' + fallbackList);
  const view = context.read_view;
  if (view !== undefined && (!object(view) || Object.keys(view).some(key => !['scope', 'selected_refs', 'entity_ref', 'sort_state'].includes(key))))
    throw failure('上次的查看状态无法恢复' + fallbackList);
  const scope = readScope(view ? view.scope : { ...defaults, focus: context.focus, batch_ids: context.batchIds });
  const selected = view && view.selected_refs !== undefined ? view.selected_refs : [];
  if (!Array.isArray(selected) || !selected.every(ref48) || new Set(selected).size !== selected.length) throw failure('上次勾选的批次已失效' + fallbackList);
  const located = context.entity_ref !== undefined ? context.entity_ref : context.batch_ref !== undefined ? context.batch_ref : null;
  const opened = view && view.entity_ref !== undefined ? view.entity_ref : located;
  if (opened !== null && !ref48(opened)) throw failure('上次打开的批次已失效' + fallbackList);
  if (context.batch_ref !== undefined && context.batch_ref !== opened) throw failure('批次来源已失效' + fallbackList);
  const sort = view && view.sort_state !== undefined ? view.sort_state : null;
  if (sort !== null && (!object(sort) || Object.keys(sort).some(key => !['key', 'direction'].includes(key))
      || sort.key !== scope.sort || sort.direction !== scope.direction)) throw failure('批次排序状态与范围不一致。');
  return { scope, selected, opened, sort, returnTarget: context.return_to === undefined ? null : context.return_to };
}
function BatchWorkspace({ initialContext, onNav }) {
  const [initial] = React.useState(() => { try { return readContext(initialContext); } catch (error) { return { ...readContext({}), error }; } });
  const command = S.useCommand(APSBatchAPI);
  const [scope, setScope] = React.useState(initial.scope);
  const [query, setQuery] = React.useState(initial.scope.query), [selected, setSelected] = React.useState(initial.selected);
  const [opened, setOpened] = React.useState(initial.opened);
  // 打开批次的主体生命周期，何时退役见 retireOpened。
  const batch = useSubjectLifecycle(opened);
  const [dialog, setDialog] = React.useState(null), [error, setError] = React.useState(null);
  const bulkGuardId = React.useId();
  // 批量修改、删除、复制与工序更新的预检都由这里发布，确认窗只展示这一份并按 confirmable 决定能否确认；
  // 确认被明确拒绝时预检会话按票撤下它，窗内不再自存一份资格。窗内没有重新预检的入口，关窗后重新核对。
  const previewSession = usePublishedPreview({ intent: command, guardOwner: bulkGuardId, getSubject: () => opened,
    tokenOf: value => value.write_context.write_token });
  const [selecting, setSelecting] = React.useState(false);
  const busy = previewSession.loading || selecting;
  const [revision, setRevision] = React.useState(0), [sort, setSort] = React.useState(initial.sort), [bulk, setBulk] = React.useState(emptyBulk);
  const bulkGuard = WorkbenchGuards.useDirtyGuard({ owner: bulkGuardId, dirty: (!!dialog && dialog.type === 'bulk' && Object.values(bulk).some(Boolean)) || previewSession.loading,
    message: previewSession.loading ? '正在预检批次变更，离开会中断本次核对。' : '批量修改条件尚未确认，离开会放弃本次修改。' });
  const list = useQuery(signal => APSBatchAPI.listPage(scope, signal), [scope, revision], { enabled: !initial.error });
  // 打开的批次由这里按 batchRef 读取：详情页和各编辑弹窗都从同一份写入依据取资料，弹窗里刷新成功就把整份批次详情发布回来。
  const detail = useQuery(signal => APSBatchAPI.detail(opened, signal), [opened, revision], { enabled: opened !== null });
  // 新增依据归列表读取，批次详情归详情读取；两个持有者共用本会话的拒绝登记表。
  const createBasis = useWriteBasis(command.ledger, list.result), detailBasis = useWriteBasis(command.ledger, detail.result);
  // 打开批次的权威详情读到 404：立刻停供新写（各编辑器按 batch.retired 锁住保存）、移出勾选、丢掉旧快照重读列表。
  // 没有弹窗就退出详情；有弹窗时先留着弹窗里的退役原因、回执与重放入口，关窗（close）时再退出，免得 reset 掉用户正在核对的界面。
  function retireOpened(problem) {
    batch.retire();
    setSelected(current => current.filter(ref => ref !== opened));
    setScope(current => ({ ...current, snapshot_ref: undefined }));
    if (!dialog) { setOpened(null); setError(problem); }
  }
  // 重读打开批次的详情失败都交到这里（弹窗里刷新、工序更新预检前续详情票）：404 退役批次，其余失败记在详情写入依据上（编辑器据此锁住保存、提示再刷新）。
  function onBatchDetailFailure(problem) {
    if (isEntityNotFound(problem)) retireOpened(problem); else detailBasis.fail();
  }
  React.useLayoutEffect(() => { if (isEntityNotFound(detail.error)) retireOpened(detail.error); }, [detail.error]);
  const data = list.result && list.result.data, snapshot = list.result && list.result.meta.snapshot_ref;
  // 预检要交的读快照票由这里按动作持有，子组件不交票：批量修改、复制、删除（含详情页发起的删除）与批次文件用列表票，
  // 工序更新用打开批次的详情票。两张票各自只接收本范围的新读取，过期后各按本范围续票（refreshList / refreshDetail）。
  // 分页、全选与列筛选仍用列表当前读到的 snapshot。
  const listTicket = useSnapshotTicket(snapshot, refreshList);
  const detailTicket = useSnapshotTicket(detailBasis.current && detailBasis.current.meta.snapshot_ref, refreshDetail);
  // 确认被明确判过期，说明签出这份确认票所依据的读快照也过期了：给实际打开的确认窗签票所用的那张票记待续，
  // 下一次预检（含关窗重开批次文件后的首次上传）先续票、只发一次。
  React.useEffect(() => {
    if (!command.stale || !dialog) return;
    if (dialog.type === 'preview') dialog.ticket.markStale();
    else if (dialog.type === 'files') listTicket.markStale();
  }, [command.stale, dialog, listTicket]);
  const effectiveScope = data ? { ...scope, page: data.page.number } : scope;
  const entityRefs = React.useMemo(() => data ? new Set(data.entities.map(row => row.ref)) : null, [data]);
  const blocked = !!initial.error || command.busy || busy || !!dialog;
  const rememberedScope = Object.fromEntries(scopeKeys.filter(key => effectiveScope[key] !== undefined).map(key => [key, effectiveScope[key]]));
  WorkbenchPageContext.useSnapshot({ read_view: { scope: rememberedScope, selected_refs: selected, entity_ref: opened, sort_state: sort },
    ...(initial.returnTarget ? { return_to: initial.returnTarget } : {}) },
    !!data && command.phase === 'idle' && !busy && !dialog
    && (!opened || entityRefs.has(opened)));
  function filter(patch) { setScope(current => ({ ...current, ...patch, page: 1, snapshot_ref: undefined })); }
  function clearFilters() { setQuery(''); filter({ query: '', status: undefined, ready_status: undefined, column_filters: {}, focus: undefined, batch_ids: undefined }); }
  function close() {
    if (command.busy) return;
    if (!command.reset()) return;
    previewSession.clear(); setDialog(null); setBulk(emptyBulk); setError(null);
    if (batch.retired) setOpened(null);
  }
  async function closeBulk() { if (!busy && await WorkbenchGuards.confirmLeave({ owner: bulkGuard })) close(); }
  function committed(receipt) {
    // 只有删除类回执（批量删除、文件导入）带 deleted_refs。
    const deleted = receipt.data.deleted_refs === undefined ? [] : receipt.data.deleted_refs;
    if (deleted.length) {
      const deletedSet = new Set(deleted);
      setSelected(current => current.filter(ref => !deletedSet.has(ref)));
      if (deletedSet.has(opened)) setOpened(null);
    }
    setRevision(current => current + 1); filter({});
  }
  // 列表票续票：按当前列表的筛选、排序与每页条数另读第 1 页（列表签票范围不含页码），不翻动用户正在看的那一页。
  async function refreshList(signal) {
    return (await APSBatchAPI.list({ ...scope, page: 1, snapshot_ref: undefined }, signal)).meta.snapshot_ref;
  }
  // 详情票续票：重读打开的批次，整份详情发布给详情写入依据（详情页与各编辑窗随之换新，按钮按新的能力判断），再用它的读快照预检。
  // 读取失败交给 onBatchDetailFailure；读取被取消不算失败。
  async function refreshDetail(signal) {
    try {
      const fresh = await APSBatchAPI.detail(opened, signal);
      detailBasis.publish(fresh);
      return fresh.meta.snapshot_ref;
    } catch (problem) {
      if (problem.name !== 'AbortError') onBatchDetailFailure(problem);
      throw problem;
    }
  }
  // 弹窗都经 close 复位命令后才关闭，没有弹窗时命令必为空闲，开窗与预检开始都不再清命令；确认窗记下签票所用的那张读票，确认被判过期时给它记待续。
  function preview(action, input) {
    if (command.busy || busy) return;
    setError(null);
    const ticket = action === 'sync' ? detailTicket : listTicket;
    return previewSession.run(async (signal, { isCurrent }) => {
      const raw = await ticket.withFresh(snap => APSBatchAPI.preview(action, action === 'sync' ? opened : null, input, scope, snap, signal), { isAlive: isCurrent, signal });
      return raw ? raw.data : undefined;
    }, { onCommit: value => setDialog({ type: 'preview', preview: value, ticket }), onError: setError });
  }
  async function selectFiltered() {
    if (blocked || !snapshot) return;
    setSelecting(true); setError(null);
    try { const refs = (await APSBatchAPI.selection({ ...scope, snapshot_ref: snapshot })).data.refs;
      setSelected(current => Array.from(new Set(current.concat(refs))));
    } catch (error) { setError(error); } finally { setSelecting(false); }
  }
  function sortBy(key) {
    const next = !sort || sort.key !== key ? { key, direction: 'asc' } : sort.direction === 'asc' ? { key, direction: 'desc' } : null;
    setSort(next); filter(next ? { sort: next.key, direction: next.direction } : { sort: 'business_code', direction: 'asc' });
  }
  // 没有返回入口时是从侧栏直接进来的，按钮是去下一步而不是返回。
  const returnTarget = initial.returnTarget;
  const openEditor = creating => setDialog({ type: 'base', creating });
  const deletion = entity => preview('bulk', { action: 'delete', refs: [entity.ref], patch: {} });
  const columnFilterCount = Object.keys(scope.column_filters).length;
  return <div className="plana batch-workspace wb-fill-viewport" data-batch-workspace>
    <ErrorBox error={initial.error || error} />{busy && <p role="status">正在核对批次资料…</p>}
    {opened ? <BatchDetail read={detail} result={detailBasis.current} onBack={() => setOpened(null)} onEdit={() => openEditor(false)} onDelete={deletion} disabled={blocked}
      onMaterials={() => setDialog({ type: 'materials' })}
      onOperation={operationRef => setDialog({ type: 'operation', operationRef })} onSync={() => preview('sync', {})} /> : <>
      <div className="batch-list-controls"><form className="toolbar" onSubmit={event => { event.preventDefault(); if (!blocked) filter({ query }); }}><h2 className="wb-page-title">批次列表</h2>
        <label className="search"><Icon name="search" /><input type="search" aria-label="搜索批次号、图号、零件名" placeholder="搜索批次号、图号、零件名…" value={query} disabled={blocked} onChange={event => setQuery(event.target.value)} /></label>
        <Button type="submit" icon="search" disabled={blocked}>搜索</Button><Button icon="filter" disabled={blocked} onClick={() => setDialog({ type: 'filters' })}>筛选</Button>
        <Button icon="refresh-cw" aria-label="刷新批次列表" disabled={blocked} onClick={() => filter({})} /><span className="tb-spacer" />
        <Button transfer="import" disabled={blocked || !snapshot} onClick={() => setDialog({ type: 'files', mode: 'import', scope })}>批量导入</Button>
        <Button transfer="export" disabled={blocked || !snapshot} onClick={() => setDialog({ type: 'files', mode: 'export', scope })}>批量导出</Button>
        <Button icon="plus" className="btn primary" disabled={blocked || !data} onClick={() => openEditor(true)}>新增批次</Button>
      </form>
      <div className="toolbar">{[['status', B.statuses], ['ready_status', B.ready]].map(([key]) => scope[key] && <Button key={key} icon="x" disabled={blocked} onClick={() => filter({ [key]: undefined })}>{B.label(key, scope[key])}</Button>)}
        {columnFilterCount > 0 && <span>列筛选 {columnFilterCount} 项</span>}
        {(scope.focus || scope.batch_ids) && <span>已定位{scope.focus === 'gaps' ? '工序缺项' : scope.focus === 'unready' ? '未齐套' : '指定批次'}</span>}
        <Button icon="x" disabled={blocked} onClick={clearFilters}>清除全部筛选</Button>
        {onNav && <Button icon={returnTarget ? 'arrow-left' : 'arrow-right'} disabled={blocked} onClick={() => returnTarget
          ? onNav(returnTarget.view, returnTarget.context)
          : onNav('run', selected.length > 0 ? { scope: { source: 'production', batch_refs: selected } } : {})}>{!returnTarget ? '下一步 · 去排产' : returnTarget.view === 'dashboard' ? '返回值班台' : '返回排产'}</Button>}</div></div>
      <BatchTable rows={data ? data.entities : []} scope={scope} selected={selected} setSelected={setSelected} onOpen={setOpened} onDelete={deletion}
        onSort={sortBy} onFilter={field => setDialog({ type: 'column', field, scope: { ...scope, snapshot_ref: snapshot } })} onClear={clearFilters} onRetry={() => filter({})} error={list.error} loading={list.loading} disabled={blocked || list.loading} />
      <Pager page={data ? data.page : { number: scope.page, size: scope.size }} sizes={Array.from(new Set([20, 50, 100, data ? data.page.size : scope.size])).sort((a, b) => a - b)} unit="个批次" label="" sizeLabel="每页条数" showPageJump disabled={blocked || !data} busy={list.loading} onSize={size => filter({ size })} onPage={page => setScope(current => ({ ...current, page, snapshot_ref: snapshot }))} />
      <div className="toolbar batch-selection"><span>已选 {selected.length} 个批次{selected.some(ref => !entityRefs || !entityRefs.has(ref)) ? ' · 含非当前页记录' : ''}</span>
        <Button onClick={selectFiltered} disabled={blocked || !snapshot}>全选当前筛选</Button><Button icon="x" disabled={blocked || !selected.length} onClick={() => setSelected([])}>清除选择</Button>
        <Button icon="square-pen" disabled={blocked || !selected.length} onClick={() => setDialog({ type: 'bulk' })}>批量修改</Button>
        <Button icon="copy" disabled={blocked || !selected.length} onClick={() => preview('bulk', { action: 'copy', refs: selected, patch: {} })}>复制所选</Button>
        <Button icon="trash-2" className="btn danger" disabled={blocked || !selected.length} onClick={() => preview('bulk', { action: 'delete', refs: selected, patch: {} })}>删除所选</Button></div>
    </>}
    {dialog && dialog.type === 'base' && <BatchForms.BaseEditor creating={dialog.creating} basis={dialog.creating ? createBasis : detailBasis} onReadFailure={dialog.creating ? createBasis.fail : onBatchDetailFailure}
      subjectRetired={batch.retired} command={command} onClose={close} onCommitted={committed} />}
    {dialog && dialog.type === 'operation' && <BatchOperationEditor operationRef={dialog.operationRef} basis={detailBasis} onReadFailure={onBatchDetailFailure} subjectRetired={batch.retired} command={command} onClose={close} onCommitted={committed} />}
    {dialog && dialog.type === 'materials' && <BatchMaterialEditor basis={detailBasis} onReadFailure={onBatchDetailFailure} subjectRetired={batch.retired} command={command} onClose={close} onCommitted={committed} />}
    {dialog && dialog.type === 'preview' && <BatchForms.Preview preview={dialog.preview} confirmable={previewSession.value === dialog.preview} command={command} onClose={close} onCommitted={committed} />}
    {dialog && dialog.type === 'files' && <BatchFiles mode={dialog.mode} scope={dialog.scope} selected={selected} ticket={listTicket} command={command} onClose={close} onCommitted={committed} />}
    {dialog && dialog.type === 'column' && <BatchTable.ColumnFilter scope={dialog.scope} field={dialog.field} onClose={close} onApply={values => {
      const filters = { ...scope.column_filters }; if (values === undefined) delete filters[dialog.field]; else filters[dialog.field] = values; filter({ column_filters: filters }); close();
    }} />}
    {dialog && dialog.type === 'filters' && <Modal title="筛选批次" icon="filter" onClose={close} footer={<Button onClick={close}>完成</Button>}><div className="modal-b form batch-fields">
      {[['status', '状态', B.statuses], ['ready_status', '齐套显示', B.ready]].map(([key, label, options]) => <Field label={label} key={key}><select value={scope[key] == null ? '' : scope[key]} onChange={event => filter({ [key]: event.target.value === '' ? undefined : event.target.value })}>
        <option value="">全部</option>{options.map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></Field>)}
    </div></Modal>}
    {dialog && dialog.type === 'bulk' && <Modal title="批量修改批次" icon="square-pen" guardOwner={bulkGuard} locked={busy} onClose={close} footer={<><Button onClick={closeBulk} disabled={busy}>取消</Button>
      <Button icon="check" disabled={busy} onClick={() => preview('bulk', { action: 'update', refs: selected, patch: Object.fromEntries(Object.entries(bulk).filter(([, value]) => value !== '')) })}>预览变更</Button></>}>
      <div className="modal-b form batch-fields"><Field label="批量优先级"><select value={bulk.priority} disabled={busy} onChange={event => setBulk({ ...bulk, priority: event.target.value })}><option value="">不修改</option>{B.priority.map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></Field>
        <Field label="批量交期"><input type="date" value={bulk.due_date} disabled={busy} onChange={event => setBulk({ ...bulk, due_date: event.target.value })} /></Field><Field label="批量备注"><input value={bulk.remark} disabled={busy} onChange={event => setBulk({ ...bulk, remark: event.target.value })} /></Field><ErrorBox error={error} /></div>
    </Modal>}
  </div>;
}

export { BatchWorkspace };
export default BatchWorkspace;
