import React from './shared/runtime/react.js';
import T from './shared/network/transport.js';
import A from './TrialAPI.js';
import {
  hasCleanTerminalRejection,
  useRefreshLock,
  NO_FAILURE,
  commandFailure,
} from './shared/session/command-session.js';

// 纯内存态试调命令会话：同步 ref 门闩防连点，按次生成 request_key；先确立回执再通知父回调。
// 失败反馈按 command-session.js 的 commandFailure 构造，判据同 useCommand（hasCleanTerminalRejection）：明确终拒另带 rejection = { previewRef, error }，
// previewRef 是本次送出的预检编号（非预检命令为 null），每次终拒一个新对象，与 error 同一显示条件；送出时、成功与 clearRejection 之后为 null。
// 新增/刷新窗的发布式预检据 rejection 按 preview_ref 撤下被拒的预检，新预检发布即调 clearRejection 结束上一笔失败。
function useCommands(onReceipt, currentTargetKey) {
  const [busy, setBusy] = React.useState(false);
  const [failure, setFailure] = React.useState(NO_FAILURE);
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
    setFailure(NO_FAILURE);
  }

  async function execute(intent) {
    if (running.current || refreshLock.isRefreshing()) return false;
    running.current = true;
    const originKey = activeKey.current;
    const requestKey = T.requestKey('trial');
    const previewRef =
      intent.input && typeof intent.input === 'object' && typeof intent.input.preview_ref === 'string'
        ? intent.input.preview_ref
        : null;
    setBusy(true);
    setFailure({ ...NO_FAILURE, intent });
    let receipt = null;
    try {
      receipt = await A.command(intent, requestKey);
    } catch (err) {
      if (live.current) {
        if (intent.action === 'create' || activeKey.current === originKey) {
          setFailure({ ...commandFailure(err, previewRef, hasCleanTerminalRejection(err)), intent });
        } else {
          setFailure(NO_FAILURE);
        }
      }
      return false;
    } finally {
      running.current = false;
      if (live.current) setBusy(false);
    }
    // 回执已确立，命令忙态已先结算；清掉在途意图后通知父回调。
    if (live.current) {
      setFailure(NO_FAILURE);
      if (intent.action === 'create' || activeKey.current === originKey) {
        callback.current(receipt, intent);
      }
    }
    return true;
  }

  return {
    busy,
    refreshing: refreshLock.refreshing,
    error: failure.error,
    rejection: failure.rejection,
    activeIntent: failure.intent || null,
    runRefresh: refreshLock.runRefresh,
    execute,
    clearRejection,
  };
}

const TrialSession = { useCommands };
export { TrialSession, useCommands };
export default TrialSession;
