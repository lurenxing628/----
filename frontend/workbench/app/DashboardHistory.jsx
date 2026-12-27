import React from './shared/runtime/react.js';
import C from './DashboardContract.js';
import P from './DashboardPanels.jsx';
import { Button, ErrorBox, EmptyState } from './ResourceControls.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';

// 当前条目 item 是宿主持有者屏上的条目（与清单详情、处置弹窗同一来源，同一条目重读期间是上一次读回）：补选项、风险与当前状态都读它；
// 历史记录、变更前后、当时来源与页码只读历史查询 read 的展示值。busy 是值班台列表正在重读：条目下拉只给这次列表读取的行，重读期间禁用；
// 处置与翻页依赖这次历史读取的结果（读票、条目写票），列表重读或历史读取还没读回时一律禁用（locked）。
function History({ read, item, selected, onPage, onSelect, rows, onHandle, busy }) {
  const [source, setSource] = React.useState(''),
    history = read.shown && read.shown.data.history;
  const locked = busy || !read.result;
  React.useEffect(() => setSource(''), [selected]);
  const options = item && !rows.some((r) => r.item_ref === item.item_ref) ? rows.concat(item) : rows;
  return (
    <section aria-label="处置历史" aria-busy={read.loading}>
      <div className="dy-filters">
        <label className="dy-search">
          历史条目
          <select
            aria-label="选择历史条目"
            value={selected || ''}
            disabled={busy}
            onChange={(e) => onSelect(e.target.value || null)}
          >
            <option value="">请选择条目</option>
            {options.map((row) => (
              <option key={row.item_ref} value={row.item_ref}>
                {row.subject} · {C.categories[row.category]}
              </option>
            ))}
          </select>
        </label>
        {item && (
          <Button
            icon={item.handling.status === 'closed' ? 'refresh-cw' : 'square-pen'}
            disabled={locked}
            onClick={onHandle}
          >
            {item.handling.status === 'closed' ? '重新打开处置' : '登记处置'}
          </Button>
        )}
      </div>
      {item && (
        <div className="dy-tools">
          <span className="dy-muted">当前：</span>
          <P.Risk risk={item.risk} />
          <P.Status handling={item.handling} />
        </div>
      )}
      <ErrorBox error={read.error} />
      {read.loading && !history && <EmptyState kind="loading" title="正在读取这条记录的处置历史" />}
      {!selected && <EmptyState kind="empty" title="还没有选择条目。" />}
      {history && (
        <>
          {!history.items.length && <EmptyState kind="empty" title="该条目尚无处置历史。" />}
          {history.items.map((entry) => (
            <article className="dy-history" key={entry.history_ref} data-history-sequence={entry.sequence}>
              <div className="dy-heading">
                <b>
                  第 {entry.sequence} 次 · {C.statuses[entry.before.status]} → {C.statuses[entry.after.status]}
                  {entry.action === 'reopen' ? ' · 重新打开' : ''}
                </b>
                <time>{WorkbenchFormat.dateTime(entry.recorded_at)}</time>
              </div>
              <p>{(entry.action === 'reopen' ? '重开原因：' : '原因说明：') + P.value(entry.reason)}</p>
              <div className="dy-muted">记录人 {entry.local_operator}</div>
              <WorkbenchReference entries={{ 结果编号: entry.receipt_ref }} />
              <details className="dy-evidence">
                <summary>变更前后及完成凭据</summary>
                <div className="wb-table-frame dy-scroll" data-sticky-head>
                  <table className="wb-table">
                    <caption className="wb-sr-only">处置项变更记录</caption>
                    <thead>
                      <tr>
                        <th scope="col">项</th>
                        <th scope="col">变更前</th>
                        <th scope="col">变更后</th>
                      </tr>
                    </thead>
                    <tbody>
                      {['status', ...C.fields].map((k) => (
                        <tr key={k}>
                          <td>{C.labels[k]}</td>
                          <td>{k === 'status' ? C.statuses[entry.before[k]] : P.value(entry.before[k])}</td>
                          <td>{k === 'status' ? C.statuses[entry.after[k]] : P.value(entry.after[k])}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </details>
              <Button
                className="mini"
                icon={source === entry.history_ref ? 'chevron-down' : 'chevron-right'}
                aria-expanded={source === entry.history_ref}
                aria-label={'查看第 ' + entry.sequence + ' 次原始依据'}
                onClick={() => setSource(source === entry.history_ref ? '' : entry.history_ref)}
              >
                原始依据
              </Button>
              {source === entry.history_ref && (
                <div className="dy-note">
                  <div>当时记录 · {WorkbenchFormat.dateTime(entry.source_snapshot.as_of)}</div>
                  <WorkbenchReference entries={{ 历史来源编号: entry.source_snapshot.snapshot_ref }} />
                  <P.Risk risk={entry.source_snapshot.source.risk} />
                  <P.Evidence source={entry.source_snapshot.source.source} />
                </div>
              )}
            </article>
          ))}
          <P.Pager page={history.page} busy={locked} onPage={onPage} label="历史" />
        </>
      )}
    </section>
  );
}

const DashboardHistory = History;

export { DashboardHistory, History };
export default DashboardHistory;
