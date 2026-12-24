import React from './shared/runtime/react.js';
import M from './RunCandidateModel.js';
import B from './RunBaselineModel.js';
import BC from './RunBaselineControls.jsx';
import ResourceControls, {
  Button,
  EmptyState,
  TimelineZoom,
  timelineZoomKey,
  timelineZoomStep,
} from './ResourceControls.jsx';
import PointGantt from './PointGantt.jsx';
import GanttPresentation from './GanttPresentation.js';
import PointGanttModel from './PointGanttModel.js';
import SegmentLaneModel from './SegmentLaneModel.js';
import GanttViewport from './GanttViewport.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchControls from './WorkbenchControls.jsx';
import PointContract from './PointContract.js';
import ArrangementExecutor from './ArrangementExecutor.js';
import GanttPresentationUI from './GanttPresentationUI.jsx';
import GanttGraph from './GanttGraph.js';
import { PlanSegmentUI } from './PlanGantt.jsx';
import GanttGraphLayer from './GanttGraphLayer.jsx';
import { SEARCH_MAX_LENGTH } from './shared/contract/kit.js';

const ZOOM_MAX = 128;
function chartTitle(active, task, segIndex) {
  return (active.critical.has(task.row_ref) ? '关键工序 · ' : '') + M.title(task, segIndex);
}
// 零工时点逐个绘标记；方向键与 Home/End 移动真实 DOM 焦点（不自动选中或展开抽屉），Enter/空格或点击打开详情抽屉。
// busy 时屏上是读取进行中保留的旧结果：标记照常可聚焦、步进，不再选中。
function PointLane({
  row,
  items,
  model,
  risks,
  width,
  left,
  viewport,
  printing,
  pick,
  active,
  busy,
  onSelect,
  onHover,
  onFocusBar,
  onStep,
}) {
  const scale = width / (model.end - model.start);
  return (
    <div
      data-candidate-point-lane
      style={{ position: 'absolute', left, width: viewport, height: row.height, overflow: 'hidden' }}
    >
      {items.map((item) => {
        const barKey = SegmentLaneModel.barKey(item.task.row_ref, null, false);
        const title = chartTitle(active, item.task, null);
        return (
          <PointGantt.Marker
            key={item.task.row_ref}
            task={item.task}
            title={title}
            data-candidate-point-bar={barKey}
            onFocus={() => onFocusBar(row.key, barKey)}
            onKeyDown={(event) => onStep(event, row, row.items.indexOf(item))}
            data-gantt-critical={active.critical.has(item.task.row_ref) || undefined}
            data-gantt-related={active.related.has(item.task.row_ref) || undefined}
            data-gantt-muted={
              (!!active.target && !active.related.has(item.task.row_ref) && !active.critical.has(item.task.row_ref)) ||
              undefined
            }
            x={
              printing
                ? ((item.start - model.start) / (model.end - model.start)) * 100 + '%'
                : (item.start - model.start) * scale - left
            }
            top={15}
            tone={risks.get(item.task.batch_ref) === 'overdue' ? 'critical' : ''}
            selected={M.picks(pick, item, false)}
            aria-disabled={busy || undefined}
            onSelect={
              busy
                ? undefined
                : () => {
                    onFocusBar(row.key, barKey);
                    onSelect(item.task, null, true);
                  }
            }
            onHover={(event) =>
              onHover(event ? { taskRef: item.task.row_ref, text: title, x: event.clientX, y: event.clientY } : null)
            }
          />
        );
      })}
    </div>
  );
}
// 候选条与原安排叠层条：方向键仅移动键盘游标与行间焦点（不自动改选或开抽屉），Enter/空格与点击用同一完整条身份（含侧别与段序号）激活并展开抽屉。
// 指针按绘制几何（横坐标与条身纵向几何 GanttPresentation.barBody）取盖住它的全部条（GanttPresentation.paintedBarsAt）：1 条悬停写完整信息、
// 点击直接选中；多条悬停写重叠摘要（只为前三条生成选项），点击交给父层在指针附近列出供选择（onOverlap）。
// busy 时屏上是读取进行中保留的旧结果：悬停与方向键照常，点击与 Enter/空格不再选中、不再列出重叠消歧。
function Lane({
  row,
  items,
  model,
  mode,
  risks,
  width,
  left,
  viewport,
  printing,
  pick,
  cursorBarKey = null,
  active,
  busy,
  onSelect,
  onBaselineSelect,
  onHover,
  onOverlap,
  onFocusBar,
  onStep,
  reference,
}) {
  const ref = React.useRef(null),
    scale = width / (model.end - model.start),
    baseline = !!row.baseline;
  const [focused, setFocused] = React.useState(false);
  const P = GanttPresentation,
    body = baseline ? P.barBody.candidateBaseline : P.barBody.current;
  const itemKey = (item) =>
    SegmentLaneModel.barKey((baseline ? item.segment : item.task).row_ref, item.segIndex, baseline);
  const selectedIndex = row.items.findIndex((item) => M.picks(pick, item, baseline));
  const cursorIndex = cursorBarKey ? row.items.findIndex((item) => itemKey(item) === cursorBarKey) : selectedIndex;
  const cursorItem = cursorIndex >= 0 ? row.items[cursorIndex] : focused ? items[0] || row.items[0] : null;
  const stepFrom = cursorIndex >= 0 ? cursorIndex : cursorItem ? row.items.indexOf(cursorItem) : -1;
  P.useCanvasPaint(
    ref,
    (ctx, w, h, colors) => {
      const paintScale = (printing ? w : width) / (model.end - model.start);
      let focusBox;
      for (const item of items) {
        const chosen = M.picks(pick, item, baseline);
        const isCursor = !printing && focused && item === cursorItem;
        if (baseline && row.baselinePoint) {
          const x = (item.start - model.start) * paintScale - left;
          PointGanttModel.paint(ctx, x, 15, colors.plan.fill, chosen ? colors.selected : colors.plan.edge, chosen);
          if (isCursor) focusBox = [x - 9, 6, 18, 18];
          continue;
        }
        const geom = P.barGeometry(item.start, item.end, model.start, paintScale, false);
        const x = geom.x - left;
        if (baseline) {
          P.paintBar(ctx, {
            x,
            y: body.y,
            width: geom.width,
            height: body.height,
            fill: 'transparent',
            edge: chosen ? colors.selected : colors.plan.edge,
            lineWidth: chosen ? 2 : 1,
            dashed: true,
            viewport: w,
          });
          if (isCursor) focusBox = [x, body.y, geom.width, body.height];
          continue;
        }
        const external = ArrangementExecutor.isExternal(item.task.source),
          risk = risks.get(item.task.batch_ref);
        const colorsForTask = colors[risk === 'overdue' ? 'critical' : 'primary'];
        const related = active.related.has(item.task.row_ref),
          critical = active.critical.has(item.task.row_ref);
        const source = item.seg || item.task;
        const lines = P.taskLines(
          {
            sequence: M.number(item.task.sequence),
            process: item.task.process_label,
            batch: item.task.batch_label,
            piece: M.pieceLabel(item.task),
            resource: ArrangementExecutor.summary(
              item.task.source,
              item.task.supplier && item.task.supplier.label,
              P.laneResource(mode, (kind) => M.segmentResourceLabel(item.task, source, kind)),
            ),
          },
          mode,
          geom.rawWidth,
        );
        P.paintBar(ctx, {
          x,
          y: body.y,
          width: geom.width,
          height: body.height,
          fill: colorsForTask.fill,
          edge: chosen ? colors.selected : related || critical ? colors.gold : colorsForTask.edge,
          lineWidth: chosen || critical ? 2 : related ? 1.5 : 1,
          dashed: external,
          texture: external ? 'external' : null,
          textureColor: colors.plan.edge,
          textColor: colorsForTask.ink,
          font: colors.font,
          lines,
          viewport: w,
          critical,
          criticalColor: colors.gold,
          muted: !!active.target && !related && !critical,
          onTime: risk === 'on_time',
          retained: WorkbenchTerms.is_retained(item.task),
          statusColor: colors.success.edge,
        });
        if (isCursor) focusBox = [x, body.y, geom.width, body.height];
      }
      if (focusBox) P.paintFocus(ctx, colors.text, ...focusBox);
    },
    P.palette,
    [items, model.start, model.end, mode, risks, width, left, viewport, printing, pick, cursorBarKey, focused, active],
    printing,
  );
  function hits(event) {
    const box = ref.current.getBoundingClientRect();
    if (!row.baselinePoint)
      return P.paintedBarsAt(
        items,
        event.clientX - box.left + left,
        event.clientY - box.top,
        body,
        model.start,
        scale,
        false,
      );
    const item = PointGanttModel.hit(items, event.clientX - box.left, event.clientY - box.top, model, width, left, 15);
    return item ? [item] : [];
  }
  const choose = (item, openDetails = true) => {
    onFocusBar(row.key, itemKey(item));
    if (baseline) onBaselineSelect(item, openDetails);
    else onSelect(item.task, item.segIndex, openDetails);
  };
  const describe = (item, segIndex = item.segIndex) =>
    baseline ? B.title(item, segIndex) : chartTitle(active, item.task, segIndex);
  const option = (item) =>
    baseline
      ? P.pickOption(
          SegmentLaneModel.barKey(item.segment.row_ref, item.segIndex, true),
          item,
          '原安排 · ' +
            item.comparison.batch_label +
            ' · ' +
            M.number(item.comparison.sequence) +
            ' ' +
            item.comparison.process_label,
          item.segment,
        )
      : P.pickOption(
          SegmentLaneModel.barKey(item.task.row_ref, item.segIndex),
          item,
          item.task.batch_label + ' · ' + M.number(item.task.sequence) + ' ' + item.task.process_label,
          item.task,
        );
  const describedSeg = cursorItem
    ? cursorItem.segIndex === null && pick && M.picks(pick, cursorItem, baseline)
      ? pick.segIndex
      : cursorItem.segIndex
    : null;
  // 批次视图整道一条：读屏说明写出投影到这一条上的所选实占段；有键盘游标时写出游标条。
  return (
    <canvas
      ref={ref}
      data-candidate-lane={baseline ? undefined : true}
      data-baseline-lane={baseline ? true : undefined}
      data-candidate-lane-key={row.key}
      data-active-bar={cursorItem ? itemKey(cursorItem) : undefined}
      data-item-count={row.items.length}
      role="button"
      tabIndex={0}
      aria-pressed={cursorItem ? M.picks(pick, cursorItem, baseline) : undefined}
      aria-disabled={busy || undefined}
      aria-label={
        row.label +
        '，' +
        M.laneLabel(row, reference) +
        '，' +
        row.taskCount +
        ' 道安排' +
        (cursorItem ? '\n' + describe(cursorItem, describedSeg) : '')
      }
      style={{ position: 'absolute', left, width: viewport, height: row.height }}
      onMouseDown={() => setFocused(false)}
      onFocus={(e) => setFocused(e.currentTarget.matches(':focus-visible'))}
      onBlur={() => setFocused(false)}
      onMouseMove={(event) => {
        const found = hits(event);
        onHover(
          !found.length
            ? null
            : found.length === 1
              ? {
                  taskRef: baseline ? null : found[0].task.row_ref,
                  text: describe(found[0]),
                  x: event.clientX,
                  y: event.clientY,
                }
              : {
                  taskRef: null,
                  text: P.overlapText(found.length, found.slice(0, 3).map(option)),
                  x: event.clientX,
                  y: event.clientY,
                },
        );
      }}
      onMouseLeave={() => onHover(null)}
      onClick={(event) => {
        if (busy) return;
        const found = hits(event);
        if (found.length === 1) choose(found[0], true);
        else if (found.length > 1)
          onOverlap({
            x: event.clientX,
            y: event.clientY,
            options: found.map(option),
            trigger: event.currentTarget,
            choose: (item) => choose(item, true),
          });
      }}
      onKeyDown={(event) => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          const item = cursorItem || row.items[0];
          if (!busy && item) choose(item, true);
          return;
        }
        setFocused(true);
        onStep(event, row, stepFrom);
      }}
    />
  );
}
function TaskCells({ task: t, planned, busy, onDetails, print }) {
  const Cell = print ? 'td' : 'span';
  const resourceSummary = (() => {
    if (!planned) return null;
    // 外协由这一版冻结的外协供应商承接，本厂设备人员位置写“不适用”（ArrangementExecutor 同一说法）。
    if (ArrangementExecutor.isExternal(t.source)) {
      const supplier = ArrangementExecutor.supplierText(t.supplier && t.supplier.label),
        slot = '设备 / 人员：' + ArrangementExecutor.terms.not_applicable;
      return { primary: supplier, secondary: slot, title: supplier + '\n' + slot };
    }
    if (PointContract.isPoint(t)) {
      return { primary: '零工时工序', secondary: '不占设备/人员', title: '零工时工序\n不占设备/人员' };
    }
    const machine = M.resourceLabel(t, 'machine'),
      operator = M.resourceLabel(t, 'operator');
    return { primary: machine, secondary: operator, title: '设备：' + machine + '\n人员：' + operator };
  })();
  const range = planned ? WorkbenchFormat.rangeParts(t.start, t.end) : null;
  return (
    <>
      <Cell role="cell" title={t.batch_label + '\n' + t.part_label}>
        {t.batch_label}
        <small>{t.part_label}</small>
      </Cell>
      <Cell role="cell" title={M.number(t.sequence) + ' ' + t.process_label + '\n' + M.pieceLabel(t)}>
        {M.pieceLabel(t)}
        <small>
          {M.number(t.sequence)} {t.process_label}
        </small>
      </Cell>
      <Cell role="cell" title={planned ? M.title(t) : t.reason.message}>
        {planned ? (
          <>
            {range.startText}
            <small>{PointContract.isPoint(t) ? '零工时工序 · 不占设备人员' : range.endText}</small>
          </>
        ) : (
          t.reason.message
        )}
      </Cell>
      <Cell role="cell" title={resourceSummary ? resourceSummary.title : ''}>
        {resourceSummary ? (
          <>
            {resourceSummary.primary}
            <small>{resourceSummary.secondary}</small>
          </>
        ) : t.execution_at_generation ? (
          M.executionValue(t.execution_at_generation.execution_state)
        ) : (
          '未记录'
        )}
      </Cell>
      {!print && (
        <Cell role="cell">
          <Button
            icon="search"
            className="mini"
            disabled={busy}
            aria-label={
              '工序详情 ' + t.batch_label + ' ' + M.number(t.sequence) + ' ' + t.process_label + ' ' + M.pieceLabel(t)
            }
            onClick={() => onDetails(t)}
          >
            详情
          </Button>
        </Cell>
      )}
    </>
  );
}
// busy：明细是主读取进行中保留的上一次展示值，列表照常滚动，「详情」保留位置但不可点。
// 打印换成分组表格时滚动区随之卸载；退出打印重新挂载的滚动区回到 top 记着的纵向位置与 scrollLeftRef 记着的横向位置（按新容器可达范围收住），
// 虚拟行窗口按恢复后的实际纵向位置重算，表头随之横移。
function TaskList({ tasks, selected, busy, onDetails, planned, subject }) {
  const printing = WorkbenchControls.usePrintLayout(),
    [top, setTop] = React.useState(0),
    height = 44;
  const first = printing ? 0 : Math.max(0, Math.floor(top / height) - 3),
    end = printing ? tasks.length : Math.min(tasks.length, first + 16);
  const head = React.useRef(null),
    listRef = React.useRef(null),
    scrollLeftRef = React.useRef(0),
    labels = ['批次 / 零件', '工序', planned ? '开始 / 结束' : '状态 / 原因', planned ? '设备 / 人员' : '生成时执行'];
  React.useLayoutEffect(() => {
    if (printing) return;
    const node = listRef.current;
    node.scrollTop = top;
    node.scrollLeft = scrollLeftRef.current;
    head.current.scrollLeft = node.scrollLeft;
    setTop(node.scrollTop);
  }, [printing]);
  if (printing)
    return (
      <>
        <div className="rc-print-tables" data-candidate-task-list data-print-row-count={tasks.length}>
          {Array.from({ length: Math.ceil(tasks.length / 12) }, (_, chunk) => {
            const rows = tasks.slice(chunk * 12, (chunk + 1) * 12);
            return (
              <table
                key={chunk}
                className="rc-print-table rc-print-chunk"
                data-print-chunk={chunk + 1}
                aria-label={subject + (planned ? '任务安排' : '未安排明细') + '，第 ' + (chunk + 1) + ' 组'}
                aria-rowcount={rows.length + 1}
                aria-colcount={4}
              >
                <thead>
                  <tr>
                    {labels.map((label) => (
                      <th key={label}>{label}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {rows.map((t) => (
                    <tr
                      key={t.row_ref || t.operation_ref}
                      data-row-ref={t.row_ref || undefined}
                      data-operation-ref={t.operation_ref}
                      aria-selected={
                        selected &&
                        (t.row_ref ? selected.row_ref === t.row_ref : selected.operation_ref === t.operation_ref)
                      }
                    >
                      <TaskCells task={t} planned={planned} print />
                    </tr>
                  ))}
                </tbody>
              </table>
            );
          })}
        </div>
        {!tasks.length && <EmptyState title="当前范围没有匹配记录" />}
      </>
    );
  return (
    <>
      <div
        className="rc-virtual-table"
        role="table"
        aria-label={subject + (planned ? '任务安排' : '未安排明细')}
        aria-rowcount={tasks.length + 1}
        aria-colcount={5}
        aria-busy={busy || undefined}
      >
        <div className="rc-list-head" ref={head} role="rowgroup">
          <div className="rc-list-row rc-muted" role="row" aria-rowindex={1}>
            {labels.concat('详情').map((label) => (
              <span role="columnheader" key={label}>
                {label}
              </span>
            ))}
          </div>
        </div>
        <div
          ref={listRef}
          className="rc-list"
          data-candidate-task-list
          role="rowgroup"
          tabIndex={0}
          aria-label={subject + (planned ? '任务安排滚动区' : '未安排明细滚动区')}
          onScroll={(e) => {
            const node = e.currentTarget;
            setTop(node.scrollTop);
            scrollLeftRef.current = node.scrollLeft;
            head.current.scrollLeft = node.scrollLeft;
          }}
        >
          <div role="presentation" style={{ height: tasks.length * height, position: 'relative', minWidth: 720 }}>
            {tasks.slice(first, end).map((t, i) => (
              <div
                key={t.row_ref || t.operation_ref}
                className="rc-list-row"
                data-row-ref={t.row_ref || undefined}
                data-operation-ref={t.operation_ref}
                role="row"
                aria-rowindex={first + i + 2}
                aria-selected={
                  selected && (t.row_ref ? selected.row_ref === t.row_ref : selected.operation_ref === t.operation_ref)
                }
                style={{ position: 'absolute', top: (first + i) * height, left: 0, right: 0 }}
              >
                <TaskCells task={t} planned={planned} busy={busy} onDetails={onDetails} />
              </div>
            ))}
          </div>
        </div>
      </div>
      {!tasks.length && <EmptyState title="当前范围没有匹配记录" />}
    </>
  );
}
// selected / selectedSegment：所选候选安排与其实占段序号（null 表示整道工序），canCompare / changedOps / baseline / changedOnly / baselineSelected 与互斥选中由父层单一持有。
// subject：读屏名称与缩放提示里称呼这份安排的词（正式计划 / 候选），由工作区的 rangeSide.subject 传入，甘特与 TaskList 同源。
// busy：工作区主读取尚未交回当前结果，画板是同一候选换范围读取进行中保留的上一次结果。按旧行身份新选中的入口一律锁住：
// 泳道点击与 Enter/空格（含原安排条、零工时点，点击也不再列出重叠消歧）、原安排对照选择、搜索框 Enter 与上一 / 下一匹配；
// 缩放、滚动、维度切换、折叠与搜索输入照常。发起主读取的入口都先清掉选中，读取期间没有选中可定位，「定位」与 L 键随之不可用。
function RunCandidateGantt({
  data,
  prepared: facts,
  busy,
  canCompare,
  changedOps,
  baseline,
  changedOnly,
  onChangedOnlyChange,
  query,
  onQuery,
  selected,
  selectedSegment,
  baselineSelected,
  locateRequest,
  onConsumeLocate,
  onLocateCandidate,
  scrollRestored,
  onConsumeCrossPageLocate,
  onSelect,
  onBaselineSelect,
  resourceFocus,
  toolbarActions,
  subject,
  expanded,
  onToggleExpanded,
}) {
  const [mode, setMode] = React.useState(resourceFocus && resourceFocus.kind === 'operator' ? 'operator' : 'machine'),
    [zoom, setZoom] = React.useState(1),
    [viewport, setViewport] = React.useState(600);
  const [scroll, setScroll] = React.useState({ left: 0, top: 0 }),
    [hover, setHover] = React.useState(null),
    host = React.useRef(null),
    owner = React.useRef(null);
  const hasQuery = Boolean(query.trim());
  const [collapsed, setCollapsed] = React.useState(() => (hasQuery && mode !== 'batch' ? { external: false } : {}));
  // overlap 是点在重叠处展开的消歧列表（pick 已是选中解析的名字），带着打开它的泳道的选中动作 choose。
  const [overlap, setOverlap] = React.useState(null);
  const [cursor, setCursor] = React.useState(null);
  const [chainEnabled, setChainEnabled] = React.useState(false);
  const [viewportHeight, setViewportHeight] = React.useState(310);
  const [localLocate, setLocalLocate] = React.useState(null);
  const search = React.useRef(null),
    focusTarget = React.useRef(null),
    pendingCenter = React.useRef(null),
    localLocateSeqRef = React.useRef(0),
    viewportMeta = React.useRef(null),
    prevHasQueryRef = React.useRef(hasQuery);
  const printing = WorkbenchControls.usePrintLayout();
  const printState = React.useRef(false),
    savedScroll = React.useRef(null),
    restoreScroll = React.useRef(null);
  if (printing && !printState.current) savedScroll.current = scroll;
  if (!printing && printState.current) restoreScroll.current = savedScroll.current;
  printState.current = printing;
  const result = baseline.result;
  const operationRefs = changedOnly ? changedOps : null;
  const candidateGroups = React.useMemo(
    () => M.groupPrepared(facts, mode, resourceFocus),
    [facts, mode, resourceFocus && resourceFocus.ref, resourceFocus && resourceFocus.kind],
  );
  const candidate = React.useMemo(
    () => M.selectPrepared(candidateGroups, query, operationRefs),
    [candidateGroups, query, operationRefs],
  );
  const baselineFacts = React.useMemo(
    () => B.prepare(baseline.retainedResult && baseline.retainedResult.data),
    [baseline.retainedResult],
  );
  const baselineGroups = React.useMemo(
    () => B.groupPrepared(baselineFacts, mode, resourceFocus, facts.range),
    [baselineFacts, mode, resourceFocus && resourceFocus.ref, resourceFocus && resourceFocus.kind, facts.range],
  );
  const prepared = React.useMemo(
    () => B.selectPrepared(candidate, baselineGroups, query, operationRefs, !!result),
    [candidate, baselineGroups, query, operationRefs, !!result],
  );
  const chosen =
    !selected &&
    baseline.enabled &&
    result &&
    baselineSelected &&
    prepared.comparisonRefs.has(baselineSelected.comparison.operation_ref)
      ? baselineSelected
      : null;
  React.useEffect(() => {
    const wasActive = prevHasQueryRef.current;
    prevHasQueryRef.current = hasQuery;
    if (!wasActive && hasQuery && mode !== 'batch') {
      setCollapsed((prev) => (prev.external === false ? prev : { ...prev, external: false }));
    }
  }, [hasQuery]);
  // Draw the complete print range once; CSS maps this normalized axis onto the paper width.
  const labelWidth = 156,
    width = printing ? 640 : Math.max(1, viewport) * zoom;
  const model = React.useMemo(
    () => B.layoutPrepared(prepared, width, { collapsed, printing }),
    [prepared, width, collapsed, printing],
  );
  const risks = React.useMemo(() => new Map(data.delivery_risks.items.map((row) => [row.batch_ref, row.risk])), [data]);
  const hasActualDelivery = WorkbenchTerms.has_actual_delivery(data.delivery_risks.summary);
  const graph = facts.graph;
  // 选中只解析这一次：父层传入候选选中时当帧令原安排选中不生效，否则是原安排叠层。高亮、键盘、定位、L 键与读屏都读它。
  // pick 只随选中本身变化，同一条内悬停（setHover）不换引用，各泳道画布不因此重绘。
  const pick = React.useMemo(
    () =>
      chosen
        ? { baseline: true, owner: chosen.comparison.operation_ref, segIndex: chosen.segIndex }
        : selected && selected.row_ref !== null
          ? { baseline: false, owner: selected.row_ref, segIndex: selectedSegment }
          : null,
    [chosen, selected, selectedSegment],
  );
  const targetBarKey = chosen
    ? chosen.segment && SegmentLaneModel.barKey(chosen.segment.row_ref, chosen.segIndex, true)
    : pick
      ? SegmentLaneModel.barKey(pick.owner, pick.segIndex)
      : null;
  const target = targetBarKey ? model.barLocations.get(targetBarKey) : null;
  // 原安排选中可定位：它有甘特条，或落在折叠组里（布局模型按同一条身份记下了所在的组：model.collapsedBarGroups）；
  // 候选选中只看日期窗内有没有它的甘特条，被筛选或折叠藏起时定位会按需放宽、展开。
  const canLocate = chosen
    ? Boolean(target) || model.collapsedBarGroups.has(targetBarKey)
    : Boolean(pick && M.hasWindowBar(facts, selected, selectedSegment, mode));
  const targetRef = (hover && hover.taskRef) || (selected && selected.row_ref) || null;
  const active = React.useMemo(
    () => GanttGraph.selection(graph, { enabled: chainEnabled, targetRef }),
    [graph, chainEnabled, targetRef],
  );
  const graphLocations = React.useMemo(() => GanttGraph.locations(model, { candidate: true }), [model]);
  const locationIndex = React.useMemo(() => GanttGraph.locationIndex(graphLocations), [graphLocations]);
  function selectBaseline(item, openDetails = true) {
    setHover(null);
    onBaselineSelect(item || null, openDetails);
  }
  function chooseComparisonBaseline(item) {
    setHover(null);
    onBaselineSelect(item || null, Boolean(item), { locate: Boolean(item) });
  }
  function selectCandidate(task, segIndex, openDetails = true) {
    setHover(null);
    onSelect(task, segIndex, openDetails);
  }
  function moveFocusTo(row, item) {
    const barKey = SegmentLaneModel.barKey(
      (row.baseline ? item.segment : item.task).row_ref,
      item.segIndex,
      !!row.baseline,
    );
    focusTarget.current = { rowKey: row.key, barKey };
    setCursor({ rowKey: row.key, barKey });
    const node = owner.current;
    if (!node || printing) return;
    const span = model.end - model.start;
    if (row.top < node.scrollTop || row.top + row.height > node.scrollTop + viewportHeight) node.scrollTop = row.top;
    const x = ((item.start - model.start) / span) * width;
    const hidden =
      row.point || row.baselinePoint
        ? x + 12 < node.scrollLeft || x - 12 >= node.scrollLeft + viewport
        : !GanttPresentation.isBarPaintedInViewport(
            item.start,
            item.end,
            node.scrollLeft,
            node.scrollLeft + viewport,
            model.start,
            width / span,
          );
    if (hidden) {
      node.scrollLeft = GanttViewport.scrollLeftForInterval({
        itemStart: item.start,
        itemEnd: item.end,
        viewport,
        trackWidth: width,
        start: model.start,
        end: model.end,
      });
    }
    syncScroll(node);
  }
  // 零工时点与画布泳道共用方向键与 Home/End 移动键盘焦点与游标（不自动改变选中或展开抽屉）。
  function stepRow(event, row, index) {
    const next = GanttPresentation.stepIndex(event.key, index, row.items.length);
    if (next !== undefined) {
      event.preventDefault();
      setHover(null);
      moveFocusTo(row, row.items[next]);
      return;
    }
    if (event.key === 'ArrowUp' || event.key === 'ArrowDown') {
      const rowIndex = model.rows.indexOf(row);
      const nextRow = GanttPresentation.adjacentRow(
        model.rows,
        rowIndex,
        event.key === 'ArrowDown' ? 1 : -1,
        (r) => !r.collapsedGroup && r.items.length > 0,
      );
      if (!nextRow) return;
      event.preventDefault();
      const currentItem = row.items[Math.max(0, index)];
      const center = currentItem ? (currentItem.start + currentItem.end) / 2 : model.start;
      setHover(null);
      moveFocusTo(nextRow, GanttPresentation.nearestByTime(nextRow.items, center));
    }
  }
  const prevSelectedRef = React.useRef(selected);
  const activeCursor =
    selected && prevSelectedRef.current !== selected && cursor && cursor.barKey.startsWith('baseline:') ? null : cursor;
  React.useEffect(() => {
    prevSelectedRef.current = selected;
    if (selected) {
      setCursor((prev) => (prev && prev.barKey.startsWith('baseline:') ? null : prev));
    }
  }, [selected]);
  React.useEffect(() => {
    setHover(null);
    if (expanded) owner.current.focus();
  }, [expanded]);
  React.useLayoutEffect(() => {
    const measure = () => {
      if (printState.current || window.matchMedia('print').matches) return;
      const nextViewport = GanttViewport.trackViewport(owner.current.clientWidth, labelWidth, 1);
      const prev = viewportMeta.current;
      if (prev && prev.viewport !== nextViewport && prev.zoom > 1 && pendingCenter.current === null) {
        pendingCenter.current = GanttViewport.centerTimeAt({
          scrollLeft: owner.current.scrollLeft,
          viewport: prev.viewport,
          trackWidth: prev.width,
          start: prev.start,
          end: prev.end,
        });
      }
      setViewport(nextViewport);
      setViewportHeight(owner.current.clientHeight);
    };
    const observe = new ResizeObserver(measure);
    observe.observe(host.current);
    observe.observe(owner.current);
    return () => observe.disconnect();
  }, []);
  React.useLayoutEffect(() => {
    if (printing || !restoreScroll.current) return;
    const position = restoreScroll.current;
    const restore = () => {
      owner.current.scrollLeft = position.left;
      owner.current.scrollTop = position.top;
      setScroll(position);
    };
    restore();
    restoreScroll.current = null;
    const frame = requestAnimationFrame(restore);
    return () => cancelAnimationFrame(frame);
  }, [printing]);
  const syncScroll = (node) =>
    setScroll((current) =>
      current.left === node.scrollLeft && current.top === node.scrollTop
        ? current
        : { left: node.scrollLeft, top: node.scrollTop },
    );
  // 换维度、搜索、只看变化或读取范围（日期窗、批次）时画板归位；同一候选同一范围的原地重读（刷新）保留当前滚动位置。换候选时工作区按 candidate_ref 换 key 重新挂载。
  // changedOnly 只随用户勾选变化：父层在原地刷新期间保留完整依据的展示值（可比较状态与变化集合不翻转），这里不再为刷新补偿。
  React.useLayoutEffect(() => {
    if (owner.current) {
      owner.current.scrollTop = 0;
      owner.current.scrollLeft = 0;
    }
    pendingCenter.current = null;
    setScroll({ left: 0, top: 0 });
  }, [mode, query, data.time_scope.range_start, data.time_scope.range_end, data.batch_ref, changedOnly]);
  // 悬停、重叠消歧与键盘游标指向这一份读取结果里的条，换结果就收起。
  React.useLayoutEffect(() => {
    setHover(null);
    setOverlap(null);
    setCursor(null);
  }, [mode, query, data, changedOnly]);
  React.useLayoutEffect(() => {
    if (printing) return;
    const node = owner.current;
    const prev = viewportMeta.current;
    if (
      pendingCenter.current === null &&
      node &&
      prev &&
      prev.zoom > 1 &&
      (prev.start !== model.start || prev.end !== model.end)
    ) {
      pendingCenter.current = GanttViewport.centerTimeAt({
        scrollLeft: node.scrollLeft,
        viewport: prev.viewport,
        trackWidth: prev.width,
        start: prev.start,
        end: prev.end,
      });
    }
    if (pendingCenter.current !== null && node) {
      node.scrollLeft = GanttViewport.scrollLeftForCenterTime({
        centerTime: pendingCenter.current,
        viewport,
        trackWidth: width,
        start: model.start,
        end: model.end,
      });
      pendingCenter.current = null;
      syncScroll(node);
    }
    viewportMeta.current = { viewport, width, zoom, start: model.start, end: model.end };
  }, [width, viewport, model.start, model.end, zoom, printing]);
  // 按资源收窄（resourceFocus）时把画板切到对应资源轴并滚到该资源行，每次新资源焦点只消费一次：滚到过之后原地刷新、取消选中不再拉回。
  // 页内再次点击同一资源或切换设备/人员焦点时，父层传入新的 resourceFocus 对象，同步切轴并重置已消费标记。
  // 已带选中工序时由选中滚入负责，资源行定位直接记为已消费；资源行还不在画板里（如按批次查看）时等它出现再消费。
  const consumedFocus = React.useRef(null);
  const prevResourceFocus = React.useRef(resourceFocus);
  const focusAxisMode = resourceFocus ? (resourceFocus.kind === 'operator' ? 'operator' : 'machine') : null;
  const focusModeSwitchPending = Boolean(
    focusAxisMode && prevResourceFocus.current !== resourceFocus && mode !== focusAxisMode,
  );
  React.useLayoutEffect(() => {
    if (prevResourceFocus.current === resourceFocus) return;
    prevResourceFocus.current = resourceFocus;
    if (!resourceFocus) return;
    consumedFocus.current = null;
    if (mode !== focusAxisMode) setMode(focusAxisMode);
  }, [resourceFocus]);
  React.useLayoutEffect(() => {
    if (!resourceFocus || focusModeSwitchPending || consumedFocus.current === resourceFocus.ref || printing) return;
    if (selected || chosen) {
      consumedFocus.current = resourceFocus.ref;
      return;
    }
    const row = model.rows.find((item) => item.id === resourceFocus.ref),
      node = owner.current;
    if (row && node) {
      node.scrollTop = GanttViewport.scrollTopForRow({ rowTop: row.top, viewportHeight: node.clientHeight });
      syncScroll(node);
      consumedFocus.current = resourceFocus.ref;
    }
  }, [resourceFocus, model, selected, chosen, printing]);
  // 选中的条在视口外时滚到它（含缩放后横向在视口右侧的实占段）；条已在视口内时保持当前滚动。
  // 有显式定位待执行或跨页恢复尚未完成时让位，绝不提前改写画板滚动坐标。
  React.useLayoutEffect(() => {
    const node = owner.current;
    if (
      !node ||
      !target ||
      printing ||
      restoreScroll.current ||
      locateRequest ||
      localLocate ||
      scrollRestored === false
    )
      return;
    const row = model.rows[target.row],
      span = model.end - model.start;
    if (target.top < node.scrollTop || target.top + row.height > node.scrollTop + viewportHeight)
      node.scrollTop = target.top;
    const x = ((target.item.start - model.start) / span) * width;
    // 与画布绘条同一可见口径：区间条按实际绘制像素区间，零时长点按 ±12px 命中半径。
    const hidden =
      row.point || row.baselinePoint
        ? x + 12 < node.scrollLeft || x - 12 >= node.scrollLeft + viewport
        : !GanttPresentation.isBarPaintedInViewport(
            target.item.start,
            target.item.end,
            node.scrollLeft,
            node.scrollLeft + viewport,
            model.start,
            width / span,
          );
    if (hidden)
      node.scrollLeft = GanttViewport.scrollLeftForInterval({
        itemStart: target.item.start,
        itemEnd: target.item.end,
        viewport,
        trackWidth: width,
        start: model.start,
        end: model.end,
      });
    syncScroll(node);
  }, [target, model, width, viewport, viewportHeight, printing, scrollRestored]);
  function changeZoom(next) {
    const node = owner.current;
    pendingCenter.current = GanttViewport.centerTimeAt({
      scrollLeft: node ? node.scrollLeft : scroll.left,
      viewport,
      trackWidth: width,
      start: model.start,
      end: model.end,
    });
    setZoom(Math.max(1, Math.min(ZOOM_MAX, next)));
  }
  function pan(left) {
    const node = owner.current;
    if (node) {
      node.scrollLeft = Math.max(0, Math.min(width - viewport, left));
      syncScroll(node);
    }
  }
  function fit() {
    pendingCenter.current = null;
    setZoom(1);
    pan(0);
  }
  function scrollToLocation(loc, revealPage) {
    const node = owner.current;
    if (!node || !loc) return;
    node.scrollTop = GanttViewport.scrollTopForRow({ rowTop: loc.top, viewportHeight: node.clientHeight });
    pan(
      GanttViewport.scrollLeftForInterval({
        itemStart: loc.item.start,
        itemEnd: loc.item.end,
        viewport,
        trackWidth: width,
        start: model.start,
        end: model.end,
      }),
    );
    if (revealPage && !printing) GanttViewport.revealBoardInPage(node);
  }
  function revealOrScroll(rowRef, isBaseline, segIndex, revealPage) {
    if (!rowRef) return 'absent';
    const key = SegmentLaneModel.barKey(rowRef, segIndex, isBaseline);
    const loc = model.barLocations.get(key);
    if (loc) {
      scrollToLocation(loc, revealPage);
      return 'scrolled';
    }
    const groupId = model.collapsedBarGroups.get(key);
    if (groupId) {
      setCollapsed((prev) => (prev[groupId] === false ? prev : { ...prev, [groupId]: false }));
      return 'expanding';
    }
    return 'absent';
  }
  function locate(task) {
    if (task) {
      localLocateSeqRef.current += 1;
      setLocalLocate({
        side: 'candidate',
        rowRef: task.row_ref,
        segIndex: null,
        revealPage: true,
        crossPage: false,
        seq: localLocateSeqRef.current,
      });
      return;
    }
    if (chosen) {
      const rowRef = chosen.segment && chosen.segment.row_ref;
      if (!rowRef) return;
      localLocateSeqRef.current += 1;
      setLocalLocate({
        side: 'baseline',
        rowRef,
        segIndex: chosen.segIndex,
        revealPage: true,
        crossPage: false,
        seq: localLocateSeqRef.current,
      });
      return;
    }
    if (!canLocate) return;
    onLocateCandidate(pick.owner, pick.segIndex);
  }
  React.useLayoutEffect(() => {
    const req = locateRequest || localLocate;
    if (!req || printing || focusModeSwitchPending) return;
    const isExternal = Boolean(locateRequest);
    if (isExternal && localLocate) setLocalLocate(null);
    if (req.crossPage && !scrollRestored) return;
    const outcome = revealOrScroll(req.rowRef, req.side === 'baseline', req.segIndex, req.revealPage);
    if (outcome !== 'expanding') {
      if (isExternal) {
        onConsumeLocate(req.seq);
        if (req.crossPage) onConsumeCrossPageLocate();
      } else {
        setLocalLocate((prev) => (prev && prev.seq === req.seq ? null : prev));
      }
    }
  }, [locateRequest, localLocate, model, width, viewport, printing, scrollRestored]);
  const currentIndex =
    selected && candidate.taskOrder.has(selected.row_ref) ? candidate.taskOrder.get(selected.row_ref) : -1;
  function move(direction) {
    const index = currentIndex;
    const task = model.tasks[Math.max(0, Math.min(model.tasks.length - 1, index < 0 ? 0 : index + direction))];
    if (task) {
      const key = SegmentLaneModel.barKey(task.row_ref, null);
      const loc = model.barLocations.get(key);
      setCursor(loc ? { rowKey: model.rows[loc.row].key, barKey: key } : null);
      selectCandidate(task, null, false);
      locate(task);
    }
  }
  function zoomKeys(event) {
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
    if (event.key.toLowerCase() === 'l') {
      event.preventDefault();
      locate();
    }
    const action = timelineZoomKey(event);
    if (!action) return;
    event.preventDefault();
    if (action === 'fit') fit();
    else changeZoom(timelineZoomStep(zoom, action === 'in' ? 1 : -1, ZOOM_MAX));
  }
  const renderLeft = printing ? 0 : scroll.left,
    renderViewport = printing ? width : viewport;
  const geometry = React.useMemo(
    () =>
      GanttGraph.paths(
        active,
        model,
        width,
        {
          left: renderLeft,
          top: printing ? 0 : scroll.top,
          width: renderViewport,
          height: printing ? model.height : viewportHeight,
        },
        { locationIndex },
      ),
    [active, model, width, renderLeft, renderViewport, scroll.top, viewportHeight, printing, locationIndex],
  );
  // 打印态按泳道纵向区间一次性二分分桶连线路径，避免每泳道重复全量扫描 geometry.paths。
  const printRowPaths = React.useMemo(() => {
    if (!printing || !model.rows.length) return null;
    const buckets = GanttGraphLayer.bucketPaths(
      geometry.paths,
      model.rows.map((row) => ({ top: row.top, bottom: row.top + row.height })),
    );
    return new Map(model.rows.map((row, index) => [row.key, buckets[index]]));
  }, [printing, model, geometry]);
  const visible = React.useMemo(() => {
    const rows = printing ? model.rows : M.visibleRows(model.rows, scroll.top - 56, scroll.top + viewportHeight + 56);
    const scale = width / (model.end - model.start),
      start = model.start + renderLeft / scale,
      end = model.start + (renderLeft + renderViewport) / scale;
    return rows.map((row) => ({
      row,
      items:
        row.point || row.baselinePoint
          ? PointGanttModel.visible(row.items, start, end, scale)
          : GanttPresentation.visiblePaintedItems(
              row.items,
              renderLeft,
              renderLeft + renderViewport,
              model.start,
              scale,
            ),
    }));
  }, [model, printing, scroll.top, viewportHeight, width, renderLeft, renderViewport]);
  const axis = React.useMemo(
    () =>
      GanttPresentation.axis({ start: model.start, end: model.end, width, left: renderLeft, viewport: renderViewport }),
    [model.start, model.end, width, renderLeft, renderViewport],
  );
  // 键盘移动焦点后同步到真实 DOM 标记或目标泳道画布。
  React.useLayoutEffect(() => {
    const target = focusTarget.current;
    if (!target || !owner.current) return;
    const shown = visible.find((entry) => entry.row.key === target.rowKey);
    if (!shown) return;
    const selector = shown.row.point
      ? '[data-candidate-point-bar="' + target.barKey + '"]'
      : '[data-candidate-lane-key="' + target.rowKey + '"]';
    const node = owner.current.querySelector(selector);
    if (node) {
      focusTarget.current = null;
      node.focus({ preventScroll: true });
    }
  }, [cursor, visible, scroll]);
  return (
    <section ref={host} className="rc-gantt" aria-label={subject + '甘特图'} onKeyDown={zoomKeys}>
      <div className="rc-gantt-toolbar">
        <PlanSegmentUI
          value={mode}
          options={Object.entries(M.kindLabels)}
          onChange={setMode}
          label={subject + '甘特维度'}
        />
        {canCompare && (
          <>
            <BC.Toggle state={baseline} />
            <label className="rb-toggle" title="只显示和原安排相比，时间或资源有变化的工序">
              <input
                type="checkbox"
                aria-label="只看有变化的工序"
                checked={changedOnly}
                onChange={(event) => {
                  setHover(null);
                  onChangedOnlyChange(event.target.checked);
                }}
              />
              只看有变化的工序
            </label>
          </>
        )}
        <label className="search plan-search">
          <span className="ic">
            <ResourceControls.Icon name="search" />
          </span>
          <input
            ref={search}
            type="search"
            aria-label={'搜索' + subject + '工序'}
            placeholder="批次、工序、资源、外协供应商"
            maxLength={SEARCH_MAX_LENGTH}
            value={query}
            onChange={(event) => onQuery(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === 'Enter') {
                event.preventDefault();
                if (!busy) move(event.shiftKey ? -1 : 1);
              }
              if (event.key === 'Escape') onQuery('');
            }}
          />
        </label>
        <div className="rc-tools">
          <TimelineZoom zoom={zoom} max={ZOOM_MAX} scope={subject} onZoom={changeZoom} onFit={fit} />
          <Button
            icon="search"
            aria-label={'定位选中' + subject + '任务'}
            title="定位选中任务 (L)"
            disabled={!canLocate}
            onClick={() => locate()}
          />
          <Button
            icon={expanded ? 'x' : 'chart-gantt'}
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
      {!data.reference && baseline.enabled && <BC.Source workspace={data} />}
      <BC.Panel
        state={baseline}
        rows={model.comparisons}
        chosen={chosen}
        onChoose={chooseComparisonBaseline}
        workspace={data}
        printing={printing}
        disabled={busy}
      />
      <GanttGraphLayer.Controls
        graph={data.gantt_graph}
        enabled={chainEnabled}
        onChange={setChainEnabled}
        active={active}
        geometry={geometry}
        onClear={() => {
          setHover(null);
          onSelect(null, null);
        }}
      />
      <div className="rc-axis-row">
        <div className="rc-axis-corner">
          {M.kindLabels[mode]} / 工序<small>{model.groupCount} 组</small>
        </div>
        <div className="rc-axis">
          <GanttPresentationUI.Axis axis={axis} width={width} offset={renderLeft} printing={printing} />
        </div>
      </div>
      <div
        ref={owner}
        className="rc-scroll"
        data-candidate-gantt-scroll
        role="region"
        aria-label={subject + '时间安排'}
        tabIndex={0}
        onScroll={(e) => {
          if (!printState.current && !window.matchMedia('print').matches)
            setScroll({ left: e.currentTarget.scrollLeft, top: e.currentTarget.scrollTop });
          setHover(null);
          setOverlap(null);
        }}
      >
        <div style={{ position: 'relative', width: width + labelWidth, height: Math.max(120, model.height) }}>
          {visible.map(({ row, items }) =>
            row.collapsedGroup ? (
              <div
                key={row.key}
                className="rc-lane rc-lane-collapsed"
                data-gantt-row-kind="collapsed"
                data-gantt-group={row.id}
                style={{ top: row.top, height: row.height }}
              >
                <div className="rc-lane-label" style={{ height: row.height - 1, paddingTop: 6 }}>
                  <Button
                    className="linkbtn rc-group-toggle"
                    icon="chevron-right"
                    aria-expanded={false}
                    onClick={() => setCollapsed((prev) => ({ ...prev, [row.id]: false }))}
                  >
                    {row.label}
                  </Button>
                </div>
                <div
                  className="rc-bar-space rc-collapsed-summary"
                  style={{ width, height: row.height }}
                  onClick={() => setCollapsed((prev) => ({ ...prev, [row.id]: false }))}
                >
                  <span className="rc-muted">外协汇总（{row.taskCount} 道工序） · 点击展开</span>
                </div>
              </div>
            ) : (
              <div
                key={row.key}
                className="rc-lane"
                data-candidate-track={row.baseline ? undefined : row.key}
                data-baseline-track={row.baseline ? row.key : undefined}
                data-gantt-row-kind={
                  row.baseline ? 'original' : row.point ? 'point' : row.normalLaneCount > 1 ? 'overlap' : 'current'
                }
                data-gantt-subrow={row.lane + 1}
                style={{ top: row.top, height: row.height }}
              >
                <div
                  className="rc-lane-label"
                  style={{ height: row.height - 1, paddingTop: row.baseline ? 5 : 7 }}
                  title={row.label + ' · ' + M.laneLabel(row, data.reference)}
                >
                  <strong>
                    {row.collapsibleGroup && (
                      <Button
                        className="mini rc-group-toggle"
                        icon="chevron-down"
                        aria-label={'折叠 ' + row.label}
                        aria-expanded={true}
                        onClick={() => setCollapsed((prev) => ({ ...prev, [row.id]: true }))}
                      />
                    )}
                    {row.label}
                  </strong>
                  {row.baseline ? (
                    <span className="rc-lane-kind"> · {M.laneLabel(row, data.reference)}</span>
                  ) : (
                    <small>
                      <span className="rc-lane-kind">{M.laneLabel(row, data.reference)}</span> · {row.taskCount} 道
                    </small>
                  )}
                </div>
                <div className="rc-bar-space" style={{ width, height: row.height, overflow: 'hidden' }}>
                  {React.createElement(row.point ? PointLane : Lane, {
                    row,
                    items,
                    model,
                    mode,
                    risks,
                    width,
                    left: renderLeft,
                    viewport: renderViewport,
                    printing,
                    pick,
                    cursorBarKey: activeCursor && activeCursor.rowKey === row.key ? activeCursor.barKey : null,
                    active,
                    busy,
                    reference: data.reference,
                    onSelect: selectCandidate,
                    onBaselineSelect: selectBaseline,
                    onHover: setHover,
                    onFocusBar: (rowKey, barKey) => setCursor({ rowKey, barKey }),
                    onStep: stepRow,
                    onOverlap: (value) => {
                      setHover(null);
                      setOverlap(value);
                    },
                  })}
                </div>
                {printing && (
                  <GanttGraphLayer.Lines
                    geometry={geometry}
                    paths={printRowPaths.get(row.key)}
                    width={width}
                    height={row.height}
                    labelWidth={labelWidth}
                    rowTop={row.top}
                  />
                )}
              </div>
            ),
          )}
          {!printing && (
            <GanttGraphLayer.Lines geometry={geometry} width={width} height={model.height} labelWidth={labelWidth} />
          )}
          {!model.rows.length && (
            <div className="rc-empty">
              {changedOnly ? '当前范围没有匹配的变更安排。' : '当前范围没有可绘制的安排。'}
            </div>
          )}
        </div>
      </div>
      {zoom > 1 && (
        <input
          type="range"
          aria-label={subject + '时间轴水平位置'}
          style={{ width: '100%' }}
          min="0"
          max={Math.max(0, width - viewport)}
          step="any"
          value={Math.min(scroll.left, Math.max(0, width - viewport))}
          onChange={(e) => pan(Number(e.target.value))}
        />
      )}
      <div className="rc-legend rc-muted">
        <span>
          <i />
          安排
        </span>
        <span>
          <i className="rc-risk" />
          {hasActualDelivery ? '超期（含实绩）' : '预计超期'}
        </span>
        <span>
          <i className="rc-on-time" />
          {hasActualDelivery ? '按期（含实绩）' : '预计按期'}
        </span>
        <span>
          <i className="rc-fixed" />
          保留原安排
        </span>
        <span>
          <i className="rc-external" />
          外协工序
        </span>
        <span>◇ 零工时工序独立行，不占资源</span>
        <span className="rc-tools">
          <Button
            icon="chevron-left"
            aria-label={'上一匹配' + subject + '任务'}
            disabled={busy || currentIndex <= 0}
            onClick={() => move(-1)}
          />
          {currentIndex >= 0 && <span>第 {currentIndex + 1} 道匹配</span>}
          <Button
            icon="chevron-right"
            aria-label={'下一匹配' + subject + '任务'}
            disabled={busy || !model.tasks.length || currentIndex >= model.tasks.length - 1}
            onClick={() => move(1)}
          />
        </span>
      </div>
      {PointContract.isPoint(selected) &&
        (() => {
          const pointRange = WorkbenchFormat.rangeParts(selected.start, selected.end);
          return (
            <dl className="rc-meta" data-candidate-point-facts>
              <div>
                <dt>安排类型</dt>
                <dd>零工时工序</dd>
              </div>
              <div>
                <dt>发生时间</dt>
                <dd title={pointRange.title}>{pointRange.startText}</dd>
              </div>
              <div>
                <dt>本工序占用</dt>
                <dd>0 小时 · 不占设备人员</dd>
              </div>
            </dl>
          );
        })()}
      {hover && (
        <div
          role="tooltip"
          className="rc-tooltip"
          style={{
            left: Math.max(8, Math.min(innerWidth - 358, hover.x + 12)),
            top: Math.max(8, Math.min(innerHeight - 238, hover.y + 14)),
          }}
        >
          {hover.text}
        </div>
      )}
      {overlap && (
        <GanttPresentationUI.PickList pick={overlap} onClose={() => setOverlap(null)} onChoose={overlap.choose} />
      )}
    </section>
  );
}
RunCandidateGantt.TaskList = TaskList;
export { RunCandidateGantt };
export default RunCandidateGantt;
