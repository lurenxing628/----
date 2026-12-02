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

const labels = { eligible: '资料有效', auto_assign_required: '自动分配待补', skipped: '本次跳过', blocked: '缺资料', protected: '已开工保护' };
function resolveContext(initialContext, savedInput) {
  if (Object.keys(initialContext).length === 0) return savedInput === null ? undefined : savedInput;
  if (savedInput !== null && initialContext.start_date === undefined
      && (initialContext.scope !== undefined || initialContext.entity_ref !== undefined)) {
    const merged = { ...savedInput, ...initialContext };
    if (!Object.prototype.propertyIsEnumerable.call(initialContext, 'batch_refs')) delete merged.batch_refs;
    return merged;
  }
  return initialContext;
}
function contextState(source) {
  try { return { source, ...C.initialState(source), error: null }; }
  catch (error) { return { source, ...C.initialState(undefined), error }; }
}
const heldTime = value => WorkbenchFormat.dateTime(value, { seconds: true, fractions: true });
function Details({ data }) {
  const [page, setPage] = React.useState(1), pages = Math.max(1, Math.ceil(data.tasks.length / 100));
  return <details className="pf-detail"><summary>检查明细 · {data.tasks.length} 道</summary>
    <div className="pf-results wb-table-frame" data-sticky-head data-sticky-actions><table className="wb-table" aria-label="排产检查明细"><caption className="wb-visually-hidden">排产检查明细</caption><colgroup>{['batch', 'operation', 'status', 'reason'].map(key => <col key={key} className={'pf-col-' + key} />)}</colgroup>
      <thead><tr><th scope="col">批次</th><th scope="col">工序</th><th scope="col">检查结果</th><th scope="col">原因</th></tr></thead><tbody>{data.tasks.slice((page - 1) * 100, page * 100).map(row => <tr key={row.operation_code}>
        <td>{row.batch_id}</td><td>{row.sequence} · {row.label}{row.piece_id ? ' · ' + row.piece_id : ''}</td><td>{labels[row.status]}</td>
        <td>{row.issues.map((item, index) => <p key={index}>{item.message}{item.predecessor_sequence ? ' 前序：' + item.predecessor_sequence : ''}</p>)}
          {row.material_ready_date && <p>用料可用日期：{WorkbenchFormat.date(row.material_ready_date)}</p>}
          {row.execution.first_actual_start && <p>实际开工：{WorkbenchFormat.dateTime(row.execution.first_actual_start)}</p>}
          {row.execution.confirmed_finish && <p>确认完工：{WorkbenchFormat.dateTime(row.execution.confirmed_finish)}</p>}
          {row.status === 'protected' && <p>剩余数量：{row.execution.remaining_quantity === null ? '未知' : row.execution.remaining_quantity}</p>}
          {row.held && <p>因不重排时段，保持原安排：{heldTime(row.held.start)} 至 {heldTime(row.held.end)}</p>}</td>
      </tr>)}</tbody></table></div>
    {pages > 1 && <Pager page={page} pages={pages} total={data.tasks.length} size={100} unit="道" label="检查明细" onPage={setPage} />}
  </details>;
}
function NoRoutes({ rows }) {
  const [page, setPage] = React.useState(1), pages = Math.max(1, Math.ceil(rows.length / 100));
  return <details className="pf-detail"><summary>未生成工艺 · {rows.length} 批</summary>
    <div className="pf-results wb-table-frame" data-sticky-head data-sticky-actions>{rows.slice((page - 1) * 100, page * 100).map(row => <p key={row.batch_ref}>{row.batch_id} · 尚未生成工艺</p>)}</div>
    {pages > 1 && <Pager page={page} pages={pages} total={rows.length} size={100} unit="批" label="未生成工艺" onPage={setPage} />}
  </details>;
}
function PreflightWorkspace({ onNavigate, initialContext, renderRunPanel, actions }) {
  const [initial, setInitial] = React.useState(() => contextState(resolveContext(initialContext, null)));
  const [value, setValue] = React.useState(initial.value), [error, setError] = React.useState(null), [result, setResult] = React.useState(null);
  const [busy, setBusy] = React.useState(false), [expanded, setExpanded] = React.useState(false);
  const [splitExpanded, setSplitExpanded] = React.useState(false), [splitBusy, setSplitBusy] = React.useState(false);
  // 最近一次确认拆出的子批编号：交给批次选择器，选择器展开期间拆出新子批就回第一页重读列表。
  const [splitChild, setSplitChild] = React.useState(null);
  const [needsRecheck, setNeedsRecheck] = React.useState(false);
  const [savingPref, setSavingPref] = React.useState(false);
  // 上次检查按交付设置推算出的不重排时段（从开始日期起算）；开始日期没变时继续用它填显示值。
  const [holdDefault, setHoldDefault] = React.useState(null);
  const initialRef = React.useRef(initial), valueRef = React.useRef(value);
  initialRef.current = initial; valueRef.current = value;
  const serial = React.useRef(0), active = React.useRef(null), knownCodes = React.useRef(new Map());
  const alive = React.useRef(true), changeSeq = React.useRef(0), savingPrefRef = React.useRef(false);
  const prefKey = useIntentKey('preferences'), splitGuardOwner = React.useId();
  const prefGuardOwner = WorkbenchGuards.useDirtyGuard({
    dirty: savingPref || prefKey.unconfirmed,
    message: '排产偏好保存结果尚未确认，离开前请先核对。'
  });
  const rememberCodes = React.useCallback(entries => {
    for (const [ref, code] of entries) knownCodes.current.set(ref, code);
  }, []);
  // 页面记忆和地址定位同在顶层带返回信封：去批次补资料再回来，历史走势与排产记录的返回链仍在。
  // 恢复的初始范围已由 C.initialState 规范化并带出冻结边界；编辑草稿按当前状态单次准入定型，规则校验、冻结边界、页面记忆、偏好保存与范围核对共用同一产物。
  const admitted = React.useMemo(
    () => value === initial.value
      ? { input: value, bounds: initial.bounds, error: null, holdProblem: '' }
      : C.admitDraft(value),
    [value, initial]
  );
  const remembered = React.useMemo(() => admitted.input === null ? null
    : initialContext.return_to ? { ...admitted.input, return_to: initialContext.return_to } : admitted.input,
    [admitted.input, initialContext]);
  WorkbenchPageContext.useSnapshot(remembered, !initial.error && remembered !== null);
  function invalidate() {
    serial.current++; changeSeq.current++; savingPrefRef.current = false;
    if (active.current) active.current.abort();
    setResult(null); setError(null); setBusy(false); setSavingPref(false);
  }
  const onSplitActivity = React.useCallback(inProgress => { setSplitBusy(inProgress); if (inProgress) invalidate(); }, []);
  function applyChange(patch) {
    if (result || busy) setNeedsRecheck(true);
    invalidate();
    const next = { ...valueRef.current, ...patch };
    valueRef.current = next;
    setValue(next);
  }
  // 拆批确收：记下子批业务编号（子批被筛到列表外时，选择器按它显示可取消的已选批次），把所选里的母批换成子批，再通知选择器重读。
  function commitSplit(split) {
    rememberCodes([[split.child_ref, split.business_code]]);
    applyChange({ batch_refs: valueRef.current.batch_refs.map(ref => ref === split.entity_ref ? split.child_ref : ref) });
    setSplitChild(split.child_ref);
  }
  async function change(patch) {
    if (savingPrefRef.current || busy) return;
    const affectsSplit = splitExpanded && ('start_date' in patch || 'batch_refs' in patch || patch.ready_check === false);
    const owners = [
      ...(prefKey.unconfirmed ? [prefGuardOwner] : []),
      ...(affectsSplit ? [splitGuardOwner] : []),
    ];
    const transitionId = ++changeSeq.current;
    if (owners.length) {
      const leave = await WorkbenchGuards.confirmLeave(owners.length === 1 ? { owner: owners[0] } : { owners });
      if (!leave || !alive.current || changeSeq.current !== transitionId || savingPrefRef.current) return;
    }
    if (prefKey.unconfirmed) prefKey.abandon();
    if (affectsSplit && patch.ready_check === false) setSplitExpanded(false);
    applyChange(patch);
  }
  React.useEffect(() => {
    invalidate(); const id = ++serial.current, controller = new AbortController(); active.current = controller;
    setBusy(true);
    async function open() {
      try {
        const saved = await PreflightAPI.preferences(controller.signal);
        if (serial.current !== id) return;
        const resolved = resolveContext(initialContext, saved.data.input);
        const next = resolved === initialRef.current.source ? initialRef.current : contextState(resolved);
        initialRef.current = next; setInitial(next); valueRef.current = next.value; setValue(next.value);
        if (!next.error && next.value.batch_refs.length) await read(next.value, controller, id);
      } catch (problem) { if (serial.current === id) setError(problem); }
      finally { if (serial.current === id) setBusy(false); }
    }
    open();
    return () => { controller.abort(); if (serial.current === id) serial.current++; };
  }, [initialContext]);
  React.useEffect(() => {
    alive.current = true;
    return () => { alive.current = false; serial.current++; changeSeq.current++; savingPrefRef.current = false; if (active.current) active.current.abort(); };
  }, []);
  async function abandonPref() {
    if (busy || splitBusy || !prefKey.unconfirmed) return;
    if (!await WorkbenchGuards.confirmLeave({ owner: prefGuardOwner })) return;
    if (!alive.current || savingPrefRef.current) return;
    prefKey.abandon();
    setError(null);
  }
  async function replayPref() {
    if (busy || splitBusy || !prefKey.unconfirmed) return;
    invalidate(); const id = ++serial.current, controller = new AbortController(); active.current = controller;
    savingPrefRef.current = true; setBusy(true); setSavingPref(true);
    let savedInput = null;
    try {
      savedInput = await PreflightAPI.replayPreferences(prefKey);
      prefKey.settle(null);
    } catch (problem) {
      prefKey.settle(problem);
      if (serial.current === id) setError(problem);
    } finally {
      if (serial.current === id) { savingPrefRef.current = false; setSavingPref(false); }
    }
    if (savedInput && serial.current === id) {
      try { await read(savedInput, controller, id); }
      catch (problem) { if (serial.current === id) setError(problem); }
    }
    if (serial.current === id) setBusy(false);
  }
  function currentInput() {
    const state = valueRef.current !== value ? C.admitDraft(valueRef.current) : admitted;
    if (state.error) throw state.error;
    return state.input;
  }
  async function check() {
    if (busy || splitBusy || initial.error) return;
    if (prefKey.unconfirmed) { await replayPref(); return; }
    invalidate(); const id = ++serial.current, controller = new AbortController(); active.current = controller;
    savingPrefRef.current = true; setBusy(true); setSavingPref(true);
    let savedInput = null;
    try {
      savedInput = await PreflightAPI.savePreferences(currentInput(), controller.signal, prefKey);
      prefKey.settle(null);
    } catch (problem) {
      prefKey.settle(problem);
      if (serial.current === id) setError(problem);
    } finally {
      if (serial.current === id) { savingPrefRef.current = false; setSavingPref(false); }
    }
    if (savedInput && serial.current === id) {
      try { await read(savedInput, controller, id); }
      catch (problem) { if (serial.current === id) setError(problem); }
    }
    if (serial.current === id) setBusy(false);
  }
  function matchesCurrentScope(input, allowBudgetOverride) {
    if (valueRef.current === input) return true;
    let current;
    try { current = currentInput(); }
    catch (_) { return false; }
    if (current === input) return true;
    if (!allowBudgetOverride) return equal(current, input);
    const { time_budget_seconds: _c, ...currentRest } = current;
    const { time_budget_seconds: _t, ...targetRest } = input;
    return equal(currentRest, targetRest);
  }
  function applyResult(input, response, confirmationOwner) {
    const payload = response.data;
    rememberCodes(payload.included_batches.concat(payload.excluded_batches).map(row => [row.batch_ref, row.batch_id]));
    setResult({ response, confirmationOwner }); setNeedsRecheck(false); rememberHold(input, payload.effective_config);
    return payload;
  }
  async function read(input, controller, id) {
    const response = await PreflightAPI.preflight(input, controller.signal);
    if (serial.current === id && !controller.signal.aborted && matchesCurrentScope(input, false)) {
      return applyResult(input, response, null);
    }
    return null;
  }
  async function recheckForRun(input, signal, confirmationOwner) {
    if (active.current) active.current.abort();
    const id = ++serial.current, controller = new AbortController(); active.current = controller;
    const cancel = () => { controller.abort(); if (serial.current === id) { serial.current++; setBusy(false); } };
    setBusy(true); setError(null);
    if (signal.aborted) cancel(); else signal.addEventListener('abort', cancel, { once: true });
    try {
      const response = await PreflightAPI.preflight(input, controller.signal);
      if (serial.current === id && !controller.signal.aborted && matchesCurrentScope(input, true)) {
        return {
          data: response.data,
          commit() {
            if (serial.current !== id || controller.signal.aborted || signal.aborted || !matchesCurrentScope(input, true)) return false;
            applyResult(input, response, confirmationOwner);
            return true;
          }
        };
      }
      return null;
    }
    catch (problem) { if (serial.current === id && !controller.signal.aborted) setError(problem); throw problem; }
    finally { signal.removeEventListener('abort', cancel); if (serial.current === id) setBusy(false); }
  }
  function rememberHold(input, config) {
    if (config.hold_window_source === 'default') setHoldDefault({ start_date: input.start_date, hold_window: config.hold_window });
  }
  const effectiveHold = holdDefault && holdDefault.start_date === value.start_date ? holdDefault : null;
  const data = result && result.response.data, counts = data && data.counts, currentStep = RunPresentation.step(remembered, data);
  const gapTasks = React.useMemo(() => {
    if (!data) return [];
    const blockedCodes = new Set();
    for (const item of data.blockers) {
      if (item.code === 'operation_blocked') blockedCodes.add(item.operation_code);
    }
    return data.tasks.filter(row => blockedCodes.has(row.operation_code));
  }, [data]);
  const inputDisabled = !!initial.error || busy || splitBusy || prefKey.unconfirmed;
  async function inspectMaterials() {
    if (inputDisabled || !value.ready_check) return;
    if (splitExpanded) {
      if (!await WorkbenchGuards.confirmLeave({ owner: splitGuardOwner })) return;
      setSplitExpanded(false);
    } else { invalidate(); setSplitExpanded(true); }
  }
  function navigate(kind) {
    if (!data) return;
    const rows = kind === 'unready' ? data.unready_batches : kind === 'resources' ? data.tasks.filter(row => row.issues.some(item => ['machine_missing', 'operator_missing', 'operator_skill_missing', 'machine_authorization_missing'].includes(item.code)))
      : gapTasks.concat(data.no_route_batches);
    const ids = Array.from(new Set(rows.map(row => row.batch_id)));
    const refs = Array.from(new Set(rows.map(row => row.batch_ref)));
    onNavigate('batches', { ...(refs.length === 1 ? { entity_ref: refs[0] } : {}), batchIds: ids, return_to: { view: 'run' } });
  }
  const checks = [
    ['设备 / 人员', counts ? counts.missing_resource_tasks + ' 道缺资源；' + (value.missing_resource_policy === 'auto_assign' ? counts.auto_assign_required + ' 道待自动分配。' : '按本次规则暂不排入。') : '尚未检查设备与人员。', 'resources', '去补齐'],
    ['齐套状态', counts ? counts.unready_batches + ' 批未齐套；' + (value.ready_check ? '本次执行齐套检查。' : '本次关闭齐套检查。') : '尚未读取齐套情况。', 'unready', '查看批次'],
    ['工时 / 工艺 / 外协', counts ? gapTasks.length + ' 道缺资料，' + counts.no_route_batches + ' 批未生成工艺。' : '尚未检查必填资料。', 'gaps', '处理缺项'],
    ['班表与产能', '本次不检查。夜班、停机和产能是否够用，请到「工作日历」核对。', null, null]
  ];
  return <div className="plana preflight-workspace" data-preflight-workspace>
    <div className="pf-heading"><h2 className="wb-page-title">执行排产</h2><span className="pf-muted wb-page-context">当前生产资料 · 单次排产范围</span>{actions && <div className="pf-tools">{actions}</div>}</div>
    <section className="pf-scope" aria-label="排产范围">
    <ol className="pf-stepper" aria-label="执行排产步骤">{['选批次和日期', '检查', '计算'].map((label, index) => <li key={label} aria-current={currentStep === index + 1 ? 'step' : undefined} data-step-state={currentStep > index + 1 ? 'complete' : currentStep === index + 1 ? 'current' : 'upcoming'}><span aria-hidden="true">{index + 1}</span>{label}</li>)}</ol>
    <ErrorBox error={initial.error} />{initial.error && <Button icon="refresh-cw" onClick={() => { const next = contextState(undefined); invalidate(); initialRef.current = next; setInitial(next); valueRef.current = next.value; setValue(next.value); }}>重新选择范围</Button>}
    {/* 排产检查与偏好保存的日期错误报 start_date / end_date（起止倒置报 end_date），标在对应的日期框上。 */}
    <div className="pf-window"><strong>排产日期范围</strong><label>开始日期<FieldCell path="start_date" error={error}><input type="date" aria-label="计划开始日期" min="1900-01-01" value={value.start_date} disabled={inputDisabled} onChange={event => change({ start_date: event.target.value })} /></FieldCell></label>
      <label>结束日期<FieldCell path="end_date" error={error}><input type="date" aria-label="计划结束日期" min="1900-01-01" value={value.end_date} disabled={inputDisabled} onChange={event => change({ end_date: event.target.value })} /></FieldCell></label>
      <span>已选 {value.batch_refs.length} 批</span><Button icon={expanded ? 'chevron-up' : 'chevron-down'} className={currentStep === 1 ? 'btn primary' : 'btn'} disabled={inputDisabled} aria-expanded={expanded} onClick={() => setExpanded(old => !old)}>{expanded ? '收起范围' : '选择批次'}</Button></div>
    {expanded && !initial.error && <PreflightBatchPicker selected={value.batch_refs} startDate={value.start_date} knownCodes={knownCodes.current} onRememberCodes={rememberCodes} splitChild={splitChild} onChange={batch_refs => change({ batch_refs })} disabled={inputDisabled} />}
    <Metrics counts={counts} /></section>
    <section className="pf-review" aria-label="排产规则与检查"><div className="pf-body"><Rules value={value} bounds={admitted.bounds} effective={effectiveHold} holdProblem={admitted.holdProblem} onChange={change} disabled={inputDisabled}
      onInspectMaterials={inspectMaterials} splitExpanded={splitExpanded}
      materialPanel={splitExpanded && <BatchSplitPanel refs={value.batch_refs} day={value.start_date} disabled={inputDisabled || !value.ready_check} onActivityChange={onSplitActivity}
        guardOwner={splitGuardOwner} onCommitted={commitSplit} />} />
      <section aria-labelledby="pf-check-title"><h3 id="pf-check-title">排产检查</h3><div className="pf-rows">{checks.map(([title, description, kind, action]) => <div className="pf-check" key={title}>
        <div><strong>{title}</strong><p>{description}</p></div>{kind && <Button disabled={!data || busy || !(kind === 'resources' ? counts.missing_resource_tasks : kind === 'unready' ? counts.unready_batches : gapTasks.length + counts.no_route_batches)} onClick={() => navigate(kind)}>{action}</Button>}
      </div>)}</div></section></div>
    <ErrorBox error={error} />{prefKey.unconfirmed && !busy && <div className="pf-tools"><Button icon="refresh-cw" className="btn primary" onClick={replayPref}>重试核对上次结果</Button>
      <Button icon="x" disabled={splitBusy} onClick={abandonPref}>放弃上次未确认保存并修改参数</Button></div>}{needsRecheck && <p className="pf-recheck" role="status">排产参数已变化，请重新检查后再开始计算。</p>}{busy && <p role="status">正在读取批次、设备人员和报工记录，还没开始排产。</p>}
    {data && <><p className="pf-muted" role="status">检查时间：{WorkbenchFormat.dateTime(result.response.meta.as_of)} · 结果有效至 {WorkbenchFormat.dateTime(data.input_expires_at)} · 班表未核对</p>
      <HoldSummary key={'hold-' + data.input_ref} data={data} />
      <Details key={data.input_ref} data={data} />
      {!!data.no_route_batches.length && <NoRoutes key={data.input_ref} rows={data.no_route_batches} />}
      <Reasons data={data} /></>}
    <div className="pf-footer"><span className="pf-muted">{data ? '排产检查不生成版本、不写入业务或审计数据。' : '请先选择批次和排产日期范围，再点「开始排产检查」。'}</span>
      <div className="pf-tools"><Button icon="search" className={currentStep === 2 ? 'btn primary' : 'btn'} busy={busy} disabled={!!initial.error || splitBusy} reason={!initial.error && !value.batch_refs.length ? '请先选择要排产的批次。' : ''} reasonDisplay="tooltip" onClick={check}>{data ? '重新检查' : '开始排产检查'}</Button></div></div></section>
    {renderRunPanel(data, { onRecheck: recheckForRun, confirmationOwner: result && result.confirmationOwner })}
  </div>;
}
export { PreflightWorkspace };
export default PreflightWorkspace;
