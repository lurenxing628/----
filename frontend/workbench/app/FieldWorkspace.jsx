import React from './shared/runtime/react.js';
import S from './shared/session/command-session.js';
import { useQuery } from './shared/session/query.js';
import { subjectGuardDirty } from './shared/session/subject-lifecycle.js';
import { Button, ErrorBox, Feedback } from './FieldControls.jsx';
import api from './FieldAPI.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchCaption from './WorkbenchCaption.jsx';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import FieldDraftModel from './FieldDraftModel.js';
import FieldFilters from './FieldFilters.jsx';
import FieldTable from './FieldTable.jsx';
import { Pager } from './ResourceControls.jsx';
import FieldDetail from './FieldDetail.jsx';
import FieldFiles from './FieldFiles.jsx';

function firstEnabledButton(nodes) {
  for (const btn of nodes) {
    if (!btn.disabled && btn.getAttribute('aria-disabled') !== 'true') return btn;
  }
  return null;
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
  return true;
}

function ensureEntry(map, taskRef) {
  let entry = map.get(taskRef);
  if (!entry) {
    entry = { editor: null, retained: null, taskOutOfScope: false, retiredReports: new Set() };
    map.set(taskRef, entry);
  }
  return entry;
}

function isEntryInactive(entry) {
  if (!entry) return false;
  if (entry.taskOutOfScope) return true;
  const reportRef = entry.editor && entry.editor.reportRef;
  return Boolean(reportRef && entry.retiredReports.has(reportRef));
}

function FieldWorkspace({ onNavigate, initialContext }) {
  const [scope, setScope] = React.useState(() => api.initial(initialContext));
  const [querySeq, setQuerySeq] = React.useState(0);
  const scopeRef = React.useRef(scope);
  scopeRef.current = scope;
  const workspaceRef = React.useRef(null);
  const focusReturnTaskRef = React.useRef(null);
  const seenListResultRef = React.useRef(null);
  const [opened, setOpened] = React.useState(initialContext.task_ref || null), [editor, setEditor] = React.useState(null), [files, setFiles] = React.useState(false), [revision, setRevision] = React.useState(0);
  const drafts = React.useRef(new Map());
  const [, renderDrafts] = React.useReducer(value => value + 1, 0);
  const [nextDraft, setNextDraft] = React.useState(null), [notice, setNotice] = React.useState('');
  const command = S.useCommand(api);
  const currentDraft = editor ? drafts.current.get(editor.taskRef) : (opened ? drafts.current.get(opened) : null);
  const editorInactive = isEntryInactive(currentDraft);
  // 报工文件弹窗打开时由 FieldFiles 独占离开守卫，避免父子双守卫叠加；此处只守护单任务编辑草稿与非文件提交。
  const guardOwner = WorkbenchGuards.useDirtyGuard({ dirty: !files && subjectGuardDirty(editorInactive, Boolean(currentDraft && currentDraft.retained && currentDraft.retained.dirty), { done: command.phase === 'done', busy: command.busy, unconfirmed: command.unconfirmed }),
    message: command.busy
      ? '当前报工正在保存中，结果尚未确认；离开可能导致无法及时核对结果，确认离开吗？'
      : command.unconfirmed
        ? '上次报工提交结果尚未确认，离开或切换将放弃原提交核对，请先核对最新报工。'
        : '当前报工有未保存草稿，离开页面会丢弃这些内容。' });
  WorkbenchGuards.useDirtyGuard({ dirty: Array.from(drafts.current.values()).some(value => Boolean(value.retained && value.retained.dirty) && !isEntryInactive(value) && (!editor || !value.editor || value.editor.taskRef !== editor.taskRef)),
    message: '其他任务有临时保留的报工草稿，离开页面会丢弃这些内容。' });
  const retainDraft = React.useCallback(retained => {
    if (!editor) return;
    const entry = ensureEntry(drafts.current, editor.taskRef);
    drafts.current.set(editor.taskRef, { ...entry, editor, retained });
    renderDrafts();
  }, [editor]);
  const updateTaskStatus = React.useCallback((taskRef, patch) => {
    const prev = drafts.current.get(taskRef);
    const activeReportRef = editor && editor.taskRef === taskRef ? editor.reportRef : (prev && prev.editor && prev.editor.reportRef);
    const nextOutOfScope = patch.taskOutOfScope !== undefined ? Boolean(patch.taskOutOfScope) : Boolean(prev && prev.taskOutOfScope);
    const shouldRetireReport = Boolean(patch.reportRetired && activeReportRef);
    const alreadyRetired = Boolean(prev && activeReportRef && prev.retiredReports.has(activeReportRef));
    if (!prev && !nextOutOfScope && !shouldRetireReport) return;
    if (prev && prev.taskOutOfScope === nextOutOfScope && (!shouldRetireReport || alreadyRetired)) return;
    let nextRetired = prev ? prev.retiredReports : new Set();
    if (shouldRetireReport && !alreadyRetired) {
      nextRetired = new Set(nextRetired);
      nextRetired.add(activeReportRef);
    }
    drafts.current.set(taskRef, {
      editor: prev ? prev.editor : (editor && editor.taskRef === taskRef ? editor : null),
      retained: prev ? prev.retained : null,
      taskOutOfScope: nextOutOfScope,
      retiredReports: nextRetired
    });
    renderDrafts();
  }, [editor]);
  function startEditor(nextEditor) {
    focusReturnTaskRef.current = null;
    const entry = ensureEntry(drafts.current, nextEditor.taskRef);
    const sameTarget = Boolean(entry.editor && entry.editor.action === nextEditor.action && entry.editor.reportRef === nextEditor.reportRef);
    drafts.current.set(nextEditor.taskRef, {
      ...entry,
      editor: nextEditor,
      retained: sameTarget ? entry.retained : null
    });
    setEditor(nextEditor);
    renderDrafts();
  }
  function applyScope(nextOrUpdater) {
    setScope(current => typeof nextOrUpdater === 'function' ? nextOrUpdater(current) : nextOrUpdater);
    setQuerySeq(value => value + 1);
  }
  // 刷新期间按打开的任务保留上一次读到的任务详情；换了打开的任务就不再保留。
  const read = useQuery(signal => api.readView(scopeRef.current, signal), [querySeq, revision], { keep: opened });
  const data = read.result && read.result.data, snapshot = read.result && read.result.meta.snapshot_ref;
  React.useEffect(() => {
    if (!data || read.loading || read.error) return;
    setScope(current => current.page === data.page.number ? current : { ...current, page: data.page.number });
  }, [data, read.loading, read.error]);
  const readPlan = React.useRef(scope.plan_ref);
  if (data && !read.loading && !read.error) readPlan.current = data.scope.plan_ref;
  const captionPlan = !read.loading && !read.error && data && data.plan;
  const captionStatus = captionPlan && (captionPlan.is_current_official ? WorkbenchTerms.current_official : WorkbenchTerms.historical_official);
  WorkbenchCaption.useCaption(captionStatus ? {
    reference: captionPlan.plan_ref, label: '现场计划', name: captionPlan.display_name, status: captionStatus,
    version: Number.isSafeInteger(captionPlan.version) ? WorkbenchTerms.plan_version(captionPlan.version) : undefined,
    range: data.scope.plan_finish_date_from && data.scope.plan_finish_date_to ? '计划完工 ' + data.scope.plan_finish_date_from + ' 至 ' + data.scope.plan_finish_date_to : undefined
  } : null);
  const selectedTask = data && data.tasks.find(task => task.task_ref === opened);
  const displayTask = read.shown && read.shown.data.tasks.find(task => task.task_ref === opened);
  const pageContext = data ? {
    plan_ref: data.scope.plan_ref, scope: data.scope,
    table: { page: data.page.number, size: data.page.size }, task_ref: opened,
    ...(selectedTask && selectedTask.operation_ref !== undefined ? { operation_ref: selectedTask.operation_ref } : {}),
    ...(initialContext.return_to !== undefined ? { return_to: initialContext.return_to } : {})
  } : null;
  WorkbenchPageContext.useSnapshot(pageContext, !!data && !read.loading && !read.error && !command.busy && command.phase !== 'done' && (!opened || !!selectedTask));
  const blocked = command.busy || !!editor || files || !!nextDraft || command.phase === 'done';
  const rowBlocked = command.busy || files || !!nextDraft || command.phase === 'done';
  const refreshBlocked = command.busy || command.unconfirmed || files || !!nextDraft || command.phase === 'done';
  async function openTask(ref) {
    if (rowBlocked) return;
    if (command.unconfirmed) {
      if (!await WorkbenchGuards.confirmLeave({ owner: guardOwner })) return;
      command.abandon();
    } else if (!command.reset()) return;
    const next = opened === ref ? null : ref, saved = next && drafts.current.get(next);
    setOpened(next); setEditor(saved ? saved.editor : null);
  }
  // The save notice describes the read that follows a save; any user-initiated read replaces it.
  function filter(next) { if (blocked) return; setNotice(''); applyScope({ ...next, task_ref: undefined, operation_ref: undefined, check_task_ref: undefined, page: 1, size: scope.size, snapshot_ref: undefined }); setOpened(null); }
  function refresh() {
    if (refreshBlocked) return;
    setNotice('');
    applyScope(current => ({ ...current, plan_ref: current.plan_ref || readPlan.current, page: opened ? undefined : current.page,
      check_task_ref: opened || undefined, task_ref: undefined, operation_ref: undefined,
      snapshot_ref: undefined }));
    setRevision(value => value + 1);
  }
  async function refreshSnapshot(frozenScope, signal) {
    const next = { ...frozenScope, plan_ref: frozenScope.plan_ref || readPlan.current, page: 1,
      check_task_ref: undefined, task_ref: undefined, operation_ref: undefined, snapshot_ref: undefined };
    const fresh = await api.readView(next, signal);
    return fresh.meta.snapshot_ref;
  }
  const checkedOutOfScope = Boolean(opened && data && data.checked_task && data.checked_task.task_ref === opened && !data.checked_task.in_scope);
  React.useLayoutEffect(() => {
    if (read.loading || read.error || !read.result || seenListResultRef.current === read.result) return;
    seenListResultRef.current = read.result;
    const viewData = read.result.data;
    let changed = false;
    for (const task of viewData.tasks) {
      const entry = drafts.current.get(task.task_ref);
      if (!entry) continue;
      let entryChanged = false;
      let nextOutOfScope = entry.taskOutOfScope;
      if (nextOutOfScope) {
        nextOutOfScope = false;
        entryChanged = true;
      }
      let nextRetired = entry.retiredReports;
      const targetReportRef = entry.editor && entry.editor.reportRef;
      if (targetReportRef && !nextRetired.has(targetReportRef)) {
        if (!task.execution.reports.some(r => r.report_ref === targetReportRef)) {
          nextRetired = new Set(nextRetired);
          nextRetired.add(targetReportRef);
          entryChanged = true;
        }
      }
      if (entryChanged) {
        drafts.current.set(task.task_ref, { ...entry, taskOutOfScope: nextOutOfScope, retiredReports: nextRetired });
        changed = true;
      }
    }
    if (viewData.checked_task && !viewData.checked_task.in_scope) {
      const checkedRef = viewData.checked_task.task_ref;
      const entry = ensureEntry(drafts.current, checkedRef);
      if (!entry.taskOutOfScope) {
        drafts.current.set(checkedRef, { ...entry, taskOutOfScope: true });
        changed = true;
      }
    }
    if (changed) renderDrafts();
  }, [read.result, read.loading, read.error]);
  const openedOutOfScope = Boolean(checkedOutOfScope || (opened && drafts.current.get(opened) && drafts.current.get(opened).taskOutOfScope));
  const editorOutOfScope = Boolean(editor && ((drafts.current.get(editor.taskRef) && drafts.current.get(editor.taskRef).taskOutOfScope) || (data && data.checked_task && data.checked_task.task_ref === editor.taskRef && !data.checked_task.in_scope)));
  async function closeEditor() {
    if (command.busy || !await WorkbenchGuards.confirmLeave({ owner: guardOwner })) return;
    if (command.unconfirmed) command.abandon();
    else if (!command.reset()) return;
    const closedTaskRef = editor ? editor.taskRef : opened;
    if (editor) drafts.current.delete(editor.taskRef);
    focusReturnTaskRef.current = closedTaskRef;
    setEditor(null);
    if (openedOutOfScope) setOpened(null);
  }
  React.useEffect(() => {
    if (editor || !focusReturnTaskRef.current) return;
    if (focusAfterEditorClose(workspaceRef.current, focusReturnTaskRef.current)) {
      focusReturnTaskRef.current = null;
    }
  }, [editor, opened, data, read.loading, refreshBlocked]);
  function done() {
    const meta = command.meta;
    if (command.phase !== 'done' || !command.reset()) return;
    if (editor) drafts.current.delete(editor.taskRef);
    setNextDraft(meta && meta.continueAfter ? meta : null); setNotice('已保存，正在自动刷新最新报工。');
    setEditor(null); setFiles(false); applyScope(current => ({ ...current, plan_ref: current.plan_ref || readPlan.current,
      page: undefined, check_task_ref: opened || undefined, task_ref: undefined, operation_ref: undefined,
      snapshot_ref: undefined })); setRevision(value => value + 1);
  }
  function continueReady(task) {
    if (!nextDraft || command.busy) return;
    if (!task) {
      setNextDraft(null);
      setNotice('已保存最新报工，但核对详情失败。请刷新现场记录或详情。');
      return;
    }
    const reason = FieldDraftModel.continuation(nextDraft.previousContext, task, nextDraft);
    setNextDraft(null); setNotice(reason || '已核对最新报工，已打开新的报工草稿。');
    if (!reason) startEditor({ taskRef: task.task_ref, action: 'create' });
  }
  React.useEffect(() => {
    if (checkedOutOfScope && !editor) setOpened(null);
  }, [checkedOutOfScope, editor]);
  React.useEffect(() => {
    if (!nextDraft || read.loading) return;
    if (read.error) { setNextDraft(null); return; }
    if (data && !selectedTask) {
      setNextDraft(null);
      setNotice('已保存最新报工；当前筛选范围已不含该工序，已结束连续报工。');
    }
  }, [nextDraft, read.loading, read.error, data, selectedTask]);
  const effectiveScope = data ? data.scope : scope;
  const filtered = !!(scope.query || scope.state && scope.state !== 'all' || scope.plan_finish_date_from || scope.plan_finish_date_to || scope.range_start || scope.batch_ids || scope.resource_ref);
  // 返回入口统一是 return_to 信封（值班台、现场实际甘特、报表 / 复盘带过来的），已由 WorkbenchNavigation.admit 准入。
  const returnTarget = initialContext.return_to;
  const displayTaskRef = displayTask ? displayTask.task_ref : null;
  const detailEntry = displayTaskRef ? drafts.current.get(displayTaskRef) : null;
  const detailOutOfScope = Boolean(detailEntry && detailEntry.taskOutOfScope);
  const detailReportRetired = Boolean(detailEntry && editor && editor.taskRef === displayTaskRef && editor.reportRef && detailEntry.retiredReports.has(editor.reportRef));
  const onDetailTaskStatus = React.useCallback(patch => {
    if (displayTaskRef) updateTaskStatus(displayTaskRef, patch);
  }, [displayTaskRef, updateTaskStatus]);
  return <section ref={workspaceRef} className="plana field-workspace" data-field-workspace aria-label="现场记录">
    <div className="field-toolbar"><h2 className="wb-page-title">现场记录</h2><span className="field-note wb-page-context">{data ? data.plan ? data.plan.display_name : '暂无正式计划' : read.loading ? '正在读取计划' : '计划未读取'}</span><span className="field-space" />
      {returnTarget && <Button icon="arrow-left" disabled={blocked} onClick={() => onNavigate(returnTarget.view, returnTarget.context)}>返回</Button>}
      <Button icon="refresh-cw" data-field-refresh="" aria-label="刷新现场记录" disabled={refreshBlocked || read.loading} onClick={refresh} />
      <Button transfer="import" disabled={blocked || !data} onClick={() => setFiles(true)}>报工文件</Button>
    </div>
    {(!editor || editorInactive) && !files && <Feedback command={command} onDone={done} />}
    {notice && <p className="field-note field-save-status" role="status">{read.error ? '报工已保存，页面刷新失败。请刷新现场记录。' : read.loading ? notice : nextDraft ? '已保存，正在核对最新数据…' : notice === '已保存，正在自动刷新最新报工。' ? '已保存并刷新最新报工。' : notice}</p>}
    <FieldFilters scope={effectiveScope} onChange={filter} disabled={blocked || read.loading} summary={data && data.summary} />
    <ErrorBox error={read.error} />
    {editorOutOfScope && editor && !displayTask && <div className="field-note field-error" role="alert"><p>当前正在编辑的任务已不在当前筛选范围内，暂存编辑无法在当前列表继续。</p>
      <Button onClick={closeEditor} disabled={command.busy}>取消暂存编辑</Button></div>}
    {!editorOutOfScope && editor && !displayTask && <div className="field-note" role="status"><span>当前有暂存报工编辑。</span>
      <Button onClick={closeEditor} disabled={command.busy}>取消暂存编辑</Button></div>}
    {/* 查看当前正式计划时，搜到的批次已整批完工结案、退出了本版：转去它最后排入的那版查看，在原报工上维护工时与备注。 */}
    {data && data.closed_out_batches.length > 0 && <div className="field-note field-closed-out" role="note" aria-label="已结案批次">
      {data.closed_out_batches.map(item => <p key={item.batch_id} data-field-closed-out={item.batch_id}>
        <span>批次 {item.batch_id} 已结案，可查看最后排程 v{item.last_version}</span>
        <Button icon="history" disabled={blocked || read.loading} onClick={() => filter({ plan_ref: item.last_plan_ref, batch_ids: [item.batch_id] })}>查看最后排程 v{item.last_version}</Button></p>)}</div>}
    <FieldTable tasks={data ? data.tasks : []} loading={read.loading} loaded={!!data} filtered={filtered} onClear={() => filter({ plan_ref: effectiveScope.plan_ref })} error={read.error} onRetry={() => { if (!command.busy) { applyScope(current => ({ ...current, plan_ref: current.plan_ref || readPlan.current, page: opened ? undefined : current.page, check_task_ref: opened || undefined, task_ref: undefined, operation_ref: undefined, snapshot_ref: undefined })); setRevision(value => value + 1); } }} opened={opened} disabled={rowBlocked || read.loading} onOpen={openTask} />
    <Pager page={data ? data.page : { number: scope.page || 1, size: scope.size }} sizes={[10, 20, 50, 100]} unit="道工序" label="现场" sizeLabel="现场每页数量" disabled={blocked || !data} busy={read.loading}
      onPage={page => { setNotice(''); applyScope({ ...effectiveScope, check_task_ref: undefined, size: scope.size, page, snapshot_ref: snapshot }); setOpened(null); }}
      onSize={size => { setNotice(''); applyScope({ ...effectiveScope, check_task_ref: undefined, size, page: 1, snapshot_ref: snapshot }); setOpened(null); }} />
    {displayTask && <FieldDetail key={displayTask.task_ref} taskRef={displayTask.task_ref} scope={data ? data.scope : read.shown.data.scope} returnContext={pageContext} snapshot={snapshot} parentError={read.error} revision={revision} command={command} editor={editor}
      retained={detailEntry ? detailEntry.retained : undefined} guardOwner={guardOwner} taskOutOfScope={detailOutOfScope} reportRetired={detailReportRetired} onTaskStatus={onDetailTaskStatus} onDraft={retainDraft} nextDraft={nextDraft} onContinueReady={continueReady} onRefresh={refresh}
      onEdit={startEditor} onCloseEditor={closeEditor} onDone={done} onNavigate={onNavigate} />}
    {files && <FieldFiles scope={effectiveScope} snapshot={snapshot} onRefreshSnapshot={refreshSnapshot} command={command} onClose={() => { if (command.phase === 'done') done(); else if (command.reset()) setFiles(false); }} onDone={done} />}
  </section>;
}
export { FieldWorkspace };
export default FieldWorkspace;
