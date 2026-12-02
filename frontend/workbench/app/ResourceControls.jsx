import React from './shared/runtime/react.js';
import C from './resource-contract.js';
import { useQuery } from './shared/session/query.js';
import APSResourceAPI from './resource-api.js';
import { iconNodes, Ico, SMIcon, RESOURCE_CONTROL_ICONS as railPaths } from './shared/ui/icons.jsx';
import { TransferIcon } from './shared/ui/Button.jsx';
import { WorkbenchError } from './WorkbenchReferences.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import { object } from './shared/contract/kit.js';

function Icon({ name, className }) {
  const nodes = iconNodes[name];
  if (nodes) return <svg className={className} data-wb-icon={name} viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    {nodes.map(([tag, attrs], index) => React.createElement(tag, { ...attrs, key: index }))}</svg>;
  if (name === 'refresh-cw') return <SMIcon name={name} />;
  if (railPaths[name]) return <svg className={className} data-wb-icon={name} viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    {railPaths[name].map((d, index) => <path key={index} d={d} />)}
    {name === 'truck' && <><circle cx="7" cy="18" r="1.9" /><circle cx="17" cy="18" r="1.9" /></>}</svg>;
  return <Ico name={name} />;
}
function Search({ className = '', ...props }) {
  return <label className={'search wb-search ' + className}><Icon name="search" /><input {...props} type="search" /></label>;
}
// The Button activated most recently. A busy commit may disable (and Chrome then blurs) a launcher before the dialog
// it asked for opens, so Modal falls back to this element when focus has already dropped to <body>.
let launcher = null;
// reasonDisplay: 'inline' shows the reason next to the control; 'tooltip' keeps it in the title and a hidden description (table cells, toolbars).
// A reason has one visible owner: use inline for a single action; use tooltip when a page/group already explains it.
// A tooltip-only reason is reachable only through the button itself, so that button stays focusable (aria-disabled) and just ignores clicks.
function Button({ icon, transfer, children, reason, reasonDisplay = 'inline', busy, className = 'btn', onClick, ...props }) {
  if (reasonDisplay !== 'inline' && reasonDisplay !== 'tooltip') throw new TypeError('Unknown reasonDisplay: ' + reasonDisplay);
  const reasonId = React.useId(), inlineReason = reason && reasonDisplay === 'inline', hiddenReason = reason && reasonDisplay === 'tooltip';
  const blocked = !!hiddenReason && !busy && !props.disabled;
  const title = reason || props.title || (typeof children === 'string' ? children : props['aria-label']);
  if (className.split(/\s+/).includes('primary')) className = Array.from(new Set(className.split(/\s+/).concat(['wb-action', 'wb-primary']))).join(' ');
  function activate(event) {
    launcher = event.currentTarget;
    if (blocked) { event.preventDefault(); return; }
    if (onClick) onClick(event);
  }
  return <span title={title} className={inlineReason ? 'wb-button-reason' : 'wb-button-host'}>
    <button {...props} type={props.type || 'button'} className={className + (transfer ? ' wb-action wb-transfer' : '')} data-wb-transfer={transfer} data-wb-disabled-reason={reason || undefined}
      disabled={busy || props.disabled || (!!reason && !blocked)} aria-disabled={blocked || undefined} onClick={activate}
      title={title} aria-label={props['aria-label'] || (reason && !inlineReason && typeof children === 'string' ? children + '：' + reason : undefined)} aria-busy={busy || undefined}
      aria-describedby={[props['aria-describedby'], (inlineReason || hiddenReason) && reasonId].filter(Boolean).join(' ') || undefined}>
      {transfer ? <TransferIcon kind={transfer} /> : icon && <Icon name={icon} />}{children}</button>
    {inlineReason && <span id={reasonId} className="wb-reason" role="status">{reason}</span>}
    {hiddenReason && <span id={reasonId} className="wb-visually-hidden">{reason}</span>}</span>;
}
// excludePaths 是页面上已经就地标红的输入框路径：这些项的文案不在总错误框里重复。
function ErrorBox({ error, excludePaths = [] }) {
  if (!error) return null;
  const all = C.fieldErrors(error), fields = all.filter(row => !excludePaths.includes(row.path));
  const hideMessage = all.some(row => excludePaths.includes(row.path) && row.message === error.message);
  return <WorkbenchError error={error} fields={fields} hideMessage={hideMessage} />;
}
// 带标签的输入框按 path 认领字段错误（resource-contract.fieldMessages）；没有 path 的字段不认领。
function Field({ label, path, error, required, full, hint, children }) {
  const generated = React.useId(), child = React.Children.only(children), id = child.props.id || generated;
  const messages = path === undefined ? [] : C.fieldMessages(C.fieldErrors(error), path);
  const describedBy = [child.props['aria-describedby'], hint && id + '-hint', messages.length && id + '-error'].filter(Boolean).join(' ');
  return <div className={'field wb-field' + (full ? ' full' : '') + (messages.length ? ' err' : '')} data-field-path={path}>
    <label htmlFor={id}>{label}{required && <span className="req" aria-hidden="true">*</span>}</label>
    {React.cloneElement(child, { id, 'aria-required': required || child.props['aria-required'] || undefined,
      'aria-label': child.props['aria-label'] || (typeof label === 'string' ? label : undefined),
      'aria-invalid': messages.length ? true : child.props['aria-invalid'], 'aria-describedby': describedBy || undefined })}
    {hint && <span id={id + '-hint'} className="fhint">{hint}</span>}
    {messages.length > 0 && <span id={id + '-error'} className="wb-field-error">{messages.join(' ')}</span>}</div>;
}
// 表格格子、行内勾选这类没有标签外框的输入框：同样按 path 认领字段错误，标红并把文案写在框后。
function FieldCell({ path, error, children }) {
  const generated = React.useId(), child = React.Children.only(children), id = child.props.id || generated;
  const messages = C.fieldMessages(C.fieldErrors(error), path);
  if (!messages.length) return child;
  return <>{React.cloneElement(child, { id, 'aria-invalid': true,
    'aria-describedby': [child.props['aria-describedby'], id + '-error'].filter(Boolean).join(' ') })}
    <span id={id + '-error'} className="wb-field-error">{messages.join(' ')}</span></>;
}
function focusFirstInvalid(form) {
  if (!form) return false;
  const element = Array.from(form.querySelectorAll('[aria-invalid="true"]')).find(node => {
    if (node.disabled || node.closest('[hidden],[inert],[aria-hidden="true"]')) return false;
    for (let parent = node.parentElement; parent && form.contains(parent); parent = parent.parentElement) {
      if (parent.tagName === 'DETAILS') parent.open = true;
    }
    return node.getClientRects().length && !['hidden', 'collapse'].includes(getComputedStyle(node).visibility);
  });
  if (!element) return false;
  element.scrollIntoView({ block: 'center', inline: 'nearest' }); element.focus({ preventScroll: true }); return true;
}
function Issues({ issues = [] }) {
  // The same message from several records reads once, with the record count; the records themselves are untouched.
  const rows = [];
  for (const issue of issues) {
    const text = typeof issue === 'string' ? issue : issue.message || '该记录存在待核对问题。';
    const row = rows.find(item => item.text === text);
    if (row) row.count += 1; else rows.push({ text, count: 1 });
  }
  return rows.length ? <div className="match-note wb-issues" role="status">
    {rows.map(row => <div key={row.text}>{row.text}{row.count > 1 && <span className="wb-issue-count">（{row.count} 条）</span>}</div>)}</div> : null;
}
function Status({ kind, entity }) {
  const value = entity.status, tone = value === 'active' ? 'ok' : value === 'inactive' ? 'off' : 'warn';
  return <span className={'pill wb-status ' + tone}><span className="dot" />{C.statusLabel(kind, value)}</span>;
}
const ModalFocusParent = React.createContext(null), modalStack = [];
const modalSelector = 'button,input,select,textarea,a[href],[tabindex]';
let modalFocusQueued = false, modalRestores = [], modalScrollStyles = [];
function lockModalScroll() {
  modalScrollStyles = [document.documentElement, document.body].map(node => {
    const properties = Array.from(node.style).filter(name => /^overflow(?:-[xy])?$/.test(name))
      .map(name => [name, node.style.getPropertyValue(name), node.style.getPropertyPriority(name)]);
    node.style.setProperty('overflow', 'hidden', 'important');
    return { node, properties };
  });
}
function unlockModalScroll() {
  modalScrollStyles.forEach(({ node, properties }) => {
    node.style.removeProperty('overflow');
    properties.forEach(([name, value, priority]) => node.style.setProperty(name, value, priority));
  });
  modalScrollStyles = [];
}
function modalVisible(node) {
  return !!(node && node.isConnected && node.getClientRects().length && !node.closest('[hidden],[inert],[aria-hidden="true"]') &&
    !['hidden', 'collapse'].includes(getComputedStyle(node).visibility));
}
function modalFocusable(node) { return modalVisible(node) && node.matches(modalSelector) && !node.matches(':disabled'); }
function topModal() { return modalStack.slice().reverse().find(entry => !entry.suspended && modalVisible(entry.root)); }
function modalItems(entry) { return Array.from(entry.root.querySelectorAll(modalSelector)).filter(node => node.tabIndex >= 0 && modalFocusable(node)); }
function focusModal(entry, preferred) {
  const items = modalItems(entry);
  const target = [preferred, entry.last].find(node => modalFocusable(node) && entry.root.contains(node)) ||
    items.find(node => node.matches('input,select,textarea')) || items[0] || entry.root;
  if (document.activeElement !== target) target.focus();
}
// Where a dialog's focus came from: the launcher (or the last activated Button once focus has already dropped to
// <body>) followed by its containers, nearest first and stopping before <body>. Captured while the launcher is mounted.
function focusOrigin() {
  const active = document.activeElement, start = active && active !== document.body ? active : launcher;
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
    const restores = modalRestores.reverse(); modalRestores = [];
    const top = topModal();
    if (top && !modalScrollStyles.length) lockModalScroll();
    else if (!top && modalScrollStyles.length) unlockModalScroll();
    if (top) {
      const previous = restoreCandidate(restores, true, node => modalFocusable(node) && top.root.contains(node));
      if (previous || !top.root.contains(document.activeElement) || !modalFocusable(document.activeElement)) focusModal(top, previous);
    } else {
      const previous = restoreCandidate(restores, false, node => modalFocusable(node) && !modalStack.some(entry => entry.root.contains(node)));
      if (previous) previous.focus();
    }
  });
}
function modalKeydown(event) {
  const entry = topModal();
  if (!entry || event.defaultPrevented) return;
  if (event.key === 'Escape' && event.target.closest && event.target.closest('[data-wb-table-filter],.wb-control-popup')) return;
  if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); if (!entry.locked) entry.close(); }
  if (event.key === 'Tab') {
    const items = modalItems(entry), start = items[0] || entry.root, end = items[items.length - 1] || entry.root;
    if (event.shiftKey && (document.activeElement === start || document.activeElement === entry.root || !entry.root.contains(document.activeElement))) { event.preventDefault(); end.focus(); }
    else if (!event.shiftKey && (document.activeElement === end || document.activeElement === entry.root || !entry.root.contains(document.activeElement))) { event.preventDefault(); start.focus(); }
  }
}
function retainModalFocus(event) {
  const entry = topModal();
  if (!entry) return;
  if (entry.root.contains(event.target)) entry.last = event.target;
  else focusModal(entry);
}
function mountModal(entry) {
  // Portal descendants retain React ancestry even when their DOM is outside the parent dialog.
  const index = modalStack.findIndex(item => { for (let parent = item.parent; parent; parent = parent.parent) if (parent === entry) return true; return false; });
  modalStack.splice(index < 0 ? modalStack.length : index, 0, entry);
  if (modalStack.length === 1) {
    document.addEventListener('keydown', modalKeydown); document.addEventListener('focusin', retainModalFocus);
  }
  syncModalFocus();
  return () => {
    modalStack.splice(modalStack.indexOf(entry), 1); modalRestores.push(entry);
    if (!modalStack.length) {
      document.removeEventListener('keydown', modalKeydown); document.removeEventListener('focusin', retainModalFocus);
    }
    syncModalFocus();
  };
}
function Modal({ title, icon, children, footer, onClose, locked, labelId, suspended, guardOwner }) {
  // Capture during the first render, before this commit disables the launcher and moves focus back to the body.
  const ref = React.useRef(null), entry = React.useRef(null), parent = React.useContext(ModalFocusParent);
  if (!entry.current) entry.current = { origin: focusOrigin() };
  const backdropStart = React.useRef(false), id = React.useId();
  const closing = React.useRef(false);
  async function requestClose() {
    if (closing.current || entry.current.locked || topModal() !== entry.current) return;
    closing.current = true;
    try {
      if (guardOwner) {
        if (!await WorkbenchGuards.confirmLeave({ owner: guardOwner })) return;
      }
      if (!entry.current.locked) onClose({ guardConfirmed: true, guardOwner });
    } finally { closing.current = false; }
  }
  React.useLayoutEffect(() => {
    Object.assign(entry.current, { root: ref.current, close: requestClose, locked, suspended });
    syncModalFocus();
  });
  React.useLayoutEffect(() => {
    entry.current.parent = parent || modalStack.slice().reverse().find(item => item.root.contains(entry.current.origin[0]));
    return mountModal(entry.current);
  }, []);
  const canClose = () => topModal() === entry.current && !entry.current.locked;
  return <ModalFocusParent.Provider value={entry.current}><div className="modal-bg" style={suspended ? { visibility: 'hidden' } : undefined}
    onPointerDown={event => { backdropStart.current = canClose() && event.button === 0 && event.target === event.currentTarget; }}
    onPointerUp={event => { backdropStart.current = backdropStart.current && event.target === event.currentTarget; }}
    onPointerCancel={() => { backdropStart.current = false; }}
    onClick={event => {
      const dismiss = backdropStart.current && event.target === event.currentTarget;
      backdropStart.current = false;
      if (dismiss && canClose()) entry.current.close();
    }}><div className="modal lg" role="dialog" aria-modal={suspended ? undefined : true} aria-labelledby={labelId || id} ref={ref} tabIndex={-1}>
    <div className="modal-head"><span className="modal-ico"><Icon name={icon} /></span><div className="wb-modal-title"><div className="modal-h2" id={labelId || id}>{title}</div></div>
      <span className="wb-modal-close"><Button className="modal-x" icon="x" aria-label="关闭" onClick={() => { if (canClose()) entry.current.close(); }} reason={locked ? '正在处理中，请稍候。' : ''} /></span></div>
    {children}<div className="modal-f wb-actions wb-modal-footer">{footer}</div></div></div></ModalFocusParent.Provider>;
}
function relationLabels(entity, key) {
  if (!entity) return [];
  const objects = { group_ref: 'group', shift_profile_ref: 'shift_profile', skill_refs: 'skills', op_type_refs: 'op_types',
    actual_machine_ref: 'actual_machine', actual_operator_ref: 'actual_operator' };
  const related = entity.relationships[objects[key]], refs = entity.relationships[key];
  // 后端投影的多值关系同时给编号表和对象表（编号表由对象表导出），单值关系给对象或 null。
  if (Array.isArray(related)) return related.map(item => ({ ref: item.ref, label: item.label }));
  if (object(related)) return [{ ref: refs, label: related.label }];
  return refs ? [{ ref: refs, label: null }] : [];
}
function Relation({ entity, field, onOpen }) {
  const items = relationLabels(entity, field);
  return items.length ? <span className="chipline">{items.map(item => onOpen ? <Button key={item.ref} className="mini wb-chip-link" icon="arrow-right" onClick={() => onOpen(item.ref)}>{item.label || '名称未填写'}</Button> : <span className="chip wb-chip-wrap" key={item.ref}>{item.label || '名称未填写'}</span>)}</span> : <span className="muted">未选</span>;
}
// 关系字段的候选项都是基础资料列表：资源表单与报工表单的实际设备、人员都从这里读。
function Choice({ field, value, original, onChange, disabled, onCatalog, catalogBusy, error }) {
  const [search, setSearch] = React.useState(''), [query, setQuery] = React.useState('');
  const [page, setPage] = React.useState(1), [snapshot, setSnapshot] = React.useState(undefined);
  const [known, setKnown] = React.useState({});
  const [catalogOverlay, setCatalogOverlay] = React.useState({});
  const id = React.useId();
  // 资源表单报 relationships.<键>，报工表单的实际设备 / 人员直接报 <键>。
  const rows = C.fieldErrors(error), messages = Array.from(new Set(C.fieldMessages(rows, 'relationships.' + field.key).concat(C.fieldMessages(rows, field.key))));
  const invalid = messages.length > 0, describedBy = invalid ? id + '-error' : undefined;
  const request = useQuery(async signal => {
    const scope = { query, page, size: 50 };
    if (field.category) scope.category = field.category;
    if (snapshot) scope.snapshot_ref = snapshot;
    return APSResourceAPI.forNamespace('resources').list(field.kind, scope, signal);
  }, [field.kind, field.category, query, page, snapshot]);
  const response = request.result;
  React.useEffect(() => {
    if (!response) return;
    setCatalogOverlay({});
    setKnown(current => {
      const result = { ...current };
      response.data.entities.forEach(item => { result[item.ref] = item; }); return result;
    });
  }, [response]);
  const selected = React.useMemo(() => field.multiple ? value : value ? [value] : [], [field.multiple, value]);
  const selectedSet = React.useMemo(() => new Set(selected), [selected]);
  const originalByRef = React.useMemo(() => new Map(relationLabels(original, field.key).map(item => [item.ref, item])), [original, field.key]);
  const options = React.useMemo(() => {
    const rows = response ? response.data.entities : [];
    const available = new Map();
    rows.forEach(item => {
      const patch = catalogOverlay[item.ref];
      if (patch && patch.deleted) return;
      available.set(item.ref, patch ? { ...item, ...patch } : item);
    });
    Object.values(catalogOverlay).forEach(patch => {
      if (!patch.deleted && !available.has(patch.ref)) available.set(patch.ref, patch);
    });
    selected.forEach(ref => {
      if (catalogOverlay[ref] && catalogOverlay[ref].deleted) return;
      if (!available.has(ref)) {
        const old = originalByRef.get(ref);
        available.set(ref, known[ref] || { ref, label: old && old.label || '原关联（未在当前选项中）', status: 'missing', fields: {} });
      }
    });
    return Array.from(available.values());
  }, [response, selected, originalByRef, known, catalogOverlay]);
  function selectable(item) { return (item.status === 'active' || field.kind === 'op_type' && item.status === null) && (!field.category || [field.category, 'both'].includes(item.fields.category)); }
  // 目录维护只从单选的设备组、班次字段打开；changes 是这次维护里每条有回执的记录（至少一条）。
  // known 记跨页已选项的名称；catalogOverlay 让未选的新建项在候选重读期间也能出现，并带上删除标记。
  function applyCatalogChanges(changes) {
    setKnown(current => {
      const next = { ...current };
      changes.forEach(item => {
        if (item.deleted) delete next[item.ref];
        else next[item.ref] = { ...(next[item.ref] || {}), ...item };
      });
      return next;
    });
    setCatalogOverlay(current => {
      const next = { ...current };
      changes.forEach(item => { next[item.ref] = item; });
      return next;
    });
    const chosen = changes.find(item => item.ref === value);
    if (chosen && (chosen.deleted || !selectable(chosen) && !originalByRef.has(value))) onChange('');
    if (page === 1 && snapshot === undefined) request.reload();
    else { setPage(1); setSnapshot(undefined); }
  }
  function choose(ref, checked) {
    if (field.multiple) onChange(checked ? (selectedSet.has(ref) ? selected : selected.concat(ref)) : selected.filter(item => item !== ref));
    else onChange(ref);
  }
  const changePage = next => { setSnapshot(response.meta.snapshot_ref); setPage(next); };
  const runSearch = () => {
    if (query === search && page === 1 && snapshot === undefined) request.reload();
    else { setQuery(search); setPage(1); setSnapshot(undefined); }
  };
  return <div className={'field wb-field wb-choice' + (field.multiple ? ' full' : '') + (invalid ? ' err' : '')} data-field-path={'relationships.' + field.key}>
    <label htmlFor={id}>{field.label}</label>
    <div className="rowact"><div className="search wb-choice-search"><span className="ic"><Icon name="search" /></span>
      <input aria-label={'搜索' + field.label} value={search} disabled={disabled} onChange={event => setSearch(event.target.value)} onKeyDown={event => {
        if (event.key === 'Enter') { event.preventDefault(); runSearch(); }
      }} /></div><Button icon="search" aria-label={'执行' + field.label + '搜索'} disabled={disabled} onClick={runSearch} /></div>
    {field.multiple ? <div id={id} role="group" aria-label={field.label} aria-invalid={invalid || undefined} aria-describedby={describedBy} tabIndex={invalid ? -1 : undefined} className="fchips wb-choice-options">
      {options.map(item => {
        const isSelected = selectedSet.has(item.ref);
        return <label key={item.ref} className={'fchip wb-choice-option' + (isSelected ? ' on' : '')}>
          <input type="checkbox" className="wb-choice-check" checked={isSelected}
            disabled={disabled || (!isSelected && !selectable(item))} onChange={event => choose(item.ref, event.target.checked)} />
          <span className="wb-choice-label">{item.label}{!selectable(item) ? '（停用 / 未确认）' : ''}</span></label>;
      })}</div> :
      <select id={id} value={value} disabled={disabled} aria-invalid={invalid || undefined} aria-describedby={describedBy} onChange={event => choose(event.target.value)}>
        <option value="">未选</option>{options.map(item => <option key={item.ref} value={item.ref} disabled={!selectable(item) && item.ref !== value}>
          {item.label}{!selectable(item) ? '（停用 / 未确认）' : ''}</option>)}</select>}
    {invalid && <span id={describedBy} className="wb-field-error">{messages.join(' ')}</span>}
    {request.loading && <span role="status" className="fhint">正在读取选项…</span>}
    <ErrorBox error={request.error} />
    {request.error && <Button disabled={disabled} onClick={() => { if (page === 1 && snapshot === undefined) request.reload(); else { setPage(1); setSnapshot(undefined); } }}>刷新选项</Button>}
    {response && <Pager page={response.data.page} unit="项" label={field.label} disabled={disabled} onPage={changePage} />}
    {field.catalog && <Button icon="plus" busy={catalogBusy} disabled={disabled} onClick={() => onCatalog(field, applyCatalogChanges)}>维护{field.label}</Button>}
  </div>;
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
  if (!Object.prototype.hasOwnProperty.call(titles, kind)) throw new TypeError('empty_state_kind_unknown: ' + kind);
  if ((kind === 'filtered' || kind === 'error') && !action) throw new TypeError('empty_state_requires_action: ' + kind);
  // A bare <button> action inside a form must not submit it; the shared Button already defaults to type="button".
  const actions = React.Children.map(action, child => child && child.type === 'button' && !child.props.type ? React.cloneElement(child, { type: 'button' }) : child);
  return <div className={'wb-empty wb-empty-' + kind} role={kind === 'error' ? undefined : 'status'} aria-busy={kind === 'loading' || undefined}>
    <p className="wb-empty-title">{title || titles[kind]}</p>
    {hint && <p className="wb-empty-hint">{hint}</p>}
    {kind === 'error' && error && <ErrorBox error={error} />}
    {action && <div className="wb-empty-action">{actions}</div>}</div>;
}
function Pager({ page = 1, pages, total, size, sizes, unit = '项', onPage, onSize, disabled, busy, label = '记录', sizeLabel,
  mode = 'pages', hasPrevious, hasNext, onPrevious, onNext, showPageSelect = false, showPageJump = false, jumpLabel = '跳转页码', jumpActionLabel = '跳转' }) {
  const data = page && typeof page === 'object' ? page : { number: page, pages, total, size };
  const number = data.number || 1, count = data.total == null ? total : data.total, perPage = data.size || size;
  const pageCount = data.pages ?? pages;
  const [jump, setJump] = React.useState(String(number)), [jumpError, setJumpError] = React.useState(false);
  const jumpErrorId = React.useId();
  React.useEffect(() => { setJump(String(number)); setJumpError(false); }, [number]);
  if (!['pages', 'cursor'].includes(mode)) throw new TypeError('pager_mode_unknown: ' + mode);
  const locked = disabled || busy;
  const previous = mode === 'cursor' ? !!hasPrevious : number > 1;
  const next = mode === 'cursor' ? !!hasNext : pageCount != null && number < pageCount;
  const previousAction = onPrevious || (onPage && (() => onPage(number - 1)));
  const nextAction = onNext || (onPage && (() => onPage(number + 1)));
  function goToPage() {
    if (pageCount == null) return;
    const target = Number(jump);
    if (!/^\d+$/.test(jump) || !Number.isSafeInteger(target) || target < 1 || target > pageCount) { setJumpError(true); return; }
    setJumpError(false); onPage(target);
  }
  return <nav className="wb-pager" aria-label={label + '分页'} aria-busy={busy || undefined}>
    <span className="wb-pager-summary">{mode === 'cursor' ? '按读取顺序翻页' : <>{count != null && <>共 {count} {unit} · </>}第 {number}{pageCount != null && <> / {pageCount}</>} 页</>}</span>
    <div className="wb-pager-actions">
      {mode === 'pages' && showPageSelect && onPage && <label className="wb-pager-size">页码<select aria-label={label + '页码'} value={number} disabled={locked || pageCount == null} onChange={event => onPage(Number(event.target.value))}>
        {(pageCount ? Array.from({ length: pageCount }, (_, index) => index + 1) : [number]).map(value => <option key={value} value={value}>{value}</option>)}</select></label>}
      {mode === 'pages' && showPageJump && onPage && <div className="wb-pager-jump">
        <input type="number" aria-label={jumpLabel} aria-invalid={jumpError || undefined} aria-describedby={jumpError ? jumpErrorId : undefined} min={1} max={pageCount} step={1} value={jump} disabled={locked || pageCount == null}
          onChange={event => { setJump(event.target.value); setJumpError(false); }} onKeyDown={event => { if (event.key === 'Enter') { event.preventDefault(); goToPage(); } }} />
        <Button aria-label={jumpActionLabel} disabled={locked || pageCount == null} onClick={goToPage}>跳转</Button>
        {jumpError && <span id={jumpErrorId} role="status" className="wb-field-error">请输入 1 到 {pageCount} 之间的页码。</span>}</div>}
      {onSize && <label className="wb-pager-size">每页<select aria-label={sizeLabel || label + '每页条数'} value={perPage} disabled={locked} onChange={event => onSize(Number(event.target.value))}>
        {!sizes.includes(perPage) && <option value={perPage} disabled>{perPage} {unit}（当前）</option>}
        {sizes.map(value => <option key={value} value={value}>{value} {unit}</option>)}</select></label>}
      <Button icon="chevron-left" aria-label={label + '上一页'} disabled={locked || !previous || !previousAction} onClick={previousAction}>上一页</Button>
      <Button icon="chevron-right" aria-label={label + '下一页'} disabled={locked || !next || !nextAction} onClick={nextAction}>下一页</Button>
    </div></nav>;
}
// 时间轴缩放：计划甘特、候选甘特、值班台分析时间轴共用同一组按钮、叫法和快捷键（+ 或 = 放大，- 缩小，F 显示完整范围）。
// 上限由各时间轴按自己的绘制方式（DOM 或 canvas）和时间跨度申报，这里只负责一致地呈现和夹紧。
function timelineZoomStep(zoom, direction, max) { return Math.max(1, Math.min(max, direction > 0 ? zoom * 2 : zoom / 2)); }
function timelineZoomKey(event) {
  if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey || event.target.closest('input,textarea,select,[role=dialog]')) return null;
  if (event.key === '+' || event.key === '=') return 'in';
  if (event.key === '-') return 'out';
  if (event.key === 'f' || event.key === 'F') return 'fit';
  return null;
}
function TimelineZoom({ zoom, max, scope = '', onZoom, onFit, disabled, className = 'btn', fitClassName }) {
  const axis = scope + '时间轴', range = scope + '时间范围';
  return <><Button icon="minus" className={className} aria-label={'缩小' + axis} title={'缩小' + axis + ' (-)'} disabled={disabled || zoom <= 1} onClick={() => onZoom(timelineZoomStep(zoom, -1, max))} />
    <span className="wb-zoom-level">{WorkbenchFormat.number(zoom, { digits: 2, trim: true })}×</span>
    <Button icon="plus" className={className} aria-label={'放大' + axis} title={'放大' + axis + ' (+)'} disabled={disabled || zoom >= max} onClick={() => onZoom(timelineZoomStep(zoom, 1, max))} />
    <Button icon="unfold-vertical" className={(fitClassName || className) + ' wb-zoom-fit'} aria-label={'显示完整' + range} title={'显示完整' + range + ' (F)'} disabled={disabled || zoom <= 1} onClick={onFit} /></>;
}
const ResourceControls = { Icon, Button, Search, ErrorBox, Issues, Status, Modal, Relation, relationLabels, Choice, Field, FieldCell, focusFirstInvalid, MetricValue, EmptyState, Pager, TimelineZoom, timelineZoomKey, timelineZoomStep, focusOrigin, restoreCandidate };

export {
  ResourceControls,
  Icon,
  Button,
  Search,
  ErrorBox,
  Issues,
  Status,
  Modal,
  Relation,
  relationLabels,
  Choice,
  Field,
  FieldCell,
  focusFirstInvalid,
  MetricValue,
  EmptyState,
  Pager,
  TimelineZoom,
  timelineZoomKey,
  timelineZoomStep,
  focusOrigin,
  restoreCandidate
};
export default ResourceControls;
