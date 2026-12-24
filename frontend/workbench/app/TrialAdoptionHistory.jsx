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

function Evidence({ item, source }) {
  const fromScenario = Boolean(source.base.scenario_ref);
  const rootLabel = WorkbenchTerms.trial_source_label(source.base_identity);
  const rootRef =
    source.base_identity.kind === 'official' ? source.base_identity.plan_ref : source.base_identity.candidate_ref;
  const baseRef = Object.values(source.base)[0];
  return (
    <details className="wb-ref">
      <summary>来源与编号</summary>
      <dl className="tah-refs">
        {fromScenario ? (
          <>
            <dt>来源方案</dt>
            <dd>
              试调方案《{source.direct_source_name}》<br />
              {source.base.scenario_ref}
            </dd>
            <dt>最初来源</dt>
            <dd>
              {rootLabel}
              <br />
              {rootRef}
            </dd>
          </>
        ) : (
          <>
            <dt>对比基准</dt>
            <dd>
              {rootLabel}
              <br />
              {baseRef}
            </dd>
          </>
        )}
        <dt>当时的正式计划</dt>
        <dd>
          {source.baseline.plan_ref
            ? '第 ' + source.baseline.version + ' 版 · ' + source.baseline.plan_ref
            : '当时还没有正式计划'}
        </dd>
        <dt>记录人</dt>
        <dd>{item.adoption.application_operator}</dd>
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
      </dl>
    </details>
  );
}

function History({ data, onNavigate }) {
  const ref = data.scenario_ref;
  const [status, setStatus] = React.useState(() => S.restore(ref));
  const [revision, refresh] = React.useReducer((n) => n + 1, 0);
  // 每个试调方案至多 1 条采用记录，始终无票直读第 1 页；同一状态下重读不卸载（read.shown），跳转只认本次结果（read.result）。
  const read = useQuery((signal) => A.read(ref, { page: 1, size: 20, status }, signal), [ref, status, revision], {
    keep: status,
  });
  function changeStatus(nextStatus) {
    S.remember(ref, nextStatus);
    setStatus(nextStatus);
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
            value={status}
            disabled={read.loading}
            onChange={(e) => changeStatus(e.target.value)}
          >
            {Object.keys(labels).map((key) => (
              <option value={key} key={key}>
                {labels[key]}
              </option>
            ))}
          </select>
        </label>
        <U.Button
          icon="refresh-cw"
          aria-label="刷新采用记录"
          title="刷新采用记录"
          busy={read.loading}
          onClick={refresh}
        />
      </div>
      <U.ErrorBox error={read.error} />
      {read.loading && (
        <p role="status" className="tah-meta">
          正在读取这个试调方案的采用记录…
        </p>
      )}
      {d && (
        <>
          <div className="tah-meta">
            共 {d.total_adoptions} 次采用{' '}
            <details className="wb-ref">
              <summary>本次查询详情</summary>
              <p>刷新时间：{WorkbenchFormat.dateTime(shown.meta.as_of, { seconds: true })}</p>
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
                <p>经办人：{item.adoption.declared_operator}</p>
                <p>采用原因：{item.adoption.reason}</p>
                <p className="tah-meta">
                  {U.timeLabel(item.adoption.adopted_at)} · 当时的正式计划{' '}
                  {d.source.baseline.plan_ref ? '第 ' + d.source.baseline.version + ' 版' : '无'}
                </p>
                <Evidence item={item} source={d.source} />
              </li>
            ))}
          </ol>
        </>
      )}
    </section>
  );
}

// adoptions 是本页确收采用的次数：每确收一次，重建组件并无票直读最新记录。
const TrialAdoptionHistory = function TrialAdoptionHistory({ data, adoptions, onNavigate }) {
  return data.scenario_ref ? (
    <History key={data.scenario_ref + ':' + adoptions} data={data} onNavigate={onNavigate} />
  ) : (
    <p className="tt-empty">当前是试调草稿，还没有已保存试调方案的采用记录。</p>
  );
};
export { TrialAdoptionHistory };
export default TrialAdoptionHistory;
