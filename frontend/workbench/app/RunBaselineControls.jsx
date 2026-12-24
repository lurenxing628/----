import React from './shared/runtime/react.js';
import M from './RunCandidateModel.js';
import B from './RunBaselineModel.js';
import SegmentLaneModel from './SegmentLaneModel.js';
import { Button } from './ResourceControls.jsx';
import { useQuery } from './shared/session/query.js';
import RunCandidateAPI from './RunCandidateAPI.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import ArrangementExecutor from './ArrangementExecutor.js';
import { WorkbenchReference, WorkbenchError } from './WorkbenchReferences.jsx';

function useBaseline(data, available) {
  const [enabled, setEnabled] = React.useState(false);
  const active = enabled && available;
  const read = useQuery((signal) => RunCandidateAPI.baseline(data, signal), [data], { enabled: active });
  return {
    ...read,
    retainedResult: read.result,
    result: active ? read.result : null,
    error: active ? read.error : null,
    busy: active && read.loading,
    enabled: active,
    toggle: setEnabled,
    retry: read.reload,
  };
}
function Toggle({ state }) {
  return (
    <label className="rb-toggle" title="叠加排产时冻结的正式计划安排，与新安排对照">
      <input type="checkbox" checked={state.enabled} onChange={(e) => state.toggle(e.target.checked)} />
      显示原安排
    </label>
  );
}
function Source({ workspace }) {
  const { algorithm, baseline } = workspace.generation;
  return (
    <div className="wb-gantt-comparison-source" data-candidate-comparison-source>
      <span title={algorithm.mode_label + ' · ' + algorithm.strategy_label}>
        <strong>新安排</strong>：{workspace.candidate.label}
      </span>
      <span title={M.timeLabel(baseline.captured_at)}>
        <strong>原安排</strong>：排产时的正式计划 v{M.number(baseline.version)} ·{' '}
        {WorkbenchFormat.dateTime(baseline.captured_at)}
      </span>
    </div>
  );
}
// 原安排逐段详情：多段实绩按实占段一段一行，其余整道一行；与甘特叠层读同一份选中（chosen.segIndex 为 null 是整道工序）。
function Segment({ row, chosen }) {
  const s = row.baseline_segment;
  const rows = s ? SegmentLaneModel.pieces(s) : [];
  return (
    <div className="rb-segments" data-baseline-segments role="region" aria-label="原安排完整分段">
      <div style={{ height: rows.length * 76, position: 'relative', minWidth: 510 }}>
        {rows.map(({ seg, segIndex }, index) => {
          const segRange = WorkbenchFormat.rangeParts(seg.start, seg.end);
          return (
            <div
              key={index}
              data-baseline-segment={SegmentLaneModel.barKey(s.row_ref, segIndex)}
              className="rb-segment"
              style={{ top: index * 76 }}
              aria-current={SegmentLaneModel.segmentPicked(chosen.segIndex, segIndex) ? 'true' : undefined}
            >
              <div title={segRange.title}>
                {segIndex === null ? '' : SegmentLaneModel.segmentOrdinal(segIndex, rows.length, seg)}
                {segRange.text}
              </div>
              <div>
                {B.sourceLabel(s)} · 设备 {M.segmentResourceLabel(s, seg, 'machine')} · 人员{' '}
                {M.segmentResourceLabel(s, seg, 'operator')} · {ArrangementExecutor.terms.supplier}{' '}
                {M.resourceLabel(s, 'supplier')} · {segIndex === null ? '' : '整道'}起止时长 {M.number(s.elapsed_hours)}{' '}
                小时
              </div>
              <WorkbenchReference value={s.row_ref} />
            </div>
          );
        })}
      </div>
      {!s && <div>原安排没有该工序安排。</div>}
    </div>
  );
}
function Detail({ row, chosen, workspace }) {
  const c = row.candidate,
    cRange = c ? WorkbenchFormat.rangeParts(c.start, c.end) : null,
    delta = row.delta,
    execution = row.execution_at_generation;
  const deltaHours = (value) => WorkbenchFormat.signedDelta(value, { digits: 3, trim: true });
  return (
    <div className="rb-detail" role="region" aria-label="原安排工序对照">
      <strong>
        {row.batch_label} · {M.number(row.sequence)} {row.process_label} · {B.statusLabels[row.status]}
      </strong>
      <WorkbenchReference entries={{ 工序编号: row.operation_ref }} />
      {c ? (
        <>
          <div title={cRange.title}>
            新安排：{cRange.text} · {B.sourceLabel(c)} · 设备 {M.resourceLabel(c, 'machine')} · 人员{' '}
            {M.resourceLabel(c, 'operator')} · {ArrangementExecutor.terms.supplier} {M.resourceLabel(c, 'supplier')}
          </div>
          <WorkbenchReference entries={{ 新安排编号: c.row_ref }} />
          {!workspace.tasks.some((t) => t.row_ref === c.row_ref) && <div>该新安排在所选时间范围外。</div>}
        </>
      ) : (
        <div>此候选方案未安排该工序。</div>
      )}
      <Segment row={row} chosen={chosen} />
      {row.comparison_available && (
        <div>
          安排变动（新安排减原安排）：开始 {deltaHours(delta.start_hours)} 小时 · 结束 {deltaHours(delta.end_hours)}{' '}
          小时 · 起止时长 {deltaHours(delta.elapsed_hours)} 小时
          <small>
            设备变化：{B.resourceChange(row, 'machine')} · 人员变化：{B.resourceChange(row, 'operator')} ·{' '}
            {ArrangementExecutor.terms.supplier}变化：{B.resourceChange(row, 'supplier')}
          </small>
        </div>
      )}
      <div>生成时报工：{execution ? M.executionField(row, 'execution_state') : '排产时的报工记录缺失'}</div>
      {execution && (
        <>
          <div>
            {['target_quantity', 'known_completed_quantity', 'remaining_quantity'].map((key) => (
              <div key={key}>
                {M.executionLabels[key]}：{M.executionField(row, key)}
              </div>
            ))}
          </div>
          {execution.unknown_record_count > 0 && <div>缺少完成数量的报工记录：{execution.unknown_record_count} 条</div>}
          <div>生成时报工数据质量：{M.executionField(row, 'data_quality')}</div>
        </>
      )}
      {row.reasons
        .filter((reason) => reason.code !== 'execution_affected')
        .concat(row.data_gaps.filter((gap) => !gap.field.startsWith('execution_at_generation')))
        .map((r, i) => (
          <div key={i}>{r.message}</div>
        ))}
    </div>
  );
}
// 一边安排的执行主体（冻结在这一版安排里）：外协写冻结的外协供应商，自制写设备、人员；说法只经 ArrangementExecutor。
const executor = (side) =>
  ArrangementExecutor.summary(
    side.source,
    side.supplier && side.supplier.label,
    '设备 ' + M.resourceLabel(side, 'machine') + ' · 人员 ' + M.resourceLabel(side, 'operator'),
  );
// 对照行的执行主体说明：两边都有（可对照安排）时，来源、设备、人员或外协供应商有变化写「原 → 新」，没变化只写一次；只有一边时注明原或新。
function executorChange(row) {
  const c = row.candidate,
    b = row.baseline_segment,
    delta = row.delta;
  if (!c && !b) return '尚未安排';
  if (!b) return '新：' + executor(c);
  if (!c) return '原：' + executor(b);
  return c.source !== b.source || delta.machine_changed || delta.operator_changed || delta.supplier_changed
    ? '原 ' + executor(b) + ' → 新 ' + executor(c)
    : executor(c);
}
// 打印时铺开全部对照行：内层不写虚拟滚动的定高与定位，行不写绝对位置，交给文档流分页。
function ComparisonList({ rows, chosen, onChoose, disabled, printing }) {
  const [top, setTop] = React.useState(0),
    host = React.useRef(null),
    first = printing ? 0 : Math.max(0, Math.floor(top / 40) - 2);
  const visible = printing ? rows : rows.slice(first, first + 12);
  React.useEffect(() => {
    const index = chosen ? rows.findIndex((r) => r.operation_ref === chosen.comparison.operation_ref) : -1,
      node = host.current;
    if (node && index >= 0 && (index * 40 < node.scrollTop || index * 40 + 40 > node.scrollTop + node.clientHeight))
      node.scrollTop = index * 40;
  }, [chosen, rows]);
  return (
    <div
      ref={host}
      className="rb-list"
      data-baseline-list
      role="region"
      aria-label="原安排对照列表"
      onScroll={(e) => setTop(e.currentTarget.scrollTop)}
    >
      <div style={printing ? undefined : { height: rows.length * 40, minWidth: 740, position: 'relative' }}>
        {visible.map((r, i) => {
          const executorText = executorChange(r);
          return (
            <div
              className="rb-row"
              data-baseline-operation={r.operation_ref}
              key={r.operation_ref}
              style={printing ? undefined : { top: (first + i) * 40 }}
              aria-current={!!chosen && chosen.comparison.operation_ref === r.operation_ref ? 'true' : undefined}
            >
              <span title={r.batch_label}>{r.batch_label}</span>
              <span title={r.process_label}>
                {M.number(r.sequence)} {r.process_label}
              </span>
              <span>{B.statusLabels[r.status]}</span>
              <span>
                {r.baseline_segment ? '有原安排' : '无原安排'}
                {r.execution_affected && ' · 有报工影响'}
              </span>
              <span title={executorText}>{executorText}</span>
              <Button
                icon="search"
                className="mini"
                disabled={disabled}
                aria-label={'原安排对照 ' + r.batch_label + ' ' + M.number(r.sequence) + ' ' + r.process_label}
                onClick={() => onChoose({ comparison: r, segment: r.baseline_segment, segIndex: null })}
              />
            </div>
          );
        })}
      </div>
      {!rows.length && <div className="rc-empty">当前范围没有匹配对照。</div>}
    </div>
  );
}
// printing：所在甘特的打印态。打印期间对照明细按展开渲染完整列表；open 只记屏幕上的折叠，打印撑开引起的 toggle 不回写，
// toggle 读的是事件派发时的 DOM 展开态，打印结束后才到的 toggle 读回的就是屏幕折叠态。
// disabled：屏上是主读取进行中保留的旧范围，对照行的选择锁住；关闭已选对照照常。
function Panel({ state, rows, chosen, onChoose, workspace, printing, disabled }) {
  const [open, setOpen] = React.useState(false),
    d = state.result && state.result.data,
    expanded = open || printing;
  React.useEffect(() => {
    if (chosen) setOpen(true);
  }, [chosen]);
  return (
    <>
      {state.enabled && (
        <>
          {state.busy && (
            <div className="rc-muted" role="status">
              正在读取排产时的原安排。
            </div>
          )}
          {state.error && (
            <>
              <WorkbenchError error={state.error} fallback="排产时的原安排读取失败，请点「刷新原安排」重试。" />
              <Button icon="refresh-cw" onClick={state.retry}>
                刷新原安排
              </Button>
            </>
          )}
          {d && (
            <>
              <div className="rb-legend">
                <span>
                  <i />
                  新安排
                </span>
                <span>
                  <i className="rb-before" />
                  原安排
                </span>
                <span>
                  <i className="rb-selected" />
                  已选工序
                </span>
              </div>
              <details
                className="rb-panel"
                open={expanded}
                onToggle={(e) => {
                  if (!printing) setOpen(e.currentTarget.open);
                }}
              >
                <summary>原安排对照明细（{rows.length}）</summary>
                {expanded && (
                  <>
                    <div>
                      提交于 {M.timeLabel(d.generation.accepted_at)} · {d.baseline.captured_task_count} 道原安排 ·
                      有报工影响 {d.execution_affected_count} 道
                    </div>
                    {d.baseline.reason && <div>{d.baseline.reason.message}</div>}
                    {d.data_gaps
                      .concat(state.result.warnings)
                      .filter((g) => g.code !== 'not_an_optimization_score')
                      .map((g, i) => (
                        <div key={i}>{g.message}</div>
                      ))}
                    <ComparisonList
                      rows={rows}
                      chosen={chosen}
                      onChoose={onChoose}
                      disabled={disabled}
                      printing={printing}
                    />
                    {chosen && (
                      <>
                        <div className="rc-tools">
                          <Button icon="x" aria-label="关闭原安排工序对照" onClick={() => onChoose(null)} />
                        </div>
                        <Detail row={chosen.comparison} chosen={chosen} workspace={workspace} />
                      </>
                    )}
                  </>
                )}
              </details>
            </>
          )}
        </>
      )}
    </>
  );
}
const RunBaselineControls = { useBaseline, Toggle, Source, Panel };
export { RunBaselineControls, useBaseline, Toggle, Source, Panel };
export default RunBaselineControls;
