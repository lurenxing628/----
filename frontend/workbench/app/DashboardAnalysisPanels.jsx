import React from './shared/runtime/react.js';
import { Button, Issues, ErrorBox, EmptyState } from './ResourceControls.jsx';
import M from './DashboardTimelineModel.js';
import T from './WorkbenchTerms.js';
import DashboardTimeline from './DashboardTimeline.jsx';
import { useQuery } from './shared/session/query.js';
import { read as readAnalysis, isMachineTask } from './DashboardAnalysisAPI.js';
import DashboardPanels from './DashboardPanels.jsx';
import { number, risk } from './DashboardCandidatePanels.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import { DelayDiagnosisSummary } from './WorkbenchDelayDiagnosis.jsx';

const display = (v) => (v === null || v === undefined ? '未知' : typeof v === 'number' ? number(v) : String(v));
const resourceLocalIssues = (issues) => issues.filter((i) => !DashboardPanels.isCalendarLimitIssue(i));

// disabled：所在分区的动作锁（值班台列表或本节正在重读，屏上是上一次读回的分析），选批、对比与跳转等读回后再做。
function Batch({ row, selected, disabled, onSelect }) {
  return (
    <Button
      data-wb-print-value
      reasonDisplay="inline"
      className="mini"
      icon="search"
      data-analysis-select-batch={row.batch_ref}
      aria-pressed={selected === row.batch_ref}
      disabled={disabled}
      onClick={() => onSelect(row.batch_ref)}
    >
      {row.batch_id}
    </Button>
  );
}

function Delivery({ data, selected, disabled, onSelect, onCompare }) {
  const hasActual = data.deliveries.some(T.is_actual_delivery);
  return (
    <>
      <section aria-label="影响批次">
        <div className="dy-heading">
          <h3>影响批次</h3>
          <Button reasonDisplay="inline" icon="git-compare-arrows" disabled={disabled} onClick={onCompare}>
            对比候选方案
          </Button>
        </div>
        <div className="wb-table-frame dy-scroll" data-sticky-head>
          <table className="wb-table dy-analysis-table">
            <caption className="wb-sr-only">影响批次交付</caption>
            <thead>
              <tr>
                <th scope="col">批次 / 零件</th>
                <th scope="col">交期</th>
                <th scope="col">工序安排 / {T.finish_label(hasActual)}</th>
                <th scope="col">交付判断</th>
                <th scope="col">优先级</th>
              </tr>
            </thead>
            <tbody>
              {data.deliveries.map((row) => {
                const actual = T.is_actual_delivery(row);
                return (
                  <tr
                    key={row.batch_ref}
                    data-analysis-delivery={row.batch_ref}
                    data-selected={selected === row.batch_ref}
                  >
                    <td>
                      <Batch row={row} selected={selected} disabled={disabled} onSelect={onSelect} />
                      <small>{display(row.part_label)}</small>
                    </td>
                    <td>{T.due_date(row.due_date, row.due_state, row.due_issue)}</td>
                    <td>
                      {T.delivery_completion_label(row)}
                      {row.planned_finish && (
                        <div>
                          {actual
                            ? '报工确认完工：' + M.timeLabel(row.planned_finish)
                            : M.timeLabel(row.planned_finish)}
                        </div>
                      )}
                      {!actual && row.partial_planned_finish && (
                        <small>
                          {T.arrangement_labels.partial_finish}：{M.timeLabel(row.partial_planned_finish)}
                        </small>
                      )}
                      {!actual && row.unscheduled_operation_count > 0 && (
                        <small>
                          {T.missing_arrangements(
                            row.ordinary_unscheduled_operation_count,
                            row.deferred_operation_count,
                          )}
                        </small>
                      )}
                    </td>
                    <td>
                      {risk(row)}
                      <DelayDiagnosisSummary diagnosis={row.delay_diagnosis} />
                    </td>
                    <td>{T.batch_priorities[row.priority] || '未知'}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
        {!data.deliveries.length && <EmptyState kind="empty" title="当前正式计划没有批次交付记录。" />}
      </section>
    </>
  );
}

function Downtime({ data, selected, disabled, onSelect }) {
  return (
    <>
      <DashboardTimeline data={data} mode="downtime" selectedBatch={selected} disabled={disabled} onSelect={onSelect} />
      <section aria-label="直接重叠工序">
        <h3>直接重叠的工序</h3>
        <div className="wb-table-frame dy-scroll" data-sticky-head>
          <table className="wb-table dy-analysis-table">
            <caption className="wb-sr-only">直接重叠的工序</caption>
            <thead>
              <tr>
                <th scope="col">批次 / 工序</th>
                <th scope="col">原计划开始</th>
                <th scope="col">原计划结束</th>
                <th scope="col">重叠时间</th>
              </tr>
            </thead>
            <tbody>
              {data.overlaps.map((row) => {
                // 起止写到秒：与停机交界只差几秒的工序也能看出为什么算重叠。
                const range = WorkbenchFormat.rangeParts(row.source.planned_start, row.source.planned_end);
                return (
                  <tr key={row.task_ref} data-overlap-task={row.task_ref} data-selected={selected === row.batch_ref}>
                    <td>
                      <Batch row={row} selected={selected} disabled={disabled} onSelect={onSelect} />
                      <small>{row.process_label}</small>
                    </td>
                    <td>{range.startExact}</td>
                    <td>{range.endExact}</td>
                    <td>{number(row.source.overlap_hours)} 小时</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
        {!data.overlaps.length && <EmptyState kind="empty" title="当前时间范围内没有计划与停机重叠。" />}
      </section>
      <section aria-label="停机登记依据">
        <h3>登记依据</h3>
        {data.downtimes.map((row) => {
          const range = WorkbenchFormat.rangeParts(row.start, row.end);
          return (
            <dl className="dy-facts" key={row.downtime_ref}>
              <div>
                <dt>设备</dt>
                <dd>{display(row.machine_label)}</dd>
              </div>
              <div>
                <dt>停机原因</dt>
                <dd>{T.downtime_reasons[row.reason_code]}</dd>
              </div>
              <div>
                <dt>原因说明</dt>
                <dd>{row.reason || '未填写'}</dd>
              </div>
              <div>
                <dt>开始 / 结束</dt>
                <dd title={range.title}>
                  {range.startText} / {range.endText}
                </dd>
              </div>
              <div>
                <dt>登记时间</dt>
                <dd>{M.timeLabel(row.recorded_at)}</dd>
              </div>
            </dl>
          );
        })}
      </section>
    </>
  );
}

function Material({ data }) {
  const p = data.pending;
  return (
    <section aria-label="待排批次与齐套日期">
      <h3>待排批次与齐套日期</h3>
      <div className="dy-context">
        待排 {number(p.count)} 批 · 本页 {p.items.length} 批 · 已确认待排 {p.known_count} 批
      </div>
      <div className="wb-table-frame dy-scroll" data-sticky-head>
        <table className="wb-table dy-analysis-table">
          <caption className="wb-sr-only">待排批次与齐套日期</caption>
          <thead>
            <tr>
              <th scope="col">批次 / 零件</th>
              <th scope="col">数量</th>
              <th scope="col">交期</th>
              <th scope="col">齐套状态</th>
              <th scope="col">齐套日期</th>
            </tr>
          </thead>
          <tbody>
            {p.items.map((row) => (
              <tr key={row.batch_ref} data-pending-batch={row.batch_ref}>
                <td>
                  <b>{row.batch_id}</b>
                  <small>{display(row.part_label)}</small>
                </td>
                <td>{display(row.quantity)}</td>
                <td>{T.due_date(row.due_date)}</td>
                <td>{T.ready_statuses[row.ready_status] || '未知'}</td>
                <td>{display(row.ready_date)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {!p.items.length && (
        <EmptyState kind="empty" title={p.count === 0 ? '当前没有待排批次。' : '当前页没有待排批次。'} />
      )}
      <div className="dy-context">
        当前范围：全部待排批次 ·
        齐套检查和缺设备人员的规则在「执行排产」里按本次选择设定，已保存候选方案的规则见「方案对比」。
      </div>
    </section>
  );
}

function effectiveHoursText(hours) {
  if (hours.basis === 'not_currently_evaluated') return '不适用';
  if (hours.effective_processing_hours !== null) return number(hours.effective_processing_hours) + ' 小时';
  if (hours.unknown_hour_reports > 0) {
    const known = hours.known_effective_processing_hours;
    if (known !== null && known !== undefined) {
      return '已知小计 ' + number(known) + ' 小时（另有 ' + hours.unknown_hour_reports + ' 条待补）';
    }
    return '未知（另有 ' + hours.unknown_hour_reports + ' 条待补）';
  }
  return '未知';
}

function Actual({ data, disabled, navigate }) {
  const tasks = new Map(data.tasks.map((task) => [task.task_ref, task]));
  return (
    <section aria-label="工序执行偏差">
      <h3>工序报工与定额对照</h3>
      <div className="wb-table-frame dy-scroll" data-sticky-head>
        <table className="wb-table dy-analysis-table">
          <caption className="wb-sr-only">工序执行偏差</caption>
          <thead>
            <tr>
              <th scope="col">批次 / 工序</th>
              <th scope="col">定额工时（小时）</th>
              <th scope="col">有效工时（小时）</th>
              <th scope="col">超耗判断</th>
              <th scope="col">现场记录</th>
            </tr>
          </thead>
          <tbody>
            {data.execution.map((row) => {
              const source = row.source,
                task = tasks.get(source.task_ref),
                hours = source.hours,
                hoursNotEvaluated = hours.basis === 'not_currently_evaluated',
                context = { plan_ref: data.plan.plan_ref, task_ref: task.task_ref, operation_ref: task.operation_ref };
              return (
                <tr key={source.task_ref}>
                  <td>{task.batch_id + ' · ' + task.process_label}</td>
                  <td>{hoursNotEvaluated ? '不适用' : number(hours.quota_processing_hours) + ' 小时'}</td>
                  <td>{effectiveHoursText(hours)}</td>
                  <td>
                    {hoursNotEvaluated
                      ? '不适用'
                      : hours.overrun === true
                        ? '已确认超耗'
                        : hours.overrun === false
                          ? '未超耗'
                          : '暂无数据'}
                  </td>
                  <td>
                    <Button
                      reasonDisplay="inline"
                      icon="square-pen"
                      disabled={disabled}
                      onClick={() => navigate({ view: 'field', context, enabled: true })}
                    >
                      现场记录
                    </Button>
                    <Button
                      reasonDisplay="inline"
                      icon="chart-gantt"
                      disabled={disabled}
                      onClick={() => navigate({ view: 'fieldgantt', context, enabled: true })}
                    >
                      现场实际甘特
                    </Button>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </section>
  );
}

// 读取说明按 code 与 message 认同一条。
const issueKey = (issue) => issue.code + '\0' + issue.message;
// ownedIssues 是上层已展示的读取说明（顶部汇总或外层分区）：本节只紧跟出错提示列出新增的说明，
// 并把两者合并后的 shownIssues 交给 render，嵌套分区（资源逐日明细）再扣除它；逐日自己的说明仍在对应日期行显示。
// 本节重读期间屏上接着显示上一次读回的一页（keep 同一分区与计划）；disabled 是外层读取正在重读。
// 选批、对比、钻取、翻页与改页大小都依赖读取身份：外层重读或本节读取还没读回当前结果时一律禁用（locked，随 render 交给分区内容）。
// 刷新本节只在外层重读期间禁用：本节读取出错、外层已读回时照常可点重试。
function Section({
  section,
  planRef,
  resourceRef,
  locateBatchRef,
  snapshotRef,
  enabled = true,
  disabled,
  label,
  ownedIssues,
  render,
}) {
  // 同一计划、同一时间轴快照内本页设备工序批次与已答复没有设备安排（整批待料、纯外协）的批次统一缓存；
  // 换计划、外层快照或时间轴快照自动失效，刷新、改页大小或出错清空重来。
  const timelineCache = React.useRef(null);
  const base = React.useMemo(
    () => ({
      section,
      page: 1,
      size: 20,
      ...(resourceRef ? { resource_ref: resourceRef } : {}),
      ...(locateBatchRef ? { locate_batch_ref: locateBatchRef } : {}),
    }),
    [section, planRef, resourceRef, locateBatchRef],
  );
  const [paging, setPaging] = React.useState(() => ({ base, snapshotRef, query: base }));
  const query = React.useMemo(() => {
    if (paging.base === base && paging.snapshotRef === snapshotRef) return paging.query;
    const cached = timelineCache.current;
    // An in-page task selection keeps this read identity and its mounted timeline focus.
    if (
      section === 'timeline' &&
      cached &&
      cached.planRef === planRef &&
      cached.snapshotRef === snapshotRef &&
      cached.query.size === paging.query.size
    ) {
      if (cached.batches.has(locateBatchRef) || cached.unlocated.has(locateBatchRef)) return cached.query;
      // 未命中缓存的新定位请求续用当前时间轴快照与页码，使服务端跨秒保票且在未定位时停留在当前页。
      if (locateBatchRef)
        return {
          ...base,
          page: cached.result.data.pagination.number,
          size: paging.query.size,
          snapshot_ref: cached.timelineSnapshotRef,
        };
    }
    return { ...base, size: paging.query.size };
  }, [base, paging, snapshotRef]);
  const cached = timelineCache.current;
  const reusedResult = cached && cached.query === query ? cached.result : null;
  const read = useQuery(
    (signal) => (reusedResult ? Promise.resolve(reusedResult) : readAnalysis(planRef, signal, query)),
    [planRef, query, snapshotRef],
    { enabled, keep: section + ':' + planRef },
  );
  const result = read.result || reusedResult,
    loading = read.loading && !reusedResult;
  const data = result && result.data,
    shownResult = reusedResult || read.shown,
    displayData = shownResult && shownResult.data;
  const locked = disabled || loading || !result;
  React.useEffect(() => {
    if (section !== 'timeline') return;
    if (read.error) {
      timelineCache.current = null;
      return;
    }
    if (!read.result) return;
    const prev = timelineCache.current;
    if (prev && prev.result === read.result) return;
    const timelineSnapshotRef = read.result.meta.snapshot_ref,
      pageData = read.result.data;
    const unlocated =
      prev &&
      prev.planRef === planRef &&
      prev.snapshotRef === snapshotRef &&
      prev.timelineSnapshotRef === timelineSnapshotRef
        ? prev.unlocated
        : new Set();
    if (pageData.located_batch === false) unlocated.add(query.locate_batch_ref);
    // 本页上有设备工序的批次与本快照内已答复没有设备安排的批次：同一快照下再选它们沿用本页，不重发定位。
    timelineCache.current = {
      planRef,
      snapshotRef,
      timelineSnapshotRef,
      query,
      result: read.result,
      batches: new Set(pageData.tasks.filter(isMachineTask).map((task) => task.batch_ref)),
      unlocated,
    };
  }, [read.result, read.error, query, planRef, section, snapshotRef]);
  // 只认当前读取身份的结果：换批次的读取进行中时屏上保留的旧页不代表新选择；
  // 同一时间轴快照内已答复过没有设备安排的批次，再选它（或手动翻页后）沿用本页，照常提示。
  const unlocated =
    section === 'timeline' &&
    !!locateBatchRef &&
    !!data &&
    ((data.located_batch === false && query.locate_batch_ref === locateBatchRef) ||
      (!!cached &&
        cached.planRef === planRef &&
        cached.snapshotRef === snapshotRef &&
        cached.timelineSnapshotRef === result.meta.snapshot_ref &&
        cached.unlocated.has(locateBatchRef)));
  function reload() {
    timelineCache.current = null;
    setPaging({ base, snapshotRef, query: { ...base, size: query.size } });
  }
  function page(number) {
    const next = { ...query, page: number, snapshot_ref: result.meta.snapshot_ref };
    delete next.locate_batch_ref;
    setPaging({ base, snapshotRef, query: next });
  }
  function size(value) {
    timelineCache.current = null;
    setPaging({ base, snapshotRef, query: { ...base, size: value } });
  }
  if (!enabled) return null;
  const shown = new Set(ownedIssues.map(issueKey)),
    sectionIssues = [];
  if (displayData)
    for (const issue of displayData.issues)
      if (!shown.has(issueKey(issue))) {
        shown.add(issueKey(issue));
        sectionIssues.push(issue);
      }
  return (
    <section
      data-analysis-section={section}
      data-analysis-section-ready={!!data && !loading && !read.error}
      aria-busy={loading}
    >
      <div className="dy-heading">
        <h3>{label}</h3>
        <Button
          reasonDisplay="inline"
          icon="refresh-cw"
          aria-label={'刷新' + label}
          busy={loading}
          disabled={disabled}
          onClick={reload}
        >
          刷新
        </Button>
      </div>
      <ErrorBox error={read.error} />
      <Issues issues={sectionIssues} />
      {loading && <p role="status">正在读取{label}。</p>}
      {displayData && (
        <>
          {render(displayData, ownedIssues.concat(sectionIssues), shownResult.meta.snapshot_ref, unlocated, locked)}
          <DashboardPanels.Pager
            page={displayData.pagination}
            busy={locked}
            onPage={page}
            onSize={size}
            label={label}
          />
        </>
      )}
    </section>
  );
}

// snapshotRef 是外层压力分区屏上这份数据的读取身份：刷新值班台或刷新压力分区读回了新身份，已展开的逐日明细随之重读一次；身份没变不重读。
// disabled 是外层压力分区的动作锁：外层还没读回当前结果时逐日明细的翻页同样禁用。
function ResourceDays({ planRef, resourceRef, snapshotRef, enabled, disabled, ownedIssues }) {
  return (
    <Section
      section="resource_days"
      planRef={planRef}
      resourceRef={resourceRef}
      snapshotRef={snapshotRef}
      enabled={enabled}
      disabled={disabled}
      label="资源逐日明细"
      ownedIssues={ownedIssues}
      render={(data) => (
        <>
          <div className="wb-table-frame dy-scroll" data-sticky-head>
            <table className="wb-table dy-analysis-table">
              <caption className="wb-sr-only">资源逐日明细</caption>
              <thead>
                <tr>
                  <th scope="col">日期 / 范围</th>
                  <th scope="col">可排时长（小时）</th>
                  <th scope="col">班内已占（小时）</th>
                  <th scope="col">占用比例</th>
                  <th scope="col">{T.resource_metric_labels.outside_calendar_hours + '（小时）'}</th>
                  <th scope="col">资料状态</th>
                </tr>
              </thead>
              <tbody>
                {data.resources.flatMap((resource) =>
                  resource.days.map((day) => {
                    const range = WorkbenchFormat.rangeParts(day.start, day.end);
                    return (
                      <tr key={day.date} data-resource-day={day.date}>
                        <td>
                          {day.date}
                          <small title={range.title}>
                            {range.startText} / {range.endText}
                          </small>
                        </td>
                        <td>{number(day.available_hours)}</td>
                        <td>{number(day.occupied_hours)}</td>
                        <td>{WorkbenchFormat.percent(day.utilization_ratio)}</td>
                        <td>{number(day.outside_calendar_hours)}</td>
                        <td>
                          {T.resource_states[day.state]}
                          <Issues issues={resourceLocalIssues(day.issues)} />
                        </td>
                      </tr>
                    );
                  }),
                )}
              </tbody>
            </table>
          </div>
          {data.pagination.total === 0 && <EmptyState kind="empty" title="当前资源没有逐日资料。" />}
        </>
      )}
    />
  );
}

function PressureDetails({ resource, planRef, snapshotRef, shownIssues, disabled }) {
  const [open, setOpen] = React.useState(false),
    w = resource.window_metrics;
  return (
    <details onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary>计算与资料</summary>
      <dl className="dy-facts">
        <div>
          <dt>班内工序总工时（小时）</dt>
          <dd>
            {number(w.summed_load_hours)}
            {w.summed_load_hours === null &&
              w.span_summed_hours !== null &&
              `（全时段 ${number(w.span_summed_hours)}）`}
          </dd>
        </div>
        <div>
          <dt>班内冲突时长（小时）</dt>
          <dd>{number(w.overlap_hours)}</dd>
        </div>
        <div>
          <dt>工序合计占用比例</dt>
          <dd>{WorkbenchFormat.percent(w.demand_ratio)}</dd>
        </div>
        <div>
          <dt>资料状态</dt>
          <dd>
            {T.resource_states[w.state]}
            {w.unknown_days > 0 &&
              ' · ' +
                w.unknown_days +
                (w.issues.some(DashboardPanels.isCalendarLimitIssue) ? ' 天班表未读取' : ' 天班表未记录')}
          </dd>
        </div>
      </dl>
      <Issues issues={resourceLocalIssues(w.issues)} />
      <ResourceDays
        planRef={planRef}
        resourceRef={resource.resource_ref}
        snapshotRef={snapshotRef}
        enabled={open}
        disabled={disabled}
        ownedIssues={shownIssues}
      />
    </details>
  );
}

// 资源压力明细只读本分区自己的分析读取 analysis；shownIssues 是上层已经展示过的读取说明，交给逐日明细扣除；
// snapshotRef 是这次读取的身份，交给逐日明细跟着重读。
function Pressure({ analysis, shownIssues, snapshotRef, disabled, navigate }) {
  const common = analysis.resource_common,
    rows = analysis.resources,
    scopeRange = analysis.time_scope
      ? WorkbenchFormat.rangeParts(analysis.time_scope.range_start, analysis.time_scope.range_end)
      : null;
  return (
    <section aria-label="资源压力">
      <div className="dy-heading">
        <h3>正式计划资源压力</h3>
        {analysis.plan && (
          <Button
            reasonDisplay="inline"
            icon="arrow-right"
            disabled={disabled}
            onClick={() => navigate({ view: 'gantt', context: { plan_ref: analysis.plan.plan_ref }, enabled: true })}
          >
            计划甘特
          </Button>
        )}
      </div>
      {!rows.length ? (
        <EmptyState
          kind="empty"
          title={
            analysis.pressure.state === 'unavailable' ? '资源压力暂时无法计算。' : '当前正式计划没有资源占用数据。'
          }
        />
      ) : (
        <div className="wb-table-frame dy-scroll" data-sticky-head>
          <table className="wb-table dy-resource">
            <caption className="wb-sr-only">正式计划资源压力</caption>
            <thead>
              <tr>
                <th scope="col">资源</th>
                <th scope="col">可排总时长（小时）</th>
                <th scope="col">班内已占（小时）</th>
                <th scope="col">占用比例</th>
                <th scope="col">总冲突时长（小时）</th>
                <th scope="col">{T.resource_metric_labels.outside_calendar_hours + '（小时）'}</th>
                <th scope="col">详情</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => {
                const w = r.window_metrics;
                return (
                  <tr key={r.kind + r.resource_ref} data-resource-ref={r.resource_ref}>
                    <td>
                      <b>{r.label || '名称未填写'}</b>
                      <div className="dy-muted">
                        {T.resource_kinds[r.kind]} · {DashboardPanels.value(w.operation_count)} 道工序
                      </div>
                    </td>
                    <td>{number(w.available_hours)}</td>
                    <td>
                      {number(w.occupied_hours)}
                      {w.occupied_hours === null && w.span_occupied_hours !== null && (
                        <div className="dy-muted">全时段 {number(w.span_occupied_hours)}</div>
                      )}
                    </td>
                    <td>{WorkbenchFormat.percent(w.utilization_ratio)}</td>
                    <td>{number(w.overlap_span_hours)}</td>
                    <td>{number(w.outside_calendar_hours)}</td>
                    <td>
                      <PressureDetails
                        resource={r}
                        planRef={analysis.plan.plan_ref}
                        snapshotRef={snapshotRef}
                        shownIssues={shownIssues}
                        disabled={disabled}
                      />
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      <details className="dy-evidence">
        <summary>统计范围与计算说明</summary>
        {scopeRange && (
          <p title={scopeRange.title}>
            统计时段：{scopeRange.startText} 至 {scopeRange.endText}。
          </p>
        )}
        {common && (
          <p>
            {common.calendar_state === 'unavailable'
              ? `本次未读取完整正式计划班表，包含 ${common.cohort.length} 项设备、人员。`
              : `使用本次读取的正式计划班表，包含 ${common.cohort.length} 项设备、人员。`}
          </p>
        )}
        <p>设备：按单台班表计算可排时长与占用时间；同一台设备同一时间排了多道工序，重叠部分计入冲突时长。</p>
        <p>
          人员：可排时长与占用时间按最多同时看机台数折算，允许范围内的多机并行不算冲突，超出看机上限才计入冲突时长；已报工的历史并行不计冲突。
        </p>
        <p>非工作时段时长：包含排程跨过的休息与夜间等待，以及非工作时段内的现场报工。</p>
      </details>
    </section>
  );
}

// ownedIssues 是顶部汇总已展示的读取说明，各分区只补列自己新增的说明。
// disabled 是值班台列表正在重读：各分区照常显示；选批、对比候选、跳转与翻页按各分区的动作锁（外层重读或本节还没读回）禁用。
function Workspace({ data, snapshotRef, category, selected, disabled, onSelect, onCompare, navigate, ownedIssues }) {
  const planRef = data.plan && data.plan.plan_ref,
    section = ['actual', 'downtime', 'material'].includes(category) ? category : 'delivery';
  const labels = {
    delivery: '批次交付明细',
    actual: '工序执行明细',
    downtime: '停机影响明细',
    material: '待排齐套明细',
  };
  return (
    <>
      <Section
        section={section}
        planRef={planRef}
        snapshotRef={snapshotRef}
        disabled={disabled}
        label={labels[section]}
        ownedIssues={ownedIssues}
        render={(analysis, _shownIssues, _snapshotRef, _unlocated, locked) =>
          section === 'material' ? (
            <Material data={analysis} />
          ) : !analysis.plan ? (
            <EmptyState kind="empty" title="当前没有可分析的正式计划。" />
          ) : section === 'actual' ? (
            <Actual data={analysis} disabled={locked} navigate={navigate} />
          ) : section === 'downtime' ? (
            <Downtime data={analysis} selected={selected} disabled={locked} onSelect={onSelect} />
          ) : (
            <Delivery data={analysis} selected={selected} disabled={locked} onSelect={onSelect} onCompare={onCompare} />
          )
        }
      />
      {section === 'delivery' && data.plan && (
        <Section
          section="timeline"
          planRef={planRef}
          snapshotRef={snapshotRef}
          disabled={disabled}
          locateBatchRef={selected}
          label="计划时间轴工序"
          ownedIssues={ownedIssues}
          render={(analysis, _shownIssues, _snapshotRef, unlocated, locked) => (
            <DashboardTimeline
              data={analysis}
              selectedBatch={selected}
              unlocated={unlocated}
              disabled={locked}
              onSelect={onSelect}
            />
          )}
        />
      )}
      {!['material', 'actual'].includes(section) && (
        <Section
          section="pressure"
          planRef={planRef}
          snapshotRef={snapshotRef}
          disabled={disabled}
          label="资源压力明细"
          ownedIssues={ownedIssues}
          render={(analysis, shownIssues, pressureSnapshotRef, _unlocated, locked) => (
            <Pressure
              analysis={analysis}
              shownIssues={shownIssues}
              snapshotRef={pressureSnapshotRef}
              disabled={locked}
              navigate={navigate}
            />
          )}
        />
      )}
    </>
  );
}

const DashboardAnalysisPanels = { Workspace };

export { DashboardAnalysisPanels, Workspace };
export default DashboardAnalysisPanels;
