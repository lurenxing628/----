import ArrangementExecutor from './ArrangementExecutor.js';
import GanttPresentation from './GanttPresentation.js';
import GanttPresentationUI from './GanttPresentationUI.jsx';
import GanttViewport from './GanttViewport.js';
import PointGantt from './PointGantt.jsx';
import { Search, TimelineZoom } from './ResourceControls.jsx';
import SegmentLaneModel from './SegmentLaneModel.js';
import { SEARCH_MAX_LENGTH } from './shared/contract/kit.js';
import React from './shared/runtime/react.js';
import C from './TrialContract.js';
import U from './TrialControls.jsx';
import TrialGanttModel, {
  entryLaneGroup,
  matchesQuery,
  matching,
  PAGE_SIZE,
  resourceDirectory,
  scopeFilter,
  sideData,
  trialSideKey,
} from './TrialGanttModel.js';
import WorkbenchControls from './WorkbenchControls.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';

// Axis numbers encode factory-local wall-clock fields; UTC extraction must not shift them to the browser timezone.
const ZOOM_MAX = 128;
const NAV_KEYS = new Set(['ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight', 'Home', 'End']);
const pieceLabel = (t) => (t.piece_id === null ? '共同工序' : '分件 ' + t.piece_id);
const taskLabel = (t) => t.batch_id + ' · ' + t.sequence + ' ' + t.process_label + ' · ' + pieceLabel(t);
const issueTone = (issues) =>
  !issues.length ? '' : issues.some((item) => item.severity !== 'warning') ? 'blocker' : 'warning';
// 零时长实绩锚按几何照旧画成可点菱形；成员已退出（冻结）或报工依据已变更（锚失效）的只是原试调安排，标题、悬浮提示与打印说明都不说成按实绩固定。
function zeroActualNote(t) {
  const frozen = C.frozenReason(t);
  return C.hasValidExecutionAnchor(t)
    ? '零工时工序已报工完工 · 按实绩固定 · 不占设备人员'
    : frozen
      ? '原试调安排 · ' + frozen.message
      : '原试调安排 · 报工依据已变更';
}
// 悬浮提示与打印标签里“这一条由谁执行”一行：外协写这一侧冻结的外协供应商（原侧 task.original.supplier_label、
// 当前侧 task.supplier_label），自制分段条优先按段自己的资源编号解析（与整道资源同槽时沿用该侧冻结槽名）。
function entryResource(entry, kind, name) {
  const side = sideData(entry.task, entry.side);
  const ref = entry[kind + '_ref'];
  if (entry.seg === null || ref === side[kind + '_ref']) return C.sideResource(side, kind);
  return name(ref);
}
function entryExecutorLine(entry, name) {
  const side = sideData(entry.task, entry.side);
  return ArrangementExecutor.summary(
    entry.task.source,
    side.supplier_label,
    entryResource(entry, 'machine', name) + ' / ' + entryResource(entry, 'operator', name),
  );
}
function segmentPrefix(entry) {
  if (!entry.seg) return '';
  const side = sideData(entry.task, entry.side);
  if (
    entry.segCount > 1 ||
    entry.start !== side.start ||
    entry.end !== side.end ||
    entry.machine_ref !== side.machine_ref ||
    entry.operator_ref !== side.operator_ref
  ) {
    return SegmentLaneModel.segmentOrdinal(entry.segIndex, entry.segCount, entry.seg);
  }
  return '';
}
function printSideSummary(entries, name) {
  return entries
    .map((entry) => {
      if (entry.kind === 'point') return '零工时工序 · 0 小时 · 不占设备人员';
      if (entry.kind === 'zero_actual') return zeroActualNote(entry.task);
      const prefix = segmentPrefix(entry);
      const exec = entryExecutorLine(entry, name);
      return prefix ? prefix + exec : exec;
    })
    .join('；');
}
function Gantt({
  data,
  preferences,
  targetKey,
  selected,
  selectedSide = 'current',
  onInspect,
  focusRequest = null,
  onConsumeFocus,
  detailsOpen,
  detailsToggle,
  onToggleDetails,
  expanded = false,
  onToggleExpanded,
}) {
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
  const { name, search, searchRef } = resourceDirectory(data);
  const sourceFilter = React.useMemo(() => scopeFilter(data.scope), [data.scope]),
    filter = limit ? sourceFilter : null;
  const filtered = React.useMemo(
    () => matching(data, filter, query, changed, search, searchRef, baseline),
    [data, filter, query, changed, search, searchRef, baseline],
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
  // 两侧全部安排与有效占用段按任务列表一次解析，时间轴边界取两侧并集，与结果页共用可绘资源集合。
  const prepared = React.useMemo(() => TrialGanttModel.prepareTasks(data.tasks), [data.tasks]);
  const { bounds, barsByTaskSide, placement } = prepared;
  const { groupList, allRows, groupIds } = React.useMemo(
    () => TrialGanttModel.buildGroups({ tasks: filtered, prepared, mode: view, baseline, name }),
    [filtered, prepared, view, baseline, name],
  );
  const displayItems = React.useMemo(
    () => TrialGanttModel.buildDisplayItems({ groupList, groupIds, mode: view, collapsed, printing }),
    [groupList, groupIds, view, collapsed, printing],
  );
  const pages = printing ? 1 : Math.max(1, Math.ceil(displayItems.length / PAGE_SIZE));
  const current = printing ? 1 : Math.min(page, pages);
  React.useEffect(() => {
    if (!printing && page > pages) setPage(pages);
  }, [printing, page, pages]);
  const visible = printing ? displayItems : displayItems.slice((current - 1) * PAGE_SIZE, current * PAGE_SIZE);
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
  const zeroActualTitle = (t) => taskLabel(t) + '\n' + U.timeLabel(t.start) + '\n' + zeroActualNote(t);
  function pointMarker(entry) {
    const t = entry.task,
      original = entry.isOriginal,
      title = pointTitle(t, original),
      sev = issueTone(t.issues);
    const side = entry.side;
    return (
      <PointGantt.Marker
        key={entry.key}
        task={original ? { ...t, start: entry.start, end: entry.end } : t}
        data-task-ref={original ? undefined : t.task_ref}
        data-baseline-ref={original ? t.task_ref : undefined}
        data-trial-side={side}
        data-trial-bar-key={entry.key}
        title={title}
        x={placement.get(entry.key).style.left}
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
          focusedBarRef.current = entry.key;
        }}
        onSelect={() => {
          setHover(null);
          onInspect(t.task_ref, { side });
        }}
        onHover={(event) => setHover(event ? { title, x: event.clientX, y: event.clientY } : null)}
      />
    );
  }
  function zeroActualMarker(entry) {
    const t = entry.task,
      title = zeroActualTitle(t),
      sev = issueTone(t.issues);
    return (
      <PointGantt.Marker
        key={entry.key}
        task={t}
        data-task-ref={t.task_ref}
        data-actual-zero-anchor="true"
        data-trial-side="current"
        data-trial-bar-key={entry.key}
        title={title}
        x={placement.get(entry.key).style.left}
        top={15}
        tone={sev === 'blocker' ? 'critical' : sev === 'warning' ? 'warning' : 'success'}
        selected={selected === t.task_ref && selectedSide === 'current'}
        onFocus={() => {
          focusedBarRef.current = entry.key;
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
      if (row.currentBars.length > 0) ids[trialSideKey(row.t.task_ref, 'current')] = true;
      if (row.originalBars.length > 0) ids[trialSideKey(row.t.task_ref, 'original')] = true;
    }
    return ids;
  }, [allRows]);
  const sideLocationByKey = React.useMemo(() => {
    const bySide = new Map();
    const record = (sideKey, displayRowIndex, entry) => {
      const existing = bySide.get(sideKey);
      if (!existing || entry.startMs < existing.entry.startMs) bySide.set(sideKey, { displayRowIndex, entry });
    };
    displayItems.forEach((item, index) => {
      if (item.kind !== 'row') return;
      for (const entry of item.currentBars) record(trialSideKey(item.t.task_ref, 'current'), index, entry);
      for (const entry of item.originalBars) record(trialSideKey(item.t.task_ref, 'original'), index, entry);
    });
    return bySide;
  }, [displayItems]);
  const taskByRef = C.taskIndexes(data.tasks).byRef;
  const selectedBarId = selected ? trialSideKey(selected, selectedSide) : null;
  const hiddenSelectedTask = React.useMemo(
    () => (selected && !allBarIds[selectedBarId] ? taskByRef.get(selected) || null : null),
    [allBarIds, taskByRef, selected, selectedBarId],
  );
  function resolveTrialBar(taskRef, side) {
    const task = taskByRef.get(taskRef);
    if (!task) return null;
    const loc = sideLocationByKey.get(trialSideKey(taskRef, side));
    if (!loc) return { task, displayRowIndex: -1 };
    return {
      task,
      displayRowIndex: loc.displayRowIndex,
      page: 1 + Math.floor(loc.displayRowIndex / PAGE_SIZE),
      barKey: loc.entry.key,
      place: placement.get(loc.entry.key),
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
    if (m.width > 0 && m.viewport > 0 && resolved.place) {
      m.node.scrollLeft = GanttViewport.scrollLeftForInterval({
        itemStart: resolved.place.start,
        itemEnd: resolved.place.end,
        viewport: m.viewport,
        trackWidth: m.width,
        start: bounds.start,
        end: bounds.end,
      });
    }
    const barEl = m.node.querySelector(GanttPresentation.attrSelector('data-trial-bar-key', resolved.barKey));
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
    if (
      query.trim() &&
      !matchesQuery(task, query.trim().toLowerCase(), search, searchRef, baseline || side === 'original')
    )
      patch.query = '';
    if (Object.keys(patch).length) {
      preferences.change(patch);
      changedAny = true;
    }
    if (filter && !filter(task)) {
      setLimit(false);
      changedAny = true;
    }
    const entries = barsByTaskSide.get(trialSideKey(task.task_ref, side));
    const inExternal = entries.some((entry) => entryLaneGroup(entry, view) === 'external');
    if (view !== 'batch' && inExternal && collapsed.external !== false) {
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
        const belongsCurrent = (t) =>
          barsByTaskSide
            .get(trialSideKey(t.task_ref, 'current'))
            .some((entry) => entryLaneGroup(entry, view) === req.groupId);
        const belongsOriginal = (t) =>
          view !== 'batch' &&
          barsByTaskSide
            .get(trialSideKey(t.task_ref, 'original'))
            .some((entry) => entryLaneGroup(entry, view) === req.groupId);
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
            const inQuery = survivors.filter((t) =>
              matchesQuery(t, needle, search, searchRef, baseline || needBaseline),
            );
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
      const el = node.querySelector(GanttPresentation.attrSelector('data-trial-group', req.groupId));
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
    sideLocationByKey,
    barsByTaskSide,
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
  function onTrackClick(event, r) {
    if (event.target !== event.currentTarget) return;
    const rect = event.currentTarget.getBoundingClientRect ? event.currentTarget.getBoundingClientRect() : null;
    if (!rect || !(chart.width > 0)) return;
    const x = event.clientX - rect.left;
    const y = event.clientY - rect.top;
    const hitEntry = (entry, top, height) => {
      if (entry.kind !== 'bar') return false;
      const place = placement.get(entry.key);
      if (!place || !(place.end > place.start)) return false;
      const box = SegmentLaneModel.barHitBox(place.leftShare * chart.width, place.share * chart.width, chart.width, {
        minHit: 16,
        top,
        height,
      });
      return SegmentLaneModel.containsPoint2D(box, x, y);
    };
    for (const entry of r.currentBars) {
      if (hitEntry(entry, GanttPresentation.barBody.current.y, GanttPresentation.barBody.current.height)) {
        onInspect(r.t.task_ref, { side: 'current' });
        return;
      }
    }
    for (const entry of r.originalBars) {
      if (
        hitEntry(
          entry,
          GanttPresentation.barBody.trialBaseline.hitTop,
          GanttPresentation.barBody.trialBaseline.hitHeight,
        )
      ) {
        onInspect(r.t.task_ref, { side: 'original' });
        return;
      }
    }
  }
  function navBarRows() {
    const rows = [];
    for (const item of visible) {
      if (item.kind !== 'row') continue;
      const bars = [];
      for (const entry of item.currentBars) {
        const place = placement.get(entry.key);
        bars.push({ key: entry.key, side: 'current', start: place.start, end: place.end, place });
      }
      for (const entry of item.originalBars) {
        const place = placement.get(entry.key);
        bars.push({ key: entry.key, side: 'original', start: place.start, end: place.end, place });
      }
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
    const buttonEl = node.querySelector(GanttPresentation.attrSelector('data-trial-bar-key', entry.key));
    if (buttonEl) {
      const rowEl = buttonEl.closest('.tt-gantt-row');
      scrollBoardToElement(node, rowEl, { onlyIfHidden: true });
      buttonEl.focus({ preventScroll: true });
    }
    measure();
  }
  function onBoardKeyDown(event) {
    if (NAV_KEYS.has(event.key)) {
      if (GanttPresentation.isBoardHotkeyIgnored(event)) return;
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
          currentSide = 'current',
          currentCenter = bounds.start;
        for (let i = 0; i < rows.length; i++) {
          const hit = rows[i].find((b) => b.key === currentKey);
          if (hit) {
            rowIdx = i;
            currentSide = hit.side;
            currentCenter = (hit.place.start + hit.place.end) / 2;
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
        const sameSide = nextBars.filter((b) => b.side === currentSide);
        target = GanttPresentation.nearestByTime(sameSide.length ? sameSide : nextBars, currentCenter);
      }
      focusTrialBar(target);
      return;
    }
    GanttPresentation.handleBoardHotkeys(event, {
      zoom,
      maxZoom: ZOOM_MAX,
      onZoom: changeZoom,
      onFit: fitZoom,
      onSearch: () => searchInput.current && searchInput.current.focus(),
      onLocate: selected ? () => locateTask(selected, selectedSide) : null,
    });
  }
  function bar(entry) {
    const t = entry.task,
      label = taskLabel(t),
      place = placement.get(entry.key),
      width = place.share * chart.width,
      sev = issueTone(t.issues);
    const barKey = entry.key;
    const prefix = segmentPrefix(entry);
    const rangeText = WorkbenchFormat.rangeParts(entry.start, entry.end).text;
    const execLine = entryExecutorLine(entry, name);
    const lines = GanttPresentation.taskLines(
      {
        sequence: t.sequence,
        process: t.process_label,
        batch: t.batch_id,
        piece: pieceLabel(t),
        resource: ArrangementExecutor.summary(
          t.source,
          t.supplier_label,
          GanttPresentation.laneResource(view, (kind) => entryResource(entry, kind, name)),
        ),
      },
      view,
      width,
    );
    return (
      <button
        key={barKey}
        type="button"
        className={
          'tt-bar' +
          (sev === 'blocker' ? ' conflict' : sev === 'warning' ? ' warning' : '') +
          (t.locked ? ' locked' : '')
        }
        data-task-ref={t.task_ref}
        data-trial-side="current"
        data-trial-bar-key={barKey}
        data-trial-seg-index={entry.segIndex !== null ? entry.segIndex : undefined}
        data-trial-seg-role={entry.seg ? entry.seg.role : undefined}
        data-issue-tone={sev || undefined}
        aria-label={'安排时段 ' + label + (prefix ? '，' + prefix + rangeText : '')}
        aria-pressed={selected === t.task_ref && selectedSide === 'current'}
        title={
          label +
          (prefix ? '\n' + prefix + rangeText : '') +
          '\n工序数量 ' +
          U.number(t.quantity) +
          ' · 批次数量 ' +
          U.number(t.batch_quantity) +
          '\n' +
          execLine +
          (prefix ? '' : '\n' + rangeText)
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
  function baselineBar(entry) {
    const t = entry.task,
      label = taskLabel(t),
      originalRange = WorkbenchFormat.rangeParts(entry.start, entry.end),
      prefix = segmentPrefix(entry),
      execLine = entryExecutorLine(entry, name);
    return (
      <button
        key={entry.key}
        type="button"
        className="tt-baseline"
        data-baseline-ref={t.task_ref}
        data-trial-side="original"
        data-trial-bar-key={entry.key}
        data-trial-seg-index={entry.segIndex !== null ? entry.segIndex : undefined}
        data-trial-seg-role={entry.seg ? entry.seg.role : undefined}
        aria-pressed={selected === t.task_ref && selectedSide === 'original'}
        style={placement.get(entry.key).style}
        onFocus={() => {
          focusedBarRef.current = entry.key;
        }}
        onClick={() => onInspect(t.task_ref, { side: 'original' })}
        aria-label={'原安排 ' + label + '，' + prefix + originalRange.text}
        title={'原安排 ' + label + '\n' + execLine + '\n' + prefix + originalRange.text}
      />
    );
  }
  return (
    <section
      className="tt-gantt"
      aria-label="试调甘特"
      data-printing={printing || undefined}
      onKeyDown={onBoardKeyDown}
    >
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
        <Search
          ref={searchInput}
          aria-label="搜索试调工序"
          placeholder="批次、工序、资源或外协供应商"
          maxLength={SEARCH_MAX_LENGTH}
          value={query}
          onChange={(e) => setQuery(e.target.value)}
        />
        <TimelineZoom zoom={zoom} max={ZOOM_MAX} scope="试调" onZoom={changeZoom} onFit={fitZoom} />
        <U.Button
          icon="locate"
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
          ref={detailsToggle}
          icon={detailsOpen ? 'panel-right-close' : 'panel-right-open'}
          aria-expanded={detailsOpen}
          aria-controls={detailsOpen ? 'trial-gantt-detail' : undefined}
          onClick={onToggleDetails}
        >
          详情
        </U.Button>
      </div>
      {hiddenSelectedTask && (
        <div className="tt-notice" role="status">
          <span>选中工序在当前筛选范围外。</span>
          <U.Button icon="locate" onClick={() => locateTask(selected, selectedSide)}>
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
                      icon="chevron-right"
                      aria-expanded={false}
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
              label = taskLabel(r.t);
            const showHeader = i === 0 || visible[i - 1].group !== r.group || visible[i - 1].kind === 'collapsed';
            const rowSelected =
              selected === r.t.task_ref &&
              (selectedSide === 'original' ? r.originalBars.length > 0 : r.currentBars.length > 0);
            return (
              <React.Fragment key={r.rowKey}>
                {showHeader && (
                  <div className="tt-group" data-trial-group={r.group}>
                    <div className="tt-group-head">
                      <span>{r.groupLabel}</span>
                      {r.collapsibleGroup && (
                        <U.Button
                          icon="chevron-down"
                          aria-expanded={true}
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
                      label + '\n工序数量 ' + U.number(r.t.quantity) + ' · 批次数量 ' + U.number(r.t.batch_quantity)
                    }
                  >
                    <strong>
                      {r.t.sequence} {r.t.process_label}
                    </strong>
                    <small>
                      {r.t.batch_id} · {pieceLabel(r.t)}
                      {r.ghost
                        ? view === 'batch'
                          ? ' · 原安排'
                          : view === 'operator'
                            ? ' · 原人员'
                            : ' · 原设备'
                        : ''}
                    </small>
                    {printing && r.currentBars.length > 0 && (
                      <small data-trial-print-current>{printSideSummary(r.currentBars, name)}</small>
                    )}
                    {printing && r.originalBars.length > 0 && (
                      <small data-trial-print-original>原安排：{printSideSummary(r.originalBars, name)}</small>
                    )}
                  </button>
                  <div className="tt-track" onClick={(event) => onTrackClick(event, r)}>
                    {axis.ticks.map((tick) => (
                      <i key={tick.at} className="tt-gridline" style={{ left: (tick.x / axisWidth) * 100 + '%' }} />
                    ))}
                    {r.currentBars.map((entry) =>
                      entry.kind === 'point'
                        ? pointMarker(entry)
                        : entry.kind === 'zero_actual'
                          ? zeroActualMarker(entry)
                          : bar(entry),
                    )}
                    {r.originalBars.map((entry) => (entry.kind === 'point' ? pointMarker(entry) : baselineBar(entry)))}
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
          <span>
            <i className="wb-gantt-point-swatch" aria-hidden="true" />
            零工时工序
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
export { TrialGantt };
export default TrialGantt;
