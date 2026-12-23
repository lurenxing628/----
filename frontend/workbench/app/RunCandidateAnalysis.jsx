import React from './shared/runtime/react.js';
import { Pager, Button } from './ResourceControls.jsx';
import M from './RunCandidateModel.js';
import T from './WorkbenchTerms.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import {
  DelayDiagnosisSummary,
  DelayDiagnosisPanel,
  DELAY_DIAGNOSIS_SECTION_LABELS,
} from './WorkbenchDelayDiagnosis.jsx';

const labels = {
  overdue_count: T.overdue_count,
  total_tardiness_hours: T.total_tardiness_hours + '（小时）',
  changed_operation_count: '调整工序',
  machine_change_count: '换设备数',
};
function Value({ metric }) {
  return (
    <>
      {metric.state === 'not_applicable' ? '不适用' : metric.value === null ? '未知' : M.number(metric.value)}
      {metric.value === null && metric.state !== 'not_applicable' && (
        <small>
          已知小计 {M.number(metric.known_subtotal)} · 待确认 {metric.unknown_count} / {metric.total_count}
        </small>
      )}
      {metric.reason && (
        <details>
          <summary>依据不足</summary>
          <small>{metric.reason.message}</small>
        </details>
      )}
    </>
  );
}
// 全方案交付差值：没有原安排写“无原安排”；两侧都不适用写“不适用”；有差值写数；比较范围不同固定保留状态主词“比较范围不同”（有原因时拼接原因）；其余待确认。
function rangeDelta(data, delta) {
  if (!data.baseline.available) return '无原安排';
  if (delta.state === 'not_applicable') return '不适用';
  if (delta.value !== null) return M.signedChange(delta.value);
  if (delta.state === 'different_coverage') return T.different_coverage_text(delta.reason);
  return '交付待确认';
}
function Overview({ data }) {
  const hasActual =
    T.has_actual_delivery(data.metrics.overdue_count) || T.has_actual_delivery(data.before_metrics.overdue_count);
  const metricLabels = { ...labels, overdue_count: T.overdue_label(hasActual) };
  return (
    <section aria-label="全方案交付与变化" data-candidate-analysis={data.candidate_ref}>
      <div className="rc-heading">
        <h3>全方案交付与变化</h3>
        <span className="rc-muted">
          {data.batch_count} 批 · {data.operations.operation_count} 道工序
        </span>
      </div>
      <dl className="rc-meta" data-analysis-metrics>
        {Object.keys(metricLabels).map((key) => (
          <div key={key} data-analysis-metric={key}>
            <dt>{metricLabels[key]}</dt>
            <dd>
              <Value metric={data.metrics[key]} />
            </dd>
          </div>
        ))}
      </dl>
      <div className="rc-scope" aria-label="候选变化与取舍">
        {Object.entries(data.delivery_metric_deltas).map(([key, delta]) => (
          <span key={key}>
            {metricLabels[key]}变化：{rangeDelta(data, delta)}
          </span>
        ))}
      </div>
      {!data.baseline.comparison_available && <p className="rc-notice">{data.baseline.reason.message}</p>}
      <details className="rc-reasons">
        <summary>交期数据范围</summary>
        <div>全方案候选：{T.delivery_coverage(data.metrics.overdue_count)}</div>
        <div>排产时的正式计划：{T.delivery_coverage(data.before_metrics.overdue_count)}</div>
        <div>变化为候选方案减排产时的正式计划。</div>
      </details>
    </section>
  );
}
function Finish({ row }) {
  const actual = T.is_actual_delivery(row);
  const status = T.delivery_completion_label(row);
  const missing = actual
    ? ''
    : T.missing_arrangements(row.ordinary_unscheduled_operation_count, row.deferred_operation_count);
  return (
    <>
      {row.planned_finish ? (
        <time title={M.timeLabel(row.planned_finish)}>{WorkbenchFormat.dateTime(row.planned_finish)}</time>
      ) : (
        status
      )}
      {actual && row.planned_finish && <small>报工确认完工</small>}
      {row.planned_finish && <small>{status}</small>}
      {missing && <small>{missing}</small>}
      {!actual && !row.planned_finish && row.partial_planned_finish && (
        <small title={M.timeLabel(row.partial_planned_finish)}>
          {T.arrangement_labels.partial_finish}：{WorkbenchFormat.dateTime(row.partial_planned_finish)}
        </small>
      )}
    </>
  );
}
// busy：交付对照是候选或完整依据读取进行中保留的上一次展示值，本表翻页照常，「批次甘特」与「定位末端工序」保留位置但不可点。
function Batches({ data, onBatch, onLast, busy, onDiagnosisTarget }) {
  const [page, setPage] = React.useState(1),
    pages = Math.max(1, Math.ceil(data.batches.length / 20)),
    current = Math.min(page, pages);
  const beforeActual = T.has_actual_delivery(data.before_metrics.overdue_count),
    afterActual = T.has_actual_delivery(data.metrics.overdue_count);
  return (
    <section aria-label="候选批次交付对照">
      <div className="rc-heading">
        <h3>批次交付对照</h3>
        <span className="rc-muted">全方案排产批次</span>
      </div>
      <div className="rc-table wb-table-frame" data-sticky-head aria-busy={busy || undefined}>
        <table className="wb-table" aria-label="候选批次交付对照">
          <caption className="wb-visually-hidden">候选批次交付对照</caption>
          <thead>
            <tr>
              {[
                '批次 / 零件',
                '交期',
                '原正式计划' + T.finish_label(beforeActual),
                '候选' + T.finish_label(afterActual),
                '超期变化（小时）',
                '甘特定位',
                DELAY_DIAGNOSIS_SECTION_LABELS.title,
              ].map((label) => (
                <th scope="col" key={label}>
                  {label}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {data.batches.slice((current - 1) * 20, current * 20).map((row) => (
              <tr key={row.batch_ref} data-analysis-batch={row.batch_ref}>
                <td>
                  {row.batch_id}
                  <small>{row.part_label || '名称未填写'}</small>
                </td>
                <td>{T.due_date(row.after.due_date, row.after.due_state, row.after.due_issue)}</td>
                <td>{data.baseline.available ? <Finish row={row.before} /> : T.arrangement_states.unavailable}</td>
                <td>
                  <Finish row={row.after} />
                </td>
                <td>
                  {row.after.due_state === 'unspecified'
                    ? '不适用'
                    : T.batch_delta_text(
                        row.delay_delta_hours,
                        {
                          baselineAvailable: data.baseline.available,
                          comparable: row.delivery_comparable,
                          dueMissing: row.after.due_issue === 'due_date_missing',
                        },
                        '交付待确认',
                        M.signedChange,
                      )}
                </td>
                <td>
                  <Button
                    icon="chart-gantt"
                    disabled={busy}
                    aria-label={'查看批次甘特 ' + row.batch_id}
                    onClick={() => onBatch(row)}
                  >
                    批次甘特
                  </Button>
                  {row.after.last_operations.map((task) => (
                    <Button
                      key={task.row_ref}
                      data-wb-print-value
                      icon="search"
                      className="mini"
                      disabled={busy}
                      aria-label={
                        '定位末端工序 ' +
                        row.batch_id +
                        ' ' +
                        task.sequence +
                        (task.piece_id ? ' ' + task.piece_id : '')
                      }
                      onClick={() => onLast(task)}
                    >
                      {M.number(task.sequence)} {task.process_label}
                      {task.piece_id && ' · ' + task.piece_id}
                    </Button>
                  ))}
                </td>
                <td>
                  {row.after.delay_diagnosis ? (
                    <div className="wb-delay-diag-cell">
                      <DelayDiagnosisSummary diagnosis={row.after.delay_diagnosis} />
                      <details className="wb-delay-diag-expand">
                        <summary>{DELAY_DIAGNOSIS_SECTION_LABELS.title}</summary>
                        <DelayDiagnosisPanel
                          diagnosis={row.after.delay_diagnosis}
                          onNavigateTarget={onDiagnosisTarget}
                          disabled={busy || !onDiagnosisTarget}
                        />
                      </details>
                    </div>
                  ) : (
                    '—'
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <Pager page={current} pages={pages} onPage={setPage} label="批次交付对照" />
    </section>
  );
}
// busy：记录是读取进行中保留的上一次展示值，“打开原计划”保留位置但不可点。
function History({ data, onPlan, busy }) {
  const [page, setPage] = React.useState(1),
    pages = Math.max(1, Math.ceil(data.items.length / 20)),
    current = Math.min(page, pages);
  return (
    <section aria-label="候选采用记录">
      <h3>采用记录 · {data.total}</h3>
      {!data.total ? (
        <p className="rc-muted" role="status">
          这个候选方案还没有采用记录。
        </p>
      ) : (
        <div className="rc-table wb-table-frame" data-sticky-head aria-busy={busy || undefined}>
          <table className="wb-table" aria-label="候选采用记录">
            <caption className="wb-visually-hidden">候选采用记录</caption>
            <thead>
              <tr>
                {['原正式计划', '采用时间', '经办人 / 记录人', '原因', '结果编号', '操作'].map((label) => (
                  <th scope="col" key={label}>
                    {label}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {data.items.slice((current - 1) * 20, current * 20).map((row) => (
                <tr key={row.receipt_ref} data-adoption-receipt={row.receipt_ref}>
                  <td>
                    {row.official_plan.label}
                    <small>{row.row_count} 道安排</small>
                  </td>
                  <td title={M.timeLabel(row.adoption.adopted_at)}>
                    {WorkbenchFormat.dateTime(row.adoption.adopted_at)}
                    <small title={WorkbenchFormat.instant(row.committed_at_utc, { seconds: true })}>
                      结果保存时间：{WorkbenchFormat.instant(row.committed_at_utc)}
                    </small>
                  </td>
                  <td>
                    {row.adoption.declared_operator}
                    <small>{row.adoption.application_operator}</small>
                  </td>
                  <td>{row.adoption.reason}</td>
                  <td>
                    <WorkbenchReference value={row.receipt_ref} label="结果编号" />
                  </td>
                  <td>
                    <Button
                      icon="chart-gantt"
                      disabled={busy}
                      aria-label={'打开原采用计划 v' + row.official_plan.version}
                      onClick={() => onPlan(row.official_plan)}
                    >
                      打开原计划
                    </Button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <Pager page={current} pages={pages} onPage={setPage} label="候选采用记录" />
    </section>
  );
}
const RunCandidateAnalysis = { Overview, Batches, History };
export { RunCandidateAnalysis, Overview, Batches, History };
export default RunCandidateAnalysis;
