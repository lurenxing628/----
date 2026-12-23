import React from './shared/runtime/react.js';
import A from './RunJobAPI.js';
import U from './RunJobControls.jsx';
import RunHistoryAPI from './RunHistoryAPI.js';
import RunCandidateWorkspace from './RunCandidateWorkspace.jsx';
import RunAdoptionAction from './RunAdoptionAction.jsx';
import DecisionHistoryAPI from './DecisionHistoryAPI.js';
import PreflightWorkspace from './PreflightWorkspace.jsx';
import RunJobPanel from './RunJobPanel.jsx';
import APSPlanNavigation from './PlanNavigation.js';
import WorkbenchNavigation from './WorkbenchNavigation.js';
import RunHistoryWorkspace from './RunHistoryWorkspace.jsx';
import PlanWorkspace from './PlanWorkspace.jsx';
import { ref48 } from './shared/contract/kit.js';
import { WorkbenchError } from './WorkbenchReferences.jsx';

// 「排产记录」总是回到记录列表专题：列表条件取返回链上最近的排产记录页（含本页），去掉快照钉。
// 给出的是一次完整的 onNavigate(view, context, options)：找到的记录页在本页的严格祖先链上（任意钻取深度）且就是记录列表专题时，
// 这一跳是规范化过的页内返回：带上那一页自己的返回链（回到它的深度、留着它继续返回上游的入口），options 声明 returnBack，
// 壳层恢复列表离开时的滚动并锁侧栏；本页自己就是排产记录、链上没有排产记录，或找到的是历史走势专题（换专题）都不是返回。
function runHistoryDestination(context) {
  const found = WorkbenchNavigation.origin(context, (value) => value.source === 'run_history');
  const returning = found !== null && found !== context && found.history_topic !== 'decision_history';
  return {
    view: 'analysis',
    context: {
      ...(returning && found.return_to !== undefined ? { return_to: found.return_to } : {}),
      source: 'run_history',
      history_topic: 'run_catalog',
      history_query: RunHistoryAPI.returnContext(RunHistoryAPI.scope(found ? found.history_query : undefined)),
    },
    options: { returnBack: returning },
  };
}
// 试调的返回信封 back 是打开试调的页面及其当前状态，由调用方给出。
// 带入的显示范围只写来源页实际生效的筛选：读取时间窗、指定批次、候选页按资源收窄的 resourceFocus。
// 正式甘特顶栏、正式工序详情、候选甘特顶栏都经这里：搜索词来自来源页限长的搜索框或已准入的页面定位（kit.isSearchText），
// 非空白时原样带去初始化试调搜索框，纯空白省略；单独的搜索词不构成「原显示范围」。
function trialAction(
  onNavigate,
  { planRef, candidateRef, scope, query, resourceFocus, disabled, taskOrigin, back, label = '试调' },
) {
  const display = {};
  if (query.trim()) display.query = query;
  if (scope.range_start && scope.range_end) {
    display.range_start = scope.range_start;
    display.range_end = scope.range_end;
  }
  if (scope.batch_ref) display.batch_refs = [scope.batch_ref];
  if (resourceFocus) {
    display.resource_type = resourceFocus.kind;
    display.resource_ref = resourceFocus.ref;
  }
  return (
    <U.Button
      icon="square-pen"
      disabled={disabled}
      onClick={() =>
        onNavigate('trial', {
          base: candidateRef ? { candidate_ref: candidateRef } : { plan_ref: planRef },
          scope: display,
          ...(taskOrigin ? { task_origin: taskOrigin } : {}),
          return_to: back,
        })
      }
    >
      {label}
    </U.Button>
  );
}
function ReadRun({ runRef, onNavigate, initialContext, runHistoryReturn }) {
  const validRef = ref48(runRef);
  const [record, setRecord] = React.useState(null),
    [error, setError] = React.useState(null);
  const [checking, setChecking] = React.useState(false),
    [verified, setVerified] = React.useState(false),
    [retryPaused, setRetryPaused] = React.useState(false);
  const [paused, setPaused] = React.useState(document.hidden),
    [revision, refresh] = React.useReducer((v) => v + 1, 0);
  React.useEffect(() => {
    if (!validRef) return undefined;
    setRetryPaused(false);
    // 每次没读到终态的读取按结果分类排下一次：带进度的运行（progress）每秒一读；排队或还没有进度的运行（slow）、读取失败（failure）
    // 各按 2→4→8→16→30 秒退避。attempt 是当前类别已用的档位，换类别从头算，页面切回可见时也从头算。读到终态即停，不再排。
    // 连续读取失败满 60 秒（从这一串失败里第一次失败的请求发出算起，切走页面也照算）就暂停自动读取：等待不越过这一刻，
    // 每次发起读取前核对；已在途的读取照常收尾。「刷新本次排产」重新开始。
    let disposed = false,
      timer,
      controller,
      querying = false,
      done = false;
    let category = 'initial',
      attempt = 0,
      unsettledSince = null;
    const deadline = () => unsettledSince + 60000;
    function next(kind) {
      if (category !== kind) attempt = 0;
      category = kind;
      return kind === 'progress' ? 1000 : Math.min(30000, 2000 * Math.pow(2, Math.min(4, attempt++)));
    }
    function schedule(delay) {
      if (disposed || done || document.hidden) return;
      timer = setTimeout(read, unsettledSince === null ? delay : Math.min(delay, deadline() - Date.now()));
    }
    async function read() {
      if (disposed || querying || document.hidden || done) return;
      if (unsettledSince !== null && Date.now() >= deadline()) {
        done = true;
        setRetryPaused(true);
        return;
      }
      querying = true;
      const localController = new AbortController();
      controller = localController;
      setChecking(true);
      setVerified(false);
      const started = Date.now();
      let delay;
      try {
        const value = await A.get(runRef, localController.signal);
        if (disposed || localController.signal.aborted) return;
        setRecord(value);
        setVerified(true);
        setError(null);
        unsettledSince = null;
        done = A.terminal(value);
        if (!done) delay = next(value.progress !== undefined ? 'progress' : 'slow');
      } catch (problem) {
        // 只读查询：错误对象原样交给显示层（后端或传输层的中文说明），不套用命令“结果未知”的说法。
        if (!disposed && !localController.signal.aborted) {
          setError(problem);
          setVerified(false);
          if (category !== 'failure') unsettledSince = started;
          delay = next('failure');
        }
      } finally {
        querying = false;
        if (!disposed) {
          setChecking(false);
          if (!localController.signal.aborted) schedule(delay);
          else if (!document.hidden && !done) read();
        }
      }
    }
    function visibility() {
      setPaused(document.hidden);
      clearTimeout(timer);
      if (document.hidden) {
        if (controller) controller.abort();
      } else {
        attempt = 0;
        if (!querying) read();
      }
    }
    document.addEventListener('visibilitychange', visibility);
    visibility();
    return () => {
      disposed = true;
      clearTimeout(timer);
      if (controller) controller.abort();
      document.removeEventListener('visibilitychange', visibility);
    };
  }, [runRef, revision]);
  const historyReturn = <HistoryReturn context={initialContext} onNavigate={onNavigate} />;
  const newRun = (
    <U.Button icon="plus" onClick={() => onNavigate('run', {})}>
      新排产
    </U.Button>
  );
  const navigation = (
    <Navigation>
      {historyReturn}
      <U.Button
        icon="history"
        onClick={() => onNavigate(runHistoryReturn.view, runHistoryReturn.context, runHistoryReturn.options)}
      >
        排产记录
      </U.Button>
      {newRun}
    </Navigation>
  );
  if (record && verified && record.result_persisted)
    return (
      <RunCandidateWorkspace
        view="analysis"
        initialContext={{ ...initialContext, run_ref: runRef }}
        onNavigate={onNavigate}
        runHistoryReturn={runHistoryReturn}
        navigation={
          <Navigation>
            {historyReturn}
            {newRun}
          </Navigation>
        }
        headerTitle="本次排产结果"
        runStatus={record.state}
        runTiming={record}
        renderAdoption={(candidateRef, metadata) => (
          <RunAdoptionAction candidateRef={candidateRef} {...metadata} onNavigate={onNavigate} />
        )}
        renderTrial={(value) => trialAction(onNavigate, value)}
      />
    );
  return (
    <section className="plana run-job-panel rj-status-workspace" aria-label="本次排产">
      {!validRef ? (
        <>
          <div className="rj-heading rj-business-heading">
            <h2>本次排产</h2>
            {navigation}
          </div>
          <p role="alert">这条排产记录已失效，请点「排产记录」重新选择。</p>
        </>
      ) : (
        <>
          <U.Record
            run={record}
            paused={paused}
            checking={checking}
            verified={verified}
            retryPaused={retryPaused}
            onNavigate={onNavigate}
            navigation={navigation}
            actions={<U.Button icon="refresh-cw" aria-label="刷新本次排产" busy={checking} onClick={refresh} />}
          />
          <WorkbenchError error={error} />
        </>
      )}
    </section>
  );
}
function Navigation({ children }) {
  return <div className="scheduling-navigation">{children}</div>;
}
function HistoryReturn({ context, onNavigate }) {
  const found = DecisionHistoryAPI.historyOrigin(context);
  return found ? (
    <U.Button icon="chevron-left" onClick={() => onNavigate('analysis', found)}>
      返回历史走势
    </U.Button>
  ) : null;
}
function RunWorkspace({ variant, onNavigate, initialContext, resumed = false }) {
  const runHistoryReturn = runHistoryDestination(initialContext),
    back = initialContext.return_to;
  // 从批次详情「去排产」进来时回到原批次和原列表筛选。
  const history = (
    <>
      {back && back.view === 'batches' && (
        <U.Button icon="chevron-left" onClick={() => onNavigate(back.view, back.context)}>
          返回批次
        </U.Button>
      )}
      <HistoryReturn context={initialContext} onNavigate={onNavigate} />
      <U.Button
        icon="history"
        onClick={() => onNavigate(runHistoryReturn.view, runHistoryReturn.context, runHistoryReturn.options)}
      >
        排产记录
      </U.Button>
    </>
  );
  return variant === 'candidate' ? (
    <ReadRun
      key={initialContext.run_ref}
      runRef={initialContext.run_ref}
      initialContext={initialContext}
      onNavigate={onNavigate}
      runHistoryReturn={runHistoryReturn}
    />
  ) : (
    <PreflightWorkspace
      initialContext={initialContext}
      resumed={resumed}
      onNavigate={onNavigate}
      actions={history}
      renderRunPanel={(data, continuation) => (
        <RunJobPanel
          preflight={data}
          onNavigate={onNavigate}
          onRecheck={continuation.onRecheck}
          preflightOwner={continuation.confirmationOwner}
        />
      )}
    />
  );
}
// variant 是导航准入按受控声明选出的状态变体：candidate 候选与方案对比，history 排产记录，plan 正式计划。
function PlanCenterWorkspace({ view, variant, onNavigate, initialContext }) {
  const context = initialContext,
    candidate = variant === 'candidate',
    history = variant === 'history';
  let formal = null,
    formalError = null;
  if (variant === 'plan') {
    try {
      formal = APSPlanNavigation.accept(context);
    } catch (error) {
      formalError = error;
    }
  }
  const runHistoryReturn = runHistoryDestination(context);
  // 排产记录（两个专题）带着上游返回链时（如从值班台进来），回到那一页；页内「返回正式计划」另是回到计划版本，含义不变。
  const historyBack = history ? context.return_to : undefined;
  function renderTrial(value) {
    return trialAction(onNavigate, value);
  }
  const navigation = (
    <Navigation>
      {formal && formal.return_to && (
        <U.Button icon="chevron-left" onClick={() => onNavigate(formal.return_to.view, formal.return_to.context)}>
          返回
        </U.Button>
      )}
      {historyBack && (
        <U.Button icon="chevron-left" onClick={() => onNavigate(historyBack.view, historyBack.context)}>
          {historyBack.view === 'dashboard' ? '返回值班台' : '返回'}
        </U.Button>
      )}
      {!history && <HistoryReturn context={context} onNavigate={onNavigate} />}
      <U.Button icon="files" aria-pressed={!candidate && !history} onClick={() => onNavigate(view, {})}>
        计划版本
      </U.Button>
      {!candidate && (
        <U.Button
          icon="history"
          aria-pressed={history}
          onClick={() => onNavigate(runHistoryReturn.view, runHistoryReturn.context, runHistoryReturn.options)}
        >
          排产记录
        </U.Button>
      )}
    </Navigation>
  );
  return candidate ? (
    <RunCandidateWorkspace
      view={view}
      initialContext={initialContext}
      onNavigate={onNavigate}
      runHistoryReturn={runHistoryReturn}
      navigation={navigation}
      renderAdoption={(candidateRef, metadata) => (
        <RunAdoptionAction candidateRef={candidateRef} {...metadata} onNavigate={onNavigate} />
      )}
      renderTrial={renderTrial}
    />
  ) : history ? (
    <RunHistoryWorkspace
      initialContext={context.history_query}
      pageContext={context}
      onNavigate={onNavigate}
      navigation={navigation}
    />
  ) : formalError ? (
    <section className="plana plan-workspace">
      {navigation}
      <WorkbenchError error={formalError} fallback="打开计划的定位信息无效，请从来源页面重新打开。" />
    </section>
  ) : (
    <PlanWorkspace
      view={view}
      initialContext={formal}
      onNavigate={onNavigate}
      renderTrial={renderTrial}
      navigation={navigation}
    />
  );
}
export { PlanCenterWorkspace, RunWorkspace };
export default PlanCenterWorkspace;
