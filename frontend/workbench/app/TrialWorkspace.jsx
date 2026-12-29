import DecisionHistoryAPI from './DecisionHistoryAPI.js';
import GanttPresentationUI from './GanttPresentationUI.jsx';
import { useFormErrorReveal } from './ResourceControls.jsx';
import { failure } from './shared/contract/kit.js';
import React from './shared/runtime/react.js';
import { useGuardedRun } from './shared/session/preview-session.js';
import { useQuery } from './shared/session/query.js';
import { useDetailStack } from './shared/ui/detail-stack.js';
import { watchUserInterrupt } from './shared/ui/user-interrupt.js';
import A from './TrialAPI.js';
import TrialCatalog from './TrialCatalog.jsx';
import C from './TrialContract.js';
import U from './TrialControls.jsx';
import TrialDetails from './TrialDetails.jsx';
import TrialEditSession from './TrialEditSession.js';
import TrialGantt from './TrialGantt.jsx';
import TrialResults from './TrialResults.jsx';
import S from './TrialSession.js';
import TrialViewState from './TrialViewState.js';
import WorkbenchCaption from './WorkbenchCaption.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';

// 保存/放弃窗只从编辑中的草稿进入：保存方案按 (expected_draft_revision, expected_plan_version) 提交并生成独立方案，草稿照旧可继续调整；
// 放弃草稿不可撤回，界面保留显式确认勾选，并按 expected_draft_revision 提交。
function Finish({ data, kind, commands, modalGuardOwner, read, editSession, onClose, onRecheck }) {
  const save = kind === 'save';
  const initialName = save ? data.name : '';
  const [name, setName] = React.useState(initialName),
    [confirm, setConfirm] = React.useState(false);
  const bodyRef = React.useRef(null),
    feedbackRef = React.useRef(null);
  const activeIntent = commands.activeIntent || null;
  const ownAction = Boolean(activeIntent && activeIntent.action === kind && activeIntent.draft_ref === data.draft_ref);
  const ownError = ownAction ? commands.error : null;
  useFormErrorReveal({ error: ownError, scopeRef: bodyRef, feedbackRef });
  const editLocked = commands.busy;
  const capable = data.capabilities['trial.' + kind] === true;
  // 窗开着时刷新读回已关闭的草稿（另一页已放弃）：确认按钮只说后端给的关闭原因，正文撤下保存或放弃的操作承诺。
  const closedReason = !capable ? data.blocked_reasons.map((row) => row.message).join(' ') : '';
  React.useEffect(() => {
    setConfirm(false);
  }, [data]);
  const hasIssues = data.validation.constraints_status === 'blocked';
  const hasUnplanned = data.unplanned_operations.length > 0;
  const hasUnsavedEdit = !save && editSession.localDirty;
  const hasEditConflicts = hasUnsavedEdit && editSession.session.pendingConflicts.length > 0;
  const keptNote =
    save && (hasIssues || hasUnplanned)
      ? '保存后' +
        (hasIssues && hasUnplanned ? '当前约束问题和未安排工序' : hasIssues ? '当前约束问题' : '未安排工序') +
        '一并保留在方案里。'
      : '';
  // 弹窗自身守卫与工序编辑会话独立：放弃弹窗里点「取消」仅关闭弹窗，不误触本地未保存工序编辑的离开确认。
  WorkbenchGuards.useDirtyGuard({
    owner: modalGuardOwner,
    dirty: (capable && save && name !== initialName) || (ownAction && commands.busy),
    message: save ? '试调方案名称还没提交。' : '放弃草稿还在提交，请稍候。',
  });
  async function close(detail) {
    if (commands.busy) return;
    if (
      !(detail && detail.guardConfirmed === true && detail.guardOwner === modalGuardOwner) &&
      !(await WorkbenchGuards.confirmLeave({ owner: modalGuardOwner }))
    )
      return;
    if (ownAction) commands.clearRejection();
    onClose();
  }
  async function recheck() {
    if (commands.busy || commands.refreshing) return;
    if (await onRecheck()) setConfirm(false);
  }
  const confirmDisabled = (save ? !name.trim() : !confirm) || commands.blocked || !capable;
  function submit() {
    if (confirmDisabled) return;
    return commands.execute({
      action: kind,
      draft_ref: data.draft_ref,
      input: save
        ? {
            name,
            expected_draft_revision: data.revision,
            expected_plan_version: data.baseline_freshness.current_official.version,
          }
        : { expected_draft_revision: data.revision },
    });
  }
  return (
    <U.Modal
      title={save ? '保存试调方案' : '确认放弃草稿'}
      icon={save ? 'save' : 'trash-2'}
      locked={commands.busy}
      guardOwner={modalGuardOwner}
      onClose={close}
      footer={
        <>
          <U.Button disabled={commands.busy} onClick={close}>
            取消
          </U.Button>
          <U.Button icon="refresh-cw" disabled={commands.busy || Boolean(commands.refreshing)} onClick={recheck}>
            刷新草稿
          </U.Button>
          <U.Button
            className={save ? 'btn primary' : 'btn danger'}
            icon={save ? 'save' : 'trash-2'}
            busy={ownAction && commands.busy}
            reason={closedReason}
            disabled={confirmDisabled}
            onClick={submit}
          >
            {save ? '确认保存试调方案' : '确认放弃'}
          </U.Button>
        </>
      }
    >
      <div ref={bodyRef} className="trial-modal-body">
        {!closedReason && (
          <p>
            {save
              ? '保存后生成独立的试调方案，当前草稿保持可继续试调，可继续调整并再次保存。'
              : '放弃后草稿不可继续调整，可查看历史记录。'}
          </p>
        )}
        {!closedReason && hasUnsavedEdit && (
          <p className="tt-notice" role="status">
            {hasEditConflicts
              ? '当前草稿还有未保存且待核对冲突的本地工序调整，确认放弃将一并丢弃。'
              : '当前草稿还有未保存的本地工序调整，确认放弃将一并丢弃。'}
          </p>
        )}
        <p>
          已安排 {data.task_count} 道工序{hasUnplanned && '；' + data.unplanned_operations.length + ' 道工序未安排'} ·
          约束检查{WorkbenchTerms.trial_constraint_status(data.validation.constraints_status)}
        </p>
        {keptNote && (
          <p className="tt-notice" role="status">
            {keptNote}
          </p>
        )}
        {save && (
          <label className="tt-naming" data-field-path="name">
            试调方案名称
            <input
              aria-label="试调方案名称"
              value={name}
              disabled={!capable || editLocked}
              onChange={(e) => {
                if (ownAction) commands.clearRejection();
                setName(e.target.value);
              }}
              autoComplete="off"
            />
          </label>
        )}
        {!save && (
          <label className="tt-check">
            <input
              type="checkbox"
              checked={confirm}
              disabled={!capable || editLocked}
              onChange={(e) => setConfirm(e.target.checked)}
            />
            确认放弃当前草稿
          </label>
        )}
        <U.RefreshFeedback read={read} />
        <U.ErrorBox ref={feedbackRef} error={ownError} />
      </div>
    </U.Modal>
  );
}
const OVERLAY_SELECTOR = '[role="dialog"][aria-modal="true"],[data-wb-table-filter],.wb-control-popup';
// 页面持有的打开目标只认草稿或方案身份；返回链与原任务定位由 targetContext 按当前状态拼回页面上下文。
const canonicalTarget = (value) =>
  value.scenario_ref ? { scenario_ref: value.scenario_ref } : value.draft_ref ? { draft_ref: value.draft_ref } : {};
// 打开目标的身份键（类型与编号）：甘特定位请求、刷新期间沿用旧结果和“目标是否真的换了”都按它判断。
const targetKeyOf = (value) =>
  value.scenario_ref ? 'scenario:' + value.scenario_ref : value.draft_ref ? 'draft:' + value.draft_ref : '';
function Session({ initialTarget, onNavigate, onReturn, renderAdoption, onTargetChange }) {
  const guardOwner = React.useId();
  const modalGuardOwner = React.useId();
  React.useEffect(() => {
    let original,
      printing = false;
    function beforePrint() {
      if (printing) return;
      original = document.documentElement.getAttribute('data-theme');
      printing = true;
      document.documentElement.setAttribute('data-theme', 'light');
    }
    function afterPrint() {
      if (!printing) return;
      if (original === null) document.documentElement.removeAttribute('data-theme');
      else document.documentElement.setAttribute('data-theme', original);
      printing = false;
    }
    window.addEventListener('beforeprint', beforePrint);
    window.addEventListener('afterprint', afterPrint);
    return () => {
      window.removeEventListener('beforeprint', beforePrint);
      window.removeEventListener('afterprint', afterPrint);
      afterPrint();
    };
  }, []);
  const [target, setTarget] = React.useState(() => canonicalTarget(initialTarget));
  const initialBase = initialTarget.base || null;
  const [createDismissed, setCreateDismissed] = React.useState(Boolean(initialTarget.create_dismissed));
  const [modal, setModal] = React.useState(initialTarget.base && !initialTarget.create_dismissed ? 'create' : null),
    [revision, refresh] = React.useReducer((n) => n + 1, 0);
  // 导航带入原来源时，打开页面即弹的新增窗沿用来源页的显示范围；之后手动「新增试调」从空范围开始。
  const [createScope, setCreateScope] = React.useState(initialTarget.scope === undefined ? {} : initialTarget.scope);
  const [createBase, setCreateBase] = React.useState(undefined);
  const [continuing, setContinuing] = React.useState(false);
  const continueReqRef = React.useRef({ token: 0, controller: null });
  function cancelContinue(resetState = true) {
    continueReqRef.current.token += 1;
    if (continueReqRef.current.controller) {
      continueReqRef.current.controller.abort();
      continueReqRef.current.controller = null;
    }
    if (resetState) setContinuing(false);
  }
  React.useEffect(() => () => cancelContinue(false), []);
  const stored = React.useRef(null),
    [selected, setSelected] = React.useState(null),
    [selectedSide, setSelectedSide] = React.useState('current');
  const [detailsOpen, setDetailsOpen] = React.useState(false),
    [detailRevealOnMount, setDetailRevealOnMount] = React.useState(false),
    [adoptions, noteAdoption] = React.useReducer((n) => n + 1, 0);
  const [ganttFocus, setGanttFocus] = React.useState(null),
    focusSeqRef = React.useRef(0);
  const inspectFocus = React.useRef(null),
    detailsToggle = React.useRef(null);
  // 甘特 + 工序详情两栏的并排预算由布局容器实测（data-detail-stacked），窄到放不下详情时详情排到甘特下方。
  const trialMain = React.useRef(null);
  useDetailStack(trialMain, '.wb-gantt-detail-layout');
  const [error, setError] = React.useState(null),
    [notice, setNotice] = React.useState(''),
    [lastSavedScenario, setLastSavedScenario] = React.useState(null);
  const [directory, setDirectory] = React.useState(!initialTarget.draft_ref && !initialTarget.scenario_ref);
  const [origin, setOrigin] = React.useState(initialTarget.task_origin || null),
    locatedOrigin = React.useRef(null);
  const [originFocus, setOriginFocus] = React.useState(null);
  const originFocusActiveRef = React.useRef(null);
  const inSessionOpenDraftRef = React.useRef(null);
  function armOriginFocus(draftRef) {
    const ticket = { draftRef };
    originFocusActiveRef.current = ticket;
    inSessionOpenDraftRef.current = draftRef;
    setOriginFocus(ticket);
  }
  function clearOriginFocus() {
    originFocusActiveRef.current = null;
    setOriginFocus((prev) => (prev === null ? prev : null));
  }
  React.useEffect(() => {
    if (!originFocus || originFocusActiveRef.current !== originFocus) return undefined;
    const opener = document.activeElement && document.activeElement !== document.body ? document.activeElement : null;
    return watchUserInterrupt(
      () => {
        if (originFocusActiveRef.current === originFocus) clearOriginFocus();
      },
      (target) => Boolean(opener && (target === opener || opener.contains(target))),
    );
  }, [originFocus]);
  // 打开目标的页面上下文：切换目标时交给宿主写当前历史条目（onTargetChange），读取落定后发布侧栏的快照也用它，两处同一形状。
  const targetContext = (next, activeOrigin, { includeDetailsOpen = false } = {}) => ({
    ...next,
    ...(initialTarget.return_to ? { return_to: initialTarget.return_to } : {}),
    ...(activeOrigin && next.draft_ref
      ? {
          task_origin: activeOrigin,
          ...(includeDetailsOpen &&
          !detailsOpen &&
          (locatedOrigin.current === next.draft_ref ||
            (inSessionOpenDraftRef.current !== next.draft_ref &&
              next.draft_ref === initialTarget.draft_ref &&
              initialTarget.details_open === false))
            ? { details_open: false }
            : {}),
        }
      : {}),
  });
  // 切换目标时页面地址由宿主同步写入当前历史条目（shell/main.jsx 的 rememberTrialTarget，只写历史、不进侧栏），写不进去时它直接抛错。
  // 只有打开目标的身份（类型与编号）真的换了才通知：同一草稿上的调整、放弃与重复打开同一目标都不算用户改了侧栏记忆键。
  function notifyTarget(next, activeOrigin) {
    if (targetKeyOf(next) === targetKey) return;
    try {
      onTargetChange(targetContext(next, activeOrigin));
    } catch (_) {
      setError(failure('试调记录已定位，但页面地址更新失败。可从试调列表重新打开。'));
    }
  }
  const key = target.scenario_ref || target.draft_ref || '',
    isScenario = !!target.scenario_ref,
    historyOrigin = DecisionHistoryAPI.historyOrigin(initialTarget);
  const targetKey = targetKeyOf(target);
  const read = useQuery(
    (signal) => A.read('/trial/' + (isScenario ? 'scenarios/' : 'drafts/') + key, {}, signal),
    [key, isScenario, revision],
    { enabled: !!key },
  );
  if (read.result) stored.current = { key: targetKey, result: read.result };
  // 刷新期间页面沿用同身份上次读到的内容；导出只收当前结果 read.result，保存、放弃、调整和采用由 actions.blocked 限定在读到当前结果之后。
  const result = read.result || (stored.current && stored.current.key === targetKey && stored.current.result),
    data = result && result.data;
  const keepOriginHistoryWhileRefreshing = Boolean(
    key && !isScenario && origin && stored.current && stored.current.key === targetKey,
  );
  // 侧栏记忆只收读取落定的目标：打开的草稿或方案读到当前结果后发布它的页面上下文；同草稿带 task_origin 刷新在途保留历史条目写入以记录 details_open，侧栏仍只认 read.result。
  // 没有打开目标时，列表页（空目标）直接发布；带新建来源（base）进来且已取消自动新增窗时只写当前历史条目（不进侧栏）。
  const snapshotValue = key
    ? targetContext(target, origin, { includeDetailsOpen: true })
    : initialTarget.base && createDismissed
      ? { ...initialTarget, create_dismissed: true }
      : initialTarget;
  const snapshotEnabled = key
    ? Boolean(read.result) || keepOriginHistoryWhileRefreshing
    : !initialTarget.base || createDismissed;
  WorkbenchPageContext.useSnapshot(snapshotValue, snapshotEnabled, {
    publishSidebar: key ? Boolean(read.result) : !initialTarget.base,
  });
  const viewPrefs = TrialViewState.useView(data);
  const currentBase = key ? (read.result && !read.loading && !read.error ? read.result.data.base : null) : initialBase;
  const originalTask = React.useMemo(() => {
    if (!origin || !read.result) return { task: null, error: null };
    try {
      return { task: C.originTask(read.result.data, origin), error: null };
    } catch (error) {
      return { task: null, error };
    }
  }, [origin, read.result]);
  React.useEffect(() => {
    if (read.error) clearOriginFocus();
  }, [read.error]);
  React.useEffect(() => {
    if (originalTask.task && locatedOrigin.current !== key) {
      const activeTicket = originFocusActiveRef.current;
      const shouldFocus = Boolean(
        activeTicket && activeTicket.draftRef === key && !document.querySelector(OVERLAY_SELECTOR),
      );
      const isInSessionOpen = inSessionOpenDraftRef.current === key;
      clearOriginFocus();
      setSelected(originalTask.task.task_ref);
      setSelectedSide('current');
      setDetailRevealOnMount(shouldFocus);
      setDetailsOpen(isInSessionOpen ? true : initialTarget.details_open !== false);
      locatedOrigin.current = key;
      if (shouldFocus) requestBarFocus(originalTask.task.task_ref, 'current', targetKey, { revealPage: false });
    }
  }, [originalTask.task, key, targetKey]);
  WorkbenchCaption.useCaption(
    data && read.result && !read.loading && !read.error
      ? {
          reference: data.scenario_ref || data.draft_ref,
          label: data.scenario_ref ? '当前试调方案' : '当前试调草稿',
          name: data.name || WorkbenchTerms.trial_source_label(data.base_identity),
          status: data.scenario_ref
            ? '已保存的试调方案'
            : '试调草稿 · ' + WorkbenchTerms.trial_draft_status(data.status),
          ...(data.baseline.version !== null
            ? { version: '建草稿时的正式计划 第 ' + data.baseline.version + ' 版' }
            : {}),
        }
      : null,
  );
  const commands = S.useCommands((receipt, intent) => {
    const d = receipt.data,
      action = intent.action;
    cancelContinue();
    setCreateBase(undefined);
    setModal(null);
    editSession.clear();
    if (action === 'change' && receipt.result === 'unchanged') {
      setNotice('当前排布未发生变化，无需保存。');
      return;
    }
    if (action === 'save') {
      setLastSavedScenario({ scenario_ref: d.scenario_ref, name: d.name });
      setNotice('已保存为方案《' + d.name + '》。');
      refresh();
      return;
    }
    const next = { draft_ref: d.draft_ref };
    const keepOrigin =
      action === 'create'
        ? Boolean(origin && intent.base && intent.base.plan_ref === origin.plan_ref)
        : action !== 'refresh';
    const nextOrigin = keepOrigin ? origin : null;
    setLastSavedScenario(null);
    setTarget(next);
    setDirectory(false);
    if (action === 'create' || action === 'refresh') {
      setSelected(null);
      setSelectedSide('current');
      setDetailsOpen(false);
      setDetailRevealOnMount(false);
      setGanttFocus(null);
      locatedOrigin.current = null;
      if (action === 'create' && nextOrigin) armOriginFocus(d.draft_ref);
      else clearOriginFocus();
      if (!keepOrigin) setOrigin(null);
    }
    refresh();
    setNotice(
      action === 'refresh'
        ? '已按最新现场生成新草稿。'
        : d.status === 'discarded'
          ? '草稿已放弃。'
          : action === 'create'
            ? '已新增试调草稿。'
            : action === 'change' && d.cascaded_successor_count > 0
              ? '调整已保存，并同步顺延 ' + d.cascaded_successor_count + ' 道后道工序。'
              : '调整已保存。',
    );
    notifyTarget(next, nextOrigin);
  }, key);
  const workspaceLiveRef = React.useRef(null);
  workspaceLiveRef.current = {
    key,
    isScenario,
    targetKey,
    readResult: read.result,
    readLoading: read.loading,
    commandsBusy: commands.busy,
    commandsRefreshing: commands.refreshing,
  };
  const actions = {
    ...commands,
    blocked:
      commands.busy || (!!key && (!read.result || !!read.error || read.loading || (!!origin && !originalTask.task))),
  };
  const discardBlocked = actions.blocked || commands.refreshing || !data || data.status !== 'editing';
  function openDiscard() {
    if (discardBlocked) return;
    setModal('discard');
  }
  const editSession = TrialEditSession.useTrialEditSession({ data, commands: actions, guardOwner });
  async function guard() {
    if (commands.busy) return false;
    if (!(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))) {
      if (editSession.active && editSession.taskRef) {
        setSelected(editSession.taskRef);
        setDetailsOpen(true);
      }
      return false;
    }
    cancelContinue();
    setError(null);
    if (editSession.active) {
      if (editSession.ownChange) commands.clearRejection();
      editSession.clear();
    }
    return true;
  }
  async function select(ref) {
    if (commands.busy) return false;
    const capturedTargetKey = targetKey;
    if (ref !== selected) {
      if (editSession.active && !editSession.dirty) {
        if (editSession.ownChange) commands.clearRejection();
        editSession.clear();
      } else if (!(await guard())) {
        return false;
      }
    }
    if (workspaceLiveRef.current.targetKey !== capturedTargetKey) return false;
    setSelected(ref);
    return true;
  }
  async function inspectTask(ref, { side = 'current', revealDetail = true } = {}) {
    if (commands.busy) return false;
    if (!(await select(ref))) return false;
    setSelectedSide(side);
    setDetailRevealOnMount(revealDetail);
    setDetailsOpen(true);
    if (revealDetail && inspectFocus.current) inspectFocus.current();
    return true;
  }
  function requestBarFocus(taskRef, side, focusTargetKey = targetKey, { revealPage = true } = {}) {
    if (!focusTargetKey) return;
    focusSeqRef.current += 1;
    setGanttFocus({ kind: 'bar', targetKey: focusTargetKey, taskRef, side, revealPage, seq: focusSeqRef.current });
  }
  async function inspectAndLocate(ref, { side = 'current' } = {}) {
    const capturedTargetKey = targetKey;
    if (!(await inspectTask(ref, { side, revealDetail: false }))) return false;
    if (workspaceLiveRef.current.targetKey !== capturedTargetKey) return false;
    requestBarFocus(ref, side, capturedTargetKey, { revealPage: true });
    return true;
  }
  function toggleDetails() {
    if (commands.busy) return;
    if (detailsOpen) detailsToggle.current.focus();
    setDetailRevealOnMount(!detailsOpen);
    setDetailsOpen(!detailsOpen);
  }
  function focusGantt({ mode, groupId }) {
    if (!targetKey) return;
    focusSeqRef.current += 1;
    setGanttFocus({ kind: 'group', targetKey, mode, groupId, seq: focusSeqRef.current });
  }
  function consumeGanttFocus(seq) {
    setGanttFocus((prev) => (prev && prev.seq === seq ? null : prev));
  }
  const openReason = (next) => (origin && !key && !next.draft_ref ? '请先打开对应的试调草稿，再查看已保存方案。' : '');
  async function open(next) {
    if (commands.busy) return;
    const blockedReason = openReason(next);
    if (blockedReason) {
      setError(failure(blockedReason));
      return;
    }
    if (!(await guard())) return;
    try {
      C.target(next);
      const canonical = canonicalTarget(next);
      const nextOrigin = next.scenario_ref ? null : origin;
      commands.clearRejection();
      if (next.scenario_ref) setOrigin(null);
      setModal(null);
      setTarget(canonical);
      stored.current = null;
      setSelected(null);
      setSelectedSide('current');
      setDetailsOpen(false);
      setDetailRevealOnMount(false);
      setGanttFocus(null);
      locatedOrigin.current = null;
      if (next.draft_ref && nextOrigin) armOriginFocus(next.draft_ref);
      else clearOriginFocus();
      setCreateBase(undefined);
      setNotice('');
      setLastSavedScenario(null);
      setDirectory(false);
      refresh();
      notifyTarget(canonical, nextOrigin);
    } catch (error) {
      setError(error);
    }
  }
  const finishing = !!data && ['save', 'discard'].includes(modal);
  // 刷新当前试调：刷新锁、请求代次与“读取期间换了试调就作废”由受守卫的读取负责。读取失败由 read.error 显示。
  // 读回当前试调的新详情才结束上一笔命令失败；没有打开试调时只刷新目录（以 null 交接），不清。
  const reread = useGuardedRun({
    intent: commands,
    getSubject: () => key,
  });
  async function reload() {
    if (commands.busy || commands.refreshing || read.loading) return false;
    const outcome = await reread.run(
      () => {
        if (key) return read.reloadAndWait();
        refresh();
        return null;
      },
      {
        onCommit: (value) => {
          if (value !== null) commands.clearRejection();
        },
      },
    );
    return outcome.status === 'committed';
  }
  // 采用成功或草稿因正式计划变化不可再次采用时的一键原地续办：正式根走「按最新现场刷新」，候选根带当下正式计划 plan_ref 走「新增试调」并清空旧 task_origin。
  async function continueFromOfficial({ officialPlanRef } = {}) {
    if (commands.busy || continuing || !data || !(await guard())) return;
    if (data.base_identity.kind === 'official') {
      setModal('refresh');
      return;
    }
    function openOfficialCreate(planRef) {
      setOrigin(null);
      setCreateBase({ plan_ref: planRef });
      setCreateScope({});
      setModal('create');
    }
    setError(null);
    if (officialPlanRef) {
      openOfficialCreate(officialPlanRef);
      return;
    }
    const token = ++continueReqRef.current.token;
    const controller = new AbortController();
    continueReqRef.current.controller = controller;
    setContinuing(true);
    try {
      const planRef = await TrialCatalog.latestOfficialPlanRef(controller.signal);
      if (continueReqRef.current.token !== token) return;
      if (!planRef) {
        setError(failure('当前还没有正式计划，无法基于正式计划新增试调。'));
        return;
      }
      openOfficialCreate(planRef);
    } catch (err) {
      if (continueReqRef.current.token !== token) return;
      setError(err);
    } finally {
      if (continueReqRef.current.token === token) {
        continueReqRef.current.controller = null;
        setContinuing(false);
      }
    }
  }
  // 一步采用弹窗打开时不并发其他草稿命令；此处只负责直连重读最新草稿。
  async function reloadDraftForAdoption() {
    const live = workspaceLiveRef.current;
    if (live.commandsBusy || live.commandsRefreshing || live.readLoading || !live.key) return null;
    const next = await read.reloadAndWait();
    return next.data;
  }
  // 一步采用预检新发现正式计划升版，或一步采用确认收到 409 snapshot_stale 时，交回父草稿主查询重读：
  // 仅在仍处于同一草稿、仍是发起时那份 read.result 且不在忙/在途加载时触发，同一份新 read.result 同步更新
  // baseline_freshness 与当前草稿修订号。
  function syncParentDraftForAdoption({ draftRef, expectedData, requireFreshBaseline }) {
    const live = workspaceLiveRef.current;
    if (
      live.isScenario ||
      live.key !== draftRef ||
      live.commandsBusy ||
      live.commandsRefreshing ||
      live.readLoading ||
      !live.readResult ||
      live.readResult.data !== expectedData ||
      (requireFreshBaseline && !live.readResult.data.baseline_freshness.current)
    ) {
      return false;
    }
    read.reload();
    return true;
  }
  const adopting = !!data && modal === 'adopt';
  const pageOwnsRead = !finishing && !adopting;
  const adoption = {
    data,
    disabled: actions.blocked,
    onNavigate,
    open: adopting,
    setOpen: (value) => setModal(value ? 'adopt' : null),
    read,
  };
  const dialog = modal === 'create' || (!!data && (modal === 'derive' || modal === 'refresh')) || finishing;
  const editorOwnsFeedback = editSession.active && detailsOpen && editSession.ownChange;
  const localFeedbackRef = React.useRef(null),
    commandFeedbackRef = React.useRef(null);
  useFormErrorReveal({ error, scopeRef: localFeedbackRef, feedbackRef: localFeedbackRef });
  useFormErrorReveal({
    error: commands.error,
    scopeRef: commandFeedbackRef,
    feedbackRef: commandFeedbackRef,
    active: !dialog && !editorOwnsFeedback,
  });
  WorkbenchGuards.useDirtyGuard({
    owner: guardOwner,
    dirty: !dialog && !editSession.ownChange && commands.busy,
    message: '操作还在提交，请稍候。',
  });
  const scopeRange = data ? WorkbenchFormat.rangeParts(data.time_scope.start, data.time_scope.end) : null;
  const rawReturnTo = initialTarget.return_to || null;
  const returnTo =
    rawReturnTo && !(historyOrigin && rawReturnTo.view === 'analysis' && rawReturnTo.context === historyOrigin)
      ? rawReturnTo
      : null;
  const analysisBase = key
    ? data
      ? data.base.scenario_ref
        ? data.base_identity.kind === 'candidate'
          ? { candidate_ref: data.base_identity.candidate_ref }
          : { plan_ref: data.base_identity.plan_ref }
        : data.base
      : null
    : initialBase && !initialBase.scenario_ref
      ? initialBase
      : {};
  const backDisabled = !returnTo && analysisBase === null;
  const backReason = backDisabled
    ? read.error
      ? '当前试调来源读取失败，请刷新重试或从列表切换'
      : '正在读取当前试调来源，请稍候或从列表切换'
    : '';
  const backLabel = returnTo && returnTo.view !== 'analysis' ? '返回来源' : '返回方案';
  const goBack = () => (returnTo ? onReturn(returnTo.view, returnTo.context) : onNavigate('analysis', analysisBase));
  const fromScenario = Boolean(data && data.base.scenario_ref);
  const rootLabel = data ? WorkbenchTerms.trial_source_label(data.base_identity) : '';
  const rootRef = data
    ? data.base_identity.kind === 'candidate'
      ? data.base_identity.candidate_ref
      : data.base_identity.plan_ref
    : '';
  const baseRef = data ? Object.values(data.base)[0] : '';
  const directSourceLabel = fromScenario
    ? '试调方案' + (data.derivation && data.derivation.from_name ? '《' + data.derivation.from_name + '》' : '')
    : rootLabel;
  const baselineStale = Boolean(data && !data.scenario_ref && !data.baseline_freshness.current);
  const staleSuffix = data && data.status === 'editing' ? '，当前草稿仅供另存对比' : '';
  const baselineFreshnessLabel = baselineStale
    ? '正式计划已更新至第 ' + data.baseline_freshness.current_official.version + ' 版' + staleSuffix
    : '';
  return (
    <div
      className="plana trial-workspace"
      data-trial-workspace
      data-open-ref={key}
      data-open-kind={isScenario ? 'scenario' : 'draft'}
    >
      <h2 className="wb-page-title">试调排产方案</h2>
      <header className="tt-tools">
        <U.Button
          icon="chevron-left"
          disabled={backDisabled}
          reason={backReason}
          reasonDisplay="tooltip"
          onClick={goBack}
        >
          {backLabel}
        </U.Button>
        {historyOrigin && (
          <U.Button icon="history" onClick={() => onNavigate('analysis', historyOrigin)}>
            返回历史走势
          </U.Button>
        )}
        <U.Button
          icon="folder-open"
          disabled={commands.busy}
          onClick={() => setDirectory(!directory)}
          aria-expanded={directory}
        >
          草稿 / 试调方案列表
        </U.Button>
        <U.Button
          icon="plus"
          className={data && data.status === 'editing' ? 'btn tt-create' : 'btn primary tt-create'}
          disabled={commands.busy}
          onClick={async () => {
            if (await guard()) {
              setCreateBase(undefined);
              setCreateScope({});
              setModal('create');
            }
          }}
        >
          新增试调
        </U.Button>
        {key && (
          <U.Button
            icon="refresh-cw"
            aria-label="刷新当前试调"
            disabled={commands.busy || read.loading}
            onClick={reload}
          >
            刷新
          </U.Button>
        )}
        {data && (
          <>
            <U.Download data={read.result ? read.result.data : null} />
            <details className="tt-refs wb-ref">
              <summary title={scopeRange.title}>{scopeRange.text}</summary>
              <div className="tt-source-body">
                <dl className="tt-source-facts">
                  {fromScenario ? (
                    <>
                      <div>
                        <dt>来源方案</dt>
                        <dd>{directSourceLabel} · 新增草稿时保存</dd>
                      </div>
                      <div>
                        <dt>最初来源</dt>
                        <dd>{rootLabel}</dd>
                      </div>
                    </>
                  ) : (
                    <div>
                      <dt>对比基准</dt>
                      <dd>{rootLabel} · 新增草稿时保存</dd>
                    </div>
                  )}
                  <div>
                    <dt>试调安排</dt>
                    <dd>{data.scenario_ref ? '已保存的调整结果' : '当前调整结果'}</dd>
                  </div>
                  {data.baseline.version !== null && (
                    <div>
                      <dt>建草稿时的正式计划</dt>
                      <dd>第 {data.baseline.version} 版</dd>
                    </div>
                  )}
                  <div>
                    <dt>开始</dt>
                    <dd>{scopeRange.startExact}</dd>
                  </div>
                  <div>
                    <dt>结束</dt>
                    <dd>{scopeRange.endExact}</dd>
                  </div>
                  {result && (
                    <div>
                      <dt>本次刷新时间</dt>
                      <dd>{WorkbenchFormat.dateTime(result.meta.as_of, { seconds: true })}</dd>
                    </div>
                  )}
                </dl>
                <div className="tt-source-wide">
                  交期数据：{WorkbenchTerms.delivery_coverage(data.comparison.delivery_summary)}
                </div>
                <WorkbenchReference
                  entries={
                    fromScenario
                      ? {
                          草稿编号: data.draft_ref,
                          ...(data.scenario_ref ? { 试调方案编号: data.scenario_ref } : {}),
                          来源方案编号: data.base.scenario_ref,
                          最初来源编号: rootRef,
                        }
                      : {
                          草稿编号: data.draft_ref,
                          ...(data.scenario_ref ? { 试调方案编号: data.scenario_ref } : {}),
                          来源编号: baseRef,
                        }
                  }
                />
              </div>
            </details>
          </>
        )}
      </header>
      <U.ErrorBox ref={localFeedbackRef} error={error} />
      {!dialog && !editorOwnsFeedback && <U.ErrorBox ref={commandFeedbackRef} error={commands.error} />}
      <U.ErrorBox error={originalTask.error} />
      {commands.error && !dialog && !editorOwnsFeedback && (
        <U.Button
          icon="refresh-cw"
          onClick={() => reload()}
          disabled={commands.busy || read.loading || Boolean(commands.refreshing)}
        >
          刷新试调内容
        </U.Button>
      )}
      {notice && (
        <div role="status" className="tt-notice tt-heading">
          <span>{notice}</span>
          {lastSavedScenario && (
            <U.Button
              icon="arrow-right"
              disabled={commands.busy}
              onClick={() => open({ scenario_ref: lastSavedScenario.scenario_ref })}
            >
              打开方案《{lastSavedScenario.name}》
            </U.Button>
          )}
        </div>
      )}
      {directory && (
        <TrialCatalog.Directory
          revision={revision}
          onOpen={open}
          openReason={openReason}
          disabled={commands.busy}
          filterBase={currentBase}
          fixedBase={origin ? { plan_ref: origin.plan_ref } : null}
          activeDraftRef={target.draft_ref || null}
          activeDraftDiscardBlocked={discardBlocked}
          onDiscardActiveDraft={openDiscard}
        />
      )}
      {pageOwnsRead && (
        <U.RefreshFeedback read={read} loadingText={data ? '正在刷新，暂时不能提交。' : '正在读取试调…'} />
      )}
      {pageOwnsRead && data && read.error && (
        <p className="tt-muted" role="status">
          下面是上次读到的内容，刷新成功后可继续提交。
        </p>
      )}
      {!key && (
        <div className="tt-empty" role="status">
          尚未打开试调草稿或试调方案
        </div>
      )}
      {data && (
        <>
          {data.derivation && <TrialCatalog.DerivationSummary derivation={data.derivation} />}
          <TrialResults.Summary data={data} />
          <GanttPresentationUI.ExpandableFrame
            key={'gantt:' + targetKey}
            frameRef={trialMain}
            className="tt-main wb-gantt-detail-layout"
            data-details-open={detailsOpen || undefined}
            render={({ expanded, toggle }) => (
              <>
                <div className="wb-gantt-main-column">
                  <TrialGantt
                    targetKey={targetKey}
                    data={data}
                    preferences={viewPrefs}
                    selected={selected}
                    selectedSide={selectedSide}
                    onInspect={inspectTask}
                    focusRequest={ganttFocus}
                    onConsumeFocus={consumeGanttFocus}
                    detailsOpen={detailsOpen}
                    detailsToggle={detailsToggle}
                    onToggleDetails={toggleDetails}
                    expanded={expanded}
                    onToggleExpanded={toggle}
                  />
                </div>
                {detailsOpen && (
                  <TrialDetails
                    data={data}
                    selected={selected}
                    selectedSide={selectedSide}
                    commands={actions}
                    editSession={editSession}
                    onSelect={inspectAndLocate}
                    onRecheck={reload}
                    inspectFocus={inspectFocus}
                    revealOnMount={detailRevealOnMount}
                    onCollapse={toggleDetails}
                  />
                )}
              </>
            )}
          />
          <TrialResults.Results
            key={'results:' + targetKey}
            data={data}
            preferences={viewPrefs}
            adoptions={adoptions}
            onSelect={inspectAndLocate}
            onFocusGantt={focusGantt}
            onNavigate={onNavigate}
          />
          <footer className="tt-footer">
            {(data.validation.constraints_status !== 'valid' || baselineStale) && (
              <div className="tt-footer-status">
                {data.validation.constraints_status !== 'valid' && (
                  <strong>
                    约束检查：{WorkbenchTerms.trial_constraint_status(data.validation.constraints_status)}
                  </strong>
                )}
                {baselineStale && (
                  <span className="tt-muted" role="status">
                    {baselineFreshnessLabel}
                  </span>
                )}
              </div>
            )}
            <div className="tt-tools">
              {!data.scenario_ref && (
                <>
                  <U.Button icon="trash-2" className="btn danger" disabled={discardBlocked} onClick={openDiscard}>
                    放弃草稿
                  </U.Button>
                  {data.base_identity.kind === 'official' && (
                    <U.Button
                      icon="refresh-cw"
                      disabled={actions.blocked}
                      onClick={async () => {
                        if (await guard()) setModal('refresh');
                      }}
                    >
                      按最新现场刷新
                    </U.Button>
                  )}
                  {data.base_identity.kind === 'candidate' && baselineStale && (
                    <U.Button
                      icon="plus"
                      busy={continuing}
                      disabled={actions.blocked}
                      onClick={() => continueFromOfficial()}
                    >
                      基于当前正式计划新增试调
                    </U.Button>
                  )}
                  <U.Button
                    icon="save"
                    className="btn primary"
                    disabled={data.status !== 'editing' || actions.blocked}
                    onClick={async () => {
                      if (await guard()) setModal('save');
                    }}
                  >
                    保存试调方案
                  </U.Button>
                  {renderAdoption({
                    ...adoption,
                    baselineStale,
                    beforeOpen: guard,
                    onReloadDraft: reloadDraftForAdoption,
                    onSyncParentDraft: syncParentDraftForAdoption,
                    onOpenScenario: (scenarioRef) => open({ scenario_ref: scenarioRef }),
                    onContinue: continueFromOfficial,
                    onAdopted: () => {
                      setLastSavedScenario(null);
                      setNotice('');
                      refresh();
                    },
                  })}
                </>
              )}
              {data.scenario_ref && (
                <>
                  <U.Button
                    icon="arrow-left"
                    disabled={actions.blocked}
                    onClick={() => open({ draft_ref: data.draft_ref })}
                  >
                    回到原草稿
                  </U.Button>
                  <U.Button
                    icon="copy"
                    disabled={actions.blocked}
                    onClick={async () => {
                      if (await guard()) setModal('derive');
                    }}
                  >
                    从此方案另起草稿
                  </U.Button>
                  {/* 确收采用后详情与目录照常重读；采用记录无票直读最新结果。 */}
                  {renderAdoption({
                    ...adoption,
                    onAdopted: () => {
                      noteAdoption();
                      refresh();
                    },
                  })}
                </>
              )}
            </div>
          </footer>
        </>
      )}
      {modal === 'create' && (
        <TrialCatalog.Create
          initialBase={createBase !== undefined ? createBase : origin ? { plan_ref: origin.plan_ref } : currentBase}
          initialScope={createScope}
          fixedBase={!!origin && createBase === undefined}
          onExisting={
            origin && createBase === undefined
              ? () => {
                  commands.clearRejection();
                  if (!key && initialTarget.base) setCreateDismissed(true);
                  setModal(null);
                  setDirectory(true);
                }
              : undefined
          }
          commands={commands}
          onClose={() => {
            commands.clearRejection();
            if (!key && initialTarget.base) setCreateDismissed(true);
            setCreateBase(undefined);
            setModal(null);
          }}
        />
      )}
      {modal === 'derive' && data && data.scenario_ref && (
        <TrialCatalog.Create
          initialBase={{ scenario_ref: data.scenario_ref }}
          initialLabel={data.name}
          initialScope={{}}
          fixedBase={true}
          commands={commands}
          onClose={() => {
            commands.clearRejection();
            setModal(null);
          }}
        />
      )}
      {modal === 'refresh' && data && !data.scenario_ref && (
        <TrialCatalog.Refresh
          data={data}
          commands={commands}
          onClose={() => {
            commands.clearRejection();
            setModal(null);
          }}
        />
      )}
      {finishing && (
        <Finish
          data={data}
          kind={modal}
          read={read}
          commands={actions}
          modalGuardOwner={modalGuardOwner}
          editSession={editSession}
          onClose={() => {
            setModal(null);
          }}
          onRecheck={reload}
        />
      )}
    </div>
  );
}
// initialTarget: {} | {draft_ref} | {scenario_ref} | {base:{plan_ref|candidate_ref},scope?}.
// task_origin stays in navigation only; saved scenarios clear the original-task focus.
function WorkbenchTrialWorkspace({ initialTarget, onNavigate, renderAdoption, onTargetChange }) {
  try {
    C.target(initialTarget);
  } catch (error) {
    return (
      <div className="trial-workspace">
        <U.ErrorBox error={error} />
      </div>
    );
  }
  // 从试调去的页面沿用试调的返回链接，历史走势这类根返回入口仍能沿返回链找到；回到历史走势本身时不再挂。
  const back = initialTarget.return_to;
  const navigate = (view, context, options) =>
    onNavigate(view, back && context.source !== 'run_history' ? { ...context, return_to: back } : context, options);
  return (
    <Session
      key={JSON.stringify(initialTarget)}
      initialTarget={initialTarget}
      onNavigate={navigate}
      onReturn={onNavigate}
      renderAdoption={renderAdoption}
      onTargetChange={onTargetChange}
    />
  );
}
export { WorkbenchTrialWorkspace, Session as TrialWorkspaceSession };
export default WorkbenchTrialWorkspace;
