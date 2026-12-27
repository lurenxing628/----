import React from '../runtime/react.js';

// 写后读结算：命令确收（committed / unchanged）后，宿主按这次回执重读自己的列表或详情，用读回结果结算保存窗口——
// 读回成功才算完成（弹窗关窗并交付新实体、抽屉接纳新基线、页面给保存提示），读回失败时宿主保持可见，
// 由 SavedResult 说明“已保存、还没刷新到最新”，「刷新保存结果」只重读、不重新提交。
// receiptKey 是这次回执的身份（通常是 receipt_ref；没有确收时传 null）：同一张回执只自动结算一次，
// 换了回执、回执清空或卸载时取消在途读取，晚到的结果不再生效。
// read(signal) 由宿主给出这次要重读的内容；onSettled(value) 在读回成功时调用。
// 读取被新的读取取代（AbortError）回到待刷新态，不算失败，等用户再点刷新。
// 返回 loading 正在重读 / done 已读回 / error 读回失败（都为假即待刷新，只在被取代后出现），retry 只重读、不重新提交。
// 弹窗型宿主的关窗契约：loading 期间锁住全部关闭入口；done 由 onSettled 关窗并向父页交付；读回失败或待刷新时用户手动关窗，
// 宿主调 dismiss(deliver)：读回进行中返回 false 不许关，否则 deliver 向父页补交这张已确收回执后返回 true。
// onSettled 与 deliver 共用同一把锁：同一张回执只向父页交付一次。
function useWriteSettlement(receiptKey, { read, onSettled }) {
  const [state, setState] = React.useState({ key: null, phase: 'idle', error: null });
  const live = React.useRef(null),
    request = React.useRef(null),
    delivered = React.useRef(null);
  live.current = { read, onSettled };
  const deliverOnce = (key, deliver) => {
    if (delivered.current === key) return;
    delivered.current = key;
    deliver();
  };
  const run = React.useCallback((key) => {
    if (request.current) request.current.abort();
    const controller = new AbortController();
    request.current = controller;
    setState({ key, phase: 'loading', error: null });
    Promise.resolve()
      .then(() => live.current.read(controller.signal))
      .then(
        (value) => {
          if (controller.signal.aborted) return;
          request.current = null;
          setState({ key, phase: 'done', error: null });
          deliverOnce(key, () => live.current.onSettled(value));
        },
        (error) => {
          if (controller.signal.aborted) return;
          request.current = null;
          const superseded = error.name === 'AbortError';
          setState({ key, phase: superseded ? 'idle' : 'error', error: superseded ? null : error });
        },
      );
  }, []);
  React.useEffect(() => {
    if (receiptKey === null) {
      delivered.current = null;
      return undefined;
    }
    run(receiptKey);
    return () => {
      if (request.current) request.current.abort();
      request.current = null;
    };
  }, [receiptKey]);
  // 回执刚换、这一轮的读取还没在 effect 里登记时，按“正在重读”呈现，不闪出上一张回执的结果。
  const current =
    receiptKey === null
      ? { phase: 'idle', error: null }
      : state.key === receiptKey
        ? state
        : { phase: 'loading', error: null };
  const retry = React.useCallback(() => {
    if (receiptKey !== null && !request.current) run(receiptKey);
  }, [receiptKey]);
  const loading = current.phase === 'loading';
  function dismiss(deliver) {
    if (loading) return false;
    if (receiptKey !== null) deliverOnce(receiptKey, deliver);
    return true;
  }
  return { loading, done: current.phase === 'done', error: current.error, retry, dismiss };
}

// 查询保留失败和重试入口。只有这次失败已交给窗口时，页面才让出正文。
function pageReadError(error, windowError) {
  return error === windowError ? null : error;
}

export { useWriteSettlement, pageReadError };
