import React from './shared/runtime/react.js';
import WorkbenchFormat, { currentReportValue } from './WorkbenchFormat.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';

const noFeedback = (summary) => !!summary && summary.production_reports === 0;

function actualValue(value, empty, missing = '未知') {
  if (value === null || value === undefined)
    return empty ? (
      <span className="rw-no-feedback-value" aria-label="暂无现场数据">
        —
      </span>
    ) : (
      missing
    );
  return String(value);
}

function NoFeedback({ summary }) {
  return noFeedback(summary) ? (
    <p className="rw-no-feedback" role="status">
      当前范围暂无报工记录。
    </p>
  ) : null;
}

const reportFields = [
  ['actual_start', '实际开工'],
  ['actual_end', '本次完工'],
  ['completed_quantity', '本次完成数量'],
  ['effective_processing_hours', '有效工时（小时）'],
  ['remark', '备注'],
];

function ReportHistory({ history, hoursApplicable }) {
  return (
    <>
      {history.map((revision, index) => {
        const cover = WorkbenchFormat.reportTemporaryCoverTransition(history, index, { applicable: hoursApplicable });
        return (
          <details key={revision.revision_ref} className="rw-revision">
            <summary>
              {WorkbenchTerms.report_actions[revision.action]} ·{' '}
              {WorkbenchFormat.dateTime(revision.recorded_at, { seconds: true })}
            </summary>
            <p>
              更正原因：{revision.reason || '无'}；记录人：{revision.local_operator}；经办人：
              {currentReportValue(revision.declared_operator)}
            </p>
            <dl aria-label="报工更正前后的值">
              {reportFields.map(([key, label]) => (
                <div key={key}>
                  <dt>{label}</dt>
                  <dd>
                    更正前：
                    {revision.before === null
                      ? '新增，无原值'
                      : WorkbenchFormat.reportRevisionValue(key, revision.before[key], { hoursApplicable })}
                  </dd>
                  <dd>更正后：{WorkbenchFormat.reportRevisionValue(key, revision.after[key], { hoursApplicable })}</dd>
                </div>
              ))}
              <div>
                <dt>临时顶班</dt>
                <dd>更正前：{cover.before}</dd>
                <dd>更正后：{cover.after}</dd>
              </div>
            </dl>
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
    </>
  );
}

export { NoFeedback, noFeedback, actualValue, reportFields, ReportHistory };
