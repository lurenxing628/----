import React from './shared/runtime/react.js';
import S from './shared/session/command-session.js';
import APSResourceAPI from './resource-api.js';
import { useQuery } from './shared/session/query.js';
import { useWriteBasis } from './shared/session/write-basis.js';
import { useWriteSettlement } from './shared/session/write-settlement.js';
import { Button, Modal, ErrorBox } from './ResourceControls.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';
import ResourceForms from './ResourceForms.jsx';

const scope = { query: '', page: 1, size: 20, sort: 'business_code', direction: 'asc' };
// 工种新增窗：每次挂载自己读新增列表，新增依据的持有者留在窗内；表单的“刷新最新资料”读回同一列表并向它发布。
// 新增确收后按回执读回新工种详情：读回进行中锁住关闭，读到就关窗；读不到窗口留着，可「刷新保存结果」或关闭。
// 确收后不论哪种方式关窗，都把这次回执交给父页一次（父页据此重读零件，工种候选里就有它）。
function ProcessOpTypeCreate({ onClose, onCommitted }) {
  const api = APSResourceAPI.forNamespace('resources'),
    command = S.useCommand(api);
  const readLatest = (signal) => api.list('op_type', scope, signal);
  const list = useQuery(readLatest, []);
  const basis = useWriteBasis(command.ledger, list.result);
  const settlement = useWriteSettlement(command.phase === 'done' ? command.result.receipt_ref : null, {
    read: (signal) => api.detail('op_type', command.result.data.entity_ref, signal),
    onSettled: () => {
      onCommitted(command.result);
      onClose();
    },
  });
  function close() {
    if (command.busy || command.refreshing) return;
    if (command.phase === 'done') {
      if (settlement.dismiss(() => onCommitted(command.result))) onClose();
      return;
    }
    if (command.unconfirmed) command.abandon();
    else if (!command.reset()) return;
    onClose();
  }
  if (!basis.current)
    return (
      <Modal
        title="新增工种"
        icon="plus"
        onClose={close}
        locked={command.busy}
        footer={
          <Button onClick={close} disabled={command.busy}>
            取消
          </Button>
        }
      >
        <div className="modal-b">
          <ErrorBox error={list.error} />
          {list.loading && <p role="status">正在读取工种建档资料…</p>}
          {list.error && (
            <Button icon="refresh-cw" onClick={list.reload}>
              {WorkbenchTerms.refresh_latest}
            </Button>
          )}
        </div>
      </Modal>
    );
  return (
    <ResourceForms
      kind="op_type"
      action="create"
      basis={basis}
      readLatest={readLatest}
      command={command}
      onClose={close}
      settlement={settlement}
    />
  );
}

export { ProcessOpTypeCreate };
export default ProcessOpTypeCreate;
