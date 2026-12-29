import api from './FieldAPI.js';
import { Button, ErrorBox, Feedback } from './FieldControls.jsx';
import FieldDetail from './FieldDetail.jsx';
import FieldDraftModel from './FieldDraftModel.js';
import FieldFiles from './FieldFiles.jsx';
import FieldFilters from './FieldFilters.jsx';
import FieldTable from './FieldTable.jsx';
import { Pager, useFormErrorReveal } from './ResourceControls.jsx';
import T from './shared/network/transport.js';
import React from './shared/runtime/react.js';
import S from './shared/session/command-session.js';
import { useQuery } from './shared/session/query.js';
import { subjectGuardDirty } from './shared/session/subject-lifecycle.js';
import { watchUserInterrupt } from './shared/ui/user-interrupt.js';
import WorkbenchCaption from './WorkbenchCaption.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchHandlerMemory from './WorkbenchHandlerMemory.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';

function firstEnabledButton(nodes) {
  for (const btn of nodes) {
    if (!btn.disabled && btn.getAttribute('aria-disabled') !== 'true') return btn;
  }
  return null;
}

function scrollTargetIntoBounds(target) {
  const rect = target.getBoundingClientRect();
  const page = target.closest('.page-content');
  const pageBounds = page ? page.getBoundingClientRect() : { top: 0, bottom: window.innerHeight };
  const frame = target.closest('.wb-table-frame');
  const frameBounds = frame ? frame.getBoundingClientRect() : null;
  const outside = (bounds) => rect.top < bounds.top || rect.bottom > bounds.bottom;
  if (outside(pageBounds) || (frameBounds && outside(frameBounds))) {
    target.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }
}

function focusAfterEditorClose(root, taskRef) {
  if (!root) return false;
  let target = null;
  if (taskRef) {
    for (const row of root.querySelectorAll('[data-field-task]')) {
      if (row.getAttribute('data-field-task') === taskRef) {
        target = firstEnabledButton(row.querySelectorAll('button'));
        if (target) break;
      }
    }
  }
  if (!target) target = firstEnabledButton(root.querySelectorAll('.field-detail-heading button'));
  if (!target) target = firstEnabledButton(root.querySelectorAll('[data-field-task] button'));
  if (!target) target = firstEnabledButton(root.querySelectorAll('button[data-field-refresh]'));
  if (!target) return false;
  target.focus({ preventScroll: true });
  scrollTargetIntoBounds(target);
  return true;
}

function ensureEntry(map, taskRef) {
  let entry = map.get(taskRef);
  if (!entry) {
    entry = { editor: null, retained: null, taskFilteredOut: false, taskDeleted: false, retiredReports: new Set() };
    map.set(taskRef, entry);
  }
  return entry;
}

function isEntryInactive(entry) {
  if (!entry) return false;
  if (entry.taskDeleted) return true;
  const reportRef = entry.editor && entry.editor.reportRef;
  return Boolean(reportRef && entry.retiredReports.has(reportRef));
}

const PROGRESS_OUTCOME_LABELS = {
  finish_estimate: '已保存预计完工时间',
  register_pause: '已登记暂停',
  cancel_pause: '已取消暂停登记',
};

// 单条报工与撤销确收后的反馈；文件导入的反馈由 FieldFiles 读回现场记录后交回（见 FieldFiles 的 onImported）。
function classifyCommandOutcome(intent, receipt) {
  if (intent.action === 'report_void') {
    return { kind: 'reportVoided' };
  }
  return { kind: 'reportSaved', grants: receipt.data.machine_permissions_added, continuation: null };
}

function sameProgressAction(left, right) {
  return Boolean(
    left &&
      right &&
      left.operationRef === right.operationRef &&
      left.action === right.action &&
      left.pauseRef === right.pauseRef,
  );
}

function statusText(feedback, readState) {
  if (!feedback) return '';
  if (feedback.kind === 'reportSaved') {
    if (readState === 'error') return '本次报工已保存，现场记录刷新失败。请刷新现场记录。';
    if (readState === 'loading') return '已保存，正在自动刷新最新报工。';
    if (readState === 'checking') return '已保存，正在核对最新数据…';
    return feedback.continuation || '已保存，任务列表已更新。';
  }
  const label =
    feedback.kind === 'reportVoided'
      ? '已撤销报工'
      : feedback.kind === 'fileImported'
        ? feedback.notice
        : PROGRESS_OUTCOME_LABELS[feedback.action];
  if (readState === 'error') return label + '，现场记录刷新失败。请刷新现场记录。';
  if (readState === 'loading') return label + '，正在刷新现场记录。';
  return label + '，任务列表已更新。';
}

function FieldWorkspace({ onNavigate, initialContext }) {
  const [scope, setScope] = React.useState(() => api.initial(initialContext));
  const [filterPatch, setFilterPatch] = React.useState({});
  const [querySeq, setQuerySeq] = React.useState(0);
  const scopeRef = React.useRef(scope);
  scopeRef.current = scope;
  const workspaceRef = React.useRef(null);
  const commandFeedbackRef = React.useRef(null);
  const focusReturnTaskRef = React.useRef(null);
  const seenListResultRef = React.useRef(null);
  const lastSettledRef = React.useRef(null);
  const followRequestRef = React.useRef(null);
  const [opened, setOpened] = React.useState(initialContext.task_ref || null),
    [revealTaskRef, setRevealTaskRef] = React.useState(() =>
      !initialContext.table && initialContext.task_ref ? initialContext.task_ref : null,
    ),
    [editor, setEditor] = React.useState(null),
    [files, setFiles] = React.useState(false);
  const clearRevealTask = React.useCallback(() => setRevealTaskRef(null), []);
  // 所看版本分两种：用户在本页主动固定（查看已结案批次的最后排程）才是固定版本（pin），发布 plan_pinned 进侧栏记忆；
  // 从甘特、值班台、报表钻取带进来的 plan_ref（以及跟随最新时为保住草稿留在原版）只留在当前历史条目，F5、后退照原样恢复，不标“固定版本”。
  const [pinned, setPinned] = React.useState(initialContext.plan_pinned === true);
  // 改变侧栏记忆键（筛选、分页、固定版本）的用户操作同步解开本条目的侧栏锁。正看未固定的外来版本（钻取带来或保草稿留在原版）时，
  // 页内翻页、改筛选不进侧栏记忆，不解锁；主动固定版本或跟随最新正式计划那一下解锁。展开任务行只改 task_ref（entry），不解锁。
  const { unlockSidebar } = WorkbenchPageContext.usePageLocate();
  const openedRef = React.useRef(opened);
  openedRef.current = opened;
  const pendingOpRef = React.useRef(
    !initialContext.task_ref && initialContext.operation_ref ? initialContext.operation_ref : null,
  );
  const pendingOpRevealRef = React.useRef(
    !initialContext.table && Boolean(!initialContext.task_ref && initialContext.operation_ref),
  );
  const drafts = React.useRef(new Map());
  const [, renderDrafts] = React.useReducer((value) => value + 1, 0);
  const [nextDraft, setNextDraft] = React.useState(null);
  // 最近一次实际发出命令的结构化反馈（确收结果与本笔授权），与后续现场记录读取正交组合。
  const [feedback, setFeedback] = React.useState(null);
  const [scopeNotice, setScopeNotice] = React.useState(null);
  // 现场进度明确未提交拒绝按动作归属原位展示。
  const [progressRejection, setProgressRejection] = React.useState(null);
  const clearProgressRejection = React.useCallback((operationRef, action) => {
    setProgressRejection((current) =>
      current && current.operationRef === operationRef && (action === undefined || current.action === action)
        ? null
        : current,
    );
  }, []);
  function clearWorkspaceProgressRejections() {
    setProgressRejection(null);
  }
  const memory = WorkbenchHandlerMemory.useFormMemory();
  const commandApi = React.useMemo(
    () => ({
      command(kind, action, ref, body) {
        setFeedback(null);
        setScopeNotice(null);
        setProgressRejection(null);
        return api.command(kind, action, ref, body);
      },
    }),
    [],
  );
  const session = S.useCommand(commandApi);
  const command = session;
  const [progressBusy, setProgressBusy] = React.useState(false);
  const [progressDraft, setProgressDraft] = React.useState(null);
  const progressRunningRef = React.useRef(false);
  const aliveRef = React.useRef(true);
  React.useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
    };
  }, []);
  const progressLocked = progressBusy;
  const progressDraftDirty = Boolean(
    progressDraft &&
      !progressLocked &&
      (progressDraft.value !== progressDraft.initialValue || progressDraft.operator !== progressDraft.initialOperator),
  );
  const currentDraft = editor ? drafts.current.get(editor.taskRef) : opened ? drafts.current.get(opened) : null;
  const editorInactive = isEntryInactive(currentDraft);
  const currentGuardDirty =
    !files &&
    subjectGuardDirty(editorInactive, Boolean(currentDraft && currentDraft.retained && currentDraft.retained.dirty), {
      done: command.phase === 'done',
      busy: command.busy,
    });
  const otherDraftsDirty = Array.from(drafts.current.values()).some(
    (value) =>
      Boolean(value.retained && value.retained.dirty) &&
      !isEntryInactive(value) &&
      (!editor || !value.editor || value.editor.taskRef !== editor.taskRef),
  );
  // 报工文件弹窗打开时由 FieldFiles 独占离开守卫，避免父子双守卫叠加；此处只守护单任务编辑草稿与非文件提交。
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    dirty: currentGuardDirty,
    message: command.busy
      ? '当前报工正在保存中，结果尚未确认；离开可能导致无法及时核对结果，确认离开吗？'
      : '当前报工有未保存草稿，离开页面会丢弃这些内容。',
  });
  const otherDraftsGuardOwner = WorkbenchGuards.useDirtyGuard({
    dirty: otherDraftsDirty,
    message: '其他任务有临时保留的报工草稿，离开页面会丢弃这些内容。',
  });
  const progressGuardOwner = WorkbenchGuards.useDirtyGuard({
    dirty: progressLocked || progressDraftDirty,
    message: progressLocked
      ? '当前现场进度正在保存中，离开前请稍候。'
      : '当前现场进度填写有未保存内容，离开或切换会丢弃这些输入。',
  });
  const dirtyStateRef = React.useRef({
    hasDirty: false,
    owners: [guardOwner, otherDraftsGuardOwner, progressGuardOwner],
  });
  dirtyStateRef.current = {
    hasDirty: currentGuardDirty || otherDraftsDirty || progressLocked || progressDraftDirty,
    owners: [guardOwner, otherDraftsGuardOwner, progressGuardOwner],
  };
  function runAfterProgressDraftGuard(action) {
    if (!progressDraftDirty) {
      if (progressDraft) setProgressDraft(null);
      action();
      return;
    }
    return WorkbenchGuards.confirmLeave({ owner: progressGuardOwner }).then((leave) => {
      if (!leave || !aliveRef.current) return;
      setProgressDraft(null);
      action();
    });
  }
  function openProgressDraft(nextDraft) {
    if (progressLocked) return;
    return runAfterProgressDraftGuard(() => {
      clearProgressRejection(nextDraft.operationRef);
      setProgressDraft(nextDraft);
    });
  }
  const updateProgressDraft = React.useCallback((patch) => {
    setProgressDraft((current) => (current ? { ...current, ...patch } : current));
  }, []);
  function closeProgressDraft() {
    if (progressLocked) return;
    setProgressDraft(null);
  }
  const retainDraft = React.useCallback(
    (retained) => {
      if (!editor) return;
      const entry = ensureEntry(drafts.current, editor.taskRef);
      drafts.current.set(editor.taskRef, { ...entry, editor, retained });
      renderDrafts();
    },
    [editor],
  );
  const updateTaskStatus = React.useCallback(
    (taskRef, patch) => {
      const prev = drafts.current.get(taskRef);
      const activeReportRef =
        editor && editor.taskRef === taskRef ? editor.reportRef : prev && prev.editor && prev.editor.reportRef;
      const nextFilteredOut =
        patch.taskFilteredOut !== undefined ? Boolean(patch.taskFilteredOut) : Boolean(prev && prev.taskFilteredOut);
      const nextDeleted =
        patch.taskDeleted !== undefined ? Boolean(patch.taskDeleted) : Boolean(prev && prev.taskDeleted);
      const shouldRetireReport = Boolean(patch.reportRetired && activeReportRef);
      const alreadyRetired = Boolean(prev && activeReportRef && prev.retiredReports.has(activeReportRef));
      if (!prev && !nextFilteredOut && !nextDeleted && !shouldRetireReport) return;
      if (
        prev &&
        prev.taskFilteredOut === nextFilteredOut &&
        prev.taskDeleted === nextDeleted &&
        (!shouldRetireReport || alreadyRetired)
      )
        return;
      let nextRetired = prev ? prev.retiredReports : new Set();
      if (shouldRetireReport && !alreadyRetired) {
        nextRetired = new Set(nextRetired);
        nextRetired.add(activeReportRef);
      }
      drafts.current.set(taskRef, {
        editor: prev ? prev.editor : editor && editor.taskRef === taskRef ? editor : null,
        retained: prev ? prev.retained : null,
        taskFilteredOut: nextFilteredOut,
        taskDeleted: nextDeleted,
        retiredReports: nextRetired,
      });
      renderDrafts();
    },
    [editor],
  );
  function startEditor(nextEditor) {
    return runAfterProgressDraftGuard(() => {
      setScopeNotice(null);
      clearWorkspaceProgressRejections();
      pendingOpRevealRef.current = false;
      setRevealTaskRef(null);
      focusReturnTaskRef.current = null;
      const entry = ensureEntry(drafts.current, nextEditor.taskRef);
      const sameTarget = Boolean(
        entry.editor && entry.editor.action === nextEditor.action && entry.editor.reportRef === nextEditor.reportRef,
      );
      drafts.current.set(nextEditor.taskRef, {
        ...entry,
        editor: nextEditor,
        retained: sameTarget ? entry.retained : null,
      });
      setEditor(nextEditor);
      renderDrafts();
    });
  }
  function resetVersionSession(nextOpened) {
    drafts.current.clear();
    pendingOpRef.current = null;
    pendingOpRevealRef.current = false;
    focusReturnTaskRef.current = null;
    session.reset();
    setFilterPatch({});
    setFeedback(null);
    setScopeNotice(null);
    setProgressDraft(null);
    clearWorkspaceProgressRejections();
    setRevealTaskRef(null);
    setOpened(nextOpened);
    setEditor(null);
    setNextDraft(null);
    renderDrafts();
  }
  function applyScope(nextOrUpdater) {
    setScope((current) => (typeof nextOrUpdater === 'function' ? nextOrUpdater(current) : nextOrUpdater));
    setQuerySeq((value) => value + 1);
  }
  // 同一所看版本内的刷新、翻页、改筛选与写后重读期间，主表、指标与已开详情接着显示上一次读回（shown），换版本才撤下；
  // 依赖读取身份的动作（翻页、打开工序、导出、钻取）只认这次读取的 result，读取进行中一律禁用。
  // 跟随最新正式计划态（含解除固定回到跟随最新正式计划）下，跨版升级时在此完成草稿生命周期确认与原子重置，避免旧版 task_ref 草稿滞留导致离开守卫卡死。
  const read = useQuery(
    async (signal) => {
      const requestScope = scopeRef.current;
      const explicitFollow = requestScope === followRequestRef.current;
      followRequestRef.current = null;
      const fresh = await api.list(requestScope, signal);
      if (signal.aborted) return fresh;
      const freshPlanRef = fresh.data && fresh.data.plan ? fresh.data.plan.plan_ref : null;
      const prev = lastSettledRef.current;
      const prevPlanRef = prev && prev.data && prev.data.plan ? prev.data.plan.plan_ref : null;
      if (!requestScope.plan_ref && prevPlanRef && freshPlanRef !== prevPlanRef) {
        const hadDirty = dirtyStateRef.current.hasDirty;
        if (hadDirty) {
          const leave = await WorkbenchGuards.confirmLeave({ owners: dirtyStateRef.current.owners });
          if (signal.aborted) return fresh;
          if (!leave) {
            // 用户选择留下保草稿：按原版读该版归档记录，留在原版的这条历史条目里；不是页内主动固定，不发布 plan_pinned。
            const heldScope = {
              ...prev.data.scope,
              plan_ref: prevPlanRef,
              task_ref: undefined,
              operation_ref: undefined,
              check_task_ref: openedRef.current || undefined,
              page: openedRef.current ? undefined : prev.data.page.number,
              size: prev.data.page.size,
            };
            setScope(heldScope);
            const archived = await api.list(heldScope, signal);
            if (signal.aborted) return archived;
            lastSettledRef.current = archived;
            return archived;
          }
        }
        const prevOpened = openedRef.current;
        const prevTask =
          !hadDirty && prevOpened && prev.data && prev.data.tasks.find((task) => task.task_ref === prevOpened);
        const matched =
          prevTask &&
          prevTask.operation_ref &&
          fresh.data &&
          fresh.data.tasks.find((task) => task.operation_ref === prevTask.operation_ref);
        resetVersionSession(matched ? matched.task_ref : null);
      } else if (explicitFollow) {
        setFilterPatch({});
      }
      lastSettledRef.current = fresh;
      return fresh;
    },
    [querySeq],
    { keep: scope.plan_ref || null },
  );
  const data = read.result && read.result.data;
  const shownData = read.shown && read.shown.data;
  const listReadSeqRef = React.useRef(0);
  const countedListResultRef = React.useRef(null);
  if (read.result && read.result !== countedListResultRef.current) {
    countedListResultRef.current = read.result;
    listReadSeqRef.current += 1;
  }
  const listReadSeq = listReadSeqRef.current;
  const listReady = Boolean(shownData);
  React.useEffect(() => {
    if (!data || read.loading || read.error) return;
    setScope((current) => (current.page === data.page.number ? current : { ...current, page: data.page.number }));
    if (pendingOpRef.current) {
      const matched = data.tasks.find((task) => task.operation_ref === pendingOpRef.current);
      const shouldReveal = pendingOpRevealRef.current;
      pendingOpRef.current = null;
      pendingOpRevealRef.current = false;
      if (matched) {
        if (shouldReveal) setRevealTaskRef(matched.task_ref);
        setOpened(matched.task_ref);
      }
    }
  }, [data, read.loading, read.error]);
  const waitingReveal = revealTaskRef !== null || pendingOpRevealRef.current;
  React.useEffect(() => {
    if (read.error) {
      pendingOpRevealRef.current = false;
      setRevealTaskRef(null);
      return undefined;
    }
    if (revealTaskRef === null && !pendingOpRevealRef.current) return undefined;
    const opener = document.activeElement && document.activeElement !== document.body ? document.activeElement : null;
    return watchUserInterrupt(
      () => {
        pendingOpRevealRef.current = false;
        setRevealTaskRef(null);
      },
      (target) => Boolean(opener && (target === opener || opener.contains(target))),
    );
  }, [waitingReveal, revealTaskRef, Boolean(data), Boolean(read.error)]);
  const captionPlan = !read.loading && !read.error && data && data.plan;
  const captionStatus =
    captionPlan &&
    (captionPlan.is_current_official ? WorkbenchTerms.current_official : WorkbenchTerms.historical_official);
  WorkbenchCaption.useCaption(
    captionStatus
      ? {
          reference: captionPlan.plan_ref,
          label: '现场计划',
          name: captionPlan.display_name,
          status: captionStatus,
          version: Number.isSafeInteger(captionPlan.version)
            ? WorkbenchTerms.plan_version(captionPlan.version)
            : undefined,
          range:
            data.scope.plan_finish_date_from && data.scope.plan_finish_date_to
              ? '计划完工 ' + data.scope.plan_finish_date_from + ' 至 ' + data.scope.plan_finish_date_to
              : undefined,
        }
      : null,
  );
  const selectedTask = data && data.tasks.find((task) => task.task_ref === opened);
  const displayTask = shownData && shownData.tasks.find((task) => task.task_ref === opened);
  // 筛选器与翻页的范围：跟随当前正式计划进入时（scope.plan_ref 为空）不把本次读到的 plan_ref 反写进筛选器；看某一版时保留 plan_ref。
  const viewScope = React.useMemo(() => {
    if (!data) return scope;
    if (scope.plan_ref) return data.scope;
    const { plan_ref: _planRef, ...followScope } = data.scope;
    return followScope;
  }, [data, scope]);
  // 页面快照：所看版本只放顶层 plan_ref（固定版本另带 plan_pinned），scope 只放筛选，版本专属 task_ref 只在看某一版且真展开了某道工序时带
  // （没展开就不写这个键：写成空值会被当成钻取定位）。
  // 侧栏记忆按声明只收 scope、table 与带 plan_pinned 的 plan_ref；钻取带来的版本和定位只留在当前历史条目。
  const { plan_ref: _memoryPlan, ...memoryScope } = viewScope;
  const pageContext = data
    ? {
        ...(scope.plan_ref ? { plan_ref: scope.plan_ref } : {}),
        ...(pinned ? { plan_pinned: true } : {}),
        scope: memoryScope,
        table: { page: data.page.number, size: data.page.size },
        ...(scope.plan_ref && opened ? { task_ref: opened } : {}),
        ...(selectedTask && selectedTask.operation_ref !== undefined
          ? { operation_ref: selectedTask.operation_ref }
          : {}),
        ...(initialContext.return_to !== undefined ? { return_to: initialContext.return_to } : {}),
      }
    : null;
  WorkbenchPageContext.useSnapshot(
    pageContext,
    !!data &&
      !read.loading &&
      !read.error &&
      !command.busy &&
      command.phase !== 'done' &&
      !progressLocked &&
      (!opened || !!selectedTask),
  );
  const blocked = command.busy || !!editor || files || !!nextDraft || command.phase === 'done' || progressLocked;
  const rowBlocked = command.busy || files || !!nextDraft || command.phase === 'done' || progressBusy;
  const refreshBlocked = command.busy || files || !!nextDraft || command.phase === 'done' || progressLocked;
  async function openTask(ref) {
    if (rowBlocked || read.loading) return;
    const next = opened === ref ? null : ref,
      saved = next && drafts.current.get(next);
    if (
      progressDraftDirty &&
      (!(await WorkbenchGuards.confirmLeave({ owner: progressGuardOwner })) || !aliveRef.current)
    )
      return;
    if (!session.reset()) return;
    setFeedback(null);
    setProgressDraft(null);
    setScopeNotice(null);
    clearWorkspaceProgressRejections();
    pendingOpRevealRef.current = false;
    setRevealTaskRef(next && !(saved && saved.editor) ? next : null);
    setOpened(next);
    setEditor(saved ? saved.editor : null);
  }
  function reloadScope({ keepPage = false, checkTaskRef = opened } = {}) {
    applyScope((current) => ({
      ...current,
      page: keepPage && !checkTaskRef ? current.page : undefined,
      check_task_ref: checkTaskRef || undefined,
      task_ref: undefined,
      operation_ref: undefined,
    }));
  }
  function autoSyncTask(targetTaskRef) {
    return runAfterProgressDraftGuard(() => {
      clearWorkspaceProgressRejections();
      reloadScope({ checkTaskRef: targetTaskRef });
    });
  }
  function reloadAfterCommand(nextFeedback, options) {
    setFeedback(nextFeedback);
    reloadScope(options);
  }
  const updateFilterPatch = React.useCallback((key, value) => {
    setFilterPatch((current) => (current[key] === value ? current : { ...current, [key]: value }));
  }, []);
  // 用户主动切换筛选、翻页或改每页条数会清空上次命令反馈（含旧成功提示、授权与进度拒绝错误）；同次读取失败后的重读保留该次结果。
  function navigateScope(nextScope, { resetFilterPatch = false } = {}) {
    if (blocked) return;
    const drilled = Boolean(scope.plan_ref) && !pinned;
    return runAfterProgressDraftGuard(() => {
      if (!drilled) unlockSidebar();
      if (resetFilterPatch) setFilterPatch({});
      setFeedback(null);
      setScopeNotice(null);
      clearWorkspaceProgressRejections();
      pendingOpRevealRef.current = false;
      setRevealTaskRef(null);
      applyScope(nextScope);
      setOpened(null);
    });
  }
  function filter(next, resetFilterPatch) {
    const clean = {
      ...next,
      task_ref: undefined,
      operation_ref: undefined,
      check_task_ref: undefined,
      page: 1,
      size: scope.size,
    };
    if (!scope.plan_ref) delete clean.plan_ref;
    return navigateScope(clean, { resetFilterPatch });
  }
  function submitFilter() {
    const next = { ...viewScope, ...filterPatch };
    for (const key of ['query', 'plan_finish_date_from', 'plan_finish_date_to']) {
      if (next[key] === '') delete next[key];
    }
    return filter(next, true);
  }
  function clearFilter() {
    return filter(scope.plan_ref ? { plan_ref: scope.plan_ref } : {}, true);
  }
  function changeFilterState(state) {
    const currentState = viewScope.state || 'all';
    return filter({ ...viewScope, state }, state !== currentState);
  }
  function switchVersion(nextScope) {
    if (refreshBlocked || read.loading) return;
    const commit = () => {
      unlockSidebar();
      resetVersionSession(null);
      lastSettledRef.current = null;
      setPinned(true);
      applyScope({
        ...nextScope,
        task_ref: undefined,
        operation_ref: undefined,
        check_task_ref: undefined,
        page: 1,
        size: scope.size,
      });
    };
    if (!dirtyStateRef.current.hasDirty) {
      commit();
      return;
    }
    return WorkbenchGuards.confirmLeave({ owners: dirtyStateRef.current.owners }).then((leave) => {
      if (!leave || !aliveRef.current) return;
      commit();
    });
  }
  function returnToCurrentOfficial() {
    if (refreshBlocked || read.loading) return;
    return runAfterProgressDraftGuard(() => {
      unlockSidebar();
      setScopeNotice(null);
      clearWorkspaceProgressRejections();
      setPinned(false);
      const { plan_ref: _planRef, ...followScope } = data ? data.scope : scope;
      const next = {
        ...followScope,
        check_task_ref: opened || undefined,
        task_ref: undefined,
        operation_ref: undefined,
        page: opened ? undefined : scope.page,
        size: scope.size,
      };
      followRequestRef.current = next;
      applyScope(next);
    });
  }
  function refresh(onAccepted) {
    if (refreshBlocked) return;
    return runAfterProgressDraftGuard(() => {
      if (onAccepted) onAccepted();
      setScopeNotice(null);
      clearWorkspaceProgressRejections();
      pendingOpRevealRef.current = false;
      setRevealTaskRef(null);
      if (!read.error) setFeedback(null);
      reloadScope({ keepPage: true });
    });
  }
  const checkedOutOfScope = Boolean(
    opened && data && data.checked_task && data.checked_task.task_ref === opened && !data.checked_task.in_scope,
  );
  React.useLayoutEffect(() => {
    if (read.loading || read.error || !read.result || seenListResultRef.current === read.result) return;
    seenListResultRef.current = read.result;
    const viewData = read.result.data;
    let changed = false;
    for (const task of viewData.tasks) {
      const entry = drafts.current.get(task.task_ref);
      if (!entry) continue;
      let entryChanged = false;
      let nextFilteredOut = entry.taskFilteredOut;
      let nextDeleted = entry.taskDeleted;
      if (nextFilteredOut || nextDeleted) {
        nextFilteredOut = false;
        nextDeleted = false;
        entryChanged = true;
      }
      let nextRetired = entry.retiredReports;
      const targetReportRef = entry.editor && entry.editor.reportRef;
      if (targetReportRef && !nextRetired.has(targetReportRef)) {
        if (!task.execution.reports.some((r) => r.report_ref === targetReportRef)) {
          nextRetired = new Set(nextRetired);
          nextRetired.add(targetReportRef);
          entryChanged = true;
        }
      }
      if (entryChanged) {
        drafts.current.set(task.task_ref, {
          ...entry,
          taskFilteredOut: nextFilteredOut,
          taskDeleted: nextDeleted,
          retiredReports: nextRetired,
        });
        changed = true;
      }
    }
    if (
      viewData.checked_task &&
      !viewData.checked_task.in_scope &&
      (openedRef.current === viewData.checked_task.task_ref || drafts.current.has(viewData.checked_task.task_ref))
    ) {
      const checkedRef = viewData.checked_task.task_ref;
      const entry = ensureEntry(drafts.current, checkedRef);
      const nextFilteredOut = viewData.checked_task.exists_in_plan === true;
      const nextDeleted = !nextFilteredOut;
      if (entry.taskFilteredOut !== nextFilteredOut || entry.taskDeleted !== nextDeleted) {
        drafts.current.set(checkedRef, { ...entry, taskFilteredOut: nextFilteredOut, taskDeleted: nextDeleted });
        changed = true;
      }
    }
    if (changed) renderDrafts();
  }, [read.result, read.loading, read.error]);
  const checkedFilteredOut = Boolean(checkedOutOfScope && data.checked_task.exists_in_plan === true);
  const checkedDeleted = Boolean(checkedOutOfScope && data.checked_task.exists_in_plan !== true);
  const openedEntry = opened ? drafts.current.get(opened) : null;
  const openedDeleted = Boolean(checkedDeleted || (openedEntry && openedEntry.taskDeleted));
  const openedFilteredOut = Boolean(
    !openedDeleted && (checkedFilteredOut || (openedEntry && openedEntry.taskFilteredOut)),
  );
  const editorEntry = editor ? drafts.current.get(editor.taskRef) : null;
  const editorCheckedOut = Boolean(
    editor && data && data.checked_task && data.checked_task.task_ref === editor.taskRef && !data.checked_task.in_scope,
  );
  const editorDeleted = Boolean(
    editor &&
      ((editorEntry && editorEntry.taskDeleted) || (editorCheckedOut && data.checked_task.exists_in_plan !== true)),
  );
  const editorFilteredOut = Boolean(
    editor &&
      !editorDeleted &&
      ((editorEntry && editorEntry.taskFilteredOut) || (editorCheckedOut && data.checked_task.exists_in_plan === true)),
  );
  function locateFilteredEditorTask() {
    if (!editor || command.busy) return;
    const targetRef = editor.taskRef;
    setFilterPatch({});
    setScopeNotice(null);
    setOpened(targetRef);
    applyScope((current) => ({
      ...(current.plan_ref ? { plan_ref: current.plan_ref } : {}),
      size: current.size,
      check_task_ref: targetRef,
      task_ref: undefined,
      operation_ref: undefined,
      page: undefined,
    }));
  }
  async function closeEditor() {
    if (command.busy || !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))) return;
    if (!session.reset()) return;
    const closedTaskRef = editor ? editor.taskRef : opened;
    if (editor) drafts.current.delete(editor.taskRef);
    pendingOpRevealRef.current = false;
    setRevealTaskRef(null);
    focusReturnTaskRef.current = closedTaskRef;
    setEditor(null);
    if (openedDeleted || openedFilteredOut) setOpened(null);
  }
  React.useEffect(() => {
    if (editor || !focusReturnTaskRef.current) return;
    if (focusAfterEditorClose(workspaceRef.current, focusReturnTaskRef.current)) {
      focusReturnTaskRef.current = null;
    }
  }, [editor, opened, data, read.loading, refreshBlocked]);
  // 单条报工与撤销确收（详情内嵌编辑器的结算流）：收起编辑器、用这次冻结提交的经办人记一次本机记忆（留空的没有可记的），
  // 再按回执重读列表，已开详情随 listReadSeq 递增重读；「保存并继续」的下一条等新详情读回并确认刚保存的新报工已落位后再开。
  // 文件导入由 FieldFiles 的写后读结算收口，不经这里。
  function done() {
    const meta = session.meta,
      intent = session.intent,
      receipt = session.result;
    if (!session.reset()) return;
    const operator = intent.input.declared_operator || meta?.handler;
    if (operator) memory.confirmed(operator);
    if (editor) drafts.current.delete(editor.taskRef);
    setNextDraft(meta?.continueAfter ? { ...meta, createdReportRef: receipt.data.rows[0].report_ref } : null);
    setEditor(null);
    reloadAfterCommand(classifyCommandOutcome(intent, receipt));
  }
  React.useEffect(() => {
    if (session.phase === 'done' && !files) done();
  }, [session.phase, files]);
  // 报工文件导入确收后的写后读：重读现场记录（展开的工序带去核对），读回后 FieldFiles 关窗并交回导入提示。
  function reloadAfterImport() {
    reloadScope();
    return read.reloadAndWait();
  }
  function deliverImport(notice, grants) {
    setFeedback({ kind: 'fileImported', grants, notice });
  }
  function continueReady(task) {
    if (!nextDraft || command.busy) return;
    if (!task) {
      setNextDraft(null);
      setFeedback((current) =>
        current && current.kind === 'reportSaved'
          ? { ...current, continuation: '已保存最新报工，但核对详情失败。请刷新现场记录或详情。' }
          : current,
      );
      return;
    }
    const reason = FieldDraftModel.continuation(task, nextDraft);
    setNextDraft(null);
    setFeedback((current) =>
      current && current.kind === 'reportSaved'
        ? { ...current, continuation: reason || '已核对最新报工，已打开新的报工草稿。' }
        : current,
    );
    if (!reason) startEditor({ taskRef: task.task_ref, action: 'create' });
  }
  React.useEffect(() => {
    if (checkedOutOfScope && !editor) {
      if (!nextDraft) {
        setScopeNotice(checkedDeleted ? '所选任务已不在当前计划中。' : '所选任务状态已变化，已不再符合当前筛选范围。');
      }
      setProgressDraft(null);
      clearWorkspaceProgressRejections();
      setOpened(null);
    }
  }, [checkedOutOfScope, checkedDeleted, editor, nextDraft]);
  React.useEffect(() => {
    if (!nextDraft || read.loading) return;
    if (read.error) {
      setNextDraft(null);
      return;
    }
    if (data && !selectedTask) {
      setNextDraft(null);
      setFeedback((current) =>
        current && current.kind === 'reportSaved'
          ? { ...current, continuation: '已保存最新报工；当前筛选范围已不含该工序，已结束连续报工。' }
          : current,
      );
    }
  }, [nextDraft, read.loading, read.error, data, selectedTask]);
  const effectiveScope = data ? data.scope : scope;
  const plan = shownData && shownData.plan;
  const isHistoricalPlan = Boolean(plan && plan.is_current_official === false);
  const filtered = !!(
    scope.query ||
    (scope.state && scope.state !== 'all') ||
    scope.plan_finish_date_from ||
    scope.plan_finish_date_to ||
    scope.range_start ||
    scope.batch_ids ||
    scope.resource_ref
  );
  // 返回入口统一是 return_to 信封（值班台、现场实际甘特、报表 / 复盘带过来的），已由 WorkbenchNavigation.admit 准入。
  const returnTarget = initialContext.return_to;
  const detailTaskRef = displayTask
    ? displayTask.task_ref
    : opened &&
        editor &&
        editor.taskRef === opened &&
        (read.loading || read.error) &&
        !editorDeleted &&
        !editorFilteredOut
      ? opened
      : null;
  const detailEntry = detailTaskRef ? drafts.current.get(detailTaskRef) : null;
  const detailDeleted = Boolean(detailEntry && detailEntry.taskDeleted);
  const detailFilteredOut = Boolean(!detailDeleted && detailEntry && detailEntry.taskFilteredOut);
  const detailReportRetired = Boolean(
    detailEntry &&
      editor &&
      editor.taskRef === detailTaskRef &&
      editor.reportRef &&
      detailEntry.retiredReports.has(editor.reportRef),
  );
  const onDetailTaskStatus = React.useCallback(
    (patch) => {
      if (detailTaskRef) updateTaskStatus(detailTaskRef, patch);
    },
    [detailTaskRef, updateTaskStatus],
  );
  async function submitProgress(payload, meta) {
    if (progressRunningRef.current || progressBusy || command.busy || !!editor || files || !!nextDraft || read.loading)
      return;
    progressRunningRef.current = true;
    setProgressBusy(true);
    setFeedback(null);
    clearWorkspaceProgressRejections();
    const requestKey = T.requestKey('field-progress');
    const { action, operationRef, input, pauseRef } = payload;
    try {
      if (action === 'finish_estimate') await api.finishEstimate(operationRef, input, requestKey);
      else if (action === 'register_pause') await api.registerPause(operationRef, input, requestKey);
      else await api.cancelPause(operationRef, pauseRef, requestKey);
      if (!aliveRef.current) return;
      if (meta.handler) memory.confirmed(meta.handler);
      setProgressDraft(null);
      reloadAfterCommand({ kind: 'progressCommitted', action }, { keepPage: true });
    } catch (problem) {
      if (aliveRef.current) {
        setProgressRejection({
          operationRef,
          action,
          ...(pauseRef !== undefined ? { pauseRef } : {}),
          error: problem,
        });
      }
    } finally {
      progressRunningRef.current = false;
      if (aliveRef.current) setProgressBusy(false);
    }
  }
  const readState = read.loading ? 'loading' : read.error ? 'error' : nextDraft ? 'checking' : 'ready';
  const statusMessage = statusText(feedback, readState);
  const savedGrants =
    feedback && (feedback.kind === 'reportSaved' || feedback.kind === 'fileImported') ? feedback.grants : null;
  const progress = {
    busy: progressBusy,
    locked: progressLocked,
    draft: progressDraft,
    rejectionFor(action) {
      return sameProgressAction(progressRejection, action) ? progressRejection.error : null;
    },
    openDraft: openProgressDraft,
    updateDraft: updateProgressDraft,
    closeDraft: closeProgressDraft,
    submit: submitProgress,
    clearRejection: clearProgressRejection,
    memory,
  };
  const workspaceOwnsCommandFeedback = (!editor || editorInactive) && !files;
  useFormErrorReveal({
    error: command.error,
    scopeRef: commandFeedbackRef,
    feedbackRef: commandFeedbackRef,
    active: workspaceOwnsCommandFeedback,
  });
  return (
    <section ref={workspaceRef} className="plana field-workspace" data-field-workspace aria-label="现场记录">
      <div className="field-toolbar">
        <h2 className="wb-page-title">现场记录</h2>
        <span className="field-note wb-page-context">
          {shownData ? (plan ? plan.display_name : '暂无正式计划') : read.loading ? '正在读取计划' : '计划未读取'}
        </span>
        {isHistoricalPlan && (
          <span className="field-note" data-field-plan-status="historical">
            {'历史版本' + (Number.isSafeInteger(plan.version) ? ' 第 ' + plan.version + ' 版' : '')}
          </span>
        )}
        {!isHistoricalPlan && pinned && (
          <span className="field-note" data-field-plan-status="pinned">
            {'固定版本' + (plan && Number.isSafeInteger(plan.version) ? ' 第 ' + plan.version + ' 版' : '')}
          </span>
        )}
        <div className="wb-actions">
          {(pinned || isHistoricalPlan) && (
            <Button
              icon="rotate-ccw"
              data-field-action="follow-latest"
              disabled={refreshBlocked || read.loading}
              onClick={returnToCurrentOfficial}
            >
              跟随最新正式计划
            </Button>
          )}
          {returnTarget && (
            <Button
              icon="arrow-left"
              disabled={blocked}
              onClick={() => onNavigate(returnTarget.view, returnTarget.context)}
            >
              返回
            </Button>
          )}
          <Button
            icon="refresh-cw"
            data-field-refresh=""
            aria-label="刷新现场记录"
            disabled={refreshBlocked || read.loading}
            onClick={() => refresh()}
          />
          <Button
            transfer="import"
            disabled={blocked || !data}
            onClick={() =>
              runAfterProgressDraftGuard(() => {
                clearWorkspaceProgressRejections();
                setFiles(true);
              })
            }
          >
            报工文件
          </Button>
        </div>
      </div>
      {workspaceOwnsCommandFeedback && <Feedback ref={commandFeedbackRef} command={command} />}
      {statusMessage && (
        <p className="field-note field-save-status" role="status">
          {statusMessage}
        </p>
      )}
      {scopeNotice && (
        <p className="field-note" data-field-scope-notice>
          <output>{scopeNotice}</output>
        </p>
      )}
      {savedGrants && savedGrants.length > 0 && (
        <p className="field-note" role="status">
          {'这次保存同时永久加入了设备授权：' +
            savedGrants.map((item) => item.operator_id + ' 可操作 ' + item.machine_id).join('；') +
            '。'}
        </p>
      )}
      <FieldFilters
        scope={viewScope}
        draft={filterPatch}
        onDraftChange={updateFilterPatch}
        onSubmit={submitFilter}
        onClear={clearFilter}
        onStateChange={changeFilterState}
        disabled={blocked || read.loading}
        summary={shownData && shownData.summary}
      />
      {!(files && session.phase === 'done') && <ErrorBox error={read.error} />}
      {editorFilteredOut && editor && !detailTaskRef && (
        <div className="field-note field-error" role="alert">
          <p>正在编辑的任务状态已变化，已不在当前筛选范围内；您的暂存报工草稿已保留。</p>
          <Button className="btn primary" onClick={locateFilteredEditorTask} disabled={command.busy}>
            保留草稿并定位该任务
          </Button>
          <Button onClick={closeEditor} disabled={command.busy}>
            放弃暂存草稿
          </Button>
        </div>
      )}
      {editorDeleted && editor && !detailTaskRef && (
        <div className="field-note field-error" role="alert">
          <p>当前正在编辑的任务已不在当前计划中，暂存编辑无法继续。</p>
          <Button onClick={closeEditor} disabled={command.busy}>
            取消暂存编辑
          </Button>
        </div>
      )}
      {!editorFilteredOut && !editorDeleted && editor && !detailTaskRef && (
        <div className="field-note" role="status">
          <span>当前有暂存报工编辑。</span>
          <Button onClick={closeEditor} disabled={command.busy}>
            取消暂存编辑
          </Button>
        </div>
      )}
      {/* 查看当前正式计划时，搜到的批次已整批完工结案、退出了本版：转去它最后排入的那版查看，按工序类型在原报工上维护。 */}
      {shownData && shownData.closed_out_batches.length > 0 && (
        <div className="field-note field-closed-out" role="note" aria-label="已结案批次">
          {shownData.closed_out_batches.map((item) => (
            <p key={item.batch_id} data-field-closed-out={item.batch_id}>
              <span>
                批次 {item.batch_id} 已结案，可查看最后排程第 {item.last_version} 版
              </span>
              <Button
                icon="history"
                disabled={refreshBlocked || read.loading}
                onClick={() => switchVersion({ plan_ref: item.last_plan_ref, batch_ids: [item.batch_id] })}
              >
                查看最后排程第 {item.last_version} 版
              </Button>
            </p>
          ))}
        </div>
      )}
      <FieldTable
        tasks={shownData ? shownData.tasks : []}
        loading={read.loading}
        loaded={!!shownData}
        filtered={filtered}
        onClear={clearFilter}
        error={read.error}
        onRetry={() => refresh()}
        opened={opened}
        disabled={rowBlocked || read.loading}
        canCollapseOpened={false}
        onOpen={openTask}
      />
      <Pager
        page={shownData ? shownData.page : { number: scope.page || 1, size: scope.size }}
        sizes={[10, 20, 50, 100]}
        unit="道工序"
        label="现场"
        sizeLabel="现场每页数量"
        disabled={blocked || !data}
        busy={read.loading}
        onPage={(page) => navigateScope({ ...viewScope, check_task_ref: undefined, size: scope.size, page })}
        onSize={(size) => navigateScope({ ...viewScope, check_task_ref: undefined, size, page: 1 })}
      />
      {/* 详情由屏上列表就绪态、来源版本戳与 listReadSeq 驱动：同一版本同戳刷新进行中已开详情不断开，列表读回新的一份后随 listReadSeq 递增重读；异戳或筛出转由宿主整页重读对齐。 */}
      {detailTaskRef && (
        <FieldDetail
          key={detailTaskRef}
          taskRef={detailTaskRef}
          scope={shownData ? shownData.scope : effectiveScope}
          returnContext={pageContext}
          listReady={listReady}
          listReadSeq={listReadSeq}
          listSourceStamp={read.shown ? read.shown.meta.source_stamp : null}
          listFailed={!!read.error}
          listError={read.error}
          command={command}
          editor={editor}
          retained={detailEntry ? detailEntry.retained : undefined}
          taskFilteredOut={detailFilteredOut}
          taskDeleted={detailDeleted}
          reportRetired={detailReportRetired}
          onTaskStatus={onDetailTaskStatus}
          onLocateFilteredTask={locateFilteredEditorTask}
          onDraft={retainDraft}
          nextDraft={nextDraft}
          onContinueReady={continueReady}
          onAutoSync={autoSyncTask}
          onRefresh={refresh}
          isCurrentOfficial={Boolean(plan && plan.is_current_official)}
          refreshing={read.loading}
          revealOnLoad={revealTaskRef === detailTaskRef}
          onRevealConsumed={clearRevealTask}
          progress={progress}
          onEdit={startEditor}
          onCloseEditor={closeEditor}
          onNavigate={onNavigate}
        />
      )}
      {files && (
        <FieldFiles
          scope={effectiveScope}
          isHistoricalPlan={isHistoricalPlan}
          command={command}
          reload={reloadAfterImport}
          onImported={deliverImport}
          onClose={() => setFiles(false)}
        />
      )}
    </section>
  );
}
export { FieldWorkspace };
export default FieldWorkspace;
