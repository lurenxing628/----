import React from './shared/runtime/react.js';
import C from './resource-contract.js';
import P from './ProcessContract.js';
import A from './ProcessActionContract.js';
import M from './ResourceTableFilterModel.js';
import S from './shared/session/command-session.js';
import APSProcessAPI from './ProcessAPI.js';
import { useQuery } from './shared/session/query.js';
import { useWriteBasis } from './shared/session/write-basis.js';
import { Button, Icon, Issues, EmptyState } from './ResourceControls.jsx';
import FileButtons from './ProcessControls.jsx';
import { scopeKeys as readScopeKeys } from './ProcessReadView.js';
import ResourceTableHeader from './ResourceTableHeader.jsx';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import { Pager as ResourceTablePager } from './ResourceTables.jsx';
import ProcessFileActions from './ProcessFileActions.jsx';
import ProcessCollectionActions from './ProcessCollectionActions.jsx';
import ProcessDetail from './ProcessDetail.jsx';

function Pipeline({ entity }) {
  const w = entity.workflow;
  return <div className="pipe" aria-label="工艺三阶段">
    {['route', 'source', 'hours'].map((key, index) => <React.Fragment key={key}>{index > 0 && <span className="pp-arr" />}<span className={'pp ' + (w[key].state === 'confirmed' ? 'done' : w[key].state === 'locked' ? 'lock' : 'warn')}>
      {({ route: '路线', source: '归属', hours: '工时' })[key]} · {P.workflowStateLabel(key, w[key].state)}</span></React.Fragment>)}
  </div>;
}
function TableEmpty({ loading, error, filtered, onClear, onRetry }) {
  if (loading) return <EmptyState kind="loading" title="正在读取零件工艺" />;
  if (error) return <EmptyState kind="error" error={error} action={<Button icon="refresh-cw" onClick={onRetry}>刷新</Button>} />;
  if (filtered) return <EmptyState kind="filtered" title="当前筛选没有匹配的零件" action={<Button icon="x" onClick={onClear}>清除筛选</Button>} />;
  return <EmptyState kind="empty" title="暂无零件工艺" />;
}
function ProcessTable({ entities, selected, setSelected, onOpen, onDelete, disabled, loading, error, scope, onSort, onFilter, matchingCount, onClear, onRetry }) {
  const allRef = React.useRef(null), visible = entities.map(row => row.ref);
  const table = React.useRef(null), [widths, setWidths] = React.useState(null);
  const selectedSet = new Set(selected), all = !!visible.length && visible.every(ref => selectedSet.has(ref));
  const width = column => widths ? widths[column.key] : column.width;
  React.useEffect(() => { if (allRef.current) allRef.current.indeterminate = !all && visible.some(ref => selectedSet.has(ref)); }, [entities, selected, all]);
  function resize(key, value) {
    if (disabled || !Number.isFinite(value)) return;
    const current = {};
    table.current.querySelectorAll('thead th[data-column]').forEach(cell => { current[cell.dataset.column] = cell.getBoundingClientRect().width; });
    setWidths({ ...current, [key]: Math.max(56, value) });
  }
  const sizing = widths ? { width: Object.values(widths).reduce((total, value) => total + value, 0), minWidth: 0 } :
    { minWidth: 234 + P.columns.reduce((total, column) => total + column.width, 0) };
  return <div className="wb-table-frame" data-sticky-head="true" data-sticky-actions="true"><table ref={table} className="tbl wb-table" aria-label="零件工艺列表" aria-busy={loading} style={{ ...sizing, tableLayout: 'fixed' }}><caption className="wb-visually-hidden">{'零件工艺列表'}</caption>
    <thead><tr><th scope="col" data-column="__selection" style={{ width: widths ? widths.__selection : 44 }}><input ref={allRef} type="checkbox" aria-label="全选当前页" checked={all} disabled={disabled || loading || !visible.length}
      onChange={event => setSelected(event.target.checked ? Array.from(new Set(selected.concat(visible))) : selected.filter(ref => !visible.includes(ref)))} /></th>
      {P.columns.map(column => { const sorted = scope.sort.find(row => row.field === column.key); return <th scope="col" key={column.key} data-column={column.key} style={{ width: width(column) }} aria-sort={sorted ? sorted.direction === 'asc' ? 'ascending' : 'descending' : 'none'}>
        <ResourceTableHeader column={column} kind="part" scope={scope} sort={sorted && sorted.field} direction={sorted && sorted.direction} sortActive={!!sorted}
          onSort={onSort} onFilter={rule => onFilter(column.key, rule)} filter={scope.column_filters[column.key]} matchingCount={matchingCount}
          width={width(column)} onResize={value => resize(column.key, value)} disabled={disabled} scopeTransform={A.facetScope} pageSize={50} />
      </th>; })}<th scope="col" className="wb-col-actions" data-column="__actions" style={{ width: widths ? widths.__actions : 190 }}>下一步 / 操作</th></tr></thead>
    <tbody>{entities.map(row => <tr key={row.ref} data-process-ref={row.ref}>
      <td><input type="checkbox" aria-label={'选择 ' + row.business_code} checked={selectedSet.has(row.ref)} disabled={disabled || loading} onChange={event => setSelected(event.target.checked ? selected.concat(row.ref) : selected.filter(ref => ref !== row.ref))} /></td>
      <td><Button className="lnk" disabled={disabled || loading} aria-label={'查看 ' + row.business_code} onClick={() => onOpen(row.ref)} style={{ whiteSpace: 'normal', overflowWrap: 'anywhere', textAlign: 'left' }}>{row.business_code}</Button></td>
      <td>{row.label}{row.issues.length > 0 && <Issues issues={row.issues} />}</td><td className="r">{row.relationships.operation_count}</td><td><Pipeline entity={row} /></td>
      <td className="wb-col-actions"><div className="wb-actions" style={{ flexWrap: 'wrap' }}><Button className="linkbtn" icon="arrow-right" disabled={disabled || loading} aria-label={'浏览步骤 ' + row.business_code} onClick={() => onOpen(row.ref)}>{({ route: '确认路线', source: '确认归属', hours: '填写工时', ready: '已就绪 · 汇总' })[row.workflow.stage]}</Button>
        <Button className="mini" icon="trash-2" disabled={disabled || loading} aria-label={'删除 ' + row.business_code} onClick={() => onDelete([row.ref])}>删除</Button></div></td>
    </tr>)}{!entities.length && <tr><td colSpan={P.columns.length + 2}><TableEmpty loading={loading} error={error} onClear={onClear} onRetry={onRetry}
      filtered={!!(scope.query || scope.stage || Object.keys(scope.column_filters).length)} /></td></tr>}</tbody>
  </table></div>;
}
// admittedContext 是父层 ResourceWorkspace.navigation 已准入的零件定位或浏览位置（恢复的排序已在 ProcessReadView 核过），这里直接用。
function ProcessWorkspace({ onCommitted, disabled = false, admittedContext, rememberEnabled = true }) {
  const restored = admittedContext && admittedContext.read_view;
  const restoredRef = restored ? restored.entity_ref : admittedContext && admittedContext.entity_ref;
  const [scope, setScope] = React.useState(() => restored ? restored.scope : { query: '', page: 1, size: 20, sort: [], column_filters: {} });
  const [search, setSearch] = React.useState(() => restored ? restored.scope.query : '');
  const [selected, setSelected] = React.useState(() => restored ? restored.selected_refs : []), [dialog, setDialog] = React.useState(() => restoredRef ? { ref: restoredRef, navigation: admittedContext } : null);
  const collectionCommand = S.useCommand(APSProcessAPI);
  const list = useQuery(signal => APSProcessAPI.listPage('part', scope, signal), [scope]);
  // 新增零件的依据归列表读取：新增窗刷新成功即向它发布，刷新失败也记在它身上，关窗重开仍按它取票。
  const createBasis = useWriteBasis(collectionCommand.ledger, list.result);
  const data = list.result && list.result.data, counts = data && data.metrics.counts;
  const createContext = createBasis.current && createBasis.current.data.create_context;
  const effectiveScope = list.result ? { ...scope, page: data.page.number, snapshot_ref: list.result.meta.snapshot_ref } : scope;
  const savedScope = Object.fromEntries(readScopeKeys.filter(key => effectiveScope[key] !== undefined).map(key => [key, effectiveScope[key]]));
  WorkbenchPageContext.useSnapshot({ source: 'production', kind: 'part', read_view: { scope: savedScope, selected_refs: selected,
    entity_ref: dialog && !dialog.mode && !dialog.fileKind ? dialog.ref : null } },
    rememberEnabled && !!data && !list.loading && !list.error
    && (!dialog || !dialog.mode && !dialog.fileKind && data.entities.some(row => row.ref === dialog.ref)));
  const filter = patch => { if (!disabled) setScope(current => ({ ...current, ...patch, page: 1, snapshot_ref: undefined })); };
  const clearFilters = () => { setSearch(''); filter({ query: '', stage: undefined, column_filters: {} }); };
  function sortBy(key, direction) {
    const next = scope.sort.filter(item => item.field !== key);
    if (direction) { const index = scope.sort.findIndex(item => item.field === key); next.splice(index < 0 ? next.length : index, 0, { field: key, direction }); }
    filter({ sort: next });
  }
  function columnFilter(key, rule) {
    const filters = M.rules(scope.column_filters);
    if (rule === null) delete filters[key]; else filters[key] = rule;
    filter({ column_filters: filters });
  }
  function committed(receipt) {
    setScope(current => ({ ...current, page: 1, snapshot_ref: undefined }));
    const removed = new Set(C.removedRefs(receipt));
    if (removed.size) setSelected(current => current.filter(ref => !removed.has(ref)));
    onCommitted(receipt);
  }
  function action(mode, refs = selected, fileKind) {
    if (!data || blocked || list.loading) return;
    setDialog({ mode, fileKind, refs, scope: A.scope(effectiveScope), snapshot_ref: list.result.meta.snapshot_ref, page_size: data.page.size });
  }
  const activeStage = effectiveScope.stage === undefined ? '' : effectiveScope.stage;
  const blocked = disabled || !!dialog;
  return <div className="process-workspace wb-fill-viewport" data-process-workspace>
    <div className="statline wb-metrics" style={{ '--wb-columns': 4 }}>
      {[['total', '零件总数', 'primary'], ['source', '待定归属', 'warn'], ['hours', '待填工时', 'warn'], ['ready', '已就绪', 'ok']].map(([key, label, tone]) =>
        <div key={key} className="stat wb-metric" data-tone={tone}><span className="sl wb-metric-label">{label}</span><span className="sv wb-metric-value">{counts ? counts[key] : '未读取'}</span></div>)}
    </div>
    <div className="process-list-controls"><div className="subtabs" role="group" aria-label="按工艺阶段筛选">{P.stages.map(([stage, label, key]) => <Button key={key} className={'subtab' + (activeStage === stage ? ' on' : '')}
      aria-pressed={activeStage === stage} disabled={blocked} onClick={() => filter({ stage: stage === '' ? undefined : stage })}>{label} <span className="cnt">{counts ? counts[key] : '…'}</span></Button>)}</div>
    <form className="toolbar" onSubmit={event => { event.preventDefault(); if (!blocked) filter({ query: search }); }}>
      <label className="search"><span className="ic"><Icon name="search" /></span><input type="search" aria-label="搜索图号、名称、路线" placeholder="搜索图号、名称、路线…" value={search} disabled={blocked} onChange={event => setSearch(event.target.value)} /></label>
      <Button type="submit" icon="search" disabled={blocked}>搜索</Button><Button icon="refresh-cw" aria-label="刷新工艺列表" disabled={blocked} busy={list.loading} onClick={() => filter({})} />
      <span className="tb-spacer" /><div className="wb-actions" style={{ flexWrap: 'wrap' }}>
        <FileButtons disabled={blocked || list.loading || !data}
          onAction={(kind, mode) => action(mode, selected, kind)} />
        <Button icon="plus" className="btn primary" disabled={blocked || list.loading} reason={A.createReason(createContext)} onClick={() => action('create')}>新增零件</Button>
      </div>
    </form>
    <div className="toolbar"><span className="muted" aria-live="polite">已选 <b data-process-selection-count>{selected.length}</b> 项{selected.some(ref => !data || !data.entities.some(row => row.ref === ref)) ? ' · 含非当前页记录' : ''}</span>
      <Button icon="x" aria-label="清除所有选择" disabled={blocked || !selected.length} onClick={() => setSelected([])}>清除选择</Button>
      <Button icon="trash-2" className="btn danger" disabled={blocked || list.loading || !data || !selected.length} onClick={() => action('bulk')}>批量删除</Button>
    </div></div>
    {list.result && <Issues issues={list.result.warnings} />}
    <ProcessTable entities={data ? data.entities : []} selected={selected} setSelected={setSelected} onOpen={ref => setDialog({ ref })} onDelete={refs => action('bulk', refs)}
      disabled={blocked} loading={list.loading} error={list.error} scope={effectiveScope} onSort={sortBy} onFilter={columnFilter} matchingCount={data && data.page.total}
      onClear={clearFilters} onRetry={() => filter({})} />
    <ResourceTablePager page={data ? data.page : { number: effectiveScope.page, size: effectiveScope.size }} disabled={blocked || list.loading || !data} onSize={size => filter({ size })}
      onPage={page => setScope(current => ({ ...current, page, snapshot_ref: list.result.meta.snapshot_ref }))} />
    {dialog && (dialog.fileKind ? <ProcessFileActions kind={dialog.fileKind} mode={dialog.mode} request={dialog} disabled={disabled} onCommitted={committed} onClose={() => setDialog(null)} /> :
      dialog.mode ? <ProcessCollectionActions request={dialog} command={collectionCommand} basis={createBasis} disabled={disabled} onCommitted={committed} onClose={() => setDialog(null)} onOpen={(ref, initialDetail) => setDialog({ ref, initialDetail })} /> :
      <ProcessDetail key={dialog.ref} partRef={dialog.ref} initialDetail={dialog.initialDetail} disabled={disabled} onCommitted={committed} onClose={() => setDialog(null)}
        navigationReadOnly={!!dialog.navigation} initialStage={dialog.navigation && dialog.navigation.stage}
        templateOperationRef={dialog.navigation && dialog.navigation.template_operation_ref} templateExternalGroupRef={dialog.navigation && dialog.navigation.template_external_group_ref} />)}
  </div>;
}

export { ProcessWorkspace };
export default ProcessWorkspace;
