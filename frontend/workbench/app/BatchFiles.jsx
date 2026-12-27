import APSBatchAPI from './BatchAPI.js';
import B from './BatchContract.js';
import { display, rawDateEntry } from './BatchControls.jsx';
import { Button, CommandAction, ErrorBox, Field, Icon, Issues, Modal } from './ResourceControls.jsx';
import { Feedback } from './ResourceForms.jsx';
import APSWorkbenchTransport from './shared/network/transport.js';
import React from './shared/runtime/react.js';
import { useAsyncAction } from './shared/session/async-action.js';
import { useIssueSheet, useOneStepExport, usePublishedPreview } from './shared/session/preview-session.js';
import { useImportFlow } from './shared/session/useImportFlow.js';
import { ImportFilePicker, ImportTemplateRow } from './shared/ui/ImportDialogShell.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import T from './WorkbenchTerms.js';

// 类型、魔数与带正确后缀的文件名都已由 transport.download 校验（BatchAPI 只收 XLSX），这里直接按后端文件名存盘。
const save = (download) => {
  APSWorkbenchTransport.saveBlob(download.filename, download.blob);
  return download.filename;
};
const PURGE = 'deleted_materials_purged';
// 预检不能提交只来自两处：文件行本身没过检查，或清除重导时库内有无法清除的批次。顶栏、确认原因与问题区共用同一份说明。
function importIssueSummary(hasRowErrors, hasDeleteErrors) {
  if (hasRowErrors && hasDeleteErrors) {
    return {
      status: '存在未通过检查的行，且库内存在无法清除的批次',
      reason: '文件存在未通过检查的行，且库内存在无法清除的批次，请先处理后再重新预检。',
      title: '文件行和库内待删批次都有未通过检查的项',
      detail: '可以下载问题清单，先处理库内无法清除的批次并修改文件，再点「更换文件」重新选择。',
    };
  }
  if (hasDeleteErrors) {
    return {
      status: '文件行已通过，但库内存在无法清除的批次',
      reason: '库内存在无法清除的批次，请先处理后再重新预检。',
      title: '库内存在无法清除的批次',
      detail:
        '当前文件行已通过检查，但库内有批次无法清除。可以下载问题清单逐批处理后再点「重新预检」，或改用其他导入模式。',
    };
  }
  return {
    status: '存在未通过检查的行，请修正',
    reason: '存在未通过检查的行，请修正后重新预检。',
    title: '这份文件有未通过检查的行',
    detail: '可以下载问题清单对照修改，改好后点「更换文件」重新选择。',
  };
}
// business_code 是这一行定下的批次号：表里填了就是填的值，留空时是按“计划号-图号”生成的值，两项都没填时为空。
// 新增行的 will_generate_operations 说明导入时会不会按零件工艺自动生成工序。
// 齐套列导入的是维护齐套标记（与模板表头同名）；更新行改了数量或维护齐套标记时后端给出 readiness：
// 确认后详情与列表显示的有效齐套（display_ready_status，null 显示“待核对”），以及物料需求要不要逐行复核。
function PreviewRow({ row }) {
  const names = {
    quantity: '数量',
    due_date: '交期',
    priority: '优先级',
    ready_status: '维护齐套标记',
    ready_date: '齐套日期',
    remark: '备注',
  };
  const readiness = row.readiness;
  return (
    <tr>
      <td>
        <div>
          {row.row} · {row.business_code === null ? '批次号未定' : row.business_code}
        </div>
        {row.plan_code !== null && <div className="muted">计划号 {row.plan_code}</div>}
      </td>
      <td>
        <div>
          {{ create: '新增', update: '更新', unchanged: '不变', skipped: '跳过', rejected: '拒绝' }[row.action]}
        </div>
        {row.action === 'create' && (
          <div className="muted">
            {row.will_generate_operations ? '导入时自动生成工序' : '零件工艺未齐，导入后不生成工序'}
          </div>
        )}
      </td>
      <td>
        {row.errors.length
          ? row.errors.join('；')
          : row.input && (
              <div>
                {B.fields
                  .filter((key) => key in row.input.fields)
                  .map((key) => {
                    const beforeVal = row.before && row.before.fields[key],
                      rawEntry = rawDateEntry(key, beforeVal);
                    return (
                      <div key={key}>
                        {names[key]}：{display(key, beforeVal)} → {display(key, row.input.fields[key])}
                        {rawEntry && <WorkbenchReference label="原值" entries={rawEntry} />}
                      </div>
                    );
                  })}
                {readiness !== null && <div>确认后页面显示：{B.readyLabel(readiness.display_ready_status)}</div>}
                {readiness !== null && readiness.material_review_required && (
                  <div>改了数量，这个批次的物料需求要逐行复核需求量，复核前齐套状态为待核对。</div>
                )}
              </div>
            )}
      </td>
    </tr>
  );
}
// scope 是宿主开窗时固定的查看范围，ticket 是宿主的批次列表读票：导入预检与导出都按这份范围用它签票；确认被判过期时由宿主给它记待续，
// 关窗重开本窗后首次上传就先续票。导出窗开着时宿主锁住背景勾选，selected 就是开窗时的所选批次（含页外勾选）。
function batchImportSummary(receipt) {
  const data = receipt.data;
  const committedCount = data.items.filter((item) => item.result === 'committed').length;
  const unchangedCount = data.items.filter((item) => item.result === 'unchanged').length;
  const skippedCount = data.items.filter((item) => item.result === 'skipped').length;
  const parts = [];
  if (committedCount) parts.push('写入 ' + committedCount + ' 个批次');
  if (data.deleted_count) parts.push('清除 ' + data.deleted_count + ' 个批次');
  if (unchangedCount) parts.push('不变 ' + unchangedCount + ' 个批次');
  if (skippedCount) parts.push('跳过 ' + skippedCount + ' 个批次');
  return parts.length ? '批次导入已完成：' + parts.join('，') + '。' : '批次导入结果已确认。';
}
function BatchFiles({ mode: operation, scope, selected, ticket, command, onClose, onCommitted }) {
  const [mode, setMode] = React.useState('overwrite'),
    [file, setFile] = React.useState(null),
    [acknowledged, setAcknowledged] = React.useState(false);
  const [selection, setSelection] = React.useState(selected.length ? 'selected' : 'filtered');
  const [error, setError] = React.useState(null);
  const form = React.useId(),
    guardId = React.useId();
  const template = useAsyncAction();
  // 不可确认预检（can_confirm 为 false）不签确认票，write_context 为 null，但顶层 expires_at 仍标明这份预检与问题清单的有效期。
  // 导入是文件型预检：重检任何失败都撤下旧预检。
  const previewSession = usePublishedPreview({
    intent: command,
    guardOwner: guardId,
    getSubject: () => scope,
    tokenOf: (value) => (value.can_confirm ? value.write_context.write_token : null),
    withdrawOnAnyFailure: true,
  });
  const preview = previewSession.value;
  const exporter = useOneStepExport(),
    sheet = useIssueSheet({
      onStale: (previewRef) => {
        if (previewSession.withdraw((value) => value.preview_ref === previewRef)) setAcknowledged(false);
      },
    });
  const activeBusy = template.busy || previewSession.loading || exporter.busy;
  const importing = operation === 'import',
    done = command.phase === 'done',
    locked = command.busy || activeBusy || done,
    editLocked = locked || command.unconfirmed;
  const flow = useImportFlow({
    formats: ['xlsx'],
    command,
    preview: previewSession,
    expiresAt: preview !== null ? preview.expires_at : null,
    dirty: importing && !!file,
    guardId,
    guardMessage: '批次导入还没有完成，离开会放弃已选文件、预检结果或未确认的提交。',
    unconfirmedMessage:
      '上次批次导入操作尚未收到结果，可能已生效；离开将无法核对本次结果，请先点「重试并核对结果」或刷新列表核对。',
    extraErrors: [error, template.error, exporter.error, sheet.error],
    onCommitted: importing ? onCommitted : undefined,
    onClose,
    onCleanup: () => {
      exporter.cancel();
      sheet.reset();
      template.cancel();
    },
  });
  const { expired, checkExpired, replayExpired, guardOwner } = flow;
  function invalidate() {
    command.clearRejection({ includeStale: true });
    previewSession.clear();
    sheet.reset();
    template.reset();
    setError(null);
    setAcknowledged(false);
  }
  function changeMode(value) {
    if (editLocked) return;
    invalidate();
    setMode(value);
  }
  function chooseFile(files) {
    const picked = flow.acceptFiles(files);
    if (!picked.accepted) {
      if (picked.error) {
        template.clear();
        setError(picked.error);
      }
      return;
    }
    invalidate();
    setFile(picked.file);
  }
  function close(detail) {
    return flow.requestClose(detail, { locked: activeBusy });
  }
  async function work(action) {
    if (locked) return;
    if (action === 'preview') {
      if (!file) return;
      // 上一笔确认的拒绝留到新预检发布成功才结束（预检会话负责），开始重检只清本窗自己的错误、通知与旧问题清单下载。
      await previewSession.run(
        async (signal, { isCurrent }) => {
          setError(null);
          template.clear();
          sheet.reset();
          const raw = await ticket.withFresh((snap) => APSBatchAPI.importPreview(file, mode, scope, snap, signal), {
            isAlive: isCurrent,
            signal,
          });
          return raw ? raw.data : undefined;
        },
        {
          onCommit: () => setAcknowledged(false),
        },
      );
      return;
    }
    if (action === 'export') {
      // 点击时冻结导出范围：一次点击导出预检加下载，过期由列表读票续票重取一次，存盘成功才关窗交给宿主提示。
      const frozen = { selection, refs: selected };
      setError(null);
      template.clear();
      await exporter.start({
        ticket,
        attempt: async (snap, signal) => {
          const result = await APSBatchAPI.exportPreview(
            frozen.selection,
            { ...scope, snapshot_ref: snap },
            frozen.refs,
            signal,
          );
          return {
            download: await APSBatchAPI.downloadExport(result.data.export_ref, signal),
            count: result.data.count,
          };
        },
        save,
        onDone: onClose,
      });
      return;
    }
    setError(null);
    previewSession.clearError();
    await template.run(async (signal, isCurrent) => {
      const download = await APSBatchAPI.downloadTemplate(signal);
      if (!isCurrent()) return;
      return T.download_started(save(download));
    });
  }
  // 「先清除全部批次再重导」会删掉表格以外的所有批次：主按钮按危险动作着色，整批能提交时还要先核对勾选。
  // 确认的禁用原因按先后只给一条：有文件行错或待删批次受阻 → 预检已过期 → 还没勾选核对；整批不能提交时原因不随勾选变化。
  const replacing = mode === 'replace';
  const hasRowErrors = preview !== null && preview.rows.some((row) => row.errors.length > 0);
  const hasDeleteErrors = preview !== null && preview.deleted.some((item) => item.errors.length > 0);
  const problemCopy =
    preview !== null && !preview.can_confirm ? importIssueSummary(hasRowErrors, hasDeleteErrors) : null;
  const importReason =
    preview === null
      ? ''
      : problemCopy !== null
        ? problemCopy.reason
        : expired
          ? '当前预检已过期，请重新预检后再确认。'
          : replacing && !acknowledged
            ? '请先核对将删除的全部批次，并勾选确认。'
            : '';
  // 「确认导入」按钮与发送函数共用同一条件：仅表达可发起新导入；未决时由 CommandAction 按原键重放。
  const importBlocked = editLocked || preview === null || Boolean(importReason);
  const shownError = error || template.error || previewSession.error || exporter.error || sheet.error;
  // 清除重导要删的批次里有物料需求时，后端带一条清料提醒（与批量删除同一条）：放在核对勾选旁边，不在提示列表里重复。
  const purge = preview === null ? null : preview.warnings.find((item) => item.code === PURGE);
  // 问题清单看整份预检的问题项：行错误，或整批替换时库里删不掉的批次；按钮与发送函数共用同一份过期与锁条件。
  const issues = importing && !done && (hasRowErrors || hasDeleteErrors);
  const issuesBlocked = locked || preview === null || expired;
  function downloadIssues() {
    if (issuesBlocked) return;
    if (checkExpired()) return;
    setError(null);
    template.clear();
    previewSession.clearError();
    return sheet.download('entities/batch/import-errors', preview.preview_ref);
  }
  function replayImport() {
    if (locked || !command.unconfirmed) return;
    setError(null);
    template.clear();
    previewSession.clearError();
    return command.replay();
  }
  function confirmImport() {
    if (importBlocked) return;
    if (checkExpired()) return;
    setError(null);
    template.clear();
    previewSession.clearError();
    command.submit('batch', 'import_confirm', preview.preview_ref, preview.write_context, {
      preview_ref: preview.preview_ref,
    });
  }
  const hasRecheck = Boolean(preview || previewSession.error || sheet.error || command.phase === 'rejected');
  return (
    <div className={'plana rm-actions' + (preview ? ' rm-wide' : '')}>
      <Modal
        title={importing ? '批量导入批次' : '导出批次清单'}
        icon="box"
        locked={command.busy || activeBusy}
        guardOwner={guardOwner}
        onClose={close}
        footer={
          <>
            <Button onClick={() => close()} disabled={command.busy || activeBusy}>
              {done ? '关闭' : '取消'}
            </Button>
            {importing ? (
              !done && (
                <>
                  <Button
                    icon={hasRecheck ? 'refresh-cw' : undefined}
                    transfer={hasRecheck ? undefined : 'import'}
                    busy={previewSession.loading}
                    disabled={editLocked || !file}
                    onClick={() => work('preview')}
                  >
                    {hasRecheck ? '重新预检' : '开始预检'}
                  </Button>
                  {!replayExpired && (
                    <CommandAction
                      pending={command.unconfirmed}
                      busy={command.busy}
                      locked={locked}
                      onReplay={replayImport}
                    >
                      {preview && (
                        <Button
                          transfer="import"
                          className={'btn ' + (replacing ? 'danger' : 'primary')}
                          busy={command.busy}
                          disabled={importBlocked}
                          reason={importReason}
                          onClick={confirmImport}
                        >
                          确认导入
                        </Button>
                      )}
                    </CommandAction>
                  )}
                </>
              )
            ) : (
              <Button
                transfer="export"
                className="btn primary"
                busy={exporter.busy}
                disabled={locked || (selection === 'selected' && !selected.length)}
                onClick={() => work('export')}
              >
                下载批次清单
              </Button>
            )}
          </>
        }
      >
        <div className="modal-b form" ref={flow.scopeRef}>
          <ErrorBox ref={flow.previewFeedbackRef} error={shownError} />
          {template.notice && <p role="status">{template.notice}</p>}
          {importing ? (
            <>
              <ImportTemplateRow
                title="批次导入模板"
                subtitle="空白表头模板，不含示例批次"
                disabled={locked}
                onDownload={() => work('template')}
              />
              <div className="batch-fields" style={{ marginTop: 16 }}>
                <Field label="导入模式">
                  <select value={mode} disabled={editLocked} onChange={(event) => changeMode(event.target.value)}>
                    <option value="overwrite">已有批次就更新，没有的就新增</option>
                    <option value="append">只新增没有的批次（已有的跳过）</option>
                    <option value="replace">先清除全部批次，再按表格重导</option>
                  </select>
                </Field>
              </div>
              {!done && (
                <ImportFilePicker
                  fileName={file && file.name}
                  subtitle={
                    preview
                      ? WorkbenchFormat.number(preview.count, { digits: 0 }) +
                        ' 行 · ' +
                        (problemCopy === null ? '全部核对通过，一起保存' : problemCopy.status)
                      : command.revoked || sheet.error !== null
                        ? '上次预检已失效，请重新预检或更换文件'
                        : file
                          ? WorkbenchFormat.number(file.size, { digits: 0 }) + ' 字节 · 已选待预检'
                          : undefined
                  }
                  accept=".xlsx"
                  ariaLabel="选择文件"
                  dropTitle="选择 XLSX 文件"
                  dropSubtitle="只接受 .xlsx 文件，也可以把文件拖到这里"
                  disabled={editLocked}
                  onFiles={chooseFile}
                />
              )}
              <p className="iohint">
                批次号留空时按“计划号-图号”生成；全部可填写列只填空格会报错（不算留空）。零件工艺齐全的新批次导入时自动生成工序，工艺未齐的补齐后在批次列表点「批量生成工序」。更新时真正留空的单元格保留原值；交期、齐套日期、备注三列填“清除”可清除（字面就是“清除”时写
                \清除）。状态和当前有效齐套只供核对，不导入。
              </p>
              {preview && (
                <>
                  <div className="batch-preview wb-table-frame" data-sticky-head>
                    <table className="tbl wb-table" aria-label="批次导入预检">
                      <caption className="wb-visually-hidden">批次导入预检</caption>
                      <thead>
                        <tr>
                          <th scope="col">行号 / 批次</th>
                          <th scope="col">操作</th>
                          <th scope="col">核对内容</th>
                        </tr>
                      </thead>
                      <tbody>
                        {preview.rows.map((row) => (
                          <PreviewRow key={row.row} row={row} />
                        ))}
                      </tbody>
                    </table>
                  </div>
                  {preview.deleted.length > 0 && (
                    <div>
                      <h3>将删除的全部批次</h3>
                      <p>批次的工序随批次一起删除，工序上的设备、人员指定一并删除。</p>
                      {preview.deleted.map((row) => (
                        <div key={row.entity_ref}>
                          {[
                            row.before.business_code,
                            row.before.operation_count + ' 道工序',
                            row.before.material_requirement_count + ' 条物料需求',
                          ].join(' · ')}
                          {row.errors.length ? ' · ' + row.errors.join('；') : ''}
                        </div>
                      ))}
                    </div>
                  )}
                  <Issues issues={preview.warnings.filter((item) => item.code !== PURGE)} />
                  {issues && (
                    <div className="tmpl-row">
                      <span className="tmpl-ico">
                        <Icon name="file-input" />
                      </span>
                      <div>
                        <div className="tmpl-t">{problemCopy.title}</div>
                        <div className="tmpl-s">{problemCopy.detail}</div>
                      </div>
                      <Button
                        className="mini"
                        transfer="export"
                        busy={sheet.busy}
                        disabled={issuesBlocked}
                        reason={expired ? '当前预检已过期，请重新预检。' : ''}
                        onClick={downloadIssues}
                      >
                        下载问题清单
                      </Button>
                    </div>
                  )}
                  {sheet.name && <p role="status">{T.download_started(sheet.name)}</p>}
                  {purge && <Issues issues={[purge]} />}
                  {replacing && preview.can_confirm && !done && (
                    <label className="rm-check">
                      <input
                        type="checkbox"
                        checked={acknowledged}
                        disabled={editLocked || expired}
                        onChange={(event) => setAcknowledged(event.target.checked)}
                      />
                      <span>已核对将删除的全部批次和导入明细，确认先清除再重导。</span>
                    </label>
                  )}
                </>
              )}
            </>
          ) : (
            <div className="batch-value-list">
              <p>
                “当前有效齐套（只读）”与当前列表和筛选一致；“维护齐套标记”保留原维护值，原样回导不会覆盖按物料计算的有效状态。
              </p>
              <label>
                <input
                  type="radio"
                  name={form}
                  checked={selection === 'selected'}
                  disabled={locked || !selected.length}
                  onChange={() => setSelection('selected')}
                />
                导出选中 {selected.length} 个批次（含其他页已选）
              </label>
              <label>
                <input
                  type="radio"
                  name={form}
                  checked={selection === 'filtered'}
                  disabled={locked}
                  onChange={() => setSelection('filtered')}
                />
                导出当前筛选全部批次
              </label>
            </div>
          )}
          <div ref={flow.commandFeedbackRef}>
            <Feedback command={command} />
          </div>
          {done && importing && command.result && <p role="status">{batchImportSummary(command.result)}</p>}
        </div>
      </Modal>
    </div>
  );
}

export { BatchFiles };
export default BatchFiles;
