import React from '../runtime/react.js';
import { tick, arrivedAfter } from '../network/read-arrival.js';

// 写入依据：一张票被服务端明确判过期，说明拒绝之前读到的、带这张票的资料都过期了；
// 拒绝之后才到达的读取即使带同一串票（事实 A→B→A 时服务端复用票串），也是新的。
// 所以只比两样东西的先后：读取的到达时刻（由传输出口登记，见 shared/network/read-arrival.js）与每张票最近一次被拒的时刻，两者共用同一个时钟。

// 不依赖 React 的登记表（测试替身也用它）。拒绝按登记表各自记。
function createBasisLedger() {
  const rejections = new Map();
  return Object.freeze({
    reject(token) {
      rejections.set(token, tick());
    },
    usable(read, token) {
      const rejectedAt = rejections.get(token);
      return rejectedAt === undefined || arrivedAfter(read, rejectedAt);
    },
  });
}

// 登记表的 React 形态：reject 之后让所在组件重渲染，各入口按新的拒绝事实重新判断能否提交。
function useBasisLedger() {
  const [, rerender] = React.useReducer((value) => value + 1, 0);
  const [ledger] = React.useState(() => {
    const base = createBasisLedger();
    return Object.freeze({
      reject(token) {
        base.reject(token);
        rerender();
      },
      usable: base.usable,
    });
  });
  return ledger;
}

// 一个读取来源的写入依据持有者。source 是宿主主查询当前身份的结果（没有就是 null）；
// source 换成新对象就是新的权威读取，之前子窗发布的读取与失败标记一并失效（渲染期即刻失效，不等 effect）。
function useWriteBasis(ledger, source) {
  const [record, setRecord] = React.useState(() => ({ source, read: null, failed: false }));
  const live = record.source === source ? record : { source, read: null, failed: false };
  if (live !== record) setRecord(live);
  const current = live.read !== null ? live.read : source;
  const loadFailed = live.failed;

  const publish = React.useCallback((read) => setRecord((prev) => ({ source: prev.source, read, failed: false })), []);
  const fail = React.useCallback(() => setRecord((prev) => ({ ...prev, failed: true })), []);
  const usable = React.useCallback(
    (token) => !loadFailed && ledger.usable(current, token),
    [ledger, current, loadFailed],
  );
  return React.useMemo(
    () => ({ current, loadFailed, publish, fail, usable }),
    [current, loadFailed, publish, fail, usable],
  );
}

// 写票有效期监控：后端签发 write_context.expires_at（或预检顶层 expires_at）后按本地时钟在到期点自动切换为已过期，
// 刷新按钮禁用态与到期提示，并在首次发送入口提供实时 checkExpired() 拦截刚到期尚未重绘的点击；
// 未决命令重放不受此限制（服务端幂等回放不验票）。未签票、空值或无有效期限时不判过期。
// 期限每次渲染只解析一次，初次判定、到期定时器与点击时的实时判定共用；判定时刻一律取当前 Date.now()。
function useWriteExpiry(expiresAt) {
  const [tick, setTick] = React.useState(0);
  const deadline = expiresAt ? Date.parse(expiresAt) : NaN;
  const bounded = Number.isFinite(deadline);
  const expired = bounded && Date.now() >= deadline;
  React.useEffect(() => {
    if (!bounded) return undefined;
    const remaining = deadline - Date.now();
    if (remaining <= 0) {
      if (!expired) setTick((count) => count + 1);
      return undefined;
    }
    const timer = setTimeout(() => setTick((count) => count + 1), remaining + 1);
    return () => clearTimeout(timer);
  }, [deadline, expired, tick]);
  function checkExpired() {
    if (!bounded || Date.now() < deadline) return false;
    setTick((count) => count + 1);
    return true;
  }
  return { expired, checkExpired };
}

export { createBasisLedger, useBasisLedger, useWriteBasis, useWriteExpiry };
