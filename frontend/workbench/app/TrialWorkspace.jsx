import React from './shared/runtime/react.js';
import A from './TrialAPI.js';
import C from './TrialContract.js';
import U from './TrialControls.jsx';
import S from './TrialSession.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import WorkbenchCaption from './WorkbenchCaption.jsx';
import DecisionHistoryAPI from './DecisionHistoryAPI.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import TrialCatalog from './TrialCatalog.jsx';
import TrialResults from './TrialResults.jsx';
import TrialGantt from './TrialGantt.jsx';
import TrialDetails from './TrialDetails.jsx';
import TrialAdoptionHistoryState from './TrialAdoptionHistoryState.js';
import { failure } from './shared/contract/kit.js';
import { useQuery } from './shared/session/query.js';
import { useWriteBasis } from './shared/session/write-basis.js';
import { useGuardedRun } from './shared/session/preview-session.js';

// 保存/放弃窗只从编辑中的草稿进入，草稿读取必带写入上下文；能否再发由草稿读取的持有者 basis 判断。
function Finish({ data, kind, commands, basis, guardOwner, onClose, onRecheck }) {
  const [name, setName] = React.useState(''), [confirm, setConfirm] = React.useState(false);
  const revoked = !basis.usable(data.write_context.write_token);
  const editLocked = commands.busy || !!commands.unconfirmed;
  React.useEffect(() => { setConfirm(false); }, [data]);
  React.useEffect(() => { if (revoked) setConfirm(false); }, [revoked]);
  const save = kind === 'save';
  // 守卫登记在页面的守卫主人下：刷新草稿有未决命令时由页面的受守卫读取统一确认离开，本窗不再另问一次。
  WorkbenchGuards.useDirtyGuard({ owner: guardOwner, dirty: (save && !!name) || confirm || commands.busy || !!commands.unconfirmed,
    message: commands.unconfirmed ? '上次操作结果尚未确认，离开前请先核对。' : save ? '试调方案名称或保存确认还没提交。' : '放弃草稿的确认还没提交。' });
  async function close(detail) {
    if (commands.busy) return;
    if (!(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) && !await WorkbenchGuards.confirmLeave({ owner: guardOwner })) return;
    if (commands.unconfirmed) commands.abandon();
    onClose();
  }
  async function recheck() {
    if (commands.busy || commands.refreshing) return;
    if (await onRecheck()) setConfirm(false);
  }
  return <U.Modal title={save ? '保存试调方案' : '确认放弃草稿'} icon={save ? 'check' : 'x'} locked={commands.busy} guardOwner={guardOwner} onClose={close}
    footer={<><U.Button icon="x" disabled={commands.busy} onClick={close}>取消</U.Button>
      <U.Button icon="refresh-cw" disabled={commands.busy || Boolean(commands.refreshing)} onClick={recheck}>刷新草稿</U.Button>
      <U.Button className="btn primary" icon={save ? 'check' : 'x'}
      disabled={commands.unconfirmed ? (commands.busy || Boolean(commands.refreshing)) : (!confirm || save && !name.trim() || commands.blocked || revoked || data.write_context.capabilities['trial.' + kind] !== true)}
      onClick={() => commands.unconfirmed ? commands.replay() : commands.execute({ action: kind, draft_ref: data.draft_ref, input: save ? { name } : { confirm: true } }, data.write_context.write_token)}>
      {save ? '确认保存试调方案' : '确认放弃'}</U.Button></>}><div className="trial-modal-body">
      <p>{save ? '保存后草稿关闭，可继续查看试调方案和调整记录。' : '放弃后草稿不可继续调整，可查看历史记录。'}</p>
      <p>已安排 {data.task_count} 道工序{data.unplanned_operations.length > 0 && '；' + data.unplanned_operations.length + ' 道工序未安排'} · 约束检查{WorkbenchTerms.trial_constraint_status(data.validation.constraints_status)}</p>
      {save && <label className="tt-naming">试调方案名称<input aria-label="试调方案名称" value={name} disabled={editLocked} onChange={e => { commands.clearRejection(); setName(e.target.value); setConfirm(false); }} autoComplete="off" /></label>}
      <label className="tt-check"><input type="checkbox" checked={confirm} disabled={editLocked} onChange={e => setConfirm(e.target.checked)} />{save ? '确认保存试调方案，冲突和未安排工序一并保留' : '确认放弃当前草稿'}</label>
      <U.ErrorBox error={commands.error} />
      {commands.unconfirmed && !commands.busy && <U.Button icon="refresh-cw" className="btn primary" disabled={Boolean(commands.refreshing)} onClick={commands.replay}>重试核对上次结果</U.Button>}
    </div></U.Modal>;
}
function Session({ initialTarget, onNavigate, renderAdoption, onTargetChange }) {
  const guardOwner = React.useId(), [editorRevision, resetEditor] = React.useReducer(value => value + 1, 0);
  React.useEffect(() => {
    let original, printing = false;
    function beforePrint() {
      if (printing) return;
      original = document.documentElement.getAttribute('data-theme'); printing = true;
      document.documentElement.setAttribute('data-theme', 'light');
    }
    function afterPrint() {
      if (!printing) return;
      if (original === null) document.documentElement.removeAttribute('data-theme');
      else document.documentElement.setAttribute('data-theme', original);
      printing = false;
    }
    window.addEventListener('beforeprint', beforePrint); window.addEventListener('afterprint', afterPrint);
    return () => { window.removeEventListener('beforeprint', beforePrint); window.removeEventListener('afterprint', afterPrint); afterPrint(); };
  }, []);
  const [target, setTarget] = React.useState(initialTarget.base ? {} : initialTarget), [base, setBase] = React.useState(initialTarget.base || null);
  const [modal, setModal] = React.useState(initialTarget.base ? 'create' : null), [revision, refresh] = React.useReducer(n => n + 1, 0);
  const stored = React.useRef(null), [selected, setSelected] = React.useState(null), [editing, setEditing] = React.useState(false);
  const [detailsOpen, setDetailsOpen] = React.useState(false), [adoptions, noteAdoption] = React.useReducer(n => n + 1, 0);
  const inspectFocus = React.useRef(null);
  const [error, setError] = React.useState(null), [notice, setNotice] = React.useState(''), [directory, setDirectory] = React.useState(!initialTarget.draft_ref && !initialTarget.scenario_ref);
  const [origin, setOrigin] = React.useState(initialTarget.task_origin || null), locatedOrigin = React.useRef(null);
  function notifyTarget(next) {
    const failed = () => setError(failure('试调记录已定位，但页面地址更新失败。可从试调列表重新打开。'));
    try { Promise.resolve(onTargetChange({ ...next, ...(initialTarget.return_to ? { return_to: initialTarget.return_to } : {}), ...(origin && next.draft_ref ? { task_origin: origin } : {}) })).catch(failed); } catch (_) { failed(); }
  }
  const key = target.scenario_ref || target.draft_ref || '', isScenario = !!target.scenario_ref, historyOrigin = DecisionHistoryAPI.historyOrigin(initialTarget);
  const read = useQuery(signal => A.read('/trial/' + (isScenario ? 'scenarios/' : 'drafts/') + key, {}, signal), [key, isScenario, revision], { enabled: !!key });
  if (read.result) stored.current = { key, result: read.result };
  React.useEffect(() => { if (read.result) setBase(read.result.data.base); }, [read.result]);
  // 刷新期间页面沿用上次读到的内容；导出只收当前结果 read.result，保存、放弃、调整和采用由 actions.blocked 限定在读到当前结果之后。
  const result = read.result || stored.current && stored.current.key === key && stored.current.result, data = result && result.data;
  const currentBase = key ? (read.result && !read.loading && !read.error ? read.result.data.base : null) : base;
  const originalTask = React.useMemo(() => {
    if (!origin || !read.result) return { task: null, error: null };
    try { return { task: C.originTask(read.result.data, origin), error: null }; }
    catch (error) { return { task: null, error }; }
  }, [origin, read.result]);
  React.useEffect(() => {
    if (originalTask.task && locatedOrigin.current !== key) { setSelected(originalTask.task.task_ref); setDetailsOpen(true); locatedOrigin.current = key; }
  }, [originalTask.task, key]);
  WorkbenchCaption.useCaption(data && read.result && !read.loading && !read.error ? {
    reference: data.scenario_ref || data.draft_ref, label: data.scenario_ref ? '当前试调方案' : '当前试调草稿',
    name: data.name || WorkbenchTerms.trial_source_label(data.base_identity),
    status: data.scenario_ref ? '已保存的试调方案' : '试调草稿 · ' + WorkbenchTerms.trial_draft_status(data.status),
    ...(data.baseline.version !== null ? { version: '建草稿时的正式计划 第 ' + data.baseline.version + ' 版' } : {}),
  } : null);
  const commands = S.useCommands(receipt => {
    const d = receipt.data, next = d.scenario_ref ? { scenario_ref: d.scenario_ref } : { draft_ref: d.draft_ref };
    setModal(null); setEditing(false); resetEditor(); setTarget(next); setDirectory(false); if (d.scenario_ref) { setSelected(null); setOrigin(null); } refresh();
    setNotice(d.scenario_ref ? '试调方案已保存。' : d.status === 'discarded' ? '草稿已放弃。' : '试调已保存。');
    notifyTarget(next);
  }, key);
  // 草稿详情读取的持有者：保存、放弃与工序调整的写票都按它判断能否再发；刷新成功读回的新结果就是新的依据。
  const basis = useWriteBasis(commands.ledger, read.result);
  const actions = { ...commands, blocked: commands.busy || !!key && (!read.result || !!read.error || read.loading || !!origin && !originalTask.task) };
  async function guard() {
    if (commands.busy) return false;
    if (!await WorkbenchGuards.confirmLeave({ owner: guardOwner })) return false;
    setError(null);
    if (commands.isUnconfirmed()) commands.abandon();
    if (editing) { commands.clearRejection(); setEditing(false); resetEditor(); }
    return true;
  }
  async function select(ref) {
    if (commands.busy) return false;
    if (ref !== selected && !await guard()) return false;
    setSelected(ref); return true;
  }
  async function inspectTask(ref) {
    if (commands.busy) return false;
    if (!await select(ref)) return false;
    setDetailsOpen(true); if (inspectFocus.current) inspectFocus.current();
    return true;
  }
  async function toggleDetails() {
    if (commands.busy) return false;
    if (!detailsOpen) { setDetailsOpen(true); return true; }
    if (await guard()) { setDetailsOpen(false); return true; }
    return false;
  }
  async function open(next) {
    if (commands.busy || !await guard()) return;
    try {
      C.check(!origin || !!next.draft_ref, '原任务定位只能打开试调草稿，不能把已保存的试调方案当成草稿。');
      C.target(next); const canonical = next.scenario_ref ? { scenario_ref: next.scenario_ref } : { draft_ref: next.draft_ref };
      commands.clearRejection();
      setTarget(canonical); stored.current = null; setSelected(null); setDetailsOpen(false); locatedOrigin.current = null; setNotice(''); setDirectory(false); refresh(); notifyTarget(canonical);
    }
    catch (error) { setError(error); }
  }
  // 刷新当前试调：有未决命令时先确认离开（守卫主人覆盖工序编辑器与保存/放弃窗），读回成功才放弃它；
  // 刷新锁、请求代次与“读取期间换了试调就作废”由受守卫的读取负责。读取失败由 read.error 显示。
  // 读回当前试调的新详情才结束上一笔命令失败；没有打开试调时只刷新目录（以 null 交接），不清。
  const reread = useGuardedRun({ intent: commands, guardOwner, getSubject: () => key });
  async function reload() {
    if (commands.busy || commands.refreshing || read.loading) return false;
    const outcome = await reread.run(() => {
      if (key) return read.reloadAndWait();
      refresh();
      return null;
    }, { onCommit: value => { if (value !== null) commands.clearRejection(); } });
    return outcome.status === 'committed';
  }
  // An actually rendered dialog owns the command feedback; the page below does not repeat it.
  const finishing = !!data && ['save', 'discard'].includes(modal), dialog = modal === 'create' || finishing;
  const scopeRange = data ? WorkbenchFormat.rangeWithTitle(data.time_scope.start, data.time_scope.end) : null;
  return <div className="plana trial-workspace" data-trial-workspace data-open-ref={key} data-open-kind={isScenario ? 'scenario' : 'draft'}>
    <h2 className="wb-page-title">试调排产方案</h2><header className="tt-tools">
      <U.Button icon="chevron-left" onClick={() => onNavigate('analysis', base || {})}>返回方案</U.Button>
      {historyOrigin && <U.Button icon="history" onClick={() => onNavigate('analysis', historyOrigin)}>返回历史走势</U.Button>}
      <U.Button icon="folder-open" disabled={commands.busy} onClick={() => setDirectory(!directory)} aria-expanded={directory}>草稿 / 试调方案列表</U.Button>
      <U.Button icon="plus" className="btn primary" disabled={commands.busy} onClick={async () => { if (await guard()) setModal('create'); }}>新增试调</U.Button>
      {key && <U.Button icon="refresh-cw" aria-label="刷新当前试调" busy={read.loading} disabled={commands.busy} onClick={reload}>刷新</U.Button>}
      {data && <><U.Download data={read.result ? read.result.data : null} /><details className="tt-refs wb-ref"><summary title={scopeRange.title}>{scopeRange.text}</summary>
        <div className="tt-source-body"><dl className="tt-source-facts">
          <div><dt>原安排</dt><dd>{WorkbenchTerms.trial_source_label(data.base_identity)} · 创建草稿时保存</dd></div><div><dt>试调安排</dt><dd>{data.scenario_ref ? '已保存的调整结果' : '当前调整结果'}</dd></div>
          {data.baseline.version !== null && <div><dt>建草稿时的正式计划</dt><dd>第 {data.baseline.version} 版</dd></div>}
          <div><dt>开始</dt><dd>{WorkbenchFormat.dateTime(data.time_scope.start, { seconds: true, fractions: true })}</dd></div><div><dt>结束</dt><dd>{WorkbenchFormat.dateTime(data.time_scope.end, { seconds: true, fractions: true })}</dd></div>
          {result && <div><dt>本次刷新时间</dt><dd>{WorkbenchFormat.dateTime(result.meta.as_of, { seconds: true, fractions: true })}</dd></div>}
        </dl><div className="tt-source-wide">交期数据：{WorkbenchTerms.delivery_coverage(data.comparison.delivery_summary)}</div>
          <WorkbenchReference entries={{ '草稿编号': data.draft_ref, ...(data.scenario_ref ? { '试调方案编号': data.scenario_ref } : {}), '来源编号': Object.values(data.base)[0] }} />
        </div>
      </details></>}
    </header>
    <U.ErrorBox error={error} />{!dialog && !editing && <U.ErrorBox error={commands.error} />}<U.ErrorBox error={originalTask.error} />
    {!dialog && !editing && commands.unconfirmed && !commands.busy && <U.Button icon="refresh-cw" className="btn primary" disabled={read.loading || Boolean(commands.refreshing)} onClick={commands.replay}>重试核对上次结果</U.Button>}
    {commands.error && !dialog && !editing && <U.Button icon="refresh-cw" onClick={() => reload()} disabled={commands.busy || read.loading || Boolean(commands.refreshing)}>刷新试调内容</U.Button>}
    {notice && <p role="status" className="tt-notice">{notice}</p>}
    {directory && <TrialCatalog.Directory revision={revision} onOpen={open} disabled={commands.busy} filterBase={currentBase}
      fixedBase={origin ? { plan_ref: origin.plan_ref } : null} />}
    <U.ErrorBox error={read.error} />{key && (read.loading || read.error) && <p className="tt-muted" role="status">{read.loading ? '正在刷新，暂时不能提交。' : '下面是上次读到的内容，刷新成功后可继续提交。'}</p>}
    {!data && <div className="tt-empty" role="status">{read.loading ? '正在读取试调…' : '尚未打开试调草稿或试调方案'}</div>}
    {data && <>
      <TrialResults.Summary data={data} /><div className="tt-main wb-gantt-detail-layout" data-details-open={detailsOpen || undefined}><div className="wb-gantt-main-column">
        <TrialGantt key={key} data={data} selected={selected} onSelect={select} detailsOpen={detailsOpen} onToggleDetails={toggleDetails} />
        <TrialResults.Results key={key} data={data} adoptions={adoptions} onSelect={inspectTask} /></div>
        {detailsOpen && <TrialDetails data={data} selected={selected} commands={actions} basis={basis} onSelect={inspectTask} onEditing={setEditing} onRecheck={reload} guardOwner={guardOwner} editorRevision={editorRevision} inspectFocus={inspectFocus} onCollapse={toggleDetails} />}</div>
      <footer className="tt-footer">{data.validation.constraints_status !== 'valid' && <strong>约束检查：{WorkbenchTerms.trial_constraint_status(data.validation.constraints_status)}</strong>}
        <div className="tt-tools"><U.Button icon="x" disabled={data.status !== 'editing' || actions.blocked} onClick={async () => { if (await guard()) setModal('discard'); }}>放弃草稿</U.Button>
          <U.Button icon="check" className="btn primary" disabled={data.status !== 'editing' || actions.blocked} onClick={async () => { if (await guard()) setModal('save'); }}>保存试调方案</U.Button>
          {/* 确收采用后详情与目录照常重读；这个方案的采用记录丢弃旧读票、从第一页重读（打开着的立即读，收起的下次打开再读）。 */}
          {data.scenario_ref ? renderAdoption({ data, onNavigate, disabled: actions.blocked,
            onAdopted: () => { TrialAdoptionHistoryState.restart(data.scenario_ref); noteAdoption(); refresh(); } }) :
            <U.Button icon="check" reason="请先保存试调方案，再做正式采用。">采用方案</U.Button>}</div></footer>
      </>}
    {modal === 'create' && <TrialCatalog.Create initialBase={origin ? { plan_ref: origin.plan_ref } : currentBase} initialScope={initialTarget.base ? initialTarget.scope || {} : {}}
      fixedBase={!!origin} onExisting={origin ? () => { commands.clearRejection(); setModal(null); setDirectory(true); } : undefined} commands={commands} onClose={() => { commands.clearRejection(); setModal(null); }} />}
    {finishing && <Finish data={data} kind={modal} commands={actions} basis={basis} guardOwner={guardOwner} onClose={() => { commands.clearRejection(); setModal(null); }} onRecheck={reload} />}
  </div>;
}
// initialTarget: {} | {draft_ref} | {scenario_ref} | {base:{plan_ref|candidate_ref},scope?}.
// task_origin stays in navigation only; saved scenarios clear the original-task focus.
function WorkbenchTrialWorkspace({ initialTarget, onNavigate, renderAdoption, onTargetChange }) {
  try { C.target(initialTarget); }
  catch (error) { return <div className="trial-workspace"><U.ErrorBox error={error} /></div>; }
  // 从试调去的页面沿用试调的返回链接，历史走势这类根返回入口仍能沿返回链找到；回到历史走势本身时不再挂。
  const back = initialTarget.return_to;
  const navigate = (view, context = {}) => onNavigate(view, back && context.source !== 'run_history' ? { ...context, return_to: back } : context);
  return <Session key={JSON.stringify(initialTarget)} initialTarget={initialTarget} onNavigate={navigate} renderAdoption={renderAdoption} onTargetChange={onTargetChange} />;
}
export { WorkbenchTrialWorkspace, Session as TrialWorkspaceSession, Finish as TrialFinish };
export default WorkbenchTrialWorkspace;
