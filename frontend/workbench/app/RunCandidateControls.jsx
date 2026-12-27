import React from './shared/runtime/react.js';
import { Pager, Button } from './ResourceControls.jsx';
import { WorkbenchReference, WorkbenchError } from './WorkbenchReferences.jsx';
import RunCandidateModel from './RunCandidateModel.js';
import RunGenerationContract from './RunGenerationContract.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import RunOperationEffort from './RunOperationEffort.jsx';
import SegmentLaneModel from './SegmentLaneModel.js';
import ArrangementExecutor from './ArrangementExecutor.js';
import { Reasons } from './RunReasons.jsx';
import GanttRouteList from './GanttRouteList.jsx';
import {
  DelayDiagnosisSummary,
  DelayDiagnosisPanel,
  DELAY_DIAGNOSIS_SECTION_LABELS,
} from './WorkbenchDelayDiagnosis.jsx';

function ErrorBox({ error }) {
  return <WorkbenchError error={error} fallback="候选方案读取失败，请刷新后重试。" />;
}

function DetailTabs({ label, choices, active, prefix, panel, onChange }) {
  function move(event, index) {
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    const count = choices.length;
    let next;
    switch (event.key) {
      case 'Home':
        next = 0;
        break;
      case 'End':
        next = count - 1;
        break;
      case 'ArrowLeft':
        next = (index + count - 1) % count;
        break;
      case 'ArrowRight':
        next = (index + 1) % count;
        break;
      default:
        return;
    }
    event.preventDefault();
    const key = choices[next][0];
    event.currentTarget.ownerDocument.getElementById(prefix + key).focus();
    onChange(key);
  }
  return (
    <div className="rc-tabs" role="tablist" aria-label={label}>
      {choices.map(([key, title, icon], index) => (
        <Button
          key={key}
          id={prefix + key}
          icon={icon}
          role="tab"
          aria-controls={panel}
          aria-selected={active === key}
          tabIndex={active === key ? 0 : -1}
          data-wb-print-value={active === key ? '' : undefined}
          onClick={() => onChange(key)}
          onKeyDown={(event) => move(event, index)}
        >
          {title}
        </Button>
      ))}
    </div>
  );
}
// 只在候选目录的交付三项（超期数、拖期小时、完工跨度）上使用；这三项按 {value, reason} 校验，没有 not_applicable 状态。
function Metric({ metric }) {
  return metric.value === null ? (
    <details className="rc-metric rc-muted">
      <summary title={metric.reason.message}>未知</summary>
      <small>{metric.reason.message}</small>
    </details>
  ) : (
    <span>{RunCandidateModel.number(metric.value)}</span>
  );
}
function ScoringScope({ value }) {
  const labels = {
    all_batches: '本次参与计算的全部批次',
    completed_batches_only: '本次计算范围内工序已排齐的批次',
    unknown: '评分范围待确认',
  };
  return (
    <div className="rc-scoring-scope" data-scoring-scope={value.objective_scope}>
      <span>
        已安排 {RunCandidateModel.number(value.scheduled_operation_count)} 道工序，已排齐{' '}
        {RunCandidateModel.number(value.complete_batch_count)} 批
      </span>
      <small>
        {labels[value.objective_scope]} · {value.is_complete ? '完整安排范围' : '部分安排范围'} ·{' '}
        {value.components_known ? '评分明细完整' : '评分明细待确认'}
      </small>
    </div>
  );
}
// 首次发现是找到这份方案的那一次排法计算的序号；批次顺序派工不记派工规则（dispatch_rule 为 null），这一项不列。
function GenerationMetadata({ value, runRef }) {
  const G = RunGenerationContract,
    W = WorkbenchTerms,
    origin = value.origin;
  return (
    <dl className="rc-meta">
      <div>
        <dt>搜索来源</dt>
        <dd>
          本轮共同优化<small>由“{G.objectiveLabel(origin.search_objective)}”方向发现</small>
        </dd>
      </div>
      <div>
        <dt>代表方向</dt>
        <dd>{value.representative_objectives.map(G.objectiveLabel).join(' · ') || '本方案未标记代表方向'}</dd>
      </div>
      <div>
        <dt>首次发现</dt>
        <dd>
          <span data-first-found-seq={value.first_found_seq}>
            第 {RunCandidateModel.number(value.first_found_seq)} 次排法计算
          </span>
        </dd>
      </div>
      <div>
        <dt>生成与派工记录</dt>
        <dd>
          <WorkbenchReference
            label="查看实际来源记录"
            entries={{
              运行永久编号: runRef,
              生成阶段: W.search_stage(origin.phase),
              生成规则: W.condition_value('sort_strategy', origin.strategy),
              派工模式: W.condition_value('dispatch_mode', origin.dispatch_mode),
              派工规则: origin.dispatch_rule === null ? null : W.condition_value('dispatch_rule', origin.dispatch_rule),
              搜索方向: G.objectiveLabel(origin.search_objective),
            }}
          />
        </dd>
      </div>
    </dl>
  );
}
function Status({ candidate }) {
  return (
    <span
      className={'pill ' + (candidate.status === 'completed' ? 'ok' : 'warn')}
      data-candidate-status={candidate.status}
    >
      <span className="dot" />
      {WorkbenchTerms.candidate_status(candidate.status)}
    </span>
  );
}
function Catalog({ result, selectedRef, busy, query, onQuery, onSelect }) {
  const d = result && result.data;
  const [open, setOpen] = React.useState(!selectedRef),
    panel = React.useRef(null);
  React.useEffect(() => {
    if (selectedRef && panel.current && panel.current.contains(document.activeElement))
      panel.current.querySelector(':scope > summary').focus({ preventScroll: true });
    setOpen(!selectedRef);
  }, [selectedRef]);
  return (
    <details className="rc-catalog" ref={panel} open={open} onToggle={(e) => setOpen(e.currentTarget.open)}>
      <summary>
        候选比较{d && ' · ' + d.candidate_count + ' 项'}
        {selectedRef && !open ? ' · 展开查看其他候选' : ''}
      </summary>
      <section aria-label="候选比较">
        <div className="rc-heading">
          <div className="rc-tools">
            <label>
              状态{' '}
              <select
                aria-label="候选状态"
                value={query.status || 'all'}
                disabled={busy}
                onChange={(e) => onQuery({ status: e.target.value })}
              >
                {[['all', '全部'], ...Object.entries(WorkbenchTerms.candidate_statuses)].map(([v, t]) => (
                  <option key={v} value={v}>
                    {t}
                  </option>
                ))}
              </select>
            </label>
            <label>
              排序{' '}
              <select
                aria-label="候选排序"
                value={query.sort || 'sequence'}
                disabled={busy}
                onChange={(e) => onQuery({ sort: e.target.value })}
              >
                <option value="sequence">生成顺序</option>
                <option value="label">名称</option>
                <option value="task_count">安排数</option>
              </select>
            </label>
          </div>
        </div>
        {d && (
          <>
            <div className="rc-table wb-table-frame" data-sticky-head data-sticky-actions>
              <table className="wb-table" aria-label="候选比较">
                <caption className="wb-visually-hidden">候选比较</caption>
                <thead>
                  <tr>
                    <th scope="col" className="wb-col-key">
                      {WorkbenchTerms.candidate}
                    </th>
                    <th scope="col">状态</th>
                    <th scope="col">安排</th>
                    <th scope="col">{WorkbenchTerms.overdue_count}</th>
                    <th scope="col">{WorkbenchTerms.total_tardiness_hours}（小时）</th>
                    <th scope="col">时长（小时）</th>
                    <th scope="col" className="wb-col-actions">
                      操作
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {d.candidates.map((c) => (
                    <tr
                      key={c.candidate_ref}
                      data-candidate-ref={c.candidate_ref}
                      aria-current={c.candidate_ref === selectedRef ? 'true' : undefined}
                    >
                      <td className="wb-col-key">
                        <div className="rc-name">
                          <span>{c.label}</span>
                          <WorkbenchReference value={c.candidate_ref} />
                        </div>
                      </td>
                      <td>
                        <Status candidate={c} />
                      </td>
                      <td>{c.task_count}</td>
                      {['overdue_count', 'total_tardiness_hours', 'makespan_hours'].map((k) => (
                        <td key={k}>
                          <Metric metric={c.metrics[k]} />
                        </td>
                      ))}
                      <td className="wb-col-actions">
                        <Button
                          icon="chevron-right"
                          className="mini"
                          aria-label={'查看候选 ' + c.label}
                          disabled={busy}
                          onClick={() => onSelect(c)}
                        >
                          查看
                        </Button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {!d.candidates.length && <p className="rc-muted">这次排产在当前筛选下没有候选方案。</p>}
            {!d.catalog_complete && <p className="rc-notice">这次排产还没结束，候选方案列表还不完整。</p>}
            <div className="rc-heading">
              <details className="rc-muted">
                <summary>统计范围</summary>
                <div>
                  此表为排产时保存的计算统计：交付按工序已排齐批次，资源按已有安排。统一范围的资源比较请打开方案对比。
                </div>
              </details>
              <Pager
                page={d.page.number}
                pages={d.page.pages}
                disabled={busy}
                label="候选"
                onPage={(page) => onQuery({ page }, true)}
              />
            </div>
          </>
        )}
      </section>
    </details>
  );
}
function Generation({ data, analysis, meta }) {
  const g = data.generation,
    input = g.input,
    M = RunCandidateModel,
    runRange = WorkbenchFormat.rangeParts(g.accepted_at, g.finished_at);
  return (
    <div className="rc-source-summary" aria-label="全方案资料">
      <details className="rc-reasons rc-generation wb-ref">
        <summary>全方案资料与记录编号</summary>
        <dl className="rc-meta">
          <div>
            <dt>全方案排产日期</dt>
            <dd>
              {input.start_date} 至 {input.end_date}
            </dd>
          </div>
          <div>
            <dt>提交 / 结束时间</dt>
            <dd>
              <time title={runRange.startExact}>{runRange.startText}</time>
              <small title={runRange.endExact}>{runRange.endText}</small>
            </dd>
          </div>
          {meta && (
            <div>
              <dt>本次刷新时间</dt>
              <dd>{M.timeLabel(meta.as_of)}</dd>
            </div>
          )}
          <div>
            <dt>计算方式</dt>
            <dd>{g.algorithm.mode_label + ' · ' + g.algorithm.strategy_label}</dd>
          </div>
          <div>
            <dt>主目标</dt>
            <dd>{RunGenerationContract.objectiveLabel(g.algorithm.primary_objective)}</dd>
          </div>
          <div>
            <dt>同时探索</dt>
            <dd>{g.algorithm.target_objectives.map(RunGenerationContract.objectiveLabel).join(' · ')}</dd>
          </div>
          <div>
            <dt>搜索深度</dt>
            <dd>{RunGenerationContract.depthTierLabel(input.search_depth_tier)}</dd>
          </div>
          <div>
            <dt>物料齐套规则</dt>
            <dd>{WorkbenchTerms.material_strategy(input.material_strategy, input.ready_check)}</dd>
          </div>
          <div>
            <dt>不重排时段</dt>
            <dd data-hold-window>{WorkbenchTerms.hold_window(input.hold_window)}</dd>
          </div>
          <div>
            <dt>齐套检查 / 缺资源</dt>
            <dd>
              {input.ready_check ? '开启' : '关闭'} /{' '}
              {WorkbenchTerms.missing_resource_policies[input.missing_resource_policy]}
            </dd>
          </div>
          <div>
            <dt>{'已有执行 / ' + WorkbenchTerms.baseline_plan}</dt>
            <dd>
              {WorkbenchTerms.completed_policies[input.completed_policy]}
              <small>
                {g.baseline.captured_task_count === null
                  ? '正式计划安排数未记录'
                  : '已保留 ' + g.baseline.captured_task_count + ' 道正式计划安排'}
              </small>
            </dd>
          </div>
        </dl>
        <GenerationMetadata value={g.algorithm} runRef={g.run_ref} />
        <div>
          原安排：
          {g.baseline.version === null
            ? '排产时没有正式计划'
            : '排产时保存的正式计划 v' + M.number(g.baseline.version) + ' · ' + M.timeLabel(g.baseline.captured_at)}
        </div>
        <div className="rc-muted">
          生成资料：排产时保存。{analysis && analysis.baseline.reason && analysis.baseline.reason.message}
        </div>
        <div className="rc-muted">
          {analysis
            ? '全方案选批：' + analysis.batches.map((row) => row.batch_id).join(' / ')
            : '全方案的批次清单暂不可用。'}
        </div>
        <div>{analysis ? '全方案排产范围 ' + analysis.batch_count + ' 批' : '全方案排产范围待核对'}</div>
        <div>
          排产记录编号：<code>{g.run_ref}</code>
        </div>
        <div>
          候选记录编号：<code>{data.candidate.candidate_ref}</code>
        </div>
      </details>
      <Reasons rows={data.blocked_reasons} />
    </div>
  );
}
function DetailFacts({ rows }) {
  return (
    <dl>
      {rows.map(([key, value]) => (
        <div key={key}>
          <dt>{key}</dt>
          <dd>{value == null ? '未记录' : value}</dd>
        </div>
      ))}
    </dl>
  );
}
// isStacked 是候选布局容器的并排预算读取器（RunCandidateWorkspace 在 .rc-main 上接 useDetailStack）：甘特详情抽屉开窗时，只有被堆到甘特下方才自动滚入视口。
function Detail({
  data,
  prepared,
  task,
  segmentIndex,
  baselineItem = null,
  reveal = 0,
  revealOnMount = true,
  isStacked,
  onClose,
  onRelated,
  onCollapse,
}) {
  const M = RunCandidateModel;
  // 选中的是某一实占段时，与悬停文案（M.title）同一语义：写出这一段的序号、起止和资源，并保留整道起止。
  const seg = task && segmentIndex != null && task.occupied_segments[segmentIndex];
  const compact = !!onCollapse,
    execution = task && task.execution_at_generation;
  const routineUnreported =
    execution &&
    execution.execution_state === 'unreported' &&
    ['complete', 'incomplete'].includes(execution.data_quality);
  const recordsCollapsible = compact || routineUnreported,
    RecordSection = recordsCollapsible ? 'details' : 'section',
    RecordHeading = recordsCollapsible ? 'summary' : 'h4',
    panel = React.useRef(null),
    bodyRef = React.useRef(null);
  const selectionKey = task
    ? 'task:' + (task.row_ref || task.operation_ref) + ':' + (segmentIndex == null ? '' : segmentIndex)
    : baselineItem
      ? 'base:' +
        baselineItem.comparison.operation_ref +
        ':' +
        (baselineItem.segIndex == null ? '' : baselineItem.segIndex)
      : '';
  React.useEffect(() => {
    if (panel.current && (reveal > 0 || (compact && revealOnMount && isStacked()))) {
      panel.current.scrollIntoView({ block: 'nearest' });
    }
  }, [compact, reveal, revealOnMount]);
  // 只在页内从一道已选工序换到另一道时把详情滚回顶部；从未选中到第一次选中（F5、前进后退、页内返回恢复的焦点）不动，
  // 详情的滚动位置归壳层恢复（与 PlanDetailsUI 同一规则）。
  const shownSelection = React.useRef('');
  React.useEffect(() => {
    const previous = shownSelection.current;
    if (!selectionKey) return;
    shownSelection.current = selectionKey;
    if (previous && previous !== selectionKey) (compact ? bodyRef.current : panel.current).scrollTop = 0;
  }, [selectionKey]);
  // 自制工序不带外协供应商（写入边界保证），供应商一行只属于外协工序。
  const supplierApplicable = task && ArrangementExecutor.isExternal(task.source);
  const sourceKeys = new Set(['归档整批量', ArrangementExecutor.terms.supplier, '来源', '保留原因']);
  const segRange = seg ? WorkbenchFormat.rangeParts(seg.start, seg.end) : null;
  const taskRange = task && (task.start || task.end) ? WorkbenchFormat.rangeParts(task.start, task.end) : null;
  const facts = task
    ? [
        ['零件', task.part_label],
        ['工序顺序', M.number(task.sequence)],
        [
          '分件',
          task.piece_id === null
            ? task.data_gaps.some((g) => g.field === 'piece_id')
              ? '分件未记录'
              : '共同工序'
            : task.piece_id,
        ],
        ['本工序目标量', M.quantityLabel(task)],
        ['归档整批量', M.quantityLabel(task, 'batch_quantity')],
        ['交期', WorkbenchTerms.due_date(task.due_date, task.due_state, task.due_issue)],
        ...(seg
          ? [
              [
                SegmentLaneModel.roleLabel(seg),
                '第 ' + (segmentIndex + 1) + ' / ' + task.occupied_segments.length + ' 段',
              ],
              ['本段开始', segRange.startText],
              ['本段结束', segRange.endText],
              ['本段设备', M.segmentResourceLabel(task, seg, 'machine')],
              ['本段人员', M.segmentResourceLabel(task, seg, 'operator')],
            ]
          : []),
        [seg ? '整道开始' : '开始', task.start && taskRange.startText],
        [seg ? '整道结束' : '结束', task.end && taskRange.endText],
        ['设备', M.resourceLabel(task, 'machine')],
        ['人员', M.resourceLabel(task, 'operator')],
        ...(supplierApplicable ? [[ArrangementExecutor.terms.supplier, M.resourceLabel(task, 'supplier')]] : []),
        ['来源', WorkbenchTerms.operation_sources[task.source]],
        // 保留原因只属于已排的安排；未安排的工序（row_ref 为 null）没有这一项。
        ...(task.row_ref != null ? [['保留原因', WorkbenchTerms.retention_reasons[task.retention_reason]]] : []),
        ...(task.reason ? [['安排状态', task.reason.message]] : []),
      ]
    : [];
  const reference = task && (
    <WorkbenchReference
      entries={{
        安排编号: task.row_ref,
        工序编号: task.operation_ref,
        批次编号: task.batch_ref,
        设备编号: task.machine && task.machine.ref,
        人员编号: task.operator && task.operator.ref,
        ...(seg
          ? { 本段设备编号: seg.machine && seg.machine.ref, 本段人员编号: seg.operator && seg.operator.ref }
          : {}),
        供应商编号: task.supplier && task.supplier.ref,
      }}
    />
  );
  const baseRow = !task && baselineItem ? baselineItem.comparison : null;
  const baseSeg = !task && baselineItem && baselineItem.segment ? baselineItem.segment : null;
  const baseSubSeg = baseSeg && baselineItem.segIndex != null ? baseSeg.occupied_segments[baselineItem.segIndex] : null;
  const baseSubRange = baseSubSeg ? WorkbenchFormat.rangeParts(baseSubSeg.start, baseSubSeg.end) : null;
  const baseRange = baseSeg ? WorkbenchFormat.rangeParts(baseSeg.start, baseSeg.end) : null;
  const baseFacts =
    baseRow && baseSeg
      ? [
          ['记录性质', '原安排（只读）'],
          ['工序顺序', M.number(baseRow.sequence)],
          ...(baseSubSeg
            ? [
                [
                  SegmentLaneModel.roleLabel(baseSubSeg),
                  '第 ' + (baselineItem.segIndex + 1) + ' / ' + baseSeg.occupied_segments.length + ' 段',
                ],
                ['本段开始', baseSubRange.startText],
                ['本段结束', baseSubRange.endText],
              ]
            : []),
          ['开始', baseRange.startText],
          ['结束', baseRange.endText],
          [
            '设备',
            baseSubSeg ? M.segmentResourceLabel(baseSeg, baseSubSeg, 'machine') : M.resourceLabel(baseSeg, 'machine'),
          ],
          [
            '人员',
            baseSubSeg ? M.segmentResourceLabel(baseSeg, baseSubSeg, 'operator') : M.resourceLabel(baseSeg, 'operator'),
          ],
          ...(ArrangementExecutor.isExternal(baseSeg.source)
            ? [[ArrangementExecutor.terms.supplier, M.resourceLabel(baseSeg, 'supplier')]]
            : []),
          ['来源', WorkbenchTerms.operation_sources[baseSeg.source]],
        ]
      : [];
  return (
    <aside
      ref={panel}
      className={'rc-detail' + (compact ? ' wb-gantt-detail-panel' : '')}
      id={compact ? 'candidate-gantt-detail' : undefined}
      aria-label={data.reference ? '正式归档工序详情' : '候选工序详情'}
    >
      <header className={compact ? 'wb-gantt-detail-header' : 'rc-heading'}>
        <h3>{baseRow ? '原安排详情（只读）' : '工序详情'}</h3>
        {compact ? (
          <Button icon="x" aria-label="收起工序详情" onClick={onCollapse} />
        ) : (
          (task || baseRow) && <Button icon="x" aria-label="关闭工序详情" onClick={onClose} />
        )}
      </header>
      <div
        ref={bodyRef}
        className={compact ? 'wb-gantt-detail-body' : undefined}
        data-wb-scroll-key={compact ? 'candidate-inspector' : undefined}
      >
        {!task && baseRow ? (
          <>
            <strong>
              {baseRow.batch_label} · {baseRow.process_label}
            </strong>
            <DetailFacts rows={baseFacts} />
            <WorkbenchReference entries={{ 工序编号: baseRow.operation_ref, 原安排编号: baseSeg && baseSeg.row_ref }} />
          </>
        ) : !task ? (
          <p className="rc-muted">尚未选择工序</p>
        ) : (
          <>
            <strong>
              {task.batch_label} · {task.process_label}
            </strong>
            <DetailFacts rows={compact ? facts.filter(([key]) => !sourceKeys.has(key)) : facts} />
            <RunOperationEffort.Detail value={task.operation_effort} compact={compact} />
            {!compact && reference}
            <GanttRouteList
              index={prepared.graph}
              targetRef={task.row_ref}
              loadedRefs={prepared.taskIndex}
              onSelect={onRelated}
              collapsible={compact}
            />
            {compact && (
              <details className="wb-gantt-detail-section">
                <summary>来源与记录编号</summary>
                <div className="wb-gantt-detail-section-body">
                  <DetailFacts rows={facts.filter(([key]) => sourceKeys.has(key))} />
                  {reference}
                </div>
              </details>
            )}
            <RecordSection
              className={compact ? 'wb-gantt-detail-section' : routineUnreported ? 'rc-reasons' : undefined}
            >
              <RecordHeading>{data.reference ? '排产时的开工和完工记录' : '生成时的开工和完工记录'}</RecordHeading>
              <div className={compact ? 'wb-gantt-detail-section-body' : undefined}>
                {task.execution_at_generation ? (
                  <DetailFacts
                    rows={M.executionRows(task).map((row) => [
                      row.label,
                      row.title ? <time title={row.title}>{row.text}</time> : row.text,
                    ])}
                  />
                ) : (
                  <p className="rc-muted">排产时的开工和完工记录缺失，请核对该工序的生成资料。</p>
                )}
              </div>
            </RecordSection>
            <Reasons rows={task.data_gaps} />
          </>
        )}
      </div>
    </aside>
  );
}
// busy：交付风险是主读取进行中保留的上一次展示值，本表翻页照常，「定位末端工序」保留位置但不可点。
function Delivery({ data, onLast, busy, onDiagnosisTarget }) {
  const M = RunCandidateModel,
    F = WorkbenchFormat,
    T = WorkbenchTerms;
  const [page, setPage] = React.useState(1),
    summary = data.summary;
  const pages = Math.max(1, Math.ceil(data.items.length / 20)),
    current = Math.min(page, pages);
  const hasActual = T.has_actual_delivery(summary),
    overdueLabel = T.overdue_label(hasActual);
  return (
    <section aria-label="候选逐批交付风险">
      <h3>逐批交付风险</h3>
      <dl className="rc-meta">
        {[
          [summary.overdue_count, overdueLabel, summary.known_overdue_count],
          [summary.total_tardiness_hours, T.total_tardiness_hours + '（小时）', summary.known_tardiness_hours],
        ].map(([value, label, subtotal]) => (
          <div key={label}>
            <dt>{label}</dt>
            <dd>
              {summary.state === 'not_applicable' ? '本范围未指定交期' : M.number(value)}
              {value === null && summary.known_due_count > 0 && <small>已知小计 {M.number(subtotal)}</small>}
            </dd>
          </div>
        ))}
        <div>
          <dt>关联批次</dt>
          <dd>{M.number(summary.batch_count)}</dd>
        </div>
      </dl>
      {data.issues.map((issue, index) => (
        <p className="rc-notice" key={index}>
          {issue.message}
        </p>
      ))}
      <div className="rc-table wb-table-frame" data-sticky-head aria-busy={busy || undefined}>
        <table className="wb-table" aria-label="候选交付风险列表">
          <caption className="wb-visually-hidden">候选交付风险列表</caption>
          <thead>
            <tr>
              {[
                '批次 / 零件',
                '批量 / ' + T.arrangement_labels.status,
                '交期',
                T.finish_label(hasActual),
                hasActual ? '交付状态' : '预计交付',
                '末端工序 / 依据',
                DELAY_DIAGNOSIS_SECTION_LABELS.title,
              ].map((label) => (
                <th scope="col" key={label}>
                  {label}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {data.items.slice((current - 1) * 20, current * 20).map((row) => {
              const missing = T.missing_arrangements(
                row.ordinary_unscheduled_operation_count,
                row.deferred_operation_count,
              );
              const closedOut = row.delivery_source === 'closed_out_actual',
                actual = T.is_actual_delivery(row);
              const delay = row.delay_hours > 0 ? F.hoursWithTitle(row.delay_hours) : null;
              return (
                <tr key={row.batch_ref}>
                  <td>
                    {row.batch_id}
                    <small>
                      {row.part_no || '图号未记录'} · {row.part_label || '名称未填写'}
                    </small>
                  </td>
                  <td>
                    {M.number(row.quantity)} 件
                    <small>
                      {closedOut
                        ? row.operation_count + ' 道 · 已结案退出'
                        : row.scheduled_operation_count +
                          ' / ' +
                          row.operation_count +
                          ' 道 · ' +
                          T.delivery_completion_label(row)}
                    </small>
                    {!actual && missing && <small>{missing}</small>}
                  </td>
                  <td>{T.due_date(row.due_date, row.due_state, row.due_issue)}</td>
                  <td title={row.planned_finish ? M.timeLabel(row.planned_finish) : undefined}>
                    {row.planned_finish
                      ? F.dateTime(row.planned_finish)
                      : ['complete', 'unknown'].includes(row.completion_state)
                        ? '预计完工时间待确认'
                        : '待工序排齐后确认'}
                    {actual && row.planned_finish && <small>报工确认完工</small>}
                    {!actual && !row.planned_finish && row.partial_planned_finish && (
                      <small title={M.timeLabel(row.partial_planned_finish)}>
                        {T.arrangement_labels.partial_finish}：{F.dateTime(row.partial_planned_finish)}
                      </small>
                    )}
                  </td>
                  <td>
                    {T.delivery_risk_label(row.risk, row.delivery_source)}
                    {delay && <small title={delay.title}>{delay.text}</small>}
                  </td>
                  <td>
                    {closedOut ? (
                      <small>排产起日前已整批结案</small>
                    ) : (
                      row.last_operations.map((task) => (
                        <Button
                          key={task.row_ref}
                          data-wb-print-value
                          icon="locate"
                          className="mini"
                          disabled={busy}
                          onClick={() => onLast(task)}
                          aria-label={
                            '定位末端工序 ' +
                            row.batch_id +
                            ' ' +
                            task.sequence +
                            (task.piece_id ? ' ' + task.piece_id : '')
                          }
                        >
                          {M.number(task.sequence)} {task.process_label}
                          {task.piece_id && ' · ' + task.piece_id}
                        </Button>
                      ))
                    )}
                    {row.issues.map((code, index) => (
                      <small key={index}>{T.delivery_issue(code)}</small>
                    ))}
                  </td>
                  <td>
                    {row.delay_diagnosis ? (
                      <div className="wb-delay-diag-cell">
                        <DelayDiagnosisSummary diagnosis={row.delay_diagnosis} />
                        <details className="wb-delay-diag-expand">
                          <summary>{DELAY_DIAGNOSIS_SECTION_LABELS.title}</summary>
                          <DelayDiagnosisPanel
                            diagnosis={row.delay_diagnosis}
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
              );
            })}
            {!data.items.length && (
              <tr>
                <td colSpan={7}>{data.items_complete ? '当前读取范围没有批次。' : '交付资料不完整，暂无法评估。'}</td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      <Pager page={current} pages={pages} onPage={setPage} label="候选交付风险" />
      <details className="rc-reasons">
        <summary>交期数据范围</summary>
        <div>按排产时的交期和完整工艺安排判断交付；工序排齐情况另列。</div>
        <div>{T.delivery_coverage(summary)}</div>
      </details>
    </section>
  );
}
const RunCandidateControls = {
  ErrorBox,
  DetailTabs,
  Metric,
  ScoringScope,
  GenerationMetadata,
  Status,
  Catalog,
  Generation,
  Detail,
  Delivery,
};
export {
  RunCandidateControls,
  ErrorBox,
  Metric,
  ScoringScope,
  GenerationMetadata,
  Status,
  Catalog,
  Generation,
  Detail,
  Delivery,
};
export default RunCandidateControls;
