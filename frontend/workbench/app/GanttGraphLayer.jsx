import React from './shared/runtime/react.js';
import ResourceControls from './ResourceControls.jsx';

function Controls({
  graph,
  enabled,
  onChange,
  active,
  geometry,
  onClear,
  disabled = false,
  loading = false,
  error = null,
}) {
  if (graph.state === 'unavailable')
    return (
      <div className="wb-gantt-graph-note" role="status">
        工序关联暂不可用：{graph.reason}
      </div>
    );
  const incomplete = graph.nodes_complete === false;
  const unseen = active.related.size - geometry.relatedVisible,
    criticalUnseen = active.critical.size - geometry.criticalVisible;
  return (
    <div className="wb-gantt-graph-tools">
      <label title="关键工序始终用金色标记。开启后显示全部关键链；指向或选中工序时只显示该分件工艺。">
        <input
          type="checkbox"
          checked={enabled && !incomplete}
          disabled={disabled || incomplete}
          onChange={(event) => onChange(event.target.checked)}
        />
        显示关键链连线
      </label>
      <span>
        <i className="wb-gantt-chain-swatch" />
        {incomplete ? (
          error ? (
            '关键链与工序关联读取失败'
          ) : loading ? (
            '关键链与工序关联加载中…'
          ) : (
            '关键链与工序关联未加载'
          )
        ) : (
          <>
            {active.critical.size} 道关键工序{criticalUnseen > 0 && '（画面外 ' + criticalUnseen + ' 道）'}
          </>
        )}
      </span>
      <div className="wb-gantt-route-caption" data-gantt-route-count={active.target ? true : undefined}>
        {incomplete ? (
          error ? (
            '工序关联读取失败，请重试加载。'
          ) : loading ? (
            '正在加载关键链与工序关联…'
          ) : (
            '关键链与工序关联未加载。'
          )
        ) : active.target ? (
          <>
            <i className="wb-gantt-route-swatch" />
            {active.target.batch_id} ·{' '}
            {active.target.piece_id === null ? '全部工艺分支' : '分件 ' + active.target.piece_id + ' 的完整工艺'}{' '}
            {active.related.size} 道{unseen > 0 && '（画面外 ' + unseen + ' 道）'}
          </>
        ) : (
          '指向工序查看前后关联，点击保留。'
        )}
      </div>
      <ResourceControls.Button
        className="btn mini"
        style={{ visibility: active.target ? 'visible' : 'hidden' }}
        disabled={disabled || incomplete || !active.target}
        onClick={onClear}
      >
        清除工艺聚焦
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
      data-route-active={geometry.focused || undefined}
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
