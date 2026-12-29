import React from './shared/runtime/react.js';
import T from './shared/network/transport.js';
import B from './BatchContract.js';
import S from './shared/session/command-session.js';
import APSBatchAPI from './BatchAPI.js';
import { useQuery } from './shared/session/query.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import { pageReadError, useWriteSettlement } from './shared/session/write-settlement.js';
import { isEntityNotFound, useSubjectLifecycle } from './shared/session/subject-lifecycle.js';
import { Button, Modal, ErrorBox, Search, Pager, Field, useFormErrorReveal } from './ResourceControls.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import WorkbenchNavigation from './WorkbenchNavigation.js';
import BatchDetail from './BatchDetail.jsx';
import BatchTable from './BatchTable.jsx';
import BatchForms from './BatchForms.jsx';
import { readSplitQuantity } from './BatchPreviewBodies.jsx';
import BatchOperationEditor from './BatchOperationEditor.jsx';
import BatchMaterialEditor from './BatchMaterialEditor.jsx';
import BatchFiles from './BatchFiles.jsx';
import BatchWithdrawDialog from './BatchWithdrawDialog.jsx';
import { SavedNotice, savedNotice } from './ResourceForms.jsx';
import { failure, object, ref48 } from './shared/contract/kit.js';
import { findBadNativeInputs } from './shared/dom/native-input-validity.js';
import { watchUserInterrupt } from './shared/ui/user-interrupt.js';

const defaults = { query: '', page: 1, size: 20, sort: 'business_code', direction: 'asc', column_filters: {} };
const emptyBulk = { priority: '', due_date: '', remark: '' };
const EMPTY_SYNC_DRAFT = { choices: {}, materials: {} };
// 新预检发布后按最新待选工序、改绑用料与可用去处清理草稿里已失效的旧键，防止后续重检反复触发 choice_unexpected；
// 键存在且值为 null 表示已选“开工前用料”，始终合法。未删任何键时原样返回 draft 同一引用，使未剪枝时 syncDraft === submittedSync。
function pruneSyncDraft(draft, preview) {
  if (preview.can_confirm) return draft;
  const choiceEntries = Object.entries(draft.choices),
    materialEntries = Object.entries(draft.materials);
  let nextChoices = choiceEntries;
  if (choiceEntries.length) {
    const validChoices = new Set(
      preview.changes.filter((row) => row.outcome === 'choose').map((row) => row.operation_ref),
    );
    nextChoices = choiceEntries.filter(([key]) => validChoices.has(key));
  }
  let nextMaterials = materialEntries;
  if (materialEntries.length) {
    const validMaterials = new Set(
      preview.materials.filter((row) => row.handling === 'choose').map((row) => row.row_key),
    );
    const validTargets = new Set(preview.material_targets.map((item) => item.target_key));
    nextMaterials = materialEntries.filter(
      ([key, target]) => validMaterials.has(key) && (target === null || validTargets.has(target)),
    );
  }
  if (nextChoices.length === choiceEntries.length && nextMaterials.length === materialEntries.length) return draft;
  return { choices: Object.fromEntries(nextChoices), materials: Object.fromEntries(nextMaterials) };
}
const scopeKeys = [
  'query',
  'page',
  'size',
  'sort',
  'direction',
  'column_filters',
  'status',
  'ready_status',
  'focus',
  'batch_ids',
];
// 侧栏与页面记住的浏览位置（read_view.scope）：查看范围里有取值的各项。
const memoryScope = (scope) =>
  Object.fromEntries(scopeKeys.filter((key) => scope[key] !== undefined).map((key) => [key, scope[key]]));
// 详情上的预检动作带上打开的批次编号；其余（批量修改、复制、删除与批量生成工序）面向列表。
const DETAIL_PREVIEWS = ['sync', 'split', 'unsplit'];
// 查看范围读不进来时页面会退回默认范围，提示按“发生了什么 → 哪些没变 → 点哪里”写。
const refilter = '请点「清除全部筛选」重新查询。',
  fallbackList = '，已按默认范围显示批次列表。';
function readScope(value) {
  if (!object(value) || Object.keys(value).some((key) => !scopeKeys.includes(key)))
    throw failure('查看范围里有不支持的项。' + refilter);
  const scope = { ...defaults, ...value };
  const sorts = B.columns.map((col) => col.key).filter((key) => key !== 'progress');
  if (
    typeof scope.query !== 'string' ||
    Array.from(scope.query).length > 200 ||
    !Number.isSafeInteger(scope.page) ||
    scope.page < 1 ||
    scope.page > 1000000 ||
    !Number.isSafeInteger(scope.size) ||
    scope.size < 1 ||
    scope.size > 100 ||
    !sorts.includes(scope.sort) ||
    !['asc', 'desc'].includes(scope.direction) ||
    ![undefined, null, '', ...B.statuses.map((row) => row[0])].includes(scope.status) ||
    ![undefined, null, '', ...B.ready.map((row) => row[0])].includes(scope.ready_status) ||
    ![undefined, null, '', 'gaps', 'unready'].includes(scope.focus)
  )
    throw failure('查看范围或页码不正确。' + refilter);
  if (
    scope.batch_ids != null &&
    (!Array.isArray(scope.batch_ids) || scope.batch_ids.some((key) => typeof key !== 'string' || !key))
  )
    throw failure('要定位的批次清单不正确。' + refilter);
  if (!object(scope.column_filters) || Object.keys(scope.column_filters).some((key) => !sorts.includes(key)))
    throw failure('列筛选条件里有不支持的列。' + refilter);
  for (const values of Object.values(scope.column_filters)) {
    if (
      !Array.isArray(values) ||
      values.length > 5000 ||
      values.some(
        (value) =>
          value !== null &&
          typeof value !== 'string' &&
          !(typeof value === 'number' && Number.isFinite(value) && Math.abs(value) <= Number.MAX_SAFE_INTEGER),
      )
    )
      throw failure('列筛选的取值不正确。' + refilter);
  }
  const result = {};
  for (const [key, item] of Object.entries(scope)) {
    if (item !== undefined) result[key] = item;
  }
  return result;
}
// 键集、定位与恢复查看的互斥、return_to 信封已由 WorkbenchNavigation.admit 按受控导航声明准入；这里核对取值。
// 返回入口和其他页面一样放在顶层 return_to，携带来源页的 view 与 context（如排产检查草稿、值班台视图）。
function readContext(context) {
  if (context.entity_ref !== undefined && !ref48(context.entity_ref))
    throw failure('要打开的批次已失效' + fallbackList);
  // 工艺详情「用此零件新增批次」带来的零件：列表读到后打开一次新增窗并预选它。
  if (context.create_part_ref !== undefined && !ref48(context.create_part_ref))
    throw failure('要新增批次的零件已失效' + fallbackList);
  const view = context.read_view;
  if (
    view !== undefined &&
    (!object(view) || Object.keys(view).some((key) => !['scope', 'selected_refs', 'entity_ref'].includes(key)))
  )
    throw failure('上次的查看状态无法恢复' + fallbackList);
  const scope = readScope(view ? view.scope : { ...defaults, focus: context.focus, batch_ids: context.batchIds });
  const selected = view && view.selected_refs !== undefined ? view.selected_refs : [];
  if (!Array.isArray(selected) || !selected.every(ref48) || new Set(selected).size !== selected.length)
    throw failure('上次勾选的批次已失效' + fallbackList);
  const located =
    context.entity_ref !== undefined ? context.entity_ref : context.batch_ref !== undefined ? context.batch_ref : null;
  const opened = view && view.entity_ref !== undefined ? view.entity_ref : located;
  if (opened !== null && !ref48(opened)) throw failure('上次打开的批次已失效' + fallbackList);
  if (context.batch_ref !== undefined && context.batch_ref !== opened) throw failure('批次来源已失效' + fallbackList);
  return {
    scope,
    selected,
    opened,
    returnTarget: context.return_to === undefined ? null : context.return_to,
    createPart: context.create_part_ref === undefined ? null : context.create_part_ref,
  };
}
function BatchWorkspace({ initialContext, onNav }) {
  const [initial] = React.useState(() => {
    try {
      return readContext(initialContext);
    } catch (error) {
      return { ...readContext({}), error };
    }
  });
  const [initError, setInitError] = React.useState(initial.error);
  const command = S.useCommand(APSBatchAPI);
  const { consumeEntry, unlockSidebar } = WorkbenchPageContext.usePageLocate();
  const [scope, setScope] = React.useState(initial.scope);
  const [query, setQuery] = React.useState(initial.scope.query),
    [selected, setSelected] = React.useState(initial.selected);
  const [opened, setOpened] = React.useState(initial.opened);
  // 打开批次的主体生命周期，何时退役见 retireOpened。
  const batch = useSubjectLifecycle(opened);
  const [dialog, setDialog] = React.useState(null),
    [actionError, setActionError] = React.useState(null),
    [previewRefreshError, setPreviewRefreshError] = React.useState(null);
  const bulkGuardId = React.useId();
  // 批量修改、删除、复制、生成工序与工序更新、拆批、撤销拆批的预检都由这里发布，确认窗只展示这一份并按 confirmable 决定能否确认；
  // 确认被明确拒绝时预检会话按预检编号撤下它，窗内不再自存一份资格。窗内能重新预检的只有工序更新（改选择）和拆批（改数量），也经这里发布。
  // 整批不能提交（can_confirm 为假）的预检后端不签发预检编号，preview_ref 为 null。
  const previewSession = usePublishedPreview({
    intent: command,
    getSubject: () => opened,
  });
  const [selecting, setSelecting] = React.useState(false),
    [pinning, setPinning] = React.useState(false);
  const pinRunning = React.useRef(false);
  const busy = previewSession.loading || selecting || pinning;
  WorkbenchGuards.useDirtyGuard({
    dirty: pinning,
    message: '批次钉死操作正在提交，请稍候。',
  });
  const [bulk, setBulk] = React.useState(emptyBulk);
  const previewError = previewSession.error;
  const pageError = initError || actionError || (!dialog ? previewError : null);
  const pageRef = React.useRef(null),
    pageErrorRef = React.useRef(null),
    bulkFormRef = React.useRef(null),
    bulkErrorRef = React.useRef(null),
    listOriginRef = React.useRef(null),
    returnFocusRef = React.useRef(null);
  useFormErrorReveal({
    error: previewError,
    scopeRef: bulkFormRef,
    feedbackRef: bulkErrorRef,
    active: Boolean(dialog && dialog.type === 'bulk'),
  });
  useFormErrorReveal({
    error: pageError,
    scopeRef: pageRef,
    feedbackRef: pageErrorRef,
    active: !dialog,
  });
  // 工序更新草稿（syncDraft）与最近一次已提交并收到响应的输入（submittedSync）统一由宿主持有：
  // 仅在当前预检请求的 onCommit 发布回包并剪枝失效键，未剪枝时保留原引用以保证 syncDraft === submittedSync。
  const [syncDraft, setSyncDraft] = React.useState(EMPTY_SYNC_DRAFT);
  const [submittedSync, setSubmittedSync] = React.useState(EMPTY_SYNC_DRAFT);
  const [notice, setNotice] = React.useState(null);
  const mounted = React.useRef(true),
    savedTarget = React.useRef(null),
    live = React.useRef(null);
  live.current = { opened, retire: batch.retire, retired: batch.retired, dialog, scope };
  React.useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  // 批量修改填的条件是这次批量修改的草稿：输入窗与点「预览变更」后的确认窗都按它提醒离开。
  const bulkDrafted = Object.values(bulk).some(Boolean);
  const bulkGuard = WorkbenchGuards.useDirtyGuard({
    owner: bulkGuardId,
    dirty: !!dialog && dialog.type === 'bulk' && bulkDrafted,
    message: '批量修改条件尚未确认，离开会放弃本次修改。',
  });
  const list = useQuery((signal) => APSBatchAPI.list(scope, signal), [scope], { enabled: !initError });
  // 打开的批次由这里按 batchRef 读取：详情页和各编辑弹窗共用同一份详情读取，弹窗内刷新成功同步回宿主。
  const detail = useQuery((signal) => APSBatchAPI.detail(opened, signal), [opened], { enabled: opened !== null });
  const [detailOverride, setDetailOverride] = React.useState({ opened: null, result: null, failed: false });
  React.useEffect(() => {
    setDetailOverride({
      opened,
      result: detail.result,
      failed: Boolean(detail.error && !isEntityNotFound(detail.error)),
    });
  }, [opened, detail.result, detail.error]);
  const detailResult = detailOverride.opened === opened ? detailOverride.result : detail.result;
  const detailLoadFailed = detailOverride.opened === opened ? detailOverride.failed : Boolean(detail.error);
  function publishDetail(fresh) {
    setDetailOverride({ opened: live.current.opened, result: fresh, failed: false });
  }
  // 打开批次读到 404 的唯一退役收口：锁住该批新写并移出勾选；
  // 非保存收尾期间丢掉旧快照重读当前页；没有弹窗时立即退出详情并说明原因，有弹窗时留给关窗（close）退出。
  function retireOpened(problem) {
    live.current.retire();
    setSelected((current) => current.filter((ref) => ref !== live.current.opened));
    if (!savedTarget.current) rereadList();
    if (!live.current.dialog) {
      setOpened(null);
      setActionError(problem);
    }
  }
  // 重读打开批次的详情失败都交到这里（弹窗里刷新）：404 退役批次，其余失败记在详情读取失败态上（编辑器据此锁住保存、提示再刷新）。
  function onBatchDetailFailure(problem) {
    if (isEntityNotFound(problem)) retireOpened(problem);
    else setDetailOverride((current) => ({ ...current, opened: live.current.opened, failed: true }));
  }
  React.useLayoutEffect(() => {
    if (isEntityNotFound(detail.error)) retireOpened(detail.error);
  }, [detail.error]);
  const data = list.result && list.result.data,
    sourceStamp = list.result && list.result.meta.source_stamp;
  const effectiveScope = data ? { ...scope, page: data.page.number } : scope;
  const entityRefs = React.useMemo(() => (data ? new Set(data.entities.map((row) => row.ref)) : null), [data]);
  const blocked = !!initError || command.busy || busy || !!dialog;
  const rememberedScope = memoryScope(effectiveScope);
  // 本页可恢复的位置：页面记忆和详情「去排产」带去的返回信封是同一份。
  const place = {
    read_view: { scope: rememberedScope, selected_refs: selected, entity_ref: opened },
    ...(initial.returnTarget ? { return_to: initial.returnTarget } : {}),
  };
  WorkbenchPageContext.useSnapshot(
    place,
    !!data && command.phase === 'idle' && !busy && !dialog && (!opened || entityRefs.has(opened)),
  );
  // 侧栏记住批次页自己的浏览位置（read_view：范围、翻页、勾选、打开的批次与排序）：用户主动改这些时解除当前条目的侧栏锁；
  // 保存后回到第 1 页、退役批次、钉死后的重读与读取失败后的重试都不是用户改浏览位置，不解除。
  // 筛选、排序、每页条数都回到第 1 页：合并后的浏览位置与记住的位置逐项相同（同词重搜、已清空时再清空）就不是改了位置，不解锁。
  function filter(patch) {
    listOriginRef.current = null;
    beginAction();
    if (!WorkbenchNavigation.same(memoryScope({ ...scope, ...patch, page: 1 }), rememberedScope)) unlockSidebar();
    setScope((current) => ({ ...current, ...patch, page: 1 }));
  }
  // 按原范围原页码重读当前页，不动浏览位置。
  function rereadList() {
    list.reload();
  }
  // 「刷新批次列表」回到第 1 页：原先不在第 1 页才改了记住的位置，才解锁；已在第 1 页时原地刷新保锁。
  function refreshFirstPage() {
    listOriginRef.current = null;
    beginAction();
    if (effectiveScope.page !== 1) unlockSidebar();
    setScope((current) => ({ ...current, page: 1 }));
  }
  function select(refs) {
    beginAction();
    unlockSidebar();
    setSelected(refs);
  }
  function beginAction() {
    returnFocusRef.current = null;
    setActionError(null);
    setPreviewRefreshError(null);
    previewSession.clearError();
    setNotice(null);
  }
  function openDialog(next) {
    beginAction();
    setDialog(next);
  }
  function openBatch(ref) {
    beginAction();
    unlockSidebar();
    setOpened(ref);
  }
  function closeDetail() {
    const returning = listOriginRef.current || opened;
    listOriginRef.current = null;
    openBatch(null);
    returnFocusRef.current = returning;
  }
  React.useLayoutEffect(() => {
    if (opened !== null || !returnFocusRef.current) return;
    if (list.error || blocked) {
      returnFocusRef.current = null;
      return;
    }
    if (list.loading) return;
    const targetRef = returnFocusRef.current;
    returnFocusRef.current = null;
    if (document.activeElement && document.activeElement !== document.body) return;
    const root = pageRef.current;
    if (!root) return;
    const button = Array.from(root.querySelectorAll('button[data-batch-open]')).find(
      (node) => node.getAttribute('data-batch-open') === targetRef,
    );
    if (!button || button.disabled || !button.getClientRects().length) return;
    button.focus({ preventScroll: true });
    const rect = button.getBoundingClientRect();
    const page = button.closest('.page-content');
    const pageBounds = page ? page.getBoundingClientRect() : { top: 0, bottom: window.innerHeight };
    const frame = button.closest('.wb-table-frame');
    const frameBounds = frame ? frame.getBoundingClientRect() : null;
    const outside = (bounds) => rect.top < bounds.top || rect.bottom > bounds.bottom;
    if (outside(pageBounds) || (frameBounds && outside(frameBounds))) {
      button.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    }
  }, [opened, data, list.loading, list.error, blocked]);
  React.useEffect(() => {
    if (opened !== null || !returnFocusRef.current || !list.loading || list.error || blocked) return undefined;
    return watchUserInterrupt(() => {
      returnFocusRef.current = null;
    });
  }, [opened, list.loading, list.error, blocked]);
  function clearFilters() {
    listOriginRef.current = null;
    if (initError) {
      setInitError(null);
      setSelected([]);
      setOpened(null);
      unlockSidebar();
    }
    setQuery('');
    filter({
      query: '',
      status: undefined,
      ready_status: undefined,
      column_filters: {},
      focus: undefined,
      batch_ids: undefined,
    });
  }
  function finishClose() {
    const pending = savedTarget.current;
    savedTarget.current = null;
    previewSession.clear();
    setDialog(null);
    setBulk(emptyBulk);
    setSyncDraft(EMPTY_SYNC_DRAFT);
    setSubmittedSync(EMPTY_SYNC_DRAFT);
    setActionError(null);
    setPreviewRefreshError(null);
    if (live.current.retired) setOpened(null);
    if (pending && !pending.listRequested) setScope((current) => ({ ...current, page: 1 }));
  }
  function finish() {
    if (!command.reset()) return;
    finishClose();
  }
  // 手动关窗：重读进行中不许关；保存已确收、但重读失败或待刷新时关窗，补交这张回执的保存提示（每张回执只交一次）。
  function close() {
    if (command.busy) return;
    if (!settlement.dismiss(() => setNotice(savedTarget.current.notice))) return;
    finish();
  }
  function editBulk(key, value) {
    setBulk({ ...bulk, [key]: value });
    previewSession.clearError();
  }
  async function closeBulk() {
    if (!busy && (await WorkbenchGuards.confirmLeave({ owner: bulkGuard }))) close();
  }
  // 只有删除类回执（批量删除、文件导入、撤销拆批）带 deleted_refs：删掉的批次移出勾选。
  function dropDeleted(receipt) {
    const deleted = new Set(receipt.data.deleted_refs === undefined ? [] : receipt.data.deleted_refs);
    if (deleted.size) setSelected((current) => current.filter((ref) => !deleted.has(ref)));
    return deleted;
  }
  // 批次文件窗确收后保持打开展示导入汇总，只让列表回到第 1 页重读。
  function filesCommitted(receipt) {
    dropDeleted(receipt);
    setScope((current) => ({ ...current, page: 1 }));
  }
  // 保存窗确收后的收尾目标，每张回执只定一次（含撤销拆批切换至 parent_ref）；重试沿用同一目标。
  function savedTargetOf(receipt) {
    const deleted = dropDeleted(receipt);
    const nextOpened =
      receipt.data.parent_ref !== undefined
        ? receipt.data.parent_ref
        : opened !== null && !deleted.has(opened) && !batch.retired
          ? opened
          : null;
    if (nextOpened !== opened) setOpened(nextOpened);
    return {
      ref: nextOpened,
      listRequested: false,
      receipt,
      notice: savedNotice(command.intent.kind, command.intent.action, receipt),
    };
  }
  // 保存窗确收后的写后读结算（批次文件窗不经这里）：目标未退役时先读目标详情（主查询 404 由 useLayoutEffect 统一走 retireOpened，
  // 这里只放行继续刷列表，其余失败留窗等「刷新保存结果」），再重读第 1 页列表查询；都读到后关窗并显示保存提示。
  // 重读进行中各保存窗锁住关闭；读不到时用户手动关窗，由 close 补交保存提示。
  // 第 1 页列表还没发出或读取失败就关窗时，关窗再让列表回到第 1 页重读（finishClose）；列表正在读时关窗不打断它、也不补发。
  async function readSaved() {
    if (!savedTarget.current || savedTarget.current.receipt !== command.result)
      savedTarget.current = savedTargetOf(command.result);
    const target = savedTarget.current;
    if (target.ref !== null && (target.ref !== live.current.opened || !live.current.retired)) {
      try {
        await detail.reloadAndWait((signal) => APSBatchAPI.detail(target.ref, signal));
      } catch (problem) {
        if (!isEntityNotFound(problem)) throw problem;
      }
    }
    const nextScope = { ...live.current.scope, page: 1 };
    setScope(nextScope);
    target.listRequested = true;
    try {
      await list.reloadAndWait((signal) => APSBatchAPI.list(nextScope, signal));
    } catch (problem) {
      target.listRequested = false;
      throw problem;
    }
    return target;
  }
  const settlement = useWriteSettlement(
    command.phase === 'done' && dialog.type !== 'files' ? command.result.receipt_ref : null,
    {
      read: readSaved,
      onSettled: (target) => {
        setNotice(target.notice);
        finish();
      },
    },
  );
  // 弹窗都经 close 复位命令后才关闭，没有弹窗时命令必为空闲，开窗与预检开始都不再清命令。
  // 确认窗记下预检动作（kind），按对应的确认动作展示正文；窗内重新预检成功就换上新的一份。
  function startPreview(action, input, onCommit, revisionOverride = null) {
    const detailAction = DETAIL_PREVIEWS.includes(action);
    const expectedRevision = revisionOverride ?? detailResult?.data.revision;
    if (detailAction && expectedRevision == null) return;
    beginAction();
    return previewSession.run(
      async (signal) => {
        const basePayload = action === 'split' ? { quantity: readSplitQuantity(input) } : input;
        const payload = detailAction ? { ...basePayload, expected_batch_revision: expectedRevision } : basePayload;
        if (action === 'bulk' && input.action === 'update') {
          const invalid = findBadNativeInputs(bulkFormRef.current);
          if (invalid) throw invalid;
        }
        const raw = await APSBatchAPI.preview(action, detailAction ? opened : null, payload, signal);
        return raw ? raw.data : undefined;
      },
      { onCommit: (value) => onCommit(value) },
    );
  }
  function preview(action, input, revisionOverride = null) {
    if (command.busy || busy) return;
    return startPreview(
      action,
      input,
      (value) => setDialog({ type: 'preview', kind: action, preview: value }),
      revisionOverride,
    );
  }
  // 撤出窗直接打开；若提交时遇到 409 冲突，在窗内保留草稿并「刷新最新状态」后继续提交。
  function openWithdraw() {
    if (command.busy || busy || !detailResult) return;
    beginAction();
    setDialog({ type: 'withdraw' });
  }
  // 拆批窗先填数量再预检；改了数量就撤下旧预检（若因过期冲突等待刷新，保留冲突提示和刷新入口），窗留着等重新预检。
  function editSplit() {
    setPreviewRefreshError(null);
    if (previewSession.error?.code === 'stale_write' || command.stale) {
      previewSession.withdraw(() => true);
    } else {
      previewSession.clear();
      command.clearRejection({ includeStale: true });
    }
    setDialog((current) => ({ ...current, preview: null }));
  }
  // 工序更新首次打开、改选或同窗重新预检共用同一入口：先一次过忙态守卫，更新草稿并在同窗重检时立即撤下旧写票资格与上一笔确认拒绝，
  // 仅在当前请求 onCommit 发布新预检并剪枝失效键（未删键原引用返回使 syncDraft === submittedSync）。
  function previewSync(draft, revisionOverride = null) {
    if (command.busy || busy) return;
    setSyncDraft(draft);
    if (dialog !== null && dialog.type === 'preview' && dialog.kind === 'sync') {
      previewSession.withdraw(() => true);
      command.clearRejection({ includeStale: true });
    }
    return startPreview(
      'sync',
      draft,
      (value) => {
        const nextDraft = pruneSyncDraft(draft, value);
        setSubmittedSync(draft);
        setSyncDraft(nextDraft);
        setDialog({ type: 'preview', kind: 'sync', preview: value });
      },
      revisionOverride,
    );
  }
  function repreviewDialog(kind, input, revisionOverride = null) {
    if (kind === 'sync') return previewSync(input, revisionOverride);
    if (kind === 'split') return preview('split', input, revisionOverride);
    if (kind === 'unsplit') return preview('unsplit', {}, revisionOverride);
    return undefined;
  }
  async function refreshOpenedDetail() {
    if (blocked || opened === null || detail.loading) return;
    const currentOpened = opened;
    beginAction();
    try {
      const fresh = await detail.reloadAndWait();
      if (mounted.current && live.current.opened === currentOpened) {
        publishDetail(fresh);
        previewSession.clearError();
      }
    } catch (problem) {
      if (mounted.current && problem.name !== 'AbortError' && !isEntityNotFound(problem)) {
        onBatchDetailFailure(problem);
      }
    }
  }
  async function refreshAndRepreview(input) {
    const currentDialog = live.current.dialog;
    const currentOpened = live.current.opened;
    if (
      command.busy ||
      busy ||
      detail.loading ||
      !currentDialog ||
      currentDialog.type !== 'preview' ||
      currentOpened === null ||
      live.current.retired
    )
      return;
    const kind = currentDialog.kind;
    setPreviewRefreshError(null);
    let fresh;
    try {
      fresh = await detail.reloadAndWait();
    } catch (problem) {
      if (mounted.current && problem.name !== 'AbortError' && !isEntityNotFound(problem)) {
        setPreviewRefreshError(problem);
      }
      return;
    }
    if (
      !mounted.current ||
      live.current.opened !== currentOpened ||
      live.current.retired ||
      live.current.dialog?.type !== 'preview' ||
      live.current.dialog.kind !== kind
    )
      return;
    publishDetail(fresh);
    command.clearRejection({ includeStale: true });
    return repreviewDialog(kind, input, fresh.data.revision);
  }
  async function selectFiltered() {
    if (blocked || !data) return;
    if (data.page.total <= data.entities.length) {
      select((current) => Array.from(new Set(current.concat(data.entities.map((row) => row.ref)))));
      return;
    }
    setSelecting(true);
    beginAction();
    try {
      const refs = (await APSBatchAPI.selection({ ...scope, source_stamp: sourceStamp })).data.refs;
      select((current) => Array.from(new Set(current.concat(refs))));
    } catch (error) {
      setActionError(error);
    } finally {
      setSelecting(false);
    }
  }
  function sortBy(key) {
    if (scope.sort !== key) filter({ sort: key, direction: 'asc' });
    else if (scope.direction === 'asc') filter({ direction: 'desc' });
    else filter({ sort: defaults.sort, direction: defaults.direction });
  }
  // 没有返回入口时是从侧栏直接进来的，按钮是去下一步而不是返回。
  const returnTarget = initial.returnTarget;
  const openEditor = (creating, partRef) => openDialog({ type: 'base', creating, partRef });
  // 传入的预选零件是一次性建单意图：首次打开新增窗后立即从当前历史条目剥掉（consumeEntry），取消、F5 或返回本页都不会再弹；
  // 本页发布的快照也不含这个键。
  const pendingCreate = React.useRef(initial.createPart);
  React.useEffect(() => {
    if (pendingCreate.current === null || blocked || !data) return;
    const partRef = pendingCreate.current;
    pendingCreate.current = null;
    openEditor(true, partRef);
    consumeEntry(['create_part_ref']);
  }, [blocked, data]);
  const deletion = (entity) => preview('bulk', { action: 'delete', refs: [entity.ref], patch: {} });
  async function togglePin(target) {
    if (blocked || pinRunning.current || !target) return;
    pinRunning.current = true;
    setPinning(true);
    beginAction();
    const nextPinned = !target.pinned;
    try {
      await APSBatchAPI.pin(target.ref, nextPinned, T.requestKey('batch-pin'));
    } catch (problem) {
      pinRunning.current = false;
      if (mounted.current) {
        if (live.current.opened === target.ref && isEntityNotFound(problem)) retireOpened(problem);
        else setActionError(problem);
        setPinning(false);
      }
      return;
    }
    if (!mounted.current) {
      pinRunning.current = false;
      return;
    }
    const savedMessage =
      target.business_code + (nextPinned ? ' 已钉死，下次排产将保持原安排。' : ' 已解除钉死，下次排产可重新安排。');
    setNotice({ message: savedMessage, issues: [] });
    const nextScope = { ...live.current.scope };
    setScope(nextScope);
    await Promise.allSettled([
      list.reloadAndWait((signal) => APSBatchAPI.list(nextScope, signal)),
      ...(live.current.opened !== null ? [detail.reloadAndWait()] : []),
    ]);
    pinRunning.current = false;
    if (mounted.current) setPinning(false);
  }
  const columnFilterCount = Object.keys(scope.column_filters).length;
  return (
    <div className="plana batch-workspace" data-batch-workspace ref={pageRef}>
      <ErrorBox ref={pageErrorRef} error={pageError} />
      {actionError && actionError.code === 'snapshot_stale' && (
        <Button icon="refresh-cw" disabled={blocked} onClick={refreshFirstPage}>
          刷新批次列表
        </Button>
      )}
      {!dialog && opened !== null && previewError?.code === 'stale_write' && (
        <Button
          icon="refresh-cw"
          busy={detail.loading}
          disabled={blocked || detail.loading}
          onClick={refreshOpenedDetail}
        >
          刷新批次详情
        </Button>
      )}
      {notice && <SavedNotice notice={notice} onClose={() => setNotice(null)} />}
      {busy && <p role="status">正在核对批次资料…</p>}
      {opened ? (
        <BatchDetail
          loading={detail.loading}
          onRetry={detail.reload}
          error={pageReadError(detail.error, settlement.error)}
          result={detailResult}
          onBack={closeDetail}
          onEdit={() => openEditor(false)}
          onDelete={deletion}
          onPin={togglePin}
          disabled={blocked}
          onSchedule={() =>
            onNav('run', {
              scope: { source: 'production', batch_refs: [opened] },
              return_to: { view: 'batches', context: place },
            })
          }
          onMaterials={() => openDialog({ type: 'materials' })}
          onWithdraw={openWithdraw}
          onSplit={() => openDialog({ type: 'preview', kind: 'split', preview: null })}
          onUnsplit={() => preview('unsplit', {})}
          onOperation={(operationRef) => openDialog({ type: 'operation', operationRef })}
          onSync={() => previewSync(EMPTY_SYNC_DRAFT)}
          onOpenBatch={openBatch}
        />
      ) : (
        <>
          <div className="batch-list-controls">
            <form
              className="toolbar"
              onSubmit={(event) => {
                event.preventDefault();
                if (!blocked) filter({ query });
              }}
            >
              <h2 className="wb-page-title">批次列表</h2>
              <Search
                aria-label="搜索批次号、计划号、图号、零件名"
                placeholder="批次号、计划号、图号、零件名"
                value={query}
                disabled={blocked}
                onChange={(event) => setQuery(event.target.value)}
              />
              <Button type="submit" icon="search" disabled={blocked}>
                搜索
              </Button>
              <Button icon="filter" disabled={blocked} onClick={() => openDialog({ type: 'filters' })}>
                筛选
              </Button>
              <Button icon="x" disabled={command.busy || busy || !!dialog} onClick={clearFilters}>
                清除全部筛选
              </Button>
              <Button icon="refresh-cw" aria-label="刷新批次列表" disabled={blocked} onClick={refreshFirstPage} />
              <div className="batch-list-actions">
                <Button
                  transfer="import"
                  disabled={blocked || !data}
                  onClick={() => openDialog({ type: 'files', mode: 'import', scope })}
                >
                  批量导入
                </Button>
                <Button
                  transfer="export"
                  disabled={blocked || !data}
                  onClick={() => openDialog({ type: 'files', mode: 'export', scope })}
                >
                  批量导出
                </Button>
                <Button
                  icon="plus"
                  className="btn primary"
                  disabled={blocked || !data}
                  onClick={() => openEditor(true)}
                >
                  新增批次
                </Button>
              </div>
              {onNav && (
                <Button
                  icon={returnTarget ? 'arrow-left' : 'arrow-right'}
                  disabled={blocked}
                  onClick={() =>
                    returnTarget
                      ? onNav(returnTarget.view, returnTarget.context)
                      : onNav(
                          'run',
                          selected.length > 0 ? { scope: { source: 'production', batch_refs: selected } } : {},
                        )
                  }
                >
                  {!returnTarget ? '下一步 · 去排产' : returnTarget.view === 'dashboard' ? '返回值班台' : '返回排产'}
                </Button>
              )}
            </form>
            {(scope.status || scope.ready_status || columnFilterCount > 0 || scope.focus || scope.batch_ids) && (
              <div className="toolbar">
                {['status', 'ready_status'].map(
                  (key) =>
                    scope[key] && (
                      <Button
                        key={key}
                        icon="x"
                        data-wb-print-value
                        disabled={blocked}
                        onClick={() => filter({ [key]: undefined })}
                      >
                        {B.label(key, scope[key])}
                      </Button>
                    ),
                )}
                {columnFilterCount > 0 && <span>列筛选 {columnFilterCount} 项</span>}
                {(scope.focus || scope.batch_ids) && (
                  <span>
                    已定位{scope.focus === 'gaps' ? '工序缺项' : scope.focus === 'unready' ? '未齐套' : '指定批次'}
                  </span>
                )}
              </div>
            )}
          </div>
          <BatchTable
            rows={data ? data.entities : []}
            scope={scope}
            selected={selected}
            setSelected={select}
            onOpen={(ref) => {
              listOriginRef.current = ref;
              openBatch(ref);
            }}
            onDelete={deletion}
            onPin={togglePin}
            onSort={sortBy}
            onFilter={(field) => openDialog({ type: 'column', field, scope })}
            onClear={clearFilters}
            onRetry={() => {
              beginAction();
              rereadList();
            }}
            failed={!!list.error}
            error={pageReadError(list.error, settlement.error)}
            loading={list.loading}
            disabled={blocked || list.loading}
          />
          <Pager
            page={data ? data.page : { number: scope.page, size: scope.size }}
            sizes={Array.from(new Set([20, 50, 100, data ? data.page.size : scope.size])).sort((a, b) => a - b)}
            unit="个批次"
            label=""
            sizeLabel="每页条数"
            showPageJump
            disabled={blocked || !data}
            busy={list.loading}
            onSize={(size) => filter({ size })}
            onPage={(page) => {
              beginAction();
              if (page !== effectiveScope.page) unlockSidebar();
              setScope((current) => ({ ...current, page }));
            }}
          />
          <div className="toolbar batch-selection">
            <span>
              已选 {selected.length} 个批次
              {selected.some((ref) => !entityRefs || !entityRefs.has(ref)) ? ' · 含其他页已选' : ''}
            </span>
            <Button onClick={selectFiltered} disabled={blocked || !data}>
              全选当前筛选
            </Button>
            <Button icon="x" disabled={blocked || !selected.length} onClick={() => select([])}>
              清除选择
            </Button>
            <div className="batch-list-actions">
              <Button
                icon="square-pen"
                disabled={blocked || !selected.length}
                onClick={() => openDialog({ type: 'bulk' })}
              >
                批量修改
              </Button>
              <Button
                icon="copy"
                disabled={blocked || !selected.length}
                onClick={() => preview('bulk', { action: 'copy', refs: selected, patch: {} })}
              >
                复制所选
              </Button>
              <Button
                icon="list-checks"
                disabled={blocked || !selected.length}
                onClick={() => preview('bulk', { action: 'generate_operations', refs: selected, patch: {} })}
              >
                批量生成工序
              </Button>
              <Button
                icon="trash-2"
                className="btn danger"
                disabled={blocked || !selected.length}
                onClick={() => preview('bulk', { action: 'delete', refs: selected, patch: {} })}
              >
                删除所选
              </Button>
            </div>
          </div>
        </>
      )}
      {dialog && dialog.type === 'base' && (
        <BatchForms.BaseEditor
          creating={dialog.creating}
          partRef={dialog.partRef}
          detailResult={dialog.creating ? null : detailResult}
          detailLoadFailed={dialog.creating ? false : detailLoadFailed}
          onDetailRefreshed={publishDetail}
          onReadFailure={onBatchDetailFailure}
          subjectRetired={batch.retired}
          command={command}
          onClose={close}
          settlement={settlement}
        />
      )}
      {dialog && dialog.type === 'operation' && (
        <BatchOperationEditor
          operationRef={dialog.operationRef}
          detailResult={detailResult}
          detailLoadFailed={detailLoadFailed}
          onDetailRefreshed={publishDetail}
          onReadFailure={onBatchDetailFailure}
          subjectRetired={batch.retired}
          command={command}
          onClose={close}
          settlement={settlement}
        />
      )}
      {dialog && dialog.type === 'materials' && (
        <BatchMaterialEditor
          detailResult={detailResult}
          detailLoadFailed={detailLoadFailed}
          onDetailRefreshed={publishDetail}
          onReadFailure={onBatchDetailFailure}
          subjectRetired={batch.retired}
          command={command}
          onClose={close}
          settlement={settlement}
        />
      )}
      {dialog && dialog.type === 'preview' && (
        <BatchForms.Preview
          action={dialog.kind + '_confirm'}
          preview={dialog.preview}
          session={previewSession}
          drafted={bulkDrafted}
          syncDraft={syncDraft}
          submittedSync={submittedSync}
          subjectRetired={batch.retired}
          detailRefreshing={detail.loading}
          refreshError={previewRefreshError}
          command={command}
          onRepreview={(input) => repreviewDialog(dialog.kind, input)}
          onRefreshAndRepreview={DETAIL_PREVIEWS.includes(dialog.kind) ? refreshAndRepreview : null}
          onEdit={editSplit}
          onClose={close}
          settlement={settlement}
        />
      )}
      {dialog && dialog.type === 'withdraw' && (
        <BatchWithdrawDialog
          detailResult={detailResult}
          onDetailRefreshed={publishDetail}
          onReadFailure={onBatchDetailFailure}
          subjectRetired={batch.retired}
          command={command}
          onClose={close}
          settlement={settlement}
        />
      )}
      {dialog && dialog.type === 'files' && (
        <BatchFiles
          mode={dialog.mode}
          scope={dialog.scope}
          selected={selected}
          command={command}
          onClose={(done) => {
            finishClose();
            if (done) setNotice(done);
          }}
          onCommitted={filesCommitted}
        />
      )}
      {dialog && dialog.type === 'column' && (
        <BatchTable.ColumnFilter
          scope={dialog.scope}
          field={dialog.field}
          onClose={close}
          onApply={(values) => {
            const filters = { ...scope.column_filters };
            if (values === undefined) delete filters[dialog.field];
            else filters[dialog.field] = values;
            filter({ column_filters: filters });
            close();
          }}
        />
      )}
      {dialog && dialog.type === 'filters' && (
        <Modal title="筛选批次" icon="filter" onClose={close} footer={<Button onClick={close}>完成</Button>}>
          <div className="modal-b form batch-fields batch-filters">
            {[
              ['status', '状态', B.statuses],
              ['ready_status', '齐套状态', B.ready],
            ].map(([key, label, options]) => (
              <Field label={label} key={key}>
                <select
                  value={scope[key] == null ? '' : scope[key]}
                  onChange={(event) => filter({ [key]: event.target.value === '' ? undefined : event.target.value })}
                >
                  <option value="">全部</option>
                  {options.map(([key, label]) => (
                    <option key={key} value={key}>
                      {label}
                    </option>
                  ))}
                </select>
              </Field>
            ))}
          </div>
        </Modal>
      )}
      {dialog && dialog.type === 'bulk' && (
        <Modal
          title="批量修改批次"
          icon="square-pen"
          guardOwner={bulkGuard}
          locked={busy}
          onClose={close}
          footer={
            <>
              <Button onClick={closeBulk} disabled={busy}>
                取消
              </Button>
              <Button
                icon="check"
                disabled={busy}
                onClick={() => {
                  preview('bulk', {
                    action: 'update',
                    refs: selected,
                    patch: Object.fromEntries(Object.entries(bulk).filter(([, value]) => value !== '')),
                  });
                }}
              >
                预览变更
              </Button>
            </>
          }
        >
          <div className="modal-b form batch-fields" ref={bulkFormRef}>
            <Field label="批量优先级">
              <select
                value={bulk.priority}
                disabled={busy}
                onChange={(event) => {
                  editBulk('priority', event.target.value);
                }}
              >
                <option value="">不修改</option>
                {B.priority.map(([key, label]) => (
                  <option key={key} value={key}>
                    {label}
                  </option>
                ))}
              </select>
            </Field>
            <Field label="批量交期" path="due_date" error={previewError}>
              <input
                type="date"
                value={bulk.due_date}
                disabled={busy}
                onChange={(event) => {
                  editBulk('due_date', event.target.value);
                }}
              />
            </Field>
            <Field label="批量备注">
              <input
                value={bulk.remark}
                disabled={busy}
                onChange={(event) => {
                  editBulk('remark', event.target.value);
                }}
              />
            </Field>
            <ErrorBox ref={bulkErrorRef} error={previewError} excludePaths={['due_date']} />
          </div>
        </Modal>
      )}
    </div>
  );
}

export { BatchWorkspace };
export default BatchWorkspace;
