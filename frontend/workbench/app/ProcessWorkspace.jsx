import React from './shared/runtime/react.js';
import C from './resource-contract.js';
import P from './ProcessContract.js';
import A from './ProcessActionContract.js';
import F from './ProcessFileContract.js';
import M from './ResourceTableFilterModel.js';
import S from './shared/session/command-session.js';
import APSProcessAPI from './ProcessAPI.js';
import { useQuery } from './shared/session/query.js';
import { useWriteBasis } from './shared/session/write-basis.js';
import { useWriteSettlement } from './shared/session/write-settlement.js';
import { Button, Icon, Issues, EmptyState } from './ResourceControls.jsx';
import FileButtons from './ProcessControls.jsx';
import { scopeKeys as readScopeKeys } from './ProcessReadView.js';
import ResourceTableHeader from './ResourceTableHeader.jsx';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import { equal } from './shared/contract/kit.js';
import { Pager as ResourceTablePager } from './ResourceTables.jsx';
import ProcessFileActions from './ProcessFileActions.jsx';
import ProcessCollectionActions from './ProcessCollectionActions.jsx';
import ProcessOpTypeMatchDialog from './ProcessOpTypeMatchDialog.jsx';
import ProcessSupplierReassignDialog from './ProcessSupplierReassignDialog.jsx';
import ProcessDetail from './ProcessDetail.jsx';
import { SavedNotice } from './ResourceForms.jsx';

const PROCESS_FIXED_WIDTHS = { selection: 44, actions: 190 };

function Pipeline({ entity }) {
  const w = entity.workflow;
  return (
    <div className="pipe" aria-label="工艺三阶段">
      {['route', 'source', 'hours'].map((key, index) => (
        <React.Fragment key={key}>
          {index > 0 && <span className="pp-arr" />}
          <span
            className={'pp ' + (w[key].state === 'confirmed' ? 'done' : w[key].state === 'locked' ? 'lock' : 'warn')}
          >
            {{ route: '路线', source: '归属', hours: '工时' }[key]} · {P.workflowStateLabel(key, w[key].state)}
          </span>
        </React.Fragment>
      ))}
    </div>
  );
}
function TableEmpty({ loading, error, filtered, onClear, onRetry }) {
  if (loading) return <EmptyState kind="loading" title="正在读取零件工艺" />;
  if (error)
    return (
      <EmptyState
        kind="error"
        error={error}
        action={
          <Button icon="refresh-cw" onClick={onRetry}>
            刷新
          </Button>
        }
      />
    );
  if (filtered)
    return (
      <EmptyState
        kind="filtered"
        title="当前筛选没有匹配的零件"
        action={
          <Button icon="x" onClick={onClear}>
            清除筛选
          </Button>
        }
      />
    );
  return <EmptyState kind="empty" title="暂无零件工艺" />;
}
function ProcessTable({
  entities,
  pageRefs,
  selected,
  setSelected,
  onOpen,
  onDelete,
  disabled,
  loading,
  error,
  scope,
  onSort,
  onFilter,
  matchingCount,
  onClear,
  onRetry,
}) {
  const allRef = React.useRef(null),
    visible = entities.map((row) => row.ref);
  const table = React.useRef(null),
    [widths, setWidths] = React.useState(null);
  const selectedSet = new Set(selected),
    all = !!visible.length && visible.every((ref) => selectedSet.has(ref));
  const width = (column) => (widths ? widths[column.key] : column.width);
  React.useEffect(() => {
    if (allRef.current) allRef.current.indeterminate = !all && visible.some((ref) => selectedSet.has(ref));
  }, [entities, selected, all]);
  function resize(key, value) {
    if (disabled || !Number.isFinite(value)) return;
    const current = {};
    table.current.querySelectorAll('thead th[data-column]').forEach((cell) => {
      current[cell.dataset.column] = cell.getBoundingClientRect().width;
    });
    setWidths({ ...current, [key]: Math.max(56, value) });
  }
  const sizing = widths
    ? { width: Object.values(widths).reduce((total, value) => total + value, 0), minWidth: 0 }
    : {
        minWidth:
          PROCESS_FIXED_WIDTHS.selection +
          PROCESS_FIXED_WIDTHS.actions +
          P.columns.reduce((total, column) => total + column.width, 0),
      };
  return (
    <div className="wb-table-frame" data-sticky-head="true" data-sticky-actions="true">
      <table
        ref={table}
        className="tbl wb-table"
        aria-label="零件工艺列表"
        aria-busy={loading}
        style={{ ...sizing, tableLayout: 'fixed' }}
      >
        <caption className="wb-visually-hidden">{'零件工艺列表'}</caption>
        <thead>
          <tr>
            <th
              scope="col"
              data-column="__selection"
              style={{ width: widths ? widths.__selection : PROCESS_FIXED_WIDTHS.selection }}
            >
              <input
                ref={allRef}
                type="checkbox"
                aria-label="全选当前页"
                checked={all}
                disabled={disabled || loading || !visible.length}
                onChange={(event) =>
                  setSelected(
                    event.target.checked
                      ? Array.from(new Set(selected.concat(visible)))
                      : selected.filter((ref) => !pageRefs.has(ref)),
                  )
                }
              />
            </th>
            {P.columns.map((column) => {
              const sorted = scope.sort.find((row) => row.field === column.key);
              return (
                <th
                  scope="col"
                  key={column.key}
                  data-column={column.key}
                  style={{ width: width(column) }}
                  aria-sort={sorted ? (sorted.direction === 'asc' ? 'ascending' : 'descending') : 'none'}
                >
                  <ResourceTableHeader
                    column={column}
                    kind="part"
                    scope={scope}
                    sort={sorted && sorted.field}
                    direction={sorted && sorted.direction}
                    sortActive={!!sorted}
                    onSort={onSort}
                    onFilter={(rule) => onFilter(column.key, rule)}
                    filter={scope.column_filters[column.key]}
                    matchingCount={matchingCount}
                    width={width(column)}
                    onResize={(value) => resize(column.key, value)}
                    disabled={disabled}
                    scopeTransform={A.facetScope}
                    pageSize={50}
                  />
                </th>
              );
            })}
            <th
              scope="col"
              className="wb-col-actions"
              data-column="__actions"
              style={{ width: widths ? widths.__actions : PROCESS_FIXED_WIDTHS.actions }}
            >
              下一步 / 操作
            </th>
          </tr>
        </thead>
        <tbody>
          {entities.map((row) => {
            const pending = P.pendingCountItems(row.relationships.pending_counts);
            // 有“无人承接”的零件按它标色，其余待选按警示色。
            const worst = pending.length ? pending.find((item) => item.tone === 'danger') || pending[0] : null;
            const checked = selectedSet.has(row.ref);
            return (
              <tr
                key={row.ref}
                data-selected={checked}
                data-process-ref={row.ref}
                data-process-pending-choice={worst === null ? undefined : pending.map((item) => item.code).join(' ')}
                style={P.pendingRowStyle(worst)}
              >
                <td>
                  <input
                    type="checkbox"
                    aria-label={'选择 ' + row.business_code}
                    checked={checked}
                    disabled={disabled || loading}
                    onChange={(event) =>
                      setSelected(
                        event.target.checked ? selected.concat(row.ref) : selected.filter((ref) => ref !== row.ref),
                      )
                    }
                  />
                </td>
                <td>
                  <Button
                    className="lnk"
                    disabled={disabled || loading}
                    aria-label={'查看 ' + row.business_code}
                    onClick={() => onOpen(row.ref)}
                    style={{ whiteSpace: 'normal', overflowWrap: 'anywhere', textAlign: 'left' }}
                  >
                    {row.business_code}
                  </Button>
                </td>
                <td>
                  {row.label}
                  {row.issues.length > 0 && <Issues issues={row.issues} />}
                </td>
                <td className="r">{row.relationships.operation_count}</td>
                <td>
                  <Pipeline entity={row} />
                  {worst !== null && (
                    <div
                      style={{ display: 'flex', flexWrap: 'wrap', gap: 6, marginTop: 4 }}
                      data-process-pending-badges
                    >
                      {pending.map((item) => (
                        <span key={item.code} className={'pill ' + item.tone} data-process-pending={item.code}>
                          <span className="dot" />
                          {item.text}
                        </span>
                      ))}
                    </div>
                  )}
                </td>
                <td className="wb-col-actions">
                  <div className="wb-actions" style={{ flexWrap: 'wrap' }}>
                    <Button
                      className="linkbtn"
                      icon="arrow-right"
                      disabled={disabled || loading}
                      aria-label={'浏览步骤 ' + row.business_code}
                      onClick={() => onOpen(row.ref)}
                    >
                      {
                        { route: '录入路线', source: '补齐归属', hours: '填写工时', ready: '已就绪 · 汇总' }[
                          row.workflow.stage
                        ]
                      }
                    </Button>
                    <Button
                      className="mini"
                      icon="trash-2"
                      disabled={disabled || loading}
                      aria-label={'删除 ' + row.business_code}
                      onClick={() => onDelete([row.ref])}
                    >
                      删除
                    </Button>
                  </div>
                </td>
              </tr>
            );
          })}
          {!entities.length && (
            <tr>
              <td colSpan={P.columns.length + 2}>
                <TableEmpty
                  loading={loading}
                  error={error}
                  onClear={onClear}
                  onRetry={onRetry}
                  filtered={!!(scope.query || scope.stage || Object.keys(scope.column_filters).length)}
                />
              </td>
            </tr>
          )}
        </tbody>
      </table>
    </div>
  );
}
// 记进浏览位置的列表范围：只取浏览位置的键，不计读快照票（snapshot_ref）。
const readScope = (scope) =>
  Object.fromEntries(readScopeKeys.filter((key) => scope[key] !== undefined).map((key) => [key, scope[key]]));
// admittedContext 是父层 ResourceWorkspace.navigation 已准入的零件入口（恢复的排序已在 ProcessReadView 核过），这里直接用。两类入口互斥
// （受控导航声明里 read_view 排除零件定位键）：
//   restored 普通浏览位置恢复（read_view）：带着打开的零件时与列表点开一样进可维护的详情；
//   located  跨页精确钻取（entity_ref，可带工艺阶段、模板工序或外协段）：按定位只读打开详情。
function ProcessWorkspace({ onCommitted, onNavigate, admittedContext, rememberEnabled = true, returnTo }) {
  const restored = admittedContext && admittedContext.read_view;
  const located = admittedContext && admittedContext.entity_ref ? admittedContext : null;
  const [scope, setScope] = React.useState(() =>
    restored ? restored.scope : { query: '', page: 1, size: 20, sort: [], column_filters: {} },
  );
  const [search, setSearch] = React.useState(() => (restored ? restored.scope.query : ''));
  // dialog.navigation：精确钻取打开的详情（located 本身），关掉或换成别的窗口即不再带它。
  const [selected, setSelected] = React.useState(() => (restored ? restored.selected_refs : [])),
    [dialog, setDialog] = React.useState(() =>
      located
        ? { ref: located.entity_ref, navigation: located }
        : restored && restored.entity_ref
          ? { ref: restored.entity_ref }
          : null,
    );
  // 一次点击导出存盘成功后文件窗带着下载提示关窗，列表页用保存提示件显示，用户可关闭。
  const [notice, setNotice] = React.useState(null);
  // fileReceipt：列表文件导入窗确收的回执，按它写后读结算；导入窗关掉就清空。
  const [fileReceipt, setFileReceipt] = React.useState(null);
  const collectionCommand = S.useCommand(APSProcessAPI);
  // 侧栏记住零件列表的浏览位置（read_view：范围、翻页、勾选与打开的零件）：用户主动改这些时解除当前条目的侧栏锁；
  // 读取失败后的重试不是用户改浏览位置，不解除。
  const { unlockSidebar } = WorkbenchPageContext.usePageLocate();
  const list = useQuery((signal) => APSProcessAPI.listPage('part', scope, signal), [scope]);
  // 新增零件的依据归列表读取：新增窗刷新成功即向它发布，刷新失败也记在它身上，关窗重开仍按它取票。
  const createBasis = useWriteBasis(collectionCommand.ledger, list.result);
  const data = list.result && list.result.data,
    counts = data && data.metrics.counts;
  // 当前页零件的 ref 集合只建一次：表头取消全选、快照发布与“含非当前页记录”都按它判断成员。
  const pageRefs = React.useMemo(() => new Set(data ? data.entities.map((row) => row.ref) : []), [data]);
  const createContext = createBasis.current && createBasis.current.data.create_context;
  const effectiveScope = list.result
    ? { ...scope, page: data.page.number, snapshot_ref: list.result.meta.snapshot_ref }
    : scope;
  const savedScope = readScope(effectiveScope);
  // 浏览位置快照：列表窗口（各类 dialog.mode，文件窗也带 mode）开着时不发布；精确钻取打开的详情没关之前也不发布，当前历史条目保住
  // 那次跨页定位（工艺阶段、模板工序或外协段），哪怕这个零件就在当前页，F5 也照原定位恢复；关掉详情后照常发布。
  WorkbenchPageContext.useSnapshot(
    {
      source: 'production',
      kind: 'part',
      read_view: { scope: savedScope, selected_refs: selected, entity_ref: dialog && !dialog.mode ? dialog.ref : null },
      ...(returnTo ? { return_to: returnTo } : {}),
    },
    rememberEnabled &&
      !!data &&
      !list.loading &&
      !list.error &&
      (!dialog || (!dialog.mode && !dialog.navigation && pageRefs.has(dialog.ref))),
  );
  // 用户改列表范围：新范围与当前生效范围（不计读快照票）不同，才改了侧栏记忆键、登记解锁；同值提交（重复搜索、点当前阶段）只换读快照重读。
  const filter = (patch) => {
    const next = { ...scope, ...patch, page: 1, snapshot_ref: undefined };
    if (!equal(readScope(next), savedScope)) unlockSidebar();
    setScope(next);
  };
  // 丢掉旧读快照、按原范围原页码重读当前页，不动浏览位置。
  function rereadList() {
    setScope((current) => ({ ...current, snapshot_ref: undefined }));
  }
  // 「刷新工艺列表」回到第 1 页、换新读快照：原先不在第 1 页才改了记住的位置，才解锁；已在第 1 页时原地刷新保锁。
  function refreshFirstPage() {
    if (effectiveScope.page !== 1) unlockSidebar();
    setScope((current) => ({ ...current, page: 1, snapshot_ref: undefined }));
  }
  function select(refs) {
    unlockSidebar();
    setSelected(refs);
  }
  function openPart(ref, initialDetail) {
    unlockSidebar();
    setDialog({ ref, initialDetail });
  }
  function closePart() {
    unlockSidebar();
    setDialog(null);
  }
  const clearFilters = () => {
    setSearch('');
    filter({ query: '', stage: undefined, column_filters: {} });
  };
  function sortBy(key, direction) {
    const next = scope.sort.filter((item) => item.field !== key);
    if (direction) {
      const index = scope.sort.findIndex((item) => item.field === key);
      next.splice(index < 0 ? next.length : index, 0, { field: key, direction });
    }
    filter({ sort: next });
  }
  function columnFilter(key, rule) {
    const filters = M.rules(scope.column_filters);
    if (rule === null) delete filters[key];
    else filters[key] = rule;
    filter({ column_filters: filters });
  }
  function committed(receipt) {
    setScope((current) => ({ ...current, page: 1, snapshot_ref: undefined }));
    const removed = new Set(C.removedRefs(receipt));
    if (removed.size) setSelected((current) => current.filter((ref) => !removed.has(ref)));
    onCommitted(receipt);
  }
  // 文件导入确收：记下回执等列表重读，并告诉外层资料页（重读产能链计数）。
  function fileCommitted(receipt) {
    setFileReceipt(receipt);
    onCommitted(receipt);
  }
  const routeImportNotice = () => setNotice(F.routeImportNotice(fileReceipt));
  // 文件导入确收后的写后读结算：回到第 1 页重读列表，读到后路线导入关窗并给导入提示，工时导入留窗看逐行回执；
  // 重读进行中导入窗锁住关闭，读不到时窗内给「刷新保存结果」，手动关窗由 closeFile 补交路线导入提示。
  const fileSettlement = useWriteSettlement(fileReceipt ? fileReceipt.receipt_ref : null, {
    read: () => {
      const nextScope = { ...scope, page: 1, snapshot_ref: undefined };
      setScope(nextScope);
      return list.reloadAndWait((signal) => APSProcessAPI.listPage('part', nextScope, signal));
    },
    onSettled: () => {
      if (dialog.fileKind !== 'route') return;
      routeImportNotice();
      setDialog(null);
      setFileReceipt(null);
    },
  });
  // 文件窗关窗：一次点击导出存盘成功后带着下载提示关窗，列表页用保存提示件显示。
  function closeFile(done) {
    if (
      !fileSettlement.dismiss(() => {
        if (dialog.fileKind === 'route') routeImportNotice();
      })
    )
      return;
    setDialog(null);
    setFileReceipt(null);
    if (done) setNotice(done);
  }
  function action(mode, refs = selected, fileKind) {
    if (!data || blocked || list.loading) return;
    setDialog({
      mode,
      fileKind,
      refs,
      scope: A.scope(effectiveScope),
      snapshot_ref: list.result.meta.snapshot_ref,
      page_size: data.page.size,
    });
  }
  const activeStage = effectiveScope.stage === undefined ? '' : effectiveScope.stage;
  const blocked = !!dialog;
  return (
    <div className="process-workspace" data-process-workspace>
      {notice && <SavedNotice notice={notice} onClose={() => setNotice(null)} />}
      <div className="statline wb-metrics" style={{ '--wb-columns': 4 }}>
        {[
          ['total', '零件总数', 'primary'],
          ['source', '待定归属', 'warn'],
          ['hours', '待填工时', 'warn'],
          ['ready', '已就绪', 'ok'],
        ].map(([key, label, tone]) => (
          <div key={key} className="stat wb-metric" data-tone={tone}>
            <span className="sl wb-metric-label">{label}</span>
            <span className="sv wb-metric-value">{counts ? counts[key] : '未读取'}</span>
          </div>
        ))}
      </div>
      <div className="process-list-controls">
        <div className="subtabs" role="group" aria-label="按工艺阶段筛选">
          {P.stages.map(([stage, label, key]) => (
            <Button
              key={key}
              className={'subtab' + (activeStage === stage ? ' on' : '')}
              aria-pressed={activeStage === stage}
              disabled={blocked}
              onClick={() => filter({ stage: stage === '' ? undefined : stage })}
            >
              {label} <span className="cnt">{counts ? counts[key] : '…'}</span>
            </Button>
          ))}
        </div>
        <form
          className="toolbar"
          onSubmit={(event) => {
            event.preventDefault();
            if (!blocked) filter({ query: search });
          }}
        >
          <label className="search">
            <span className="ic">
              <Icon name="search" />
            </span>
            <input
              type="search"
              aria-label="搜索图号、名称、路线"
              placeholder="搜索图号、名称、路线…"
              value={search}
              disabled={blocked}
              onChange={(event) => setSearch(event.target.value)}
            />
          </label>
          <Button type="submit" icon="search" disabled={blocked}>
            搜索
          </Button>
          <Button
            icon="refresh-cw"
            aria-label="刷新工艺列表"
            disabled={blocked}
            busy={list.loading}
            onClick={refreshFirstPage}
          />
          <span className="tb-spacer" />
          <div className="wb-actions" style={{ flexWrap: 'wrap' }}>
            <FileButtons
              disabled={blocked || list.loading || !data}
              onAction={(kind, mode) => action(mode, selected, kind)}
            />
            <Button
              icon="plus"
              className="btn primary"
              disabled={blocked || list.loading}
              reason={A.createReason(createContext)}
              onClick={() => action('create')}
            >
              新增零件
            </Button>
          </div>
        </form>
        <div className="toolbar">
          <span className="muted" aria-live="polite">
            已选 <b data-process-selection-count>{selected.length}</b> 项
            {selected.some((ref) => !pageRefs.has(ref)) ? ' · 含非当前页记录' : ''}
          </span>
          <Button icon="x" aria-label="清除所有选择" disabled={blocked || !selected.length} onClick={() => select([])}>
            清除选择
          </Button>
          <Button
            icon="check"
            disabled={blocked || list.loading || !data}
            onClick={() => action('match_op_types', selected)}
          >
            自动匹配已登记工种
          </Button>
          <Button
            icon="truck"
            disabled={blocked || list.loading || !data || !selected.length}
            onClick={() => action('reassign')}
          >
            批量改派供应商
          </Button>
          <Button
            icon="trash-2"
            className="btn danger"
            disabled={blocked || list.loading || !data || !selected.length}
            onClick={() => action('bulk')}
          >
            批量删除
          </Button>
        </div>
      </div>
      {list.result && <Issues issues={list.result.warnings} />}
      <ProcessTable
        entities={data ? data.entities : []}
        pageRefs={pageRefs}
        selected={selected}
        setSelected={select}
        onOpen={openPart}
        onDelete={(refs) => action('bulk', refs)}
        disabled={blocked}
        loading={list.loading}
        error={list.error}
        scope={effectiveScope}
        onSort={sortBy}
        onFilter={columnFilter}
        matchingCount={data && data.page.total}
        onClear={clearFilters}
        onRetry={rereadList}
      />
      <ResourceTablePager
        page={data ? data.page : { number: effectiveScope.page, size: effectiveScope.size }}
        disabled={blocked || list.loading || !data}
        onSize={(size) => filter({ size })}
        onPage={(page) => {
          if (page !== effectiveScope.page) unlockSidebar();
          setScope((current) => ({ ...current, page, snapshot_ref: list.result.meta.snapshot_ref }));
        }}
      />
      {dialog &&
        (dialog.fileKind ? (
          <ProcessFileActions
            kind={dialog.fileKind}
            mode={dialog.mode}
            request={dialog}
            settlement={fileSettlement}
            onCommitted={fileCommitted}
            onClose={closeFile}
          />
        ) : dialog.mode === 'match_op_types' ? (
          <ProcessOpTypeMatchDialog
            request={dialog}
            command={collectionCommand}
            onCommitted={committed}
            onClose={() => setDialog(null)}
          />
        ) : dialog.mode === 'reassign' ? (
          <ProcessSupplierReassignDialog
            request={dialog}
            command={collectionCommand}
            onCommitted={committed}
            onClose={() => setDialog(null)}
          />
        ) : dialog.mode ? (
          <ProcessCollectionActions
            request={dialog}
            command={collectionCommand}
            basis={createBasis}
            onCommitted={committed}
            onClose={() => setDialog(null)}
            onOpen={openPart}
          />
        ) : (
          <ProcessDetail
            key={dialog.ref}
            partRef={dialog.ref}
            initialDetail={dialog.initialDetail}
            onCommitted={committed}
            onNavigate={onNavigate}
            onClose={closePart}
            navigationReadOnly={!!dialog.navigation}
            initialStage={dialog.navigation && dialog.navigation.stage}
            templateOperationRef={dialog.navigation && dialog.navigation.template_operation_ref}
            templateExternalGroupRef={dialog.navigation && dialog.navigation.template_external_group_ref}
          />
        ))}
    </div>
  );
}

export { ProcessWorkspace };
export default ProcessWorkspace;
