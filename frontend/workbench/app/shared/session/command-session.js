import C from '../../resource-contract.js';
import T from '../network/transport.js';
import React from '../runtime/react.js';

// 一笔命令失败反馈的唯一形状 { error, rejection }。发送、成功、显式重置时为空（NO_FAILURE）；失败时由 commandFailure 构造：
// error 是这次的错误；该域判定这次明确终拒作废了预检（invalidates 为真）才另带拒绝事件 rejection = { previewRef, error }，
// previewRef 是本次送出的预检编号（非预检命令为 null），每次终拒一个新对象。可就地改正的字段错误与结果未知只有 error。
// 发布式预检据 rejection.previewRef 撤下被拒的预检，新预检发布即调会话的 clearRejection({ includeStale: true }) 结束这份反馈。
const NO_FAILURE = Object.freeze({ error: null, rejection: null });
const IDLE = Object.freeze({ phase: 'idle', intent: null, result: null, meta: null, ...NO_FAILURE });

function commandFailure(error, previewRef, invalidates) {
  return { error, rejection: invalidates ? Object.freeze({ previewRef: previewRef ?? null, error }) : null };
}

// 明确终拒：服务端证明未提交（confirmedUncommitted），且不是可就地改正的字段错误或约束冲突。
function hasCleanTerminalRejection(err) {
  return Boolean(err.confirmedUncommitted && !C.fieldErrors(err).length && err.code !== 'constraint_conflict');
}

// 写入基线已失效的明确终拒：409 或 404。共同过期码（resource-contract.js 的 staleCodes）在后端都以 409 或 404 拒绝，已含在内。
function isRevokingError(err) {
  return hasCleanTerminalRejection(err) && (err.status === 409 || err.status === 404);
}

// 刷新/重预览与命令提交的统一互斥锁：
// - 正在提交（runningRef.current === true）时禁止启动刷新；
// - 正在刷新或重预览（active.current > 0）时同步拦截 submit 并暴露 refreshing 禁用操作按钮。
function useRefreshLock(runningRef) {
  const active = React.useRef(0);
  const mounted = React.useRef(true);
  const [refreshing, setRefreshing] = React.useState(false);
  React.useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const isRefreshing = React.useCallback(() => active.current > 0, []);
  const runRefresh = React.useCallback(
    async (fn) => {
      if (runningRef.current) return undefined;
      active.current += 1;
      if (mounted.current) setRefreshing(true);
      try {
        return await fn();
      } finally {
        active.current -= 1;
        if (mounted.current && active.current === 0) setRefreshing(false);
      }
    },
    [runningRef],
  );
  return { refreshing, isRefreshing, runRefresh };
}

// 极简纯内存态命令会话：首个 await 前用同步 ref 门闩防连点，按次生成 request_key 仅发 { request_key, input }；
// 失败反馈按 commandFailure 构造，判据是 hasCleanTerminalRejection：明确终拒带 rejection 并标记 revoked；过期码（C.stale）标记 stale。
function useCommand(api) {
  const [state, setState] = React.useState(IDLE);
  const running = React.useRef(false);
  const refreshLock = useRefreshLock(running);
  const current = React.useRef(IDLE);
  const mounted = React.useRef(true);
  current.current = state;
  React.useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  function update(next) {
    current.current = next;
    if (mounted.current) setState(next);
  }

  async function submit(kind, action, ref, input, listCategory = null, meta = null) {
    if (running.current || refreshLock.isRefreshing() || ['sending', 'done'].includes(current.current.phase)) return;
    running.current = true;
    const requestKey = T.requestKey('resource');
    const intent = { kind, action, ref, request_key: requestKey, input, category: listCategory };
    const previewRef =
      input && typeof input === 'object' && typeof input.preview_ref === 'string' ? input.preview_ref : null;
    update({ phase: 'sending', intent, result: null, meta, ...NO_FAILURE });
    try {
      const result = await api.command(kind, action, ref, { request_key: requestKey, input });
      update({ phase: 'done', intent, result, meta, ...NO_FAILURE });
    } catch (error) {
      update({
        phase: 'rejected',
        action,
        intent: null,
        result: null,
        meta: null,
        ...commandFailure(error, previewRef, hasCleanTerminalRejection(error)),
      });
    } finally {
      running.current = false;
    }
  }

  function reset() {
    if (running.current || current.current.phase === 'sending') return false;
    update(IDLE);
    return true;
  }

  // 用户改了输入就清掉拒绝态；过期拒绝默认保留，刷新或重预检产出新基线时传 includeStale 一并清掉。
  function clearRejection({ includeStale = false } = {}) {
    const cur = current.current;
    if (cur.phase !== 'rejected' || (!includeStale && C.stale(cur.error))) return false;
    return reset();
  }

  const busy = state.phase === 'sending';
  const rejected = state.phase === 'rejected';
  const revoked = state.rejection !== null;
  return {
    ...state,
    action: state.intent ? state.intent.action : state.action,
    busy,
    refreshing: refreshLock.refreshing,
    stale: rejected && C.stale(state.error),
    revoked,
    runRefresh: refreshLock.runRefresh,
    submit,
    reset,
    clearRejection,
  };
}

const APSResourceSession = {
  useCommand,
  NO_FAILURE,
  commandFailure,
  hasCleanTerminalRejection,
  isRevokingError,
  useRefreshLock,
};
export {
  useCommand,
  NO_FAILURE,
  commandFailure,
  hasCleanTerminalRejection,
  isRevokingError,
  useRefreshLock,
  APSResourceSession,
};
export default APSResourceSession;
