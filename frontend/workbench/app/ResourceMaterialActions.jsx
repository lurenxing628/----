import React from './shared/runtime/react.js';
import S from './shared/session/command-session.js';
import APSResourceAPI from './resource-api.js';
import { useSnapshotTicket } from './shared/session/query.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import APSResourceMaterial from './ResourceMaterialContract.js';
import { Button, Modal, Icon, ErrorBox, Issues } from './ResourceControls.jsx';
import { Feedback } from './ResourceForms.jsx';
import Preview from './ResourceMaterialPreview.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import { failure } from './shared/contract/kit.js';
import { pickFiles, dropFiles } from './shared/ui/file-input.js';

const SNAPSHOT_KINDS = new Set(['material', 'op_type', 'machine', 'operator', 'supplier']);
function Format({ value, onChange, disabled }) {
  return <div className="rm-format"><span className="seclabel">文件格式</span><div className="seg" role="group" aria-label="文件格式">
    {['xlsx', 'csv'].map(format => <button key={format} type="button" disabled={disabled} className={value === format ? 'on' : ''} aria-pressed={value === format} onClick={() => onChange(format)}>{format === 'xlsx' ? 'Excel (.xlsx)' : 'CSV (.csv)'}</button>)}</div></div>;
}
function ExportOptions({ selection, setSelection, refs, disabled, kind, scopeLabel }) {
  return <fieldset style={{ border: 0, margin: 0, padding: 0 }} disabled={disabled}><legend className="seclabel">导出范围</legend>
    {[['filtered', '当前筛选结果', '当前搜索与状态筛选下的全部记录，不限当前页'], ['all', '全部' + scopeLabel, '忽略搜索与状态筛选，导出全部' + scopeLabel + (kind === 'op_type' ? '，保留当前工种类别' : '')], ['selected', '已选' + scopeLabel, refs.length + ' 条，含非当前页和当前筛选外的勾选记录']].map(([key, title, detail]) =>
      <label key={key} className={'iorow' + (selection === key ? ' on' : '')}><input type="radio" name={kind + '-export-scope'} value={key} checked={selection === key} onChange={() => setSelection(key)} />
        <div><div className="iotitle">{title}</div><div className="iosub">{detail}</div></div></label>)}</fieldset>;
}
function ResourceFileActionFlow({ mode, request, onClose, onCommitted, contract: M }) {
  const api = APSResourceAPI.forNamespace(M.kind + '_files');
  const [format, setFormat] = React.useState('xlsx'), [file, setFile] = React.useState(null);
  // 导出范围默认是三档单选里的"还没选"；给了 ExportScope 的契约自己决定初值（日历用的是日期区间）。
  const [selection, setSelection] = React.useState(() => M.exportScopeInitial === undefined ? '' : M.exportScopeInitial);
  const [error, setError] = React.useState(null), [acknowledged, setAcknowledged] = React.useState(false);
  const [recheckExport, setRecheckExport] = React.useState(false);
  const [download, setDownload] = React.useState({ busy: false, name: null }), [now, setNow] = React.useState(Date.now());
  const command = S.useCommand(api), notified = React.useRef(null), alive = React.useRef(true), downloadAbort = React.useRef(null);
  const guardId = 'resource-file-' + React.useId();
  // 导入与批量删除的确认送这份预检签出的确认票；确认被拒或重检被服务端明确否决时由预检会话撤下预检（规则见 preview-session.js）。导出不经命令，只按预检结果下载。
  const preview = usePublishedPreview({
    intent: command,
    guardOwner: guardId,
    getSubject: () => request,
    tokenOf: value => value.result.data.write_context.write_token
  });
  const label = M.resourceLabel ? M.resourceLabel(request.scope.category) : M.label;
  const isExport = mode === 'export', done = command.phase === 'done';
  const listKind = M.kind === 'operator_machine' ? 'operator' : SNAPSHOT_KINDS.has(M.kind) ? M.kind : null;
  const refreshSnapshot = React.useCallback(async signal => {
    const value = await api.list(listKind, { ...request.scope, page: 1, snapshot_ref: undefined }, signal);
    return value.meta.snapshot_ref;
  }, [api, listKind, request]);
  const ticket = useSnapshotTicket(request.snapshot_ref, refreshSnapshot);
  const published = preview.value, result = published && published.result, data = result && result.data;
  const activeRead = preview.loading;
  // 已选文件、已有预检结果或存在未确认提交都算未完成的填写：关闭或离开页面前持续保持离开守卫直至 done。
  const dirty = !done && (mode === 'import'
    ? Boolean(file) || activeRead || Boolean(published) || command.busy || Boolean(command.unconfirmed)
    : mode === 'bulk' && (activeRead || Boolean(published) || command.busy || Boolean(command.unconfirmed)));
  const guardOwner = WorkbenchGuards.useDirtyGuard({ owner: guardId, dirty, message: label + (isExport ? '导出' : mode === 'bulk' ? '删除' : '导入') + '还没有完成，离开会放弃已选文件、预检结果或未确认的提交。' });
  async function runPreflight(targetJob, signal) {
    if (mode === 'import') {
      await M.validateFile(targetJob.file, targetJob.format);
      const body = new FormData(); body.append('file', targetJob.file); body.append('format', targetJob.format); body.append('mode', 'upsert');
      if (M.kind === 'op_type') body.append('category', targetJob.category);
      return { result: await api.preview(M.paths[mode], body, signal), category: targetJob.category };
    }
    const runWith = async currentRequest => {
      const body = M.requestBody(mode, currentRequest, targetJob.selection);
      return { result: await api.preview(M.paths[mode], body, signal), category: body.scope && body.scope.category };
    };
    if (listKind === null) return runWith(request);
    return ticket.withFresh(snap => runWith({ ...request, snapshot_ref: snap }), {
      isAlive: () => alive.current && !signal.aborted,
      signal
    });
  }
  const refreshNotice = !recheckExport || preview.error ? ''
    : activeRead ? '导出依据已过期，正在按最新数据重新核对导出条数…'
      : data ? '导出依据已过期，已按最新数据重新核对导出条数，请确认后再次下载。' : '';
  const controlsDisabled = command.busy || done || activeRead || download.busy, editLocked = controlsDisabled || command.unconfirmed;
  const expired = Boolean(data && now >= Date.parse(data.expires_at));
  React.useEffect(() => () => { alive.current = false; if (downloadAbort.current) downloadAbort.current.abort(); }, []);
  React.useEffect(() => {
    if (!data) return undefined;
    const remaining = Date.parse(data.expires_at) - Date.now();
    if (remaining <= 0) { setNow(Date.now()); return undefined; }
    const timer = setTimeout(() => setNow(Date.now()), Math.min(remaining + 1, 2147483647));
    return () => clearTimeout(timer);
  }, [data]);
  React.useEffect(() => {
    if (!done || notified.current === command.intent.request_key) return;
    notified.current = command.intent.request_key;
    onCommitted(command.result);
  }, [done, command.intent, command.result, onCommitted]);
  // 确认被判过期：列表快照票多半也旧了，下一次预检先续读列表快照票。
  React.useEffect(() => {
    if (command.stale && listKind) ticket.markStale();
  }, [command.stale, listKind, ticket]);
  async function close(detail) {
    if (command.busy) return;
    if (!(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) && !await WorkbenchGuards.confirmLeave({ owner: guardOwner })) return;
    preview.cancel();
    if (command.unconfirmed) command.abandon();
    else if (!command.reset()) return;
    if (downloadAbort.current) downloadAbort.current.abort();
    onClose();
  }
  // 用户换文件、换格式或换导出范围就放弃了上一份预检，连同它确认被拒的反馈（含过期类）一起结束；
  // 未决命令的原键与冻结参数 clearRejection 不动，列表快照票的待续标记也不受影响。
  function invalidate() {
    preview.clear(); setAcknowledged(false); setError(null); setRecheckExport(false); setDownload({ busy: false, name: null });
    command.clearRejection({ includeStale: true });
  }
  function chooseFormat(value) { if (!editLocked && !expired && value !== format) { invalidate(); setFormat(value); } }
  function chooseFile(files) {
    if (editLocked) return;
    invalidate();
    setFile(null);
    if (files.length !== 1) { setError(failure('一次只能选择一个 CSV 或 XLSX 文件。')); return; }
    setFile(files[0]);
  }
  async function preflight() {
    if (controlsDisabled) return;
    if (mode === 'import' && !file) { setError(failure('请先选择文件。')); return; }
    if (isExport && !selection) { setError(failure('请先选择导出范围。')); return; }
    let category;
    if (mode === 'import' && M.category) {
      try { category = M.category(request); }
      catch (problem) { setError(problem); return; }
    }
    const nextJob = { file, format, selection, category };
    await preview.run(
      async signal => {
        setError(null);
        setRecheckExport(false);
        const prepared = await runPreflight(nextJob, signal);
        return prepared ? { result: prepared.result, category: prepared.category, format, selection } : undefined;
      },
      {
        onCommit: () => {
          setAcknowledged(false);
          setDownload({ busy: false, name: null });
          setNow(Date.now());
        }
      }
    );
  }
  const needsAcknowledgement = data && !isExport && (mode === 'bulk' || data.rows.some(row => row.requires_confirmation));
  let reason = isExport ? '' : M.blocked(result);
  if (!reason && expired) reason = '预检结果已过期，请重新预检。';
  if (needsAcknowledgement && !acknowledged && !reason) reason = '请先核对并勾选确认项。';
  function replayConfirm() {
    if (controlsDisabled || !command.unconfirmed) return;
    setError(null);
    preview.clearError();
    return command.replay();
  }
  function confirm() {
    if (controlsDisabled) return;
    if (command.unconfirmed) { replayConfirm(); return; }
    if (reason || !data) return;
    setError(null);
    preview.clearError();
    command.submit(M.kind + (mode === 'import' ? '_import' : '_bulk'), 'confirm', data.preview_ref,
      data.write_context, { preview_ref: data.preview_ref }, published.category);
  }
  async function downloadFile(template) {
    if (controlsDisabled || !template && (!data || expired)) return;
    const activeFormat = template ? format : published.format;
    if (downloadAbort.current) downloadAbort.current.abort();
    const controller = new AbortController(); downloadAbort.current = controller;
    setDownload({ busy: true, name: null }); setError(null);
    try {
      const scope = template ? { format: activeFormat } : { export_ref: data.export_ref, format: activeFormat };
      if (template && M.kind === 'op_type') scope.category = M.category(request);
      const response = await api.download(template ? M.paths.template : M.paths.download, scope, controller.signal);
      if (controller.signal.aborted || !alive.current || downloadAbort.current !== controller) return;
      const name = M.saveDownload(response, activeFormat);
      if (alive.current && downloadAbort.current === controller) setDownload({ busy: false, name });
    } catch (problem) {
      if (alive.current && !controller.signal.aborted && downloadAbort.current === controller && problem.name !== 'AbortError') {
        setDownload({ busy: false, name: null });
        if (!template && problem.code === 'snapshot_stale') {
          const autoJob = { file: null, format: published.format, selection: published.selection, category: published.category };
          preview.clear();
          if (listKind !== null) ticket.markStale();
          setRecheckExport(true);
          void preview.run(
            async signal => {
              const prepared = await runPreflight(autoJob, signal);
              return prepared ? {
                result: prepared.result,
                category: prepared.category,
                format: autoJob.format,
                selection: autoJob.selection
              } : undefined;
            },
            {
              onCommit: () => {
                setError(null);
                setDownload({ busy: false, name: null });
                setNow(Date.now());
              }
            }
          );
        } else setError(problem);
      }
    } finally { if (downloadAbort.current === controller) downloadAbort.current = null; }
  }
  const title = ({ import: '批量导入', export: '批量导出', bulk: '批量删除' }[mode] || '操作') + ' · ' + label;
  const scopePaths = isExport && M.ExportScope ? M.exportFieldPaths : [];
  return <div className={'plana rm-actions' + (data && !isExport ? ' rm-wide' : '')}>
    <Modal title={title} icon={mode === 'bulk' ? 'trash-2' : isExport ? 'file-output' : 'file-input'} onClose={close} guardOwner={guardOwner} locked={command.busy}
      footer={<><Button onClick={() => close()} reason={command.busy ? '正在提交，请稍候。' : ''}>{done || download.name ? '完成' : '取消'}</Button>
        {!done && !command.busy && <Button icon="check" onClick={preflight} busy={activeRead} disabled={download.busy}>{data || preview.error || command.phase === 'rejected' ? '重新预检' : '开始预检'}</Button>}
        {isExport && data && <Button transfer="export" className="btn primary wb-action wb-primary" disabled={controlsDisabled} reason={expired ? '预检结果已过期，请重新预检。' : ''} onClick={() => downloadFile(false)}>下载文件</Button>}
        {!isExport && !done && data && <Button icon={mode === 'bulk' ? 'trash-2' : 'check'} className={'btn ' + (mode === 'bulk' ? 'danger' : 'primary wb-action wb-primary')} busy={command.busy} disabled={controlsDisabled} reason={command.unconfirmed ? '' : reason} onClick={confirm}>{mode === 'bulk' ? '确认删除' : '确认导入'}</Button>}</>}>
      <div className="modal-b scroll rm-body">
        {!done && !command.busy && mode === 'import' && !data && <div className="iopane on">
          <Format value={format} onChange={chooseFormat} disabled={editLocked || expired} />
          <div className="tmpl-row"><span className="tmpl-ico"><Icon name="file-input" /></span><div><div className="tmpl-t">{label}导入模板.{format}</div><div className="tmpl-s">{M.templateHint || '空白表头模板，不含示例物料'}</div></div><Button className="mini" transfer="template" disabled={controlsDisabled} onClick={() => downloadFile(true)}>下载模板</Button></div>
          <div className={'drop rm-upload' + (file ? ' has' : '')} aria-disabled={editLocked} onDragOver={event => event.preventDefault()} onDrop={event => { event.preventDefault(); chooseFile(dropFiles(event)); }}>
            <div className="di"><Icon name="file-input" /></div><div className="dt">{file ? file.name : '选择 CSV / XLSX 文件'}</div><div className="ds">{file ? WorkbenchFormat.number(file.size, { digits: 0 }) + ' 字节 · 单次导入最多 2,000 行' : '单次导入最多 2,000 行'}</div>
            <input type="file" aria-label={'选择' + label + '导入文件'} accept=".csv,.xlsx" disabled={editLocked} onChange={event => chooseFile(pickFiles(event))} /></div>
          <p className="iohint">{M.importHint || <>按编号增量更新：编号已有的更新，没有的新增，文件以外的物料不会删除。空白格保持原值；要清除规格、单位或备注，请在格子里填 <code>{'\\N'}</code>（大写）。已被批次物料需求引用的物料不可修改或清空计量单位。</>}</p>
        </div>}
        {!done && !command.busy && mode === 'import' && data && <div className="tmpl-row"><span className="tmpl-ico"><Icon name="file-input" /></span>
          <div><div className="tmpl-t">{file && file.name}</div><div className="tmpl-s">{format.toUpperCase()} · {data.rows.length} 行</div></div><Button icon="file-input" disabled={editLocked} onClick={invalidate}>更换文件</Button></div>}
        {!done && !command.busy && isExport && <div className="iopane on">
          {M.ExportScope ? <M.ExportScope value={selection} onChange={value => { invalidate(); setSelection(value); }} disabled={controlsDisabled} refs={request.refs} error={error || preview.error} />
            : <ExportOptions selection={selection} setSelection={value => { invalidate(); setSelection(value); }} refs={request.refs} disabled={controlsDisabled} scopeLabel={M.scopeLabel || label} kind={M.kind} />}
          <Format value={format} onChange={chooseFormat} disabled={controlsDisabled || expired} /></div>}
        {!done && mode === 'bulk' && <p>本次勾选了 <b>{request.refs.length}</b> 条{label}，含非当前页和当前筛选外的勾选项。</p>}
        {activeRead && <p role="status">正在读取完整预检结果，尚未写入数据…</p>}
        {refreshNotice && <p role="status">{refreshNotice}</p>}
        <ErrorBox error={error} excludePaths={scopePaths} /><ErrorBox error={preview.error} excludePaths={scopePaths} /><Issues issues={result ? result.warnings : undefined} />
        {data && !isExport && <><Preview data={data} mode={mode} contract={M} label={label} /><p className="iohint">本批整体确认；任意一行校验不通过，全部不写入。</p>
          {needsAcknowledgement && !done && <label className="rm-check"><input type="checkbox" checked={acknowledged} disabled={editLocked || expired} onChange={event => setAcknowledged(event.target.checked)} /><span>{mode === 'bulk' ? '已核对完整删除范围及明细，确认删除这些' + label + '。' : M.acknowledgeHint}</span></label>}
        </>}
        {data && isExport && <p role="status">已核对导出范围：<b>{data.row_count}</b> 条 · {format.toUpperCase()}{expired ? ' · 预检结果已过期' : ''}</p>}
        {download.busy && <p role="status">正在读取下载文件…</p>}{download.name && <p role="status">{WorkbenchTerms.download_started(download.name)}</p>}
        {!isExport && <Feedback command={command} onReplay={replayConfirm} />}
        {command.intent && <WorkbenchReference entries={{ '操作编号': command.intent.request_key }} />}
        {done && <p role="status">{Number.isSafeInteger(command.result.data.deleted_count) ? '已删除 ' + command.result.data.deleted_count + ' 条。' : command.result.data.summary ? '导入结果已确认。' : '操作已完成。'}</p>}
      </div></Modal></div>;
}
function ResourceMaterialActions(props) {
  return <ResourceFileActionFlow {...props} contract={APSResourceMaterial} />;
}

export { ResourceMaterialActions, ResourceFileActionFlow };
export default ResourceMaterialActions;
