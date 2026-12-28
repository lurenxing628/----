import React from './shared/runtime/react.js';
import A from './RunHistoryAPI.js';
import C from './RunHistoryControls.jsx';
import { useQuery } from './shared/session/query.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import { EmptyState } from './ResourceControls.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import DecisionHistoryWorkspace from './DecisionHistoryWorkspace.jsx';

let focusTopic = null;
function TopicTabs({ value, onChange }) {
  const choices = [
    ['run_catalog', '记录列表'],
    ['decision_history', '指标走势'],
  ];
  React.useLayoutEffect(() => {
    if (focusTopic === value) {
      const target = document.getElementById('dh-topic-' + value);
      if (target) target.focus({ preventScroll: true });
      focusTopic = null;
    }
  }, [value]);
  function change(topic) {
    focusTopic = topic;
    onChange(topic);
  }
  return (
    <div
      className="rc-tabs dh-topic-tabs"
      role="tablist"
      aria-label="排产记录内容"
      onKeyDown={(event) => {
        const index = choices.findIndex((row) => row[0] === value),
          next =
            event.key === 'ArrowRight' || event.key === 'ArrowLeft'
              ? 1 - index
              : event.key === 'Home'
                ? 0
                : event.key === 'End'
                  ? 1
                  : null;
        if (next !== null) {
          event.preventDefault();
          change(choices[next][0]);
        }
      }}
    >
      {choices.map(([key, label]) => (
        <C.Button
          key={key}
          role="tab"
          id={'dh-topic-' + key}
          aria-selected={value === key}
          data-wb-print-value={value === key ? '' : undefined}
          aria-controls="dh-history-content"
          tabIndex={value === key ? 0 : -1}
          onClick={() => change(key)}
        >
          {label}
        </C.Button>
      ))}
    </div>
  );
}
function Session({ initialQuery, onNavigate, navigation, pageContext }) {
  const { unlockSidebar } = WorkbenchPageContext.usePageLocate();
  const [query, setQuery] = React.useState(initialQuery),
    [revision, refresh] = React.useReducer((v) => v + 1, 0);
  // 筛选、翻页和刷新的读取进行中，列表、计数、刷新时间、提示和分页继续显示上一次读回的结果（read.shown），表框标 aria-busy；
  // 页面记忆、翻页与「查看」只认当前读取的 result，读取进行中或没有结果时一律不可用（locked）。
  const read = useQuery((signal) => A.catalog(query, signal), [query, revision], { keep: 'run_catalog' }),
    result = read.result;
  const shown = read.shown,
    data = shown && shown.data,
    hasSessionBanner = Boolean(data && (data.active_run || (data.recent_failures && data.recent_failures.length > 0))),
    locked = read.loading || !result;
  // 页面记忆（历史条目、侧栏记忆与返回链）只存列表条件，读取落定后才发布，还没读到的筛选不顶掉已生效的记录列表。
  const remembered = {
    ...pageContext,
    source: 'run_history',
    history_topic: 'run_catalog',
    history_query: A.returnContext(query),
  };
  WorkbenchPageContext.useSnapshot(remembered, result !== null);
  // 最近一次已落定的页面状态：切专题和打开排产写进新条目与返回链的都是它，在途或读取失败的筛选不带出去。首读落定前是进入时准入的条件。
  const settled = React.useRef(remembered);
  if (result !== null) settled.current = remembered;
  function reload() {
    setQuery((q) => ({ ...q, page: 1 }));
    refresh();
  }
  // 筛选、清除筛选与翻页都是用户改了列表条件：解开回看或钻取进入时锁住的侧栏记忆。
  function apply(q) {
    unlockSidebar();
    setQuery(q);
    refresh();
  }
  function change(patch) {
    apply(A.scope({ ...query, ...patch }));
  }
  function open(run) {
    onNavigate(run.counts_final ? 'analysis' : 'run', {
      run_ref: run.run_ref,
      return_to: { view: 'analysis', context: settled.current },
    });
  }
  function inspectSessionRun(item) {
    onNavigate('run', {
      run_ref: item.run_ref,
      return_to: { view: 'analysis', context: settled.current },
    });
  }
  return (
    <div className="plana run-history-workspace" data-run-history-workspace aria-busy={read.loading}>
      <h2 className="wb-page-title">排产记录</h2>
      <header className="rh-heading scheduling-page-tools">
        {navigation}
        <div className="rh-tools">
          <C.Button icon="chevron-left" aria-label="返回正式计划" onClick={() => onNavigate('analysis', {})}>
            返回正式计划
          </C.Button>
          <C.Button icon="refresh-cw" aria-label="刷新排产记录" disabled={read.loading} onClick={reload} />
        </div>
      </header>
      <TopicTabs
        value="run_catalog"
        onChange={(topic) => onNavigate('analysis', { ...settled.current, history_topic: topic })}
      />
      <div id="dh-history-content" role="tabpanel" aria-labelledby="dh-topic-run_catalog">
        <C.Filters value={query} busy={read.loading} onApply={apply} />
        <C.ErrorBox error={read.error} />
        {read.error && (
          <C.Button icon="refresh-cw" onClick={reload}>
            重新查询
          </C.Button>
        )}
        {read.loading && !shown && <EmptyState kind="loading" title="正在读取排产记录" hint="当前筛选的结果还没读到" />}
        <div className="rh-source">
          <span>
            {data
              ? '已保存 ' + WorkbenchFormat.number(data.run_count, { digits: 0 }) + ' 次排产结果'
              : read.loading
                ? '正在读取排产记录'
                : '排产记录读取失败，暂无法统计排产次数'}
          </span>
          {shown && (
            <span className="rh-muted">本次刷新：{WorkbenchFormat.dateTime(shown.meta.as_of, { seconds: true })}</span>
          )}
        </div>
        {data && (
          <>
            {hasSessionBanner && (
              <C.SessionBanner
                activeRun={data.active_run}
                failures={data.recent_failures || []}
                onInspect={inspectSessionRun}
              />
            )}
            {data.runs.length ? (
              <C.Table runs={data.runs} busy={locked} onOpen={open} />
            ) : (
              <EmptyState
                kind={data.run_count === 0 ? 'empty' : 'filtered'}
                title={
                  data.run_count === 0
                    ? '暂无已保存的排产结果'
                    : data.page.total === 0
                      ? '当前筛选没有匹配的排产记录'
                      : '当前页没有排产记录'
                }
                hint={
                  data.run_count === 0
                    ? hasSessionBanner
                      ? '排产完成或产出部分结果后会保留在这里；当前运行或近期失败见上方提示。'
                      : '排产完成或产出部分结果后会保留在这个列表里。'
                    : data.page.total === 0
                      ? '其他排产没有包含在当前筛选里。'
                      : '翻页位置已失效，请回到第 1 页重新查询。'
                }
                action={
                  data.run_count > 0 && (
                    <C.Button
                      icon="chevron-left"
                      disabled={locked}
                      onClick={() => (data.page.total > 0 ? change({ page: 1 }) : apply(A.scope({ size: query.size })))}
                    >
                      {data.page.total > 0 ? '返回第 1 页' : '清除全部筛选'}
                    </C.Button>
                  )
                }
              />
            )}
          </>
        )}
        <C.Pager page={data ? data.page : { number: query.page, size: query.size }} busy={locked} onChange={change} />
      </div>
    </div>
  );
}
function RunHistoryWorkspace({ initialContext, pageContext, onNavigate, navigation }) {
  if (pageContext.history_topic === 'decision_history')
    return (
      <DecisionHistoryWorkspace
        initialContext={pageContext.decision_history_context || {}}
        pageContext={pageContext}
        onNavigate={onNavigate}
        navigation={navigation}
        renderTopics={(context) => (
          <TopicTabs
            value="decision_history"
            onChange={(topic) => onNavigate('analysis', { ...context, history_topic: topic })}
          />
        )}
      />
    );
  let query;
  try {
    query = A.scope(initialContext);
  } catch (error) {
    return (
      <div className="plana run-history-workspace" data-run-history-workspace>
        <h2 className="wb-page-title">排产记录</h2>
        <C.ErrorBox error={error} />
      </div>
    );
  }
  return (
    <Session
      key={JSON.stringify(query)}
      initialQuery={query}
      pageContext={pageContext}
      onNavigate={onNavigate}
      navigation={navigation}
    />
  );
}
export { RunHistoryWorkspace };
export default RunHistoryWorkspace;
