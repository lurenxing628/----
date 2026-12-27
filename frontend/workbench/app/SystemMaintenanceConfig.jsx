import { Button, CommandAction, Modal, useFormErrorReveal, useRevealSignal } from './ResourceControls.jsx';
import { fieldErrors, fieldMessages, stale } from './resource-contract.js';
import A from './SystemMaintenanceAPI.js';
import { Preferences } from './SystemMaintenanceControls.jsx';
import { failure, reconcileDraft, reconcileNotice, sameFieldValue } from './shared/contract/kit.js';
import React from './shared/runtime/react.js';
import { useGuardedRun } from './shared/session/preview-session.js';
import { useQuery } from './shared/session/query.js';
import { WorkbenchError } from './WorkbenchReferences.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';

const fieldKind = (field) => (field.switch ? 'exact' : 'number');
const sameConfig = (a, b) => A.fields.every((field) => sameFieldValue(fieldKind(field), a[field.key], b[field.key]));

function SystemMaintenanceConfig({ revision, command, active, tab, ...preferences }) {
  const [draft, setDraft] = React.useState(null),
    [validated, setValidated] = React.useState(false);
  // 单一编辑基准：null 未读取；{ kind: 'read', read } 已接纳 GET 信封（值、默认项与写票同源）；{ kind: 'confirmed', config } 保存已确收等待重读（无写票）。
  const [base, setBase] = React.useState(null),
    [replace, setReplace] = React.useState(false),
    [mergeError, setMergeError] = React.useState(null);
  const latestReadRef = React.useRef(null);
  const formRef = React.useRef(null),
    localErrorRef = React.useRef(null),
    configNoticeRef = React.useRef(null),
    mergeFeedbackRef = React.useRef(null);
  const localReveal = useRevealSignal();
  const clearLocalReveal = localReveal.clear;
  const onConfigTab = tab === 'config';
  const request = useQuery((signal) => A.read('config', {}, signal), [revision, onConfigTab], { enabled: active }),
    incomingRead = request.result,
    incoming = incomingRead && incomingRead.data;
  const baseRead = base && base.kind === 'read' ? base.read : null;
  const baseConfig = base ? (base.kind === 'read' ? base.read.data : base.config) : null;
  const awaitingReread = Boolean(base && base.kind === 'confirmed');
  const validation = A.normalize(draft || {}),
    changed = Boolean(baseConfig && draft && !sameConfig(draft, baseConfig.values));
  const configBusy = Boolean(command.busy && command.intent && command.intent.action === 'config');
  const configRefreshing = command.configRefreshing;
  const refreshing = request.loading || configRefreshing;
  const configError = command.intent && command.intent.action === 'config' ? command.error : null;
  const baseRejected = Boolean(baseRead && !command.ledger.usable(baseRead, baseRead.data.write_context.write_token));
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    dirty: Boolean(changed || configBusy || command.configUnconfirmed),
    message: configBusy
      ? '配置正在保存中，结果尚未确认；离开将放弃本次保存核对，确认离开吗？'
      : command.configUnconfirmed
        ? '上次配置保存结果尚未确认，离开前请先核对当前配置。'
        : '系统自动维护配置存在未保存修改，确认离开当前页面吗？',
  });
  const reread = useGuardedRun({ intent: command.configSession, guardOwner, getSubject: () => 'system-config' });
  const cancelReread = reread.cancel;
  React.useEffect(() => {
    if (!onConfigTab) {
      cancelReread();
      latestReadRef.current = null;
      setBase(null);
      setDraft(null);
      setValidated(false);
      clearLocalReveal();
      setReplace(false);
      setMergeError(null);
    }
  }, [onConfigTab, cancelReread, clearLocalReveal]);
  React.useEffect(() => {
    if (!onConfigTab && !command.busy && !configRefreshing && command.configUnconfirmed) {
      command.abandonConfig();
    }
  }, [onConfigTab, command.configUnconfirmed, command.busy, configRefreshing]);
  function adoptRead(read, nextDraft, nextMergeError = null) {
    latestReadRef.current = read;
    setBase({ kind: 'read', read });
    if (nextDraft !== undefined) {
      setDraft(nextDraft);
      setValidated(false);
      clearLocalReveal();
    }
    setMergeError(nextMergeError);
    if (stale(configError)) command.clearConfigRejection();
  }
  React.useEffect(() => {
    if (!incomingRead) return;
    latestReadRef.current = incomingRead;
    if (baseRead === incomingRead) return;
    const matchesDraft = Boolean(draft && sameConfig(draft, incomingRead.data.values));
    const matchesBase = Boolean(baseConfig && sameConfig(baseConfig.values, incomingRead.data.values));
    if (!baseConfig || !changed || matchesDraft) {
      adoptRead(incomingRead, { ...incomingRead.data.values });
    } else if (matchesBase) {
      adoptRead(incomingRead);
    }
  }, [incomingRead]);
  const configReceipt = command.result && command.result.kind === 'config' ? command.result : null;
  React.useEffect(() => {
    if (!configReceipt || configReceipt.command.result !== 'committed') return;
    if (
      !baseRead ||
      baseRead !== configReceipt.sourceRead ||
      latestReadRef.current !== configReceipt.sourceRead ||
      !draft ||
      !sameConfig(draft, configReceipt.submittedValues)
    ) {
      return;
    }
    const confirmed = configReceipt.command.data.config;
    setBase({ kind: 'confirmed', config: confirmed });
    setDraft({ ...confirmed.values });
    setValidated(false);
    clearLocalReveal();
    setMergeError(null);
  }, [configReceipt]);
  // 保存被拒时后端把出错的那一项报在设置键名上；记下被拒时的草稿，草稿没再改就标在那一行，改了任何一项交给下次保存再判。
  const [rejectedDraft, setRejectedDraft] = React.useState(null);
  React.useEffect(() => {
    setRejectedDraft(configError ? draft : null);
  }, [configError]);
  const rejected = rejectedDraft !== null && rejectedDraft === draft ? fieldErrors(configError) : [];
  const remoteChanged = Boolean(
    incomingRead && baseRead && incomingRead !== baseRead && !sameConfig(baseConfig.values, incoming.values),
  );
  const needsMerge = Boolean(remoteChanged && changed && !sameConfig(draft, incoming.values));
  const ready = Boolean(incomingRead && baseRead && incomingRead === baseRead && !needsMerge);
  const readStatus = awaitingReread
    ? refreshing
      ? '配置已保存，正在读取最新配置…'
      : request.error
        ? '配置已保存，读取最新配置失败，请刷新'
        : '配置已保存，请刷新最新配置后再继续修改'
    : refreshing
      ? '正在读取维护配置…'
      : request.error
        ? '读取维护配置失败，请刷新'
        : needsMerge
          ? '已读取最新配置，请合并并核对草稿'
          : baseRejected
            ? '当前配置已过期，请刷新最新配置'
            : !ready
              ? '请先刷新读取维护配置'
              : '';
  const readReason = readStatus && changed && !needsMerge ? '有未保存修改；' + readStatus : readStatus;
  const reason = command.lockedReason || readReason;
  const canSave = !reason && !command.configUnconfirmed;
  const editLocked = !canSave;
  const configActionBusy = () => command.isConfigBusy() || command.busy || configRefreshing;
  function replaceDraft(res) {
    command.clearConfigRejection();
    adoptRead(res, { ...res.data.values });
  }
  async function refreshConfig({ discardDraft }) {
    setMergeError(null);
    await reread.run(() => request.reloadAndWait(), discardDraft ? { onCommit: replaceDraft } : {});
  }
  // 放弃草稿：有未决保存时，放弃它的确认就是守卫那一次，直接刷新；没有未决时先开放弃窗确认丢弃修改。
  const requestDiscard = () => (command.configUnconfirmed ? refreshConfig({ discardDraft: true }) : setReplace(true));
  function applyMergedIncoming(targetRead) {
    const specs = A.fields.map((field) => ({ key: field.key, label: field.label, kind: fieldKind(field) }));
    const merged = reconcileDraft(draft, baseConfig.values, targetRead.data.values, specs);
    const notice = reconcileNotice(merged);
    adoptRead(targetRead, merged.draft, notice ? failure(notice) : null);
  }
  async function acceptIncoming() {
    if (!incomingRead || !baseRead || configActionBusy()) return;
    if (command.configUnconfirmed) {
      setMergeError(null);
      await reread.run(() => request.reloadAndWait(), {
        onCommit: (res) => {
          command.clearConfigRejection();
          applyMergedIncoming(res);
        },
      });
      return;
    }
    command.clearConfigRejection();
    applyMergedIncoming(incomingRead);
  }
  function updateField(key, nextValue) {
    setMergeError(null);
    setDraft({ ...draft, [key]: nextValue });
  }
  useFormErrorReveal({
    error: localReveal.signal,
    scopeRef: formRef,
    feedbackRef: localErrorRef,
    active,
  });
  useFormErrorReveal({
    error: configError,
    scopeRef: formRef,
    feedbackRef: configNoticeRef,
    active,
  });
  useFormErrorReveal({
    error: mergeError,
    scopeRef: mergeFeedbackRef,
    feedbackRef: mergeFeedbackRef,
    active,
  });
  return (
    <div className="sm-configuration sm-configuration-full">
      <Preferences {...preferences} />
      <section className="sm-section sm-maintenance-config">
        <div className="sm-section-head">
          <h3>本机自动维护配置</h3>
          <Button
            icon="refresh-cw"
            disabled={command.busy || refreshing}
            onClick={() => refreshConfig({ discardDraft: !changed })}
          >
            刷新配置
          </Button>
        </div>
        <WorkbenchError error={request.error} />
        {mergeError && (
          <div ref={mergeFeedbackRef}>
            <WorkbenchError error={mergeError} />
          </div>
        )}
        {refreshing && !draft && (
          <p className="sm-note" role="status">
            {readReason}
          </p>
        )}
        {baseRejected && ready && (
          <div ref={configNoticeRef} className="sm-notice" role="status">
            当前维护配置数据已过期，请刷新最新配置以保留您的修改并核对差异。
            <div className="sm-actions">
              <Button
                icon="refresh-cw"
                disabled={command.busy || refreshing}
                onClick={() => refreshConfig({ discardDraft: false })}
              >
                刷新最新配置（保留草稿）
              </Button>
            </div>
          </div>
        )}
        {command.configUnconfirmed && !baseRejected && !needsMerge && (
          <div ref={configNoticeRef} className="sm-notice" role="status">
            {changed
              ? '上次配置保存结果尚未确认；请先点下方「重试并核对结果」。如需改读最新配置核对差异，可刷新并保留当前草稿，或在下方放弃草稿并刷新。'
              : '上次配置保存结果尚未确认；请先点下方「重试并核对结果」，也可改读最新配置核对结果。'}
            <div className="sm-actions">
              <Button
                icon="refresh-cw"
                disabled={command.busy || refreshing}
                onClick={() => refreshConfig({ discardDraft: !changed })}
              >
                {changed ? '刷新最新配置（保留草稿）' : '刷新最新配置'}
              </Button>
            </div>
          </div>
        )}
        {needsMerge && (
          <div className="sm-notice" role="status">
            已读到新的配置数据，你填的内容没有被覆盖。采用后将按项合并：未改项更新为最新配置，已改项保留，双方同时改动项按最新配置对齐并提示。
            <details>
              <summary>最新已存配置</summary>
              {A.fields.map((field) => (
                <p key={field.key}>
                  {field.label}：
                  {field.switch
                    ? incoming.values[field.key] === 'yes'
                      ? '已开启'
                      : '已关闭'
                    : String(incoming.values[field.key])}
                </p>
              ))}
            </details>
            <div className="sm-actions">
              <Button icon="check" disabled={command.busy || configRefreshing} onClick={acceptIncoming}>
                采用最新配置并合并草稿
              </Button>
              <Button icon="rotate-ccw" disabled={command.busy || configRefreshing} onClick={requestDiscard}>
                放弃草稿并刷新
              </Button>
            </div>
          </div>
        )}
        {draft && baseConfig && (
          <form
            ref={formRef}
            className="sm-config-form"
            noValidate
            onSubmit={(event) => {
              event.preventDefault();
              if (!canSave) return;
              setValidated(true);
              if (validation.valid) command.execute('config', baseRead, validation.values);
              else localReveal.trigger();
            }}
          >
            <div className="sm-config-groups">
              {[
                ['backup', '备份规则'],
                ['logs', '操作日志规则'],
              ].map(([group, label]) => (
                <fieldset className="sm-config-group" key={group}>
                  <legend>{label}</legend>
                  {A.fields
                    .filter((field) => field.group === group)
                    .map((field) => {
                      const problem =
                        (validated && validation.errors[field.key]) || fieldMessages(rejected, field.key).join(' ');
                      const isDefault = baseConfig.defaulted_fields.includes(field.key);
                      const fieldChanged = !sameFieldValue(
                        fieldKind(field),
                        draft[field.key],
                        baseConfig.values[field.key],
                      );
                      const helpText =
                        problem || (field.switch ? '' : '范围 ' + field.min + '～' + field.max + ' ' + field.unit);
                      const statusNote = isDefault
                        ? '默认值，尚未保存'
                        : fieldChanged
                          ? '原已存：' +
                            (field.switch
                              ? baseConfig.values[field.key] === 'yes'
                                ? '已开启'
                                : '已关闭'
                              : baseConfig.values[field.key] + ' ' + field.unit)
                          : '';
                      return (
                        <div className="sm-config-row sm-config-row-wide" data-field-path={field.key} key={field.key}>
                          <label htmlFor={'sm-maintenance-' + field.key}>{field.label}</label>
                          <div>
                            {field.switch ? (
                              <label className="sm-draft-checkbox">
                                <input
                                  id={'sm-maintenance-' + field.key}
                                  type="checkbox"
                                  checked={draft[field.key] === 'yes'}
                                  disabled={editLocked}
                                  aria-invalid={!!problem}
                                  aria-describedby={helpText ? 'sm-maintenance-help-' + field.key : undefined}
                                  onChange={(event) => updateField(field.key, event.target.checked ? 'yes' : 'no')}
                                />
                                <span>{draft[field.key] === 'yes' ? '已开启' : '已关闭'}</span>
                              </label>
                            ) : (
                              <div className="sm-number">
                                <input
                                  id={'sm-maintenance-' + field.key}
                                  type="number"
                                  min={field.min}
                                  max={field.max}
                                  step={1}
                                  value={draft[field.key]}
                                  disabled={editLocked}
                                  aria-invalid={!!problem}
                                  aria-describedby={'sm-maintenance-help-' + field.key}
                                  onChange={(event) => updateField(field.key, event.target.value)}
                                />
                                <span>{field.unit}</span>
                              </div>
                            )}
                            {helpText && (
                              <small
                                id={'sm-maintenance-help-' + field.key}
                                className={problem ? 'sm-error' : 'sm-meta'}
                              >
                                {helpText}
                              </small>
                            )}
                            {statusNote && <small className="sm-meta">{statusNote}</small>}
                          </div>
                        </div>
                      );
                    })}
                </fieldset>
              ))}
            </div>
            <div className="sm-form-footer">
              <span className="sm-meta" role="status">
                {readReason ||
                  (changed
                    ? '有未保存修改'
                    : baseConfig.defaulted_fields.length
                      ? '含默认项，还需核对后保存'
                      : '当前值已读取')}
              </span>
              <div className="sm-actions">
                {!needsMerge && (
                  <Button
                    icon="rotate-ccw"
                    disabled={
                      command.configUnconfirmed ? command.busy || configRefreshing || !changed : !canSave || !changed
                    }
                    onClick={requestDiscard}
                  >
                    放弃草稿并刷新
                  </Button>
                )}
                <CommandAction
                  pending={command.configUnconfirmed}
                  busy={configBusy}
                  locked={command.configReplayLocked || configRefreshing}
                  replayReason={command.configReplayReason}
                  reasonDisplay="tooltip"
                  onReplay={command.replayConfig}
                >
                  <Button
                    icon="check"
                    type="submit"
                    className="btn primary"
                    busy={configBusy}
                    disabled={!canSave}
                    reason={reason}
                    reasonDisplay="tooltip"
                  >
                    保存维护配置
                  </Button>
                </CommandAction>
              </div>
            </div>
            {validated && !validation.valid && (
              <p ref={localErrorRef} className="sm-error" role="alert">
                有几项填得不对，配置没有保存。请修正标红的项。
              </p>
            )}
          </form>
        )}
        <details className="sm-rules sm-config-help">
          <summary>生效范围与自动维护规则</summary>
          <p>
            软件正常运行时，打开工作台页面或操作数据会按间隔检查备份和清理；静态文件和健康检查不会触发维护。没有后台定时任务，不保证在指定时刻执行；正常退出时的备份另行执行，也受自动备份开关控制。
          </p>
          <p>日志清理只清操作记录，不清除运行文件日志。备份失败时会跳过本轮备份清理，保底规则不会删掉全部近期副本。</p>
        </details>
      </section>
      {replace && (
        <Modal
          title="放弃当前草稿并刷新？"
          icon="history"
          locked={command.busy || configRefreshing}
          onClose={() => setReplace(false)}
          footer={
            <>
              <Button disabled={command.busy || configRefreshing} onClick={() => setReplace(false)}>
                保留草稿
              </Button>
              <Button
                icon="refresh-cw"
                disabled={command.busy || configRefreshing}
                onClick={() => {
                  setReplace(false);
                  refreshConfig({ discardDraft: true });
                }}
              >
                放弃并刷新
              </Button>
            </>
          }
        >
          <div className="modal-b form">
            <p>未保存修改将被丢弃。</p>
          </div>
        </Modal>
      )}
    </div>
  );
}

export { SystemMaintenanceConfig };
export default SystemMaintenanceConfig;
