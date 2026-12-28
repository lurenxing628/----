import { Button, useFormErrorReveal } from './ResourceControls.jsx';
import SystemMaintenanceAPI from './SystemMaintenanceAPI.js';
import R from './SystemRestoreStatus.js';
import React, { createPortal } from './shared/runtime/react.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import { WorkbenchError, WorkbenchReference } from './WorkbenchReferences.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';

const RESTART_POLL_INTERVAL_MS = 400;
const RESTART_TIMEOUT_MS = 30000;

function pickActiveRecord(candidates, hostJob) {
  return (
    candidates
      .filter((item) => item && item.kind === 'file_operation' && (!hostJob || item.operation.job_ref === hostJob))
      .sort(
        (a, b) =>
          Number(b.operation.terminal) - Number(a.operation.terminal) ||
          b.operation.history.length - a.operation.history.length ||
          b.operation.updated_at.localeCompare(a.operation.updated_at),
      )[0] || null
  );
}

function SystemRestorePanel({ command, theme, onSetTheme }) {
  const { host, inFlightRestore } = command;
  const hostJob = (host && host.job_ref) || '';
  const currentJobRef = hostJob || (inFlightRestore ? inFlightRestore.jobRef : '');
  const [reference, setReference] = React.useState(currentJobRef);
  const [queried, setQueried] = React.useState(false),
    [queriedReference, setQueriedReference] = React.useState('');
  const [queriedResult, setQueriedResult] = React.useState(null),
    [activeResult, setActiveResult] = React.useState(null);
  const [error, setError] = React.useState(null),
    [activeError, setActiveError] = React.useState(null),
    [downloadError, setDownloadError] = React.useState(null),
    [busy, setBusy] = React.useState(false),
    [restarting, setRestarting] = React.useState(false),
    [notice, setNotice] = React.useState('');
  const screen = React.useRef(null),
    controller = React.useRef(null),
    restartController = React.useRef(null),
    restartTimer = React.useRef(null),
    restartBusyRef = React.useRef(false),
    problemRef = React.useRef(null),
    activeErrorRef = React.useRef(null),
    downloadErrorRef = React.useRef(null);
  React.useEffect(() => {
    if (!reference && currentJobRef) setReference(currentJobRef);
  }, [currentJobRef]);
  React.useLayoutEffect(() => {
    const root = document.getElementById('root'),
      previous = root && root.inert,
      focus = document.activeElement;
    if (root) root.inert = true;
    if (screen.current) screen.current.focus();
    return () => {
      if (root) root.inert = previous;
      if (controller.current) controller.current.abort();
      if (restartTimer.current) {
        clearTimeout(restartTimer.current);
        restartTimer.current = null;
      }
      if (restartController.current) {
        restartController.current.abort();
        restartController.current = null;
      }
      restartBusyRef.current = false;
      if (focus && focus.isConnected) focus.focus();
    };
  }, []);
  // 单一维护观测：同时驱动面板标题、当前维护编号、查询展示与维护诊断导出。
  const result = queried ? queriedResult : command.result;
  const op = result && result.kind === 'file_operation' ? result.operation : null;
  const activeRecord = pickActiveRecord([queriedResult, activeResult, command.result], hostJob);
  const activeOp = activeRecord ? activeRecord.operation : null;
  const description = R.describe(host, op, activeOp, inFlightRestore),
    waiting = busy || command.busy || command.hostBusy || restarting;
  const canRestart = Boolean(
    host && host.state === 'restart_required' && !description.uncertain && host.restart_supported === true,
  );
  const problem = error || command.hostError || command.error;
  useFormErrorReveal({ error: [error, command.hostError, command.error], scopeRef: screen, feedbackRef: problemRef });
  useFormErrorReveal({ error: activeError, scopeRef: screen, feedbackRef: activeErrorRef });
  useFormErrorReveal({ error: downloadError, scopeRef: screen, feedbackRef: downloadErrorRef });
  const diagnosticReference = queried ? queriedReference : currentJobRef;
  const diagnosticQueryError = queried ? null : command.hostError;
  async function lookup(event) {
    event.preventDefault();
    if (waiting) return;
    const trimmed = reference.trim();
    setBusy(true);
    setError(null);
    setDownloadError(null);
    setNotice('');
    const nextController = new AbortController();
    controller.current = nextController;
    try {
      const value = await SystemMaintenanceAPI.lookupJob(trimmed, nextController.signal);
      if (activeRecord) setActiveResult(activeRecord);
      setQueried(true);
      setQueriedReference(trimmed);
      setQueriedResult(value);
      setActiveError(null);
      command.syncLookup(value);
      const activeJobRef = value.host.state !== 'ready' ? value.host.job_ref || hostJob : '';
      if (
        activeJobRef &&
        activeJobRef !== trimmed &&
        !(activeOp && activeOp.job_ref === activeJobRef && activeOp.terminal)
      ) {
        try {
          const activeValue = await SystemMaintenanceAPI.lookupJob(activeJobRef, nextController.signal);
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
    } catch (lookupProblem) {
      if (lookupProblem.name === 'AbortError') return;
      setError(lookupProblem);
    } finally {
      if (!nextController.signal.aborted && controller.current === nextController) setBusy(false);
    }
  }
  async function restartHost() {
    if (restartBusyRef.current || waiting || !canRestart) return;
    restartBusyRef.current = true;
    setRestarting(true);
    setError(null);
    setDownloadError(null);
    setNotice('');
    if (restartTimer.current) {
      clearTimeout(restartTimer.current);
      restartTimer.current = null;
    }
    if (restartController.current) restartController.current.abort();
    const nextController = new AbortController();
    restartController.current = nextController;
    let previousInstanceId = '';
    try {
      const receipt = await SystemMaintenanceAPI.restartRestoreHost(nextController.signal);
      if (nextController.signal.aborted || restartController.current !== nextController) return;
      previousInstanceId = receipt.previous_instance_id;
    } catch (restartProblem) {
      if (
        nextController.signal.aborted ||
        restartController.current !== nextController ||
        restartProblem.name === 'AbortError'
      )
        return;
      restartController.current = null;
      restartBusyRef.current = false;
      setRestarting(false);
      setError(restartProblem);
      return;
    }
    const deadline = Date.now() + RESTART_TIMEOUT_MS;
    const poll = async () => {
      if (nextController.signal.aborted || restartController.current !== nextController) return;
      try {
        const res = await SystemMaintenanceAPI.probeHealth(nextController.signal);
        if (nextController.signal.aborted || restartController.current !== nextController) return;
        if (
          res &&
          res.status === 200 &&
          res.body &&
          res.body.status === 'ok' &&
          res.body.instance_id &&
          res.body.instance_id !== previousInstanceId
        ) {
          restartTimer.current = null;
          window.location.replace('/workbench?view=dashboard');
          return;
        }
      } catch (probeProblem) {
        if (
          nextController.signal.aborted ||
          restartController.current !== nextController ||
          probeProblem.name === 'AbortError'
        )
          return;
      }
      if (Date.now() >= deadline) {
        restartTimer.current = null;
        restartController.current = null;
        restartBusyRef.current = false;
        setRestarting(false);
        setNotice('软件未在 30 秒内完成重启，请手动关闭并重新启动软件，或点「重新查询状态」核对。');
        return;
      }
      restartTimer.current = setTimeout(poll, RESTART_POLL_INTERVAL_MS);
    };
    restartTimer.current = setTimeout(poll, RESTART_POLL_INTERVAL_MS);
  }
  const fileLabel =
    op && op.action === 'create' ? '新增备份文件' : op && op.action === 'delete' ? '目标备份文件' : '选定备份';
  const protectionValue =
    op && op.action !== 'restore'
      ? '不适用（仅恢复操作生成保护副本）'
      : (op && op.protection_filename) || '保护副本状态待确认';
  const hostStateText = inFlightRestore
    ? '正在提交恢复操作（提交前状态：' + (host ? R.hostLabels[host.state] : '尚未读到') + '）'
    : host
      ? R.hostLabels[host.state]
      : '正在查询维护状态';
  const fields = [
    ['结果来源', '维护记录'],
    ['该次维护记录的数据库来源', description.origin],
    [
      fileLabel,
      (op && op.filename) ||
        (!queried && command.selection
          ? command.selection.filename + '（页面上选的，还没有确认）'
          : '维护记录尚未确认'),
    ],
    ['恢复前保护副本', protectionValue],
    ...(op && op.note ? [['备份备注', op.note]] : []),
    ['操作记录', op && op.audit_persisted ? '已留存；当前数据库内容仍需重启后读取' : '未确认留存'],
    ['软件状态', hostStateText],
  ];
  return createPortal(
    <div
      className="sm-workbench sm-maintenance-workspace plana sm-restore-screen"
      data-restore-maintenance="warm"
      ref={screen}
      tabIndex={-1}
    >
      <header className="sm-restore-bar">
        <strong>APS 智能排产 · 系统维护</strong>
        <fieldset className="sm-choice">
          <legend>主题</legend>
          {[
            ['light', '浅色'],
            ['dark', '深色'],
          ].map(([value, label]) => (
            <label key={value}>
              <input type="radio" name="restore-theme" checked={theme === value} onChange={() => onSetTheme(value)} />
              {label}
            </label>
          ))}
        </fieldset>
      </header>
      <main className="sm-restore-content">
        <h1>{description.title}</h1>
        <p className="sm-meta">维护状态</p>
        <section aria-label="维护结果">
          <h2
            className={op && op.state === 'succeeded' && !description.uncertain ? 'sm-tone-success' : 'sm-tone-warning'}
          >
            {description.state}
          </h2>
          <p className="sm-notice">{description.guidance}</p>
          <WorkbenchError ref={problemRef} error={problem} />
          {activeError && (
            <div ref={activeErrorRef} className="sm-notice sm-tone-warning" role="alert" data-restore-active-error>
              <p>
                所查历史维护记录已读取，但当前活动维护单{hostJob ? '（' + hostJob + '）' : ''}
                读取失败；当前系统维护结果仍待确认，请点「重新查询状态」继续核对。
              </p>
              <WorkbenchError error={activeError} />
            </div>
          )}
          {restarting ? (
            <p className="sm-notice" role="status">
              正在重启软件，完成后将自动重新进入工作台，请稍候…
            </p>
          ) : (
            waiting && <p role="status">正在查询维护状态…</p>
          )}
          {notice && <p role="status">{notice}</p>}
          {downloadError && (
            <div ref={downloadErrorRef} data-restore-download-error>
              <WorkbenchError error={downloadError} fallback="维护诊断导出失败，请重试。" />
            </div>
          )}
          {op && <p>{op.message}</p>}
          {result && result.kind === 'not_recorded' && <p role="status">{result.message}</p>}
          <dl className="sm-restore-facts">
            {fields.map(([label, value]) => (
              <div key={label}>
                <dt>{label}</dt>
                <dd>{value}</dd>
              </div>
            ))}
          </dl>
          {currentJobRef ? (
            <WorkbenchReference label="当前维护记录编号" value={currentJobRef} />
          ) : (
            <p className="sm-meta">没有读到维护记录编号，可以在下面输入。</p>
          )}
          {op &&
            (host && host.state === 'ready' && !inFlightRestore ? (
              <p className="sm-note">当前显示历史维护记录；系统当前运行正常。</p>
            ) : !host || host.job_ref == null ? (
              <p className="sm-note">当前归属待确认；软件仍处于维护停止状态。</p>
            ) : (
              host.job_ref !== op.job_ref && <p className="sm-note">当前显示历史维护记录；软件仍处于维护停止状态。</p>
            ))}
          {op && (
            <>
              <WorkbenchReference label="这条结果的维护记录编号" value={op.job_ref} />
              <p className="sm-meta">更新时间 {WorkbenchFormat.dateTime(op.updated_at)}</p>
            </>
          )}
          <div className="sm-actions">
            {canRestart && (
              <Button
                icon="refresh-cw"
                className="btn primary"
                disabled={waiting}
                busy={restarting}
                onClick={restartHost}
              >
                立即重启服务并重新进入
              </Button>
            )}
            <Button
              icon="refresh-cw"
              disabled={waiting}
              onClick={() => {
                setQueried(false);
                setQueriedReference('');
                setQueriedResult(null);
                setActiveResult(null);
                setError(null);
                setActiveError(null);
                setDownloadError(null);
                setNotice('');
                command.inspectHost();
              }}
            >
              重新查询状态
            </Button>
            <Button
              transfer="export"
              onClick={() => {
                try {
                  R.download(host, result, {
                    reference: diagnosticReference,
                    activeResult: activeRecord,
                    inFlight: inFlightRestore,
                    queryError: diagnosticQueryError,
                    activeError,
                    commandError: command.error,
                  });
                  setDownloadError(null);
                  setNotice(WorkbenchTerms.download_started(R.DIAGNOSTIC_FILENAME) + '。');
                } catch (downloadProblem) {
                  setNotice('');
                  setDownloadError(downloadProblem);
                }
              }}
            >
              导出维护诊断
            </Button>
            <a href="/workbench?view=dashboard">重新检查启动状态</a>
          </div>
        </section>
        <section aria-label="按编号查询">
          <h2>查询维护记录</h2>
          <form onSubmit={lookup}>
            <div className="sm-restore-query">
              <label className="sm-field">
                <span>维护记录编号</span>
                <input
                  aria-label="查询编号"
                  value={reference}
                  maxLength={128}
                  autoComplete="off"
                  spellCheck={false}
                  onChange={(event) => setReference(event.target.value)}
                />
              </label>
              <Button icon="search" type="submit" disabled={waiting}>
                查询维护结果
              </Button>
            </div>
          </form>
        </section>
        {op && (
          <details className="sm-rules">
            <summary>维护阶段与核对信息</summary>
            <p>
              维护记录编号：<code>{op.job_ref}</code> · 结果代码：<code>{op.code}</code>
            </p>
            {op.history.map((step, index) => (
              <p key={index}>
                {WorkbenchFormat.dateTime(step.time)} · {step.label}
              </p>
            ))}
            {op.source_facts.map((fact) => (
              <p key={fact.label}>
                {fact.label}：{fact.value}
              </p>
            ))}
            <p>内容与完整性状态来自对应维护任务。</p>
          </details>
        )}
      </main>
    </div>,
    document.body,
  );
}

export { SystemRestorePanel };
export default SystemRestorePanel;
