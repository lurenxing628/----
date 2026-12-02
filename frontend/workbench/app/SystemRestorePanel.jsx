import React, { createPortal } from './shared/runtime/react.js';
import C from './SystemMaintenanceControls.jsx';
import R from './SystemRestoreStatus.js';
import SystemMaintenanceAPI from './SystemMaintenanceAPI.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';

function SystemRestorePanel({ command, theme, onSetTheme }) {
  const { host } = command;
  const hostJob = host && host.job_ref || '';
  const [reference, setReference] = React.useState(hostJob);
  const [queried, setQueried] = React.useState(false), [queriedResult, setQueriedResult] = React.useState(null), [activeResult, setActiveResult] = React.useState(null);
  const [error, setError] = React.useState(null), [activeError, setActiveError] = React.useState(null), [busy, setBusy] = React.useState(false), [notice, setNotice] = React.useState('');
  const screen = React.useRef(null), controller = React.useRef(null);
  React.useEffect(() => { if (!reference && hostJob) setReference(hostJob); }, [hostJob]);
  React.useLayoutEffect(() => {
    const root = document.getElementById('root'), previous = root && root.inert, focus = document.activeElement;
    const savedURL = location.href, savedState = history.state;
    const stay = event => { event.stopImmediatePropagation(); history.replaceState(savedState, '', savedURL); };
    if (root) root.inert = true;
    if (screen.current) screen.current.focus(); window.addEventListener('popstate', stay, true);
    return () => { if (root) root.inert = previous; window.removeEventListener('popstate', stay, true);
      if (controller.current) controller.current.abort(); if (focus && focus.isConnected) focus.focus(); };
  }, []);
  const result = queried ? queriedResult : command.result;
  const op = result && result.kind === 'file_operation' ? result.operation : null;
  const activeOp = [queriedResult, activeResult, command.result]
    .map(item => item && item.kind === 'file_operation' ? item.operation : null)
    .filter(item => item && (!hostJob || item.job_ref === hostJob))
    .sort((a, b) => Number(b.terminal) - Number(a.terminal)
      || b.history.length - a.history.length
      || String(b.updated_at || '').localeCompare(String(a.updated_at || '')))[0] || null;
  const description = R.describe(host, op, activeOp), waiting = busy || command.busy || command.hostBusy;
  const problem = error || command.hostError || command.error;
  const diagnosticProblem = problem || activeError;
  async function lookup(event) {
    event.preventDefault(); if (waiting) return;
    const trimmed = reference.trim();
    setBusy(true); setError(null); setActiveError(null); setNotice(''); setQueried(true); setQueriedResult(null);
    controller.current = new AbortController();
    try {
      const value = await SystemMaintenanceAPI.lookupJob(trimmed, controller.current.signal);
      setQueriedResult(value);
      command.syncLookup(value);
      const effectiveHost = value.host || host;
      const activeJobRef = effectiveHost && effectiveHost.state !== 'ready' ? (effectiveHost.job_ref || hostJob) : '';
      if (activeJobRef && activeJobRef !== trimmed && !(activeOp && activeOp.job_ref === activeJobRef && activeOp.terminal)) {
        try {
          const activeValue = await SystemMaintenanceAPI.lookupJob(activeJobRef, controller.current.signal);
          if (activeValue.kind === 'file_operation') setActiveResult(activeValue);
          else setActiveResult(null);
          command.syncLookup(activeValue);
          setActiveError(null);
        } catch (activeProblem) {
          if (activeProblem.name === 'AbortError') return;
          // 历史详情查询成功，但当前活动单读取失败：分开记录错误，绝不吞错，同时保留待确认状态。
          setActiveError(activeProblem);
        }
      }
    } catch (problem) {
      if (problem.name === 'AbortError') return;
      setError(problem);
    } finally {
      setBusy(false);
    }
  }
  const fields = [
    ['结果来源', '维护记录'],
    ['该次维护记录的数据库来源', description.origin],
    ['选定备份', op && op.filename || (!queried && command.selection ? command.selection.filename + '（页面上选的，还没有确认）' : '维护记录尚未确认')],
    ['恢复前保护副本', op && op.protection_filename || '保护副本状态待确认'],
    ['操作记录', op && op.audit_persisted ? '已留存；当前数据库内容仍需重启后读取' : '未确认留存'],
    ['软件状态', host ? R.hostLabels[host.state] : '正在查询维护状态']
  ];
  return createPortal(<div className="sm-workbench sm-maintenance-workspace plana sm-restore-screen" data-restore-maintenance="warm" ref={screen} tabIndex={-1}>
    <header className="sm-restore-bar"><strong>APS 智能排产 · 系统维护</strong><fieldset className="sm-choice"><legend>主题</legend>{[['light', '浅色'], ['dark', '深色']].map(([value, label]) =>
      <label key={value}><input type="radio" name="restore-theme" checked={theme === value} onChange={() => onSetTheme(value)} />{label}</label>)}</fieldset></header>
    <main className="sm-restore-content"><h1>{description.title}</h1><p className="sm-meta">维护状态</p>
      <section aria-label="维护结果"><h2 className={op && op.state === 'succeeded' && !description.uncertain ? 'sm-tone-success' : 'sm-tone-warning'}>{description.state}</h2>
        <p className="sm-notice">{description.guidance}</p>
        <C.ErrorBox error={problem} />
        {activeError && <div className="sm-notice sm-tone-warning" role="alert" data-restore-active-error>
          <p>所查历史维护记录已读取，但当前活动维护单{hostJob ? '（' + hostJob + '）' : ''}读取失败；当前系统维护结果仍待确认，请点「重新查询状态」继续核对。</p>
          <C.ErrorBox error={activeError} />
        </div>}
        {waiting && <p role="status">正在查询维护状态…</p>}
        {notice && <p role="status">{notice}</p>}
        {op && <p>{op.message}</p>}{result && result.kind === 'not_recorded' && <p role="status">{result.message}</p>}
        <dl className="sm-restore-facts">{fields.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
        {hostJob ? <WorkbenchReference label="当前维护记录编号" value={hostJob} /> : <p className="sm-meta">没有读到维护记录编号，可以在下面输入。</p>}
        {op && (host && host.state === 'ready'
          ? <p className="sm-note">当前显示历史维护记录；系统当前运行正常。</p>
          : !host || host.job_ref == null
            ? <p className="sm-note">当前归属待确认；软件仍处于维护停止状态。</p>
            : host.job_ref !== op.job_ref && <p className="sm-note">当前显示历史维护记录；软件仍处于维护停止状态。</p>)}
        {op && <><WorkbenchReference label="这条结果的维护记录编号" value={op.job_ref} /><p className="sm-meta">更新时间 {WorkbenchFormat.dateTime(op.updated_at)}</p></>}
        <div className="sm-actions"><C.Button icon="refresh-cw" busy={waiting} onClick={() => { setQueried(false); setQueriedResult(null); setActiveResult(null); setError(null); setActiveError(null); command.inspectHost(); }}>重新查询状态</C.Button>
          <C.Button transfer="export" onClick={() => { try { R.download(host, result, diagnosticProblem); setNotice(WorkbenchTerms.download_started(R.DIAGNOSTIC_FILENAME) + '。'); } catch (problem) { setError(problem); } }}>导出维护诊断</C.Button>
          <a href="/workbench?view=dashboard">重新检查启动状态</a></div>
      </section>
      <section aria-label="按编号查询"><h2>查询维护记录</h2><form onSubmit={lookup}>
        <div className="sm-restore-query"><label className="sm-field"><span>维护记录编号</span><input aria-label="查询编号" value={reference} maxLength={128} autoComplete="off" spellCheck={false} onChange={event => setReference(event.target.value)} /></label>
          <C.Button icon="search" type="submit" busy={waiting} disabled={!reference.trim()}>查询维护结果</C.Button></div>
      </form></section>
      {op && <details className="sm-rules"><summary>维护阶段与核对信息</summary><p>维护记录编号：<code>{op.job_ref}</code> · 结果代码：<code>{op.code}</code></p>
        {op.history.map((step, index) => <p key={index}>{WorkbenchFormat.dateTime(step.time)} · {R.labels[step.state]}</p>)}
        {R.sourceFacts(op).map(([label, value]) => <p key={label}>{label}：{value}</p>)}
        <p>内容与完整性状态来自对应维护任务。</p></details>}
    </main>
  </div>, document.body);
}

export { SystemRestorePanel };
export default SystemRestorePanel;
