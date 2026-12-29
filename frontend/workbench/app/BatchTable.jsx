import React from './shared/runtime/react.js';
import B from './BatchContract.js';
import APSBatchAPI from './BatchAPI.js';
import { useQuery } from './shared/session/query.js';
import { Button, Modal, ErrorBox, EmptyState } from './ResourceControls.jsx';
import { WorkbenchIcon as Icon } from './shared/ui/icons.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchScrollShadows from './WorkbenchScrollShadows.js';

// “齐套状态”列（单元格与列筛选值）显示的是有效齐套，其余列按字段原值显示。
const FIXED_WIDTHS = { selection: 30, actions: 250 };
const cellLabel = (key, value) => (key === 'ready_status' ? B.readyLabel(value) : B.label(key, value));
function ColumnFilter({ scope, field, onApply, onClose }) {
  const id = React.useId();
  const [selected, setSelected] = React.useState(null),
    [search, setSearch] = React.useState('');
  const read = useQuery((signal) => APSBatchAPI.facets(scope, field, signal), [scope, field]);
  const all = read.result && read.result.data.values,
    chosen = selected || scope.column_filters[field] || all || [];
  const chosenSet = React.useMemo(() => new Set(chosen), [chosen]);
  return (
    <Modal
      title={'筛选' + B.columnSpec[field].label}
      icon="filter"
      onClose={onClose}
      footer={
        <>
          <Button onClick={() => onApply(undefined)}>清除本列</Button>
          <Button onClick={onClose}>取消</Button>
          <Button icon="check" disabled={!all} onClick={() => onApply(chosen)}>
            完成
          </Button>
        </>
      }
    >
      <div className="modal-b">
        <input
          id={id + '-search'}
          type="search"
          aria-label="搜索列值"
          value={search}
          onChange={(event) => setSearch(event.target.value)}
        />
        <ErrorBox error={read.error} />
        {all && (
          <>
            <Button onClick={() => setSelected(all)}>全选列值</Button>
            <Button onClick={() => setSelected([])}>全部不选</Button>
            <div className="batch-value-list">
              {all
                .map((value, index) => ({ value, label: cellLabel(field, value), optionId: id + '-opt-' + index }))
                .filter((item) => item.label.toLowerCase().includes(search.toLowerCase()))
                .map(({ value, label, optionId }) => (
                  <label key={optionId} htmlFor={optionId}>
                    <input
                      id={optionId}
                      type="checkbox"
                      checked={chosenSet.has(value)}
                      onChange={(event) =>
                        setSelected(
                          event.target.checked ? chosen.concat([value]) : chosen.filter((item) => item !== value),
                        )
                      }
                    />
                    {label}
                  </label>
                ))}
            </div>
          </>
        )}
      </div>
    </Modal>
  );
}
function OperationOverview({ row }) {
  const [expanded, setExpanded] = React.useState(false);
  const read = useQuery((signal) => APSBatchAPI.detail(row.ref, signal), [row], {
    enabled: expanded && row.relationships.operation_count > 0,
  });
  const gaps = row.relationships.gap_count;
  const label = gaps ? '工序概况 · 待补 ' + gaps + ' 道' : undefined;
  return (
    <details onToggle={(event) => setExpanded(event.currentTarget.open)} aria-busy={expanded && read.loading}>
      <summary aria-label={label} title={label}>
        {gaps ? '待补 ' + gaps : '工序概况'}
      </summary>
      {expanded &&
        (row.relationships.operation_count === 0 ? (
          '尚未生成工序'
        ) : (
          <>
            {read.loading && <p role="status">正在读取工序…</p>}
            <ErrorBox error={read.error} />
            {read.error && <Button onClick={read.reload}>刷新工序</Button>}
            {read.result &&
              (read.result.data.operations.length ? (
                <div className="batch-operation-list" role="group" aria-label="工序明细" tabIndex={0}>
                  {read.result.data.operations.map((op) => (
                    <div key={op.business_code}>
                      {op.sequence} · {op.label}
                      {op.issues.length ? (
                        <>
                          {' '}
                          · <span className="batch-op-gap">待补齐</span>
                        </>
                      ) : (
                        ''
                      )}
                    </div>
                  ))}
                </div>
              ) : (
                '尚未生成工序'
              ))}
          </>
        ))}
    </details>
  );
}
function BatchTable({
  rows,
  scope,
  selected,
  setSelected,
  onOpen,
  onDelete,
  onPin,
  onSort,
  onFilter,
  onClear,
  onRetry,
  failed,
  error,
  loading,
  disabled,
}) {
  const id = React.useId();
  const frame = React.useRef(null);
  const selectedSet = React.useMemo(() => new Set(selected), [selected]);
  const visibleSet = React.useMemo(() => new Set(rows.map((row) => row.ref)), [rows]);
  const checkbox = React.useRef(null),
    all = rows.length > 0 && rows.every((row) => selectedSet.has(row.ref));
  const [widths, setWidths] = React.useState(() =>
      Object.fromEntries(B.columns.map((col) => [col.key, col.defaultWidth])),
    ),
    drag = React.useRef(null);
  function resize(key, value) {
    const spec = B.columnSpec[key];
    setWidths((current) => ({ ...current, [key]: Math.max(spec.minWidth, Math.min(spec.maxWidth, value)) }));
  }
  React.useEffect(() => {
    if (checkbox.current) checkbox.current.indeterminate = !all && rows.some((row) => selectedSet.has(row.ref));
  }, [rows, selectedSet, all]);
  const filtered = !!(
    scope.query ||
    scope.status ||
    scope.ready_status ||
    scope.focus ||
    scope.batch_ids ||
    Object.keys(scope.column_filters).length
  );
  const selectionWidth = FIXED_WIDTHS.selection,
    actionsWidth = FIXED_WIDTHS.actions;
  const totalWidth = Object.values(widths).reduce((sum, width) => sum + width, selectionWidth + actionsWidth);
  const scrollByStep = (direction) => {
    const node = frame.current;
    if (!node) return;
    const step = WorkbenchScrollShadows.scrollStep(node);
    if (step > 0) node.scrollBy({ left: direction * step });
  };
  return (
    <>
      <div className="batch-scroll-bar" role="group" aria-label="批次表横向滚动">
        <Button className="linkbtn" icon="arrow-left" onClick={() => scrollByStep(-1)}>
          向左滚动
        </Button>
        <Button className="linkbtn" icon="arrow-right" onClick={() => scrollByStep(1)}>
          向右滚动
        </Button>
      </div>
      <div ref={frame} className="wb-table-frame batch-table-frame" data-sticky-head data-sticky-actions>
        <table
          className="tbl wb-table"
          style={{ width: totalWidth, minWidth: '100%' }}
          aria-label="批次列表"
          aria-busy={loading}
        >
          <caption className="wb-visually-hidden">批次列表；批次号与操作列固定，可在表内横向和纵向滚动。</caption>
          <thead>
            <tr>
              <th scope="col" style={{ width: selectionWidth }}>
                <input
                  id={id + '-select-all'}
                  ref={checkbox}
                  type="checkbox"
                  aria-label="全选当前页"
                  checked={all}
                  disabled={disabled || !rows.length}
                  onChange={(event) =>
                    setSelected(
                      event.target.checked
                        ? Array.from(new Set(selected.concat(rows.map((row) => row.ref))))
                        : selected.filter((ref) => !visibleSet.has(ref)),
                    )
                  }
                />
              </th>
              {B.columns.map(({ key, label: name, minWidth, maxWidth }) => {
                const hasFilter = Object.prototype.hasOwnProperty.call(scope.column_filters, key);
                const colClass = key === 'business_code' ? 'wb-col-key batch-col-resizable' : 'batch-col-resizable';
                return (
                  <th
                    key={key}
                    data-column={key}
                    scope="col"
                    className={colClass}
                    style={{ width: widths[key] }}
                    aria-sort={scope.sort === key ? (scope.direction === 'asc' ? 'ascending' : 'descending') : 'none'}
                  >
                    {key === 'progress' ? (
                      name
                    ) : (
                      <div className="batch-head">
                        <Button
                          className="linkbtn batch-sort-btn"
                          disabled={disabled}
                          onClick={() => onSort(key)}
                          title={'排序' + name}
                          aria-label={name}
                        >
                          <span className="batch-sort-label">{name}</span>
                        </Button>
                        <button
                          type="button"
                          className="linkbtn wb-column-filter wb-icon-only"
                          aria-label={'筛选' + name}
                          aria-pressed={hasFilter}
                          aria-disabled={disabled || undefined}
                          title={'筛选' + name}
                          onClick={(event) => {
                            if (disabled) return;
                            if (document.activeElement !== event.currentTarget)
                              event.currentTarget.focus({ preventScroll: true });
                            onFilter(key);
                          }}
                        >
                          <Icon name="filter" />
                        </button>
                      </div>
                    )}
                    <span
                      role="separator"
                      tabIndex={disabled ? -1 : 0}
                      aria-label={'调整' + name + '列宽'}
                      aria-orientation="vertical"
                      aria-valuenow={widths[key]}
                      aria-valuemin={minWidth}
                      aria-valuemax={maxWidth}
                      className="batch-column-resizer"
                      onKeyDown={(event) => {
                        if (!disabled && ['ArrowLeft', 'ArrowRight'].includes(event.key)) {
                          event.preventDefault();
                          resize(key, widths[key] + (event.key === 'ArrowLeft' ? -12 : 12));
                        }
                      }}
                      onPointerDown={(event) => {
                        if (disabled || event.button !== 0) return;
                        drag.current = { key, x: event.clientX, width: widths[key] };
                        event.currentTarget.setPointerCapture(event.pointerId);
                        event.preventDefault();
                      }}
                      onPointerMove={(event) => {
                        if (drag.current && drag.current.key === key)
                          resize(key, drag.current.width + event.clientX - drag.current.x);
                      }}
                      onPointerUp={() => {
                        drag.current = null;
                      }}
                      onPointerCancel={() => {
                        drag.current = null;
                      }}
                    />
                  </th>
                );
              })}
              <th scope="col" className="wb-col-actions" style={{ width: actionsWidth }}>
                操作
              </th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr key={row.ref} data-selected={selectedSet.has(row.ref)}>
                <td>
                  <input
                    id={id + '-row-' + row.ref}
                    type="checkbox"
                    aria-label={'选择 ' + row.business_code}
                    checked={selectedSet.has(row.ref)}
                    disabled={disabled}
                    onChange={(event) =>
                      setSelected(
                        event.target.checked ? selected.concat(row.ref) : selected.filter((ref) => ref !== row.ref),
                      )
                    }
                  />
                </td>
                <td className="wb-col-key">
                  <Button className="linkbtn" onClick={() => onOpen(row.ref)} disabled={disabled}>
                    {row.business_code}
                  </Button>
                  {row.pinned && (
                    <span className="pill warn" data-batch-pinned={row.ref}>
                      已钉死
                    </span>
                  )}
                </td>
                <td>{cellLabel('plan_code', row.plan_code)}</td>
                <td>
                  <strong>{row.relationships.part_no}</strong>
                  <div className="muted">{row.label}</div>
                </td>
                <td data-column="quantity">{WorkbenchFormat.number(row.fields.quantity, { digits: 0 })}</td>
                <td>{cellLabel('due_date', row.fields.due_date)}</td>
                <td data-column="progress">
                  <div className="batch-progress">
                    <progress
                      aria-label={row.business_code + '已完成工序'}
                      value={row.relationships.completed_count}
                      max={row.relationships.operation_count || 1}
                    />
                    <span>
                      {row.relationships.completed_count} / {row.relationships.operation_count}
                    </span>
                  </div>
                  <OperationOverview row={row} />
                </td>
                {['priority', 'ready_status', 'status'].map((key) => {
                  const val =
                    key === 'status' ? row.status : key === 'ready_status' ? row.display_ready_status : row.fields[key];
                  return (
                    <td key={key} data-column={key}>
                      <span
                        className={
                          'pill ' +
                          (key === 'ready_status'
                            ? val === 'yes'
                              ? 'ok'
                              : 'warn'
                            : key === 'priority'
                              ? val === 'normal'
                                ? 'off'
                                : 'warn'
                              : val === 'completed'
                                ? 'ok'
                                : val === 'processing'
                                  ? 'warn'
                                  : 'off')
                        }
                      >
                        {cellLabel(key, val)}
                      </span>
                    </td>
                  );
                })}
                <td className="wb-col-actions">
                  <div className="batch-head">
                    <Button
                      className="mini"
                      icon="chevron-right"
                      data-batch-open={row.ref}
                      onClick={() => onOpen(row.ref)}
                      disabled={disabled}
                    >
                      查看/编辑
                    </Button>
                    {onPin && (
                      <Button
                        className="mini"
                        icon="lock"
                        data-batch-pin-action={row.ref}
                        aria-label={(row.pinned ? '解除钉死批次 ' : '钉死批次 ') + row.business_code}
                        onClick={() => onPin(row)}
                        disabled={disabled}
                        reasonDisplay="tooltip"
                        reason={row.pin_action.reason}
                      >
                        {row.pinned ? '解除钉死' : '钉死'}
                      </Button>
                    )}
                    <Button
                      icon="trash-2"
                      className="mini danger"
                      aria-label={'删除批次 ' + row.business_code}
                      onClick={() => onDelete(row)}
                      disabled={disabled}
                      reasonDisplay="tooltip"
                      reason={B.reason(row, 'delete')}
                    >
                      删除
                    </Button>
                  </div>
                </td>
              </tr>
            ))}
            {!rows.length && (
              <tr>
                <td colSpan={B.columns.length + 2}>
                  <EmptyState
                    kind={loading ? 'loading' : failed ? 'error' : filtered ? 'filtered' : 'empty'}
                    error={error}
                    title={loading ? '正在读取批次…' : failed || filtered ? undefined : '暂无批次'}
                    action={
                      failed ? (
                        <Button onClick={onRetry}>刷新</Button>
                      ) : filtered ? (
                        <Button onClick={onClear}>清除筛选</Button>
                      ) : undefined
                    }
                  />
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </>
  );
}
BatchTable.ColumnFilter = ColumnFilter;

export { BatchTable, ColumnFilter };
export default BatchTable;
