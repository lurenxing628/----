import React from './shared/runtime/react.js';
import A from './SystemMaintenanceAPI.js';
import C from './SystemMaintenanceControls.jsx';
import SystemRestoreStatus from './SystemRestoreStatus.js';
import SystemRestorePanel from './SystemRestorePanel.jsx';
import SystemMaintenanceRecords from './SystemMaintenanceRecords.jsx';
import SystemMaintenanceConfig from './SystemMaintenanceConfig.jsx';
import { WorkbenchError, errorText } from './WorkbenchReferences.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';
import { stale } from './resource-contract.js';
import { useIntentKey, useRefreshLock } from './shared/session/command-session.js';
import { useBasisLedger } from './shared/session/write-basis.js';

const HOST_FAILED = '维护状态查询失败，请点「重新查询」。';

// 文件维护操作的完整内存会话保存在模块级状态中（不落 localStorage/sessionStorage）：
// - 发送前即生成合法 32 位十六进制 job_ref 并写入 inFlight 广播，组件在途卸载重挂载仍保持 busy=true、阻止并发重发；
// - 未知结果或卸载后迟到超时直接转入 unconfirmed，并按该精确 job_ref 调用 lookupJob 核对结果；
// - 只有当按该 job_ref 查回真实落盘终态（terminal === true）后，才允许用户点击「已核对维护记录」清锁；
//   not_recorded 或未结束均保持 pending 与未决守卫。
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
  unconfirmed: null,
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
async function verifyUnconfirmedFile() {
  const pending = fileSession.unconfirmed;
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

function mergeHost(current, incoming) {
  // 宿主已停机且已获知非空 job_ref 时，不允许后续查询的空 job_ref 把已知归属冲掉。
  if (current && current.job_ref && incoming.job_ref === null && incoming.state !== 'ready') {
    return { ...incoming, job_ref: current.job_ref };
  }
  return incoming;
}

function useCommand(onChanged, revision) {
  const [intent, setIntent] = React.useState(null);
  const [result, setResult] = React.useState(null);
  const [error, setError] = React.useState(null);
  const [busy, setBusy] = React.useState(false);
  const [host, setHost] = React.useState(null);
  const [hostError, setHostError] = React.useState(null);
  const [hostBusy, setHostBusy] = React.useState(true);
  const [session, setSession] = React.useState(() => fileSession);
  const configKey = useIntentKey('system');
  // 写入依据登记表：配置保存、备份新增/删除/恢复送出的票被明确判过期即登记。只有之后重新读到的配置或备份清单才恢复写入资格，「确认结果」只清本次反馈。
  const ledger = useBasisLedger();
  const hostSequence = React.useRef(0),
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

  function applyHost(incoming) {
    const next = mergeHost(hostRef.current, incoming);
    hostRef.current = next;
    setHost(next);
    return next;
  }

  async function inspectHost() {
    const sequence = ++hostSequence.current;
    if (mounted.current) setHostBusy(true);
    try {
      const value = await A.host();
      if (!mounted.current || sequence !== hostSequence.current) return value;
      applyHost(value);
      setHostError(null);
      if (value.job_ref) {
        const job = await A.lookupJob(value.job_ref);
        if (mounted.current && sequence === hostSequence.current) {
          if (job.host) applyHost(job.host);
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
      if (mounted.current && sequence === hostSequence.current) setHostError(problem);
      return null;
    } finally {
      if (mounted.current && sequence === hostSequence.current) setHostBusy(false);
    }
  }

  function syncLookup(job) {
    hostSequence.current++;
    const nextHost = job && job.host ? applyHost(job.host) : hostRef.current;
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

  async function dispatchConfig(entry, retry) {
    running.current = true;
    hostSequence.current++;
    if (fileSession.outcome) publishFileSession({ outcome: null });
    setBusy(true);
    setIntent({ action: 'config', summary: A.actions.config });
    setResult(null);
    setError(null);
    let value = null,
      didChange = false,
      succeeded = false;
    try {
      value = await A.command('config', entry.writeToken, entry.payload.input, entry.requestKey);
      succeeded = true;
      didChange = A.hasChanged(value);
    } catch (problem) {
      configKey.settle(problem);
      if (stale(problem)) ledger.reject(entry.writeToken);
      if (mounted.current) setError(problem);
    }
    const shouldRefresh = succeeded && (didChange || retry);
    try {
      if (succeeded) {
        configKey.settle(null);
        if (mounted.current) {
          setResult(Object.freeze({ ...value, sourceRead: entry.meta, submittedValues: entry.payload.input }));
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
      fileSession.unconfirmed ||
      !host ||
      hostError ||
      host.state !== 'ready' ||
      !host.operations_available
    )
      return undefined;
    if (action === 'config') {
      if (configRefreshLock.isRefreshing() || configKey.isUnconfirmed()) return undefined;
      const entry = configKey.acquire(target.data.write_context.write_token, { input }, target);
      return dispatchConfig(entry, false);
    }
    const token = target;
    running.current = true;
    hostSequence.current++;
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
      value = await A.command(action, token, commandInput);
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
      if (stale(problem)) ledger.reject(token);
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
          unconfirmed: Object.freeze({ action, summary, filename, jobRef, note }),
          verify: EMPTY_VERIFY,
          outcome,
        });
        verifyUnconfirmedFile();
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

  async function replayConfig() {
    if (
      running.current ||
      configRefreshLock.isRefreshing() ||
      fileSession.inFlight ||
      fileSession.unconfirmed ||
      !configKey.isUnconfirmed() ||
      maintenanceRequired
    )
      return undefined;
    return dispatchConfig(configKey.frozen(), true);
  }

  const fileBusy = Boolean(session.inFlight);
  const effectiveBusy = busy || fileBusy;
  const unconfirmedFile = session.unconfirmed;
  const fileOutcome = session.outcome;
  const unconfirmedVerifying = Boolean(unconfirmedFile && session.verify.status === 'loading');
  const unconfirmedVerified = Boolean(unconfirmedFile && session.verify.status === 'verified');
  const unconfirmedVerifyError = unconfirmedFile ? session.verify.error : null;
  const unconfirmedAnswer = unconfirmedFile ? session.verify.answer : null;
  React.useEffect(() => {
    const verify = session.verify;
    const answer = session.unconfirmed ? verify.answer : null;
    const nextHost = answer && answer.host ? applyHost(answer.host) : hostRef.current;
    if (!session.unconfirmed || verify.status !== 'verified' || handledVerifySeq >= verify.seq) return;
    handledVerifySeq = verify.seq;
    if (nextHost && nextHost.state !== 'ready') {
      if (answer && answer.kind === 'file_operation') setResult(answer);
      return;
    }
    changed.current();
  }, [session.unconfirmed, session.verify]);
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
      : unconfirmedFile
        ? '上次「' + unconfirmedFile.summary + '」结果待确认，请按维护编号核对结果后再继续。'
        : !host.operations_available
          ? '当前维护操作暂不可用，请重新查询状态。'
          : '');
  const configReplayReason = maintenanceRequired
    ? host && host.state !== 'ready'
      ? SystemRestoreStatus.hostLabels[host.state]
      : '正在执行数据库恢复。'
    : effectiveBusy
      ? '正在执行维护操作。'
      : unconfirmedFile
        ? '上次「' + unconfirmedFile.summary + '」结果待确认，请按维护编号核对结果后再继续。'
        : '';
  const configReplayLocked = Boolean(configReplayReason);

  function acknowledgeOutcome() {
    if (
      suspended ||
      running.current ||
      configRefreshLock.isRefreshing() ||
      fileSession.inFlight ||
      fileSession.unconfirmed ||
      configKey.isUnconfirmed()
    )
      return;
    if (fileSession.outcome) publishFileSession({ outcome: null });
    setIntent(null);
    setResult(null);
    setError(null);
  }

  function clearOutcome() {
    if (running.current || fileSession.inFlight || fileSession.unconfirmed || !fileSession.outcome) return;
    publishFileSession({ outcome: null });
    setResult((current) => (current && current.kind === 'file_operation' ? null : current));
  }

  function acknowledgeUnconfirmedFile() {
    if (
      suspended ||
      running.current ||
      fileSession.inFlight ||
      !fileSession.unconfirmed ||
      fileSession.verify.status !== 'verified'
    )
      return;
    verifySeq++;
    publishFileSession({ unconfirmed: null, verify: EMPTY_VERIFY, outcome: null });
    if (!configKey.isUnconfirmed()) {
      setIntent(null);
      setResult(null);
      setError(null);
    }
  }

  function abandonConfig() {
    if (running.current) return;
    configKey.abandon();
    setIntent(null);
    setResult(null);
    setError(null);
  }

  // 仅清除本次配置保存对应的拒绝错误，绝不误清其他文件维护操作的错误或结果。
  function clearConfigRejection() {
    if (running.current || configKey.isUnconfirmed()) return;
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
    readReason,
    maintenanceRequired,
    inspectHost,
    syncLookup,
    selection: effectiveSelection,
    lockedReason,
    locked: !!lockedReason,
    configReplayLocked,
    configReplayReason,
    ledger,
    configUnconfirmed: configKey.unconfirmed,
    configRefreshing: configRefreshLock.refreshing,
    isConfigBusy: () => running.current || configRefreshLock.isRefreshing(),
    // 配置刷新交给受守卫的读取的意图会话：未决的就是这次配置保存的原键，刷新锁与保存、重放、「确认结果」共用同一把。
    configSession: {
      isUnconfirmed: configKey.isUnconfirmed,
      frozen: configKey.frozen,
      abandon: abandonConfig,
      runRefresh: configRefreshLock.runRefresh,
    },
    unconfirmedFile,
    unconfirmedVerifying,
    unconfirmedVerified,
    unconfirmedVerifyError,
    unconfirmedAnswer,
    verifyUnconfirmedFile,
    clearConfigRejection,
    clearOutcome,
    replayConfig,
    abandonConfig,
    execute,
    acknowledgeOutcome,
    acknowledgeUnconfirmedFile,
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
  children,
}) {
  const command = useCommand(onChanged, revision);
  // 备份新增、删除、恢复等文件维护操作在途或结果待确认时注册离开守卫（配置保存由 SystemMaintenanceConfig 独占守护）。
  const fileOpBusy = Boolean(
    command.fileBusy || (command.busy && command.intent && command.intent.action !== 'config'),
  );
  WorkbenchGuards.useDirtyGuard({
    dirty: fileOpBusy || Boolean(command.unconfirmedFile),
    message: command.unconfirmedFile
      ? '上次系统维护文件操作结果尚未确认，离开页面前请先核对维护记录。'
      : '正在执行系统维护文件操作，结果尚未确认；离开页面可能导致无法及时核对结果，确认离开吗？',
  });
  const suspended = command.suspended;
  React.useLayoutEffect(() => {
    onReadSuspendedChange(suspended, command.readReason);
  }, [suspended, command.readReason, onReadSuspendedChange]);
  const enabled = !suspended;
  const [visited, setVisited] = React.useState({});
  React.useEffect(() => {
    if (enabled && ['backups', 'logs', 'config'].includes(tab)) setVisited((value) => ({ ...value, [tab]: true }));
  }, [enabled, tab]);
  const configKeepVisible = !command.maintenanceRequired && visited.config && command.configUnconfirmed;
  const configActive = (enabled || configKeepVisible) && tab === 'config';
  return (
    <div className="sm-maintenance-workspace sm-maintenance-workspace-flush plana" data-system-maintenance="v1">
      {command.maintenanceRequired ? (
        <SystemRestorePanel command={command} theme={theme} onSetTheme={onSetTheme} />
      ) : (
        <>
          {command.hostError && (
            <section className="sm-section sm-notice sm-tone-danger" role="alert" data-system-status-error>
              <h3>维护状态查询失败</h3>
              <WorkbenchError error={command.hostError} fallback={HOST_FAILED} />
              <div className="sm-actions">
                <C.Button icon="refresh-cw" busy={command.hostBusy} onClick={command.inspectHost}>
                  重新查询
                </C.Button>
                <a href="/workbench?view=dashboard">返回工作台</a>
              </div>
            </section>
          )}
          {!command.hostError && command.host && !command.host.operations_available && (
            <div className="sm-actions">
              <C.Button icon="refresh-cw" busy={command.hostBusy} onClick={command.inspectHost}>
                重新查询维护状态
              </C.Button>
            </div>
          )}
          <C.Outcome command={command} showConfigReplay={!configActive} />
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
