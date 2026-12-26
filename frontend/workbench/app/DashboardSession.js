import React from './shared/runtime/react.js';
import C from './DashboardContract.js';
import { useIntentKey, isRevokingError, useRefreshLock } from './shared/session/command-session.js';
import { useBasisLedger } from './shared/session/write-basis.js';
import { failure } from './shared/contract/kit.js';

// ledger 是值班台条目读取的写入依据登记表：所发写票被明确撤销类拒绝（isRevokingError）就登记这张实际送出的票；
// 哪次条目读取还能发起新提交由 DashboardWorkspace 的持有者按它判断。
function useCommand() {
  const [saved, setSaved] = React.useState(null);
  const [error, setError] = React.useState(null),
    [busy, setBusy] = React.useState(false);
  const ledger = useBasisLedger();
  const intentKey = useIntentKey('dashboard');
  const mounted = React.useRef(false),
    running = React.useRef(false);
  const refreshLock = useRefreshLock(running);
  React.useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  async function dispatch(entry) {
    running.current = true;
    setBusy(true);
    setError(null);
    const { item, action, input } = entry.payload;
    const intent = {
      request_key: entry.requestKey,
      item_ref: item.item_ref,
      action,
      input,
    };
    try {
      const receipt = await C.command(intent, entry.writeToken);
      intentKey.settle(null);
      if (mounted.current) setSaved({ subject: item.subject, receipt });
    } catch (e) {
      intentKey.settle(e);
      if (mounted.current) {
        if (isRevokingError(e) && entry.writeToken) ledger.reject(entry.writeToken);
        setError(e);
      }
    } finally {
      running.current = false;
      if (mounted.current) setBusy(false);
    }
  }

  async function submit(item, action, input) {
    if (running.current || refreshLock.isRefreshing() || saved || intentKey.isUnconfirmed()) return;
    if (item.write_context.capabilities[action] !== true) {
      setError(failure('这条记录现在不能处置，请刷新后重试。'));
      return;
    }
    const entry = intentKey.acquire(item.write_context.write_token, { item, action, input });
    return dispatch(entry);
  }

  async function replay() {
    if (running.current || refreshLock.isRefreshing() || saved || !intentKey.isUnconfirmed()) return;
    return intentKey.runReplay(dispatch, (e) => {
      if (mounted.current) setError(e);
    });
  }

  function finish() {
    if (running.current || !saved) return null;
    const value = saved;
    setSaved(null);
    setError(null);
    return value;
  }

  function clearRejection() {
    if (!intentKey.isUnconfirmed()) setError(null);
  }

  function abandon() {
    if (!running.current && !saved) {
      intentKey.abandon();
      setError(null);
    }
  }

  const unconfirmed = intentKey.unconfirmed;
  return {
    saved,
    busy,
    refreshing: refreshLock.refreshing,
    error,
    ledger,
    unconfirmed,
    isUnconfirmed: intentKey.isUnconfirmed,
    replayExpired: intentKey.replayExpired,
    frozen: intentKey.frozen,
    runRefresh: refreshLock.runRefresh,
    submit,
    replay,
    abandon,
    finish,
    clearRejection,
  };
}

const tabs = { items: '处置清单', analysis: '影响分析', compare: '方案对比', records: '处置历史' };

// 页面状态的键集已由 WorkbenchNavigation.admit 按受控导航声明准入，这里只读取并核对取值。
function context(value) {
  const q = C.scope(value.scope === undefined ? {} : value.scope),
    tab = value.tab === undefined ? 'items' : value.tab;
  const selected = value.item_ref === undefined ? null : value.item_ref,
    historyPage = value.history_page === undefined ? 1 : value.history_page;
  C.check(
    Object.prototype.hasOwnProperty.call(tabs, tab) &&
      (selected === null || C.isDashboardItemRef(selected)) &&
      Number.isSafeInteger(historyPage) &&
      historyPage > 0,
  );
  return { q, tab, selected, historyPage };
}

const DashboardSession = { useCommand, context, tabs };

export { DashboardSession, useCommand, context, tabs };
export default DashboardSession;
