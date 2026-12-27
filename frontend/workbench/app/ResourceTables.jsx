import React from './shared/runtime/react.js';
import C from './resource-contract.js';
import { Button, Status, Relation, EmptyState, Pager as SharedPager } from './ResourceControls.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import ResourceTableHeader from './ResourceTableHeader.jsx';

const cell = (entity, key) =>
  entity.fields[key] == null ? (
    <span className="muted">未知</span>
  ) : typeof entity.fields[key] === 'number' ? (
    WorkbenchFormat.number(entity.fields[key], { digits: 20, trim: true })
  ) : (
    String(entity.fields[key])
  );
const FIXED_WIDTHS = { selection: 44, actions: 176 };
const columns = {
  material: [
    { key: 'spec', title: '规格', render: (entity) => cell(entity, 'spec') },
    {
      key: 'stock_qty',
      title: '库存',
      width: 120,
      numeric: true,
      render: (entity) => (
        <>
          {cell(entity, 'stock_qty')}
          {entity.fields.stock_qty != null && entity.fields.unit ? ' ' + entity.fields.unit : ''}
        </>
      ),
    },
  ],
  machine: [
    { key: 'op_type_ref', title: '绑定工种', render: (entity) => <Relation entity={entity} field="op_type_refs" /> },
    {
      key: 'group_ref',
      title: '设备组',
      width: 120,
      render: (entity) => <Relation entity={entity} field="group_ref" />,
    },
  ],
  operator: [
    { key: 'skill_refs', title: '技能工种', render: (entity) => <Relation entity={entity} field="skill_refs" /> },
    {
      key: 'shift_profile_ref',
      title: '班次',
      width: 130,
      render: (entity) => <Relation entity={entity} field="shift_profile_ref" />,
    },
    {
      key: 'max_concurrent_machines',
      title: '同时看机上限',
      width: 130,
      numeric: true,
      render: (entity) => cell(entity, 'max_concurrent_machines'),
    },
  ],
  supplier: [
    {
      key: 'op_type_refs',
      title: '可做外协工种',
      render: (entity) => <Relation entity={entity} field="op_type_refs" />,
    },
    {
      key: 'default_days',
      title: '默认周期（天）',
      width: 120,
      numeric: true,
      render: (entity) => cell(entity, 'default_days'),
    },
  ],
};
function available(entity, key) {
  return (
    <span
      title={
        key === 'machines' ? '已启用且关联此工种的设备数。' : '具备对应技能和设备授权的在岗人数（同一人只计一次）。'
      }
    >
      {entity.availability[key]}
    </span>
  );
}
function opColumns(category) {
  if (category === 'internal')
    return [
      {
        key: 'available_machines',
        title: '可用设备',
        width: 110,
        numeric: true,
        render: (entity) => available(entity, 'machines'),
      },
      {
        key: 'available_operators',
        title: '可用人员',
        width: 110,
        numeric: true,
        render: (entity) => available(entity, 'operators'),
      },
      { key: 'remark', title: '产能备注', render: (entity) => cell(entity, 'remark') },
    ];
  return [
    {
      key: 'default_merge_mode',
      title: '默认周期规则',
      width: 150,
      render: (entity) => C.fieldValue('op_type', 'default_merge_mode', entity.fields.default_merge_mode),
    },
    { key: 'remark', title: '备注', render: (entity) => cell(entity, 'remark') },
  ];
}
function ResourceTables({
  kind,
  category,
  entities,
  selected = [],
  onSelect,
  onOpen,
  onDelete,
  disabled = false,
  headerDisabled = disabled,
  loading = false,
  failed,
  error,
  onRetry,
  onClear,
  scope,
  matchingCount,
  sort = 'business_code',
  direction = 'asc',
  sortActive = true,
  onSort,
  onColumnFilter,
}) {
  const id = React.useId();
  const selectedSet = React.useMemo(() => new Set(selected), [selected]);
  const selectAll = React.useRef(null),
    all = entities.length > 0 && entities.every((item) => selectedSet.has(item.ref));
  const table = React.useRef(null),
    [widths, setWidths] = React.useState(null);
  React.useEffect(() => {
    if (selectAll.current) selectAll.current.indeterminate = !all && entities.some((item) => selectedSet.has(item.ref));
  }, [all, entities, selectedSet]);
  const cols = [
    {
      key: 'business_code',
      title: C.codeLabel(kind),
      width: 120,
      render: (entity) => (
        <button type="button" className="lnk" disabled={disabled} onClick={() => onOpen(entity.ref)}>
          {entity.business_code}
        </button>
      ),
    },
    { key: 'label', title: C.nameLabel(kind), width: 140, render: (entity) => entity.label },
    ...(kind === 'op_type' ? opColumns(category) : columns[kind]),
    ...(kind === 'op_type'
      ? []
      : [{ key: 'status', title: '状态', width: 120, render: (entity) => <Status kind={kind} entity={entity} /> }]),
  ].map((column) => ({ width: 150, ...column }));
  function resize(key, width) {
    if (headerDisabled || !Number.isFinite(width)) return;
    const current = {};
    table.current.querySelectorAll('thead th[data-column]').forEach((cell) => {
      current[cell.dataset.column] = cell.getBoundingClientRect().width;
    });
    setWidths({ ...current, [key]: Math.max(56, width) });
  }
  // 查看范围总带 column_filters（ResourceWorkspace.jsx scopeFor 与浏览位置准入在没有列筛选时都给空对象）。
  const filtered = !!(scope.query || scope.status || Object.keys(scope.column_filters).length);
  const tableWidth = widths
    ? Object.values(widths).reduce((sum, width) => sum + width, 0)
    : FIXED_WIDTHS.selection + FIXED_WIDTHS.actions + cols.reduce((sum, column) => sum + column.width, 0);
  return (
    <div className="card">
      <div
        className="wb-table-frame wb-table-shell"
        data-sticky-head
        data-sticky-actions
        style={{ '--wb-table-min': tableWidth + 'px' }}
      >
        <table
          ref={table}
          className="tbl wb-table"
          aria-label={C.resourceName(kind, category) + '列表'}
          style={widths ? { width: tableWidth } : undefined}
          aria-busy={loading}
        >
          <caption className="wb-visually-hidden">{C.resourceName(kind, category)}列表，编号与操作列固定。</caption>
          <thead>
            <tr>
              <th
                scope="col"
                className="cbx"
                data-column="__selection"
                style={{ width: widths ? widths.__selection : FIXED_WIDTHS.selection }}
              >
                <input
                  id={id + '-select-all'}
                  ref={selectAll}
                  type="checkbox"
                  aria-label="全选当前页"
                  checked={all}
                  disabled={disabled || !entities.length}
                  onChange={(event) => {
                    if (event.target.checked) {
                      const next = new Set(selected);
                      entities.forEach((item) => next.add(item.ref));
                      onSelect(Array.from(next));
                    } else {
                      const visible = new Set(entities.map((item) => item.ref));
                      onSelect(selected.filter((ref) => !visible.has(ref)));
                    }
                  }}
                />
              </th>
              {cols.map((col) => (
                <th
                  key={col.key}
                  scope="col"
                  data-column={col.key}
                  className={col.key === 'business_code' ? 'wb-col-key' : col.numeric ? 'r' : ''}
                  style={{ width: widths ? widths[col.key] : col.width }}
                  aria-sort={
                    sortActive && sort === col.key ? (direction === 'asc' ? 'ascending' : 'descending') : 'none'
                  }
                >
                  <ResourceTableHeader
                    column={col}
                    kind={kind}
                    scope={scope}
                    matchingCount={matchingCount}
                    sort={sort}
                    direction={direction}
                    sortActive={sortActive}
                    onSort={onSort}
                    filter={scope.column_filters[col.key] || null}
                    onFilter={(rule) => onColumnFilter(col.key, rule)}
                    width={widths ? widths[col.key] : col.width}
                    onResize={(width) => resize(col.key, width)}
                    disabled={headerDisabled}
                  />
                </th>
              ))}
              <th
                scope="col"
                className="actcol wb-col-actions"
                data-column="__actions"
                style={{ width: widths ? widths.__actions : FIXED_WIDTHS.actions }}
              >
                操作
              </th>
            </tr>
          </thead>
          <tbody>
            {entities.map((entity) => {
              const issueCount = entity.issues.length;
              const checked = selectedSet.has(entity.ref);
              return (
                <tr key={entity.ref} data-selected={checked}>
                  <td className="cbx">
                    <input
                      id={id + '-row-' + entity.ref}
                      type="checkbox"
                      aria-label={'选择 ' + entity.business_code + ' ' + entity.label}
                      checked={checked}
                      disabled={disabled}
                      onChange={(event) =>
                        onSelect(
                          event.target.checked
                            ? selected.concat(entity.ref)
                            : selected.filter((ref) => ref !== entity.ref),
                        )
                      }
                    />
                  </td>
                  {cols.map((col) => (
                    <td
                      key={col.key}
                      className={col.key === 'business_code' ? 'wb-col-key' : col.numeric ? 'r' : ''}
                      style={{ overflowWrap: 'anywhere', whiteSpace: 'normal' }}
                    >
                      {col.render(entity)}
                      {col.key === 'label' && issueCount > 0 && (
                        <span className="muted" style={{ display: 'block', fontSize: 12 }}>
                          待核对 {issueCount} 项
                        </span>
                      )}
                    </td>
                  ))}
                  <td className="actcol wb-col-actions">
                    <div className="rowact">
                      <Button
                        className="mini"
                        icon="chevron-right"
                        disabled={disabled}
                        onClick={() => onOpen(entity.ref)}
                      >
                        {kind === 'op_type'
                          ? entity.fields.category === 'internal'
                            ? '查看绑定'
                            : entity.fields.category === 'external'
                              ? '查看供应商'
                              : '查看/编辑'
                          : '查看/编辑'}
                      </Button>
                      <Button
                        className="mini danger"
                        icon="trash-2"
                        reasonDisplay="tooltip"
                        reason={disabled ? '正在处理，请稍候。' : C.listBlocked(entity.write_context, kind, 'delete')}
                        onClick={() => onDelete(entity.ref)}
                      >
                        删除
                      </Button>
                    </div>
                  </td>
                </tr>
              );
            })}
            {!entities.length && (
              <tr>
                <td colSpan={cols.length + 2}>
                  <EmptyState
                    kind={loading ? 'loading' : failed ? 'error' : filtered ? 'filtered' : 'empty'}
                    error={error}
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
    </div>
  );
}
function Pager({ page, onPage, onSize, disabled }) {
  return (
    <SharedPager
      page={page}
      sizes={Array.from(new Set([20, 50, 100, page.size])).sort((a, b) => a - b)}
      unit="项"
      label=""
      sizeLabel="每页条数"
      showPageJump
      onPage={onPage}
      onSize={onSize}
      disabled={disabled}
    />
  );
}
ResourceTables.Pager = Pager;

export { ResourceTables, Pager };
export default ResourceTables;
