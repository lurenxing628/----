import React from './shared/runtime/react.js';
import { Button, Search, TimelineZoom } from './ResourceControls.jsx';
import M from './ActualGanttModel.js';
import PlanGanttModel from './PlanGanttModel.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchFormat from './WorkbenchFormat.js';

function Toolbar({
  view,
  patch,
  model,
  data,
  zoom,
  width,
  onZoom,
  onFit,
  onLocate,
  canLocateSelected,
  detailsOpen,
  focusTarget,
  onFocusRecent,
  onExport,
  exportReady,
}) {
  const allCollapsed = model.groups.length > 0 && model.groups.every((g) => g.collapsed);
  const summary = data.execution_summary;
  const counts = model.counts;
  const feedbackCounts = {
    all: data.items.length,
    reported: summary.complete + summary.reported,
    unreported: summary.pending,
  };
  const step = PlanGanttModel.tickStep(model.start, model.end, width);
  return (
    <div className="gb-toolbar fg-toolbar">
      <div className="fg-toolbar-main">
        <div className="seg" role="group" aria-label="甘特视图">
          {Object.entries(M.views).map(([key, label]) => (
            <button
              type="button"
              key={key}
              className={'seg-btn' + (view.mode === key ? ' on' : '')}
              aria-pressed={view.mode === key}
              onClick={() =>
                patch({
                  mode: key,
                  collapsed: view.collapsed.external === undefined ? {} : { external: view.collapsed.external },
                })
              }
            >
              {label}
            </button>
          ))}
        </div>
        <Search
          className="fg-search"
          aria-label="搜索现场甘特"
          placeholder="批次、工序、设备、人员、外协供应商"
          maxLength={200}
          value={view.query}
          onChange={(e) => patch({ query: e.target.value })}
        />
        <span className="fg-muted" data-actual-count>
          {model.groups.length} 组 · {model.items.length} / {data.task_count} 道工序
        </span>
        <label className="fg-late-filter">
          {WorkbenchTerms.overdue}
          <select
            aria-label={WorkbenchTerms.overdue + '筛选'}
            value={view.late}
            onChange={(e) => patch({ late: e.target.value })}
          >
            {Object.entries(M.lateLabels).map(([key, label]) => (
              <option key={key} value={key}>
                {label} ({counts[key]})
              </option>
            ))}
          </select>
        </label>
        <label className="fg-feedback-filter">
          报工状态
          <select aria-label="报工状态筛选" value={view.feedback} onChange={(e) => patch({ feedback: e.target.value })}>
            {Object.entries(M.feedbackLabels).map(([key, label]) => (
              <option key={key} value={key}>
                {label} ({feedbackCounts[key]})
              </option>
            ))}
          </select>
        </label>
        <Button transfer="export" disabled={!exportReady || !model.items.length} onClick={onExport}>
          导出
        </Button>
      </div>
      <div className="fg-toolbar-chart">
        <div className="fg-legend">
          <span className="fg-lg">
            <i className="fg-sw-plan" />
            原计划
          </span>
          <span className="fg-lg">
            <i className="fg-sw-act" />
            实际报工
          </span>
          <span className="fg-lg" title="零工时工序或单个报工时刻">
            <i className="wb-gantt-point-swatch" aria-hidden="true" />
            时点
          </span>
        </div>
        <div className="fg-toolbar-chart-actions">
          <Button
            className="fg-icon-button"
            icon={allCollapsed ? 'unfold-vertical' : 'fold-vertical'}
            aria-label={allCollapsed ? '全部展开' : '全部折叠'}
            disabled={!model.groups.length}
            onClick={() =>
              patch({
                collapsed: { ...view.collapsed, ...Object.fromEntries(model.groups.map((g) => [g.id, !allCollapsed])) },
              })
            }
          />
          <label className="fg-chain-toggle">
            <input
              type="checkbox"
              checked={view.onlySelected}
              disabled={!view.selected && !view.onlySelected}
              onChange={(e) => patch({ onlySelected: e.target.checked })}
            />
            只看选中
          </label>
          <Button
            icon={detailsOpen ? 'panel-right-close' : 'panel-right-open'}
            aria-expanded={detailsOpen}
            aria-controls={detailsOpen ? 'actual-gantt-detail' : undefined}
            title={!detailsOpen && !canLocateSelected ? '选择工序后查看详情' : undefined}
            disabled={!detailsOpen && !canLocateSelected}
            onClick={() => patch({ details: !detailsOpen })}
          >
            详情
          </Button>
          <TimelineZoom zoom={zoom} max={1024} onZoom={onZoom} onFit={onFit} className="fg-icon-button" />
          <span className="fg-muted" aria-label="时间轴刻度" data-tick-step={step}>
            刻度 {M.tickLabel(step)}
          </span>
          {onFocusRecent && (
            <Button
              className="fg-icon-button"
              icon="clock-3"
              aria-label={focusTarget ? focusTarget.label : '定位最近报工'}
              title={focusTarget ? focusTarget.label : '定位最近报工'}
              disabled={!focusTarget || !focusTarget.available}
              onClick={onFocusRecent}
            />
          )}
          <Button
            className="fg-icon-button"
            icon="locate"
            aria-label="定位选中工序"
            disabled={!canLocateSelected}
            onClick={onLocate}
          />
        </div>
      </div>
    </div>
  );
}
const edgeLabels = { process: '工艺先后', machine: '设备接续', operator: '人员接续' };
function formatChainTime(exact) {
  return exact.endsWith(':00') ? exact.slice(0, -3) : exact.replace(/(\.\d*?[1-9])0+$/, '$1');
}
function chainRange(start, end, range) {
  const first = formatChainTime(range.startExact),
    last = formatChainTime(range.endExact);
  const sameDay = first.slice(0, 10) === last.slice(0, 10);
  return (
    <small className="fg-chain-range">
      <time dateTime={start}>{first}</time>
      <time dateTime={end}>{sameDay ? '→ ' + last.slice(11) : '至 ' + last}</time>
    </small>
  );
}
function Chain({ index, model, selected, report, criticalVisible, disabled = false, onLocate }) {
  const { graph, nodes } = index,
    locateRef = React.useRef(onLocate);
  locateRef.current = onLocate;
  const sequence = React.useMemo(() => {
    const edges = graph.critical_edges;
    if (edges.length) {
      return [
        {
          ref: edges[0].from_task_ref,
          edge: null,
          inSeg: null,
          outSeg: edges[0].from_segment ?? null,
        },
        ...edges.map((edge, idx) => {
          const next = edges[idx + 1];
          const inSeg = edge.to_segment ?? null;
          const outSeg = next ? (next.from_segment ?? null) : null;
          return { ref: edge.to_task_ref, edge, inSeg, outSeg };
        }),
      ];
    }
    return graph.critical_task_refs.map((ref) => ({ ref, edge: null, inSeg: null, outSeg: null }));
  }, [graph.critical_edges, graph.critical_task_refs]);
  const steps = React.useMemo(
    () =>
      sequence.map(({ ref, edge, inSeg, outSeg }, stepIndex) => {
        const node = nodes.get(ref);
        const parts = M.criticalParts(node);
        const targets =
          inSeg !== null && outSeg !== null && inSeg !== outSeg
            ? [
                { segIndex: inSeg, role: 'in', prefix: '前接 · ' },
                { segIndex: outSeg, role: 'out', prefix: '后接 · ' },
              ]
            : [{ segIndex: inSeg !== null ? inSeg : outSeg, role: null, prefix: '' }];
        return (
          <div className="fg-chain-step" key={stepIndex}>
            {edge && (
              <span className="fg-chain-edge-label" data-edge-type={edge.edge_type} data-chain-edge-reason>
                {edgeLabels[edge.edge_type]}
              </span>
            )}
            {targets.map(({ segIndex, role, prefix }) => {
              const hasSeg = segIndex !== null;
              const part = hasSeg ? parts[segIndex] : parts.length === 1 ? parts[0] : null;
              const segText =
                hasSeg && part
                  ? prefix +
                    '第 ' +
                    (segIndex + 1) +
                    ' / ' +
                    parts.length +
                    ' 段' +
                    (part.kind === 'planned' ? '计划' : '报工')
                  : null;
              const start = part ? part.start : node.start,
                end = part ? part.end : node.end;
              const range = WorkbenchFormat.rangeParts(start, end);
              const current = ref === selected && (!hasSeg || part?.report_ref === report);
              return (
                <Button
                  key={role || 'single'}
                  className="fg-chain-node"
                  icon="locate"
                  disabled={disabled}
                  data-chain-node={ref}
                  data-chain-segment={segIndex !== null ? segIndex : undefined}
                  data-chain-segment-role={role || undefined}
                  aria-current={current ? 'step' : undefined}
                  title={M.taskLabel(node) + (segText ? ' · ' + segText : '') + ' · ' + range.title}
                  onClick={() => locateRef.current(ref, segIndex)}
                >
                  <span className="fg-chain-node-label">
                    <strong>
                      {node.batch_id} · {M.pieceLabel(node)}
                    </strong>
                    <small>
                      {node.sequence} {node.process_label}
                    </small>
                    {segText && <small>{segText}</small>}
                    {chainRange(start, end, range)}
                    {!model.shownRefs.has(ref) && <small>筛选范围外</small>}
                  </span>
                </Button>
              );
            })}
          </div>
        );
      }),
    [sequence, nodes, model.shownRefs, selected, report, disabled],
  );
  const shownCount = React.useMemo(
    () => graph.critical_task_refs.reduce((count, ref) => count + (model.shownRefs.has(ref) ? 1 : 0), 0),
    [graph.critical_task_refs, model.shownRefs],
  );
  return (
    <div className="fg-chain-strip" aria-label="所选计划关键链">
      <div className="fg-chain-flow" role="group" aria-label="关键链工序">
        {steps}
      </div>
      <span className="fg-muted">
        筛选范围内 {shownCount} / {graph.critical_task_refs.length} 道关键工序 · 画面可见 {criticalVisible} 道
      </span>
    </div>
  );
}
// 批次范围全程是完整批次号的列表：逐个添加、逐个移除，批次号原样保留（可含逗号、全角逗号和内部空格），不拆分也不去空白。
// 表单从已准入的页面范围起草，所看的计划（plan_ref）原样随新范围交回，跟随最新态没有它；清除来源范围只留下所看的计划。
function Range({ scope, resources, onApply, busy }) {
  const [draft, setDraft] = React.useState(scope),
    [batches, setBatches] = React.useState(scope.batch_ids || []),
    [entry, setEntry] = React.useState('');
  const [listOpen, setListOpen] = React.useState(false);
  React.useEffect(() => {
    setDraft(scope);
    setBatches(scope.batch_ids || []);
    setEntry('');
  }, [scope]);
  const patch = (value) => setDraft((previous) => ({ ...previous, ...value }));
  const selectable = resources ? resources.filter((r) => r.kind !== 'supplier') : null;
  // 正在输入的批次号作为一个完整编号并入；全是空白不算批次号，列表里已有的不重复加入。
  const withEntry = () => (entry.trim() && !batches.includes(entry) ? batches.concat(entry) : batches);
  function add() {
    setBatches(withEntry());
    setEntry('');
  }
  return (
    <form
      className="fg-range"
      onSubmit={(event) => {
        event.preventDefault();
        const next = { ...draft },
          ids = withEntry();
        Object.keys(next).forEach((key) => {
          if (next[key] === '' || next[key] === null) delete next[key];
        });
        if (!next.resource_ref) delete next.resource_type;
        if (ids.length) next.batch_ids = ids;
        else delete next.batch_ids;
        onApply(next);
      }}
    >
      {scope.range_start && (
        <span className="fg-muted">
          原计划时段 {M.time(scope.range_start)} 至 {M.time(scope.range_end)}
          <small>按原计划时段有重叠来挑工序；选中的工序保留全部有效报工</small>
        </span>
      )}
      {scope.task_ref && (
        <span className="fg-muted">
          仅看来源任务<small>点「清除来源范围」查看整份计划</small>
        </span>
      )}
      <label>
        计划完工日
        <input
          type="date"
          aria-label="计划完工开始日"
          value={draft.plan_finish_date_from || ''}
          onChange={(e) => patch({ plan_finish_date_from: e.target.value })}
        />
      </label>
      <label>
        至
        <input
          type="date"
          aria-label="计划完工结束日"
          value={draft.plan_finish_date_to || ''}
          onChange={(e) => patch({ plan_finish_date_to: e.target.value })}
        />
      </label>
      <label>
        资源
        <select
          aria-label="资源范围"
          value={draft.resource_ref || ''}
          disabled={resources === null}
          onChange={(e) => {
            const row = resources.find((r) => r.ref === e.target.value);
            patch({ resource_ref: e.target.value, resource_type: row ? row.kind : '' });
          }}
        >
          {resources === null ? (
            <option value={draft.resource_ref || ''}>{draft.resource_ref ? '已选资源' : '未读取资源'}</option>
          ) : (
            <>
              <option value="">全部计划或实际资源</option>
              {draft.resource_ref && !selectable.some((r) => r.ref === draft.resource_ref) && (
                <option value={draft.resource_ref}>已选资源（当前范围无记录）</option>
              )}
              {selectable.map((r) => (
                <option key={r.ref} value={r.ref}>
                  {M.views[r.kind]} · {WorkbenchFormat.resourceLabel(r.business_code, r.label)}
                </option>
              ))}
            </>
          )}
        </select>
      </label>
      <label>
        批次
        <input
          className="fg-batches"
          aria-label="批次号"
          placeholder="输入完整批次号"
          value={entry}
          onChange={(e) => setEntry(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') {
              e.preventDefault();
              add();
            }
          }}
        />
      </label>
      <Button icon="plus" disabled={!entry.trim()} onClick={add}>
        加入批次
      </Button>
      {batches.length > 0 && (
        <details className="fg-batch-list" open={listOpen} onToggle={(e) => setListOpen(e.currentTarget.open)}>
          <summary>已选 {batches.length} 个批次</summary>
          {listOpen && (
            <span className="chipline" role="list" aria-label="批次范围">
              {batches.map((id) => (
                <span className="chip" role="listitem" key={id}>
                  <span className="fg-batch-id">{id}</span>
                  <Button
                    className="mini"
                    icon="x"
                    aria-label={'移除批次 ' + id}
                    onClick={() => setBatches(batches.filter((value) => value !== id))}
                  />
                </span>
              ))}
            </span>
          )}
          <Button
            icon="x"
            onClick={() => {
              setBatches([]);
              setEntry('');
            }}
          >
            清除批次
          </Button>
        </details>
      )}
      <Button type="submit" icon="search" disabled={busy}>
        应用范围
      </Button>
      <Button
        icon="x"
        aria-label="清除来源范围"
        disabled={busy}
        onClick={() => onApply(scope.plan_ref ? { plan_ref: scope.plan_ref } : {})}
      />
    </form>
  );
}
const ActualGanttControls = { Toolbar, Range, Chain };
export { ActualGanttControls, Toolbar, Range, Chain };
export default ActualGanttControls;
