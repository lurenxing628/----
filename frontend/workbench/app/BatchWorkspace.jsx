import React from './shared/runtime/react.js';
import B from './BatchContract.js';
import S from './shared/session/command-session.js';
import APSBatchAPI from './BatchAPI.js';
import { useQuery, useSnapshotTicket } from './shared/session/query.js';
import { useWriteBasis } from './shared/session/write-basis.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import { useWriteSettlement } from './shared/session/write-settlement.js';
import { isEntityNotFound, useSubjectLifecycle } from './shared/session/subject-lifecycle.js';
import { Button, Modal, ErrorBox, Icon, Pager, Field, useFormErrorReveal } from './ResourceControls.jsx';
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
// 详情上的预检动作：用打开批次的详情票、带上打开的批次；其余（批量修改、复制、删除与批量生成工序）用列表票。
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
    scope.query.length > 200 ||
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
    (!object(view) ||
      Object.keys(view).some((key) => !['scope', 'selected_refs', 'entity_ref', 'sort_state'].includes(key)))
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
  const sort = view && view.sort_state !== undefined ? view.sort_state : null;
  if (
    sort !== null &&
    (!object(sort) ||
      Object.keys(sort).some((key) => !['key', 'direction'].includes(key)) ||
      sort.key !== scope.sort ||
      sort.direction !== scope.direction)
  )
    throw failure('批次排序状态与范围不一致。');
  return {
    scope,
    selected,
    opened,
    returnTarget: context.return_to === undefined ? null : context.return_to,
    createPart: context.create_part_ref === undefined ? null : context.create_part_ref,
  };
}
const noticeApplies = (notice, opened) => !opened || !notice.batchRef || notice.batchRef === opened;
function BatchWorkspace({ initialContext, onNav }) {
  const [initial] = React.useState(() => {
    try {
      return readContext(initialContext);
    } catch (error) {
      return { ...readContext({}), error };
    }
  });
  const command = S.useCommand(APSBatchAPI);
  const { consumeEntry, unlockSidebar } = WorkbenchPageContext.usePageLocate();
  const [scope, setScope] = React.useState(initial.scope);
  const [query, setQuery] = React.useState(initial.scope.query),
    [selected, setSelected] = React.useState(initial.selected);
  const [opened, setOpened] = React.useState(initial.opened);
  // 打开批次的主体生命周期，何时退役见 retireOpened。
  const batch = useSubjectLifecycle(opened);
  const [dialog, setDialog] = React.useState(null),
    [error, setError] = React.useState(null);
  const bulkGuardId = React.useId();
  // 批量修改、删除、复制、生成工序与工序更新、拆批、撤销拆批的预检都由这里发布，确认窗只展示这一份并按 confirmable 决定能否确认；
  // 确认被明确拒绝时预检会话按票撤下它，窗内不再自存一份资格。窗内能重新预检的只有工序更新（改选择）和拆批（改数量），也经这里发布。
  // 整批不能提交（can_confirm 为假）的预检后端不签写票，write_context 为 null。
  const previewSession = usePublishedPreview({
    intent: command,
    guardOwner: bulkGuardId,
    getSubject: () => opened,
    tokenOf: (value) => (value.can_confirm ? value.write_context.write_token : null),
  });
  const [selecting, setSelecting] = React.useState(false),
    [pinning, setPinning] = React.useState(false);
  const pinKey = S.useIntentKey('batch-pin'),
    pinRunning = React.useRef(false);
  const pendingPin = pinKey.unconfirmed ? pinKey.frozen() : null;
  const pendingPinExpired = pinKey.replayExpired();
  const busy = previewSession.loading || selecting || pinning;
  WorkbenchGuards.useDirtyGuard({
    dirty: pinning || pinKey.unconfirmed,
    message: pendingPinExpired
      ? '上次批次钉死操作尚未确认且已超过 24 小时，离开前请先刷新核对或放弃本次未确认操作。'
      : '上次批次钉死操作尚未收到结果，离开前请先点「重试并核对结果」或放弃本次重试。',
  });
  const [bulk, setBulk] = React.useState(emptyBulk);
  const pageRef = React.useRef(null),
    pageErrorRef = React.useRef(null),
    bulkFormRef = React.useRef(null),
    bulkErrorRef = React.useRef(null);
  useFormErrorReveal({
    error,
    scopeRef: bulkFormRef,
    feedbackRef: bulkErrorRef,
    active: Boolean(dialog && dialog.type === 'bulk'),
  });
  useFormErrorReveal({
    error,
    scopeRef: pageRef,
    feedbackRef: pageErrorRef,
    active: !dialog,
  });
  // 工序更新草稿（syncDraft）与最近一次已提交并收到响应的输入（submittedSync）统一由宿主持有：
  // 仅在当前预检请求的 onCommit 发布回包并剪枝失效键，未剪枝时保留原引用以保证 syncDraft === submittedSync。
  const [syncDraft, setSyncDraft] = React.useState(EMPTY_SYNC_DRAFT);
  const [submittedSync, setSubmittedSync] = React.useState(EMPTY_SYNC_DRAFT);
  // notice 是关窗或钉死后显示的保存提示，绑定主体范围（单批次绑 batchRef，列表级绑 null）。
  const [notice, setNotice] = React.useState(null);
  React.useEffect(() => {
    setNotice((current) => (current && !noticeApplies(current, opened) ? null : current));
  }, [opened]);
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
  const list = useQuery((signal) => APSBatchAPI.listPage(scope, signal), [scope], { enabled: !initial.error });
  // 打开的批次由这里按 batchRef 读取：详情页和各编辑弹窗都从同一份写入依据取资料，弹窗里刷新成功就把整份批次详情发布回来。
  const detail = useQuery((signal) => APSBatchAPI.detail(opened, signal), [opened], { enabled: opened !== null });
  // 新增依据归列表读取，批次详情归详情读取；两个持有者共用本会话的拒绝登记表。
  const createBasis = useWriteBasis(command.ledger, list.result),
    detailBasis = useWriteBasis(command.ledger, detail.result);
  // 打开批次读到 404 的唯一退役收口：锁住该批新写并移出勾选；
  // 非保存收尾期间丢掉旧快照重读当前页；没有弹窗时立即退出详情并说明原因，有弹窗时留给关窗（close）退出。
  function retireOpened(problem) {
    live.current.retire();
    setSelected((current) => current.filter((ref) => ref !== live.current.opened));
    if (!savedTarget.current) rereadList();
    if (!live.current.dialog) {
      setOpened(null);
      setError(problem);
    }
  }
  // 重读打开批次的详情失败都交到这里（弹窗里刷新、详情上的预检前续详情票）：404 退役批次，其余失败记在详情写入依据上（编辑器据此锁住保存、提示再刷新）。
  function onBatchDetailFailure(problem) {
    if (isEntityNotFound(problem)) retireOpened(problem);
    else detailBasis.fail();
  }
  React.useLayoutEffect(() => {
    if (isEntityNotFound(detail.error)) retireOpened(detail.error);
  }, [detail.error]);
  const data = list.result && list.result.data,
    snapshot = list.result && list.result.meta.snapshot_ref;
  // 预检要交的读快照票由这里按动作持有，子组件不交票：批量修改、复制、删除（含详情页发起的删除）、批量生成工序与批次文件用列表票，
  // 工序更新、拆批与撤销拆批用打开批次的详情票。两张票各自只接收本范围的新读取，过期后各按本范围续票（refreshList / refreshDetail）。
  // 分页、全选与列筛选仍用列表当前读到的 snapshot。
  const listTicket = useSnapshotTicket(snapshot, refreshList);
  const detailTicket = useSnapshotTicket(detailBasis.current && detailBasis.current.meta.snapshot_ref, refreshDetail);
  // 确认被明确判过期，说明签出这份确认票所依据的读快照也过期了：给实际打开的确认窗签票所用的那张票记待续，
  // 下一次预检（含关窗重开批次文件后的首次上传）先续票、只发一次。
  React.useEffect(() => {
    if (!command.stale || !dialog) return;
    if (dialog.type === 'preview') dialog.ticket.markStale();
    else if (dialog.type === 'files') listTicket.markStale();
  }, [command.stale, dialog, listTicket]);
  const effectiveScope = data ? { ...scope, page: data.page.number } : scope;
  const entityRefs = React.useMemo(() => (data ? new Set(data.entities.map((row) => row.ref)) : null), [data]);
  const blocked = !!initial.error || command.busy || busy || pinKey.unconfirmed || !!dialog;
  const rememberedScope = memoryScope(effectiveScope);
  // 本页可恢复的位置：页面记忆和详情「去排产」带去的返回信封是同一份。
  const place = {
    read_view: { scope: rememberedScope, selected_refs: selected, entity_ref: opened },
    ...(initial.returnTarget ? { return_to: initial.returnTarget } : {}),
  };
  WorkbenchPageContext.useSnapshot(
    place,
    !!data &&
      command.phase === 'idle' &&
      !busy &&
      !pinKey.unconfirmed &&
      !dialog &&
      (!opened || entityRefs.has(opened)),
  );
  // 侧栏记住批次页自己的浏览位置（read_view：范围、翻页、勾选、打开的批次与排序）：用户主动改这些时解除当前条目的侧栏锁；
  // 保存后回到第 1 页、退役批次、钉死后的重读与读取失败后的重试都不是用户改浏览位置，不解除。
  // 筛选、排序、每页条数都回到第 1 页：合并后的浏览位置与记住的位置逐项相同（同词重搜、已清空时再清空）就不是改了位置，不解锁。
  function filter(patch) {
    if (!WorkbenchNavigation.same(memoryScope({ ...scope, ...patch, page: 1 }), rememberedScope)) unlockSidebar();
    setScope((current) => ({ ...current, ...patch, page: 1, snapshot_ref: undefined }));
  }
  // 丢掉旧读快照、按原范围原页码重读当前页，不动浏览位置。
  function rereadList() {
    setScope((current) => ({ ...current, snapshot_ref: undefined }));
  }
  // 「刷新批次列表」回到第 1 页、换新读快照：原先不在第 1 页才改了记住的位置，才解锁；已在第 1 页时原地刷新保锁。
  function refreshFirstPage() {
    if (effectiveScope.page !== 1) unlockSidebar();
    setScope((current) => ({ ...current, page: 1, snapshot_ref: undefined }));
  }
  function select(refs) {
    unlockSidebar();
    setSelected(refs);
  }
  function openBatch(ref) {
    unlockSidebar();
    setOpened(ref);
  }
  function clearFilters() {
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
    setError(null);
    if (live.current.retired) setOpened(null);
    if (pending && !pending.listRequested) setScope((current) => ({ ...current, page: 1, snapshot_ref: undefined }));
  }
  function finish() {
    if (!command.reset()) return;
    finishClose();
  }
  // 手动关窗：重读进行中不许关；保存已确收、但重读失败或待刷新时关窗，补交这张回执的保存提示（每张回执只交一次）。
  function close() {
    if (command.busy) return;
    if (!settlement.dismiss(() => setNotice(savedNoticeOf(savedTarget.current)))) return;
    finish();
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
    setScope((current) => ({ ...current, page: 1, snapshot_ref: undefined }));
  }
  // 保存提示挂在收尾目标上：目标批次已退役就不再指向它。
  function savedNoticeOf(target) {
    const noticeBatchRef = target.ref !== null && live.current.retired ? null : target.noticeBatchRef;
    return { ...savedNotice(target.intent.kind, target.intent.action, target.receipt), batchRef: noticeBatchRef };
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
    const noticeBatchRef =
      nextOpened !== null ? nextOpened : command.intent.action === 'create' ? receipt.data.entity_ref : null;
    if (nextOpened !== opened) setOpened(nextOpened);
    return { ref: nextOpened, noticeBatchRef, listRequested: false, intent: command.intent, receipt };
  }
  // 保存窗确收后的写后读结算（批次文件窗不经这里）：目标未退役时先读目标详情（主查询 404 由 useLayoutEffect 统一走 retireOpened，
  // 这里只放行继续刷列表，其余失败留窗等「刷新保存结果」），再发无旧票的第 1 页列表查询；都读到后关窗并显示保存提示。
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
    const nextScope = { ...live.current.scope, page: 1, snapshot_ref: undefined };
    setScope(nextScope);
    target.listRequested = true;
    try {
      await list.reloadAndWait((signal) => APSBatchAPI.listPage(nextScope, signal));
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
        setNotice(savedNoticeOf(target));
        finish();
      },
    },
  );
  // 列表票续票：按当前列表的筛选、排序与每页条数另读第 1 页（列表签票范围不含页码），不翻动用户正在看的那一页。
  async function refreshList(signal) {
    return (await APSBatchAPI.list({ ...scope, page: 1, snapshot_ref: undefined }, signal)).meta.snapshot_ref;
  }
  // 详情票续票：重读打开的批次，整份详情发布给详情写入依据（详情页与各编辑窗随之换新，按钮按新的能力判断），再用它的读快照预检。
  // 读取失败交给 onBatchDetailFailure；读取被取消不算失败。
  async function refreshDetail(signal) {
    try {
      const fresh = await APSBatchAPI.detail(opened, signal);
      detailBasis.publish(fresh);
      return fresh.meta.snapshot_ref;
    } catch (problem) {
      if (problem.name !== 'AbortError') onBatchDetailFailure(problem);
      throw problem;
    }
  }
  // 弹窗都经 close 复位命令后才关闭，没有弹窗时命令必为空闲，开窗与预检开始都不再清命令；确认窗记下签票所用的那张读票，确认被判过期时给它记待续。
  // 确认窗记下预检动作（kind），按对应的确认动作展示正文；窗内重新预检成功就换上新的一份。
  function startPreview(action, input, onCommit) {
    setError(null);
    const detailAction = DETAIL_PREVIEWS.includes(action),
      ticket = detailAction ? detailTicket : listTicket;
    return previewSession.run(
      async (signal, { isCurrent }) => {
        const raw = await ticket.withFresh(
          (snap) => APSBatchAPI.preview(action, detailAction ? opened : null, input, scope, snap, signal),
          { isAlive: isCurrent, signal },
        );
        return raw ? raw.data : undefined;
      },
      { onCommit: (value) => onCommit(value, ticket), onError: setError },
    );
  }
  function preview(action, input) {
    if (command.busy || busy) return;
    return startPreview(action, input, (value, ticket) =>
      setDialog({ type: 'preview', kind: action, preview: value, ticket }),
    );
  }
  function previewSplit(text) {
    if (command.busy || busy) return;
    const read = readSplitQuantity(text);
    if (read.invalid !== null) {
      setError(read.invalid);
      return;
    }
    return startPreview('split', { quantity: read.quantity }, (value, ticket) =>
      setDialog({ type: 'preview', kind: 'split', preview: value, ticket }),
    );
  }
  // 撤出窗按打开批次的详情写票提交。这张票已被判过期（或详情读取失败）时，先走详情票的同一条重读（refreshDetail：重读并把整份详情
  // 发布给详情写入依据）再开窗，窗里就是新版本与新的撤出资格；票还能用就直接开窗。重读以 null 交接，不算发布预检。
  function openWithdraw() {
    if (command.busy || busy) return;
    setError(null);
    if (detailBasis.usable(detailBasis.current.data.write_context.write_token)) {
      setDialog({ type: 'withdraw' });
      return;
    }
    return previewSession.run(
      async (signal) => {
        await refreshDetail(signal);
        return null;
      },
      { onCommit: () => setDialog({ type: 'withdraw' }), onError: setError },
    );
  }
  // 拆批窗先填数量再预检；改了数量就撤下旧预检和上一笔确认的拒绝，窗留着等重新预检。
  function editSplit() {
    previewSession.clear();
    command.clearRejection({ includeStale: true });
    setError(null);
    setDialog((current) => ({ ...current, preview: null }));
  }
  // 工序更新首次打开、改选或同窗重新预检共用同一入口：先一次过忙态守卫，更新草稿并在同窗重检时立即撤下旧写票资格与上一笔确认拒绝，
  // 仅在当前请求 onCommit 发布新预检并剪枝失效键（未删键原引用返回使 syncDraft === submittedSync）。
  function previewSync(draft) {
    if (command.busy || busy) return;
    setSyncDraft(draft);
    if (dialog !== null && dialog.type === 'preview' && dialog.kind === 'sync') {
      previewSession.withdraw(() => true);
      command.clearRejection({ includeStale: true });
    }
    return startPreview('sync', draft, (value, ticket) => {
      const nextDraft = pruneSyncDraft(draft, value);
      setSubmittedSync(draft);
      setSyncDraft(nextDraft);
      setDialog({ type: 'preview', kind: 'sync', preview: value, ticket });
    });
  }
  async function selectFiltered() {
    if (blocked || !snapshot) return;
    setSelecting(true);
    setError(null);
    try {
      const refs = (await APSBatchAPI.selection({ ...scope, snapshot_ref: snapshot })).data.refs;
      select((current) => Array.from(new Set(current.concat(refs))));
    } catch (error) {
      setError(error);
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
  const openEditor = (creating, partRef) => setDialog({ type: 'base', creating, partRef });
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
  async function executePin(entry) {
    if (pinRunning.current) return;
    pinRunning.current = true;
    setPinning(true);
    setError(null);
    const { ref, pinned } = entry.payload;
    try {
      await APSBatchAPI.pin(ref, pinned, entry.requestKey);
      pinKey.settle(null);
    } catch (problem) {
      pinKey.settle(problem);
      pinRunning.current = false;
      if (mounted.current) {
        if (live.current.opened === ref && isEntityNotFound(problem)) retireOpened(problem);
        else setError(problem);
        setPinning(false);
      }
      return;
    }
    if (!mounted.current) {
      pinRunning.current = false;
      return;
    }
    const savedMessage =
      entry.meta.code + (pinned ? ' 已钉死，下次排产将保持原安排。' : ' 已解除钉死，下次排产可重新安排。');
    try {
      const nextScope = { ...live.current.scope, snapshot_ref: undefined };
      setScope(nextScope);
      await Promise.all([
        list.reloadAndWait((signal) => APSBatchAPI.listPage(nextScope, signal)),
        ...(live.current.opened !== null ? [detail.reloadAndWait()] : []),
      ]);
      if (mounted.current) setNotice({ batchRef: ref, message: savedMessage, issues: [] });
    } catch (problem) {
      if (mounted.current) {
        setNotice({ batchRef: ref, message: savedMessage + '页面刷新失败，请点击刷新。', issues: [] });
        setError(problem);
      }
    } finally {
      pinRunning.current = false;
      if (mounted.current) setPinning(false);
    }
  }
  async function togglePin(target) {
    if (blocked || pinRunning.current || !target) return;
    const nextPinned = !target.pinned;
    const entry = pinKey.acquire(
      null,
      { ref: target.ref, pinned: nextPinned },
      { code: target.business_code, pinned: nextPinned },
    );
    await executePin(entry);
  }
  async function replayPin() {
    if (pinRunning.current || pinning || !pinKey.isUnconfirmed()) return;
    await pinKey.runReplay(executePin, (problem) => setError(problem));
  }
  function abandonPin() {
    if (pinRunning.current || pinning) return;
    pinKey.abandon();
    setError(null);
    rereadList();
    if (live.current.opened !== null) detail.reload();
  }
  const visibleNotice = notice && noticeApplies(notice, opened) ? notice : null;
  const columnFilterCount = Object.keys(scope.column_filters).length;
  return (
    <div className="plana batch-workspace" data-batch-workspace ref={pageRef}>
      <ErrorBox ref={pageErrorRef} error={initial.error || error} />
      {pendingPin && !pinning && (
        <div className="field-note" role="status" data-batch-pin-pending>
          <span>
            {pendingPinExpired
              ? '上次「' +
                pendingPin.meta.code +
                ' ' +
                (pendingPin.meta.pinned ? '钉死' : '解除钉死') +
                '」已超过 24 小时，不能直接重发，请先刷新页面核对最新结果或放弃本次未确认操作。'
              : '上次「' +
                pendingPin.meta.code +
                ' ' +
                (pendingPin.meta.pinned ? '钉死' : '解除钉死') +
                '」操作尚未收到结果，请点「重试并核对结果」（不会重复执行）。'}
          </span>
          {pendingPinExpired ? (
            <Button
              icon="refresh-cw"
              className="btn primary"
              data-batch-pin-refresh
              onClick={() => {
                rereadList();
                if (live.current.opened !== null) detail.reload();
              }}
            >
              刷新核对最新结果
            </Button>
          ) : (
            <Button icon="refresh-cw" className="btn primary" data-batch-pin-replay onClick={replayPin}>
              重试并核对结果
            </Button>
          )}
          <Button icon="x" data-batch-pin-abandon onClick={abandonPin}>
            {pendingPinExpired ? '放弃本次未确认操作' : '放弃本次重试'}
          </Button>
        </div>
      )}
      {visibleNotice && <SavedNotice notice={visibleNotice} onClose={() => setNotice(null)} />}
      {busy && <p role="status">正在核对批次资料…</p>}
      {opened ? (
        <BatchDetail
          read={detail}
          result={detailBasis.current}
          onBack={() => openBatch(null)}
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
          onMaterials={() => setDialog({ type: 'materials' })}
          onWithdraw={openWithdraw}
          onSplit={() => setDialog({ type: 'preview', kind: 'split', preview: null, ticket: detailTicket })}
          onUnsplit={() => preview('unsplit', {})}
          onOperation={(operationRef) => setDialog({ type: 'operation', operationRef })}
          onSync={() => previewSync(EMPTY_SYNC_DRAFT)}
          onOpenBatch={openBatch}
        />
      ) : (
        <>
          <div
            className="batch-list-controls"
            data-filtered={
              Boolean(scope.status || scope.ready_status || columnFilterCount || scope.focus || scope.batch_ids) ||
              undefined
            }
          >
            <form
              className="toolbar"
              onSubmit={(event) => {
                event.preventDefault();
                if (!blocked) filter({ query });
              }}
            >
              <h2 className="wb-page-title">批次列表</h2>
              <label className="search">
                <Icon name="search" />
                <input
                  type="search"
                  aria-label="搜索批次号、计划号、图号、零件名"
                  placeholder="搜索批次号、计划号、图号、零件名…"
                  value={query}
                  disabled={blocked}
                  onChange={(event) => setQuery(event.target.value)}
                />
              </label>
              <Button type="submit" icon="search" disabled={blocked}>
                搜索
              </Button>
              <Button icon="filter" disabled={blocked} onClick={() => setDialog({ type: 'filters' })}>
                筛选
              </Button>
              <Button icon="refresh-cw" aria-label="刷新批次列表" disabled={blocked} onClick={refreshFirstPage} />
              <span className="tb-spacer" />
              <div className="batch-list-actions">
                <Button
                  transfer="import"
                  disabled={blocked || !snapshot}
                  onClick={() => setDialog({ type: 'files', mode: 'import', scope })}
                >
                  批量导入
                </Button>
                <Button
                  transfer="export"
                  disabled={blocked || !snapshot}
                  onClick={() => setDialog({ type: 'files', mode: 'export', scope })}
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
            </form>
            <div className="toolbar">
              {[
                ['status', B.statuses],
                ['ready_status', B.ready],
              ].map(
                ([key]) =>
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
              <Button icon="x" disabled={blocked} onClick={clearFilters}>
                清除全部筛选
              </Button>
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
            </div>
          </div>
          <BatchTable
            rows={data ? data.entities : []}
            scope={scope}
            selected={selected}
            setSelected={select}
            onOpen={openBatch}
            onDelete={deletion}
            onPin={togglePin}
            onSort={sortBy}
            onFilter={(field) => setDialog({ type: 'column', field, scope: { ...scope, snapshot_ref: snapshot } })}
            onClear={clearFilters}
            onRetry={rereadList}
            error={list.error}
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
              if (page !== effectiveScope.page) unlockSidebar();
              setScope((current) => ({ ...current, page, snapshot_ref: snapshot }));
            }}
          />
          <div className="toolbar batch-selection">
            <span>
              已选 {selected.length} 个批次
              {selected.some((ref) => !entityRefs || !entityRefs.has(ref)) ? ' · 含其他页已选' : ''}
            </span>
            <Button onClick={selectFiltered} disabled={blocked || !snapshot}>
              全选当前筛选
            </Button>
            <Button icon="x" disabled={blocked || !selected.length} onClick={() => select([])}>
              清除选择
            </Button>
            <div className="batch-list-actions">
              <Button
                icon="square-pen"
                disabled={blocked || !selected.length}
                onClick={() => setDialog({ type: 'bulk' })}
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
          basis={dialog.creating ? createBasis : detailBasis}
          onReadFailure={dialog.creating ? createBasis.fail : onBatchDetailFailure}
          subjectRetired={batch.retired}
          command={command}
          onClose={close}
          settlement={settlement}
        />
      )}
      {dialog && dialog.type === 'operation' && (
        <BatchOperationEditor
          operationRef={dialog.operationRef}
          basis={detailBasis}
          onReadFailure={onBatchDetailFailure}
          subjectRetired={batch.retired}
          command={command}
          onClose={close}
          settlement={settlement}
        />
      )}
      {dialog && dialog.type === 'materials' && (
        <BatchMaterialEditor
          basis={detailBasis}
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
          confirmable={previewSession.value !== null && previewSession.value === dialog.preview}
          loading={previewSession.loading}
          error={error}
          drafted={bulkDrafted}
          syncDraft={syncDraft}
          submittedSync={submittedSync}
          subjectRetired={batch.retired}
          command={command}
          onRepreview={(input) => (dialog.kind === 'sync' ? previewSync(input) : previewSplit(input))}
          onEdit={editSplit}
          onClose={close}
          settlement={settlement}
        />
      )}
      {dialog && dialog.type === 'withdraw' && (
        <BatchWithdrawDialog
          basis={detailBasis}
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
          ticket={listTicket}
          command={command}
          onClose={(done) => {
            finishClose();
            if (done) setNotice({ ...done, batchRef: null });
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
                  const badInput = findBadNativeInputs(bulkFormRef.current);
                  if (badInput) {
                    setError(badInput);
                    return;
                  }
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
                  setBulk({ ...bulk, priority: event.target.value });
                  setError(null);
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
            <Field label="批量交期" path="due_date" error={error}>
              <input
                type="date"
                value={bulk.due_date}
                disabled={busy}
                onChange={(event) => {
                  setBulk({ ...bulk, due_date: event.target.value });
                  setError(null);
                }}
              />
            </Field>
            <Field label="批量备注">
              <input
                value={bulk.remark}
                disabled={busy}
                onChange={(event) => {
                  setBulk({ ...bulk, remark: event.target.value });
                  setError(null);
                }}
              />
            </Field>
            <ErrorBox ref={bulkErrorRef} error={error} excludePaths={['due_date']} />
          </div>
        </Modal>
      )}
    </div>
  );
}

export { BatchWorkspace };
export default BatchWorkspace;
