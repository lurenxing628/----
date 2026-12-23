import React from './shared/runtime/react.js';
import U from './TrialControls.jsx';
import ResourceControls from './ResourceControls.jsx';
import C from './TrialContract.js';
import T from './WorkbenchTerms.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import RunOperationEffort from './RunOperationEffort.jsx';
import TrialAdoptionHistoryState from './TrialAdoptionHistoryState.js';
import TrialViewState from './TrialViewState.js';
import TrialGantt from './TrialGantt.jsx';
import TrialAdoptionHistory from './TrialAdoptionHistory.jsx';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import { ImpactSummaryStrip, ImpactBadges } from './WorkbenchPlanImpact.jsx';
import {
  DelayDiagnosisSummary,
  DelayDiagnosisPanel,
  DELAY_DIAGNOSIS_SECTION_LABELS,
} from './WorkbenchDelayDiagnosis.jsx';
import { failure } from './shared/contract/kit.js';
import ArrangementExecutor from './ArrangementExecutor.js';

const exactTime = (value) => WorkbenchFormat.dateTime(value, { seconds: true, fractions: true });
// 全部安排的「设备 / 人员」一格写这道安排由谁执行：外协写这一版冻结的外协供应商，自制写这道安排自己记下的设备与人员名称。
const arrangementExecutor = (t) =>
  ArrangementExecutor.summary(
    t.source,
    t.supplier_label,
    <>
      {C.resourceLabel(t.machine_ref, t.machine_label)}
      <br />
      {C.resourceLabel(t.operator_ref, t.operator_label)}
    </>,
  );

function DeliveryValue({ summary, metric }) {
  const value = summary[metric],
    subtotal = metric === 'overdue_count' ? summary.known_overdue_count : summary.known_tardiness_hours;
  return (
    <>
      {summary.state === 'not_applicable' ? '不适用' : U.number(value)}
      {value === null && summary.state !== 'not_applicable' && (
        <small>
          已知小计 {U.number(subtotal)} · 未知 {summary.unknown_due_count} 批
        </small>
      )}
    </>
  );
}
function Finish({ row }) {
  const actual = T.is_actual_delivery(row);
  const missing = actual
    ? ''
    : T.missing_arrangements(row.ordinary_unscheduled_operation_count, row.deferred_operation_count);
  return (
    <>
      {T.delivery_completion_label(row)}
      {row.planned_finish && (
        <div
          className="tt-nowrap"
          title={WorkbenchFormat.dateTime(row.planned_finish, { seconds: true, fractions: true })}
        >
          {actual ? '报工确认完工：' + U.timeLabel(row.planned_finish) : U.timeLabel(row.planned_finish)}
        </div>
      )}
      {!actual && row.partial_planned_finish && (
        <div className="tt-muted tt-nowrap">
          {T.arrangement_labels.partial_finish}：{U.timeLabel(row.partial_planned_finish)}
        </div>
      )}
      {!actual && missing && <div className="tt-muted">{missing}</div>}
    </>
  );
}
function Summary({ data }) {
  const c = data.comparison;
  const hasActual = T.has_actual_delivery(c.delivery_summary);
  return (
    <div className="tt-summary">
      {[
        ['overdue_count', T.overdue_label(hasActual)],
        ['total_tardiness_hours', T.total_tardiness_hours + '（小时）'],
      ].map(([metric, label]) => (
        <div key={metric}>
          <span>{label}</span>
          <strong>
            <DeliveryValue summary={c.delivery_summary} metric={metric} />
          </strong>
        </div>
      ))}
      {[
        [c.changed_operations, '调整工序'],
        [c.moved_operations, '换设备工序'],
      ].map(([value, label]) => (
        <div key={label}>
          <span>{label}</span>
          <strong>{U.number(value)}</strong>
        </div>
      ))}
      <div>
        <span>{T.changeover_count}</span>
        <strong>{c.changeovers === null ? '未知' : U.number(c.changeovers)}</strong>
        {c.changeover_reason && <small>{c.changeover_reason}</small>}
      </div>
      <div>
        <span>新安排准备标准工时</span>
        <strong>
          <RequirementMetric value={c.preparation_common.after.scheduled_setup_hours} />
        </strong>
      </div>
    </div>
  );
}
function RequirementMetric({ value }) {
  return (
    <>
      {U.number(value.value)}
      {value.value === null && (
        <small>
          已知小计 {U.number(value.known_subtotal)} · 未知 {value.unknown_count} 道
        </small>
      )}
    </>
  );
}
function Preparation({ data, onSelect }) {
  const c = data.comparison,
    p = c.preparation_common,
    changes = c.changeover_common;
  const metrics = [
    ['pending_setup_hours', '本次准备标准工时需求'],
    ['scheduled_setup_hours', '新安排准备标准工时'],
    ['unplanned_setup_hours', '其他未安排准备标准工时'],
    ['deferred_setup_hours', '缺料未安排准备标准工时'],
    ['pending_processing_hours', '本次加工标准工时需求'],
    ['scheduled_processing_hours', '新安排加工标准工时'],
    ['unplanned_processing_hours', '其他未安排加工标准工时'],
    ['deferred_processing_hours', '缺料未安排加工标准工时'],
  ];
  const deltaHours = (value) =>
    value === null || value === undefined
      ? '暂无数据'
      : WorkbenchFormat.signedDelta(value, { digits: Number.isInteger(value) ? 0 : 2 });
  const summaryColumns = [
    ['标准需求（小时）', (row) => row[1], 'name'],
    ['原安排', (row) => <RequirementMetric value={p.before[row[0]]} />, 'qty'],
    ['当前试调', (row) => <RequirementMetric value={p.after[row[0]]} />, 'qty'],
    [
      '变化（小时）',
      (row) => (
        <>
          {deltaHours(p.deltas[row[0]].value)}
          {p.deltas[row[0]].reason && <small>{p.deltas[row[0]].reason.message}</small>}
        </>
      ),
      'qty',
    ],
  ];
  const primaryMetrics = metrics.filter(
    ([key]) =>
      ['scheduled_setup_hours', 'unplanned_setup_hours'].includes(key) ||
      (key === 'deferred_setup_hours' && ['before', 'after'].some((side) => p[side][key].total_count > 0)),
  );
  const allRows = [...data.tasks, ...data.unplanned_operations, ...p.closed_out_operations];
  // 换型事件的一端写工种，按这一侧的安排索引（arrangements）定位：有安排的可定位并带对应侧别；背景实绩不给定位，工种下写统一的背景端说明。
  function operation(event, prefix, arrangements, side) {
    const { operationRef, task } = C.resolveTrialChangeoverEndpoint(event, prefix, arrangements),
      label = event[prefix + '_type'] || T.changeover_name_missing.type;
    return task ? (
      <U.Button data-wb-print-value icon="arrow-right" onClick={() => onSelect(task.task_ref, { side })}>
        {label}
      </U.Button>
    ) : (
      <span>
        {label}
        <div className="tt-muted">{C.backgroundEndpointLabel(operationRef)}</div>
      </span>
    );
  }
  return (
    <>
      <U.Table label="准备需求汇总" rows={primaryMetrics} rowKey={(row) => row[0]} columns={summaryColumns} />
      <details>
        <summary>全部工时汇总</summary>
        <U.Table label="全部工时汇总" rows={metrics} rowKey={(row) => row[0]} columns={summaryColumns} />
      </details>
      <details>
        <summary>保留安排与报工工序</summary>
        <U.Table
          label="保留与报工工序的工时"
          rows={['retained', 'execution', 'completed']}
          rowKey={(role) => role}
          columns={[
            ['工序类别', (role) => T.effort_roles[role], 'name'],
            [
              '原 / 当前工序数',
              (role) => U.number(p.role_totals.before[role].count) + ' / ' + U.number(p.role_totals.after[role].count),
              'qty',
            ],
            [
              '当前准备（小时）',
              (role) => <RequirementMetric value={p.role_totals.after[role].setup_standard_hours} />,
              'qty',
            ],
            [
              '当前加工（小时）',
              (role) => <RequirementMetric value={p.role_totals.after[role].processing_standard_hours} />,
              'qty',
            ],
          ]}
        />
      </details>
      <p className="tt-muted">工时单位为小时，箭头表示原安排 → 当前试调。</p>
      <U.Table
        label="工序准备需求"
        rows={allRows}
        rowKey={(row) => row.operation_ref}
        columns={[
          [
            '批次 / 工序',
            (row) => {
              const label =
                row.batch_id +
                ' · ' +
                row.process_label +
                ' ' +
                row.sequence +
                (row.piece_id ? '（分件 ' + row.piece_id + '）' : '');
              return row.task_ref ? (
                <U.Button
                  className="btn wb-code-btn"
                  data-wb-print-value
                  icon="arrow-right"
                  onClick={() => onSelect(row.task_ref, { side: 'current' })}
                >
                  {label}
                </U.Button>
              ) : (
                <span>{label}</span>
              );
            },
            'code',
          ],
          ...[
            ['setup_standard_hours', '准备工时'],
            ['processing_standard_hours', '加工工时'],
            ['required_standard_hours', '合计'],
          ].map(([key, label]) => [
            label,
            (row) =>
              RunOperationEffort.hoursPair(
                row.operation_effort.before,
                row.operation_effort.after,
                key,
                U.number,
                '待确认',
              ),
            'qty',
          ]),
          [
            '安排状态',
            (row) => {
              const value = row.operation_effort.after,
                frozen = C.frozenReason(row);
              return (
                <>
                  {T.preparation_allocations[value.allocation_state]}
                  <div className="tt-muted">{T.setup_states[value.setup_state]}</div>
                  {frozen && <div className="tt-muted">{frozen.message}</div>}
                </>
              );
            },
            'status',
          ],
          [
            '查看',
            (row) => (
              <details>
                <summary>工时详情</summary>
                <h4>原安排需求</h4>
                <RunOperationEffort.Effort value={row.operation_effort.before} />
                <h4>当前试调需求</h4>
                <RunOperationEffort.Effort value={row.operation_effort.after} />
              </details>
            ),
            'actions',
          ],
        ]}
      />
      <h4>{T.changeover_count}</h4>
      <U.Table
        label="工种切换汇总"
        rows={['before', 'after']}
        rowKey={(side) => side}
        columns={[
          ['安排', (side) => (side === 'before' ? '原安排' : '当前试调'), 'name'],
          [
            T.changeover_count,
            (side) => (
              <>
                {U.number(changes[side].count)}
                {changes[side].count === null && (
                  <small>
                    已知 {U.number(changes[side].known_count)} 次 · 未知 {changes[side].unknown_count} 道
                  </small>
                )}
              </>
            ),
            'qty',
          ],
          ['发生切换的设备', (side) => U.number(changes[side].changed_machine_count), 'qty'],
          ['安排冲突', (side) => U.number(changes[side].conflict_count), 'qty'],
        ]}
      />
      {['before', 'after'].map((side) => {
        const conflictIssues = [],
          gapIssues = [],
          arrangements = C.sideArrangements(data.tasks, side);
        const trialSide = side === 'before' ? 'original' : 'current';
        for (const issue of changes[side].issues) {
          if (issue.code === 'arrangement_conflict') conflictIssues.push(issue);
          else gapIssues.push(issue);
        }
        return (
          <section key={side}>
            <h4>{side === 'before' ? '原安排' : '当前试调'}工种切换明细</h4>
            <U.Overlaps
              rows={conflictIssues}
              onSelect={(ref) => onSelect(ref, { side: trialSide })}
              arrangements={arrangements}
            />
            <ResourceControls.Issues issues={gapIssues} />
            <U.Table
              label={(side === 'before' ? '原安排' : '当前试调') + '工种切换'}
              rows={changes[side].events}
              rowKey={(event) => event.machine_ref + ':' + event.sequence}
              columns={[
                ['设备', (event) => event.machine_label || T.changeover_name_missing.machine, 'name'],
                ['前工序', (event) => operation(event, 'previous', arrangements, trialSide), 'name'],
                ['后工序', (event) => operation(event, 'next', arrangements, trialSide), 'name'],
                ['前序完工', (event) => exactTime(event.previous_end), 'time'],
                ['后序开工', (event) => exactTime(event.next_start), 'time'],
                ['重叠', (event) => (event.overlap ? '有重叠' : '无重叠'), 'status'],
              ]}
            />
          </section>
        );
      })}
    </>
  );
}
function Calendar({ resource }) {
  const w = resource.window_metrics,
    calendar = resource.calendar;
  return (
    <details>
      <summary>时段与计算详情</summary>
      <div className="tt-subtable">
        <dl className="tt-facts">
          <dt>工序跨度累计（小时）</dt>
          <dd>{U.number(resource.arranged_hours)}</dd>
          <dt>保留跨度重叠（小时）</dt>
          <dd>{U.number(resource.overlap_hours)}</dd>
          <dt>安排跨度跨非工作时段（小时）</dt>
          <dd>{U.number(resource.outside_available_hours)}</dd>
          <dt>班内工序累计（小时）</dt>
          <dd>{U.number(w.summed_load_hours)}</dd>
          <dt>班内排程冲突（小时）</dt>
          <dd>{U.number(w.overlap_hours)}</dd>
          <dt>班内工序累计 / 可排时间</dt>
          <dd>{U.percent(w.demand_ratio)}</dd>
          <dt>资料状态</dt>
          <dd>
            {T.resource_states[w.state]}
            {w.unknown_days > 0 && ' · ' + w.unknown_days + ' 天班表未记录'}
          </dd>
        </dl>
        <p className="tt-muted">
          人员的可排时长与班内已占时间按建稿时所设同时看机上限计算，允许范围内的并行计入有效占用；非工作时段部分既含计划保留的休息和夜间等待，也含已保存的班外实绩；班内排程冲突按超出看机上限的计划份数累计额外冲突负荷（不含纯历史并行）。
        </p>
        <U.Table
          label="占用时段"
          rows={resource.segments}
          rowKey={(r) => r.start + ':' + r.end}
          size={10}
          columns={[
            ['开始', (r) => U.timeLabel(r.start), 'time'],
            ['结束', (r) => U.timeLabel(r.end), 'time'],
            ['同时安排工序', (r) => r.concurrent_operations, 'qty'],
          ]}
        />
        <h4>可排时段</h4>
        {calendar.windows === null ? (
          <p>班表暂不可用</p>
        ) : (
          <U.Table
            label="可排时段"
            rows={calendar.windows}
            rowKey={(r) => r.start + ':' + r.end}
            size={10}
            columns={[
              ['开始', (r) => U.timeLabel(r.start), 'time'],
              ['结束', (r) => U.timeLabel(r.end), 'time'],
              ['效率', (r) => WorkbenchFormat.efficiency(r.efficiency), 'qty'],
              [
                '普通 / 急件',
                (r) => (r.allow_normal ? '允许' : '不允许') + ' / ' + (r.allow_urgent ? '允许' : '不允许'),
                'status',
              ],
            ]}
          />
        )}
        <details>
          <summary>折算标准工时</summary>
          <dl className="tt-facts">
            <dt>普通件（小时）</dt>
            <dd>{U.number(calendar.normal_effective_hours)}</dd>
            <dt>急件（小时）</dt>
            <dd>{U.number(calendar.urgent_effective_hours)}</dd>
          </dl>
          <p>各自按允许时段乘效率计算。同一时段可能同时允许普通件和急件，两项分别查看。</p>
        </details>
        <ResourceControls.Issues issues={w.issues} />
        {calendar.downtime_windows.length > 0 && (
          <>
            <h4>停机时段</h4>
            <U.Table
              label="停机时段"
              rows={calendar.downtime_windows}
              rowKey={(r) => r.start + ':' + r.end}
              columns={[
                ['开始', (r) => WorkbenchFormat.dateTime(r.start, { seconds: true, fractions: true }), 'time'],
                ['结束', (r) => WorkbenchFormat.dateTime(r.end, { seconds: true, fractions: true }), 'time'],
              ]}
            />
          </>
        )}
      </div>
    </details>
  );
}
// 仍在本次试调里的批次：交付依据（计划或实绩来源、实绩时间）不同就不比；可比而缺差值的，是有一侧或两侧没有整批完工时间。
function finishChangeText(r) {
  if (!r.comparable) return '交付依据或实绩时间不同';
  const hours = r.shift_hours;
  if (hours !== null)
    return WorkbenchFormat.directionalDelta(hours, {
      digits: 2,
      positive: '延后',
      negative: '提前',
      zero: '持平',
      unit: ' 小时',
    });
  if (r.old_finish_at === null && r.new_finish_at === null) return '原安排与当前试调均无完工数据';
  return r.old_finish_at === null ? '原安排无完工数据' : '当前试调无完工数据';
}
function Results({ data, adoptions, onSelect, onFocusGantt, onNavigate }) {
  const H = TrialAdoptionHistoryState,
    V = TrialViewState;
  const scenarioRef = data.scenario_ref || null;
  function readEntry() {
    if (!scenarioRef) return { tab: null, error: null };
    try {
      const found = H.readTabEntry(scenarioRef);
      return { tab: found ? found.tab : null, error: H.readWriteError(scenarioRef) };
    } catch (_) {
      return { tab: null, error: failure('试调页签记录无法恢复，请刷新或清除本页页签记录。') };
    }
  }
  const [entry, setEntry] = React.useState(readEntry);
  React.useEffect(() => {
    if (!scenarioRef) return;
    return H.subscribe(scenarioRef, (nextTab, nextWriteError) => {
      setEntry((previous) =>
        previous.tab === nextTab && previous.error === nextWriteError
          ? previous
          : { tab: nextTab, error: nextWriteError },
      );
    });
  }, [scenarioRef]);
  const [clearSeq, bumpClearSeq] = React.useReducer((n) => n + 1, 0);
  const [tierFilter, setTierFilter] = React.useState('all'),
    c = data.comparison;
  const name = TrialGantt.resourceNames(data);
  function clearEntry() {
    try {
      H.clear(scenarioRef);
      setEntry({ tab: null, error: null });
      bumpClearSeq();
    } catch (_) {
      setEntry((previous) => ({ tab: previous.tab, error: failure('本页试调页签记录清除失败，请重试。') }));
    }
  }
  const preferences = V.useView(data, () => {
    if (scenarioRef) clearEntry();
  });
  const values = preferences.value;
  const tab = entry.tab || values.result_tab;
  const isHistory = tab === 'history';
  const drawableBatches = React.useMemo(
    () => (tab === 'delivery' ? new Set(data.tasks.map((t) => t.batch_ref)) : null),
    [tab === 'delivery', data.tasks],
  );
  // 调整记录写的是草稿里的任务编号：已保存方案的工序用 source_task_ref 记着它，草稿直接按任务编号找。
  const historyTasksByRef = React.useMemo(
    () =>
      !isHistory
        ? null
        : scenarioRef
          ? new Map(data.tasks.map((t) => [t.source_task_ref, t]))
          : C.taskIndexes(data.tasks).byRef,
    [isHistory, scenarioRef, data.tasks],
  );
  const taskButton = (ref) => {
    const t = historyTasksByRef.get(ref);
    return t ? (
      <U.Button data-wb-print-value icon="arrow-right" onClick={() => onSelect(t.task_ref, { side: 'current' })}>
        {C.taskLabel(t)}
      </U.Button>
    ) : (
      <span className="tt-ref">{ref}</span>
    );
  };
  function selectTab(next) {
    preferences.change({ result_tab: next });
    if (scenarioRef) H.remember(scenarioRef, { tab: next });
  }
  const historyRows = React.useMemo(
    () => (isHistory ? data.change_history.slice().reverse() : null),
    [isHistory, data.change_history],
  );
  const arrangement = (r) => (
    <>
      {name(r.machine_ref)}
      <br />
      {name(r.operator_ref)}
      <br />
      {exactTime(r.start)}
      <br />
      {exactTime(r.end)}
    </>
  );
  return (
    <section className="tt-results">
      <V.Notice state={preferences} label="试调结果查看偏好" />
      {entry.error && (
        <div className="tt-notice" role="region" aria-label="试调页签记录恢复">
          <U.ErrorBox error={entry.error} />
          <div className="tt-tools">
            <U.Button icon="refresh-cw" onClick={() => setEntry(readEntry())}>
              刷新本页页签记录
            </U.Button>
            <U.Button icon="rotate-ccw" onClick={clearEntry}>
              清除本页页签记录
            </U.Button>
          </div>
        </div>
      )}
      <U.Tabs
        value={tab}
        onChange={selectTab}
        label="试调结果"
        idPrefix="tt-result-tab-"
        panelId="tt-result-panel"
        options={[
          ['delivery', '批次对比 (' + data.impacts.length + ')'],
          ['capacity', '资源占用 (' + data.capacity.resources.length + ')'],
          ['preparation', '准备与切换'],
          ['history', '调整记录 (' + data.change_history.length + ')'],
          ['adoptions', '采用记录'],
          ['issues', '约束问题 (' + data.validation.issues.length + ')'],
          ['tasks', '全部安排 (' + data.tasks.length + ')'],
          ['unplanned', '未安排工序 (' + data.unplanned_operations.length + ')'],
        ]}
      />
      <div role="tabpanel" id="tt-result-panel" aria-labelledby={'tt-result-tab-' + tab}>
        {tab === 'adoptions' && (
          <TrialAdoptionHistory data={data} adoptions={adoptions + ':' + clearSeq} onNavigate={onNavigate} />
        )}
        {tab === 'preparation' && <Preparation data={data} onSelect={onSelect} />}
        {tab === 'delivery' &&
          (() => {
            const hasActual =
              T.has_actual_delivery(c.before_delivery_summary) || T.has_actual_delivery(c.delivery_summary);
            const impacts = data.impacts;
            const rows = tierFilter === 'all' ? impacts : impacts.filter((r) => r.color_tier === tierFilter);
            return (
              <>
                <details>
                  <summary>交期数据范围</summary>
                  <p>原安排：{T.delivery_coverage(c.before_delivery_summary)}</p>
                  <p>当前试调：{T.delivery_coverage(c.delivery_summary)}</p>
                </details>
                <ImpactSummaryStrip
                  summary={data.impact_summary}
                  activeTier={tierFilter}
                  onSelectTier={setTierFilter}
                />
                {tierFilter !== 'all' && rows.length === 0 ? (
                  <div className="tt-empty">
                    <p>当前影响档位下没有匹配批次。</p>
                    <U.Button icon="rotate-ccw" onClick={() => setTierFilter('all')}>
                      查看全部批次
                    </U.Button>
                  </div>
                ) : (
                  <U.Table
                    rows={rows}
                    rowKey={(r) => r.batch_ref}
                    label="批次交付对比"
                    columns={[
                      [
                        '影响档位',
                        (r) => (
                          <ImpactBadges
                            tier={r.color_tier}
                            priority={r.priority}
                            isPinned={r.is_pinned}
                            stillOverdue={r.still_overdue}
                            dueDateChanged={r.due_date_changed}
                            attributionKind={r.attribution_kind}
                            reasonCode={r.reason_code}
                            machineChangeCount={r.machine_change_count}
                            showAttribution={false}
                          />
                        ),
                        'status',
                      ],
                      [
                        '批次 / 零件',
                        (r) =>
                          r.after && drawableBatches.has(r.batch_ref) ? (
                            <>
                              <U.Button
                                className="btn wb-code-btn"
                                data-wb-print-value
                                icon="arrow-right"
                                onClick={() => onFocusGantt({ mode: 'batch', groupId: r.batch_ref })}
                              >
                                {r.batch_id}
                              </U.Button>
                              <br />
                              {r.part_label || r.part_name}
                            </>
                          ) : (
                            <>
                              {r.batch_id}
                              <br />
                              {r.part_label || r.part_name}
                            </>
                          ),
                        'code',
                      ],
                      ['批次数量', (r) => U.number(r.quantity), 'qty'],
                      [
                        '交期',
                        (r) => (
                          <span
                            className="tt-nowrap"
                            title={r.due_state === 'specified' ? '交期截至当日结束，次日零点起计为超期。' : undefined}
                          >
                            {T.due_date(r.due_date, r.due_state, r.due_issue)}
                          </span>
                        ),
                        'time',
                      ],
                      [
                        hasActual ? '原工序安排 / 完工时间' : '原工序安排 / 预计完工',
                        (r) => <Finish row={r.before} />,
                        'time',
                      ],
                      [
                        hasActual ? '试调工序安排 / 完工时间' : '试调工序安排 / 预计完工',
                        (r) => (r.after ? <Finish row={r.after} /> : '已退出本次试调'),
                        'time',
                      ],
                      [
                        '完工变化',
                        (r) =>
                          !r.after ? (
                            '已退出本次试调'
                          ) : (
                            <>
                              {finishChangeText(r)}
                              {r.op_changes_state === 'complete' && r.op_changed > 0 && (
                                <div className="tt-muted">
                                  调整 {r.op_changed}/{r.op_total} 道
                                </div>
                              )}
                            </>
                          ),
                        'status',
                      ],
                      [
                        hasActual ? '交付状态' : '预计交付',
                        (r) =>
                          r.after ? T.delivery_risk_label(r.after.risk, r.after.delivery_source) : '已退出本次试调',
                        'status',
                      ],
                      [
                        '超期（小时）',
                        (r) => {
                          if (!r.after || r.due_state === 'unspecified') return '不适用';
                          if (r.after.delay_hours === null || r.after.delay_hours === undefined) return '暂无数据';
                          const delay = WorkbenchFormat.hoursWithTitle(r.after.delay_hours, { unit: false });
                          return <span title={delay.title}>{delay.text}</span>;
                        },
                        'qty',
                      ],
                      [
                        DELAY_DIAGNOSIS_SECTION_LABELS.title,
                        (r) =>
                          r.after && r.after.delay_diagnosis ? (
                            <div className="wb-delay-diag-cell">
                              <DelayDiagnosisSummary diagnosis={r.after.delay_diagnosis} />
                              <details className="wb-delay-diag-expand">
                                <summary>{DELAY_DIAGNOSIS_SECTION_LABELS.title}</summary>
                                <DelayDiagnosisPanel
                                  diagnosis={r.after.delay_diagnosis}
                                  onNavigateTarget={(target) => onNavigate(target.view, target.context)}
                                />
                              </details>
                            </div>
                          ) : (
                            '—'
                          ),
                        'name',
                      ],
                    ]}
                  />
                )}
              </>
            );
          })()}
        {tab === 'capacity' &&
          (() => {
            const common = data.capacity.resource_common;
            const kinds = ['machine', 'operator'];
            const gapKinds = kinds.filter((kind) => common[kind].issues.length > 0);
            const drawableLanes = TrialGantt.drawableResourceLanes(data.tasks);
            return (
              <>
                <details>
                  <summary>资源统计范围与班表来源</summary>
                  <p>创建草稿时保存的班表，包含原安排和当前试调涉及的设备、人员。</p>
                  <p>
                    资源统计从 {WorkbenchFormat.dateTime(data.capacity.start, { seconds: true, fractions: true })} 至{' '}
                    {WorkbenchFormat.dateTime(data.capacity.end, { seconds: true, fractions: true })}，结束时刻不计入。
                  </p>
                </details>
                <div className="tt-summary" aria-label="资源汇总状态">
                  {kinds.map((kind) => {
                    const summary = common[kind];
                    return (
                      <div key={kind}>
                        <span>{T.resource_kinds[kind]}汇总状态</span>
                        <strong>{T.resource_states[summary.state]}</strong>
                        {summary.unknown_workload_count > 0 && (
                          <small>未记永久资源身份 {U.number(summary.unknown_workload_count)} 项</small>
                        )}
                      </div>
                    );
                  })}
                </div>
                {gapKinds.length > 0 && (
                  <div className="tt-notice" role="status" aria-label="资源资料缺口说明">
                    {gapKinds.map((kind) => {
                      const summary = common[kind];
                      return (
                        <div key={kind}>
                          <strong>
                            {T.resource_kinds[kind]}（{T.resource_states[summary.state]}）
                          </strong>
                          {summary.issues.map((issue, index) => (
                            <div key={issue.code + ':' + index}>{issue.message}</div>
                          ))}
                        </div>
                      );
                    })}
                  </div>
                )}
                <U.Table
                  label="资源占用"
                  rows={data.capacity.resources}
                  rowKey={(r) => r.resource_type + ':' + r.resource_ref}
                  columns={[
                    [
                      '资源',
                      (r) => {
                        const label = T.resource_kinds[r.resource_type] + ' ' + name(r.resource_ref);
                        return drawableLanes[r.resource_type].has(r.resource_ref) ? (
                          <U.Button
                            data-wb-print-value
                            icon="arrow-right"
                            onClick={() => onFocusGantt({ mode: r.resource_type, groupId: r.resource_ref })}
                          >
                            {label}
                          </U.Button>
                        ) : (
                          <span>{label}</span>
                        );
                      },
                      'name',
                    ],
                    ['可排（小时）', (r) => U.number(r.window_metrics.available_hours), 'qty'],
                    ['班内已占（小时）', (r) => U.number(r.window_metrics.occupied_hours), 'qty'],
                    ['占用比例', (r) => U.percent(r.window_metrics.utilization_ratio), 'qty'],
                    ['班内排程冲突（小时）', (r) => U.number(r.window_metrics.overlap_hours), 'qty'],
                    ['详情', (r) => <Calendar resource={r} />, 'actions'],
                  ]}
                />
              </>
            );
          })()}
        {tab === 'history' && (
          <>
            <U.Table
              label="调整记录"
              rows={historyRows}
              rowKey={(r) => r.change_ref}
              columns={[
                ['记录时间', (r) => U.timeLabel(r.recorded_at), 'time'],
                ['记录人', (r) => r.local_operator, 'name'],
                ['调整工序', (r) => taskButton(r.task_ref), 'code'],
                ['调整前', (r) => arrangement(r.before), 'time'],
                ['调整后', (r) => arrangement(r.after), 'time'],
                [
                  '顺延后道',
                  (r) =>
                    r.cascaded.length > 0 ? (
                      <details>
                        <summary>同步顺延 {r.cascaded.length} 道</summary>
                        <ul className="tt-cascaded-list">
                          {r.cascaded.map((item) => (
                            <li key={item.task_ref}>
                              {taskButton(item.task_ref)}
                              <div className="tt-muted">
                                {exactTime(item.before.start)} 至 {exactTime(item.before.end)} →{' '}
                                {exactTime(item.after.start)} 至 {exactTime(item.after.end)}
                              </div>
                            </li>
                          ))}
                        </ul>
                      </details>
                    ) : (
                      '无'
                    ),
                  'actions',
                ],
                ['当时约束', (r) => T.trial_constraint_status(r.validation.constraints_status), 'status'],
                [
                  '记录依据',
                  (r) => (
                    <details>
                      <summary>编号</summary>
                      <div className="tt-ref">{r.change_ref}</div>
                      <div className="tt-ref">{r.task_ref}</div>
                    </details>
                  ),
                  'actions',
                ],
              ]}
            />
          </>
        )}
        {tab === 'issues' && (
          <>
            <p>约束检查：{T.trial_constraint_status(data.validation.constraints_status)}</p>
            {data.validation.issues.length > 0 && (
              <U.Issues
                rows={data.validation.issues}
                subjects={C.taskIndexes(
                  data.tasks,
                  data.unplanned_operations,
                  c.preparation_common.closed_out_operations,
                )}
                layout="table"
                onLocate={(ref) => onSelect(ref, { side: 'current' })}
              />
            )}
          </>
        )}
        {tab === 'tasks' &&
          (() => {
            const hasAnchored = data.tasks.some(C.hasValidExecutionAnchor);
            return (
              <U.Table
                label="全部工序安排"
                rows={data.tasks}
                rowKey={(t) => t.task_ref}
                size={50}
                columns={[
                  [
                    '批次 / 工序',
                    (t) => (
                      <U.Button
                        className="btn wb-code-btn"
                        data-wb-print-value
                        icon="arrow-right"
                        onClick={() => onSelect(t.task_ref, { side: 'current' })}
                      >
                        {t.batch_id + ' · ' + t.process_label + ' ' + t.sequence}
                      </U.Button>
                    ),
                    'code',
                  ],
                  ['分件', (t) => t.piece_id || T.shared_operation, 'name'],
                  ['目标量', (t) => U.number(t.quantity), 'qty'],
                  ['设备 / 人员', (t) => arrangementExecutor(t), 'name'],
                  [hasAnchored ? '开工时间' : '预计开工', (t) => exactTime(t.start), 'time'],
                  [hasAnchored ? '完工时间' : '预计完工', (t) => exactTime(t.end), 'time'],
                  [
                    '变更',
                    (t) => (
                      <>
                        {T.trial_change_kinds[t.change_kind]}
                        {t.machine_change_pending && <div className="tt-muted">{T.trial_machine_change_pending}</div>}
                      </>
                    ),
                    'status',
                  ],
                ]}
              />
            );
          })()}
        {tab === 'unplanned' && (
          <U.Table
            label="未安排工序"
            rows={data.unplanned_operations}
            rowKey={(r) => r.operation_ref}
            columns={[
              [
                '工序顺序',
                (r) => (
                  <>
                    {r.sequence}
                    <br />
                    {r.batch_id + ' · ' + r.process_label}
                  </>
                ),
                'code',
              ],
              ['分件', (r) => r.piece_id || T.shared_operation, 'name'],
              ['原因', (r) => r.reason.message, 'name'],
              ['编号', (r) => <WorkbenchReference value={r.operation_ref} label="工序编号" />, 'code'],
            ]}
          />
        )}
      </div>
    </section>
  );
}
const TrialResults = { Summary, Results, Preparation };
export { TrialResults, Summary, Results, Preparation };
export default TrialResults;
