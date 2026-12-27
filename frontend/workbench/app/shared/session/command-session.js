import React from '../runtime/react.js';
import C from '../../resource-contract.js';
import { failure } from '../contract/kit.js';
import T from '../network/transport.js';
import { useBasisLedger } from './write-basis.js';
import { isEntityNotFound } from './subject-lifecycle.js';

const REPLAY_WINDOW_MS = 24 * 60 * 60 * 1000;
const REPLAY_EXPIRED_MESSAGE =
  '距离上次提交已超过 24 小时，不能直接重发上次操作，请先刷新页面核对最新结果或放弃本次未确认操作。';

function isReplayExpired(entry, now = Date.now()) {
  return Boolean(entry && now - entry.createdAt > REPLAY_WINDOW_MS);
}

function replayExpiredFailure() {
  return failure(REPLAY_EXPIRED_MESSAGE, { code: 'replay_window_expired' });
}

// 一笔命令失败反馈的唯一形状 { error, rejection }。发送、成功、显式重置时为空（NO_FAILURE）；失败时由 commandFailure 构造：
// error 是这次的错误；该域判定这次明确终拒作废了实发票（invalidates 为真）才另带拒绝事件 rejection = { writeToken, error }，
// writeToken 是这次实际送出的票，每次终拒一个新对象。可就地改正的确认字段错误与结果未知只有 error。
// 判据由各会话按本域的确认规则给出（useCommand 用 hasCleanTerminalRejection）；发布式预检据 rejection 按票撤下被拒的预检，
// 新预检发布即调会话的 clearRejection({ includeStale: true }) 结束这份反馈，所以接入发布式预检的会话都提供 clearRejection。
const NO_FAILURE = Object.freeze({ error: null, rejection: null });
const IDLE = Object.freeze({ phase: 'idle', intent: null, result: null, meta: null, ...NO_FAILURE });

function commandFailure(error, writeToken, invalidates) {
  return { error, rejection: invalidates ? Object.freeze({ writeToken, error }) : null };
}

// 明确终拒：服务端证明未提交（confirmedUncommitted），且不是可就地改正的字段错误或约束冲突。
function hasCleanTerminalRejection(err) {
  return Boolean(err.confirmedUncommitted && !C.fieldErrors(err).length && err.code !== 'constraint_conflict');
}

// 写票被作废的明确终拒：409 或 404。共同过期码（resource-contract.js 的 staleCodes）在后端都以 409 或 404 拒绝，已含在内。
function isRevokingError(err) {
  return hasCleanTerminalRejection(err) && (err.status === 409 || err.status === 404);
}

// 预检、解析等不经 runEntry 的请求被服务端明确判过期：登记实际送出的那张票。
// 对象不存在的 404 不登记：这类请求的 404 可能只是所选的关联对象没了，送出的票本身仍有效。
// 命令（runEntry）的 404 照常登记：命令打到已删的实体，票确实作废。
function rejectSent(ledger, sent, error) {
  if (C.stale(error) && !isEntityNotFound(error)) ledger.reject(sent);
}

// 刷新/重预览与命令提交/重放的统一互斥锁：
// - 正在提交或重放（runningRef.current === true）时禁止启动刷新；
// - 正在刷新或重预览（active.current > 0）时同步拦截 submit/replay 并暴露 refreshing 禁用核对按钮。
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

// 同一确认意图在内存中绑定唯一 request_key、写票与冻结载荷：
// - 结果未知（超时/断连/invalid_response/500/503/回执契约不符，即 !error.confirmedUncommitted）时保留原键与冻结载荷并标记 unconfirmed，
//   在 24 小时期限内经 runReplay 按冻结参数重放找回回执；超期后拦截发送、保留核对信息与未决保护，普通 clear() 绝不误清 unconfirmed；
// - 明确未提交拒绝（confirmedUncommitted: true）或确认成功时结束原键并清 unconfirmed；
// - 只有在 confirmLeave / 显式放弃弹窗确认后调用 abandon() 才清除未决意图。
function useIntentKey(prefix) {
  const pending = React.useRef(null);
  const unconfirmedRef = React.useRef(false);
  const mounted = React.useRef(true);
  const [unconfirmed, setUnconfirmed] = React.useState(false);
  React.useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const methods = React.useMemo(
    () => ({
      frozen() {
        return pending.current;
      },
      isUnconfirmed() {
        return unconfirmedRef.current;
      },
      replayExpired(now = Date.now()) {
        return Boolean(unconfirmedRef.current && isReplayExpired(pending.current, now));
      },
      acquire(writeToken, payload, meta = null) {
        if (pending.current && unconfirmedRef.current) return pending.current;
        const entry = Object.freeze({
          requestKey: T.requestKey(prefix),
          writeToken,
          payload,
          meta,
          createdAt: Date.now(),
        });
        pending.current = entry;
        return entry;
      },
      runReplay(send, onExpired) {
        if (!unconfirmedRef.current || !pending.current) return undefined;
        const entry = pending.current;
        if (isReplayExpired(entry)) {
          const error = replayExpiredFailure();
          if (onExpired) return onExpired(error, entry);
          return Promise.reject(error);
        }
        return send(entry);
      },
      settle(error) {
        const unknown = Boolean(pending.current && error && !error.confirmedUncommitted);
        if (!unknown) pending.current = null;
        unconfirmedRef.current = unknown;
        if (mounted.current) setUnconfirmed(unknown);
      },
      clear() {
        if (unconfirmedRef.current) return false;
        pending.current = null;
        if (mounted.current) setUnconfirmed(false);
        return true;
      },
      abandon() {
        pending.current = null;
        unconfirmedRef.current = false;
        if (mounted.current) setUnconfirmed(false);
      },
    }),
    [prefix],
  );
  return React.useMemo(() => ({ ...methods, unconfirmed }), [methods, unconfirmed]);
}

// 极简纯内存态命令会话：首个 await 前用同步 ref 门闩防连点，直接复用 useIntentKey 冻结首发的完整参数、写票与 meta；
// - 未知/瞬态异常保留冻结条目并置 unconfirmed，暴露 replay() 脱离当前草稿/读状态原样重放，普通 reset()/clearRejection() 绝不清键；
// - 仅显式 abandon()（在 confirmLeave 或放弃弹窗确认后）可清除未决意图；
// - 失败反馈按 commandFailure 构造，判据是 hasCleanTerminalRejection：明确终拒带 rejection 并标记 revoked；过期码（C.stale）标记 stale。
//   rejection 在发送中、成功、未决、reset 之后都是 null。
// - ledger 是本会话的写入依据登记表：所发写票被明确判过期即登记拒绝，reset/abandon/clearRejection 都不碰它。
function useCommand(api) {
  const [state, setState] = React.useState(IDLE);
  const intentKey = useIntentKey('resource');
  const running = React.useRef(false);
  const refreshLock = useRefreshLock(running);
  const ledger = useBasisLedger();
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

  function intentOf(entry) {
    const { kind, action, ref, input, listCategory } = entry.payload;
    return { kind, action, ref, request_key: entry.requestKey, input, category: listCategory };
  }

  async function runEntry(entry) {
    running.current = true;
    const { kind, action, ref, input } = entry.payload;
    const intent = intentOf(entry);
    update({ phase: 'sending', intent, result: null, meta: entry.meta, ...NO_FAILURE });
    try {
      const result = await api.command(kind, action, ref, {
        request_key: entry.requestKey,
        write_token: entry.writeToken,
        input,
      });
      intentKey.settle(null);
      update({ phase: 'done', intent, result, meta: entry.meta, ...NO_FAILURE });
    } catch (error) {
      intentKey.settle(error);
      const confirmed = error.confirmedUncommitted;
      if (C.stale(error) && entry.writeToken) ledger.reject(entry.writeToken);
      update({
        phase: 'rejected',
        action,
        intent: confirmed ? null : intent,
        result: null,
        meta: confirmed ? null : entry.meta,
        ...commandFailure(error, entry.writeToken, hasCleanTerminalRejection(error)),
      });
    } finally {
      running.current = false;
    }
  }

  async function submit(kind, action, ref, context, input, listCategory, meta = null) {
    if (
      running.current ||
      refreshLock.isRefreshing() ||
      intentKey.isUnconfirmed() ||
      ['sending', 'done'].includes(current.current.phase)
    )
      return;
    const entry = intentKey.acquire(context.write_token, { kind, action, ref, input, listCategory }, meta);
    await runEntry(entry);
  }

  async function replay() {
    if (running.current || refreshLock.isRefreshing() || !intentKey.isUnconfirmed()) return;
    await intentKey.runReplay(runEntry, (error, entry) => {
      update({
        phase: 'rejected',
        intent: intentOf(entry),
        result: null,
        meta: entry.meta,
        ...commandFailure(error, entry.writeToken, false),
      });
    });
  }

  function reset() {
    if (running.current || current.current.phase === 'sending' || intentKey.isUnconfirmed()) return false;
    update(IDLE);
    return true;
  }

  function abandon() {
    if (running.current || current.current.phase === 'sending') return false;
    intentKey.abandon();
    update(IDLE);
    return true;
  }

  // 用户改了输入就清掉已确认未提交的拒绝态；未决提交（unconfirmed）绝不清键；过期拒绝默认保留，刷新或重预检产出新写票时传 includeStale 一并清掉。
  function clearRejection({ includeStale = false } = {}) {
    const cur = current.current;
    if (cur.phase !== 'rejected' || intentKey.isUnconfirmed() || (!includeStale && C.stale(cur.error))) return false;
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
    unconfirmed: intentKey.unconfirmed,
    isUnconfirmed: intentKey.isUnconfirmed,
    replayExpired: intentKey.replayExpired,
    frozen: intentKey.frozen,
    ledger,
    runRefresh: refreshLock.runRefresh,
    submit,
    replay,
    reset,
    abandon,
    clearRejection,
  };
}

const APSResourceSession = {
  useCommand,
  useIntentKey,
  NO_FAILURE,
  commandFailure,
  hasCleanTerminalRejection,
  isRevokingError,
  rejectSent,
  useRefreshLock,
};
export {
  useCommand,
  useIntentKey,
  NO_FAILURE,
  commandFailure,
  hasCleanTerminalRejection,
  isRevokingError,
  rejectSent,
  useRefreshLock,
  APSResourceSession,
};
export default APSResourceSession;
