import React from './shared/runtime/react.js';
import C from './RunCandidateControls.jsx';
import { Pager, Button } from './ResourceControls.jsx';
import M from './RunCandidateModel.js';
import T from './WorkbenchTerms.js';
import RunDecisionRecommendation from './RunDecisionRecommendation.jsx';
import { Reasons } from './RunReasons.jsx';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import RunDecisionAPI from './RunDecisionAPI.js';
import { useQuery } from './shared/session/query.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';

const queryKeys = ['completion_filter', 'sort', 'order', 'page', 'size', 'snapshot_ref'];
const filters = [
  ['all', '全部批次'],
  ['complete', '工序已排齐'],
  ['closed_out', '已结案退出'],
  ['unfinished', '工序未排齐'],
  ['ordinary', '其他未排齐'],
  ['deferred', '仅因缺料未排齐'],
  ['unknown', '工序安排待确认'],
];
const countText = (value) => (value === null ? '未记录' : M.number(value));
const hasRemaining = (work) => work.operation_count > 0;

function Remaining({ work, definitions, label }) {
  if (!hasRemaining(work)) return null;
  return (
    <details className="rd-completion-demand">
      <summary>未安排工序需求 · {countText(work.operation_count)} 道</summary>
      <RunDecisionRecommendation.RemainingMetrics
        work={work}
        definitions={definitions}
        label={label + '剩余准备与加工需求'}
        className="rd-completion-demand-table"
        completion
      />
    </details>
  );
}
function Issues({ row, definitions }) {
  return (
    <details className="rd-completion-issues">
      <summary>{row.issues.length ? '批次资料说明 · ' + row.issues.length + ' 项' : '批次工序数量明细'}</summary>
      <dl>
        {[
          ['scheduled_operation_count', '已排工序'],
          ['unplanned_operation_count', '其他未安排工序'],
          ['deferred_operation_count', '缺料未安排工序'],
        ].map(([key, label]) => (
          <div key={key}>
            <dt>{label}</dt>
            <dd>{countText(row[key])} 道</dd>
          </div>
        ))}
        <div>
          <dt>剩余工序</dt>
          <dd>{countText(row.remaining_work.operation_count)} 道</dd>
        </div>
      </dl>
      {row.issues.length > 0 && (
        <ul>
          {row.issues.map((code, index) => (
            <li key={code + ':' + index}>{T.delivery_issue(code)}</li>
          ))}
        </ul>
      )}
      {!hasRemaining(row.remaining_work) && (
        <RunDecisionRecommendation.RemainingMetrics
          work={row.remaining_work}
          definitions={definitions}
          label={row.batch_label + '剩余准备与加工需求'}
          className="rd-completion-demand-table"
          completion
        />
      )}
    </details>
  );
}
// onSupport 为空：明细是过渡展示值，依据链接保留位置但不可点。
function Support({ data, work, drill, batchRef, label, onSupport }) {
  return hasRemaining(work) && drill ? (
    <Button
      icon="chevron-right"
      className="btn link"
      aria-label={label}
      disabled={!onSupport}
      onClick={() =>
        onSupport({
          kind: 'preparation',
          label,
          ref: batchRef || null,
          candidate_ref: data.candidate.candidate_ref,
          drill,
        })
      }
    >
      {label}
    </Button>
  ) : null;
}
function Summary({ data, definitions, onSupport }) {
  const summary = data.summary,
    text = T.completion_summary(summary);
  return (
    <div
      className="rd-completion-summary"
      aria-label="所选方案全部批次的工序安排摘要"
      data-completion-source-available={data.source.available}
    >
      {text && <p>{text}</p>}
      <div className="rc-tools">
        <Remaining work={summary.remaining_work} definitions={definitions} label="所选方案全部未安排工序" />
        <Support
          data={data}
          work={summary.remaining_work}
          drill={summary.drill}
          label="查看未安排工序"
          onSupport={onSupport}
        />
        <details className="rd-completion-issues">
          <summary>批次数量明细</summary>
          <dl>
            {[
              ['complete_batch_count', '工序已排齐', '批'],
              ['closed_out_batch_count', '已结案退出', '批'],
              ['incomplete_batch_count', '工序未排齐', '批'],
              ['ordinary_incomplete_batch_count', '其他未排齐', '批'],
              ['deferred_batch_count', '仅因缺料未排齐', '批'],
              ['unknown_batch_count', '工序安排待确认', '批'],
              ['unplanned_operation_count', '其他未安排工序', '道'],
              ['deferred_operation_count', '缺料未安排工序', '道'],
            ].map(([key, label, unit]) => (
              <div key={key}>
                <dt>{label}</dt>
                <dd>
                  {countText(summary[key])} {unit}
                </dd>
              </div>
            ))}
          </dl>
          {!hasRemaining(summary.remaining_work) && (
            <RunDecisionRecommendation.RemainingMetrics
              work={summary.remaining_work}
              definitions={definitions}
              label="所选方案全部未安排工序的剩余准备与加工需求"
              className="rd-completion-demand-table"
              completion
            />
          )}
        </details>
      </div>
    </div>
  );
}
function Table({ data, definitions, onSupport }) {
  return (
    <div
      className="rc-table wb-table-frame rd-completion-frame"
      data-sticky-head
      data-sticky-actions
      data-wb-scroll-key="decision-completion-batches"
    >
      <table className="wb-table rd-completion-table" aria-label="候选方案逐批工序安排">
        <caption className="wb-visually-hidden">所选方案选中批次的工序安排与未安排工序需求</caption>
        <thead>
          <tr>
            <th scope="col" className="wb-col-key">
              批次 / 零件
            </th>
            <th scope="col">工序安排状态</th>
            <th scope="col">工序数量</th>
            <th scope="col">未安排准备与加工</th>
            <th scope="col" className="wb-col-actions">
              查看明细
            </th>
          </tr>
        </thead>
        <tbody>
          {data.items.map((row) => {
            const closedOut = row.delivery_source === 'closed_out_actual',
              actual = T.is_actual_delivery(row);
            return (
              <tr key={row.batch_ref} data-completion-batch={row.batch_ref}>
                <td className="wb-col-key">
                  <strong>{row.batch_label}</strong>
                  <small>
                    {row.part_no} · {row.part_label || '零件名称未填写'}
                  </small>
                  <small>数量 {countText(row.quantity)} 件</small>
                  <WorkbenchReference value={row.batch_ref} />
                </td>
                <td>
                  <strong>{T.delivery_completion_label(row)}</strong>
                  <Issues row={row} definitions={definitions} />
                </td>
                <td>
                  {closedOut ? (
                    <span>本次不排（已完工退出）</span>
                  ) : actual ? (
                    <span>已排 {countText(row.scheduled_operation_count)} 道（已完工固定）</span>
                  ) : (
                    <>
                      <span>已排 {countText(row.scheduled_operation_count)} 道</span>
                      {row.unplanned_operation_count !== 0 && (
                        <small>其他未安排 {countText(row.unplanned_operation_count)} 道</small>
                      )}
                      {row.deferred_operation_count !== 0 && (
                        <small>缺料未安排 {countText(row.deferred_operation_count)} 道</small>
                      )}
                    </>
                  )}
                </td>
                <td>
                  <Remaining work={row.remaining_work} definitions={definitions} label={row.batch_label} />
                </td>
                <td className="wb-col-actions">
                  <Support
                    data={data}
                    work={row.remaining_work}
                    drill={row.remaining_drill}
                    batchRef={row.batch_ref}
                    label="查看未安排工序"
                    onSupport={onSupport}
                  />
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
// stale：result 是方案对比页读取进行中的过渡展示值（见 RunDecisionComparison.Workspace）。
function Pane({ result, stale, query, onQuery, onSupport, enabled }) {
  const overview = result.data,
    scope = overview.scope,
    runRef = overview.run.run_ref;
  const shared = {
    comparison_mode: scope.comparison_mode,
    resource_view: scope.resource_view,
    selected_candidate_ref: scope.selected_candidate_ref,
    range_start: scope.range_start,
    range_end: scope.range_end,
    ...(scope.comparison_mode === 'candidates' ? { reference_candidate_ref: scope.reference.candidate_ref } : {}),
  };
  const stored = Object.fromEntries(Object.entries(query).filter(([key]) => queryKeys.includes(key)));
  const q = RunDecisionAPI.completionScope(runRef, { ...stored, ...shared }),
    key = JSON.stringify(q);
  const { unlockSidebar } = WorkbenchPageContext.usePageLocate();
  const read = useQuery(
    (signal) => RunDecisionAPI.completionBatches(runRef, q, signal),
    [runRef, key, result.meta.snapshot_ref],
    { enabled: enabled && !stale, keep: runRef + ':completion:' + q.selected_candidate_ref },
  );
  // detail 是展示值：本面板换筛选的读取进行中继续显示上一次结果。依据跳转、翻页和续票只认 liveDetail——
  // 方案对比页在过渡展示（stale）或本面板读取进行中（read.result 为 null）时都是 null。筛选、顺序与刷新在过渡展示期间同样锁住。
  const detail = read.shown,
    data = detail && detail.data,
    liveDetail = stale ? null : read.result,
    support = liveDetail ? onSupport : null;
  function apply(change, paging = false) {
    const next = { ...q, ...change, page: paging ? change.page : 1 };
    delete next.snapshot_ref;
    if (paging && liveDetail) next.snapshot_ref = liveDetail.meta.snapshot_ref;
    onQuery(Object.fromEntries(Object.entries(next).filter(([name]) => queryKeys.includes(name))));
  }
  // 用户改工序安排筛选、批次顺序、翻页或每页条数：明细条件随方案对比页进侧栏记忆，解开侧栏锁；刷新只回第 1 页重读，不解锁。
  function update(change, paging = false) {
    unlockSidebar();
    apply(change, paging);
  }
  function reload() {
    apply({});
    read.reload();
  }
  if (!enabled) return null;
  return (
    <section
      className="rd-completion"
      aria-label="候选方案批次工序安排"
      data-completion-anchor={q.selected_candidate_ref}
    >
      <div className="rd-detail-filters">
        <label>
          工序安排
          <select
            aria-label="批次工序安排筛选"
            value={q.completion_filter}
            disabled={stale || read.loading}
            onChange={(event) => update({ completion_filter: event.target.value })}
          >
            {filters.map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </label>
        <label>
          批次顺序
          <select
            aria-label="工序安排批次顺序"
            value={q.order}
            disabled={stale || read.loading}
            onChange={(event) => update({ order: event.target.value })}
          >
            <option value="asc">编号升序</option>
            <option value="desc">编号降序</option>
          </select>
        </label>
        <div className="rc-tools rd-detail-actions">
          <Button icon="refresh-cw" aria-label="刷新批次工序安排" disabled={stale || read.loading} onClick={reload} />
        </div>
      </div>
      <C.ErrorBox error={read.error} />
      {read.loading && (
        <p className="rc-muted" role="status">
          正在读取所选方案的批次工序安排。
        </p>
      )}
      {data && (
        <>
          <Summary data={data} definitions={overview.metric_definitions} onSupport={support} />
          <Reasons rows={detail.warnings} />
          <p className="rc-muted rd-impact-basis">本表统计排进计划的工序；现场完工进度见现场记录。</p>
          {data.items.length ? (
            <Table data={data} definitions={overview.metric_definitions} onSupport={support} />
          ) : (
            <div className="rc-empty">
              <p>{data.page.total > 0 ? '当前页没有批次。' : '所选方案没有符合筛选的批次。'}</p>
              <Button
                disabled={!liveDetail}
                onClick={() => (data.page.total > 0 ? update({ page: 1 }, true) : update({ completion_filter: 'all' }))}
              >
                {data.page.total > 0 ? '返回第 1 页' : '清除筛选'}
              </Button>
            </div>
          )}
          <div className="rc-heading rd-detail-pages">
            <span className="rc-muted">
              当前类别 {data.page.total} 批 · 本页 {data.items.length} 批
            </span>
            <div className="rc-tools">
              <label>
                每页
                <select
                  aria-label="工序安排批次每页条数"
                  value={q.size}
                  disabled={!liveDetail}
                  onChange={(event) => update({ size: Number(event.target.value) })}
                >
                  <option value="20">20 批</option>
                  <option value="50">50 批</option>
                </select>
              </label>
              <Pager
                label="工序安排批次"
                page={data.page.number}
                pages={data.page.pages}
                disabled={!liveDetail}
                onPage={(page) => update({ page }, true)}
              />
            </div>
          </div>
        </>
      )}
    </section>
  );
}
const RunDecisionCompletion = { Pane };
export { RunDecisionCompletion, Pane };
export default RunDecisionCompletion;
