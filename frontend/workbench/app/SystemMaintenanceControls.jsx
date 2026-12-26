import { Button as BaseButton, CommandAction, Modal, useFormErrorReveal } from './ResourceControls.jsx';
import A from './SystemMaintenanceAPI.js';
import React from './shared/runtime/react.js';
import { SMIcon } from './shared/ui/icons.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import { WorkbenchError, WorkbenchReference } from './WorkbenchReferences.jsx';

function Button({ children, icon, className = 'btn', ...props }) {
  const label = typeof children === 'string' ? children : props['aria-label'];
  return (
    <BaseButton
      {...props}
      icon={icon === 'rotate-ccw' ? undefined : icon}
      title={props.reason || props.title || label}
      aria-label={props['aria-label'] || (props.reason && label ? label + '：' + props.reason : undefined)}
      reasonDisplay={props.reasonDisplay}
      className={className + ' sm-button' + (children ? '' : ' sm-icon-button')}
    >
      {icon === 'rotate-ccw' && <SMIcon name="rotate-ccw" />}
      {children}
    </BaseButton>
  );
}
const ErrorBox = React.forwardRef(function ErrorBox({ error, fallback }, ref) {
  return error ? <WorkbenchError ref={ref} error={error} fallback={fallback} /> : null;
});
function Confirm({ action, row, reason, onClose, onConfirm }) {
  const [checked, setChecked] = React.useState(false),
    [typed, setTyped] = React.useState(''),
    [note, setNote] = React.useState('');
  const destructive = action !== 'create',
    trimmedNote = note.trim();
  const noteValid = action !== 'create' || trimmedNote.length <= 200;
  const ready = noteValid && (!destructive || (checked && (action !== 'restore' || typed === '恢复')));
  return (
    <Modal
      title={A.actions[action]}
      icon={action === 'create' ? 'plus' : action === 'delete' ? 'trash-2' : 'history'}
      onClose={onClose}
      footer={
        <>
          <Button onClick={onClose}>取消</Button>
          <Button
            icon={action === 'delete' ? 'trash-2' : 'check'}
            className={'btn ' + (action === 'delete' ? 'danger' : 'primary')}
            reason={reason}
            disabled={!ready}
            onClick={() => onConfirm(action === 'create' ? { note: trimmedNote } : undefined)}
          >
            确认{action === 'create' ? '新增' : action === 'delete' ? '删除' : '恢复'}
          </Button>
        </>
      }
    >
      <div className="modal-b form scroll sm-wrap-anywhere">
        {row && (
          <p>
            <strong>{row.filename}</strong>
            <br />
            文件修改时间 {WorkbenchFormat.dateTime(row.time)} · {row.size_bytes} 字节
          </p>
        )}
        <p>
          {action === 'create'
            ? '备份当前数据库。'
            : action === 'delete'
              ? '仅删除此备份文件，删除后不能撤销。'
              : '将用所选备份替换当前数据库。系统先检查所选备份的完整性、版本与表结构，不通过就不动当前数据库；通过后先生成保护副本再替换，替换失败时自动还原。'}
        </p>
        {action === 'create' && (
          <label className="field sm-field-gap">
            <span>备份备注（选填）</span>
            <input
              aria-label="备份备注"
              maxLength={200}
              value={note}
              onChange={(event) => setNote(event.target.value)}
              placeholder="例如：采用新计划前留档（最多 200 字）"
            />
            <small className="sm-meta">备注会随维护记录独立保存，数据库恢复后仍可对照查看。</small>
          </label>
        )}
        {action === 'restore' && (
          <p className="sm-notice">
            所选备份通过检查后，业务操作会停用；无论恢复成功还是已还原，都要关闭整个软件再启动，只刷新浏览器不算重启。备份没通过检查时软件照常可用，不用重启。
          </p>
        )}
        {destructive && (
          <label className="sm-inline-label">
            <input type="checkbox" checked={checked} onChange={(event) => setChecked(event.target.checked)} />
            我已核对所选文件与操作影响
          </label>
        )}
        {action === 'restore' && (
          <label className="field sm-field-gap">
            <span>输入「恢复」确认</span>
            <input value={typed} onChange={(event) => setTyped(event.target.value)} />
          </label>
        )}
      </div>
    </Modal>
  );
}
function Outcome({ command, showConfigReplay }) {
  const { intent, result, error, busy, unconfirmedFile } = command;
  const sectionRef = React.useRef(null),
    errorRef = React.useRef(null),
    verifyErrorRef = React.useRef(null);
  const configOwnsError = !showConfigReplay && intent && intent.action === 'config';
  useFormErrorReveal({
    error,
    scopeRef: sectionRef,
    feedbackRef: errorRef,
    active: !configOwnsError,
  });
  useFormErrorReveal({
    error: [command.unconfirmedVerifyError, command.unconfirmedReleaseError],
    scopeRef: sectionRef,
    feedbackRef: verifyErrorRef,
    active: Boolean(unconfirmedFile && !busy && !command.suspended),
  });
  if (!intent && !result && !error && !unconfirmedFile) return null;
  const op = result && result.kind === 'file_operation' && result.operation;
  const verifyAnswer = unconfirmedFile ? command.unconfirmedAnswer : null;
  const verifiedOp = verifyAnswer && verifyAnswer.kind === 'file_operation' ? verifyAnswer.operation : null;
  return (
    <section ref={sectionRef} className="sm-section sm-maintenance-outcome" aria-label="上次维护操作的结果">
      <div className="sm-section-head">
        <h3>{intent ? intent.summary : unconfirmedFile ? unconfirmedFile.summary : '维护操作结果'}</h3>
        <div className="sm-actions">
          {(result || error) && !busy && !command.suspended && !unconfirmedFile && !command.configUnconfirmed && (
            <Button icon="check" disabled={command.configRefreshing} onClick={command.acknowledgeOutcome}>
              确认结果
            </Button>
          )}
        </div>
      </div>
      <ErrorBox ref={errorRef} error={error} />
      {showConfigReplay && command.configUnconfirmed && !command.maintenanceRequired && (
        <div className="sm-actions">
          <CommandAction
            pending={command.configUnconfirmed}
            busy={busy}
            locked={command.configReplayLocked || command.configRefreshing}
            replayReason={command.configReplayReason}
            onReplay={command.replayConfig}
          />
        </div>
      )}
      {busy && <p role="status">正在执行维护操作，请稍候…</p>}
      {unconfirmedFile && !busy && !command.suspended && (
        <div className="sm-notice" data-unconfirmed-file-verification>
          <p>
            上次「{unconfirmedFile.summary}」{unconfirmedFile.filename ? '（' + unconfirmedFile.filename + '）' : ''}
            结果待确认，已按提交前生成的维护编号精确查询结果。
          </p>
          <WorkbenchReference label="待核对维护编号" value={unconfirmedFile.jobRef} />
          {unconfirmedFile.note && <p className="sm-meta">备份备注：{unconfirmedFile.note}</p>}
          {command.unconfirmedVerifying && <p role="status">正在按维护编号查询本次结果…</p>}
          {command.unconfirmedReleasing && <p role="status">正在刷新维护状态与备份清单…</p>}
          <ErrorBox ref={verifyErrorRef} error={command.unconfirmedVerifyError || command.unconfirmedReleaseError} />
          {!command.unconfirmedVerifying &&
            !command.unconfirmedVerifyError &&
            (verifiedOp ? (
              <div role="status">
                <p>
                  <strong className={verifiedOp.state === 'succeeded' ? 'sm-tone-success' : 'sm-tone-warning'}>
                    {verifiedOp.state_label}
                  </strong>{' '}
                  · {verifiedOp.message}
                </p>
                <p>
                  更新时间：{WorkbenchFormat.dateTime(verifiedOp.updated_at)} · 操作记录：
                  {verifiedOp.audit_persisted ? '已留存' : '未确认留存'}
                </p>
                {verifiedOp.filename && <p>目标文件：{verifiedOp.filename}</p>}
                {verifiedOp.note && <p>备份备注：{verifiedOp.note}</p>}
                {!verifiedOp.terminal && <p className="sm-tone-warning">该维护编号尚未结束，请稍后再次核对结果。</p>}
              </div>
            ) : verifyAnswer && verifyAnswer.kind === 'not_recorded' ? (
              <p role="status" className="sm-tone-warning">
                {verifyAnswer.message}
              </p>
            ) : null)}
          <div className="sm-actions">
            <Button
              icon="refresh-cw"
              busy={command.unconfirmedVerifying}
              disabled={!command.canVerifyUnconfirmed}
              onClick={command.verifyUnconfirmedFile}
            >
              再次核对结果
            </Button>
            {command.showReleaseNotRecorded ? (
              <Button
                icon="refresh-cw"
                busy={command.unconfirmedReleasing}
                disabled={!command.canReleaseNotRecorded}
                onClick={command.releaseNotRecordedUnconfirmed}
              >
                刷新状态并结束本次等待
              </Button>
            ) : (
              <Button
                icon="check"
                disabled={!command.canAcknowledgeUnconfirmed}
                reason={command.canAcknowledgeUnconfirmed ? '' : '请先按维护编号查询到明确结果后再确认。'}
                onClick={command.acknowledgeUnconfirmedFile}
              >
                已核对维护记录
              </Button>
            )}
          </div>
        </div>
      )}
      {op ? (
        <div role="status">
          <p>
            <strong className={op.state === 'succeeded' ? 'sm-tone-success' : 'sm-tone-warning'}>
              {op.state_label}
            </strong>{' '}
            · {op.message}
          </p>
          <WorkbenchReference label="维护记录与结果代码" entries={{ 维护编号: op.job_ref, 结果代码: op.code }} />
          <p>
            更新时间：{WorkbenchFormat.dateTime(op.updated_at)}
            <br />
            操作记录：{op.audit_persisted ? '已留存' : '未确认留存'}
          </p>
          {op.filename && <p>目标文件：{op.filename}</p>}
          {op.note && <p>备份备注：{op.note}</p>}
          {op.protection_filename && <p>保护副本：{op.protection_filename}</p>}
          <details className="sm-rules">
            <summary>维护阶段</summary>
            {op.history.map((step, index) => (
              <p key={index}>
                {WorkbenchFormat.dateTime(step.time)} · {step.label}
              </p>
            ))}
          </details>
        </div>
      ) : result && result.kind === 'config' ? (
        <div role="status">
          <p>
            {result.command.result === 'committed'
              ? '维护配置已保存，操作记录已留存。'
              : '配置没有变化，没有写入新的操作记录。'}
          </p>
          <WorkbenchReference label="保存结果编号" value={result.command.receipt_ref} />
        </div>
      ) : null}
    </section>
  );
}
function Preferences({ theme, onSetTheme, pageSize, onPageSize }) {
  return (
    <section className="sm-section sm-preferences">
      <div className="sm-section-head">
        <h3>页面偏好</h3>
      </div>
      <div className="sm-session-settings">
        <fieldset className="sm-choice">
          <legend>切换深色或浅色</legend>
          {[
            ['light', '浅色'],
            ['dark', '深色'],
          ].map(([value, label]) => (
            <label key={value}>
              <input
                type="radio"
                name="system-maintenance-theme"
                checked={theme === value}
                onChange={() => onSetTheme(value)}
              />
              {label}
            </label>
          ))}
        </fieldset>
        <label className="sm-inline-label">
          每页条数
          <select value={pageSize} onChange={(event) => onPageSize(Number(event.target.value))}>
            {[10, 25, 50].map((size) => (
              <option key={size} value={size}>
                {size} 条
              </option>
            ))}
          </select>
        </label>
      </div>
    </section>
  );
}
const SystemMaintenanceControls = { Button, CommandAction, ErrorBox, Confirm, Outcome, Preferences };

export { SystemMaintenanceControls, Button, CommandAction, ErrorBox, Confirm, Outcome, Preferences };
export default SystemMaintenanceControls;
