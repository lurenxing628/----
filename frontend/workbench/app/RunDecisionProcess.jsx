import React from './shared/runtime/react.js';
import C from './RunCandidateControls.jsx';
import { Pager, Button } from './ResourceControls.jsx';
import { Export } from './RunDecisionExport.jsx';
import { Reasons } from './RunReasons.jsx';
import RunDecisionProcessChart from './RunDecisionProcessChart.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import RunDecisionAPI from './RunDecisionAPI.js';
import { useQuery } from './shared/session/query.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';

const queryKeys = ['process_candidate_ref', 'objective', 'sort', 'order', 'page', 'size', 'snapshot_ref'];
const stopLabels = {
  greedy_single_construction: '快速计算完成，未继续迭代改进',
  budget_exhausted: '已用完本档搜索深度的排法计算次数',
  stagnated: '连续计算暂无进一步改善',
  search_exhausted: '当前搜索已结束',
};
const opportunityLabels = {
  searched: '已探索',
  paused_no_gain: '已暂停暂无改善的探索',
  not_applicable: '该方向当前不适用',
};
// 进展点的排序：排法计算顺序或当前方向主目标值。
const sorts = [
  ['seq', '排法计算顺序'],
  ['primary_value', '主目标值'],
];
const number = (value) => (value === null ? '—' : WorkbenchFormat.number(value, { digits: 3, trim: true }));
const phaseText = WorkbenchTerms.search_stage;
function Elapsed({ value }) {
  return (
    <span title={String(value) + ' ms'}>{value < 1000 ? number(value) + ' 毫秒' : number(value / 1000) + ' 秒'}</span>
  );
}
// 一次排法计算的序号：首次发现、评分改善、阶段起止与进展点都按它记录。
function Seq({ value }) {
  return <span data-process-seq={value}>第 {number(value)} 次排法计算</span>;
}
function Primary({ value, objective }) {
  return (
    <span title={value === null ? undefined : String(value)}>
      {number(value)}
      {value !== null && ' ' + objective.unit}
    </span>
  );
}
function Score({ value, objective }) {
  return (
    <details className="rd-process-facts">
      <summary>计算评分 · {value.length} 项</summary>
      <dl>
        {value.map((item, index) => {
          const definition = objective.score_fields[index];
          return (
            <div key={definition.key}>
              <dt>{definition.label}</dt>
              <dd title={String(item)}>{number(item) + ' ' + definition.unit}</dd>
            </div>
          );
        })}
      </dl>
    </details>
  );
}
const budgetLabels = [
  ['budget_decodes', '排法计算预算'],
  ['consumed_decodes', '已用排法计算'],
  ['reused_decodes', '复用已算排法'],
];
// 候选的代表方向与来源方向都是本次排产的目标方向（候选工件准入时核过）。
const objectiveLabel = (data, name) => data.objectives.find((value) => value.name === name).label;
function Scope({ scope, scopeRef }) {
  return (
    <>
      <span>{RunDecisionProcessChart.sharedScopeText(scope)}</span>
      <WorkbenchReference entries={{ 评价范围编号: scopeRef }} />
    </>
  );
}
// 批次顺序派工不记派工规则（dispatch_rule 为 null），这一项不列。
function Origin({ origin, data }) {
  return (
    <>
      {origin && (
        <span>
          {phaseText(origin.phase)} · {objectiveLabel(data, origin.search_objective)}
        </span>
      )}
      <details className="rd-process-facts">
        <summary>实际生成与派工</summary>
        {origin ? (
          <>
            <dl>
              {[
                ['生成策略', WorkbenchTerms.condition_value('sort_strategy', origin.strategy)],
                ['派工模式', WorkbenchTerms.condition_value('dispatch_mode', origin.dispatch_mode)],
                ...(origin.dispatch_rule === null
                  ? []
                  : [['派工规则', WorkbenchTerms.condition_value('dispatch_rule', origin.dispatch_rule)]]),
              ].map(([label, value]) => (
                <div key={label}>
                  <dt>{label}</dt>
                  <dd>{value}</dd>
                </div>
              ))}
            </dl>
          </>
        ) : (
          <p className="rc-muted">正在等待实际生成与派工。</p>
        )}
      </details>
    </>
  );
}
// locked：候选来源定位依赖方案对比当前范围与本面板当前读取，父读取过渡展示（stale）或本面板读取未落定时不可切换来源。
function CandidateTable({ data, overview, anchorRef, onAnchor, locked }) {
  return (
    <div
      className="rc-table wb-table-frame rd-process-candidate-frame"
      data-sticky-head
      data-wb-scroll-key="decision-process-candidates"
    >
      <table className="wb-table rd-process-source-table" aria-label="本次候选来源定位">
        <thead>
          <tr>
            {['候选 / 业务方向', '首次发现', '实际生成来源', '来源定位'].map((label) => (
              <th scope="col" key={label}>
                {label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {data.candidates.map((candidate) => (
            <tr
              key={candidate.candidate_ref}
              data-process-candidate={candidate.candidate_ref}
              data-selected={candidate.candidate_ref === anchorRef || undefined}
            >
              <td>
                <strong>{candidate.label}</strong>
                <small>
                  {candidate.representative_objectives.map((name) => objectiveLabel(data, name)).join(' · ')}
                </small>
                {candidate.candidate_ref === overview.recommendation.candidate_ref && <small>推荐</small>}
              </td>
              <td>
                首次发现于
                <Seq value={candidate.first_found_seq} />
              </td>
              <td>
                <Origin origin={candidate.origin} data={data} />
              </td>
              <td>
                <Button
                  className="btn link"
                  aria-pressed={candidate.candidate_ref === anchorRef}
                  disabled={locked}
                  onClick={() => onAnchor(candidate.candidate_ref)}
                >
                  {candidate.candidate_ref === anchorRef ? '当前来源' : '定位来源'}
                </Button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
function Summary({ data }) {
  const direction = data.budget.objectives[data.selected_objective.name];
  return (
    <>
      <div className="rd-process-heading">
        <h3>共同优化过程</h3>
      </div>
      <dl className="rd-process-run-summary" aria-label="本次共同优化统计">
        <div>
          <dt>总计算用时</dt>
          <dd>
            <Elapsed value={data.summary.elapsed_ms} />
          </dd>
        </div>
        <div>
          <dt>首个完整解</dt>
          <dd>
            {data.summary.first_complete_seq === null ? (
              '本次未产生完整解'
            ) : (
              <Seq value={data.summary.first_complete_seq} />
            )}
          </dd>
        </div>
        <div data-process-first-improvement-seq={data.summary.first_improvement_seq}>
          <dt>当前方向首次评分改善</dt>
          <dd>
            {data.summary.first_improvement_seq === null ? (
              '本方向未发生评分改善'
            ) : (
              <Seq value={data.summary.first_improvement_seq} />
            )}
          </dd>
        </div>
        <div>
          <dt>搜索深度</dt>
          <dd>{WorkbenchTerms.condition_value('search_depth_tier', data.budget.search_depth_tier)}</dd>
        </div>
        {budgetLabels.map(([key, label]) => (
          <div key={key} data-process-budget={key}>
            <dt>{label}</dt>
            <dd>{number(data.budget[key])} 次</dd>
          </div>
        ))}
      </dl>
      <p className="rd-process-chart-note">{stopLabels[data.stop_reason]}</p>
      <p className="rd-process-chart-note" data-process-opportunity={direction.objective_status}>
        {opportunityLabels[direction.objective_status]}
        <small>
          本方向分配 {number(direction.allotted_decodes)} 次排法计算，已用 {number(direction.consumed_decodes)} 次
        </small>
      </p>
    </>
  );
}
function Records({ data }) {
  const objective = data.selected_objective;
  return (
    <div
      className="rc-table wb-table-frame rd-process-frame"
      data-sticky-head
      data-wb-scroll-key="decision-process-records"
    >
      <table className="wb-table rd-process-record-table rd-process-point-table" aria-label="进步曲线数值等价表">
        <thead>
          <tr>
            {['排法计算 / 阶段', objective.primary_metric_label, '评价范围', '评分'].map((label) => (
              <th scope="col" key={label}>
                {label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {data.items.map((row, index) => (
            <tr key={row.seq + ':' + index} data-process-point={row.seq}>
              <td>
                <strong>
                  <Seq value={row.seq} />
                </strong>
                <small>{phaseText(row.phase)}</small>
                {row.flags.length > 0 && <small>{row.flags.map(WorkbenchTerms.process_flag).join(' · ')}</small>}
              </td>
              <td>
                <Primary value={row.primary_value} objective={objective} />
              </td>
              <td>
                <Scope scope={data.scopes[row.scope_ref]} scopeRef={row.scope_ref} />
              </td>
              <td>
                <Score value={row.score} objective={objective} />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
function Stages({ values }) {
  return (
    <details className="rd-process-stages">
      <summary>当前方向阶段{values ? ' · ' + values.length + ' 项' : ''}</summary>
      {values ? (
        <div
          className="rc-table wb-table-frame rd-process-frame"
          data-sticky-head
          data-wb-scroll-key="decision-process-stages"
        >
          <table className="wb-table rd-process-stage-table" aria-label="共同优化方向的阶段事实">
            <thead>
              <tr>
                {['阶段', '首个 / 末个排法计算', '排法计算次数', '评分改善次数'].map((label) => (
                  <th scope="col" key={label}>
                    {label}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {values.map((stage) => (
                <tr key={stage.phase} data-process-phase={stage.phase}>
                  <td>{phaseText(stage.phase)}</td>
                  <td>
                    <Seq value={stage.first_seq} />
                    <small>
                      至<Seq value={stage.last_seq} />
                    </small>
                  </td>
                  <td>{number(stage.decodes)}</td>
                  <td>{number(stage.improvements)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="rc-muted">正在等待当前方向阶段。</p>
      )}
    </details>
  );
}
function Source({ data }) {
  const candidate = data && data.candidate;
  return (
    <details className="rd-process-facts">
      <summary>当前候选来源与方向记录</summary>
      {data ? (
        <p>
          {candidate.label} · 首次发现于
          <Seq value={candidate.first_found_seq} />
        </p>
      ) : (
        <p className="rc-muted">正在等待候选来源与方向记录。</p>
      )}
      <Origin origin={candidate && candidate.origin} data={data} />
      {data && (
        <>
          <WorkbenchReference entries={{ 来源候选: candidate.candidate_ref, 排产记录: data.run_ref }} />
          <h4>各方向实际探索</h4>
          <dl>
            {data.objectives.map((descriptor) => {
              const goal = data.budget.objectives[descriptor.name];
              return (
                <div key={descriptor.name}>
                  <dt>{descriptor.label}</dt>
                  <dd>
                    {opportunityLabels[goal.objective_status]} · 已用 {number(goal.consumed_decodes)} / 分配{' '}
                    {number(goal.allotted_decodes)} 次排法计算
                  </dd>
                </div>
              );
            })}
          </dl>
        </>
      )}
    </details>
  );
}
function Coverage({ data }) {
  return (
    <div className="rd-process-coverage">
      <span>
        {data
          ? '当前方向保留 ' +
            number(data.progress.points.length) +
            ' 个点 · 原进展 ' +
            number(data.progress.event_total_count) +
            ' 个事件'
          : '正在等待进展记录说明。'}
      </span>
      <details className="rd-process-facts">
        <summary>进展记录说明</summary>
        {data ? (
          <>
            <p>
              按排法计算序号保存首个有效结果、首次排齐、评分改善和最终记录。达到保存上限后会采样，部分改善事件可能没有单独保存。
            </p>
            <p>评价范围变化时分段显示；评分缺项保留未知值。</p>
            <p>
              完整方案指本次评价范围内的工序已排齐。曲线按当前方向的评分比较。只排了一部分时，已排工序和排齐批次都相同才比较。评分改善也可能来自其他方向的排法计算。
            </p>
          </>
        ) : (
          <p className="rc-muted">正在等待进展记录说明。</p>
        )}
      </details>
    </div>
  );
}
// stale：result 是方案对比页读取进行中的过渡展示值（见 RunDecisionComparison.Workspace）。
function Pane({ result, stale, query, onQuery, enabled }) {
  const overview = result.data,
    scope = overview.scope,
    runRef = overview.run.run_ref;
  const hasCandidates = overview.candidates.length > 0;
  const stored = Object.fromEntries(Object.entries(query).filter(([key]) => queryKeys.includes(key)));
  const shared = {
    comparison_mode: scope.comparison_mode,
    resource_view: scope.resource_view,
    selected_candidate_ref: scope.selected_candidate_ref,
    range_start: scope.range_start,
    range_end: scope.range_end,
    ...(scope.comparison_mode === 'candidates' ? { reference_candidate_ref: scope.reference.candidate_ref } : {}),
  };
  const q = RunDecisionAPI.processScope(runRef, { ...stored, ...shared }),
    key = JSON.stringify(q);
  const { unlockSidebar } = WorkbenchPageContext.usePageLocate();
  const paneRef = React.useRef(null),
    recordsRef = React.useRef(null),
    catalogRef = React.useRef(null),
    pendingFocus = React.useRef(null);
  const queryDeps = [runRef, key, result.meta.snapshot_ref];
  const queryIdentity = React.useMemo(() => ({}), queryDeps);
  const [pausedIdentity, setPausedIdentity] = React.useState(null);
  const paused = pausedIdentity === queryIdentity;
  // 换方向、换来源定位、排序、翻页以及父读取刷新换首屏票的读取进行中，继续显示上一次过程（read.shown，面板标 aria-busy）；
  // 首屏票只在读取依赖里触发重读，不进保留身份。
  const read = useQuery((signal) => RunDecisionAPI.process(runRef, q, signal), queryDeps, {
    enabled: enabled && !stale && !paused && hasCandidates,
    keep: runRef,
  });
  // 导出、翻页、续票、换方向和来源定位只认 liveDetail（当前读取的结果）：方案对比页过渡展示（stale）或本面板读取进行中时是 null；
  // 排序与刷新在过渡展示和读取期间同样锁住。
  const shown = read.shown,
    data = shown && shown.data,
    liveDetail = stale ? null : read.result;
  React.useEffect(() => {
    const root = paneRef.current;
    if (!root || !read.loading || !pendingFocus.current) return undefined;
    const doc = root.ownerDocument;
    const moved = (event) => {
      const intent = pendingFocus.current;
      if (!intent) return;
      if (
        event.type === 'focusin' &&
        (event.target === doc.body || event.target === doc.documentElement || event.target === intent.node)
      )
        return;
      if (event.type === 'pointerdown' && intent.node.contains(event.target)) return;
      pendingFocus.current = null;
    };
    doc.addEventListener('focusin', moved);
    doc.addEventListener('pointerdown', moved);
    return () => {
      doc.removeEventListener('focusin', moved);
      doc.removeEventListener('pointerdown', moved);
    };
  }, [read.loading]);
  React.useEffect(() => {
    const root = paneRef.current,
      intent = pendingFocus.current;
    if (!root || read.loading || !intent) return;
    pendingFocus.current = null;
    const doc = root.ownerDocument;
    if (![null, doc.body, doc.documentElement, intent.node].includes(doc.activeElement)) return;
    if (intent.inRecords && !recordsRef.current.open) return;
    if (intent.inCatalog && !catalogRef.current.open) return;
    const byLabel = (label) => (label ? root.querySelector('[aria-label="' + label + '"]:not(:disabled)') : null);
    let target = root.contains(intent.node) && !intent.node.disabled ? intent.node : byLabel(intent.label);
    if (!target && intent.candidateRef)
      target = root.querySelector('[data-process-candidate="' + intent.candidateRef + '"] button:not(:disabled)');
    if (!target && intent.paging)
      target =
        byLabel('优化过程记录上一页') ||
        byLabel('优化过程记录下一页') ||
        recordsRef.current.querySelector(':scope > summary');
    if (!target && intent.inCatalog) target = catalogRef.current.querySelector(':scope > summary');
    if (!target && intent.inRecords) target = recordsRef.current.querySelector(':scope > summary');
    if (target) target.focus({ preventScroll: true });
  }, [read.loading, data, read.error, paused]);
  function apply(change, paging = false) {
    const root = paneRef.current,
      active = root && root.ownerDocument.activeElement;
    if (root && root.contains(active)) {
      const row = active.closest('[data-process-candidate]');
      pendingFocus.current = {
        node: active,
        label: active.getAttribute('aria-label'),
        candidateRef: row && row.getAttribute('data-process-candidate'),
        paging,
        inRecords: recordsRef.current.contains(active),
        inCatalog: catalogRef.current.contains(active),
      };
    }
    const next = { ...q, ...change, page: paging ? change.page : 1 };
    delete next.snapshot_ref;
    if (liveDetail && !next.objective) next.objective = liveDetail.data.selected_objective.name;
    if (paging && liveDetail) next.snapshot_ref = liveDetail.meta.snapshot_ref;
    setPausedIdentity(null);
    onQuery(Object.fromEntries(Object.entries(next).filter(([name]) => queryKeys.includes(name))));
  }
  // 用户改方向、来源定位、排序、翻页或每页条数：明细条件随方案对比页进侧栏记忆，解开侧栏锁；刷新只回第 1 页重读，不解锁。
  function update(change, paging = false) {
    unlockSidebar();
    apply(change, paging);
  }
  function reload() {
    apply({});
    read.reload();
  }
  if (!enabled) return null;
  if (!hasCandidates)
    return (
      <section ref={paneRef} className="rd-process" aria-label="候选优化过程">
        <p className="rc-empty">本次排产没有保存候选方案，暂无优化过程明细。</p>
      </section>
    );
  const selectedObjective = data ? data.selected_objective.name : q.objective || '';
  const statusText = read.loading
    ? '正在读取保存的优化过程。'
    : paused
      ? '过程读取已取消，点击刷新继续。'
      : '优化过程暂未完成读取。';
  return (
    <section
      ref={paneRef}
      className="rd-process"
      aria-label="候选优化过程"
      aria-busy={read.loading || undefined}
      data-process-anchor={data ? data.candidate.candidate_ref : q.process_candidate_ref}
    >
      <div className="rd-detail-filters rd-process-actions">
        <div className="rc-tools rd-detail-actions">
          {data && (
            <Export
              key={liveDetail ? liveDetail.meta.snapshot_ref : 'unavailable'}
              result={liveDetail}
              initialSection="process"
              filterQuery={{ ...q, process_candidate_ref: data.candidate.candidate_ref }}
              onRefresh={reload}
            />
          )}
          <Button icon="refresh-cw" aria-label="刷新优化过程" disabled={stale || read.loading} onClick={reload} />
        </div>
      </div>
      <C.ErrorBox error={read.error} />
      {read.loading && (
        <div className="rc-tools">
          <span role="status">正在读取保存的优化过程。</span>
          <Button icon="x" onClick={() => setPausedIdentity(queryIdentity)}>
            取消读取
          </Button>
        </div>
      )}
      {paused && (
        <p className="rc-muted" role="status">
          过程读取已取消，点击刷新继续。
        </p>
      )}
      {data && (
        <>
          <Summary data={data} />
          <Reasons rows={shown.warnings} />
        </>
      )}
      <div className="rd-process-objective">
        <label>
          优化方向
          <select
            aria-label="优化方向"
            value={selectedObjective}
            disabled={!liveDetail}
            onChange={(event) => update({ objective: event.target.value })}
          >
            {data ? (
              data.objectives.map((descriptor) => (
                <option key={descriptor.name} value={descriptor.name}>
                  {descriptor.label}
                </option>
              ))
            ) : (
              <option value={selectedObjective}>{statusText}</option>
            )}
          </select>
        </label>
      </div>
      {data && (
        <RunDecisionProcessChart.Chart
          key={`${runRef}:${data.selected_objective.name}:${data.candidate.candidate_ref}`}
          progress={data.progress}
          objective={data.selected_objective}
          consumedDecodes={data.budget.consumed_decodes}
          scopes={data.scopes}
          anchorSeq={data.candidate.first_found_seq}
          lastImprovementSeq={data.summary.last_improvement_seq}
        />
      )}
      <Coverage data={data} />
      <details className="rd-process-records" ref={recordsRef}>
        <summary>计算明细</summary>
        <div className="rd-process-record-tools">
          <label>
            排序
            <select
              aria-label="优化过程排序"
              value={q.sort}
              disabled={stale || read.loading}
              onChange={(event) => update({ sort: event.target.value })}
            >
              {sorts.map(([value, label]) => (
                <option key={value} value={value}>
                  {label}
                </option>
              ))}
            </select>
          </label>
          <label>
            顺序
            <select
              aria-label="优化过程顺序"
              value={q.order}
              disabled={stale || read.loading}
              onChange={(event) => update({ order: event.target.value })}
            >
              <option value="asc">升序</option>
              <option value="desc">降序</option>
            </select>
          </label>
        </div>
        {data ? (
          data.items.length ? (
            <Records data={data} />
          ) : (
            <p className="rc-empty">这个方向没有保存进展记录。</p>
          )
        ) : (
          <p className="rc-muted" role="status">
            {statusText}
          </p>
        )}
        <div className="rc-heading rd-detail-pages">
          <span className="rc-muted">
            {data ? '共 ' + data.page.total + ' 条 · 本页 ' + data.items.length + ' 条' : statusText}
          </span>
          <div className="rc-tools">
            <label>
              每页
              <select
                aria-label="优化过程每页条数"
                value={q.size}
                disabled={!liveDetail}
                onChange={(event) => update({ size: Number(event.target.value) })}
              >
                <option value="20">20 条</option>
                <option value="50">50 条</option>
              </select>
            </label>
            <Pager
              label="优化过程记录"
              page={data ? data.page.number : q.page}
              pages={data ? data.page.pages : undefined}
              disabled={!liveDetail}
              onPage={(page) => update({ page }, true)}
            />
          </div>
        </div>
        <details className="rd-process-catalog" ref={catalogRef}>
          <summary>全部候选的来源定位{data ? ' · ' + data.candidates.length + ' 项' : ''}</summary>
          {data ? (
            <CandidateTable
              data={data}
              overview={overview}
              anchorRef={data.candidate.candidate_ref}
              locked={!liveDetail}
              onAnchor={(candidateRef) => update({ process_candidate_ref: candidateRef })}
            />
          ) : (
            <p className="rc-muted">{statusText}</p>
          )}
        </details>
        <Stages values={data ? data.stages : null} />
        <Source data={data} />
      </details>
    </section>
  );
}
const RunDecisionProcess = { Pane, CandidateTable, Coverage, Summary, Records, Stages, Source, Scope, Score, Primary };
export { RunDecisionProcess, Pane, CandidateTable, Coverage, Summary, Records, Stages, Source, Scope, Score, Primary };
export default RunDecisionProcess;
