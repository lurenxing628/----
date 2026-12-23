import React from './shared/runtime/react.js';
import { Button, Issues } from './ResourceControls.jsx';
import P from './ProcessContract.js';
import APSProcessFiles from './ProcessFileContract.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import ProcessActionPreview, { NotWritten, errorColumn } from './ProcessActionPreview.jsx';
import { Pending } from './ProcessStageEditor.jsx';

function HoursFacts({ value, fields, changes }) {
  if (value === null) return <span className="muted">未取得记录</span>;
  const keys = Object.keys(fields).filter(
    (key) => Object.prototype.hasOwnProperty.call(value, key) && !['business_code', 'sequence'].includes(key),
  );
  return (
    <dl className="rm-facts">
      {keys
        .filter((key) => value[key] !== null || Object.prototype.hasOwnProperty.call(changes, key))
        .map((key) => (
          <React.Fragment key={key}>
            <dt>{fields[key]}</dt>
            <dd className={Object.prototype.hasOwnProperty.call(changes, key) ? 'rm-changed' : undefined}>
              {value[key] === null ? '未填写' : key === 'source' ? P.sourceLabel(value[key]) : String(value[key])}
            </dd>
          </React.Fragment>
        ))}
    </dl>
  );
}
// 工时行每行都有图号与工序号两键，认不出的那一格为 null。
function HoursRows({ data, receipt = false }) {
  const [filter, setFilter] = React.useState('all'),
    [page, setPage] = React.useState(1),
    [search, setSearch] = React.useState('');
  const counts = APSProcessFiles.hoursCounts(data);
  const status = (row) => (['update', 'new', 'committed'].includes(row.result) ? 'changed' : row.result);
  const labels = { changed: receipt ? '已导入' : '待导入', unchanged: '原值相同 · 无需导入', rejected: '不能提交' };
  const needle = search.trim().toLowerCase();
  const rows = data.rows.filter(
    (row) =>
      (filter === 'all' || status(row) === filter) &&
      (!needle || (String(row.business_code || '') + ' ' + String(row.sequence || '')).toLowerCase().includes(needle)),
  );
  const pages = Math.max(1, Math.ceil(rows.length / 20)),
    current = Math.min(page, pages);
  const fields = !receipt && Object.fromEntries(data.columns.map((row) => [row.key, row.label]));
  return (
    <section className="rm-preview" aria-label={receipt ? '工时导入结果' : '工时导入预检'}>
      <div className="rm-summary" role="status">
        <span>
          {receipt ? '已导入' : data.can_confirm ? '可导入' : '待处理更新'} <b>{counts.changed}</b> 行
        </span>
        <span>
          原值相同 <b>{counts.unchanged}</b> 行
        </span>
        {counts.rejected > 0 && (
          <span className="rm-danger">
            不能提交 <b>{counts.rejected}</b> 行
          </span>
        )}
      </div>
      <p role="status">
        {receipt
          ? counts.changed
            ? '仅已导入行发生修改，其余行未修改。'
            : '本次没有导入任何工时，业务数据未变化。'
          : !data.can_confirm
            ? '本批存在不能提交的行，当前不能导入任何工时。'
            : '尚未导入；确认后只写入可导入行。'}
      </p>
      <div className="rm-preview-toolbar">
        <h3>{receipt ? '逐行导入结果' : '逐行核对'}</h3>
        <label>
          查找{' '}
          <input
            type="search"
            aria-label="查找图号或工序"
            value={search}
            onChange={(event) => {
              setSearch(event.target.value);
              setPage(1);
            }}
          />
        </label>
        <label>
          显示{' '}
          <select
            aria-label="工时明细筛选"
            value={filter}
            onChange={(event) => {
              setFilter(event.target.value);
              setPage(1);
            }}
          >
            <option value="all">全部 {data.rows.length} 行</option>
            <option value="changed">
              {receipt ? '已导入' : '待导入'} {counts.changed} 行
            </option>
            <option value="unchanged">原值相同 {counts.unchanged} 行</option>
            {!receipt && <option value="rejected">不能提交 {counts.rejected} 行</option>}
          </select>
        </label>
      </div>
      <div className="rm-table-wrap" tabIndex="0" role="region" aria-label="完整工时明细">
        <table className="rm-table" aria-label={receipt ? '工时导入结果明细' : '工时导入预检明细'}>
          <caption className="wb-visually-hidden">{receipt ? '工时导入结果明细' : '工时导入预检明细'}</caption>
          <thead>
            <tr>
              <th scope="col" style={{ width: '8%' }}>
                行号
              </th>
              <th scope="col" style={{ width: receipt ? '28%' : '24%' }}>
                零件 / 工序
              </th>
              <th scope="col" style={{ width: receipt ? '64%' : '24%' }}>
                处理结果
              </th>
              {!receipt && (
                <>
                  <th scope="col" style={{ width: '22%' }}>
                    原记录
                  </th>
                  <th scope="col" style={{ width: '22%' }}>
                    导入后
                  </th>
                </>
              )}
            </tr>
          </thead>
          <tbody>
            {rows.slice((current - 1) * 20, current * 20).map((row) => (
              <tr key={row.row} data-quota-row={row.row} data-quota-result={status(row)}>
                <td>{row.row}</td>
                <td>
                  <strong>{row.business_code === null ? '图号未识别' : row.business_code}</strong>
                  <div>工序 {row.sequence === null ? '未识别' : row.sequence}</div>
                </td>
                <td>
                  <div>{labels[status(row)]}</div>
                  {!receipt &&
                    row.errors.map((error, index) => {
                      const column = errorColumn(fields, error);
                      return (
                        <div className="rm-danger" key={index}>
                          {column === null ? '' : column + '：'}
                          {error.message}
                        </div>
                      );
                    })}
                </td>
                {!receipt && (
                  <>
                    <td>
                      <HoursFacts value={row.before} fields={fields} changes={row.changes} />
                    </td>
                    <td>
                      <NotWritten row={row} />
                      <HoursFacts value={row.after} fields={fields} changes={row.changes} />
                    </td>
                  </>
                )}
              </tr>
            ))}
            {!rows.length && (
              <tr>
                <td colSpan={receipt ? 3 : 5}>没有匹配的工时记录。</td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      <div className="rm-pagination">
        <span>
          共 {rows.length} 行 · 第 {current} / {pages} 页
        </span>
        <span>每页 20 行</span>
        <Button
          icon="chevron-left"
          aria-label="工时明细上一页"
          disabled={current <= 1}
          onClick={() => setPage(current - 1)}
        />
        <Button
          icon="chevron-right"
          aria-label="工时明细下一页"
          disabled={current >= pages}
          onClick={() => setPage(current + 1)}
        />
      </div>
    </section>
  );
}
function RouteSummary({ value, defaultOpen }) {
  const [page, setPage] = React.useState(1);
  const pages = Math.max(1, Math.ceil(value.differences.length / 50)),
    current = Math.min(page, pages),
    first = (current - 1) * 50;
  // 保存不了的路线不会删任何工序：本稿没列的原工序只说没列，不说将删除。
  const saved = value.can_confirm_route;
  const labels = {
    added: '新增',
    removed: saved ? '删除' : '未列出',
    changed: '修改',
    retained: '保留',
    text_corrected: '仅更正文字，工种绑定保留',
  };
  const tally = { added: 0, removed: 0, changed: 0, text_corrected: 0, retained: 0 };
  for (const row of value.differences) tally[row.change] += 1;
  const parts = [];
  if (tally.added) parts.push('新增 ' + tally.added);
  if (tally.changed) parts.push('变更/补绑 ' + tally.changed);
  if (tally.text_corrected) parts.push('更正文字 ' + tally.text_corrected);
  if (tally.removed) parts.push((saved ? '删除 ' : '未列 ') + tally.removed);
  if (tally.retained) parts.push('保留 ' + tally.retained);
  const summaryMeta =
    '工序 ' +
    value.counts.operations +
    '（已识别 ' +
    value.counts.recognized +
    ' / 未识别 ' +
    value.counts.unknown +
    '）' +
    (parts.length ? ' · ' + parts.join(' · ') : '');
  return (
    <details open={defaultOpen}>
      <summary>路线识别结果与逐道变化 · {summaryMeta}</summary>
      <p>
        工序 {value.counts.operations} · 已识别 {value.counts.recognized} · 未识别 {value.counts.unknown}
      </p>
      <p>{saved ? '路线识别检查通过，尚未执行本次导入。' : '路线仍有待处理问题，本次不能保存。'}</p>
      <div className="rm-table-wrap" tabIndex="0" role="region" aria-label="路线逐道识别结果">
        <table className="rm-table" aria-label="导入路线工序变化">
          <caption className="wb-visually-hidden">导入前后的工序和归属</caption>
          <colgroup>
            <col style={{ width: '7%' }} />
            <col style={{ width: '10%' }} />
            <col style={{ width: '11%' }} />
            <col style={{ width: '12%' }} />
            <col style={{ width: '10%' }} />
            <col style={{ width: '13%' }} />
            <col style={{ width: '9%' }} />
            <col style={{ width: '28%' }} />
          </colgroup>
          <thead>
            <tr>
              <th scope="col">工序号</th>
              <th scope="col">处理</th>
              <th scope="col">原工序</th>
              <th scope="col">导入后工序</th>
              <th scope="col">识别归属</th>
              <th scope="col">建议供应商</th>
              <th scope="col">周期（天）</th>
              <th scope="col">依据 / 问题</th>
            </tr>
          </thead>
          <tbody>
            {value.differences.slice(first, first + 50).map((row, index) => {
              // 删除行没有工序，也就没有待选原因。
              const op = row.operation,
                pending = op === null ? null : op.pending;
              return (
                <tr
                  key={row.sequence + ':' + (first + index)}
                  data-process-pending-choice={pending === null ? undefined : pending.code}
                  style={P.pendingRowStyle(pending)}
                >
                  <td>{row.sequence}</td>
                  <td>{labels[row.change]}</td>
                  <td>{row.before === null ? '无' : row.before}</td>
                  <td>
                    {row.after === null ? (saved ? '将删除' : '本稿未列此序') : row.after}
                    {P.pendingAt(pending, 'op_type') && <Pending pending={pending} />}
                  </td>
                  <td>
                    {op === null ? (
                      '—'
                    ) : P.pendingAt(pending, 'source') ? (
                      <Pending pending={pending} />
                    ) : (
                      P.sourceLabel(op.source_suggestion)
                    )}
                  </td>
                  <td>
                    {P.pendingAt(pending, 'supplier') ? (
                      <Pending pending={pending} />
                    ) : (
                      (op && op.supplier_label) || '—'
                    )}
                  </td>
                  <td>{op ? P.valueText(op.external_days) : '—'}</td>
                  <td>
                    {op ? (
                      <>
                        {op.basis}
                        <Issues issues={op.issues} />
                      </>
                    ) : (
                      '—'
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {pages > 1 && (
        <div className="rm-pagination">
          <span>
            共 {value.differences.length} 道 · 第 {current} / {pages} 页
          </span>
          <Button
            icon="chevron-left"
            aria-label="路线明细上一页"
            disabled={current <= 1}
            onClick={() => setPage(current - 1)}
          />
          <Button
            icon="chevron-right"
            aria-label="路线明细下一页"
            disabled={current >= pages}
            onClick={() => setPage(current + 1)}
          />
        </div>
      )}
      {value.diagnostics.map((row, index) => (
        <div key={index} className={row.severity === 'error' ? 'rm-danger' : undefined}>
          {row.sequence === undefined ? '' : '工序 ' + row.sequence + '：'}
          {row.message}
        </div>
      ))}
    </details>
  );
}
// 解除勾选只在整批可提交（can_confirm）时出现；不能提交时照常列出各组事实，不引导勾选。
function Groups({ rows, confirmable, selected, onChange, disabled }) {
  const [page, setPage] = React.useState(1),
    pages = Math.max(1, Math.ceil(rows.length / 50)),
    current = Math.min(page, pages);
  const selectedSet = React.useMemo(() => new Set(selected), [selected]);
  if (!rows.length) return null;
  const all = rows.every((row) => selectedSet.has(row.ref));
  return (
    <section aria-label="受影响的外协组">
      {confirmable ? (
        <>
          <h3>需明确解除的原外协组</h3>
          <label className="rm-check">
            <input
              type="checkbox"
              checked={all}
              disabled={disabled}
              onChange={(event) => onChange(event.target.checked ? rows.map((row) => row.ref) : [])}
            />
            已核对全部 {rows.length} 组，同意解除这些原外协组。
          </label>
        </>
      ) : (
        <>
          <h3>受影响的原外协组</h3>
          <p role="status">本批不能提交，这些原外协组保持不变。</p>
        </>
      )}
      <div className="rm-table-wrap wb-table-frame" data-sticky-head>
        <table className="rm-table wb-table" aria-label="原外协组规则">
          <caption className="wb-visually-hidden">{'原外协组规则'}</caption>
          <thead>
            <tr>
              {confirmable && (
                <th scope="col" style={{ width: '8%' }}>
                  解除
                </th>
              )}
              <th scope="col">零件</th>
              <th scope="col">工序范围</th>
              <th scope="col">周期方式</th>
              <th scope="col">原周期</th>
              <th scope="col">供应商</th>
              <th scope="col">原备注</th>
            </tr>
          </thead>
          <tbody>
            {rows.slice((current - 1) * 50, current * 50).map((row) => (
              <tr key={row.ref} data-selected={confirmable && selectedSet.has(row.ref)}>
                {confirmable && (
                  <td>
                    <input
                      type="checkbox"
                      aria-label={
                        '解除 ' +
                        row.business_code +
                        ' 工序 ' +
                        row.start_sequence +
                        ' 至 ' +
                        row.end_sequence +
                        ' 的外协组'
                      }
                      checked={selectedSet.has(row.ref)}
                      disabled={disabled}
                      onChange={(event) =>
                        onChange(
                          event.target.checked ? selected.concat(row.ref) : selected.filter((ref) => ref !== row.ref),
                        )
                      }
                    />
                  </td>
                )}
                <td>{row.business_code}</td>
                <td>
                  {row.start_sequence} 至 {row.end_sequence}
                </td>
                <td>
                  {row.merge_mode === 'merged'
                    ? '合并周期'
                    : row.merge_mode === 'separate'
                      ? '逐序周期'
                      : row.merge_mode === null
                        ? '未填写'
                        : row.merge_mode}
                </td>
                <td>
                  {row.total_days === null
                    ? '未填写'
                    : WorkbenchFormat.number(row.total_days, { digits: 4, trim: true }) + ' 天'}
                </td>
                <td>{row.supplier_label === null ? '未选' : row.supplier_label}</td>
                <td>
                  {row.remark === null ? '未填写' : row.remark}
                  <Issues issues={row.issues} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="rm-pagination">
        <span>
          共 {rows.length} 组 · 第 {current} / {pages} 页
        </span>
        <span>每页 50 组</span>
        <Button
          icon="chevron-left"
          aria-label="外协组上一页"
          disabled={current <= 1}
          onClick={() => setPage(current - 1)}
        />
        <Button
          icon="chevron-right"
          aria-label="外协组下一页"
          disabled={current >= pages}
          onClick={() => setPage(current + 1)}
        />
      </div>
    </section>
  );
}
// 路线文件行只交有没有批次使用（has_batch_reference），认不出图号的行为 null。
const batchUsage = (row) =>
  row.has_batch_reference === null ? '—' : row.has_batch_reference ? '已有批次使用' : '未被使用';
function shouldExpandRoute(row, totalRows) {
  if (totalRows <= 1 || row.errors.length > 0) return true;
  const summary = row.route_summary;
  if (!summary.can_confirm_route) return true;
  return summary.differences.some((item) => item.operation && item.operation.pending !== null);
}
function ProcessFilePreview({ data, groups, onGroups, disabled }) {
  if (data.kind === 'hours') return <HoursRows data={data} />;
  const fields = Object.fromEntries(data.columns.map((row) => [row.key, row.label]));
  return (
    <>
      <ProcessActionPreview
        data={data}
        fields={fields}
        unknownPart="图号未识别"
        usage={batchUsage}
        renderDetails={(row) => (
          <RouteSummary value={row.route_summary} defaultOpen={shouldExpandRoute(row, data.rows.length)} />
        )}
      />
      <Groups
        rows={data.affected_groups}
        confirmable={data.can_confirm}
        selected={groups}
        onChange={onGroups}
        disabled={disabled}
      />
    </>
  );
}
function ProcessFileReceipt(props) {
  return <HoursRows {...props} receipt />;
}

export { ProcessFilePreview, ProcessFileReceipt };
export default ProcessFilePreview;
