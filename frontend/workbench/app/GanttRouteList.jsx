import React from './shared/runtime/react.js';
import { Button } from './ResourceControls.jsx';
import G from './GanttGraph.js';
import F from './WorkbenchFormat.js';

const pieceLabel = (node) => (node.piece_id === null ? '共同工序' : '分件 ' + node.piece_id);
const operationLabel = (node) => node.sequence + ' ' + node.process_label;
function RouteGroup({ group, target, previous, loadedRefs, onSelect, disabled, collapsible }) {
  const [open, setOpen] = React.useState(() => group.pieceId === null || group.pieceId === target.piece_id);
  const label = group.pieceId === null ? '共同工序' : '分件 ' + group.pieceId;
  const children = (!collapsible || open) && (
    <ul className="gantt-route-list">
      {group.nodes.map((node) => {
        const outside = !loadedRefs.has(node.task_ref),
          parents = previous.get(node.task_ref);
        const start = F.dateTime(node.start),
          end = F.dateTime(node.end),
          sameDay = start.slice(0, 10) === end.slice(0, 10);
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
              aria-current={node.task_ref === target.task_ref ? 'step' : undefined}
              aria-label={'定位工序 ' + pieceLabel(node) + ' · ' + operationLabel(node)}
              onClick={() => onSelect(node.task_ref)}
              title={
                F.dateTime(node.start, { seconds: true, fractions: true }) +
                ' 至 ' +
                F.dateTime(node.end, { seconds: true, fractions: true })
              }
            >
              <strong>{operationLabel(node)}</strong>
              <small>
                {start.slice(5)} → {end.slice(sameDay ? 11 : 5)}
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
                    aria-label={'定位前序 ' + pieceLabel(parent) + ' · ' + operationLabel(parent)}
                  >
                    {pieceLabel(parent)} · {operationLabel(parent)}
                  </Button>
                ))}
              </div>
            )}
          </li>
        );
      })}
    </ul>
  );
  return collapsible ? (
    <details className="gantt-route-group" open={open} onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary className="gantt-route-group-heading">
        {label}
        <small> · {group.nodes.length} 道</small>
      </summary>
      {children}
    </details>
  ) : (
    <div className="gantt-route-group">
      <h4>{label}</h4>
      {children}
    </div>
  );
}
function GanttRouteList({ index, targetRef, loadedRefs, onSelect, disabled = false, collapsible = false }) {
  const graph = index.graph;
  const route = React.useMemo(() => G.route(index, targetRef), [index, targetRef]);
  const pieceCount = route ? route.groups.filter((group) => group.pieceId !== null).length : 0,
    missing = index.missingPredecessors.get(targetRef);
  return (
    <section className="gantt-route" aria-label="完整工艺路线">
      <h3>完整工艺路线</h3>
      {graph.state !== 'available' ? (
        <p className="gantt-route-summary">{graph.reason}</p>
      ) : !route ? (
        <p className="gantt-route-summary">此工序未安排，暂无甘特节点。</p>
      ) : (
        <>
          <p className="gantt-route-summary">
            {route.target.batch_id} · {route.count} 道已安排{pieceCount > 0 && ' · ' + pieceCount + ' 个分件'}
            。点击工序定位；前序按实际关系显示。
          </p>
          {route.groups.map((group) => (
            <RouteGroup
              key={JSON.stringify([route.target.batch_id, route.target.piece_id, group.pieceId])}
              group={group}
              target={route.target}
              previous={route.previous}
              loadedRefs={loadedRefs}
              onSelect={onSelect}
              disabled={disabled}
              collapsible={collapsible}
            />
          ))}
          {missing > 0 && <p className="plan-muted">所选工序有 {missing} 道前序未在本计划安排。</p>}
        </>
      )}
    </section>
  );
}
export { GanttRouteList };
export default GanttRouteList;
