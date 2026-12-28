import React from './shared/runtime/react.js';
import S from './shared/session/command-session.js';
import APSResourceAPI from './resource-api.js';
import { useWriteSettlement } from './shared/session/write-settlement.js';
import ResourceForms from './ResourceForms.jsx';

// 工种新增窗：新增直接按唯一编码约束提交，不需要预读列表。
// 新增确收后按回执读回新工种详情：读回进行中锁住关闭，读到就关窗；读不到窗口留着，可「刷新保存结果」或关闭。
// 确收后不论哪种方式关窗，都把这次回执交给父页一次（父页据此重读零件，工种候选里就有它）。
function ProcessOpTypeCreate({ onClose, onCommitted }) {
  const api = APSResourceAPI.forNamespace('resources'),
    command = S.useCommand(api);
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
    if (!command.reset()) return;
    onClose();
  }
  return <ResourceForms kind="op_type" action="create" command={command} onClose={close} settlement={settlement} />;
}

export { ProcessOpTypeCreate };
export default ProcessOpTypeCreate;
