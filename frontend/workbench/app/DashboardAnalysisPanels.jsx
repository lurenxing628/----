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

const display = v => v === null || v === undefined ? '未知' : typeof v === 'number' ? number(v) : String(v);
// Hour columns carry the unit in their header; cells show the number only.
const hoursValue = v => WorkbenchFormat.number(v, 2);
const resourceLocalIssues = issues => issues.filter(i => !DashboardPanels.isCalendarLimitIssue(i));

function Batch({ row, selected, onSelect }) {
  return <Button data-wb-print-value reasonDisplay="inline" className="mini" icon="search" data-analysis-select-batch={row.batch_ref}
    aria-pressed={selected === row.batch_ref} onClick={() => onSelect(row.batch_ref)}>{row.batch_id}</Button>;
}

function Delivery({ data, selected, onSelect, onCompare }) {
  const hasActual = data.deliveries.some(T.is_actual_delivery);
  return <>
    <section aria-label="影响批次"><div className="dy-heading"><h3>影响批次</h3><Button reasonDisplay="inline" icon="git-compare-arrows" onClick={onCompare}>对比候选方案</Button></div>
      <div className="dy-scroll"><table className="dy-analysis-table"><caption className="wb-sr-only">影响批次交付</caption><thead><tr><th scope="col">批次 / 零件</th><th scope="col">交期</th><th scope="col">工序安排 / {T.finish_label(hasActual)}</th><th scope="col">交付判断</th><th scope="col">优先级</th></tr></thead>
        <tbody>{data.deliveries.map(row => {
          const actual = T.is_actual_delivery(row);
          return <tr key={row.batch_ref} data-analysis-delivery={row.batch_ref} data-selected={selected === row.batch_ref}>
            <td><Batch row={row} selected={selected} onSelect={onSelect} /><small>{display(row.part_label)}</small></td><td>{T.due_date(row.due_date, row.due_state, row.due_issue)}</td>
            <td>{T.delivery_completion_label(row)}{row.planned_finish && <div>{actual ? '报工确认完工：' + M.timeLabel(row.planned_finish) : M.timeLabel(row.planned_finish)}</div>}
              {!actual && row.partial_planned_finish && <small>{T.arrangement_labels.partial_finish}：{M.timeLabel(row.partial_planned_finish)}</small>}{!actual && row.unscheduled_operation_count > 0 && <small>{T.missing_arrangements(row.ordinary_unscheduled_operation_count, row.deferred_operation_count)}</small>}</td>
            <td>{risk(row)}</td><td>{T.batch_priorities[row.priority] || '未知'}</td></tr>;
        })}</tbody></table></div>
      {!data.deliveries.length && <EmptyState kind="empty" title="当前正式计划没有批次交付记录。" />}
    </section>
  </>;
}

function Downtime({ data, selected, onSelect }) {
  return <>
    <DashboardTimeline data={data} mode="downtime" selectedBatch={selected} onSelect={onSelect} />
    <section aria-label="直接重叠工序"><h3>直接重叠的工序</h3><div className="dy-scroll"><table className="dy-analysis-table"><caption className="wb-sr-only">直接重叠的工序</caption><thead><tr><th scope="col">批次 / 工序</th><th scope="col">原计划开始</th><th scope="col">原计划结束</th><th scope="col">重叠时间</th></tr></thead>
      <tbody>{data.overlaps.map(row => <tr key={row.task_ref} data-overlap-task={row.task_ref} data-selected={selected === row.batch_ref}>
        <td><Batch row={row} selected={selected} onSelect={onSelect} /><small>{row.process_label}</small></td><td>{M.timeLabel(row.source.planned_start)}</td>
        <td>{M.timeLabel(row.source.planned_end)}</td><td>{number(row.source.overlap_hours)} 小时</td></tr>)}</tbody></table></div>
      {!data.overlaps.length && <EmptyState kind="empty" title="当前时间范围内没有计划与停机重叠。" />}
    </section>
    <section aria-label="停机登记依据"><h3>登记依据</h3>{data.downtimes.map(row => <dl className="dy-facts" key={row.downtime_ref}>
      <div><dt>设备</dt><dd>{display(row.machine_label)}</dd></div><div><dt>停机原因</dt><dd>{T.downtime_reasons[row.reason_code]}</dd></div><div><dt>原因说明</dt><dd>{row.reason || '未填写'}</dd></div>
      <div><dt>开始 / 结束</dt><dd>{WorkbenchFormat.dateTime(row.start, { seconds: true, fractions: true })} / {WorkbenchFormat.dateTime(row.end, { seconds: true, fractions: true })}</dd></div><div><dt>登记时间</dt><dd>{M.timeLabel(row.recorded_at)}</dd></div>
    </dl>)}</section>
  </>;
}

function Material({ data }) {
  const p = data.pending;
  return <section aria-label="待排批次与齐套日期"><h3>待排批次与齐套日期</h3><div className="dy-context">待排 {number(p.count)} 批 · 本页 {p.items.length} 批 · 已确认待排 {p.known_count} 批</div>
    <div className="dy-scroll"><table className="dy-analysis-table"><caption className="wb-sr-only">待排批次与齐套日期</caption><thead><tr><th scope="col">批次 / 零件</th><th scope="col">数量</th><th scope="col">交期</th><th scope="col">齐套状态</th><th scope="col">齐套日期</th></tr></thead><tbody>{p.items.map(row => <tr key={row.batch_ref} data-pending-batch={row.batch_ref}>
      <td><b>{row.batch_id}</b><small>{display(row.part_label)}</small></td><td>{display(row.quantity)}</td><td>{T.due_date(row.due_date)}</td>
      <td>{T.ready_statuses[row.ready_status] || '未知'}</td><td>{display(row.ready_date)}</td></tr>)}</tbody></table></div>
    {!p.items.length && <EmptyState kind="empty" title={p.count === 0 ? '当前没有待排批次。' : '当前页没有待排批次。'} />}
    <div className="dy-context">当前范围：全部待排批次 · 齐套检查和缺设备人员的规则在「执行排产」里按本次选择设定，已保存候选方案的规则见「方案对比」。</div>
  </section>;
}

function Actual({ data, navigate }) {
  const tasks = new Map(data.tasks.map(task => [task.task_ref, task]));
  return <section aria-label="工序执行偏差"><h3>工序报工与定额对照</h3><div className="dy-scroll"><table className="dy-analysis-table"><caption className="wb-sr-only">工序执行偏差</caption>
    <thead><tr><th scope="col">批次 / 工序</th><th scope="col">定额加工小时</th><th scope="col">有效加工小时</th><th scope="col">超耗判断</th><th scope="col">现场记录</th></tr></thead><tbody>{data.execution.map(row => {
      const source = row.source, task = tasks.get(source.task_ref), hours = source.hours, context = { plan_ref: data.plan.plan_ref, task_ref: task.task_ref, operation_ref: task.operation_ref };
      return <tr key={source.task_ref}><td>{task.batch_id + ' · ' + task.process_label}</td><td>{number(hours.quota_processing_hours)} 小时</td><td>{number(hours.effective_processing_hours)} 小时</td>
        <td>{hours.overrun === true ? '已确认超耗' : hours.overrun === false ? '未超耗' : '暂无数据'}</td><td><Button reasonDisplay="inline" icon="square-pen" onClick={() => navigate({ view: 'field', context, enabled: true })}>现场记录</Button>
          <Button reasonDisplay="inline" icon="chart-gantt" onClick={() => navigate({ view: 'fieldgantt', context, enabled: true })}>现场实际甘特</Button></td></tr>;
    })}</tbody></table></div></section>;
}

// 读取说明按 code 与 message 认同一条。
const issueKey = issue => issue.code + '\0' + issue.message;
// ownedIssues 是上层已展示的读取说明（顶部汇总或外层分区）：本节只紧跟出错提示列出新增的说明，
// 并把两者合并后的 shownIssues 交给 render，嵌套分区（资源逐日明细）再扣除它；逐日自己的说明仍在对应日期行显示。
function Section({ section, planRef, resourceRef, locateBatchRef, snapshotRef, enabled = true, label, ownedIssues, render }) {
  // 同一计划、同一时间轴快照内本页设备工序批次与已答复没有设备安排（整批待料、纯外协）的批次统一缓存；
  // 换计划、外层快照或时间轴快照自动失效，刷新、改页大小或出错清空重来。
  const timelineCache = React.useRef(null);
  const base = React.useMemo(() => ({
    section, page: 1, size: 20, ...(resourceRef ? { resource_ref: resourceRef } : {}),
    ...(locateBatchRef ? { locate_batch_ref: locateBatchRef } : {})
  }), [section, planRef, resourceRef, locateBatchRef]);
  const [paging, setPaging] = React.useState(() => ({ base, snapshotRef, query: base }));
  const query = React.useMemo(() => {
    if (paging.base === base && paging.snapshotRef === snapshotRef) return paging.query;
    const cached = timelineCache.current;
    // An in-page task selection keeps this read identity and its mounted timeline focus.
    if (section === 'timeline' && cached && cached.planRef === planRef && cached.snapshotRef === snapshotRef && cached.query.size === paging.query.size) {
      if (cached.batches.has(locateBatchRef) || cached.unlocated.has(locateBatchRef)) return cached.query;
      // 未命中缓存的新定位请求续用当前时间轴快照与页码，使服务端跨秒保票且在未定位时停留在当前页。
      if (locateBatchRef) return { ...base, page: cached.result.data.pagination.number, size: paging.query.size, snapshot_ref: cached.timelineSnapshotRef };
    }
    return { ...base, size: paging.query.size };
  }, [base, paging, snapshotRef]);
  const cached = timelineCache.current;
  const reusedResult = cached && cached.query === query ? cached.result : null;
  const read = useQuery(signal => reusedResult ? Promise.resolve(reusedResult) : readAnalysis(planRef, signal, query), [planRef, query, snapshotRef], { enabled, keep: section + ':' + planRef });
  const result = read.result || reusedResult, loading = read.loading && !reusedResult;
  const data = result && result.data, shownResult = reusedResult || read.shown, displayData = shownResult && shownResult.data;
  React.useEffect(() => {
    if (section !== 'timeline') return;
    if (read.error) { timelineCache.current = null; return; }
    if (!read.result) return;
    const prev = timelineCache.current;
    if (prev && prev.result === read.result) return;
    const timelineSnapshotRef = read.result.meta.snapshot_ref, pageData = read.result.data;
    const unlocated = prev && prev.planRef === planRef && prev.snapshotRef === snapshotRef && prev.timelineSnapshotRef === timelineSnapshotRef
      ? prev.unlocated : new Set();
    if (pageData.located_batch === false) unlocated.add(query.locate_batch_ref);
    // 本页上有设备工序的批次与本快照内已答复没有设备安排的批次：同一快照下再选它们沿用本页，不重发定位。
    timelineCache.current = {
      planRef, snapshotRef, timelineSnapshotRef, query, result: read.result,
      batches: new Set(pageData.tasks.filter(isMachineTask).map(task => task.batch_ref)),
      unlocated
    };
  }, [read.result, read.error, query, planRef, section, snapshotRef]);
  // 只认当前读取身份的结果：换批次的读取进行中时屏上保留的旧页不代表新选择；
  // 同一时间轴快照内已答复过没有设备安排的批次，再选它（或手动翻页后）沿用本页，照常提示。
  const unlocated = section === 'timeline' && !!locateBatchRef && !!data && (
    (data.located_batch === false && query.locate_batch_ref === locateBatchRef)
    || (!!cached && cached.planRef === planRef && cached.snapshotRef === snapshotRef && cached.timelineSnapshotRef === result.meta.snapshot_ref && cached.unlocated.has(locateBatchRef))
  );
  function reload() { timelineCache.current = null; setPaging({ base, snapshotRef, query: { ...base, size: query.size } }); }
  function page(number) {
    const next = { ...query, page: number, snapshot_ref: result.meta.snapshot_ref };
    delete next.locate_batch_ref;
    setPaging({ base, snapshotRef, query: next });
  }
  function size(value) { timelineCache.current = null; setPaging({ base, snapshotRef, query: { ...base, size: value } }); }
  if (!enabled) return null;
  const shown = new Set(ownedIssues.map(issueKey)), sectionIssues = [];
  if (displayData) for (const issue of displayData.issues) if (!shown.has(issueKey(issue))) { shown.add(issueKey(issue)); sectionIssues.push(issue); }
  return <section data-analysis-section={section} data-analysis-section-ready={!!data && !loading && !read.error} aria-busy={loading}>
    <div className="dy-heading"><h3>{label}</h3><Button reasonDisplay="inline" icon="refresh-cw" aria-label={'刷新' + label} busy={loading} onClick={reload}>刷新</Button></div>
    <ErrorBox error={read.error} /><Issues issues={sectionIssues} />{loading && <p role="status">正在读取{label}。</p>}
    {displayData && <><div className="dy-context">本节共 {displayData.pagination.total} 项 · 第 {displayData.pagination.number} / {displayData.pagination.pages} 页</div>
      {render(displayData, ownedIssues.concat(sectionIssues), shownResult.meta.snapshot_ref, unlocated)}<DashboardPanels.Pager page={displayData.pagination} busy={loading} onPage={page} onSize={size} label={label} /></>}
  </section>;
}

// snapshotRef 是外层压力分区屏上这份数据的读取身份：刷新值班台或刷新压力分区读回了新身份，已展开的逐日明细随之重读一次；身份没变不重读。
function ResourceDays({ planRef, resourceRef, snapshotRef, enabled, ownedIssues }) {
  return <Section section="resource_days" planRef={planRef} resourceRef={resourceRef} snapshotRef={snapshotRef} enabled={enabled} label="资源逐日明细" ownedIssues={ownedIssues} render={data => <>
    <div className="dy-scroll"><table className="dy-analysis-table"><caption className="wb-sr-only">资源逐日明细</caption><thead><tr><th scope="col">日期 / 范围</th><th scope="col">可排时长（小时）</th><th scope="col">班内已占（小时）</th><th scope="col">占用比例</th><th scope="col">班外占用（小时）</th><th scope="col">资料状态</th></tr></thead>
      <tbody>{data.resources.flatMap(resource => resource.days.map(day => <tr key={day.date} data-resource-day={day.date}>
        <td>{day.date}<small>{M.timeLabel(day.start)} / {M.timeLabel(day.end)}</small></td><td>{number(day.available_hours)}</td><td>{number(day.occupied_hours)}</td>
        <td>{WorkbenchFormat.percent(day.utilization_ratio)}</td><td>{number(day.outside_calendar_hours)}</td><td>{T.resource_states[day.state]}<Issues issues={resourceLocalIssues(day.issues)} /></td>
      </tr>))}</tbody></table></div>{data.pagination.total === 0 && <EmptyState kind="empty" title="当前资源没有逐日资料。" />}
  </>} />;
}

function PressureDetails({ resource, planRef, snapshotRef, shownIssues }) {
  const [open, setOpen] = React.useState(false), w = resource.window_metrics;
  return <details onToggle={event => setOpen(event.currentTarget.open)}><summary>计算与资料</summary><dl className="dy-facts">
    <div><dt>班内工序累计（小时）</dt><dd>{hoursValue(w.summed_load_hours)}{w.summed_load_hours === null && w.span_summed_hours !== null && `（全时段 ${hoursValue(w.span_summed_hours)}）`}</dd></div><div><dt>班内排程冲突（小时）</dt><dd>{hoursValue(w.overlap_hours)}</dd></div>
    <div><dt>班内工序累计 / 可排时间</dt><dd>{WorkbenchFormat.percent(w.demand_ratio)}</dd></div><div><dt>资料状态</dt><dd>{T.resource_states[w.state]}{w.unknown_days > 0 && ' · ' + w.unknown_days + (w.issues.some(DashboardPanels.isCalendarLimitIssue) ? ' 天班表未读取' : ' 天班表未记录')}</dd></div>
  </dl><Issues issues={resourceLocalIssues(w.issues)} /><ResourceDays planRef={planRef} resourceRef={resource.resource_ref} snapshotRef={snapshotRef} enabled={open} ownedIssues={shownIssues} /></details>;
}

// 资源压力明细只读本分区自己的分析读取 analysis；shownIssues 是上层已经展示过的读取说明，交给逐日明细扣除；
// snapshotRef 是这次读取的身份，交给逐日明细跟着重读。
function Pressure({ analysis, shownIssues, snapshotRef, navigate }) {
  const common = analysis.resource_common, rows = analysis.resources;
  return <section aria-label="资源压力"><div className="dy-heading"><h3>正式计划资源压力</h3>{analysis.plan && <Button reasonDisplay="inline" icon="arrow-right" onClick={() => navigate({ view: 'gantt', context: { plan_ref: analysis.plan.plan_ref }, enabled: true })}>计划甘特</Button>}</div>
    {!rows.length ? <EmptyState kind="empty" title={analysis.pressure.state === 'unavailable' ? '资源压力暂时无法计算。' : '当前正式计划没有资源占用数据。'} /> : <div className="dy-scroll"><table className="dy-resource"><caption className="wb-sr-only">正式计划资源压力</caption><thead><tr><th scope="col">资源</th><th scope="col">可排总时长（小时）</th><th scope="col">班内已占（小时）</th><th scope="col">占用比例</th><th scope="col">排程冲突时长（小时）</th><th scope="col">班外占用（小时）</th><th scope="col">详情</th></tr></thead><tbody>{rows.map(r => {
      const w = r.window_metrics;
      return <tr key={r.kind + r.resource_ref} data-resource-ref={r.resource_ref}><td><b>{r.label || '名称未填写'}</b><div className="dy-muted">{T.resource_kinds[r.kind]} · {DashboardPanels.value(w.operation_count)} 道工序</div></td>
        <td>{hoursValue(w.available_hours)}</td><td>{hoursValue(w.occupied_hours)}{w.occupied_hours === null && w.span_occupied_hours !== null && <div className="dy-muted">全时段 {hoursValue(w.span_occupied_hours)}</div>}</td><td>{WorkbenchFormat.percent(w.utilization_ratio)}</td>
        <td>{hoursValue(w.overlap_span_hours)}</td><td>{hoursValue(w.outside_calendar_hours)}</td><td><PressureDetails resource={r} planRef={analysis.plan.plan_ref} snapshotRef={snapshotRef} shownIssues={shownIssues} /></td></tr>;
    })}</tbody></table></div>}
    <details className="dy-evidence"><summary>统计范围与计算说明</summary>{analysis.time_scope && <p>从 {WorkbenchFormat.dateTime(analysis.time_scope.range_start, { seconds: true, fractions: true })} 至 {WorkbenchFormat.dateTime(analysis.time_scope.range_end, { seconds: true, fractions: true })}，结束时刻不计入。</p>}
      {common && <p>{common.calendar_state === 'unavailable' ? `本次未读取完整正式计划班表，包含 ${common.cohort.length} 项设备、人员。` : `使用本次读取的正式计划班表，包含 ${common.cohort.length} 项设备、人员。`}</p>}<p>班内已占时间按班表内有工序安排的时段计一次。排程冲突时长按全时段存在排程冲突的时段覆盖计时（含班外），班内排程冲突按班表内同时多占的计划份数累计额外冲突负荷；现场合法历史并行（如一人看多机）计入班内工序累计，但不计排程冲突。班外占用包括跨休息和夜间的安排。</p>
    </details>
  </section>;
}

// ownedIssues 是顶部汇总已展示的读取说明，各分区只补列自己新增的说明。
function Workspace({ data, snapshotRef, category, selected, onSelect, onCompare, navigate, ownedIssues }) {
  const planRef = data.plan && data.plan.plan_ref, section = ['actual', 'downtime', 'material'].includes(category) ? category : 'delivery';
  const labels = { delivery: '批次交付明细', actual: '工序执行明细', downtime: '停机影响明细', material: '待排齐套明细' };
  return <>
    <Section section={section} planRef={planRef} snapshotRef={snapshotRef} label={labels[section]} ownedIssues={ownedIssues} render={analysis => section === 'material' ? <Material data={analysis} />
      : !analysis.plan ? <EmptyState kind="empty" title="当前没有可分析的正式计划。" />
        : section === 'actual' ? <Actual data={analysis} navigate={navigate} /> : section === 'downtime' ? <Downtime data={analysis} selected={selected} onSelect={onSelect} />
          : <Delivery data={analysis} selected={selected} onSelect={onSelect} onCompare={onCompare} />} />
    {section === 'delivery' && data.plan && <Section section="timeline" planRef={planRef} snapshotRef={snapshotRef} locateBatchRef={selected} label="计划时间轴工序" ownedIssues={ownedIssues} render={(analysis, _shownIssues, _snapshotRef, unlocated) =>
      <DashboardTimeline data={analysis} selectedBatch={selected} unlocated={unlocated} onSelect={onSelect} />} />}
    {!['material', 'actual'].includes(section) && <Section section="pressure" planRef={planRef} snapshotRef={snapshotRef} label="资源压力明细" ownedIssues={ownedIssues} render={(analysis, shownIssues, pressureSnapshotRef) =>
      <Pressure analysis={analysis} shownIssues={shownIssues} snapshotRef={pressureSnapshotRef} navigate={navigate} />} />}
  </>;
}

const DashboardAnalysisPanels = { Workspace };

export { DashboardAnalysisPanels, Workspace };
export default DashboardAnalysisPanels;
