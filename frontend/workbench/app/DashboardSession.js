import React from './shared/runtime/react.js';
import C from './DashboardContract.js';
import { isRevokingError, useRefreshLock } from './shared/session/command-session.js';
import T from './shared/network/transport.js';
import { failure } from './shared/contract/kit.js';

function useCommand() {
  const [saved, setSaved] = React.useState(null);
  const [error, setError] = React.useState(null),
    [busy, setBusy] = React.useState(false);
  const revokedRef = React.useRef(new WeakSet());
  const [revokedVersion, bumpRevoked] = React.useReducer((n) => n + 1, 0);
  const mounted = React.useRef(false),
    running = React.useRef(false);
  const refreshLock = useRefreshLock(running);
  React.useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  async function submit(item, action, input) {
    if (running.current || refreshLock.isRefreshing() || saved) return;
    if (item.capabilities[action] !== true) {
      setError(failure('这条记录现在不能处置，请刷新后重试。'));
      return;
    }
    running.current = true;
    setBusy(true);
    setError(null);
    const intent = {
      request_key: T.requestKey('dashboard'),
      item_ref: item.item_ref,
      action,
      input,
    };
    try {
      const receipt = await C.command(intent);
      if (mounted.current) setSaved({ subject: item.subject, receipt });
    } catch (e) {
      if (mounted.current) {
        if (isRevokingError(e)) {
          revokedRef.current.add(item);
          bumpRevoked();
        }
        setError(e);
      }
    } finally {
      running.current = false;
      if (mounted.current) setBusy(false);
    }
  }

  const isRevoked = React.useCallback((item) => Boolean(item && revokedRef.current.has(item)), [revokedVersion]);

  function finish() {
    if (running.current || !saved) return null;
    const value = saved;
    setSaved(null);
    setError(null);
    return value;
  }

  function clearRejection() {
    setError(null);
  }

  return {
    saved,
    busy,
    refreshing: refreshLock.refreshing,
    error,
    isRevoked,
    runRefresh: refreshLock.runRefresh,
    submit,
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
