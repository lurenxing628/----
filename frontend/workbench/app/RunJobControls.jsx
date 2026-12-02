import React from './shared/runtime/react.js';
import { Pager, Button, Modal } from './ResourceControls.jsx';
import A from './RunJobAPI.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import RunPresentation from './RunPresentation.js';
import RunGenerationContract from './RunGenerationContract.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import { WorkbenchError } from './WorkbenchReferences.jsx';

function Progress({ run }) {
  const [now, setNow] = React.useState(Date.now);
  React.useEffect(() => {
    if (run.finished_at) return undefined;
    const timer = setInterval(() => { if (!document.hidden) setNow(Date.now()); }, 1000);
    return () => clearInterval(timer);
  }, [run.run_ref, run.finished_at]);
  // 统一搜索不报告候选计数进度，计算中只显示不确定进度条。
  const computing = !A.terminal(run);
  return <div className="rj-progress" data-run-progress><p><strong>{RunPresentation.stage(run)}</strong><span>{run.started_at ? '处理用时' : run.finished_at ? '提交后用时' : '已等待'} {RunPresentation.elapsed(run, now)}</span></p>
    {computing && <div className="rj-bar rj-bar-indeterminate" role="progressbar" aria-label="排产计算进度" aria-valuemin={0} aria-valuemax={100} aria-valuetext="正在计算，进度未知">
      <i className="rj-bar-fill" /></div>}
  </div>;
}
function Status({ run }) {
  return <span className={'pill ' + (run.state === 'complete' ? 'ok' : ['failed', 'partial', 'interrupted'].includes(run.state) ? 'warn' : 'off')} data-run-state={run.state}>
    <span className="dot" />{WorkbenchTerms.run_status(run.state)}</span>;
}
// 不重排时段：本次没填时按交付设置，有同一次排产检查的结果就把推算出的时段一并写出来。
function holdText(value, effective) {
  const T = WorkbenchTerms;
  if (value.hold_window === undefined && effective && effective.hold_window_source === 'default') return '按交付设置：' + T.hold_window(effective.hold_window);
  return T.hold_window(value.hold_window);
}
function RunOptions({ value, timeBudget = value.time_budget_seconds }) {
  const G = RunGenerationContract;
  return <><div><dt>主目标</dt><dd>{G.objectiveLabel(value.primary_objective)}</dd></div>
    <div><dt>同时探索</dt><dd>{value.target_objectives.map(G.objectiveLabel).join(' · ')}</dd></div>
    <div><dt>总计算预算</dt><dd>{timeBudget} 秒</dd></div>
    <div><dt>生成方式</dt><dd>{WorkbenchTerms.condition_value('algo_mode', value.algo_mode)}</dd></div></>;
}
function Scope({ preview, effective, operationCount, timeBudget }) {
  const value = preview.normalized_input;
  return <dl className="rj-scope"><div><dt>本次范围</dt><dd>{value.batch_refs.length} 批{operationCount !== undefined && ' · ' + operationCount + ' 道工序'}</dd></div>
    <div><dt>排产日期</dt><dd>{value.start_date} 至 {value.end_date}</dd></div>
    <div><dt>物料齐套规则</dt><dd>{WorkbenchTerms.material_strategy(value.material_strategy, value.ready_check)}</dd></div><div><dt>齐套检查</dt><dd>{value.ready_check ? '开启' : '关闭'}</dd></div>
    <div><dt>缺资源工序</dt><dd>{WorkbenchTerms.missing_resource_policies[value.missing_resource_policy]}</dd></div>
    <div><dt>不重排时段</dt><dd data-hold-window>{holdText(value, effective)}</dd></div>
    <div><dt>已有报工</dt><dd>{WorkbenchTerms.completed_policies[value.completed_policy]}</dd></div>
    {preview.run_options && <RunOptions value={preview.run_options} timeBudget={timeBudget} />}</dl>;
}
function Reasons({ rows }) {
  const groups = new Map();
  rows.forEach(row => { const id = row.code + '\n' + row.message, group = groups.get(id); if (group) group.count += 1; else groups.set(id, { ...row, count: 1 }); });
  return <div className="rj-notice" role="status">{Array.from(groups.values()).slice(0, 20).map((row, index) => <div key={index}>
    {row.message}{row.count > 1 ? '（' + row.count + ' 项）' : ''}
  </div>)}{groups.size > 20 && <div>另有 {groups.size - 20} 类原因，请返回排产检查核对。</div>}</div>;
}
function BatchNames({ rows }) {
  const [page, setPage] = React.useState(1), pages = Math.max(1, Math.ceil(rows.length / 20));
  return <div className="rj-batch-names"><ol start={(page - 1) * 20 + 1}>{rows.slice((page - 1) * 20, page * 20).map(row => <li key={row.batch_ref}>
    <strong>{row.batch_id}</strong><span>{row.part_no} · {row.part_label}</span>
  </li>)}</ol>{rows.length > 20 && <Pager page={page} pages={pages} total={rows.length} size={20} unit="批" label="批次" onPage={setPage} />}</div>;
}
function BusinessScope({ value }) {
  return <dl className="rj-business-scope"><div><dt>本次范围</dt><dd>{value.batch_count} 批 · {value.operation_count} 道工序</dd></div>
    <div><dt>排产日期</dt><dd>{WorkbenchFormat.date(value.start_date)} 至 {WorkbenchFormat.date(value.end_date)}</dd></div>
    <RunOptions value={value.run_options} /></dl>;
}
function Budget({ value, disabled, hasPreview, unconfirmed, onChange, onEditing }) {
  const modeFor = value => value === 10 ? '10' : value === 30 ? '30' : 'custom';
  const [mode, setMode] = React.useState(() => modeFor(value)), [draft, setDraft] = React.useState(String(value)), [error, setError] = React.useState('');
  const intentSeq = React.useRef(0), mounted = React.useRef(true), inFlightDraft = React.useRef(null), prevValue = React.useRef(value);
  React.useEffect(() => { mounted.current = true; return () => { mounted.current = false; intentSeq.current++; }; }, []);
  React.useEffect(() => {
    if (prevValue.current === value) return;
    prevValue.current = value;
    inFlightDraft.current = null; setMode(modeFor(value)); setDraft(String(value)); setError(''); onEditing(false);
  }, [value]);
  async function commit() {
    const trimmed = draft.trim();
    if (inFlightDraft.current !== null && inFlightDraft.current === trimmed) return;
    const seq = ++intentSeq.current;
    const next = /^\d+$/.test(trimmed) ? Number(trimmed) : null;
    if (!RunGenerationContract.budget(next)) { setError('请输入至少 1 秒的整数。'); onEditing(true); return; }
    setError('');
    if ((hasPreview || unconfirmed) && next === value) { onEditing(false); return; }
    inFlightDraft.current = trimmed;
    try {
      const accepted = await onChange(next);
      if (!mounted.current || intentSeq.current !== seq) return;
      if (accepted === false) { setMode(modeFor(value)); setDraft(String(value)); onEditing(false); }
      else if (accepted !== null) onEditing(false);
    } finally {
      if (intentSeq.current === seq) inFlightDraft.current = null;
    }
  }
  return <div className="rj-tools"><label>计算时间<select aria-label="计算时间" value={mode} disabled={disabled} onChange={async event => {
    const seq = ++intentSeq.current;
    inFlightDraft.current = null;
    const next = event.target.value; setError('');
    if (next === 'custom') { setMode(next); setDraft(''); onEditing(true); return; }
    setMode(next); setDraft(next);
    if ((hasPreview || unconfirmed) && Number(next) === value) { onEditing(false); return; }
    const accepted = await onChange(Number(next));
    if (!mounted.current || intentSeq.current !== seq) return;
    if (accepted === false) { setMode(modeFor(value)); setDraft(String(value)); onEditing(false); }
    else if (accepted !== null) { setMode(next); onEditing(false); }
  }}><option value="10">常规 · 10 秒</option><option value="30">深入 · 30 秒</option><option value="custom">自定义秒数</option></select></label>
    {mode === 'custom' && <label>自定义秒数<input type="text" inputMode="numeric" aria-label="自定义计算秒数" value={draft} disabled={disabled}
      onChange={event => { intentSeq.current++; inFlightDraft.current = null; setDraft(event.target.value); setError(''); onEditing(true); }} onBlur={commit}
      onKeyDown={event => { if (event.key === 'Enter') { event.preventDefault(); commit(); } }} /></label>}
    {error && <span role="alert">{error}</span>}</div>;
}
function Confirmation({ preview, preflight, effective, batches, operationCount, timeBudget, onBudgetChange, onEditingBudget, guardOwner, busy, submitting, unconfirmed, error, onConfirm, onReplay, onClose, onRetry }) {
  const [page, setPage] = React.useState(1), [editingBudget, setEditingBudget] = React.useState(false), values = preflight.normalized_input.batch_refs, pages = Math.max(1, Math.ceil(values.length / 20));
  const labels = new Map(batches.map(row => [row.batch_ref, row])), warnings = preview ? preview.warnings : preflight.warnings;
  const updateEditing = next => { setEditingBudget(next); onEditingBudget(next); };
  return <Modal title="确认本次候选排产" icon="play" onClose={onClose} guardOwner={guardOwner} locked={submitting} footer={<>
    <Button onClick={() => onClose()} disabled={submitting}>取消</Button>
    {(!preview || unconfirmed) && !busy && <Button icon="refresh-cw" disabled={editingBudget} onClick={onRetry}>重新核对</Button>}
    <Button icon="play" className="btn primary" busy={busy} disabled={!unconfirmed && (!preview || editingBudget)} onClick={unconfirmed ? onReplay : onConfirm}>确认开始排产</Button></>}>
    <div className="modal-body run-job-panel rj-confirm"><Scope preview={preflight} effective={effective} operationCount={operationCount} timeBudget={timeBudget} />
      <Budget value={timeBudget} hasPreview={Boolean(preview) && !unconfirmed} unconfirmed={unconfirmed} disabled={submitting || (unconfirmed && busy)} onChange={onBudgetChange} onEditing={updateEditing} />
      <p className="rj-muted">预算用于一次共同优化；结果有 1—3 份，实际相同方案会合并。{preflight.run_options.algo_mode === 'greedy' && '快速计算可能得到一份方案。'}</p>
      {busy && !submitting && <p role="status">正在按本次预算重新检查并核对排产条件。</p>}
      <WorkbenchError error={error} />
      {unconfirmed && !busy && <Button icon="refresh-cw" className="btn primary" onClick={onReplay}>重试核对上次结果</Button>}
      <p className="rj-muted">计算完成后可比较候选方案，再选择是否采用为正式计划。</p>
      <h3>本次选中的批次</h3><ol className="rj-confirm-batches" start={(page - 1) * 20 + 1}>
        {values.slice((page - 1) * 20, page * 20).map(value => <li key={value}>{labels.get(value).batch_id}</li>)}</ol>
      {values.length > 20 && <Pager page={page} pages={pages} total={values.length} size={20} unit="批" label="批次" onPage={setPage} />}
      {!!warnings.length && <Reasons rows={warnings} />}</div>
  </Modal>;
}
function Record({ run, paused, retryPaused, checking, verified, actions, navigation, onNavigate }) {
  const queryLabel = checking ? '正在读取排产记录' : '暂未读到这次排产记录';
  const saved = run && run.result_persisted;
  return <section aria-label="本次排产记录" className="rj-record"><div className="rj-heading rj-business-heading"><h2>本次排产</h2>{run ? <Status run={run} /> : <span role="status" data-query-state={checking ? 'querying' : 'idle'}>{queryLabel}</span>}
    <div className="rj-business-actions">{navigation}{actions}</div></div>
    {run && !verified && <p className="rj-muted">下面是上次读到的结果，这次刷新还没完成。</p>}
    {run && <><BusinessScope value={run.scope_summary} /><Progress run={run} />
      {saved && <p className="rj-muted">本次保存 {run.candidates.length} 份方案。</p>}
      {run.error && <div className="rj-notice" role="alert">{run.error.message}</div>}
      <div className="rj-tools">{saved && <Button icon="chart" disabled={!verified} onClick={() => onNavigate('run', { run_ref: run.run_ref })}>查看本次排产结果</Button>}
        {A.terminal(run) && !saved && <Button icon="arrow-left" onClick={() => onNavigate('run', {})}>返回排产检查</Button>}</div>
      <details className="rj-record-details"><summary>排产记录详情</summary><dl className="rj-scope">
        {[['提交时间', run.accepted_at], ['开始处理', run.started_at], ['结束时间', run.finished_at]].filter(([, value]) => value).map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{WorkbenchFormat.dateTime(value, { seconds: true, fractions: true })}</dd></div>)}
        <div><dt>保存的目标</dt><dd>{run.scope_summary.objective_label}</dd></div>
      </dl><BatchNames rows={run.scope_summary.batches} />
      </details></>}
    <p className="rj-muted rj-query-summary" role="status">
      {retryPaused ? <span>已暂停自动查询。请点「刷新本次排产」再次核对。</span> : !A.terminal(run) && <span>{paused ? '页面已切走，返回后继续查询。' : checking ? '正在读取排产记录。' : '等待下次查询。'}</span>}
    </p>
  </section>;
}
const RunJobControls = { Button, Confirmation, Scope, Reasons, Record };
export { RunJobControls, Button, Confirmation, Scope, Reasons, Record };
export default RunJobControls;
