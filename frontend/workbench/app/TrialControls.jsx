import React from './shared/runtime/react.js';
import { Button, Modal } from './ResourceControls.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import { WorkbenchError } from './WorkbenchReferences.jsx';
import WorkbenchControls from './WorkbenchControls.jsx';
import TrialExport from './TrialExport.js';
import APSWorkbenchTransport from './shared/network/transport.js';

const timeLabel = v => v ? WorkbenchFormat.compactDateTime(v) : '未记录';
const number = v => v === null || v === undefined ? '暂无数据' : typeof v === 'number' ? WorkbenchFormat.number(v, { digits: Number.isInteger(v) ? 0 : 2 }) : String(v);
const percent = v => v === null || v === undefined ? '暂无数据' : WorkbenchFormat.percent(v, 2);
const hours = v => v === null || v === undefined ? '暂无数据' : WorkbenchFormat.hours(v, { digits: 2, trim: true });
function ErrorBox({ error }) { return error ? <WorkbenchError error={error} fields={error.fields} /> : null; }
function Pager({ page, onPage, busy, label }) {
  return <WorkbenchControls.Pager page={page} label={label} unit="项" onPage={onPage} busy={busy}
    showPageJump jumpLabel={label + '页码'} jumpActionLabel={'跳转' + label + '页'} />;
}
function Tabs({ value, options, onChange, label, idPrefix, panelId, disabled = false }) {
  return <div role="tablist" aria-label={label} className="tt-tabs">{options.map(([key, text]) => <button type="button" key={key} role="tab" tabIndex={value === key ? 0 : -1}
    id={idPrefix ? idPrefix + key : undefined} aria-controls={panelId} aria-selected={value === key} disabled={disabled} onClick={() => { if (!disabled) onChange(key); }} onKeyDown={event => {
      if (disabled) return;
      const index = options.findIndex(o => o[0] === value), offset = event.key === 'ArrowRight' ? 1 : event.key === 'ArrowLeft' ? -1 : 0;
      if (!offset && !['Home', 'End'].includes(event.key)) return;
      event.preventDefault(); const next = event.key === 'Home' ? 0 : event.key === 'End' ? options.length - 1 : (index + offset + options.length) % options.length;
      onChange(options[next][0]); event.currentTarget.parentElement.children[next].focus();
    }}>{text}</button>)}</div>;
}
function Table({ rows, columns, label, size = 20 }) {
  const [number, set] = React.useState(1), pages = Math.max(1, Math.ceil(rows.length / size)), page = Math.min(number, pages);
  return <><div className="tt-table-scroll"><table className="tt-table" aria-label={label}><caption className="wb-visually-hidden">{label}</caption><thead><tr>{columns.map(c => <th scope="col" key={c[0]}>{c[0]}</th>)}</tr></thead>
    <tbody>{rows.slice((page - 1) * size, page * size).map((row, i) => <tr key={row.change_ref || row.row_ref || row.resource_ref || i}>
      {columns.map(c => <td key={c[0]}>{c[1](row)}</td>)}</tr>)}</tbody></table>{!rows.length && <div className="tt-empty">暂无记录</div>}</div>
    {rows.length > size && <Pager page={{ number: page, size, total: rows.length, pages }} onPage={set} label={label} />}</>;
}
const taskLabel = t => `${t.batch_id} · ${t.sequence} ${t.process_label}${t.piece_id ? '（分件 ' + t.piece_id + '）' : ''}`;
function Issues({ rows, onSelect, tasks }) {
  const tasksByRef = React.useMemo(() => tasks ? new Map(tasks.map(t => [t.task_ref, t])) : null, [tasks]);
  if (!rows.length) return null;
  return <Table rows={rows} size={10} label="约束问题" columns={[
    ['级别', r => r.severity === 'warning' ? '提示' : '冲突'],
    ['问题', r => {
      const related = r.related_task_ref && tasksByRef && tasksByRef.get(r.related_task_ref);
      return <>{r.message}{related && <>（关联：{taskLabel(related)}）</>}</>;
    }],
    ['关联', r => {
      const related = r.related_task_ref && tasksByRef && tasksByRef.get(r.related_task_ref);
      return <span className="tt-tools">
        {r.task_ref && onSelect ? <Button icon="arrow-right" aria-label="定位问题工序" onClick={() => onSelect(r.task_ref)}>工序</Button> : (r.batch_id ? '批次 ' + r.batch_id : '整体')}
        {r.related_task_ref && onSelect && <Button icon="arrow-right" aria-label={related ? '定位关联工序 ' + taskLabel(related) : '定位关联工序'} onClick={() => onSelect(r.related_task_ref)}>关联工序</Button>}
      </span>;
    }]]} />;
}
// 一个「导出」按钮打开弹窗，弹窗里列出全部可下载格式；和计划、候选、现场实际甘特的导出走法一致。
// data 只收当前读取结果：刷新挂起或失败时是 null，导出按钮和已打开弹窗里的下载按钮都不可点，读到新结果后导出新内容。
function Download({ data }) {
  const [error, setError] = React.useState(null), [open, setOpen] = React.useState(false), [notice, setNotice] = React.useState('');
  const waiting = data ? '' : '试调内容还没有重新读到，读到后才能导出。';
  function save(section) {
    try {
      const output = TrialExport[section](data);
      APSWorkbenchTransport.saveBlob(output.filename, new Blob([output.text], { type: output.mime }));
      setError(null); setNotice(WorkbenchTerms.download_started(output.filename)); setOpen(false);
    } catch (e) { setError(e); }
  }
  return <><span className="tt-tools"><Button transfer="export" reason={waiting} reasonDisplay="tooltip" onClick={() => { setError(null); setNotice(''); setOpen(true); }}>导出</Button>
    {notice && <span role="status" className="tt-muted">{notice}</span>}</span>
    {open && <Modal title="导出试调方案" icon="download" onClose={() => setOpen(false)} footer={<><Button onClick={() => setOpen(false)}>取消</Button>
      <Button transfer="export" disabled={!data} onClick={() => save('csv')}>下载 CSV（方案对比）</Button><Button transfer="export" disabled={!data} onClick={() => save('preparation')}>下载 CSV（准备需求）</Button>
      <Button transfer="export" disabled={!data} onClick={() => save('changeovers')}>下载 CSV（工种切换）</Button><Button transfer="export" className="btn primary" disabled={!data} onClick={() => save('raw')}>下载 JSON（原始数据）</Button></>}>
      <div className="modal-b trial-modal-body"><p>导出当前读取的完整试调方案。空白表示该项没有值；提前量为负数表示延后。</p>
        <p>方案对比 CSV：逐批次的交付对比。普通文字保留原样，空值留空。</p>
        <p>准备需求 CSV：逐工序原需求与执行目标、准备和加工标准工时。工种切换 CSV：完整汇总与前后工序事件。</p>
        <p>原始数据 JSON：包含任务、资源、班表、报工和调整记录。</p>{waiting && <p role="status" className="tt-muted">{waiting}</p>}<ErrorBox error={error} /></div></Modal>}</>;
}
const TrialControls = { Button, Modal, ErrorBox, Pager, Tabs, Table, Issues, Download, timeLabel, number, percent, hours };
export { TrialControls, Button, Modal, ErrorBox, Pager, Tabs, Table, Issues, Download, timeLabel, number, percent, hours };
export default TrialControls;
