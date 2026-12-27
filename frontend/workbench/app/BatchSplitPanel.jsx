import APSBatchAPI from './BatchAPI.js';
import { readSplitQuantity, SPLIT_BLANK, SplitPlan } from './BatchPreviewBodies.jsx';
import { Button, CommandAction, ErrorBox, Field, Modal, useFormErrorReveal } from './ResourceControls.jsx';
import ResourceForms from './ResourceForms.jsx';
import React, { createPortal } from './shared/runtime/react.js';
import APSResourceSession from './shared/session/command-session.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import { useWriteExpiry } from './shared/session/write-basis.js';
import WorkbenchGuards from './WorkbenchGuards.js';

// 拆分预检依据批次、排产开始日和本次数量：先从批次详情取读快照，再签拆分确认票，两步都成功才发布新预检；
// 普通重新预检不先撤下旧预检，换批次、换日期或改数量都撤下旧预检。重新预检被服务端明确否决就撤下旧预检、保留输入的数量，
// 例如别处调低了可用物料（这个数量已做不了）、改了批量使物料待复核、删了唯一的物料需求；500、超时这类结果未知的失败保留上次预检。
// 确认被明确拒绝同样撤下。撤不撤由预检会话按同一条规则判断，这里不列否决码。上一笔确认的拒绝留到新预检发布成功才结束。
function BatchSplitPanel({ refs, day, onCommitted, disabled, onActivityChange, guardOwner }) {
  const command = APSResourceSession.useCommand(APSBatchAPI);
  const [quantity, setQuantity] = React.useState(''),
    seen = React.useRef(null);
  const panelRef = React.useRef(null),
    panelErrorRef = React.useRef(null),
    panelFeedbackRef = React.useRef(null),
    modalBodyRef = React.useRef(null),
    modalErrorRef = React.useRef(null),
    modalFeedbackRef = React.useRef(null);
  const subject = JSON.stringify([refs, day, quantity]);
  const previewSession = usePublishedPreview({
    intent: command,
    guardOwner,
    getSubject: () => subject,
    tokenOf: (value) => value.write_context.write_token,
  });
  const preview = previewSession.value,
    busy = previewSession.loading,
    error = previewSession.error;
  const modalLocked = command.busy || command.refreshing || busy;
  useFormErrorReveal({ error, scopeRef: panelRef, feedbackRef: panelErrorRef, active: !preview && !modalLocked });
  useFormErrorReveal({ error: command.error, scopeRef: panelRef, feedbackRef: panelFeedbackRef, active: !preview });
  useFormErrorReveal({ error, scopeRef: modalBodyRef, feedbackRef: modalErrorRef, active: Boolean(preview) });
  useFormErrorReveal({
    error: command.error,
    scopeRef: modalBodyRef,
    feedbackRef: modalFeedbackRef,
    active: Boolean(preview),
  });
  WorkbenchGuards.useDirtyGuard({
    owner: guardOwner,
    dirty: command.phase !== 'done' && (!!quantity.trim() || command.busy || command.unconfirmed),
    message: '拆批数量已填写或拆批确认尚未完成，离开会放弃本次内容。',
  });
  const scopeKey = JSON.stringify([refs, day]);
  const lastScopeKey = React.useRef(scopeKey);
  React.useEffect(() => {
    if (lastScopeKey.current === scopeKey) return;
    lastScopeKey.current = scopeKey;
    previewSession.clear();
    setQuantity('');
    if (command.unconfirmed) command.abandon();
    else if (!command.busy) command.reset();
  }, [scopeKey]);
  React.useEffect(() => {
    onActivityChange(busy || command.busy);
  }, [busy, command.busy, onActivityChange]);
  React.useEffect(
    () => () => {
      onActivityChange(false);
    },
    [onActivityChange],
  );
  // 确收后把整份回执数据（母批、子批编号和子批业务编号）交给宿主：宿主据此把所选母批换成子批、记下子批名称并让批次列表重读。
  React.useEffect(() => {
    if (command.phase !== 'done' || seen.current === command.result.receipt_ref) return;
    seen.current = command.result.receipt_ref;
    previewSession.clear();
    setQuantity('');
    onCommitted(command.result.data);
  }, [command.phase, command.result]);
  // 收起拆批确认窗只撤下这份预检，填的数量还在，所以只在有未决提交时先确认离开。
  async function closePreview() {
    if (command.busy || command.refreshing || busy) return;
    if (command.unconfirmed) {
      if (!(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))) return;
      command.abandon();
    } else {
      command.clearRejection({ includeStale: true });
    }
    previewSession.clear();
  }
  function inspect() {
    if (disabled || refs.length !== 1 || command.busy || command.refreshing || busy) return;
    const ref = refs[0],
      read = readSplitQuantity(quantity);
    return previewSession.run(async (signal) => {
      if (read.invalid !== null) throw read.invalid;
      const detail = await APSBatchAPI.detail(ref, signal);
      return (
        await APSBatchAPI.preview(
          'split',
          ref,
          { as_of_date: day, quantity: read.quantity },
          null,
          detail.meta.snapshot_ref,
          signal,
        )
      ).data;
    });
  }
  const editLocked = disabled || modalLocked || command.unconfirmed;
  const { expired, checkExpired } = useWriteExpiry(preview ? preview.write_context.expires_at : null);
  const confirmBlocked = disabled || modalLocked || expired;
  function confirmSplit() {
    if (command.unconfirmed || confirmBlocked) return;
    if (checkExpired()) return;
    command.submit('batch', 'split_confirm', preview.entity_ref, preview.write_context, {
      preview_ref: preview.preview_ref,
    });
  }
  return (
    <section id="pf-material-split" ref={panelRef} className="pf-split-panel" aria-label="检查物料可开工数量">
      <h3>检查物料可开工数量</h3>
      {/* 拆分预检的数量错误报 quantity，标在数量框上；as_of_date 取自排产开始日，这里没有输入框，留在错误框里。 */}
      <div className="toolbar">
        <Field label="本次先做数量" path="quantity" error={error}>
          <input
            inputMode="numeric"
            aria-label="本次先做数量"
            value={quantity}
            disabled={editLocked}
            onChange={(e) => {
              setQuantity(e.target.value);
              previewSession.clear();
              command.clearRejection({ includeStale: true });
            }}
          />
        </Field>
        <CommandAction
          pending={!preview && command.unconfirmed}
          busy={command.busy}
          locked={modalLocked}
          onReplay={command.replay}
        >
          <Button
            icon="list-checks"
            busy={busy && !preview}
            disabled={disabled || modalLocked || refs.length !== 1}
            onClick={inspect}
          >
            预检可开工数量
          </Button>
        </CommandAction>
      </div>
      <p>
        按排产开始日期 {day} 前的到料计算；{SPLIT_BLANK}。
      </p>
      {refs.length !== 1 && <p>请先选择一个要拆分的批次。</p>}
      <ErrorBox ref={panelErrorRef} error={error} excludePaths={['quantity']} />
      <div ref={panelFeedbackRef}>
        <ResourceForms.Feedback command={command} />
      </div>
      {preview &&
        createPortal(
          <div className="plana">
            <Modal
              title="确认拆成两批"
              icon="box"
              locked={modalLocked}
              onClose={closePreview}
              footer={
                <>
                  <Button disabled={modalLocked} onClick={closePreview}>
                    取消
                  </Button>
                  <Button
                    icon="refresh-cw"
                    busy={busy}
                    disabled={disabled || modalLocked || refs.length !== 1}
                    onClick={inspect}
                  >
                    重新预检可开工数量
                  </Button>
                  <CommandAction
                    pending={command.unconfirmed}
                    busy={command.busy}
                    locked={modalLocked}
                    onReplay={command.replay}
                  >
                    <Button
                      busy={command.busy}
                      icon="check"
                      className="btn primary"
                      disabled={confirmBlocked}
                      reasonDisplay="tooltip"
                      reason={expired ? '当前预检已过期，请点「重新预检可开工数量」重新核对。' : ''}
                      onClick={confirmSplit}
                    >
                      确认拆批并选择子批
                    </Button>
                  </CommandAction>
                </>
              }
            >
              <div className="modal-b scroll" ref={modalBodyRef}>
                <SplitPlan preview={preview} />
                {expired && !command.unconfirmed && (
                  <p role="status">当前预检已过期，请点「重新预检可开工数量」重新核对。</p>
                )}
                <p>确认拆批后仍需检查并开始计算。</p>
                <ErrorBox ref={modalErrorRef} error={error} excludePaths={['quantity']} />
                <div ref={modalFeedbackRef}>
                  <ResourceForms.Feedback command={command} />
                </div>
              </div>
            </Modal>
          </div>,
          document.body,
        )}
    </section>
  );
}
export { BatchSplitPanel };
export default BatchSplitPanel;
