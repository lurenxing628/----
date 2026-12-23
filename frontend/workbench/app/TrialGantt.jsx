import React from './shared/runtime/react.js';
import U from './TrialControls.jsx';
import { TimelineZoom, timelineZoomKey, timelineZoomStep } from './ResourceControls.jsx';
import WorkbenchControls from './WorkbenchControls.jsx';
import { instant as wall } from './PointGanttModel.js';
import PointContract from './PointContract.js';
import SegmentLaneModel from './SegmentLaneModel.js';
import GanttViewport from './GanttViewport.js';
import C from './TrialContract.js';
import TrialViewState from './TrialViewState.js';
import GanttPresentationUI from './GanttPresentationUI.jsx';
import GanttPresentation from './GanttPresentation.js';
import PointGantt from './PointGantt.jsx';
import { SEARCH_MAX_LENGTH } from './shared/contract/kit.js';
import ArrangementExecutor from './ArrangementExecutor.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import PlanGanttModel from './PlanGanttModel.js';

// Axis numbers encode factory-local wall-clock fields; UTC extraction must not shift them to the browser timezone.
const ZOOM_MAX = 128;
const PAGE_SIZE = 30;
const pieceLabel = (t) => (t.piece_id === null ? '共同工序' : '分件 ' + t.piece_id);
const taskLabel = (t) => t.batch_id + ' · ' + t.sequence + ' ' + t.process_label + ' · ' + pieceLabel(t);
// 悬浮提示里“这一侧由谁执行”一行：外协写这一侧冻结的外协供应商（原侧 task.original.supplier_label、当前侧 task.supplier_label），
// 自制写这一侧自己记下的设备 / 人员名称。纸面没有悬浮提示，条面文字又随条宽省略，打印时工序标签按行角色写出这一行：
// 带当前侧条的行写当前侧执行主体，带原安排条的行另起一行写原侧执行主体。
const executorLine = (t, original) => {
  const side = original ? t.original : t;
  return ArrangementExecutor.summary(
    t.source,
    side.supplier_label,
    C.resourceLabel(side.machine_ref, side.machine_label) +
      ' / ' +
      C.resourceLabel(side.operator_ref, side.operator_label),
  );
};
// 资源名：甘特泳道、试调搜索与按资源统计的表按资源编号分组，读这一份。资源目录（草稿取现场、方案取保存时的资源表）写“编号 · 名称”；
// 目录里已经没有的资源（建稿后从现场删除或同号重建的那台）写任务自己记下的归档名称（当前侧 machine_label / operator_label，
// 原侧 task.original 的同名字段），两处都没记名称时写“名称未填写”。
// 设备或人员的搜索词（search）是现名并上这一侧冻结、条上与详情显示的名称：冻结名配上资源目录里的编码，与计划甘特按冻结名搜
// （PlanGanttModel resourceTerm）同一口径（resourceSearchText），资源改名后按现名或冻结名都能搜到。
// 名称与编码同一次扫资源目录得出，按读取结果身份缓存：同一份结果在甘特与结果页共用同一组函数。
const resourceDirectoryCache = new WeakMap();
function resourceDirectory(data) {
  let directory = resourceDirectoryCache.get(data);
  if (!directory) {
    const names = new Map(),
      codes = new Map();
    for (const t of data.tasks)
      for (const side of [t, t.original])
        for (const kind of ['machine', 'operator']) {
          const ref = side[kind + '_ref'],
            label = side[kind + '_label'];
          if (ref !== null && label !== null && !names.has(ref)) names.set(ref, label);
        }
    ['machines', 'operators'].forEach((k) =>
      data.resources[k].forEach((r) => {
        names.set(r.ref, r.business_code + ' · ' + r.label);
        codes.set(r.ref, r.business_code);
      }),
    );
    const name = (ref) => (ref === null ? '不占设备人员' : names.get(ref) || WorkbenchTerms.name_missing);
    const search = (ref, label) =>
      ref === null || label === null
        ? name(ref)
        : name(ref) + ' ' + PlanGanttModel.resourceSearchText(codes.get(ref), label);
    directory = { name, search };
    resourceDirectoryCache.set(data, directory);
  }
  return directory;
}
const resourceNames = (data) => resourceDirectory(data).name;
const isZeroActualAnchor = (t) =>
  !PointContract.isPoint(t) &&
  Boolean(t.execution_anchor && t.execution_anchor.basis === 'completed_actuals') &&
  t.start === t.end;
const issueTone = (issues) =>
  !issues.length ? '' : issues.some((item) => item.severity !== 'warning') ? 'blocker' : 'warning';
const trialBarIdentityKey = (taskRef, side) => taskRef + ':' + side;
const sideData = (task, side) => (side === 'original' ? task.original : task);
function trialLaneGroup(t, side, mode) {
  const isZero = PointContract.isPoint(side) || (side === t && isZeroActualAnchor(t));
  return SegmentLaneModel.laneGroup(mode, {
    batchId: t.batch_ref,
    resourceRef: mode === 'batch' ? null : side[mode + '_ref'],
    external: t.source === 'external',
    zero: isZero,
  });
}
// 甘特与结果页「资源占用」共用的可绘资源泳道集合：按任务数组身份缓存，收集当前/原侧真实设备、人员泳道编号。
const drawableResourceLanesCache = new WeakMap();
function drawableResourceLanes(tasks) {
  let cached = drawableResourceLanesCache.get(tasks);
  if (!cached) {
    const lanes = { machine: new Set(), operator: new Set() };
    for (const t of tasks) {
      for (const kind of ['machine', 'operator']) {
        const cur = trialLaneGroup(t, t, kind);
        if (SegmentLaneModel.isRealResourceGroup(cur)) lanes[kind].add(cur);
        const orig = trialLaneGroup(t, t.original, kind);
        if (SegmentLaneModel.isRealResourceGroup(orig)) lanes[kind].add(orig);
      }
    }
    cached = lanes;
    drawableResourceLanesCache.set(tasks, cached);
  }
  return cached;
}
function trialGroupLabel(mode, group, sampleTask, name) {
  if (mode === 'batch') return sampleTask.batch_id + ' · ' + sampleTask.part_name;
  const kindLabel = mode === 'machine' ? '设备' : '人员';
  if (group === 'external') return ArrangementExecutor.terms.supplier;
  if (group === 'zero') return '零工时工序（不占' + kindLabel + '）';
  if (group === 'unbound') return '未指定' + kindLabel;
  return name(group);
}
// 「原显示范围」只表达来源实际生效的结构筛选：成对起止（半开窗）、批次（显式 [] 表示零匹配）、资源，各自判断再取交集，不要求命中同一段。
// 只有 query（只用来初始化搜索框）或只有 resource_type（只是分组偏好）时没有结构筛选，返回 null：不筛行、不显示开关、不揭示。
// 时间窗按整道工序的选定安排（点、零时长实绩锚各按发生时刻）或任一有效占用段判断；设备、人员只看实际占用段（occupancy）用的资源，
// 与候选页按正时长实占筛资源同一口径：不占设备人员的零工时点不算命中，报工更正后的资源按更正后的段判断。
// 命中即选中整道任务，甘特条、泳道与拖动仍按整道工序；筛行和「显示并定位选中工序」共用这一个判断。
function scopeFilter(scope) {
  const low = scope.range_start,
    high = scope.range_end,
    resource = scope.resource_ref;
  const windowed = low !== undefined,
    batches = scope.batch_refs === undefined ? null : new Set(scope.batch_refs);
  if (!windowed && !batches && resource === undefined) return null;
  const field = scope.resource_type + '_ref';
  const inWindow = (task) =>
    (isZeroActualAnchor(task) ? task.start >= low && task.start < high : PointContract.overlaps(task, low, high)) ||
    task.occupancy.some((segment) => PointContract.overlaps(segment, low, high));
  const onResource = (task) =>
    scope.resource_type === 'batch'
      ? task.batch_ref === resource
      : task.occupancy.some((segment) => segment[field] === resource);
  return (task) =>
    (!windowed || inWindow(task)) &&
    (!batches || batches.has(task.batch_ref)) &&
    (resource === undefined || onResource(task));
}
const compareText = (a, b) => (a < b ? -1 : a > b ? 1 : 0);
// 任务对象只读、刷新读回新对象，资源搜索词函数随资源表一起换新（resourceDirectory）：同一任务配同一份资源表、同一对照开关时搜索文本只拼一次。
// 对照原安排（baseline）开着时，搜索同时覆盖原侧冻结的执行主体（原外协供应商、原设备 / 人员），按旧供应商名也能搜到；关着时只搜当前侧。
const searchCache = new WeakMap();
function matchesQuery(task, needle, search, baseline) {
  if (!needle) return true;
  let cached = searchCache.get(task);
  if (!cached || cached.search !== search || cached.baseline !== baseline) {
    const words = (side) =>
      ArrangementExecutor.searchWords(task.source, {
        supplier: side.supplier_label,
        machine: search(side.machine_ref, side.machine_label),
        operator: search(side.operator_ref, side.operator_label),
      });
    cached = {
      search,
      baseline,
      text: [
        task.batch_id,
        task.part_no,
        task.part_name,
        task.process_label,
        task.piece_id,
        ...words(task),
        ...(baseline ? words(task.original) : []),
      ]
        .join(' ')
        .toLowerCase(),
    };
    searchCache.set(task, cached);
  }
  return cached.text.includes(needle);
}
function matching(data, filter, query, changed, search, baseline) {
  const needle = query.trim().toLowerCase();
  return data.tasks.filter(
    (t) => (!changed || t.changed) && (!filter || filter(t)) && matchesQuery(t, needle, search, baseline),
  );
}
function Gantt({
  data,
  targetKey,
  selected,
  selectedSide = 'current',
  onInspect,
  focusRequest = null,
  onConsumeFocus,
  detailsOpen,
  onToggleDetails,
  expanded = false,
  onToggleExpanded,
}) {
  const V = TrialViewState;
  const preferences = V.useView(data);
  const values = preferences.value;
  // A trial compares with its own original arrangements, not the official plan at creation.
  const view = values.mode,
    baseline = values.baseline,
    changed = values.only_changed,
    query = values.query;
  const setView = (mode) => preferences.change({ mode }),
    setBaseline = (baseline) => preferences.change({ baseline });
  const setChanged = (only_changed) => preferences.change({ only_changed }),
    setQuery = (query) => preferences.change({ query });
  const printing = WorkbenchControls.usePrintLayout();
  const [limit, setLimit] = React.useState(true);
  const [page, setPage] = React.useState(1),
    [zoom, setZoom] = React.useState(1);
  const hasQuery = Boolean(query.trim());
  const [collapsed, setCollapsed] = React.useState(() => (hasQuery && view !== 'batch' ? { external: false } : {}));
  const [localFocus, setLocalFocus] = React.useState(null);
  const [chart, setChart] = React.useState({ width: 1000, viewport: 1000, left: 0 });
  const [hover, setHover] = React.useState(null);
  const { name, search } = resourceDirectory(data);
  const sourceFilter = React.useMemo(() => scopeFilter(data.scope), [data.scope]),
    filter = limit ? sourceFilter : null;
  const filtered = React.useMemo(
    () => matching(data, filter, query, changed, search, baseline),
    [data, filter, query, changed, search, baseline],
  );
  const board = React.useRef(null),
    axisHost = React.useRef(null),
    searchInput = React.useRef(null);
  const centerTimeRef = React.useRef(null),
    pendingScrollRef = React.useRef(null),
    focusedBarRef = React.useRef(null);
  const prevHasQueryRef = React.useRef(hasQuery),
    localFocusSeqRef = React.useRef(0),
    consumedFocusSeqRef = React.useRef(0),
    relaxedFocusSeqRef = React.useRef('');
  const { groupList, allRows, groupIds } = React.useMemo(() => {
    const byGroup = new Map();
    const push = (group, row) => {
      let bucket = byGroup.get(group);
      if (!bucket) byGroup.set(group, (bucket = []));
      bucket.push(row);
    };
    filtered.forEach((t) => {
      const currentGroup = trialLaneGroup(t, t, view);
      if (!baseline) {
        push(currentGroup, { t, group: currentGroup, ghost: false, showOriginal: false });
        return;
      }
      const origGroup = trialLaneGroup(t, t.original, view);
      const sameLane = view === 'batch' || origGroup === currentGroup;
      push(currentGroup, { t, group: currentGroup, ghost: false, showOriginal: sameLane });
      if (!sameLane) {
        push(origGroup, { t, group: origGroup, ghost: true, showOriginal: true });
      }
    });
    let orderedEntries;
    if (view === 'batch') {
      orderedEntries = Array.from(byGroup.entries());
    } else {
      const realEntries = [];
      const specialEntries = [];
      for (const entry of byGroup.entries()) {
        if (SegmentLaneModel.isRealResourceGroup(entry[0])) realEntries.push(entry);
        else specialEntries.push(entry);
      }
      realEntries.sort((a, b) => compareText(name(a[0]), name(b[0])) || compareText(a[0], b[0]));
      orderedEntries = SegmentLaneModel.orderLaneGroups(realEntries.concat(specialEntries), view, (entry) => entry[0]);
    }
    const groupList = [];
    const allRows = [];
    const rowStart = (row) => (row.ghost ? row.t.original.start : row.t.start);
    for (const [group, entries] of orderedEntries) {
      entries.sort((a, b) => compareText(rowStart(a), rowStart(b)) || compareText(a.t.task_ref, b.t.task_ref));
      groupList.push({
        id: group,
        label: trialGroupLabel(view, group, entries[0].t, name),
        rows: entries,
        count: entries.length,
      });
      for (const entry of entries) allRows.push(entry);
    }
    return { groupList, allRows, groupIds: groupList.map((g) => g.id) };
  }, [filtered, view, baseline, name]);
  const displayItems = React.useMemo(() => {
    const items = [];
    const canCollapseExternal = !printing && SegmentLaneModel.shouldDefaultCollapseExternal(view, groupIds);
    for (const group of groupList) {
      const isCollapsed = SegmentLaneModel.isGroupCollapsed(group.id, { mode: view, groupIds, collapsed, printing });
      if (isCollapsed) {
        items.push({ kind: 'collapsed', group: group.id, label: group.label, count: group.count });
      } else {
        for (const r of group.rows) {
          items.push({
            kind: 'row',
            ...r,
            groupLabel: group.label,
            collapsibleGroup: canCollapseExternal && group.id === 'external',
          });
        }
      }
    }
    return items;
  }, [groupList, groupIds, view, collapsed, printing]);
  const pages = printing ? 1 : Math.max(1, Math.ceil(displayItems.length / PAGE_SIZE));
  const current = printing ? 1 : Math.min(page, pages);
  React.useEffect(() => {
    if (!printing && page > pages) setPage(pages);
  }, [printing, page, pages]);
  const visible = printing ? displayItems : displayItems.slice((current - 1) * PAGE_SIZE, current * PAGE_SIZE);
  // Each current and original arrangement is parsed once per task list; pixel widths still follow the measured chart width.
  const { bounds, placement } = React.useMemo(() => {
    let low = Infinity,
      high = -Infinity;
    const spans = data.tasks
      .flatMap((t) => [t, t.original])
      .map((value) => {
        const start = wall(value.start),
          end = wall(value.end);
        low = Math.min(low, start);
        high = Math.max(high, end);
        return { value, start, end };
      });
    const pad = Math.max(60000, (high - low) * 0.025),
      bounds = { start: low - pad, end: high + pad },
      range = bounds.end - bounds.start;
    const placement = new Map(
      spans.map(({ value, start, end }) => {
        const leftShare = (start - bounds.start) / range;
        const share = (end - start) / range;
        const style = { left: leftShare * 100 + '%', width: share * 100 + '%' };
        if (end > start) style.minWidth = SegmentLaneModel.MIN_BAR_PAINT_PX + 'px';
        return [value, { start, end, leftShare, share, style }];
      }),
    );
    return { bounds, placement };
  }, [data.tasks]);
  const boundsRef = React.useRef(bounds);
  boundsRef.current = bounds;
  const axisWidth = printing ? GanttPresentation.PRINT_WIDTH : chart.width;
  const axis = React.useMemo(
    () =>
      GanttPresentation.axis(
        printing
          ? { ...bounds, width: GanttPresentation.PRINT_WIDTH, left: 0, viewport: GanttPresentation.PRINT_WIDTH }
          : { ...bounds, ...chart },
      ),
    [bounds, printing, chart],
  );
  const readMetrics = () => {
    const node = board.current,
      track = axisHost.current;
    if (!node || !track) return null;
    const corner = node.querySelector('.tt-corner');
    const labelWidth = corner ? corner.getBoundingClientRect().width : 0;
    const viewport = GanttViewport.trackViewport(node.clientWidth, labelWidth);
    return { node, width: track.clientWidth, viewport, left: node.scrollLeft };
  };
  const measure = () => {
    const m = readMetrics();
    if (!m) return;
    setChart((prev) =>
      prev.width === m.width && prev.viewport === m.viewport && prev.left === m.left
        ? prev
        : { width: m.width, viewport: m.viewport, left: m.left },
    );
    if (m.width > 0 && m.viewport > 0) {
      centerTimeRef.current = GanttViewport.centerTimeAt({
        scrollLeft: m.left,
        viewport: m.viewport,
        trackWidth: m.width,
        start: boundsRef.current.start,
        end: boundsRef.current.end,
      });
    }
  };
  const applyCenterTime = (centerTime) => {
    const m = readMetrics();
    if (!m || !(m.width > 0) || !(m.viewport > 0) || !Number.isFinite(centerTime)) return;
    const nextLeft = GanttViewport.scrollLeftForCenterTime({
      centerTime,
      viewport: m.viewport,
      trackWidth: m.width,
      start: boundsRef.current.start,
      end: boundsRef.current.end,
    });
    m.node.scrollLeft = nextLeft;
    measure();
  };
  const changeZoom = (nextZoom) => {
    const m = readMetrics();
    if (m && m.width > 0 && m.viewport > 0) {
      pendingScrollRef.current = {
        centerTime: GanttViewport.centerTimeAt({
          scrollLeft: m.left,
          viewport: m.viewport,
          trackWidth: m.width,
          start: boundsRef.current.start,
          end: boundsRef.current.end,
        }),
      };
    }
    setZoom(nextZoom);
  };
  const fitZoom = () => {
    pendingScrollRef.current = { scrollLeft: 0 };
    setZoom(1);
  };
  React.useLayoutEffect(() => {
    measure();
    const observer = new ResizeObserver(() => {
      const saved = centerTimeRef.current;
      const m = readMetrics();
      if (!m) return;
      if (saved !== null && m.width > m.viewport) {
        applyCenterTime(saved);
      } else {
        measure();
      }
    });
    if (board.current) observer.observe(board.current);
    if (axisHost.current) observer.observe(axisHost.current);
    return () => observer.disconnect();
  }, []);
  React.useLayoutEffect(() => {
    const pending = pendingScrollRef.current;
    if (!pending) return;
    pendingScrollRef.current = null;
    if (pending.scrollLeft !== undefined) {
      if (board.current) board.current.scrollLeft = pending.scrollLeft;
      measure();
      return;
    }
    if (pending.centerTime !== undefined) applyCenterTime(pending.centerTime);
  }, [zoom, detailsOpen, expanded]);
  const pointTitle = (t, original) =>
    (original ? '原安排 · ' : '') +
    taskLabel(t) +
    '\n' +
    U.timeLabel((original ? t.original : t).start) +
    '\n零工时工序 · 0 小时 · 不占设备人员';
  // 零时长实绩锚按几何照旧画成可点菱形；成员已退出（冻结）或报工依据已变更（锚失效）的只是原试调安排，标题、悬浮提示与读屏标签都不说成按实绩固定。
  const zeroActualTitle = (t) => {
    const frozen = C.frozenReason(t);
    return (
      taskLabel(t) +
      '\n' +
      U.timeLabel(t.start) +
      '\n' +
      (C.hasValidExecutionAnchor(t)
        ? '报工零时长完工结案 · 按实绩固定 · 不占设备人员'
        : frozen
          ? '原试调安排 · ' + frozen.message
          : '原试调安排 · 报工依据已变更')
    );
  };
  function pointMarker(t, original, ghost) {
    const value = original ? t.original : t,
      title = pointTitle(t, original),
      sev = issueTone(t.issues);
    const side = original ? 'original' : 'current';
    const barKey = t.task_ref + ':' + ghost + ':' + side;
    return (
      <PointGantt.Marker
        task={original ? { ...t, start: value.start, end: value.end } : t}
        data-task-ref={original ? undefined : t.task_ref}
        data-baseline-ref={original ? t.task_ref : undefined}
        data-trial-side={side}
        data-trial-bar-key={barKey}
        title={title}
        x={placement.get(value).style.left}
        top={original ? 46 : 15}
        tone={
          original
            ? 'before'
            : sev === 'blocker'
              ? 'critical'
              : sev === 'warning'
                ? 'warning'
                : t.locked
                  ? 'success'
                  : ''
        }
        selected={selected === t.task_ref && selectedSide === side}
        onFocus={() => {
          focusedBarRef.current = barKey;
        }}
        onSelect={() => {
          setHover(null);
          onInspect(t.task_ref, { side });
        }}
        onHover={(event) => setHover(event ? { title, x: event.clientX, y: event.clientY } : null)}
      />
    );
  }
  function zeroActualMarker(t, ghost) {
    const title = zeroActualTitle(t),
      sev = issueTone(t.issues);
    const barKey = t.task_ref + ':' + ghost + ':current';
    return (
      <PointGantt.Marker
        task={t}
        data-task-ref={t.task_ref}
        data-actual-zero-anchor="true"
        data-trial-side="current"
        data-trial-bar-key={barKey}
        title={title}
        x={placement.get(t).style.left}
        top={15}
        tone={sev === 'blocker' ? 'critical' : sev === 'warning' ? 'warning' : 'success'}
        selected={selected === t.task_ref && selectedSide === 'current'}
        onFocus={() => {
          focusedBarRef.current = barKey;
        }}
        onSelect={() => {
          setHover(null);
          onInspect(t.task_ref, { side: 'current' });
        }}
        onHover={(event) => setHover(event ? { title, x: event.clientX, y: event.clientY } : null)}
      />
    );
  }
  const allBarIds = React.useMemo(() => {
    const ids = Object.create(null);
    for (const row of allRows) {
      if (!row.ghost) ids[trialBarIdentityKey(row.t.task_ref, 'current')] = true;
      if (row.showOriginal) ids[trialBarIdentityKey(row.t.task_ref, 'original')] = true;
    }
    return ids;
  }, [allRows]);
  const rowIndexByBar = React.useMemo(() => {
    const map = new Map();
    displayItems.forEach((item, index) => {
      if (item.kind !== 'row') return;
      if (!item.ghost) map.set(trialBarIdentityKey(item.t.task_ref, 'current'), index);
      if (item.showOriginal) map.set(trialBarIdentityKey(item.t.task_ref, 'original'), index);
    });
    return map;
  }, [displayItems]);
  const taskByRef = C.taskIndexes(data.tasks).byRef;
  const selectedBarId = selected ? trialBarIdentityKey(selected, selectedSide) : null;
  const hiddenSelectedTask = React.useMemo(
    () => (selected && !allBarIds[selectedBarId] ? taskByRef.get(selected) || null : null),
    [allBarIds, taskByRef, selected, selectedBarId],
  );
  function resolveTrialBar(taskRef, side) {
    const task = taskByRef.get(taskRef);
    if (!task) return null;
    const value = sideData(task, side);
    const barId = trialBarIdentityKey(taskRef, side);
    const displayRowIndex = rowIndexByBar.has(barId) ? rowIndexByBar.get(barId) : -1;
    const item = displayRowIndex >= 0 ? displayItems[displayRowIndex] : null;
    return {
      task,
      displayRowIndex,
      page: displayRowIndex >= 0 ? 1 + Math.floor(displayRowIndex / PAGE_SIZE) : -1,
      barKey: item ? taskRef + ':' + item.ghost + ':' + side : null,
      place: placement.get(value),
    };
  }
  function boardElementMetrics(node, el) {
    if (!el) return null;
    const elRect = el.getBoundingClientRect();
    const nodeRect = node.getBoundingClientRect();
    const top = elRect.top - nodeRect.top + node.scrollTop;
    const headerHeight = node.querySelector('.tt-axis').offsetHeight;
    return { top, contentTop: Math.max(0, top - headerHeight), height: elRect.height, headerHeight };
  }
  function scrollBoardToElement(node, el, { onlyIfHidden = false } = {}) {
    const geom = boardElementMetrics(node, el);
    if (!geom) return;
    if (onlyIfHidden) {
      const visibleTop = node.scrollTop + geom.headerHeight;
      const visibleBottom = node.scrollTop + node.clientHeight;
      if (geom.top >= visibleTop && geom.top + geom.height <= visibleBottom) return;
    }
    node.scrollTop = GanttViewport.scrollTopForRow({
      rowTop: geom.contentTop,
      viewportHeight: node.clientHeight,
      headerHeight: geom.headerHeight,
    });
  }
  function scrollToResolvedBar(resolved, revealPage) {
    const m = readMetrics();
    if (!m) return;
    if (m.width > 0 && m.viewport > 0) {
      m.node.scrollLeft = GanttViewport.scrollLeftForInterval({
        itemStart: resolved.place.start,
        itemEnd: resolved.place.end,
        viewport: m.viewport,
        trackWidth: m.width,
        start: bounds.start,
        end: bounds.end,
      });
    }
    const barEl = m.node.querySelector('[data-trial-bar-key="' + resolved.barKey + '"]');
    const rowEl = barEl && barEl.closest('.tt-gantt-row');
    scrollBoardToElement(m.node, rowEl);
    if (revealPage && !printing) GanttViewport.revealBoardInPage(m.node);
    measure();
  }
  function revealBarFilters(task, side) {
    if (!task) return false;
    let changedAny = false;
    const patch = {};
    if (side === 'original' && !baseline) patch.baseline = true;
    if (changed && !task.changed) patch.only_changed = false;
    if (query.trim() && !matchesQuery(task, query.trim().toLowerCase(), search, baseline || side === 'original'))
      patch.query = '';
    if (Object.keys(patch).length) {
      preferences.change(patch);
      changedAny = true;
    }
    if (filter && !filter(task)) {
      setLimit(false);
      changedAny = true;
    }
    const targetGroup = trialLaneGroup(task, sideData(task, side), view);
    if (view !== 'batch' && targetGroup === 'external' && collapsed.external !== false) {
      setCollapsed((prev) => (prev.external === false ? prev : { ...prev, external: false }));
      changedAny = true;
    }
    return changedAny;
  }
  React.useEffect(() => {
    const wasActive = prevHasQueryRef.current;
    prevHasQueryRef.current = hasQuery;
    if (!wasActive && hasQuery && view !== 'batch') {
      setCollapsed((prev) => (prev.external === false ? prev : { ...prev, external: false }));
    }
  }, [hasQuery]);
  React.useLayoutEffect(() => {
    const req = focusRequest || localFocus;
    if (!req) return;
    const isExternal = Boolean(focusRequest);
    if (isExternal && localFocus) setLocalFocus(null);
    if (isExternal && req.seq === consumedFocusSeqRef.current) return;
    const reqToken = (isExternal ? 'ext:' : 'loc:') + req.seq;
    const finish = () => {
      if (isExternal) {
        consumedFocusSeqRef.current = req.seq;
        onConsumeFocus(req.seq);
      } else {
        setLocalFocus((prev) => (prev && prev.seq === req.seq ? null : prev));
      }
    };
    if (req.targetKey !== targetKey) {
      finish();
      return;
    }
    if (req.kind === 'bar') {
      const resolved = resolveTrialBar(req.taskRef, req.side);
      if (!resolved) {
        finish();
        return;
      }
      if (resolved.displayRowIndex < 0) {
        if (relaxedFocusSeqRef.current !== reqToken && revealBarFilters(resolved.task, req.side)) {
          relaxedFocusSeqRef.current = reqToken;
          return;
        }
        finish();
        return;
      }
      if (!printing && current !== resolved.page) {
        setPage(resolved.page);
        return;
      }
      finish();
      scrollToResolvedBar(resolved, Boolean(req.revealPage));
      return;
    }
    if (req.mode !== view) {
      preferences.change({ mode: req.mode });
      return;
    }
    const index = displayItems.findIndex((item) => item.group === req.groupId);
    if (index < 0) {
      if (relaxedFocusSeqRef.current !== reqToken) {
        const belongsCurrent = (t) => trialLaneGroup(t, t, view) === req.groupId;
        const belongsOriginal = (t) => view !== 'batch' && trialLaneGroup(t, t.original, view) === req.groupId;
        const groupTasks = data.tasks.filter((t) => belongsCurrent(t) || belongsOriginal(t));
        if (groupTasks.length > 0) {
          let survivors = groupTasks;
          let relaxLimit = false;
          if (limit && sourceFilter) {
            const inSource = survivors.filter(sourceFilter);
            if (inSource.length > 0) survivors = inSource;
            else relaxLimit = true;
          }
          const patch = {};
          // 先按「仅变更」留下组里可见的变更成员（组里没有变更成员才关掉它），再看留下的成员有没有当前侧：
          // 没有当前侧成员、定位必须打开对照原安排时，搜索词按打开对照后的口径（含原侧执行主体）判断要不要清空；
          // 搜索命中后按缩窄的成员复核要不要打开对照。
          if (changed) {
            const inChanged = survivors.filter((t) => t.changed);
            if (inChanged.length > 0) survivors = inChanged;
            else patch.only_changed = false;
          }
          const needBaseline = !baseline && !survivors.some(belongsCurrent);
          const needle = query.trim().toLowerCase();
          if (needle) {
            const inQuery = survivors.filter((t) => matchesQuery(t, needle, search, baseline || needBaseline));
            if (inQuery.length > 0) survivors = inQuery;
            else patch.query = '';
          }
          if (!baseline && !survivors.some(belongsCurrent)) {
            patch.baseline = true;
          }
          const hasPatch = Object.keys(patch).length > 0;
          if (hasPatch || relaxLimit) {
            relaxedFocusSeqRef.current = reqToken;
            if (hasPatch) preferences.change(patch);
            if (relaxLimit) setLimit(false);
            return;
          }
        }
      }
      finish();
      return;
    }
    const targetPage = 1 + Math.floor(index / PAGE_SIZE);
    if (!printing && current !== targetPage) {
      setPage(targetPage);
      return;
    }
    finish();
    const node = board.current;
    if (node) {
      const el = node.querySelector('[data-trial-group="' + req.groupId + '"]');
      if (el) {
        scrollBoardToElement(node, el);
        if (!printing) GanttViewport.revealBoardInPage(node);
      }
    }
  }, [
    focusRequest,
    localFocus,
    targetKey,
    displayItems,
    view,
    baseline,
    current,
    printing,
    changed,
    query,
    limit,
    sourceFilter,
    groupIds,
    collapsed,
    rowIndexByBar,
    taskByRef,
    placement,
    bounds,
  ]);
  function locateTask(taskRef, side) {
    if (!taskRef) return;
    revealBarFilters(taskByRef.get(taskRef), side);
    localFocusSeqRef.current += 1;
    setLocalFocus({ kind: 'bar', targetKey, taskRef, side, revealPage: true, seq: localFocusSeqRef.current });
  }
  function onTrackClick(event, r, isPoint, origIsPoint) {
    if (event.target !== event.currentTarget) return;
    const rect = event.currentTarget.getBoundingClientRect ? event.currentTarget.getBoundingClientRect() : null;
    if (!rect || !(chart.width > 0)) return;
    const x = event.clientX - rect.left;
    const y = event.clientY - rect.top;
    const hitPlace = (place, top, height) => {
      if (!place || !(place.end > place.start)) return false;
      const box = SegmentLaneModel.barHitBox(place.leftShare * chart.width, place.share * chart.width, chart.width, {
        minHit: 16,
        top,
        height,
      });
      return SegmentLaneModel.containsPoint2D(box, x, y);
    };
    if (
      !r.ghost &&
      !isPoint &&
      !isZeroActualAnchor(r.t) &&
      hitPlace(placement.get(r.t), GanttPresentation.barBody.current.y, GanttPresentation.barBody.current.height)
    ) {
      onInspect(r.t.task_ref, { side: 'current' });
      return;
    }
    if (
      r.showOriginal &&
      !origIsPoint &&
      hitPlace(
        placement.get(r.t.original),
        GanttPresentation.barBody.trialBaseline.hitTop,
        GanttPresentation.barBody.trialBaseline.hitHeight,
      )
    ) {
      onInspect(r.t.task_ref, { side: 'original' });
    }
  }
  function navBarRows() {
    const rows = [];
    for (const item of visible) {
      if (item.kind !== 'row') continue;
      const bars = [];
      if (!item.ghost)
        bars.push({
          key: item.t.task_ref + ':' + item.ghost + ':current',
          side: 'current',
          place: placement.get(item.t),
        });
      if (item.showOriginal)
        bars.push({
          key: item.t.task_ref + ':' + item.ghost + ':original',
          side: 'original',
          place: placement.get(item.t.original),
        });
      if (bars.length) rows.push(bars);
    }
    return rows;
  }
  function focusTrialBar(entry) {
    focusedBarRef.current = entry.key;
    const node = board.current;
    if (!node) return;
    const m = readMetrics();
    if (m && m.width > 0 && m.viewport > 0) {
      const startX = entry.place.leftShare * m.width,
        endX = (entry.place.leftShare + entry.place.share) * m.width;
      if (endX < m.left || startX > m.left + m.viewport) {
        m.node.scrollLeft = GanttViewport.scrollLeftForInterval({
          itemStart: entry.place.start,
          itemEnd: entry.place.end,
          viewport: m.viewport,
          trackWidth: m.width,
          start: bounds.start,
          end: bounds.end,
        });
      }
    }
    const buttonEl = node.querySelector('[data-trial-bar-key="' + entry.key + '"]');
    if (buttonEl) {
      const rowEl = buttonEl.closest('.tt-gantt-row');
      scrollBoardToElement(node, rowEl, { onlyIfHidden: true });
      buttonEl.focus({ preventScroll: true });
    }
    measure();
  }
  function onBoardKeyDown(event) {
    const zoomAction = timelineZoomKey(event);
    if (zoomAction) {
      event.preventDefault();
      if (zoomAction === 'in') changeZoom(timelineZoomStep(zoom, 1, ZOOM_MAX));
      else if (zoomAction === 'out') changeZoom(timelineZoomStep(zoom, -1, ZOOM_MAX));
      else fitZoom();
      return;
    }
    if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return;
    if (event.target && event.target.closest && event.target.closest('input,textarea,select,[role=dialog]')) return;
    if ((event.key === 'l' || event.key === 'L') && selected) {
      event.preventDefault();
      locateTask(selected, selectedSide);
      return;
    }
    if (event.key === '/') {
      event.preventDefault();
      if (searchInput.current) searchInput.current.focus();
      return;
    }
    if (['ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) {
      const rows = navBarRows();
      const flat = rows.flat();
      if (!flat.length) return;
      event.preventDefault();
      const activeEl = event.target && event.target.closest ? event.target.closest('[data-trial-bar-key]') : null;
      const currentKey =
        (activeEl && activeEl.getAttribute && activeEl.getAttribute('data-trial-bar-key')) || focusedBarRef.current;
      let target;
      if (event.key === 'Home') target = flat[0];
      else if (event.key === 'End') target = flat[flat.length - 1];
      else if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
        const idx = flat.findIndex((b) => b.key === currentKey);
        const nextIdx =
          event.key === 'ArrowRight' ? (idx < 0 ? 0 : Math.min(flat.length - 1, idx + 1)) : idx <= 0 ? 0 : idx - 1;
        target = flat[nextIdx];
      } else {
        let rowIdx = -1,
          currentSide = 'current';
        for (let i = 0; i < rows.length; i++) {
          const hit = rows[i].find((b) => b.key === currentKey);
          if (hit) {
            rowIdx = i;
            currentSide = hit.side;
            break;
          }
        }
        const nextRowIdx =
          event.key === 'ArrowDown'
            ? rowIdx < 0
              ? 0
              : Math.min(rows.length - 1, rowIdx + 1)
            : rowIdx <= 0
              ? 0
              : rowIdx - 1;
        const nextBars = rows[nextRowIdx];
        target = nextBars.find((b) => b.side === currentSide) || nextBars[0];
      }
      focusTrialBar(target);
    }
  }
  function bar(t, ghost) {
    const label = taskLabel(t),
      place = placement.get(t),
      width = place.share * chart.width,
      sev = issueTone(t.issues);
    const barKey = t.task_ref + ':' + ghost + ':current';
    const lines = GanttPresentation.taskLines(
      {
        sequence: t.sequence,
        process: t.process_label,
        batch: t.batch_id,
        piece: pieceLabel(t),
        resource: ArrangementExecutor.summary(
          t.source,
          t.supplier_label,
          GanttPresentation.laneResource(view, (kind) => C.resourceLabel(t[kind + '_ref'], t[kind + '_label'])),
        ),
      },
      view,
      width,
    );
    return (
      <button
        type="button"
        className={
          'tt-bar' +
          (sev === 'blocker' ? ' conflict' : sev === 'warning' ? ' warning' : '') +
          (t.locked ? ' locked' : '')
        }
        data-task-ref={t.task_ref}
        data-trial-side="current"
        data-trial-bar-key={barKey}
        data-issue-tone={sev || undefined}
        aria-label={'安排时段 ' + label}
        aria-pressed={selected === t.task_ref && selectedSide === 'current'}
        title={
          label +
          '\n本工序目标量 ' +
          U.number(t.quantity) +
          ' · 整批量 ' +
          U.number(t.batch_quantity) +
          '\n' +
          executorLine(t, false) +
          '\n' +
          U.timeLabel(t.start) +
          ' 至 ' +
          U.timeLabel(t.end)
        }
        style={place.style}
        onFocus={() => {
          focusedBarRef.current = barKey;
        }}
        onClick={() => onInspect(t.task_ref, { side: 'current' })}
      >
        <span className="tt-bar-face">
          <strong>{lines.primary}</strong>
          {lines.secondary && <small>{lines.secondary}</small>}
          {t.locked && <i className="tt-lock-mark" aria-hidden="true" />}
        </span>
      </button>
    );
  }
  return (
    <section
      className="tt-gantt"
      aria-label="试调甘特"
      data-printing={printing || undefined}
      onKeyDown={onBoardKeyDown}
    >
      <V.Notice state={preferences} label="试调甘特查看偏好" />
      <div className="tt-tools tt-gantt-tools">
        <U.Tabs
          value={view}
          label="甘特分组"
          options={[
            ['machine', '设备'],
            ['operator', '人员'],
            ['batch', '批次'],
          ]}
          onChange={(v) => {
            setView(v);
            setPage(1);
          }}
        />
        <label className="tt-check">
          <input type="checkbox" checked={baseline} onChange={(e) => setBaseline(e.target.checked)} />
          对照原安排
        </label>
        <label className="tt-check">
          <input type="checkbox" checked={changed} onChange={(e) => setChanged(e.target.checked)} />
          仅变更
        </label>
        {sourceFilter && (
          <label className="tt-check">
            <input type="checkbox" checked={limit} onChange={(e) => setLimit(e.target.checked)} />
            原显示范围
          </label>
        )}
        <input
          ref={searchInput}
          type="search"
          aria-label="搜索试调工序"
          placeholder="批次 / 工序 / 资源 / 外协供应商"
          maxLength={SEARCH_MAX_LENGTH}
          value={query}
          onChange={(e) => setQuery(e.target.value)}
        />
        <TimelineZoom zoom={zoom} max={ZOOM_MAX} scope="试调" onZoom={changeZoom} onFit={fitZoom} />
        <U.Button
          icon="search"
          aria-label="定位选中工序"
          title="定位选中工序 (L)"
          disabled={!selected}
          onClick={() => locateTask(selected, selectedSide)}
        >
          定位
        </U.Button>
        <U.Button
          icon={expanded ? 'x' : 'chart-gantt'}
          aria-label={expanded ? '收起甘特' : '展开甘特'}
          title={expanded ? '返回完整工作区' : '展开甘特工作区'}
          aria-expanded={expanded}
          onClick={onToggleExpanded}
        >
          {expanded ? '收起' : '展开'}
        </U.Button>
        <U.Button
          icon={detailsOpen ? 'panel-right-close' : 'panel-right-open'}
          aria-expanded={detailsOpen}
          aria-controls="trial-gantt-detail"
          onClick={onToggleDetails}
        >
          {detailsOpen ? '收起详情' : '详情'}
        </U.Button>
      </div>
      {hiddenSelectedTask && (
        <div className="tt-notice" role="status">
          <span>选中工序在当前筛选范围外。</span>
          <U.Button icon="eye" onClick={() => locateTask(selected, selectedSide)}>
            显示并定位选中工序
          </U.Button>
        </div>
      )}
      <div
        className="tt-board"
        ref={board}
        onScroll={() => {
          setHover(null);
          measure();
        }}
      >
        <div className="tt-timeline" style={{ width: printing || zoom === 1 ? '100%' : zoom * 100 + '%' }}>
          <div className="tt-axis">
            <div className="tt-corner">工序 / 资源</div>
            <div className="tt-ticks" ref={axisHost}>
              <GanttPresentationUI.Axis axis={axis} width={axisWidth} printing={printing} />
            </div>
          </div>
          {visible.map((item, i) => {
            if (item.kind === 'collapsed') {
              return (
                <div
                  key={'collapsed:' + item.group}
                  className="tt-group tt-group-collapsed"
                  data-trial-group={item.group}
                  data-collapsed-group={item.group}
                >
                  <div className="tt-group-head">
                    <span>
                      {item.label} · {item.count} 道工序
                    </span>
                    <U.Button
                      icon="chevron-down"
                      className="btn mini"
                      onClick={() => setCollapsed((prev) => ({ ...prev, [item.group]: false }))}
                    >
                      展开外协
                    </U.Button>
                  </div>
                </div>
              );
            }
            const r = item,
              isPoint = PointContract.isPoint(r.t),
              origIsPoint = PointContract.isPoint(r.t.original),
              label = taskLabel(r.t);
            const showHeader = i === 0 || visible[i - 1].group !== r.group || visible[i - 1].kind === 'collapsed';
            const baseBarKey = r.t.task_ref + ':' + r.ghost + ':original';
            const rowSelected = selected === r.t.task_ref && (selectedSide === 'original' ? r.showOriginal : !r.ghost);
            return (
              <React.Fragment key={r.t.task_ref + ':' + r.ghost}>
                {showHeader && (
                  <div className="tt-group" data-trial-group={r.group}>
                    <div className="tt-group-head">
                      <span>{r.groupLabel}</span>
                      {r.collapsibleGroup && (
                        <U.Button
                          icon="chevron-up"
                          className="btn mini"
                          onClick={() => setCollapsed((prev) => ({ ...prev, [r.group]: true }))}
                        >
                          折叠外协
                        </U.Button>
                      )}
                    </div>
                  </div>
                )}
                <div
                  className={'tt-gantt-row' + (rowSelected ? ' selected' : '')}
                  data-trial-task={r.t.task_ref}
                  data-show-baseline={baseline || undefined}
                >
                  <button
                    type="button"
                    className="tt-task-label"
                    onClick={() => onInspect(r.t.task_ref, { side: r.ghost ? 'original' : 'current' })}
                    aria-pressed={rowSelected}
                    aria-label={'选择工序 ' + label}
                    title={
                      label + '\n本工序目标量 ' + U.number(r.t.quantity) + ' · 整批量 ' + U.number(r.t.batch_quantity)
                    }
                  >
                    <strong>
                      {r.t.sequence} {r.t.process_label}
                    </strong>
                    <small>
                      {r.t.batch_id} · {pieceLabel(r.t)}
                      {r.ghost ? ' · 原资源' : ''}
                    </small>
                    {printing && !r.ghost && <small data-trial-print-current>{executorLine(r.t, false)}</small>}
                    {printing && r.showOriginal && (
                      <small data-trial-print-original>原安排：{executorLine(r.t, true)}</small>
                    )}
                  </button>
                  <div className="tt-track" onClick={(event) => onTrackClick(event, r, isPoint, origIsPoint)}>
                    {axis.ticks.map((tick) => (
                      <i key={tick.at} className="tt-gridline" style={{ left: (tick.x / axisWidth) * 100 + '%' }} />
                    ))}
                    {!r.ghost &&
                      (isPoint
                        ? pointMarker(r.t, false, r.ghost)
                        : isZeroActualAnchor(r.t)
                          ? zeroActualMarker(r.t, r.ghost)
                          : bar(r.t, r.ghost))}
                    {r.showOriginal &&
                      (origIsPoint ? (
                        pointMarker(r.t, true, r.ghost)
                      ) : (
                        <button
                          type="button"
                          className="tt-baseline"
                          data-baseline-ref={r.t.task_ref}
                          data-trial-side="original"
                          data-trial-bar-key={baseBarKey}
                          aria-pressed={selected === r.t.task_ref && selectedSide === 'original'}
                          style={placement.get(r.t.original).style}
                          onFocus={() => {
                            focusedBarRef.current = baseBarKey;
                          }}
                          onClick={() => onInspect(r.t.task_ref, { side: 'original' })}
                          aria-label={
                            '原安排 ' +
                            label +
                            '，' +
                            U.timeLabel(r.t.original.start) +
                            ' 至 ' +
                            U.timeLabel(r.t.original.end)
                          }
                          title={
                            '原安排 ' +
                            label +
                            '\n' +
                            executorLine(r.t, true) +
                            '\n' +
                            U.timeLabel(r.t.original.start) +
                            ' 至 ' +
                            U.timeLabel(r.t.original.end)
                          }
                        />
                      ))}
                  </div>
                </div>
              </React.Fragment>
            );
          })}
          {!visible.length && <div className="tt-empty">当前显示范围没有匹配工序</div>}
        </div>
      </div>
      <div className="tt-heading">
        <div className="tt-legend">
          <span>
            <i />
            试调安排
          </span>
          {baseline && (
            <span>
              <i className="baseline" />
              原安排
            </span>
          )}
          <span>
            <i className="conflict" />
            约束问题
          </span>
          <span>
            <i className="warning" />
            调动了不重排时段
          </span>
          <span>
            <i className="locked" />
            已锁定
          </span>
        </div>
        <span className="tt-muted">
          {filtered.length === data.task_count
            ? '已安排 ' + data.task_count + ' 道工序'
            : '显示 ' + filtered.length + ' / ' + data.task_count + ' 道工序'}
        </span>
      </div>
      {!printing && (
        <U.Pager
          page={{ number: current, size: PAGE_SIZE, total: displayItems.length, pages }}
          label="甘特"
          onPage={setPage}
        />
      )}
      {hover && (
        <div
          role="tooltip"
          className="tt-point-tooltip"
          style={{
            left: Math.max(8, Math.min(innerWidth - 335, hover.x + 12)),
            top: Math.max(8, Math.min(innerHeight - 160, hover.y + 14)),
          }}
        >
          {hover.title}
        </div>
      )}
    </section>
  );
}
const TrialGantt = Gantt;
TrialGantt.resourceNames = resourceNames;
TrialGantt.drawableResourceLanes = drawableResourceLanes;
export { TrialGantt };
export default TrialGantt;
