import React from './shared/runtime/react.js';
import C from './resource-contract.js';
import APSResourceAPI, { useCounts } from './resource-api.js';
import S from './shared/session/command-session.js';
import { useQuery } from './shared/session/query.js';
import { Button, Icon, ErrorBox, Issues } from './ResourceControls.jsx';
import Forms from './ResourceForms.jsx';
import Tables from './ResourceTables.jsx';
import ResourceTableFilterModel from './ResourceTableFilterModel.js';
import APSProcessReadView from './ProcessReadView.js';
import Rail from './ResourceRail.jsx';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import ResourceMetrics from './ResourceMetrics.jsx';
import OperatorMachinePermissions from './OperatorMachinePermissions.jsx';
import MachineDowntimePanel from './MachineDowntimePanel.jsx';
import OperatorCalendarPanel from './OperatorCalendarPanel.jsx';
import { useWriteBasis } from './shared/session/write-basis.js';
import { useWriteSettlement } from './shared/session/write-settlement.js';
import { failure, object, ref48, isDate, equal } from './shared/contract/kit.js';

const readScopeKeys = ['query', 'status', 'page', 'size', 'sort', 'direction', 'category', 'column_filters'];
function readColumns(config) {
  const fields =
    config.kind === 'op_type'
      ? config.category === 'internal'
        ? ['available_machines', 'available_operators', 'remark']
        : ['default_merge_mode', 'remark']
      : {
          material: ['spec', 'stock_qty'],
          machine: ['op_type_ref', 'group_ref'],
          operator: ['skill_refs', 'shift_profile_ref', 'max_concurrent_machines'],
          supplier: ['op_type_refs', 'default_days'],
        }[config.kind];
  return ['business_code', 'label', ...fields, ...(config.kind === 'op_type' ? [] : ['status'])];
}
function resourceReadView(view, node) {
  if (
    !object(view) ||
    Object.keys(view).some((key) => !['scope', 'selected_refs', 'sort_active', 'detail'].includes(key))
  )
    throw failure('上次浏览位置只能包含查看状态。');
  const config = C.nodes[node],
    scope = view.scope;
  if (
    !object(scope) ||
    Object.keys(scope).some((key) => !readScopeKeys.includes(key)) ||
    typeof scope.query !== 'string' ||
    !Number.isSafeInteger(scope.page) ||
    scope.page < 1 ||
    !Number.isSafeInteger(scope.size) ||
    scope.size < 1 ||
    scope.size > 100 ||
    typeof scope.sort !== 'string' ||
    !readColumns(config).includes(scope.sort) ||
    !['asc', 'desc'].includes(scope.direction) ||
    typeof view.sort_active !== 'boolean'
  )
    throw failure('上次浏览位置的范围、排序或分页不正确。');
  if (
    config.category
      ? scope.category !== config.category || C.own(scope, 'status')
      : C.own(scope, 'category') || !['', ...C.statuses[config.kind].map((row) => row[0])].includes(scope.status)
  )
    throw failure('上次浏览位置与当前资料不一致。');
  const selected = view.selected_refs;
  if (!Array.isArray(selected) || !selected.every(ref48) || new Set(selected).size !== selected.length)
    throw failure('上次勾选的记录编号不正确。');
  if (scope.column_filters !== undefined) {
    if (
      !object(scope.column_filters) ||
      Object.keys(scope.column_filters).some((key) => !readColumns(config).includes(key))
    )
      throw failure('上次浏览位置的列筛选不正确。');
  }
  if (view.detail !== null) {
    if (
      !object(view.detail) ||
      Object.keys(view.detail).some((key) => !['kind', 'entity_ref', 'category'].includes(key))
    )
      throw failure('上次打开的详情记录不正确。');
    const checked = navigation({ source: 'production', ...view.detail });
    if (
      checked.error ||
      !checked.context ||
      !checked.context.entity_ref ||
      ['part', 'calendar'].includes(checked.context.kind)
    )
      throw failure('上次打开的详情对不上，已取消定位。');
  }
  return {
    ...view,
    scope: {
      ...scope,
      column_filters: ResourceTableFilterModel.rules(scope.column_filters === undefined ? {} : scope.column_filters),
    },
  };
}
// 各类资料允许的键、必带的键、单条定位与记住的浏览位置互斥，已由 WorkbenchNavigation.admit 按受控导航声明准入；这里核对取值。
function navigation(context) {
  // 侧栏直接进入时 main.jsx 传空对象；资料页内部没有定位目标时传 undefined 或 null。
  if (context === undefined || context === null || !Object.keys(context).length) return { context: null };
  try {
    if (context.source !== 'production') throw failure('定位来源不正确，只能打开生产资料。');
    const keys = Object.keys(context),
      kind = context.kind;
    if (keys.length === 1 && keys[0] === 'source') return { context: null };
    if (!['material', 'op_type', 'machine', 'operator', 'supplier', 'part', 'calendar'].includes(kind))
      throw failure('未知的基础资料定位类型。');
    if (kind === 'calendar') {
      if (
        typeof context.month !== 'string' ||
        !/^\d{4}-(0[1-9]|1[0-2])$/.test(context.month) ||
        Number(context.month.slice(0, 4)) < 1 ||
        (C.own(context, 'date') && (!isDate(context.date) || context.date.slice(0, 7) !== context.month))
      )
        throw failure('定位的月份或日期不正确，日期必须属于指定月份。');
    } else if (C.own(context, 'entity_ref') && !ref48(context.entity_ref)) {
      throw failure('无法定位所选记录，请从列表重新选择。');
    } else if (
      kind === 'part' &&
      !C.own(context, 'entity_ref') &&
      ['stage', 'template_operation_ref', 'template_external_group_ref'].some((key) => C.own(context, key))
    ) {
      throw failure('无法定位所选记录，请从列表重新选择。');
    }
    if (kind === 'op_type' && !['internal', 'external'].includes(context.category))
      throw failure('定位缺少自制或外协类别，不做猜测。');
    if (
      kind === 'part' &&
      ((C.own(context, 'stage') && !['route', 'source', 'hours'].includes(context.stage)) ||
        ['template_operation_ref', 'template_external_group_ref'].some(
          (key) => C.own(context, key) && !ref48(context[key]),
        ))
    )
      throw failure('工艺阶段或模板记录编号不正确。');
    const node =
      kind === 'part' ? 'process' : kind === 'op_type' ? (context.category === 'internal' ? 'op_int' : 'op_ext') : kind;
    const restored = C.own(context, 'read_view')
      ? kind === 'part'
        ? APSProcessReadView.read(context.read_view)
        : resourceReadView(context.read_view, node)
      : undefined;
    return { context: { ...context, ...(restored ? { read_view: restored } : {}) }, node };
  } catch (error) {
    return { context: null, error };
  }
}
function navigationDialog(context) {
  return {
    kind: context.kind,
    action: 'view',
    ref: context.entity_ref,
    category: context.category,
    navigation: true,
    viewed: true,
    history: [],
  };
}
// 查看范围总带 column_filters（没有列筛选时为空对象）：默认范围、浏览位置准入（resourceReadView）、清空列筛选与「清除筛选」同形，
// 同一范围不会因为这个键的有无被当成改了。
const scopeFor = (node) => ({
  query: '',
  ...(C.nodes[node] && C.nodes[node].kind !== 'op_type' ? { status: '' } : {}),
  page: 1,
  size: 20,
  sort: 'business_code',
  direction: 'asc',
  ...(C.nodes[node] && C.nodes[node].category ? { category: C.nodes[node].category } : {}),
  column_filters: {},
});
// 记进浏览位置的查看范围：只取浏览位置的键，不计读快照票（snapshot_ref）。
const readScope = (scope) =>
  Object.fromEntries(readScopeKeys.filter((key) => scope[key] !== undefined).map((key) => [key, scope[key]]));
function Toolbar({
  config,
  scope,
  onFilter,
  loading,
  disabled,
  onRefresh,
  onCreate,
  createReason,
  onExternal,
  host,
  selected,
  ready,
  onClearSelection,
}) {
  const [search, setSearch] = React.useState(scope.query);
  React.useEffect(() => setSearch(scope.query), [scope.query, config.kind]);
  // 附属资料的文件入口只在挂靠它的那类资料上出现，有几种、叫什么由宿主给，页面不写死。
  const attached = host.attachedFiles(config.kind);
  // 二级目录维护入口（如设备的设备组、人员的班次）直接从 C.relations[kind] 推导，主工具栏一步直达。
  const catalogs = C.relations[config.kind].filter((item) => item.catalog);
  const actions = [
    ['openImport', 'file-input', '导入'],
    ['openExport', 'file-output', '导出'],
    ...attached.flatMap((item) => [
      ['openRelationImport', 'file-input', '导入' + item.label, item.family],
      ['openRelationExport', 'file-output', '导出' + item.label, item.family],
    ]),
    ['openBulk', 'trash-2', '批量删除'],
  ];
  return (
    <form
      className="toolbar"
      onSubmit={(event) => {
        event.preventDefault();
        onFilter({ query: search });
      }}
    >
      <label className="search">
        <span className="ic">
          <Icon name="search" />
        </span>
        <input
          type="search"
          aria-label="搜索编号或名称"
          placeholder={'搜索' + config.label + '编号、名称…'}
          value={search}
          disabled={disabled}
          onChange={(event) => setSearch(event.target.value)}
        />
      </label>
      <Button type="submit" icon="search" disabled={disabled} aria-busy={loading}>
        搜索
      </Button>
      {C.statuses[config.kind] && (
        <label className="field">
          <select
            aria-label="状态筛选"
            value={scope.status}
            disabled={disabled}
            style={{ height: 32 }}
            onChange={(event) => onFilter({ status: event.target.value })}
          >
            <option value="">全部状态</option>
            {C.statuses[config.kind].map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </label>
      )}
      <Button icon="refresh-cw" aria-label="刷新列表" onClick={onRefresh} disabled={disabled} busy={loading} />
      {selected.length > 0 && (
        <Button icon="x" aria-label="清除所有选择" onClick={onClearSelection} disabled={disabled}>
          清除选择
        </Button>
      )}
      <span className="tb-spacer" />
      <div className="wb-actions">
        {catalogs.map((item) => (
          <Button
            key={'catalog:' + item.kind}
            icon={item.kind === 'shift_profile' ? 'clock-3' : 'folder-open'}
            disabled={disabled || loading}
            onClick={() => onExternal('openCatalog', { catalogKind: item.kind })}
          >
            维护{item.label}
          </Button>
        ))}
        {actions.map(([name, icon, label, family]) => (
          <Button
            key={family === undefined ? name : name + ':' + family}
            icon={icon}
            transfer={/Import$/.test(name) ? 'import' : /Export$/.test(name) ? 'export' : undefined}
            disabled={disabled || loading}
            reasonDisplay="tooltip"
            reason={
              !host.supports(name, config.kind)
                ? label + '尚未开通。'
                : !ready
                  ? '请先读取当前列表。'
                  : name === 'openBulk' && !selected.length
                    ? '请先勾选记录。'
                    : ''
            }
            onClick={() => onExternal(name, family ? { family } : {})}
          >
            {label}
          </Button>
        ))}
        <Button
          icon="plus"
          className="btn primary wb-action wb-primary"
          reason={createReason}
          disabled={disabled}
          onClick={onCreate}
        >
          新增{config.label}
        </Button>
      </div>
    </form>
  );
}
// host：宿主（ResourceLive）给的维护向导入口，见 ResourceLive.hostEntries。
function ResourceWorkspace({
  host,
  onNavigate,
  initialNode = 'material',
  admittedTarget,
  renderPart,
  renderCalendar,
  externalRevision = 0,
  rememberEnabled = true,
}) {
  const target = admittedTarget;
  const api = APSResourceAPI.forNamespace('resources'),
    command = S.useCommand(api);
  // 侧栏记忆：用户主动换资料类别、筛选、排序、翻页、勾选或开关详情时解除当前条目的侧栏锁（见 WorkbenchPageContext.usePageLocate）。
  const { unlockSidebar } = WorkbenchPageContext.usePageLocate();
  const startNode = target.node || initialNode;
  // 进入时带来的工艺 / 日历子页定位（零件与阶段、浏览位置，或月份与日期）只交给首次挂载的子页消费；用户切到别的资料类别即撤销，
  // 再切回按普通进入展示，不复活已关闭的零件详情或指定日期。它只在初始类别上存在，所以工艺子页拿到的必是零件定位、日历子页必是日历定位。
  // 返回目标 returnTo 不随它撤销。
  const subPageEntry = !!target.context && ['part', 'calendar'].includes(target.context.kind);
  const [entryLocation, setEntryLocation] = React.useState(subPageEntry ? target.context : null);
  const readView = target.context && !subPageEntry && target.context.read_view;
  const [node, setNode] = React.useState(startNode),
    [request, setRequest] = React.useState(() => ({
      scope: readView ? readView.scope : scopeFor(startNode),
      externalRevision,
    }));
  const [sortActive, setSortActive] = React.useState(!!readView && readView.sort_active);
  const [selected, setSelected] = React.useState(() => (readView ? readView.selected_refs : [])),
    [revision, setRevision] = React.useState(0);
  // dialog.viewed：窗口是查看详情打开的（之后可能转入编辑），这条记录作为打开的详情记在浏览位置里；新增窗与列表直接删除的窗为假。
  const [dialog, setDialog] = React.useState(() =>
      target.context && !subPageEntry
        ? readView
          ? readView.detail
            ? navigationDialog(readView.detail)
            : null
          : target.context.entity_ref
            ? navigationDialog(target.context)
            : null
        : null,
    ),
    [externalError, setExternalError] = React.useState(null);
  // notice 是关窗后宿主显示的保存提示（含维护向导确收后的提示），用户可关闭。
  const [notice, setNotice] = React.useState(null);
  const counts = useCounts(revision + ':' + externalRevision);
  const config = C.nodes[node],
    basic = !!config && !['part', 'calendar'].includes(config.kind);
  const blocked = command.busy;
  // External writes restart from the latest committed view of this request.
  const lastScope = React.useRef(null);
  const requestScope = React.useMemo(
    () =>
      request.externalRevision === externalRevision
        ? request.scope
        : {
            ...(lastScope.current && lastScope.current.request === request ? lastScope.current.scope : request.scope),
            snapshot_ref: undefined,
          },
    [request, externalRevision],
  );
  // 列表读取：result 只属于当前请求（读取中与读取失败时为空），生效范围、写入依据、页面快照、翻页与行内操作都只认它；
  // 同一类资料翻页、筛选、刷新与写后重读期间，表格与统计继续画上一次结果（shown，表格标 aria-busy、行内操作与翻页锁住），不整块卸载。
  const list = useQuery(
    (signal) => api.listPage(config.kind, requestScope, signal),
    [node, requestScope, revision, externalRevision],
    { enabled: basic, keep: node },
  );
  const effectiveScope = React.useMemo(
    () =>
      list.result
        ? { ...requestScope, page: list.result.data.page.number, snapshot_ref: list.result.meta.snapshot_ref }
        : requestScope,
    [requestScope, list.result],
  );
  React.useLayoutEffect(() => {
    if (list.result) lastScope.current = { request, scope: effectiveScope };
  }, [request, effectiveScope, list.result]);
  // 写入依据的两个持有者共用本页命令会话的登记表：新增依据归列表读取，既有记录（含人员设备授权）归按记录编号的详情读取。
  // 表单和子窗重读到的新资料都发布给对应的持有者，各入口都从持有者的现值取票。
  const listBasis = useWriteBasis(command.ledger, list.result);
  const detail = useQuery(
    async (signal) => {
      const result = await api.detail(dialog.kind, dialog.ref, signal);
      if (
        dialog.navigation &&
        dialog.kind === 'op_type' &&
        ![dialog.category, 'both'].includes(result.data.fields.category)
      )
        throw failure('这条记录的来源、类型或工种类别和定位不一致，没有打开别的记录。');
      return result;
    },
    [dialog && dialog.ref, dialog && dialog.kind],
    { enabled: !!(dialog && dialog.ref) },
  );
  const detailBasis = useWriteBasis(command.ledger, detail.result);
  const data = list.result && list.result.data,
    shown = list.shown && list.shown.data;
  const returnTo = target.context && target.context.return_to;
  // 浏览位置里打开的详情：查看详情打开的窗口（含查看后转入编辑）都算；编辑期间不写快照，记下的仍是查看时那一条。
  const savedDetail =
    dialog && dialog.viewed
      ? {
          kind: dialog.kind,
          entity_ref: dialog.ref,
          ...(dialog.kind === 'op_type' ? { category: dialog.category } : {}),
        }
      : null;
  const savedScope = readScope(effectiveScope);
  WorkbenchPageContext.useSnapshot(
    {
      source: 'production',
      kind: config && config.kind,
      ...(config && config.category ? { category: config.category } : {}),
      read_view: { scope: savedScope, selected_refs: selected, sort_active: sortActive, detail: savedDetail },
      ...(returnTo ? { return_to: returnTo } : {}),
    },
    rememberEnabled &&
      basic &&
      !!data &&
      command.phase === 'idle' &&
      (!dialog || (dialog.action === 'view' && detail.result !== null)),
  );
  function setRequestScope(scope) {
    setRequest({ scope, externalRevision });
  }
  function refresh() {
    setRequestScope({ ...effectiveScope, snapshot_ref: undefined });
    setRevision((value) => value + 1);
  }
  // 点产能链上的资料类别：换类别，或在当前类别上回到默认范围（清掉筛选、排序与勾选）。当前类别已是默认范围、没有排序和勾选时，
  // 侧栏记忆键没有变化，只重读不解锁。
  function navigate(next) {
    if (blocked || dialog) return;
    if (next !== node || !equal(savedScope, scopeFor(node)) || sortActive || selected.length) unlockSidebar();
    setNode(next);
    setRequestScope(scopeFor(next));
    setSortActive(false);
    setSelected([]);
    setExternalError(null);
    setNotice(null);
    setEntryLocation(null);
  }
  // 用户改查看范围：新范围与当前生效范围（不计读快照票）不同，才改了侧栏记忆键、登记解锁；同值提交（重复搜索、同值筛选、点当前页）只重读。
  function changeScope(next) {
    if (!equal(readScope(next), savedScope)) unlockSidebar();
    setRequestScope(next);
  }
  function filter(patch) {
    if (blocked) return;
    changeScope({ ...effectiveScope, ...patch, page: 1, snapshot_ref: undefined });
  }
  function columnFilter(key, rule) {
    if (blocked) return;
    const column_filters = { ...effectiveScope.column_filters };
    if (rule === null || (rule.mode === 'exclude' && !rule.values.length)) delete column_filters[key];
    else column_filters[key] = rule;
    changeScope({ ...effectiveScope, column_filters, page: 1, snapshot_ref: undefined });
  }
  // 排序标记（sort_active）也记在浏览位置里：只改它（如在默认列上点排序）同样解锁。
  function sortColumn(sort, direction) {
    if (blocked) return;
    if ((direction !== null) !== sortActive) unlockSidebar();
    setSortActive(direction !== null);
    filter(direction === null ? { sort: 'business_code', direction: 'asc' } : { sort, direction });
  }
  function changePage(page) {
    if (blocked || !list.result) return;
    changeScope({ ...effectiveScope, page });
  }
  function select(refs) {
    unlockSidebar();
    setSelected(refs);
  }
  function open(action, ref = null, related = null) {
    if (blocked) return;
    const viewed = action === 'view';
    if (viewed) unlockSidebar();
    setDialog({
      kind: related ? related.kind : config.kind,
      action,
      ref,
      category: related ? related.category : config.category,
      viewed,
      history: related && dialog ? dialog.history.concat({ ...dialog, action: 'view', history: undefined }) : [],
    });
  }
  function back() {
    if (blocked || !dialog || !dialog.history.length) return;
    unlockSidebar();
    const history = dialog.history.slice();
    setDialog({ ...history.pop(), history });
  }
  function edit(action, stockOnly = false) {
    setDialog((current) => ({ ...current, action, stockOnly }));
  }
  // 手动关窗：重读进行中不许关；保存已确收、但重读失败或待刷新时关窗，向页面补交这张回执的保存提示（每张回执只交一次）。
  // 关掉浏览位置里打开的详情才改了侧栏记忆键、解除侧栏锁；新增窗与列表直接删除的窗关掉不改它。
  function close() {
    if (command.busy) return;
    if (
      !settlement.dismiss(() =>
        setNotice(Forms.savedNotice(command.intent.kind, command.intent.action, command.result)),
      )
    )
      return;
    if (!command.reset()) return;
    if (savedDetail) unlockSidebar();
    setDialog(null);
  }
  // 表单的“刷新最新资料”：既有记录重读详情，新增直接走宿主同一个 list.reloadAndWait，
  // 一次更新可见列表、清除宿主 list.error 并发布最新 create_context。
  function readLatest(signal) {
    if (dialog.ref) return api.detail(dialog.kind, dialog.ref, signal);
    const nextScope = { ...effectiveScope, snapshot_ref: undefined };
    setRequestScope(nextScope);
    return list.reloadAndWait((nextSignal) => api.listPage(dialog.kind, nextScope, nextSignal));
  }
  // 写入确收后重读当前可见列表与产能链计数，两者都读到才算刷新完；只读不改用户正在看的范围。
  // 保存窗、个人日历与资料导入窗（经宿主 request.reload）的写后读结算共用它。
  function reloadList() {
    const currentScope = { ...effectiveScope, snapshot_ref: undefined };
    setRequestScope(currentScope);
    return Promise.all([
      counts.summary.reloadAndWait(),
      list.reloadAndWait((signal) => api.listPage(config.kind, currentScope, signal)),
    ]);
  }
  // 保存窗口确收后的写后读结算：按这次回执重读当前可见列表与所改记录详情，读到就关窗并在页面上方给保存提示，
  // 关的是浏览位置里记着的详情（查看后转入编辑或删除）时与手动关窗一样解除侧栏锁；
  // 重读进行中窗口锁住关闭；读取失败窗口保持，由 SavedResult 给「刷新保存结果」（只重读），用户手动关窗时补交保存提示（close）。
  // 个人日历是整月连续维护，由 OperatorCalendarPanel 按回执
  // 重读月历与这里的列表（reloadList），不关窗，也不多余重读人员详情，所以这里不结算它的回执。
  // 这里结算的回执（新增、编辑、删除与两侧设备授权）都带所写记录的 entity_ref。
  async function readSaved(signal) {
    const intent = command.intent,
      receipt = command.result;
    if (intent.action === 'delete') setSelected((current) => current.filter((ref) => ref !== intent.ref));
    await reloadList();
    if (intent.action === 'delete') return { intent, receipt, fresh: null };
    return { intent, receipt, fresh: await api.detail(intent.kind, receipt.data.entity_ref, signal) };
  }
  const settlement = useWriteSettlement(
    command.phase === 'done' && dialog.action !== 'operator_calendar' ? command.result.receipt_ref : null,
    {
      read: readSaved,
      onSettled: ({ intent, receipt, fresh }) => {
        command.reset();
        if (savedDetail) unlockSidebar();
        setDialog(null);
        setNotice(Forms.savedNotice(intent.kind, intent.action, receipt, fresh ? fresh.data.issues : []));
      },
    },
  );
  function openExternal(name, extra = {}) {
    if (blocked) return;
    setExternalError(null);
    setNotice(null);
    if (name === 'openCatalog') {
      try {
        host.openCatalog(extra.catalogKind);
      } catch (error) {
        setExternalError(error);
      }
      return;
    }
    // 导入窗确收后由宿主经 reload（即 reloadList）重读本页，读到才关窗交回回执，这里只给保存提示；
    // 批量删除的回执窗留着，交回回执时由这里移出删掉的勾选并重读列表。
    const onCommitted = (result) => {
      if (name === 'openBulk') {
        const removed = new Set(C.removedRefs(result));
        if (removed.size) setSelected((current) => current.filter((ref) => !removed.has(ref)));
        refresh();
      }
      setNotice(Forms.savedNotice(undefined, name === 'openBulk' ? 'delete' : 'import', result));
    };
    try {
      const { snapshot_ref, ...cleanScope } = effectiveScope;
      host[name](config.kind, {
        refs: selected,
        scope: cleanScope,
        snapshot_ref,
        ...extra,
        reload: reloadList,
        onCommitted,
        onNotice: setNotice,
      });
    } catch (error) {
      setExternalError(error);
    }
  }
  const editorEntity = detailBasis.current && detailBasis.current.data;
  const editorReady = dialog && (dialog.action === 'create' || editorEntity);
  const entityRefs = React.useMemo(() => (shown ? new Set(shown.entities.map((row) => row.ref)) : null), [shown]);
  return (
    <div className="plana resource-workspace" data-resource-workspace="true">
      <Rail node={node} counts={counts} onNode={navigate} onNavigate={onNavigate} disabled={blocked || !!dialog} />
      <section className="content">
        {!config ? (
          <ErrorBox error={failure('未知的基础资料入口，请在上方产能链里选一项。')} />
        ) : (
          <>
            {node !== 'calendar' && (
              <>
                <div className="crumb">
                  <span>产能链</span>
                  <span className="sep">/</span>
                  <span>{{ input: '输入', internal: '自制链', external: '外协链', global: '全局' }[config.chain]}</span>
                  <span className="sep">/</span>
                  <span className="cur">{config.label}</span>
                </div>
                <div className="chead wb-page-heading">
                  <h2>
                    {config.label}
                    {node === 'material' ? ' · 基础资料' : ''}
                  </h2>
                </div>
              </>
            )}
            <ErrorBox error={externalError} />
            {notice && <Forms.SavedNotice notice={notice} onClose={() => setNotice(null)} />}
            {node === 'process' ? (
              renderPart({ onRefresh: refresh, rememberEnabled, returnTo, admittedContext: entryLocation })
            ) : node === 'calendar' ? (
              renderCalendar({
                onNotice: setNotice,
                summaryState: counts.summary,
                rememberEnabled,
                returnTo,
                admittedContext: entryLocation,
              })
            ) : (
              <>
                <ResourceMetrics node={node} data={shown} />
                {selected.length > 0 && (
                  <p className="muted" aria-live="polite">
                    已选择 <b data-resource-selection-count>{selected.length}</b> 条
                    {entityRefs && selected.some((ref) => !entityRefs.has(ref)) && (
                      <>
                        {' '}
                        · <span>含非当前页记录</span>
                      </>
                    )}
                  </p>
                )}
                <Toolbar
                  config={config}
                  scope={effectiveScope}
                  onFilter={filter}
                  loading={list.loading}
                  disabled={blocked}
                  onRefresh={refresh}
                  onCreate={() => open('create')}
                  createReason={C.missingContext(listBasis.current && listBasis.current.data.create_context)}
                  onExternal={openExternal}
                  host={host}
                  selected={selected}
                  ready={!!data}
                  onClearSelection={() => select([])}
                />
                {shown && <Issues issues={list.shown.warnings} />}
                <Tables
                  key={node}
                  kind={config.kind}
                  category={config.category}
                  entities={shown ? shown.entities : []}
                  selected={selected}
                  onSelect={select}
                  disabled={blocked || list.loading}
                  headerDisabled={blocked}
                  loading={list.loading}
                  error={list.error}
                  scope={effectiveScope}
                  matchingCount={data && data.page.total}
                  onRetry={refresh}
                  onClear={() =>
                    filter({ query: '', column_filters: {}, ...(config.kind === 'op_type' ? {} : { status: '' }) })
                  }
                  onOpen={(ref) => open('view', ref)}
                  onDelete={(ref) => open('delete', ref)}
                  sort={effectiveScope.sort}
                  direction={effectiveScope.direction}
                  sortActive={sortActive}
                  onSort={sortColumn}
                  onColumnFilter={columnFilter}
                />
                <Tables.Pager
                  page={shown ? shown.page : { number: effectiveScope.page, size: effectiveScope.size }}
                  disabled={blocked || !data}
                  onPage={changePage}
                  onSize={(size) => filter({ size })}
                />
              </>
            )}
          </>
        )}
      </section>
      {dialog && (dialog.action === 'view' || !editorReady) && (
        <Forms.Detail
          key={dialog.kind + ':' + dialog.ref}
          kind={dialog.kind}
          result={detailBasis.current}
          busy={detail.loading}
          error={detail.error}
          onRetry={detail.reload}
          onClose={close}
          onRelated={(kind, ref, category) => open('view', ref, { kind, category })}
          onBack={dialog.history.length ? back : null}
          onEdit={() => edit('update')}
          onAdjustStock={() => edit('update', true)}
          onMachinePermissions={() => edit('machine_permissions')}
          onOperatorPermissions={() => edit('operator_permissions')}
          onDowntimes={() => edit('downtimes')}
          onOperatorCalendar={() => edit('operator_calendar')}
          onDelete={() => edit('delete')}
        />
      )}
      {editorReady && dialog.action === 'machine_permissions' && (
        <OperatorMachinePermissions
          basis={detailBasis}
          command={command}
          onClose={close}
          settlement={settlement}
          Feedback={Forms.Feedback}
        />
      )}
      {editorReady && dialog.action === 'operator_permissions' && (
        <OperatorMachinePermissions.Machine
          entity={editorEntity}
          command={command}
          onClose={close}
          settlement={settlement}
          Feedback={Forms.Feedback}
        />
      )}
      {editorReady && dialog.action === 'downtimes' && (
        <MachineDowntimePanel entity={editorEntity} onClose={close} onCommitted={refresh} />
      )}
      {editorReady && dialog.action === 'operator_calendar' && (
        <OperatorCalendarPanel
          entity={editorEntity}
          command={command}
          onClose={close}
          reloadList={reloadList}
          externalRevision={externalRevision}
          Feedback={Forms.Feedback}
        />
      )}
      {editorReady &&
        !['view', 'machine_permissions', 'operator_permissions', 'operator_calendar', 'downtimes'].includes(
          dialog.action,
        ) && (
          <Forms
            key={dialog.kind + ':' + (dialog.ref || 'create') + ':' + dialog.action}
            openCatalog={host.openCatalog}
            kind={dialog.kind}
            action={dialog.action}
            category={dialog.category}
            stockOnly={!!dialog.stockOnly}
            basis={dialog.ref ? detailBasis : listBasis}
            basisLoading={!dialog.ref && list.loading}
            basisError={!dialog.ref ? list.error : null}
            readLatest={readLatest}
            command={command}
            onClose={close}
            settlement={settlement}
          />
        )}
    </div>
  );
}
ResourceWorkspace.navigation = navigation;

export { ResourceWorkspace, navigation };
export default ResourceWorkspace;
