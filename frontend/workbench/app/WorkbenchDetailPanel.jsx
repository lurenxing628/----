import React from './shared/runtime/react.js';
import ResourceControls from './ResourceControls.jsx';
import { useDetailStack } from './shared/ui/detail-stack.js';

function WorkbenchDetailPanel({
  title,
  subtitle,
  actions,
  onClose,
  children,
  detailKey,
  triggerRef,
  autoFocus = false,
  onFocused,
  className = '',
}) {
  const panel = React.useRef(null),
    heading = React.useRef(null),
    trigger = React.useRef(null),
    focused = React.useRef(onFocused);
  focused.current = onFocused;
  const id = React.useId();
  // 抽屉都挂在 .wb-detail-layout 里：并排 / 堆叠由共享并排预算按容器实测决定；这条测量先于下面的聚焦与滚入执行。
  const isStacked = useDetailStack(panel, '.wb-detail-layout');
  React.useLayoutEffect(() => {
    if (!autoFocus) return;
    const external = triggerRef && triggerRef.current;
    const active = external || document.activeElement;
    if (active && !panel.current.contains(active) && active !== document.body) trigger.current = active;
    heading.current.focus({ preventScroll: true });
    const rect = heading.current.getBoundingClientRect();
    const bounds = panel.current.closest('.page-content').getBoundingClientRect();
    if (isStacked() || rect.top < bounds.top || rect.bottom > bounds.bottom)
      panel.current.scrollIntoView({ block: 'start', inline: 'nearest' });
    if (focused.current) focused.current();
  }, [detailKey, autoFocus]);
  function handleClose() {
    if (!onClose) return;
    const previous = (triggerRef && triggerRef.current) || trigger.current;
    onClose();
    queueMicrotask(() => {
      if (
        previous &&
        previous.isConnected &&
        !previous.disabled &&
        previous.getClientRects().length &&
        !document.querySelector('[role="dialog"][aria-modal="true"]')
      )
        previous.focus({ preventScroll: true });
    });
  }
  return (
    <aside
      ref={panel}
      className={'wb-detail ' + className}
      role="region"
      aria-labelledby={id}
      onKeyDown={(event) => {
        if (
          event.key !== 'Escape' ||
          event.defaultPrevented ||
          event.target.closest('[data-wb-table-filter],.wb-control-popup,[role="dialog"]')
        )
          return;
        if (onClose) {
          event.preventDefault();
          event.stopPropagation();
          handleClose();
        }
      }}
    >
      <header className="wb-detail-header">
        <div className="wb-detail-heading">
          <h2 id={id} ref={heading} tabIndex={-1}>
            {title}
          </h2>
          {subtitle && <p>{subtitle}</p>}
        </div>
        {onClose && <ResourceControls.Button icon="x" aria-label={'关闭' + title} onClick={handleClose} />}
      </header>
      {actions && <div className="wb-detail-actions">{actions}</div>}
      <div className="wb-detail-body">{children}</div>
    </aside>
  );
}

export { WorkbenchDetailPanel };
export default WorkbenchDetailPanel;
