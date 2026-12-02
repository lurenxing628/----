import React from './shared/runtime/react.js';
import C from './OutsourcingContract.js';
import S from './OutsourcingSession.js';
import P from './OutsourcingControls.jsx';
import { Button, ErrorBox, Issues, EmptyState } from './ResourceControls.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import { ref48, failure } from './shared/contract/kit.js';
import { useQuery } from './shared/session/query.js';

function Records({ selected, revision, onEdit, onClose, blocked }) {
  const [q, setQuery] = React.useState({ page: 1, size: 10 });
  const read = useQuery(signal => C.read('history', q, selected, signal), [q, selected, revision]);
  const result = read.result, data = result && result.data, item = data && data.item;
  function reload() { const next = { ...q, page: 1 }; delete next.snapshot_ref; setQuery(next); }
  function change(patch, paging = false) {
    const next = { ...q, ...patch, page: paging ? patch.page : 1 }; delete next.snapshot_ref;
    if (paging) next.snapshot_ref = result.meta.snapshot_ref; setQuery(next);
  }
  return <section className="os-detail" aria-label="外协登记与历史"><div className="os-heading"><h4>登记详情与核实历史</h4><div className="os-tools">
    <Button icon="refresh-cw" aria-label="刷新登记历史" busy={read.loading} onClick={reload} /><Button icon="x" aria-label="收起外协详情" onClick={onClose} /></div></div>
    <ErrorBox error={read.error} />{read.loading && <EmptyState kind="loading" title="正在读取这条登记和它的历史" />}
    {item && <div data-outsourcing-detail={item.outsourcing_ref}><P.Target target={item.target} /><Issues issues={item.issues} /><P.Facts facts={item} />
      <div className="os-heading"><span className="os-muted">{WorkbenchTerms.data_as_of(P.when(result.meta.as_of))}</span>
        <Button icon="square-pen" disabled={blocked} reason={!item.can_preview ? '来源资料已变化，请重新核对工序。' : ''} onClick={() => onEdit(item)}>核实 / 更正登记</Button></div>
      {data.history.items.map((h, i) => <details className="os-history" key={h.fact_ref} data-fact-ref={h.fact_ref}>
        <summary>第 {data.history.page.total - (q.page - 1) * q.size - i} 次 · {P.when(h.confirmed_at)} · {h.declared_operator} · {C.states[h.after.confirmedState]}</summary>
        <P.Facts facts={h.after} before={h.before} /><p>{h.reason}</p><div className="os-muted">记录人 {h.local_operator}</div><WorkbenchReference entries={{ '历史编号': h.fact_ref }} />
      </details>)}
      <P.Pager page={data.history.page} label="外协历史" busy={read.loading} onPage={page => change({ page }, true)} onSize={size => change({ size })} />
    </div>}
  </section>;
}

function Content({ outsourcingRef, onUpdated }) {
  const command = S.useCommand();
  const [q, setQuery] = React.useState(() => ({ page: 1, size: 10, status: 'all' }));
  const [selected, setSelected] = React.useState(outsourcingRef || null), [dialog, setDialog] = React.useState(null), [revision, refresh] = React.useReducer(n => n + 1, 0);
  const notified = React.useRef(null), reqSeq = React.useRef(0);
  const [savedRefresh, setSavedRefresh] = React.useState({ receiptRef: null, reqId: 0, state: 'idle' });
  // 刷新、换筛选、翻页期间继续显示上一次读到的列表，只标 aria-busy，不把整块清空：保留键固定不变。
  const read = useQuery(async signal => {
    const id = ++reqSeq.current;
    try {
      const res = await C.read('receipts', q, undefined, signal);
      if (!signal.aborted) setSavedRefresh(prev => prev.receiptRef && id >= prev.reqId ? { ...prev, state: 'done' } : prev);
      return res;
    } catch (err) {
      if (!signal.aborted) setSavedRefresh(prev => prev.receiptRef && id >= prev.reqId ? { ...prev, state: 'error' } : prev);
      throw err;
    }
  }, [q, revision], { keep: 'receipts' });
  const result = read.result, blocked = command.busy || !!command.saved;
  const shown = read.shown, data = shown && shown.data;
  const filterNames = { awaiting: '待回厂', overdue: '超期未回', returned: '已回厂' };
  function change(patch, paging = false) {
    const next = { ...q, ...patch, page: paging ? patch.page : 1 }; delete next.snapshot_ref;
    if (paging) next.snapshot_ref = result.meta.snapshot_ref; setQuery(next);
  }
  function reload() {
    const receipt = command.saved && command.saved.receipt;
    if (receipt) setSavedRefresh({ receiptRef: receipt.receipt_ref, reqId: reqSeq.current + 1, state: 'loading' });
    change({}); refresh();
  }
  // RC-6：确收时即去重通知父页与刷新列表一次，点 X 关窗也不会漏通知。
  React.useEffect(() => {
    const receipt = command.saved && command.saved.receipt;
    if (!receipt) { setSavedRefresh({ receiptRef: null, reqId: 0, state: 'idle' }); return; }
    if (notified.current === receipt.receipt_ref) return;
    notified.current = receipt.receipt_ref;
    if (receipt.data.outsourcing_ref) setSelected(receipt.data.outsourcing_ref);
    reload();
    if (onUpdated) onUpdated();
  }, [command.saved]);
  const savedRefreshText = !command.saved ? ''
    : savedRefresh.receiptRef === command.saved.receipt.receipt_ref && savedRefresh.state === 'done' ? '外协登记已保存，列表已刷新。'
    : savedRefresh.receiptRef === command.saved.receipt.receipt_ref && savedRefresh.state === 'error' ? '外协登记已保存，列表刷新失败，请点刷新核对。'
    : '外协登记已保存，正在刷新列表…';
  function open(ref) { command.clearRejection(); setSelected(ref); setDialog(null); }
  function finish() {
    const ref = command.saved && command.saved.receipt.data.outsourcing_ref;
    const receiptRef = command.saved && command.saved.receipt.receipt_ref;
    if (command.finish()) {
      setDialog(null);
      if (ref) setSelected(ref);
      if (receiptRef && notified.current !== receiptRef) {
        notified.current = receiptRef;
        reload();
        if (onUpdated) onUpdated();
      }
    }
  }
  return <section className="outsourcing-live" aria-label="外协登记" data-outsourcing-workspace data-ready={!!data}>
    <div className="os-heading"><h3>外协发出与回厂登记</h3><div className="os-tools"><label>登记筛选<select aria-label="外协登记筛选" value={q.status} disabled={read.loading} onChange={e => change({ status: e.target.value })}>
      {[['all', '全部登记'], ['awaiting', '待回厂'], ['overdue', '超期未回'], ['returned', '已回厂']].map(([k, label]) => <option key={k} value={k}>{label}</option>)}</select></label>
      <Button icon="refresh-cw" aria-label="刷新外协登记" busy={read.loading} disabled={command.busy} onClick={reload} />
      <Button className="btn primary" icon="plus" disabled={blocked} onClick={() => { command.clearRejection(); setDialog({ item: null }); }}>新增外协登记</Button></div></div>
    {command.saved && <div className="os-note success"><div className="os-heading"><span>{savedRefreshText}</span>
      <Button icon="history" onClick={() => setDialog({ item: null })}>查看已确认的结果</Button></div></div>}
    <ErrorBox error={read.error} />{read.loading && !shown && <EmptyState kind="loading" title="正在读取外协登记" />}
    {data && <><div className="os-muted" role="status">{read.loading ? '正在刷新外协登记…' : WorkbenchTerms.data_as_of(P.when(shown.meta.as_of))}</div><div className="os-scroll os-register-scroll wb-table-shell wb-table-frame" data-sticky-head data-sticky-actions aria-busy={read.loading}><table className="os-table wb-table"><caption className="wb-visually-hidden">外协发出与回厂登记</caption><thead><tr>
      <th scope="col" className="wb-col-key">批次 / 成员</th><th scope="col">供应商 / 状态</th><th scope="col">实际发出</th><th scope="col">计划 / 实际回厂</th><th scope="col" className="wb-col-actions">操作</th></tr></thead><tbody>{data.items.map(r => {
        const codes = r.target.operations.map(o => o.business_code).join('、');
        return <tr key={r.outsourcing_ref} data-outsourcing-ref={r.outsourcing_ref} data-selected={selected === r.outsourcing_ref} aria-selected={selected === r.outsourcing_ref}>
          <td className="wb-col-key"><b>{r.target.batch.business_code} · {P.value(r.target.batch.label)}</b><div className="os-muted">{r.target.kind === 'merged' ? '合并发出' : '单工序'} · {codes}</div></td>
          <td>{r.target.supplier.label}<div><span className={'os-state ' + (r.overdue ? 'danger' : !r.awaiting_return ? 'success' : r.confirmedState === 'awaiting_confirmation' ? 'warning' : '')}>{r.overdue ? '超期未回 · ' : ''}{C.states[r.confirmedState]}</span></div></td>
          <td>{P.when(r.sent)}</td><td>{P.when(r.planned)}<div className="os-muted">{r.returned === null ? '未回厂' : P.when(r.returned)}</div></td>
          <td className="wb-col-actions"><Button className="mini" icon="search" aria-label={'查看外协登记 ' + codes} onClick={() => open(r.outsourcing_ref)}>详情</Button></td></tr>;
      })}</tbody></table></div>
      {!data.items.length && <EmptyState kind={q.status === 'all' ? 'empty' : 'filtered'}
        title={data.page.total ? '当前页没有登记' : q.status === 'all' ? '还没有外协登记' : '没有' + filterNames[q.status] + '的登记'}
        hint={q.status === 'all' ? '有可登记的外协工序时，点「新增外协登记」开始登记。' : '可以切换筛选查看其他登记。'}
        action={q.status !== 'all' ? <Button disabled={read.loading} onClick={() => change({ status: 'all' })}>查看全部登记</Button> : undefined} />}
      <P.Pager page={data.page} label="外协登记" busy={read.loading} onPage={page => change({ page }, true)} onSize={size => change({ size })} /></>}
    {selected && <Records key={selected + ':' + revision} selected={selected} revision={revision} onEdit={item => { command.clearRejection(); setDialog({ item }); }} onClose={() => setSelected(null)} blocked={blocked} />}
    {dialog && <P.Editor key={dialog.item ? dialog.item.latest_fact_ref : 'create'} item={dialog.item}
      command={command} onClose={() => { if (command.saved) finish(); else { command.clearRejection(); setDialog(null); } }} onFinish={finish} onOpen={open} />}
  </section>;
}

function OutsourcingWorkspace({ outsourcingRef, onUpdated }) {
  if (outsourcingRef !== undefined && !ref48(outsourcingRef)) return <ErrorBox error={failure('本页数据已过期，请刷新后重试。')} />;
  return <Content key={outsourcingRef || ''} outsourcingRef={outsourcingRef} onUpdated={onUpdated} />;
}

export { OutsourcingWorkspace, Content, Records };
export default OutsourcingWorkspace;
