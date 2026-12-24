import React from './shared/runtime/react.js';
import { Button, ErrorBox, Page, text, hours, unitHours } from './CalibrationControls.jsx';
import WorkbenchFormat, { currentReportValue } from './WorkbenchFormat.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';
import { EmptyState } from './ResourceControls.jsx';
import WorkbenchDetailPanel from './WorkbenchDetailPanel.jsx';

const fields = [
  ['actual_start', '实际开工'],
  ['actual_end', '本次完工'],
  ['completed_quantity', '完成数量'],
  ['effective_processing_hours', '有效工时（小时）'],
  ['remark', '备注'],
];

function Refs({ rows }) {
  // 编号、版本号一律进折叠的「编号」区，正文只留人看得懂的内容。
  const visible = [],
    refs = {};
  for (const row of rows) {
    if (/(编号|版本)$/.test(row[0])) refs[row[0]] = row[1];
    else visible.push(row);
  }
  return (
    <>
      <dl className="ca-refs">
        {visible.map(([label, value]) => (
          <React.Fragment key={label}>
            <dt>{label}</dt>
            <dd>
              {['登记时间', '生成时间', '数据截至'].includes(label) && value
                ? WorkbenchFormat.dateTime(value, { seconds: true })
                : text(value)}
            </dd>
          </React.Fragment>
        ))}
      </dl>
      {!!Object.keys(refs).length && <WorkbenchReference entries={refs} />}
    </>
  );
}

function Report({ report }) {
  const hoursApplicable = report.processing_hours_applicable;
  return (
    <details>
      <summary>
        报工 · 结束 {currentReportValue(report.actual_end, WorkbenchFormat.dateTime)} · 数量{' '}
        {currentReportValue(report.completed_quantity)} · 工时{' '}
        {hoursApplicable === false ? '不适用' : currentReportValue(report.effective_processing_hours, hours)}
      </summary>
      <Refs
        rows={[
          ['报工单号', report.report_no],
          ['报工来源', WorkbenchTerms.report_sources[report.source]],
          ['记录编号', report.report_ref],
          ['记录人', report.local_operator],
          ['经办人', report.declared_operator],
          ['登记时间', report.recorded_at],
          ['原计划记录编号', report.recorded_against_plan_ref],
          ['原任务记录编号', report.recorded_against_task_ref],
          ['当前版本编号', report.revision_ref],
        ]}
      />
      <Refs
        rows={fields.map(([key, label]) => [
          label,
          key === 'effective_processing_hours' && hoursApplicable === false
            ? '不适用'
            : currentReportValue(report[key], (value) =>
                WorkbenchFormat.reportRevisionValue(key, value, { hoursApplicable }),
              ),
        ])}
      />
      <WorkbenchReference
        entries={{
          设备编号: report.actual_machine_ref,
          人员编号: report.actual_operator_ref,
        }}
      />
      <h4>登记与更正记录（{report.correction_history.length} 条）</h4>
      {report.correction_history.map((revision) => (
        <details key={revision.revision_ref}>
          <summary>
            {WorkbenchTerms.report_actions[revision.action]} · {WorkbenchFormat.dateTime(revision.recorded_at)}
          </summary>
          <Refs
            rows={[
              ['更正原因', revision.reason || '无'],
              ['记录人', revision.local_operator],
              ['经办人', revision.declared_operator],
              ['版本编号', revision.revision_ref],
              ['结果编号', revision.receipt_ref],
            ]}
          />
          <div className="ca-table-scroll wb-table-frame">
            <table className="ca-table" aria-label="更正前后值">
              <caption className="wb-visually-hidden">逐次报工更正前后的值</caption>
              <thead>
                <tr>
                  <th scope="col">项目</th>
                  <th scope="col">更正前</th>
                  <th scope="col">更正后</th>
                </tr>
              </thead>
              <tbody>
                {fields.map(([key, label]) => (
                  <tr key={key}>
                    <th scope="row">{label}</th>
                    <td>
                      {revision.before === null
                        ? '新增，无原值'
                        : WorkbenchFormat.reportRevisionValue(key, revision.before[key], { hoursApplicable })}
                    </td>
                    <td>{WorkbenchFormat.reportRevisionValue(key, revision.after[key], { hoursApplicable })}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <WorkbenchReference
            entries={{
              原设备编号: revision.before && revision.before.actual_machine_ref,
              新设备编号: revision.after.actual_machine_ref,
              原人员编号: revision.before && revision.before.actual_operator_ref,
              新人员编号: revision.after.actual_operator_ref,
            }}
          />
        </details>
      ))}
    </details>
  );
}

function Sample({ sample, opened, onOpen }) {
  const state = sample.selected ? '可用记录' : sample.template_operation_ref === null ? '未关联模板' : '已关联但剔除';
  return (
    <details
      className="ca-evidence ca-sample"
      open={opened}
      data-sample-ref={sample.sample_ref}
      onToggle={(event) => {
        if (event.target === event.currentTarget && event.currentTarget.open !== opened)
          onOpen(event.currentTarget.open ? sample.sample_ref : null);
      }}
    >
      <summary>
        {state} · {sample.batch_code} ·{' '}
        {sample.confirmed_finish ? WorkbenchFormat.dateTime(sample.confirmed_finish) : '完工时间未知'} · 已知数量{' '}
        {text(sample.completed_quantity)}
        {sample.unknown_record_count > 0 && ' · ' + sample.unknown_record_count + ' 条数量未知'} ·{' '}
        {sample.processing_hours_applicable === false
          ? '工时不适用'
          : hours(sample.effective_processing_hours, '工时未知')}
      </summary>
      {opened && (
        <>
          <Refs
            rows={[
              ['批次', sample.batch_code],
              ['工序单号', sample.operation_code],
              ['完工记录编号', sample.sample_ref],
              ['来源模板编号', sample.template_operation_ref],
              ['来源模板版本', sample.template_revision],
              ['来源记录编号', sample.lineage_evidence_ref],
              ['记录版本', sample.sample_revision],
            ]}
          />
          <p>
            单件工时：{sample.processing_hours_applicable === false ? '不适用' : unitHours(sample.unit_hours, '未知')}
            ；数量未知记录 {sample.unknown_record_count} 条。
          </p>
          <ul>
            {sample.exclusion_reasons.map((reason, index) => (
              <li key={reason.code + ':' + index}>{reason.message}</li>
            ))}
          </ul>
          <h4>逐次报工（{sample.reports.length} 条）</h4>
          {sample.reports.map((report) => (
            <Report key={report.report_ref} report={report} />
          ))}
          {!!sample.data_gaps.length && (
            <>
              <h4>资料待补</h4>
              <ul>
                {sample.data_gaps.map((gap, index) => (
                  <li key={index}>{gap.message}</li>
                ))}
              </ul>
            </>
          )}
        </>
      )}
    </details>
  );
}

function SampleGroup({ label, kind, samples, hasData, sampleRef, onSample, busy }) {
  const [paging, setPaging] = React.useState({ page: 1, size: 10 });
  // 重读期间沿用上次读到的条数，免得标题闪动；读取结束却没有数据（失败或清空）就不再显示过期的旧条数。
  const lastCountRef = React.useRef(null);
  if (hasData) lastCountRef.current = samples.length;
  else if (!busy) lastCountRef.current = null;
  const totalCount = lastCountRef.current;
  React.useEffect(() => {
    if (!samples.length) return;
    const index = samples.findIndex((sample) => sample.sample_ref === sampleRef);
    setPaging((old) => ({
      ...old,
      page:
        index >= 0
          ? Math.floor(index / old.size) + 1
          : Math.min(old.page, Math.max(1, Math.ceil(samples.length / old.size))),
    }));
  }, [samples, sampleRef]);
  return (
    <section className="ca-sample-group" aria-label={label} data-sample-group={kind}>
      <h4>
        {label}
        {totalCount !== null ? '（' + totalCount + '）' : ''}
      </h4>
      {!samples.length && (busy || hasData) && (
        <EmptyState kind={busy ? 'loading' : 'empty'} title={busy ? '正在加载...' : '暂无记录'} />
      )}
      {samples.slice((paging.page - 1) * paging.size, paging.page * paging.size).map((sample) => (
        <Sample key={sample.sample_ref} sample={sample} opened={sampleRef === sample.sample_ref} onOpen={onSample} />
      ))}
      {totalCount !== null && totalCount > 10 && (
        <Page
          label={label}
          disabled={busy || !hasData}
          page={{
            number: paging.page,
            size: paging.size,
            total: totalCount,
            pages: Math.ceil(totalCount / paging.size),
          }}
          onChange={(patch) => setPaging((old) => ({ ...old, ...patch }))}
        />
      )}
    </section>
  );
}

function Detail({ result, busy, error, selected, sampleRef, onSample, onClose, onRefresh, stale }) {
  const data = result && result.data,
    row = data && data.suggestion;
  const { groups, byRef } = React.useMemo(() => {
    if (!data)
      return {
        byRef: null,
        groups: [
          ['可用记录', 'selected', []],
          ['已关联但剔除', 'excluded', []],
          ['同零件未关联模板', 'unbound', []],
        ],
      };
    const byRef = new Map(data.samples.map((sample) => [sample.sample_ref, sample]));
    return {
      byRef,
      groups: [
        ['可用记录', 'selected', data.suggestion.sample_refs.map((ref) => byRef.get(ref))],
        [
          '已关联但剔除',
          'excluded',
          data.samples.filter((sample) => sample.template_operation_ref !== null && !sample.selected),
        ],
        ['同零件未关联模板', 'unbound', data.samples.filter((sample) => sample.template_operation_ref === null)],
      ],
    };
  }, [data]);
  return (
    <WorkbenchDetailPanel
      className="ca-detail"
      detailKey={selected}
      title={row ? row.part_no + ' · ' + row.sequence + ' ' + row.operation_label : '已选校准记录'}
      subtitle="校准详情"
      onClose={onClose}
    >
      {!row && (
        <Refs
          rows={[
            ['已选记录编号', selected],
            ['已选完工记录编号', sampleRef],
          ]}
        />
      )}
      <ErrorBox error={error} />
      {(error || stale) && (
        <Button icon="refresh-cw" onClick={onRefresh}>
          刷新所选记录
        </Button>
      )}
      {busy && <EmptyState kind="loading" title="正在读取完工记录来源" />}
      {row && (
        <>
          <dl className="ca-facts">
            <div>
              <dt>原定额</dt>
              <dd>{unitHours(row.old_unit_hours)}</dd>
            </div>
            <div>
              <dt>建议定额</dt>
              <dd>{unitHours(row.suggested_unit_hours, '暂无建议')}</dd>
            </div>
            <div>
              <dt>可用记录数</dt>
              <dd>
                {row.sample_count} 条
                {row.eligible_sample_count > row.sample_count ? '（合格共 ' + row.eligible_sample_count + ' 条）' : ''}
              </dd>
            </div>
            <div>
              <dt>核对记录总数</dt>
              <dd>{row.candidate_count} 条</dd>
            </div>
          </dl>
          {row.blocked_reasons.map((reason) => (
            <p className="ca-note" key={reason.code}>
              {reason.message}
            </p>
          ))}
        </>
      )}
      <details className="ca-evidence">
        <summary>定额记录与计算依据</summary>
        {row ? (
          <>
            <Refs
              rows={[
                ['模板工序编号', row.template_operation_ref],
                ['模板版本', row.template_revision],
                ['模板数据版本', row.template_snapshot],
                ['零件记录编号', row.part_ref],
                ['计算方法编号', row.method_version],
                ['生成时间', row.generated_at],
                ['数据截至', row.as_of],
                ['数据版本编号', row.snapshot_ref],
              ]}
            />
            <p>{data.method.rule_summary}</p>
            <ul>
              {row.exclusion_reasons.map((reason, index) => (
                <li key={reason.code + ':' + index}>
                  {reason.message}（{reason.count} 条记录）
                </li>
              ))}
            </ul>
          </>
        ) : null}
      </details>
      <h3>完工记录与来源核对</h3>
      {row && sampleRef && !byRef.has(sampleRef) && (
        <>
          <p className="ca-note">所选完工记录已不在当前结果中。</p>
          <WorkbenchReference value={sampleRef} label="原选完工记录编号" />
        </>
      )}
      {groups.map(([label, kind, samples]) => (
        <SampleGroup
          key={selected + kind}
          label={label}
          kind={kind}
          samples={samples}
          hasData={Boolean(data)}
          sampleRef={sampleRef}
          onSample={onSample}
          busy={busy}
        />
      ))}
    </WorkbenchDetailPanel>
  );
}

const CalibrationDetail = Detail;

export { CalibrationDetail, Detail };
export default CalibrationDetail;
