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
    }
  });
}

// 登记表的 React 形态：reject 之后让所在组件重渲染，各入口按新的拒绝事实重新判断能否提交。
function useBasisLedger() {
  const [, rerender] = React.useReducer(value => value + 1, 0);
  const [ledger] = React.useState(() => {
    const base = createBasisLedger();
    return Object.freeze({
      reject(token) {
        base.reject(token);
        rerender();
      },
      usable: base.usable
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

  const publish = React.useCallback(read => setRecord(prev => ({ source: prev.source, read, failed: false })), []);
  const fail = React.useCallback(() => setRecord(prev => ({ ...prev, failed: true })), []);
  const usable = React.useCallback(token => !loadFailed && ledger.usable(current, token), [ledger, current, loadFailed]);
  return React.useMemo(() => ({ current, loadFailed, publish, fail, usable }), [current, loadFailed, publish, fail, usable]);
}

export { createBasisLedger, useBasisLedger, useWriteBasis };
