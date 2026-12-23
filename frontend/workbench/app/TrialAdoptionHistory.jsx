import React from './shared/runtime/react.js';
import U from './TrialControls.jsx';
import A from './TrialAdoptionHistoryAPI.js';
import S from './TrialAdoptionHistoryState.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import { useQuery } from './shared/session/query.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';

const labels = {
  all: '全部采用',
  current: WorkbenchTerms.current_official,
  historical: WorkbenchTerms.historical_official,
};
const historyPatch = (state, snapshotRef) => ({
  page: state.page,
  size: state.size,
  status: state.status,
  snapshot_ref: snapshotRef,
  tab: 'adoptions',
});
function Evidence({ item, source }) {
  const fromScenario = Boolean(source.base.scenario_ref);
  const rootLabel = WorkbenchTerms.trial_source_label(source.base_identity);
  const rootRef =
    source.base_identity.kind === 'official' ? source.base_identity.plan_ref : source.base_identity.candidate_ref;
  return (
    <details className="wb-ref">
      <summary>来源与编号</summary>
      <dl className="tah-refs">
        {fromScenario ? (
          <>
            <dt>原来源</dt>
            <dd>
              基于试调方案《{source.direct_source_name}》<br />
              {source.base.scenario_ref}
            </dd>
            <dt>根来源</dt>
            <dd>
              {rootLabel}
              <br />
              {rootRef}
            </dd>
          </>
        ) : (
          <>
            <dt>原来源</dt>
            <dd>
              {rootLabel}
              <br />
              {Object.values(source.base)[0]}
            </dd>
          </>
        )}
        <dt>当时的正式计划</dt>
        <dd>
          {source.baseline.plan_ref
            ? '第 ' + source.baseline.version + ' 版 · ' + source.baseline.plan_ref
            : '当时还没有正式计划'}
        </dd>
        <dt>试调方案编号</dt>
        <dd>{source.scenario_ref}</dd>
        <dt>试调草稿编号</dt>
        <dd>{source.draft_ref}</dd>
        <dt>保存来源</dt>
        <dd>
          {source.saved_by} · {U.timeLabel(source.saved_at)}
        </dd>
        <dt>保存操作编号</dt>
        <dd>{source.save_request_key}</dd>
        <dt>新正式计划编号</dt>
        <dd>{item.committed_plan.plan_ref}</dd>
        <dt>结果编号</dt>
        <dd>{item.receipt_ref}</dd>
        <dt>操作编号</dt>
        <dd>{item.request_key}</dd>
        <dt>提交时间</dt>
        <dd>{WorkbenchFormat.instant(item.committed_at_utc, { seconds: true })}</dd>
        <dt>数据来源</dt>
        <dd>
          提交时间来自保存下来的操作结果；采用原因和经办人来自提交时核对的内容；采用人和采用时间来自正式计划的历史记录；当前状态是这次读取到的。
        </dd>
      </dl>
    </details>
  );
}
function History({ data, onNavigate }) {
  const ref = data.scenario_ref;
  const [query, setQuery] = React.useState(() => {
    try {
      return S.restore(ref);
    } catch (error) {
      return { error };
    }
  });
  const [restartWarning, setRestartWarning] = React.useState(() => S.consumeRestartWarning(ref));
  const [writeError, setWriteError] = React.useState(() => S.readWriteError(ref));
  const [revision, refresh] = React.useReducer((n) => n + 1, 0);
  const snapshot = React.useRef(query.snapshot_ref);
  React.useEffect(() => S.subscribe(ref, (_tab, nextWriteError) => setWriteError(nextWriteError)), [ref]);
  // 同一采用状态下翻页与原地重读时列表不卸载、继续显示上一页（read.shown）；「查看正式计划」与翻页只认本次读取结果（read.result）。
  const read = useQuery(
    (signal) =>
      A.read(
        ref,
        {
          page: query.page,
          size: query.size,
          status: query.status,
          ...(snapshot.current ? { snapshot_ref: snapshot.current } : {}),
        },
        signal,
      ),
    [ref, query.page, query.size, query.status, revision],
    { enabled: !query.error, keep: query.status || 'all' },
  );
  React.useEffect(() => {
    if (!read.result) return;
    snapshot.current = read.result.meta.snapshot_ref;
    S.remember(
      ref,
      historyPatch(query, snapshot.current),
      '采用记录已读取，但查看状态保存失败；返回后筛选可能无法恢复。',
    );
  }, [read.result]);
  function update(patch, reset = true) {
    if (reset) snapshot.current = null;
    setRestartWarning(null);
    const next = { ...query, ...patch, error: null, snapshot_ref: snapshot.current };
    S.remember(ref, historyPatch(next, next.snapshot_ref), '采用记录的筛选没有存上，返回后可能要重新选。');
    setQuery(next);
    refresh();
  }
  const shown = read.shown,
    d = shown && shown.data,
    live = Boolean(read.result);
  return (
    <section className="trial-adoption-history" aria-label="本试调方案的采用记录">
      <div className="tah-toolbar">
        <label>
          采用状态
          <select
            aria-label="采用状态"
            value={query.status || 'all'}
            disabled={read.loading || !!query.error}
            onChange={(e) => update({ status: e.target.value, page: 1 })}
          >
            {Object.keys(labels).map((key) => (
              <option value={key} key={key}>
                {labels[key]}
              </option>
            ))}
          </select>
        </label>
        <label>
          每页
          <select
            aria-label="采用记录每页"
            value={query.size || 20}
            disabled={read.loading || !!query.error}
            onChange={(e) => update({ size: Number(e.target.value), page: 1 })}
          >
            {[10, 20, 50].map((n) => (
              <option value={n} key={n}>
                {n} 条
              </option>
            ))}
          </select>
        </label>
        <U.Button
          icon="refresh-cw"
          aria-label="刷新采用记录"
          title="刷新采用记录"
          busy={read.loading}
          onClick={() => update({ page: 1, status: query.status || 'all', size: query.size || 20 })}
        />
      </div>
      <U.ErrorBox error={restartWarning} />
      <U.ErrorBox error={query.error || writeError || read.error} />
      {read.loading && (
        <p role="status" className="tah-meta">
          正在读取这个试调方案的采用记录和当前正式计划…
        </p>
      )}
      {d && (
        <>
          <div className="tah-meta">
            共 {d.total_adoptions} 次采用{' '}
            <details className="wb-ref">
              <summary>本次查询详情</summary>
              <p>刷新时间：{WorkbenchFormat.dateTime(shown.meta.as_of, { seconds: true, fractions: true })}</p>
              <WorkbenchReference entries={{ 试调方案编号: d.source.scenario_ref }} />
            </details>
          </div>
          {!d.items.length && (
            <p className="tt-empty" role="status">
              {d.total_adoptions ? '当前筛选没有采用记录。' : '这个试调方案还没有正式采用记录。'}
            </p>
          )}
          <ol className="tah-list" aria-busy={read.loading}>
            {d.items.map((item) => (
              <li key={item.receipt_ref} data-adoption-receipt={item.receipt_ref}>
                <div className="tah-head">
                  <strong>正式计划第 {item.committed_plan.version} 版</strong>
                  <span className={'tah-state tah-' + item.current_state}>{labels[item.current_state]}</span>
                  <span>{item.committed_plan.row_count} 道工序</span>
                  <U.Button
                    icon="arrow-right"
                    disabled={!live}
                    onClick={() => onNavigate('gantt', { plan_ref: item.committed_plan.plan_ref })}
                  >
                    查看正式计划
                  </U.Button>
                </div>
                <p>
                  采用人：{item.adoption.application_operator} · 经办人：{item.adoption.declared_operator}
                </p>
                <p>采用原因：{item.adoption.reason}</p>
                <p className="tah-meta">
                  {U.timeLabel(item.adoption.adopted_at)} · 当时的正式计划{' '}
                  {d.source.baseline.plan_ref ? '第 ' + d.source.baseline.version + ' 版' : '无'}
                </p>
                <Evidence item={item} source={d.source} />
              </li>
            ))}
          </ol>
          <U.Pager label="采用记录" page={d.page} busy={!live} onPage={(page) => update({ page }, false)} />
        </>
      )}
    </section>
  );
}
// adoptions 是本页确收采用的次数：每确收一次，宿主先让存下的查看状态丢弃旧读票（TrialAdoptionHistoryState.restart），
// 这里随之重建，打开着的记录立即从第一页无票重读；页签收起时没有挂载，下次打开读到的也是新的。
// onNavigate 是试调页的导航（已带上试调自己的返回链接），「查看正式计划」经它打开正式计划甘特。
const TrialAdoptionHistory = function TrialAdoptionHistory({ data, adoptions, onNavigate }) {
  return data.scenario_ref ? (
    <History key={data.scenario_ref + ':' + adoptions} data={data} onNavigate={onNavigate} />
  ) : (
    <p className="tt-empty">当前是试调草稿，还没有已保存试调方案的采用记录。</p>
  );
};
export { TrialAdoptionHistory };
export default TrialAdoptionHistory;
