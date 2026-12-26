import React from './shared/runtime/react.js';
import A from './TrialAPI.js';
import {
  useIntentKey,
  isRevokingError,
  hasCleanTerminalRejection,
  useRefreshLock,
  NO_FAILURE,
  commandFailure,
} from './shared/session/command-session.js';
import { useBasisLedger } from './shared/session/write-basis.js';

// 纯内存态试调命令会话：同步 ref 门闩防连点，同一确认意图内存中同键冻结重放；先确立回执再隔离通知父回调。
// ledger 是写入依据登记表：所发写票（草稿写票或新增预检签出的票）被明确撤销类拒绝就登记这张实际送出的票，
// 草稿详情归 TrialWorkspace、新增预检归新增窗，各自的持有者按它判断自己的读取还能不能发起新写入。
// 失败反馈按 command-session.js 的 commandFailure 构造，判据同 useCommand（hasCleanTerminalRejection）：明确终拒另带 rejection = { writeToken, error }，
// writeToken 是这次实际送出的票，每次终拒一个新对象，与 error 同一显示条件；送出时、成功、clearRejection、abandon 之后为 null。
// 新增窗的发布式预检据 rejection 按票撤下被拒的预检，新预检发布即调 clearRejection 结束上一笔失败。
function useCommands(onReceipt, currentTargetKey) {
  const [busy, setBusy] = React.useState(false);
  const [failure, setFailure] = React.useState(NO_FAILURE);
  const ledger = useBasisLedger();
  const intentKey = useIntentKey('trial');
  const running = React.useRef(false);
  const refreshLock = useRefreshLock(running);
  const live = React.useRef(true);
  const callback = React.useRef(onReceipt);
  const activeKey = React.useRef(currentTargetKey);
  callback.current = onReceipt;
  activeKey.current = currentTargetKey;
  React.useEffect(() => {
    live.current = true;
    return () => {
      live.current = false;
    };
  }, []);

  function clearRejection() {
    if (!intentKey.isUnconfirmed()) setFailure(NO_FAILURE);
  }

  function abandon() {
    if (!running.current && live.current) {
      intentKey.abandon();
      setFailure(NO_FAILURE);
    }
  }

  async function dispatch(entry) {
    running.current = true;
    const { intent, originKey } = entry.payload;
    setBusy(true);
    setFailure(NO_FAILURE);
    let receipt = null;
    try {
      receipt = await A.command(intent, entry.writeToken, entry.requestKey);
      intentKey.settle(null);
    } catch (err) {
      intentKey.settle(err);
      if (live.current && isRevokingError(err) && entry.writeToken) ledger.reject(entry.writeToken);
      if (live.current && (intent.action === 'create' || activeKey.current === originKey)) {
        setFailure(commandFailure(err, entry.writeToken, hasCleanTerminalRejection(err)));
      }
      return false;
    } finally {
      running.current = false;
      if (live.current) setBusy(false);
    }
    // 回执已确立，命令忙态与去重已先结算；父回调直接执行。
    if (live.current && (intent.action === 'create' || activeKey.current === originKey)) {
      callback.current(receipt, intent);
    }
    return true;
  }

  async function execute(intent, token) {
    if (running.current || refreshLock.isRefreshing() || intentKey.isUnconfirmed()) return false;
    const originKey = activeKey.current;
    const entry = intentKey.acquire(token, { intent, originKey });
    return dispatch(entry);
  }

  async function replay() {
    if (running.current || refreshLock.isRefreshing() || !intentKey.isUnconfirmed()) return false;
    return intentKey.runReplay(dispatch, (err, entry) => {
      if (live.current) {
        const { intent, originKey } = entry.payload;
        if (intent.action === 'create' || activeKey.current === originKey) {
          setFailure(commandFailure(err, entry.writeToken, false));
        }
      }
      return false;
    });
  }

  const unconfirmed = intentKey.unconfirmed;
  return {
    busy,
    refreshing: refreshLock.refreshing,
    error: failure.error,
    rejection: failure.rejection,
    ledger,
    unconfirmed,
    isUnconfirmed: intentKey.isUnconfirmed,
    replayExpired: intentKey.replayExpired,
    frozen: intentKey.frozen,
    runRefresh: refreshLock.runRefresh,
    execute,
    replay,
    abandon,
    clearRejection,
  };
}

const TrialSession = { useCommands };
export { TrialSession, useCommands };
export default TrialSession;
