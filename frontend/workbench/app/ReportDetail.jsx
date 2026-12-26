import React from './shared/runtime/react.js';
import { Button, ErrorBox, Page } from './ReportControls.jsx';
import { useQuery } from './shared/session/query.js';
import { text, time, hoursText, Table, Grid } from './ReportTable.jsx';
import ReportAPI from './ReportAPI.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchFormat, { currentReportValue } from './WorkbenchFormat.js';
import WorkbenchDetailPanel from './WorkbenchDetailPanel.jsx';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import { EmptyState } from './ResourceControls.jsx';

const fields = [
  ['actual_start', '实际开工'],
  ['actual_end', '本次完工'],
  ['completed_quantity', '本次完成数量'],
  ['effective_processing_hours', '有效工时（小时）'],
  ['remark', '备注'],
];
const revisionColumns = [
  { key: 'label', title: '项目', min: 'name' },
  { key: 'before', title: '更正前', min: 'name' },
  { key: 'after', title: '更正后', min: 'name' },
];

function Evidence({ record }) {
  const history = record.correction_history;
  const { first, latest, correctionCount } = WorkbenchFormat.reportHistorySummary(history);
  const hoursApplicable = record.processing_hours_applicable;
  return (
    <details className="rw-limitations rw-record-evidence">
      <summary>
        {record.record_kind_label} · {record.report_no} · {time(record.event_time, '未知')}
      </summary>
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
      <h4>逐次报工更正记录（补齐及更正 {correctionCount} 次）</h4>
      {history.map((revision, index) => {
        const cover = WorkbenchFormat.reportTemporaryCoverTransition(history, index, {
          applicable: hoursApplicable,
        });
        return (
          <details key={revision.revision_ref}>
            <summary>
              {WorkbenchTerms.report_actions[revision.action]} · {time(revision.recorded_at)}
            </summary>
            <p>
              原因：{revision.reason || '无'}；记录人：{text(revision.local_operator)}；经办人：
              {currentReportValue(revision.declared_operator)}
            </p>
            <Grid
              caption="报工更正前后的值"
              label="报工更正前后的值"
              rowKey={(row) => row.field}
              columns={revisionColumns}
              rows={[
                ...fields.map(([key, label]) => ({
                  field: key,
                  label,
                  before:
                    revision.before === null
                      ? '新增，无原值'
                      : WorkbenchFormat.reportRevisionValue(key, revision.before[key], { hoursApplicable }),
                  after: WorkbenchFormat.reportRevisionValue(key, revision.after[key], { hoursApplicable }),
                })),
                {
                  field: 'temporary_cover',
                  label: '临时顶班',
                  before: cover.before,
                  after: cover.after,
                },
              ]}
            />
            <WorkbenchReference
              entries={{
                版本编号: revision.revision_ref,
                结果编号: revision.receipt_ref,
                原设备编号: revision.before && revision.before.actual_machine_ref,
                新设备编号: revision.after.actual_machine_ref,
                原人员编号: revision.before && revision.before.actual_operator_ref,
                新人员编号: revision.after.actual_operator_ref,
              }}
            />
          </details>
        );
      })}
    </details>
  );
}

// input 是父报表正在显示的那次结果（父查询的 shown）的范围、专题与快照票：父报表重读期间票不变就不重读；
// 父报表读回新票后按新票重读，同一道工序的上一次结果（keep）照常显示到新结果读回。
// busy 是父报表的在途状态：父报表或本详情读取进行中、还没有当前结果时，详情翻页、定位与跳转一律锁住。
// view 是记进页面状态的详情分页：用户翻页、改条数同步解开本条目的侧栏锁；记录变少时就地收回页码只改页面状态，不算用户操作。
function Detail({ operationRef, input, busy, onClose, onOpenOperation, view, onView }) {
  const { unlockSidebar } = WorkbenchPageContext.usePageLocate();
  const request = useQuery(
    (signal) => ReportAPI.detail(operationRef, input, signal),
    [operationRef, JSON.stringify(input)],
    { keep: operationRef },
  );
  const detail = request.shown && request.shown.data.detail;
  const { page, size } = view;
  const row = detail && detail.operation,
    disabled = busy || !request.result;
  const actions = (
    <div className="rw-actions">
      <Button icon="arrow-right" disabled={disabled} onClick={() => onOpenOperation(operationRef, row, 'field')}>
        查看现场记录
      </Button>
      <Button icon="chart-gantt" disabled={disabled} onClick={() => onOpenOperation(operationRef, row, 'fieldgantt')}>
        查看现场实际甘特
      </Button>
    </div>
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
      detailKey={operationRef}
      title={row ? row.batch_label + ' · ' + row.operation_label : '工序详情'}
      subtitle="工序报表详情"
      actions={actions}
      onClose={onClose}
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
          <Table
            data={{ topic: 'records', rows: records }}
            title="逐次报工记录"
            busy={disabled}
            empty={{ title: '这道工序暂无报工记录', hint: '' }}
            onLocate={(record) => onOpenOperation(operationRef, row, 'fieldgantt', record.report_ref)}
          />
          {records.map((record) => (
            <Evidence key={record.record_kind + ':' + record.projection_index} record={record} />
          ))}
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
        </>
      )}
    </WorkbenchDetailPanel>
  );
}

const ReportDetail = Detail;

export { ReportDetail, Detail, Evidence };
export default ReportDetail;
