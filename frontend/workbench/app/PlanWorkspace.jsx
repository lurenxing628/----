import GanttGraph from './GanttGraph.js';
import GanttPresentationUI from './GanttPresentationUI.jsx';
import APSPlanAPI from './PlanAPI.js';
import { Catalog, useCatalog } from './PlanCatalogUI.jsx';
import P from './PlanContract.js';
import PlanDetailsUI, { Conflicts, ProjectionTables, TaskDetail } from './PlanDetailsUI.jsx';
import PlanExportUI from './PlanExportUI.jsx';
import PlanGantt, { PlanGanttSource } from './PlanGantt.jsx';
import M from './PlanGanttModel.js';
import { Button, ErrorBox } from './ResourceControls.jsx';
import SegmentLaneModel from './SegmentLaneModel.js';
import { failure } from './shared/contract/kit.js';
import React from './shared/runtime/react.js';
import { useQuery } from './shared/session/query.js';
import { useResultSlice } from './shared/session/result-slice.js';
import { useDetailStack } from './shared/ui/detail-stack.js';
import WorkbenchCaption from './WorkbenchCaption.jsx';
import WorkbenchControls from './WorkbenchControls.jsx';
import WorkbenchDatePickerModel from './WorkbenchDatePickerModel.js';
import F from './WorkbenchFormat.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';

// The three plan-centre tabs share the heading and task detail; the body differs: analysis = projection tables,
// gantt = the gantt board, delay = projection tables plus resource overlap. Selecting a batch or a related task on a
// tab without the gantt only selects it for the task detail; the gantt locates it when that tab is shown.
// The initial focus comes from the navigation context (WorkbenchNavigation.admit, then APSPlanNavigation): a task focus is selected_task_ref/side; a batch
// focus is selected_batch_ref, resolved exactly through delivery_risks to that batch's first scheduled task (selectBatch, shared with risk-table clicks).
// 任务焦点可再带 selected_segment_index（这道工序的实占段序号，负荷行跳转与页面快照写入）选中那一段；只带 resource_ref
// （与 resource_kind 成对出现）时选中这道工序落在该资源上的那一段。甘特分组轴 ganttMode 由 WorkspacePage 持有，记作 gantt_mode。
// 当前一侧的焦点不在读取范围内时，可能是原安排对照里移出读取范围的那道当前安排：等完整对照读到后恢复（focusTarget）。
// 选中 selected = { task, before, result, segIndex, locate? }：segIndex 为 null 是整道工序，否则是这道工序的实占段序号。
// 入口焦点不是跨页定位时（F5、前进后退、页内返回或切换计划子签带来的所选工序）另带 restored：画板视口归壳层恢复，甘特等恢复完、
// 这一条不在恢复后的视口里才滚到它（PlanGantt）。
// 一个会话只属于一种选版方式与一份计划（跟随最新 / 指定版本 + effective planRef）：换计划或在跟随最新与指定版本之间切换由 WorkspacePage
// 重建会话；在目录里固定正在查看的这一跨页带来版本只改 pinned，会话原地保留。hasExplicitPlan 是上下文带着 plan_ref（跨页带来或目录点选）：
// 页面照这一版读取，页面快照、页签切换与下钻返回都带上它；pinned 只在用户在目录里主动点选了这一版（plan_pinned）时为真，这一版才随侧栏记忆保留。
// 跟随最新态不把自动解析的 plan_ref 写回 initialContext。
function WorkspaceSession({
  view,
  planRef,
  hasExplicitPlan,
  followLatest,
  pinned,
  onFollowLatest,
  initialContext,
  renderTrial,
  navigation,
  onNavigate,
  catalog,
  projectionTab,
  onProjectionTab,
  ganttMode,
  onGanttMode,
}) {
  const pageLocate = WorkbenchPageContext.usePageLocate();
  const [scope, setScope] = React.useState(() => {
    const result = {};
    for (const key of ['range_start', 'range_end'])
      if (initialContext[key] !== undefined) result[key] = initialContext[key];
    return result;
  });
  const [range, setRange] = React.useState(null),
    [locateError, setLocateError] = React.useState(null),
    [paused, setPaused] = React.useState(false);
  const [query, setQuery] = React.useState(initialContext.query === undefined ? '' : initialContext.query),
    [selected, setSelected] = React.useState(null);
  const [projectionPage, setProjectionPage] = React.useState(initialContext.projection_page || 0);
  const [relatedTarget, setRelatedTarget] = React.useState(null);
  const [detailsOpen, setDetailsOpen] = React.useState(
    (initialContext.selected_task_ref !== undefined || initialContext.selected_batch_ref !== undefined) &&
      initialContext.details_open !== false,
  );
  const [detailRevealOnMount, setDetailRevealOnMount] = React.useState(false);
  const detailsToggle = React.useRef(null);
  // 甘特与表格两种视图共用 .plan-main 两栏布局：并排预算由容器实测（data-detail-stacked），详情自动滚入读同一份结果。
  const planMain = React.useRef(null),
    isDetailStacked = useDetailStack(planMain, '.plan-main');
  const initialFocus = React.useRef(
    initialContext.selected_task_ref !== undefined
      ? {
          ref: initialContext.selected_task_ref,
          side: initialContext.selected_task_side === 'before' ? 'before' : 'current',
          ...(initialContext.selected_segment_index !== undefined
            ? { segIndex: initialContext.selected_segment_index }
            : {}),
          ...(initialContext.resource_ref !== undefined
            ? { resource: { kind: initialContext.resource_kind, ref: initialContext.resource_ref } }
            : {}),
        }
      : initialContext.selected_batch_ref !== undefined
        ? { batch: initialContext.selected_batch_ref }
        : null,
  );
  // 焦点带段序号时恢复这一段（数据变了、序号超出这道工序的实占段就是整道工序）；只带资源时落到这道工序在该资源上的那一段
  // （SegmentLaneModel.resourceSegment，与负荷行跳转同一取法，仅在需要按资源选段时解析实占段）；都不带、或没有实占段的工序是整道工序。
  function focusSegment(found, focus) {
    if (
      Number.isInteger(focus.segIndex) &&
      focus.segIndex >= 0 &&
      focus.segIndex < found.task.occupied_segments.length
    ) {
      if (focus.resource === undefined) return focus.segIndex;
      const segments = 'segments' in found ? found.segments : SegmentLaneModel.parse(found.task.occupied_segments);
      const entry = segments && segments.entries[focus.segIndex];
      if (entry && SegmentLaneModel.entryShown(entry, null, focus.resource)) return focus.segIndex;
    }
    if (focus.resource === undefined) return null;
    const segments = 'segments' in found ? found.segments : SegmentLaneModel.parse(found.task.occupied_segments);
    return SegmentLaneModel.resourceSegment(segments, focus.resource.kind, focus.resource.ref, taskFacts.scope);
  }
  // 要恢复的焦点在哪：原安排在对照明细的 before 里；当前安排先找读取范围内的工作区安排，不在范围内时找对照明细里移出读取范围
  // 的那道当前安排（after_in_scope 为 false 的 after），它只在详情里展示、甘特上不定位。
  function focusTarget(target, items) {
    if (target.side === 'before') {
      const original = items.find((row) => row.before && row.before.task_ref === target.ref);
      const beforeFact = original && baselineFacts && baselineFacts.comparisons.get(original.operation_ref)?.beforeTime;
      return (
        original && { task: original.before, fact: beforeFact || null, before: true, inScope: original.before_in_scope }
      );
    }
    const fact = taskFacts.taskIndex.get(target.ref);
    if (fact) return { task: fact.task, fact, segments: fact.segments, before: false, inScope: true };
    const moved = items.find((row) => !row.after_in_scope && row.after && row.after.task_ref === target.ref);
    return moved && { task: moved.after, fact: null, before: false, inScope: false };
  }
  // 甘特页入口焦点的定位方式：跨页定位等壳层恢复后滚到它并揭示画板；其余入口焦点（restored）的视口归壳层恢复：
  // 条目记下了画板位置时页面不再滚动画板，没记下时（如从分析子签第一次切到甘特）只在这一条落在视口外时才滚到它。
  const entryLocate = () =>
    pageLocate.locateBoard
      ? { locate: true, revealPage: true, crossPageLocate: true }
      : { locate: true, restored: true };
  // related 是工序衔接里的相关工序（总要定位并揭示画板）；页面恢复的焦点在甘特页、且在读取范围内时按入口焦点定位。
  function restoreFocus(target, items, related) {
    const found = focusTarget(target, items);
    if (found) {
      const willLocate = related || (view === 'gantt' && found.inScope);
      if (willLocate && found.fact && query.trim() && !M.matchesQuery(found.fact, query)) setQuery('');
      if (!willLocate && pageLocate.locateBoard) pageLocate.consumeLocateBoard();
      setSelected({
        task: found.task,
        before: found.before,
        result,
        segIndex: focusSegment(found, target),
        ...(!willLocate ? {} : related ? { locate: true, revealPage: true } : entryLocate()),
      });
    } else {
      if (!related && pageLocate.locateBoard) pageLocate.consumeLocateBoard();
      setLocateError(
        failure(
          related
            ? '此计划中未找到相关工序。'
            : target.side === 'before'
              ? '要恢复的原安排已不存在。'
              : '要恢复的工序不在当前范围内。',
        ),
      );
    }
  }
  // APSPlanAPI.workspace 自己校验读取范围（PlanContract.workspaceScope）。同一计划重读期间 shown 继续给上一份结果；
  // 导出、写入和按结果身份做的事只读当前 result。
  const read = useQuery((signal) => APSPlanAPI.workspace(planRef, scope, signal), [planRef, scope], {
    enabled: !!planRef && !paused,
    keep: planRef,
  });
  const result = read.result,
    data = result && result.data;
  const readSeqRef = React.useRef(0);
  const countedResultRef = React.useRef(null);
  if (result && result !== countedResultRef.current) {
    countedResultRef.current = result;
    readSeqRef.current += 1;
  }
  const readSeq = result ? readSeqRef.current : 0;
  const displayResult = read.shown,
    displayData = displayResult && displayResult.data;
  const taskFacts = React.useMemo(() => (displayData ? M.prepareTasks(displayData) : null), [displayData]);
  const baseGraph = React.useMemo(
    () => (displayData ? GanttGraph.create(displayData.gantt_graph) : null),
    [displayData],
  );
  const baseOccupancy = React.useMemo(
    () => (displayData ? M.prepareOccupancy(displayData, null) : null),
    [displayData],
  );
  const chosen = selected && selected.result === displayResult ? selected : null;
  const canInspect = view === 'gantt' || !!chosen;
  const showDetails = canInspect && detailsOpen;
  // 首屏对照不带明细：原安排一侧的焦点、或不在读取范围内的当前安排焦点（可能是移出读取范围的那道当前安排），要用完整对照明细恢复。
  const focusNeedsBaseline = Boolean(
    data &&
      initialFocus.current &&
      !initialFocus.current.batch &&
      (initialFocus.current.side === 'before' || !taskFacts.taskIndex.has(initialFocus.current.ref)) &&
      data.projections.baseline.state === 'available' &&
      data.projections.baseline.item_count > 0,
  );
  // 三份按需子读取都依附这次读取的结果身份（useResultSlice），各自只表达触发条件和产出：原安排对照要有人要（request、
  // 打开详情、恢复等对照的焦点）才读；工序衔接图读到后建索引；班表时段一次给出班表与负荷。
  const baselineSlice = useResultSlice(read, {
    when: (requested) =>
      data.projections.baseline.state === 'available' &&
      data.projections.baseline.items_complete === false &&
      data.projections.baseline.item_count > 0 &&
      (requested || (chosen && detailsOpen) || focusNeedsBaseline),
    load: (signal) => APSPlanAPI.baseline(data.plan.plan_ref, scope, signal).then((response) => response.data.items),
  });
  const graphSlice = useResultSlice(read, {
    when: () =>
      data.gantt_graph.nodes_complete === false &&
      (view === 'gantt' || (detailsOpen && chosen && !chosen.before) || relatedTarget),
    load: (signal) =>
      APSPlanAPI.ganttGraph(data.plan.plan_ref, scope, signal).then((response) =>
        GanttGraph.create(response.data.gantt_graph),
      ),
  });
  const rawCapacitySlice = useResultSlice(read, {
    when: () =>
      data.projections.calendar.state !== 'unavailable' &&
      data.projections.calendar.windows_complete === false &&
      view !== 'gantt' &&
      projectionTab === 'calendar',
    load: (signal) => APSPlanAPI.capacity(data.plan.plan_ref, scope, signal),
  });
  const displayStamp = displayResult?.meta.source_stamp;
  const capacityResponse = rawCapacitySlice.value;
  const capacityStamp = capacityResponse?.meta.source_stamp;
  const capacityMatched = Boolean(capacityResponse && displayStamp && capacityStamp === displayStamp);
  const capacityData = capacityMatched ? capacityResponse.data : null;
  const capacityStale = Boolean(
    result &&
      capacityResponse &&
      capacityStamp !== result.meta.source_stamp &&
      view !== 'gantt' &&
      projectionTab === 'calendar',
  );
  const capacitySlice = React.useMemo(
    () => ({
      ...rawCapacitySlice,
      value: capacityData,
      loading: rawCapacitySlice.loading || (capacityResponse !== null && !capacityMatched),
    }),
    [
      rawCapacitySlice.loading,
      rawCapacitySlice.error,
      rawCapacitySlice.request,
      capacityData,
      capacityResponse,
      capacityMatched,
    ],
  );
  const syncCapacityRef = React.useRef(null);
  React.useEffect(() => {
    if (!capacityStale || syncCapacityRef.current === capacityResponse) return;
    syncCapacityRef.current = capacityResponse;
    if (chosen && !initialFocus.current) {
      initialFocus.current = {
        ref: chosen.task.task_ref,
        side: chosen.before ? 'before' : 'current',
        ...(chosen.segIndex !== null ? { segIndex: chosen.segIndex } : {}),
      };
    }
    const fetchedCapacity = capacityResponse;
    const fetchedStamp = fetchedCapacity.meta.source_stamp;
    read
      .reloadAndWait(async (signal) => {
        const fresh = await APSPlanAPI.workspace(planRef, scope, signal);
        const calendar = fresh.data.projections.calendar;
        if (calendar.state === 'unavailable' || calendar.windows_complete !== false) return fresh;
        if (fresh.meta.source_stamp === fetchedStamp) {
          return {
            ...fresh,
            data: {
              ...fresh.data,
              projections: {
                ...fresh.data.projections,
                calendar: fetchedCapacity.data.calendar,
                occupancy: fetchedCapacity.data.occupancy,
              },
            },
          };
        }
        throw failure('计划与班表资料在读取期间再次发生变化，请点「刷新重试」。', {
          code: 'snapshot_stale',
        });
      })
      .catch(() => {});
  }, [capacityStale, capacityResponse, planRef, scope]);
  const effectiveData = React.useMemo(() => {
    if (!displayData || (baselineSlice.value === null && graphSlice.value === null && capacityData === null))
      return displayData;
    return {
      ...displayData,
      ...(graphSlice.value !== null ? { gantt_graph: graphSlice.value.graph } : {}),
      projections: {
        ...displayData.projections,
        ...(baselineSlice.value !== null
          ? { baseline: { ...displayData.projections.baseline, items: baselineSlice.value, items_complete: true } }
          : {}),
        ...(capacityData !== null ? { calendar: capacityData.calendar, occupancy: capacityData.occupancy } : {}),
      },
    };
  }, [displayResult, baselineSlice.value, graphSlice.value, capacityData]);
  const baselineFacts = React.useMemo(
    () => (displayData ? M.prepareBaseline(displayData, taskFacts, baselineSlice.value) : null),
    [displayData, taskFacts, baselineSlice.value],
  );
  const occupancyFacts = React.useMemo(
    () =>
      !displayData
        ? null
        : capacityData !== null
          ? M.prepareOccupancy(displayData, capacityData.occupancy)
          : baseOccupancy,
    [displayData, baseOccupancy, capacityData],
  );
  const effectiveGraph = graphSlice.value || baseGraph;
  const effectivePrepared = React.useMemo(
    () => (taskFacts ? M.combinePrepared(taskFacts, baselineFacts, occupancyFacts) : null),
    [taskFacts, baselineFacts, occupancyFacts],
  );
  // 当前结果的对照明细已齐：首屏就带完整明细，或按需读到了这份结果的完整对照。等对照的焦点在明细齐之前不恢复。
  const baselineReady = Boolean(data && (data.projections.baseline.items_complete || baselineSlice.value !== null));
  const pendingBaselineFocus = focusNeedsBaseline && !baselineReady;
  const restoringFocus = pendingBaselineFocus && Boolean(baselineSlice.loading || baselineSlice.error);
  // 入口焦点与工序衔接的相关工序都在这里恢复：对照明细（effectiveData）与对照事实（baselineFacts）出自同一轮渲染，
  // 等对照的焦点在按需读到完整对照的那一轮恢复，遮挡它的搜索词按同一规则最小清空。
  React.useEffect(() => {
    if (!data || read.loading || read.error) return;
    const target = relatedTarget ? { ...relatedTarget, side: 'current' } : initialFocus.current;
    if (!relatedTarget && pendingBaselineFocus) return;
    // The saved focus belongs to this session's first successful read only.
    initialFocus.current = null;
    if (!target) return;
    if (target.batch) {
      selectBatch(target.batch, { updateQuery: false, locate: view === 'gantt' ? entryLocate() : null });
      return;
    }
    restoreFocus(target, effectiveData.projections.baseline.items, !!relatedTarget);
    if (relatedTarget) setRelatedTarget(null);
  }, [relatedTarget, result, read.loading, read.error, pendingBaselineFocus]);
  // 页面状态里选中以外的部分：读取范围、搜索、分析页签与分页、甘特分组；负荷行跳转在它上面写新的选中。
  const pageState = {
    ...initialContext,
    query,
    projection_tab: projectionTab,
    projection_page: projectionPage,
    gantt_mode: ganttMode,
  };
  for (const key of [
    'range_start',
    'range_end',
    'selected_task_ref',
    'selected_task_side',
    'selected_segment_index',
    'selected_batch_ref',
    'resource_kind',
    'resource_ref',
    'details_open',
  ])
    delete pageState[key];
  Object.assign(pageState, scope);
  // 选中的实占段记成段序号，返回时按分组轴精确落回这一段；还在等原安排对照的焦点原样记下。
  const remembered = chosen
    ? {
        ...pageState,
        selected_task_ref: chosen.task.task_ref,
        selected_task_side: chosen.before ? 'before' : 'current',
        ...(chosen.segIndex !== null ? { selected_segment_index: chosen.segIndex } : {}),
        ...(!detailsOpen ? { details_open: false } : {}),
      }
    : pendingBaselineFocus
      ? {
          ...pageState,
          selected_task_ref: initialFocus.current.ref,
          selected_task_side: initialFocus.current.side,
          ...(initialFocus.current.segIndex !== undefined
            ? { selected_segment_index: initialFocus.current.segIndex }
            : {}),
          ...(initialFocus.current.resource !== undefined
            ? { resource_kind: initialFocus.current.resource.kind, resource_ref: initialFocus.current.resource.ref }
            : {}),
          ...(!detailsOpen ? { details_open: false } : {}),
        }
      : pageState;
  // 本会话尚未落定任何成功主读时，先把已准入的入口意图（含主动换版/跟随最新正式计划与当前子签、分组轴）只写进当前历史条目，
  // 避免读取在途、取消或失败时切子签/离开重入退回上一会话旧版；侧栏记忆等主读落定后才发布。已落定后再换范围或刷新在途/取消/失败时
  // 暂停写入，保留本会话上一次读通的有效范围与工序焦点。
  const settled = Boolean(data && !read.loading && !read.error && !paused && !capacityStale);
  const hasSettledRef = React.useRef(false);
  if (settled) hasSettledRef.current = true;
  const entrySnapshot = { ...initialContext, projection_tab: projectionTab, gantt_mode: ganttMode };
  // 跟随最新态的页面记忆只保存 pageState（不写 plan_ref，也不写版本专属的选中工序焦点，避免升版重入拿旧版 task_ref 在新版上报错）；
  // 带着 plan_ref 的会话保存完整 remembered（含 plan_ref、选中工序焦点与目录点选时的 plan_pinned），侧栏记忆按导航声明只在带 plan_pinned 时留下 plan_ref。
  const snapshotState = hasExplicitPlan ? remembered : pageState;
  WorkbenchPageContext.useSnapshot(settled ? snapshotState : entrySnapshot, settled || !hasSettledRef.current, {
    publishSidebar: settled,
  });
  // 下钻试调或现场记录的返回锚点：跟随最新态显式带上当前展示计划的 plan_ref（跨页带来的版本，不带 plan_pinned）并去掉互斥的 follow_latest，
  // 确保选中工序焦点与所属计划版本成对自洽。
  let drillReturnContext = remembered;
  if (!hasExplicitPlan && planRef) {
    drillReturnContext = { ...remembered, plan_ref: planRef };
    delete drillReturnContext.follow_latest;
  }
  // 试调以本页当前状态为返回链接（历史走势这类根返回入口沿返回链往上找）。
  const trial = (value) => renderTrial({ ...value, back: { view, context: drillReturnContext } });
  // 去现场按（计划、任务、工序）在那一版里定位所选工序，返回时回到本页和所选的那一段。
  const openField = (task) =>
    onNavigate('field', {
      plan_ref: task.plan_ref,
      task_ref: task.task_ref,
      operation_ref: task.operation_ref,
      scope: { plan_ref: task.plan_ref },
      return_to: { view, context: drillReturnContext },
    });
  // 主读落定过之后的刷新放弃还没恢复的入口焦点与跨页定位；首读取消或失败后的刷新重试仍按入口焦点恢复并揭示画板。
  function refresh() {
    if (hasSettledRef.current) {
      initialFocus.current = null;
      if (pageLocate.locateBoard) pageLocate.consumeLocateBoard();
    }
    setLocateError(null);
    setPaused(false);
    setSelected(null);
    setRelatedTarget(null);
    setDetailRevealOnMount(false);
    if (!hasExplicitPlan) catalog.refresh();
    if (planRef) read.reload();
  }
  // 取消读取放弃这次读取，连同它要定位的相关工序。
  function cancelRead() {
    setPaused(true);
    setRelatedTarget(null);
    setDetailRevealOnMount(false);
  }
  // 用户在本页主动改侧栏记忆键（读取范围、搜索、分析子签与分页、甘特分组）时解开侧栏锁，读取落定后的快照照常进侧栏记忆。
  // 正在看跨页带来、还没固定的版本（钻取态）时页内改动不解开；固定这一版或跟随最新正式计划由外层 WorkspacePage 解开。
  // 只在用户事件处理函数里调用：首读、刷新、恢复入口焦点和 effect 里都不调用。
  function userEdit() {
    if (!hasExplicitPlan || pinned) pageLocate.unlockSidebar();
  }
  // 分析表上按结果身份做的动作（风险批次定位、负荷与班表行跳转）只在当前结果读通时开放；重读期间表格照常展示上一份结果（shown）。
  // result 非空即当前读取已读通（读取在途时 result 为空，读通时 read.shown 就是它，见 query.js）。
  const live = result !== null && !capacityStale;
  // 用户改选或清空选中：替换掉还没恢复的入口焦点，也就放弃了入口的跨页定位。
  function selectTask(task, before = false, locate = false, segIndex = null, openDetails = false) {
    initialFocus.current = null;
    setRelatedTarget(null);
    if (pageLocate.locateBoard) pageLocate.consumeLocateBoard();
    setSelected(task ? { task, before, result: displayResult, segIndex, ...(locate ? { locate: true } : {}) } : null);
    if (task && openDetails) openInspector();
    else if (!task) setDetailRevealOnMount(false);
  }
  // 选中一个批次：风险表点击与页面恢复的批次焦点都按永久 batch_ref 在这份结果的交付风险里精确找批次，选中它的首道已排工序。
  // 没有已排工序（整批待料）或找不到批次时清掉原来的选中，详情、调整动作与页面记下的工序随之撤下，并写明原因；
  // 点击把搜索词换成这一批次（updateQuery），深链保留传入的搜索词。locate 是甘特上的定位方式（风险表点击定位并揭示画板，
  // 入口焦点按 entryLocate），null 表示只选中。
  function selectBatch(batchRef, { updateQuery, locate }) {
    const risk = displayData.projections.delivery_risks.items.find((row) => row.batch_ref === batchRef);
    if (!risk) {
      selectTask(null, false, false);
      setLocateError(failure('这份计划里找不到该批次。'));
      return;
    }
    if (updateQuery) setQuery(risk.batch_id);
    const task = displayData.tasks.find((row) => row.batch_id === risk.batch_id);
    const fact = task && taskFacts.taskIndex.get(task.task_ref);
    if (!fact) {
      selectTask(null, false, false);
      setLocateError(failure('该批次在这份计划里没有已排工序。'));
      return;
    }
    if (locate && !updateQuery && query.trim() && !M.matchesQuery(fact, query)) setQuery('');
    if (!(locate && locate.crossPageLocate) && pageLocate.locateBoard) pageLocate.consumeLocateBoard();
    initialFocus.current = null;
    setRelatedTarget(null);
    setSelected({ task: fact.task, before: false, result: displayResult, segIndex: null, ...locate });
    if (updateQuery && view !== 'gantt') openInspector();
    setLocateError(null);
  }
  // 负荷或班表行跳到甘特：负荷投影与班表投影的资源集合一致，统一从已准备的资源占用里取该资源在读取范围内的第一道安排
  // （负荷投影已按实占段拆到各段资源上），并带上这道安排落在该资源上、读取范围内的那一段（SegmentLaneModel.resourceSegment，
  // 与恢复资源焦点同一取法）；没有实占段的安排整道就在自己的资源上，不带段序号。只在当前结果读通时可点（ProjectionTables 的 onResource）。
  function openResource(resource) {
    const first = taskFacts.taskIndex.get(effectivePrepared.occupancy.get(resource.resource_ref).resource.task_refs[0]);
    const segIndex = SegmentLaneModel.resourceSegment(
      first.segments,
      resource.kind,
      resource.resource_ref,
      taskFacts.scope,
    );
    const next = {
      ...pageState,
      ...(!hasExplicitPlan && planRef ? { plan_ref: planRef } : {}),
      query: '',
      gantt_mode: resource.kind,
      resource_kind: resource.kind,
      resource_ref: resource.resource_ref,
      selected_task_ref: first.task.task_ref,
      selected_task_side: 'current',
      ...(segIndex !== null ? { selected_segment_index: segIndex } : {}),
    };
    delete next.follow_latest;
    onNavigate('gantt', next, { locateBoard: true });
  }
  function navigateDiagnosisTarget(target) {
    const ctx = target.context;
    const samePlan = !ctx.plan_ref || (data && ctx.plan_ref === data.plan.plan_ref);
    if (view === 'gantt' && target.view === 'gantt' && samePlan) {
      if (ctx.selected_task_ref) {
        const explicitSeg =
          Number.isInteger(ctx.selected_segment_index) && ctx.selected_segment_index >= 0
            ? ctx.selected_segment_index
            : null;
        const fact = taskFacts.taskIndex.get(ctx.selected_task_ref);
        const resolved = (() => {
          if (!fact) return { visible: false, segIndex: null };
          if (fact.segments && explicitSeg !== null) {
            const entry = fact.segments.entries[explicitSeg];
            return entry && SegmentLaneModel.inWindow(entry, taskFacts.range)
              ? { visible: true, segIndex: explicitSeg }
              : { visible: false, segIndex: null };
          }
          return { visible: SegmentLaneModel.inWindow(fact.span, taskFacts.range), segIndex: null };
        })();
        if (resolved.visible) {
          userEdit();
          setLocateError(null);
          if (query.trim() && !M.matchesQuery(fact, query)) setQuery('');
          setRelatedTarget(null);
          initialFocus.current = null;
          if (pageLocate.locateBoard) pageLocate.consumeLocateBoard();
          setSelected({
            task: fact.task,
            before: false,
            result,
            segIndex: resolved.segIndex,
            locate: true,
            revealPage: true,
          });
          return;
        }
        if (scope.range_start) {
          changeScope(
            {},
            {
              ref: ctx.selected_task_ref,
              ...(explicitSeg !== null ? { segIndex: explicitSeg } : {}),
            },
          );
          return;
        }
        selectRelated(ctx.selected_task_ref);
        return;
      }
      if (ctx.selected_batch_ref) {
        userEdit();
        selectBatch(ctx.selected_batch_ref, { updateQuery: true, locate: { locate: true, revealPage: true } });
        return;
      }
    }
    const next = { ...ctx, return_to: { view, context: drillReturnContext } };
    onNavigate(target.view, next, target.locate_board ? { locateBoard: true } : undefined);
  }
  function openInspector() {
    setDetailRevealOnMount(true);
    setDetailsOpen(true);
  }
  function collapseDetails() {
    setDetailRevealOnMount(false);
    setDetailsOpen(false);
    detailsToggle.current.focus();
  }
  function toggleRange() {
    setRange(
      range
        ? null
        : {
            start: scope.range_start || data?.time_scope.range_start || '',
            end: scope.range_end || data?.time_scope.range_end || '',
          },
    );
  }
  // 只由用户操作调用：范围表单的应用范围、完整计划（related 为 null），以及工序衔接跳到读取范围外的相关工序（related 是要定位的那道工序）。
  // 换范围就换了定位意图：普通换范围放弃还没定位到的相关工序，免得新范围读完后复活旧跳转。
  // 读取范围没变、也不是去定位相关工序（如原样提交时间窗）时只重读并清掉选中，侧栏记忆键没变，不解锁。
  function changeScope(next, related) {
    const changed = scope.range_start !== next.range_start || scope.range_end !== next.range_end;
    if (changed || related) userEdit();
    initialFocus.current = null;
    if (pageLocate.locateBoard) pageLocate.consumeLocateBoard();
    setRelatedTarget(related);
    setScope(next);
    setRange(null);
    if (changed) setProjectionPage(0);
    setLocateError(null);
    setPaused(false);
    setSelected(null);
    setDetailRevealOnMount(false);
    read.reload();
  }
  function selectRelated(ref) {
    const fact = taskFacts.taskIndex.get(ref);
    setLocateError(null);
    if (fact) {
      initialFocus.current = null;
      setRelatedTarget(null);
      if (pageLocate.locateBoard) pageLocate.consumeLocateBoard();
      if (query.trim() && !M.matchesQuery(fact, query)) {
        userEdit();
        setQuery('');
      }
      setSelected({ task: fact.task, before: false, result, segIndex: null, locate: true, revealPage: true });
    } else {
      const node = effectiveGraph.nodes.get(ref);
      if (!node) return;
      changeScope(
        {
          range_start: node.start,
          range_end: node.start === node.end ? WorkbenchDatePickerModel.nextInstant(node.end) : node.end,
        },
        { ref },
      );
    }
  }
  function applyRange(event) {
    event.preventDefault();
    if (!planRef) return;
    let next = scope;
    try {
      const time = WorkbenchDatePickerModel.factoryTime;
      const start = time(range.start),
        end = time(range.end);
      if (!start && !end) return changeScope({}, null);
      const unchanged = data && start === time(data.time_scope.range_start) && end === time(data.time_scope.range_end);
      if (!unchanged) {
        P.checkRange({ range_start: start, range_end: end });
        next = { ...scope, range_start: start, range_end: end };
      }
    } catch (error) {
      setRange({ ...range, error });
      return;
    }
    changeScope(next, null);
  }
  const risks = data && data.projections.delivery_risks.items;
  const ready = !!data && !capacityStale;
  const scopeWindow = data ? M.scopeWindow(data) : null;
  const scopeCaption = scopeWindow ? scopeWindow.caption : '';
  const provenanceRange =
    data && (data.provenance.accepted_at || data.provenance.finished_at)
      ? F.rangeParts(data.provenance.accepted_at, data.provenance.finished_at)
      : null;
  WorkbenchCaption.useCaption(
    data && !read.loading && !read.error && !paused
      ? {
          reference: data.plan.plan_ref,
          label: '正式计划',
          name: data.plan.display_name,
          status: data.plan.is_current_official ? WorkbenchTerms.current_official : WorkbenchTerms.historical_official,
          version: WorkbenchTerms.plan_version(data.plan.version),
        }
      : null,
  );
  const inspectorToggle = canInspect && (
    <Button
      ref={detailsToggle}
      icon={showDetails ? 'panel-right-close' : 'panel-right-open'}
      aria-expanded={showDetails}
      aria-controls={showDetails ? 'plan-task-detail' : undefined}
      onClick={showDetails ? collapseDetails : openInspector}
    >
      详情
    </Button>
  );
  const inspector = showDetails && (
    <TaskDetail
      data={effectiveData}
      prepared={effectivePrepared}
      graph={effectiveGraph}
      selected={chosen}
      onSelect={selectTask}
      onRelated={selectRelated}
      onCollapse={collapseDetails}
      compact={view === 'gantt'}
      revealOnMount={detailRevealOnMount}
      onRevealed={() => setDetailRevealOnMount(false)}
      isStacked={isDetailStacked}
      renderTrial={trial}
      onField={openField}
      onDiagnosisTarget={live ? navigateDiagnosisTarget : null}
      scope={scope}
      query={query}
      disabled={!ready || read.loading || !!read.error}
      baselineSlice={baselineSlice}
      graphSlice={graphSlice}
    />
  );
  return (
    <div className="plana plan-workspace" data-plan-workspace>
      <section className="plan-scope wb-surface" aria-label="计划与范围">
        <Catalog
          catalog={catalog}
          selectedRef={planRef}
          pinned={pinned}
          hasExplicitPlan={hasExplicitPlan}
          onFollowLatest={onFollowLatest}
          navigation={navigation}
          actions={
            <>
              <Button
                data-wb-print-value
                icon="calendar-days"
                aria-label={data ? '编辑计划时间范围：' + scopeCaption : '编辑计划时间范围'}
                title={scopeCaption}
                aria-expanded={!!range}
                onClick={toggleRange}
                disabled={!planRef}
              >
                {scopeWindow ? scopeWindow.text : '时间范围'}
              </Button>
              {trial({ planRef, scope, query, disabled: !ready || read.loading })}
              <PlanExportUI
                key={result ? String(readSeq) : 'unavailable'}
                result={result}
                taskFacts={taskFacts}
                query={query}
                disabled={!ready}
              />
              <Button
                icon="refresh-cw"
                className="btn plan-icon"
                aria-label="刷新所选计划"
                disabled={!planRef && (!followLatest || catalog.read.loading)}
                busy={read.loading}
                onClick={refresh}
              />
              {read.loading && (
                <Button icon="x" aria-label="取消计划读取" onClick={cancelRead}>
                  取消读取
                </Button>
              )}
            </>
          }
        />
        {range && (
          <form className="plan-range wb-surface-body wb-surface-divider" onSubmit={applyRange}>
            <label className="field">
              <span>开始（包含）</span>
              <input
                type="text"
                data-picker-type="factory-local"
                placeholder="2026-10-12 08:30"
                spellCheck={false}
                aria-label="读取开始时间"
                value={range.start}
                onChange={(event) => setRange({ start: event.target.value, end: range.end })}
              />
            </label>
            <label className="field">
              <span>结束（不含）</span>
              <input
                type="text"
                data-picker-type="factory-local"
                placeholder="2026-10-14 18:00"
                spellCheck={false}
                aria-label="读取结束时间"
                value={range.end}
                onChange={(event) => setRange({ start: range.start, end: event.target.value })}
              />
            </label>
            <Button type="submit" icon="check" disabled={read.loading}>
              应用范围
            </Button>
            <Button icon="chart-gantt" disabled={read.loading} onClick={() => changeScope({}, null)}>
              完整计划
            </Button>
            <p className="plan-muted plan-range-help">留空起止时间可查看完整计划。</p>
            <ErrorBox error={range.error} />
          </form>
        )}
        <details className="plan-record-details">
          <summary>计划资料</summary>
          {data && (
            <div className="plan-record-body">
              <p>{scopeCaption}</p>
              <p>本次刷新时间：{F.dateTime(result.meta.as_of, { seconds: true })}</p>
              <PlanGanttSource data={data} />
              <PlanDetailsUI.Facts
                items={[
                  ...(data.provenance.accepted_at
                    ? [
                        [
                          data.provenance.source_kind === 'trial_adoption' ? '试调创建时间' : '排产提交时间',
                          <time title={provenanceRange.startExact}>{provenanceRange.startText}</time>,
                        ],
                      ]
                    : []),
                  ...(data.provenance.finished_at
                    ? [
                        [
                          data.provenance.source_kind === 'trial_adoption' ? '试调保存时间' : '排产结束时间',
                          <time title={provenanceRange.endExact}>{provenanceRange.endText}</time>,
                        ],
                      ]
                    : []),
                  ...(data.provenance.adopted_at
                    ? [['采用时间', F.dateTime(data.provenance.adopted_at, { seconds: true })]]
                    : []),
                ]}
              />
              <WorkbenchReference
                entries={{
                  计划编号: data.plan.plan_ref,
                  来源编号: data.provenance.source_ref,
                  排产记录编号: data.provenance.run_ref,
                }}
              />
            </div>
          )}
        </details>
        {(locateError || read.error || restoringFocus || !data || paused) && (
          <div className="wb-surface-body plan-read-state">
            <ErrorBox error={locateError} />
            <ErrorBox error={read.error} />
            {restoringFocus && <ErrorBox error={baselineSlice.error} />}
            {restoringFocus && baselineSlice.loading && !baselineSlice.error && (
              <p className="plan-muted">正在加载原安排对照…</p>
            )}
            {!data && !read.error && (
              <WorkbenchControls.EmptyState
                kind={read.loading ? 'loading' : 'empty'}
                title={
                  read.loading
                    ? '正在读取所选计划、工序安排和分析结果…'
                    : paused
                      ? '计划读取已取消。'
                      : '请在计划列表里选一个可查看的计划。'
                }
              />
            )}
            {restoringFocus && baselineSlice.error && (
              <Button icon="refresh-cw" onClick={baselineSlice.request}>
                重试加载原安排
              </Button>
            )}
            {(read.error || paused) && (
              <Button icon="refresh-cw" onClick={refresh}>
                刷新重试
              </Button>
            )}
          </div>
        )}
        {data && (
          <div className="statline wb-metrics" style={{ '--wb-columns': 4 }}>
            {[
              [data.task_count, '已安排工序', 'primary'],
              [risks.length, '关联批次', 'primary'],
              [
                risks.filter((row) => row.risk === 'overdue').length,
                WorkbenchTerms.overdue_label(
                  WorkbenchTerms.has_actual_delivery(data.projections.delivery_risks.summary),
                ),
                'warn',
              ],
              [risks.filter((row) => row.risk === 'unknown').length, '交付待确认批次', 'warn'],
            ].map(([value, label, tone]) => (
              <div className="stat wb-metric" key={label} data-tone={tone === 'warn' && value === 0 ? 'neutral' : tone}>
                <span className="sl wb-metric-label">{label}</span>
                <span className="sv wb-metric-value">{value}</span>
              </div>
            ))}
          </div>
        )}
      </section>
      {displayResult &&
        (view === 'gantt' ? (
          <GanttPresentationUI.ExpandableFrame
            frameRef={planMain}
            className="plan-main wb-gantt-detail-layout"
            data-details-open={showDetails || undefined}
            render={({ expanded, toggle }) => (
              <>
                <div className="wb-gantt-main-column">
                  <PlanGantt
                    data={effectiveData}
                    prepared={effectivePrepared}
                    graph={effectiveGraph}
                    asOf={displayResult.meta.as_of}
                    selected={chosen}
                    onSelect={selectTask}
                    query={query}
                    onQuery={(value) => {
                      userEdit();
                      if (relatedTarget) setRelatedTarget(null);
                      setQuery(value);
                    }}
                    onRelaxQuery={() => setQuery('')}
                    mode={ganttMode}
                    onModeChange={(mode) => {
                      userEdit();
                      onGanttMode(mode);
                    }}
                    initialBaseline={!!initialFocus.current && initialFocus.current.side === 'before'}
                    baselineSlice={baselineSlice}
                    graphSlice={graphSlice}
                    scrollRestored={pageLocate.scrollRestored}
                    boardScrollSaved={pageLocate.savedScroll('plan-board')}
                    onConsumeCrossPageLocate={pageLocate.consumeLocateBoard}
                    expanded={expanded}
                    onToggleExpanded={toggle}
                    toolbarActions={inspectorToggle}
                  />
                </div>
                {inspector}
              </>
            )}
          />
        ) : (
          <div ref={planMain} className="plan-main" data-details-open={showDetails || undefined}>
            <div>
              <ProjectionTables
                prepared={effectivePrepared}
                data={effectiveData}
                selectedBatch={chosen && chosen.task.batch_id}
                inspectorToggle={inspectorToggle}
                tab={projectionTab}
                onTab={(tab) => {
                  userEdit();
                  onProjectionTab(tab);
                }}
                page={projectionPage}
                onPage={(page) => {
                  userEdit();
                  setProjectionPage(page);
                }}
                onResource={live ? openResource : null}
                onDiagnosisTarget={live ? navigateDiagnosisTarget : null}
                onBatch={
                  live
                    ? (batchRef) => {
                        userEdit();
                        selectBatch(batchRef, { updateQuery: true, locate: { locate: true, revealPage: true } });
                      }
                    : null
                }
                capacitySlice={capacitySlice}
              />
              {view === 'delay' && <Conflicts prepared={effectivePrepared} data={effectiveData} />}
            </div>
            {inspector}
          </div>
        ))}
    </div>
  );
}
// 页面上下文里属于某一份计划的键：换计划时随原计划丢弃；其余键（返回链、分析页签与甘特分组等）原样带给新会话。
const planKeys = [
  'range_start',
  'range_end',
  'query',
  'projection_page',
  'selected_task_ref',
  'selected_task_side',
  'selected_segment_index',
  'selected_batch_ref',
  'resource_kind',
  'resource_ref',
  'details_open',
];
// 换计划或切换选版模式按模式与计划身份重建会话：这一层持有跨计划保留的目录状态、分析页签和甘特分组轴；由 context 单一状态表达选版模式：
// 不带 plan_ref 且显式 follow_latest: true 或未携带 return_to 时跟随目录第一页最新正式计划（不把自动解析的 plan_ref 写死进上下文或页面记忆），
// 仅带 return_to（如值班台未评估条目）时不自动选版；跨页带来的 plan_ref（entry，不带 plan_pinned）照这一版读取，侧栏记忆不收它；
// 用户在目录里主动点选写出 { plan_ref, plan_pinned: true } 固定这一版（pin，随侧栏记忆保留；点选的正是正在查看的跨页带来版本时只补 plan_pinned）；
// 点「跟随最新正式计划」清除 plan_ref 与 plan_pinned，统一写出 follow_latest: true 回到跟随态。刷新与换范围仍在会话内部按各自语义保留或复位（refresh、changeScope）。
function WorkspacePage(props) {
  const { initialContext } = props;
  const pageLocate = WorkbenchPageContext.usePageLocate();
  const [context, setContext] = React.useState(initialContext);
  const [projectionTab, setProjectionTab] = React.useState(initialContext.projection_tab || 'risk');
  // 没记下分组轴时按负荷跳转的资源类别分组，再默认按设备。
  const [ganttMode, setGanttMode] = React.useState(
    initialContext.gantt_mode || initialContext.resource_kind || 'machine',
  );
  const autoSelect =
    context.plan_ref === undefined && (context.follow_latest === true || context.return_to === undefined);
  const catalog = useCatalog({ selectedRef: context.plan_ref, autoSelect, onSelect: choose });
  const effectivePlanRef =
    context.plan_ref || (autoSelect && catalog.defaultPlan ? catalog.defaultPlan.plan_ref : undefined);
  // 换计划或跟随最新正式计划丢弃原计划的入口焦点，入口的跨页定位随之放弃。
  function selectContext(patch) {
    if (pageLocate.locateBoard) pageLocate.consumeLocateBoard();
    const next = { ...initialContext };
    delete next.plan_ref;
    delete next.plan_pinned;
    delete next.follow_latest;
    for (const key of planKeys) delete next[key];
    Object.assign(next, patch);
    setContext(next);
  }
  // 主动固定版本与跟随最新正式计划都改了侧栏记忆的版本键，解开侧栏锁（钻取态也解开）。固定的正是正在查看的这一版
  // （跨页带来、还没固定）时只补 plan_pinned：会话 key 不变，原地保留读取范围、搜索、分析分页与所选工序，不重挂载、不重读。
  function choose(plan) {
    pageLocate.unlockSidebar();
    if (plan.plan_ref === context.plan_ref) setContext({ ...context, plan_pinned: true });
    else selectContext({ plan_ref: plan.plan_ref, plan_pinned: true });
  }
  function followCurrent() {
    pageLocate.unlockSidebar();
    selectContext({ follow_latest: true });
    catalog.followLatest();
  }
  const hasExplicitPlan = context.plan_ref !== undefined,
    pinned = context.plan_pinned === true;
  return (
    <WorkspaceSession
      {...props}
      key={(hasExplicitPlan ? 'explicit:' : 'follow:') + (effectivePlanRef || 'empty')}
      planRef={effectivePlanRef}
      hasExplicitPlan={hasExplicitPlan}
      followLatest={autoSelect}
      pinned={pinned}
      onFollowLatest={followCurrent}
      initialContext={context}
      catalog={catalog}
      projectionTab={projectionTab}
      onProjectionTab={setProjectionTab}
      ganttMode={ganttMode}
      onGanttMode={setGanttMode}
    />
  );
}
function PlanWorkspace(props) {
  const context = props.initialContext;
  const navigation = [context.plan_ref, context.follow_latest, context.range_start, context.range_end];
  return <WorkspacePage {...props} key={JSON.stringify(navigation)} />;
}
export { PlanWorkspace };
export default PlanWorkspace;
