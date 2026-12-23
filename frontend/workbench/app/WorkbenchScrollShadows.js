// 工作台表格框 .wb-table-frame 的横向溢出与固定列状态。shell/main.jsx 在工作区根上 attach 一次，21-table-frame.css 据此出样式：
// - data-overflow-left / data-overflow-right：左 / 右还有滚出可视区的内容；滚动、尺寸变化与子树变化时刷新。
// - data-sticky-release：只写在 data-sticky-actions 表框上。首行表头里贴左的键列（th.wb-col-key，可以有多道）与贴右的操作列
//   （th.wb-col-actions）把中间业务列的可视宽挤到不足 MIN_READABLE_MIDDLE 时，"right" 先释放操作列，仍不够则 "both" 连键列一起释放；
//   没有横向溢出时不释放。右侧详情抽屉（.wb-detail）只有 --wb-detail-w 宽，抽屉里的表格框恒为 "both"。
//   被释放的列随表格横滚，那一侧的溢出改由表框内侧边缘阴影提示。
//   释放只改固定列的定位，不改列宽与滚动宽度；判据又只看列宽与表框可视宽，所以释放之后不会因为自身变化又恢复。
//   列宽随拖宽列、换列或表框变宽变窄而变：尺寸观察覆盖表框、表格与首行固定列表头，子树变化时重新挑观察对象；纯滚动只刷新溢出标记，不重测列宽。
const SELECTOR = '.wb-table-frame',
  RELEASE = 'data-sticky-release',
  EPSILON = 1,
  MIN_READABLE_MIDDLE = 160;
const KEY_HEADS = ':scope > table > thead > tr:first-child > th.wb-col-key';
const ACTION_HEADS = ':scope > table > thead > tr:first-child > th.wb-col-actions';

function flag(frame, name, on) {
  if (on) {
    if (!frame.hasAttribute(name)) frame.setAttribute(name, '');
  } else if (frame.hasAttribute(name)) frame.removeAttribute(name);
}

function update(frame) {
  const hidden = frame.scrollWidth - frame.clientWidth - frame.scrollLeft;
  flag(frame, 'data-overflow-left', frame.scrollLeft > EPSILON);
  flag(frame, 'data-overflow-right', hidden > EPSILON);
}

const widthOf = (heads) => heads.reduce((sum, th) => sum + th.getBoundingClientRect().width, 0);

// 中间业务列分到的可视宽 = 表框可视宽 − 仍贴边的固定列宽；返回要写的 data-sticky-release，null 表示左右都保持贴边。
// 没有操作列时 room 本身就是中间可视宽：够宽在第一道判断已返回 null，走到最后一行必然是 "both"。
function releaseOf(frame, keys, actions) {
  if (frame.scrollWidth - frame.clientWidth <= EPSILON) return null;
  const room = frame.clientWidth - widthOf(keys);
  if (room - widthOf(actions) >= MIN_READABLE_MIDDLE) return null;
  return room >= MIN_READABLE_MIDDLE ? 'right' : 'both';
}

// 中间业务列当前可读宽（已按 data-sticky-release 扣减仍贴边的固定列宽）对应的横滚步长：保留少量重叠，绝不超过中间可见宽。
function scrollStep(frame) {
  const release = frame.hasAttribute('data-sticky-actions') ? frame.getAttribute(RELEASE) : 'both';
  const stickyLeft = release === 'both' ? 0 : widthOf(Array.from(frame.querySelectorAll(KEY_HEADS)));
  const stickyRight =
    release === 'right' || release === 'both' ? 0 : widthOf(Array.from(frame.querySelectorAll(ACTION_HEADS)));
  const middle = Math.max(0, frame.clientWidth - stickyLeft - stickyRight);
  if (middle <= 0) return 0;
  return Math.min(middle, Math.max(40, Math.floor(middle * 0.85)));
}

function setRelease(frame, value) {
  if (value === null) frame.removeAttribute(RELEASE);
  else if (frame.getAttribute(RELEASE) !== value) frame.setAttribute(RELEASE, value);
}

function frames(node) {
  if (node.nodeType !== 1) return [];
  const found = node.matches(SELECTOR) ? [node] : [];
  return found.concat(Array.from(node.querySelectorAll(SELECTOR)));
}

function attach(container) {
  const registered = new Map();
  const resize = new ResizeObserver((entries) => {
    const touched = new Set();
    for (const entry of entries) {
      const tracked = registered.get(entry.target.closest(SELECTOR));
      if (tracked) touched.add(tracked);
    }
    touched.forEach((tracked) => tracked.refresh());
  });
  const register = (frame) => {
    if (registered.has(frame)) return;
    const sticky = frame.hasAttribute('data-sticky-actions'),
      drawer = sticky && frame.closest('.wb-detail') !== null,
      measured = sticky && !drawer;
    let observed = [],
      keys = [],
      actions = [];
    const scroll = () => update(frame);
    const refresh = () => {
      update(frame);
      if (measured) setRelease(frame, releaseOf(frame, keys, actions));
    };
    // 尺寸观察对象：表格（不是表格的内容取首个子元素）与首行固定列表头；子树变化后按当前 DOM 换掉增减的那几个。
    const sync = () => {
      if (measured) {
        keys = Array.from(frame.querySelectorAll(KEY_HEADS));
        actions = Array.from(frame.querySelectorAll(ACTION_HEADS));
      }
      const content = frame.querySelector('table') || frame.firstElementChild;
      const next = (content ? [content] : []).concat(keys, actions);
      observed.filter((node) => !next.includes(node)).forEach((node) => resize.unobserve(node));
      next.filter((node) => !observed.includes(node)).forEach((node) => resize.observe(node));
      observed = next;
      refresh();
    };
    frame.addEventListener('scroll', scroll, { passive: true });
    resize.observe(frame);
    if (drawer) frame.setAttribute(RELEASE, 'both');
    registered.set(frame, {
      refresh,
      sync,
      dispose() {
        frame.removeEventListener('scroll', scroll);
        resize.unobserve(frame);
        observed.forEach((node) => resize.unobserve(node));
        frame.removeAttribute('data-overflow-left');
        frame.removeAttribute('data-overflow-right');
        frame.removeAttribute(RELEASE);
      },
    });
    sync();
  };
  const unregister = (frame) => {
    const tracked = registered.get(frame);
    if (tracked) {
      tracked.dispose();
      registered.delete(frame);
    }
  };
  const mutations = new MutationObserver((records) => {
    const touched = new Set();
    for (const record of records) {
      record.removedNodes.forEach((node) => frames(node).forEach(unregister));
      record.addedNodes.forEach((node) => frames(node).forEach(register));
      const host = record.target.closest(SELECTOR);
      if (registered.has(host)) touched.add(host);
    }
    // 同一批记录里后面的记录可能已把前面碰到的表格框移除，按框重新取登记项。
    touched.forEach((frame) => {
      const tracked = registered.get(frame);
      if (tracked) tracked.sync();
    });
  });
  frames(container).forEach(register);
  mutations.observe(container, { childList: true, subtree: true });
  return () => {
    mutations.disconnect();
    Array.from(registered.keys()).forEach(unregister);
    resize.disconnect();
  };
}

const WorkbenchScrollShadows = Object.freeze({ attach, scrollStep });
export { attach, scrollStep, WorkbenchScrollShadows };
export default WorkbenchScrollShadows;
