import { checker, failure, isSearchText, object } from './shared/contract/kit.js';

const own = (value, key) => Object.hasOwn(value, key);
const position = (value) => (typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : 0);
const bootInstanceId = Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 10);
let nextEntryUid = 0;

const check = checker('页面地址里的定位信息无效，请从侧栏重新打开。');
// 浏览器里记住的页面状态（history.state 与侧栏记忆）是跨请求存储，读到旧形状或不支持的键一律按定位无效处理。
const restorable = checker('定位信息无效，请从侧栏重新打开。');
// 侧栏记忆：点左侧导航栏回到的页面状态，按页面存 { context, scroll? }。放在当前标签页的 sessionStorage，
// 同时在模块级保留单标签页内存镜像：写满抛错后切页返回不回退旧态。
// 当前历史条目（F5、前进后退、页内返回）另在 history.state.workbench。
const SIDEBAR_KEY = 'aps.workbench.sidebarPages.v1';
let memorySidebarPages = null;

// 受控导航声明（boot.navigation_rules，后端 navigation_metadata.NAVIGATION_RULES 下发）的唯一解释器。规则说明见声明处。
function matches(when, context) {
  if (when === null) return true;
  if (own(when, 'has')) return when.has.some((key) => own(context, key));
  return Object.keys(when.is).every((key) =>
    Array.isArray(when.is[key]) ? when.is[key].includes(context[key]) : context[key] === when.is[key],
  );
}
// 准入后的页面状态按哪一个变体读：每页最后一个变体不带 when，总能选中。
function restoreRule(boot, target, context) {
  return boot.navigation_rules[target].restore.find((row) => matches(row.when, context));
}
// 计划中心和执行排产按变体名分流，没有名字的变体返回 null。
function variant(boot, target, context) {
  return restoreRule(boot, target, context).name;
}
// 可恢复状态的唯一准入：页面记忆、侧栏恢复和页面之间传的定位都经这里，return_to 按目标页规则递归。
// 正式与候选甘特的搜索词（只有这两类变体声明了 query）按共同搜索词准入，超长的按定位无效处理。
function admit(boot, target, context) {
  restorable(object(context) && own(boot.navigation_rules, target));
  const rule = restoreRule(boot, target, context);
  restorable(
    Object.keys(context).every((key) => rule.fields.includes(key)) &&
      rule.required.every((key) => own(context, key)) &&
      Object.keys(rule.requires).every(
        (key) => !own(context, key) || rule.requires[key].every((other) => own(context, other)),
      ) &&
      Object.keys(rule.excludes).every(
        (key) => !own(context, key) || !rule.excludes[key].some((other) => own(context, other)),
      ) &&
      (!own(context, 'query') || isSearchText(context.query)) &&
      (!own(context, 'details_open') || typeof context.details_open === 'boolean') &&
      (!own(context, 'create_dismissed') || typeof context.create_dismissed === 'boolean'),
  );
  if (!own(context, 'return_to')) return;
  const back = context.return_to;
  restorable(
    object(back) &&
      own(back, 'view') &&
      Object.keys(back).every((key) => key === 'view' || key === 'context') &&
      typeof back.view === 'string' &&
      own(boot.navigation_rules, back.view),
  );
  if (own(back, 'context')) admit(boot, back.view, back.context);
}
// 页面状态按它所属变体的侧栏声明投影一次（sidebar 是 keep + pin 顶层键；sidebar_requires 里的键——固定的版本——只在它要求的键
// ——固定标记——也在时才算 pin）：
//   kept    能进侧栏记忆的子集；
//   entry   带着 entry（一次性跨页钻取定位、建单意图、返回链、未固定的外来版本），即 kept 比原状态少键；
//   foreign 属于没主动固定的跨页钻取：带着没配固定标记的外来版本，或现场实际甘特的单任务范围（scope.task_ref）。它的范围、
//           表格位置都是那次钻取定位出来的，永远不进侧栏记忆；用户固定版本或清除钻取范围回到普通态后才进。
function sidebarProjection(boot, target, context) {
  const rule = restoreRule(boot, target, context),
    kept = {};
  let unpinned = false;
  rule.sidebar.forEach((key) => {
    if (!own(context, key)) return;
    if (!own(rule.sidebar_requires, key) || rule.sidebar_requires[key].every((other) => own(context, other)))
      kept[key] = context[key];
    else unpinned = true;
  });
  return {
    kept,
    entry: Object.keys(kept).length !== Object.keys(context).length,
    foreign: unpinned || (target === 'fieldgantt' && Boolean(context.scope && context.scope.task_ref)),
  };
}
// 页面状态带着 entry 时为钻取态。
function hasEntry(boot, target, context) {
  return sidebarProjection(boot, target, context).entry;
}
// 跨页钻取进入的页面状态：带 entry，或属于没固定的跨页钻取。这样进入的条目一进来就锁住侧栏（见 writeEntry 上方说明）。
function drilling(boot, target, context) {
  const projection = sidebarProjection(boot, target, context);
  return projection.entry || projection.foreign;
}
// 返回链深度：不带 return_to 为 0，每多一层 return_to 加 1（不带 context 的返回信封回到目标页自己的记忆，算最后一层）。
function returnDepth(context) {
  return context.return_to === undefined
    ? 0
    : 1 + returnDepth(context.return_to.context === undefined ? {} : context.return_to.context);
}
// 沿返回链（含自己）找第一个满足条件的页面状态；“返回历史走势”“排产记录”这类根返回入口都从这里取。
function origin(context, test) {
  for (
    let value = context;
    value !== undefined;
    value = value.return_to === undefined ? undefined : value.return_to.context
  )
    if (test(value)) return value;
  return null;
}

// 两份页面状态（或其中的值）逐层相同：键集合一样、数组按位一样。
function same(left, right) {
  if (left === right) return true;
  if (Array.isArray(left) || Array.isArray(right))
    return (
      Array.isArray(left) &&
      Array.isArray(right) &&
      left.length === right.length &&
      left.every((value, index) => same(value, right[index]))
    );
  if (!object(left) || !object(right)) return false;
  const keys = Object.keys(left);
  return (
    keys.length === Object.keys(right).length && keys.every((key) => own(right, key) && same(left[key], right[key]))
  );
}

function historyView(boot, page) {
  return variant(boot, page.view, page.context) === 'history';
}

function title(boot, page) {
  if (historyView(boot, page)) return '排产记录';
  return boot.titles[page.view] || '工作区不存在';
}

function view(boot) {
  const values = new URL(location.href).searchParams.getAll('view');
  check(values.length <= 1);
  if (location.pathname === boot.trial_url) {
    check(!values.length || values[0] === 'trial');
    return 'trial';
  }
  return values.length ? values[0] : 'dashboard';
}

function normalizedEntry(saved) {
  let entry = saved;
  if (own(saved, 'scroll')) entry = { ...entry, scroll: normalizedScroll(saved.scroll) };
  if (own(saved, 'return_scrolls')) {
    check(Array.isArray(saved.return_scrolls));
    entry = { ...entry, return_scrolls: saved.return_scrolls.map(normalizedScroll) };
  }
  return entry;
}

function readState(boot) {
  const current = view(boot),
    saved = history.state && history.state.workbench;
  check(own(boot.titles, current));
  if (!history.state || !own(history.state, 'workbench')) {
    if (current === 'gantt' && boot.initial_plan_ref) {
      return {
        entry: {
          view: current,
          context: { plan_ref: boot.initial_plan_ref },
          key: 0,
          sidebar_locked: true,
        },
        resumed: false,
      };
    }
    return { entry: { view: current, context: {}, key: 0 }, resumed: false };
  }
  check(
    object(saved) &&
      saved.view === current &&
      object(saved.context) &&
      Number.isSafeInteger(saved.key) &&
      saved.key >= 0,
  );
  admit(boot, saved.view, saved.context);
  return { entry: normalizedEntry(saved), resumed: true };
}

function read(boot) {
  return readState(boot).entry;
}

function readPage(boot) {
  const { entry, resumed } = readState(boot);
  return { ...entry, resumed };
}

function href(boot, target) {
  check(own(boot.titles, target));
  if (target === 'trial') return boot.trial_url;
  const url = new URL(boot.entry_url, location.origin);
  url.searchParams.set('view', target);
  return url.pathname + url.search;
}

function helpUrl(boot, page) {
  // The manual page renders its "返回" link from src; without it help exits the shell with no way back.
  // The shared history entry has run lookup under 6.2 and decision history under 6.3.
  // Other alias views keep their own id and therefore continue to open their own manual chapter.
  const history = historyView(boot, page),
    manualPage = history ? (page.context.history_topic === 'decision_history' ? 'analysis' : 'run') : page.view;
  const url = new URL(boot.help_url, location.origin);
  url.searchParams.set('src', href(boot, page.view));
  url.searchParams.set('page', manualPage);
  if (history) url.hash = '排产记录';
  return url.pathname + url.search + url.hash;
}

// Inner panes (plan catalog, gantt board, inspector, projection tables) scroll inside .main-content and are
// addressed by their own stable data-wb-scroll-key, so a view can add or drop a pane without a navigation change.
function scrollContainers(main) {
  return main ? Array.prototype.slice.call(main.querySelectorAll('[data-wb-scroll-key]')) : [];
}

function containerPositions(main) {
  const result = {};
  scrollContainers(main).forEach((node) => {
    const key = node.getAttribute('data-wb-scroll-key');
    if (key) result[key] = [position(node.scrollLeft), position(node.scrollTop)];
  });
  return result;
}

const PAGE_SCROLL_KEY = 'page-content';

function captureScroll() {
  const main = document.querySelector('.main-content');
  return { containers: containerPositions(main) };
}
// 新导航（侧栏记忆没有滚动位置、返回链没记下来源位置、普通下钻）从顶部开始，不记任何容器。
const TOP = Object.freeze({ containers: Object.freeze({}) });

function normalizedScroll(value) {
  check(object(value) && object(value.containers));
  const containers = {};
  Object.keys(value.containers).forEach((key) => {
    const saved = value.containers[key];
    check(!!key && Array.isArray(saved) && saved.length === 2);
    containers[key] = [position(saved[0]), position(saved[1])];
  });
  const legacyLeft = position(value.windowLeft),
    legacyTop = position(value.windowTop);
  const current = containers[PAGE_SCROLL_KEY];
  if ((legacyLeft > 0 || legacyTop > 0) && (!current || (current[0] === 0 && current[1] === 0))) {
    containers[PAGE_SCROLL_KEY] = [legacyLeft, legacyTop];
  }
  return { containers };
}

// 计划中心是一个页面的三个页签：选择排产方案、计划甘特、交付风险共用一份侧栏记忆（槽位 analysis），在哪个页签固定的版本、
// 选的范围，点左侧「计划中心」都回得来。统计分析的报表中心与执行复盘各有专题语义，仍各记各的。
const PLAN_CENTER = Object.freeze(['analysis', 'gantt', 'delay']);
function sidebarSlot(view) {
  return PLAN_CENTER.includes(view) ? 'analysis' : view;
}

function loadSidebarPagesFromStorage() {
  let raw;
  try {
    raw = typeof sessionStorage !== 'undefined' ? sessionStorage.getItem(SIDEBAR_KEY) : null;
  } catch (_) {
    return {};
  }
  if (raw === null) return {};
  try {
    const pages = JSON.parse(raw);
    if (!object(pages)) return {};
    Object.keys(pages).forEach((slot) => {
      const saved = pages[slot];
      if (object(saved) && own(saved, 'scroll')) pages[slot] = { ...saved, scroll: normalizedScroll(saved.scroll) };
    });
    return pages;
  } catch (_) {
    return {};
  }
}

function sidebarPages() {
  if (memorySidebarPages === null) {
    memorySidebarPages = loadSidebarPagesFromStorage();
  }
  return { ...memorySidebarPages };
}

function writeSidebarPages(pages) {
  memorySidebarPages = { ...pages };
  try {
    if (typeof sessionStorage !== 'undefined') sessionStorage.setItem(SIDEBAR_KEY, JSON.stringify(memorySidebarPages));
  } catch (_) {}
}

// 条目身份（同一条目跨 F5 不变）：侧栏记忆记下由哪个条目发布。最初进入的条目没有 uid，不参与这项比对。
function owner(entry) {
  return entry.uid === undefined ? undefined : entry.boot_id + ':' + entry.uid;
}

// 历史条目的唯一写入点：只写当前历史条目，不碰侧栏记忆。
// 侧栏锁 sidebar_locked：经浏览器前进后退（lockSidebar）、页内返回或跨页钻取（navigate、指定正式版入口 read）进入的条目带着它，
// F5 后仍在。锁住的条目上页面的被动首读、原地刷新、窗口变化、F5 都不写侧栏记忆。用户在它上面主动改了侧栏记忆键时，壳层只在
// 内存里登记解锁意图；等页面交来侧栏投影（sidebarProjection）确实变了的新可发布快照，壳层写当前条目时（rememberHistory 的 unlock）
// 把新上下文与解锁写进同一次 replaceState，随即发布侧栏记忆。新快照落定前的滚动保存、离开、取消或读取失败、F5，条目都仍是锁住的旧状态。
// update 由当前条目构造新条目，写入后交回。
function writeEntry(boot, page, update) {
  const current = read(boot);
  check(current.view === page.view && current.key === page.key);
  const entry = update(current);
  history.replaceState({ workbench: entry }, '', location.href);
  return entry;
}
// entry 是调用方刚构造的新条目：unlock 为真时就地去掉它的侧栏锁。
function released(entry, unlock) {
  if (unlock) delete entry.sidebar_locked;
  return entry;
}

// 被侧栏锁住的条目若正是这一页侧栏记忆的发布者、且仍是发布时的普通态，它的滚动位置照样跟进侧栏记忆，已发布的上下文不动。
function followSidebarScroll(entry) {
  const slot = sidebarSlot(entry.view),
    pages = sidebarPages(),
    saved = pages[slot],
    id = owner(entry);
  if (
    id === undefined ||
    saved === undefined ||
    saved.owner !== id ||
    !own(saved, 'scroll') ||
    !same(saved.context, entry.context)
  )
    return;
  pages[slot] = { ...saved, scroll: entry.scroll };
  writeSidebarPages(pages);
}

// 写当前历史条目（F5、前进后退、页内返回读它）：captured 是页面记下的滚动位置，省略时取当前视口；context 省略时沿用条目已存的上下文；
// unlock 为真时同一次写入解除侧栏锁（见 writeEntry 上方说明）。不发布侧栏记忆的上下文；写入后条目仍锁着时，滚动位置按
// followSidebarScroll 跟进侧栏记忆（只在它正是记忆的发布者、且仍是发布时的普通态时）。返回写入后的条目。
function rememberHistory(boot, page, captured, context, unlock) {
  check(context === undefined || object(context));
  const scroll = captured === undefined ? captureScroll() : captured;
  const entry = writeEntry(boot, page, (current) =>
    released({ ...current, ...(context === undefined ? {} : { context }), scroll }, unlock),
  );
  if (entry.sidebar_locked) followSidebarScroll(entry);
  return entry;
}

// 只改当前历史条目的上下文（unlock 为真时同一次写入解除侧栏锁），滚动位置与侧栏记忆不动：滚动恢复期间的快照、试调选目标
// 和一次性意图的消费走这里。
function replaceContext(boot, page, context, unlock) {
  check(object(context));
  return writeEntry(boot, page, (current) => released({ ...current, context }, unlock));
}

// 条目经浏览器前进后退进入：锁住侧栏（见 writeEntry），F5 后锁仍在条目上。captured 是这一条目在节流窗口里
// 还没写进去的快照（{ context?, scroll? }），一并写入；视口此时还是离开的那一页，不取当前视口。返回写入后的条目。
function lockSidebar(page, captured) {
  const entry = {
    ...page,
    ...(captured.context === undefined ? {} : { context: captured.context }),
    ...(captured.scroll === undefined ? {} : { scroll: captured.scroll }),
    sidebar_locked: true,
  };
  history.replaceState({ workbench: entry }, '', location.href);
  return entry;
}

// 侧栏记忆的唯一写口：页面主读已落定、页面允许发布时由壳层调用，entry 是刚写好的当前条目。锁住的条目和没固定的跨页钻取
// （foreign）一律不写。只存声明过滤后的 keep + pin 子集；条目带着 entry 键时滚动位置属于钻取态，不记，回到普通态从顶部开始。
// 记下发布的视图：计划中心三个页签共用一个槽位，滚动位置只在回到同一页签时恢复。
function publishSidebar(boot, entry) {
  if (entry.sidebar_locked) return;
  const projection = sidebarProjection(boot, entry.view, entry.context);
  if (projection.foreign) return;
  const pages = sidebarPages();
  pages[sidebarSlot(entry.view)] = {
    view: entry.view,
    context: projection.kept,
    owner: owner(entry),
    ...(projection.entry ? {} : { scroll: entry.scroll }),
  };
  writeSidebarPages(pages);
}

// 离开页的严格祖先链（从它的 return_to 起，不含它自己）里有没有 target 页的这一页面状态：带上下文回到其中任何一层都是页内返回
// （「返回历史走势」这类根返回入口在任意钻取深度都由这里认出）。不带 context 的返回信封回到目标页自己的记忆，是链的最后一层。
function returnsTo(context, target, supplied) {
  for (let back = context.return_to; back !== undefined && own(back, 'context'); back = back.context.return_to) {
    if (back.view === target && same(back.context, supplied)) return true;
  }
  return false;
}

// 推一个新历史条目；离开的条目由壳层先写好（rememberHistory，必要时 publishSidebar）。
// 页内返回：returnBack 为真，或者带着上下文回到离开页严格祖先链上的某一层（returnsTo）。返回、跨页钻取进入的条目锁住侧栏
// （见 writeEntry），resumed 仍为 false。
// 返回滚动栈 return_scrolls 与返回链 return_to 同形：第 d 项是从深度 d 下钻到 d + 1 时离开那一页的滚动位置。
// 下钻一层压入离开页的位置（冷深链等没记下祖先位置的层先按顶部补齐到离开页的深度）；同一层带着同一个 return_to 切页签或往下
// 转送原样继承；返回到深度 d 恢复第 d 项并截断到 d 项（逐级返回和直接回到根入口同一规则）。
function navigate(boot, page, target, supplied, preferSaved = false, returnBack = false) {
  check(own(boot.titles, target) && (supplied === undefined || object(supplied)));
  const leaving = read(boot);
  check(leaving.view === page.view && leaving.key === page.key);
  // 不带上下文（侧栏）或明确优先恢复时，目标页整份回到它在本标签页的侧栏记忆（范围、专题、表格、选择、滚动），
  // 传入的上下文只用于第一次进入；把当前页的范围、专题混进目标页记住的表格会拼出读不通的组合。
  const saved = supplied === undefined || preferSaved ? sidebarPages()[sidebarSlot(target)] : undefined,
    resume = saved !== undefined;
  const context = resume ? saved.context : supplied === undefined ? {} : supplied;
  admit(boot, target, context);
  const returning = !resume && supplied !== undefined && (returnBack || returnsTo(leaving.context, target, supplied));
  const stack = leaving.return_scrolls === undefined ? [] : leaving.return_scrolls;
  const depth = returnDepth(context),
    leavingDepth = returnDepth(leaving.context);
  const scroll = resume
    ? saved.view === target && saved.scroll !== undefined
      ? saved.scroll
      : TOP
    : returning && depth < stack.length
      ? stack[depth]
      : TOP;
  const scrolls = returning
    ? stack.slice(0, depth)
    : depth === leavingDepth + 1
      ? stack.concat(Array(leavingDepth - stack.length).fill(TOP), [leaving.scroll])
      : depth === leavingDepth && depth > 0 && same(context.return_to, leaving.context.return_to)
        ? stack
        : [];
  const next = {
    view: target,
    context,
    key: page.key + 1,
    boot_id: bootInstanceId,
    uid: ++nextEntryUid,
    scroll,
    ...(returning || (!resume && supplied !== undefined && drilling(boot, target, context))
      ? { sidebar_locked: true }
      : {}),
    ...(depth > 0 && scrolls.length ? { return_scrolls: scrolls } : {}),
  };
  history.pushState({ workbench: next }, '', href(boot, target));
  return { ...next, resumed: resume };
}

// 条目记下了这个滚动容器的位置：恢复后这一容器的视口归壳层，页面不再为入口焦点再滚它。初次进入（read() 不带 scroll）
// 和新导航（TOP）都没记下任何容器。
function savedScroll(page, key) {
  return page.scroll !== undefined && own(page.scroll.containers, key);
}

// 恢复条目记下的滚动位置：主滚动区 page-content（未记时归零到顶部）与各 data-wb-scroll-key 容器逐个写回，直到全部就绪、用户先动手
// （滚轮、触摸、按键、按下指针）或 3 秒上限（只防读取挂死）。pending() 说明页面还有没读完的数据（query.js 的 hasPendingReads）。
// 一个目标到了记下的位置当帧就绪。读取在途时，内容还不够长宽、或还没挂进页面的容器一律接着等，不按夹断结案，也不累计可达范围的
// 稳定帧（已累计的清零，容器中途卸载同样清零）；读取全部落定后可达范围连续两帧没变，内容不够长宽的按夹到可达最远处就绪，
// 读取落定两帧后仍没挂进页面的容器（空结果、读取失败、折叠的区块）这一轮不渲染，不再等。
const SETTLE_FRAMES = 2,
  RESTORE_LIMIT = 3000;
function restore(page, pending, done) {
  const scroll = page.scroll === undefined ? TOP : page.scroll,
    started = performance.now();
  let frame = 0,
    stopped = false,
    idleFrames = 0;
  const extents = {};
  function stop() {
    if (stopped) return false;
    stopped = true;
    cancelAnimationFrame(frame);
    ['wheel', 'touchstart', 'keydown', 'pointerdown'].forEach((name) => window.removeEventListener(name, finish, true));
    return true;
  }
  function finish() {
    if (stop()) done();
  }
  function dispose() {
    stop();
  }
  function settled(key, target, actual, extent, idle) {
    if (Math.abs(actual[0] - target[0]) <= 1 && Math.abs(actual[1] - target[1]) <= 1) return true;
    if (!idle) {
      delete extents[key];
      return false;
    }
    const previous = extents[key];
    const frames =
      previous && previous.extent[0] === extent[0] && previous.extent[1] === extent[1] ? previous.frames + 1 : 1;
    extents[key] = { extent, frames };
    return (
      frames >= SETTLE_FRAMES &&
      Math.abs(actual[0] - Math.min(target[0], extent[0])) <= 1 &&
      Math.abs(actual[1] - Math.min(target[1], extent[1])) <= 1
    );
  }
  function settleNode(key, node, left, top, idle) {
    node.scrollLeft = left;
    node.scrollTop = top;
    const extent = [
      Math.max(0, node.scrollWidth - node.clientWidth),
      Math.max(0, node.scrollHeight - node.clientHeight),
    ];
    return settled(key, [left, top], [node.scrollLeft, node.scrollTop], extent, idle);
  }
  function apply() {
    if (stopped) return;
    const idle = !pending();
    idleFrames = idle ? idleFrames + 1 : 0;
    const main = document.querySelector('.main-content');
    const mounted = {};
    scrollContainers(main).forEach((node) => {
      mounted[node.getAttribute('data-wb-scroll-key')] = node;
    });
    let reached = true;
    if (own(mounted, PAGE_SCROLL_KEY) && !own(scroll.containers, PAGE_SCROLL_KEY)) {
      if (!settleNode('pane:' + PAGE_SCROLL_KEY, mounted[PAGE_SCROLL_KEY], 0, 0, idle)) reached = false;
    }
    Object.keys(scroll.containers).forEach((key) => {
      const [left, top] = scroll.containers[key];
      if (own(mounted, key)) {
        if (!settleNode('pane:' + key, mounted[key], left, top, idle)) reached = false;
      } else {
        delete extents['pane:' + key];
        if ((left > 1 || top > 1) && idleFrames < SETTLE_FRAMES) reached = false;
      }
    });
    if (reached || performance.now() - started >= RESTORE_LIMIT) finish();
    else frame = requestAnimationFrame(apply);
  }
  ['wheel', 'touchstart', 'keydown', 'pointerdown'].forEach((name) => window.addEventListener(name, finish, true));
  frame = requestAnimationFrame(() => {
    frame = requestAnimationFrame(apply);
  });
  return dispose;
}

// Continuous scrolling used to call history.replaceState on every animation frame; Chrome rate-limits that call and
// silently drops the excess writes. One trailing write per `delay` keeps the remembered position fresh, and flush()
// writes once more before the page is hidden.
function scrollMemory(save, delay = 200) {
  let timer = 0;
  function cancel() {
    if (timer) {
      clearTimeout(timer);
      timer = 0;
    }
  }
  function schedule() {
    if (!timer)
      timer = setTimeout(() => {
        timer = 0;
        save();
      }, delay);
  }
  function flush() {
    cancel();
    save();
  }
  return { schedule, flush, cancel };
}

const GUARD_HISTORY_TIMEOUT = 400;

function guardHistory(boot, { hasDirty, confirmLeave, cancelLeave, onRestore, onError }) {
  const slotLocks = new Set();
  let accepted,
    pending = null,
    slotReturn = null,
    timer = 0,
    disposed = false;
  function clearTimer() {
    if (timer) {
      clearTimeout(timer);
      timer = 0;
    }
  }
  function armTimer(token, onTimeout) {
    clearTimer();
    timer = setTimeout(() => {
      timer = 0;
      if (disposed || (pending !== token && slotReturn !== token)) return;
      onTimeout(token);
    }, GUARD_HISTORY_TIMEOUT);
  }
  function capture(page = read(boot)) {
    return { page, state: history.state, url: location.href };
  }
  function sync() {
    if (!pending && !slotLocks.size && !slotReturn) accepted = capture();
  }
  sync();
  function restoreAccepted() {
    clearTimer();
    pending = null;
    history.replaceState(accepted.state, '', accepted.url);
  }
  function recover(error) {
    restoreAccepted();
    onError(error);
  }
  function accept(page) {
    clearTimer();
    pending = null;
    accepted = capture(page);
    onRestore(page);
  }
  function finishReplay(entry) {
    clearTimer();
    try {
      history.replaceState(entry.state, '', entry.url);
      accept(entry.target);
    } catch (error) {
      recover(error);
    }
  }
  function expireSlotReturn(token) {
    if (slotReturn !== token) return;
    clearTimer();
    slotReturn = null;
    onError(failure('维护期间页面历史归位超时，未切换当前页面。'));
  }
  function startSlotReturn() {
    const token = {};
    slotReturn = token;
    armTimer(token, expireSlotReturn);
  }
  function lockCurrentSlot() {
    if (disposed) return () => {};
    const token = {};
    const wasLocked = slotLocks.size > 0;
    slotLocks.add(token);
    if (!wasLocked) {
      const returningToAccepted = Boolean(
        pending && (pending.phase === 'return' || (pending.phase === 'confirm' && timer !== 0)),
      );
      if (pending) {
        clearTimer();
        pending = null;
      }
      if (cancelLeave) cancelLeave();
      if (returningToAccepted && !slotReturn) startSlotReturn();
    }
    return () => {
      slotLocks.delete(token);
    };
  }
  function confirm(entry) {
    clearTimer();
    entry.phase = 'confirm';
    Promise.resolve()
      .then(() => {
        if (disposed || pending !== entry || slotLocks.size > 0) return false;
        return confirmLeave();
      })
      .then((allowed) => {
        if (disposed || pending !== entry || slotLocks.size > 0) return;
        if (!allowed) {
          clearTimer();
          pending = null;
          return;
        }
        entry.phase = 'replay';
        armTimer(entry, finishReplay);
        history.go(entry.delta);
      })
      .catch((error) => {
        if (!disposed && pending === entry && slotLocks.size === 0) recover(error);
      });
  }
  function handleLockedPop() {
    let target;
    try {
      target = read(boot);
    } catch (error) {
      if (slotReturn) {
        clearTimer();
        slotReturn = null;
      }
      onError(error);
      return;
    }
    const delta = accepted.page.key - target.key;
    if (slotReturn) {
      if (delta === 0) {
        clearTimer();
        slotReturn = null;
      }
      return;
    }
    if (delta === 0) return;
    startSlotReturn();
    history.go(delta);
  }
  function pop() {
    if (disposed) return;
    if (slotLocks.size > 0 || slotReturn) {
      handleLockedPop();
      return;
    }
    try {
      const target = read(boot),
        delta = target.key - accepted.page.key;
      if (pending) {
        if (pending.phase === 'replay') {
          if (target.key === pending.target.key && location.href === pending.url) accept(target);
          else finishReplay(pending);
          return;
        }
        if (target.key === accepted.page.key && location.href === accepted.url) {
          clearTimer();
          if (pending.phase === 'return') confirm(pending);
          return;
        }
        if (pending.phase === 'confirm' && !timer && delta !== 0) {
          armTimer(pending, restoreAccepted);
          history.go(-delta);
          return;
        }
        restoreAccepted();
        return;
      }
      if (delta === 0 && location.href === accepted.url) return;
      if (!hasDirty()) {
        accept(target);
        return;
      }
      check(delta !== 0);
      pending = { phase: 'return', delta, target, state: history.state, url: location.href };
      armTimer(pending, restoreAccepted);
      history.go(-delta);
    } catch (error) {
      recover(error);
    }
  }
  window.addEventListener('popstate', pop);
  return {
    sync,
    lockCurrentSlot,
    busy: () => Boolean(pending || slotLocks.size || slotReturn),
    dispose: () => {
      disposed = true;
      clearTimer();
      pending = null;
      slotReturn = null;
      slotLocks.clear();
      window.removeEventListener('popstate', pop);
    },
  };
}

const WorkbenchNavigation = {
  PLAN_CENTER,
  read,
  readPage,
  href,
  helpUrl,
  rememberHistory,
  replaceContext,
  lockSidebar,
  publishSidebar,
  navigate,
  restore,
  savedScroll,
  title,
  historyView,
  variant,
  admit,
  sidebarProjection,
  hasEntry,
  origin,
  same,
  owner,
  guardHistory,
  scrollMemory,
  captureScroll,
};
export {
  PLAN_CENTER,
  read,
  readPage,
  href,
  helpUrl,
  rememberHistory,
  replaceContext,
  lockSidebar,
  publishSidebar,
  navigate,
  restore,
  savedScroll,
  title,
  historyView,
  variant,
  admit,
  sidebarProjection,
  hasEntry,
  origin,
  same,
  owner,
  guardHistory,
  scrollMemory,
  captureScroll,
  WorkbenchNavigation,
};
export default WorkbenchNavigation;
