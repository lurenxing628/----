import { SegmentedButtons } from './shared/ui/SegmentedButtons.jsx';
import React from './shared/runtime/react.js';
import { Button, Issues } from './ResourceControls.jsx';
import M from './PlanGanttModel.js';
import T from './WorkbenchTerms.js';
import F from './WorkbenchFormat.js';
import GanttRouteList from './GanttRouteList.jsx';
import PointContract from './PointContract.js';
import WorkbenchControls from './WorkbenchControls.jsx';
import { errorText } from './WorkbenchErrorCopy.js';
import ArrangementExecutor from './ArrangementExecutor.js';
import {
  DelayDiagnosisSummary,
  DelayDiagnosisPanel,
  DELAY_DIAGNOSIS_SECTION_LABELS,
} from './WorkbenchDelayDiagnosis.jsx';

// 原安排对照的变化：采用链路里移出本版的工序只有整批结案退出一种来源。
const comparisonChanges = Object.freeze({
  added: '新增安排',
  changed: '安排已变更',
  unchanged: '安排未变更',
  removed: '结案退出',
});
const issueText = (issues) =>
  issues.map((issue) => (typeof issue === 'string' ? T.delivery_issue(issue) : issue.message)).join('；');
function Facts({ items }) {
  return (
    <dl className="plan-facts">
      {items.map(([key, value]) => (
        <React.Fragment key={key}>
          <dt>{key}</dt>
          <dd>{value}</dd>
        </React.Fragment>
      ))}
    </dl>
  );
}
function OccupancyDetails({ row }) {
  const isOperator = row.kind === 'operator';
  return (
    <details className="plan-row-details">
      <summary>工时明细</summary>
      <Facts
        items={[
          ['工序总工时', F.hours(row.arranged_hours, 2)],
          ['实际占用时长', F.hours(row.occupied_hours, 2)],
          ['排程冲突重叠', F.hours(row.overlap_hours, 2)],
          [
            '落在非工作时段',
            row.outside_available_hours === null ? '暂无数据' : F.hours(row.outside_available_hours, 2),
          ],
        ]}
      />
      <p className="plan-muted">
        {isOperator
          ? '实际占用按该人员设定的同时看机上限计算，允许范围内的并行工序均计入；冲突重叠仅统计超出上限的计划时段。'
          : '实际占用按单台设备计算；冲突重叠仅统计同一时段重复安排的计划。'}
        非工作时段包含休息等待与班外报工。
      </p>
    </details>
  );
}
function TimeValue({ value, text, title }) {
  if (!value) return '暂无数据';
  const formatted = text ? { text, title } : F.dateTimeWithTitle(value);
  return <time title={formatted.title}>{formatted.text}</time>;
}
function CalendarWindows({ windows, windowsComplete, loading, error, onRetry }) {
  const [open, setOpen] = React.useState(false),
    [page, setPage] = React.useState(0);
  if (windows === null) return '暂无数据';
  if (!windowsComplete) {
    if (error)
      return (
        <span className="plan-muted">
          可排时段读取失败
          {onRetry && (
            <>
              {' '}
              ·{' '}
              <Button className="linkbtn" onClick={onRetry}>
                重试
              </Button>
            </>
          )}
        </span>
      );
    return <span className="plan-muted">{loading ? '正在加载可排时段…' : '按需加载可排时段'}</span>;
  }
  const pages = Math.ceil(windows.length / 10),
    current = Math.min(page, Math.max(0, pages - 1));
  return (
    <div>
      <Button className="linkbtn" aria-expanded={open} onClick={() => setOpen(!open)}>
        {windows.length} 段
      </Button>
      {open && (
        <>
          {windows.slice(current * 10, current * 10 + 10).map((item, index) => {
            const range = F.rangeWithTitle(item.start, item.end);
            return (
              <div key={index} title={range.title}>
                {range.text}
                <div className="plan-muted">
                  普通件{item.allow_normal ? '允许' : '禁止'} · 急件{item.allow_urgent ? '允许' : '禁止'} · 效率{' '}
                  {F.efficiency(item.efficiency)}
                </div>
              </div>
            );
          })}
          {windows.length > 10 && (
            <div className="plan-pager">
              <Button
                className="btn plan-icon"
                icon="chevron-left"
                aria-label="可工作时段上一段"
                disabled={!current}
                onClick={() => setPage(current - 1)}
              />
              <span>{current + 1}</span>
              <Button
                className="btn plan-icon"
                icon="chevron-right"
                aria-label="可工作时段下一段"
                disabled={(current + 1) * 10 >= windows.length}
                onClick={() => setPage(current + 1)}
              />
            </div>
          )}
        </>
      )}
    </div>
  );
}
function DetailSection({ title, collapsible, children }) {
  return collapsible ? (
    <details className="wb-gantt-detail-section">
      <summary>{title}</summary>
      <div className="wb-gantt-detail-section-body">{children}</div>
    </details>
  ) : (
    <section>
      <h3>{title}</h3>
      {children}
    </section>
  );
}
// graph 是当前展示用的工序衔接图索引；graphSlice / baselineSlice 是计划页按需子读取（useResultSlice）的加载、错误与重试。
function Route({ prepared, graph, graphSlice, selected, onRelated, disabled, collapsible }) {
  if (selected.before)
    return (
      <section>
        <h3>完整工艺路线</h3>
        <p className="plan-muted">切换到当前安排查看完整工艺路线。</p>
      </section>
    );
  if (graph.graph.state === 'available' && graph.graph.nodes_complete === false) {
    return (
      <DetailSection title="完整工艺路线" collapsible={collapsible}>
        {graphSlice.error ? (
          <>
            <p className="plan-muted">{errorText(graphSlice.error, '工序衔接图读取失败。')}</p>
            <Button icon="refresh-cw" onClick={graphSlice.request}>
              重试工序衔接图
            </Button>
          </>
        ) : (
          <p className="plan-muted">{graphSlice.loading ? '正在读取完整工艺路线…' : '正在准备完整工艺路线…'}</p>
        )}
      </DetailSection>
    );
  }
  return (
    <GanttRouteList
      index={graph}
      targetRef={selected.task.task_ref}
      loadedRefs={prepared.taskIndex}
      onSelect={onRelated}
      disabled={disabled}
      collapsible={collapsible}
    />
  );
}
function resourceSequenceLabel(entries, kind) {
  if (!entries.length) return '未选' + M.kindLabels[kind];
  return entries.map((entry) => entry.label).join(' → ');
}
// onField 带所选工序去现场：当前正式计划的本版安排去报工，历史版本和原安排只是查看记录；能不能报工仍由现场详情的写票决定。
function TaskDetail({
  data,
  prepared,
  graph,
  selected,
  onSelect,
  onRelated,
  onCollapse,
  compact,
  revealOnMount,
  isStacked,
  renderTrial,
  onField,
  onDiagnosisTarget,
  scope,
  query,
  disabled,
  baselineSlice,
  graphSlice,
}) {
  const task = selected && selected.task,
    labels = prepared.labels;
  const baseline = data.projections.baseline;
  const comparison = task && baseline.state === 'available' && prepared.comparisons.get(task.operation_ref);
  const changes = [];
  if (comparison && comparison.before && comparison.after) {
    for (const [field, label] of [
      ['start', '开始'],
      ['end', '结束'],
    ]) {
      const delta = comparison.afterTime[field] - comparison.beforeTime[field];
      if (delta) {
        const minutes = Math.abs(delta) >= 60000;
        changes.push([
          label + '变化',
          F.directionalDelta(delta / (minutes ? 60000 : 1000), {
            trim: true,
            positive: '延后',
            negative: '提前',
            unit: minutes ? ' 分钟' : ' 秒',
          }),
        ]);
      }
    }
    for (const [kind, label] of [
      ['machine', '设备'],
      ['operator', '人员'],
    ]) {
      const refKey = kind + '_ref';
      if (!comparison.changed_fields.includes(refKey)) continue;
      const headChanged = comparison.before[refKey] !== comparison.after[refKey];
      changes.push([
        label + (headChanged ? '变化' : '变化（含续排段）'),
        resourceSequenceLabel(comparison.before_resources[kind], kind) +
          (headChanged ? ' → ' : ' ⇒ ') +
          resourceSequenceLabel(comparison.after_resources[kind], kind),
      ]);
    }
    // 外协供应商按两版各自冻结的供应商比较（后端 changed_fields 的 supplier_ref），名称写两版安排行自己记下的供应商名。
    if (comparison.changed_fields.includes('supplier_ref')) {
      changes.push([
        ArrangementExecutor.terms.supplier + '变化',
        ArrangementExecutor.supplierName(comparison.before.supplier_label) +
          ' → ' +
          ArrangementExecutor.supplierName(comparison.after.supplier_label),
      ]);
    }
  }
  const risk = task && prepared.deliveryRisks.get(task.batch_id);
  const taskFact =
    task &&
    (comparison ? comparison[selected.before ? 'beforeTime' : 'afterTime'] : prepared.taskIndex.get(task.task_ref));
  // 资源总负荷列这道工序在读取范围内实际占用的资源（负荷投影按实占段拆分，跨机工序列各段设备），不按安排行首段资源。
  const resources = task && prepared.taskResources.get(task.task_ref);
  const panel = React.useRef(null),
    bodyRef = React.useRef(null);
  const selectionKey = task ? task.task_ref + ':' + (selected.before ? 'before' : 'current') : '';
  React.useEffect(() => {
    if (revealOnMount && isStacked()) {
      panel.current.focus({ preventScroll: true });
      panel.current.scrollIntoView({ block: 'nearest' });
    }
  }, [revealOnMount]);
  // 只在页内从一道已选工序换到另一道时把详情滚回顶部；从未选中到第一次选中（F5、前进后退、页内返回恢复的焦点）不动，
  // 详情的滚动位置归壳层恢复。
  const shownSelection = React.useRef('');
  React.useEffect(() => {
    const previous = shownSelection.current;
    if (!selectionKey) return;
    shownSelection.current = selectionKey;
    if (previous && previous !== selectionKey) bodyRef.current.scrollTop = 0;
  }, [selectionKey]);
  const taskRange = task && (task.start || task.end) ? F.rangeParts(task.start, task.end) : null;
  const beforeRange =
    comparison && comparison.before && (comparison.before.start || comparison.before.end)
      ? F.rangeParts(comparison.before.start, comparison.before.end)
      : null;
  const afterRange =
    comparison && comparison.after && (comparison.after.start || comparison.after.end)
      ? F.rangeParts(comparison.after.start, comparison.after.end)
      : null;
  const isContinuation = Boolean(task && task.retention_reason === 'wip_continuation');
  const isPausedRemainder = Boolean(
    task &&
      !isContinuation &&
      task.retention_reason !== 'report_protected' &&
      (task.slot_quantity != null ||
        (Array.isArray(task.occupied_segments) && task.occupied_segments.length > 1) ||
        (task.remaining_quantity != null && task.quantity != null && task.remaining_quantity < task.quantity)),
  );
  return (
    <aside
      ref={panel}
      className="plan-inspector wb-gantt-detail-panel"
      id="plan-task-detail"
      tabIndex={-1}
      onKeyDown={(event) => {
        if (event.key === 'Escape' && !event.defaultPrevented && event.currentTarget.contains(event.target)) {
          event.stopPropagation();
          onCollapse();
        }
      }}
      aria-label="工序详情"
      data-plan-inspector
      data-plan-inspector-empty={!task || undefined}
    >
      <header className="wb-gantt-detail-header">
        <h2>工序详情</h2>
        <Button icon="x" aria-label="收起工序详情" onClick={onCollapse} />
      </header>
      <div ref={bodyRef} className="wb-gantt-detail-body" data-wb-scroll-key="plan-inspector">
        <section>
          {!task ? (
            <div className="plan-empty">选择批次或甘特中的工序，查看安排详情。</div>
          ) : (
            <>
              <div className="plan-muted plan-inspector-kind">{selected.before ? '原安排' : '当前所选计划安排'}</div>
              <h3 className="plan-inspector-title">
                {task.batch_id} · {task.sequence}
              </h3>
              <p className="plan-wrap">{task.process_label}</p>
              <Facts
                items={[
                  ['分件', <span className="plan-wrap">{M.pieceLabel(task)}</span>],
                  ...(task.retention_reason && task.retention_reason !== 'none'
                    ? [['保留原因', T.retention_reasons[task.retention_reason]]]
                    : []),
                  ...(isPausedRemainder
                    ? [
                        ['全单目标件数', M.quantityLabel(task.quantity)],
                        [
                          '本次剩余加工件数',
                          M.quantityLabel(task.slot_quantity != null ? task.slot_quantity : task.remaining_quantity),
                        ],
                        [
                          '本次标准工时',
                          task.required_standard_hours != null ? F.hours(task.required_standard_hours, 2) : '未记录',
                        ],
                      ]
                    : [['本工序目标量', M.quantityLabel(task.quantity)]]),
                  ...(!compact
                    ? [
                        ['计划来源整批量', M.quantityLabel(task.batch_quantity)],
                        ['数量依据', task.quantity_basis === 'run_admission' ? '来自排产候选方案' : '来自试调草稿'],
                      ]
                    : []),
                  ...(PointContract.isPoint(task)
                    ? [
                        ['安排类型', '零工时工序'],
                        ['本工序占用', '0 小时 · 不占设备人员'],
                      ]
                    : []),
                  [
                    '预计开始',
                    <TimeValue
                      value={task.start}
                      text={taskRange && taskRange.startText}
                      title={taskRange && taskRange.startExact}
                    />,
                  ],
                  [
                    isContinuation ? '预计完工' : '预计结束',
                    <TimeValue
                      value={task.end}
                      text={taskRange && taskRange.endText}
                      title={taskRange && taskRange.endExact}
                    />,
                  ],
                  ['安排时长', F.hours((taskFact.end - taskFact.start) / 3600000, 2)],
                  // 设备、人员与外协供应商读这道安排自己冻结的名称（与甘特条同一取名 M.barLabel 与 ArrangementExecutor）：同一台设备的保留安排记建稿名、新槽记保存名，
                  // 原安排与当前安排各写各的；外协工序严格按冻结 source 显示设备/人员「不适用」并列外协供应商，不靠资源为空反猜。
                  ['设备', M.barLabel({ task }, 'machine')],
                  ['人员', M.barLabel({ task }, 'operator')],
                  ...(ArrangementExecutor.isExternal(task.source)
                    ? [[ArrangementExecutor.terms.supplier, ArrangementExecutor.supplierName(task.supplier_label)]]
                    : []),
                ]}
              />
              <div className="plan-actions">
                {renderTrial({
                  planRef: data.plan.plan_ref,
                  scope,
                  query,
                  taskOrigin: {
                    plan_ref: data.plan.plan_ref,
                    operation_ref: task.operation_ref,
                    task_ref: task.task_ref,
                  },
                  disabled: disabled || selected.before || task.plan_ref !== data.plan.plan_ref,
                  label: '调整此工序',
                })}
                <Button icon="clipboard" disabled={disabled} onClick={() => onField(task)}>
                  {data.plan.is_current_official && !selected.before ? '去现场报工' : '查看现场记录'}
                </Button>
              </div>
            </>
          )}
        </section>
        {task && (
          <>
            <Route
              prepared={prepared}
              graph={graph}
              graphSlice={graphSlice}
              selected={selected}
              onRelated={onRelated}
              disabled={disabled}
              collapsible={compact}
            />
            {compact && (
              <DetailSection title="计划来源" collapsible>
                <Facts
                  items={[
                    ['计划来源整批量', M.quantityLabel(task.batch_quantity)],
                    ['数量依据', task.quantity_basis === 'run_admission' ? '来自排产候选方案' : '来自试调草稿'],
                  ]}
                />
              </DetailSection>
            )}
            {baseline.state === 'available' && (
              <DetailSection title="原安排对照" collapsible={compact}>
                {!prepared.baselineLoaded ? (
                  baselineSlice.error ? (
                    <>
                      <p className="plan-muted">{errorText(baselineSlice.error, '原安排对照读取失败。')}</p>
                      <Button icon="refresh-cw" onClick={baselineSlice.request}>
                        重试原安排对照
                      </Button>
                    </>
                  ) : (
                    <p className="plan-muted">{baselineSlice.loading ? '正在读取原安排对照…' : '未找到对应对照记录'}</p>
                  )
                ) : comparison ? (
                  <>
                    <Facts
                      items={[
                        ['变化', comparisonChanges[comparison.change]],
                        ...changes,
                        [
                          '原开始',
                          comparison.before ? (
                            <TimeValue
                              value={comparison.before.start}
                              text={beforeRange && beforeRange.startText}
                              title={beforeRange && beforeRange.startExact}
                            />
                          ) : (
                            '未记录'
                          ),
                        ],
                        [
                          '原结束',
                          comparison.before ? (
                            <TimeValue
                              value={comparison.before.end}
                              text={beforeRange && beforeRange.endText}
                              title={beforeRange && beforeRange.endExact}
                            />
                          ) : (
                            '未记录'
                          ),
                        ],
                        [
                          '当前开始',
                          comparison.after ? (
                            <TimeValue
                              value={comparison.after.start}
                              text={afterRange && afterRange.startText}
                              title={afterRange && afterRange.startExact}
                            />
                          ) : (
                            '未记录'
                          ),
                        ],
                        [
                          '当前结束',
                          comparison.after ? (
                            <TimeValue
                              value={comparison.after.end}
                              text={afterRange && afterRange.endText}
                              title={afterRange && afterRange.endExact}
                            />
                          ) : (
                            '未记录'
                          ),
                        ],
                      ]}
                    />
                    {!comparison.before_in_scope && comparison.before && (
                      <p className="plan-muted">原安排在所选时间范围外，仍显示完整起止时间。</p>
                    )}
                    {!comparison.after_in_scope && comparison.after && (
                      <p className="plan-muted">当前安排已移出所选时间范围，仍显示完整起止时间。</p>
                    )}
                    {comparison.before && !selected.before && (
                      <Button icon="arrow-right" onClick={() => onSelect(comparison.before, true, true)}>
                        查看原安排
                      </Button>
                    )}
                    {comparison.after && selected.before && (
                      <Button icon="arrow-right" onClick={() => onSelect(comparison.after, false, true)}>
                        查看当前安排
                      </Button>
                    )}
                  </>
                ) : (
                  <p className="plan-muted">未找到对应对照记录</p>
                )}
              </DetailSection>
            )}
            <DetailSection title="交付风险" collapsible={compact}>
              {selected.before ? (
                <p className="plan-muted">暂无原安排的交付风险数据。</p>
              ) : risk ? (
                (() => {
                  const actual = T.is_actual_delivery(risk);
                  const delay =
                    risk.due_state === 'unspecified' || risk.delay_hours === null
                      ? null
                      : F.hoursWithTitle(risk.delay_hours);
                  return (
                    <>
                      <Facts
                        items={[
                          [
                            '判定',
                            <span className={risk.risk === 'overdue' ? 'plan-danger' : ''}>
                              {T.delivery_risk_label(risk.risk, risk.delivery_source)}
                            </span>,
                          ],
                          ['交期', T.due_date(risk.due_date, risk.due_state, risk.due_issue)],
                          [T.arrangement_labels.status, T.delivery_completion_label(risk)],
                          [
                            actual ? '报工确认完工' : T.arrangement_labels.planned_finish,
                            <TimeValue value={risk.planned_finish} />,
                          ],
                          [
                            T.delay_hours,
                            risk.due_state === 'unspecified' ? (
                              '不适用'
                            ) : delay === null ? (
                              '交付待确认'
                            ) : (
                              <span title={delay.title}>{delay.text}</span>
                            ),
                          ],
                          [T.arrangement_labels.other_unplanned, M.count(risk.ordinary_unscheduled_operation_count)],
                          [T.arrangement_labels.deferred, M.count(risk.deferred_operation_count)],
                        ]}
                      />
                      {!actual && risk.partial_planned_finish && (
                        <p className="plan-muted">
                          {T.arrangement_labels.partial_finish}：<TimeValue value={risk.partial_planned_finish} />
                        </p>
                      )}
                      {risk.issues.length > 0 && <p className="plan-muted">{issueText(risk.issues)}</p>}
                      {risk.delay_diagnosis && (
                        <DelayDiagnosisPanel
                          diagnosis={risk.delay_diagnosis}
                          onNavigateTarget={onDiagnosisTarget}
                          disabled={disabled || !onDiagnosisTarget}
                        />
                      )}
                    </>
                  );
                })()
              ) : (
                <p className="plan-muted">暂无数据</p>
              )}
            </DetailSection>
            <DetailSection title="资源总负荷" collapsible={compact}>
              {PointContract.isPoint(task) ? (
                <p className="plan-muted">零工时工序，不占设备人员。</p>
              ) : selected.before ? (
                <p className="plan-muted">暂无原安排的班表和资源占用数据。</p>
              ) : !resources ? (
                <p className="plan-muted">暂无资源占用数据</p>
              ) : (
                <>
                  <p className="plan-muted">以下汇总覆盖所选时间范围内该资源的全部安排。</p>
                  {resources.map((row) => (
                    <div key={row.resource_ref}>
                      <strong>{row.label || labels.get(row.resource_ref) || '资源名称未填写'}</strong>
                      <Facts
                        items={[
                          [
                            '班内已占',
                            row.available_occupied_hours === null
                              ? '暂无数据'
                              : F.hours(row.available_occupied_hours, 2),
                          ],
                          ['可排总时长', row.available_hours === null ? '暂无数据' : F.hours(row.available_hours, 2)],
                          [
                            '占用比例',
                            row.utilization === null ? issueText(row.issues) : F.percent(row.utilization, 2),
                          ],
                          [
                            '班表内重叠',
                            row.available_overlap_hours === null ? (
                              '待确认'
                            ) : (
                              <span className={row.has_overlap ? 'plan-danger' : ''}>
                                {F.hours(row.available_overlap_hours, 2)}
                              </span>
                            ),
                          ],
                        ]}
                      />
                      <OccupancyDetails row={row} />
                      <Issues issues={row.issues} />
                    </div>
                  ))}
                </>
              )}
            </DetailSection>
          </>
        )}
      </div>
    </aside>
  );
}
function conflictRows(data) {
  const projection = data.projections.occupancy;
  // The read contract validates identities and interval boundaries; the source supplies calendar-bound conflict segments.
  const rows = projection.resources
    .filter((resource) => resource.has_overlap === true)
    .flatMap((resource) =>
      resource.conflict_segments.map((segment) => ({
        kind: resource.kind,
        resource_ref: resource.resource_ref,
        label: resource.label,
        ...segment,
      })),
    );
  return { rows, projection };
}
function Conflicts({ data, prepared }) {
  const [page, setPage] = React.useState(0);
  const { rows, projection } = React.useMemo(() => conflictRows(data), [data]);
  const current = Math.min(page, Math.max(0, Math.ceil(rows.length / 20) - 1));
  const visible = React.useMemo(() => {
    return rows.slice(current * 20, current * 20 + 20).map((row) => ({
      row,
      tasks: row.task_refs.map((ref) => prepared.taskIndex.get(ref).task),
    }));
  }, [rows, prepared, current]);
  const labels = prepared.labels;
  const known = projection.state === 'available';
  const empty = !known
    ? '班表内重叠资料未记录，暂无法完整核对。'
    : !projection.resources.length
      ? '当前读取范围没有资源占用记录。'
      : '当前读取范围未发现班表内资源安排重叠。';
  return (
    <section className="plan-projections" aria-label="资源重叠明细">
      <h3>班表内资源重叠明细</h3>
      {!known && <div className="plan-note">部分班表资料缺失，以下为已确认的班表内重叠时段。</div>}
      <Issues issues={projection.issues} />
      {rows.length ? (
        <>
          <div
            className="plan-projection-table wb-table-frame"
            data-wb-scroll-key="plan-conflict-table"
            data-sticky-head
          >
            <table className="wb-table" aria-label="资源重叠明细">
              <caption className="wb-visually-hidden">资源重叠明细</caption>
              <thead>
                <tr>
                  {['资源', '同时安排的工序', '重叠时段'].map((label, index) => (
                    <th scope="col" className={index === 0 ? 'wb-col-key' : undefined} key={label}>
                      {label}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {visible.map(({ row, tasks }) => {
                  const range = F.rangeWithTitle(row.start, row.end);
                  return (
                    <tr key={row.resource_ref + ':' + row.start + ':' + row.end}>
                      <td className="wb-col-key">
                        {row.label || labels.get(row.resource_ref) || '资源名称未填写'}
                        <div className="plan-muted">{M.kindLabels[row.kind]}</div>
                      </td>
                      <td>
                        {tasks.map((task) => (
                          <div key={task.task_ref}>
                            {task.batch_id} · {task.sequence} {task.process_label}
                          </div>
                        ))}
                      </td>
                      <td title={range.title}>{range.text}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          <WorkbenchControls.Pager
            label="重叠明细"
            page={current + 1}
            pages={Math.ceil(rows.length / 20)}
            total={rows.length}
            size={20}
            sizes={[20]}
            unit="段"
            onPage={(next) => setPage(next - 1)}
          />
        </>
      ) : (
        <WorkbenchControls.EmptyState kind="empty" title={empty} />
      )}
    </section>
  );
}
// 交付风险表点批次交出它的永久编号 batch_ref（onBatch），由计划页按同一结果定位批次；负荷行点资源交出那一行（onResource）。
// 两者都只在当前结果读通时由计划页给出，读取中或读取失败时为 null，按钮跟着禁用。
function ProjectionTables({
  data,
  prepared,
  selectedBatch,
  inspectorToggle,
  onBatch,
  onResource,
  onDiagnosisTarget,
  tab,
  onTab,
  page,
  onPage,
  capacitySlice,
}) {
  const projections = data.projections,
    labels = prepared.labels;
  // 交付风险与负荷明细恒为数组；班表因范围或资料量超限算不出时 resources 是 null（plan/calendar.py 的不可用结果），按无明细显示。
  const rows =
    tab === 'risk'
      ? projections.delivery_risks.items
      : tab === 'load'
        ? projections.occupancy.resources
        : projections.calendar.resources || [];
  const pages = Math.max(1, Math.ceil(rows.length / 20)),
    current = Math.min(page, pages - 1);
  const visible = rows.slice(current * 20, current * 20 + 20);
  const projection =
    tab === 'risk' ? projections.delivery_risks : tab === 'load' ? projections.occupancy : projections.calendar;
  const windowsComplete = projections.calendar.windows_complete !== false;
  return (
    <section className="plan-projections" aria-label="计划分析">
      <div className="plan-projection-tools">
        <SegmentedButtons
          value={tab}
          options={[
            ['risk', '交付风险'],
            ['load', '资源负荷'],
            ['calendar', '资源班表'],
          ]}
          label="计划分析视图"
          onChange={(value) => {
            onTab(value);
            onPage(0);
          }}
        />
        {inspectorToggle}
      </div>
      {projection.state !== 'available' && (
        <div className="plan-note">
          {projection.state === 'not_applicable'
            ? '当前范围未指定有效交期。'
            : projection.state === 'partial'
              ? '部分资料缺失，查看下方原因。'
              : '资料缺失，暂无法判断。'}
        </div>
      )}
      {tab === 'calendar' && !windowsComplete && (capacitySlice.error || capacitySlice.loading) && (
        <div
          className="wb-surface-body plan-read-state"
          data-plan-capacity-state={capacitySlice.error ? 'error' : 'loading'}
        >
          {capacitySlice.error && (
            <p className="plan-muted">{errorText(capacitySlice.error, '资源班表时段读取失败。')}</p>
          )}
          {capacitySlice.error && (
            <Button icon="refresh-cw" onClick={capacitySlice.request}>
              重试加载班表时段
            </Button>
          )}
          {!capacitySlice.error && capacitySlice.loading && <p className="plan-muted">正在加载可排时段明细…</p>}
        </div>
      )}
      {tab === 'load' && (
        <details className="plan-table-help">
          <summary>负荷怎么算</summary>
          <div>
            <p>
              占用比例 = 班表内已占时间 ÷
              可排总时长。设备按单台计算，人员按所设“同时看机上限”计算，允许范围内的并行工序均计入。
            </p>
            <p>
              班表内重叠表示可排时段内超出上限的冲突时间；落在非工作时段的部分（含计划保留与班外报工）可在详情中查看。
            </p>
          </div>
        </details>
      )}
      {tab === 'calendar' && (
        <details className="plan-table-help">
          <summary>班表怎么算</summary>
          <div>
            <p>可排总时长是允许排产的时段长度，已扣除停机和停用时间。</p>
            <p>折算标准工时按许可时段乘以效率计算。普通件和急件可共用同一时段，两项不能相加。</p>
          </div>
        </details>
      )}
      {tab !== 'risk' && <Issues issues={projection.issues} />}
      <div className="plan-projection-table wb-table-frame" data-wb-scroll-key="plan-projection-table" data-sticky-head>
        <table
          className="wb-table"
          aria-label={tab === 'risk' ? '交付风险列表' : tab === 'load' ? '资源负荷列表' : '资源班表列表'}
        >
          <caption className="wb-visually-hidden">
            {tab === 'risk' ? '交付风险列表' : tab === 'load' ? '资源负荷列表' : '资源班表列表'}
          </caption>
          <thead>
            <tr>
              {(tab === 'risk'
                ? [
                    '批次 / 零件',
                    '交期',
                    '工序安排 / ' + T.finish_label(T.has_actual_delivery(projections.delivery_risks.summary)),
                    '交付风险',
                    '未安排',
                    '原因',
                    DELAY_DIAGNOSIS_SECTION_LABELS.title,
                  ]
                : tab === 'load'
                  ? ['资源', '可排总时长（小时）', '班内已占（小时）', '占用比例', '异常', '详情']
                  : ['资源', '可排总时长（小时）', '可排时段', '详情']
              ).map((label, index) => (
                <th scope="col" className={index === 0 ? 'wb-col-key' : undefined} key={label}>
                  {label}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {visible.map((row) =>
              tab === 'risk' ? (
                (() => {
                  const actual = T.is_actual_delivery(row);
                  const delay = row.delay_hours > 0 ? F.hoursWithTitle(row.delay_hours) : null;
                  return (
                    <tr key={row.batch_ref} aria-current={selectedBatch === row.batch_id || undefined}>
                      <td className="wb-col-key">
                        <Button className="linkbtn" disabled={!onBatch} onClick={() => onBatch(row.batch_ref)}>
                          {row.batch_id}
                        </Button>
                        <div className="plan-muted">
                          {row.part_no || '图号未填写'} · {row.part_label || '名称未填写'}
                        </div>
                      </td>
                      <td>{T.due_date(row.due_date, row.due_state, row.due_issue)}</td>
                      <td>
                        {T.delivery_completion_label(row)}
                        {row.planned_finish && (
                          <div>
                            {actual && '报工确认完工：'}
                            <TimeValue value={row.planned_finish} />
                          </div>
                        )}
                        {!actual && row.partial_planned_finish && (
                          <div className="plan-muted">
                            {T.arrangement_labels.partial_finish}：<TimeValue value={row.partial_planned_finish} />
                          </div>
                        )}
                      </td>
                      <td className={row.risk === 'overdue' ? 'plan-danger' : ''}>
                        {T.delivery_risk_label(row.risk, row.delivery_source)}
                        {delay && <div title={delay.title}>{delay.text}</div>}
                      </td>
                      <td>
                        {row.unscheduled_operation_count} 道
                        {row.ordinary_unscheduled_operation_count > 0 && (
                          <div className="plan-muted">
                            {T.arrangement_labels.other_unplanned} {row.ordinary_unscheduled_operation_count} 道
                          </div>
                        )}
                        {row.deferred_operation_count > 0 && (
                          <div className="plan-muted">
                            {T.arrangement_labels.deferred} {row.deferred_operation_count} 道
                          </div>
                        )}
                      </td>
                      <td>
                        {issueText(
                          row.issues.filter(
                            (issue) => !['operations_unscheduled', 'material_deferred'].includes(issue),
                          ),
                        )}
                      </td>
                      <td>
                        {row.delay_diagnosis ? (
                          <div className="wb-delay-diag-cell">
                            <DelayDiagnosisSummary diagnosis={row.delay_diagnosis} />
                            <details className="plan-row-details wb-delay-diag-expand">
                              <summary>{DELAY_DIAGNOSIS_SECTION_LABELS.title}</summary>
                              <DelayDiagnosisPanel
                                diagnosis={row.delay_diagnosis}
                                onNavigateTarget={onDiagnosisTarget}
                                disabled={!onDiagnosisTarget}
                              />
                            </details>
                          </div>
                        ) : (
                          '—'
                        )}
                      </td>
                    </tr>
                  );
                })()
              ) : (
                <tr key={row.resource_ref}>
                  <td className="wb-col-key">
                    <Button className="linkbtn" disabled={!onResource} onClick={() => onResource(row)}>
                      {row.label || labels.get(row.resource_ref) || '名称未填写'}
                    </Button>
                    <div className="plan-muted">{M.kindLabels[row.kind]}</div>
                  </td>
                  {tab === 'load' ? (
                    <>
                      <td>{M.number(row.available_hours)}</td>
                      <td>{M.number(row.available_occupied_hours)}</td>
                      <td>
                        {row.utilization === null ? (
                          '待确认'
                        ) : (
                          <>
                            {F.percent(row.utilization, 2)}
                            <span className="plan-meter">
                              <i style={{ width: Math.min(100, row.utilization * 100) + '%' }} />
                            </span>
                          </>
                        )}
                      </td>
                      <td>
                        {row.has_overlap === true && (
                          <div className="plan-danger">班表内重叠 {F.hours(row.available_overlap_hours, 2)}</div>
                        )}
                        {row.issues.length > 0 && <div className="plan-muted">{issueText(row.issues)}</div>}
                      </td>
                      <td>
                        <OccupancyDetails row={row} />
                      </td>
                    </>
                  ) : (
                    <>
                      <td>{M.number(row.available_hours)}</td>
                      <td>
                        <CalendarWindows
                          windows={row.windows}
                          windowsComplete={windowsComplete}
                          loading={capacitySlice.loading}
                          error={capacitySlice.error}
                          onRetry={capacitySlice.request}
                        />
                      </td>
                      <td>
                        <details className="plan-row-details">
                          <summary>折算标准工时</summary>
                          <Facts
                            items={[
                              [
                                '普通件',
                                row.normal_effective_hours === null
                                  ? '暂无数据'
                                  : F.hours(row.normal_effective_hours, 2),
                              ],
                              [
                                '急件',
                                row.urgent_effective_hours === null
                                  ? '暂无数据'
                                  : F.hours(row.urgent_effective_hours, 2),
                              ],
                            ]}
                          />
                        </details>
                        {row.issues.length > 0 && <div className="plan-muted">{issueText(row.issues)}</div>}
                      </td>
                    </>
                  )}
                </tr>
              ),
            )}
            {!visible.length && (
              <tr>
                <td colSpan={tab === 'calendar' ? 4 : tab === 'risk' ? 7 : 6}>
                  <WorkbenchControls.EmptyState
                    kind="empty"
                    title={
                      projection.state === 'available' ? '所选时间范围内没有记录。' : '资料未记录或读不到，暂无数据。'
                    }
                  />
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      <WorkbenchControls.Pager
        label="分析"
        page={current + 1}
        pages={pages}
        total={rows.length}
        size={20}
        sizes={[20]}
        onPage={(next) => onPage(next - 1)}
      />
    </section>
  );
}
const PlanDetailsUI = { TaskDetail, ProjectionTables, Facts, Conflicts, conflictRows };
export { PlanDetailsUI, TaskDetail, ProjectionTables, Facts, Conflicts, conflictRows };
export default PlanDetailsUI;
