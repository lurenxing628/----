import FieldAPI from './FieldAPI.js';
import { Button, CommandAction, Conflicts, ErrorBox, Feedback, Modal } from './FieldControls.jsx';
import { Icon } from './ResourceControls.jsx';
import { failure } from './shared/contract/kit.js';
import APSWorkbenchTransport from './shared/network/transport.js';
import React from './shared/runtime/react.js';
import { useAsyncAction } from './shared/session/async-action.js';
import { useIssueSheet, usePublishedPreview } from './shared/session/preview-session.js';
import { useSnapshotTicket } from './shared/session/query.js';
import { useImportFlow } from './shared/session/useImportFlow.js';
import { useWriteSettlement } from './shared/session/write-settlement.js';
import { ImportFilePicker } from './shared/ui/ImportDialogShell.jsx';
import { SavedResult } from './shared/ui/SavedResult.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';

const fileToken = (value) => value.write_context.write_token;

const RESULT_LABELS = {
  create: '新增',
  supplement: '补齐',
  unchanged: '重复',
  blank: '空白',
  rejected: '拒绝',
  pending: '待核对',
};

// 这次导入确收的结果说明：读回成功（或读回失败后手动关窗）时交回宿主，显示在现场记录页上；窗内的结算状态只由 SavedResult 说明。
const importNotice = (receipt) =>
  receipt.result === 'unchanged'
    ? '报工文件内容没有变化'
    : '已导入报工文件（写入 ' + receipt.data.summary.changed + ' 行）';

const NEW_ROW_OPTIONS = Array.from({ length: 20 }, (_, index) => index + 1);
const HISTORICAL_TEMPLATE_REASON =
  '当前正在回看历史计划，请先点「跟随最新正式计划」后再下载分次报工模板；导出当前范围仍可使用';

// reload 由宿主给出：导入确收后重读现场记录，返回读回的 Promise。读回成功就关窗，并经 onImported 把导入提示与这次加入的设备授权交回宿主；
// 读回进行中锁住所有关闭入口，读回失败留窗给「刷新保存结果」（只重读、不重新导入），用户手动关窗时补交一次导入提示。
function FieldFiles({ scope, snapshot, isHistoricalPlan, onRefreshSnapshot, command, reload, onImported, onClose }) {
  const [originalScope] = React.useState(() => scope);
  const [newRowsPerOperation, setNewRowsPerOperation] = React.useState(1);
  const [file, setFile] = React.useState(null),
    [error, setError] = React.useState(null);
  const guardId = React.useId();
  const transfer = useAsyncAction();
  // 页面读票与开窗时的范围只用于下载模板与导出当前范围；导入预检只收文件，按工序永久编号核对当前正式计划，不看页面筛选。
  const ticket = useSnapshotTicket(snapshot, (signal) => onRefreshSnapshot(originalScope, signal));
  // 文件预检绑定所选文件（读取范围开窗即定）：换文件撤旧预检并结束上一份文件的拒绝反馈，途中换了文件的晚到结果不发布。
  // 能否确认只由预检会话回答：确认被拒按票撤下；文件型预检的重检任何失败都撤下上次预检。
  const previewSession = usePublishedPreview({
    intent: command,
    guardOwner: guardId,
    getSubject: () => file,
    tokenOf: fileToken,
    withdrawOnAnyFailure: true,
  });
  const sheet = useIssueSheet({
    onStale: (previewRef) => {
      previewSession.withdraw((current) => current.preview_ref === previewRef);
    },
  });
  const preview = previewSession.value,
    activeBusy = transfer.busy || previewSession.loading;

  const flow = useImportFlow({
    formats: ['xlsx'],
    command,
    preview: previewSession,
    expiresAt: preview ? preview.expires_at : null,
    // 预检只能对已选文件发起，已选文件就覆盖了预检；预检本身不是用户草稿。提交在途与结果未决由 useImportFlow 补上。
    dirty: !!file,
    guardId,
    guardMessage: '报工文件导入尚未完成，离开会放弃已选文件、预检结果或未确认的提交。',
    unconfirmedMessage: '上次报工文件导入结果尚未确认，可能已生效；离开将放弃原提交编号，请先刷新列表核对。',
    extraErrors: [error, transfer.error, sheet.error],
    onClose,
    onCleanup: () => {
      sheet.reset();
      transfer.cancel();
    },
  });
  const {
    acceptFiles,
    expired,
    checkExpired,
    replayExpired,
    done,
    guardOwner,
    requestClose,
    scopeRef,
    previewFeedbackRef,
    commandFeedbackRef,
  } = flow;
  const locked = activeBusy || command.busy || done,
    editLocked = locked || command.unconfirmed;
  const deliver = () => onImported(importNotice(command.result), command.result.data.machine_permissions_added);
  const settlement = useWriteSettlement(done ? command.result.receipt_ref : null, {
    read: reload,
    onSettled: () => {
      deliver();
      requestClose();
    },
  });
  const closeLocked = activeBusy || command.busy || settlement.loading;

  // 只能确认当前已发布、未过期且可确认的预检；结果未知时由页脚 CommandAction 按冻结原键重放。
  const confirmable = !editLocked && preview !== null && preview.can_confirm && !expired;
  // 确认被判过期说明现场记录已变：下载模板或导出前先续读页面快照。
  React.useEffect(() => {
    if (command.stale) ticket.markStale();
  }, [command.stale, ticket]);

  function close(detail) {
    if (done && !settlement.dismiss(deliver)) return false;
    return requestClose(detail, { locked: closeLocked });
  }
  function chooseFile(files) {
    const picked = acceptFiles(files);
    if (!picked.accepted) {
      if (picked.error) {
        transfer.clear();
        setError(picked.error);
      }
      return;
    }
    previewSession.clear();
    sheet.reset();
    transfer.clear();
    command.clearRejection({ includeStale: true });
    setError(null);
    setFile(picked.file);
  }
  async function previewFile() {
    if (!file || file.size > 8 * 1024 * 1024) {
      previewSession.clearError();
      transfer.clear();
      setError(failure('请选择不超过 8 MB 的 XLSX 文件。'));
      return;
    }
    await previewSession.run(async (signal) => {
      setError(null);
      transfer.clear();
      sheet.reset();
      return (await FieldAPI.previewFile(file, signal)).data;
    });
  }
  function replayImport() {
    if (locked || !command.unconfirmed) return;
    setError(null);
    transfer.clear();
    previewSession.clearError();
    return command.replay();
  }
  function confirm() {
    if (!confirmable) return;
    if (checkExpired()) return;
    setError(null);
    transfer.clear();
    previewSession.clearError();
    command.submit('execution', 'import_confirm', preview.preview_ref, preview.write_context, {
      preview_ref: preview.preview_ref,
    });
  }
  function downloadErrors() {
    if (locked || !preview || expired || checkExpired()) return;
    setError(null);
    transfer.clear();
    previewSession.clearError();
    return sheet.download('execution/files/errors', preview.preview_ref);
  }
  async function run(action) {
    if (locked || (action === 'template' && isHistoricalPlan)) return;
    if (action === 'preview') {
      await previewFile();
      return;
    }
    setError(null);
    previewSession.clearError();
    await transfer.run(async (signal, isCurrent) => {
      const download = await ticket.withFresh(
        (snap) => FieldAPI.download(action, originalScope, snap, signal, newRowsPerOperation),
        {
          isAlive: isCurrent,
          signal,
        },
      );
      if (download && isCurrent()) APSWorkbenchTransport.saveBlob(download.filename, download.blob);
    });
  }
  const recheck = Boolean(preview || previewSession.error || command.phase === 'rejected' || sheet.error);
  const expiredReason = expired ? '预检结果已过期，请重新预检。' : '';
  const commandStatus = command.busy ? '正在导入报工…' : command.unconfirmed ? '上次导入结果待核对' : '';
  const previewState = !preview
    ? null
    : expired
      ? { subtitle: '预检已过期，请重新预检', status: expiredReason, reason: expiredReason }
      : preview.can_confirm
        ? { subtitle: '预检通过，尚未写入报工', status: '预检通过，尚未写入报工。', reason: '' }
        : preview.summary.rejected > 0
          ? {
              subtitle: '存在未通过检查的行',
              status: '预检未通过，请按问题清单修正后重新上传。',
              reason: '文件存在未通过检查的行，请修正后重新预检。',
            }
          : {
              subtitle: '没有可导入的实际记录',
              status: '没有可导入的实际记录，未写入报工。',
              reason: '没有可导入的实际记录，未写入报工。',
            };
  const fileSubtitle = !file
    ? undefined
    : previewState
      ? 'XLSX · ' +
        WorkbenchFormat.number(preview.summary.total, { digits: 0 }) +
        ' 行 · ' +
        (commandStatus || previewState.subtitle)
      : commandStatus ||
        (recheck
          ? '上次预检已失效或未通过，请重新预检或更换文件'
          : WorkbenchFormat.number(file.size, { digits: 0 }) + ' 字节 · 已选待预检');
  return (
    <div className={'plana rm-actions' + (preview ? ' rm-wide' : '')}>
      <Modal
        title="报工文件"
        icon="file-input"
        guardOwner={guardOwner}
        locked={closeLocked}
        onClose={close}
        footer={
          <>
            <Button onClick={close} disabled={closeLocked}>
              {done ? '关闭' : '取消'}
            </Button>
            {!done && (
              <Button
                icon={recheck ? 'refresh-cw' : 'list-checks'}
                busy={previewSession.loading}
                disabled={locked || !file}
                onClick={() => run('preview')}
              >
                {recheck ? '重新预检' : '开始预检'}
              </Button>
            )}
            {!done && !replayExpired && (
              <CommandAction pending={command.unconfirmed} busy={command.busy} locked={locked} onReplay={replayImport}>
                {preview && (
                  <Button
                    transfer="import"
                    className="btn primary"
                    disabled={!confirmable}
                    busy={command.busy}
                    reason={previewState.reason}
                    reasonDisplay="tooltip"
                    onClick={confirm}
                  >
                    确认导入
                  </Button>
                )}
              </CommandAction>
            )}
          </>
        }
      >
        <div ref={scopeRef} className="modal-b scroll rm-body">
          <div className="tmpl-row">
            <span className="tmpl-ico">
              <Icon name="file-input" />
            </span>
            <div>
              <div className="tmpl-t">分次报工模板（.xlsx）</div>
              <div className="tmpl-s">
                模板列出待补报工，并为每道未完工工序预留新行。末尾的计划设备和人员列只读，新行的实际资源列留空。
              </div>
              <div className="field-progress-actions">
                <label className="wb-pager-size">
                  <span>每道未完工工序预留新行数</span>
                  <select
                    aria-label="每道未完工工序预留新行数"
                    value={newRowsPerOperation}
                    disabled={locked || isHistoricalPlan}
                    onChange={(event) => setNewRowsPerOperation(Number(event.target.value))}
                  >
                    {NEW_ROW_OPTIONS.map((count) => (
                      <option key={count} value={count}>
                        {count} 行
                      </option>
                    ))}
                  </select>
                </label>
                <Button
                  transfer="template"
                  disabled={locked}
                  reason={isHistoricalPlan ? HISTORICAL_TEMPLATE_REASON : ''}
                  onClick={() => run('template')}
                >
                  下载模板
                </Button>
              </div>
              <div className="tmpl-s">
                保留预填的任务编号、工序范围、单件编号和工序永久编号。每行使用各自的预配报工单号，不能清除或复制。
                导入按工序永久编号记到当前正式计划，不受页面筛选影响。
              </div>
            </div>
          </div>
          <div className="field-file-export">
            <span>按当前筛选范围导出报工记录</span>
            <Button transfer="export" disabled={locked} onClick={() => run('export')}>
              导出当前范围
            </Button>
          </div>
          {!done && (
            <ImportFilePicker
              fileName={file && file.name}
              subtitle={fileSubtitle}
              accept=".xlsx"
              ariaLabel="报工 XLSX 文件"
              dropTitle="选择或拖入报工 XLSX 文件"
              dropSubtitle="只接受 .xlsx 文件，单文件不超过 8 MB"
              disabled={editLocked}
              onFiles={chooseFile}
            />
          )}
          {activeBusy && <p role="status">{transfer.busy ? '正在准备下载文件…' : '正在核对文件和现场记录…'}</p>}
          {/* 整批不能导入时不显示只对将要写入才有意义的“变更、重复”核对计数。 */}
          {preview && (
            <>
              <div className="field-files-summary">
                {(preview.can_confirm
                  ? [
                      ['total', '行数'],
                      ['changed', '变更'],
                      ['unchanged', '重复'],
                      ['blank', '空白'],
                      ['rejected', '问题'],
                    ]
                  : [
                      ['total', '行数'],
                      ['blank', '空白'],
                      ['rejected', '问题'],
                    ]
                ).map(([key, label]) => (
                  <span key={key}>
                    {label} <b>{preview.summary[key]}</b>
                  </span>
                ))}
              </div>
              {!done && !commandStatus && <p role="status">{previewState.status}</p>}
              <div
                className="field-scroll wb-table-frame"
                data-sticky-head
                tabIndex="0"
                aria-label="文件预检表格滚动区"
              >
                <table className="field-table wb-table" aria-label="文件逐行预检">
                  <caption className="wb-visually-hidden">当前文件逐行预检结果</caption>
                  <thead>
                    <tr>
                      <th scope="col">Excel 行号</th>
                      <th scope="col">处理结果</th>
                      <th scope="col">写入说明</th>
                      <th scope="col">问题</th>
                    </tr>
                  </thead>
                  <tbody>
                    {preview.rows.map((row, index) => (
                      <tr key={index}>
                        <td>{row.row}</td>
                        <td>{RESULT_LABELS[row.result]}</td>
                        <td className="muted">{row.delta.summary}</td>
                        <td>
                          {row.errors.map((item, issue) => (
                            <div key={issue}>
                              {item.message}
                              <Conflicts rows={item.conflicts} />
                            </div>
                          ))}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              {preview.summary.rejected > 0 && (
                <Button
                  transfer="export"
                  busy={sheet.busy}
                  disabled={locked || expired}
                  reason={expiredReason}
                  reasonDisplay="tooltip"
                  onClick={downloadErrors}
                >
                  下载问题清单
                </Button>
              )}
            </>
          )}
          {done && <SavedResult settlement={settlement} subject="现场记录" />}
          <ErrorBox ref={previewFeedbackRef} error={error || transfer.error || previewSession.error || sheet.error} />
          <Feedback ref={commandFeedbackRef} command={command} />
        </div>
      </Modal>
    </div>
  );
}
export { FieldFiles };
export default FieldFiles;
