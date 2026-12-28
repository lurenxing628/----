import APSBatchAPI from './BatchAPI.js';
import { readSplitQuantity, SPLIT_BLANK, SplitPlan } from './BatchPreviewBodies.jsx';
import { Button, ErrorBox, Field, Modal, useFormErrorReveal } from './ResourceControls.jsx';
import ResourceForms from './ResourceForms.jsx';
import React, { createPortal } from './shared/runtime/react.js';
import APSResourceSession from './shared/session/command-session.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import { useQuery } from './shared/session/query.js';
import WorkbenchGuards from './WorkbenchGuards.js';

// 拆分预检依据批次、排产开始日和本次数量：单步请求签出拆分确认票，成功才发布新预检；
// 普通重新预检不先撤下旧预检，换批次、换日期或改数量都撤下旧预检。重新预检被服务端明确否决就撤下旧预检、保留输入的数量，
// 例如别处调低了可用物料（这个数量已做不了）、改了批量使物料待复核、删了唯一的物料需求；500、超时这类结果未知的失败保留上次预检。
// 确认被明确拒绝同样撤下。撤不撤由预检会话按同一条规则判断，这里不列否决码。上一笔确认的拒绝留到新预检发布成功才结束。
function BatchSplitPanel({ refs, day, onCommitted, disabled, onActivityChange, guardOwner }) {
  const command = APSResourceSession.useCommand(APSBatchAPI);
  const singleRef = refs.length === 1 ? refs[0] : null;
  const detail = useQuery((signal) => APSBatchAPI.detail(singleRef, signal), [singleRef], {
    enabled: singleRef !== null,
  });
  const batchDetail = detail.result ? detail.result.data : null;
  const [quantity, setQuantity] = React.useState(''),
    seen = React.useRef(null);
  const mounted = React.useRef(true);
  const liveRef = React.useRef(singleRef);
  liveRef.current = singleRef;
  React.useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const panelRef = React.useRef(null),
    modalBodyRef = React.useRef(null),
    detailErrorRef = React.useRef(null),
    errorRef = React.useRef(null),
    feedbackRef = React.useRef(null);
  const subject = JSON.stringify([refs, day, quantity]);
  const previewSession = usePublishedPreview({
    intent: command,
    getSubject: () => subject,
  });
  const preview = previewSession.value,
    busy = previewSession.loading,
    error = previewSession.error;
  const staleConflict = error?.code === 'stale_write' || command.stale;
  const modalLocked = command.busy || command.refreshing || busy || detail.loading;
  const scopeRef = preview ? modalBodyRef : panelRef;
  useFormErrorReveal({ error: detail.error, scopeRef, feedbackRef: detailErrorRef, active: !modalLocked });
  useFormErrorReveal({ error, scopeRef, feedbackRef: errorRef, active: !modalLocked });
  useFormErrorReveal({ error: command.error, scopeRef, feedbackRef });
  WorkbenchGuards.useDirtyGuard({
    owner: guardOwner,
    dirty: command.phase !== 'done' && (!!quantity.trim() || command.busy),
    message: '拆批数量已填写或拆批确认尚未完成，离开会放弃本次内容。',
  });
  const scopeKey = JSON.stringify([refs, day]);
  const lastScopeKey = React.useRef(scopeKey);
  React.useEffect(() => {
    if (lastScopeKey.current === scopeKey) return;
    lastScopeKey.current = scopeKey;
    previewSession.clear();
    setQuantity('');
    if (!command.busy) command.reset();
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
  // 收起拆批确认窗只撤下这份预检，填的数量还在。
  function closePreview() {
    if (modalLocked) return;
    command.clearRejection({ includeStale: true });
    previewSession.clear();
  }
  function inspect(revisionOverride = null) {
    const expectedRevision = revisionOverride ?? batchDetail?.revision;
    if (
      disabled ||
      singleRef === null ||
      expectedRevision == null ||
      command.busy ||
      command.refreshing ||
      busy ||
      (revisionOverride == null && detail.loading)
    )
      return;
    const ref = singleRef;
    return previewSession.run(async (signal) => {
      const count = readSplitQuantity(quantity);
      return (
        await APSBatchAPI.preview(
          'split',
          ref,
          { as_of_date: day, quantity: count, expected_batch_revision: expectedRevision },
          signal,
        )
      ).data;
    });
  }
  async function refreshAndInspect() {
    if (disabled || singleRef === null || command.busy || command.refreshing || busy || detail.loading) return;
    const targetRef = singleRef;
    previewSession.clearError();
    let fresh;
    try {
      fresh = await detail.reloadAndWait((signal) => APSBatchAPI.detail(targetRef, signal));
    } catch {
      return;
    }
    if (!mounted.current || liveRef.current !== targetRef) return;
    command.clearRejection({ includeStale: true });
    if (quantity.trim() !== '' || fresh.data.materials.count > 0) {
      return inspect(fresh.data.revision);
    }
  }
  const editLocked = disabled || modalLocked;
  const confirmBlocked = disabled || modalLocked;
  const showRefreshInspect = singleRef !== null && !detail.error && staleConflict;
  function confirmSplit() {
    if (confirmBlocked) return;
    previewSession.clearError();
    command.submit('batch', 'split_confirm', preview.entity_ref, {
      preview_ref: preview.preview_ref,
    });
  }
  const feedback = (
    <>
      {singleRef !== null && detail.loading && !preview && <output>正在读取批次资料…</output>}
      {singleRef !== null && detail.error && (
        <div className="toolbar">
          <ErrorBox ref={detailErrorRef} error={detail.error} />
          <Button
            icon="refresh-cw"
            busy={detail.loading}
            disabled={disabled || modalLocked}
            onClick={() => (staleConflict ? refreshAndInspect() : detail.reload())}
          >
            刷新批次资料
          </Button>
        </div>
      )}
      <ErrorBox ref={errorRef} error={error} excludePaths={preview ? [] : ['quantity']} />
      <div ref={feedbackRef}>
        <ResourceForms.Feedback command={command} />
      </div>
      {showRefreshInspect && (
        <div className="toolbar">
          <Button
            icon="refresh-cw"
            busy={busy || detail.loading}
            disabled={disabled || modalLocked}
            onClick={refreshAndInspect}
          >
            刷新批次并重新预检
          </Button>
        </div>
      )}
    </>
  );
  return (
    <section id="pf-material-split" ref={panelRef} className="pf-split-panel" aria-label="检查物料可开工数量">
      <h3>检查物料可开工数量</h3>
      {/* 拆分预检的数量错误报 quantity，标在数量框上；as_of_date 取自排产开始日，这里没有输入框，留在错误框里。 */}
      <div className="toolbar">
        <Field label="本次先做数量" path="quantity" error={preview ? null : error}>
          <input
            inputMode="numeric"
            aria-label="本次先做数量"
            value={quantity}
            disabled={editLocked}
            onChange={(e) => {
              setQuantity(e.target.value);
              if (staleConflict) {
                previewSession.withdraw(() => true);
              } else {
                previewSession.clear();
                command.clearRejection({ includeStale: true });
              }
            }}
          />
        </Field>
        <Button
          icon="list-checks"
          busy={busy && !preview}
          disabled={disabled || modalLocked || singleRef === null || !batchDetail || staleConflict}
          onClick={() => inspect()}
        >
          预检可开工数量
        </Button>
      </div>
      <p>
        按排产开始日期 {day} 前的到料计算；{SPLIT_BLANK}。
      </p>
      {refs.length !== 1 && <p>请先选择一个要拆分的批次。</p>}
      {preview
        ? createPortal(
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
                      disabled={disabled || modalLocked || singleRef === null || !batchDetail}
                      onClick={() => inspect()}
                    >
                      重新预检可开工数量
                    </Button>
                    <Button
                      busy={command.busy}
                      icon="check"
                      className="btn primary"
                      disabled={confirmBlocked}
                      onClick={confirmSplit}
                    >
                      确认拆批并选择子批
                    </Button>
                  </>
                }
              >
                <div className="modal-b scroll" ref={modalBodyRef}>
                  <SplitPlan preview={preview} />
                  <p>确认拆批后仍需检查并开始计算。</p>
                  {feedback}
                </div>
              </Modal>
            </div>,
            document.body,
          )
        : feedback}
    </section>
  );
}
export { BatchSplitPanel };
export default BatchSplitPanel;
