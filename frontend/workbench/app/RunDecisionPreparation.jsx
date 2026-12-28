import React from './shared/runtime/react.js';
import C from './RunCandidateControls.jsx';
import { Pager, Button } from './ResourceControls.jsx';
import { Export } from './RunDecisionExport.jsx';
import { Metric, CompactValue, deltaText, deltaDirectionText, referenceNotice } from './RunDecisionMetrics.jsx';
import { Reasons } from './RunReasons.jsx';
import E from './RunOperationEffort.jsx';
import T from './WorkbenchTerms.js';
import F from './WorkbenchFormat.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import RunDecisionAPI from './RunDecisionAPI.js';
import { useQuery, useReadSeq } from './shared/session/query.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';

const prepKeys = [
  'pending_setup_hours',
  'scheduled_setup_hours',
  'unplanned_setup_hours',
  'deferred_setup_hours',
  'pending_processing_hours',
  'scheduled_processing_hours',
  'unplanned_processing_hours',
  'deferred_processing_hours',
];
const prepSorts = [
  ['sequence', '工序顺序'],
  ['batch_id', '批次编号'],
  ['after_setup_hours', '当前准备工时'],
  ['after_required_hours', '当前标准需求'],
  ['setup_delta_hours', '准备工时变化'],
];
const eventSorts = [
  ['next_start', '后序开始'],
  ['machine_label', '设备名称'],
  ['next_batch_id', '后序批次'],
];
const queryKeys = [
  'page',
  'size',
  'sort',
  'order',
  'machine_ref',
  'batch_ref',
  'allocation_state',
  'work_scope',
  'event_side',
];
function definition(key, definitions) {
  return definitions.find((row) => row.key === key);
}
function RoleTotals({ data }) {
  const roles = data.summary.role_totals;
  return (
    <details className="rd-preparation-roles">
      <summary>保留原安排与报工工序</summary>
      <div className="rd-preparation-role-grid">
        {['retained', 'execution', 'completed'].map((role) => (
          <div key={role}>
            <strong>{T.effort_roles[role]}</strong>
            {['before', 'after'].map((side) => (
              <div key={side}>
                <small>{side === 'before' ? '对比基准' : '所选方案'}</small>
                {side === 'before' && data.baseline.state !== 'available' ? (
                  <span>无对比方案</span>
                ) : (
                  <>
                    <span>{roles[side][role].count} 道工序</span>
                    {['setup_standard_hours', 'processing_standard_hours', 'required_standard_hours'].map((key) => (
                      <div key={key}>
                        <small>{T.operation_effort_labels[key]}</small>
                        <Metric
                          metric={roles[side][role][key]}
                          definition={{
                            key,
                            label: T.operation_effort_labels[key],
                            source: 'runtime_operation_effort',
                            unit: '小时',
                            precision: 3,
                          }}
                        />
                      </div>
                    ))}
                  </>
                )}
              </div>
            ))}
          </div>
        ))}
      </div>
    </details>
  );
}
function PreparationSummary({ data, definitions, keys, record = false }) {
  return (
    <div className="rc-table wb-table-frame rd-preparation-summary-frame" data-sticky-head>
      <table className="wb-table rd-preparation-summary-table" aria-label="准备与加工工时汇总">
        <caption className="wb-visually-hidden">本次全部工序的准备与加工工时对照</caption>
        <thead>
          <tr>
            <th scope="col">本次全部工序 · 小时</th>
            <th scope="col">对比基准</th>
            <th scope="col">所选方案</th>
            <th scope="col">差值</th>
          </tr>
        </thead>
        <tbody>
          {keys.map((key) => {
            const def = definition(key, definitions);
            return (
              <tr
                key={key}
                data-preparation-summary={record ? key : undefined}
                data-preparation-highlight={record ? undefined : key}
              >
                <th scope="row">
                  <strong>{def.label}</strong>
                  <details className="rd-summary-basis">
                    <summary aria-label={def.label + '依据'}>依据</summary>
                    <div>
                      <strong>对比基准</strong>
                      {data.baseline.state !== 'available' ? (
                        <span>{referenceNotice(data)}</span>
                      ) : (
                        <Metric metric={data.summary.before[key]} definition={def} />
                      )}
                      <strong>所选方案</strong>
                      <Metric metric={data.summary.after[key]} definition={def} delta={data.summary.deltas[key]} />
                    </div>
                  </details>
                </th>
                <td>
                  {data.baseline.state !== 'available' ? (
                    <span title={referenceNotice(data)}>无对比方案</span>
                  ) : (
                    <CompactValue metric={data.summary.before[key]} definition={def} />
                  )}
                </td>
                <td>
                  <CompactValue metric={data.summary.after[key]} definition={def} />
                </td>
                <td className={'rd-change rd-' + data.summary.deltas[key].direction}>
                  {deltaText(data.summary.deltas[key], def)}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
function Summary({ data, definitions, section }) {
  if (section === 'preparation') {
    const meaningful = ['scheduled_setup_hours', 'unplanned_setup_hours', 'deferred_setup_hours'].filter((key) =>
      ['before', 'after'].some(
        (side) =>
          (side === 'after' || data.baseline.state === 'available') &&
          (data.summary[side][key].value === null || data.summary[side][key].value > 0),
      ),
    );
    return (
      <>
        {meaningful.length > 0 && <PreparationSummary data={data} definitions={definitions} keys={meaningful} />}
        <details className="rd-effort-record">
          <summary>全部工时汇总</summary>
          <PreparationSummary data={data} definitions={definitions} keys={prepKeys} record />
        </details>
      </>
    );
  }
  const keys = ['type_changeover_count', 'changed_machine_count'];
  return (
    <>
      <div className="rd-preparation-summary rd-changeover-summary">
        {keys.map((key) => {
          const def = definition(key, definitions);
          return (
            <div key={key}>
              <strong>{def.label}</strong>
              <div className="rd-effort-pair">
                <div>
                  <small>对比基准</small>
                  {data.baseline.state !== 'available' ? (
                    <span>{referenceNotice(data)}</span>
                  ) : (
                    <Metric metric={data.summary.before[key]} definition={def} />
                  )}
                </div>
                <div>
                  <small>所选方案</small>
                  <Metric metric={data.summary.after[key]} definition={def} delta={data.summary.deltas[key]} />
                </div>
              </div>
            </div>
          );
        })}
      </div>
      <div className="rd-changeover-diagnostics">
        {['before', 'after'].map((side) => {
          // 换型汇总两侧恒带 issues 列表（run/decision_changeovers.py 的 public_summary ← facts/changeover_scans.py 的 ChangeoverScan.issues()）：
          // 设备重叠逐对列出，不按同文合并；其余资料缺项按同文合并。
          const issues = data.summary[side].issues,
            owner = side === 'before' ? '对比基准' : '所选方案';
          if (!issues.length || (side === 'before' && data.baseline.state !== 'available')) return null;
          const overlaps = issues.filter((row) => row.code === 'arrangement_conflict'),
            gaps = issues.filter((row) => row.code !== 'arrangement_conflict');
          return (
            <div key={side}>
              {overlaps.length > 0 && (
                <>
                  <strong>{owner}设备安排重叠</strong>
                  <Overlaps rows={overlaps} codes={data.resource_business_codes} />
                </>
              )}
              {gaps.length > 0 && (
                <>
                  <strong>{owner}设备安排资料缺失</strong>
                  <Reasons rows={gaps} />
                </>
              )}
            </div>
          );
        })}
      </div>
    </>
  );
}
function resourceText(codes, ref, label) {
  return F.resourceLabel(codes[ref], label);
}
// 设备重叠一对一行，写设备与两端各自精确到秒的起止（交界差几秒的重叠也看得出来）；键认设备与两端的工序、安排和起止（段号会随作废早段重排，不进身份）。
function Overlaps({ rows, codes }) {
  return (
    <>
      {rows.map((r) => {
        const machineText =
          r.machine_label || codes[r.machine_ref]
            ? resourceText(codes, r.machine_ref, r.machine_label || T.changeover_name_missing.machine)
            : T.changeover_name_missing.machine;
        return (
          <div
            key={JSON.stringify([
              r.machine_ref,
              r.previous_operation_ref,
              r.previous_row_ref,
              r.previous_start,
              r.previous_end,
              r.next_operation_ref,
              r.next_row_ref,
              r.next_start,
              r.next_end,
            ])}
            data-changeover-overlap
          >
            {r.message}（设备：{machineText}；前序：{F.rangeParts(r.previous_start, r.previous_end).title}；后序：
            {F.rangeParts(r.next_start, r.next_end).title}）
            <WorkbenchReference
              entries={{
                设备: r.machine_ref,
                前序工序: r.previous_operation_ref,
                后序工序: r.next_operation_ref,
                前序安排: r.previous_row_ref,
                后序安排: r.next_row_ref,
              }}
            />
          </div>
        );
      })}
    </>
  );
}
function Difference({ value }) {
  const keys = ['setup_standard_hours', 'processing_standard_hours', 'required_standard_hours'];
  const pending = keys.filter((key) => value[key].value === null);
  return (
    <>
      {pending.length > 0 && (
        <span className="rc-muted">{pending.length === keys.length ? '差值待确认' : '部分差值待确认'}</span>
      )}
      {keys
        .filter((key) => value[key].value !== null)
        .map((key) => (
          <div key={key}>
            <small>{T.operation_effort_labels[key]}</small>
            <span className={'rd-change rd-' + value[key].direction}>
              {deltaText(value[key], { source: 'runtime_operation_effort', unit: '小时', precision: 3 })}
            </span>
          </div>
        ))}
      {pending.length > 0 && (
        <details className="rd-effort-record">
          <summary>差值计算依据</summary>
          {keys.map((key) => (
            <div key={key}>
              <strong>{T.operation_effort_labels[key]}</strong>
              <dl>
                {[
                  ['reference_value', '对比基准原值'],
                  ['selected_value', '所选方案原值'],
                  ['value', '保存差值'],
                ].map(([field, label]) => (
                  <div key={field}>
                    <dt>{label}</dt>
                    <dd title={value[key][field] === null ? undefined : String(value[key][field])}>
                      {value[key][field] === null ? '—' : E.amount(value[key][field], ' 小时')}
                    </dd>
                  </div>
                ))}
                <div>
                  <dt>保存状态</dt>
                  <dd>{T.delta_states[value[key].state]}</dd>
                </div>
                <div>
                  <dt>变化方向</dt>
                  <dd>{deltaDirectionText(value[key])}</dd>
                </div>
              </dl>
            </div>
          ))}
        </details>
      )}
    </>
  );
}
// onDrill 为空：明细是过渡展示值，定位按钮保留位置但不可点（本文件各定位按钮同此）。
function Locate({ drill, onDrill }) {
  return (
    <div className="rd-locate">
      <Button
        icon="chart-gantt"
        className="mini"
        disabled={!onDrill || !drill.selected}
        title={!drill.selected ? '所选方案不含该已结案工序' : undefined}
        onClick={() => onDrill(drill.selected)}
      >
        查看当前甘特
      </Button>
      <Button
        icon="chart-gantt"
        className="mini"
        disabled={!onDrill || !drill.reference}
        onClick={() => onDrill(drill.reference)}
      >
        查看对照甘特
      </Button>
    </div>
  );
}
function PreparationTable({ data, liveData, locateOperationRef, onLocateConsumed, onDrill }) {
  const [openOperation, setOpenOperation] = React.useState(null);
  const prevDataRef = React.useRef(data);
  React.useEffect(() => {
    const dataChanged = prevDataRef.current !== data;
    prevDataRef.current = data;
    if (liveData && locateOperationRef) {
      const matched = liveData.items.some((row) => row.operation_ref === locateOperationRef);
      setOpenOperation(matched ? locateOperationRef : null);
      onLocateConsumed();
      return;
    }
    if (dataChanged) setOpenOperation(null);
  }, [data, liveData, locateOperationRef, onLocateConsumed]);
  return (
    <>
      <p className="rd-preparation-direction">工时：对比基准 → 所选方案；相同值显示一次。</p>
      <div className="rc-table wb-table-frame rd-preparation-frame" data-sticky-head data-sticky-actions>
        <table className="wb-table rd-preparation-table" aria-label="逐道准备与加工需求">
          <caption className="wb-visually-hidden">逐道工序准备与加工工时及安排方式</caption>
          <thead>
            <tr>
              <th scope="col" className="wb-col-key">
                批次 / 工序
              </th>
              <th scope="col">
                准备工时<small>小时</small>
              </th>
              <th scope="col">
                加工工时<small>小时</small>
              </th>
              <th scope="col">
                合计<small>小时</small>
              </th>
              <th scope="col">安排状态</th>
              <th scope="col" className="wb-col-actions">
                查看
              </th>
            </tr>
          </thead>
          <tbody>
            {data.items.map((row) => (
              <React.Fragment key={row.operation_ref}>
                <tr data-decision-preparation={row.operation_ref}>
                  <td className="wb-col-key">
                    <Button
                      className="btn link"
                      data-preparation-operation={row.operation_ref}
                      data-wb-print-value
                      disabled={!onDrill || !row.drill.selected}
                      title={!row.drill.selected ? '所选方案不含该已结案工序' : undefined}
                      onClick={() => onDrill(row.drill.selected)}
                    >
                      {row.batch_label} · {E.amount(row.sequence)} {row.process_label}
                    </Button>
                    <small>{row.part_label}</small>
                  </td>
                  {['setup_standard_hours', 'processing_standard_hours', 'required_standard_hours'].map((key) => (
                    <td key={key} className="rd-preparation-hours">
                      <strong>
                        {data.baseline.state === 'available'
                          ? E.hoursPair(row.before, row.after, key, E.amount, '待确认')
                          : E.hours(row.after[key], row.after.state, E.amount, '待确认')}
                      </strong>
                    </td>
                  ))}
                  <td>
                    <strong>{T.preparation_allocations[row.after.allocation_state]}</strong>
                  </td>
                  <td className="wb-col-actions">
                    <Button
                      className="mini"
                      aria-expanded={openOperation === row.operation_ref}
                      data-preparation-detail={row.operation_ref}
                      onClick={() => setOpenOperation(openOperation === row.operation_ref ? null : row.operation_ref)}
                    >
                      工时详情
                    </Button>
                    <Button
                      icon="chart-gantt"
                      className="mini"
                      disabled={!onDrill || !row.drill.selected}
                      title={!row.drill.selected ? '所选方案不含该已结案工序' : undefined}
                      onClick={() => onDrill(row.drill.selected)}
                    >
                      看甘特
                    </Button>
                  </td>
                </tr>
                {openOperation === row.operation_ref && (
                  <tr className="rd-preparation-expanded">
                    <td colSpan={6}>
                      <div className="rd-preparation-effort-pair">
                        <div>
                          <h4>对比基准</h4>
                          <E.Effort
                            value={row.before}
                            absent={data.baseline.state !== 'available'}
                            showMachines
                            resourceCodes={data.resource_business_codes}
                          />
                        </div>
                        <div>
                          <h4>所选方案</h4>
                          <E.Effort value={row.after} showMachines resourceCodes={data.resource_business_codes} />
                        </div>
                      </div>
                      <Difference value={row.deltas} />
                      {row.data_gaps.length > 0 && <Reasons rows={row.data_gaps} />}
                      <WorkbenchReference value={row.operation_ref} />
                      <Locate drill={row.drill} onDrill={onDrill} />
                    </td>
                  </tr>
                )}
              </React.Fragment>
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}
function EventOperation({ row, start, end }) {
  const range = F.rangeWithTitle(start, end);
  return (
    <>
      <strong>
        {row.batch_label} · {row.process_label}
      </strong>
      <small>工种 {row.type_label}</small>
      <span title={range.title}>{range.text}</span>
    </>
  );
}
function ChangeoverTable({ data, onDrill }) {
  const [openEvent, setOpenEvent] = React.useState(null);
  React.useEffect(() => {
    setOpenEvent(null);
  }, [data]);
  return (
    <div className="rc-table wb-table-frame rd-changeover-frame" data-sticky-head data-sticky-actions>
      <table className="wb-table rd-changeover-table" aria-label="设备工种切换">
        <caption className="wb-visually-hidden">
          设备工种切换，按后一段实占的开始时间筛选，包含范围开始前的前序实占段
        </caption>
        <thead>
          <tr>
            <th scope="col" className="wb-col-key">
              设备 / 方案
            </th>
            <th scope="col">切换时间</th>
            <th scope="col">前一道工序 → 后一道工序</th>
            <th scope="col">异常</th>
            <th scope="col" className="wb-col-actions">
              查看
            </th>
          </tr>
        </thead>
        <tbody>
          {data.items.map((row) => (
            <React.Fragment key={row.event_ref}>
              <tr data-decision-changeover={row.event_ref}>
                <td className="wb-col-key">
                  <strong>{resourceText(data.resource_business_codes, row.machine_ref, row.machine_label)}</strong>
                  <small>{T.changeover_sides[row.event_side]}</small>
                </td>
                <td>
                  <span title={F.dateTime(row.next_start, { seconds: true })}>{F.dateTime(row.next_start)}</span>
                </td>
                <td>
                  <div className="rd-changeover-flow">
                    <Button
                      className="btn link"
                      data-changeover-operation={row.previous_operation_ref}
                      data-wb-print-value
                      disabled={!onDrill || !row.drill.previous}
                      title={!row.drill.previous ? '所选方案无该前序排程行' : undefined}
                      onClick={() => onDrill(row.drill.previous)}
                    >
                      {row.previous.batch_label} · {row.previous.process_label}
                    </Button>
                    <span aria-hidden="true">→</span>
                    <Button
                      className="btn link"
                      data-changeover-operation={row.next_operation_ref}
                      data-wb-print-value
                      disabled={!onDrill}
                      onClick={() => onDrill(row.drill.next)}
                    >
                      {row.next.batch_label} · {row.next.process_label}
                    </Button>
                  </div>
                  <small>
                    {row.previous.type_label} → {row.next.type_label}
                  </small>
                </td>
                <td>
                  {row.predecessor_outside_window && <small>前序在范围外</small>}
                  {row.overlap && <small>前后安排重叠</small>}
                  {row.state !== 'complete' && <small>资料待确认</small>}
                </td>
                <td className="wb-col-actions">
                  <Button
                    className="mini"
                    data-changeover-detail={row.event_ref}
                    aria-expanded={openEvent === row.event_ref}
                    onClick={() => setOpenEvent(openEvent === row.event_ref ? null : row.event_ref)}
                  >
                    切换详情
                  </Button>
                  <div className="rd-locate">
                    <Button
                      icon="chart-gantt"
                      className="mini"
                      disabled={!onDrill || !row.drill.previous}
                      title={!row.drill.previous ? '所选方案无该前序排程行' : undefined}
                      onClick={() => onDrill(row.drill.previous)}
                    >
                      看前序甘特
                    </Button>
                    <Button
                      icon="chart-gantt"
                      className="mini"
                      disabled={!onDrill}
                      onClick={() => onDrill(row.drill.next)}
                    >
                      看后序甘特
                    </Button>
                  </div>
                </td>
              </tr>
              {openEvent === row.event_ref && (
                <tr className="rd-preparation-expanded">
                  <td colSpan={5}>
                    <div className="rd-changeover-times">
                      <div>
                        <h4>前一道工序</h4>
                        <EventOperation row={row.previous} start={row.previous_start} end={row.previous_end} />
                      </div>
                      <div>
                        <h4>后一道工序</h4>
                        <EventOperation row={row.next} start={row.next_start} end={row.next_end} />
                      </div>
                    </div>
                    <Reasons rows={row.data_gaps} />
                    <WorkbenchReference
                      entries={{
                        设备: row.machine_ref,
                        前序工序: row.previous_operation_ref,
                        后序工序: row.next_operation_ref,
                        前序安排: row.previous_row_ref,
                        后序安排: row.next_row_ref,
                      }}
                    />
                  </td>
                </tr>
              )}
            </React.Fragment>
          ))}
        </tbody>
      </table>
    </div>
  );
}

// stale：result 是方案对比页读取进行中的过渡展示值（见 RunDecisionComparison.Workspace）。
function Pane({
  result,
  stale,
  section,
  query,
  onQuery,
  onDrill,
  locateOperationRef,
  onClearLocateOperation,
  enabled,
}) {
  const overview = result.data,
    scope = overview.scope,
    runRef = overview.run.run_ref,
    preparation = section === 'preparation';
  const shared = {
    comparison_mode: scope.comparison_mode,
    resource_view: scope.resource_view,
    selected_candidate_ref: scope.selected_candidate_ref,
    range_start: scope.range_start,
    range_end: scope.range_end,
    ...(scope.comparison_mode === 'candidates' ? { reference_candidate_ref: scope.reference.candidate_ref } : {}),
  };
  const stored = Object.fromEntries(Object.entries(query).filter(([key]) => queryKeys.includes(key))),
    q = RunDecisionAPI.preparationScope(runRef, { ...stored, ...shared }, section);
  const { unlockSidebar } = WorkbenchPageContext.usePageLocate();
  const key = JSON.stringify(q),
    queryDeps = [runRef, key, section, result];
  const queryIdentity = React.useMemo(() => ({}), queryDeps);
  const [pausedIdentity, setPausedIdentity] = React.useState(null);
  const paused = pausedIdentity === queryIdentity;
  const read = useQuery((signal) => RunDecisionAPI[section](runRef, q, signal), queryDeps, {
    enabled: enabled && !stale && !paused,
    keep: runRef + ':' + section + ':' + q.selected_candidate_ref,
  });
  // detail 是展示值：本面板换范围、换筛选的读取进行中继续显示上一次结果。定位甘特、导出、翻页和自动展开定位目标只认 liveDetail——
  // 方案对比页在过渡展示（stale）或本面板读取进行中（read.result 为 null）时都是 null。
  const detail = read.shown,
    data = detail && detail.data,
    liveDetail = stale ? null : read.result,
    detailSeq = useReadSeq(liveDetail),
    liveData = liveDetail && liveDetail.data,
    drill = liveDetail ? onDrill : null;
  function apply(change, paging = false) {
    if (preparation) onClearLocateOperation();
    const next = { ...q, ...change, page: paging ? change.page : 1 };
    setPausedIdentity(null);
    onQuery(Object.fromEntries(Object.entries(next).filter(([name]) => queryKeys.includes(name))));
  }
  // 用户改需求范围、批次、设备、安排状态、方案侧、排序、翻页或每页条数：明细条件随方案对比页进侧栏记忆，解开侧栏锁；刷新只回第 1 页重读，不解锁。
  function update(change, paging = false) {
    unlockSidebar();
    apply(change, paging);
  }
  function reload() {
    apply({});
    read.reload();
  }
  const options = data && data.filter_options,
    sorts = preparation ? prepSorts : eventSorts;
  const hiddenMachine = Boolean(q.machine_ref && options && !options.machines.some((row) => row.ref === q.machine_ref));
  const hasFilter = preparation
    ? Boolean(q.machine_ref || q.batch_ref || q.work_scope !== 'all' || q.allocation_state !== 'all')
    : Boolean(q.machine_ref || q.event_side !== 'all');
  return (
    <section className="rd-preparation" aria-label={preparation ? '准备需求明细' : '工种切换明细'}>
      <div className="rd-detail-filters">
        {preparation && (
          <>
            <label>
              需求范围
              <select
                aria-label="准备需求范围"
                value={q.work_scope}
                disabled={stale || read.loading}
                onChange={(event) => update({ work_scope: event.target.value })}
              >
                <option value="all">本次全部工序</option>
                <option value="remaining">未安排工序（含缺料）</option>
              </select>
            </label>
            <label>
              批次
              <select
                aria-label="准备需求批次"
                value={q.batch_ref || ''}
                disabled={stale || read.loading || !data}
                onChange={(event) => update({ batch_ref: event.target.value || undefined })}
              >
                <option value="">全部批次</option>
                {options &&
                  options.batches.map((row) => (
                    <option key={row.ref} value={row.ref}>
                      {row.label}
                    </option>
                  ))}
              </select>
            </label>
          </>
        )}
        <label>
          设备
          <select
            aria-label="准备与切换设备"
            value={q.machine_ref || ''}
            disabled={stale || read.loading || !data}
            onChange={(event) => update({ machine_ref: event.target.value || undefined })}
          >
            <option value="">全部设备</option>
            {options &&
              options.machines.map((row) => (
                <option key={row.ref} value={row.ref}>
                  {resourceText(data.resource_business_codes, row.ref, row.label)}
                </option>
              ))}
            {hiddenMachine && (
              <option value={q.machine_ref}>
                {(data.selected_machine
                  ? resourceText(data.resource_business_codes, data.selected_machine.ref, data.selected_machine.label)
                  : T.name_missing) + '（无切换安排）'}
              </option>
            )}
          </select>
        </label>
        {preparation ? (
          <label>
            安排状态
            <select
              aria-label="准备需求安排状态"
              value={q.allocation_state}
              disabled={stale || read.loading}
              onChange={(event) => update({ allocation_state: event.target.value })}
            >
              <option value="all">全部安排方式</option>
              {Object.entries(T.preparation_allocations).map(([value, label]) => (
                <option key={value} value={value}>
                  {label}
                </option>
              ))}
            </select>
          </label>
        ) : (
          <label>
            方案
            <select
              aria-label="工种切换方案"
              value={q.event_side}
              disabled={stale || read.loading}
              onChange={(event) => update({ event_side: event.target.value })}
            >
              <option value="all">双方安排</option>
              {Object.entries(T.changeover_sides).map(([value, label]) => (
                <option key={value} value={value}>
                  {label}
                </option>
              ))}
            </select>
          </label>
        )}
        <details className="rd-preparation-more">
          <summary>排序</summary>
          <div className="rd-detail-filters">
            <label>
              排序
              <select
                aria-label="准备与切换排序"
                value={q.sort}
                disabled={stale || read.loading}
                onChange={(event) => update({ sort: event.target.value })}
              >
                {sorts.map(([value, label]) => (
                  <option key={value} value={value}>
                    {label}
                  </option>
                ))}
              </select>
            </label>
            <label>
              顺序
              <select
                aria-label="准备与切换排序顺序"
                value={q.order}
                disabled={stale || read.loading}
                onChange={(event) => update({ order: event.target.value })}
              >
                <option value="asc">升序</option>
                <option value="desc">降序</option>
              </select>
            </label>
          </div>
        </details>
        <div className="rc-tools rd-detail-actions">
          {data && (
            <Export
              key={detailSeq !== null ? detailSeq : 'unavailable'}
              result={liveDetail}
              initialSection={section}
              filterQuery={q}
            />
          )}
          <Button icon="refresh-cw" aria-label="刷新准备与切换明细" disabled={stale || read.loading} onClick={reload} />
        </div>
      </div>
      <C.ErrorBox error={read.error} />
      {read.loading && (
        <div className="rc-tools">
          <span role="status">正在读取{preparation ? '工序准备需求' : '设备工种切换'}。</span>
          <Button icon="x" onClick={() => setPausedIdentity(queryIdentity)}>
            取消读取
          </Button>
        </div>
      )}
      {paused && (
        <p className="rc-muted" role="status">
          读取已取消，点击刷新继续。
        </p>
      )}
      {data && (
        <>
          <Summary data={data} definitions={overview.metric_definitions} section={section} />
          {data.items.length ? (
            preparation ? (
              <PreparationTable
                data={data}
                liveData={liveData}
                locateOperationRef={locateOperationRef}
                onLocateConsumed={onClearLocateOperation}
                onDrill={drill}
              />
            ) : (
              <ChangeoverTable data={data} onDrill={drill} />
            )
          ) : (
            <div className="rc-empty">
              <p>当前筛选下没有{preparation ? '准备需求工序' : '工种切换事件'}。</p>
              {!preparation && q.machine_ref ? (
                <Button disabled={stale || read.loading} onClick={() => update({ machine_ref: undefined })}>
                  查看全部设备
                </Button>
              ) : (
                hasFilter && (
                  <Button
                    disabled={stale || read.loading}
                    onClick={() =>
                      update(
                        preparation
                          ? { machine_ref: undefined, batch_ref: undefined, work_scope: 'all', allocation_state: 'all' }
                          : { event_side: 'all' },
                      )
                    }
                  >
                    清除筛选
                  </Button>
                )
              )}
            </div>
          )}
          <div className="rc-heading rd-detail-pages">
            <span className="rc-muted">
              当前筛选 {data.page.total} 条 · 本页 {data.items.length} 条
            </span>
            <div className="rc-tools">
              <label>
                每页
                <select
                  aria-label="准备与切换每页条数"
                  value={q.size}
                  disabled={!liveDetail}
                  onChange={(event) => update({ size: Number(event.target.value) })}
                >
                  <option value="20">20 条</option>
                  <option value="50">50 条</option>
                </select>
              </label>
              <Pager
                label={preparation ? '准备需求' : '工种切换'}
                page={data.page.number}
                pages={data.page.pages}
                disabled={!liveDetail}
                onPage={(page) => update({ page }, true)}
              />
            </div>
          </div>
          {preparation && <RoleTotals data={data} />}
          <details className="rd-effort-record">
            <summary>计算范围</summary>
            <p>
              {preparation
                ? '工时汇总包含本次全部工序；明细按上方条件筛选。未安排工序包含缺料和其他原因，数量与工时沿用排产时保存记录。'
                : '按后一段占用的开始时间筛选切换记录，包含范围开始前的前序占用段。'}
            </p>
          </details>
        </>
      )}
    </section>
  );
}
const RunDecisionPreparation = { Pane, Summary, PreparationTable, ChangeoverTable, RoleTotals, Difference };
export { RunDecisionPreparation, Pane, Summary, PreparationTable, ChangeoverTable, RoleTotals, Difference };
export default RunDecisionPreparation;
