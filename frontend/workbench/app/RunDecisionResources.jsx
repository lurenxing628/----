import React from './shared/runtime/react.js';
import C from './RunCandidateControls.jsx';
import { Pager, Button } from './ResourceControls.jsx';
import { Export } from './RunDecisionExport.jsx';
import { referenceNotice } from './RunDecisionMetrics.jsx';
import { Reasons } from './RunReasons.jsx';
import { scalar, metricText, differenceText, metricDefinition } from './RunDecisionResourceMetrics.js';
import T from './WorkbenchTerms.js';
import A from './RunDecisionAPI.js';
import F from './WorkbenchFormat.js';
import WorkbenchDatePickerModel from './WorkbenchDatePickerModel.js';
import { useQuery } from './shared/session/query.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import APSWorkbenchTransport from './shared/network/transport.js';
import RunDecisionResourceHeatmap from './RunDecisionResourceHeatmap.jsx';
import { failure } from './shared/contract/kit.js';

const leafKeys = [
  'resource_kind',
  'resource_ref',
  'pressure_filter',
  'pressure_threshold',
  'grain',
  'display_start',
  'display_end',
  'sort',
  'order',
  'page',
  'size',
  'snapshot_ref',
  'heatmap_page',
  'heatmap_size',
  'heatmap_mode',
  'heatmap_focus',
  'day_resource_ref',
  'day_page',
  'day_size',
  'day_snapshot_ref',
  'day_bucket_start',
  'day_bucket_end',
  'day_grain',
];
const sorts = [
  ['after_peak_utilization', '当前单日最高占用比例'],
  ['after_utilization', '当前班表内占用比例'],
  ['utilization_delta', '占用比例增幅'],
  ['after_demand_hours', '当前逐工序占用合计'],
  ['after_available_hours', '当前可排总时长'],
  ['label', '资源名称'],
];
const pressureFilters = [
  ['all', '全部资源'],
  ['high_pressure', '高负荷'],
  ['demand_overload', '需求超载'],
  ['off_shift_actual_work', '非工作时段实绩'],
  ['zero_capacity_reservation', '零容量时段预约'],
  ['conflicts', '班表内冲突'],
  ['unknown', '班表待确认'],
];
const grains = [
  ['hour', '小时'],
  ['shift', '班次'],
  ['day', '天'],
  ['week', '周'],
];
const noReferenceRanking = '没有参照方案，不能按增量排名';
function storedQuery(query, cohort, scope) {
  const stored = Object.fromEntries(Object.entries(query).filter(([key]) => leafKeys.includes(key))),
    next = A.savedResourceView(stored, cohort, scope),
    refs = cohort[next.resource_kind || 'machine'];
  if (next.day_resource_ref && !refs.includes(next.day_resource_ref)) {
    delete next.day_resource_ref;
    delete next.day_snapshot_ref;
    delete next.day_bucket_start;
    delete next.day_bucket_end;
    delete next.day_grain;
    next.day_page = 1;
  }
  if (next.heatmap_focus && !refs.includes(next.heatmap_focus.resource_ref)) delete next.heatmap_focus;
  if (next.day_bucket_start && (next.day_bucket_start < scope.range_start || next.day_bucket_end > scope.range_end)) {
    delete next.day_bucket_start;
    delete next.day_bucket_end;
    delete next.day_grain;
    delete next.day_snapshot_ref;
    delete next.heatmap_focus;
    next.day_page = 1;
  }
  return next;
}
function Metric({ value, field }) {
  const subtotal = value['known_' + field];
  return (
    <>
      <strong title={value[field] == null ? undefined : String(value[field])}>{metricText(value, field)}</strong>
      {value[field] === null && subtotal !== null && subtotal !== undefined && (
        <small>已知小计 {scalar(subtotal, field)}</small>
      )}
      {field === 'utilization_ratio' && value.numerator_hours !== null && value.denominator_hours !== null && (
        <details className="rd-summary-basis">
          <summary>计算</summary>
          <span>
            {scalar(value.numerator_hours)} / {scalar(value.denominator_hours)} 小时
          </span>
        </details>
      )}
      {field === 'balance_cv' && value.balance_reason && <small>{value.balance_reason.message}</small>}
    </>
  );
}
function Pair({ row, field, absent }) {
  return (
    <>
      <Metric value={row.after} field={field} />
      <small>基准 {absent && field !== 'available_hours' ? '缺失' : metricText(row.before, field)}</small>
      <small>{differenceText(row, field)}</small>
    </>
  );
}
const filterSideLabels = { before: '基准命中', after: '当前命中' };
function hasFlags(value) {
  return Boolean(
    value &&
      (value.high_pressure === true ||
        value.demand_overload === true ||
        value.off_shift_actual_work === true ||
        value.zero_capacity_reservation === true ||
        value.conflict === true ||
        value.unknown_days > 0),
  );
}
function Flags({ value, kind, definitions, sideLabel, side }) {
  if (!hasFlags(value)) return null;
  return (
    <div className="rres-flags" data-rres-flags-side={side || undefined}>
      {sideLabel && <span className="rc-muted">{sideLabel + '：'}</span>}
      {value.high_pressure === true && (
        <span className="rd-badge rres-pressure">
          {metricDefinition('high_pressure_count', kind, definitions).label}
        </span>
      )}
      {value.demand_overload === true && <span className="rd-badge rres-pressure">需求超载</span>}
      {value.off_shift_actual_work === true && <span className="rd-badge rres-zero">非工作时段实绩</span>}
      {value.zero_capacity_reservation === true && <span className="rd-badge rres-zero">零容量时段预约</span>}
      {value.conflict === true && <span className="rd-badge rres-conflict">班表内安排冲突</span>}
      {value.unknown_days > 0 && <span className="rd-badge">班表待确认 {value.unknown_days} 天</span>}
    </div>
  );
}
function SideFlags({ before, after, kind, definitions, absent, matchedSides }) {
  const showBefore = !absent && hasFlags(before);
  const showAfter = hasFlags(after);
  const hits = matchedSides && matchedSides.length ? matchedSides : null;
  if (!showBefore && !showAfter && !hits) return null;
  return (
    <div className="rres-side-flags">
      {hits && hits.includes('before') && (
        <div className="rres-flags" data-rres-filter-hit={hits.join(',')}>
          {hits.map((side) => (
            <span key={side} className="rd-badge rres-zero">
              {filterSideLabels[side]}
            </span>
          ))}
        </div>
      )}
      {showAfter && (
        <Flags
          value={after}
          kind={kind}
          definitions={definitions}
          side="after"
          sideLabel={showBefore ? '当前' : undefined}
        />
      )}
      {showBefore && <Flags value={before} kind={kind} definitions={definitions} side="before" sideLabel="基准" />}
    </div>
  );
}
function Summary({ data, definitions }) {
  const fields = ['available_hours', 'occupied_hours', 'utilization_ratio'];
  const kind = data.filters.resource_kind,
    unit = metricDefinition('used_resource_count', kind, definitions).unit;
  return (
    <div className="rres-summary">
      <div className="wb-table-frame" data-sticky-head>
        <table className="wb-table rres-summary-table" aria-label="资源使用汇总">
          <caption className="wb-visually-hidden">本次涉及资源在所选时间范围内的汇总</caption>
          <thead>
            <tr>
              <th scope="col">方案 / 涉及资源</th>
              {fields.map((field) => (
                <th scope="col" key={field}>
                  {T.resource_metric_labels[field]}
                  {field.endsWith('_hours') && <small>小时</small>}
                </th>
              ))}
              <th scope="col">需关注的资源</th>
            </tr>
          </thead>
          <tbody>
            {[
              ['before', '比较基准'],
              ['after', '当前方案'],
            ].map(([side, label]) => {
              const value = data.summary[side],
                absent = side === 'before' && data.baseline.state !== 'available';
              return (
                <tr key={side}>
                  <th scope="row">
                    {label}
                    <small>
                      {absent
                        ? '比较基准缺失'
                        : '已安排 ' +
                          scalar(value.used_resource_count) +
                          ' / 涉及 ' +
                          scalar(value.resource_count) +
                          ' ' +
                          unit}
                    </small>
                  </th>
                  {fields.map((field) => (
                    <td key={field}>
                      {absent && field !== 'available_hours' ? '比较基准缺失' : <Metric value={value} field={field} />}
                      {side === 'after' && <small>{differenceText(data.summary, field)}</small>}
                    </td>
                  ))}
                  <td>
                    {[
                      'high_pressure_count',
                      'off_shift_actual_work_count',
                      'zero_capacity_reservation_count',
                      'conflict_resource_count',
                      'unknown_day_resource_count',
                    ].map((field) => {
                      const def = metricDefinition(field, kind, definitions);
                      return (
                        (value[field] === null || value[field] > 0) && (
                          <span key={field}>
                            {def.label} {scalar(value[field])} {def.unit}
                            {field === 'high_pressure_count' &&
                              value[field] === null &&
                              value.known_high_pressure_count !== null && (
                                <small>
                                  已知 {scalar(value.known_high_pressure_count)} {def.unit}
                                </small>
                              )}
                          </span>
                        )
                      );
                    })}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}
function Calculation({ data }) {
  const fields = ['summed_load_hours', 'demand_ratio', 'balance_cv'];
  return (
    <details className="rres-basis">
      <summary>详细占用统计与计算说明</summary>
      <div className="wb-table-frame" data-sticky-head>
        <table className="wb-table">
          <thead>
            <tr>
              <th scope="col">方案</th>
              {fields.map((field) => (
                <th scope="col" key={field}>
                  {T.resource_metric_labels[field]}
                  {field.endsWith('_hours') && <small>小时</small>}
                </th>
              ))}
              <th scope="col">班表资料</th>
            </tr>
          </thead>
          <tbody>
            {[
              ['before', '比较基准'],
              ['after', '当前方案'],
            ].map(([side, label]) => {
              const value = data.summary[side],
                absent = side === 'before' && data.baseline.state !== 'available';
              return (
                <tr key={side}>
                  <th scope="row">{label}</th>
                  {fields.map((field) => (
                    <td key={field}>
                      {absent ? '比较基准缺失' : <Metric value={value} field={field} />}
                      {side === 'after' && <small>{differenceText(data.summary, field)}</small>}
                    </td>
                  ))}
                  <td>
                    已保存 {scalar(value.known_capacity_count)} · 待确认 {scalar(value.unknown_capacity_count)} 个
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <p>
        可排总时长来自保存的资源班表（人员按所设同时看机上限折算机位总时长），未乘效率。班表内已占时间在同时看机上限内按实际并行机位计入，超过上限且含计划安排的部分另计排程冲突（纯历史实绩并行不计排程冲突）；逐工序占用合计分别计算各道工序。两项除以可排总时长得到占用比例和需求比例，需求比例可超过
        100%。高负荷用于关注资源使用情况，需求超载与资源冲突分别核对。
      </p>
      <p>
        本明细的高负荷关注线为 ≥{F.percent(data.filters.pressure_threshold)}
        。统计范围详细统计按单日班表内占用达到关注线的资源计一次；热力图按当前时间粒度展开，周保留高负荷天数。资源均衡度（CV）使用固定集合全部正容量资源，并按可排总时长加权，正容量空闲资源以
        0 参与。
      </p>
      <p>
        安排跨度跨非工作时段的部分单列在详情：既有计划安排的保留跨度（可包含正常跨夜暂停），也有已保存的班外现场实绩。非工作时段不计班表内加工占用，实际班外加工以保存的现场工作片段为依据。统计范围占用比例按占用工时之和除以可排工时之和计算，热力图分页只改变当前显示时段。
      </p>
    </details>
  );
}
function Coverage({ data }) {
  return (
    <details className="rres-coverage">
      <summary>正式安排对照与未安排工序</summary>
      {[
        ['before', '基准'],
        ['after', '当前方案'],
      ].map(([side, label]) => {
        const value = data.coverage[side],
          missing = T.missing_arrangements(value.unplanned_operation_count, value.deferred_operation_count);
        if (side === 'before' && data.baseline.state !== 'available')
          return (
            <div key={side}>
              <strong>{label}：</strong>
              <span>{referenceNotice(data)}未安排工序与正式安排对照待确认。</span>
            </div>
          );
        return (
          <div key={side}>
            <strong>{label}：</strong>
            {value.formal_state === 'absent' ? (
              '排产时尚无正式计划。'
            ) : (
              <>
                包含正式计划工序 {scalar(value.covered_formal_operation_count)} / {scalar(value.formal_operation_count)}{' '}
                道{!value.formal_coverage_complete && ' · 还有正式工序未包含在内'}
              </>
            )}
            {missing && <span>{missing}</span>}
            {value.missing_formal_arrangements.length > 0 && (
              <details>
                <summary>缺失的正式安排 · {value.missing_formal_operation_count} 道工序</summary>
                {value.missing_formal_arrangements.map((item) => (
                  <div key={item.row_ref}>
                    {item.batch_label} · {item.process_label}
                  </div>
                ))}
              </details>
            )}
          </div>
        );
      })}
    </details>
  );
}
// onDrill 为空：明细是过渡展示值，定位按钮保留位置但不可点（本文件各定位按钮同此）。
function Locate({ row, onDrill }) {
  return (
    <div className="rd-locate">
      <Button icon="chart-gantt" className="mini" disabled={!onDrill} onClick={() => onDrill(row.drill.selected)}>
        查看当前甘特
      </Button>
      <Button
        icon="chart-gantt"
        className="mini"
        disabled={!onDrill || !row.drill.reference}
        onClick={() => onDrill(row.drill.reference)}
      >
        查看对照甘特
      </Button>
    </div>
  );
}
function resourceText(data, ref, label) {
  return F.resourceLabel(data.resource_business_codes[ref], label);
}
function ResourceTable({ data, definitions, onFocus, onDrill }) {
  const fields = ['available_hours', 'occupied_hours', 'utilization_ratio'],
    extraFields = ['summed_load_hours', 'demand_ratio', 'outside_calendar_hours', 'overlap_hours'];
  return (
    <div className="rc-table wb-table-frame rres-table-frame" data-sticky-head data-sticky-actions>
      <table className="wb-table rres-resource-table" aria-label="逐项资源影响">
        <caption className="wb-visually-hidden">当前方案、比较基准及差值，范围沿用上方时间选择</caption>
        <thead>
          <tr>
            <th scope="col" className="wb-col-key">
              {T.resource_kinds[data.filters.resource_kind]} / 逐日明细
            </th>
            {fields.map((field) => (
              <th scope="col" key={field}>
                {T.resource_metric_labels[field]}
                {field.endsWith('_hours') && <small>小时</small>}
              </th>
            ))}
            <th scope="col">详细占用统计</th>
            <th scope="col">单日最高占用比例 / 异常</th>
            <th scope="col" className="wb-col-actions">
              定位甘特
            </th>
          </tr>
        </thead>
        <tbody>
          {data.items.map((row) => (
            <tr key={row.resource_ref} data-decision-resource={row.resource_ref}>
              <td className="wb-col-key">
                <strong>{resourceText(data, row.resource_ref, row.label)}</strong>
                <Button icon="calendar-days" className="mini" disabled={!onFocus} onClick={() => onFocus(row)}>
                  查看逐日
                </Button>
              </td>
              {fields.map((field) => (
                <td key={field}>
                  <Pair row={row} field={field} absent={data.baseline.state !== 'available'} />
                </td>
              ))}
              <td>
                <details className="rres-day-facts">
                  <summary>查看统计</summary>
                  {extraFields.map((field) => (
                    <div key={field}>
                      <strong>
                        {T.resource_metric_labels[field]}
                        {field.endsWith('_hours') && ' · 小时'}
                      </strong>
                      <Pair row={row} field={field} absent={data.baseline.state !== 'available'} />
                    </div>
                  ))}
                </details>
              </td>
              <td>
                <Pair row={row} field="peak_utilization" absent={data.baseline.state !== 'available'} />
                <SideFlags
                  before={row.before}
                  after={row.after}
                  kind={data.filters.resource_kind}
                  definitions={definitions}
                  absent={data.baseline.state !== 'available'}
                  matchedSides={row.filter_summary.matched_sides}
                />
                <Reasons rows={row.after.issues} />
                {data.baseline.state === 'available' && row.before.issues && row.before.issues.length > 0 && (
                  <Reasons rows={row.before.issues} />
                )}
              </td>
              <td className="wb-col-actions">
                <Locate row={row} onDrill={onDrill} />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
function Rankings({ data, onFocus, onAll }) {
  const referenced = data.baseline.state === 'available';
  return (
    <div className="rres-rankings">
      {[
        ['top_pressure', '单日占用比例最高', 'after_peak_utilization'],
        ['top_increase', '占用比例增幅最大', 'utilization_delta'],
      ].map(([key, label, sort]) => (
        <details key={key}>
          <summary>
            {label} · 前 {data.rankings.limit} 个
          </summary>
          {key === 'top_increase' && !referenced ? (
            <p className="rc-empty">{noReferenceRanking}</p>
          ) : (
            <>
              <ol>
                {data.rankings[key].map((row) => (
                  <li key={row.resource_ref}>
                    <Button className="btn link" data-wb-print-value disabled={!onFocus} onClick={() => onFocus(row)}>
                      {resourceText(data, row.resource_ref, row.label)}
                    </Button>
                    <span>
                      {key === 'top_pressure'
                        ? metricText(row.after, 'peak_utilization')
                        : differenceText(row, 'utilization_ratio')}
                    </span>
                  </li>
                ))}
              </ol>
              <Button className="btn link" disabled={!onAll} onClick={() => onAll(sort)}>
                在资源表展开全部
              </Button>
            </>
          )}
        </details>
      ))}
    </div>
  );
}
const reservationKey = (item) => item.row_ref + ':' + item.start + ':' + item.end;
const segmentKey = (item, index) => reservationKey(item) + ':' + index;
// 一侧时段的保存安排详情，逐日表与单格弹窗共用：reservations 是与时段相交的全部保存安排段，tasks 是其中班内有占用或班表不完整的段（带工序定位）；
// 其余段按后端 is_actual 分两类：已保存的现场报工实绩落在非工作时段（带工序定位），与计划安排跨非工作时段保留（单格弹窗传入 row，在保留段后给格级甘特入口；
// 逐日表由行末“定位”列定位）。该侧没有安排来源（参照侧无正式基准）时只写未记录，不冒充 0 段。
function DayFacts({ value, label, row, onDrill }) {
  if (!value.work_available)
    return (
      <div className="rres-day-facts">
        <span className="rc-muted">{label}安排未记录</span>
      </div>
    );
  const occupying = new Set(value.tasks.map(reservationKey)),
    others = value.reservations.filter((item) => !occupying.has(reservationKey(item)));
  const outsideActual = others.filter((item) => item.is_actual),
    retainedOnly = others.filter((item) => !item.is_actual);
  const note =
    value.tasks.length > 0
      ? ''
      : retainedOnly.length > 0 && outsideActual.length > 0
        ? '（含跨非工作时段保留与已报实绩，班内占用 0 小时）'
        : retainedOnly.length > 0
          ? '（跨非工作时段保留，班内占用 0 小时）'
          : outsideActual.length > 0
            ? '（非工作时段已报实绩，班内占用 0 小时）'
            : '';
  return (
    <details className="rres-day-facts">
      <summary>
        {label}：{value.reservations.length} 段安排记录{note}
        {value.conflicts.length > 0 ? ' · ' + value.conflicts.length + ' 段重叠' : ''}
      </summary>
      {value.conflicts.map((item, index) => {
        const range = F.rangeWithTitle(item.start, item.end);
        return (
          <div key={'conflict:' + index}>
            <strong>重叠时段</strong>
            <span title={range.title}>{range.text}</span>
            <Button icon="chart-gantt" className="mini" disabled={!onDrill} onClick={() => onDrill(item.drill)}>
              定位重叠
            </Button>
          </div>
        );
      })}
      {value.tasks.map((item, index) => {
        const range = F.rangeWithTitle(item.start, item.end);
        return (
          <div key={segmentKey(item, index)}>
            {item.batch_label} · {item.process_label}
            <small title={range.title}>{range.text}</small>
            <small>
              {item.occupied_hours === null
                ? '本时段班内占用待确认'
                : '本时段班内占用 ' + scalar(item.occupied_hours) + ' 小时'}
            </small>
            <Button icon="chart-gantt" className="mini" disabled={!onDrill} onClick={() => onDrill(item.drill)}>
              定位工序
            </Button>
          </div>
        );
      })}
      {outsideActual.map((item, index) => {
        const range = F.rangeWithTitle(item.start, item.end);
        return (
          <div key={segmentKey(item, index)}>
            {item.batch_label} · {item.process_label}
            <small title={range.title}>{range.text}</small>
            <small>本时段已报实绩 {scalar(item.span_hours)} 小时 · 非工作时段（班内占用 0 小时）</small>
            <Button icon="chart-gantt" className="mini" disabled={!onDrill} onClick={() => onDrill(item.drill)}>
              定位工序
            </Button>
          </div>
        );
      })}
      {retainedOnly.length > 0 && (
        <>
          {retainedOnly.map((item, index) => {
            const range = F.rangeWithTitle(item.start, item.end);
            return (
              <div key={segmentKey(item, index)}>
                {item.batch_label} · {item.process_label}
                <small title={range.title}>{range.text}</small>
                <small>
                  本时段保留跨度 {scalar(item.span_hours)} 小时 · 班内占用 {scalar(item.occupied_hours)} 小时
                </small>
              </div>
            );
          })}
          {row && <Locate row={row} onDrill={onDrill} />}
        </>
      )}
      {value.reservation_overlaps.map((item, index) => {
        const range = F.rangeWithTitle(item.start, item.end);
        return (
          <p key={'overlap:' + index} title={range.title}>
            保留安排重叠：{range.text}
          </p>
        );
      })}
      <Reasons rows={value.issues} />
    </details>
  );
}
// result 是展示值；live 是当前身份的逐日结果，过渡展示期间为 null：导出、翻页和续票只认它。
function Days({ result, live, query, definitions, onQuery, onRefresh, onClose, onDrill }) {
  const data = result.data,
    fields = ['available_hours', 'occupied_hours', 'utilization_ratio'],
    extraFields = ['summed_load_hours', 'demand_ratio', 'outside_calendar_hours', 'overlap_hours'];
  return (
    <section className="rres-days" aria-label="资源逐日数值明细">
      <div className="rc-heading">
        <h3>
          {T.resource_kinds[data.resource.kind]} · {resourceText(data, data.resource.ref, data.resource.label)} ·
          逐日数值明细
        </h3>
        <div className="rc-tools">
          <Export
            key={live ? live.meta.snapshot_ref : 'unavailable'}
            result={live}
            initialSection="resource-days"
            filterQuery={{ ...query, ...data.filters }}
            onRefresh={onRefresh}
          />
          <Button icon="x" aria-label="关闭资源逐日明细" onClick={onClose} />
        </div>
      </div>
      <div className="rc-table wb-table-frame rres-table-frame" data-sticky-head data-sticky-actions>
        <table className="wb-table rres-days-table" aria-label="单资源逐日占用与重叠">
          <caption className="wb-visually-hidden">逐日数值明细、保存的工序安排与重叠定位</caption>
          <thead>
            <tr>
              <th scope="col" className="wb-col-key">
                日期
              </th>
              {fields.map((field) => (
                <th key={field} scope="col">
                  {T.resource_metric_labels[field]}
                  {field.endsWith('_hours') && <small>小时</small>}
                </th>
              ))}
              <th scope="col">详细占用统计</th>
              <th scope="col">安排明细 / 异常</th>
              <th scope="col" className="wb-col-actions">
                定位
              </th>
            </tr>
          </thead>
          <tbody>
            {data.items.map((day) => {
              const dayRange = F.rangeWithTitle(day.start, day.end);
              return (
                <tr
                  key={day.date}
                  data-resource-date={day.date}
                  data-selected={query.focus_date === day.date || undefined}
                >
                  <td className="wb-col-key">
                    <strong>{F.date(day.date)}</strong>
                    <details className="rres-day-facts">
                      <summary>计算时段</summary>
                      <span title={dayRange.title}>{dayRange.text}</span>
                      <small>包含开始时间，结束时间不包含在内。</small>
                    </details>
                  </td>
                  {fields.map((field) => (
                    <td key={field}>
                      <Pair row={day} field={field} absent={data.baseline.state !== 'available'} />
                    </td>
                  ))}
                  <td>
                    <details className="rres-day-facts">
                      <summary>查看统计</summary>
                      {extraFields.map((field) => (
                        <div key={field}>
                          <strong>
                            {T.resource_metric_labels[field]}
                            {field.endsWith('_hours') && ' · 小时'}
                          </strong>
                          <Pair row={day} field={field} absent={data.baseline.state !== 'available'} />
                        </div>
                      ))}
                    </details>
                  </td>
                  <td>
                    <SideFlags
                      before={day.before}
                      after={day.after}
                      kind={data.resource.kind}
                      definitions={definitions}
                      absent={data.baseline.state !== 'available'}
                    />
                    <DayFacts value={day.after} label="当前方案" onDrill={onDrill} />
                    <DayFacts value={day.before} label="基准" onDrill={onDrill} />
                  </td>
                  <td className="wb-col-actions">
                    <Locate row={day} onDrill={onDrill} />
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <div className="rc-heading">
        <label>
          每页{' '}
          <select
            aria-label="资源逐日每页条数"
            value={data.page.size}
            disabled={!live}
            onChange={(event) => onQuery({ size: Number(event.target.value) })}
          >
            <option value="20">20 天</option>
            <option value="50">50 天</option>
          </select>
        </label>
        <Pager
          label="资源逐日"
          page={data.page.number}
          pages={data.page.pages}
          disabled={!live}
          onPage={(page) => onQuery({ page }, true)}
        />
      </div>
    </section>
  );
}
// result、live 同 Days；busy 是逐日读取进行中，result 此时是上一次的展示值。
// 整个范围还是单个时段按展示中的结果（result.data.filters.bucket_start）定：读取进行中标题、摘要、时段列表、分页与「查看整个范围」都与屏上数据同源。
function SelectedWindow({
  result,
  live,
  busy,
  query,
  definitions,
  onQuery,
  onRefresh,
  onClose,
  onWhole,
  onDrill,
  revealToken,
  onRevealed,
}) {
  const data = result.data,
    whole = data.filters.bucket_start === null,
    cell = whole ? { ...data.summary, start: data.scope.range_start, end: data.scope.range_end } : data.items[0],
    value = cell.after,
    heading = React.useRef(null);
  const periods = whole ? data.items : [cell],
    hasTasks = periods.some((period) => period.after.tasks.length > 0);
  const cellRange = F.rangeWithTitle(cell.start, cell.end),
    displayRange =
      whole && data.display_scope ? F.rangeWithTitle(data.display_scope.start, data.display_scope.end) : null;
  React.useEffect(() => {
    if (revealToken === null) return;
    const active = document.activeElement;
    const keepFocus =
      !active || active === document.body || active === document.documentElement || active === revealToken.opener;
    if (keepFocus) {
      heading.current.focus({ preventScroll: true });
      heading.current.scrollIntoView({ block: 'start' });
    }
    onRevealed(revealToken.token);
  }, [revealToken]);
  return (
    <section className="rres-selected-window" aria-label="所选资源时段安排" aria-busy={busy || undefined}>
      <div className="rc-heading">
        <div>
          <h3 ref={heading} tabIndex={-1} title={whole ? undefined : cellRange.title}>
            {resourceText(data, data.resource.ref, data.resource.label)} · {whole ? '整个统计范围' : cellRange.text}
          </h3>
          {whole && (
            <p className="rres-window-note" title={cellRange.title}>
              {cellRange.text}
            </p>
          )}
        </div>
        <div className="rc-tools">
          <Export
            key={live ? live.meta.snapshot_ref : 'unavailable'}
            result={live}
            initialSection="resource-days"
            filterQuery={{ ...query, ...data.filters }}
            onRefresh={onRefresh}
          />
          {!whole && (
            <Button icon="calendar-days" disabled={!live} onClick={onWhole}>
              查看整个范围
            </Button>
          )}
          <Button icon="x" aria-label="关闭资源时段安排" onClick={onClose} />
        </div>
      </div>
      <div className="rres-contribution-summary">
        <div>
          班内已占 / 可排时长
          <strong>
            {scalar(value.occupied_hours)} / {scalar(value.available_hours)} 小时
          </strong>
        </div>
        <div>
          对照已占 · {data.baseline.label || '比较基准'}
          <strong>
            {data.baseline.state === 'available' ? scalar(cell.before.occupied_hours) + ' 小时' : '对照未记录'}
          </strong>
        </div>
        <div>
          {whole ? '占用比例' : '关联工序（道）'}
          <Metric value={value} field={whole ? 'utilization_ratio' : 'contribution_operation_count'} />
        </div>
      </div>
      <SideFlags
        before={cell.before}
        after={value}
        kind={data.resource.kind}
        definitions={definitions}
        absent={data.baseline.state !== 'available'}
      />
      {whole && (
        <p className="rres-window-note" title={displayRange ? displayRange.title : undefined}>
          以下为本页日期范围 · {displayRange ? displayRange.text : '没有日期记录'}
        </p>
      )}
      {hasTasks ? (
        <div className="rres-contributions">
          {periods.map((period) => {
            if (period.after.tasks.length === 0) return null;
            const periodRange = whole ? F.rangeWithTitle(period.start, period.end) : null;
            return (
              <div className="rres-contribution-period" key={period.bucket_key || period.date}>
                {whole && <h4 title={periodRange.title}>{periodRange.text}</h4>}
                {period.after.tasks.map((item, index) => {
                  const itemRange = F.rangeWithTitle(item.start, item.end);
                  return (
                    <div className="rres-contribution-row" key={segmentKey(item, index)}>
                      <div>
                        <Button
                          className="btn link"
                          data-resource-batch={item.batch_ref}
                          data-wb-print-value
                          disabled={!onDrill}
                          onClick={() =>
                            onDrill({
                              ...item.drill,
                              batch_ref: item.batch_ref,
                              operation_ref: undefined,
                              selected_row_ref: undefined,
                              selected_segment_index: undefined,
                            })
                          }
                        >
                          {item.batch_label}
                        </Button>
                        <span>{item.process_label}</span>
                      </div>
                      <div>
                        <span title={itemRange.title}>{itemRange.text}</span>
                        <small>本时段班内占用 {scalar(item.occupied_hours)} 小时</small>
                      </div>
                      <Button
                        icon="chart-gantt"
                        className="mini"
                        disabled={!onDrill}
                        onClick={() => onDrill(item.drill)}
                      >
                        看甘特
                      </Button>
                    </div>
                  );
                })}
              </div>
            );
          })}
        </div>
      ) : (
        <p className="rc-empty">
          {whole ? '当前显示日期' : '这个时段'}
          {periods.some((period) => period.after.occupied_hours === null)
            ? '班表内占用待确认。'
            : '没有班表内工序占用。'}
        </p>
      )}
      {whole && (
        <div className="rc-heading rres-contribution-pages">
          <label>
            每页
            <select
              aria-label="资源贡献日期每页"
              value={data.page.size}
              disabled={!live}
              onChange={(event) => onQuery({ size: Number(event.target.value) })}
            >
              <option value="20">20 天</option>
              <option value="50">50 天</option>
            </select>
          </label>
          <Pager
            label="资源贡献日期"
            page={data.page.number}
            pages={data.page.pages}
            disabled={!live}
            onPage={(page) => onQuery({ page }, true)}
          />
        </div>
      )}
      {whole ? (
        <details className="rres-basis">
          <summary>逐日数值</summary>
          <Days
            result={result}
            live={live}
            definitions={definitions}
            query={query}
            onQuery={onQuery}
            onRefresh={onRefresh}
            onClose={onClose}
            onDrill={onDrill}
          />
        </details>
      ) : (
        <details className="rres-basis">
          <summary>占用详情</summary>
          <DayFacts value={value} label="当前方案" row={cell} onDrill={onDrill} />
          <DayFacts value={cell.before} label="对照" row={cell} onDrill={onDrill} />
          <p>
            占用按安排与已保存可排班段的交集计算。安排跨度跨非工作时段 {scalar(value.outside_calendar_hours)}{' '}
            小时；班内逐工序占用合计 {scalar(value.summed_load_hours)} 小时。
          </p>
        </details>
      )}
      {whole && (
        <>
          <Reasons rows={value.issues} />
          {data.baseline.state === 'available' && cell.before.issues && cell.before.issues.length > 0 && (
            <Reasons rows={cell.before.issues} />
          )}
        </>
      )}
    </section>
  );
}
function RangeControls({ scope, onRange, title }) {
  const [value, setValue] = React.useState({
      range_start: F.dateTime(scope.range_start, { seconds: true, fractions: true }),
      range_end: F.dateTime(scope.range_end, { seconds: true, fractions: true }),
    }),
    [error, setError] = React.useState(null),
    [open, setOpen] = React.useState(false),
    entry = React.useRef(null);
  React.useEffect(() => {
    setValue({
      range_start: F.dateTime(scope.range_start, { seconds: true, fractions: true }),
      range_end: F.dateTime(scope.range_end, { seconds: true, fractions: true }),
    });
    setError(null);
  }, [scope.range_start, scope.range_end]);
  function close() {
    setOpen(false);
    const button = entry.current && entry.current.querySelector('button');
    if (button) button.focus({ preventScroll: true });
  }
  function apply(event) {
    event.preventDefault();
    try {
      const time = WorkbenchDatePickerModel.factoryTime;
      const range_start = time(value.range_start),
        range_end = time(value.range_end);
      // 读取范围的本地拦截：后端在请求准入时（admit_decision_query，点查排产作业之前）就以 422 拒绝倒置范围（不带字段路径），这里直接提示，省去一次注定被拒的请求。
      if (!range_start || !range_end || range_start >= range_end) {
        setError(failure('请选择开始早于结束的资源时间范围。'));
        return;
      }
      onRange({ range_start, range_end });
      setError(null);
      close();
    } catch (problem) {
      setError(problem);
    }
  }
  return (
    <div className="rres-range-editor">
      <span ref={entry}>
        <Button
          icon="calendar-days"
          data-resource-range-entry
          data-wb-print-value
          aria-expanded={open}
          onClick={() => setOpen(!open)}
        >
          统计时间 · {F.compactRange(scope.range_start, scope.range_end)}
        </Button>
      </span>
      {open && (
        <form
          className="rres-range-controls"
          onSubmit={apply}
          onKeyDown={(event) => {
            if (event.key === 'Escape') {
              event.preventDefault();
              close();
            }
          }}
        >
          <label>
            开始（包含）
            <input
              type="text"
              data-picker-type="factory-local"
              aria-label={title + '开始'}
              value={value.range_start}
              onChange={(event) => setValue({ ...value, range_start: event.target.value })}
            />
          </label>
          <label>
            结束（不含）
            <input
              type="text"
              data-picker-type="factory-local"
              aria-label={title + '结束'}
              value={value.range_end}
              onChange={(event) => setValue({ ...value, range_end: event.target.value })}
            />
          </label>
          <Button icon="check" type="submit">
            应用范围
          </Button>
          <Button onClick={close}>收起</Button>
          <C.ErrorBox error={error} />
        </form>
      )}
    </div>
  );
}
// stale：result 是方案对比页读取进行中的过渡展示值（见 RunDecisionComparison.Workspace）。
function Pane({ result, stale, query, onQuery, onView, onRange, onDrill, enabled }) {
  const { unlockSidebar } = WorkbenchPageContext.usePageLocate();
  const overview = result.data,
    scope = overview.scope,
    runRef = overview.run.run_ref,
    host = React.useRef(null);
  const shared = {
    comparison_mode: scope.comparison_mode,
    resource_view: scope.resource_view,
    selected_candidate_ref: scope.selected_candidate_ref,
    range_start: scope.range_start,
    range_end: scope.range_end,
    ...(scope.comparison_mode === 'candidates' ? { reference_candidate_ref: scope.reference.candidate_ref } : {}),
  };
  const stored = storedQuery(query, scope.resource_refs, scope),
    q = A.resourceScope(runRef, { ...stored, heatmap_size: stored.heatmap_size || 7, ...shared });
  const storedKey = JSON.stringify(stored);
  React.useEffect(() => {
    if (!enabled || stale) return;
    const prior = Object.fromEntries(Object.entries(query).filter(([key]) => leafKeys.includes(key)));
    if (JSON.stringify(prior) !== storedKey) onQuery(stored);
  }, [enabled, stale, storedKey, JSON.stringify(query)]);
  const consumed = React.useRef(null),
    qKey = JSON.stringify(q),
    queryDeps = [runRef, qKey, result];
  const queryIdentity = React.useMemo(() => ({}), queryDeps);
  const [pausedIdentity, setPausedIdentity] = React.useState(null);
  const paused = pausedIdentity === queryIdentity;
  const read = useQuery(
    (signal) => {
      if (signal.aborted) throw new DOMException('读取已取消', 'AbortError');
      // 资源首屏顺带读回的资源结果只消费一次；失败信封由 APSWorkbenchTransport.envelopeFailure 统一解析。
      const embedded = result.data.resource_result;
      if (
        embedded &&
        consumed.current !== result &&
        JSON.stringify(A.resourceScope(runRef, { ...result.data.resource_query, ...shared })) === qKey
      ) {
        consumed.current = result;
        if (embedded.ok !== true) throw APSWorkbenchTransport.envelopeFailure(embedded, embedded.status);
        return embedded;
      }
      return A.resources(runRef, q, signal);
    },
    queryDeps,
    { enabled: enabled && !stale && !paused, keep: runRef + ':resources:' + q.selected_candidate_ref },
  );
  // detail 是展示值：本面板换范围、换筛选的读取进行中继续显示上一次结果。定位甘特、导出、翻页和续票只认 liveDetail——
  // 方案对比页在过渡展示（stale）或本面板读取进行中（read.result 为 null）时都是 null。逐日明细的 liveDays 同理。
  const detail = read.shown,
    liveDetail = stale ? null : read.result,
    drill = liveDetail ? onDrill : null;
  const data = detail && detail.data;
  const activeResource =
    q.resource_ref && data && data.filter_options.resources.find((row) => row.ref === q.resource_ref);
  const activeFilters = [
    activeResource && resourceText(data, activeResource.ref, activeResource.label),
    !['all', 'high_pressure', 'conflicts'].includes(q.pressure_filter) &&
      pressureFilters.find((row) => row[0] === q.pressure_filter)[1],
  ].filter(Boolean);
  const makeDayScope = (source) =>
    source.day_resource_ref
      ? A.resourceScope(
          runRef,
          {
            ...shared,
            resource_kind: q.resource_kind,
            resource_ref: source.day_resource_ref,
            grain: source.day_grain || 'day',
            bucket_start: source.day_bucket_start,
            bucket_end: source.day_bucket_end,
            pressure_threshold: q.pressure_threshold,
            page: source.day_page || 1,
            size: source.day_size || 20,
            snapshot_ref: source.day_snapshot_ref,
          },
          'resource-days',
        )
      : null;
  const dayRef = stored.day_resource_ref,
    dayQ = makeDayScope(stored);
  const dayKey = JSON.stringify(dayQ);
  const [revealIntent, setRevealIntent] = React.useState(null);
  const [dayOpener, setDayOpener] = React.useState(null);
  const revealSeq = React.useRef(0);
  const dayQueryDeps = [runRef, dayKey, result];
  const dayQueryIdentity = React.useMemo(() => ({}), dayQueryDeps);
  const [daysPausedIdentity, setDaysPausedIdentity] = React.useState(null);
  const daysPaused = daysPausedIdentity === dayQueryIdentity;
  // 同一资源（同一资源种类）的逐日明细换时段、换粒度、翻页以及父读取刷新的读取进行中，继续显示上一次逐日结果（days.shown，标 aria-busy）；
  // 导出、翻页、续票、查看整个范围与定位只认 liveDays（当前读取的结果），过渡展示或读取进行中时是 null。
  const days = useQuery((signal) => A.resourceDays(runRef, dayQ, signal), dayQueryDeps, {
    enabled: enabled && !stale && !!dayQ && !daysPaused,
    keep: JSON.stringify([runRef, dayRef, q.resource_kind]),
  });
  const liveDays = stale ? null : days.result;
  React.useEffect(() => {
    if (
      revealIntent &&
      (stale ||
        !enabled ||
        revealIntent.snapshot !== result.meta.snapshot_ref ||
        (days.error && revealIntent.dayKey === dayKey))
    ) {
      setRevealIntent(null);
    }
  }, [revealIntent, stale, enabled, result.meta.snapshot_ref, days.error, dayKey]);
  const activeReveal =
    !stale &&
    enabled &&
    liveDays &&
    revealIntent &&
    revealIntent.snapshot === result.meta.snapshot_ref &&
    revealIntent.dayKey === dayKey
      ? revealIntent.reveal
      : null;
  const consumeReveal = (token) =>
    setRevealIntent((current) => (current && current.reveal.token === token ? null : current));
  function beginReveal(next) {
    setRevealIntent({
      reveal: { token: ++revealSeq.current, opener: document.activeElement || null },
      snapshot: result.meta.snapshot_ref,
      dayKey: JSON.stringify(makeDayScope(next)),
    });
  }
  // type：filter 改筛选回第 1 页；page、heatmap 同票翻页；presentation 只改显示方式；cursor 是热力图单元格得到焦点时记下的光标；refresh 刷新回第 1 页。
  // 用户改筛选、翻页和显示方式：明细条件随方案对比页进侧栏记忆，解开侧栏锁；刷新不解锁，光标跟着焦点走（页面归还焦点也会触发），也不解锁。
  function change(value, type = 'filter') {
    if (type !== 'refresh' && type !== 'cursor') unlockSidebar();
    const next = { ...stored, ...value };
    if (type === 'filter' || type === 'refresh') {
      next.page = 1;
      delete next.snapshot_ref;
    }
    if (type === 'refresh' || value.pressure_threshold !== undefined) delete next.day_snapshot_ref;
    if (['page', 'heatmap'].includes(type) && liveDetail) next.snapshot_ref = liveDetail.meta.snapshot_ref;
    if (type === 'heatmap' && q.grain === 'hour') {
      next.page = 1;
      delete next.snapshot_ref;
      delete next.display_start;
      delete next.display_end;
    }
    if (value.resource_kind || value.grain) {
      if (value.resource_kind) delete next.resource_ref;
      delete next.display_start;
      delete next.display_end;
      delete next.day_resource_ref;
      delete next.day_snapshot_ref;
      delete next.day_bucket_start;
      delete next.day_bucket_end;
      delete next.day_grain;
      delete next.heatmap_focus;
      next.day_page = 1;
      next.heatmap_page = 1;
      setDayOpener(null);
    }
    setRevealIntent(null);
    setPausedIdentity(null);
    onQuery(next);
  }
  // An open day detail refreshes with the overview: a snapshot or pause change starts its one read, otherwise reload it.
  function refresh() {
    const reloadDays = !!dayRef && stored.day_snapshot_ref === undefined && !daysPaused;
    change({}, 'refresh');
    setDaysPausedIdentity(null);
    read.reload();
    if (reloadDays) days.reload();
  }
  function refreshDays(forceResetPage = false) {
    setRevealIntent(null);
    setDaysPausedIdentity(null);
    if (
      (forceResetPage || (days.error && days.error.code === 'snapshot_stale')) &&
      (stored.day_snapshot_ref !== undefined || (stored.day_page || 1) !== 1)
    ) {
      const next = { ...stored, day_page: 1 };
      delete next.day_snapshot_ref;
      onQuery(next);
    } else {
      days.reload();
    }
  }
  function focus(row, cell, trigger = 'cell') {
    const next = { ...stored, day_resource_ref: row.resource_ref, day_page: 1, day_grain: cell ? q.grain : 'day' };
    delete next.day_snapshot_ref;
    if (cell) {
      next.heatmap_focus = RunDecisionResourceHeatmap.cursor(row, cell, trigger);
      next.day_bucket_start = cell.start;
      next.day_bucket_end = cell.end;
    } else {
      next.heatmap_focus = { resource_ref: row.resource_ref };
      delete next.day_bucket_start;
      delete next.day_bucket_end;
    }
    setDayOpener({
      resource_ref: row.resource_ref,
      bucket_key: cell ? cell.bucket_key : null,
      trigger: cell ? trigger : 'entry',
    });
    beginReveal(next);
    unlockSidebar();
    setDaysPausedIdentity(null);
    onQuery(next);
  }
  // 打开、翻页、收起逐日明细与查看整个范围都由用户点击发起，同样解开侧栏锁；重试与刷新逐日（refreshDays）不解锁。
  function dayQuery(value, paging = false) {
    unlockSidebar();
    const next = { ...stored, day_page: paging ? value.page : 1, ...(value.size ? { day_size: value.size } : {}) };
    delete next.day_snapshot_ref;
    if (paging && liveDays) next.day_snapshot_ref = liveDays.meta.snapshot_ref;
    setRevealIntent(null);
    setDaysPausedIdentity(null);
    onQuery(next);
  }
  function closeDays() {
    unlockSidebar();
    setRevealIntent(null);
    setDayOpener(null);
    const next = { ...stored },
      owner = host.current;
    const origin = dayOpener && dayOpener.resource_ref === dayRef ? dayOpener : stored.heatmap_focus;
    delete next.day_resource_ref;
    delete next.day_snapshot_ref;
    delete next.day_bucket_start;
    delete next.day_bucket_end;
    delete next.day_grain;
    if (owner) {
      const sameResource = origin && origin.resource_ref === dayRef;
      const findMatch = (selector, predicate) => Array.from(owner.querySelectorAll(selector)).find(predicate);
      // 资源筛选下拉框在「更多筛选」折叠区里，收起时不可聚焦：只在展开时回到它，否则回到可见的资源面板。
      const target =
        (sameResource &&
          origin.trigger === 'continuation' &&
          origin.bucket_key &&
          findMatch(
            '.rres-continuation:not(:disabled)',
            (item) => item.dataset.resourceRef === dayRef && item.dataset.resourceContinuation === origin.bucket_key,
          )) ||
        (sameResource &&
          origin.bucket_key &&
          findMatch(
            '.rres-day-cell:not(:disabled)',
            (item) => item.dataset.resourceRef === dayRef && item.dataset.resourceBucket === origin.bucket_key,
          )) ||
        findMatch('[data-resource-entry]:not(:disabled)', (item) => item.dataset.resourceEntry === dayRef) ||
        owner.querySelector('details.rres-filter-details[open] select[aria-label="资源影响筛选资源"]:not(:disabled)') ||
        owner;
      target.focus({ preventScroll: true });
      target.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    }
    onQuery(next);
  }
  function wholeDays() {
    const next = { ...stored, day_page: 1, day_grain: 'day', heatmap_focus: { resource_ref: dayRef } };
    delete next.day_bucket_start;
    delete next.day_bucket_end;
    delete next.day_snapshot_ref;
    beginReveal(next);
    unlockSidebar();
    setDaysPausedIdentity(null);
    onQuery(next);
  }
  const busy = stale || read.loading;
  // 标题的资源种类与下面的工时汇总同出屏上这份结果（data.filters）：设备切人员的读取进行中，不出现人员标题配设备工时；还没有结果时按要读的种类写。
  const shownKind = data ? data.filters.resource_kind : q.resource_kind;
  return (
    <section ref={host} className="rres-pane" aria-label="资源使用对照" tabIndex={-1}>
      <div className="rc-heading rres-business-heading">
        <div>
          <h3>
            {scope.resource_view === 'selected_batches' ? '本次批次' : '完整安排'} · {T.resource_kinds[shownKind]}占用
          </h3>
          {data && (
            <p className="rc-muted">
              班内已排 <strong>{scalar(data.summary.after.occupied_hours)}</strong> / 可排{' '}
              <strong>{scalar(data.summary.after.available_hours)}</strong> 小时
            </p>
          )}
        </div>
        <div className="rres-segment" role="group" aria-label="资源影响种类">
          {Object.entries(T.resource_kinds).map(([value, label]) => (
            <Button
              key={value}
              aria-pressed={q.resource_kind === value}
              disabled={busy}
              onClick={() => change({ resource_kind: value })}
            >
              {label}
            </Button>
          ))}
        </div>
      </div>
      <div className="rres-time-controls">
        <div className="rres-grain-controls">
          <span>时间粒度</span>
          <div className="rres-segment" role="group" aria-label="资源时间粒度">
            {grains.map(([value, label]) => (
              <Button
                key={value}
                aria-pressed={q.grain === value}
                data-wb-print-value={q.grain === value ? '' : undefined}
                disabled={busy}
                onClick={() => change({ grain: value })}
              >
                {label}
              </Button>
            ))}
          </div>
        </div>
        <RangeControls
          scope={scope}
          title="统计时间"
          onRange={(value) => {
            setRevealIntent(null);
            setDayOpener(null);
            onRange(value);
          }}
        />
      </div>
      <div className="rd-detail-filters rres-primary-controls">
        <div className="rres-segment" role="group" aria-label="资源压力筛选">
          {[
            ['all', '全部'],
            ['high_pressure', '高负荷'],
            ['conflicts', '冲突'],
          ].map(([value, label]) => (
            <Button
              key={value}
              aria-pressed={q.pressure_filter === value}
              data-wb-print-value={q.pressure_filter === value ? '' : undefined}
              disabled={busy}
              onClick={() => change({ pressure_filter: value })}
            >
              {label}
            </Button>
          ))}
        </div>
        <label>
          关注线
          <select
            aria-label="资源高负荷关注线"
            value={q.pressure_threshold}
            disabled={busy}
            onChange={(event) => change({ pressure_threshold: Number(event.target.value) })}
          >
            {Array.from(new Set([0.8, 0.85, 0.9, 0.95, 1, q.pressure_threshold]))
              .sort((a, b) => a - b)
              .map((value) => (
                <option key={value} value={value}>
                  ≥{F.percent(value)}
                </option>
              ))}
          </select>
        </label>
        <details className="rres-filter-details">
          <summary>更多筛选{activeFilters.length > 0 && ' · ' + activeFilters.join(' · ')}</summary>
          <div className="rd-detail-filters">
            <label>
              统计对象
              <select
                aria-label="资源贡献范围"
                value={scope.resource_view}
                disabled={busy}
                onChange={(event) => {
                  setRevealIntent(null);
                  setDayOpener(null);
                  setPausedIdentity(null);
                  setDaysPausedIdentity(null);
                  onView(event.target.value);
                }}
              >
                {Object.entries(T.resource_views).map(([value, label]) => (
                  <option key={value} value={value}>
                    {label}
                  </option>
                ))}
              </select>
            </label>
            <label>
              资源
              <select
                aria-label="资源影响筛选资源"
                value={q.resource_ref || ''}
                disabled={busy || !data}
                onChange={(event) => change({ resource_ref: event.target.value || undefined })}
              >
                <option value="">全部{T.resource_kinds[q.resource_kind]}</option>
                {data &&
                  data.filter_options.resources
                    .filter((row) => row.kind === q.resource_kind)
                    .map((row) => (
                      <option key={row.ref} value={row.ref}>
                        {resourceText(data, row.ref, row.label)}
                      </option>
                    ))}
              </select>
            </label>
            <label>
              状态
              <select
                aria-label="资源全部状态筛选"
                value={q.pressure_filter}
                disabled={busy}
                onChange={(event) => change({ pressure_filter: event.target.value })}
              >
                {pressureFilters.map(([value, label]) => (
                  <option key={value} value={value}>
                    {label}
                  </option>
                ))}
              </select>
            </label>
            <label>
              排序
              <select
                aria-label="资源影响排序"
                value={q.sort}
                disabled={busy}
                onChange={(event) => change({ sort: event.target.value })}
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
                aria-label="资源影响顺序"
                value={q.order}
                disabled={busy}
                onChange={(event) => change({ order: event.target.value })}
              >
                <option value="desc">降序</option>
                <option value="asc">升序</option>
              </select>
            </label>
            <label>
              每页
              <select
                aria-label="资源影响每页条数"
                value={q.size}
                disabled={!liveDetail}
                onChange={(event) => change({ size: Number(event.target.value) })}
              >
                <option value="20">20 个</option>
                <option value="50">50 个</option>
              </select>
            </label>
          </div>
        </details>
        <div className="rc-tools rd-detail-actions">
          {data && (
            <Export
              key={liveDetail ? liveDetail.meta.snapshot_ref : 'unavailable'}
              result={liveDetail}
              initialSection="resources"
              filterQuery={{ ...q, ...data.filters }}
              onRefresh={refresh}
            />
          )}
          <Button icon="refresh-cw" aria-label="刷新资源影响" disabled={busy} onClick={refresh} />
        </div>
      </div>
      {q.grain === 'hour' && stored.display_start && (
        <Button
          className="btn link"
          disabled={busy}
          onClick={() => change({ display_start: undefined, display_end: undefined, heatmap_page: 1 })}
        >
          恢复整个统计范围
        </Button>
      )}
      <C.ErrorBox error={read.error} />
      {read.loading && (
        <div className="rc-tools">
          <span role="status">正在读取所选时间范围的资源使用情况。</span>
          <Button icon="x" onClick={() => setPausedIdentity(queryIdentity)}>
            取消读取
          </Button>
        </div>
      )}
      {paused && (
        <p className="rc-muted" role="status">
          资源影响读取已取消，点击刷新继续。
        </p>
      )}
      {data && (
        <>
          <Reasons rows={detail.warnings} />
          <RunDecisionResourceHeatmap.Heatmap
            data={data}
            definitions={overview.metric_definitions}
            mode={stored.heatmap_mode || 'after'}
            focus={stored.heatmap_focus}
            onMode={(heatmap_mode) => change({ heatmap_mode }, 'presentation')}
            onCursor={(heatmap_focus) => change({ heatmap_focus }, 'cursor')}
            onFocus={focus}
            onPage={(heatmap_page) => change({ heatmap_page }, 'heatmap')}
            onSize={(heatmap_size) => change({ heatmap_size, heatmap_page: 1 }, 'heatmap')}
            disabled={!liveDetail}
          />
          <div className="rc-heading rres-resource-pages">
            <span className="rc-muted">当前筛选 {data.page.total} 个资源</span>
            <Pager
              label="资源影响"
              page={data.page.number}
              pages={data.page.pages}
              disabled={!liveDetail}
              onPage={(page) => change({ page }, 'page')}
            />
          </div>
        </>
      )}
      <C.ErrorBox error={days.error} />
      {days.loading && (
        <div className="rc-tools">
          <span role="status">正在读取资源逐日数值与重叠安排。</span>
          <Button
            icon="x"
            onClick={() => {
              setRevealIntent(null);
              setDaysPausedIdentity(dayQueryIdentity);
            }}
          >
            取消逐日读取
          </Button>
        </div>
      )}
      {daysPaused && (
        <div className="rc-tools">
          <span role="status">资源逐日读取已取消。</span>
          <Button
            icon="refresh-cw"
            disabled={stale}
            onClick={() => {
              setDaysPausedIdentity(null);
              days.reload();
            }}
          >
            继续读取逐日
          </Button>
        </div>
      )}
      {days.error && (
        <div className="rc-tools">
          <Button icon="refresh-cw" onClick={() => refreshDays(false)}>
            重试逐日读取
          </Button>
          <Button onClick={closeDays}>关闭逐日明细</Button>
        </div>
      )}
      {days.shown && (
        <SelectedWindow
          result={days.shown}
          live={liveDays}
          busy={days.loading}
          definitions={overview.metric_definitions}
          query={{
            ...dayQ,
            focus_date:
              stored.heatmap_focus && stored.heatmap_focus.resource_ref === dayRef ? stored.heatmap_focus.date : null,
          }}
          onQuery={dayQuery}
          onRefresh={() => refreshDays(true)}
          onClose={closeDays}
          onWhole={wholeDays}
          onDrill={liveDays ? onDrill : null}
          revealToken={activeReveal}
          onRevealed={consumeReveal}
        />
      )}
      {data && (
        <details className="rres-statistics">
          <summary>数据来源</summary>
          <div className="rres-full-table">
            <h3>统计范围详细对照 · {data.page.total} 个资源</h3>
            <Summary data={data} definitions={overview.metric_definitions} />
            {data.items.length ? (
              <ResourceTable
                data={data}
                definitions={overview.metric_definitions}
                onFocus={liveDetail ? focus : null}
                onDrill={drill}
              />
            ) : (
              <p className="rc-empty">当前筛选没有资源记录。</p>
            )}
          </div>
          <Coverage data={data} />
          <Calculation data={data} />
          <Rankings
            data={data}
            onFocus={liveDetail ? focus : null}
            onAll={busy ? null : (sort) => change({ sort, order: 'desc', resource_ref: undefined })}
          />
        </details>
      )}
    </section>
  );
}
const RunDecisionResources = {
  Pane,
  ResourceTable,
  Days,
  SelectedWindow,
  Summary,
  Coverage,
  Rankings,
  RangeControls,
  Flags,
  storedQuery,
};
export {
  RunDecisionResources,
  Pane,
  ResourceTable,
  Days,
  SelectedWindow,
  Summary,
  Coverage,
  Rankings,
  RangeControls,
  Flags,
  storedQuery,
};
export default RunDecisionResources;
