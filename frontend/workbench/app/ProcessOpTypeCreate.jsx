import React from './shared/runtime/react.js';
import C from './resource-contract.js';
import S from './shared/session/command-session.js';
import APSResourceAPI from './resource-api.js';
import { useQuery } from './shared/session/query.js';
import { useWriteBasis } from './shared/session/write-basis.js';
import { Button, Modal, ErrorBox } from './ResourceControls.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';
import ResourceForms from './ResourceForms.jsx';
import { failure } from './shared/contract/kit.js';

const scope = { query: '', page: 1, size: 20, sort: 'business_code', direction: 'asc' };
// 工种新增窗：每次挂载自己读新增列表，新增依据的持有者留在窗内；表单的“刷新最新资料”读回同一列表并向它发布。
function ProcessOpTypeCreate({ onClose, onCommitted }) {
  const api = APSResourceAPI.forNamespace('resources'), command = S.useCommand(api), [refresh, setRefresh] = React.useState({});
  const request = React.useRef(null), notified = React.useRef(null);
  React.useEffect(() => () => { if (request.current) request.current.abort(); }, []);
  const readLatest = signal => api.list('op_type', scope, signal);
  const list = useQuery(readLatest, []);
  const basis = useWriteBasis(command.ledger, list.result);
  async function readSaved() {
    if (command.phase !== 'done' || request.current) return;
    const controller = new AbortController(); request.current = controller; setRefresh({ loading: true });
    try {
      if (notified.current !== command.result.receipt_ref) { notified.current = command.result.receipt_ref; onCommitted(command.result); }
      const ref = C.resultRef(command.result);
      if (typeof ref !== 'string' || !ref) throw failure('新增结果里没有工种编号，工序还没绑定。请刷新后核对。');
      const detail = await api.detail('op_type', ref, controller.signal);
      if (!controller.signal.aborted) setRefresh({ done: true, detail });
    } catch (failure) { if (!controller.signal.aborted) setRefresh({ error: failure }); }
    finally { if (request.current === controller) request.current = null; }
  }
  React.useEffect(() => { if (command.phase === 'done') readSaved(); }, [command.phase, command.result && command.result.receipt_ref]);
  function close() {
    if (command.busy || command.refreshing || refresh.loading) return;
    if (command.unconfirmed) command.abandon();
    else if (!command.reset()) return;
    onClose();
  }
  if (!basis.current) return <Modal title="新增工种" icon="plus" onClose={close} locked={command.busy} footer={<Button onClick={close} disabled={command.busy}>取消</Button>}>
    <div className="modal-b"><ErrorBox error={list.error} />{list.loading && <p role="status">正在读取工种建档资料…</p>}{list.error && <Button icon="refresh-cw" onClick={list.reload}>{WorkbenchTerms.refresh_latest}</Button>}</div></Modal>;
  return <ResourceForms kind="op_type" action="create" basis={basis} readLatest={readLatest} command={command}
    onClose={close} refreshState={refresh} onRefresh={readSaved} />;
}

export { ProcessOpTypeCreate };
export default ProcessOpTypeCreate;
