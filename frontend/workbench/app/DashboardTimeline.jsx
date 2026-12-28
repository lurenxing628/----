import M from './DashboardTimelineModel.js';
import V from './GanttPresentation.js';
import GanttPresentationUI from './GanttPresentationUI.jsx';
import GanttViewport from './GanttViewport.js';
import PointGantt from './PointGantt.jsx';
import PointGanttModel from './PointGanttModel.js';
import { EmptyState, TimelineZoom } from './ResourceControls.jsx';
import SegmentLaneModel from './SegmentLaneModel.js';
import React from './shared/runtime/react.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';

const ZOOM_MAX = 64;
const POINT_RADIUS = 7;

// 一条安排或零工时点；悬浮提示与读屏说明同一 title（DashboardTimelineModel.title）。条按钮不接指针（样式 .dy-timeline-track > .dy-analysis-bar），
// 悬停与点击由轨道按绘制几何统一命中；按钮保留聚焦提示、读屏与键盘激活，ArrowLeft / ArrowRight / Home / End 交给行内逐条切换（onStep）。
// 条身的 top / height 取 GanttPresentation.barBody.current，与命中（batchHits）同一份。
function TaskBar({ item, model, width, selectedBatch, disabled, onSelect, onHover, onStep }) {
  const task = item.task,
    point = item.point,
    key = SegmentLaneModel.barKey(task.task_ref, item.segIndex);
  const delivery = model.deliveries.get(task.batch_ref),
    risk = delivery && delivery.risk,
    deliverySource = delivery && delivery.delivery_source;
  const title = M.title(item, risk, deliverySource),
    scale = width / (model.end - model.start);
  const geom = V.barGeometry(item.start, item.end, model.start, scale, true),
    size = geom.rawWidth;
  const selected = selectedBatch === task.batch_ref,
    choose = () => {
      onHover(null);
      onSelect(task.batch_ref);
    };
  const hover = (event) => onHover(event, title);
  if (point)
    return (
      <PointGantt.Marker
        task={task}
        x={geom.rawX}
        top={15}
        title={title}
        selected={selected}
        tone={risk === 'overdue' ? 'critical' : ''}
        data-analysis-task={task.task_ref}
        data-analysis-batch={task.batch_ref}
        data-analysis-bar={key}
        disabled={disabled}
        onSelect={choose}
        onHover={hover}
        onFocus={hover}
        onBlur={() => onHover(null)}
        onKeyDown={(event) => onStep(event, item)}
      />
    );
  const lines = V.taskLines(
    { sequence: task.sequence, process: task.process_label, batch: task.batch_id },
    'machine',
    size,
  );
  return (
    <button
      type="button"
      data-analysis-task={task.task_ref}
      data-analysis-batch={task.batch_ref}
      data-analysis-bar={key}
      aria-label={title}
      title={title}
      aria-pressed={selected}
      data-delivery-risk={risk}
      disabled={disabled}
      className="dy-analysis-bar"
      style={{ left: geom.x, width: geom.width, top: V.barBody.current.y, height: V.barBody.current.height }}
      onClick={choose}
      onFocus={hover}
      onBlur={() => onHover(null)}
      onKeyDown={(event) => onStep(event, item)}
    >
      <span className="dy-analysis-bar-face" style={{ borderWidth: size < 4 ? 0 : 1 }}>
        {lines.primary && (
          <>
            <strong>{lines.primary}</strong>
            {lines.secondary && <small>{lines.secondary}</small>}
            {risk === 'on_time' && (
              <i className="wb-gantt-on-time" title={WorkbenchTerms.delivery_risk_label('on_time', deliverySource)} />
            )}
          </>
        )}
      </span>
    </button>
  );
}

// unlocated：这一页来自定位所选批次的读取，答复它在当前正式计划中没有设备工序（整批待料、纯外协）；时间轴照常显示本页其他批次。
// disabled：值班台列表正在重读，时间轴照常显示；点条、键盘逐条切换、工序下拉与重叠选单四条选批入口都不可用，与交付表、停机表同一门控。
function Timeline({ data, mode = 'delivery', selectedBatch, unlocated, disabled, onSelect }) {
  const board = React.useRef(null),
    [zoom, setZoom] = React.useState(1),
    [hover, setHover] = React.useState(null),
    [focusTask, setFocusTask] = React.useState('');
  // focusSegment 是逐条切换到的那一段（整道条为 null），定位落在这一条上；从工序下拉选择时定位整道工序。
  const [focusSegment, setFocusSegment] = React.useState(null),
    [pick, setPick] = React.useState(null),
    focusKey = React.useRef(null);
  const [position, setPosition] = React.useState({ left: 0, top: 0, width: 900, height: 330 });
  const selection = React.useRef(null),
    labelWidth = position.width < 550 ? 140 : 170;
  const viewport = GanttViewport.trackViewport(position.width, labelWidth, 80),
    width = viewport * zoom;
  const prepared = React.useMemo(() => M.prepare(data), [data]);
  const grouped = React.useMemo(() => M.groupPrepared(prepared), [prepared]);
  const model = React.useMemo(() => M.layoutPrepared(grouped, width), [grouped, width]);
  const picker = React.useMemo(() => {
    const byRef = new Map(),
      firstByBatch = new Map();
    const options = model.tasks.map((task) => {
      byRef.set(task.task_ref, task);
      if (!firstByBatch.has(task.batch_ref)) firstByBatch.set(task.batch_ref, task);
      return (
        <option key={task.task_ref} value={task.task_ref}>
          {task.batch_id} · {task.sequence} {task.process_label} · {M.timeLabel(task.start)}
        </option>
      );
    });
    return { byRef, firstByBatch, options };
  }, [model.tasks]);
  const measure = () => {
    const node = board.current;
    if (!node) return;
    setPosition((cur) =>
      cur.left === node.scrollLeft &&
      cur.top === node.scrollTop &&
      cur.width === node.clientWidth &&
      cur.height === node.clientHeight
        ? cur
        : { left: node.scrollLeft, top: node.scrollTop, width: node.clientWidth, height: node.clientHeight },
    );
  };
  const center = GanttViewport.useGanttCenter(
    board,
    {
      containerWidth: position.width,
      viewport,
      trackWidth: width,
      start: model.start,
      end: model.end,
      printing: false,
    },
    measure,
  );
  React.useLayoutEffect(() => {
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(board.current);
    return () => observer.disconnect();
  }, []);
  React.useEffect(() => {
    setHover(null);
    setPick(null);
  }, [position.left, position.top, mode, disabled]);
  const scale = width / (model.end - model.start);
  React.useEffect(() => {
    if (
      !selection.current ||
      selection.current.batch !== selectedBatch ||
      selection.current.task !== focusTask ||
      selection.current.segment !== focusSegment
    )
      selection.current = { batch: selectedBatch, task: focusTask, segment: focusSegment, located: false };
    if (selection.current.located) return;
    const focused = picker.byRef.get(focusTask),
      task = focused && focused.batch_ref === selectedBatch ? focused : picker.firstByBatch.get(selectedBatch);
    const location =
      task && model.barLocations.get(SegmentLaneModel.barKey(task.task_ref, task === focused ? focusSegment : null));
    if (!location || !board.current || !center.canLocate()) return;
    board.current.scrollTop = Math.max(0, location.top - 60);
    const { item, row } = location;
    const curLeft = board.current.scrollLeft;
    const left = (item.start - model.start) * scale;
    const inView = model.rows[row].point
      ? left - POINT_RADIUS >= curLeft && left + POINT_RADIUS <= curLeft + viewport
      : V.isBarPaintedInViewport(item.start, item.end, curLeft, curLeft + viewport, model.start, scale, true);
    if (!inView) {
      board.current.scrollLeft = Math.max(0, Math.min(width - viewport, left - viewport / 3));
      center.record();
      measure();
    }
    selection.current.located = true;
    // Wait for the selected task's page, then locate once; later data, zoom and resize keep the user's position.
  }, [selectedBatch, focusTask, focusSegment, picker, model, center.canLocate, width, viewport, scale]);
  const axis = React.useMemo(
    () => V.axis({ start: model.start, end: model.end, width, left: position.left, viewport }),
    [model.start, model.end, width, position.left, viewport],
  );
  const visible = React.useMemo(() => {
    const rows = M.visibleRows(model.rows, Math.max(0, position.top - 60), position.top + position.height + 60);
    const rangeStart = model.start + position.left / scale,
      rangeEnd = model.start + (position.left + viewport) / scale;
    return rows.map((row) => ({
      row,
      items: row.point
        ? PointGanttModel.visible(row.items, rangeStart, rangeEnd, scale)
        : V.visiblePaintedItems(row.items, position.left, position.left + viewport, model.start, scale, true),
    }));
  }, [model, position.top, position.height, position.left, viewport, width]);
  // 键盘逐条切换后焦点跟到新选中的条上：定位滚动后它重新渲染出来时聚焦。
  React.useLayoutEffect(() => {
    if (!focusKey.current) return;
    const node = board.current.querySelector(V.attrSelector('data-analysis-bar', focusKey.current));
    if (node) {
      focusKey.current = null;
      node.focus({ preventScroll: true });
    }
  }, [selectedBatch, focusTask, focusSegment, visible]);
  function show(event, text) {
    if (!event) {
      setHover(null);
      return;
    }
    const rect = event.currentTarget.getBoundingClientRect();
    setHover((current) =>
      current && current.text === text && current.x === rect.left && current.y === rect.bottom
        ? current
        : { text, x: rect.left, y: rect.bottom },
    );
  }
  // 一行的轨道按绘制几何命中条（GanttPresentation.paintedBarsAt：横坐标与条身纵向几何 barBody 二维命中），命中按选中身份（批次）去重：
  // 0 条清除条的提示；1 个批次悬停写完整信息、点击直接选中这个批次；多个批次悬停写重叠摘要（只为前三条生成选项）、点击在指针附近列出供选择。
  // 停机块自己接指针：指针落在条上下方露出的停机阴影上时不归条，保留停机提示、点击也不选批次。
  function batchHits(event, items) {
    const box = event.currentTarget.getBoundingClientRect(),
      batches = new Map();
    for (const item of V.paintedBarsAt(
      items,
      event.clientX - box.left,
      event.clientY - box.top,
      V.barBody.current,
      model.start,
      scale,
      true,
    )) {
      if (!batches.has(item.task.batch_ref)) batches.set(item.task.batch_ref, item);
    }
    return Array.from(batches.values());
  }
  const pickOption = (item) =>
    V.pickOption(
      item.task.batch_ref,
      item,
      item.task.batch_id + ' · ' + item.task.sequence + ' ' + item.task.process_label,
      item.task,
    );
  function trackPointer(items) {
    return {
      onMouseMove: (event) => {
        const hits = batchHits(event, items),
          delivery = hits.length === 1 && model.deliveries.get(hits[0].task.batch_ref);
        if (hits.length)
          setHover({
            text:
              hits.length > 1
                ? V.overlapText(hits.length, hits.slice(0, 3).map(pickOption))
                : M.title(hits[0], delivery && delivery.risk, delivery && delivery.delivery_source),
            x: event.clientX,
            y: event.clientY + 8,
          });
        else if (!event.target.closest('.dy-downtime-window')) setHover(null);
      },
      onMouseLeave: () => setHover(null),
      ...(disabled
        ? {}
        : {
            onClick: (event) => {
              if (event.target !== event.currentTarget && event.target.closest('button')) return;
              const hits = batchHits(event, items);
              if (hits.length === 1) {
                setHover(null);
                onSelect(hits[0].task.batch_ref);
              } else if (hits.length > 1) {
                setHover(null);
                setPick({ x: event.clientX, y: event.clientY, options: hits.map(pickOption), trigger: board.current });
              }
            },
          }),
    };
  }
  // 键盘在一行的条之间逐条切换（GanttPresentation.stepIndex）：选中它的批次并定位到这一道（定位工序），焦点跟到它的按钮上。
  function stepKey(event, row, item) {
    const next = V.stepIndex(event.key, row.items.indexOf(item), row.items.length);
    if (next === undefined) return;
    event.preventDefault();
    const target = row.items[next];
    focusKey.current = SegmentLaneModel.barKey(target.task.task_ref, target.segIndex);
    setHover(null);
    setFocusTask(target.task.task_ref);
    setFocusSegment(target.segIndex);
    onSelect(target.task.batch_ref);
  }
  function zoomTo(next) {
    center.record();
    setZoom(next);
  }
  function fit() {
    setZoom(1);
    if (board.current) {
      board.current.scrollLeft = 0;
      measure();
    }
    center.reset((model.start + model.end) / 2);
  }
  function zoomKeys(event) {
    V.handleBoardHotkeys(event, { zoom, maxZoom: ZOOM_MAX, onZoom: zoomTo, onFit: fit });
  }
  const focused = picker.byRef.get(focusTask);
  const hasActualDelivery = data.deliveries.some(WorkbenchTerms.is_actual_delivery);
  const hasPoints = model.rows.some((row) => row.point);
  const shownRange = hasPoints
    ? WorkbenchFormat.rangeParts(M.wire(model.start), M.wire(model.end))
    : WorkbenchFormat.rangeParts(data.time_scope.range_start, data.time_scope.range_end);
  return (
    <section
      className="dy-timeline"
      aria-label={mode === 'downtime' ? '停机时段与计划安排' : '关联资源计划时间轴'}
      data-dashboard-timeline={mode}
      onKeyDown={zoomKeys}
    >
      <div className="dy-heading">
        <h3>{mode === 'downtime' ? '停机时段与计划安排' : '关联资源计划时间轴'}</h3>
        <div className="dy-tools">
          <TimelineZoom zoom={zoom} max={ZOOM_MAX} scope="分析" onZoom={zoomTo} onFit={fit} />
        </div>
      </div>
      <label className="dy-run-picker">
        定位工序
        <select
          aria-label="定位分析时间轴中的工序"
          disabled={disabled}
          value={focused && focused.batch_ref === selectedBatch ? focusTask : ''}
          onChange={(event) => {
            const task = picker.byRef.get(event.target.value);
            setFocusTask(event.target.value);
            setFocusSegment(null);
            if (task) onSelect(task.batch_ref);
          }}
        >
          <option value="">选择需要查看的工序</option>
          {picker.options}
        </select>
      </label>
      {unlocated && (
        <p role="status" className="dy-context">
          所选批次在当前正式计划中没有可显示的设备安排。
        </p>
      )}
      <div
        className="dy-timeline-board"
        ref={board}
        onScroll={() => {
          center.record();
          measure();
        }}
        tabIndex={0}
        style={{ '--dy-label-width': labelWidth + 'px', height: Math.max(120, Math.min(330, model.height + 52)) }}
      >
        <div
          className="dy-timeline-inner"
          style={{ width: labelWidth + width, height: Math.max(110, model.height + 52) }}
        >
          <div className="dy-timeline-axis">
            <div className="dy-timeline-corner">设备 / 工序</div>
            <div className="dy-timeline-ticks" style={{ width }}>
              <GanttPresentationUI.Axis axis={axis} width={width} />
            </div>
          </div>
          {visible.map(({ row, items }) => (
            <div
              key={row.key}
              className="dy-timeline-row"
              data-analysis-row-kind={row.point ? 'point' : row.trackCount > 1 ? 'overlap' : 'task'}
              style={{ top: row.top + 52, height: row.height, width: labelWidth + width }}
            >
              <div className="dy-timeline-label">
                <b>{row.label}</b>
                <small>
                  {row.taskCount} 道{row.point ? '零工时工序' : '工序'}
                  {!row.point && row.trackCount > 1 ? ' · 有重叠排程' : ''}
                </small>
              </div>
              <div className="dy-timeline-track" style={{ width }} {...(row.point ? {} : trackPointer(items))}>
                {axis.ticks.map((tick) => (
                  <i className="dy-timeline-grid" key={tick.at} style={{ left: tick.x }} />
                ))}
                {mode === 'downtime' &&
                  model.windows.get(row.id).map((stop) => {
                    const low = Math.max(model.start, stop.startAt),
                      high = Math.min(model.end, stop.endAt);
                    const stopRange = WorkbenchFormat.rangeParts(stop.start, stop.end);
                    const text = [
                      '停机：' +
                        WorkbenchTerms.downtime_reasons[stop.reason_code] +
                        (stop.reason ? ' · ' + stop.reason : ''),
                      stopRange.title,
                      '登记时间：' + M.timeLabel(stop.recorded_at),
                    ].join('\n');
                    return (
                      <span
                        key={stop.downtime_ref}
                        role="img"
                        tabIndex={0}
                        aria-label={text}
                        title={text}
                        data-downtime-ref={stop.downtime_ref}
                        className="dy-downtime-window"
                        style={{
                          left: ((low - model.start) / (model.end - model.start)) * width,
                          width: Math.max(1, ((high - low) / (model.end - model.start)) * width),
                        }}
                        onMouseMove={(event) => show(event, text)}
                        onMouseLeave={() => setHover(null)}
                        onFocus={(event) => show(event, text)}
                        onBlur={() => setHover(null)}
                      />
                    );
                  })}
                {items.map((item) => (
                  <TaskBar
                    key={SegmentLaneModel.barKey(item.task.task_ref, item.segIndex)}
                    {...{ item, model, width, selectedBatch, disabled, onSelect }}
                    onHover={show}
                    onStep={(event, target) => stepKey(event, row, target)}
                  />
                ))}
              </div>
            </div>
          ))}
          {!model.rows.length && <EmptyState kind="empty" title="当前读取范围没有可显示的设备安排。" />}
        </div>
      </div>
      <div className="dy-timeline-legend" aria-label="分析时间轴图例">
        <span>
          <i className="dy-plan-swatch" />
          计划工序
        </span>
        <span>
          <i className="dy-risk-swatch" />
          {hasActualDelivery ? '批次超期' : '批次预计超期'}
        </span>
        <span>
          <i className="dy-on-time-swatch" />
          {hasActualDelivery ? '批次按期' : '预计按期'}
        </span>
        <span>
          <i className="dy-selected-swatch" />
          选中批次
        </span>
        {hasPoints && (
          <span>
            <i className="dy-point-swatch" />
            零工时工序
          </span>
        )}
        {mode === 'downtime' && (
          <span>
            <i className="dy-downtime-swatch" />
            停机时段
          </span>
        )}
      </div>
      <div className="dy-context">
        <span title={'显示范围：' + shownRange.title}>{shownRange.text}</span>
        <span>
          本页关联 {model.tasks.length} 道计划工序{mode === 'downtime' ? ' · 阴影为已登记停机' : ''}
        </span>
      </div>
      {hover && (
        <div
          role="tooltip"
          className="dy-analysis-tooltip"
          style={{
            left: Math.max(8, Math.min(hover.x, innerWidth - 368)),
            top: Math.max(8, Math.min(hover.y + 8, innerHeight - 220)),
          }}
        >
          {hover.text}
        </div>
      )}
      {pick && (
        <GanttPresentationUI.PickList
          pick={pick}
          onClose={() => setPick(null)}
          onChoose={(item) => onSelect(item.task.batch_ref)}
        />
      )}
    </section>
  );
}

const DashboardTimeline = Timeline;

export { DashboardTimeline, Timeline, TaskBar };
export default DashboardTimeline;
