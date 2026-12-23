import React from '../runtime/react.js';

const idle = (identity) => ({ identity, owner: null, notice: '', error: null });

// 单步异步动作（导出、模板下载等）的归属与单槽抢占：
// - 归属 scopeDeps 身份（逐项 Object.is）：身份切换首帧即刻作废旧 busy/error/notice，cleanup 仅 abort 匹配该 identity 的在途请求；
// - 单槽抢占：后一次 run 同步 abort 上一在途 controller 并直接 await task(signal, isCurrent)；
// - 统一静默真实 AbortError，仅当前 { controller, identity } 可写回结果与错误并归零 busy。
function useAsyncAction(scopeDeps = []) {
  const identity = React.useMemo(() => ({}), scopeDeps);
  const [session, setSession] = React.useState(() => idle(identity));
  const active = React.useRef(null);
  const latestIdentity = React.useRef(identity);
  latestIdentity.current = identity;

  React.useEffect(
    () => () => {
      if (active.current && active.current.identity === identity) {
        active.current.controller.abort();
        active.current = null;
      }
    },
    [identity],
  );

  const current = session.identity === identity ? session : idle(identity);

  function cancel() {
    if (active.current) {
      active.current.controller.abort();
      active.current = null;
    }
    setSession((old) => (old.identity === identity && old.owner !== null ? { ...old, owner: null } : old));
  }

  function clear() {
    setSession((old) =>
      old.identity === identity && old.owner === null && (old.notice !== '' || old.error !== null)
        ? { ...old, notice: '', error: null }
        : old,
    );
  }

  function reset() {
    if (active.current) {
      active.current.controller.abort();
      active.current = null;
    }
    setSession(idle(identity));
  }

  async function run(task) {
    if (active.current) active.current.controller.abort();
    const controller = new AbortController();
    const entry = { controller, identity };
    active.current = entry;
    const owner = {};
    const isCurrent = () =>
      !controller.signal.aborted && active.current === entry && latestIdentity.current === identity;
    setSession({ ...idle(identity), owner });
    let outcome;
    try {
      const result = await task(controller.signal, isCurrent);
      if (!isCurrent()) return;
      outcome = { notice: typeof result === 'string' ? result : '', error: null };
    } catch (failure) {
      if (!isCurrent()) return;
      outcome = { notice: '', error: failure && failure.name === 'AbortError' ? null : failure };
    } finally {
      if (active.current === entry) active.current = null;
    }
    setSession((old) => (old.owner === owner ? { ...old, ...outcome, owner: null } : old));
  }

  return { busy: current.owner !== null, error: current.error, notice: current.notice, run, cancel, clear, reset };
}

export { useAsyncAction };
