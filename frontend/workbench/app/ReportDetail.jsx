import { ReportHistory } from './ReportEvidence.jsx';
import React from './shared/runtime/react.js';
import { Page } from './ReportControls.jsx';
import { useQuery } from './shared/session/query.js';
import { text, time, CellText } from './ReportTable.jsx';
import ReportAPI from './ReportAPI.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchFormat, { currentReportValue } from './WorkbenchFormat.js';
import WorkbenchDetailPanel from './WorkbenchDetailPanel.jsx';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import { Button, ErrorBox, EmptyState } from './ResourceControls.jsx';

const hoursText = (value) => WorkbenchFormat.hours(value, { exact: true });

function Record({ record, disabled, onLocate }) {
  const history = record.correction_history;
  const { first, latest, correctionCount } = WorkbenchFormat.reportHistorySummary(history);
  const hoursApplicable = record.processing_hours_applicable;
  const range = WorkbenchFormat.rangeParts(record.actual_start, record.actual_end);
  return (
    <article className="rw-record">
      <header>
        <strong>
          {record.record_kind_label} · {record.report_no}
        </strong>
        <Button icon="locate" aria-label={'定位实际甘特 ' + record.report_no} disabled={disabled} onClick={onLocate}>
          定位
        </Button>
      </header>
      <div title={range.title}>
        {currentReportValue(record.actual_start, () => range.startText)} 至{' '}
        {currentReportValue(record.actual_end, () => range.endText)}
      </div>
      <div>
        本次完成 {currentReportValue(record.completed_quantity)} · 有效工时{' '}
        {hoursApplicable === false ? '不适用' : currentReportValue(record.effective_processing_hours, hoursText)}
      </div>
      <div>设备：{record.machine_label}</div>
      <div>人员：{record.operator_label}</div>
      <div className="rw-record-remark">
        备注：
        <CellText value={currentReportValue(record.remark)} label="备注" />
      </div>
      <details className="rw-limitations rw-record-evidence">
        <summary>登记记录（补齐及更正 {correctionCount} 次）</summary>
        <p>
          登记时间：{time(first.recorded_at)}；报工来源：{WorkbenchTerms.report_sources[record.source]}；首次记录人：
          {text(first.local_operator)}；首次经办人：{currentReportValue(first.declared_operator)}
          {correctionCount > 0 &&
            '；最近修改时间：' +
              time(latest.recorded_at) +
              '；最近记录人：' +
              text(latest.local_operator) +
              '；最近经办人：' +
              currentReportValue(latest.declared_operator)}
        </p>
        <ReportHistory history={history} hoursApplicable={hoursApplicable} />
      </details>
    </article>
  );
}

// input 是父报表正在显示的那次结果（父查询的 shown）的范围、专题、截至时间与版本戳：父报表重读期间条件不变就不重读；
// 父报表读回新版本戳或新截至时间后按新输入重读，同一道工序的上一次结果（keep）照常显示到新结果读回。
// busy 是父报表的在途状态：父报表或本详情读取进行中、还没有当前结果时，详情翻页、定位与跳转一律锁住。
// view 是记进页面状态的详情分页：用户翻页、改条数同步解开本条目的侧栏锁；记录变少时就地收回页码只改页面状态，不算用户操作。
export default function ReportDetail({
  operationRef,
  detailKey,
  input,
  busy,
  onClose,
  onOutOfScope,
  onOpenOperation,
  view,
  onView,
  triggerRef,
  autoFocus = false,
  onFocused,
}) {
  const { unlockSidebar } = WorkbenchPageContext.usePageLocate();
  const request = useQuery(
    (signal) => ReportAPI.detail(operationRef, input, signal),
    [operationRef, JSON.stringify(input)],
    { keep: operationRef },
  );
  React.useEffect(() => {
    if (busy || request.loading || !request.error || request.error.code !== 'entity_not_found') return;
    if (onOutOfScope) onOutOfScope(request.error.message);
  }, [busy, request.loading, request.error, onOutOfScope]);
  const detail = request.shown && request.shown.data.detail;
  const { page, size } = view;
  const row = detail && detail.operation,
    disabled = busy || !request.result;
  const actions = (
    <>
      <Button icon="arrow-right" disabled={disabled} onClick={() => onOpenOperation(operationRef, row, 'field')}>
        查看现场记录
      </Button>
      <Button icon="chart-gantt" disabled={disabled} onClick={() => onOpenOperation(operationRef, row, 'fieldgantt')}>
        查看现场实际甘特
      </Button>
    </>
  );
  const pages = detail ? Math.max(1, Math.ceil(detail.records.length / size)) : 1,
    currentPage = Math.min(page, pages);
  React.useEffect(() => {
    if (detail && currentPage !== page) onView({ page: currentPage, size });
  }, [detail, currentPage, page, size]);
  const records = React.useMemo(
    () => (detail ? detail.records.slice((currentPage - 1) * size, currentPage * size) : []),
    [detail, currentPage, size],
  );
  return (
    <WorkbenchDetailPanel
      className="rw-detail"
      detailKey={detailKey}
      title={row ? row.batch_label + ' · ' + row.operation_label : '工序详情'}
      subtitle="工序报表详情"
      actions={actions}
      onClose={onClose}
      triggerRef={triggerRef}
      autoFocus={autoFocus}
      onFocused={onFocused}
    >
      <ErrorBox error={request.error} />
      {request.loading && <EmptyState kind="loading" title="正在读取工序记录" />}
      {row && (
        <>
          <dl className="rw-detail-facts">
            <div>
              <dt>整道完成</dt>
              <dd>{row.execution_label}</dd>
            </div>
            <div>
              <dt>已确认完工时间</dt>
              <dd>{time(row.confirmed_finish)}</dd>
            </div>
            <div>
              <dt>已知累计数量</dt>
              <dd>
                {text(row.known_completed_quantity)}；数量未知 {row.unknown_record_count} 条
              </dd>
            </div>
            <div>
              <dt>有效工时</dt>
              <dd>
                {row.processing_hours_applicable === false ? (
                  '不适用'
                ) : row.unknown_hour_events > 0 ? (
                  <>
                    {hoursText(row.effective_processing_hours)}（已知小计{' '}
                    {hoursText(row.known_effective_processing_hours)}，待补 {row.unknown_hour_events} 条）
                  </>
                ) : (
                  hoursText(row.effective_processing_hours)
                )}
              </dd>
            </div>
          </dl>
          <p>
            逐次报工 {row.production_report_count} 条。剩余数量：{text(row.remaining_quantity)}。
            {row.operation_hours_context &&
              ' 当前仅展示所选实际资源报工（整道共 ' +
                row.operation_hours_context.report_count +
                ' 条，整道工时 ' +
                (row.operation_hours_context.unknown_hour_events > 0
                  ? '已知小计 ' +
                    hoursText(row.operation_hours_context.known_effective_processing_hours) +
                    '，待补 ' +
                    row.operation_hours_context.unknown_hour_events +
                    ' 条'
                  : hoursText(row.operation_hours_context.effective_processing_hours)) +
                '）。'}
          </p>
          {row.data_gaps.length > 0 && <p>{row.data_gaps.join(' ')}</p>}
          {!records.length && <EmptyState title="这道工序暂无报工记录" />}
          {records.map((record) => (
            <Record
              key={record.report_ref}
              record={record}
              disabled={disabled}
              onLocate={() => onOpenOperation(operationRef, row, 'fieldgantt', record.report_ref)}
            />
          ))}
          {detail.records.length > 10 && (
            <div className="rw-detail-pager">
              <Page
                page={{ number: currentPage, size, total: detail.records.length, pages }}
                busy={disabled}
                onChange={(patch) => {
                  unlockSidebar();
                  onView({ page: patch.page, size: patch.size || size });
                }}
              />
            </div>
          )}
        </>
      )}
    </WorkbenchDetailPanel>
  );
}
