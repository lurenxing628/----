import React from './shared/runtime/react.js';
import ResourceControls from './ResourceControls.jsx';

function Controls({ graph, onChange, active, geometry, onClear }) {
  if (graph.state === 'unavailable')
    return (
      <div className="wb-gantt-graph-note" role="status">
        工序关联暂不可用：{graph.reason}
      </div>
    );
  if (graph.nodes_complete === false) return null;
  const chain = active.mode === 'critical',
    related = active.mode === 'related',
    unseen = related ? active.highlighted.size - geometry.relatedVisible : 0,
    criticalUnseen = active.critical.size - geometry.criticalVisible;
  return (
    <div className="wb-gantt-graph-tools">
      <label title="开启后显示全部关键链，关闭后可查看单个工序的前后关联。">
        <input type="checkbox" checked={chain} onChange={(event) => onChange(event.target.checked)} />
        显示关键链连线
      </label>
      <span>
        {chain && active.highlighted && <i className="wb-gantt-chain-swatch" />}
        {active.critical.size} 道关键工序{criticalUnseen > 0 && '（画面外 ' + criticalUnseen + ' 道）'}
      </span>
      <div className="wb-gantt-route-caption" data-gantt-route-count={related || undefined}>
        {related ? (
          <>
            <i className="wb-gantt-route-swatch" />
            {active.target.batch_id} ·{' '}
            {active.target.piece_id === null ? '全部工艺分支' : '分件 ' + active.target.piece_id + ' 的完整工艺'}{' '}
            {active.highlighted.size} 道{unseen > 0 && '（画面外 ' + unseen + ' 道）'}
          </>
        ) : chain ? (
          '关闭关键链连线后可查看工序前后关联。'
        ) : (
          '指向工序查看前后关联，点击保留。'
        )}
      </div>
      <ResourceControls.Button
        className="btn mini"
        style={{ visibility: onClear ? 'visible' : 'hidden' }}
        disabled={!onClear}
        onClick={onClear}
      >
        清除选择
      </ResourceControls.Button>
    </div>
  );
}
// 打印态按有序纵向区间 [{ top, bottom }] 一次性二分分桶连线路径，避免每泳道或续带重复扫描全量 geometry.paths。
function bucketPaths(paths, bands) {
  const buckets = bands.map(() => []);
  for (const edge of paths) {
    let low = 0,
      high = bands.length;
    while (low < high) {
      const mid = (low + high) >> 1;
      if (bands[mid].bottom <= edge.top) low = mid + 1;
      else high = mid;
    }
    for (let i = low; i < bands.length && bands[i].top < edge.bottom; i++) buckets[i].push(edge);
  }
  return buckets;
}
function Lines({ geometry, paths, width, height, labelWidth, top = 0, rowTop = null }) {
  // Printed rows paginate independently. Each row or continuation band receives its pre-bucketed vertical slice.
  const drawn = paths || geometry.paths;
  return (
    <svg
      className="wb-gantt-graph-lines"
      style={{ left: labelWidth, top, width, height }}
      viewBox={'0 ' + (rowTop === null ? 0 : rowTop) + ' ' + width + ' ' + Math.max(1, height)}
      preserveAspectRatio="none"
      aria-label="关键链与工序前后关联"
      data-gantt-graph-lines
      data-gantt-graph-slice={rowTop === null ? undefined : rowTop}
    >
      {drawn.map((edge) => (
        <path
          key={[
            edge.from_task_ref,
            edge.from_segment ?? '',
            edge.to_task_ref,
            edge.to_segment ?? '',
            edge.edge_type,
          ].join(':')}
          d={edge.d}
          data-gantt-edge={edge.edge_type}
          data-gantt-edge-kind={edge.kind}
          data-from-task={edge.from_task_ref}
          data-to-task={edge.to_task_ref}
          strokeDasharray={edge.edge_type === 'process' ? undefined : '5 4'}
        />
      ))}
    </svg>
  );
}
const GanttGraphLayer = { Controls, Lines, bucketPaths };
export { GanttGraphLayer, Controls, Lines, bucketPaths };
export default GanttGraphLayer;
