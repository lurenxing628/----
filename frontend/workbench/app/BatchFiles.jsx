import React from './shared/runtime/react.js';
import B from './BatchContract.js';
import APSBatchAPI from './BatchAPI.js';
import T from './WorkbenchTerms.js';
import { Button, Modal, ErrorBox, Issues, Icon, Field } from './ResourceControls.jsx';
import APSWorkbenchTransport from './shared/network/transport.js';
import { display, rawDateEntry } from './BatchControls.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import { Feedback } from './ResourceForms.jsx';
import { usePublishedPreview } from './shared/session/preview-session.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import { failure } from './shared/contract/kit.js';
import { pickFiles, dropFiles } from './shared/ui/file-input.js';

// 类型、魔数与带正确后缀的文件名都已由 transport.download 校验（BatchAPI 只收 XLSX），这里直接按后端文件名存盘。
const save = download => { APSWorkbenchTransport.saveBlob(download.filename, download.blob); return download.filename; };
function PreviewRow({ row }) {
  const names = { quantity: '数量', due_date: '交期', priority: '优先级', ready_status: '齐套', ready_date: '齐套日期', remark: '备注' };
  return <tr><td>{row.row} · {row.business_code}</td><td>{({ create: '新增', update: '更新', unchanged: '不变', skipped: '跳过', rejected: '拒绝' })[row.action]}</td>
    <td>{row.errors.length ? row.errors.join('；') : row.input && <div>{B.fields.filter(key => key in row.input.fields).map(key => {
      const beforeVal = row.before && row.before.fields[key], rawEntry = rawDateEntry(key, beforeVal);
      return <div key={key}>{names[key]}：{display(key, beforeVal)} → {display(key, row.input.fields[key])}{rawEntry && <WorkbenchReference label="原值" entries={rawEntry} />}</div>;
    })}</div>}</td></tr>;
}
// scope 是宿主开窗时固定的查看范围，ticket 是宿主的批次列表读票：导入预检与导出都按这份范围用它签票；确认被判过期时由宿主给它记待续，
// 关窗重开本窗后首次上传就先续票。导出窗开着时宿主锁住背景勾选，selected 就是开窗时的所选批次（含页外勾选）。
function BatchFiles({ mode: operation, scope, selected, ticket, command, onClose, onCommitted }) {
  const [mode, setMode] = React.useState('overwrite'), [file, setFile] = React.useState(null), [acknowledged, setAcknowledged] = React.useState(false);
  const [selection, setSelection] = React.useState(selected.length ? 'selected' : 'filtered');
  const [busy, setBusy] = React.useState(false), [error, setError] = React.useState(null), [notice, setNotice] = React.useState('');
  const [now, setNow] = React.useState(() => Date.now());
  const alive = React.useRef(true), seen = React.useRef(null), controller = React.useRef(null), form = React.useId(), guardId = React.useId();
  // 导入预检有未通过的行时（can_confirm 为 false）不签确认票，write_context 为 null。
  const previewSession = usePublishedPreview({ intent: command, guardOwner: guardId, getSubject: () => scope,
    tokenOf: value => value.can_confirm ? value.write_context.write_token : null });
  const preview = previewSession.value;
  const activeBusy = busy || previewSession.loading;
  const importing = operation === 'import', done = command.phase === 'done', locked = command.busy || activeBusy || done, editLocked = locked || command.unconfirmed;
  // 已选文件、已有预检结果或存在未确认提交都算没做完：关闭前先确认，避免误关丢掉状态或未核对结果。
  const guardOwner = WorkbenchGuards.useDirtyGuard({ owner: guardId, dirty: importing && !done && (!!file || previewSession.loading || !!preview || command.busy || command.unconfirmed),
    message: '批次导入还没有完成，离开会放弃已选文件、预检结果或未确认的提交。' });
  const expiresAt = preview && preview.write_context && preview.write_context.expires_at;
  React.useEffect(() => {
    if (!expiresAt) return undefined;
    const remaining = Date.parse(expiresAt) - Date.now();
    if (remaining <= 0) { setNow(Date.now()); return undefined; }
    const timer = setTimeout(() => setNow(Date.now()), Math.min(remaining + 1, 2147483647));
    return () => clearTimeout(timer);
  }, [expiresAt]);
  const expired = Boolean(expiresAt && now >= Date.parse(expiresAt));
  React.useEffect(() => {
    alive.current = true;
    return () => { alive.current = false; if (controller.current) { controller.current.abort(); controller.current = null; } };
  }, []);
  React.useEffect(() => {
    if (!importing || !done || seen.current === command.result.receipt_ref) return;
    seen.current = command.result.receipt_ref; onCommitted(command.result);
  }, [done, command.result]);
  async function invalidate() {
    if (command.unconfirmed) {
      if (!await WorkbenchGuards.confirmLeave({ owner: guardOwner })) return false;
      command.abandon();
    } else command.clearRejection({ includeStale: true });
    previewSession.clear();
    if (controller.current) { controller.current.abort(); controller.current = null; }
    setError(null); setAcknowledged(false);
    return true;
  }
  async function changeMode(value) { if (await invalidate()) setMode(value); }
  async function chooseFile(files) {
    if (!await invalidate()) return;
    if (files.length > 1) {
      setFile(null);
      setError(failure('一次只能选择一个 XLSX 文件。'));
      return;
    }
    setFile(files[0] || null);
  }
  async function close(detail) {
    if (command.busy || activeBusy) return;
    if (!done && !(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) && !await WorkbenchGuards.confirmLeave({ owner: guardOwner })) return;
    previewSession.cancel();
    if (controller.current) { controller.current.abort(); controller.current = null; }
    if (command.unconfirmed) command.abandon();
    onClose();
  }
  async function work(action) {
    if (locked) return;
    if (action === 'preview') {
      if (!file) return;
      // 上一笔确认的拒绝留到新预检发布成功才结束（预检会话负责），开始重检只清本窗自己的错误与通知。
      await previewSession.run(async (signal, { isCurrent }) => {
        setError(null); setNotice('');
        const raw = await ticket.withFresh(snap => APSBatchAPI.importPreview(file, mode, scope, snap, signal), { isAlive: isCurrent, signal });
        return raw ? raw.data : undefined;
      }, {
        onCommit: () => {
          setAcknowledged(false);
          setNow(Date.now());
        }
      });
      return;
    }
    if (controller.current) controller.current.abort();
    const activeController = new AbortController();
    controller.current = activeController;
    setBusy(true); setError(null); previewSession.clearError(); setNotice('');
    const isAlive = () => alive.current && controller.current === activeController && !activeController.signal.aborted;
    try {
      if (action === 'template') {
        const download = await APSBatchAPI.downloadTemplate(activeController.signal);
        if (isAlive()) setNotice(T.download_started(save(download)));
      } else {
        const out = await ticket.withFresh(async snap => {
          const result = await APSBatchAPI.exportPreview(selection, { ...scope, snapshot_ref: snap }, selected, activeController.signal);
          if (!isAlive()) return undefined;
          const download = await APSBatchAPI.downloadExport(result.data.export_ref, activeController.signal);
          return { result, download };
        }, { isAlive, signal: activeController.signal });
        if (!out || !isAlive()) return;
        const name = save(out.download);
        setNotice(T.download_started(name) + '（共 ' + WorkbenchFormat.number(out.result.data.count, { digits: 0 }) + ' 个批次）');
      }
    } catch (error) { if (isAlive() && error.name !== 'AbortError') setError(error); }
    finally {
      if (controller.current === activeController) {
        controller.current = null;
        if (alive.current) setBusy(false);
      }
    }
  }
  // 「先清除全部批次再重导」会删掉表格以外的所有批次：主按钮按危险动作着色，且必须先核对勾选。
  const replacing = mode === 'replace', replaceReason = expired ? '当前预检已过期，请重新预检后再确认。' : replacing && !acknowledged ? '请先核对将删除的全部批次，并勾选确认。' : '';
  // 「确认导入」按钮与发送函数读同一份条件：只看当前已发布的预检；未决时只按原键重放。
  const importBlocked = command.unconfirmed ? locked : (locked || preview === null || !preview.can_confirm || expired || (replacing && !acknowledged));
  const shownError = error || previewSession.error;
  function replayImport() {
    if (locked || !command.unconfirmed) return;
    setError(null); previewSession.clearError();
    return command.replay();
  }
  function confirmImport() {
    if (importBlocked) return;
    if (command.unconfirmed) { replayImport(); return; }
    setError(null); previewSession.clearError();
    command.submit('batch', 'import_confirm', preview.preview_ref, preview.write_context, { preview_ref: preview.preview_ref });
  }
  return <div className={'plana rm-actions' + (preview ? ' rm-wide' : '')}>
    <Modal title={importing ? '批量导入批次' : '导出批次清单'} icon="box" locked={command.busy || activeBusy} guardOwner={guardOwner} onClose={close} footer={<>
      <Button onClick={() => close()} disabled={command.busy || activeBusy}>{done ? '关闭' : '取消'}</Button>
      {importing ? !done && <>{!preview ? <Button transfer="import" disabled={editLocked || !file} onClick={() => work('preview')}>开始预检</Button>
        : <Button transfer="import" className={'btn ' + (replacing ? 'danger' : 'primary')} disabled={importBlocked} reason={command.unconfirmed ? '' : replaceReason}
          onClick={confirmImport}>确认导入</Button>}</>
        : <Button transfer="export" disabled={locked || selection === 'selected' && !selected.length} onClick={() => work('export')}>下载批次清单</Button>}
    </>}><div className="modal-b form"><ErrorBox error={shownError} />{notice && <p role="status">{notice}</p>}
      {importing ? <>
        <div className="tmpl-row"><span className="tmpl-ico"><Icon name="file-input" /></span><div><div className="tmpl-t">批次导入模板</div><div className="tmpl-s">空白表头模板，不含示例批次</div></div><Button className="mini" transfer="template" disabled={locked} onClick={() => work('template')}>下载模板</Button></div>
        <div className="batch-fields" style={{ marginTop: 16 }}><Field label="导入模式"><select value={mode} disabled={editLocked} onChange={event => changeMode(event.target.value)}>
          <option value="overwrite">已有批次就更新，没有的就新增</option><option value="append">只新增没有的批次（已有的跳过）</option><option value="replace">先清除全部批次，再按表格重导</option>
        </select></Field></div>
        {!preview && <div className={'drop rm-upload' + (file ? ' has' : '')} aria-disabled={editLocked} onDragOver={event => event.preventDefault()} onDrop={event => { event.preventDefault(); if (!editLocked) chooseFile(dropFiles(event)); }}>
          <div className="di"><Icon name="file-input" /></div><div className="dt">{file ? file.name : '选择 XLSX 文件'}</div>
          <div className="ds">{file ? WorkbenchFormat.number(file.size, { digits: 0 }) + ' 字节 · 只接受 .xlsx 文件' : '只接受 .xlsx 文件，也可以把文件拖到这里'}</div>
          <input type="file" aria-label="选择文件" accept=".xlsx" disabled={editLocked} onChange={event => { if (!editLocked) chooseFile(pickFiles(event)); }} /></div>}
        {!preview && file && !done && <div className="tmpl-row"><span className="tmpl-ico"><Icon name="file-input" /></span>
          <div><div className="tmpl-t">{file.name}</div><div className="tmpl-s">{command.revoked ? '上次预检已失效，请重新预检或更换文件' : WorkbenchFormat.number(file.size, { digits: 0 }) + ' 字节 · 已选待预检'}</div></div>
          <Button icon="refresh-cw" onClick={() => work('preview')} disabled={locked}>重新预检</Button>
          <Button icon="file-input" onClick={() => chooseFile([])} disabled={locked}>更换文件</Button></div>}
        <p className="iohint">新批次导入后需生成工序；更新时空白单元格保留原值。状态和当前有效齐套只供核对，不导入。</p>
        {preview && <><div className="tmpl-row"><span className="tmpl-ico"><Icon name="file-input" /></span><div><div className="tmpl-t">{file && file.name}</div>
            <div className="tmpl-s">{WorkbenchFormat.number(preview.count, { digits: 0 })} 行 · {preview.can_confirm ? '全部核对通过，一起保存' : '存在未通过检查的行，请修正'}</div></div>
          <Button icon="refresh-cw" onClick={() => work('preview')} disabled={locked}>重新预检</Button>
          <Button icon="file-input" onClick={() => chooseFile([])} disabled={locked}>更换文件</Button></div>
          <div className="batch-preview wb-table-frame" data-sticky-head><table className="tbl wb-table" aria-label="批次导入预检"><caption className="wb-visually-hidden">批次导入预检</caption><thead><tr><th scope="col">行号 / 批次</th><th scope="col">操作</th><th scope="col">核对内容</th></tr></thead><tbody>
            {preview.rows.map(row => <PreviewRow key={row.row} row={row} />)}
          </tbody></table></div>
          {preview.deleted.length > 0 && <div><h3>将删除的全部批次</h3>{preview.deleted.map(row => <div key={row.entity_ref}>{row.before.business_code} · {row.before.operation_count} 道工序{row.errors.length ? ' · ' + row.errors.join('；') : ''}</div>)}</div>}
          <Issues issues={preview.warnings} />
          {replacing && !done && <label className="rm-check"><input type="checkbox" checked={acknowledged} disabled={editLocked || expired} onChange={event => setAcknowledged(event.target.checked)} /><span>已核对将删除的全部批次和导入明细，确认先清除再重导。</span></label>}</>}
      </> : <div className="batch-value-list"><p>“当前有效齐套（只读）”与当前列表和筛选一致；“维护齐套标记”保留原维护值，原样回导不会覆盖按物料计算的有效状态。</p><label><input type="radio" name={form} checked={selection === 'selected'} disabled={locked || !selected.length} onChange={() => setSelection('selected')} />导出选中 {selected.length} 个批次（含隐藏选中项）</label>
        <label><input type="radio" name={form} checked={selection === 'filtered'} disabled={locked} onChange={() => setSelection('filtered')} />导出当前筛选全部批次</label></div>}
      <Feedback command={command} onReplay={replayImport} />
    </div></Modal></div>;
}

export { BatchFiles };
export default BatchFiles;
