import React from '../runtime/react.js';
import { usePendingRead } from './query.js';

// 依附查询结果的按需子读取（计划页的原安排对照、完整工序衔接图、班表时段）。
// 分片只属于加载它的那个结果对象：同一计划重读得到新的结果对象，旧分片随之失效；结果换了身份、不再需要或卸载时取消在途读取，
// 晚到的响应不写入。read 是 useQuery 的返回：value 对齐 read.shown（重读期间继续展示旧结果的分片），loading / error 只对齐当前
// read.result（不显示上一份结果的错误）。
// when(requested)：有当前结果、它的分片还没加载也没出错时，由调用方判断这次渲染要不要加载；requested 表示当前结果上调用过 request()。
// load(signal) 产出分片值（不为 null）。request() 为当前结果登记需要并清掉错误与取消标记，出错或被取消后的重试也走它。
// 在途登记与对外的 loading 只跟着 needed：调用方收起面板、切走页签或结果换代让 needed 变假的那次渲染提交里，登记立即撤销、
// loading 立即回落，壳层的滚动恢复不再多等一轮取消后的重渲染；在途读取随之撤下、晚到的响应不写入，之后按 when 重新判断。
// 读取被取消时不记错误；读取自己以 AbortError 结束（如被更新的筛选顶替）记为 aborted，不自动重读，等 request()。
const empty = { result: null, value: null, loading: false, error: null, aborted: false, requested: false };
function useResultSlice(read, { when, load }) {
  const { result, shown } = read;
  const [state, setState] = React.useState(empty);
  const own = state.result === result ? state : empty;
  const needed = Boolean(
    result !== null && own.value === null && own.error === null && !own.aborted && when(own.requested),
  );
  usePendingRead(needed);
  React.useEffect(() => {
    if (!needed) {
      setState((current) => (current.result === shown || current.result === result ? current : empty));
      return undefined;
    }
    const controller = new AbortController();
    const settle = (patch) =>
      setState((current) =>
        current.result === result && current.loading ? { ...current, ...patch, loading: false } : current,
      );
    setState((current) => ({ ...(current.result === result ? current : empty), result, loading: true }));
    Promise.resolve()
      .then(() => load(controller.signal))
      .then(
        (value) => {
          if (!controller.signal.aborted) settle({ value });
        },
        (error) => {
          if (!controller.signal.aborted) settle(error.name === 'AbortError' ? { aborted: true } : { error });
        },
      );
    return () => {
      controller.abort();
      settle({});
    };
  }, [result, shown, needed]);
  const request = React.useCallback(
    () =>
      setState((current) =>
        current.result !== result
          ? { ...empty, result, requested: true }
          : current.requested && current.error === null && !current.aborted
            ? current
            : { ...current, requested: true, error: null, aborted: false },
      ),
    [result],
  );
  return {
    value: state.result === shown ? state.value : null,
    loading: needed && own.loading,
    error: own.error,
    request,
  };
}

export { useResultSlice };
