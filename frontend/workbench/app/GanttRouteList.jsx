import React from './shared/runtime/react.js';
import { Button } from './ResourceControls.jsx';
import G from './GanttGraph.js';
import F from './WorkbenchFormat.js';

const operationLabel = (node) => node.sequence + ' ' + node.process_label;
function GanttRouteList({
  index,
  targetRef,
  loadedRefs,
  onSelect,
  disabled = false,
  collapsible = false,
  children = null,
}) {
  const [open, setOpen] = React.useState(true);
  const route = React.useMemo(() => G.route(index, targetRef), [index, targetRef]);
  const missing = index.missingPredecessors.get(targetRef);
  const content =
    !collapsible || open ? (
      children != null ? (
        children
      ) : !route ? (
        <p className="gantt-route-summary">该工序暂未排程。</p>
      ) : (
        <>
          <p className="gantt-route-summary">
            {route.target.batch_id} · {route.count} 道工序，点击工序定位。
          </p>
          <ul className="gantt-route-list">
            {route.nodes.map((node) => {
              const outside = !loadedRefs.has(node.task_ref),
                parents = route.previous.get(node.task_ref);
              const range = F.rangeParts(node.start, node.end);
              return (
                <li
                  key={node.task_ref}
                  className="gantt-route-node"
                  data-gantt-route-node={node.task_ref}
                  data-outside={outside || undefined}
                >
                  <Button
                    className="btn gantt-route-select"
                    data-wb-print-value
                    disabled={disabled}
                    aria-current={node.task_ref === route.target.task_ref ? 'step' : undefined}
                    aria-label={`定位工序 ${operationLabel(node)}`}
                    onClick={() => onSelect(node.task_ref)}
                    title={range.title}
                  >
                    <strong>{operationLabel(node)}</strong>
                    <small>
                      {range.text}
                      {outside && ' · 范围外'}
                    </small>
                  </Button>
                  {!!parents.length && (
                    <div className="gantt-route-dependencies">
                      <span>前序</span>
                      {parents.map((parent) => (
                        <Button
                          key={parent.task_ref}
                          className="linkbtn gantt-route-predecessor"
                          disabled={disabled}
                          onClick={() => onSelect(parent.task_ref)}
                          aria-label={`定位前序 ${operationLabel(parent)}`}
                        >
                          {operationLabel(parent)}
                        </Button>
                      ))}
                    </div>
                  )}
                </li>
              );
            })}
          </ul>
          {missing > 0 && <p className="plan-muted">所选工序有 {missing} 道前序未在本计划安排。</p>}
        </>
      )
    ) : null;
  return collapsible ? (
    <details
      className="wb-gantt-detail-section gantt-route"
      aria-label="完整工艺路线"
      open={open}
      onToggle={(event) => setOpen(event.currentTarget.open)}
    >
      <summary>完整工艺路线</summary>
      {open && <div className="wb-gantt-detail-section-body">{content}</div>}
    </details>
  ) : (
    <section className="gantt-route" aria-label="完整工艺路线">
      <h3>完整工艺路线</h3>
      {content}
    </section>
  );
}
export { GanttRouteList };
export default GanttRouteList;
