import CalibrationAPI from './CalibrationAPI.js';
import { Button, ErrorBox, hours, Page, text, unitHours } from './CalibrationControls.jsx';
import { EmptyState } from './ResourceControls.jsx';
import React from './shared/runtime/react.js';
import WorkbenchDetailPanel from './WorkbenchDetailPanel.jsx';
import WorkbenchFormat, { currentReportValue } from './WorkbenchFormat.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';

const isStale = (err) => Boolean(err && (err.code === 'snapshot_stale' || err.code === 'calibration_source_changed'));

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
              {['登记时间', '最近修改时间', '生成时间', '数据截至'].includes(label) && value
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
  const history = report.correction_history;
  const { first, latest, correctionCount } = WorkbenchFormat.reportHistorySummary(history);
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
          ['首次记录人', first.local_operator],
          ['首次经办人', currentReportValue(first.declared_operator)],
          ['登记时间', first.recorded_at],
          ...(correctionCount > 0
            ? [
                ['最近修改时间', latest.recorded_at],
                ['最近记录人', latest.local_operator],
                ['最近经办人', currentReportValue(latest.declared_operator)],
              ]
            : []),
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
      <h4>逐次报工更正记录（补齐及更正 {correctionCount} 次）</h4>
      {history.map((revision, index) => {
        const cover = WorkbenchFormat.reportTemporaryCoverTransition(history, index, {
          applicable: hoursApplicable,
        });
        return (
          <details key={revision.revision_ref}>
            <summary>
              {WorkbenchTerms.report_actions[revision.action]} · {WorkbenchFormat.dateTime(revision.recorded_at)}
            </summary>
            <Refs
              rows={[
                ['更正原因', revision.reason || '无'],
                ['记录人', revision.local_operator],
                ['经办人', currentReportValue(revision.declared_operator)],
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
                  <tr>
                    <th scope="row">临时顶班</th>
                    <td>{cover.before}</td>
                    <td>{cover.after}</td>
                  </tr>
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
        );
      })}
    </details>
  );
}

function Sample({ sample, opened, onOpen, templateRef, bound, stale, onStale }) {
  const state = sample.selected ? '可用记录' : sample.template_operation_ref === null ? '未关联模板' : '已关联但剔除';
  const reportCount = sample.report_refs.length;
  const snapshotRef = bound && bound.snapshot_ref;
  const requestKey = templateRef && snapshotRef ? templateRef + ':' + sample.sample_ref + ':' + snapshotRef : '';
  const [reportsState, setReportsState] = React.useState({ key: '', loading: false, reports: null, error: null });

  React.useEffect(() => {
    if (!opened || reportCount === 0 || !requestKey || stale) return;
    if (reportsState.key === requestKey && reportsState.reports !== null) return;
    const controller = new AbortController();
    setReportsState({ key: requestKey, loading: true, reports: null, error: null });
    CalibrationAPI.sampleReports(templateRef, sample.sample_ref, bound, controller.signal)
      .then((response) => {
        if (controller.signal.aborted) return;
        setReportsState({ key: requestKey, loading: false, reports: response.data.reports, error: null });
      })
      .catch((err) => {
        if (controller.signal.aborted || err.name === 'AbortError') return;
        setReportsState({ key: requestKey, loading: false, reports: null, error: err });
        if (isStale(err) && onStale) onStale();
      });
    return () => controller.abort();
  }, [opened, reportCount, requestKey, stale]);

  const loadedReports = reportsState.key === requestKey ? reportsState.reports : null;
  const loadingReports = reportsState.key === requestKey && reportsState.loading;
  const reportError = reportsState.key === requestKey ? reportsState.error : null;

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
          <h4>逐次报工（{reportCount} 条）</h4>
          {reportCount > 0 && loadingReports && <EmptyState kind="loading" title="正在读取逐次报工记录" />}
          {reportError && <ErrorBox error={reportError} />}
          {loadedReports && loadedReports.map((report) => <Report key={report.report_ref} report={report} />)}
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

function SampleGroup({
  label,
  kind,
  samples,
  serverPage,
  hasData,
  sampleRef,
  onSample,
  onPageChange,
  templateRef,
  bound,
  stale,
  onStale,
  busy,
}) {
  const [paging, setPaging] = React.useState({ page: 1, size: 10 });
  const isServerPaged = Boolean(serverPage);
  // 重读期间沿用上次读到的条数，免得标题闪动；读取结束却没有数据（失败或清空）就不再显示过期的旧条数。
  const lastCountRef = React.useRef(null);
  if (hasData) lastCountRef.current = isServerPaged ? serverPage.total : samples.length;
  else if (!busy) lastCountRef.current = null;
  const totalCount = lastCountRef.current;
  React.useEffect(() => {
    if (isServerPaged || !samples.length) return;
    const index = samples.findIndex((sample) => sample.sample_ref === sampleRef);
    setPaging((old) => ({
      ...old,
      page:
        index >= 0
          ? Math.floor(index / old.size) + 1
          : Math.min(old.page, Math.max(1, Math.ceil(samples.length / old.size))),
    }));
  }, [isServerPaged, samples, sampleRef]);

  const visibleSamples = isServerPaged
    ? samples
    : samples.slice((paging.page - 1) * paging.size, paging.page * paging.size);
  const pageInfo = isServerPaged
    ? serverPage
    : {
        number: paging.page,
        size: paging.size,
        total: totalCount || 0,
        pages: Math.max(1, Math.ceil((totalCount || 0) / paging.size)),
      };
  const showPager =
    totalCount !== null && (totalCount > 10 || (isServerPaged && (serverPage.pages > 1 || serverPage.size !== 10)));

  return (
    <section className="ca-sample-group" aria-label={label} data-sample-group={kind}>
      <h4>
        {label}
        {totalCount !== null ? '（' + totalCount + '）' : ''}
      </h4>
      {!visibleSamples.length && (busy || hasData) && (
        <EmptyState kind={busy ? 'loading' : 'empty'} title={busy ? '正在加载...' : '暂无记录'} />
      )}
      {visibleSamples.map((sample) => (
        <Sample
          key={sample.sample_ref}
          sample={sample}
          opened={sampleRef === sample.sample_ref}
          onOpen={onSample}
          templateRef={templateRef}
          bound={bound}
          stale={stale}
          onStale={onStale}
        />
      ))}
      {showPager && (
        <Page
          label={label}
          disabled={busy || !hasData || stale}
          page={pageInfo}
          onChange={(patch) => {
            if (isServerPaged) onPageChange(kind, patch);
            else setPaging((old) => ({ ...old, ...patch }));
          }}
        />
      )}
    </section>
  );
}

function Detail({
  result,
  busy,
  error,
  selected,
  bound,
  sampleRef,
  onSample,
  onSamplePage,
  onStale,
  onClose,
  onRefresh,
  stale,
}) {
  const data = result && result.data,
    row = data && data.suggestion,
    samplePages = data && data.sample_pages;
  const { groups, byRef } = React.useMemo(() => {
    if (!data)
      return {
        byRef: null,
        groups: [
          ['可用记录', 'selected', [], null],
          ['已关联但剔除', 'excluded', [], null],
          ['同零件未关联模板', 'unbound', [], null],
        ],
      };
    const byRef = new Map(data.samples.map((sample) => [sample.sample_ref, sample]));
    return {
      byRef,
      groups: [
        ['可用记录', 'selected', data.suggestion.sample_refs.map((ref) => byRef.get(ref)).filter(Boolean), null],
        [
          '已关联但剔除',
          'excluded',
          data.samples.filter((sample) => sample.template_operation_ref !== null && !sample.selected),
          samplePages ? samplePages.excluded : null,
        ],
        [
          '同零件未关联模板',
          'unbound',
          data.samples.filter((sample) => sample.template_operation_ref === null),
          samplePages ? samplePages.unbound : null,
        ],
      ],
    };
  }, [data, samplePages]);
  const sampleMissing = Boolean(
    row &&
      sampleRef &&
      byRef &&
      !byRef.has(sampleRef) &&
      samplePages &&
      samplePages.checked_sample_ref === sampleRef &&
      samplePages.located === null,
  );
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
      {sampleMissing && (
        <>
          <p className="ca-note">所选完工记录已不在当前结果中。</p>
          <WorkbenchReference value={sampleRef} label="原选完工记录编号" />
        </>
      )}
      {groups.map(([label, kind, samples, serverPage]) => (
        <SampleGroup
          key={selected + kind}
          label={label}
          kind={kind}
          samples={samples}
          serverPage={serverPage}
          hasData={Boolean(data)}
          sampleRef={sampleRef}
          onSample={onSample}
          onPageChange={onSamplePage}
          templateRef={selected}
          bound={bound}
          stale={stale}
          onStale={onStale}
          busy={busy}
        />
      ))}
    </WorkbenchDetailPanel>
  );
}

const CalibrationDetail = Detail;

export { CalibrationDetail, Detail };
export default CalibrationDetail;
