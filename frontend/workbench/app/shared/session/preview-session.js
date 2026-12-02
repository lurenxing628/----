import React from '../runtime/react.js';
import C from '../../resource-contract.js';
import WorkbenchGuards from '../../WorkbenchGuards.js';

function activeUnconfirmedOf(intent) {
  return intent.isUnconfirmed() ? intent.frozen() : null;
}

// 受守卫的读取：绑定主体与未决意图 → 有未决先确认离开 → 加刷新锁 → 核请求代次、主体与意图 → 成功才发布。
// 自身不保存读到的值，发布交给 onCommit；成功发布默认放弃绑定的未决意图，keepIntent(value) 为真时保留原键可重放。
// 读到值却因已过时或 canCommit 否决而不发布时交给 onDiscard。
function useGuardedRun({ intent, guardOwner, getSubject }) {
  const [loading, setLoading] = React.useState(false);
  const intentRef = React.useRef(intent);
  const guardOwnerRef = React.useRef(guardOwner);
  const getSubjectRef = React.useRef(getSubject);
  const mounted = React.useRef(true);
  const seq = React.useRef(0);
  const controllerRef = React.useRef(null);

  intentRef.current = intent;
  guardOwnerRef.current = guardOwner;
  getSubjectRef.current = getSubject;

  React.useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      seq.current += 1;
      if (controllerRef.current) {
        controllerRef.current.abort();
        controllerRef.current = null;
      }
    };
  }, []);

  const cancel = React.useCallback(() => {
    seq.current += 1;
    if (controllerRef.current) {
      controllerRef.current.abort();
      controllerRef.current = null;
    }
    if (mounted.current) setLoading(false);
  }, []);

  const run = React.useCallback(async (load, { canCommit, onCommit, onError, onDiscard, keepIntent } = {}) => {
    const boundSubject = getSubjectRef.current();
    const preSeq = seq.current;
    const boundIntent = activeUnconfirmedOf(intentRef.current);
    if (boundIntent !== null) {
      if (!await WorkbenchGuards.confirmLeave({ owner: guardOwnerRef.current })) {
        return { status: 'cancelled', value: null };
      }
      if (
        !mounted.current
        || seq.current !== preSeq
        || !Object.is(getSubjectRef.current(), boundSubject)
        || activeUnconfirmedOf(intentRef.current) !== boundIntent
      ) {
        return { status: 'superseded', value: null };
      }
    }
    // 刷新锁不放行（命令正在提交或重放）时 runRefresh 不执行回调，同读取返回 undefined 一样记为 empty：没有读到要发布的值。
    let outcome = { status: 'empty', value: null };
    await intentRef.current.runRefresh(async () => {
      if (controllerRef.current) controllerRef.current.abort();
      const attemptSeq = ++seq.current;
      const controller = new AbortController();
      controllerRef.current = controller;
      if (mounted.current) setLoading(true);
      const isCurrent = () => (
        mounted.current
        && !controller.signal.aborted
        && controllerRef.current === controller
        && seq.current === attemptSeq
        && Object.is(getSubjectRef.current(), boundSubject)
        && activeUnconfirmedOf(intentRef.current) === boundIntent
      );
      try {
        const nextValue = await load(controller.signal, { isCurrent });
        if (nextValue === undefined) {
          outcome = { status: isCurrent() ? 'empty' : 'superseded', value: null };
          return;
        }
        if (!isCurrent() || (canCommit && canCommit(nextValue) === false)) {
          if (onDiscard) onDiscard(nextValue);
          outcome = { status: 'superseded', value: null };
          return;
        }
        if (boundIntent !== null && !(keepIntent && keepIntent(nextValue))) intentRef.current.abandon();
        if (onCommit) onCommit(nextValue);
        outcome = { status: 'committed', value: nextValue };
      } catch (problem) {
        const currentFailure = isCurrent() && problem.name !== 'AbortError';
        if (currentFailure && onError) onError(problem);
        outcome = { status: currentFailure ? 'failed' : 'superseded', value: null };
      } finally {
        if (controllerRef.current === controller) {
          controllerRef.current = null;
          if (mounted.current && seq.current === attemptSeq) setLoading(false);
        }
      }
    });
    return outcome;
  }, []);

  return { loading, run, cancel };
}

// 发布式预检：在受守卫的读取之上保存已发布的预检值与本次读取失败；读到却没能发布的值交给 onStale（例如释放服务端租约）。
// 一份已发布预检能不能确认只由这里回答，组件只看当前有没有已发布预检（value），不传也不维护否决码清单。两种事件撤下它，只撤值、保留错误：
// 1. 确认被拒：intent.rejection 出现一笔新的明确终拒（形状见 command-session.js 的 commandFailure），且它实际送出的票就是 tokenOf(当前值)。
//    按票匹配、只认新事件：服务端复用同串票时，之后发布的新预检不受已经处理过的那笔拒绝连坐。
// 2. 重检被否决：本次预检失败，且服务端对这份输入明确作答未通过（problem.confirmedUncommitted：400/404/409/413/422，含带字段的 422），
//    或属于共同过期（C.stale，含本地核出的 calibration_source_changed）。500、503、超时、断连这类结果未知的失败不撤；
//    中止与晚到的读取不算本次失败（见 useGuardedRun 的 isCurrent），也不撤。借 run 做详情交接（以 null 发布）的重读被明确拒绝时同样撤下。
// 新预检发布成功即结束同一命令上一笔拒绝的反馈：intent.clearRejection({ includeStale: true })。
// 以 null 发布是受守卫的交接（例如工艺重读详情），不算发布了新预检，不清这份反馈。
// 撤下只认新到的拒绝事件，与拒绝反馈是否已清无关；自建会话照 command-session.js 的 NO_FAILURE / commandFailure 交出 { error, rejection }，
// 并提供 clearRejection，接入同一规则。
function usePublishedPreview({ intent, guardOwner, getSubject, onStale = null, tokenOf }) {
  const guarded = useGuardedRun({ intent, guardOwner, getSubject });
  const [value, setValue] = React.useState(null);
  const [error, setError] = React.useState(null);
  const valueRef = React.useRef(null);
  const latest = React.useRef(null);
  const mounted = React.useRef(true);
  const cancelGuarded = guarded.cancel, runGuarded = guarded.run;

  latest.current = { intent, onStale };

  // 确认被拒在渲染期就撤下（与 useWriteBasis 的来源换新同一做法）：拒绝到达的第一帧起，按钮与发送函数都看不到被拒的预检。
  const rejection = intent.rejection;
  const [seenRejection, setSeenRejection] = React.useState(rejection);
  let published = value;
  if (seenRejection !== rejection) {
    setSeenRejection(rejection);
    if (rejection !== null && value !== null && tokenOf(value) === rejection.writeToken) {
      published = null;
      valueRef.current = null;
      setValue(null);
    }
  }

  React.useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  const clear = React.useCallback(() => {
    cancelGuarded();
    valueRef.current = null;
    if (mounted.current) {
      setValue(null);
      setError(null);
    }
  }, [cancelGuarded]);

  const clearError = React.useCallback(() => {
    if (mounted.current) setError(null);
  }, []);

  const run = React.useCallback((load, { onCommit, onError, ...options } = {}) => runGuarded(
    (signal, context) => {
      if (mounted.current) setError(null);
      return load(signal, context);
    },
    {
      ...options,
      onCommit: nextValue => {
        valueRef.current = nextValue;
        setValue(nextValue);
        if (nextValue !== null) latest.current.intent.clearRejection({ includeStale: true });
        if (onCommit) onCommit(nextValue);
      },
      onError: problem => {
        setError(problem);
        if (problem.confirmedUncommitted || C.stale(problem)) {
          valueRef.current = null;
          setValue(null);
        }
        if (onError) onError(problem);
      },
      onDiscard: nextValue => {
        if (nextValue !== null && latest.current.onStale) latest.current.onStale(nextValue);
      }
    }
  ), [runGuarded]);

  return { value: published, valueRef, loading: guarded.loading, error, clearError, cancel: cancelGuarded, clear, run };
}

export { useGuardedRun, usePublishedPreview };
