import React from '../runtime/react.js';
import { pendingRequests } from '../network/transport.js';

// 在途读取：已挂载、正在读的 useQuery 与按需分片（useResultSlice）各占一个登记，加上传输层还没返回的读取请求。
// 壳层滚动恢复只按 hasPendingReads 判断页面数据是否已读完。登记在提交阶段（布局 effect）同步完成：父读取落定、
// 子读取开始读的那次提交里，父撤销登记和子登记同时发生，中间没有空档。
const pendingReads = new Set();
function usePendingRead(active) {
  React.useLayoutEffect(() => {
    if (!active) return undefined;
    const token = {};
    pendingReads.add(token);
    return () => {
      pendingReads.delete(token);
    };
  }, [active]);
}
function hasPendingReads() {
  return pendingReads.size > 0 || pendingRequests() > 0;
}

// result 只是当前读取身份的结果：身份一变就是 null，导出、写入和按结果身份做的事都只读它。
// shown 是展示保留值：传了 keep 时，同一个 keep 的新一轮读取进行中继续给上一次结果，免得整块清空闪烁；
// 保留值只接续一段连续的读取：读取以出错或停用结束（不在加载、也没有结果），或换了 keep，就不再保留——
// 出错或取消时旧数据已经从屏幕上撤下，重试期间再把它闪回来，会让人以为出错前的数据又有效了。没传 keep 时 shown 就是 result。
function useQuery(load, dependencies, { enabled = true, keep } = {}) {
  const [state, setState] = React.useState({ loading: enabled, result: null, error: null });
  const [revision, setRevision] = React.useState(0);
  const requested = React.useRef(null),
    completed = React.useRef(null),
    kept = React.useRef(null);
  const identity = React.useMemo(() => ({}), dependencies.concat([revision]));
  React.useEffect(() => {
    let active = true;
    const controller = new AbortController(),
      next = requested.current;
    requested.current = null;
    const previous = completed.current && completed.current.identity === identity ? completed.current : null;
    if (!enabled) {
      setState({ identity, loading: false, result: previous ? previous.result : null, error: null });
      if (next) next.reject(new DOMException('读取已取消', 'AbortError'));
      return () => controller.abort();
    }
    if (previous) {
      setState({ identity, loading: false, result: previous.result, error: null });
      return () => controller.abort();
    }
    setState({ identity, loading: true, result: null, error: null });
    Promise.resolve()
      .then(() => (next ? next.load : load)(controller.signal))
      .then(
        (result) => {
          if (active) {
            completed.current = { identity, result };
            setState({ identity, loading: false, result, error: null });
            if (next) next.resolve(result);
          }
        },
        (error) => {
          if (active) {
            setState({ identity, loading: false, result: null, error: error.name === 'AbortError' ? null : error });
            if (next) next.reject(error);
          }
        },
      );
    return () => {
      active = false;
      controller.abort();
      if (next) next.reject(new DOMException('读取已取消', 'AbortError'));
    };
  }, [identity, enabled]);
  React.useEffect(
    () => () => {
      const next = requested.current;
      requested.current = null;
      if (next) next.reject(new DOMException('读取已取消', 'AbortError'));
    },
    [],
  );
  const current = state.identity === identity ? state : { loading: enabled, result: null, error: null };
  usePendingRead(enabled && current.loading);
  if (current.result !== null) kept.current = keep === undefined ? null : { keep, result: current.result };
  else if (!current.loading || (kept.current && kept.current.keep !== keep)) kept.current = null;
  return {
    ...current,
    shown: current.result !== null ? current.result : kept.current && kept.current.result,
    reload: () => setRevision((value) => value + 1),
    reloadAndWait: (nextLoad) =>
      new Promise((resolve, reject) => {
        if (requested.current) requested.current.reject(new DOMException('读取已取消', 'AbortError'));
        requested.current = { load: nextLoad || load, resolve, reject };
        setRevision((value) => value + 1);
      }),
  };
}

// 独立持有的读快照票：父查询失败把 snapshot 置空时不覆写已知非空票，而是记待续票；
// 续票失败仍保持待续票，下次操作可再次续票；遇 snapshot_stale 自动独立续票并限重试一次。
function useSnapshotTicket(snapshot, refreshSnapshot) {
  const ticket = React.useRef(snapshot || null);
  const seen = React.useRef(snapshot);
  const needsRefresh = React.useRef(!snapshot);
  const refreshRef = React.useRef(refreshSnapshot);
  refreshRef.current = refreshSnapshot;
  if (seen.current !== snapshot) {
    seen.current = snapshot;
    if (snapshot) {
      ticket.current = snapshot;
      needsRefresh.current = false;
    } else needsRefresh.current = true;
  }
  const markStale = React.useCallback(() => {
    needsRefresh.current = true;
  }, []);
  const withFresh = React.useCallback(async (work, { isAlive, signal }) => {
    const refreshedBeforeWork = needsRefresh.current;
    let current = ticket.current;
    if (refreshedBeforeWork) {
      current = await refreshRef.current(signal);
      if (!isAlive()) return undefined;
      ticket.current = current;
      needsRefresh.current = false;
    }
    try {
      return await work(current);
    } catch (error) {
      if (error.code === 'snapshot_stale') {
        needsRefresh.current = true;
        if (!refreshedBeforeWork && isAlive()) {
          current = await refreshRef.current(signal);
          if (!isAlive()) return undefined;
          ticket.current = current;
          needsRefresh.current = false;
          try {
            return await work(current);
          } catch (retryError) {
            if (retryError.code === 'snapshot_stale' && isAlive()) needsRefresh.current = true;
            throw retryError;
          }
        }
      }
      throw error;
    }
  }, []);
  return React.useMemo(() => ({ markStale, withFresh }), [markStale, withFresh]);
}

export { useQuery, useSnapshotTicket, usePendingRead, hasPendingReads };
