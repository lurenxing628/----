import GanttGraph from './GanttGraph.js';
import GanttPresentationUI from './GanttPresentationUI.jsx';
import ResourceControls, { Button } from './ResourceControls.jsx';
import BC from './RunBaselineControls.jsx';
import RunCandidateAnalysis from './RunCandidateAnalysis.jsx';
import A from './RunCandidateAPI.js';
import C from './RunCandidateControls.jsx';
import RunCandidateGantt from './RunCandidateGantt.jsx';
import RunCandidateModel from './RunCandidateModel.js';
import D from './RunDecisionAPI.js';
import RunDecisionComparison from './RunDecisionComparison.jsx';
import { failure, ref48 } from './shared/contract/kit.js';
import APSWorkbenchTransport from './shared/network/transport.js';
import React from './shared/runtime/react.js';
import { useAsyncAction } from './shared/session/async-action.js';
import { useQuery, useReadSeq } from './shared/session/query.js';
import { useDetailStack } from './shared/ui/detail-stack.js';
import WorkbenchCaption from './WorkbenchCaption.jsx';
import WorkbenchDatePickerModel from './WorkbenchDatePickerModel.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import { WorkbenchError, WorkbenchReference } from './WorkbenchReferences.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';

// One 导出 button opens the format dialog, the same walk as the plan, trial and actual-gantt exports.
// result 只收当前读取结果：刷新期间是 null，导出按钮保留但不可点；调用方按读取序号 key 重建本组件，打开的对话框随之收起。
function Export({ result, scope, query }) {
  const [format, setFormat] = React.useState(null);
  const exported = useAsyncAction();
  const d = result && result.data;
  const extraDelivery = d ? A.extraDeliveryCount(d) : 0;
  function cancel() {
    exported.cancel();
    setFormat(null);
  }
  function save() {
    if (!d || exported.busy || !format) return;
    const fmt = format;
    return exported.run(async (signal, isCurrent) => {
      const file = A.download(await A.export(d.candidate.candidate_ref, scope, result.meta.as_of, fmt, signal), result);
      if (!isCurrent()) return;
      APSWorkbenchTransport.saveBlob(file.filename, file.blob);
      setFormat(null);
      const batchNote = fmt === 'csv' && extraDelivery > 0 ? '，批次交付 ' + extraDelivery : '';
      return (
        WorkbenchTerms.download_started(file.filename) +
        '，共 ' +
        file.row_count +
        ' 条记录（安排 ' +
        d.task_count +
        '，未安排 ' +
        d.unplanned_operation_count +
        batchNote +
        '）。'
      );
    });
  }
  return (
    <div>
      <div className="rc-tools">
        <Button
          transfer="export"
          disabled={!d || exported.busy}
          onClick={() => {
            setFormat('csv');
            exported.clear();
          }}
        >
          导出
        </Button>
      </div>
      {query.trim() && <small>搜索不改变导出范围</small>}
      {exported.notice && <small role="status">{exported.notice}</small>}
      {format && (
        <ResourceControls.Modal
          title="导出候选方案"
          icon="file-output"
          onClose={cancel}
          footer={
            <>
              <Button onClick={cancel}>{exported.busy ? '取消导出' : '取消'}</Button>
              <Button transfer="export" className="btn primary" busy={exported.busy} onClick={save}>
                下载 {format.toUpperCase()}
              </Button>
            </>
          }
        >
          <div className="modal-b rc-export-summary">
            <div role="radiogroup" aria-label="候选导出格式" className="rc-export-format">
              {[
                ['csv', 'CSV'],
                ['xlsx', 'XLSX'],
              ].map(([key, text]) => (
                <label key={key}>
                  <input
                    type="radio"
                    name="rc-export-format"
                    value={key}
                    checked={format === key}
                    disabled={exported.busy}
                    onChange={() => setFormat(key)}
                  />
                  {text}
                </label>
              ))}
            </div>
            <p>
              <strong>{d.candidate.label}</strong>
            </p>
            <p>
              导出当前读取范围全部安排与未安排记录：安排 {d.task_count} 道，未安排 {d.unplanned_operation_count} 道
              {extraDelivery > 0
                ? '，另含无工序批次交付 ' + extraDelivery + ' 批（CSV 追加批次交付行，XLSX 见批次超期核对表）'
                : ''}
              。搜索不改变导出范围。
            </p>
            <C.ErrorBox error={exported.error} />
          </div>
        </ResourceControls.Modal>
      )}
    </div>
  );
}
const taskTabs = [
  ['tasks', '任务安排', 'chart-gantt'],
  ['unplanned', '未安排明细', 'circle-alert'],
];
const candidateTabs = [...taskTabs, ['delivery', '交付风险', 'circle-alert'], ['history', '采用记录', 'history']];
function Session({ view, initialContext, onNavigate, renderAdoption, renderTrial, navigation, runHistoryReturn }) {
  const M = RunCandidateModel,
    F = WorkbenchFormat,
    Analysis = RunCandidateAnalysis;
  const pageLocate = WorkbenchPageContext.usePageLocate();
  const isReference = initialContext.reference_view === true;
  const invalid =
    (initialContext.run_ref !== undefined && !ref48(initialContext.run_ref)) ||
    (initialContext.candidate_ref !== undefined && !ref48(initialContext.candidate_ref)) ||
    (isReference && !ref48(initialContext.run_ref));
  const [runRef, setRunRef] = React.useState(initialContext.run_ref === undefined ? null : initialContext.run_ref),
    [candidateRef, setCandidateRef] = React.useState(
      initialContext.candidate_ref === undefined ? null : initialContext.candidate_ref,
    );
  const [catalogQuery, setCatalogQuery] = React.useState({}),
    [scope, setScope] = React.useState(() => {
      const value = {};
      for (const key of ['range_start', 'range_end', 'batch_ref', 'sort', 'order'])
        if (initialContext[key] !== undefined) value[key] = initialContext[key];
      return value;
    });
  const [range, setRange] = React.useState({
      start: scope.range_start === undefined ? '' : scope.range_start,
      end: scope.range_end === undefined ? '' : scope.range_end,
    }),
    [rangeOpen, setRangeOpen] = React.useState(false);
  const [rangeError, setRangeError] = React.useState(null),
    [query, setQuery] = React.useState(initialContext.query === undefined ? '' : initialContext.query),
    [selected, setSelected] = React.useState(null);
  const [resourceFocus, setResourceFocus] = React.useState(() =>
    ref48(initialContext.resource_ref)
      ? { ref: initialContext.resource_ref, kind: initialContext.resource_kind === 'operator' ? 'operator' : 'machine' }
      : null,
  );
  const [baselineSelected, setBaselineSelected] = React.useState(null);
  const [changedOnly, setChangedOnly] = React.useState(false);
  const [pendingTarget, setPendingTarget] = React.useState(() => {
    const rowRef = ref48(initialContext.selected_row_ref) ? initialContext.selected_row_ref : null;
    const operationRef = ref48(initialContext.operation_ref) ? initialContext.operation_ref : null;
    if (!rowRef && !operationRef) return null;
    // 多段实绩工序的实占段序号跟着所选安排行恢复，定位到这一段；没有安排行时不单独生效。
    const segment =
      rowRef &&
      Number.isSafeInteger(initialContext.selected_segment_index) &&
      initialContext.selected_segment_index >= 0
        ? initialContext.selected_segment_index
        : null;
    return {
      rowRef,
      segment,
      operationRef,
      revealPage: pageLocate.locateBoard,
      crossPage: pageLocate.locateBoard,
      fromInitial: true,
    };
  });
  const detailTabs = view === 'delay' || isReference ? taskTabs : candidateTabs;
  const [tab, setTab] = React.useState(() =>
      detailTabs.some(([key]) => key === initialContext.candidate_tab) ? initialContext.candidate_tab : 'tasks',
    ),
    [revision, refresh] = React.useReducer((v) => v + 1, 0);
  const [analysisPaused, setAnalysisPaused] = React.useState(false),
    [historyPaused, setHistoryPaused] = React.useState(false);
  const [detailsOpen, setDetailsOpen] = React.useState(
    view === 'gantt' &&
      (ref48(initialContext.operation_ref) || ref48(initialContext.selected_row_ref)) &&
      initialContext.details_open !== false,
  );
  const [pendingDetailReveal, setPendingDetailReveal] = React.useState(false);
  const [detailReveal, setDetailReveal] = React.useState(null),
    [locateRequest, setLocateRequest] = React.useState(null);
  const locateSeqRef = React.useRef(0);
  const workspaceRef = React.useRef(null);
  const detailOpenerRef = React.useRef(null);
  const pendingReturnFocusRef = React.useRef(null);
  const detailsToggle = React.useRef(null);
  // 甘特 + 工序详情两栏的并排预算由 .rc-main 布局容器实测（data-detail-stacked），详情自动滚入读同一份结果。
  const candidateMain = React.useRef(null),
    isDetailStacked = useDetailStack(candidateMain, '.wb-gantt-detail-layout');
  // 回到完整读取范围（「完整候选」、范围外定位、末端工序不在当前范围）：原先带着读取范围时才是用户改了读取范围，解开回看或钻取进入时锁住的侧栏记忆；
  // 已在完整范围时只是原地重读，保锁。
  function resetScope() {
    if (Object.keys(scope).length) pageLocate.unlockSidebar();
    detailOpenerRef.current = null;
    pendingReturnFocusRef.current = null;
    setPendingDetailReveal(false);
    setDetailReveal(null);
    setScope({});
    setRange({ start: '', end: '' });
    setRangeError(null);
    setSelected(null);
    setBaselineSelected(null);
    setLocateRequest(null);
  }
  // 正式参考与候选的读取范围和读屏名称只在这一处分说法：正式读取不带起止时按本次排产日期范围（受理窗）筛选，找不到工序只能调整读取范围再定位；
  // 候选读取不带起止和批次时就是完整保存范围，找不到工序可回到完整保存范围定位。
  const rangeSide = isReference
    ? {
        readsAll: false,
        subject: '正式计划',
        refresh: '刷新排产时的正式计划',
        unscoped: { text: '本次排产日期范围', title: '本次排产日期范围' },
        reset: '恢复本次排产范围',
        notesTitle: '读取范围说明',
        exportNote: '',
        readFailed: '排产时的正式计划读取失败',
        outside: '当前读取范围内未找到这道工序，请调整读取范围后定位。',
        locate: '调整读取范围',
        onLocate: () => setRangeOpen(true),
      }
    : {
        readsAll: !scope.range_start && !scope.batch_ref,
        subject: '候选',
        refresh: '刷新候选方案',
        unscoped: { text: '全部时间', title: '全部保存时间' },
        reset: '完整候选',
        notesTitle: '范围与导出说明',
        exportNote: '导出当前读取范围的全部安排与未安排记录。',
        readFailed: '候选方案读取失败',
        outside: '这道工序位于当前查看范围之外，请打开完整保存范围定位。',
        locate: '完整保存范围定位',
        onLocate: resetScope,
      };
  // 候选目录同一次排产内翻页、筛选、刷新的读取进行中继续显示上一页（directory.shown）；目录忙时翻页、筛选、查看都不可用。
  const directory = useQuery((signal) => A.catalog(runRef, catalogQuery, signal), [runRef, catalogQuery, revision], {
    enabled: !!runRef && !invalid && !isReference,
    keep: runRef,
  });
  const read = useQuery(
    (signal) =>
      isReference
        ? D.referenceWorkspace(
            runRef,
            {
              ...scope,
              selected_candidate_ref: candidateRef,
              comparison_mode: 'admission_official',
              resource_view: initialContext.resource_view,
            },
            signal,
          )
        : A.workspace(candidateRef, scope, signal),
    [candidateRef, scope, revision, isReference, isReference ? runRef : null],
    { enabled: !!candidateRef && !invalid, keep: candidateRef },
  );
  const result = read.shown,
    data = result && result.data;
  const readSeq = useReadSeq(read.result),
    shownSeq = useReadSeq(result);
  React.useEffect(() => {
    if (data && !runRef) setRunRef(data.candidate.run_ref);
  }, [data, runRef]);
  const shown = data || null;
  // shown 是展示值：同一候选换范围的读取进行中继续显示上一次结果。live 表示主读取已交回当前读取身份的结果（read.result），
  // 读取进行中、失败或编号无效时为 false：新的采用预检和试调不交出候选；屏上旧范围里按旧行身份新选中、定位的入口
  // （甘特画板与原安排对照、明细「详情」、交付风险末端工序）一律锁住，缩放、滚动与搜索输入照常。发起主读取的入口
  // （刷新、读取范围、完整候选、换候选）都先清掉选中，所以读取期间详情里没有工序、也没有可定位的选中。
  const live = Boolean(read.result);
  // 子读取等主结果就绪后才发起。同一候选原地刷新时，完整依据和采用记录经 keep 继续显示上一次结果（shown），
  // 可比较状态、变化工序集合和「只看变化」不在刷新期间假翻转，甘特画板不因此归零；取消读取、出错或换候选时保留值清空。
  // 依赖主读取当前结果的跳转与定位只认 live 和各子读取当前的 result（analysisReady / History busy）。
  // 采用记录只属于候选本身，不随主读取的读取范围重读；刷新与采用确收（historyRead.reload）时才重读。
  const analysisRead = useQuery(
    (signal) => A.analysis(candidateRef, signal),
    [candidateRef, revision, analysisPaused],
    { enabled: !!shown && !analysisPaused && !isReference, keep: candidateRef },
  );
  const historyRead = useQuery((signal) => A.adoptions(candidateRef, signal), [candidateRef, revision], {
    enabled: !!shown && tab === 'history' && !historyPaused && !isReference,
    keep: candidateRef,
  });
  const analysis = shown && analysisRead.shown ? analysisRead.shown.data : null,
    analysisReady = live && !!analysisRead.result;
  WorkbenchCaption.useCaption(
    shown && !read.loading && !read.error && shown.candidate.label
      ? {
          reference: isReference ? shown.plan_ref || shown.reference.baseline_ref : shown.candidate.candidate_ref,
          label: isReference ? '排产时的正式计划' : '当前候选',
          name: shown.candidate.label,
          status: isReference
            ? '已保存的正式安排 · 只读'
            : WorkbenchTerms.candidate + ' · ' + WorkbenchTerms.candidate_status(shown.candidate.status),
        }
      : null,
  );
  const prepared = React.useMemo(() => {
    if (!shown) return null;
    const facts = M.prepare(shown);
    facts.graph = GanttGraph.create(shown.gantt_graph);
    return facts;
  }, [shown]);
  const tasks = React.useMemo(
    () => (prepared ? M.matching(prepared, query, resourceFocus) : []),
    [prepared, query, resourceFocus && resourceFocus.ref, resourceFocus && resourceFocus.kind],
  );
  const unplanned = React.useMemo(
    () => (prepared ? M.matching(prepared, query, resourceFocus, true) : []),
    [prepared, query, resourceFocus && resourceFocus.ref, resourceFocus && resourceFocus.kind],
  );
  // 屏上范围说明（页头与折叠说明的查看范围、指定批次、筛选视图）读展示结果自带的读取范围（time_scope、batch_ref）：换范围读取进行中屏上仍是上一次结果，
  // 说明随它留到新结果交回；首次尚无结果时读请求的显式范围。都没有起止时按本侧的不带起止读法取词。
  const timeScope = shown ? shown.time_scope : scope,
    shownBatchRef = shown ? shown.batch_ref : scope.batch_ref;
  const filteredView = !!(timeScope.range_start || shownBatchRef || resourceFocus || query.trim());
  const canCompare = !!analysis && analysis.baseline.comparison_available;
  const changed = React.useMemo(() => new Set(analysis ? analysis.operations.changed_operation_refs : []), [analysis]);
  const rawBaseline = BC.useBaseline(shown, canCompare);
  const baseline = {
    ...rawBaseline,
    toggle: (next) => {
      rawBaseline.toggle(next);
      if (!next) {
        setBaselineSelected(null);
      }
    },
  };
  const displayChangedOnly = canCompare && changedOnly;
  const chosen = selected && selected.result === result ? selected.task : null,
    chosenSegment = chosen ? selected.segment : null;
  const chosenBaseline =
    !chosen &&
    baseline.enabled &&
    baseline.result &&
    baselineSelected &&
    baselineSelected.result === result &&
    baselineSelected.baselineResult === baseline.result &&
    (!displayChangedOnly || changed.has(baselineSelected.item.comparison.operation_ref))
      ? baselineSelected.item
      : null;
  // 定位一道工序时放宽遮住它的资源焦点、搜索词和「只看变化」；返回是否清掉了搜索词——它是侧栏记忆键，用户发起的定位据此解锁（locateByUser）。
  function relaxFiltersForFact(fact, isUnplanned = false, segIndex = null, focusOverride) {
    const activeFocus = focusOverride !== undefined ? focusOverride : resourceFocus;
    if (activeFocus) {
      const resourceOk = isUnplanned
        ? M.resourceMatches(fact.task, activeFocus)
        : M.occupies(fact, fact.task, activeFocus, prepared.range, segIndex);
      if (!resourceOk) setResourceFocus(null);
    }
    const searchCleared = Boolean(query.trim()) && !M.matchesQuery(fact, query);
    if (searchCleared) setQuery('');
    if (!isUnplanned && displayChangedOnly && !changed.has(fact.task.operation_ref)) setChangedOnly(false);
    return searchCleared;
  }
  function requestLocate(side, rowRef, segIndex, { revealPage = false, crossPage = false } = {}) {
    if (!rowRef) return;
    locateSeqRef.current += 1;
    setLocateRequest({ side, rowRef, segIndex: segIndex ?? null, revealPage, crossPage, seq: locateSeqRef.current });
  }
  function locateCandidate(rowRef, segIndex = null, { revealPage = true, crossPage = false, focusOverride } = {}) {
    const fact = prepared.taskIndex.get(rowRef);
    if (!fact) return false;
    const searchCleared = relaxFiltersForFact(fact, false, segIndex, focusOverride);
    requestLocate('candidate', rowRef, segIndex, { revealPage, crossPage });
    return searchCleared;
  }
  // 用户在页内定位一道工序（甘特定位、明细看详情、末端与关联工序）：为露出它清掉了搜索词时解开侧栏锁；入口定位在 effect 里放宽筛选，不解锁。
  function locateByUser(rowRef, segIndex = null, options) {
    if (locateCandidate(rowRef, segIndex, options)) pageLocate.unlockSidebar();
  }
  function search(value) {
    if (value !== query) pageLocate.unlockSidebar();
    if (pendingTarget && !pendingTarget.fromInitial) setPendingTarget(null);
    setQuery(value);
  }
  function consumeLocate(seq) {
    setLocateRequest((prev) => (prev && prev.seq === seq ? null : prev));
  }
  function onChangedOnlyChange(value) {
    setChangedOnly(value);
    if (value && baselineSelected && !changed.has(baselineSelected.item.comparison.operation_ref))
      setBaselineSelected(null);
  }
  React.useEffect(() => {
    if (!pendingDetailReveal || !pageLocate.scrollRestored) return;
    setPendingDetailReveal(false);
    setDetailReveal({ focusHeading: false });
  }, [pendingDetailReveal, pageLocate.scrollRestored]);
  function targetInWindow(fact, focus, seg) {
    return Boolean(
      fact &&
        (focus
          ? M.occupies(fact, fact.task, focus, prepared.range, seg)
          : seg === null || !fact.segments || M.occupies(fact, fact.task, null, prepared.range, seg)),
    );
  }
  // 待定位的目标（含入口的跨页定位与窄窗自动展开定位）一直保留到当前 read.result 就绪后结算：读取失败后的刷新重试与调整读取范围都接着定位它。
  React.useEffect(() => {
    if (!read.result || !shown || !pendingTarget) return;
    const pendingFact = pendingTarget.rowRef && prepared.taskIndex.get(pendingTarget.rowRef);
    const exactFact =
      pendingFact && (!pendingTarget.operationRef || pendingFact.task.operation_ref === pendingTarget.operationRef)
        ? pendingFact
        : null;
    const taskFact =
      exactFact ||
      (pendingTarget.operationRef
        ? prepared.items.find((item) => item.task.operation_ref === pendingTarget.operationRef)
        : null);
    const unplannedFact =
      !taskFact && pendingTarget.operationRef
        ? prepared.unplanned.find((item) => item.task.operation_ref === pendingTarget.operationRef)
        : null;
    const pendingFocus = pendingTarget.resourceFocus || undefined;
    const targetSegment =
      exactFact && Number.isInteger(pendingTarget.segment) && pendingTarget.segment >= 0 ? pendingTarget.segment : null;
    const taskVisible = targetInWindow(taskFact, pendingFocus, targetSegment);
    if (taskVisible || unplannedFact) {
      const targetFact = taskVisible ? taskFact : unplannedFact;
      if (pendingFocus) {
        setResourceFocus(pendingFocus);
        if (query) setQuery('');
        if (changedOnly) setChangedOnly(false);
      }
      setSelected({ task: targetFact.task, result: read.result, segment: taskVisible ? targetSegment : null });
      setBaselineSelected(null);
      setPendingTarget(null);
      setRangeError(null);
      if (taskVisible) {
        if (!pendingTarget.revealPage && (!pendingTarget.fromInitial || initialContext.details_open !== false))
          setDetailsOpen(true);
        locateCandidate(taskFact.task.row_ref, targetSegment, {
          revealPage: pendingTarget.revealPage,
          crossPage: pendingTarget.crossPage,
          focusOverride: pendingFocus,
        });
      } else {
        relaxFiltersForFact(unplannedFact, true, null, pendingFocus);
        setTab('unplanned');
        if (!pendingTarget.fromInitial || initialContext.details_open !== false) setDetailsOpen(true);
        if (pendingTarget.crossPage) {
          pageLocate.consumeLocateBoard();
          if (pageLocate.scrollRestored) setDetailReveal({ focusHeading: false });
          else setPendingDetailReveal(true);
        } else if (!pendingTarget.fromInitial) {
          setDetailReveal({ focusHeading: false });
        }
      }
    } else if (pendingTarget.expandRangeIfOutside && !rangeSide.readsAll && !isReference) {
      setPendingTarget({ ...pendingTarget, expandRangeIfOutside: false });
      resetScope();
    } else if (rangeSide.readsAll) {
      if (pendingTarget.crossPage) pageLocate.consumeLocateBoard();
      setRangeError(
        failure(
          taskFact
            ? '完整保存范围中这道工序未占用指定资源，请核对明细中的定位编号。'
            : '完整保存范围中缺少这道工序，请核对明细中的定位编号。',
        ),
      );
      setPendingTarget(null);
    } else {
      if (pendingTarget.crossPage) {
        pageLocate.consumeLocateBoard();
        setPendingTarget((prev) => (prev && prev.crossPage ? { ...prev, crossPage: false, revealPage: false } : prev));
      }
      setRangeError(failure(rangeSide.outside));
    }
  }, [read.result, pendingTarget]);
  const remembered = {
    ...initialContext,
    ...(runRef ? { run_ref: runRef } : {}),
    ...(candidateRef ? { candidate_ref: candidateRef } : {}),
    query,
    candidate_tab: tab,
  };
  for (const key of [
    'range_start',
    'range_end',
    'batch_ref',
    'sort',
    'order',
    'selected_row_ref',
    'selected_segment_index',
    'operation_ref',
    'resource_kind',
    'resource_ref',
    'details_open',
  ])
    delete remembered[key];
  Object.assign(
    remembered,
    scope,
    resourceFocus ? { resource_kind: resourceFocus.kind, resource_ref: resourceFocus.ref } : {},
    chosen
      ? {
          operation_ref: chosen.operation_ref,
          ...(chosen.row_ref
            ? {
                selected_row_ref: chosen.row_ref,
                ...(chosenSegment !== null ? { selected_segment_index: chosenSegment } : {}),
              }
            : {}),
          ...(view === 'gantt' && !detailsOpen ? { details_open: false } : {}),
        }
      : {},
  );
  for (const key of Object.keys(remembered)) if (remembered[key] === undefined) delete remembered[key];
  WorkbenchPageContext.useSnapshot(remembered, !!shown && !read.loading && !read.error && !invalid);
  // 从本页打开的页面以本页当前状态为返回链接；「返回方案对比」优先回到返回链接指的方案对比，地址深链没有时按基准推出。
  const back = { view, context: remembered },
    comparison = RunDecisionComparison.comparisonReturn(initialContext);
  function choose(candidate) {
    if (pageLocate.locateBoard) pageLocate.consumeLocateBoard();
    pageLocate.unlockSidebar();
    detailOpenerRef.current = null;
    pendingReturnFocusRef.current = null;
    setPendingDetailReveal(false);
    setDetailReveal(null);
    setCandidateRef(candidate.candidate_ref);
    setResourceFocus(null);
    setScope({});
    setRange({ start: '', end: '' });
    setRangeError(null);
    setQuery('');
    setSelected(null);
    setBaselineSelected(null);
    setLocateRequest(null);
    rawBaseline.toggle(false);
    setChangedOnly(false);
    setPendingTarget(null);
    setAnalysisPaused(false);
    setHistoryPaused(false);
  }
  // segment 是实占段序号，null 表示整道工序；在批次视图点整道条或从明细表选中都是整道工序。
  // 鼠标点击或 Enter/Space 激活自动展开详情抽屉（openDetails=true）；方向键步进（openDetails=false）不改变抽屉开关态。
  function select(task, segment = null, openDetails = true) {
    detailOpenerRef.current = null;
    setPendingDetailReveal(false);
    setSelected(task ? { task, result, segment } : null);
    if (task) {
      setBaselineSelected(null);
      setPendingTarget(null);
      setRangeError(null);
    }
    if (task && openDetails) {
      setDetailsOpen(true);
      setDetailReveal({ focusHeading: false });
    } else {
      setDetailReveal(null);
    }
  }
  function selectBaseline(item, openDetails = true, { locate = false } = {}) {
    detailOpenerRef.current = null;
    setPendingDetailReveal(false);
    setBaselineSelected(item ? { item, result, baselineResult: baseline.result } : null);
    if (item) {
      setSelected(null);
      setPendingTarget(null);
      setRangeError(null);
    }
    if (item && openDetails) {
      setDetailsOpen(true);
      setDetailReveal({ focusHeading: false });
    } else {
      setDetailReveal(null);
    }
    if (item && locate && item.segment) {
      requestLocate('baseline', item.segment.row_ref, item.segIndex, { revealPage: false });
    }
  }
  function chooseTab(value) {
    if (value !== tab) pageLocate.unlockSidebar();
    setTab(value);
  }
  function collapseDetails() {
    pendingReturnFocusRef.current = { opener: detailOpenerRef.current, fallbackToToggle: true };
    detailOpenerRef.current = null;
    setPendingDetailReveal(false);
    setDetailReveal(null);
    setDetailsOpen(false);
  }
  React.useLayoutEffect(() => {
    const req = pendingReturnFocusRef.current;
    if (!req) return;
    pendingReturnFocusRef.current = null;
    if (document.querySelector('[role="dialog"][aria-modal="true"]')) return;
    const opener = req.opener;
    let target = null;
    if (
      opener &&
      opener.node &&
      opener.node.isConnected &&
      !opener.node.disabled &&
      opener.node.getClientRects().length > 0
    ) {
      target = opener.node;
    } else if (opener && workspaceRef.current) {
      const sel = opener.rowRef
        ? '[data-candidate-task-list] [data-row-ref="' + opener.rowRef + '"] button:not(:disabled)'
        : '[data-candidate-task-list] [data-operation-ref="' + opener.operationRef + '"] button:not(:disabled)';
      const candidate = workspaceRef.current.querySelector(sel);
      if (candidate && candidate.getClientRects().length > 0) target = candidate;
    }
    if (!target && req.fallbackToToggle && detailsToggle.current && detailsToggle.current.isConnected) {
      target = detailsToggle.current;
    }
    if (target) {
      target.focus({ preventScroll: true });
      const scroller = target.closest('.page-content');
      if (scroller) {
        const rect = target.getBoundingClientRect();
        const bounds = scroller.getBoundingClientRect();
        if (rect.top < bounds.top || rect.bottom > bounds.bottom) {
          target.scrollIntoView({ block: 'nearest', inline: 'nearest' });
        }
      }
    }
  }, [detailsOpen, chosen, chosenBaseline]);
  function lastOperation(task, nextFocus, segIndex = null) {
    const targetSeg = Number.isInteger(segIndex) && segIndex >= 0 ? segIndex : null;
    const fact = prepared.taskIndex.get(task.row_ref);
    const inWindow = targetInWindow(fact, nextFocus, targetSeg);
    const dropBatch = Boolean(nextFocus && scope.batch_ref && !isReference);
    if (inWindow && !dropBatch) {
      if (nextFocus) {
        setResourceFocus(nextFocus);
        if (query) {
          setQuery('');
          pageLocate.unlockSidebar();
        }
        if (changedOnly) setChangedOnly(false);
      }
      select(fact.task, targetSeg, false);
      locateByUser(fact.task.row_ref, targetSeg, { revealPage: true, focusOverride: nextFocus });
      return;
    }
    const probe = Boolean(!isReference && scope.batch_ref && !fact);
    if (dropBatch) {
      if (query) setQuery('');
      if (changedOnly) setChangedOnly(false);
    }
    setPendingTarget({
      rowRef: task.row_ref,
      segment: targetSeg,
      operationRef: task.operation_ref || null,
      resourceFocus: nextFocus || null,
      revealPage: true,
      crossPage: false,
      expandRangeIfOutside: Boolean(probe && scope.range_start),
    });
    if ((inWindow && dropBatch) || probe) {
      const nextScope = { ...scope };
      delete nextScope.batch_ref;
      pageLocate.unlockSidebar();
      detailOpenerRef.current = null;
      setPendingDetailReveal(false);
      setDetailReveal(null);
      setScope(nextScope);
      setRangeError(null);
      setSelected(null);
      setBaselineSelected(null);
      setLocateRequest(null);
      return;
    }
    setRangeError(null);
    if (!rangeSide.readsAll && !isReference) resetScope();
  }
  function navigateDiagnosisTarget(target) {
    const ctx = target.context;
    const sameCandidate =
      (!ctx.candidate_ref || ctx.candidate_ref === candidateRef) && (!ctx.run_ref || ctx.run_ref === runRef);
    if (view === 'gantt' && target.view === 'gantt' && sameCandidate && !isReference) {
      const nextFocus = ref48(ctx.resource_ref)
        ? { ref: ctx.resource_ref, kind: ctx.resource_kind === 'operator' ? 'operator' : 'machine' }
        : undefined;
      const segIndex =
        Number.isInteger(ctx.selected_segment_index) && ctx.selected_segment_index >= 0
          ? ctx.selected_segment_index
          : null;
      if (ctx.candidate_tab === 'unplanned') {
        chooseTab('unplanned');
        if (ctx.operation_ref) {
          const unplannedFact =
            prepared && prepared.unplanned.find((item) => item.task.operation_ref === ctx.operation_ref);
          if (unplannedFact) {
            relaxFiltersForFact(unplannedFact, true, null, nextFocus);
            select(unplannedFact.task, null, true);
          } else {
            setRangeError(null);
            setPendingTarget({
              rowRef: null,
              segment: null,
              operationRef: ctx.operation_ref,
              resourceFocus: null,
              revealPage: true,
              crossPage: false,
            });
            if (!rangeSide.readsAll) resetScope();
          }
        }
        return;
      }
      if (ctx.selected_row_ref) {
        if (tab !== 'tasks') chooseTab('tasks');
        lastOperation({ row_ref: ctx.selected_row_ref, operation_ref: ctx.operation_ref || null }, nextFocus, segIndex);
        return;
      }
    }
    onNavigate(target.view, { ...ctx, return_to: back }, target.locate_board ? { locateBoard: true } : undefined);
  }
  function reload() {
    detailOpenerRef.current = null;
    pendingReturnFocusRef.current = null;
    setPendingDetailReveal(false);
    setDetailReveal(null);
    setSelected(null);
    setBaselineSelected(null);
    setLocateRequest(null);
    setAnalysisPaused(false);
    setHistoryPaused(false);
    refresh();
  }
  function rangeSubmit(e) {
    e.preventDefault();
    try {
      const time = WorkbenchDatePickerModel.factoryTime;
      const range_start = time(range.start),
        range_end = time(range.end);
      A.checkRange({ range_start, range_end });
      if (range_start !== scope.range_start || range_end !== scope.range_end) pageLocate.unlockSidebar();
      if (!isReference) setPendingTarget(null);
      detailOpenerRef.current = null;
      setPendingDetailReveal(false);
      setDetailReveal(null);
      setScope({ ...scope, range_start, range_end });
      setRangeError(null);
      setSelected(null);
      setBaselineSelected(null);
      setLocateRequest(null);
    } catch (error) {
      setRangeError(error);
    }
  }
  const historyError = tab === 'history' && !historyPaused ? historyRead.error : null;
  const scopeRange = timeScope.range_start ? F.rangeWithTitle(timeScope.range_start, timeScope.range_end) : null;
  const rangeLabel = scopeRange
    ? { text: scopeRange.text, title: scopeRange.title + '（不含结束时刻）' }
    : rangeSide.unscoped;
  return (
    <div ref={workspaceRef} className="plana run-candidate-workspace" data-run-candidate-workspace>
      <h2 className="wb-page-title">
        {isReference
          ? '排产时的正式计划甘特'
          : view === 'delay'
            ? '候选交付风险'
            : view === 'gantt'
              ? '候选甘特'
              : '候选排产结果'}
      </h2>
      <div className="rc-heading scheduling-page-tools">
        {navigation}
        <div className="rc-tools">
          <div className="rc-nav">
            {(comparison || initialContext.reference_candidate_ref || initialContext.comparison_mode) && (
              <Button
                icon="chevron-left"
                onClick={() =>
                  comparison
                    ? onNavigate(comparison.view, comparison.context)
                    : onNavigate('analysis', {
                        run_ref: runRef,
                        candidate_ref: candidateRef,
                        reference_candidate_ref: initialContext.reference_candidate_ref,
                        comparison_mode: initialContext.comparison_mode || 'candidates',
                        ...scope,
                      })
                }
              >
                返回方案对比
              </Button>
            )}
            <Button
              icon="chevron-left"
              onClick={() => onNavigate(runHistoryReturn.view, runHistoryReturn.context, runHistoryReturn.options)}
            >
              返回排产记录
            </Button>
          </div>
          <div className="rc-actions">
            {!isReference &&
              shown &&
              renderAdoption(live ? candidateRef : null, {
                candidateDisplay:
                  shown.candidate.candidate_ref === candidateRef
                    ? { candidate_ref: candidateRef, label: shown.candidate.label }
                    : undefined,
                candidateCatalog: directory.result ? directory.result.data.candidates : [],
                onAdopted: historyRead.reload,
              })}
            {!isReference && renderTrial({ candidateRef, scope, query, resourceFocus, disabled: !live, back })}
            <Button
              icon="refresh-cw"
              aria-label={rangeSide.refresh}
              disabled={invalid || (!runRef && !candidateRef) || read.loading || directory.loading}
              onClick={reload}
            />
          </div>
        </div>
      </div>
      {invalid && <C.ErrorBox error={failure('记录编号无效，请从排产记录重新打开。')} />}
      {!runRef && !candidateRef && (
        <div className="rc-empty" role="status">
          请从排产记录里打开候选方案。
        </div>
      )}
      {runRef && !isReference && (
        <>
          <C.ErrorBox error={directory.error} />
          <C.Catalog
            result={directory.shown}
            selectedRef={candidateRef}
            busy={directory.loading}
            query={catalogQuery}
            onQuery={(change, paging) =>
              setCatalogQuery((q) => ({
                ...q,
                ...change,
                page: paging ? change.page : 1,
              }))
            }
            onSelect={choose}
          />
        </>
      )}
      <WorkbenchError error={read.error} fallback={rangeSide.readFailed + '，请刷新后重试。'} />
      {(read.loading || directory.loading) && (
        <p className="rc-muted" role="status">
          {isReference ? '正在读取排产时的正式计划。' : '正在读取这个候选方案。'}
        </p>
      )}
      {read.error && (
        <div className="rc-empty">{rangeSide.readFailed}，可打开“读取范围”调整日期后点“应用范围”，或点击刷新重试。</div>
      )}
      {(analysisRead.loading || historyRead.loading) && (
        <div className="rc-tools">
          <span role="status">正在核对这个候选方案的完整依据。</span>
          <Button
            icon="x"
            aria-label="取消候选比较读取"
            onClick={() => {
              if (analysisRead.loading) setAnalysisPaused(true);
              if (historyRead.loading) setHistoryPaused(true);
            }}
          >
            取消读取
          </Button>
        </div>
      )}
      {(analysisPaused || (tab === 'history' && historyPaused)) && (
        <div className="rc-tools">
          <span role="status">候选比较读取已取消。</span>
          <Button icon="refresh-cw" onClick={reload}>
            刷新候选比较
          </Button>
        </div>
      )}
      {runRef && !candidateRef && <div className="rc-empty">尚未选择这次排产里的候选方案。</div>}
      {initialContext.drill_range_adjusted && (
        <p className="rc-muted" role="status">
          定位时间窗已覆盖目标安排；返回方案对比后恢复原查看窗。
        </p>
      )}
      {resourceFocus && (
        <p className="rc-muted" role="status">
          当前按指定{M.kindLabels[resourceFocus.kind]}查看安排。
          <WorkbenchReference value={resourceFocus.ref} />
        </p>
      )}
      {shown && (
        <>
          {isReference ? (
            <details className="rc-reasons">
              <summary>来源与记录编号</summary>
              <div>排产时保存的正式计划：{shown.candidate.label}</div>
              <div>本次刷新：{M.timeLabel(result.meta.as_of)}</div>
              <WorkbenchReference
                entries={{
                  正式计划编号: shown.plan_ref || shown.reference.baseline_ref,
                  来源候选: shown.reference.source_candidate_ref,
                }}
              />
            </details>
          ) : (
            <C.Generation key={shown.candidate.candidate_ref} data={shown} analysis={analysis} meta={result.meta} />
          )}
          <C.ErrorBox error={analysisPaused ? null : analysisRead.error} />
        </>
      )}
      {ref48(candidateRef) && !invalid && (
        <>
          <div className="rc-heading">
            <span>
              <span title={rangeLabel.title}>
                查看范围：{rangeLabel.text}
                {shownBatchRef && ' · 指定批次'}
              </span>
              {shown && ' · 当前显示 ' + tasks.length + ' 道安排'}
            </span>
            <div className="rc-tools">
              <Button icon="calendar-days" aria-expanded={rangeOpen} onClick={() => setRangeOpen(!rangeOpen)}>
                读取范围
              </Button>
              {shown && !isReference && (
                <Export
                  key={readSeq !== null ? readSeq : 'unavailable'}
                  result={read.result}
                  scope={scope}
                  query={query}
                />
              )}
            </div>
          </div>
          {rangeOpen && (
            <form className="rc-range" onSubmit={rangeSubmit}>
              <label>
                开始
                <input
                  type="text"
                  data-picker-type="factory-local"
                  placeholder="2026-10-12 08:30"
                  spellCheck={false}
                  aria-label={rangeSide.subject + '读取开始'}
                  value={range.start}
                  onChange={(e) => setRange({ ...range, start: e.target.value })}
                />
              </label>
              <label>
                结束
                <input
                  type="text"
                  data-picker-type="factory-local"
                  placeholder="2026-10-14 18:00"
                  spellCheck={false}
                  aria-label={rangeSide.subject + '读取结束'}
                  value={range.end}
                  onChange={(e) => setRange({ ...range, end: e.target.value })}
                />
              </label>
              <Button icon="check" type="submit">
                应用范围
              </Button>
              <Button icon="chart-gantt" onClick={resetScope}>
                {rangeSide.reset}
              </Button>
            </form>
          )}
          <C.ErrorBox error={rangeError} />
          {rangeError && pendingTarget && <Button onClick={rangeSide.onLocate}>{rangeSide.locate}</Button>}
        </>
      )}
      {shown && (
        <>
          <details className="rc-reasons">
            <summary>{rangeSide.notesTitle}</summary>
            <div>
              全方案共 {shown.candidate_task_count} 道安排；当前读取范围 {shown.task_count} 道安排。
            </div>
            <div>
              未安排工序：{shown.unplanned_operation_count} 道。这些工序没有时间区间，按批次范围读取，保留在未安排明细。
            </div>
            <div>
              时间边界：{rangeLabel.title}。时间筛选保留相交安排的完整起止。零工时工序按发生时刻筛选，结束边界不包含。
            </div>
            {shown.batch_ref && <WorkbenchReference entries={{ 筛选批次编号: shown.batch_ref }} />}
            <div>{rangeSide.exportNote}搜索和指定资源只筛选页面显示。</div>
          </details>
          {view === 'delay' && (
            <C.Delivery
              data={shown.delivery_risks}
              busy={!live}
              onLast={lastOperation}
              onDiagnosisTarget={live ? navigateDiagnosisTarget : null}
            />
          )}
          {(() => {
            const detailVisible = view === 'gantt' ? detailsOpen : !['delivery', 'history'].includes(tab);
            return (
              <GanttPresentationUI.ExpandableFrame
                frameRef={candidateMain}
                className="rc-main wb-gantt-detail-layout"
                data-details-open={detailVisible || undefined}
                render={({ expanded, toggle }) => (
                  <>
                    <div className="wb-gantt-main-column">
                      <RunCandidateGantt
                        key={shown.candidate.candidate_ref}
                        data={shown}
                        prepared={prepared}
                        busy={!live}
                        canCompare={canCompare}
                        changedOps={changed}
                        baseline={baseline}
                        changedOnly={displayChangedOnly}
                        onChangedOnlyChange={onChangedOnlyChange}
                        query={query}
                        onQuery={search}
                        selected={chosen}
                        selectedSegment={chosenSegment}
                        baselineSelected={chosenBaseline}
                        locateRequest={locateRequest}
                        onConsumeLocate={consumeLocate}
                        onLocateCandidate={locateByUser}
                        scrollRestored={pageLocate.scrollRestored}
                        onConsumeCrossPageLocate={pageLocate.consumeLocateBoard}
                        onSelect={select}
                        onBaselineSelect={selectBaseline}
                        resourceFocus={resourceFocus}
                        subject={rangeSide.subject}
                        expanded={expanded}
                        onToggleExpanded={toggle}
                        toolbarActions={
                          view === 'gantt' && (
                            <Button
                              ref={detailsToggle}
                              icon={detailsOpen ? 'panel-right-close' : 'panel-right-open'}
                              aria-expanded={detailsOpen}
                              aria-controls={detailsOpen ? 'candidate-gantt-detail' : undefined}
                              onClick={() => {
                                detailOpenerRef.current = null;
                                setPendingDetailReveal(false);
                                setDetailReveal(!detailsOpen ? { focusHeading: false } : null);
                                setDetailsOpen(!detailsOpen);
                              }}
                            >
                              详情
                            </Button>
                          )
                        }
                      />
                    </div>
                    {detailVisible && (
                      <C.Detail
                        task={chosen}
                        segmentIndex={chosenSegment}
                        baselineItem={chosenBaseline}
                        data={shown}
                        prepared={prepared}
                        reveal={detailReveal}
                        onRevealed={() => setDetailReveal(null)}
                        isStacked={isDetailStacked}
                        onRelated={(taskRef) => lastOperation({ row_ref: taskRef })}
                        onCollapse={view === 'gantt' ? collapseDetails : undefined}
                        onClose={() => {
                          pendingReturnFocusRef.current = { opener: detailOpenerRef.current, fallbackToToggle: false };
                          detailOpenerRef.current = null;
                          setPendingDetailReveal(false);
                          setDetailReveal(null);
                          setSelected(null);
                          setBaselineSelected(null);
                        }}
                      />
                    )}
                  </>
                )}
              />
            );
          })()}
          <section aria-label={rangeSide.subject + '明细'}>
            <C.DetailTabs
              label={rangeSide.subject + '明细类别'}
              prefix="rc-detail-tab-"
              panel="rc-detail-panel"
              active={tab}
              choices={detailTabs}
              onChange={chooseTab}
            />
            <div role="tabpanel" id="rc-detail-panel" aria-labelledby={'rc-detail-tab-' + tab}>
              {tab === 'history' ? (
                <>
                  <C.ErrorBox error={historyError} />
                  {historyRead.shown && (
                    <Analysis.History
                      data={historyRead.shown.data}
                      busy={!live || !historyRead.result}
                      onPlan={(plan) => onNavigate('analysis', { plan_ref: plan.plan_ref, return_to: back })}
                    />
                  )}
                </>
              ) : tab === 'delivery' ? (
                analysis && (
                  <Analysis.Batches
                    key={analysis.candidate_ref}
                    data={analysis}
                    busy={!analysisReady}
                    onLast={(task) => {
                      lastOperation(task);
                      chooseTab('tasks');
                    }}
                    onDiagnosisTarget={analysisReady ? navigateDiagnosisTarget : null}
                    onBatch={(row) =>
                      onNavigate('gantt', {
                        run_ref: analysis.run_ref,
                        candidate_ref: analysis.candidate_ref,
                        batch_ref: row.batch_ref,
                        candidate_tab: 'tasks',
                        return_to: back,
                      })
                    }
                  />
                )
              ) : (
                <RunCandidateGantt.TaskList
                  key={tab + ':' + query + ':' + shownSeq}
                  tasks={tab === 'tasks' ? tasks : unplanned}
                  selected={chosen}
                  busy={!live}
                  onDetails={(task) => {
                    const active = document.activeElement;
                    const openerNode =
                      active && active.closest && active.closest('[data-candidate-task-list]') ? active : null;
                    select(task, null);
                    detailOpenerRef.current = {
                      node: openerNode,
                      rowRef: task.row_ref || null,
                      operationRef: task.operation_ref,
                    };
                    setDetailReveal({ focusHeading: true });
                    if (tab === 'tasks') locateByUser(task.row_ref, null, { revealPage: false });
                  }}
                  planned={tab === 'tasks'}
                  subject={rangeSide.subject}
                />
              )}
            </div>
          </section>
          {analysis &&
            (filteredView ? (
              <details className="rc-reasons">
                <summary>全方案交付与变化</summary>
                <Analysis.Overview data={analysis} />
              </details>
            ) : (
              <Analysis.Overview data={analysis} />
            ))}
        </>
      )}
    </div>
  );
}
function RunCandidateWorkspace(props) {
  const context = props.initialContext,
    identity = [
      context.run_ref,
      context.candidate_ref,
      context.range_start,
      context.range_end,
      context.batch_ref,
      context.operation_ref,
      context.selected_row_ref,
      context.selected_segment_index,
      context.reference_view,
      context.plan_ref,
      context.comparison_mode,
      context.resource_view,
      context.resource_kind,
      context.resource_ref,
    ];
  return props.view === 'analysis' ? (
    <RunDecisionComparison.Workspace key={JSON.stringify(identity)} {...props} />
  ) : (
    <Session key={JSON.stringify(identity)} {...props} />
  );
}
export { RunCandidateWorkspace };
export default RunCandidateWorkspace;
