import React from './shared/runtime/react.js';
import { acquireScrollLock, focusableItems, hasOpenModal } from './ResourceControls.jsx';

function Axis({ axis, width, offset = 0, printing = false }) {
  const x = (value) => (printing ? (value / width) * 100 + '%' : value - offset);
  return (
    <div className="wb-gantt-axis">
      {axis.bands.map((band) => (
        <div
          className="wb-gantt-axis-band"
          key={band.at}
          style={{ left: x(band.x), width: printing ? (band.width / width) * 100 + '%' : band.width }}
          title={band.title}
        >
          {band.label}
        </div>
      ))}
      {axis.ticks.map((tick) => (
        <div className="wb-gantt-axis-tick" key={tick.at} style={{ left: x(tick.x) }}>
          {tick.showLabel && tick.label}
        </div>
      ))}
    </div>
  );
}
function ExpandableFrame({ frameRef, className = '', render, ...props }) {
  const [expanded, setExpanded] = React.useState(false);
  const trigger = React.useRef(null);
  React.useEffect(() => {
    if (!expanded) return;
    const releaseScroll = acquireScrollLock();
    const node = frameRef.current;
    if (document.activeElement && !node.contains(document.activeElement)) {
      (focusableItems(node)[0] || node).focus({ preventScroll: true });
    }
    const onKeyDown = (event) => {
      if (event.defaultPrevented || hasOpenModal()) return;
      if (event.key === 'Escape') {
        if (
          event.target.closest &&
          event.target.closest('input,textarea,select,[data-wb-table-filter],.wb-control-popup')
        )
          return;
        event.preventDefault();
        setExpanded(false);
        return;
      }
      if (event.key !== 'Tab') return;
      if (event.target.closest && event.target.closest('[data-wb-table-filter],.wb-control-popup')) return;
      const items = focusableItems(node),
        start = items[0] || node,
        end = items[items.length - 1] || node;
      const active = document.activeElement;
      if (event.shiftKey && (active === start || active === node || !node.contains(active))) {
        event.preventDefault();
        end.focus();
      } else if (!event.shiftKey && (active === end || active === node || !node.contains(active))) {
        event.preventDefault();
        start.focus();
      }
    };
    const onFocusIn = (event) => {
      if (hasOpenModal() || node.contains(event.target)) return;
      if (event.target.closest && event.target.closest('[data-wb-table-filter],.wb-control-popup')) return;
      (focusableItems(node)[0] || node).focus({ preventScroll: true });
    };
    document.addEventListener('keydown', onKeyDown);
    document.addEventListener('focusin', onFocusIn);
    return () => {
      releaseScroll();
      document.removeEventListener('keydown', onKeyDown);
      document.removeEventListener('focusin', onFocusIn);
      if (trigger.current && trigger.current.isConnected) trigger.current.focus();
    };
  }, [expanded]);
  const toggle = (event) => {
    if (!expanded) trigger.current = event.currentTarget;
    setExpanded((value) => !value);
  };
  return (
    <div
      {...props}
      ref={frameRef}
      tabIndex={expanded ? -1 : undefined}
      className={className + (expanded ? ' wb-gantt-expanded' : '')}
    >
      {render({ expanded, toggle })}
    </div>
  );
}
// 同一指针位置盖住多条安排时的消歧列表：pick = { x, y, options, trigger }，options 按时间先后（GanttPresentation.pickOption），
// 在指针附近展开。鼠标点选，或 ArrowUp / ArrowDown / Home / End 移动、Enter / 空格选定，交给 onChoose(item)；Escape、Tab 离开或点在
// 列表外只关闭。关闭（onClose）时焦点还给打开它的元素 trigger。列表接住全部按键，不让甘特的快捷键（缩放、定位）在列表里生效。
function PickList({ pick, onChoose, onClose }) {
  const { x, y, options, trigger } = pick,
    id = React.useId();
  const list = React.useRef(null),
    activeOption = React.useRef(null),
    [active, setActive] = React.useState(0);
  function close() {
    onClose();
    trigger.focus({ preventScroll: true });
  }
  function choose(option) {
    close();
    onChoose(option.item);
  }
  React.useLayoutEffect(() => {
    list.current.focus({ preventScroll: true });
  }, []);
  React.useLayoutEffect(() => {
    const box = list.current,
      rect = activeOption.current.getBoundingClientRect(),
      bounds = box.getBoundingClientRect();
    if (rect.bottom > bounds.bottom) box.scrollTop += rect.bottom - bounds.bottom;
    else if (rect.top < bounds.top) box.scrollTop -= bounds.top - rect.top;
  }, [active]);
  React.useEffect(() => {
    const outside = (event) => {
      if (!list.current.contains(event.target)) close();
    };
    document.addEventListener('pointerdown', outside, true);
    return () => document.removeEventListener('pointerdown', outside, true);
  }, []);
  return (
    <div
      ref={list}
      role="listbox"
      tabIndex={-1}
      className="wb-control-popup wb-gantt-pick"
      aria-label={'此处重叠 ' + options.length + ' 条安排，选择要查看的一条'}
      aria-activedescendant={id + active}
      style={{
        left: Math.max(8, Math.min(x + 8, innerWidth - 336)),
        top: Math.max(8, Math.min(y + 8, innerHeight - 256)),
      }}
      onBlur={(event) => {
        if (!list.current.contains(event.relatedTarget)) onClose();
      }}
      onKeyDown={(event) => {
        event.stopPropagation();
        if (event.key === 'Escape') {
          event.preventDefault();
          close();
          return;
        }
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          choose(options[active]);
          return;
        }
        const next = { ArrowDown: active + 1, ArrowUp: active - 1, Home: 0, End: options.length - 1 }[event.key];
        if (next === undefined) return;
        event.preventDefault();
        setActive(Math.max(0, Math.min(options.length - 1, next)));
      }}
    >
      {options.map((option, index) => (
        <div
          key={option.key}
          id={id + index}
          ref={index === active ? activeOption : undefined}
          role="option"
          aria-selected={index === active}
          data-active={index === active}
          className="wb-popup-option"
          onPointerMove={() => setActive(index)}
          onPointerDown={(event) => event.preventDefault()}
          onClick={() => choose(option)}
        >
          <span>
            <strong>{option.label}</strong>
            <small>{option.detail}</small>
          </span>
        </div>
      ))}
    </div>
  );
}
const GanttPresentationUI = { Axis, ExpandableFrame, PickList };
export { GanttPresentationUI, Axis, ExpandableFrame, PickList };
export default GanttPresentationUI;
