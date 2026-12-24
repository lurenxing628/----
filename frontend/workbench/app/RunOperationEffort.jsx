import React from './shared/runtime/react.js';
import T from './WorkbenchTerms.js';
import F from './WorkbenchFormat.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import { Reasons } from './RunReasons.jsx';
import SegmentLaneModel from './SegmentLaneModel.js';

const amount = (value, suffix = '') =>
  value == null
    ? '未记录'
    : (typeof value === 'string' ? F.integerText(value) : F.number(value, { digits: 3, trim: true })) + suffix;
// 按占用片段的时间顺序列出各片资源，相邻同一资源只列一次；没有记录则不列。
function dedupeResources(resources) {
  return resources.filter((resource, index, list) => resource && (index === 0 || list[index - 1].ref !== resource.ref));
}
function occupiedResources(row, kind) {
  return dedupeResources(SegmentLaneModel.pieces(row).map((piece) => piece.seg[kind]));
}
function actualResources(row, kind) {
  return dedupeResources(SegmentLaneModel.actualSegments(row).map((seg) => seg[kind]));
}
function plannedResources(row, kind) {
  return dedupeResources(SegmentLaneModel.plannedSegments(row).map((seg) => seg[kind]));
}
// 一道工序一格工时的唯一写法：外协与在制续占均不按本次标准工时计，先看状态写词表文案；自制缺值写所在格的缺值词，有数按所在格的格式。
const isNonStandardState = (state) => state === 'not_applicable' || state === 'retained_continuation';
function hours(value, state, formatKnown, missingText) {
  if (isNonStandardState(state)) return T.effort_states[state];
  return value === null ? missingText : formatKnown(value);
}
// 同一格两侧“对照 → 当前”：两侧同属同一非标准工时状态，或同为标准工时且原值相同，只写一次；箭头按原值判断，不按显示文字。
function hoursPair(before, after, key, formatKnown, missingText) {
  const beforeNonStd = isNonStandardState(before.state),
    afterNonStd = isNonStandardState(after.state);
  const shown = hours(after[key], after.state, formatKnown, missingText);
  if (beforeNonStd && afterNonStd && before.state === after.state) return shown;
  if (!beforeNonStd && !afterNonStd && before[key] === after[key]) return shown;
  return hours(before[key], before.state, formatKnown, missingText) + ' → ' + shown;
}
// 工时详情里的一格：带“小时”，缺值写“—”。
const detailHours = (value, state) => hours(value, state, (known) => amount(known, ' 小时'), '—');
function Standard({ value }) {
  return (
    <details className="rd-effort-record">
      <summary>归档工序标准记录</summary>
      <dl>
        <div>
          <dt>标准准备</dt>
          <dd>{amount(value.setup_standard_hours, ' 小时')}</dd>
        </div>
        <div>
          <dt>{T.operation_effort_labels.unit_standard_hours}</dt>
          <dd>{amount(value.unit_standard_hours, ' 小时')}</dd>
        </div>
        <div>
          <dt>{T.operation_effort_labels.standard_total_hours}</dt>
          <dd>
            {value.state === 'not_applicable'
              ? T.effort_states.not_applicable
              : amount(value.standard_total_hours, ' 小时')}
          </dd>
        </div>
        <div>
          <dt>记录数量 / 剩余数量</dt>
          <dd>
            {amount(value.target_quantity)} / {amount(value.remaining_quantity)}
          </dd>
        </div>
      </dl>
      {value.reason && <small>{value.reason.message}</small>}
    </details>
  );
}
function Source({ value, showHours }) {
  const source = value.evidence_source;
  const labels = {
    run: '排产记录',
    candidate: '候选记录',
    trial: '试调记录',
    scenario: '试调记录',
    official: '正式计划记录',
  };
  return (
    <details className="rd-effort-record">
      <summary>需求依据与数量</summary>
      <dl>
        <div>
          <dt>工时来源</dt>
          <dd>{value.effort_basis ? T.effort_basis_labels[value.effort_basis] : '工时需求未保存'}</dd>
        </div>
        <div>
          <dt>{T.operation_effort_labels.requirement_role}</dt>
          <dd>{T.effort_roles[value.requirement_role]}</dd>
        </div>
        <div>
          <dt>{T.operation_effort_labels.target_quantity}</dt>
          <dd>
            {amount(value.target_quantity)} · {T.effort_quantity_bases[value.quantity_basis]}
          </dd>
        </div>
        <div>
          <dt>{T.operation_effort_labels.execution_target_quantity}</dt>
          <dd>
            {amount(value.execution_target_quantity)} · {T.effort_quantity_bases[value.execution_quantity_basis]}
          </dd>
        </div>
        <div>
          <dt>{T.operation_effort_labels.remaining_quantity}</dt>
          <dd>{amount(value.remaining_quantity)}</dd>
        </div>
        <div>
          <dt>保存来源</dt>
          <dd>
            {source ? labels[source.kind] : '工时来源缺失'}
            {source && source.version != null && ' · 第 ' + source.version + ' 版'}
          </dd>
        </div>
        {showHours && (
          <div>
            <dt>{T.operation_effort_labels.setup_state}</dt>
            <dd>{T.setup_states[value.setup_state]}</dd>
          </div>
        )}
      </dl>
      {showHours && (
        <>
          <span>
            准备 {detailHours(value.setup_standard_hours, value.state)} · 加工{' '}
            {detailHours(value.processing_standard_hours, value.state)}
          </span>
          <small>
            {T.operation_effort_labels.required_standard_hours}{' '}
            {detailHours(value.required_standard_hours, value.state)}
          </small>
        </>
      )}
      {source && (
        <WorkbenchReference
          entries={{
            源排产记录: source.run_ref,
            源候选: source.candidate_ref,
            源试调: source.scenario_ref,
            源正式计划: source.plan_ref,
          }}
        />
      )}
    </details>
  );
}
function Effort({ value, absent = false, showStandard = true, showMachines = false, resourceCodes }) {
  if (absent) return <span className="rc-muted">无对比方案</span>;
  const resourceName = (resource) => F.resourceLabel(resourceCodes[resource.ref], resource.label);
  const keys = ['setup_standard_hours', 'processing_standard_hours', 'required_standard_hours'];
  const nonStandard = isNonStandardState(value.state),
    missing = !nonStandard && keys.some((key) => value[key] === null),
    known = keys.filter((key) => value[key] !== null);
  const notConstructed = value.data_gaps.some((gap) => gap.code === 'runtime_requirement_not_constructed');
  const missingText =
    (known.length ? '部分工时需求' : '工时需求') +
    (notConstructed ? '未生成' : value.effort_basis === 'runtime_requirement_v1' ? '待确认' : '未保存');
  return (
    <div className="rd-operation-effort">
      <strong>
        {T.preparation_allocations[value.allocation_state]}
        {missing && '，' + missingText + '。'}
      </strong>
      {value.state === 'retained_continuation' && <span>{T.effort_states.retained_continuation}</span>}
      {!nonStandard &&
        (missing ? (
          known.length > 0 && (
            <span>
              {known
                .map((key) => T.operation_effort_labels[key] + ' ' + detailHours(value[key], value.state))
                .join(' · ')}
            </span>
          )
        ) : (
          <>
            <span>
              准备 {detailHours(value.setup_standard_hours, value.state)} · 加工{' '}
              {detailHours(value.processing_standard_hours, value.state)}
            </span>
            <small>
              {T.operation_effort_labels.required_standard_hours}{' '}
              {detailHours(value.required_standard_hours, value.state)}
            </small>
            <small>{T.setup_states[value.setup_state]}</small>
          </>
        ))}
      {showMachines && (
        <small>
          {value.machine_basis === 'admission_requirement'
            ? '所需设备'
            : value.machine_basis === 'saved_arrangement'
              ? '安排设备'
              : '设备'}{' '}
          {value.machine ? resourceName(value.machine) : '未记录'}
        </small>
      )}
      {showMachines &&
        value.arrangement &&
        (() => {
          const actual = actualResources(value.arrangement, 'machine');
          const planned = plannedResources(value.arrangement, 'machine');
          return (
            <>
              {actual.length > 0 && <small>实际设备 {actual.map(resourceName).join('、')}</small>}
              {planned.length > 0 && <small>计划段设备 {planned.map(resourceName).join('、')}</small>}
            </>
          );
        })()}
      {value.source === 'external' && (
        <>
          <span>
            {T.operation_effort_labels.external_cycle_days} {amount(value.external_cycle_days)}
          </span>
          <small>
            {value.external_group_label || '外协组 未记录'} ·{' '}
            {T.merge_modes[value.external_merge_mode] || '合并规则未记录'}
          </small>
        </>
      )}
      <Source value={value} showHours={missing || nonStandard} />
      {showStandard && <Standard value={value.standard} />}
      <Reasons rows={value.data_gaps} />
    </div>
  );
}
function Detail({ value, compact }) {
  const Tag = compact ? 'details' : 'section',
    Heading = compact ? 'summary' : 'h4';
  return (
    <Tag className={compact ? 'wb-gantt-detail-section' : 'rd-effort-detail'}>
      <Heading>准备与加工需求</Heading>
      <div className={compact ? 'wb-gantt-detail-section-body' : undefined}>
        <Effort value={value} />
      </div>
    </Tag>
  );
}
const RunOperationEffort = {
  Effort,
  Detail,
  Standard,
  hours,
  hoursPair,
  amount,
  occupiedResources,
  actualResources,
  plannedResources,
};
export {
  RunOperationEffort,
  Effort,
  Detail,
  Standard,
  hours,
  hoursPair,
  amount,
  occupiedResources,
  actualResources,
  plannedResources,
};
export default RunOperationEffort;
