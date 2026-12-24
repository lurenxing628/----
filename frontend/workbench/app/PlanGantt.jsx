import React from './shared/runtime/react.js';
import M from './PlanGanttModel.js';
import F from './WorkbenchFormat.js';
import T from './WorkbenchTerms.js';
import V from './GanttPresentation.js';
import { Button, ErrorBox, Icon, Issues, TimelineZoom, timelineZoomKey } from './ResourceControls.jsx';
import { DenseRow, Overview } from './PlanGanttCanvas.jsx';
import PointContract from './PointContract.js';
import PointGantt from './PointGantt.jsx';
import GanttPresentationUI from './GanttPresentationUI.jsx';
import WorkbenchControls from './WorkbenchControls.jsx';
import GanttGraph from './GanttGraph.js';
import PointGanttModel from './PointGanttModel.js';
import SegmentLaneModel from './SegmentLaneModel.js';
import GanttViewport from './GanttViewport.js';
import GanttGraphLayer from './GanttGraphLayer.jsx';
import { SEARCH_MAX_LENGTH } from './shared/contract/kit.js';

const ZOOM_MAX = 1024;
// 一行可见条超过这个数时改在画布上绘制（PlanGanttCanvas.DenseRow），否则逐条绘 DOM 按钮（Bar）。
const DENSE_ROW = 70;
function Segment({ value, options, onChange, label, disabled = false }) {
  return (
    <div
      className="plan-segment"
      role="group"
      aria-label={label}
      onKeyDown={(event) => {
        if (disabled || !['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
        event.preventDefault();
        const index = options.findIndex(([id]) => id === value);
        const next =
          event.key === 'Home'
            ? 0
            : event.key === 'End'
              ? options.length - 1
              : (index + (event.key === 'ArrowLeft' ? -1 : 1) + options.length) % options.length;
        onChange(options[next][0]);
        event.currentTarget.querySelectorAll('button')[next].focus();
      }}
    >
      {options.map(([id, text]) => (
        <Button
          key={id}
          className="plan-segment-button"
          disabled={disabled}
          aria-pressed={value === id}
          tabIndex={value === id ? 0 : -1}
          onClick={() => onChange(id)}
        >
          {text}
        </Button>
      ))}
    </div>
  );
}
// 打印明细一道工序一行、一个图中编号；跨资源多段实占的工序在合并段单元格内按段成对写出段号、起止与设备人员，
// 确保长资源名折行时各段起止与设备人员仍同行对应；单段或没有实占段的写整道工序。
function PrintTasks({ items }) {
  return (
    <section className="plan-print-tasks" aria-label="打印工序明细">
      <h3>工序明细（图中编号）</h3>
      {Array.from({ length: Math.ceil(items.length / 10) }, (_, chunk) => (
        <table key={chunk} className="plan-print-table plan-print-chunk">
          <colgroup>
            <col style={{ width: '8%' }} />
            <col style={{ width: '27%' }} />
            <col style={{ width: '22%' }} />
            <col style={{ width: '25%' }} />
            <col style={{ width: '18%' }} />
          </colgroup>
          <thead>
            <tr>
              {['编号', '批次 / 分件', '工序', '开始 / 结束', '设备 / 人员'].map((label) => (
                <th key={label}>{label}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {items.slice(chunk * 10, (chunk + 1) * 10).map(({ task, baseline }, index) => {
              const segments = task.occupied_segments.length > 1 ? task.occupied_segments : null;
              const taskRange = segments ? null : F.rangeParts(task.start, task.end);
              return (
                <tr
                  key={SegmentLaneModel.barKey(task.task_ref, null, baseline)}
                  data-plan-print-task={task.task_ref}
                  data-before={baseline || undefined}
                >
                  <td>
                    {chunk * 10 + index + 1}
                    {baseline && <small>原</small>}
                  </td>
                  <td>
                    {task.batch_id}
                    <small>{M.pieceLabel(task)}</small>
                  </td>
                  <td>
                    {task.sequence} {task.process_label}
                    {PointContract.isPoint(task) && <small>零工时工序</small>}
                  </td>
                  {segments ? (
                    <td colSpan={2} className="plan-print-segments">
                      {segments.map((seg, segIndex) => {
                        const segRange = F.rangeParts(seg.start, seg.end);
                        return (
                          <div key={segIndex} className="plan-print-segment" data-plan-print-segment={segIndex}>
                            <div data-plan-print-segment-time>
                              {segIndex + 1}. {segRange.startText}
                              <small>{segRange.endText}</small>
                            </div>
                            <div data-plan-print-segment-resource>
                              {segIndex + 1}. {M.barLabel({ task, seg }, 'machine')}
                              <small>{M.barLabel({ task, seg }, 'operator')}</small>
                            </div>
                          </div>
                        );
                      })}
                    </td>
                  ) : (
                    <>
                      <td>
                        {taskRange.startText}
                        <small>{taskRange.endText}</small>
                      </td>
                      <td>
                        {M.executorText(
                          task,
                          <>
                            {M.barLabel({ task }, 'machine')}
                            <small>{M.barLabel({ task }, 'operator')}</small>
                          </>,
                        )}
                      </td>
                    </>
                  )}
                </tr>
              );
            })}
          </tbody>
        </table>
      ))}
    </section>
  );
}
// 一条甘特条或零工时点。条按钮不接指针（样式 .plan-track > .plan-bar 的 pointer-events: none），悬停与点击由轨道按绘制几何统一命中；
// 按钮保留读屏、聚焦与键盘激活（onClick），ArrowLeft / ArrowRight / Home / End 交给行内逐条切换（onStep）。零工时点照常自己接指针。
// 条身的 top / height 取 GanttPresentation.barBody（现行安排 current、原安排叠层 planBaseline），与画布绘条和指针命中同一份。
function Bar({
  item,
  model,
  width,
  selectedRef,
  selectedBefore,
  selectedSegment,
  active,
  deliveryRisks,
  onSelect,
  onHover,
  onFocus,
  onStep,
}) {
  const task = item.task,
    scale = width / (model.end - model.start),
    key = SegmentLaneModel.barKey(task.task_ref, item.segIndex, item.baseline);
  const geom = V.barGeometry(item.start, item.end, model.start, scale, true),
    size = geom.rawWidth,
    body = item.baseline ? V.barBody.planBaseline : V.barBody.current;
  const deliveryRow = item.baseline ? null : deliveryRisks.get(task.batch_id);
  const conflict = !item.baseline && M.hasConflict(model, task.task_ref, item.segIndex);
  const lines = V.taskLines(
    {
      sequence: task.sequence,
      process: task.process_label,
      batch: task.batch_id,
      piece: M.pieceLabel(task),
      resource: M.executorText(
        task,
        V.laneResource(model.mode, (kind) => M.barLabel(item, kind)),
      ),
    },
    model.mode,
    size,
  );
  const chosen =
    selectedRef === task.task_ref &&
    !!item.baseline === !!selectedBefore &&
    SegmentLaneModel.barPicked(selectedSegment, item);
  const critical = !item.baseline && active.critical.has(task.task_ref),
    related = !item.baseline && active.related.has(task.task_ref);
  const title = (item.baseline ? '原安排\n' : '') + M.taskTitle(task, item.segIndex, conflict, critical);
  if (PointContract.isPoint(task))
    return (
      <PointGantt.Marker
        task={task}
        data-plan-task={task.task_ref}
        data-before={item.baseline || undefined}
        data-gantt-critical={critical || undefined}
        data-gantt-related={related || undefined}
        data-gantt-muted={(!item.baseline && active.target && !related && !critical) || undefined}
        title={title}
        x={geom.rawX}
        top={item.baseline ? 1 : 15}
        data-plan-bar={key}
        onFocus={() => onFocus(key)}
        onKeyDown={(event) => onStep(event, item)}
        selected={chosen}
        tone={item.baseline ? 'before' : M.tone(deliveryRow)}
        onSelect={() => onSelect(task, item.baseline, item.segIndex)}
        onHover={(event) => onHover(event ? { x: event.clientX, y: event.clientY, items: [item] } : null)}
      />
    );
  return (
    <button
      type="button"
      data-plan-task={task.task_ref}
      data-before={item.baseline || undefined}
      data-plan-bar={key}
      data-gantt-critical={critical || undefined}
      data-gantt-related={related || undefined}
      data-gantt-muted={(!item.baseline && active.target && !related && !critical) || undefined}
      className={'plan-bar ' + (item.baseline ? 'before' : M.tone(deliveryRow)) + (conflict ? ' conflict' : '')}
      aria-label={title}
      aria-pressed={chosen}
      title={title}
      style={{ left: geom.x, width: geom.width, top: body.y, height: body.height }}
      onClick={() => onSelect(task, item.baseline, item.segIndex)}
      onFocus={() => onFocus(key)}
      onKeyDown={(event) => onStep(event, item)}
    >
      <span
        className="plan-bar-face"
        style={{ padding: !item.baseline && size >= 28 ? 2 : 0, borderWidth: size < 4 ? 0 : 1 }}
      >
        {!item.baseline && size >= 28 && (
          <>
            <strong>{lines.primary}</strong>
            {lines.secondary && <small>{lines.secondary}</small>}
            {deliveryRow && deliveryRow.risk === 'on_time' && (
              <i className="wb-gantt-on-time" title={T.delivery_risk_label('on_time', deliveryRow.delivery_source)} />
            )}
          </>
        )}
      </span>
    </button>
  );
}
function PrintLane({ row, layout, model, ticks, active, deliveryRisks, geometry, bandPaths, width, meta, summary }) {
  const renderGrid = (height) =>
    ticks.map((tick) => (
      <line key={tick.at} className="plan-print-gridline" x1={tick.x} y1={0} x2={tick.x} y2={height} />
    ));
  const renderLabel = (badge) => (
    <g
      key={SegmentLaneModel.barKey(badge.item.task.task_ref, badge.item.segIndex, badge.item.baseline) + ':lbl'}
      className="plan-print-label"
      data-plan-print-label={badge.item.task.task_ref}
      data-before={badge.item.baseline || undefined}
      data-tier={badge.tier}
      data-print-left={badge.left || undefined}
    >
      <rect
        className="plan-print-label-bg"
        x={badge.x}
        y={badge.y}
        width={badge.labelWidth}
        height={badge.height}
        rx={2}
      />
      <text className="plan-print-label-text" x={badge.x + 2} y={badge.textY} textAnchor="start">
        {badge.text}
      </text>
    </g>
  );
  const continuationLabel = layout.continuationLabel;
  const rowKind = row.before ? 'original' : row.point ? 'point' : row.trackCount > 1 ? 'overlap' : 'current';
  const laneDividerClass = 'plan-print-lane-divider' + (rowKind === 'overlap' ? ' overlap' : '');
  return (
    <div
      className={'plan-lane plan-print-lane' + (row.before ? ' baseline' : '')}
      data-gantt-row-kind={rowKind}
      data-gantt-subrow={row.subrow}
    >
      <div className="plan-print-band plan-print-main-band" data-print-band={0}>
        <div
          className="plan-resource"
          title={[
            row.label,
            meta,
            summary,
            !row.before && !row.point && row.trackCount > 1 ? '同一组有同时进行的工序，已分行显示' : null,
          ]
            .filter(Boolean)
            .join(' · ')}
        >
          {row.before ? (
            <small className="plan-resource-meta">{row.label + ' · 原安排'}</small>
          ) : (
            <>
              <strong>
                {row.label}
                {!row.point && row.trackCount > 1 && (
                  <em className="wb-gantt-subrow-badge">
                    {row.subrow}/{row.trackCount}
                  </em>
                )}
              </strong>
              <small className="plan-resource-meta">{meta}</small>
              {summary && <small className="plan-resource-summary">{summary}</small>}
            </>
          )}
        </div>
        <div className="plan-track">
          <div className="plan-print-canvas">
            <svg
              className="plan-print-svg"
              viewBox={'0 0 ' + width + ' ' + layout.baseHeight}
              role="img"
              aria-label={row.label + '，' + row.taskCount + ' 道' + (row.before ? '原安排' : '工序')}
            >
              {renderGrid(layout.baseHeight)}
              {layout.marks.map((mark) => {
                const task = mark.item.task,
                  baseline = mark.item.baseline;
                const deliveryRow = baseline ? null : deliveryRisks.get(task.batch_id);
                const tone = baseline ? 'before' : M.tone(deliveryRow);
                const critical = !baseline && active.critical.has(task.task_ref),
                  related = !baseline && active.related.has(task.task_ref);
                const muted = !baseline && !!active.target && !related && !critical;
                const key = SegmentLaneModel.barKey(task.task_ref, mark.item.segIndex, baseline);
                if (mark.point) {
                  const pts =
                    mark.cx +
                    ',' +
                    (mark.cy - 7) +
                    ' ' +
                    (mark.cx + 7) +
                    ',' +
                    mark.cy +
                    ' ' +
                    mark.cx +
                    ',' +
                    (mark.cy + 7) +
                    ' ' +
                    (mark.cx - 7) +
                    ',' +
                    mark.cy;
                  return (
                    <g
                      key={key}
                      data-plan-task={task.task_ref}
                      data-before={baseline || undefined}
                      data-point-ref={task.task_ref}
                      data-point-at={task.start}
                      data-gantt-critical={critical || undefined}
                      data-gantt-related={related || undefined}
                      data-gantt-muted={muted || undefined}
                    >
                      <polygon className={'plan-print-point ' + tone} points={pts} />
                    </g>
                  );
                }
                const conflict = !baseline && M.hasConflict(model, task.task_ref, mark.item.segIndex);
                const onTime = !baseline && deliveryRow && deliveryRow.risk === 'on_time' && mark.w >= 28;
                return (
                  <g
                    key={key}
                    data-plan-task={task.task_ref}
                    data-before={baseline || undefined}
                    data-gantt-critical={critical || undefined}
                    data-gantt-related={related || undefined}
                    data-gantt-muted={muted || undefined}
                  >
                    <rect
                      className={'plan-print-bar ' + tone + (conflict ? ' conflict' : '')}
                      x={mark.x}
                      y={mark.y}
                      width={mark.w}
                      height={mark.h}
                      rx={Math.min(3, mark.w / 2, mark.h / 2)}
                    />
                    {critical && (
                      <rect className="plan-print-critical-bar" x={mark.x} y={mark.y} width={mark.w} height={3} />
                    )}
                    {mark.inline && (
                      <text
                        className={'plan-print-inline-label ' + tone}
                        x={mark.inline.x}
                        y={mark.inline.textY}
                        textAnchor="start"
                      >
                        {mark.inline.text}
                      </text>
                    )}
                    {onTime && (
                      <circle className="plan-print-on-time" cx={mark.x + mark.w - 6} cy={mark.y + mark.h - 5} r={2} />
                    )}
                  </g>
                );
              })}
              {layout.baseLabels.map(renderLabel)}
              {layout.overflowBands.length === 0 && (
                <line
                  className={laneDividerClass}
                  x1={0}
                  y1={layout.baseHeight - 0.5}
                  x2={width}
                  y2={layout.baseHeight - 0.5}
                />
              )}
            </svg>
            <GanttGraphLayer.Lines
              geometry={geometry}
              paths={bandPaths.main}
              width={width}
              height={layout.baseHeight}
              labelWidth={0}
              rowTop={row.top}
            />
          </div>
        </div>
      </div>
      {layout.overflowBands.map((band, bandIndex) => (
        <div key={band.index} className="plan-print-band plan-print-overflow-band" data-print-band={band.index + 1}>
          <div className="plan-resource plan-print-continuation">
            <small className="plan-resource-meta">{continuationLabel}</small>
          </div>
          <div className="plan-track">
            <div className="plan-print-canvas">
              <svg
                className="plan-print-svg"
                viewBox={'0 0 ' + width + ' ' + band.height}
                aria-label={continuationLabel}
              >
                <line className="plan-print-band-divider" x1={0} y1={0.5} x2={width} y2={0.5} />
                {renderGrid(band.height)}
                {band.labels.map(renderLabel)}
                {bandIndex === layout.overflowBands.length - 1 && (
                  <line className={laneDividerClass} x1={0} y1={band.height - 0.5} x2={width} y2={band.height - 0.5} />
                )}
              </svg>
              <GanttGraphLayer.Lines
                geometry={geometry}
                paths={bandPaths.overflow[bandIndex]}
                width={width}
                height={band.height}
                labelWidth={0}
                rowTop={row.top + band.y}
              />
            </div>
          </div>
        </div>
      ))}
    </div>
  );
}
function Source({ data }) {
  const p = data.provenance,
    baseline = data.projections.baseline;
  const algorithm = p.algorithm,
    captured = p.baseline;
  const identity = (plan) => '正式计划 · ' + plan.display_name + ' · v' + plan.version;
  return (
    <div className="wb-gantt-comparison-source" data-gantt-comparison-source>
      <div>
        <strong>当前安排：{identity(data.plan)}</strong>
        {p.source_kind === 'candidate_adoption' ? (
          <>
            ，采用排产候选方案「{p.source_label}」（排产方式：{algorithm.mode_label} · {algorithm.strategy_label}）。
          </>
        ) : (
          <>，采用试调方案「{p.source_label}」。</>
        )}
      </div>
      {baseline.state === 'available' ? (
        <div>
          <strong>原安排：{identity(baseline.baseline_plan)}</strong>，
          {captured.kind === 'admission_official' ? '排产时' : '新增该次试调时'}自动保存。
        </div>
      ) : (
        <div>原安排：{baseline.reason}</div>
      )}
    </div>
  );
}
// graph 是当前展示用的工序衔接图索引；baselineSlice / graphSlice 是计划页按需子读取（useResultSlice）的加载、错误与重试，与 TaskDetail 同一口径。
// mode 是甘特分组轴（设备、人员或批次），由计划页持有并记进页面状态（gantt_mode），onModeChange 切换它。
// 搜索词归计划页：onQuery 是用户改搜索（搜索框、Esc、清除筛选，以及点「定位」露出被搜索词挡住的选中条）；
// onRelaxQuery 是入口焦点或定位请求落定时画板自己清掉挡住选中条的搜索词，不算用户改筛选。
function PlanGantt({
  data,
  prepared: facts,
  graph,
  asOf,
  selected,
  onSelect,
  query,
  onQuery,
  onRelaxQuery,
  toolbarActions,
  mode,
  onModeChange,
  initialBaseline,
  baselineSlice,
  graphSlice,
  scrollRestored,
  boardScrollSaved,
  onConsumeCrossPageLocate,
  expanded = false,
  onToggleExpanded,
}) {
  const [baseline, setBaseline] = React.useState(initialBaseline),
    [zoom, setZoom] = React.useState(1);
  const [changedOnly, setChangedOnly] = React.useState(false);
  const hasQuery = Boolean(query.trim());
  const [collapsed, setCollapsed] = React.useState(() => (hasQuery && mode !== 'batch' ? { external: false } : {}));
  // hover = { x, y, items }：指针位置与它下面按绘制几何盖住的条（一条或重叠的多条）；pick 是点在重叠处展开的消歧列表。
  const [position, setPosition] = React.useState({ left: 0, top: 0, width: 1000, height: 440 }),
    [hover, setHover] = React.useState(null),
    [pick, setPick] = React.useState(null);
  const [cursor, setCursor] = React.useState(null);
  const [chainEnabled, setChainEnabled] = React.useState(false);
  const printing = WorkbenchControls.usePrintLayout();
  const board = React.useRef(null),
    search = React.useRef(null),
    pending = React.useRef(null),
    frame = React.useRef(null),
    overviewCache = React.useRef(null),
    focusTarget = React.useRef(null),
    pointerAt = React.useRef(null);
  const printState = React.useRef(false),
    printPosition = React.useRef(null),
    restorePosition = React.useRef(null),
    located = React.useRef(null),
    pendingLocateRef = React.useRef(null);
  const viewportMeta = React.useRef(null),
    prevHasQueryRef = React.useRef(hasQuery);
  if (printing && !printState.current) printPosition.current = position;
  if (!printing && printState.current) restorePosition.current = printPosition.current;
  printState.current = printing;
  const labelWidth = position.width < 550 ? 125 : 170,
    viewport = GanttViewport.trackViewport(position.width, labelWidth, 100);
  const before = data.projections.baseline,
    showBaseline = before.state === 'available';
  React.useEffect(() => {
    if (selected && selected.before && showBaseline) setBaseline(true);
  }, [selected, showBaseline]);
  React.useEffect(() => {
    const wasActive = prevHasQueryRef.current;
    prevHasQueryRef.current = hasQuery;
    if (!wasActive && hasQuery && mode !== 'batch') {
      setCollapsed((prev) => (prev.external === false ? prev : { ...prev, external: false }));
    }
  }, [hasQuery]);
  const displayBaseline = showBaseline && baseline,
    displayChangedOnly = showBaseline && changedOnly;
  const effectiveBaseline = displayBaseline && facts.baselineLoaded,
    effectiveChangedOnly = displayChangedOnly && facts.baselineLoaded;
  // 打印态统一使用固定 640 逻辑轨宽与等比缩放 SVG，绝不依赖 beforeprint 测量 clientWidth。
  const width = printing ? V.PRINT_WIDTH : viewport * zoom,
    selectedRef = selected && selected.task.task_ref;
  // 选中是一道安排（selected.segIndex 为 null）或它的一段实占段；定位、高亮与“定位选中任务”都按这条的身份（SegmentLaneModel.barKey）。
  const selectedKey = selected && SegmentLaneModel.barKey(selectedRef, selected.segIndex, selected.before);
  const renderLeft = printing ? 0 : position.left,
    renderViewport = printing ? width : viewport;
  // 当前安排泳道用到的名称都在工作区资源目录里；读到原安排对照只给 facts.labels 补对照专有的名称、不改已有条目（prepareBaseline），
  // 所以当前泳道的分组不随对照读取重算，对照叠层的泳道经 groupBaseline 读补全后的目录；条、悬浮提示与打印读安排与段自己冻结的名称。
  const grouped = React.useMemo(
    () => M.groupPrepared(facts, mode),
    [facts.items, facts.occupancy, facts.directory, facts.start, facts.end, facts.range, mode],
  );
  const baselineGrouped = React.useMemo(
    () => (facts.baselineLoaded ? M.groupBaseline(facts, mode) : null),
    [
      facts.baselineLoaded,
      facts.before,
      facts.labels,
      facts.baselineLabels,
      facts.directory,
      facts.start,
      facts.end,
      facts.range,
      facts.items,
      mode,
    ],
  );
  const prepared = React.useMemo(
    () => M.selectPrepared(grouped, query, effectiveChangedOnly, effectiveBaseline, facts, baselineGrouped),
    [
      grouped,
      baselineGrouped,
      facts.changed,
      facts.baselineLoaded,
      facts.before,
      query,
      effectiveChangedOnly,
      effectiveBaseline,
    ],
  );
  const model = React.useMemo(
    () => M.layoutPrepared(prepared, width, { collapsed, printing }),
    [prepared, width, collapsed, printing],
  );
  // 打印明细一道安排一行：现行安排与原安排按整道条身份（SegmentLaneModel.barKey）各自编号，多段实占的各段条共用该安排编号。
  const printItems = React.useMemo(
    () =>
      printing
        ? Array.from(
            new Map(
              model.rows
                .flatMap((row) => row.items)
                .map((item) => [SegmentLaneModel.barKey(item.task.task_ref, null, item.baseline), item]),
            ).values(),
          )
        : [],
    [printing, model],
  );
  const printNumbers = React.useMemo(
    () =>
      new Map(
        printItems.map((item, index) => [SegmentLaneModel.barKey(item.task.task_ref, null, item.baseline), index + 1]),
      ),
    [printItems],
  );
  // 打印态预计算每条泳道的 [0, 640] 逻辑几何与动态溢出增高，并累加更新各行 top 与总 height，使连线切片与 as-of 时间线精确对齐。
  const effectiveModel = React.useMemo(() => {
    if (!printing) return model;
    let top = 0;
    const rows = model.rows.map((row) => {
      const printLayout = V.layoutPrintLane(
        row,
        row.items,
        model,
        width,
        (item) => printNumbers.get(SegmentLaneModel.barKey(item.task.task_ref, null, item.baseline)),
        labelWidth,
      );
      const placed = { ...row, top, height: printLayout.height, printLayout };
      top += printLayout.height;
      return placed;
    });
    return { ...model, rows, height: top };
  }, [printing, model, width, printNumbers, labelWidth]);
  const hovered = hover && hover.items.length === 1 ? hover.items[0] : null;
  const targetRef =
    hovered && !hovered.baseline ? hovered.task.task_ref : selected && !selected.before ? selectedRef : null;
  const active = React.useMemo(
    () =>
      GanttGraph.selection(graph, { enabled: chainEnabled && data.gantt_graph.nodes_complete !== false, targetRef }),
    [graph, chainEnabled, data.gantt_graph.nodes_complete, targetRef],
  );
  const graphLocations = React.useMemo(() => GanttGraph.locations(effectiveModel), [effectiveModel]);
  const locationIndex = React.useMemo(() => GanttGraph.locationIndex(graphLocations), [graphLocations]);
  const geometry = React.useMemo(
    () =>
      GanttGraph.paths(
        active,
        effectiveModel,
        width,
        {
          left: renderLeft,
          top: printing ? 0 : position.top,
          width: renderViewport,
          height: printing ? effectiveModel.height : position.height - 52,
        },
        { locationIndex, withInset: !printing },
      ),
    [active, effectiveModel, width, renderLeft, renderViewport, position.top, position.height, printing, locationIndex],
  );
  // 打印态按所有主带与续带的纵向区间一次性二分分桶连线路径，避免每个条带重复扫描全量 geometry.paths。
  const printBandPaths = React.useMemo(() => {
    if (!printing || !effectiveModel.rows.length) return null;
    const bands = [];
    for (const row of effectiveModel.rows) {
      const layout = row.printLayout;
      bands.push({ top: row.top, bottom: row.top + layout.baseHeight });
      for (const band of layout.overflowBands)
        bands.push({ top: row.top + band.y, bottom: row.top + band.y + band.height });
    }
    const buckets = GanttGraphLayer.bucketPaths(geometry.paths, bands),
      byRow = new Map();
    let cursor = 0;
    for (const row of effectiveModel.rows) {
      const main = buckets[cursor++];
      const overflow = row.printLayout.overflowBands.map(() => buckets[cursor++]);
      byRow.set(row.key, { main, overflow });
    }
    return byRow;
  }, [printing, effectiveModel, geometry]);
  const axis = React.useMemo(
      () =>
        V.axis({
          start: effectiveModel.start,
          end: effectiveModel.end,
          width,
          left: renderLeft,
          viewport: renderViewport,
        }),
      [effectiveModel.start, effectiveModel.end, width, renderLeft, renderViewport],
    ),
    ticks = axis.ticks;
  const refreshedAt = React.useMemo(() => PointGanttModel.instant(asOf), [asOf]);
  const timeX = (at) => ((at - effectiveModel.start) / (effectiveModel.end - effectiveModel.start)) * width;
  const axisLeft = (at) => (printing ? (timeX(at) / width) * 100 + '%' : timeX(at));
  const visibleRows = React.useMemo(
    () =>
      printing
        ? effectiveModel.rows
        : M.visibleRows(effectiveModel.rows, Math.max(0, position.top - 90), position.top + position.height + 90),
    [effectiveModel, printing, position.top, position.height],
  );
  const scale = width / (effectiveModel.end - effectiveModel.start);
  const rangeStart = effectiveModel.start + renderLeft / scale;
  const rangeEnd = effectiveModel.start + (renderLeft + renderViewport) / scale;
  const visible = React.useMemo(
    () =>
      visibleRows.map((row) => ({
        row,
        items: printing
          ? row.items
          : row.point
            ? PointGanttModel.visible(row.items, rangeStart, rangeEnd, scale)
            : V.visiblePaintedItems(
                row.items,
                renderLeft,
                renderLeft + renderViewport,
                effectiveModel.start,
                scale,
                true,
              ),
      })),
    [visibleRows, printing, rangeStart, rangeEnd, renderLeft, renderViewport, scale, effectiveModel.start],
  );
  const measure = () => {
    const el = board.current;
    if (printState.current || window.matchMedia('print').matches) return;
    if (el && restorePosition.current) {
      el.scrollLeft = restorePosition.current.left;
      el.scrollTop = restorePosition.current.top;
      restorePosition.current = null;
    }
    if (el) {
      const prev = viewportMeta.current;
      const nextLabel = el.clientWidth < 550 ? 125 : 170;
      const nextViewport = GanttViewport.trackViewport(el.clientWidth, nextLabel, 100);
      if (prev && prev.viewport !== nextViewport && prev.zoom > 1 && pending.current === null) {
        pending.current = GanttViewport.centerTimeAt({
          scrollLeft: el.scrollLeft,
          viewport: prev.viewport,
          trackWidth: prev.width,
          start: prev.start,
          end: prev.end,
        });
      }
      setPosition({ left: el.scrollLeft, top: el.scrollTop, width: el.clientWidth, height: el.clientHeight });
    }
  };
  React.useLayoutEffect(() => {
    measure();
    const resize = new ResizeObserver(measure);
    resize.observe(board.current);
    return () => {
      resize.disconnect();
      cancelAnimationFrame(frame.current);
    };
  }, []);
  React.useLayoutEffect(() => {
    if (printing) return;
    const prev = viewportMeta.current;
    if (
      pending.current === null &&
      prev &&
      prev.zoom > 1 &&
      (prev.start !== effectiveModel.start || prev.end !== effectiveModel.end)
    ) {
      pending.current = GanttViewport.centerTimeAt({
        scrollLeft: board.current ? board.current.scrollLeft : position.left,
        viewport: prev.viewport,
        trackWidth: prev.width,
        start: prev.start,
        end: prev.end,
      });
    }
    if (pending.current !== null && board.current) {
      board.current.scrollLeft = GanttViewport.scrollLeftForCenterTime({
        centerTime: pending.current,
        viewport,
        trackWidth: width,
        start: effectiveModel.start,
        end: effectiveModel.end,
      });
      pending.current = null;
    }
    viewportMeta.current = { viewport, width, zoom, start: effectiveModel.start, end: effectiveModel.end };
    measure();
    if (restorePosition.current) frame.current = requestAnimationFrame(measure);
  }, [width, model, printing]);
  React.useEffect(() => {
    setHover(null);
    setPick(null);
    setCursor(null);
  }, [query, mode, baseline, changedOnly, expanded]);
  React.useEffect(() => {
    if (!showBaseline) {
      setBaseline(false);
      setChangedOnly(false);
    }
  }, [showBaseline]);
  // 滚动不产生指针事件：滚动后按指针最后的位置（pointerAt）重新命中（与悬停同一 hitsAt），提示改写为现在盖在指针下的条，指针下没有条时清除。
  React.useEffect(() => {
    setHover((current) => current && hoverAt(pointerAt.current.x, pointerAt.current.y));
  }, [position.top, position.left]);
  React.useEffect(() => {
    if (expanded) board.current.focus();
  }, [expanded]);
  function changeZoom(next) {
    const el = board.current;
    pending.current = GanttViewport.centerTimeAt({
      scrollLeft: el ? el.scrollLeft : position.left,
      viewport,
      trackWidth: width,
      start: effectiveModel.start,
      end: effectiveModel.end,
    });
    setZoom(Math.max(1, Math.min(ZOOM_MAX, next)));
  }
  function fit() {
    pending.current = null;
    setZoom(1);
    if (board.current) board.current.scrollLeft = 0;
    measure();
  }
  // 选中这一条在定位表里的位置；不在定位表里而落在折叠组里时，布局模型按同一条身份记下了它所在的组（model.collapsedBarGroups）。
  const selectedLocation = selectedKey ? model.barLocations.get(selectedKey) : undefined;
  const collapsedSelectedGroup =
    selectedKey && !selectedLocation ? model.collapsedBarGroups.get(selectedKey) : undefined;
  const canLocateSelected = Boolean(
    selected && (selected.before ? selectedLocation || collapsedSelectedGroup : M.hasWindowBar(facts, selected, mode)),
  );
  // clearQuery 清掉挡住 hint 的搜索词：用户点「定位」时按用户改搜索，effect 里按画板放宽（见 onQuery / onRelaxQuery）。
  function relaxFiltersFor(hint, clearQuery) {
    if (!hint || hint.before || !M.hasWindowBar(facts, hint, mode)) return false;
    let relaxed = false;
    const fact = facts.taskIndex.get(hint.task.task_ref);
    if (query.trim() && !M.matchesQuery(fact, query)) {
      clearQuery();
      relaxed = true;
    }
    if (effectiveChangedOnly && !facts.changed.has(hint.task.operation_ref)) {
      setChangedOnly(false);
      relaxed = true;
    }
    return relaxed;
  }
  function scrollToBarLocation(location, revealPage) {
    const { item, top } = location,
      el = board.current;
    if (!el) return;
    el.scrollTop = GanttViewport.scrollTopForRow({ rowTop: top, viewportHeight: el.clientHeight });
    el.scrollLeft = GanttViewport.scrollLeftForInterval({
      itemStart: item.start,
      itemEnd: item.end,
      viewport,
      trackWidth: width,
      start: model.start,
      end: model.end,
    });
    measure();
    if (revealPage && !printing) GanttViewport.revealBoardInPage(el);
  }
  // key 是要定位的条身份；hint 是它所属的选中（{ task, before, segIndex }），只用来按需放宽遮挡它的筛选。
  function locate(key = selectedKey, hint = selected, revealPage = true) {
    const location = model.barLocations.get(key);
    if (location) {
      scrollToBarLocation(location, revealPage);
      return;
    }
    const groupId = model.collapsedBarGroups.get(key);
    if (groupId) {
      pendingLocateRef.current = { key, revealPage, relaxing: false };
      setCollapsed((prev) => (prev[groupId] === false ? prev : { ...prev, [groupId]: false }));
      return;
    }
    if (relaxFiltersFor(hint, () => onQuery(''))) {
      pendingLocateRef.current = { key, revealPage, relaxing: true };
    }
  }
  React.useLayoutEffect(() => {
    const req = pendingLocateRef.current;
    if (!req || printing) return;
    const location = model.barLocations.get(req.key);
    if (location) {
      pendingLocateRef.current = null;
      scrollToBarLocation(location, req.revealPage);
      return;
    }
    const groupId = model.collapsedBarGroups.get(req.key);
    if (groupId) {
      req.relaxing = false;
      setCollapsed((prev) => (prev[groupId] === false ? prev : { ...prev, [groupId]: false }));
    } else if (!req.relaxing) {
      pendingLocateRef.current = null;
    } else {
      req.relaxing = false;
    }
  }, [model, width, viewport, printing]);
  // 方向键移动键盘游标后焦点同步到真实 DOM 条按钮或密集行画布（不自动改变选中或展开抽屉）；
  // 目标行或目标条在视口外时先滚入视口，重新渲染出 DOM 后立即 .focus()。
  React.useLayoutEffect(() => {
    const target = focusTarget.current;
    if (!target || !board.current) return;
    const shown = visible.find((entry) => entry.row.key === target.row);
    if (!shown) return;
    const node = board.current.querySelector(
      shown.items.length > DENSE_ROW
        ? '[data-plan-dense-row="' + target.row + '"]'
        : '[data-plan-bar="' + target.bar + '"]',
    );
    if (node) {
      focusTarget.current = null;
      node.focus({ preventScroll: true });
    }
  }, [cursor, visible, position]);
  // 入口焦点（selected.restored：F5、前进后退、页内返回或切换子签带回的所选工序）的画板视口归壳层恢复：等恢复完成，
  // 条目记下了画板位置（boardScrollSaved）时完全保持壳层位置；没记下时这一条已在视口里也不动，只在看不到时才滚到它。
  // 跨页定位同样等恢复完成后再定位。
  React.useEffect(() => {
    if (!selected || !selected.locate || located.current === selected) return;
    if ((selected.crossPageLocate || selected.restored) && !scrollRestored) return;
    // 当前侧按需放宽确实遮挡它的搜索词或“只看有变化的工序”，并展开目标所在折叠组；选中的一条在显式日期窗外本就没有甘特条时保持筛选。
    if (!selectedLocation) {
      if (collapsedSelectedGroup) {
        setCollapsed((prev) =>
          prev[collapsedSelectedGroup] === false ? prev : { ...prev, [collapsedSelectedGroup]: false },
        );
        return;
      }
      if (relaxFiltersFor(selected, onRelaxQuery)) return;
      if (
        selected.before &&
        effectiveChangedOnly &&
        !facts.changed.has(selected.task.operation_ref) &&
        M.hasWindowBar(facts, selected, mode)
      ) {
        setChangedOnly(false);
        return;
      }
      if (selected.crossPageLocate) onConsumeCrossPageLocate();
      return;
    }
    located.current = selected;
    const row = model.rows[selectedLocation.row];
    if (
      selected.restored &&
      (boardScrollSaved || (!rowHidden(board.current, row) && !barHidden(board.current, row, selectedLocation.item)))
    )
      return;
    locate(selectedKey, selected, Boolean(selected.revealPage));
    if (selected.crossPageLocate) onConsumeCrossPageLocate();
  }, [selected, model, collapsedSelectedGroup, scrollRestored, boardScrollSaved, query, effectiveChangedOnly, mode]);
  // 显示原安排或只看变化而对照还没读到时登记读取：两个开关只改状态，读取统一由这里触发；读取失败后的重试走显式按钮。
  React.useEffect(() => {
    if ((displayBaseline || displayChangedOnly) && !facts.baselineLoaded) baselineSlice.request();
  }, [displayBaseline, displayChangedOnly, facts.baselineLoaded, baselineSlice.request]);
  function select(task, beforeTask, segIndex) {
    setHover(null);
    onSelect(task, beforeTask, false, segIndex, true);
  }
  // 画板视口里看不看得到一行和行上的一条：方向键移动游标与入口焦点恢复共用这一口径。行按扣掉表头的可视高度；
  // 零工时点按 ±12px 命中半径，区间条按实际绘制像素区间。
  function rowHidden(el, row) {
    return row.top < el.scrollTop || row.top + row.height > el.scrollTop + Math.max(0, el.clientHeight - 52);
  }
  function barHidden(el, row, item) {
    const x = (item.start - effectiveModel.start) * scale;
    return row.point
      ? x + 12 < el.scrollLeft || x - 12 >= el.scrollLeft + viewport
      : !V.isBarPaintedInViewport(
          item.start,
          item.end,
          el.scrollLeft,
          el.scrollLeft + viewport,
          effectiveModel.start,
          scale,
          true,
        );
  }
  function moveFocusTo(row, item) {
    const bar = SegmentLaneModel.barKey(item.task.task_ref, item.segIndex, item.baseline);
    focusTarget.current = { bar, row: row.key };
    setCursor({ rowKey: row.key, barKey: bar });
    const el = board.current;
    if (el) {
      if (rowHidden(el, row)) {
        el.scrollTop = GanttViewport.scrollTopForRow({ rowTop: row.top, viewportHeight: el.clientHeight });
      }
      if (barHidden(el, row, item)) {
        el.scrollLeft = GanttViewport.scrollLeftForInterval({
          itemStart: item.start,
          itemEnd: item.end,
          viewport,
          trackWidth: width,
          start: effectiveModel.start,
          end: effectiveModel.end,
        });
      }
      measure();
    }
  }
  // 行内逐条（ArrowLeft/Right/Home/End）与跨行（ArrowUp/Down）键盘移动：只移动真实 DOM 焦点与游标，不自动选中或展开抽屉。
  function stepKey(event, row, index) {
    const next = V.stepIndex(event.key, index, row.items.length);
    if (next !== undefined) {
      event.preventDefault();
      setHover(null);
      moveFocusTo(row, row.items[next]);
      return;
    }
    if (event.key === 'ArrowUp' || event.key === 'ArrowDown') {
      const rowIndex = effectiveModel.rows.indexOf(row);
      const nextRow = V.adjacentRow(
        effectiveModel.rows,
        rowIndex,
        event.key === 'ArrowDown' ? 1 : -1,
        (r) => !r.collapsedGroup && r.items.length > 0,
      );
      if (!nextRow) return;
      event.preventDefault();
      const currentItem = row.items[Math.max(0, index)];
      const center = currentItem ? (currentItem.start + currentItem.end) / 2 : effectiveModel.start;
      setHover(null);
      moveFocusTo(nextRow, V.nearestByTime(nextRow.items, center));
    }
  }
  // 一行上指针下的条：x 是时间轴像素，y 是行内纵坐标。正时长条按绘制几何取盖住它的全部条（GanttPresentation.paintedBarsAt），
  // 零工时点按命中半径取一个。
  function hitsAt(row, x, y) {
    if (!row.point)
      return V.paintedBarsAt(
        row.items,
        x,
        y,
        row.before ? V.barBody.planBaseline : V.barBody.current,
        effectiveModel.start,
        scale,
        true,
      );
    const item = PointGanttModel.hit(
      row.items,
      x - renderLeft,
      y,
      effectiveModel,
      width,
      renderLeft,
      row.before ? 13 : 27,
    );
    return item ? [item] : [];
  }
  // 指针落在一行上（event 为 null 是移出）：0 条清除提示；1 条悬停写完整信息、点击直接选中；多条悬停写重叠摘要、点击在指针附近列出供选择。
  // 指针在同一批条上移动时提示留在进入处，不随每次移动重绘甘特；指针最后的位置另记在 pointerAt，供滚动后重新命中。
  function pointer(event, row, x, y, click) {
    const hits = event ? hitsAt(row, x, y) : [];
    if (event) pointerAt.current = { x: event.clientX, y: event.clientY };
    if (!hits.length) setHover(null);
    else if (!click)
      setHover((current) =>
        current && current.items.length === hits.length && current.items.every((item, index) => item === hits[index])
          ? current
          : { x: event.clientX, y: event.clientY, items: hits },
      );
    else if (hits.length === 1) {
      const hit = hits[0];
      setCursor({ rowKey: row.key, barKey: SegmentLaneModel.barKey(hit.task.task_ref, hit.segIndex, hit.baseline) });
      select(hit.task, hit.baseline, hit.segIndex);
    } else {
      setHover(null);
      setPick({
        x: event.clientX,
        y: event.clientY,
        rowKey: row.key,
        options: hits.map(pickOption),
        trigger: event.currentTarget.closest('[tabindex]'),
      });
    }
  }
  // 零工时点自己接指针：进入时同样记下指针位置，再写它的提示。
  function hoverPoint(value) {
    if (value) pointerAt.current = { x: value.x, y: value.y };
    setHover(value);
  }
  // DOM 行的轨道接管条的指针（条按钮不接指针）；条按钮键盘激活冒泡上来的点击由按钮自己处理，这里跳过。
  function trackPointer(row) {
    const at = (event, click) => {
      const box = event.currentTarget.getBoundingClientRect();
      pointer(event, row, event.clientX - box.left, event.clientY - box.top, click);
    };
    return {
      onMouseMove: (event) => at(event, false),
      onMouseLeave: () => pointer(null, row, 0, 0, false),
      onClick: (event) => {
        if (event.target !== event.currentTarget && event.target.closest('button')) return;
        at(event, true);
      },
    };
  }
  // 滚动后指针原位置（视口坐标）下的条：左侧资源列与顶部时间轴固定盖在轨道上，落在它们上面时没有条。
  function hoverAt(clientX, clientY) {
    const box = board.current.getBoundingClientRect(),
      left = clientX - box.left,
      top = clientY - box.top;
    if (left < labelWidth || top < 52) return null;
    const y = top - 52 + position.top,
      row = M.visibleRows(effectiveModel.rows, y, y + 1).find((item) => y >= item.top && y < item.top + item.height);
    const hits = row ? hitsAt(row, left - labelWidth + position.left, y - row.top) : [];
    return hits.length ? { x: clientX, y: clientY, items: hits } : null;
  }
  const describe = (item) =>
    (item.baseline ? '原安排\n' : '') +
    M.taskTitle(
      item.task,
      item.segIndex,
      !item.baseline && M.hasConflict(model, item.task.task_ref, item.segIndex),
      !item.baseline && active.critical.has(item.task.task_ref),
    );
  const pickOption = (item) =>
    V.pickOption(
      SegmentLaneModel.barKey(item.task.task_ref, item.segIndex, item.baseline),
      item,
      (item.baseline ? '原安排 · ' : '') +
        item.task.batch_id +
        ' · ' +
        item.task.sequence +
        ' ' +
        item.task.process_label,
      item.task,
    );
  const currentIndex = model.taskOrder.has(selectedRef) ? model.taskOrder.get(selectedRef) : -1;
  function move(direction) {
    const tasks = model.tasks,
      index = currentIndex;
    const next = tasks[Math.max(0, Math.min(tasks.length - 1, index < 0 ? 0 : index + direction))];
    if (next) {
      const key = SegmentLaneModel.barKey(next.task_ref, null);
      const loc = model.barLocations.get(key);
      setCursor(loc ? { rowKey: effectiveModel.rows[loc.row].key, barKey: key } : null);
      onSelect(next, false);
      locate(key, { task: next, before: false, segIndex: null });
    }
  }
  return (
    <div
      className="plan-gantt"
      data-plan-gantt
      data-printing={printing || undefined}
      onKeyDown={(event) => {
        if (
          event.defaultPrevented ||
          event.ctrlKey ||
          event.metaKey ||
          event.altKey ||
          event.target.closest('input,textarea,select,[role=dialog]')
        )
          return;
        if (event.key === '/') {
          event.preventDefault();
          search.current.focus();
        }
        const zoomAction = timelineZoomKey(event);
        if (zoomAction === 'in') {
          event.preventDefault();
          changeZoom(zoom * 2);
        }
        if (zoomAction === 'out') {
          event.preventDefault();
          changeZoom(zoom / 2);
        }
        if (zoomAction === 'fit') {
          event.preventDefault();
          fit();
        }
        if (event.key.toLowerCase() === 'l') {
          event.preventDefault();
          locate();
        }
      }}
    >
      <div className="plan-toolbar">
        <Segment value={mode} options={Object.entries(M.kindLabels)} onChange={onModeChange} label="甘特分组" />
        {showBaseline && (
          <label className="plan-check" title="显示保存的原安排">
            <input
              type="checkbox"
              aria-label="显示原安排"
              checked={displayBaseline}
              onChange={(event) => setBaseline(event.target.checked)}
            />
            显示原安排
          </label>
        )}
        {showBaseline && (
          <label className="plan-check" title="筛选起止时间、设备或人员发生变化，以及新增、移除的工序">
            <input
              type="checkbox"
              aria-label="只看有变化的工序"
              checked={displayChangedOnly}
              onChange={(event) => setChangedOnly(event.target.checked)}
            />
            只看有变化的工序
          </label>
        )}
        <label className="search plan-search">
          <span className="ic">
            <Icon name="search" />
          </span>
          <input
            ref={search}
            type="search"
            aria-label="搜索批次、工序、设备、人员、外协供应商"
            placeholder="批次、工序、资源、外协供应商"
            maxLength={SEARCH_MAX_LENGTH}
            value={query}
            onChange={(event) => onQuery(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === 'Enter') {
                event.preventDefault();
                move(event.shiftKey ? -1 : 1);
              }
              if (event.key === 'Escape') onQuery('');
            }}
          />
        </label>
        <div className="plan-actions">
          <TimelineZoom zoom={zoom} max={ZOOM_MAX} onZoom={changeZoom} onFit={fit} className="btn plan-icon" />
          <Button
            icon="search"
            className="btn plan-icon"
            aria-label="定位选中工序"
            title="定位选中工序 (L)"
            disabled={!canLocateSelected}
            onClick={() => locate()}
          />
          <Button
            icon={expanded ? 'x' : 'chart-gantt'}
            className="btn"
            aria-label={expanded ? '收起甘特' : '展开甘特'}
            title={expanded ? '返回完整工作区' : '展开甘特工作区'}
            aria-expanded={expanded}
            onClick={onToggleExpanded}
          >
            {expanded ? '收起' : '展开'}
          </Button>
          {toolbarActions}
        </div>
      </div>
      {/* 负荷投影不可用或只部分可用时写出后端给的具体原因（如要读的报工超过上限、保留实绩工序的报工残缺——此时实占段也回退为
      整道工序，或班表读取超限）；没有原因时不占位。 */}
      {data.projections.occupancy.state !== 'available' && <Issues issues={data.projections.occupancy.issues} />}
      {(displayBaseline || displayChangedOnly) &&
        !facts.baselineLoaded &&
        (baselineSlice.error || baselineSlice.loading) && (
          <div
            className="wb-surface-body plan-read-state"
            data-plan-baseline-state={baselineSlice.error ? 'error' : 'loading'}
          >
            {baselineSlice.error ? (
              <>
                <ErrorBox error={baselineSlice.error} />
                <Button icon="refresh-cw" onClick={baselineSlice.request}>
                  重试加载原安排
                </Button>
              </>
            ) : (
              <p className="plan-muted">正在加载原安排对照…</p>
            )}
          </div>
        )}
      {data.gantt_graph.state === 'available' &&
        data.gantt_graph.nodes_complete === false &&
        (graphSlice.error || graphSlice.loading) && (
          <div
            className="wb-surface-body plan-read-state"
            data-plan-graph-state={graphSlice.error ? 'error' : 'loading'}
          >
            {graphSlice.error ? (
              <>
                <ErrorBox error={graphSlice.error} />
                <Button icon="refresh-cw" onClick={graphSlice.request}>
                  重试加载工序关联
                </Button>
              </>
            ) : (
              <p className="plan-muted">正在加载关键链与工序关联…</p>
            )}
          </div>
        )}
      <GanttGraphLayer.Controls
        graph={data.gantt_graph}
        enabled={chainEnabled}
        onChange={setChainEnabled}
        active={active}
        geometry={geometry}
        loading={graphSlice.loading}
        error={graphSlice.error}
        onClear={() => {
          setHover(null);
          onSelect(null);
        }}
      />
      <div className="plan-board-frame">
        {!printing && width > viewport && (
          <Overview
            model={model}
            prepared={facts}
            cache={overviewCache}
            width={width}
            viewport={renderViewport}
            left={renderLeft}
            onPan={(left) => {
              board.current.scrollLeft = Math.max(0, left);
              measure();
            }}
          />
        )}
        <div
          ref={board}
          className="plan-board"
          data-plan-scroll
          data-wb-scroll-key="plan-board"
          tabIndex={0}
          aria-label={M.kindLabels[mode] + '甘特时间轴'}
          onScroll={() => {
            setPick(null);
            if (frame.current) cancelAnimationFrame(frame.current);
            frame.current = requestAnimationFrame(measure);
          }}
          style={{ '--plan-label': labelWidth + 'px' }}
        >
          <div className="plan-board-inner" style={{ width: labelWidth + width, height: effectiveModel.height + 52 }}>
            <div className="plan-axis">
              <div className="plan-corner">
                {M.kindLabels[mode]} / 工序
                <small className="plan-muted plan-corner-count">{effectiveModel.groupCount} 组</small>
              </div>
              <div className="plan-ticks" style={{ width }}>
                <GanttPresentationUI.Axis axis={axis} width={width} printing={printing} />
              </div>
            </div>
            {visible.map(({ row, items }) => {
              if (row.collapsedGroup) {
                return (
                  <div
                    key={row.key}
                    className="plan-lane plan-lane-collapsed"
                    data-gantt-row-kind="collapsed"
                    data-gantt-group={row.id}
                    style={{ top: row.top + 52, height: row.height, width: labelWidth + width }}
                  >
                    <div className="plan-resource">
                      <Button
                        className="linkbtn plan-group-toggle"
                        icon="chevron-right"
                        aria-expanded={false}
                        onClick={() => setCollapsed((prev) => ({ ...prev, [row.id]: false }))}
                      >
                        {row.label}
                      </Button>
                    </div>
                    <div
                      className="plan-track plan-collapsed-summary"
                      style={{ width }}
                      onClick={() => setCollapsed((prev) => ({ ...prev, [row.id]: false }))}
                    >
                      <span className="plan-muted">外协汇总（{row.taskCount} 道工序） · 点击展开</span>
                    </div>
                  </div>
                );
              }
              // 原安排行的说明带上重叠子行序号；组名只写在组的第一行（row.groupFirst），悬浮提示另在前面写组名。
              const meta = row.before
                ? '原安排' +
                  (!row.point && row.trackCount > 1 ? ' · 同时排程 ' + row.subrow + '/' + row.trackCount : '')
                : [
                    row.code,
                    row.groupTaskCount + ' 道工序',
                    row.point
                      ? '零工时工序 · 不占资源'
                      : row.trackCount > 1
                        ? '同时排程 ' + row.subrow + '/' + row.trackCount
                        : null,
                  ]
                    .filter(Boolean)
                    .join(' · ');
              const occupancy = row.occupancy;
              const hours = occupancy && F.number(occupancy.occupied_hours, { digits: 1, trim: true });
              const percent =
                occupancy && occupancy.utilization !== null ? F.percent(occupancy.utilization, { digits: 0 }) : '';
              const summary = occupancy
                ? '全时段已占 ' + hours + ' 小时' + (percent ? ' · 班内占用 ' + percent : '')
                : '';
              if (printing)
                return (
                  <PrintLane
                    key={row.key}
                    row={row}
                    layout={row.printLayout}
                    model={effectiveModel}
                    ticks={ticks}
                    active={active}
                    deliveryRisks={facts.deliveryRisks}
                    geometry={geometry}
                    bandPaths={printBandPaths.get(row.key)}
                    width={width}
                    meta={meta}
                    summary={summary}
                  />
                );
              return (
                <div
                  key={row.key}
                  className={'plan-lane' + (row.before ? ' baseline' : '')}
                  data-gantt-row-kind={
                    row.before ? 'original' : row.point ? 'point' : row.trackCount > 1 ? 'overlap' : 'current'
                  }
                  data-gantt-subrow={row.subrow}
                  style={{ top: row.top + 52, height: row.height, width: labelWidth + width }}
                >
                  <div
                    className="plan-resource"
                    title={[
                      row.label,
                      meta,
                      summary,
                      !row.before && !row.point && row.trackCount > 1 ? '同一组有同时进行的工序，已分行显示' : null,
                    ]
                      .filter(Boolean)
                      .join(' · ')}
                  >
                    {row.before ? (
                      <small className="plan-resource-meta">
                        {row.collapsibleGroup ? (
                          <>
                            <Button
                              className="linkbtn plan-group-toggle"
                              icon="chevron-down"
                              aria-label={'折叠 ' + row.label}
                              aria-expanded={true}
                              onClick={() => setCollapsed((prev) => ({ ...prev, [row.id]: true }))}
                            >
                              {row.label}
                            </Button>
                            {' · ' + meta}
                          </>
                        ) : (
                          (row.groupFirst ? row.label + ' · ' : '') + meta
                        )}
                      </small>
                    ) : (
                      <>
                        <strong>
                          {row.collapsibleGroup && (
                            <Button
                              className="mini plan-group-toggle"
                              icon="chevron-down"
                              aria-label={'折叠 ' + row.label}
                              aria-expanded={true}
                              onClick={() => setCollapsed((prev) => ({ ...prev, [row.id]: true }))}
                            />
                          )}
                          {row.label}
                          {!row.point && row.trackCount > 1 && (
                            <em className="wb-gantt-subrow-badge">
                              {row.subrow}/{row.trackCount}
                            </em>
                          )}
                        </strong>
                        <small className="plan-resource-meta" title={meta}>
                          {occupancy && !row.point ? (
                            <>
                              {row.code && <span className="plan-resource-code">{row.code}</span>}
                              <span>{row.groupTaskCount} 道</span>
                            </>
                          ) : (
                            meta
                          )}
                        </small>
                        {occupancy && (
                          <small className="plan-resource-summary" aria-label={summary}>
                            <span>
                              {labelWidth >= 170 && '已占 '}
                              {hours} 小时
                            </span>
                            {percent && (
                              <b>
                                {labelWidth >= 170 && '班内 '}
                                {percent}
                              </b>
                            )}
                          </small>
                        )}
                      </>
                    )}
                  </div>
                  <div
                    className="plan-track"
                    style={{ width }}
                    {...(row.point || items.length > DENSE_ROW ? {} : trackPointer(row))}
                  >
                    {ticks.map((tick) => (
                      <i key={tick.at} className="plan-gridline" style={{ left: tick.x }} />
                    ))}
                    {items.length > DENSE_ROW ? (
                      <DenseRow
                        row={row}
                        items={items}
                        model={effectiveModel}
                        width={width}
                        viewport={renderViewport}
                        left={renderLeft}
                        selectedRef={selectedRef}
                        selectedBefore={selected && selected.before}
                        selectedSegment={selected && selected.segIndex}
                        cursorBarKey={cursor && cursor.rowKey === row.key ? cursor.barKey : null}
                        active={active}
                        deliveryRisks={facts.deliveryRisks}
                        onSelect={(task, beforeTask, segIndex) => {
                          setCursor({
                            rowKey: row.key,
                            barKey: SegmentLaneModel.barKey(task.task_ref, segIndex, beforeTask),
                          });
                          select(task, beforeTask, segIndex);
                        }}
                        onStep={(event, index) => stepKey(event, row, index)}
                        onPointer={(event, x, y, click) => pointer(event, row, x, y, click)}
                      />
                    ) : (
                      items.map((item) => (
                        <Bar
                          key={SegmentLaneModel.barKey(item.task.task_ref, item.segIndex, item.baseline)}
                          item={item}
                          model={effectiveModel}
                          width={width}
                          selectedRef={selectedRef}
                          selectedBefore={selected && selected.before}
                          selectedSegment={selected && selected.segIndex}
                          active={active}
                          deliveryRisks={facts.deliveryRisks}
                          onSelect={(task, beforeTask, segIndex) => {
                            setCursor({
                              rowKey: row.key,
                              barKey: SegmentLaneModel.barKey(task.task_ref, segIndex, beforeTask),
                            });
                            select(task, beforeTask, segIndex);
                          }}
                          onHover={hoverPoint}
                          onFocus={(barKey) => setCursor({ rowKey: row.key, barKey })}
                          onStep={(event, target) => stepKey(event, row, row.items.indexOf(target))}
                        />
                      ))
                    )}
                  </div>
                </div>
              );
            })}
            {!printing && (
              <GanttGraphLayer.Lines
                geometry={geometry}
                width={width}
                height={effectiveModel.height}
                labelWidth={labelWidth}
                top={52}
              />
            )}
            {refreshedAt >= effectiveModel.start && refreshedAt <= effectiveModel.end && (
              <i
                className="plan-time-line as-of"
                data-plan-time-line="as-of"
                data-time-value={asOf}
                role="img"
                tabIndex={0}
                aria-label={'本次刷新时间 ' + F.compactDateTime(asOf)}
                title={'本次刷新时间 ' + F.compactDateTime(asOf)}
                style={{
                  left: printing
                    ? 'calc(' + labelWidth * (1 - timeX(refreshedAt) / width) + 'px + ' + axisLeft(refreshedAt) + ')'
                    : labelWidth + timeX(refreshedAt),
                  top: 52,
                  height: effectiveModel.height,
                }}
              />
            )}
            {!effectiveModel.rows.length && (
              <div style={{ position: 'sticky', left: 0, width: position.width }}>
                <WorkbenchControls.EmptyState
                  kind={query || effectiveChangedOnly ? 'filtered' : 'empty'}
                  title={
                    effectiveChangedOnly
                      ? '当前范围没有匹配的变更工序。'
                      : query
                        ? '没有匹配的工序。'
                        : '所选时间范围内没有工序。'
                  }
                  action={
                    query || effectiveChangedOnly ? (
                      <Button
                        onClick={() => {
                          onQuery('');
                          setChangedOnly(false);
                        }}
                      >
                        清除筛选
                      </Button>
                    ) : undefined
                  }
                />
              </div>
            )}
          </div>
        </div>
        <div className="plan-footer">
          {(query.trim() || effectiveChangedOnly) && (
            <span data-plan-search-count>
              匹配 {model.tasks.length} / {data.task_count} 道工序
            </span>
          )}
          <span className="plan-legend">
            <i className="plan-swatch" />
            计划安排
          </span>
          <span className="plan-legend">
            <svg className="wb-gantt-status-dot" viewBox="0 0 6 6" width={6} height={6} aria-hidden="true">
              <circle cx={3} cy={3} r={2.5} />
            </svg>
            {T.has_actual_delivery(data.projections.delivery_risks.summary) ? '按期（含实绩）' : '预计按期'}
          </span>
          <span className="plan-legend">
            <i className="plan-swatch critical" />
            {T.has_actual_delivery(data.projections.delivery_risks.summary) ? '超期（含实绩）' : '预计超期'}
          </span>
          <span className="plan-legend">
            <i className="plan-swatch conflict" />
            资源冲突
          </span>
          {effectiveBaseline && (
            <span className="plan-legend">
              <i className="plan-swatch before" />
              原安排
            </span>
          )}
          <span className="plan-legend">
            <i className="plan-swatch point" />
            零工时工序
          </span>
          <span className="plan-legend" title={'本次刷新时间 ' + F.compactDateTime(asOf)}>
            <i className="plan-swatch as-of" />
            本次刷新时间
          </span>
          <span className="plan-actions">
            <Button
              className="btn plan-icon"
              icon="chevron-left"
              aria-label="上一匹配工序"
              disabled={currentIndex <= 0}
              onClick={() => move(-1)}
            />
            <span>{currentIndex < 0 ? '未选工序' : '第 ' + (currentIndex + 1) + ' 道匹配'}</span>
            <Button
              className="btn plan-icon"
              icon="chevron-right"
              aria-label="下一匹配工序"
              disabled={!model.tasks.length || currentIndex >= model.tasks.length - 1}
              onClick={() => move(1)}
            />
          </span>
        </div>
      </div>
      {printing && printItems.length > 0 && <PrintTasks items={printItems} />}
      {hover && (
        <div
          role="tooltip"
          className="plan-tooltip"
          style={{
            left: Math.max(8, Math.min(hover.x + 12, window.innerWidth - 335)),
            top: Math.max(8, Math.min(hover.y + 16, window.innerHeight - 300)),
            maxHeight: 'calc(100vh - 16px)',
            overflow: 'auto',
            overflowWrap: 'anywhere',
          }}
        >
          {hovered ? describe(hovered) : V.overlapText(hover.items.length, hover.items.slice(0, 3).map(pickOption))}
        </div>
      )}
      {pick && (
        <GanttPresentationUI.PickList
          pick={pick}
          onClose={() => setPick(null)}
          onChoose={(item) => {
            setCursor({
              rowKey: pick.rowKey,
              barKey: SegmentLaneModel.barKey(item.task.task_ref, item.segIndex, item.baseline),
            });
            select(item.task, item.baseline, item.segIndex);
          }}
        />
      )}
    </div>
  );
}
const PlanGanttSource = Source;
const PlanSegmentUI = Segment;
export { PlanGantt, PlanGanttSource, PlanSegmentUI };
export default PlanGantt;
