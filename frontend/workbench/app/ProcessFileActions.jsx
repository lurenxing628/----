import React from './shared/runtime/react.js';
import A from './ProcessActionContract.js';
import F from './ProcessFileContract.js';
import S from './shared/session/command-session.js';
import APSProcessAPI from './ProcessAPI.js';
import { useSnapshotTicket } from './shared/session/query.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import M from './ResourceMaterialContract.js';
import { Button, Modal, ErrorBox, Issues, Icon } from './ResourceControls.jsx';
import { errorText } from './WorkbenchReferences.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import { ProcessFilePreview, ProcessFileReceipt } from './ProcessFilePreview.jsx';
import { Feedback } from './ResourceForms.jsx';
import { failure, ref48 } from './shared/contract/kit.js';
import { pickFiles } from './shared/ui/file-input.js';

function ProcessFileActions({ kind, mode, request, onClose, onCommitted, disabled = false }) {
  const [file, setFile] = React.useState(null), [format, setFormat] = React.useState('xlsx'), [selection, setSelection] = React.useState(request.target_ref ? 'explicit' : '');
  const [error, setError] = React.useState(null), [discard, setDiscard] = React.useState(false);
  const [groups, setGroups] = React.useState([]), [now, setNow] = React.useState(Date.now());
  const [download, setDownload] = React.useState({ busy: false }), [recheckExport, setRecheckExport] = React.useState(false);
  const abort = React.useRef(null), alive = React.useRef(true), notified = React.useRef(null);
  const command = S.useCommand(APSProcessAPI), importing = mode === 'import';
  const label = kind === 'route' ? '工艺路线' : '工时定额';
  const guardId = 'process-file-' + React.useId();
  // 只有导入预检会被确认提交（送出它签出的写票）。重检被服务端明确拒绝即撤下旧预检，例如定向导入时零件已被删除（本体 404）。
  const preview = usePublishedPreview({
    intent: command,
    guardOwner: guardId,
    getSubject: () => request,
    tokenOf: value => value.result.data.write_context.write_token
  });
  const refreshSnapshot = React.useCallback(async signal => {
    if (request.target_ref) {
      const value = await APSProcessAPI.detail('part', request.target_ref, signal);
      return value.meta.snapshot_ref;
    }
    const scope = { ...request.scope, page: 1, size: request.page_size, snapshot_ref: undefined };
    const value = await APSProcessAPI.list('part', scope, signal);
    return value.meta.snapshot_ref;
  }, [request]);
  const ticket = useSnapshotTicket(request.snapshot_ref, refreshSnapshot);
  const done = command.phase === 'done';
  const saved = done ? command.result.data : null;
  const published = preview.value, result = published && published.result, data = result && result.data, busy = preview.loading;
  const dirty = importing && !done && (Boolean(file) || busy || Boolean(published) || command.busy || Boolean(command.unconfirmed)), locked = command.busy || download.busy;
  async function runPreflight(targetJob, signal) {
    if (importing) {
      await M.validateFile(targetJob.file, targetJob.format);
      if (targetJob.file.size > 16 * 1024 * 1024) throw failure('文件超过 16 MB，请缩小文件后再预检。');
      const body = new FormData(); body.append('file', targetJob.file); body.append('format', targetJob.format); body.append('mode', 'upsert');
      if (request.target_ref) { if (!ref48(request.target_ref)) throw failure('当前零件已无法核对，请返回列表重新选择。'); body.append('target_ref', request.target_ref); }
      return APSProcessAPI.filePreview(kind, mode, body, signal);
    }
    return ticket.withFresh(snap => {
      const body = F.exportBody({ ...request, snapshot_ref: snap }, targetJob.selection, targetJob.format);
      return APSProcessAPI.filePreview(kind, mode, body, signal);
    }, { isAlive: () => alive.current && !signal.aborted, signal });
  }
  const refreshNotice = !recheckExport || preview.error ? ''
    : busy ? '导出依据已过期，正在按最新数据重新核对导出条数…'
      : data ? '导出依据已过期，已按最新数据重新核对导出条数，请确认后再次下载。' : '';
  const controlsDisabled = disabled || locked || done || busy, editLocked = controlsDisabled || Boolean(command.unconfirmed);
  const expired = Boolean(data && now >= Date.parse(data.expires_at));
  React.useEffect(() => () => { alive.current = false; if (abort.current) abort.current.abort(); }, []);
  const guardOwner = WorkbenchGuards.useDirtyGuard({ owner: guardId, dirty, message: label + '导入文件尚未保存或提交结果待核对。' });
  React.useEffect(() => {
    if (!done || notified.current === command.result.receipt_ref) return;
    notified.current = command.result.receipt_ref;
    onCommitted(command.result);
  }, [done, command.result, onCommitted]);
  React.useEffect(() => {
    if (!data) return undefined;
    const timer = setTimeout(() => setNow(Date.now()), Math.max(0, Date.parse(data.expires_at) - Date.now() + 1));
    return () => clearTimeout(timer);
  }, [data]);
  // 用户换文件、换格式或换导出范围就放弃了上一份预检，连同它确认被拒的反馈（含过期类）一起结束；未决命令的原键与冻结参数 clearRejection 不动。
  function invalidate() { preview.clear(); setGroups([]); setError(null); setRecheckExport(false); setDownload({ busy: false }); command.clearRejection({ includeStale: true }); }
  function close(force = false) {
    if (locked) return;
    const confirmed = force === true || (force && force.guardConfirmed === true && force.guardOwner === guardOwner);
    if (dirty && !confirmed) { setDiscard(true); return; }
    preview.cancel();
    if (abort.current) { abort.current.abort(); abort.current = null; }
    if (command.unconfirmed) command.abandon();
    else if (!command.reset()) return;
    onClose();
  }
  function chooseFile(files) {
    if (editLocked) return;
    invalidate(); setFile(null);
    if (files.length !== 1) { setError(failure('一次只能选择一个 CSV 或 XLSX 文件。')); return; }
    setFile(files[0]);
  }
  function changeFormat(value) {
    if (editLocked || expired || value === format) return;
    invalidate(); setFormat(value);
  }
  async function preflight() {
    if (controlsDisabled) return;
    if (importing && !file) { setError(failure('请先选择文件。')); return; }
    if (!importing && !selection) { setError(failure('请先选择导出范围。')); return; }
    const nextJob = { file, format, selection };
    await preview.run(
      async signal => {
        setError(null);
        setRecheckExport(false);
        return { result: await runPreflight(nextJob, signal), format, selection };
      },
      {
        onCommit: () => {
          setGroups([]);
          setRecheckExport(false);
          setDownload({ busy: false });
          setNow(Date.now());
        }
      }
    );
  }
  let reason = importing ? A.blocked(result) : '';
  if (!reason && expired) reason = '预检已过期，请重新预检。';
  let confirmInput = null;
  if (data && importing && !reason) { try { confirmInput = F.confirmInput(data, groups); } catch (problem) { reason = errorText(problem); } }
  function replayImport() {
    if (!importing || controlsDisabled || !command.unconfirmed) return;
    setError(null);
    preview.clearError();
    return command.replay();
  }
  function confirm() {
    if (!importing || controlsDisabled) return;
    if (command.unconfirmed) { replayImport(); return; }
    if (!data || reason) return;
    setError(null);
    preview.clearError();
    command.submit('process_' + kind + '_import', 'confirm', data.preview_ref, data.write_context, confirmInput);
  }
  async function downloadFile(template) {
    if (controlsDisabled || !template && (!data || reason)) return;
    const activeFormat = template ? format : published.format;
    if (abort.current) abort.current.abort();
    const controller = new AbortController(); abort.current = controller; setDownload({ busy: true }); setError(null);
    try {
      const response = await APSProcessAPI.fileDownload(kind, template, template ? { format: activeFormat } : { export_ref: data.export_ref }, controller.signal);
      if (!controller.signal.aborted && alive.current && abort.current === controller) {
        const name = M.saveDownload(response, activeFormat);
        if (alive.current && abort.current === controller) setDownload({ busy: false, name });
      }
    } catch (problem) {
      if (alive.current && !controller.signal.aborted && abort.current === controller && problem.name !== 'AbortError') {
        setDownload({ busy: false });
        if (!template && problem.code === 'snapshot_stale') {
          const autoJob = { file: null, format: published.format, selection: published.selection };
          preview.clear();
          ticket.markStale();
          setRecheckExport(true);
          void preview.run(
            async signal => ({
              result: await runPreflight(autoJob, signal),
              format: autoJob.format,
              selection: autoJob.selection
            }),
            {
              onCommit: () => {
                setError(null);
                setDownload({ busy: false });
                setNow(Date.now());
              }
            }
          );
        } else setError(problem);
      }
    } finally { if (abort.current === controller) abort.current = null; }
  }
  return <div className={'plana rm-actions' + ((data || saved) && importing ? ' rm-wide' : '')}>
    <Modal title={(importing ? '导入' : '导出') + label} icon={importing ? 'file-input' : 'file-output'} guardOwner={guardOwner} locked={locked} suspended={discard} onClose={close}
      footer={<><Button disabled={locked} onClick={() => close()}>{done || !importing && download.name ? '完成' : '取消'}</Button>
        {!done && <Button icon="check" disabled={disabled || locked} busy={busy} onClick={preflight}>{published || preview.error || command.phase === 'rejected' ? '重新预检' : '开始预检'}</Button>}
        {!done && data && <Button transfer={importing ? 'import' : 'export'} className="btn primary" disabled={controlsDisabled} reason={command.unconfirmed ? '' : reason} onClick={importing ? confirm : () => downloadFile(false)}>{importing ? data.zero_review_required ? '按 0 导入' : '确认导入' : '下载文件'}</Button>}</>}>
      <div className="modal-b scroll rm-body">
        {!done && <><div className="rm-format"><span className="seclabel">文件格式</span><div className="seg" role="group" aria-label="文件格式">{['xlsx', 'csv'].map(value => <button type="button" key={value} className={format === value ? 'on' : ''} aria-pressed={format === value} disabled={editLocked || expired} onClick={() => changeFormat(value)}>{value === 'xlsx' ? 'Excel (.xlsx)' : 'CSV (.csv)'}</button>)}</div></div>
          {importing ? <><div className="tmpl-row"><span className="tmpl-ico"><Icon name="file-input" /></span><div className="tmpl-t">{label}空白模板.{format}</div><Button transfer="template" disabled={controlsDisabled} onClick={() => downloadFile(true)}>下载模板</Button></div>
            <div className="field full"><label>{label}文件<input type="file" aria-label={'选择' + label + '文件'} accept=".csv,.xlsx" disabled={editLocked} onChange={event => chooseFile(pickFiles(event))} /></label>{file && <span className="fhint">{file.name} · {WorkbenchFormat.number(file.size, { digits: 0 })} 字节</span>}</div>
            {request.target_ref && <p>导入范围：当前零件。</p>}</> : <fieldset disabled={controlsDisabled} style={{ border: 0, padding: 0, margin: 0 }}><legend className="seclabel">导出范围</legend>
              {(request.target_ref ? [['explicit', '当前零件']] : [['filtered', '当前筛选结果（全部页）'], ['all', '全部零件'], ['explicit', '已选零件（含其他页）']]).map(([value, title]) => <label key={value} className={'iorow' + (selection === value ? ' on' : '')}><input type="radio" name="process-export-selection" checked={selection === value} onChange={() => { invalidate(); setSelection(value); }} /><span className="iotitle">{title}</span></label>)}</fieldset>}</>}
        {busy && <p role="status">正在预检，尚未修改零件…</p>}{refreshNotice && <p role="status">{refreshNotice}</p>}<ErrorBox error={error} /><ErrorBox error={preview.error} /><Issues issues={result && result.warnings || []} />
        {data && importing && !done && <><p className="iohint">{data.instructions}</p><ProcessFilePreview data={data} groups={groups} onGroups={setGroups} disabled={editLocked || expired} />
          {data.zero_review_required && <p className="process-zero-impact" role="status">以下工序的单件工时为 0，排产只计算换型工时，数量增加不会增加加工时长：{data.rows.filter(row => row.requires_confirmation && row.after && row.after.unit_hours === 0).map(row => row.business_code + ' / 工序 ' + row.sequence).join('、')}。点「按 0 导入」保存这些数值。</p>}
          <p>本批整体确认；任何一行不能提交，本批全部不修改。</p></>}
        {data && !importing && <p role="status">已核对 {data.part_count} 个零件，导出 {data.row_count} 行{kind === 'hours' ? '工序记录' : '零件记录'}，不限当前显示页。</p>}
        {download.name && <p role="status">{WorkbenchTerms.download_started(download.name)}</p>}
        {importing && <Feedback command={done && kind === 'hours' ? { ...command, phase: 'idle' } : command} onReplay={replayImport} />}
        {done && kind === 'hours' && <ProcessFileReceipt data={saved} />}
        {done && <p role="status">{kind === 'hours' ? '导入已完成，请继续确认工时。' : '导入已完成，请刷新资料。'}</p>}
      </div></Modal>
    {discard && <Modal title="放弃本次文件导入？" icon="file-input" onClose={() => setDiscard(false)} footer={<><Button onClick={() => setDiscard(false)}>继续核对</Button><Button className="btn danger" onClick={() => close(true)}>放弃导入并关闭</Button></>}><div className="modal-b">{command.unconfirmed ? '上次文件导入结果尚未确认，导入可能已生效；放弃并关闭将丢失原提交编号，请先刷新列表核对。' : '当前选择的文件与未提交的确认项将被丢弃。'}</div></Modal>}
  </div>;
}

export { ProcessFileActions };
export default ProcessFileActions;
