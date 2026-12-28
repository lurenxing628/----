import React from './shared/runtime/react.js';
import M from './ResourceMaterialContract.js';
import C from './resource-contract.js';
import { Button, EmptyState, Pager } from './ResourceControls.jsx';

function value(key, item, contract) {
  if (item === null) return '未填写';
  if (item === '') return '空白';
  if (contract.displayValue) {
    const formatted = contract.displayValue(key, item);
    if (formatted !== undefined) return formatted;
  }
  if (Array.isArray(item)) {
    return item.length ? (
      <span className="chipline">
        {item.map((entry, index) => (
          <span className="chip wb-chip-wrap" key={index + ':' + String(entry)}>
            {String(entry)}
          </span>
        ))}
      </span>
    ) : (
      '未选'
    );
  }
  if (typeof item === 'boolean') return item ? '是' : '否';
  if (contract.kind !== 'material') return C.fieldValue(contract.kind, key, item);
  if (key === 'status') return C.fieldValue('material', key, item);
  return String(item);
}
function Facts({ facts, empty, changes, fields, contract }) {
  if (facts === null) return <span className="muted">{empty}</span>;
  return (
    <dl className="rm-facts">
      {Object.keys(facts).map((key) => (
        <React.Fragment key={key}>
          <dt>{fields[key] || '数据'}</dt>
          <dd className={Object.prototype.hasOwnProperty.call(changes, key) ? 'rm-changed' : ''}>
            {value(key, facts[key], contract)}
          </dd>
        </React.Fragment>
      ))}
    </dl>
  );
}
// 被拒的行若带着文件拟改的值，照常列出供对照，并标明本行不写入。“修改后”为空时按这一行的最终结果说明：
// 被拒的行只交代它请求的动作，拒绝原因列在这一行下方；文件有“操作”一列而这一行的动作没认出来，就说动作未识别，
// 不替它说成新增或更新。
const REQUESTED = { create: '新增', update: '更新', delete: '删除', upsert: '新增或更新' };
function afterEmpty(row, fields) {
  if (row.result === 'rejected') {
    if (row.action) return '要' + REQUESTED[row.action] + '，未通过检查，不会写入';
    return fields.action ? '动作未识别，未通过检查，不会写入' : '未形成可提交内容';
  }
  return row.result === 'delete' ? '删除后不再存在' : '未形成可提交内容';
}
function ResourceMaterialPreview({ data, mode, contract = M, label = '物料' }) {
  const fields = data.columns
    ? Object.fromEntries(data.columns.map((item) => [item.key, item.label]))
    : contract.fields;
  const [filter, setFilter] = React.useState('all'),
    [page, setPage] = React.useState(1),
    [size, setSize] = React.useState(20);
  React.useEffect(() => {
    setFilter('all');
    setPage(1);
  }, [data.preview_ref]);
  const confirmationRows = React.useMemo(() => data.rows.filter((row) => row.requires_confirmation), [data.rows]);
  const rows =
    filter === 'all'
      ? data.rows
      : filter === 'confirmation'
        ? confirmationRows
        : data.rows.filter((row) => row.result === 'rejected');
  const referenceFields = Array.from(new Set(data.rows.flatMap((row) => row.reference_fields)));
  const pages = Math.max(1, Math.ceil(rows.length / size)),
    current = Math.min(page, pages);
  // 关联数一列由合同决定（日历文件不显示）；认不出是哪一条的行关联数未知，显示“—”。
  const columnCount = contract.referenceColumn ? 5 : 4,
    factWidth = contract.referenceColumn ? '34%' : '39%';
  const summaryKeys =
    mode === 'bulk'
      ? ['delete', 'rejected']
      : Object.keys(contract.results).filter(
          (key) => key !== 'delete' || contract.supportsDelete || data.summary.delete > 0,
        );
  return (
    <section className="rm-preview" aria-label={label + '预检明细'}>
      <div className="rm-summary" role="status">
        {summaryKeys.map((key) => (
          <span key={key}>
            {contract.results[key]}{' '}
            <b className={key === 'rejected' && data.summary[key] ? 'rm-danger' : ''}>{data.summary[key]}</b>
          </span>
        ))}
      </div>
      {mode === 'import' && referenceFields.length > 0 && (
        <p role="status">
          文件里的只读列：{referenceFields.map((key) => fields[key]).join('、')}。
          只读列的值不会写入资料，每行导入后的结果请核对下方逐行预检。
          {referenceFields.includes('machine_authorizations') && '设备权限需在人员或设备详情设置。'}
        </p>
      )}
      <div className="rm-preview-toolbar">
        <h3>逐行预检</h3>
        <label>
          显示{' '}
          <select
            aria-label="预检明细筛选"
            value={filter}
            onChange={(event) => {
              setFilter(event.target.value);
              setPage(1);
            }}
          >
            <option value="all">全部 {data.rows.length} 行</option>
            <option value="rejected">拒绝行 {data.summary.rejected}</option>
            {mode === 'import' && <option value="confirmation">需额外核对的行 {confirmationRows.length}</option>}
          </select>
        </label>
      </div>
      <div
        className="rm-table-wrap wb-table-frame"
        data-sticky-head
        tabIndex="0"
        role="region"
        aria-label="完整修改前后明细"
      >
        <table className="rm-table wb-table">
          <caption className="wb-visually-hidden">{label}预检的修改前后明细</caption>
          <thead>
            <tr>
              <th scope="col" style={{ width: '7%' }}>
                行号
              </th>
              <th scope="col" style={{ width: '15%' }}>
                {label} / 结果
              </th>
              <th scope="col" style={{ width: factWidth }}>
                修改前
              </th>
              <th scope="col" style={{ width: factWidth }}>
                修改后
              </th>
              {contract.referenceColumn && (
                <th scope="col" style={{ width: '10%' }}>
                  关联数
                </th>
              )}
            </tr>
          </thead>
          <tbody>
            {rows.slice((current - 1) * size, current * size).map((row) => (
              <React.Fragment key={row.row}>
                <tr data-material-row={contract.kind === 'material' ? row.row : undefined} data-resource-row={row.row}>
                  <td>{row.row}</td>
                  <td>
                    <strong>{row.business_code || '编号无效'}</strong>
                    <div className={row.result === 'rejected' ? 'rm-danger' : ''}>{contract.results[row.result]}</div>
                  </td>
                  <td>
                    <Facts
                      facts={row.before}
                      empty={row.result === 'new' ? '尚不存在' : '未取得原记录'}
                      changes={row.changes}
                      fields={fields}
                      contract={contract}
                    />
                  </td>
                  <td>
                    {row.result === 'rejected' && row.after !== null && (
                      <div className="rm-danger">文件中的修改未写入</div>
                    )}
                    <Facts
                      facts={row.after}
                      empty={afterEmpty(row, fields)}
                      changes={row.changes}
                      fields={fields}
                      contract={contract}
                    />
                  </td>
                  {contract.referenceColumn && (
                    <td>{row.reference_count === null ? '—' : row.reference_count + ' 项'}</td>
                  )}
                </tr>
                {(row.errors.length > 0 || row.notes.length > 0) && (
                  <tr className="rm-row-note">
                    <td />
                    <td colSpan={columnCount - 1}>
                      {row.errors.map((error, index) => (
                        <div className="rm-danger" key={index}>
                          第 {row.row} 行 · {fields[error.field] || '数据'}：{error.message}
                        </div>
                      ))}
                      {row.notes.map((note, index) => (
                        <div key={'note-' + index}>{note}</div>
                      ))}
                    </td>
                  </tr>
                )}
              </React.Fragment>
            ))}
            {!rows.length && (
              <tr>
                <td colSpan={columnCount}>
                  <EmptyState
                    kind={filter === 'all' ? 'empty' : 'filtered'}
                    title={filter === 'all' ? '暂无预检行' : undefined}
                    action={
                      filter === 'all' ? undefined : (
                        <Button
                          onClick={() => {
                            setFilter('all');
                            setPage(1);
                          }}
                        >
                          清除筛选
                        </Button>
                      )
                    }
                  />
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      <Pager
        page={current}
        pages={pages}
        total={rows.length}
        size={size}
        sizes={[20, 50, 100]}
        unit="行"
        label="预检"
        sizeLabel="预检每页行数"
        onPage={setPage}
        onSize={(next) => {
          setSize(next);
          setPage(1);
        }}
      />
    </section>
  );
}

export { ResourceMaterialPreview };
export default ResourceMaterialPreview;
