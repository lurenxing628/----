import { Button, Icon } from './ResourceControls.jsx';
import ResourceTableFilter from './ResourceTableFilter.jsx';
import M from './ResourceTableFilterModel.js';
import React from './shared/runtime/react.js';

function useResize({ columnKey, kind, scopeKey, width, disabled, onResize }, holder) {
  const drag = React.useRef(null),
    live = React.useRef(null),
    [measured, setMeasured] = React.useState(56),
    [moving, setMoving] = React.useState(false);
  live.current = { columnKey, kind, disabled, onResize };
  function measure() {
    const th = holder.current && holder.current.closest('th');
    return Math.max(56, Math.round(th ? th.getBoundingClientRect().width : Number.isFinite(width) ? width : 56));
  }
  React.useLayoutEffect(() => {
    const th = holder.current && holder.current.closest('th');
    if (!th) return;
    const update = () => setMeasured(measure()),
      observer = new ResizeObserver(update);
    update();
    observer.observe(th);
    return () => observer.disconnect();
  }, [columnKey, kind, holder]);
  function finish(revert) {
    const state = drag.current;
    if (!state) return;
    drag.current = null;
    state.cleanup();
    if (state.node.hasPointerCapture(state.pointerId)) state.node.releasePointerCapture(state.pointerId);
    document.body.style.cursor = state.cursor;
    document.body.style.userSelect = state.userSelect;
    setMoving(false);
    if (
      revert &&
      !live.current.disabled &&
      live.current.columnKey === state.columnKey &&
      live.current.kind === state.kind
    )
      state.resize(state.startWidth);
  }
  React.useEffect(() => () => finish(false), [columnKey, kind, scopeKey, disabled]);
  function start(event) {
    if (disabled || event.button !== 0 || drag.current) return;
    event.preventDefault();
    event.stopPropagation();
    const node = event.currentTarget,
      startWidth = measure(),
      state = {
        node,
        pointerId: event.pointerId,
        startX: event.clientX,
        startWidth,
        columnKey,
        kind,
        resize: onResize,
        last: startWidth,
        cursor: document.body.style.cursor,
        userSelect: document.body.style.userSelect,
      };
    function move(next) {
      if (next.pointerId !== state.pointerId || drag.current !== state) return;
      if (live.current.disabled || live.current.columnKey !== state.columnKey || live.current.kind !== state.kind) {
        finish(false);
        return;
      }
      next.preventDefault();
      const value = Math.max(56, Math.round(state.startWidth + next.clientX - state.startX));
      if (value !== state.last) {
        state.last = value;
        state.resize(value);
      }
    }
    function end(next) {
      if (next.pointerId === state.pointerId) finish(false);
    }
    function key(next) {
      if (next.key === 'Escape') {
        next.preventDefault();
        next.stopImmediatePropagation();
        finish(true);
      }
    }
    state.cleanup = () => {
      node.removeEventListener('pointermove', move);
      node.removeEventListener('pointerup', end);
      node.removeEventListener('pointercancel', end);
      node.removeEventListener('lostpointercapture', end);
      window.removeEventListener('keydown', key, true);
    };
    drag.current = state;
    setMoving(true);
    node.setPointerCapture(event.pointerId);
    document.body.style.cursor = 'col-resize';
    document.body.style.userSelect = 'none';
    node.addEventListener('pointermove', move);
    node.addEventListener('pointerup', end);
    node.addEventListener('pointercancel', end);
    node.addEventListener('lostpointercapture', end);
    window.addEventListener('keydown', key, true);
  }
  function keyboard(event) {
    if (disabled || event.altKey || event.ctrlKey || event.metaKey) return;
    let next;
    if (event.key === 'Home') next = 56;
    else if (event.key === 'ArrowLeft' || event.key === 'ArrowRight')
      next = measure() + (event.key === 'ArrowLeft' ? -1 : 1) * (event.shiftKey ? 32 : 8);
    else return;
    event.preventDefault();
    event.stopPropagation();
    onResize(Math.max(56, Math.round(next)));
  }
  return { currentWidth: measured, moving, start, keyboard };
}
function ResourceTableHeader({
  column,
  kind,
  scope,
  sort,
  direction,
  sortActive,
  onSort,
  onFilter,
  filter = null,
  matchingCount,
  width,
  onResize,
  disabled = false,
  scopeTransform = M.toolbarScope,
  pageSize = 100,
}) {
  const holder = React.useRef(null),
    [opened, setOpened] = React.useState(null);
  const baseScope = scopeTransform(scope, column.key),
    scopeKey = M.signature(baseScope),
    identity = M.signature({ kind, column: column.key, scope: baseScope });
  const resize = useResize({ columnKey: column.key, kind, scopeKey, width, disabled, onResize }, holder);
  const sorted = !!sortActive && sort === column.key,
    next = !sorted ? 'asc' : direction === 'asc' ? 'desc' : null;
  // 排序按钮说按什么排：排序依据与列头不同的列另传 sortTitle（校准“偏差”列按绝对偏差排），其余列就是列头。
  const sortTitle = column.sortTitle || column.title;
  const preparedRule = React.useMemo(() => {
    try {
      return { rule: M.ruleSet(filter), error: null };
    } catch (error) {
      return { rule: M.ruleSet(null), error };
    }
  }, [filter]);
  const filtered = preparedRule.rule.mode === 'include' || preparedRule.rule.keys.size > 0;
  function close(restore) {
    const owner = opened && opened.owner;
    setOpened(null);
    if (
      restore &&
      owner &&
      owner.isConnected &&
      !owner.disabled &&
      !owner.closest('[hidden],[inert],[aria-hidden="true"]')
    ) {
      owner.focus({ preventScroll: true });
    }
  }
  React.useEffect(() => {
    setOpened(null);
  }, [identity, disabled]);
  const current = opened && opened.identity === identity && !disabled;
  return (
    <span
      ref={holder}
      className="wb-resource-th"
      data-column-key={column.key}
      data-sort-direction={sorted ? direction : undefined}
      style={{
        display: 'flex',
        alignItems: 'center',
        gap: 3,
        minWidth: 0,
        width: '100%',
        position: 'relative',
        paddingRight: 5,
        boxSizing: 'border-box',
      }}
    >
      <span className="wb-th-sort-shell">
        <Button
          className="wb-th-sort"
          disabled={disabled}
          title={sortTitle + '：' + (next === 'asc' ? '升序' : next === 'desc' ? '降序' : '恢复默认顺序')}
          aria-label={sortTitle + '排序'}
          style={{ justifyContent: column.numeric ? 'flex-end' : 'flex-start' }}
          onClick={(event) => {
            event.stopPropagation();
            onSort(column.key, next);
          }}
        >
          <span className="wb-th-title">{column.title}</span>
          {sorted && (
            <span className="wb-th-sort-glyph" aria-hidden="true">
              <span style={direction === 'asc' ? { transform: 'rotate(180deg)' } : undefined}>
                <Icon name="chevron-down" />
              </span>
            </span>
          )}
        </Button>
      </span>
      <Button
        className="wb-th-filter"
        icon="search"
        disabled={disabled}
        aria-label={'筛选' + column.title}
        aria-haspopup="dialog"
        aria-expanded={!!current}
        aria-pressed={filtered}
        title={'筛选' + column.title + (filtered ? '（已筛选）' : '')}
        onClick={(event) => {
          event.stopPropagation();
          if (current) close(true);
          else setOpened({ owner: event.currentTarget, identity });
        }}
      />
      <span
        role="separator"
        aria-orientation="vertical"
        aria-label={'调整' + column.title + '列宽'}
        aria-valuemin={56}
        aria-valuenow={resize.currentWidth}
        aria-valuetext={resize.currentWidth + ' 像素'}
        aria-disabled={disabled}
        tabIndex={disabled ? -1 : 0}
        className="wb-th-resize"
        data-dragging={resize.moving || undefined}
        onPointerDown={resize.start}
        onKeyDown={resize.keyboard}
        onClick={(event) => event.stopPropagation()}
      />
      {current && (
        <ResourceTableFilter
          {...{ column, kind, baseScope, scopeKey, preparedRule, matchingCount, onFilter, pageSize }}
          owner={opened.owner}
          onClose={close}
        />
      )}
    </span>
  );
}

export { ResourceTableHeader };
export default ResourceTableHeader;
