import React from './shared/runtime/react.js';
import M from './ActualGanttModel.js';
import C from './ActualGanttContract.js';
import W from './ActualGanttWindow.js';
import ResourceControls, { Button, ErrorBox, Modal } from './ResourceControls.jsx';
import { Toolbar, Range, Chain } from './ActualGanttControls.jsx';
import APSPlanAPI from './PlanAPI.js';
import PlanSelectionModel from './PlanSelectionModel.js';
import ActualGanttAPI from './ActualGanttAPI.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchCaption from './WorkbenchCaption.jsx';
import GanttGraph from './GanttGraph.js';
import SegmentLaneModel from './SegmentLaneModel.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import GanttPresentation from './GanttPresentation.js';
import GanttViewport from './GanttViewport.js';
import APSWorkbenchTransport from './shared/network/transport.js';
import WorkbenchControls from './WorkbenchControls.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import GanttGraphLayer from './GanttGraphLayer.jsx';
import GanttPresentationUI from './GanttPresentationUI.jsx';
import ActualGanttRows from './ActualGanttRows.jsx';
import GanttRouteList from './GanttRouteList.jsx';
import { failure, ref48 } from './shared/contract/kit.js';
import { useQuery } from './shared/session/query.js';
import { useAsyncAction } from './shared/session/async-action.js';
import { useDetailStack } from './shared/ui/detail-stack.js';

function savedView(value) {
  if (value === undefined) return null;
  const object = (item) => item !== null && typeof item === 'object' && !Array.isArray(item);
  const valid =
    object(value) &&
    object(value.view) &&
    object(value.position) &&
    Number.isFinite(value.zoom) &&
    value.zoom >= 1 &&
    value.zoom <= 1024;
  if (!valid) throw failure('现场实际甘特的查看状态无效，请重新打开。');
  const v = value.view;
  // “剩余安排预计晚完成”筛选已随剩余安排退役：浏览器里记住的旧查看状态按全部工序恢复，不让旧状态卡住首屏；其他未知筛选照常拒绝。
  const late = v.late === 'forecastLate' ? 'all' : v.late;
  const feedback = v.feedback === undefined ? 'all' : v.feedback;
  if (
    !Object.prototype.hasOwnProperty.call(M.views, v.mode) ||
    !Object.prototype.hasOwnProperty.call(M.lateLabels, late) ||
    !Object.prototype.hasOwnProperty.call(M.feedbackLabels, feedback) ||
    typeof v.query !== 'string' ||
    v.query.length > 200 ||
    !['onlySelected', 'details', 'chain'].every((key) => typeof v[key] === 'boolean') ||
    !object(v.collapsed) ||
    !Object.values(v.collapsed).every((item) => typeof item === 'boolean') ||
    !Number.isFinite(value.position.centerAt) ||
    !Number.isFinite(value.position.windowSpan) ||
    value.position.windowSpan <= 0 ||
    !Number.isFinite(value.position.top) ||
    value.position.top < 0
  )
    throw failure('现场实际甘特的查看状态无效，请重新打开。');
  return late === v.late && feedback === v.feedback ? value : { ...value, view: { ...v, late, feedback } };
}
// 顶层键集与 return_to 已由 WorkbenchNavigation.admit 按受控导航声明准入；查看范围只在 scope 里，这里核对范围与定位取值。
function initial(context) {
  const input = { ...context.scope },
    scope = {};
  const taskRef = context.task_ref;
  const allowed = [
    'plan_ref',
    'source',
    'range_start',
    'range_end',
    'plan_finish_date_from',
    'plan_finish_date_to',
    'resource_type',
    'resource_ref',
    'batch_ids',
    'task_ref',
    'query',
    'focus',
    'as_of',
    'snapshot_ref',
    'kind',
    'baseline_ref',
  ];
  let issue = Object.keys(input).some((key) => !allowed.includes(key)) ? '查询条件无效，请清除筛选后重试。' : null;
  if (input.baseline_ref && input.baseline_ref !== (context.plan_ref || input.plan_ref))
    issue = '现场实际甘特以所选计划为对比基准，请核对计划版本。';
  if (input.query !== undefined && (typeof input.query !== 'string' || input.query.length > 200))
    issue = '来源搜索条件无效。';
  if (taskRef !== undefined && taskRef !== null && !ref48(taskRef)) issue = '来源任务编号无效，请从来源页面重新打开。';
  if (context.report_ref !== undefined && !ref48(context.report_ref))
    issue = '来源报工单号无效，请从现场记录重新打开。';
  if (context.report_ref !== undefined && !ref48(taskRef)) issue = '报工关联的任务资料缺失，请刷新后重选。';
  for (const key of [
    'plan_ref',
    'source',
    'range_start',
    'range_end',
    'plan_finish_date_from',
    'plan_finish_date_to',
    'resource_type',
    'resource_ref',
    'batch_ids',
    'task_ref',
  ])
    if (input[key] !== undefined && input[key] !== null && input[key] !== '') scope[key] = input[key];
  if (context.plan_ref) scope.plan_ref = context.plan_ref;
  if (
    !context.actual_view &&
    taskRef !== undefined &&
    taskRef !== null &&
    !scope.task_ref &&
    Object.keys(scope).every((key) => key === 'plan_ref' || key === 'source' || key === 'task_ref')
  )
    scope.task_ref = taskRef;
  if (!issue && !scope.plan_ref && !context.actual_view && taskRef !== undefined && taskRef !== null)
    issue = '来源范围缺少计划，请选择计划。';
  let persisted = null;
  try {
    persisted = savedView(context.actual_view);
  } catch (failure) {
    issue = failure.message;
  }
  // 查看状态里不存所选工序与报工：它们属于所看的那一版计划，作为 entry 放在顶层 task_ref / report_ref（只在当前历史条目与返回链里），恢复时叠回；
  // 没有所选时“只看选中”随之复位（侧栏记忆只有查看状态、没有所选）。
  if (persisted)
    persisted = {
      ...persisted,
      view: {
        ...persisted.view,
        selected: taskRef === undefined ? null : taskRef,
        report: context.report_ref === undefined ? null : context.report_ref,
        onlySelected: persisted.view.onlySelected && Boolean(taskRef),
      },
    };
  if (!issue) {
    try {
      C.scope(scope);
    } catch (failure) {
      issue = failure.message;
    }
  }
  return {
    scope,
    issue,
    persisted,
    query: typeof input.query === 'string' ? input.query : '',
    selected: taskRef === undefined ? null : taskRef,
    report: context.report_ref === undefined ? null : context.report_ref,
  };
}
function Content({ onNavigate, initialContext }) {
  const pageLocate = WorkbenchPageContext.usePageLocate();
  const seed = React.useMemo(() => initial(initialContext), []);
  const [scope, setScope] = React.useState(seed.scope),
    [refresh, setRefresh] = React.useState(0),
    [rangeError, setRangeError] = React.useState(null);
  const initialMode = seed.scope.resource_type || 'machine';
  const initialCollapsed = seed.query.trim() && initialMode !== 'batch' ? { external: false } : {};
  const [view, setView] = React.useState(
    seed.persisted
      ? seed.persisted.view
      : {
          mode: initialMode,
          query: seed.query,
          selected: seed.selected,
          report: seed.report,
          late: 'all',
          feedback: 'all',
          collapsed: initialCollapsed,
          onlySelected: false,
          details: false,
          chain: false,
        },
  );
  const [zoom, setZoom] = React.useState(seed.persisted ? seed.persisted.zoom : 1),
    [position, setPosition] = React.useState({ left: 0, top: 0, width: 1000, height: 480 });
  const [hover, setHover] = React.useState(null),
    [pick, setPick] = React.useState(null),
    [exporting, setExporting] = React.useState(false);
  const [chainTarget, setChainTarget] = React.useState(null),
    [cursor, setCursor] = React.useState(null);
  const [locateNotice, setLocateNotice] = React.useState(''),
    [navigationNotice, setNavigationNotice] = React.useState(null);
  const [restore, setRestore] = React.useState(seed.persisted ? seed.persisted.position : null);
  const [chainOpen, setChainOpen] = React.useState(false);
  const [locateSeq, setLocateSeq] = React.useState(0);
  const printing = WorkbenchControls.usePrintLayout();
  const printState = React.useRef(false),
    savedPrintPos = React.useRef(null),
    restorePrintPos = React.useRef(null);
  if (printing && !printState.current) savedPrintPos.current = position;
  if (!printing && printState.current) restorePrintPos.current = savedPrintPos.current;
  printState.current = printing;
  const board = React.useRef(null),
    detailsPanel = React.useRef(null),
    detailBody = React.useRef(null),
    frame = React.useRef(null),
    pending = React.useRef(
      !seed.persisted && seed.selected ? { task: seed.selected, crossPage: pageLocate.locateBoard } : null,
    ),
    focusTargetRef = React.useRef(null);
  const initialJump = React.useRef(!seed.persisted && Boolean(seed.selected));
  // 甘特 + 工序详情两栏的并排预算由布局容器实测（data-detail-stacked），详情自动滚入读同一份结果。
  const detailLayout = React.useRef(null),
    isDetailStacked = useDetailStack(detailLayout, '.wb-gantt-detail-layout');
  const defaultWindowApplied = React.useRef(!!seed.persisted);
  const measuredWidth = React.useRef(null),
    zoomRef = React.useRef(zoom),
    restoreRef = React.useRef(restore),
    modelRef = React.useRef(null);
  const lastPlanRef = React.useRef(seed.scope.plan_ref || null);
  zoomRef.current = zoom;
  restoreRef.current = restore;
  const { labelWidth, viewport } = W.dimensions(position.width);
  const patch = (change) =>
    setView((previous) => {
      const next = { ...previous, ...change };
      if (
        change.query !== undefined &&
        !previous.query.trim() &&
        next.query.trim() &&
        next.mode !== 'batch' &&
        next.collapsed.external !== false
      ) {
        next.collapsed = { ...next.collapsed, external: false };
      }
      return next;
    });
  // 用户在本页主动改侧栏记忆键时解开侧栏锁：查看范围 scope，以及查看状态里的视图模式、搜索与筛选、分组折叠、详情与关键链开关。
  // 缩放、平移、定位和选中工序只动视口与 entry，不解开；单任务钻取态（scope.task_ref）里的局部操作也不解开，
  // 清除来源范围或跟随最新正式计划回到普通态的那一下解开。只在用户事件处理函数里调用：首读、刷新、窗口宽度换算视口与 effect 里都不调用。
  function userEdit() {
    if (!scope.task_ref) pageLocate.unlockSidebar();
  }
  const edit = (change) => {
    userEdit();
    patch(change);
  };
  React.useEffect(() => {
    if (view.details && !pageLocate.locateBoard && detailsPanel.current && isDetailStacked())
      detailsPanel.current.scrollIntoView({ block: 'nearest' });
  }, [view.details]);
  // 只在页内从一道已选工序（或它的一次报工）换到另一项时把详情滚回顶部；从未选中到第一次选中（F5、前进后退、页内返回恢复的所选）不动，
  // 详情的滚动位置归壳层按 data-wb-scroll-key 恢复。与计划详情（PlanDetailsUI TaskDetail）同一口径；详情收起时没有正文可滚。
  const selectionKey = view.selected ? view.selected + ':' + (view.report || '') : '';
  const shownSelection = React.useRef('');
  React.useEffect(() => {
    const previous = shownSelection.current;
    if (!selectionKey) return;
    shownSelection.current = selectionKey;
    // 从展开的关键链定位时保留当前段和键盘焦点所在的滚动位置。
    if (
      previous &&
      previous !== selectionKey &&
      detailBody.current &&
      !document.activeElement?.matches?.('[data-chain-node][aria-current]')
    )
      detailBody.current.scrollTop = 0;
  }, [selectionKey]);
  function collapseDetails() {
    edit({ details: false });
    const button = document.querySelector('[aria-controls="actual-gantt-detail"]');
    if (button) button.focus();
  }
  // 没选计划时（scope.plan_ref 为空）跟随当前最新正式计划：在当次查询内解析最新 plan_ref，叠到已准入的页面范围上作为请求范围读取，
  // 不把解析出的 plan_ref 反写进 scope 或页面记忆；同一模式刷新、换范围期间继续显示上一次读到的甘特，导出只认当前结果。
  const read = useQuery(
    async (signal) => {
      if (seed.issue) throw failure(seed.issue);
      let request = scope;
      if (!scope.plan_ref) {
        const catalog = await APSPlanAPI.catalog({ collection: 'history', size: 1 }, signal);
        const current = PlanSelectionModel.defaultPlan(catalog.data.plans);
        if (!current) throw failure('没有可读取的当前正式计划，请先选择计划。');
        request = { ...scope, plan_ref: current.plan_ref };
      }
      const response = await ActualGanttAPI.load(request, signal);
      if (seed.selected && (scope.task_ref === seed.selected || initialContext.operation_ref)) {
        const item = response.data.items.find((row) => row.task.task_ref === seed.selected);
        if (initialJump.current && scope.task_ref === seed.selected && !item)
          throw failure('当前范围里找不到来源任务，请清除来源范围或从来源页面刷新后重新打开。');
        if (item && initialContext.operation_ref && item.task.operation_ref !== initialContext.operation_ref)
          throw failure('来源工序与所选计划任务不一致，请重新选择工序。');
      }
      if (!signal.aborted) {
        initialJump.current = false;
        const loadedPlanRef = response.data.plan.plan_ref;
        if (lastPlanRef.current && lastPlanRef.current !== loadedPlanRef) {
          defaultWindowApplied.current = false;
          pending.current = null;
          setRestore(null);
          setNavigationNotice(null);
          setView((previous) => ({
            ...previous,
            selected: null,
            report: null,
            onlySelected: false,
            collapsed: previous.query.trim() && previous.mode !== 'batch' ? { external: false } : {},
          }));
        }
        lastPlanRef.current = loadedPlanRef;
      }
      return response;
    },
    [scope, refresh],
    { keep: scope.plan_ref || 'follow_latest' },
  );
  const result = read.result,
    loading = read.loading,
    error = rangeError || read.error;
  const exported = useAsyncAction([result && result.meta.snapshot_ref]);
  React.useEffect(
    () => () => {
      cancelAnimationFrame(frame.current);
    },
    [],
  );
  const displayResult = read.shown;
  const data = displayResult && displayResult.data;
  const captionPlan = !loading && !error && data && data.plan;
  const captionStatus =
    captionPlan &&
    (captionPlan.is_current_official ? WorkbenchTerms.current_official : WorkbenchTerms.historical_official);
  WorkbenchCaption.useCaption(
    captionStatus
      ? {
          reference: captionPlan.plan_ref,
          label: '对照计划',
          name: captionPlan.display_name,
          status: captionStatus,
          version: WorkbenchTerms.plan_version(captionPlan.version),
          range:
            data.scope.plan_finish_date_from && data.scope.plan_finish_date_to
              ? '计划完工 ' + data.scope.plan_finish_date_from + ' 至 ' + data.scope.plan_finish_date_to
              : undefined,
        }
      : null,
  );
  const selectedFilter = view.onlySelected ? view.selected : null;
  const prepared = React.useMemo(() => {
    if (!data) return null;
    const facts = M.prepare(data, displayResult.meta.as_of);
    facts.graph = GanttGraph.create(data.gantt_graph);
    return facts;
  }, [data, displayResult && displayResult.meta.as_of]);
  const grouped = React.useMemo(() => (prepared ? M.groupPrepared(prepared, view.mode) : null), [prepared, view.mode]);
  const visible = React.useMemo(
    () => (grouped ? M.selectPrepared(grouped, view) : null),
    [grouped, view.query, view.late, view.feedback, view.onlySelected, selectedFilter],
  );
  const model = React.useMemo(
    () => (visible ? M.layoutPrepared(visible, view.collapsed, { printing }) : null),
    [visible, view.collapsed, printing],
  );
  modelRef.current = model;
  const stats = React.useMemo(() => (data ? M.metrics(data) : null), [data]);
  const taskIndex = prepared && prepared.taskIndex;
  const focusTarget = React.useMemo(
    () => (result && model ? W.recentFocus(model) : { available: false, label: '定位最近报工' }),
    [result, model],
  );
  const snapshotPosition = model ? W.capture(position, viewport, model, zoom) : null;
  // 页面上下文（快照与返回链同一形状，gamma 导航分类）：查看范围 scope 与查看状态 actual_view 是 keep，进侧栏记忆；所看的计划版本、所选工序与报工
  // 是跨页带来或在这一版里点选的 entry，只放顶层 plan_ref / task_ref / report_ref（侧栏记忆不收），不嵌进 scope 或 actual_view。
  // 本页没有页内固定版本的操作，跨页带来的 plan_ref 一律按 entry，不发布 plan_pinned。跟随最新态不带版本，所选随之不存。
  // 来源任务筛选（scope.task_ref）只随跨页钻取进入、离不开它所在的那版计划：返回链原样带上。筛选生效期间照常写当前历史条目
  // （F5、前进后退恢复到这次钻取里所选的工序与报工）；带着它的快照由壳层的侧栏发布入口拦下，侧栏停在普通态，清掉筛选后照常发布。
  // 查看状态 actual_view.view 只存查看偏好，所选工序与报工只在顶层。
  function pageContext(targetPlanRef = scope.plan_ref) {
    const { plan_ref: _entryPlan, ...viewScope } = scope;
    const { selected: _selected, report: _report, ...keptView } = view;
    return {
      ...(targetPlanRef
        ? {
            plan_ref: targetPlanRef,
            ...(view.selected ? { task_ref: view.selected } : {}),
            ...(view.report ? { report_ref: view.report } : {}),
          }
        : {}),
      scope: { ...viewScope, query: view.query },
      ...(snapshotPosition
        ? {
            actual_view: {
              view: { ...keptView, onlySelected: Boolean(targetPlanRef) && view.onlySelected },
              zoom,
              position: snapshotPosition,
            },
          }
        : {}),
      ...(initialContext.return_to ? { return_to: initialContext.return_to } : {}),
    };
  }
  WorkbenchPageContext.useSnapshot(
    data ? pageContext() : null,
    !!data && !loading && !error && !seed.issue && !restore,
  );
  const measure = () => {
    const node = board.current;
    if (!node || printState.current || window.matchMedia('print').matches) return;
    if (restorePrintPos.current) {
      node.scrollLeft = restorePrintPos.current.left;
      node.scrollTop = restorePrintPos.current.top;
      restorePrintPos.current = null;
    }
    const previousWidth = measuredWidth.current;
    if (
      previousWidth !== null &&
      previousWidth !== node.clientWidth &&
      defaultWindowApplied.current &&
      !restoreRef.current &&
      !pending.current &&
      modelRef.current
    ) {
      const previousViewport = W.dimensions(previousWidth).viewport;
      pending.current = {
        centerTime: GanttViewport.centerTimeAt({
          scrollLeft: node.scrollLeft,
          viewport: previousViewport,
          trackWidth: previousViewport * zoomRef.current,
          start: modelRef.current.start,
          end: modelRef.current.end,
        }),
      };
    }
    measuredWidth.current = node.clientWidth;
    setPosition({ left: node.scrollLeft, top: node.scrollTop, width: node.clientWidth, height: node.clientHeight });
  };
  React.useLayoutEffect(() => {
    if (!board.current) return;
    measure();
    const resize = new ResizeObserver(measure);
    resize.observe(board.current);
    return () => resize.disconnect();
  }, [data]);
  const width = viewport * zoom;
  const renderWidth = printing ? GanttPresentation.PRINT_WIDTH : width;
  const renderLeft = printing ? 0 : position.left;
  const renderViewport = printing ? renderWidth : viewport;
  const dense = Boolean(data && data.task_count >= 1000);
  function applyFocusTarget(target) {
    if (!model) return;
    setLocateNotice('');
    const groupIds = model.groups.map((g) => g.id);
    const needExpand = Boolean(
      target.groupId &&
        SegmentLaneModel.isGroupCollapsed(target.groupId, {
          mode: view.mode,
          groupIds,
          collapsed: view.collapsed,
          printing,
        }),
    );
    pending.current = {
      centerTime: target.centerTime,
      focusTask: target.taskRef || null,
      focusReport: target.reportRef || null,
      focusGroup: needExpand ? target.groupId : null,
      revealPage: true,
    };
    if (needExpand) patch({ collapsed: { ...view.collapsed, [target.groupId]: false } });
    setZoom(target.zoom);
    if (!needExpand && target.zoom === zoom && board.current) {
      const node = board.current;
      node.scrollLeft = GanttViewport.scrollLeftForCenterTime({
        centerTime: target.centerTime,
        viewport,
        trackWidth: width,
        start: model.start,
        end: model.end,
      });
      const focusRow =
        (target.reportRef && model.reportLocations.get(target.reportRef)) ||
        (target.taskRef && model.locations.get(target.taskRef)) ||
        null;
      if (focusRow)
        node.scrollTop = GanttViewport.scrollTopForRow({ rowTop: focusRow.top, viewportHeight: node.clientHeight });
      if (!printing) GanttViewport.revealBoardInPage(node);
      pending.current = null;
      measure();
    }
  }
  React.useLayoutEffect(() => {
    const node = board.current;
    if (!node || !model || loading || printing) return;
    if (!defaultWindowApplied.current) {
      defaultWindowApplied.current = true;
      const next = W.initial(model);
      if (!pending.current) {
        const groupIds = model.groups.map((g) => g.id);
        const needExpand = Boolean(
          next.groupId &&
            view.collapsed[next.groupId] === undefined &&
            SegmentLaneModel.isGroupCollapsed(next.groupId, {
              mode: view.mode,
              groupIds,
              collapsed: view.collapsed,
              printing,
            }),
        );
        pending.current = {
          centerTime: next.centerTime,
          focusTask: next.taskRef || null,
          focusReport: next.reportRef || null,
          focusGroup: needExpand ? next.groupId : null,
        };
        if (needExpand) {
          patch({ collapsed: { ...view.collapsed, [next.groupId]: false } });
          setZoom(next.zoom);
          return;
        }
      }
      setZoom(next.zoom);
      if (next.zoom !== zoom) return;
    }
    // Restore only after the measured width is rendered; the initial width can clamp scrollLeft.
    if (restore && position.width !== node.clientWidth) {
      measure();
      return;
    }
    if (restore) {
      const nextZoom = W.restoreZoom(restore, model);
      if (nextZoom !== zoom) {
        setZoom(nextZoom);
        return;
      }
      node.scrollLeft = W.restoreLeft(restore, viewport, model, zoom);
      node.scrollTop = restore.top;
      setRestore(null);
    }
    if (pending.current) {
      if (pending.current.crossPage && (!result || result !== displayResult || !pageLocate.scrollRestored)) return;
      if (pending.current.task) {
        const targetReport = pending.current.report !== undefined ? pending.current.report : view.report;
        const reportRow = model.reportLocations.get(targetReport);
        const laneRow = pending.current.lane
          ? model.laneLocations.get(pending.current.task)?.get(pending.current.lane)
          : null;
        const row =
          reportRow && reportRow.item.task.task_ref === pending.current.task
            ? reportRow
            : pending.current.lane
              ? laneRow
              : model.locations.get(pending.current.task);
        if (!row && taskIndex.has(pending.current.task)) {
          const fact = taskIndex.get(pending.current.task);
          const targetReportFact = targetReport ? fact.reportIndex.get(targetReport) : null;
          const targetGroupId =
            pending.current.lane !== undefined
              ? pending.current.lane
              : targetReportFact
                ? M.taskLaneId(fact, view.mode, targetReportFact)
                : M.taskLaneId(fact, view.mode);
          const needExpand = SegmentLaneModel.isGroupCollapsed(targetGroupId, {
            mode: view.mode,
            groupIds: model.groups.map((g) => g.id),
            collapsed: view.collapsed,
            printing,
          });
          const relax = !model.shownRefs.has(pending.current.task) ? M.relaxFilters(fact, view) : null;
          if (needExpand || (relax && Object.keys(relax).length > 0)) {
            patch({
              ...(needExpand ? { collapsed: { ...view.collapsed, [targetGroupId]: false } } : {}),
              ...relax,
            });
            return;
          }
        }
        if (row) {
          const fact = model.taskIndex.get(pending.current.task),
            report = fact.reportIndex.get(targetReport);
          const at =
            pending.current.at !== undefined
              ? pending.current.at
              : report && Number.isFinite(report.start)
                ? report.start
                : fact.baseline.start;
          node.scrollTop = GanttViewport.scrollTopForRow({ rowTop: row.top, viewportHeight: node.clientHeight });
          node.scrollLeft = Math.max(0, ((at - model.start) / (model.end - model.start)) * width - viewport / 3);
          if (pending.current.revealPage || pending.current.crossPage) GanttViewport.revealBoardInPage(node);
        }
        if (pending.current.crossPage) pageLocate.consumeLocateBoard();
      } else if (pending.current.centerTime !== undefined) {
        if (
          pending.current.focusGroup &&
          SegmentLaneModel.isGroupCollapsed(pending.current.focusGroup, {
            mode: view.mode,
            groupIds: model.groups.map((g) => g.id),
            collapsed: view.collapsed,
            printing,
          })
        )
          return;
        node.scrollLeft = GanttViewport.scrollLeftForCenterTime({
          centerTime: pending.current.centerTime,
          viewport,
          trackWidth: width,
          start: model.start,
          end: model.end,
        });
        const focusRow =
          (pending.current.focusReport && model.reportLocations.get(pending.current.focusReport)) ||
          (pending.current.focusTask && model.locations.get(pending.current.focusTask)) ||
          null;
        if (focusRow) {
          node.scrollTop = GanttViewport.scrollTopForRow({ rowTop: focusRow.top, viewportHeight: node.clientHeight });
        }
        if (pending.current.revealPage) GanttViewport.revealBoardInPage(node);
      }
      pending.current = null;
    }
    measure();
  }, [width, model, restore, position.width, loading, printing, locateSeq, result, pageLocate.scrollRestored]);
  React.useLayoutEffect(() => {
    const target = focusTargetRef.current;
    if (!target || !board.current || !model || printing) return;
    const row = model.rows.find((r) => r.key === target.rowKey);
    if (!row) return;
    const isDenseRow = dense || row.marks.length > 50;
    const selector = isDenseRow
      ? '[data-actual-canvas-row="' + target.rowKey + '"]'
      : '[data-actual-focus-key="' + target.rowKey + '::' + target.markKey + '"]';
    const node = board.current.querySelector(selector);
    if (node) {
      focusTargetRef.current = null;
      node.focus({ preventScroll: true });
    }
  }, [cursor, position, model, dense, printing]);
  React.useEffect(() => {
    setHover(null);
    setChainTarget(null);
    setPick(null);
  }, [view, position.top, position.left]);
  React.useEffect(() => {
    setCursor(null);
  }, [view.mode, view.query, view.late, view.feedback, view.onlySelected, data]);
  // 定位失败只对本次读取、当前筛选和选中项有效。换范围或刷新时保留的旧图不能产生新提示。
  React.useLayoutEffect(() => {
    setLocateNotice('');
  }, [result, visible, view.selected, view.report]);
  // 计划甘特的确认提示连同跳转目标在点击时算定；范围（换范围、刷新）、选中工序或搜索词一变，旧提示就作废。
  React.useEffect(() => {
    setNavigationNotice(null);
  }, [scope, view.selected, view.query]);
  function moveFocusTo(row, mark) {
    focusTargetRef.current = { rowKey: row.key, markKey: mark.key };
    setCursor({ rowKey: row.key, markKey: mark.key });
    const node = board.current;
    if (!node || !model || printing) return;
    const viewHeight = Math.max(0, node.clientHeight - 52);
    if (row.top < node.scrollTop || row.top + row.height > node.scrollTop + viewHeight) {
      node.scrollTop = GanttViewport.scrollTopForRow({ rowTop: row.top, viewportHeight: node.clientHeight });
    }
    const box = W.markBox(mark, model, width);
    if (box.hitLeft < node.scrollLeft + 12 || box.hitLeft + box.hitWidth > node.scrollLeft + viewport - 12) {
      node.scrollLeft = Math.max(0, box.hitLeft - Math.max(12, (viewport - box.hitWidth) / 2));
    }
    measure();
  }
  function stepMark(event, row, markIndex) {
    if (!model) return;
    const next = GanttPresentation.stepIndex(event.key, markIndex, row.marks.length);
    if (next !== undefined) {
      event.preventDefault();
      event.stopPropagation();
      setHover(null);
      moveFocusTo(row, row.marks[next]);
      return;
    }
    if (event.key === 'ArrowUp' || event.key === 'ArrowDown') {
      const rowIndex = model.rows.indexOf(row);
      const nextRow = GanttPresentation.adjacentRow(
        model.rows,
        rowIndex,
        event.key === 'ArrowDown' ? 1 : -1,
        (r) => r.kind === 'actual' && r.marks.length > 0,
      );
      if (!nextRow) return;
      event.preventDefault();
      event.stopPropagation();
      const currentMark = row.marks[Math.max(0, markIndex)];
      const center = currentMark ? (currentMark.start + currentMark.end) / 2 : model.start;
      setHover(null);
      moveFocusTo(nextRow, GanttPresentation.nearestByTime(nextRow.marks, center));
    }
  }
  function zoomTo(next) {
    if (model) {
      pending.current = {
        centerTime: GanttViewport.centerTimeAt({
          scrollLeft: board.current ? board.current.scrollLeft : position.left,
          viewport,
          trackWidth: width,
          start: model.start,
          end: model.end,
        }),
      };
    }
    setZoom(Math.max(1, Math.min(1024, next)));
  }
  function fitView() {
    pending.current = model ? { centerTime: (model.start + model.end) / 2 } : null;
    setZoom(1);
    pan(0);
  }
  function focusRecent() {
    if (!focusTarget || !focusTarget.available) return;
    applyFocusTarget(focusTarget);
  }
  const canLocateSelected = Boolean(result && view.selected && taskIndex.has(view.selected));
  function zoomKeys(event) {
    if (
      !event.defaultPrevented &&
      !event.ctrlKey &&
      !event.metaKey &&
      !event.altKey &&
      !(event.target && event.target.closest && event.target.closest('input,textarea,select,[role=dialog]')) &&
      (event.key === 'l' || event.key === 'L') &&
      canLocateSelected
    ) {
      event.preventDefault();
      locate();
      return;
    }
    const action = ResourceControls.timelineZoomKey(event);
    if (!action) return;
    event.preventDefault();
    if (action === 'fit') fitView();
    else zoomTo(ResourceControls.timelineZoomStep(zoom, action === 'in' ? 1 : -1, 1024));
  }
  function pan(left) {
    if (board.current) {
      board.current.scrollLeft = Math.max(0, left);
      measure();
    }
  }
  function locate(taskRef = view.selected, segIndex = null, { critical = false } = {}) {
    if (!result) return;
    if (!taskIndex.has(taskRef)) {
      setLocateNotice('这道工序不在当前日期、资源或批次范围内，请调整范围后定位。');
      return;
    }
    const fact = taskIndex.get(taskRef);
    let targetReport = taskRef === view.selected ? view.report : null;
    let laneId = null;
    let targetAt = null;
    if (segIndex !== null || critical) {
      const node = graph.nodes.get(taskRef);
      const parts = M.criticalParts(node);
      const part = segIndex !== null ? parts[segIndex] : parts.length === 1 ? parts[0] : null;
      if (segIndex !== null && !part) {
        setLocateNotice('关键链对应的分段不存在，无法定位。');
        return;
      }
      if ((part && part.kind === 'report') || (!part && node && node.basis_kind === 'execution_seed')) {
        const reportRef = part ? part.report_ref : node.entry_report_ref;
        const reportFact = fact.reportIndex.get(reportRef);
        if (!reportFact) {
          setLocateNotice('关键链对应的历史报工已撤销或不在当前记录中，无法定位到该段报工。');
          return;
        }
        if (!reportFact.mark) {
          setLocateNotice('关键链对应的报工缺少实际开工时间，当前甘特无对应标记可定位。');
          return;
        }
        targetReport = reportRef;
        if (part) targetAt = part.startMs;
        laneId = M.taskLaneId(fact, view.mode, reportFact);
      } else if (part) {
        targetReport = null;
        targetAt = part.startMs;
        laneId = M.partLane(part, view.mode, node.batch_id, M.isExternal(fact.item));
        const targetGroup = grouped.groups.find((g) => g.id === laneId);
        if (!targetGroup || !targetGroup.members.has(taskRef)) {
          setLocateNotice('关键链对应的计划安排在当前甘特中无对应记录，无法定位。');
          return;
        }
      } else if (node && node.basis_kind === 'group_actual_derived') {
        setLocateNotice('合并外协工序在当前甘特中无对应可定位的记录，无法定位。');
        return;
      }
    }
    setLocateNotice('');
    const targetReportFact = targetReport ? fact.reportIndex.get(targetReport) : null;
    const targetGroupId =
      laneId !== null
        ? laneId
        : targetReportFact
          ? M.taskLaneId(fact, view.mode, targetReportFact)
          : M.taskLaneId(fact, view.mode);
    const collapsed =
      view.collapsed[targetGroupId] === false ? view.collapsed : { ...view.collapsed, [targetGroupId]: false };
    const relax = !model.shownRefs.has(taskRef) ? M.relaxFilters(fact, view) : null;
    // locate 只由用户事件调用（工具栏定位、L 键、定位报工、工艺路线与关键链）；为露出工序放宽搜索或筛选改的是侧栏记忆键，
    // 与手改筛选同一规则解锁。入口与恢复定位在 effect 里按 pending 放宽，不经这里。
    if (relax && Object.keys(relax).length > 0) userEdit();
    pending.current = {
      task: taskRef,
      report: targetReport,
      revealPage: true,
      ...(laneId !== null && targetReport === null ? { lane: laneId } : {}),
      ...(targetAt !== null ? { at: targetAt } : {}),
    };
    patch({ selected: taskRef, report: targetReport, collapsed, ...relax });
    setLocateSeq((n) => n + 1);
  }
  function closeExport() {
    exported.cancel();
    setExporting(false);
  }
  // next 是范围表单按当前页面范围拼好的新范围：所看的计划随表单原样带着（跟随态没有），准入在这里做一次。
  function apply(next) {
    try {
      const nextScope = C.scope(next);
      // 应用后仍带来源任务筛选是钻取态里的局部改范围；清除来源范围或普通态改范围才解开侧栏锁。
      if (!nextScope.task_ref) pageLocate.unlockSidebar();
      closeExport();
      // 换范围放弃还没完成的入口定位，入口的跨页定位随之放弃。
      if (pageLocate.locateBoard) pageLocate.consumeLocateBoard();
      initialJump.current = false;
      defaultWindowApplied.current = false;
      pending.current = null;
      setRestore(null);
      setScope(nextScope);
      setRangeError(null);
      exported.clear();
    } catch (failure) {
      setRangeError(failure);
    }
  }
  function returnToCurrentOfficial() {
    pageLocate.unlockSidebar();
    closeExport();
    if (pageLocate.locateBoard) pageLocate.consumeLocateBoard();
    initialJump.current = false;
    defaultWindowApplied.current = false;
    pending.current = null;
    setRestore(null);
    setNavigationNotice(null);
    setRangeError(null);
    exported.clear();
    setView((previous) => ({
      ...previous,
      selected: null,
      report: null,
      onlySelected: false,
      ...(isHistoricalPlan
        ? { collapsed: previous.query.trim() && previous.mode !== 'batch' ? { external: false } : {} }
        : {}),
    }));
    setScope((current) => {
      const next = { ...current };
      delete next.plan_ref;
      delete next.task_ref;
      return next;
    });
  }
  // 已有读出的甘特时按当前视口位置恢复，接管待定位；首次没读出甘特时刷新重试保留入口的待定位（含跨页定位）。
  function reload({ keepExport = false } = {}) {
    exported.reset();
    if (!keepExport) setExporting(false);
    if (snapshotPosition) {
      setRestore(snapshotPosition);
      pending.current = null;
    }
    setNavigationNotice(null);
    setRefresh((n) => n + 1);
    setRangeError(null);
  }
  function select(item, report, { openDetails = true } = {}) {
    setLocateNotice('');
    patch({
      selected: item.task.task_ref,
      report: report ? report.report_ref : null,
      ...(openDetails ? { details: true } : {}),
    });
  }
  const selectedFact = taskIndex && taskIndex.get(view.selected),
    selected = selectedFact && selectedFact.item;
  const report = selectedFact && view.report ? selectedFact.reportIndex.get(view.report)?.report || null : null;
  const selectedLines = React.useMemo(
    () =>
      view.details && selected && model
        ? M.describe(selected, model.labels, report).map((line, i) => <p key={i}>{line}</p>)
        : null,
    [view.details, selected, model && model.labels, report],
  );
  const reportOptions = React.useMemo(
    () =>
      view.details && selected
        ? selected.execution.reports.map((r) => (
            <option key={r.report_ref} value={r.report_ref}>
              {r.report_no}
            </option>
          ))
        : null,
    [view.details, selected && selected.execution.reports],
  );
  const gapReportButtons = React.useMemo(
    () =>
      view.details && selectedFact
        ? selectedFact.gapReports.map((row) => (
            <Button key={row.report_ref} icon="search" onClick={() => patch({ report: row.report_ref })}>
              查看待补报工 {row.report_no}
            </Button>
          ))
        : null,
    [view.details, selectedFact && selectedFact.gapReports],
  );
  function pickOption(row, mark) {
    const t = row.item.task;
    if (mark.report) {
      return {
        key: row.key + '::' + mark.key,
        item: { row, mark },
        label: mark.report.report_no + ' · ' + t.batch_id + ' · ' + t.sequence + ' ' + t.process_label,
        detail: mark.report.actual_end
          ? WorkbenchFormat.compactRange(mark.report.actual_start, mark.report.actual_end)
          : M.time(mark.report.actual_start) + '（结束未填写）',
      };
    }
    return {
      key: row.key + '::' + mark.key,
      item: { row, mark },
      label: '原计划 · ' + t.batch_id + ' · ' + t.sequence + ' ' + t.process_label,
      detail: WorkbenchFormat.compactRange(t.start, t.end),
    };
  }
  function openOverlap({ row, marks, x, y, trigger }) {
    setHover(null);
    setPick({ x, y, trigger, options: marks.map((mark) => pickOption(row, mark)) });
  }
  const hoverTip = React.useMemo(() => {
    if (!hover || !model) return '';
    if (hover.marks)
      return GanttPresentation.overlapText(
        hover.marks.length,
        hover.marks.slice(0, 3).map((mark) => pickOption(hover.row, mark)),
      );
    return hover.title || M.describe(hover.item, model.labels, hover.report).join('\n');
  }, [hover, model && model.labels]);
  const graph = prepared && prepared.graph;
  const targetRef = (chainTarget && chainTarget[0]) || view.selected;
  const active = React.useMemo(
    () => (graph ? GanttGraph.selection(graph, { enabled: view.chain, targetRef }) : null),
    [graph, view.chain, targetRef],
  );
  const graphLocations = React.useMemo(() => (model ? M.graphLocations(model, graph) : null), [model, graph]);
  const locationIndex = React.useMemo(
    () => (graphLocations ? GanttGraph.locationIndex(graphLocations) : null),
    [graphLocations],
  );
  // 行坐标从 52px 吸顶时间轴下方算起：可见行是 [scrollTop, scrollTop + 视口高 - 52)；打印态完整铺开零裁剪。
  const geometry = React.useMemo(
    () =>
      model
        ? GanttGraph.paths(
            active,
            model,
            renderWidth,
            {
              top: printing ? 0 : position.top,
              height: printing ? model.height : position.height - 52,
              left: renderLeft,
              width: renderViewport,
            },
            { locationIndex, actualBars: true },
          )
        : null,
    [
      active,
      model,
      renderWidth,
      printing,
      position.top,
      position.left,
      position.height,
      renderLeft,
      renderViewport,
      locationIndex,
    ],
  );
  const printRowPaths = React.useMemo(() => {
    if (!printing || !model || !geometry || !model.rows.length) return null;
    const buckets = GanttGraphLayer.bucketPaths(
      geometry.paths,
      model.rows.map((row) => ({ top: row.top, bottom: row.top + row.height })),
    );
    return new Map(model.rows.map((row, index) => [row.key, buckets[index]]));
  }, [printing, model, geometry]);
  const axis = React.useMemo(
    () =>
      model
        ? GanttPresentation.axis({
            start: model.start,
            end: model.end,
            width: renderWidth,
            left: renderLeft,
            viewport: renderViewport,
          })
        : null,
    [model && model.start, model && model.end, renderWidth, renderLeft, renderViewport],
  );
  function clearTarget() {
    setHover(null);
    setChainTarget(null);
    patch({ selected: null, report: null, onlySelected: false });
  }
  const hoverMark = (value) => {
    setHover(value);
    setChainTarget(value && value.item ? [value.item.task.task_ref] : null);
  };
  const exportOptions = () => ({
    snapshot_ref: result.meta.snapshot_ref,
    format: 'csv',
    local_query: view.query.trim(),
    late_filter: view.late,
    feedback_filter: view.feedback,
    ...(view.onlySelected ? { selected_task_ref: view.selected } : {}),
  });
  const exportStale = Boolean(result && exported.error && exported.error.code === 'snapshot_stale');
  function download() {
    if (exported.busy || exportStale || !result) return;
    const exportScope = scope.plan_ref ? scope : { ...scope, plan_ref: result.data.plan.plan_ref };
    const options = exportOptions();
    return exported.run(async (signal, isCurrent) => {
      const output = await ActualGanttAPI.export(exportScope, options, signal);
      if (!isCurrent()) return;
      APSWorkbenchTransport.saveBlob(output.filename, output.blob);
      setExporting(false);
      return WorkbenchTerms.download_started(output.filename);
    });
  }
  function returnTarget() {
    return { view: 'fieldgantt', context: pageContext(scope.plan_ref || (result && result.data.plan.plan_ref)) };
  }
  // 跨页定位只认当前范围的读取结果 result：换范围的读取进行中（result 为 null，屏上是上一范围的过渡图），
  // 旧图上的选中工序不拼进新范围，现场记录和计划甘特都只按新范围打开。
  // 定位与搜索词只带一样，和 openPlan 相同：所选工序落在当前搜索里就只带定位、不带搜索词；没有可定位的工序（未选中或不在搜索里）时才带非空搜索词。
  // 有可定位的工序时，现场记录按（计划、任务、工序）在整份计划里定位它，范围只带计划：这里按计划基准筛的完工日期、资源等条件，
  // 和现场记录按排程行定位的口径不同，带过去会把要定位的工序筛掉；原实际甘特的完整筛选留在 return_to 里，返回时照原样恢复。
  function locatedTask() {
    const query = view.query.trim().toLowerCase();
    return result && selectedFact && selectedFact.search.includes(query) ? selectedFact.item.task : null;
  }
  function openField() {
    const task = locatedTask();
    const targetPlanRef = scope.plan_ref || (result && result.data.plan.plan_ref);
    if (task) {
      onNavigate('field', {
        plan_ref: targetPlanRef,
        task_ref: task.task_ref,
        operation_ref: task.operation_ref,
        scope: { plan_ref: targetPlanRef },
        return_to: returnTarget(),
      });
      return;
    }
    const destinationScope = { ...scope, ...(view.query ? { query: view.query } : {}) };
    // Actual uses [] for all batches; Field represents that scope by omission.
    if (destinationScope.batch_ids !== undefined && destinationScope.batch_ids.length === 0)
      delete destinationScope.batch_ids;
    delete destinationScope.task_ref;
    onNavigate('field', {
      ...(scope.plan_ref ? { plan_ref: scope.plan_ref } : {}),
      scope: destinationScope,
      return_to: returnTarget(),
    });
  }
  // 正式计划甘特按计划排程时段读取：未选中具体工序时透传当前时段，完工日期、资源和非空批次带不过去；
  // 选中了具体工序时，原计划基准时段可能不包含所选正式版里已移至后续完工日的执行种子，因此不带 range_start/range_end，提示后按完整计划打开并定位所选工序。
  // 有选中工序时只带定位、不带搜索词（计划页定位即清空搜索）；空 batch_ids 表示全部批次，不算受限。
  // 跳转目标在点击时一次算定，确认提示与它一起保存：确认只打开提示里说的那个目标，不等读取完成后重算。
  function openPlan() {
    const task = locatedTask(),
      located = task ? task.task_ref : null,
      limits = [
        ...(located && scope.range_start ? ['当前计划时段 ' + scope.range_start + ' 至 ' + scope.range_end] : []),
        ...(scope.plan_finish_date_from
          ? ['计划完工日期 ' + scope.plan_finish_date_from + ' 至 ' + scope.plan_finish_date_to]
          : []),
        ...(scope.resource_ref ? ['指定' + M.views[scope.resource_type]] : []),
        ...(scope.batch_ids && scope.batch_ids.length ? ['指定的 ' + scope.batch_ids.length + ' 个批次'] : []),
      ];
    const targetPlanRef = scope.plan_ref || (result && result.data.plan.plan_ref);
    const destination = located
      ? { plan_ref: targetPlanRef, selected_task_ref: located, return_to: returnTarget() }
      : {
          ...(targetPlanRef ? { plan_ref: targetPlanRef } : { follow_latest: true }),
          ...(scope.range_start ? { range_start: scope.range_start, range_end: scope.range_end } : {}),
          ...(view.query ? { query: view.query } : {}),
          return_to: returnTarget(),
        };
    if (!limits.length) {
      if (located) onNavigate('gantt', destination, { locateBoard: true });
      else onNavigate('gantt', destination);
      return;
    }
    setNavigationNotice({
      message:
        (located
          ? '为避免执行安排跨出当前计划时段导致定位不到，按完整计划定位所选工序，不沿用这些条件：'
          : '计划甘特只按计划时段读取，带不过去这些条件：') +
        limits.join('、') +
        '。确认后按' +
        (!located && scope.range_start ? '当前时段' : '完整计划') +
        '打开' +
        (located ? '，并定位所选工序' : '') +
        '。',
      destination,
    });
  }
  const plan = data && data.plan;
  const isHistoricalPlan = Boolean(plan && plan.is_current_official === false);
  // 所看的是跨页带来的指定版本（entry）：不标“固定版本”，只给“跟随最新正式计划”回到跟随最新态。
  const viewsEntryPlan = Boolean(scope.plan_ref);
  return (
    <div className="plana fg-page fg-live" data-actual-gantt data-printing={printing || undefined}>
      <div className="fg-heading">
        <div>
          <h2 className="wb-page-title">现场实际甘特</h2>
          <div className="fg-heading-meta">
            <span className="fg-muted wb-page-context">
              {result
                ? (Number.isSafeInteger(data.plan.version)
                    ? '正式计划第 ' + data.plan.version + ' 版'
                    : data.plan.display_name) +
                  ' · ' +
                  WorkbenchTerms.data_as_of(M.time(result.meta.as_of))
                : loading
                  ? '正在读取计划与现场记录'
                  : '计划与现场记录'}
            </span>
            {isHistoricalPlan && (
              <>
                {' '}
                <span className="fg-muted" data-actual-plan-status="historical">
                  {'历史版本' + (Number.isSafeInteger(plan.version) ? ' 第 ' + plan.version + ' 版' : '')}
                </span>
              </>
            )}
          </div>
          <small className="fg-muted">
            计划条按原计划安排对照报工，工序路线与关键链对应当前所选正式计划的保存排程时刻。
          </small>
        </div>
        <div className="wb-actions">
          {(viewsEntryPlan || isHistoricalPlan) && (
            <Button
              icon="rotate-ccw"
              data-actual-action="follow-latest"
              disabled={loading}
              onClick={returnToCurrentOfficial}
            >
              跟随最新正式计划
            </Button>
          )}
          <Button icon="refresh-cw" aria-label="刷新实际甘特" busy={loading} onClick={() => reload()} />
          <Button icon="chart-gantt" onClick={openPlan}>
            计划甘特
          </Button>
          <Button icon="arrow-right" onClick={openField}>
            现场记录
          </Button>
          {initialContext.return_to && (
            <Button
              icon="chevron-left"
              onClick={() => onNavigate(initialContext.return_to.view, initialContext.return_to.context)}
            >
              返回
            </Button>
          )}
        </div>
      </div>
      <ErrorBox error={error} />
      {navigationNotice && (
        <>
          <p className="fg-note" role="status">
            {navigationNotice.message}
          </p>
          <span className="wb-actions">
            <Button
              icon="chart-gantt"
              onClick={() => {
                const dest = navigationNotice.destination;
                setNavigationNotice(null);
                if (dest.selected_task_ref) onNavigate('gantt', dest, { locateBoard: true });
                else onNavigate('gantt', dest);
              }}
            >
              确认打开计划甘特
            </Button>
            <Button icon="x" onClick={() => setNavigationNotice(null)}>
              取消
            </Button>
          </span>
        </>
      )}
      {!seed.issue && <Range scope={scope} resources={data ? data.resources : null} onApply={apply} busy={loading} />}
      {!data && (
        <WorkbenchControls.EmptyState
          kind={loading ? 'loading' : error ? 'error' : 'empty'}
          title={loading ? '正在读取计划与现场记录…' : error ? '现场实际甘特未读取成功' : '暂无现场实际甘特数据'}
          action={
            error && !loading ? (
              <Button icon="refresh-cw" onClick={() => reload()}>
                刷新
              </Button>
            ) : undefined
          }
        />
      )}
      {!data && !loading && (
        <Button icon="chart-gantt" onClick={() => onNavigate('analysis', {})}>
          选择计划
        </Button>
      )}
      {data && (
        <>
          <dl className="fg-metrics" aria-label="当前范围概况">
            <div>
              <dt>整道已完工</dt>
              <dd>{stats.complete}</dd>
            </div>
            <div>
              <dt>已报工 · 未整道完工</dt>
              <dd>{stats.reported}</dd>
            </div>
            <div>
              <dt>待报工</dt>
              <dd>{stats.pending}</dd>
            </div>
            <div title="仅统计有确认完工时间的已完工工序">
              <dt>平均整道完工偏差</dt>
              <dd>
                {stats.average === null
                  ? stats.complete
                    ? '完工时间待核对'
                    : '尚无已完工工序'
                  : (stats.average > 0 ? '+' : '') +
                    WorkbenchFormat.number(Math.round(stats.average) + 0, { digits: 0 }) +
                    ' 分钟'}
              </dd>
            </div>
          </dl>
          {exported.notice && (
            <p className="fg-note" role="status">
              {exported.notice}
            </p>
          )}
          <div ref={detailLayout} className="wb-gantt-detail-layout" data-details-open={view.details}>
            <div className="wb-gantt-main-column">
              <section className="gb-workspace fg-workspace" aria-label="现场实际甘特工作区" onKeyDown={zoomKeys}>
                <Toolbar
                  {...{ view, model, data, zoom, width, focusTarget, canLocateSelected }}
                  patch={edit}
                  onZoom={zoomTo}
                  onFit={fitView}
                  onFocusRecent={focusRecent}
                  onLocate={() => locate()}
                  onExport={() => {
                    if (!exportStale) exported.clear();
                    setExporting(true);
                  }}
                  exportReady={!!result}
                  busy={exported.busy}
                />
                <GanttGraphLayer.Controls
                  graph={data.gantt_graph}
                  enabled={view.chain}
                  onChange={(chain) => edit({ chain })}
                  active={active}
                  geometry={geometry}
                  onClear={clearTarget}
                />
                {locateNotice && (
                  <p className="fg-note" role="status">
                    {locateNotice}
                  </p>
                )}
                {view.selected && !model.shownRefs.has(view.selected) && (
                  <div role="status" className="fg-note">
                    选中工序在当前筛选范围外，请调整筛选。
                  </div>
                )}
                {view.report && selected && !report && (
                  <div role="alert" className="fg-note">
                    原报工记录不在所选工序中。
                  </div>
                )}
                <div
                  className="fg-board"
                  ref={board}
                  data-actual-scroll
                  tabIndex={0}
                  aria-label="分次报工甘特"
                  style={{ '--fg-label': labelWidth + 'px' }}
                  onScroll={() => {
                    setPick(null);
                    cancelAnimationFrame(frame.current);
                    frame.current = requestAnimationFrame(measure);
                  }}
                >
                  <div
                    className="fg-board-inner"
                    style={{ width: labelWidth + renderWidth, height: model.height + 52 }}
                  >
                    <div className="fg-axis">
                      <div className="fg-corner">
                        {M.views[view.mode]} / 工序<small className="fg-muted fg-corner-note">含夜间</small>
                      </div>
                      <div className="fg-ticks" style={{ width: renderWidth }}>
                        <GanttPresentationUI.Axis axis={axis} width={renderWidth} printing={printing} />
                        <i
                          className="fg-clock"
                          style={{
                            left: printing
                              ? ((model.asOf - model.start) / (model.end - model.start)) * 100 + '%'
                              : ((model.asOf - model.start) / (model.end - model.start)) * renderWidth,
                          }}
                          title={'数据截至 ' + M.time(displayResult.meta.as_of)}
                          aria-hidden="true"
                        />
                      </div>
                    </div>
                    <ActualGanttRows
                      {...{ model, view, labelWidth, printing, printRowPaths, geometry, cursor }}
                      patch={edit}
                      width={renderWidth}
                      viewport={renderViewport}
                      left={renderLeft}
                      top={position.top}
                      height={position.height}
                      dense={dense}
                      onSelect={select}
                      onHover={hoverMark}
                      onOverlap={openOverlap}
                      onChainTarget={setChainTarget}
                      onFocusMark={(rowKey, markKey) => setCursor({ rowKey, markKey })}
                      onStep={stepMark}
                      active={active}
                    />
                    {!printing && (
                      <GanttGraphLayer.Lines
                        geometry={geometry}
                        width={renderWidth}
                        height={model.height}
                        labelWidth={labelWidth}
                        top={52}
                      />
                    )}
                    {!model.items.length && (
                      <WorkbenchControls.EmptyState
                        kind={
                          view.query || view.late !== 'all' || view.feedback !== 'all' || view.onlySelected
                            ? 'filtered'
                            : 'empty'
                        }
                        title="当前范围没有匹配的工序。"
                        action={
                          view.query || view.late !== 'all' || view.feedback !== 'all' || view.onlySelected ? (
                            <Button
                              onClick={() => edit({ query: '', late: 'all', feedback: 'all', onlySelected: false })}
                            >
                              清除筛选
                            </Button>
                          ) : undefined
                        }
                      />
                    )}
                  </div>
                </div>
                <div className="fg-foot">
                  <span>{M.time(M.wire(model.start))}</span>
                  <input
                    type="range"
                    aria-label="时间轴水平位置"
                    min={0}
                    max={Math.max(0, width - viewport)}
                    value={Math.min(position.left, width - viewport)}
                    step="any"
                    onChange={(e) => pan(Number(e.target.value))}
                    disabled={zoom === 1}
                  />
                  <span>{M.time(M.wire(model.end))}</span>
                </div>
              </section>
            </div>
            {view.details && (
              <aside
                ref={detailsPanel}
                className="wb-gantt-detail-panel fg-detail-panel"
                id="actual-gantt-detail"
                aria-label="工序详情"
              >
                <header className="wb-gantt-detail-header">
                  <h3>工序详情</h3>
                  <Button icon="x" aria-label="收起工序详情" onClick={collapseDetails} />
                </header>
                <div ref={detailBody} className="wb-gantt-detail-body" data-wb-scroll-key="actual-gantt-detail">
                  {selected ? (
                    <>
                      <details className="wb-gantt-detail-section" open>
                        <summary>执行与完工偏差</summary>
                        <div className="wb-gantt-detail-section-body fg-detail-facts">
                          {selectedLines}
                          <label className="fg-report-selector">
                            逐次报工{' '}
                            <select
                              aria-label="选择报工详情"
                              value={view.report === null ? '' : view.report}
                              onChange={(e) => patch({ report: e.target.value === '' ? null : e.target.value })}
                            >
                              <option value="">整道工序</option>
                              {reportOptions}
                            </select>
                          </label>
                          <Button
                            icon="search"
                            disabled={!result || !report || !report.actual_start}
                            onClick={() => locate()}
                          >
                            定位本次报工
                          </Button>
                          {gapReportButtons}
                          {report && (
                            <p>
                              登记：{M.time(report.recorded_at)} · 历史版本 {report.revision_count} 条
                            </p>
                          )}
                          <Button icon="arrow-right" onClick={openField}>
                            到现场记录核对或补齐
                          </Button>
                        </div>
                      </details>
                      <details className="wb-gantt-detail-section" open>
                        <summary>完整工艺路线</summary>
                        <div className="wb-gantt-detail-section-body">
                          <GanttRouteList
                            index={graph}
                            targetRef={selected.task.task_ref}
                            loadedRefs={model.taskIndex}
                            disabled={!result}
                            onSelect={(ref) => {
                              locate(ref);
                            }}
                          />
                        </div>
                      </details>
                      {data.gantt_graph.state === 'available' && data.gantt_graph.critical_task_refs.length > 0 && (
                        <details
                          className="wb-gantt-detail-section"
                          open={chainOpen}
                          onToggle={(e) => setChainOpen(e.currentTarget.open)}
                        >
                          <summary>计划关键链</summary>
                          {chainOpen && (
                            <div className="wb-gantt-detail-section-body">
                              <Chain
                                index={graph}
                                model={model}
                                selected={view.selected}
                                report={view.report}
                                criticalVisible={geometry.criticalVisible}
                                disabled={!result}
                                onLocate={(ref, segIndex) => locate(ref, segIndex, { critical: true })}
                              />
                            </div>
                          )}
                        </details>
                      )}
                    </>
                  ) : (
                    <p className="fg-muted">点击工序查看详情与完整工艺路线。</p>
                  )}
                </div>
              </aside>
            )}
          </div>
        </>
      )}
      {hover && model && (
        <div
          className="fg-tip"
          role="tooltip"
          style={{
            left: Math.max(8, Math.min(hover.x + 12, window.innerWidth - 368)),
            top: Math.max(8, Math.min(hover.y + 12, window.innerHeight - 360)),
          }}
        >
          {hoverTip}
        </div>
      )}
      {pick && (
        <GanttPresentationUI.PickList
          pick={pick}
          onClose={() => setPick(null)}
          onChoose={({ row, mark }) => {
            moveFocusTo(row, mark);
            select(row.item, mark.report);
          }}
        />
      )}
      {exporting && result && (
        <Modal
          title="导出现场实际甘特"
          icon="download"
          onClose={closeExport}
          footer={
            <>
              <Button onClick={closeExport}>{exported.busy ? '取消导出' : '取消'}</Button>
              {exportStale && (
                <Button icon="refresh-cw" onClick={() => reload({ keepExport: true })}>
                  刷新后重新核对
                </Button>
              )}
              <Button
                transfer="export"
                busy={exported.busy}
                disabled={exportStale}
                reason={exportStale ? '现场数据已更新，请先刷新后重新核对导出条数。' : ''}
                onClick={download}
              >
                下载 CSV
              </Button>
            </>
          }
        >
          <div className="modal-b">
            <p>
              按当前查询范围和本次读取的数据导出全部 {model.items.length}{' '}
              道匹配工序及其逐次报工，不受滚动、折叠和详情开关影响。
            </p>
            <p>
              搜索：{view.query.trim() || '无'}；{WorkbenchTerms.overdue}：{M.lateLabels[view.late]}
              {view.feedback !== 'all' ? '；报工状态：' + M.feedbackLabels[view.feedback] : ''}；仅选中：
              {view.onlySelected ? '是' : '否'}。
            </p>
            <p>
              计划完工日期：{scope.plan_finish_date_from || '不限'} 至 {scope.plan_finish_date_to || '不限'}；数据截至{' '}
              {M.time(result.meta.as_of)}。数据变化时下载会要求刷新。
            </p>
            <ErrorBox error={exported.error} />
          </div>
        </Modal>
      )}
    </div>
  );
}
// 侧栏直接进入时 main.jsx 传空对象作为定位上下文。
function ActualGanttWorkspace({ initialContext, ...props }) {
  return <Content key={JSON.stringify(initialContext)} {...props} initialContext={initialContext} />;
}
export { ActualGanttWorkspace, Content as ActualGanttSession };
export default ActualGanttWorkspace;
