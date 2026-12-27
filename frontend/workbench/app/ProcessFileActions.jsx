import A from './ProcessActionContract.js';
import APSProcessAPI from './ProcessAPI.js';
import F from './ProcessFileContract.js';
import { ProcessFilePreview, ProcessFileReceipt } from './ProcessFilePreview.jsx';
import { Button, CommandAction, ErrorBox, Icon, Issues, Modal } from './ResourceControls.jsx';
import { Feedback } from './ResourceForms.jsx';
import M from './ResourceMaterialContract.js';
import { failure, ref48 } from './shared/contract/kit.js';
import React from './shared/runtime/react.js';
import { useAsyncAction } from './shared/session/async-action.js';
import S from './shared/session/command-session.js';
import { useIssueSheet, useOneStepExport, usePublishedPreview } from './shared/session/preview-session.js';
import { useSnapshotTicket } from './shared/session/query.js';
import { useImportFlow } from './shared/session/useImportFlow.js';
import { ImportFilePicker, ImportFormatToggle, ImportTemplateRow } from './shared/ui/ImportDialogShell.jsx';
import { SavedResult } from './shared/ui/SavedResult.jsx';
import { errorText } from './WorkbenchErrorCopy.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';

// settlement：宿主（工艺列表或零件详情）对导入回执的写后读结算：确收后窗口留着，宿主重读完路线导入就关窗、工时导入留窗看逐行回执；
// 重读进行中锁住全部关闭入口，读不到时窗内给「刷新保存结果」。导出不经它。带 target_ref 的请求来自零件详情，重读的是这道零件。
// 窗内不出完成行：路线导入的完成提示由宿主关窗后在父页给出，工时导入以逐行回执本身为完成展示。
function ProcessFileActions({ kind, mode, request, settlement, onClose, onCommitted }) {
  // 导出范围默认：零件详情只导这一条；列表里有勾选就是已选零件，否则当前筛选。
  // 导入文件与自身识别格式独立于模板下载格式 templateFormat：切换模板格式绝不撤下已选文件、预检票或解组勾选。
  const [selectedFile, setSelectedFile] = React.useState(null),
    [selection, setSelection] = React.useState(request.target_ref || request.refs.length ? 'explicit' : 'filtered');
  const [error, setError] = React.useState(null);
  const [groups, setGroups] = React.useState([]);
  const template = useAsyncAction();
  const command = S.useCommand(APSProcessAPI),
    importing = mode === 'import';
  const label = kind === 'route' ? '工艺路线' : '工时定额';
  const guardId = 'process-file-' + React.useId();
  // 只有导入预检会被确认提交（送出它签出的写票）。导入是文件型预检：重检任何失败都撤下旧预检（规则见 preview-session.js）。
  // 导出不经预检会话：一次点击走 useOneStepExport。
  const preview = usePublishedPreview({
    intent: command,
    guardOwner: guardId,
    getSubject: () => request,
    tokenOf: (value) => value.data.write_context.write_token,
    withdrawOnAnyFailure: importing,
  });
  const exporter = useOneStepExport();
  const sheet = useIssueSheet({
    onStale: (previewRef) => {
      if (preview.withdraw((value) => value.data.preview_ref === previewRef)) setGroups([]);
    },
  });
  const ticket = useSnapshotTicket(request.snapshot_ref, (signal) =>
    APSProcessAPI.refreshPartSnapshot(request, signal),
  );
  const result = preview.value,
    data = result && result.data,
    busy = preview.loading;
  const locked = command.busy || template.busy || exporter.busy;
  const controlsDisabled = locked || command.phase === 'done' || busy;
  const editLocked = controlsDisabled || Boolean(command.unconfirmed);

  // 用户更换合规新文件或换导出范围时放弃上一份预检，连同它确认被拒的反馈（含过期类）一起结束；未决命令的原键与冻结参数 clearRejection 不动。
  function invalidate() {
    preview.clear();
    sheet.reset();
    exporter.clearError();
    setGroups([]);
    setError(null);
    template.reset();
    command.clearRejection({ includeStale: true });
  }

  const flow = useImportFlow({
    formats: ['xlsx', 'csv'],
    command,
    preview,
    expiresAt: data ? data.expires_at : null,
    dirty: importing && Boolean(selectedFile),
    guardId,
    guardMessage: label + '导入文件尚未保存或提交结果待核对。',
    unconfirmedMessage:
      '上次' +
      label +
      '导入操作尚未收到结果，导入可能已生效；离开将无法核对本次结果，请先点「重试并核对结果」或刷新列表核对。',
    extraErrors: [error, template.error, exporter.error, sheet.error],
    onCommitted,
    onClose,
    onCleanup: () => {
      sheet.reset();
      exporter.cancel();
      template.cancel();
    },
  });
  const { templateFormat, setTemplateFormat, expired, checkExpired, replayExpired, done, guardOwner } = flow;
  const saved = done ? command.result.data : null;

  async function runPreflight(targetJob, signal) {
    await M.validateFile(targetJob.file, targetJob.format);
    if (targetJob.file.size > 16 * 1024 * 1024) throw failure('文件超过 16 MB，请缩小文件后再预检。');
    const body = new FormData();
    body.append('file', targetJob.file);
    body.append('format', targetJob.format);
    body.append('mode', 'upsert');
    if (request.target_ref) {
      if (!ref48(request.target_ref)) throw failure('当前零件已无法核对，请返回列表重新选择。');
      body.append('target_ref', request.target_ref);
    }
    return APSProcessAPI.filePreview(kind, mode, body, signal);
  }

  function close(detail) {
    return flow.requestClose(detail, { locked: locked || settlement.loading });
  }
  function chooseFile(files) {
    const picked = flow.acceptFiles(files);
    if (!picked.accepted) {
      if (picked.error) setError(picked.error);
      return;
    }
    invalidate();
    setSelectedFile({ file: picked.file, format: picked.uploadFormat });
  }
  async function preflight() {
    if (controlsDisabled) return;
    if (!selectedFile) {
      setError(failure('请先选择文件。'));
      return;
    }
    const nextJob = selectedFile;
    await preview.run(
      async (signal) => {
        setError(null);
        template.clear();
        sheet.reset();
        return runPreflight(nextJob, signal);
      },
      {
        onCommit: () => setGroups([]),
      },
    );
  }
  function exportFile() {
    if (controlsDisabled) return;
    // 点击时冻结范围与格式：在途改选不影响这一次导出。
    const job = { selection, format: templateFormat };
    setError(null);
    return exporter.start({
      ticket,
      attempt: async (snap, signal) => {
        const approved = await APSProcessAPI.filePreview(
          kind,
          mode,
          F.exportBody({ ...request, snapshot_ref: snap }, job.selection, job.format),
          signal,
        );
        const file = await APSProcessAPI.fileDownload(kind, false, { export_ref: approved.data.export_ref }, signal);
        return { download: file, count: approved.data.row_count };
      },
      save: (file) => M.saveDownload(file, job.format),
      onDone: onClose,
    });
  }
  let reason = importing ? A.blocked(result) : '';
  if (!reason && expired) reason = '预检已过期，请重新预检。';
  let confirmInput = null;
  if (data && importing && !reason) {
    try {
      confirmInput = F.confirmInput(data, groups);
    } catch (problem) {
      reason = errorText(problem);
    }
  }
  function replayImport() {
    if (!importing || controlsDisabled || !command.unconfirmed) return;
    setError(null);
    template.clear();
    preview.clearError();
    return command.replay();
  }
  function confirm() {
    if (!importing || controlsDisabled || command.unconfirmed) return;
    if (!data || reason || checkExpired()) return;
    setError(null);
    template.clear();
    preview.clearError();
    command.submit('process_' + kind + '_import', 'confirm', data.preview_ref, data.write_context, confirmInput);
  }
  function downloadTemplate() {
    if (controlsDisabled) return;
    setError(null);
    return template.run(async (signal, isCurrent) => {
      const response = await APSProcessAPI.fileDownload(kind, true, { format: templateFormat }, signal);
      if (!isCurrent()) return;
      return WorkbenchTerms.download_started(M.saveDownload(response, templateFormat));
    });
  }
  // 问题清单只对导入预检：有任何行不能提交（预检汇总 summary.rejected）才给下载。工艺两张表不开放剔错重检。
  const rejectedCount = importing && data && !done ? data.summary.rejected : 0;
  const issues = rejectedCount > 0;
  const fileSubtitle = selectedFile
    ? data
      ? selectedFile.format.toUpperCase() + ' · ' + data.rows.length + ' 行'
      : WorkbenchFormat.number(selectedFile.file.size, { digits: 0 }) + ' 字节 · ' + selectedFile.format.toUpperCase()
    : undefined;
  return (
    <div className={'plana rm-actions' + ((data || saved) && importing ? ' rm-wide' : '')}>
      <Modal
        title={(importing ? '导入' : '导出') + label}
        icon={importing ? 'file-input' : 'file-output'}
        guardOwner={guardOwner}
        locked={locked || settlement.loading}
        onClose={close}
        footer={
          <>
            <Button disabled={locked || settlement.loading} onClick={() => close()}>
              {done ? '完成' : '取消'}
            </Button>
            {importing && !done && (
              <Button icon="check" disabled={locked} busy={busy} onClick={preflight}>
                {result || preview.error || sheet.error || command.phase === 'rejected' ? '重新预检' : '开始预检'}
              </Button>
            )}
            {importing && !done && !replayExpired && (
              <CommandAction
                pending={command.unconfirmed}
                busy={command.busy}
                locked={controlsDisabled}
                onReplay={replayImport}
              >
                {data && (
                  <Button
                    busy={command.busy}
                    transfer="import"
                    className="btn primary"
                    disabled={controlsDisabled}
                    reason={reason}
                    onClick={confirm}
                  >
                    确认导入
                  </Button>
                )}
              </CommandAction>
            )}
            {!importing && (
              <Button
                transfer="export"
                className="btn primary"
                busy={exporter.busy}
                disabled={controlsDisabled}
                onClick={exportFile}
              >
                导出
              </Button>
            )}
          </>
        }
      >
        <div className="modal-b scroll rm-body" ref={flow.scopeRef}>
          {!done && (
            <>
              <ImportFormatToggle value={templateFormat} onChange={setTemplateFormat} disabled={controlsDisabled} />
              {importing ? (
                <>
                  <ImportTemplateRow
                    title={label + '空白模板.' + templateFormat}
                    disabled={controlsDisabled}
                    onDownload={downloadTemplate}
                  />
                  <ImportFilePicker
                    fileName={selectedFile && selectedFile.file.name}
                    subtitle={fileSubtitle}
                    accept=".csv,.xlsx"
                    ariaLabel={'选择' + label + '文件'}
                    dropTitle={'选择或拖入' + label + ' CSV / XLSX 文件'}
                    dropSubtitle="支持 .xlsx / .csv，选文件后自动识别格式，单文件不超过 16 MB"
                    disabled={editLocked}
                    onFiles={chooseFile}
                  />
                  {request.target_ref && <p>导入范围：当前零件。</p>}
                </>
              ) : (
                <fieldset disabled={controlsDisabled} style={{ border: 0, padding: 0, margin: 0 }}>
                  <legend className="seclabel">导出范围</legend>
                  {(request.target_ref
                    ? [['explicit', '当前零件']]
                    : [
                        ['filtered', '当前筛选结果（全部页）'],
                        ['all', '全部零件'],
                        ['explicit', '已选零件（含其他页已选）'],
                      ]
                  ).map(([value, title]) => (
                    <label key={value} className={'iorow' + (selection === value ? ' on' : '')}>
                      <input
                        type="radio"
                        name="process-export-selection"
                        checked={selection === value}
                        onChange={() => {
                          invalidate();
                          setSelection(value);
                        }}
                      />
                      <span className="iotitle">{title}</span>
                    </label>
                  ))}
                </fieldset>
              )}
            </>
          )}
          {busy && <p role="status">正在预检…</p>}
          {exporter.busy && <p role="status">正在核对导出范围并读取文件…</p>}
          <div ref={flow.previewFeedbackRef}>
            <ErrorBox error={error || template.error} />
            <ErrorBox error={preview.error} />
            <ErrorBox error={exporter.error} />
            <ErrorBox error={sheet.error} />
          </div>
          <Issues issues={(result && result.warnings) || []} />
          {data && !done && (
            <>
              <p className="iohint">{data.instructions}</p>
              <ProcessFilePreview
                key={data.preview_ref}
                data={data}
                groups={groups}
                onGroups={setGroups}
                disabled={editLocked || expired}
              />
              <p>本批整体确认；任何一行不能提交，本批全部不修改。</p>
            </>
          )}
          {issues && (
            <div className="tmpl-row">
              <span className="tmpl-ico">
                <Icon name="file-input" />
              </span>
              <div>
                <div className="tmpl-t">有 {rejectedCount} 行没有通过检查</div>
                <div className="tmpl-s">可以下载问题清单对照修改后重新选择文件。</div>
              </div>
              <Button
                transfer="export"
                busy={sheet.busy}
                disabled={controlsDisabled}
                reason={expired ? '预检已过期，请重新预检。' : ''}
                onClick={() => sheet.download(F.issuesPath(kind), data.preview_ref)}
              >
                下载问题清单
              </Button>
            </div>
          )}
          {sheet.name && <p role="status">{WorkbenchTerms.download_started(sheet.name)}</p>}
          {template.notice && <p role="status">{template.notice}</p>}
          {importing && (
            <div ref={flow.commandFeedbackRef}>
              <Feedback command={done ? { ...command, phase: 'idle' } : command} />
            </div>
          )}
          {done && kind === 'hours' && <ProcessFileReceipt data={saved} />}
          {done && <SavedResult settlement={settlement} subject={request.target_ref ? '工艺详情' : '工艺列表'} />}
        </div>
      </Modal>
    </div>
  );
}

export { ProcessFileActions };
export default ProcessFileActions;
