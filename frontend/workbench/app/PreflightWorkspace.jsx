import React from './shared/runtime/react.js';
import C from './PreflightContract.js';
import { Button, ErrorBox, Rules, Metrics, Reasons, HoldSummary } from './PreflightControls.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import { FieldCell, Pager } from './ResourceControls.jsx';
import PreflightAPI from './PreflightAPI.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import { useIntentKey } from './shared/session/command-session.js';
import { equal } from './shared/contract/kit.js';
import RunPresentation from './RunPresentation.js';
import PreflightBatchPicker from './PreflightBatchPicker.jsx';
import BatchSplitPanel from './BatchSplitPanel.jsx';

const labels = {
  eligible: '资料有效',
  auto_assign_required: '自动分配待补',
  skipped: '本次跳过',
  blocked: '缺资料',
  protected: '已开工保护',
};
function resolveContext(initialContext, savedInput, resumed) {
  if (resumed) return savedInput === null ? undefined : savedInput;
  if (Object.keys(initialContext).every((key) => key === 'return_to'))
    return savedInput === null ? undefined : savedInput;
  if (
    savedInput !== null &&
    initialContext.start_date === undefined &&
    (initialContext.scope !== undefined || initialContext.entity_ref !== undefined)
  ) {
    return { ...savedInput, ...initialContext };
  }
  return initialContext;
}
function stripChassis(batchRefs, chassis) {
  if (!chassis.length || !batchRefs.length) return batchRefs;
  const chassisSet = new Set(chassis);
  const filtered = batchRefs.filter((ref) => !chassisSet.has(ref));
  return filtered.length === batchRefs.length ? batchRefs : filtered;
}
function contextState(source, defaultWindow) {
  try {
    return { source, ...C.initialState(source, defaultWindow), error: null };
  } catch (error) {
    return { source, ...C.initialState(undefined, defaultWindow), error };
  }
}
function mountState(initialContext, resumed) {
  const source = resolveContext(initialContext, null, resumed);
  if (source !== undefined && source.start_date === undefined) {
    // 仅带 scope/entity_ref 的导航依赖首读偏好返回已存输入或服务端默认 7 天窗口，首帧不提前误报缺日期。
    return { source: undefined, ...C.initialState(undefined), error: null };
  }
  return contextState(source, undefined);
}
const heldTime = (value) => WorkbenchFormat.dateTime(value, { seconds: true, fractions: true });
const DETAIL_STATUS_FILTERS = [
  ['all', '全部'],
  ['blocked', '缺资料'],
  ['auto_assign_required', '待自动分配'],
  ['skipped', '跳过'],
  ['eligible', '有效'],
];
function Details({ data }) {
  const [page, setPage] = React.useState(1);
  const [statusFilter, setStatusFilter] = React.useState('all');
  const [query, setQuery] = React.useState('');
  const filtered = React.useMemo(() => {
    const keyword = query.trim().toLowerCase();
    return data.tasks.filter((row) => {
      if (statusFilter === 'blocked') {
        if (!row.blocked && row.status !== 'blocked') return false;
      } else if (statusFilter !== 'all' && row.status !== statusFilter) {
        return false;
      }
      if (!keyword) return true;
      return (
        (row.batch_id && row.batch_id.toLowerCase().includes(keyword)) ||
        (row.label && row.label.toLowerCase().includes(keyword)) ||
        (row.operation_code && row.operation_code.toLowerCase().includes(keyword)) ||
        String(row.sequence).includes(keyword) ||
        row.issues.some((item) => item.message && item.message.toLowerCase().includes(keyword))
      );
    });
  }, [data.tasks, statusFilter, query]);
  const pages = Math.max(1, Math.ceil(filtered.length / 100));
  const currentPage = Math.min(page, pages);
  return (
    <details className="pf-detail">
      <summary>检查明细 · {data.tasks.length} 道</summary>
      <div className="pf-detail-filters" role="region" aria-label="检查明细筛选">
        <div className="pf-detail-chips" role="group" aria-label="按检查结果筛选">
          {DETAIL_STATUS_FILTERS.map(([key, label]) => (
            <Button
              key={key}
              className={'mini' + (statusFilter === key ? ' primary' : '')}
              data-pf-detail-filter={key}
              aria-pressed={statusFilter === key}
              onClick={() => {
                setStatusFilter(key);
                setPage(1);
              }}
            >
              {label}
            </Button>
          ))}
        </div>
        <label className="pf-detail-search">
          搜索
          <input
            type="search"
            aria-label="搜索检查明细"
            placeholder="搜索批次、工种、工序编码或原因"
            value={query}
            onChange={(event) => {
              setQuery(event.target.value);
              setPage(1);
            }}
          />
        </label>
        <span className="pf-muted" data-pf-detail-count>
          显示 {filtered.length} / {data.tasks.length} 道
        </span>
      </div>
      <div className="pf-results wb-table-frame" data-sticky-head>
        <table className="wb-table" aria-label="排产检查明细">
          <caption className="wb-visually-hidden">排产检查明细</caption>
          <colgroup>
            {['batch', 'operation', 'status', 'reason'].map((key) => (
              <col key={key} className={'pf-col-' + key} />
            ))}
          </colgroup>
          <thead>
            <tr>
              <th scope="col">批次</th>
              <th scope="col">工序</th>
              <th scope="col">检查结果</th>
              <th scope="col">原因</th>
            </tr>
          </thead>
          <tbody>
            {filtered.slice((currentPage - 1) * 100, currentPage * 100).map((row) => (
              <tr key={row.operation_code}>
                <td>{row.batch_id}</td>
                <td>
                  {row.sequence} · {row.label}
                  {row.piece_id ? ' · ' + row.piece_id : ''}
                </td>
                <td>
                  {labels[row.status]}
                  {row.blocked && row.status !== 'blocked' ? ' · 已阻断' : ''}
                </td>
                <td>
                  {row.issues.map((item, index) => (
                    <p key={index}>
                      {item.message}
                      {item.predecessor_sequence ? ' 前序：' + item.predecessor_sequence : ''}
                    </p>
                  ))}
                  {row.material_ready_date && <p>用料可用日期：{WorkbenchFormat.date(row.material_ready_date)}</p>}
                  {row.execution.first_actual_start && (
                    <p>实际开工：{WorkbenchFormat.dateTime(row.execution.first_actual_start)}</p>
                  )}
                  {row.execution.confirmed_finish && (
                    <p>确认完工：{WorkbenchFormat.dateTime(row.execution.confirmed_finish)}</p>
                  )}
                  {row.status === 'protected' && (
                    <p>
                      剩余数量：{row.execution.remaining_quantity === null ? '未知' : row.execution.remaining_quantity}
                    </p>
                  )}
                  {row.execution_disposition === 'paused' && (
                    <p data-pf-paused>
                      已登记暂停，仅排剩余数量{row.slot_quantity != null ? '（' + row.slot_quantity + ' 件）' : ''}
                      {row.execution_release_at ? ' · 可重排时刻 ' + heldTime(row.execution_release_at) : ''}
                    </p>
                  )}
                  {row.held && (
                    <p>
                      {row.held.basis === 'batch_pinned' ? '因批次钉死，保持原安排：' : '因不重排时段，保持原安排：'}
                      {heldTime(row.held.start)} 至 {heldTime(row.held.end)}
                    </p>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {pages > 1 && (
        <Pager
          page={currentPage}
          pages={pages}
          total={filtered.length}
          size={100}
          unit="道"
          label="检查明细"
          onPage={setPage}
        />
      )}
    </details>
  );
}
function CapacityOverview({ overview, disabled, onAdoptEndDate }) {
  if (!overview || !overview.evaluated) return null;
  return (
    <div
      className={'pf-capacity-overview' + (overview.sufficient ? '' : ' pf-capacity-warn')}
      data-pf-capacity-overview
      role="status"
    >
      <div>
        <strong>名义产能概览：</strong>
        <span>
          待排自制约 {overview.required_internal_hours} 小时 · 当前日期范围名义班内供给上限约{' '}
          {overview.nominal_window_supply_hours} 小时
        </span>
        {overview.bottleneck_op_type_name && <span> · 瓶颈工种：{overview.bottleneck_op_type_name}</span>}
        {overview.max_external_chain_days > 0 && <span> · 最长外协链 {overview.max_external_chain_days} 天</span>}
        {overview.latest_known_ready_date && (
          <span> · 已知最晚齐套/到料 {WorkbenchFormat.date(overview.latest_known_ready_date)}</span>
        )}
      </div>
      {!overview.sufficient && overview.recommended_end_date && (
        <Button
          icon="calendar-days"
          className="mini primary"
          data-pf-adopt-end-date
          disabled={disabled}
          onClick={() => onAdoptEndDate(overview.recommended_end_date)}
        >
          采用建议结束日期（{overview.recommended_end_date}）并重新检查
        </Button>
      )}
    </div>
  );
}
function NoRoutes({ rows }) {
  const [page, setPage] = React.useState(1),
    pages = Math.max(1, Math.ceil(rows.length / 100));
  return (
    <details className="pf-detail">
      <summary>未生成工艺 · {rows.length} 批</summary>
      <div className="pf-results wb-table-frame" data-sticky-head>
        {rows.slice((page - 1) * 100, page * 100).map((row) => (
          <p key={row.batch_ref}>{row.batch_id} · 尚未生成工艺</p>
        ))}
      </div>
      {pages > 1 && (
        <Pager page={page} pages={pages} total={rows.length} size={100} unit="批" label="未生成工艺" onPage={setPage} />
      )}
    </details>
  );
}
function PreflightWorkspace({ onNavigate, initialContext, resumed = false, renderRunPanel, actions }) {
  const { unlockSidebar } = WorkbenchPageContext.usePageLocate();
  const [initial, setInitial] = React.useState(() => mountState(initialContext, resumed));
  const [value, setValue] = React.useState(initial.value),
    [error, setError] = React.useState(null),
    [result, setResult] = React.useState(null);
  const [chassisRefs, setChassisRefs] = React.useState([]);
  const [busy, setBusy] = React.useState(false),
    [expanded, setExpanded] = React.useState(false);
  const [splitExpanded, setSplitExpanded] = React.useState(false),
    [splitBusy, setSplitBusy] = React.useState(false);
  // 最近一次确认拆出的子批编号：交给批次选择器，选择器展开期间拆出新子批就回第一页重读列表。
  const [splitChild, setSplitChild] = React.useState(null);
  const [needsRecheck, setNeedsRecheck] = React.useState(false);
  const [savingPref, setSavingPref] = React.useState(false);
  // 上次检查按交付设置推算出的不重排时段（从开始日期起算）；开始日期没变时继续用它填显示值。
  const [holdDefault, setHoldDefault] = React.useState(null);
  // 已保存偏好给出的默认日期范围：偏好读回前是 null，它同时标记本页首读已落定（没有批次也能合法浏览已读回的偏好）。
  // 首读落定前（含首读失败）草稿还没有可信的日期范围：范围、规则与检查一律不可操作，首读失败只给「刷新排产偏好」。
  const [defaultWindow, setDefaultWindow] = React.useState(null);
  // 首读修订：「刷新排产偏好」递增它，按同一套初始化流程重读偏好、还原范围并检查。
  const [firstReadRevision, rereadPreferences] = React.useReducer((revision) => revision + 1, 0);
  const initialRef = React.useRef(initial),
    valueRef = React.useRef(value);
  initialRef.current = initial;
  valueRef.current = value;
  const serial = React.useRef(0),
    active = React.useRef(null),
    knownCodes = React.useRef(new Map());
  const alive = React.useRef(true),
    changeSeq = React.useRef(0),
    savingPrefRef = React.useRef(false);
  const prefKey = useIntentKey('preferences'),
    splitGuardOwner = React.useId();
  const prefGuardOwner = WorkbenchGuards.useDirtyGuard({
    dirty: savingPref || prefKey.unconfirmed,
    message: '排产偏好保存结果尚未确认，离开前请先核对。',
  });
  const rememberCodes = React.useCallback((entries) => {
    for (const [ref, code] of entries) knownCodes.current.set(ref, code);
  }, []);
  // 页面记忆和地址定位同在顶层带返回信封：去批次补资料再回来，历史走势与排产记录的返回链仍在。
  // 恢复的初始范围已由 C.initialState 规范化并带出冻结边界；编辑草稿按当前状态单次准入定型，规则校验、冻结边界、页面记忆、偏好保存与范围核对共用同一产物。
  const admitted = React.useMemo(
    () =>
      value === initial.value
        ? { input: initial.bounds !== null ? value : null, bounds: initial.bounds, error: null, holdProblem: '' }
        : C.admitDraft(value),
    [value, initial],
  );
  const remembered = React.useMemo(
    () =>
      admitted.input === null
        ? null
        : initialContext.return_to
          ? { ...admitted.input, return_to: initialContext.return_to }
          : admitted.input,
    [admitted.input, initialContext],
  );
  const runReturnTo = React.useMemo(
    () =>
      remembered !== null
        ? { view: 'run', context: remembered }
        : initialContext.return_to
          ? { view: 'run', context: { return_to: initialContext.return_to } }
          : { view: 'run' },
    [remembered, initialContext],
  );
  // 偏好读回前（深链带了完整开始日期也一样）只写历史条目、不发布侧栏：读回的偏好还会规范化范围、剔除底盘批次。
  WorkbenchPageContext.useSnapshot(remembered, !initial.error && remembered !== null, {
    publishSidebar: defaultWindow !== null,
  });
  function invalidate() {
    serial.current++;
    changeSeq.current++;
    savingPrefRef.current = false;
    if (active.current) active.current.abort();
    setResult(null);
    setError(null);
    setBusy(false);
    setSavingPref(false);
  }
  const onSplitActivity = React.useCallback((inProgress) => {
    setSplitBusy(inProgress);
    if (inProgress) invalidate();
  }, []);
  function applyChange(patch) {
    if (result || busy) setNeedsRecheck(true);
    invalidate();
    const { chassis_refs, ...draftPatch } = patch;
    if (chassis_refs !== undefined) setChassisRefs(chassis_refs);
    const next = { ...valueRef.current, ...draftPatch };
    valueRef.current = next;
    setValue(next);
  }
  // 拆批确收：记下子批业务编号（子批被筛到列表外时，选择器按它显示可取消的已选批次），把所选里的母批换成子批，再通知选择器重读。
  // 拆批是用户主动发起的操作，换成子批后的选批要进侧栏记忆：确收时解开回看或钻取进入时锁住的侧栏记忆。
  function commitSplit(split) {
    unlockSidebar();
    rememberCodes([[split.child_ref, split.business_code]]);
    applyChange({
      batch_refs: valueRef.current.batch_refs.map((ref) => (ref === split.entity_ref ? split.child_ref : ref)),
    });
    setSplitChild(split.child_ref);
  }
  async function change(patch) {
    if (savingPrefRef.current || busy || prefKey.unconfirmed) return;
    const affectsSplit =
      splitExpanded && ('start_date' in patch || 'batch_refs' in patch || patch.ready_check === false);
    const transitionId = ++changeSeq.current;
    if (affectsSplit) {
      const leave = await WorkbenchGuards.confirmLeave({ owner: splitGuardOwner });
      if (!leave || !alive.current || changeSeq.current !== transitionId || savingPrefRef.current) return;
    }
    if (affectsSplit && patch.ready_check === false) setSplitExpanded(false);
    // 日期、快捷周期、选批与排产规则都由用户在页面上改：排产输入草稿进侧栏记忆，解开回看或钻取进入时锁住的侧栏记忆。
    unlockSidebar();
    applyChange(patch);
  }
  React.useEffect(() => {
    invalidate();
    const id = ++serial.current,
      controller = new AbortController();
    active.current = controller;
    setBusy(true);
    async function open() {
      try {
        const saved = await PreflightAPI.preferences(controller.signal);
        if (serial.current !== id) return;
        const savedWindow = saved.data.default_date_window;
        setDefaultWindow(savedWindow);
        const nextChassis = saved.data.chassis_batch_refs;
        setChassisRefs(nextChassis);
        const resolved = resolveContext(initialContext, saved.data.input, resumed);
        const reuseInitial =
          resolved === initialRef.current.source && (initialRef.current.error || initialRef.current.bounds !== null);
        const rawNext = reuseInitial ? initialRef.current : contextState(resolved, savedWindow);
        const strippedRefs = !rawNext.error ? stripChassis(rawNext.value.batch_refs, nextChassis) : null;
        const next =
          !rawNext.error && strippedRefs !== rawNext.value.batch_refs
            ? { ...rawNext, value: { ...rawNext.value, batch_refs: strippedRefs } }
            : rawNext;
        initialRef.current = next;
        setInitial(next);
        valueRef.current = next.value;
        setValue(next.value);
        if (!next.error && (next.value.batch_refs.length > 0 || nextChassis.length > 0))
          await read(next.value, controller, id);
      } catch (problem) {
        if (serial.current === id) setError(problem);
      } finally {
        if (serial.current === id) setBusy(false);
      }
    }
    open();
    return () => {
      controller.abort();
      if (serial.current === id) serial.current++;
    };
  }, [initialContext, resumed, firstReadRevision]);
  React.useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
      serial.current++;
      changeSeq.current++;
      savingPrefRef.current = false;
      if (active.current) active.current.abort();
    };
  }, []);
  async function abandonPref() {
    if (busy || splitBusy || !prefKey.unconfirmed) return;
    if (!(await WorkbenchGuards.confirmLeave({ owner: prefGuardOwner }))) return;
    if (!alive.current || savingPrefRef.current) return;
    prefKey.abandon();
    setError(null);
  }
  // 先记住长期偏好再检查：save 交出服务端确认的偏好接上这次意图的当次搜索深度（PreflightAPI 三条保存路径同一形状），
  // 草稿与它不同（在用计划批次被扣掉）就按它改写，再用它检查。
  async function saveThenCheck(save) {
    invalidate();
    const id = ++serial.current,
      controller = new AbortController();
    active.current = controller;
    savingPrefRef.current = true;
    setBusy(true);
    setSavingPref(true);
    let savedInput = null;
    try {
      savedInput = await save(controller.signal);
      prefKey.settle(null);
    } catch (problem) {
      prefKey.settle(problem);
      if (serial.current === id) setError(problem);
    } finally {
      if (serial.current === id) {
        savingPrefRef.current = false;
        setSavingPref(false);
      }
    }
    if (savedInput && serial.current === id) {
      if (!equal(currentInput(), savedInput)) {
        valueRef.current = savedInput;
        setValue(savedInput);
      }
      try {
        await read(savedInput, controller, id);
      } catch (problem) {
        if (serial.current === id) setError(problem);
      }
    }
    if (serial.current === id) setBusy(false);
  }
  async function replayPref() {
    if (busy || splitBusy || !prefKey.unconfirmed) return;
    await saveThenCheck(() => PreflightAPI.replayPreferences(prefKey));
  }
  function currentInput() {
    const state = valueRef.current !== value ? C.admitDraft(valueRef.current) : admitted;
    if (state.error) throw state.error;
    return state.input;
  }
  async function runCheck(inputOverride) {
    if (busy || splitBusy || initial.error) return;
    if (prefKey.unconfirmed && !inputOverride) {
      await replayPref();
      return;
    }
    await saveThenCheck((signal) =>
      PreflightAPI.savePreferences(inputOverride !== undefined ? inputOverride : currentInput(), signal, prefKey),
    );
  }
  function check() {
    return runCheck(undefined);
  }
  async function adoptRecommendedEndDate(endDate) {
    if (savingPrefRef.current || busy || splitBusy || initial.error) return;
    unlockSidebar();
    const next = { ...valueRef.current, end_date: endDate };
    valueRef.current = next;
    setValue(next);
    const nextState = C.admitDraft(next);
    if (nextState.error) {
      setError(nextState.error);
      return;
    }
    await runCheck(nextState.input);
  }
  async function recomputeChassis() {
    if (savingPrefRef.current || busy || splitBusy || initial.error || !chassisRefs.length || prefKey.unconfirmed)
      return;
    const transitionId = ++changeSeq.current;
    if (splitExpanded) {
      const leave = await WorkbenchGuards.confirmLeave({ owner: splitGuardOwner });
      if (!leave || !alive.current || changeSeq.current !== transitionId || savingPrefRef.current) return;
      setSplitExpanded(false);
    }
    unlockSidebar();
    invalidate();
    const next = { ...valueRef.current, batch_refs: [] };
    valueRef.current = next;
    setValue(next);
    const nextState = C.admitDraft(next);
    if (nextState.error) {
      setError(nextState.error);
      return;
    }
    await runCheck(nextState.input);
  }
  // 检查结果的唯一发布出口：草稿的手选批次按服务端所选（扣掉在用计划批次）同步；确认窗里用户主动改的档位（tierOverride）
  // 随同一次发布写进草稿，页面记忆、返回链与之后改日期重检都按它。「重新核对」与普通检查不带 tierOverride，草稿档位不变。
  function applyResult(input, response, confirmationOwner, tierOverride) {
    const payload = response.data;
    setChassisRefs(payload.chassis_batch_refs);
    const current = valueRef.current,
      nextValue = { ...current, batch_refs: payload.selected_batch_refs };
    if (tierOverride !== undefined) nextValue.search_depth_tier = tierOverride;
    if (!equal(nextValue, current)) {
      valueRef.current = nextValue;
      setValue(nextValue);
    }
    rememberCodes(
      payload.included_batches.concat(payload.excluded_batches).map((row) => [row.batch_ref, row.batch_id]),
    );
    setResult({ response, confirmationOwner });
    setNeedsRecheck(false);
    rememberHold(input, payload.effective_config);
    return payload;
  }
  async function read(input, controller, id) {
    const response = await PreflightAPI.preflight(input, controller.signal);
    if (serial.current === id && !controller.signal.aborted) {
      return applyResult(input, response, null);
    }
    return null;
  }
  async function recheckForRun(input, signal, confirmationOwner, tierOverride) {
    if (active.current) active.current.abort();
    const id = ++serial.current,
      controller = new AbortController();
    active.current = controller;
    const cancel = () => {
      controller.abort();
      if (serial.current === id) {
        serial.current++;
        setBusy(false);
      }
    };
    setBusy(true);
    setError(null);
    if (signal.aborted) cancel();
    else signal.addEventListener('abort', cancel, { once: true });
    try {
      const response = await PreflightAPI.preflight(input, controller.signal);
      if (serial.current === id && !controller.signal.aborted) {
        return {
          data: response.data,
          commit() {
            if (serial.current !== id || controller.signal.aborted || signal.aborted) return false;
            applyResult(input, response, confirmationOwner, tierOverride);
            return true;
          },
        };
      }
      return null;
    } catch (problem) {
      if (serial.current === id && !controller.signal.aborted) setError(problem);
      throw problem;
    } finally {
      signal.removeEventListener('abort', cancel);
      if (serial.current === id) setBusy(false);
    }
  }
  function rememberHold(input, config) {
    if (config.hold_window_source === 'default')
      setHoldDefault({ start_date: input.start_date, hold_window: config.hold_window });
  }
  const effectiveHold = holdDefault && holdDefault.start_date === value.start_date ? holdDefault : null;
  const data = result && result.response.data,
    counts = data && data.counts,
    currentStep = RunPresentation.step(remembered, data, chassisRefs.length);
  const manualCount = value.batch_refs.length;
  const effectiveCount = React.useMemo(() => {
    if (!chassisRefs.length) return value.batch_refs.length;
    const merged = new Set(chassisRefs);
    for (const ref of value.batch_refs) merged.add(ref);
    return merged.size;
  }, [chassisRefs, value.batch_refs]);
  const noChassisReason = chassisRefs.length === 0 ? '当前没有在用正式计划批次，无法仅重算在用计划。' : '';
  const gapTasks = React.useMemo(() => {
    if (!data) return [];
    const blockedCodes = new Set();
    for (const item of data.blockers) {
      if (item.code === 'operation_blocked') blockedCodes.add(item.operation_code);
    }
    return data.tasks.filter((row) => blockedCodes.has(row.operation_code));
  }, [data]);
  const unread = defaultWindow === null;
  const inputDisabled = unread || !!initial.error || busy || splitBusy || prefKey.unconfirmed;
  async function inspectMaterials() {
    if (inputDisabled || !value.ready_check) return;
    if (splitExpanded) {
      if (!(await WorkbenchGuards.confirmLeave({ owner: splitGuardOwner }))) return;
      setSplitExpanded(false);
    } else {
      invalidate();
      setSplitExpanded(true);
    }
  }
  function navigate(kind) {
    if (!data) return;
    const rows =
      kind === 'unready'
        ? data.unready_batches
        : kind === 'resources'
          ? data.tasks.filter((row) =>
              row.issues.some((item) =>
                [
                  'machine_missing',
                  'operator_missing',
                  'operator_skill_missing',
                  'machine_authorization_missing',
                ].includes(item.code),
              ),
            )
          : gapTasks.concat(data.no_route_batches);
    const ids = Array.from(new Set(rows.map((row) => row.batch_id)));
    const refs = Array.from(new Set(rows.map((row) => row.batch_ref)));
    onNavigate('batches', {
      ...(refs.length === 1 ? { entity_ref: refs[0] } : {}),
      batchIds: ids,
      return_to: runReturnTo,
    });
  }
  const checks = [
    [
      '设备 / 人员',
      counts
        ? counts.missing_resource_tasks +
          ' 道缺资源；' +
          (value.missing_resource_policy === 'auto_assign'
            ? counts.auto_assign_required + ' 道待自动分配。'
            : '按本次规则暂不排入。')
        : '尚未检查设备与人员。',
      'resources',
      '去补齐',
    ],
    [
      '齐套状态',
      counts
        ? counts.unready_batches + ' 批未齐套；' + (value.ready_check ? '本次执行齐套检查。' : '本次关闭齐套检查。')
        : '尚未读取齐套情况。',
      'unready',
      '查看批次',
    ],
    [
      '工时 / 工艺 / 外协',
      counts ? gapTasks.length + ' 道缺资料，' + counts.no_route_batches + ' 批未生成工艺。' : '尚未检查必填资料。',
      'gaps',
      '处理缺项',
    ],
    [
      '班表与产能',
      counts
        ? '已对通过前置检查的保留安排与在制续占核对停机；全量班表与产能留到计算阶段排入，可到「工作日历」核对。'
        : '检查排产时会核对保留安排与在制续占停机；全量班表与产能留到计算阶段排入，可到「工作日历」核对。',
      null,
      null,
    ],
  ];
  const checkFooter = (
    <div className="pf-footer">
      <span className="pf-muted">
        {data
          ? '排产检查不生成版本、不写入业务或审计数据。'
          : '点「开始排产检查」检查已选批次和在用计划；不额外选批时直接按在用计划检查。'}
      </span>
      <div className="pf-tools">
        <Button
          icon="search"
          className={currentStep === 2 ? 'btn primary' : 'btn'}
          busy={busy}
          disabled={unread || !!initial.error || splitBusy}
          onClick={check}
        >
          {data ? '重新检查' : '开始排产检查'}
        </Button>
      </div>
    </div>
  );
  return (
    <div className="plana preflight-workspace" data-preflight-workspace>
      <div className="pf-heading">
        <h2 className="wb-page-title">执行排产</h2>
        <span className="pf-muted wb-page-context">当前生产资料 · 单次排产范围</span>
        {actions && <div className="pf-tools">{actions}</div>}
      </div>
      <section className="pf-scope" aria-label="排产范围">
        <ol className="pf-stepper" aria-label="执行排产步骤">
          {['选批次和日期', '检查', '计算'].map((label, index) => (
            <li
              key={label}
              aria-current={currentStep === index + 1 ? 'step' : undefined}
              data-step-state={
                currentStep > index + 1 ? 'complete' : currentStep === index + 1 ? 'current' : 'upcoming'
              }
            >
              <span aria-hidden="true">{index + 1}</span>
              {label}
            </li>
          ))}
        </ol>
        <ErrorBox error={initial.error} />
        {initial.error && (
          <Button
            icon="refresh-cw"
            disabled={unread}
            onClick={() => {
              unlockSidebar();
              const next = contextState(undefined, defaultWindow);
              invalidate();
              initialRef.current = next;
              setInitial(next);
              valueRef.current = next.value;
              setValue(next.value);
            }}
          >
            重新选择范围
          </Button>
        )}
        {/* 排产检查与偏好保存的日期错误报 start_date / end_date（起止倒置报 end_date），标在对应的日期框上。 */}
        <div className="pf-window">
          <strong>排产日期范围</strong>
          <label>
            开始日期
            <FieldCell path="start_date" error={error}>
              <input
                type="date"
                aria-label="计划开始日期"
                min="1900-01-01"
                value={value.start_date}
                disabled={inputDisabled}
                onChange={(event) => change({ start_date: event.target.value })}
              />
            </FieldCell>
          </label>
          <label>
            结束日期
            <FieldCell path="end_date" error={error}>
              <input
                type="date"
                aria-label="计划结束日期"
                min="1900-01-01"
                value={value.end_date}
                disabled={inputDisabled}
                onChange={(event) => change({ end_date: event.target.value })}
              />
            </FieldCell>
          </label>
          <div className="pf-window-presets" role="group" aria-label="快捷排产周期">
            {C.QUICK_WINDOW_PRESETS.map(([presetKey, presetLabel, offsetDays]) => (
              <Button
                key={presetKey}
                className="mini"
                data-pf-window-preset={presetKey}
                disabled={inputDisabled || !value.start_date}
                onClick={() => change({ end_date: C.windowEndForPreset(value.start_date, offsetDays) })}
              >
                {presetLabel}
              </Button>
            ))}
          </div>
          <span data-pf-scope-summary>
            在用计划自动带入 {chassisRefs.length} 批 · 新增手选 {manualCount} 批 · 本次排产共 {effectiveCount} 批
          </span>
          <Button
            icon={expanded ? 'chevron-up' : 'chevron-down'}
            className={currentStep === 1 ? 'btn primary' : 'btn'}
            disabled={inputDisabled}
            aria-expanded={expanded}
            onClick={() => setExpanded((old) => !old)}
          >
            {expanded ? '收起范围' : '选择批次'}
          </Button>
          <Button
            icon="refresh-cw"
            data-pf-recompute-chassis
            disabled={inputDisabled || !chassisRefs.length}
            reason={noChassisReason}
            reasonDisplay="tooltip"
            onClick={recomputeChassis}
          >
            仅重算在用计划
          </Button>
        </div>
        <p className="pf-muted" data-pf-chassis-hint role={chassisRefs.length > 0 ? 'status' : undefined}>
          {chassisRefs.length > 0
            ? '正式计划里正在用的批次会自动带上，不想排请用「从当前计划撤出」。'
            : '当前没有在用正式计划批次，请先选择要排产的批次。'}
        </p>
        {expanded && !initial.error && (
          <PreflightBatchPicker
            selected={value.batch_refs}
            startDate={value.start_date}
            knownCodes={knownCodes.current}
            onRememberCodes={rememberCodes}
            splitChild={splitChild}
            chassisRefs={chassisRefs}
            onChange={change}
            disabled={inputDisabled}
          />
        )}
        <Metrics counts={counts} />
      </section>
      <section className="pf-review" aria-label="排产规则与检查">
        <div className="pf-body">
          <Rules
            value={value}
            bounds={admitted.bounds}
            effective={effectiveHold}
            holdProblem={admitted.holdProblem}
            onChange={change}
            disabled={inputDisabled}
            onInspectMaterials={inspectMaterials}
            splitExpanded={splitExpanded}
            materialPanel={
              splitExpanded && (
                <BatchSplitPanel
                  refs={value.batch_refs}
                  day={value.start_date}
                  disabled={inputDisabled || !value.ready_check}
                  onActivityChange={onSplitActivity}
                  guardOwner={splitGuardOwner}
                  onCommitted={commitSplit}
                />
              )
            }
          />
          <section aria-labelledby="pf-check-title">
            <h3 id="pf-check-title">排产检查</h3>
            <div className="pf-rows">
              {checks.map(([title, description, kind, action]) => (
                <div className="pf-check" key={title}>
                  <div>
                    <strong>{title}</strong>
                    <p>{description}</p>
                  </div>
                  {kind && (
                    <Button
                      disabled={
                        !data ||
                        busy ||
                        !(kind === 'resources'
                          ? counts.missing_resource_tasks
                          : kind === 'unready'
                            ? counts.unready_batches
                            : gapTasks.length + counts.no_route_batches)
                      }
                      onClick={() => navigate(kind)}
                    >
                      {action}
                    </Button>
                  )}
                </div>
              ))}
            </div>
            <ErrorBox error={error} />
            {unread && !busy && error && (
              <div className="pf-tools">
                <Button icon="refresh-cw" className="btn primary" onClick={rereadPreferences}>
                  刷新排产偏好
                </Button>
              </div>
            )}
            {prefKey.unconfirmed && !busy && (
              <div className="pf-tools">
                <Button icon="refresh-cw" className="btn primary" onClick={replayPref}>
                  重试核对上次结果
                </Button>
                <Button icon="x" disabled={splitBusy} onClick={abandonPref}>
                  放弃上次未确认保存并修改参数
                </Button>
              </div>
            )}
            {needsRecheck && (
              <p className="pf-recheck" role="status">
                排产参数已变化，请重新检查后再开始计算。
              </p>
            )}
            {busy && <p role="status">正在读取批次、设备人员和报工记录，还没开始排产。</p>}
            {data && (
              <>
                <p className="pf-muted" role="status">
                  检查时间：{WorkbenchFormat.dateTime(result.response.meta.as_of)} · 结果有效至{' '}
                  {WorkbenchFormat.dateTime(data.input_expires_at)}
                </p>
                <CapacityOverview
                  overview={data.capacity_overview}
                  disabled={inputDisabled}
                  onAdoptEndDate={adoptRecommendedEndDate}
                />
              </>
            )}
            {!data && checkFooter}
          </section>
        </div>
        {data && (
          <>
            <HoldSummary key={'hold-' + data.input_ref} data={data} />
            <Details key={'details-' + data.input_ref} data={data} />
            {!!data.no_route_batches.length && (
              <NoRoutes key={'no-routes-' + data.input_ref} rows={data.no_route_batches} />
            )}
            <Reasons
              key={'reasons-' + data.input_ref}
              data={data}
              onOpenField={(target) =>
                onNavigate('field', { operation_ref: target.operation_ref, return_to: runReturnTo })
              }
              onOpenMaintenance={(target) =>
                onNavigate(target.view, { source: target.source, kind: target.kind, return_to: runReturnTo })
              }
            />
          </>
        )}
        {data && checkFooter}
      </section>
      {renderRunPanel(data, { onRecheck: recheckForRun, confirmationOwner: result && result.confirmationOwner })}
    </div>
  );
}
export { PreflightWorkspace };
export default PreflightWorkspace;
