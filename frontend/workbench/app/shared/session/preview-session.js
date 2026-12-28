import C from '../../resource-contract.js';
import WorkbenchFormat from '../../WorkbenchFormat.js';
import WorkbenchTerms from '../../WorkbenchTerms.js';
import { failure, isFailure } from '../contract/kit.js';
import T from '../network/transport.js';
import React from '../runtime/react.js';

// 受守卫的读取：绑定主体 → 加刷新锁 → 核请求代次与主体 → 成功才发布。
// 自身不保存读到的值，发布交给 onCommit。
function useGuardedRun({ intent, getSubject }) {
  const [loading, setLoading] = React.useState(false);
  const intentRef = React.useRef(intent);
  const getSubjectRef = React.useRef(getSubject);
  const mounted = React.useRef(true);
  const seq = React.useRef(0);
  const controllerRef = React.useRef(null);

  intentRef.current = intent;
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

  const run = React.useCallback(async (load, { canCommit, onCommit, onError } = {}) => {
    const boundSubject = getSubjectRef.current();
    // 刷新锁不放行（命令正在提交）时 runRefresh 不执行回调，同读取返回 undefined 一样记为 empty：没有读到要发布的值。
    let outcome = { status: 'empty', value: null };
    await intentRef.current.runRefresh(async () => {
      if (controllerRef.current) controllerRef.current.abort();
      const attemptSeq = ++seq.current;
      const controller = new AbortController();
      controllerRef.current = controller;
      if (mounted.current) setLoading(true);
      const isCurrent = () =>
        mounted.current &&
        !controller.signal.aborted &&
        controllerRef.current === controller &&
        seq.current === attemptSeq &&
        Object.is(getSubjectRef.current(), boundSubject);
      try {
        const nextValue = await load(controller.signal, { isCurrent });
        if (nextValue === undefined) {
          outcome = { status: isCurrent() ? 'empty' : 'superseded', value: null };
          return;
        }
        if (!isCurrent() || (canCommit && canCommit(nextValue) === false)) {
          outcome = { status: 'superseded', value: null };
          return;
        }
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

// 发布式预检：在受守卫的读取之上保存已发布的预检值与本次读取失败。
// 一份已发布预检能不能确认只由这里回答，组件只看当前有没有已发布预检（value），不传也不维护否决码清单。三种事件撤下它，只撤值、保留错误：
// 1. 确认被拒：intent.rejection 出现一笔新的明确终拒（形状见 command-session.js 的 commandFailure），且它实际送出的预检编号就是 previewRefOf(当前值)。
//    按 preview_ref 匹配、只认新事件，之后发布的新预检不受已经处理过的那笔拒绝连坐。
// 2. 重检被否决：本次预检失败，且服务端对这份输入明确作答未通过（problem.confirmedUncommitted：400/404/409/413/422，含带字段的 422），
//    或属于共同过期（C.stale，含本地核出的 calibration_source_changed）。500、503、超时、断连这类结果未知的失败不撤；
//    中止与晚到的读取不算本次失败（见 useGuardedRun 的 isCurrent），也不撤。借 run 做详情交接（以 null 发布）的重读被明确拒绝时同样撤下。
// 3. 附属读取按 preview_ref 撤下（withdraw）：例如问题清单下载收到 409，按本次请求送出的 preview_ref 核对仍是当前预检才撤下，隔离晚到响应。
// 文件型预检（withdrawOnAnyFailure）另有一条：重检任何失败都撤下旧预检——磁盘上的文件可能已改，旧结果不能再当这份文件的结论。
//    读文件失败（NotReadableError）与没拿到服务端答复的上传失败说不清是文件改了还是本机服务断了，统一提示两种出路，不断言文件已被修改。
// 新预检发布成功即结束同一命令上一笔拒绝的反馈：intent.clearRejection({ includeStale: true })。
// 以 null 发布是受守卫的交接（例如工艺重读详情），不算发布了新预检，不清这份反馈。
// 撤下只认新到的拒绝事件，与拒绝反馈是否已清无关；自建会话照 command-session.js 的 NO_FAILURE / commandFailure 交出 { error, rejection }，
// 并提供 clearRejection，接入同一规则。
const RECHECK_UNFINISHED =
  '重新预检没有完成，旧的预检结果已作废。改过文件请重新选择文件；没改过请确认软件仍在运行后重试。';
function fileFailure(problem, hadPreview) {
  const unanswered =
    problem.name === 'NotReadableError' || (isFailure(problem) && problem.status === null && problem.code === null);
  if (!unanswered) return problem;
  if (hadPreview) return failure(RECHECK_UNFINISHED);
  return problem.name === 'NotReadableError'
    ? failure('读不到这个文件，预检没有开始。请重新选择文件后再预检。')
    : problem;
}
function usePublishedPreview({
  intent,
  getSubject,
  previewRefOf = (value) => value.preview_ref,
  withdrawOnAnyFailure = false,
}) {
  const guarded = useGuardedRun({ intent, getSubject });
  const [value, setValue] = React.useState(null);
  const [error, setError] = React.useState(null);
  const valueRef = React.useRef(null);
  const latest = React.useRef(null);
  const mounted = React.useRef(true);
  const cancelGuarded = guarded.cancel,
    runGuarded = guarded.run;

  latest.current = { intent, withdrawOnAnyFailure };

  // 确认被拒在渲染期立即撤下：拒绝到达的第一帧起，按钮与发送函数都看不到被拒的预检。
  const rejection = intent.rejection;
  const [seenRejection, setSeenRejection] = React.useState(rejection);
  let published = value;
  if (seenRejection !== rejection) {
    setSeenRejection(rejection);
    if (
      rejection !== null &&
      rejection.previewRef !== null &&
      rejection.previewRef !== undefined &&
      value !== null &&
      previewRefOf(value) === rejection.previewRef
    ) {
      published = null;
      valueRef.current = null;
      setValue(null);
    }
  }

  React.useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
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

  const withdraw = React.useCallback((match) => {
    const current = valueRef.current;
    if (current === null || !match(current)) return false;
    valueRef.current = null;
    if (mounted.current) setValue(null);
    return true;
  }, []);

  const run = React.useCallback(
    (load, { onCommit, onError, ...options } = {}) =>
      runGuarded(
        (signal, context) => {
          if (mounted.current) setError(null);
          return load(signal, context);
        },
        {
          ...options,
          onCommit: (nextValue) => {
            valueRef.current = nextValue;
            setValue(nextValue);
            if (nextValue !== null) latest.current.intent.clearRejection({ includeStale: true });
            if (onCommit) onCommit(nextValue);
          },
          onError: (problem) => {
            const fileMode = latest.current.withdrawOnAnyFailure;
            setError(fileMode ? fileFailure(problem, valueRef.current !== null) : problem);
            if (fileMode || problem.confirmedUncommitted || C.stale(problem)) {
              valueRef.current = null;
              setValue(null);
            }
            if (onError) onError(problem);
          },
        },
      ),
    [runGuarded],
  );

  return {
    value: published,
    valueRef,
    loading: guarded.loading,
    error,
    clearError,
    withdraw,
    cancel: cancelGuarded,
    clear,
    run,
  };
}

const NON_NEGATIVE_DECIMAL = /^(0|[1-9][0-9]*)$/;

function readExportRowCount(download) {
  const countText = download.header('X-Workbench-Row-Count');
  const count = Number(countText);
  if (typeof countText !== 'string' || !NON_NEGATIVE_DECIMAL.test(countText) || !Number.isSafeInteger(count)) {
    throw failure('导出结果缺少记录数，请刷新后重试。');
  }
  return count;
}

// 一次点击导出：主数据表与批次共用的单步导出生命周期。调用方在点击时冻结范围与格式交来 attempt(signal)，
// 由它单次请求下载并直接交回下载件，这里统一核验 X-Workbench-Row-Count。
// 只有最后一次点击还在、并且 save(download) 交给浏览器保存成功，才回调 onDone(提示)——提示与宿主的 savedNotice 同形，
// 由调用方关窗交给宿主显示；失败留在 error 里，窗口不关。
function useOneStepExport() {
  const [busy, setBusy] = React.useState(false),
    [error, setError] = React.useState(null);
  const current = React.useRef(null);
  const cancel = React.useCallback(() => {
    if (current.current) current.current.abort();
    current.current = null;
    setBusy(false);
  }, []);
  React.useEffect(
    () => () => {
      if (current.current) current.current.abort();
      current.current = null;
    },
    [],
  );
  const start = React.useCallback(async ({ attempt, save, onDone }) => {
    if (current.current) current.current.abort();
    const controller = new AbortController();
    current.current = controller;
    const isAlive = () => current.current === controller && !controller.signal.aborted;
    setBusy(true);
    setError(null);
    let count;
    let name;
    try {
      const download = await attempt(controller.signal);
      if (!isAlive()) return;
      count = readExportRowCount(download);
      name = save(download);
    } catch (problem) {
      if (!isAlive()) return;
      current.current = null;
      setBusy(false);
      setError(problem);
      return;
    }
    current.current = null;
    setBusy(false);
    onDone({
      message: WorkbenchTerms.download_started(name) + '（共 ' + WorkbenchFormat.number(count, { digits: 0 }) + ' 条）',
      issues: [],
    });
  }, []);
  const clearError = React.useCallback(() => setError(null), []);
  return { busy, error, start, cancel, clearError };
}

// 导入问题清单：10 张保留预检表与批次共用的下载。按这份预检的编号取 CSV（各表都挂在 …/import-errors?preview_ref=），
// 只有最后一次点击的结果才交给浏览器保存；换了预检或关窗用 reset() 放弃在途下载。
// 收到 409 拒绝时，把本次请求冻结的 previewRef 交给 onStale 撤票；网络失败不撤票，保留原按钮重试。
function useIssueSheet({ onStale }) {
  const [state, setState] = React.useState({ busy: false, name: null, error: null });
  const current = React.useRef(null);
  const onStaleRef = React.useRef(onStale);
  onStaleRef.current = onStale;
  React.useEffect(
    () => () => {
      if (current.current) current.current.abort();
      current.current = null;
    },
    [],
  );
  const reset = React.useCallback(() => {
    if (current.current) current.current.abort();
    current.current = null;
    setState({ busy: false, name: null, error: null });
  }, []);
  const download = React.useCallback(async (path, previewRef) => {
    if (current.current) current.current.abort();
    const controller = new AbortController();
    current.current = controller;
    setState({ busy: true, name: null, error: null });
    try {
      const file = await T.download(
        '/api/workbench/v1/' + path,
        { preview_ref: previewRef },
        { types: [T.types.csv], timeout: 20000, signal: controller.signal },
      );
      if (current.current !== controller) return;
      T.saveBlob(file.filename, file.blob);
      current.current = null;
      setState({ busy: false, name: file.filename, error: null });
    } catch (problem) {
      if (current.current !== controller) return;
      current.current = null;
      setState({ busy: false, name: null, error: problem });
      if (problem.status === 409) {
        onStaleRef.current(previewRef);
      }
    }
  }, []);
  return { ...state, download, reset };
}

export { useGuardedRun, usePublishedPreview, useOneStepExport, useIssueSheet };
