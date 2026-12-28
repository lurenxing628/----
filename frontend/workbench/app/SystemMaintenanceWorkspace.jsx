import { Button } from './ResourceControls.jsx';
import { stale } from './resource-contract.js';
import A from './SystemMaintenanceAPI.js';
import SystemMaintenanceConfig from './SystemMaintenanceConfig.jsx';
import { Outcome } from './SystemMaintenanceControls.jsx';
import SystemMaintenanceRecords from './SystemMaintenanceRecords.jsx';
import SystemRestorePanel from './SystemRestorePanel.jsx';
import SystemRestoreStatus from './SystemRestoreStatus.js';
import { failure } from './shared/contract/kit.js';
import T from './shared/network/transport.js';
import React from './shared/runtime/react.js';
import { useRefreshLock } from './shared/session/command-session.js';
import { errorText } from './WorkbenchErrorCopy.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import { WorkbenchError } from './WorkbenchReferences.jsx';

const HOST_FAILED = '维护状态查询失败，请点「重新查询」。';

// 文件维护操作的完整内存会话保存在模块级状态中（不落 localStorage/sessionStorage）：
// - 发送前即生成合法 32 位十六进制 job_ref 并写入 inFlight 广播，组件在途卸载重挂载仍保持 busy=true、阻止并发重发；
// - 未知结果或卸载后迟到超时直接转入 pendingJob，并按该精确 job_ref 调用 lookupJob 核对结果；
// - 查回真实落盘终态（terminal === true）后允许用户点击「已核对维护记录」清锁；
// - 查回 not_recorded 且宿主 state === 'ready' 时保留结果未知提示，允许点击「刷新状态并结束本次等待」，
//   显式 await 重读宿主状态与备份清单且确认宿主就绪可用后才清锁；未结束或宿主停机仍保持未决守卫。
function generateJobRef() {
  const bytes = new Uint8Array(16);
  window.crypto.getRandomValues(bytes);
  return Array.from(bytes, (value) => value.toString(16).padStart(2, '0')).join('');
}
const EMPTY_VERIFY = Object.freeze({
  seq: 0,
  status: 'idle',
  error: null,
  answer: null,
});
let fileSession = Object.freeze({
  inFlight: null,
  pendingJob: null,
  verify: EMPTY_VERIFY,
  outcome: null,
});
let verifySeq = 0;
let handledVerifySeq = 0;
let outcomeSeq = 0;
let handledOutcomeSeq = 0;
const fileSessionListeners = new Set();
function publishFileSession(patch) {
  fileSession = Object.freeze({ ...fileSession, ...patch });
  for (const listener of fileSessionListeners) listener(fileSession);
}
async function runVerifyPendingFile() {
  const pending = fileSession.pendingJob;
  if (!pending) return null;
  const seq = ++verifySeq;
  publishFileSession({
    verify: Object.freeze({ seq, status: 'loading', error: null, answer: null }),
  });
  try {
    const answer = await A.lookupJob(pending.jobRef);
    if (verifySeq !== seq) return null;
    const isTerminal = answer.kind === 'file_operation' && answer.operation.terminal === true;
    publishFileSession({
      verify: Object.freeze({
        seq,
        status: isTerminal ? 'verified' : 'pending',
        error: null,
        answer,
      }),
    });
    return answer;
  } catch (problem) {
    if (verifySeq !== seq) return null;
    publishFileSession({
      verify: Object.freeze({
        seq,
        status: 'error',
        error: problem,
        answer: null,
      }),
    });
    return null;
  }
}

function mergeHost(current, incoming, { preserveAvailability = false } = {}) {
  let next = incoming;
  // 宿主已停机且已获知非空 job_ref 时，不允许后续查询的空 job_ref 把已知归属冲掉。
  if (current && current.job_ref && next.job_ref === null && next.state !== 'ready') {
    next = { ...next, job_ref: current.job_ref };
  }
  // /jobs/{jobRef} 返回静态宿主状态（operations_available 恒为 false），不得覆盖已确认的动态可操作性。
  if (preserveAvailability && current && current.state === 'ready' && next.state === 'ready') {
    next = { ...next, operations_available: current.operations_available };
  }
  return next;
}

function useCommand(onChanged, revision) {
  const [intent, setIntent] = React.useState(null);
  const [result, setResult] = React.useState(null);
  const [error, setError] = React.useState(null);
  const [busy, setBusy] = React.useState(false);
  const [host, setHost] = React.useState(null);
  const [hostError, setHostError] = React.useState(null);
  const [hostReadMode, setHostReadMode] = React.useState('inspect');
  const [releaseError, setReleaseError] = React.useState(null);
  const [session, setSession] = React.useState(() => fileSession);
  const [staleConfigRead, setStaleConfigRead] = React.useState(null);
  const [staleBackupsRead, setStaleBackupsRead] = React.useState(null);
  const hostSequence = React.useRef(0),
    hostReadModeRef = React.useRef('inspect'),
    running = React.useRef(false),
    mounted = React.useRef(true),
    changed = React.useRef(null),
    hostRef = React.useRef(null);
  const configRefreshLock = useRefreshLock(running);
  changed.current = onChanged;

  React.useEffect(() => {
    fileSessionListeners.add(setSession);
    setSession(fileSession);
    return () => {
      fileSessionListeners.delete(setSession);
    };
  }, []);

  function setReadMode(mode) {
    hostReadModeRef.current = mode;
    if (mounted.current) setHostReadMode(mode);
  }

  function cancelHostRead() {
    hostSequence.current += 1;
    setReadMode('idle');
  }

  function applyHost(incoming, options) {
    const next = mergeHost(hostRef.current, incoming, options);
    hostRef.current = next;
    setHost(next);
    return next;
  }

  function clearPendingSession() {
    verifySeq++;
    publishFileSession({ pendingJob: null, verify: EMPTY_VERIFY, outcome: null });
    if (mounted.current) {
      setReleaseError(null);
      setIntent(null);
      setResult(null);
      setError(null);
    }
  }

  async function readHost(releaseTarget = null) {
    const sequence = ++hostSequence.current;
    const isCurrent = () => mounted.current && sequence === hostSequence.current;
    setReadMode(releaseTarget ? 'release' : 'inspect');
    if (mounted.current) setReleaseError(null);
    try {
      const value = await A.host();
      if (!isCurrent()) return releaseTarget ? false : value;
      const latestHost = applyHost(value);
      setHostError(null);
      if (releaseTarget) {
        const sameTarget = () =>
          fileSession.pendingJob &&
          fileSession.pendingJob.jobRef === releaseTarget.jobRef &&
          fileSession.verify.seq === releaseTarget.verifySeq &&
          fileSession.verify.status === 'pending' &&
          fileSession.verify.answer &&
          fileSession.verify.answer.kind === 'not_recorded';
        if (!sameTarget()) return false;
        if (latestHost.state !== 'ready' || !latestHost.operations_available) {
          setReleaseError(
            failure(
              latestHost.state !== 'ready'
                ? '最新状态显示维护已开始或待重启，暂不能结束等待，请先查看维护状态。'
                : '当前维护操作暂不可用，请稍后重试或继续按维护编号核对。',
            ),
          );
          return false;
        }
        await A.read('backups', { page: 1, page_size: 10 });
        if (!isCurrent() || !sameTarget()) return false;
        if (!hostRef.current || hostRef.current.state !== 'ready' || !hostRef.current.operations_available)
          return false;
        clearPendingSession();
        changed.current();
        return true;
      }
      if (value.job_ref) {
        const job = await A.lookupJob(value.job_ref);
        if (isCurrent()) {
          if (job.host) applyHost(job.host, { preserveAvailability: true });
          setResult(job);
          if (job.kind === 'file_operation') {
            setError((current) => (current && !current.status ? null : current));
            if (fileSession.outcome) {
              const prevOutcome = fileSession.outcome;
              const nextError = prevOutcome.error && !prevOutcome.error.status ? null : prevOutcome.error;
              publishFileSession({
                outcome: Object.freeze({
                  ...prevOutcome,
                  result: job,
                  error: nextError,
                  host: job.host || prevOutcome.host,
                }),
              });
            }
          }
        }
      }
      return value;
    } catch (problem) {
      if (isCurrent()) {
        if (releaseTarget) setReleaseError(problem);
        else setHostError(problem);
      }
      return releaseTarget ? false : null;
    } finally {
      if (isCurrent()) setReadMode('idle');
    }
  }

  function inspectHost() {
    return readHost(null);
  }

  function syncLookup(job) {
    cancelHostRead();
    const nextHost = job && job.host ? applyHost(job.host, { preserveAvailability: true }) : hostRef.current;
    if (job && job.kind === 'file_operation') {
      const opRef = job.operation.job_ref;
      const hostJobRef = nextHost && nextHost.job_ref;
      setResult((current) =>
        (current && current.kind === 'file_operation' && current.operation.job_ref === opRef) || hostJobRef === opRef
          ? job
          : current,
      );
    }
    setHostError(null);
  }

  React.useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      hostSequence.current += 1;
      hostReadModeRef.current = 'idle';
    };
  }, []);

  React.useEffect(() => {
    inspectHost();
  }, [revision]);

  React.useEffect(() => {
    const outcome = session.outcome;
    if (!outcome || handledOutcomeSeq >= outcome.seq) return;
    handledOutcomeSeq = outcome.seq;
    if (outcome.host) applyHost(outcome.host);
    if (outcome.didChange || outcome.unknown) changed.current();
  }, [session.outcome]);

  async function dispatchConfig(sourceRead, input) {
    running.current = true;
    cancelHostRead();
    if (fileSession.outcome) publishFileSession({ outcome: null });
    setBusy(true);
    setIntent({ action: 'config', summary: A.actions.config });
    setResult(null);
    setError(null);
    let value = null,
      didChange = false,
      succeeded = false;
    try {
      const requestKey = T.requestKey('system');
      value = await A.command(
        'config',
        { ...input, expected_config_digest: sourceRead.data.config_digest },
        requestKey,
      );
      succeeded = true;
      didChange = A.hasChanged(value);
    } catch (problem) {
      if (stale(problem) && mounted.current) setStaleConfigRead(sourceRead);
      if (mounted.current) setError(problem);
    }
    const shouldRefresh = succeeded && didChange;
    try {
      if (succeeded) {
        if (mounted.current) {
          setStaleConfigRead(null);
          setResult(Object.freeze({ ...value, sourceRead, submittedValues: input }));
          if (shouldRefresh) changed.current();
        }
      }
    } finally {
      running.current = false;
      if (mounted.current) setBusy(false);
    }
    if (!mounted.current) return value;
    if (!shouldRefresh) await inspectHost();
    return value;
  }

  async function execute(action, target, input, selected = null) {
    if (
      running.current ||
      fileSession.inFlight ||
      fileSession.pendingJob ||
      !host ||
      hostError ||
      host.state !== 'ready' ||
      !host.operations_available
    )
      return undefined;
    if (action === 'config') {
      if (configRefreshLock.isRefreshing()) return undefined;
      return dispatchConfig(target, input);
    }
    running.current = true;
    cancelHostRead();
    const summary = A.actions[action];
    const filename = selected && selected.filename ? selected.filename : null;
    const note = action === 'create' && input && input.note ? input.note : '';
    const jobRef = generateJobRef();
    const commandInput = { ...(input || {}), job_ref: jobRef };
    publishFileSession({ inFlight: Object.freeze({ action, summary, filename, jobRef, note }), outcome: null });
    setBusy(true);
    setIntent(null);
    setResult(null);
    setError(null);
    let value = null,
      didChange = false,
      unknown = false,
      outcome = null;
    try {
      value = await A.command(action, commandInput);
      didChange = A.hasChanged(value);
      outcome = Object.freeze({
        seq: ++outcomeSeq,
        intent: { action, summary },
        selection: selected,
        result: value,
        error: null,
        host: value.host || null,
        didChange,
        unknown: false,
      });
      publishFileSession({ inFlight: null, outcome });
    } catch (problem) {
      unknown = problem.confirmedUncommitted !== true;
      if (stale(problem) && mounted.current) setStaleBackupsRead(target);
      outcome = Object.freeze({
        seq: ++outcomeSeq,
        intent: { action, summary },
        selection: selected,
        result: null,
        error: problem,
        host: null,
        didChange: false,
        unknown,
      });
      if (unknown) {
        publishFileSession({
          inFlight: null,
          pendingJob: Object.freeze({ action, summary, filename, jobRef, note }),
          verify: EMPTY_VERIFY,
          outcome,
        });
        runVerifyPendingFile();
      } else {
        publishFileSession({ inFlight: null, outcome });
      }
    }
    // 与配置保存一样，命令已到终态就放开执行锁（页面变更回调出错也照样放开）；文件没变且结果已确认（unchanged 或被拒）时
    // 再按需查一次维护状态，这次只读查询由 hostBusy / hostSequence 自己管。
    const handled = mounted.current && handledOutcomeSeq < outcome.seq;
    try {
      if (handled) {
        handledOutcomeSeq = outcome.seq;
        if (outcome.host) applyHost(outcome.host);
        if (outcome.didChange || outcome.unknown) changed.current();
      }
    } finally {
      running.current = false;
      if (mounted.current) setBusy(false);
    }
    if (handled && !outcome.didChange && !outcome.unknown) await inspectHost();
    return value;
  }

  const hostBusy = hostReadMode === 'inspect';
  const fileBusy = Boolean(session.inFlight);
  const effectiveBusy = busy || fileBusy;
  const pendingFile = session.pendingJob;
  const fileOutcome = session.outcome;
  const pendingVerifying = Boolean(pendingFile && session.verify.status === 'loading');
  const pendingVerifyError = pendingFile ? session.verify.error : null;
  const pendingAnswer = pendingFile ? session.verify.answer : null;
  const pendingReleasing = Boolean(pendingFile && hostReadMode === 'release');
  const pendingReleaseError = pendingFile ? releaseError : null;
  React.useEffect(() => {
    const verify = session.verify;
    const answer = session.pendingJob ? verify.answer : null;
    const nextHost = answer && answer.host ? applyHost(answer.host, { preserveAvailability: true }) : hostRef.current;
    if (!session.pendingJob || verify.status !== 'verified' || handledVerifySeq >= verify.seq) return;
    handledVerifySeq = verify.seq;
    if (nextHost && nextHost.state !== 'ready') {
      if (answer && answer.kind === 'file_operation') setResult(answer);
      return;
    }
    changed.current();
  }, [session.pendingJob, session.verify]);
  const effectiveIntent =
    intent ||
    (session.inFlight
      ? { action: session.inFlight.action, summary: session.inFlight.summary }
      : fileOutcome
        ? fileOutcome.intent
        : null);
  const effectiveSelection =
    session.inFlight && session.inFlight.filename
      ? { filename: session.inFlight.filename }
      : fileOutcome
        ? fileOutcome.selection
        : null;
  const effectiveResult = result || (fileOutcome ? fileOutcome.result : null);
  const effectiveError = error || (fileOutcome ? fileOutcome.error : null);

  const inFlightRestore = session.inFlight && session.inFlight.action === 'restore' ? session.inFlight : null;
  const maintenanceRequired = Boolean(
    (effectiveBusy && effectiveIntent && effectiveIntent.action === 'restore') || (host && host.state !== 'ready'),
  );
  const suspended = maintenanceRequired || !!hostError || !host;
  const readReason = maintenanceRequired
    ? host && host.state !== 'ready'
      ? SystemRestoreStatus.hostLabels[host.state]
      : '正在执行数据库恢复。'
    : hostError
      ? errorText(hostError, HOST_FAILED)
      : !host
        ? '正在查询维护状态。'
        : '';
  const lockedReason =
    readReason ||
    (effectiveBusy
      ? '正在执行维护操作。'
      : pendingFile
        ? `上次「${pendingFile.summary}」结果待确认，请按维护编号核对结果后再继续。`
        : !host.operations_available
          ? '当前维护操作暂不可用，请重新查询状态。'
          : '');

  function acknowledgeOutcome() {
    if (
      suspended ||
      running.current ||
      configRefreshLock.isRefreshing() ||
      fileSession.inFlight ||
      fileSession.pendingJob
    )
      return;
    if (fileSession.outcome) publishFileSession({ outcome: null });
    setIntent(null);
    setResult(null);
    setError(null);
  }

  function clearOutcome() {
    if (running.current || fileSession.inFlight || fileSession.pendingJob || !fileSession.outcome) return;
    publishFileSession({ outcome: null });
    setResult((current) => (current && current.kind === 'file_operation' ? null : current));
  }

  const showReleaseNotRecorded = Boolean(
    pendingFile &&
      session.verify.status === 'pending' &&
      pendingAnswer &&
      pendingAnswer.kind === 'not_recorded' &&
      pendingAnswer.host.state === 'ready',
  );
  const canVerifyPending = Boolean(pendingFile && !pendingVerifying && !pendingReleasing);
  const canAcknowledgePending = Boolean(
    !suspended && !effectiveBusy && pendingFile && session.verify.status === 'verified' && !pendingReleasing,
  );
  const canReleaseNotRecorded = Boolean(!suspended && !effectiveBusy && showReleaseNotRecorded && !pendingReleasing);

  function verifyPendingFile() {
    if (!fileSession.pendingJob || fileSession.verify.status === 'loading' || hostReadModeRef.current === 'release')
      return Promise.resolve(null);
    if (mounted.current) setReleaseError(null);
    return runVerifyPendingFile();
  }

  function acknowledgePendingFile() {
    if (!canAcknowledgePending || hostReadModeRef.current === 'release') return;
    clearPendingSession();
  }

  function releaseNotRecordedPending() {
    if (!canReleaseNotRecorded || hostReadModeRef.current === 'release') return Promise.resolve(false);
    const pending = fileSession.pendingJob;
    return readHost({ jobRef: pending.jobRef, verifySeq: fileSession.verify.seq });
  }

  // 仅清除本次配置保存对应的拒绝错误，绝不误清其他文件维护操作的错误或结果。
  function clearConfigRejection() {
    if (running.current) return;
    setStaleConfigRead(null);
    setError(null);
    if (!result) setIntent(null);
  }

  return {
    intent: effectiveIntent,
    result: effectiveResult,
    error: effectiveError,
    busy: effectiveBusy,
    fileBusy,
    inFlightRestore,
    host,
    hostError,
    hostBusy,
    suspended,
    maintenanceRequired,
    inspectHost,
    syncLookup,
    selection: effectiveSelection,
    lockedReason,
    locked: !!lockedReason,
    isConfigStale: (read) => Boolean(read && staleConfigRead === read),
    isBackupsStale: (read) => Boolean(read && staleBackupsRead === read),
    configRefreshing: configRefreshLock.refreshing,
    isConfigBusy: () => running.current || configRefreshLock.isRefreshing(),
    configSession: {
      runRefresh: configRefreshLock.runRefresh,
    },
    pendingFile,
    pendingVerifying,
    pendingVerifyError,
    pendingAnswer,
    pendingReleasing,
    pendingReleaseError,
    showReleaseNotRecorded,
    canVerifyPending,
    canAcknowledgePending,
    canReleaseNotRecorded,
    verifyPendingFile,
    releaseNotRecordedPending,
    clearConfigRejection,
    clearOutcome,
    execute,
    acknowledgeOutcome,
    acknowledgePendingFile,
  };
}

// Keep this component mounted across tab changes: it owns the system maintenance command state.
function SystemMaintenanceWorkspace({
  tab,
  theme,
  onSetTheme,
  pageSize,
  onPageSize,
  revision,
  onChanged,
  onReadSuspendedChange,
  recordContexts,
  onRecordContext,
  onNavigate,
  lockCurrentSlot,
  children,
}) {
  const command = useCommand(onChanged, revision);
  React.useLayoutEffect(() => {
    if (command.maintenanceRequired) return lockCurrentSlot();
  }, [command.maintenanceRequired, lockCurrentSlot]);
  // 备份新增、删除、恢复等文件维护操作在途或结果待确认时注册离开守卫（配置保存由 SystemMaintenanceConfig 独占守护）。
  const fileOpBusy = Boolean(
    command.fileBusy || (command.busy && command.intent && command.intent.action !== 'config'),
  );
  WorkbenchGuards.useDirtyGuard({
    dirty: fileOpBusy || Boolean(command.pendingFile),
    message: command.pendingFile
      ? '上次系统维护文件操作结果尚未确认，离开页面前请先核对维护记录。'
      : '正在执行系统维护文件操作，结果尚未确认；离开页面可能导致无法及时核对结果，确认离开吗？',
  });
  const suspended = command.suspended;
  React.useLayoutEffect(() => {
    onReadSuspendedChange(suspended);
  }, [suspended, onReadSuspendedChange]);
  const enabled = !suspended;
  const [visited, setVisited] = React.useState({});
  React.useEffect(() => {
    if (enabled && ['backups', 'logs', 'config'].includes(tab)) setVisited((value) => ({ ...value, [tab]: true }));
  }, [enabled, tab]);
  const configActive = enabled && tab === 'config';
  return (
    <div className="sm-maintenance-workspace sm-maintenance-workspace-flush plana" data-system-maintenance="v1">
      {command.maintenanceRequired ? (
        <SystemRestorePanel command={command} theme={theme} onSetTheme={onSetTheme} />
      ) : (
        <>
          {command.hostError && (
            <section className="sm-section sm-notice sm-tone-danger" data-system-status-error>
              <h3>维护状态查询失败</h3>
              <WorkbenchError error={command.hostError} fallback={HOST_FAILED} />
              <div className="sm-actions">
                <Button icon="refresh-cw" disabled={command.hostBusy} onClick={command.inspectHost}>
                  重新查询
                </Button>
                <a href="/workbench?view=dashboard">返回工作台</a>
              </div>
            </section>
          )}
          {!command.hostError && command.host && !command.host.operations_available && (
            <div className="sm-actions">
              <Button icon="refresh-cw" disabled={command.hostBusy} onClick={command.inspectHost}>
                重新查询维护状态
              </Button>
            </div>
          )}
          <Outcome command={command} configActive={configActive} />
        </>
      )}
      {!command.maintenanceRequired && command.hostBusy && (
        <p className="sm-note" role="status">
          正在查询维护状态…
        </p>
      )}
      {tab === 'overview' && !suspended && children}
      {['backups', 'logs'].map((kind) =>
        visited[kind] || (enabled && tab === kind) ? (
          <div key={kind} hidden={!enabled || tab !== kind}>
            <SystemMaintenanceRecords
              kind={kind}
              pageSize={pageSize}
              onPageSize={onPageSize}
              revision={revision}
              command={command}
              active={enabled && tab === kind}
              initialContext={recordContexts[kind]}
              onReadContext={onRecordContext}
              onNavigate={onNavigate}
            />
          </div>
        ) : null,
      )}
      {(visited.config || (enabled && tab === 'config')) && (
        <div hidden={!configActive}>
          <SystemMaintenanceConfig
            revision={revision}
            command={command}
            active={configActive}
            tab={tab}
            theme={theme}
            onSetTheme={onSetTheme}
            pageSize={pageSize}
            onPageSize={onPageSize}
          />
        </div>
      )}
    </div>
  );
}

export { SystemMaintenanceWorkspace };
export default SystemMaintenanceWorkspace;
