import { attrSelector, timelineZoomStep } from './GanttPresentation.js';
import APSResourceAPI from './resource-api.js';
import C from './resource-contract.js';
import React from './shared/runtime/react.js';
import { useQuery } from './shared/session/query.js';
import { WorkbenchIcon as Icon, transferIcons } from './shared/ui/icons.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import { WorkbenchError } from './WorkbenchReferences.jsx';

const Search = React.forwardRef(function Search({ className = '', ...props }, ref) {
  const generated = React.useId(),
    id = props.id || generated;
  return (
    <label htmlFor={id} className={'search wb-search ' + className}>
      <Icon name="search" />
      <input {...props} ref={ref} id={id} type="search" />
    </label>
  );
});
// The Button activated most recently. A busy commit may disable (and Chrome then blurs) a launcher before the dialog
// it asked for opens, so Modal falls back to this element when focus has already dropped to <body>.
let launcher = null;
// 只有悬浮提示的禁用原因还需让键盘用户聚焦读取。
const Button = React.forwardRef(function Button(
  { icon, transfer, children, reason, reasonDisplay = 'inline', busy, className = 'btn', onClick, ...props },
  ref,
) {
  const reasonId = React.useId(),
    inlineReason = reason && reasonDisplay === 'inline',
    disabled = busy || props.disabled || Boolean(inlineReason),
    blocked = reason && !disabled;
  const iconName = transfer ? transferIcons[transfer] : icon;
  const title = reason || props.title || (typeof children === 'string' ? children : props['aria-label']);
  const classes = new Set(className.split(/\s+/));
  if (classes.has('primary')) classes.add('wb-action').add('wb-primary');
  if (transfer) classes.add('wb-action');
  if (iconName && children == null) classes.add('wb-icon-only');
  function activate(event) {
    if (blocked) {
      event.preventDefault();
      return;
    }
    launcher = event.currentTarget;
    if (onClick) onClick(event);
  }
  const button = (
    <button
      {...props}
      ref={ref}
      type={props.type || 'button'}
      className={Array.from(classes).join(' ')}
      disabled={disabled}
      aria-disabled={blocked || undefined}
      onClick={activate}
      title={title}
      aria-busy={busy || undefined}
      aria-describedby={[props['aria-describedby'], reason && reasonId].filter(Boolean).join(' ') || undefined}
    >
      {iconName && <Icon name={busy ? 'loader' : iconName} />}
      {children}
      {reason && !inlineReason && (
        <span id={reasonId} hidden>
          {reason}
        </span>
      )}
    </button>
  );
  if (!inlineReason) return button;
  return (
    <span className="wb-button-reason">
      {button}
      <span id={reasonId} className="wb-reason" role="status">
        {reason}
      </span>
    </span>
  );
});
// excludePaths 是页面上已经就地标红的输入框路径：这些项的文案不在总错误框里重复。
const ErrorBox = React.forwardRef(function ErrorBox({ error, excludePaths = [] }, ref) {
  if (!error) return null;
  const all = C.fieldErrors(error),
    fields = all.filter((row) => !excludePaths.includes(row.path));
  const hideMessage = all.some((row) => excludePaths.includes(row.path) && row.message === error.message);
  return <WorkbenchError ref={ref} error={error} fields={fields} hideMessage={hideMessage} />;
});
// 带标签的输入框按 path 认领字段错误（resource-contract.fieldMessages）；没有 path 的字段不认领。
function Field({ label, path, error, required, full, hint, children }) {
  const generated = React.useId(),
    child = React.Children.only(children),
    id = child.props.id || generated;
  const messages = path === undefined ? [] : C.fieldMessages(C.fieldErrors(error), path);
  const describedBy = [child.props['aria-describedby'], hint && id + '-hint', messages.length && id + '-error']
    .filter(Boolean)
    .join(' ');
  return (
    <div className={'field wb-field' + (full ? ' full' : '') + (messages.length ? ' err' : '')} data-field-path={path}>
      <label htmlFor={id}>
        {label}
        {required && (
          <span className="req" aria-hidden="true">
            *
          </span>
        )}
      </label>
      {React.cloneElement(child, {
        id,
        'aria-required': required || child.props['aria-required'] || undefined,
        'aria-label': child.props['aria-label'] || (typeof label === 'string' ? label : undefined),
        'aria-invalid': messages.length ? true : child.props['aria-invalid'],
        'aria-describedby': describedBy || undefined,
      })}
      {hint && (
        <span id={id + '-hint'} className="fhint">
          {hint}
        </span>
      )}
      {messages.length > 0 && (
        <span id={id + '-error'} className="wb-field-error">
          {messages.join(' ')}
        </span>
      )}
    </div>
  );
}
// 表格格子、行内勾选这类没有标签外框的输入框：同样按 path 认领字段错误，标红并把文案写在框后。
function FieldCell({ path, error, children }) {
  const generated = React.useId(),
    child = React.Children.only(children),
    id = child.props.id || generated;
  const messages = C.fieldMessages(C.fieldErrors(error), path);
  if (!messages.length) return React.cloneElement(child, { id });
  return (
    <>
      {React.cloneElement(child, {
        id,
        'data-field-path': child.props['data-field-path'] || path,
        'aria-invalid': true,
        'aria-describedby': [child.props['aria-describedby'], id + '-error'].filter(Boolean).join(' '),
      })}
      <span id={id + '-error'} className="wb-field-error">
        {messages.join(' ')}
      </span>
    </>
  );
}
const REVEAL_MARGIN = 16;
const revealedErrors = new WeakSet();
const modalChangeListeners = new Set();

function openAncestorDetails(node, boundary) {
  for (let parent = node && node.parentElement; parent && parent !== document.body; parent = parent.parentElement) {
    if (parent.tagName === 'DETAILS' && !parent.open) parent.open = true;
    if (boundary && parent === boundary) break;
  }
}
function isScrollableY(node) {
  if (!node || node.nodeType !== 1) return false;
  const style = getComputedStyle(node);
  if (!/(auto|scroll|overlay)/.test(style.overflowY)) return false;
  return node.scrollHeight > node.clientHeight + 1;
}
function visibleBounds(nodes) {
  let top = Infinity,
    bottom = -Infinity;
  for (const node of nodes) {
    if (!node || !node.isConnected) continue;
    const rect = node.getBoundingClientRect();
    if (rect.width <= 0 && rect.height <= 0) continue;
    if (rect.top < top) top = rect.top;
    if (rect.bottom > bottom) bottom = rect.bottom;
  }
  return top < bottom ? { top, bottom } : null;
}
function stickyHeaderBottom(start, target, viewTop, viewBottom) {
  const table = start.closest('table');
  if (!table || !target.contains(table) || start.closest('thead')) return null;
  for (let parent = table.parentElement; parent && parent !== target; parent = parent.parentElement) {
    const style = getComputedStyle(parent);
    if (/(auto|scroll|overlay|hidden)/.test(style.overflowY) || /(auto|scroll|overlay|hidden)/.test(style.overflowX)) {
      return null;
    }
  }
  let bottom = -Infinity;
  for (const child of table.children) {
    if (child.tagName !== 'THEAD') continue;
    const candidates = [child];
    for (const row of child.rows) {
      for (const cell of row.cells) {
        if (cell.tagName === 'TH') candidates.push(cell);
      }
    }
    for (const node of candidates) {
      const style = getComputedStyle(node);
      if (style.position !== 'sticky' || style.top === 'auto') continue;
      const box = node.getBoundingClientRect();
      if (box.width <= 0 || box.height <= 0 || box.bottom <= viewTop || box.top >= viewBottom) continue;
      const topOffset = parseFloat(style.top);
      const effectiveBottom =
        Number.isFinite(topOffset) && box.top > viewTop + topOffset + 1 ? viewTop + topOffset + box.height : box.bottom;
      if (effectiveBottom > bottom) bottom = effectiveBottom;
    }
  }
  return bottom > viewTop ? bottom : null;
}
function scrollNodesIntoSafeView(nodes, stopModalRoot) {
  const rect = visibleBounds(nodes);
  if (!rect) return false;
  const start = nodes.find((node) => node && node.isConnected);
  if (!start) return false;
  const rootScroller = document.scrollingElement || document.documentElement;
  for (let container = start.parentElement; container; container = container.parentElement) {
    const isRoot = container === rootScroller || container === document.documentElement || container === document.body;
    if (stopModalRoot && isRoot) break;
    const target = isRoot ? rootScroller : container;
    const rootHeight = isRoot ? rootScroller.clientHeight || innerHeight : 0;
    const scrollable = isRoot ? rootScroller.scrollHeight > rootHeight + 1 : isScrollableY(container);
    if (scrollable) {
      const style = getComputedStyle(target);
      const padTop = Math.max(REVEAL_MARGIN, parseFloat(style.scrollPaddingTop) || 0);
      const padBottom = Math.max(REVEAL_MARGIN, parseFloat(style.scrollPaddingBottom) || 0);
      const viewTop = isRoot ? 0 : target.getBoundingClientRect().top + target.clientTop;
      const viewBottom = isRoot ? rootHeight : viewTop + target.clientHeight;
      const stickyBottom = stickyHeaderBottom(start, target, viewTop, viewBottom);
      const safeTop = Math.max(viewTop + padTop, stickyBottom === null ? -Infinity : stickyBottom + REVEAL_MARGIN);
      const safeBottom = viewBottom - padBottom;
      const span = rect.bottom - rect.top;
      let delta = 0;
      if (span >= safeBottom - safeTop) delta = rect.top - safeTop;
      else if (rect.bottom > safeBottom) delta = rect.bottom - safeBottom;
      else if (rect.top < safeTop) delta = rect.top - safeTop;
      if (Math.abs(delta) > 0.05) {
        const step = delta < 0 ? Math.floor(delta) : Math.ceil(delta);
        const before = target.scrollTop;
        target.scrollTop = before + step;
        const moved = target.scrollTop - before;
        rect.top -= moved;
        rect.bottom -= moved;
      }
    }
    if (stopModalRoot && container === stopModalRoot) break;
    if (isRoot) break;
  }
  return true;
}
function invalidControlUsable(node) {
  return (
    node &&
    node.isConnected &&
    !node.matches(':disabled') &&
    !node.closest('[hidden],[inert],[aria-hidden="true"],.wb-pager,.wb-control-popup')
  );
}
function isFocusableControl(node) {
  return invalidControlUsable(node) && node.matches(FOCUSABLE_SELECTOR) && node.tabIndex >= 0 && isFocusVisible(node);
}
function resolveFocusableFromNode(node) {
  if (!node || !node.isConnected || node.closest('[hidden],[inert],[aria-hidden="true"],.wb-pager,.wb-control-popup')) {
    return null;
  }
  if (node.getAttribute('role') === 'group') {
    return focusableItems(node).find(invalidControlUsable) || null;
  }
  return isFocusableControl(node) ? node : null;
}
function collectFieldDescriptions(sources, container) {
  const found = new Set();
  for (const source of sources) {
    if (!source || !source.getAttribute) continue;
    const ids = (source.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean);
    for (const id of ids) {
      const note = document.getElementById(id);
      if (note && note.classList.contains('wb-field-error') && !note.closest('[hidden],[inert],[aria-hidden="true"]')) {
        found.add(note);
      }
    }
  }
  if (!found.size && container) {
    for (const note of container.querySelectorAll('.wb-field-error')) {
      if (!note.closest('[hidden],[inert],[aria-hidden="true"]')) {
        found.add(note);
        break;
      }
    }
  }
  return Array.from(found);
}
function pickFieldTarget(holder, scope) {
  openAncestorDetails(holder, scope);
  const invalidNodes =
    holder.getAttribute('aria-invalid') === 'true'
      ? [holder]
      : Array.from(holder.querySelectorAll('[aria-invalid="true"]'));
  for (const node of invalidNodes) {
    const control = resolveFocusableFromNode(node);
    if (control) {
      return { control, nodes: [control, ...collectFieldDescriptions([control, node, holder], holder)] };
    }
  }
  const fallbackControl = focusableItems(holder).find(invalidControlUsable) || null;
  if (fallbackControl) {
    return {
      control: fallbackControl,
      nodes: [fallbackControl, ...collectFieldDescriptions([fallbackControl, ...invalidNodes, holder], holder)],
    };
  }
  const notes = collectFieldDescriptions([...invalidNodes, holder], holder);
  return visibleBounds(notes) ? { control: null, nodes: notes } : null;
}
function findFieldTarget(scope, rows, allowInvalidFallback) {
  if (!scope || !scope.isConnected) return null;
  let noteFallback = null;
  for (const row of rows) {
    const candidates = row.path.includes('.') ? [row.path] : [row.path, 'relationships.' + row.path];
    for (const candidate of candidates) {
      const holders = scope.querySelectorAll(attrSelector('data-field-path', candidate));
      for (const holder of holders) {
        if (holder.closest('[hidden],[inert],[aria-hidden="true"],.wb-pager,.wb-control-popup')) continue;
        const hit = pickFieldTarget(holder, scope);
        if (!hit) continue;
        if (hit.control) return hit;
        if (!noteFallback) noteFallback = hit;
      }
    }
  }
  if (!rows.length && !allowInvalidFallback) return noteFallback;
  for (const node of scope.querySelectorAll('[aria-invalid="true"]')) {
    if (node.closest('[hidden],[inert],[aria-hidden="true"],.wb-pager,.wb-control-popup')) continue;
    openAncestorDetails(node, scope);
    const holder = node.closest('[data-field-path],.wb-field,td');
    const control = resolveFocusableFromNode(node);
    if (control) {
      return { control, nodes: [control, ...collectFieldDescriptions([control, node, holder], holder)] };
    }
    if (!noteFallback) {
      const notes = collectFieldDescriptions([node, holder], holder);
      if (visibleBounds(notes)) noteFallback = { control: null, nodes: notes };
    }
  }
  return noteFallback;
}
const FEEDBACK_SELECTOR = '.wb-error,[role="alert"],.wb-server-message[data-kind="error"],[data-saved-result]';
function hasFeedbackText(node) {
  for (let child = node.firstChild; child; child = child.nextSibling) {
    if (child.nodeType === 3 && child.nodeValue.trim()) return true;
    if (
      child.nodeType === 1 &&
      !child.matches('.wb-ref,[hidden],[aria-hidden="true"],[role="status"]') &&
      hasFeedbackText(child)
    ) {
      return true;
    }
  }
  return false;
}
function resolveFeedbackNodes(feedback, scope) {
  if (feedback && feedback.isConnected && !feedback.closest('[hidden],[inert],[aria-hidden="true"]')) {
    if (feedback.matches('.wb-ref')) return null;
    openAncestorDetails(feedback, scope || null);
    if (feedback.matches(FEEDBACK_SELECTOR)) return visibleBounds([feedback]) ? [feedback] : null;
    const inner = Array.from(feedback.querySelectorAll(FEEDBACK_SELECTOR)).find(
      (node) => !node.closest('[hidden],[inert],[aria-hidden="true"]') && visibleBounds([node]),
    );
    if (inner) return [inner];
    if (hasFeedbackText(feedback) && visibleBounds([feedback])) return [feedback];
    return null;
  }
  if (!feedback && scope && scope.isConnected && !scope.closest('[hidden],[inert],[aria-hidden="true"]')) {
    const ownModal = scope.closest('[role="dialog"]');
    const banner = Array.from(scope.querySelectorAll('.wb-error')).find(
      (node) =>
        node.closest('[role="dialog"]') === ownModal &&
        !node.closest('[hidden],[inert],[aria-hidden="true"]') &&
        visibleBounds([node]),
    );
    if (banner) {
      openAncestorDetails(banner, scope);
      return [banner];
    }
  }
  return null;
}
// 本地提交校验失败的一次性触发信号：每次点击提交失败调用 trigger() 生成唯一对象身份，打字改草稿不重触发。
function useRevealSignal() {
  const [signal, setSignal] = React.useState(null);
  const trigger = React.useCallback((problem = null) => {
    const fields = C.fieldErrors(problem);
    setSignal(fields.length ? { fields, __localReveal: true } : { __localReveal: true });
  }, []);
  const clear = React.useCallback(() => setSignal(null), []);
  return React.useMemo(() => ({ signal, trigger, clear }), [signal, trigger, clear]);
}
// 共享表单错误一次性揭示：按原始失败事件身份（command.error / preview.error / useRevealSignal().signal）消费一次。
// 严禁传入渲染期 rewordFailure 新建的包装对象；背景与顶层 Modal 同挂同一错误时仅顶层可交互宿主消费。
function useFormErrorReveal({ error, scopeRef, feedbackRef, active = true }) {
  const list = (Array.isArray(error) ? error : [error]).filter((item) => item && typeof item === 'object');
  let targetError = null;
  for (let index = list.length - 1; index >= 0; index -= 1) {
    if (!revealedErrors.has(list[index])) {
      targetError = list[index];
      break;
    }
  }
  React.useEffect(() => {
    if (!active || !targetError || revealedErrors.has(targetError)) return;
    let listening = false;
    function attempt() {
      if (revealedErrors.has(targetError)) return 'done';
      // 模态框替换按钮时，先恢复焦点再定位本次失败。
      if (modalFocusQueued) return 'defer';
      const scope = scopeRef && scopeRef.current;
      const feedback = feedbackRef && feedbackRef.current;
      const host = (feedback && feedback.isConnected ? feedback : null) || (scope && scope.isConnected ? scope : null);
      if (!host || host.closest('[hidden],[inert],[aria-hidden="true"]')) return 'wait';
      const modal = topModal();
      if (modal && !modal.root.contains(host)) return 'defer';
      const stopModalRoot = modal ? modal.root : null;
      const rows = C.fieldErrors(targetError);
      const fieldHit = findFieldTarget(scope, rows, Boolean(targetError.__localReveal));
      if (fieldHit) {
        if (fieldHit.control) {
          scrollNodesIntoSafeView(fieldHit.nodes, stopModalRoot);
          fieldHit.control.focus({ preventScroll: true });
          if (document.activeElement === fieldHit.control) {
            revealedErrors.add(targetError);
            return 'done';
          }
          return 'wait';
        }
        if (scrollNodesIntoSafeView(fieldHit.nodes, stopModalRoot)) {
          revealedErrors.add(targetError);
          return 'done';
        }
      }
      const feedbackNodes = resolveFeedbackNodes(feedback, scope);
      if (feedbackNodes && scrollNodesIntoSafeView(feedbackNodes, stopModalRoot)) {
        revealedErrors.add(targetError);
        return 'done';
      }
      return 'wait';
    }
    const status = attempt();
    if (status === 'done') return;
    const onModalChange = () => {
      if (attempt() === 'done') {
        modalChangeListeners.delete(onModalChange);
        listening = false;
      }
    };
    if (status === 'defer') {
      modalChangeListeners.add(onModalChange);
      listening = true;
    }
    return () => {
      if (listening) modalChangeListeners.delete(onModalChange);
    };
  }, [active, targetError, scopeRef, feedbackRef]);
}
function Issues({ issues = [] }) {
  // The same message from several records reads once, with the record count; the records themselves are untouched.
  const rows = [];
  for (const issue of issues) {
    const text = typeof issue === 'string' ? issue : issue.message || '该记录存在待核对问题。';
    const row = rows.find((item) => item.text === text);
    if (row) row.count += 1;
    else rows.push({ text, count: 1 });
  }
  return rows.length ? (
    <div className="match-note wb-issues" role="status">
      {rows.map((row) => (
        <div key={row.text}>
          {row.text}
          {row.count > 1 && <span className="wb-issue-count">（{row.count} 条）</span>}
        </div>
      ))}
    </div>
  ) : null;
}
function Status({ kind, entity }) {
  const value = entity.status,
    tone = value === 'active' ? 'ok' : value === 'inactive' ? 'off' : 'warn';
  return (
    <span className={'pill wb-status ' + tone}>
      <span className="dot" />
      {C.statusLabel(kind, value)}
    </span>
  );
}
const ModalFocusParent = React.createContext(null),
  modalStack = [];
const FOCUSABLE_SELECTOR = 'button,input,select,textarea,a[href],summary,[tabindex]';
let modalFocusQueued = false,
  modalRestores = [];
let scrollLockCount = 0,
  releaseModalScroll = null;
function acquireScrollLock() {
  if (scrollLockCount === 0) document.documentElement.setAttribute('data-wb-scroll-lock', 'true');
  scrollLockCount += 1;
  let released = false;
  return () => {
    if (released) return;
    released = true;
    scrollLockCount -= 1;
    if (scrollLockCount === 0) document.documentElement.removeAttribute('data-wb-scroll-lock');
  };
}
function inClosedDetails(node) {
  for (let cur = node, parent = cur.parentElement; parent; cur = parent, parent = parent.parentElement) {
    if (parent.tagName !== 'DETAILS' || parent.open) continue;
    const isDisclosureSummary =
      cur.tagName === 'SUMMARY' &&
      Array.prototype.find.call(parent.children, (child) => child.tagName === 'SUMMARY') === cur;
    if (!isDisclosureSummary) return true;
  }
  return false;
}
function isFocusVisible(node) {
  return !!(
    node &&
    node.isConnected &&
    node.getClientRects().length &&
    !node.closest('[hidden],[inert],[aria-hidden="true"]') &&
    !['hidden', 'collapse'].includes(getComputedStyle(node).visibility) &&
    !inClosedDetails(node)
  );
}
function focusableItems(container) {
  return Array.from(container.querySelectorAll(FOCUSABLE_SELECTOR)).filter(
    (node) => node.tabIndex >= 0 && !node.matches(':disabled') && isFocusVisible(node),
  );
}
function hasScrollLockModal() {
  return modalStack.some(
    (entry) =>
      !entry.suspended &&
      entry.root &&
      entry.root.isConnected &&
      !entry.root.closest('[hidden],[inert],[aria-hidden="true"]'),
  );
}
function modalFocusable(node) {
  return isFocusVisible(node) && node.matches(FOCUSABLE_SELECTOR) && !node.matches(':disabled');
}
function topModal() {
  return modalStack
    .slice()
    .reverse()
    .find((entry) => !entry.suspended && isFocusVisible(entry.root));
}
function hasOpenModal() {
  return Boolean(topModal());
}
function modalItems(entry) {
  return focusableItems(entry.root);
}
function focusModal(entry, preferred) {
  const items = modalItems(entry);
  const field = items.find((node) => node.matches('input,select,textarea'));
  const target =
    [preferred, entry.last].find((node) => node !== entry.root && modalFocusable(node) && entry.root.contains(node)) ||
    field ||
    (entry.locked ? entry.root : items[0] || entry.root);
  if (document.activeElement !== target) target.focus();
}
function keepInModalBody(root, node) {
  if (!node || node === root || !root.contains(node)) return;
  const body = node.closest('.modal-body,.modal-b');
  if (!body || !root.contains(body)) return;
  const rect = node.getBoundingClientRect();
  const bounds = body.getBoundingClientRect();
  if (rect.top < bounds.top || rect.bottom > bounds.bottom) node.scrollIntoView({ block: 'nearest' });
}
function inheritOrigin(entry, restores) {
  const seen = new Set();
  let current = entry;
  while (current.origin[0]) {
    const replaced = restores.find((old) => old !== current && !seen.has(old) && old.root.contains(current.origin[0]));
    if (!replaced) break;
    seen.add(replaced);
    entry.origin = replaced.origin;
    if (entry.parent === replaced) entry.parent = replaced.parent;
    current = replaced;
  }
}
// Where a dialog's focus came from: the launcher (or the last activated Button once focus has already dropped to
// <body>) followed by its containers, nearest first and stopping before <body>. Captured while the launcher is mounted.
function focusOrigin() {
  const active = document.activeElement,
    start = active && active !== document.body ? active : launcher;
  launcher = null;
  const origin = [];
  for (let node = start; node && node !== document.body; node = node.parentElement) origin.push(node);
  return origin;
}
// Which node regains focus once dialogs close: the newest dialog's launcher, then each parent dialog's launcher. Outside
// any dialog a launcher React has since replaced yields to its nearest still-mounted container (the workspace panel
// carries tabindex="-1" for this), so keyboard focus never silently lands on <body>.
function restoreCandidate(entries, nested, focusable) {
  for (const entry of entries) {
    for (let item = entry; item; item = item.parent) {
      const node = (nested ? item.origin.slice(0, 1) : item.origin).find(focusable);
      if (node) return node;
    }
  }
  return null;
}
function syncModalFocus() {
  if (modalFocusQueued) return;
  modalFocusQueued = true;
  // React may clean up parents before children, or replay effects. Restore only after the commit settles.
  queueMicrotask(() => {
    modalFocusQueued = false;
    const restores = modalRestores.reverse();
    modalRestores = [];
    if (restores.length) {
      modalStack.forEach((entry) => inheritOrigin(entry, restores));
    }
    const top = topModal(),
      lockModal = hasScrollLockModal();
    if (lockModal && !releaseModalScroll) releaseModalScroll = acquireScrollLock();
    else if (!lockModal && releaseModalScroll) {
      const release = releaseModalScroll;
      releaseModalScroll = null;
      release();
    }
    if (top) {
      const unlocked = Boolean(top.justUnlocked);
      top.justUnlocked = false;
      const previous = restoreCandidate(restores, true, (node) => modalFocusable(node) && top.root.contains(node));
      const active = document.activeElement;
      if (previous || !top.root.contains(active) || !modalFocusable(active) || active === top.root) {
        focusModal(top, previous);
        keepInModalBody(top.root, document.activeElement);
      } else if (unlocked) {
        keepInModalBody(top.root, active);
      }
    } else {
      const previous = restoreCandidate(
        restores,
        false,
        (node) => modalFocusable(node) && !modalStack.some((entry) => entry.root.contains(node)),
      );
      if (previous) previous.focus();
    }
    if (modalChangeListeners.size) {
      Array.from(modalChangeListeners).forEach((listener) => listener());
    }
  });
}
function modalKeydown(event) {
  const entry = topModal();
  if (!entry || event.defaultPrevented) return;
  if (
    event.key === 'Escape' &&
    event.target.closest &&
    event.target.closest('[data-wb-table-filter],.wb-control-popup')
  )
    return;
  if (event.key === 'Escape') {
    event.preventDefault();
    event.stopPropagation();
    if (!entry.locked) entry.close();
  }
  if (event.key === 'Tab') {
    const items = modalItems(entry),
      start = items[0] || entry.root,
      end = items[items.length - 1] || entry.root;
    if (
      event.shiftKey &&
      (document.activeElement === start ||
        document.activeElement === entry.root ||
        !entry.root.contains(document.activeElement))
    ) {
      event.preventDefault();
      end.focus();
    } else if (
      !event.shiftKey &&
      (document.activeElement === end ||
        document.activeElement === entry.root ||
        !entry.root.contains(document.activeElement))
    ) {
      event.preventDefault();
      start.focus();
    }
  }
}
function retainModalFocus(event) {
  const entry = topModal();
  if (!entry) return;
  if (entry.root.contains(event.target)) {
    if (event.target !== entry.root) entry.last = event.target;
  } else focusModal(entry);
}
function mountModal(entry) {
  // Portal descendants retain React ancestry even when their DOM is outside the parent dialog.
  const index = modalStack.findIndex((item) => {
    for (let parent = item.parent; parent; parent = parent.parent) if (parent === entry) return true;
    return false;
  });
  modalStack.splice(index < 0 ? modalStack.length : index, 0, entry);
  if (modalStack.length === 1) {
    document.addEventListener('keydown', modalKeydown);
    document.addEventListener('focusin', retainModalFocus);
  }
  syncModalFocus();
  return () => {
    modalStack.splice(modalStack.indexOf(entry), 1);
    modalRestores.push(entry);
    if (!modalStack.length) {
      document.removeEventListener('keydown', modalKeydown);
      document.removeEventListener('focusin', retainModalFocus);
    }
    syncModalFocus();
  };
}
function Modal({ title, icon, children, footer, onClose, locked, labelId, suspended, guardOwner }) {
  // Capture during the first render, before this commit disables the launcher and moves focus back to the body.
  const ref = React.useRef(null),
    entry = React.useRef(null),
    parent = React.useContext(ModalFocusParent);
  if (!entry.current) entry.current = { origin: focusOrigin() };
  const backdropStart = React.useRef(false),
    id = React.useId();
  const closing = React.useRef(false);
  async function requestClose() {
    if (closing.current || entry.current.locked || topModal() !== entry.current) return;
    closing.current = true;
    try {
      if (guardOwner) {
        if (!(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))) return;
      }
      if (!entry.current.locked) onClose({ guardConfirmed: true, guardOwner });
    } finally {
      closing.current = false;
    }
  }
  React.useLayoutEffect(() => {
    const wasLocked = entry.current.locked;
    Object.assign(entry.current, { root: ref.current, close: requestClose, locked, suspended });
    if (wasLocked && !locked) entry.current.justUnlocked = true;
    syncModalFocus();
  });
  React.useLayoutEffect(() => {
    entry.current.parent =
      parent ||
      modalStack
        .slice()
        .reverse()
        .find((item) => item.root.contains(entry.current.origin[0]));
    return mountModal(entry.current);
  }, []);
  const canClose = () => topModal() === entry.current && !entry.current.locked;
  return (
    <ModalFocusParent.Provider value={entry.current}>
      <div
        className="modal-bg"
        style={suspended ? { visibility: 'hidden' } : undefined}
        onPointerDown={(event) => {
          backdropStart.current = canClose() && event.button === 0 && event.target === event.currentTarget;
        }}
        onPointerUp={(event) => {
          backdropStart.current = backdropStart.current && event.target === event.currentTarget;
        }}
        onPointerCancel={() => {
          backdropStart.current = false;
        }}
        onClick={(event) => {
          const dismiss = backdropStart.current && event.target === event.currentTarget;
          backdropStart.current = false;
          if (dismiss && canClose()) entry.current.close();
        }}
      >
        <div
          className="modal lg"
          role="dialog"
          aria-modal={suspended ? undefined : true}
          aria-labelledby={labelId || id}
          ref={ref}
          tabIndex={-1}
        >
          <div className="modal-head">
            <span className="modal-ico">
              <Icon name={icon} />
            </span>
            <div className="wb-modal-title">
              <div className="modal-h2" id={labelId || id}>
                {title}
              </div>
            </div>
            <Button
              className="modal-x"
              icon="x"
              aria-label="关闭"
              onClick={() => {
                if (canClose()) entry.current.close();
              }}
              disabled={locked}
              reasonDisplay="tooltip"
              reason={locked ? '正在处理中，请稍候。' : ''}
            />
          </div>
          {children}
          <div className="modal-f wb-actions wb-modal-footer">{footer}</div>
        </div>
      </div>
    </ModalFocusParent.Provider>
  );
}
const RELATION_OBJECTS = {
  group_ref: 'group',
  shift_profile_ref: 'shift_profile',
  skill_refs: 'skills',
  op_type_refs: 'op_types',
};
function relationLabels(entity, key) {
  if (!entity) return [];
  const related = entity.relationships[RELATION_OBJECTS[key]];
  if (Array.isArray(related)) return related;
  return related ? [related] : [];
}
function emptyRelationText(entity, field) {
  if (field === 'skill_refs' && entity) {
    return entity.relationships.skills_declared ? '已声明为空（无技能资格）' : '未声明（按设备授权）';
  }
  return C.emptyRelationLabel(field);
}
function Relation({ entity, field, onOpen }) {
  const items = relationLabels(entity, field);
  return items.length ? (
    <span className="chipline">
      {items.map((item) =>
        onOpen ? (
          <Button key={item.ref} className="mini wb-chip-link" icon="arrow-right" onClick={() => onOpen(item.ref)}>
            {item.label || '名称未填写'}
          </Button>
        ) : (
          <span className="chip wb-chip-wrap" key={item.ref}>
            {item.label || '名称未填写'}
          </span>
        ),
      )}
    </span>
  ) : (
    <span className="muted">{emptyRelationText(entity, field)}</span>
  );
}
const CHOICE_SEARCH_DEBOUNCE_MS = 250;
// 关系字段的候选项都是基础资料列表：资源表单与报工表单的实际设备、人员都从这里读。
// known 仅保留当前已选项的权威核实态与展示元数据，按请求闭包绑定的 selected_refs 对账并收缩，
// 绝不累积未选旧页候选，也绝不按业务编号偷换已删除的旧 ref。
function Choice({
  field,
  value,
  original,
  originalRefs,
  allowOriginalUnavailable = true,
  selectedMeta,
  refreshedMeta,
  refreshVersion = 0,
  onChange,
  onVerificationChange,
  disabled,
  onCatalog,
  error,
  sharedErrorId,
}) {
  const [search, setSearch] = React.useState('');
  const [composing, setComposing] = React.useState(false);
  const [applied, setApplied] = React.useState({ query: '', page: 1, version: refreshVersion });
  const [cache, setCache] = React.useState({ known: {}, catalogOverlay: {} });
  const { known, catalogOverlay } = cache;
  const [responseSeq, setResponseSeq] = React.useState(0);
  const seqRef = React.useRef(0);
  const overlayGenRef = React.useRef(0);
  const lastReconciledPayloadRef = React.useRef(null);
  const prevOriginalRef = React.useRef(null);
  const prevDisabledRef = React.useRef(Boolean(disabled));
  const prevRefreshRef = React.useRef(refreshVersion);
  const composingRef = React.useRef(false);
  const lastCompleteSearchRef = React.useRef('');
  const appliedRef = React.useRef(applied);
  appliedRef.current = applied;
  const selected = React.useMemo(() => (field.multiple ? value : value ? [value] : []), [field.multiple, value]);
  const selectedSet = React.useMemo(() => new Set(selected), [selected]);
  const selectedRef = React.useRef(selected);
  selectedRef.current = selected;
  const onVerificationChangeRef = React.useRef(onVerificationChange);
  onVerificationChangeRef.current = onVerificationChange;
  const debounceTimerRef = React.useRef(null);
  const id = React.useId();
  function clearDebounce() {
    if (debounceTimerRef.current !== null) {
      clearTimeout(debounceTimerRef.current);
      debounceTimerRef.current = null;
    }
  }
  React.useEffect(() => clearDebounce, []);
  const hasPendingSearch = search !== applied.query;
  const pagingDisabled = disabled || hasPendingSearch || composing;
  const unlockingPending = prevDisabledRef.current && !disabled && hasPendingSearch;
  function abortComposition() {
    if (!composingRef.current) return;
    composingRef.current = false;
    setComposing(false);
    setSearch(lastCompleteSearchRef.current);
  }
  React.useLayoutEffect(() => {
    if (prevRefreshRef.current === refreshVersion) return;
    prevRefreshRef.current = refreshVersion;
    clearDebounce();
    abortComposition();
    setApplied((current) => ({
      query: current.query,
      page: current.page,
      version: refreshVersion,
    }));
  }, [refreshVersion]);
  React.useEffect(() => {
    if (disabled) {
      clearDebounce();
      abortComposition();
      prevDisabledRef.current = true;
      return;
    }
    if (prevDisabledRef.current) {
      prevDisabledRef.current = false;
      if (search !== applied.query) {
        clearDebounce();
        setApplied((current) => ({ ...current, query: search, page: 1 }));
      }
    }
  }, [disabled, search, applied.query]);
  const request = useQuery(
    async (signal) => {
      const requestedSelectedRefs = selectedRef.current.slice();
      const requestOverlayGen = overlayGenRef.current;
      const requestRefreshGen = applied.version;
      const scope = { query: applied.query, page: applied.page, size: 50 };
      if (field.category) scope.category = field.category;
      if (requestedSelectedRefs.length) scope.selected_refs = requestedSelectedRefs;
      const response = await APSResourceAPI.forNamespace('resources').choices(field.kind, scope, signal);
      return { response, requestedSelectedRefs, requestOverlayGen, requestRefreshGen };
    },
    [field.kind, field.category, applied.query, applied.page, applied.version],
    { enabled: !disabled && !unlockingPending },
  );
  const payload = request.result;
  const response = payload ? payload.response : null;
  const clampedPage = Boolean(response && response.data.page.number > response.data.page.pages);
  React.useLayoutEffect(() => {
    if (!payload) return;
    if (clampedPage) {
      setApplied((current) => ({
        ...current,
        page: payload.response.data.page.pages,
      }));
      return;
    }
    if (lastReconciledPayloadRef.current === payload) return;
    lastReconciledPayloadRef.current = payload;
    const seq = ++seqRef.current;
    setResponseSeq(seq);
    setCache((current) =>
      C.reconcileChoiceResponse({
        currentKnown: current.known,
        currentOverlay: current.catalogOverlay,
        responseData: payload.response.data,
        requestedSelectedRefs: payload.requestedSelectedRefs,
        requestOverlayGen: payload.requestOverlayGen,
        requestRefreshGen: payload.requestRefreshGen,
        currentSelectedRefs: selectedRef.current,
        seq,
      }),
    );
  }, [payload, clampedPage]);
  const originalByRef = React.useMemo(
    () => new Map(relationLabels(original, field.key).map((item) => [item.ref, item])),
    [original, field.key],
  );
  const effectiveOriginalRefs = React.useMemo(
    () => (originalRefs ? originalRefs : Array.from(originalByRef.keys())),
    [originalRefs, originalByRef],
  );
  React.useEffect(() => {
    const previous = prevOriginalRef.current;
    prevOriginalRef.current = originalByRef;
    if (!previous || !originalByRef.size) return;
    const seq = ++seqRef.current;
    setCache((current) => {
      const nextKnown = C.updateChoiceKnownDisplay(
        current.known,
        originalByRef.values(),
        new Set(selectedRef.current),
        seq,
      );
      return nextKnown === current.known ? current : { ...current, known: nextKnown };
    });
  }, [originalByRef]);
  React.useEffect(() => {
    if (!refreshedMeta) return;
    const seq = ++seqRef.current;
    setCache((current) => {
      const nextKnown = C.updateChoiceKnownDisplay(current.known, [refreshedMeta], new Set(selectedRef.current), seq);
      return nextKnown === current.known ? current : { ...current, known: nextKnown };
    });
  }, [refreshedMeta]);
  const fallbackItems = React.useMemo(() => {
    const items = Array.from(originalByRef.values());
    if (selectedMeta && !originalByRef.has(selectedMeta.ref)) items.push(selectedMeta);
    return items;
  }, [originalByRef, selectedMeta]);
  const hasPendingPayload = Boolean(payload && !clampedPage && lastReconciledPayloadRef.current !== payload);
  const verificationStatus = React.useMemo(
    () =>
      C.evaluateChoiceVerification({
        field,
        selectedRefs: selected,
        known,
        catalogOverlay,
        responseItems: response && !clampedPage ? response.data.items : [],
        responseSelected: response && !clampedPage ? response.data.selected : [],
        responseRefreshGen: payload && !clampedPage ? payload.requestRefreshGen : -1,
        refreshVersion,
        loading: request.loading || clampedPage,
        hasError: Boolean(request.error),
        originalRefs: effectiveOriginalRefs,
        fallbackItems,
        allowOriginalUnavailable,
        hasPendingPayload,
      }),
    [
      field,
      selected,
      known,
      catalogOverlay,
      response,
      clampedPage,
      payload,
      refreshVersion,
      request.loading,
      request.error,
      effectiveOriginalRefs,
      fallbackItems,
      allowOriginalUnavailable,
      hasPendingPayload,
    ],
  );
  React.useLayoutEffect(() => {
    if (onVerificationChangeRef.current) onVerificationChangeRef.current(field.key, verificationStatus);
  }, [field.key, verificationStatus]);
  React.useLayoutEffect(
    () => () => {
      if (onVerificationChangeRef.current) onVerificationChangeRef.current(field.key, null);
    },
    [field.key],
  );
  // 当前页已返回后，若在途新选或程序带入了不在当前页的未核实项，自动补发一次重读以收敛本代核实，避免停留在 pending。
  React.useEffect(() => {
    if (
      disabled ||
      unlockingPending ||
      !response ||
      request.loading ||
      request.error ||
      clampedPage ||
      hasPendingPayload ||
      verificationStatus !== 'pending'
    ) {
      return;
    }
    request.reload();
  }, [
    disabled,
    unlockingPending,
    response,
    request.loading,
    request.error,
    clampedPage,
    hasPendingPayload,
    verificationStatus,
  ]);
  // 资源表单报 relationships.<键>，报工表单的实际设备 / 人员直接报 <键>。
  const rows = C.fieldErrors(error),
    messages = Array.from(
      new Set(C.fieldMessages(rows, 'relationships.' + field.key).concat(C.fieldMessages(rows, field.key))),
    );
  const verifyMessage = C.choiceVerificationMessage(verificationStatus);
  const inlineMessages = sharedErrorId
    ? verifyMessage
      ? [verifyMessage]
      : []
    : Array.from(new Set(messages.concat(verifyMessage ? [verifyMessage] : [])));
  const invalid = messages.length > 0 || Boolean(verifyMessage);
  const inlineErrorId = sharedErrorId ? id + '-verify-error' : id + '-error';
  const describedBy =
    [messages.length > 0 && sharedErrorId ? sharedErrorId : null, inlineMessages.length > 0 ? inlineErrorId : null]
      .filter(Boolean)
      .join(' ') || undefined;
  const options = React.useMemo(() => {
    const list = response ? response.data.items : [];
    const available = new Map();
    list.forEach((item) => {
      const patch = catalogOverlay[item.ref];
      if (patch && patch.deleted) return;
      if (patch) {
        available.set(item.ref, { ...item, ...patch, deleted: false });
        return;
      }
      const entry = known[item.ref];
      available.set(item.ref, entry && !entry.deleted && entry.seq > responseSeq ? entry.item : item);
    });
    Object.values(catalogOverlay).forEach((patch) => {
      if (!patch.deleted && !available.has(patch.ref)) available.set(patch.ref, { ...patch, deleted: false });
    });
    selected.forEach((ref) => {
      if (catalogOverlay[ref] && catalogOverlay[ref].deleted) return;
      if (!available.has(ref)) {
        const entry = known[ref];
        const fallback = originalByRef.get(ref) || (selectedMeta && selectedMeta.ref === ref ? selectedMeta : null);
        if (entry) {
          const item =
            !entry.item.label && fallback
              ? { ...C.mergeChoiceFallbackMeta(fallback, entry.item), deleted: Boolean(entry.deleted) }
              : { ...entry.item, deleted: Boolean(entry.deleted) };
          available.set(ref, item);
        } else {
          available.set(ref, C.mergeChoiceFallbackMeta(null, fallback || { ref }));
        }
      }
    });
    return Array.from(available.values());
  }, [response, responseSeq, selected, originalByRef, selectedMeta, known, catalogOverlay]);
  function resourceMeta(item) {
    return {
      ref: item.ref,
      business_code: item.business_code,
      label: item.label,
      status: item.status,
      fields: {},
    };
  }
  function commitLatestFirstPage() {
    clearDebounce();
    abortComposition();
    const targetQuery = lastCompleteSearchRef.current;
    const current = appliedRef.current;
    if (current.query === targetQuery && current.page === 1) request.reload();
    else setApplied((prev) => ({ ...prev, query: targetQuery, page: 1 }));
  }
  // 目录维护只从单选的设备组、班次字段打开；changes 是这次维护里每条有回执的记录（至少一条）。
  // overlayGenRef 递增保护更新目录回执不被在途旧 /choices 响应覆盖。
  function applyCatalogChanges(changes) {
    const seq = ++seqRef.current;
    const gen = ++overlayGenRef.current;
    setCache((current) =>
      C.applyChoiceCatalogChanges({
        currentKnown: current.known,
        currentOverlay: current.catalogOverlay,
        changes,
        selectedRefs: selectedRef.current,
        seq,
        overlayGen: gen,
        refreshVersion,
      }),
    );
    if (C.resolveChoiceCatalogValue(changes, value) !== value) onChange('', null);
    commitLatestFirstPage();
  }
  function rememberChosen(found) {
    const seq = ++seqRef.current;
    const inCurrentPayload = Boolean(
      payload &&
        !clampedPage &&
        (payload.response.data.items.some((item) => item.ref === found.ref) ||
          payload.response.data.selected.some((item) => item.ref === found.ref)),
    );
    setCache((current) => ({
      ...current,
      known: C.rememberChoiceSelection({
        currentKnown: current.known,
        currentOverlay: current.catalogOverlay,
        found,
        inCurrentPayload,
        payloadRefreshGen: payload && !clampedPage ? payload.requestRefreshGen : -1,
        seq,
      }),
    }));
  }
  function forgetDeletedIfUnselected(ref) {
    setCache((current) => {
      if (!current.known[ref] || !current.known[ref].deleted) return current;
      const nextKnown = { ...current.known };
      delete nextKnown[ref];
      return { ...current, known: nextKnown };
    });
  }
  function choose(ref, checked) {
    if (field.multiple) {
      const next = checked
        ? selectedSet.has(ref)
          ? selected
          : selected.concat(ref)
        : selected.filter((item) => item !== ref);
      if (checked) {
        const found = options.find((option) => option.ref === ref);
        if (found) rememberChosen(found);
      } else {
        forgetDeletedIfUnselected(ref);
      }
      onChange(next);
      return;
    }
    if (!ref) {
      if (value) forgetDeletedIfUnselected(value);
      onChange('', null);
      return;
    }
    const found = options.find((option) => option.ref === ref);
    if (found) rememberChosen(found);
    if (value && value !== ref) forgetDeletedIfUnselected(value);
    onChange(ref, found ? resourceMeta(found) : null);
  }
  function scheduleSearch(nextValue) {
    clearDebounce();
    if (composingRef.current || disabled) return;
    if (nextValue === appliedRef.current.query) return;
    debounceTimerRef.current = setTimeout(() => {
      debounceTimerRef.current = null;
      setApplied((current) => ({ ...current, query: nextValue, page: 1 }));
    }, CHOICE_SEARCH_DEBOUNCE_MS);
  }
  function handleSearchChange(event) {
    const nextValue = event.target.value;
    setSearch(nextValue);
    if (!composingRef.current) lastCompleteSearchRef.current = nextValue;
    scheduleSearch(nextValue);
  }
  function handleCompositionStart() {
    composingRef.current = true;
    setComposing(true);
    clearDebounce();
  }
  function handleCompositionEnd(event) {
    composingRef.current = false;
    setComposing(false);
    const nextValue = event.target.value;
    lastCompleteSearchRef.current = nextValue;
    setSearch(nextValue);
    scheduleSearch(nextValue);
  }
  function handleSearchKeyDown(event) {
    if (event.key !== 'Enter') return;
    if (composingRef.current || event.nativeEvent?.isComposing || event.keyCode === 229) return;
    event.preventDefault();
    if (disabled) return;
    commitLatestFirstPage();
  }
  const changePage = (next) => {
    if (pagingDisabled) return;
    setApplied((current) => ({ ...current, page: next }));
  };
  const labelId = id + '-label';
  return (
    <div
      className={'field wb-field wb-choice' + (field.multiple ? ' full' : '') + (invalid ? ' err' : '')}
      data-field-path={'relationships.' + field.key}
    >
      {field.multiple ? (
        <span id={labelId} className="wb-field-label">
          {field.label}
        </span>
      ) : (
        <label htmlFor={id}>{field.label}</label>
      )}
      <div className="search wb-choice-search">
        <span className="ic">
          <Icon name="search" />
        </span>
        <input
          id={id + '-search'}
          type="search"
          aria-label={'搜索' + field.label}
          value={search}
          disabled={disabled}
          onChange={handleSearchChange}
          onCompositionStart={handleCompositionStart}
          onCompositionEnd={handleCompositionEnd}
          onKeyDown={handleSearchKeyDown}
        />
      </div>
      {field.multiple ? (
        <div
          id={id}
          role="group"
          aria-labelledby={labelId}
          aria-invalid={invalid || undefined}
          aria-describedby={describedBy}
          tabIndex={invalid ? -1 : undefined}
          className="fchips wb-choice-options"
        >
          {options.map((item) => {
            const isSelected = selectedSet.has(item.ref),
              isDeleted = Boolean(item.deleted),
              blocked = !isDeleted && C.isChoiceUnavailable(field, item),
              optionId = id + '-opt-' + item.ref;
            return (
              <label key={item.ref} htmlFor={optionId} className="fchip wb-choice-option">
                <input
                  id={optionId}
                  type="checkbox"
                  className="wb-choice-check"
                  checked={isSelected}
                  disabled={disabled || (!isSelected && (blocked || isDeleted))}
                  onChange={(event) => choose(item.ref, event.target.checked)}
                />
                <span className="wb-choice-label">
                  {WorkbenchFormat.resourceLabel(item.business_code, item.label)}
                  {isDeleted ? '（已删除，请重新选择）' : blocked ? '（停用 / 未确认）' : ''}
                </span>
              </label>
            );
          })}
        </div>
      ) : (
        <select
          id={id}
          value={value}
          disabled={disabled}
          data-wb-select-search="external"
          aria-invalid={invalid || undefined}
          aria-describedby={describedBy}
          onChange={(event) => choose(event.target.value)}
        >
          <option value="">{C.emptyRelationLabel(field.key)}</option>
          {options.map((item) => {
            const isDeleted = Boolean(item.deleted),
              blocked = !isDeleted && C.isChoiceUnavailable(field, item);
            return (
              <option key={item.ref} value={item.ref} disabled={isDeleted || (blocked && item.ref !== value)}>
                {WorkbenchFormat.resourceLabel(item.business_code, item.label)}
                {isDeleted ? '（已删除，请重新选择）' : blocked ? '（停用 / 未确认）' : ''}
              </option>
            );
          })}
        </select>
      )}
      {inlineMessages.length > 0 && (
        <span id={inlineErrorId} className="wb-field-error">
          {inlineMessages.join(' ')}
        </span>
      )}
      {request.loading && (
        <span role="status" className="fhint">
          正在读取选项…
        </span>
      )}
      <ErrorBox error={request.error} />
      {request.error && (
        <Button disabled={disabled} onClick={commitLatestFirstPage}>
          刷新选项
        </Button>
      )}
      {response && (
        <Pager page={response.data.page} unit="项" label={field.label} disabled={pagingDisabled} onPage={changePage} />
      )}
      {field.catalog && (
        <Button icon="plus" disabled={disabled} onClick={() => onCatalog(field, applyCatalogChanges)}>
          维护{field.label}
        </Button>
      )}
    </div>
  );
}
// 列表基础件（EmptyState / Pager）和按钮、错误框放在同一层：Choice 用 Pager 翻页，Pager 又用 Button 画按钮，
// 分到两个文件就会互相依赖、无法排出加载顺序。
const titles = { empty: '暂无记录', filtered: '当前筛选没有匹配项', loading: '正在读取…', error: '读取未完成' };
function MetricValue({ pending = false, error = null, kind = 'value', children }) {
  if (error) return <>读取失败</>;
  if (pending) return <span className="wb-metric-placeholder" data-kind={kind} aria-hidden="true" />;
  return <>{children}</>;
}
function EmptyState({ kind = 'empty', title, hint, action, error }) {
  if (!Object.hasOwn(titles, kind)) throw new TypeError('empty_state_kind_unknown: ' + kind);
  if ((kind === 'filtered' || kind === 'error') && !action) throw new TypeError('empty_state_requires_action: ' + kind);
  // A bare <button> action inside a form must not submit it; the shared Button already defaults to type="button".
  const actions = React.Children.map(action, (child) =>
    child && child.type === 'button' && !child.props.type ? React.cloneElement(child, { type: 'button' }) : child,
  );
  return (
    <div
      className={'wb-empty wb-empty-' + kind}
      role={kind === 'error' ? undefined : 'status'}
      aria-busy={kind === 'loading' || undefined}
    >
      <p className="wb-empty-title">{title || titles[kind]}</p>
      {hint && <p className="wb-empty-hint">{hint}</p>}
      {kind === 'error' && error && <ErrorBox error={error} />}
      {action && <div className="wb-empty-action">{actions}</div>}
    </div>
  );
}
function Pager({
  page = 1,
  pages,
  total,
  size,
  sizes,
  unit = '项',
  onPage,
  onSize,
  disabled,
  busy,
  label = '记录',
  sizeLabel,
  mode = 'pages',
  hasPrevious,
  hasNext,
  onPrevious,
  onNext,
  showPageSelect = false,
  showPageJump = false,
  jumpLabel = '跳转页码',
  jumpActionLabel = '跳转',
}) {
  const data = page && typeof page === 'object' ? page : { number: page, pages, total, size };
  const number = data.number || 1,
    count = data.total == null ? total : data.total,
    perPage = data.size || size;
  const pageCount = data.pages ?? pages;
  const [jump, setJump] = React.useState(String(number)),
    [jumpError, setJumpError] = React.useState(false);
  const id = React.useId(),
    jumpErrorId = id + '-jump-error';
  React.useEffect(() => {
    setJump(String(number));
    setJumpError(false);
  }, [number]);
  if (!['pages', 'cursor'].includes(mode)) throw new TypeError('pager_mode_unknown: ' + mode);
  const locked = disabled || busy;
  const previous = mode === 'cursor' ? !!hasPrevious : number > 1;
  const next = mode === 'cursor' ? !!hasNext : pageCount != null && number < pageCount;
  const previousAction = onPrevious || (onPage && (() => onPage(number - 1)));
  const nextAction = onNext || (onPage && (() => onPage(number + 1)));
  function goToPage() {
    if (pageCount == null) return;
    const target = Number(jump);
    if (!/^\d+$/.test(jump) || !Number.isSafeInteger(target) || target < 1 || target > pageCount) {
      setJumpError(true);
      return;
    }
    setJumpError(false);
    onPage(target);
  }
  return (
    <nav className="wb-pager" aria-label={label + '分页'} aria-busy={busy || undefined}>
      <span className="wb-pager-summary">
        {mode === 'cursor' ? (
          '按读取顺序翻页'
        ) : (
          <>
            {count != null && (
              <>
                共 {count} {unit} ·{' '}
              </>
            )}
            第 {number}
            {pageCount != null && <> / {pageCount}</>} 页
          </>
        )}
      </span>
      <div className="wb-pager-actions">
        {mode === 'pages' && showPageSelect && onPage && (
          <label htmlFor={id + '-page'} className="wb-pager-size">
            页码
            <select
              id={id + '-page'}
              aria-label={label + '页码'}
              value={number}
              disabled={locked || pageCount == null}
              onChange={(event) => onPage(Number(event.target.value))}
            >
              {(pageCount ? Array.from({ length: pageCount }, (_, index) => index + 1) : [number]).map((value) => (
                <option key={value} value={value}>
                  {value}
                </option>
              ))}
            </select>
          </label>
        )}
        {mode === 'pages' && showPageJump && onPage && (
          <div className="wb-pager-jump">
            <input
              id={id + '-jump'}
              type="number"
              aria-label={jumpLabel}
              aria-invalid={jumpError || undefined}
              aria-describedby={jumpError ? jumpErrorId : undefined}
              min={1}
              max={pageCount}
              step={1}
              value={jump}
              disabled={locked || pageCount == null}
              onChange={(event) => {
                setJump(event.target.value);
                setJumpError(false);
              }}
              onKeyDown={(event) => {
                if (event.key === 'Enter') {
                  event.preventDefault();
                  goToPage();
                }
              }}
            />
            <Button aria-label={jumpActionLabel} disabled={locked || pageCount == null} onClick={goToPage}>
              跳转
            </Button>
            {jumpError && (
              <span id={jumpErrorId} role="status" className="wb-field-error">
                请输入 1 到 {pageCount} 之间的页码。
              </span>
            )}
          </div>
        )}
        {onSize && (
          <label htmlFor={id + '-size'} className="wb-pager-size">
            每页
            <select
              id={id + '-size'}
              aria-label={sizeLabel || label + '每页条数'}
              value={perPage}
              disabled={locked}
              onChange={(event) => onSize(Number(event.target.value))}
            >
              {!sizes.includes(perPage) && (
                <option value={perPage} disabled>
                  {perPage} {unit}（当前）
                </option>
              )}
              {sizes.map((value) => (
                <option key={value} value={value}>
                  {value} {unit}
                </option>
              ))}
            </select>
          </label>
        )}
        <Button
          icon="chevron-left"
          aria-label={label + '上一页'}
          disabled={locked || !previous || !previousAction}
          onClick={previousAction}
        >
          上一页
        </Button>
        <Button
          icon="chevron-right"
          aria-label={label + '下一页'}
          disabled={locked || !next || !nextAction}
          onClick={nextAction}
        >
          下一页
        </Button>
      </div>
    </nav>
  );
}
// 时间轴缩放：计划甘特、候选甘特、值班台分析时间轴共用同一组按钮、叫法和快捷键（+ 或 = 放大，- 缩小，F 显示完整范围）。
// 上限由各时间轴按自己的绘制方式（DOM 或 canvas）和时间跨度申报，这里只负责一致地呈现和夹紧。
function TimelineZoom({ zoom, max, scope = '', onZoom, onFit, disabled, className = 'btn', fitClassName }) {
  const axis = scope + '时间轴',
    range = scope + '时间范围';
  return (
    <>
      <Button
        icon="minus"
        className={className}
        aria-label={'缩小' + axis}
        title={'缩小' + axis + ' (-)'}
        disabled={disabled || zoom <= 1}
        onClick={() => onZoom(timelineZoomStep(zoom, -1, max))}
      />
      <span className="wb-zoom-level">{WorkbenchFormat.number(zoom, { digits: 2, trim: true })}×</span>
      <Button
        icon="plus"
        className={className}
        aria-label={'放大' + axis}
        title={'放大' + axis + ' (+)'}
        disabled={disabled || zoom >= max}
        onClick={() => onZoom(timelineZoomStep(zoom, 1, max))}
      />
      <Button
        icon="unfold-vertical"
        className={(fitClassName || className) + ' wb-zoom-fit'}
        aria-label={'显示完整' + range}
        title={'显示完整' + range + ' (F)'}
        disabled={disabled || zoom <= 1}
        onClick={onFit}
      />
    </>
  );
}
const ResourceControls = {
  Icon,
  Button,
  Search,
  ErrorBox,
  Issues,
  Status,
  Modal,
  hasOpenModal,
  acquireScrollLock,
  focusableItems,
  Relation,
  Choice,
  Field,
  FieldCell,
  useFormErrorReveal,
  useRevealSignal,
  MetricValue,
  EmptyState,
  Pager,
  TimelineZoom,
  focusOrigin,
  restoreCandidate,
};

export {
  ResourceControls,
  Icon,
  Button,
  Search,
  ErrorBox,
  Issues,
  Status,
  Modal,
  hasOpenModal,
  acquireScrollLock,
  focusableItems,
  Relation,
  Choice,
  Field,
  FieldCell,
  useFormErrorReveal,
  useRevealSignal,
  MetricValue,
  EmptyState,
  Pager,
  TimelineZoom,
  focusOrigin,
  restoreCandidate,
};
export default ResourceControls;
