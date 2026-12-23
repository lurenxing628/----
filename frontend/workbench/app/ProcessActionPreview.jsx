import React from './shared/runtime/react.js';
import { Button } from './ResourceControls.jsx';
import APSProcessActions from './ProcessActionContract.js';
import WorkbenchTerms from './WorkbenchTerms.js';

function text(key, value) {
  if (value === null) return '未填写';
  if (value === '') return '空白';
  // 路线解析标记来自零件库（Parts.route_parsed 恒为 yes/no）；归属是库里或后端从文件规范后的 internal/external。
  if (key === 'route_parsed') return value === 'yes' ? '已解析' : '未解析';
  if (key === 'source') return WorkbenchTerms.operation_sources[value];
  if (typeof value === 'boolean') return value ? '是' : '否';
  return String(value);
}
function Facts({ value, fields, empty }) {
  if (value === null) return <span className="muted">{empty}</span>;
  return (
    <dl className="rm-facts">
      {Object.keys(value).map((key) => (
        <React.Fragment key={key}>
          <dt>{fields[key]}</dt>
          <dd style={{ whiteSpace: 'pre-wrap' }}>{text(key, value[key])}</dd>
        </React.Fragment>
      ))}
    </dl>
  );
}
const actionLabels = { create: '新增', update: '修改', delete: '删除' };
// “修改后”为空时按最终结果说：被拒的行只交代本行要做的动作（认不出零件时连动作也定不了），原因列在下一行；
// 其余没有修改后内容的只有通过的删除行。
function emptyAfter(row) {
  if (row.result === 'rejected')
    return (row.action === null ? '' : '本行要' + actionLabels[row.action] + '，') + '不能提交，原因见下方。';
  return '删除后不再存在';
}
// 被拒的行带着文件拟改的值（只有文件行会有）：拟值留作对照，并写明这一行不写入。
function NotWritten({ row }) {
  return row.result === 'rejected' && row.after !== null ? <div className="muted">文件拟改，本行不写入</div> : null;
}
// 出错的格是表里的一列就点名到列；整行的错误（多余列、目标认不出等）只写行号。fields 为列名到中文名。
function errorColumn(fields, error) {
  return Object.prototype.hasOwnProperty.call(fields, error.field) ? fields[error.field] : null;
}
// 认不出零件时的说法与“被使用”一格由调用方给：零件批量删除交真实批次数（reference_count，已失效、认不出的零件为 null，显示“—”），
// 路线文件只交有没有批次使用（has_batch_reference）。
function ProcessActionPreview({
  data,
  fields = APSProcessActions.fields,
  unknownPart = '原零件已不存在',
  usage = (row) => (row.reference_count === null ? '—' : row.reference_count + ' 处'),
  renderDetails,
}) {
  const [filter, setFilter] = React.useState('all'),
    [page, setPage] = React.useState(1);
  const rows = data.rows.filter((row) => filter === 'all' || row.result === filter),
    pages = Math.max(1, Math.ceil(rows.length / 50)),
    current = Math.min(page, pages);
  const labels = { new: '新增', update: '更新', unchanged: '不变', delete: '删除', rejected: '不能提交' };
  return (
    <section className="rm-preview" aria-label="零件操作明细">
      <div className="rm-summary" role="status">
        {Object.keys(labels).map((key) => (
          <span key={key}>
            {labels[key]} <b>{data.summary[key]}</b>
          </span>
        ))}
      </div>
      <div className="rm-preview-toolbar">
        <h3>逐行核对</h3>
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
            <option value="rejected">不能提交 {data.summary.rejected} 行</option>
          </select>
        </label>
      </div>
      <div className="rm-table-wrap">
        <table className="rm-table" aria-label="零件操作预检">
          <caption className="wb-visually-hidden">{'零件操作预检'}</caption>
          <thead>
            <tr>
              <th scope="col" style={{ width: '8%' }}>
                行号
              </th>
              <th scope="col" style={{ width: '18%' }}>
                零件 / 结果
              </th>
              <th scope="col" style={{ width: '32%' }}>
                原记录
              </th>
              <th scope="col" style={{ width: '32%' }}>
                修改后
              </th>
              <th scope="col" style={{ width: '10%' }}>
                被使用
              </th>
            </tr>
          </thead>
          <tbody>
            {rows.slice((current - 1) * 50, current * 50).map((row) => (
              <React.Fragment key={row.row}>
                <tr>
                  <td>{row.row}</td>
                  <td>
                    {row.business_code === null ? unknownPart : row.business_code}
                    <div>{labels[row.result]}</div>
                  </td>
                  <td>
                    <Facts value={row.before} fields={fields} empty="未取得原记录" />
                  </td>
                  <td>
                    <NotWritten row={row} />
                    <Facts value={row.after} fields={fields} empty={emptyAfter(row)} />
                  </td>
                  <td>{usage(row)}</td>
                </tr>
                {row.errors.length > 0 && (
                  <tr className="rm-row-note">
                    <td colSpan={5}>
                      {row.errors.map((error, index) => {
                        const column = errorColumn(fields, error);
                        return (
                          <div className="rm-danger" key={index}>
                            第 {row.row} 行{column === null ? '' : ' · ' + column}：{error.message}
                          </div>
                        );
                      })}
                    </td>
                  </tr>
                )}
                {renderDetails && row.route_summary && (
                  <tr className="rm-row-note">
                    <td colSpan={5}>{renderDetails(row)}</td>
                  </tr>
                )}
              </React.Fragment>
            ))}
            {!rows.length && (
              <tr>
                <td colSpan={5}>没有对应明细。</td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      <div className="rm-pagination">
        <span>
          共 {rows.length} 行 · 第 {current} / {pages} 页
        </span>
        <span>每页 50 行</span>
        <Button
          icon="chevron-left"
          aria-label="预检上一页"
          disabled={current <= 1}
          onClick={() => setPage(current - 1)}
        />
        <Button
          icon="chevron-right"
          aria-label="预检下一页"
          disabled={current >= pages}
          onClick={() => setPage(current + 1)}
        />
      </div>
    </section>
  );
}

export { ProcessActionPreview, NotWritten, errorColumn };
export default ProcessActionPreview;
