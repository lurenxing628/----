import ActualGanttWorkspace from '../ActualGanttWorkspace.jsx';
import BatchWorkspace from '../BatchWorkspace.jsx';
import CalibrationWorkspace from '../CalibrationWorkspace.jsx';
import WorkbenchDashboardWorkspace from '../DashboardWorkspace.jsx';
import FieldWorkspace from '../FieldWorkspace.jsx';
import MasterOverviewWorkspace from '../MasterOverviewWorkspace.jsx';
import OutsourcingWorkspace from '../OutsourcingWorkspace.jsx';
import ReportWorkspace from '../ReportWorkspace.jsx';
import ResourceControls from '../ResourceControls.jsx';
import ResourceLive from '../ResourceLive.jsx';
import { PlanCenterWorkspace, RunWorkspace } from '../SchedulingWorkspace.jsx';
import SystemLive from '../SystemLive.jsx';
import { failure, object } from '../shared/contract/kit.js';
import React, { createRoot, hasVendorRuntime } from '../shared/runtime/react.js';
import APSWorkbenchTheme from '../shared/runtime/theme.js';
import { hasPendingReads } from '../shared/session/query.js';
import { Ico } from '../shared/ui/icons.jsx';
import TrialAdoptionAction from '../TrialAdoptionAction.jsx';
import TrialContract from '../TrialContract.js';
import WorkbenchTrialWorkspace from '../TrialWorkspace.jsx';
import WorkbenchBoundary from '../WorkbenchBoundary.jsx';
import WorkbenchCaption from '../WorkbenchCaption.jsx';
import WorkbenchControlStyles from '../WorkbenchControlStyles.jsx';
import WorkbenchControls from '../WorkbenchControls.jsx';
import WorkbenchGuardHost from '../WorkbenchGuardHost.jsx';
import WorkbenchGuards from '../WorkbenchGuards.js';
import WorkbenchNavigation from '../WorkbenchNavigation.js';
import WorkbenchNumberControls from '../WorkbenchNumberControls.jsx';
import WorkbenchPageContext from '../WorkbenchPageContext.jsx';
import { WorkbenchError } from '../WorkbenchReferences.jsx';
import WorkbenchScrollShadows from '../WorkbenchScrollShadows.js';
import WorkbenchTerms from '../WorkbenchTerms.js';

const root =
  typeof document !== 'undefined' && typeof document.getElementById === 'function'
    ? document.getElementById('root')
    : null;
// 页面定位读取和页面之间跳转失败时，非 kit 错误（浏览器写历史状态的异常等）显示这句，原文进折叠区。
const NAVIGATION_FALLBACK = '页面跳转或位置记录没有完成，请从侧栏重新打开。';
let boot;
function href(view) {
  return WorkbenchNavigation.href(boot, view);
}
// 外协收发：挂现有外协组件，带 outsourcing_ref 时定位那条登记，不带时打开登记列表；从值班台条目进来时可以回到原条目。
// 离开时的未保存草稿由壳层 navigate 的 confirmLeave 守住。
function OutsourcingView({ initialContext, onNavigate }) {
  const back = initialContext.return_to;
  return (
    <div className="plana outsourcing-view" data-outsourcing-view>
      {back && (
        <div className="toolbar">
          <ResourceControls.Button icon="arrow-left" onClick={() => onNavigate(back.view, back.context)}>
            {back.view === 'dashboard' ? '返回值班台' : '返回' + boot.titles[back.view]}
          </ResourceControls.Button>
        </div>
      )}
      <OutsourcingWorkspace
        outsourcingRef={initialContext.outsourcing_ref}
        batchRef={initialContext.batch_ref}
        operationRef={initialContext.operation_ref}
        returnTo={back}
      />
    </div>
  );
}
function WorkbenchShell({
  page,
  theme,
  navigate,
  switchTab,
  openHelp,
  messages,
  dismissMessage,
  navigationError,
  children,
}) {
  const view = page.view,
    active = boot.view_aliases[view] || view;
  // The plan-center tab strip only describes the plan views; inside 排产历史 it would contradict the header and content.
  const planTabs = WorkbenchNavigation.PLAN_CENTER,
    showPlanTabs = planTabs.includes(view) && !WorkbenchNavigation.historyView(boot, page);
  const content = React.useRef(null),
    scroller = React.useRef(null);
  React.useEffect(() => WorkbenchScrollShadows.attach(content.current), []);
  React.useEffect(() => {
    const isIdleNode = (node) => !node || node === document.body || node === document.documentElement;
    const onKeyDown = (event) => {
      if (event.defaultPrevented || event.isComposing || event.ctrlKey || event.metaKey || event.altKey) return;
      if (event.shiftKey && event.key !== ' ') return;
      if (!isIdleNode(document.activeElement) || !isIdleNode(event.target)) return;
      if (ResourceControls.hasOpenModal() || document.documentElement.getAttribute('data-wb-scroll-lock') === 'true')
        return;
      if (document.querySelector('[data-wb-table-filter],.wb-control-popup,[role="dialog"][aria-modal="true"]')) return;
      if (content.current.closest('[inert]')) return;
      const node = scroller.current,
        maxTop = Math.max(0, node.scrollHeight - node.clientHeight);
      if (maxTop <= 0) return;
      const pageStep = Math.max(40, Math.round(node.clientHeight * 0.875)),
        lineStep = 40;
      let nextTop;
      if (event.key === 'PageDown') nextTop = node.scrollTop + pageStep;
      else if (event.key === 'PageUp') nextTop = node.scrollTop - pageStep;
      else if (event.key === 'ArrowDown') nextTop = node.scrollTop + lineStep;
      else if (event.key === 'ArrowUp') nextTop = node.scrollTop - lineStep;
      else if (event.key === 'Home') nextTop = 0;
      else if (event.key === 'End') nextTop = maxTop;
      else if (event.key === ' ') nextTop = node.scrollTop + (event.shiftKey ? -pageStep : pageStep);
      else return;
      event.preventDefault();
      node.scrollTop = Math.max(0, Math.min(nextTop, maxTop));
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, []);
  return (
    <div className="app-container operations-shell">
      <a
        className="wb-skip-link"
        href="#wb-view-panel"
        onClick={(event) => {
          // A fragment jump would push a history entry without workbench state and replay the page; focus the panel directly.
          event.preventDefault();
          const panel = document.getElementById('wb-view-panel');
          if (panel) panel.focus();
        }}
      >
        跳到主内容
      </a>
      <aside className="sidebar">
        <div className="sidebar-header">
          <span className="brand-word">智能排产</span>
        </div>
        <nav className="sidebar-nav">
          {boot.nav_groups.map((group) => (
            <div className="nav-group" key={group.title}>
              <div className="nav-group-title">{group.title}</div>
              {group.items.map((item) => (
                <a
                  key={item.id}
                  href={href(item.id)}
                  title={item.label}
                  className={'nav-item' + (active === item.id ? ' active' : '')}
                  aria-current={active === item.id ? 'page' : undefined}
                  onClick={(event) => {
                    if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
                    event.preventDefault();
                    navigate(item.id);
                  }}
                >
                  <ResourceControls.Icon name={item.icon} className="nav-ico" />
                  <span className="nav-label">{item.label}</span>
                </a>
              ))}
            </div>
          ))}
        </nav>
      </aside>
      <div className="main-content" ref={content}>
        <header className="top-header">
          <h2 className="top-title">{WorkbenchNavigation.title(boot, page)}</h2>
          <WorkbenchCaption.Caption />
          <div className="header-controls">
            {boot.instance_label && (
              <span className="wb-instance-label" title={boot.instance_label}>
                {boot.instance_label}
              </span>
            )}
            <a
              className="hdr-pill wb-help-link"
              href={WorkbenchNavigation.helpUrl(boot, page)}
              onClick={(event) => {
                if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
                event.preventDefault();
                openHelp();
              }}
            >
              帮助
            </a>
            <button
              type="button"
              className="hdr-pill"
              onClick={() => APSWorkbenchTheme.set(theme === 'dark' ? 'light' : 'dark')}
            >
              <span aria-hidden="true">{theme === 'dark' ? '☀' : '☾'}</span>切换{theme === 'dark' ? '浅色' : '深色'}
            </button>
          </div>
        </header>
        <main className="page-content" ref={scroller} data-wb-scroll-key="page-content" tabIndex={-1}>
          {messages.length > 0 && (
            <section className="wb-server-messages" aria-label="操作结果">
              {messages.map((value, index) => (
                <div
                  className="wb-server-message"
                  data-kind={value.category}
                  key={index}
                  role={['error', 'danger', 'warning'].includes(value.category) ? 'alert' : 'status'}
                >
                  <span className="wb-server-badge">
                    {{ error: '失败', danger: '失败', warning: '注意', success: '成功' }[value.category] || '提示'}
                  </span>
                  <p>{value.message}</p>
                  <button type="button" aria-label="关闭消息" title="关闭消息" onClick={() => dismissMessage(index)}>
                    <Ico name="x" />
                  </button>
                </div>
              ))}
            </section>
          )}
          <WorkbenchError error={navigationError} fallback={NAVIGATION_FALLBACK} />
          {showPlanTabs && (
            <div
              className="wb-view-tabs wb-surface plan-view-tabs"
              role="tablist"
              aria-label="计划中心视图"
              onKeyDown={(event) => {
                if (event.altKey || event.ctrlKey || event.metaKey) return;
                const tabs = Array.from(event.currentTarget.querySelectorAll('[role="tab"]')),
                  index = tabs.indexOf(document.activeElement);
                const target =
                  event.key === 'Home'
                    ? 0
                    : event.key === 'End'
                      ? tabs.length - 1
                      : event.key === 'ArrowRight'
                        ? (index + 1) % tabs.length
                        : event.key === 'ArrowLeft'
                          ? (index + tabs.length - 1) % tabs.length
                          : -1;
                if (target >= 0) {
                  event.preventDefault();
                  tabs[target].focus();
                }
              }}
            >
              {planTabs.map((id) => (
                <button
                  type="button"
                  key={id}
                  role="tab"
                  id={'wb-view-tab-' + id}
                  aria-controls="wb-view-panel"
                  aria-selected={id === view}
                  tabIndex={id === view ? 0 : -1}
                  onClick={() => switchTab(id)}
                >
                  {boot.titles[id]}
                </button>
              ))}
            </div>
          )}
          <div
            id="wb-view-panel"
            className="wb-surface wb-surface-body"
            tabIndex={-1}
            role={showPlanTabs ? 'tabpanel' : undefined}
            aria-labelledby={showPlanTabs ? 'wb-view-tab-' + view : undefined}
          >
            {children}
          </div>
        </main>
      </div>
    </div>
  );
}
function App() {
  function currentPage() {
    try {
      return WorkbenchNavigation.readPage(boot);
    } catch (error) {
      return { view: boot.view, context: {}, key: 0, resumed: false, error };
    }
  }
  // 页面身份：带 uid 的条目用完整条目身份（文档实例 boot_id + uid，F5 后新文档的 uid 从头编号也不会撞上旧条目），最初进入的条目用历史 key。
  function pageTokenOf(entry) {
    const id = WorkbenchNavigation.owner(entry);
    return (id !== undefined ? 'u:' + id : 'k:' + entry.key) + ':' + entry.view;
  }
  const [page, setPage] = React.useState(() => currentPage());
  const [restoredPage, setRestoredPage] = React.useState(null);
  const [locateBoardFor, setLocateBoardFor] = React.useState(null);
  const [messages, setMessages] = React.useState(boot.messages);
  const [navigationError, setNavigationError] = React.useState(null);
  const activePage = React.useRef(page),
    restoring = React.useRef(true),
    historyGuard = React.useRef(null),
    scrollMemory = React.useRef(null),
    slotLockCount = React.useRef(0),
    slotLockRelease = React.useRef(null);
  const syncSlotLock = React.useCallback(() => {
    const guard = historyGuard.current;
    if (slotLockCount.current > 0) {
      if (guard && !slotLockRelease.current) slotLockRelease.current = guard.lockCurrentSlot();
    } else if (slotLockRelease.current) {
      const release = slotLockRelease.current;
      slotLockRelease.current = null;
      release();
    }
  }, []);
  const lockCurrentSlot = React.useCallback(() => {
    let released = false;
    slotLockCount.current += 1;
    syncSlotLock();
    return () => {
      if (released) return;
      released = true;
      slotLockCount.current -= 1;
      syncSlotLock();
    };
  }, [syncSlotLock]);
  // History cannot replace the entry that the browser just left. Keep the newest page snapshot by history key so an
  // immediate Back/Forward inside the 200 ms throttle window can apply it when that exact entry becomes current again.
  // 每份快照 { context?, publish?, scroll?, unlock? }：publish 为真表示页面主读已落定、允许这份快照进侧栏记忆；unlock 是用户在
  // 锁住的条目上主动改了侧栏记忆键时登记的解锁意图，from 记着登记那一刻页面上下文的侧栏投影（WorkbenchNavigation.sidebarProjection）。
  const pageSnapshots = React.useRef(new Map());
  // 记下一个页面：当前历史条目总是写；快照允许发布时交给侧栏记忆的唯一写口（锁住的条目和没固定的跨页钻取在那里不写）。
  // 带着解锁意图的可发布快照一落定，意图就此了结：落定状态已回到普通态（不是没固定的跨页钻取），且侧栏投影与登记时不同
  // （登记时还在没固定的跨页钻取里，或能进侧栏记忆的子集变了）时，新上下文与解锁同一次写进当前条目，随即发布；投影没变
  // （同值重读、取消或出错后回到原状态）或仍在没固定的跨页钻取里时条目保持锁住。两种结果都清掉意图，之后被动读回的状态不会
  // 再消费它；用户再改侧栏记忆键时页面重新登记。
  const persist = (entry, captured) => {
    const settled = captured.unlock !== undefined && captured.publish === true;
    let unlock = false;
    if (settled) {
      const next = WorkbenchNavigation.sidebarProjection(boot, entry.view, captured.context),
        from = captured.unlock.from;
      unlock = !next.foreign && (from.foreign || !WorkbenchNavigation.same(next.kept, from.kept));
    }
    const written = WorkbenchNavigation.rememberHistory(boot, entry, captured.scroll, captured.context, unlock);
    if (settled) pageSnapshots.current.set(entry.key, { ...captured, unlock: undefined });
    if (captured.publish) WorkbenchNavigation.publishSidebar(boot, written);
  };
  activePage.current = page;
  const { view, context } = page;
  const pageToken = pageTokenOf(page);
  const scrollRestored = Boolean(page.error) || restoredPage === pageToken;
  const locateBoard = locateBoardFor !== null && locateBoardFor === pageToken;
  const consumeLocateBoard = React.useCallback(() => {
    setLocateBoardFor((current) => (current === pageToken ? null : current));
  }, [pageToken]);
  const savedScroll = React.useCallback((key) => WorkbenchNavigation.savedScroll(page, key), [page]);
  const [preference, setPreference] = React.useState(() => APSWorkbenchTheme.get());
  React.useEffect(() => {
    root.setAttribute('data-workbench-boot', 'ready');
    window.dispatchEvent(new Event('aps-workbench-ready'));
  }, []);
  React.useEffect(() => APSWorkbenchTheme.subscribe(setPreference), []);
  React.useEffect(() => {
    const previous = history.scrollRestoration;
    history.scrollRestoration = 'manual';
    const save = () => {
      if (activePage.current.error || (historyGuard.current && historyGuard.current.busy())) return;
      const captured = pageSnapshots.current.get(activePage.current.key) || {};
      try {
        if (restoring.current) {
          // Persist selections even when pagehide interrupts viewport restoration.
          // Its in-progress scroll must not replace the entry's saved position.
          if (captured.context === undefined) return;
          WorkbenchNavigation.replaceContext(boot, activePage.current, captured.context, false);
        } else persist(activePage.current, captured);
        if (historyGuard.current) historyGuard.current.sync();
      } catch (error) {
        setNavigationError(error);
      }
    };
    const memory = WorkbenchNavigation.scrollMemory(save);
    scrollMemory.current = memory;
    const scroll = () => {
      if (restoring.current || activePage.current.error || (historyGuard.current && historyGuard.current.busy()))
        return;
      const key = activePage.current.key;
      pageSnapshots.current.set(key, {
        ...pageSnapshots.current.get(key),
        scroll: WorkbenchNavigation.captureScroll(),
      });
      memory.schedule();
    };
    // 浏览器前进后退回到的条目只写当前历史条目并锁住侧栏（lockSidebar）：回看、F5 这一条目不把它的状态倒灌进侧栏记忆，
    // 直到用户在它上面主动改了侧栏记忆键、改键后的新读取落定（unlockSidebar 登记的意图经 persist 消费）。这一 key 上次留下的
    // 快照随条目写入后撤销发布资格，残留的解锁意图作废。
    const restore = (entry) => {
      restoring.current = true;
      memory.cancel();
      setMessages([]);
      setNavigationError(null);
      let next = { ...entry, resumed: true };
      try {
        const captured = pageSnapshots.current.get(entry.key);
        next = { ...WorkbenchNavigation.lockSidebar(entry, captured || {}), resumed: true };
        if (captured) pageSnapshots.current.set(entry.key, { ...captured, publish: false, unlock: undefined });
      } catch (error) {
        setNavigationError(error);
      }
      activePage.current = next;
      setRestoredPage(null);
      setLocateBoardFor(null);
      setPage(next);
    };
    if (!activePage.current.error) {
      const guard = WorkbenchNavigation.guardHistory(boot, {
        hasDirty: () => WorkbenchGuards.hasDirty(),
        confirmLeave: () => WorkbenchGuards.confirmLeave(),
        cancelLeave: () => {
          const prompt = WorkbenchGuards.getPrompt();
          if (prompt) WorkbenchGuards.resolvePrompt(prompt.id, false);
        },
        onRestore: restore,
        onError: setNavigationError,
      });
      historyGuard.current = guard;
      syncSlotLock();
    }
    window.addEventListener('pagehide', memory.flush);
    document.addEventListener('scroll', scroll, true);
    return () => {
      memory.cancel();
      scrollMemory.current = null;
      history.scrollRestoration = previous;
      slotLockRelease.current = null;
      if (historyGuard.current) historyGuard.current.dispose();
      historyGuard.current = null;
      window.removeEventListener('pagehide', memory.flush);
      document.removeEventListener('scroll', scroll, true);
    };
  }, [syncSlotLock]);
  React.useEffect(() => {
    restoring.current = true;
    if (page.error) {
      restoring.current = false;
      return undefined;
    }
    return WorkbenchNavigation.restore(page, hasPendingReads, () => {
      restoring.current = false;
      setRestoredPage(pageToken);
      if (scrollMemory.current && pageSnapshots.current.has(page.key)) scrollMemory.current.schedule();
    });
  }, [pageToken, page.error]);
  React.useEffect(() => {
    document.title = WorkbenchNavigation.title(boot, page) + ' · APS 智能排产';
  }, [view, page.key]);
  // 侧栏（不带上下文）点当前页：普通态没有动作；带着 entry 的钻取态（优先看本条目已发布的快照）回到该页的侧栏记忆，没有记忆就是空状态。
  // 计划中心与统计分析的别名页（gantt、delay → analysis，review → reports）点亮的侧栏项是另一个页面，照常跳过去。
  // options：布尔值是 preferSaved；对象可带 preferSaved、locateBoard（显式跨页定位甘特）与 returnBack（页内「返回」按钮，
  // 返回目标页或上下文经页面规范化、认不出是返回时由页面声明）。
  const navigate = async (target, nextContext, options = false) => {
    if (
      target === view &&
      nextContext === undefined &&
      !page.error &&
      !WorkbenchNavigation.hasEntry(boot, view, (pageSnapshots.current.get(page.key) || {}).context || context)
    )
      return;
    if (historyGuard.current && historyGuard.current.busy()) return;
    const {
      preferSaved = false,
      locateBoard: wantsLocateBoard = false,
      returnBack = false,
    } = options === true || options === false ? { preferSaved: options } : options;
    const origin = activePage.current;
    try {
      if (page.error) {
        await WorkbenchGuards.leaveExternal(() => {
          if (activePage.current === origin && !(historyGuard.current && historyGuard.current.busy()))
            location.assign(href(target));
        });
        return;
      }
      if (
        !(await WorkbenchGuards.confirmLeave()) ||
        activePage.current !== origin ||
        (historyGuard.current && historyGuard.current.busy())
      )
        return;
      // 离开前把当前页记一次；节流中的那次写入只会重复它。
      if (scrollMemory.current) scrollMemory.current.cancel();
      persist(page, pageSnapshots.current.get(page.key) || {});
      const next = WorkbenchNavigation.navigate(boot, page, target, nextContext, preferSaved, returnBack);
      // pushState truncates the Forward branch. Drop snapshots whose numeric keys can now be reused by the new branch.
      for (const key of pageSnapshots.current.keys()) if (key >= next.key) pageSnapshots.current.delete(key);
      if (historyGuard.current) historyGuard.current.sync();
      restoring.current = true;
      activePage.current = next;
      setRestoredPage(null);
      setLocateBoardFor(wantsLocateBoard && !next.resumed ? pageTokenOf(next) : null);
      setMessages([]);
      setNavigationError(null);
      setPage(next);
    } catch (error) {
      setNavigationError(error);
    }
  };
  const switchTab = (target) => {
    try {
      const source = pageSnapshots.current.get(page.key)?.context || context;
      // 只在主动点正式计划的“交付风险”时重定位。后退、刷新和候选方案沿用各自的页面记忆。
      const openRisk = target === 'delay' && WorkbenchNavigation.variant(boot, target, source) === 'plan';
      const atRiskHome = (!source.projection_tab || source.projection_tab === 'risk') && !source.projection_page;
      if (target === view && (!openRisk || atRiskHome)) return;
      return navigate(target, openRisk ? { ...source, projection_tab: 'risk', projection_page: 0 } : source);
    } catch (error) {
      setNavigationError(error);
    }
  };
  const openHelp = async () => {
    const origin = activePage.current;
    try {
      await WorkbenchGuards.leaveExternal(() => {
        if (activePage.current === origin) location.assign(WorkbenchNavigation.helpUrl(boot, origin));
      });
    } catch (error) {
      setNavigationError(error);
    }
  };
  // 试调选目标（草稿、方案、新建来源）同步写当前历史条目，写不进去直接抛错；侧栏记忆等试调页读到这一目标后由它的页面快照发布。
  // 试调页只在目标真正换了（用户打开另一条记录或写入命令产生新目标）时调用，等于用户改了试调的侧栏记忆键：新目标与解除侧栏锁
  // 同一次写进当前条目；新目标还没读通，快照不发布。
  const rememberTrialTarget = (nextContext) => {
    TrialContract.target(nextContext);
    const entry = currentPage();
    if (entry.view !== 'trial' || entry.key !== page.key)
      throw failure('当前页面已变化，没有保存这次选择。请刷新后重新选择。');
    const captured = pageSnapshots.current.get(entry.key) || {};
    pageSnapshots.current.set(entry.key, { ...captured, context: nextContext, publish: false, unlock: undefined });
    if (scrollMemory.current) scrollMemory.current.cancel();
    if (restoring.current) WorkbenchNavigation.replaceContext(boot, entry, nextContext, true);
    else WorkbenchNavigation.rememberHistory(boot, entry, captured.scroll, nextContext, true);
    if (historyGuard.current) historyGuard.current.sync();
  };
  // 一次性建单意图（批次页 create_part_ref、外协页成对 batch_ref + operation_ref）：页面打开新增窗后立即把这些键从当前历史条目
  // 和本条目还没写入的快照里剥掉，F5 不再重复弹窗，之后的滚动保存也不会把它们写回；侧栏记忆本来就不收 entry，不动。
  const consumeEntry = React.useCallback(
    (keys) => {
      if (activePage.current.view !== view || activePage.current.key !== page.key) return;
      if (historyGuard.current && historyGuard.current.busy()) return;
      const strip = (value) => {
        const rest = { ...value };
        keys.forEach((key) => {
          delete rest[key];
        });
        return rest;
      };
      try {
        const entry = WorkbenchNavigation.read(boot),
          captured = pageSnapshots.current.get(entry.key);
        WorkbenchNavigation.replaceContext(boot, entry, strip(entry.context), false);
        if (captured && captured.context !== undefined)
          pageSnapshots.current.set(entry.key, { ...captured, context: strip(captured.context) });
        if (historyGuard.current) historyGuard.current.sync();
      } catch (error) {
        setNavigationError(error);
      }
    },
    [view, page.key],
  );
  // 页面快照（WorkbenchPageContext.useSnapshot）：publish 为假时只进当前历史条目，不进侧栏记忆。
  const rememberPage = React.useCallback(
    (nextContext, publish) => {
      if (activePage.current.view !== view || activePage.current.key !== page.key) return;
      if (historyGuard.current && historyGuard.current.busy()) return;
      const key = activePage.current.key;
      pageSnapshots.current.set(key, { ...pageSnapshots.current.get(key), context: nextContext, publish });
      if (scrollMemory.current) scrollMemory.current.schedule();
    },
    [view, page.key],
  );
  // 页面在用户主动改了侧栏记忆键的操作里调用（WorkbenchPageContext.usePageLocate().unlockSidebar）。条目锁着时只在内存快照上
  // 登记解锁意图（记下此刻页面上下文的侧栏投影）并撤销旧快照的发布资格，history.state 不动：页面交来新的可发布快照时由 persist
  // 了结意图——投影变了才把新上下文与解锁一并写进当前条目再发布。连续改键、新读取还没落定时意图仍以最初登记的投影为准；
  // 没上锁时什么都不做。被动首读、刷新、窗口变化、F5 与前进后退都不经过这里。
  const unlockSidebar = React.useCallback(() => {
    if (activePage.current.view !== view || activePage.current.key !== page.key) return;
    if (historyGuard.current && historyGuard.current.busy()) return;
    try {
      const entry = WorkbenchNavigation.read(boot),
        captured = pageSnapshots.current.get(entry.key) || {};
      if (!entry.sidebar_locked) return;
      pageSnapshots.current.set(entry.key, {
        ...captured,
        publish: false,
        unlock:
          captured.unlock !== undefined
            ? captured.unlock
            : {
                from: WorkbenchNavigation.sidebarProjection(
                  boot,
                  entry.view,
                  captured.context === undefined ? entry.context : captured.context,
                ),
              },
      });
    } catch (error) {
      setNavigationError(error);
    }
  }, [view, page.key]);
  return (
    <>
      <WorkbenchControlStyles />
      <WorkbenchControls />
      <WorkbenchNumberControls />
      <WorkbenchGuardHost />
      <WorkbenchPageContext.Provider
        key={view + ':' + page.key}
        remember={rememberPage}
        scrollRestored={scrollRestored}
        savedScroll={savedScroll}
        locateBoard={locateBoard}
        consumeLocateBoard={consumeLocateBoard}
        consumeEntry={consumeEntry}
        unlockSidebar={unlockSidebar}
      >
        <WorkbenchCaption.Provider key={view + ':' + page.key}>
          <WorkbenchShell
            page={page}
            theme={preference.theme}
            navigate={navigate}
            switchTab={switchTab}
            openHelp={openHelp}
            messages={messages}
            navigationError={navigationError}
            dismissMessage={(index) => setMessages((items) => items.filter((_value, current) => current !== index))}
          >
            <WorkbenchBoundary key={view + ':' + page.key}>
              {page.error ? (
                <WorkbenchError error={page.error} fallback={NAVIGATION_FALLBACK} />
              ) : view === 'dashboard' ? (
                <WorkbenchDashboardWorkspace
                  key={view + ':' + page.key}
                  onNavigate={navigate}
                  initialContext={context}
                />
              ) : view === 'system' ? (
                <SystemLive
                  boot={boot}
                  theme={preference.theme}
                  initialContext={context}
                  onNavigate={navigate}
                  lockCurrentSlot={lockCurrentSlot}
                />
              ) : view === 'process' ? (
                <ResourceLive key={view + ':' + page.key} onNavigate={navigate} initialContext={context} />
              ) : view === 'batches' ? (
                <BatchWorkspace key={view + ':' + page.key} onNav={navigate} initialContext={context} />
              ) : view === 'analysis' || view === 'gantt' || view === 'delay' ? (
                <PlanCenterWorkspace
                  key={view + ':' + page.key}
                  view={view}
                  variant={WorkbenchNavigation.variant(boot, view, context)}
                  onNavigate={navigate}
                  initialContext={context}
                />
              ) : view === 'reports' || view === 'review' ? (
                <ReportWorkspace mode={view} key={view + ':' + page.key} onNav={navigate} initialContext={context} />
              ) : view === 'calib' ? (
                <CalibrationWorkspace key={view + ':' + page.key} onNavigate={navigate} initialContext={context} />
              ) : view === 'basedata' ? (
                <MasterOverviewWorkspace key={view + ':' + page.key} onNavigate={navigate} initialContext={context} />
              ) : view === 'field' ? (
                <FieldWorkspace key={view + ':' + page.key} onNavigate={navigate} initialContext={context} />
              ) : view === 'fieldgantt' ? (
                <ActualGanttWorkspace key={view + ':' + page.key} onNavigate={navigate} initialContext={context} />
              ) : view === 'outsourcing' ? (
                <OutsourcingView key={view + ':' + page.key} onNavigate={navigate} initialContext={context} />
              ) : view === 'run' ? (
                <RunWorkspace
                  key={view + ':' + page.key}
                  variant={WorkbenchNavigation.variant(boot, view, context)}
                  onNavigate={navigate}
                  initialContext={context}
                  resumed={page.resumed}
                />
              ) : view === 'trial' ? (
                <WorkbenchTrialWorkspace
                  key={view + ':' + page.key}
                  onNavigate={navigate}
                  initialTarget={context}
                  onTargetChange={rememberTrialTarget}
                  renderAdoption={(props) => <TrialAdoptionAction {...props} />}
                />
              ) : (
                <section className="wb-page-panel" aria-label={boot.titles[view] || '工作区不存在'}>
                  <h2>{boot.titles[view] || '工作区不存在'}</h2>
                  <p role="status">{WorkbenchTerms.outcomes.unavailable}</p>
                </section>
              )}
            </WorkbenchBoundary>
          </WorkbenchShell>
        </WorkbenchCaption.Provider>
      </WorkbenchPageContext.Provider>
    </>
  );
}
function mountWorkbench() {
  if (!root) return;
  const fail = (message) => {
    root.setAttribute('data-workbench-boot', 'failed');
    const alert = document.createElement('p');
    alert.setAttribute('role', 'alert');
    alert.textContent = message;
    const retry = document.createElement('a');
    retry.href = location.href;
    retry.textContent = '重新加载';
    root.replaceChildren(alert, retry);
  };
  const unreadable = '工作台启动信息无法读取，请重新打开本机应用。';
  try {
    boot = JSON.parse(document.getElementById('workbench-boot').textContent);
  } catch (_) {
    fail(unreadable);
    return;
  }
  if (!object(boot)) {
    fail(unreadable);
    return;
  }
  if (boot.schema_version !== 1 || !hasVendorRuntime) {
    fail('工作台资源未完整加载，请检查本机安装文件。');
    return;
  }
  createRoot(root).render(<App />);
}
mountWorkbench();

export { App, WorkbenchShell, OutsourcingView };
export default App;
