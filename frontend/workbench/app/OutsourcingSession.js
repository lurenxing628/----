import React from './shared/runtime/react.js';
import C from './OutsourcingContract.js';
import { useIntentKey, useRefreshLock, NO_FAILURE, commandFailure, hasCleanTerminalRejection } from './shared/session/command-session.js';

// 外协登记的命令会话，与 shared/session/command-session.js 的 useCommand 同一套意图协议：
// 冻结意图（isUnconfirmed/frozen/abandon）、刷新锁（runRefresh），失败反馈同一形状 { error, rejection }（NO_FAILURE / commandFailure）：
// 明确终拒（hasCleanTerminalRejection）才带拒绝事件 rejection = { writeToken, error }，writeToken 是这次实际送出的票，
// 发布式预检据此按票撤下被拒的那份预检。clearRejection 结束上一笔已确定的失败；结果未知时不清（已保存时本就没有失败）。
function useCommand() {
  const [saved, setSaved] = React.useState(null);
  const [failure, setFailure] = React.useState(NO_FAILURE), [busy, setBusy] = React.useState(false);
  const intentKey = useIntentKey('outsourcing');
  const running = React.useRef(false), mounted = React.useRef(false);
  const refreshLock = useRefreshLock(running);
  React.useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  async function dispatch(entry) {
    running.current = true; setBusy(true); setFailure(NO_FAILURE);
    const intent = { request_key: entry.requestKey, input: entry.payload.input };
    try {
      const receipt = await C.command(intent, entry.writeToken);
      intentKey.settle(null);
      if (mounted.current) setSaved({ receipt });
    } catch (e) {
      intentKey.settle(e);
      if (mounted.current) setFailure(commandFailure(e, entry.writeToken, hasCleanTerminalRejection(e)));
    } finally {
      running.current = false;
      if (mounted.current) setBusy(false);
    }
  }

  async function submit(preview) {
    if (running.current || refreshLock.isRefreshing() || saved) return;
    if (intentKey.isUnconfirmed()) return dispatch(intentKey.frozen());
    const d = preview.data;
    const entry = intentKey.acquire(d.write_context.write_token, { input: d.input });
    return dispatch(entry);
  }

  async function replay() {
    if (running.current || refreshLock.isRefreshing() || saved || !intentKey.isUnconfirmed()) return;
    return dispatch(intentKey.frozen());
  }

  function finish() {
    if (running.current || !saved) return false;
    setSaved(null); setFailure(NO_FAILURE);
    return true;
  }

  function clearRejection() {
    if (!intentKey.isUnconfirmed()) setFailure(NO_FAILURE);
  }

  function abandon() {
    if (!running.current && !saved) { intentKey.abandon(); setFailure(NO_FAILURE); }
  }

  return {
    saved, error: failure.error, rejection: failure.rejection, busy,
    unconfirmed: intentKey.unconfirmed, isUnconfirmed: intentKey.isUnconfirmed, frozen: intentKey.frozen,
    runRefresh: refreshLock.runRefresh, submit, replay, abandon, finish, clearRejection
  };
}

function memberConflict(first, row) {
  if (!first) return '';
  if (first.batch_ref !== row.batch_ref) return '不同批次';
  if (first.supplier_ref !== row.supplier_ref) return '不同供应商';
  if (first.piece !== row.piece) return '不同分件';
  return '';
}

function input(draft, selected, item) {
  // 表单只把日期时间转成提交形状、核两项必填；时间先后与状态联动由后端校验，422 带字段路径。
  const values = { sent: C.stamp(draft.sent), planned: C.stamp(draft.planned), returned: draft.returned ? C.stamp(draft.returned) : null, confirmedState: draft.confirmedState };
  const p = { declared_operator: draft.declared_operator.trim(), reason: draft.reason.trim() };
  C.check(p.declared_operator && p.reason, '请填写经办人和本次核实 / 更正原因。');
  if (item) { p.outsourcing_ref = item.outsourcing_ref; C.fields.forEach(k => { if (values[k] !== item[k]) p[k] = values[k]; }); }
  else {
    C.check(selected.length > 0 && selected.every(r => r.can_register && !memberConflict(selected[0], r)), '请选择同一批次、同一分件、同一供应商的真实可登记工序。');
    p.target = C.target({ kind: draft.kind, batch_ref: selected[0].batch_ref, supplier_ref: selected[0].supplier_ref, operation_refs: selected.map(r => r.operation_ref) }); Object.assign(p, values);
  }
  return p;
}

const OutsourcingSession = { useCommand, input, memberConflict };

export { OutsourcingSession, useCommand, input, memberConflict };
export default OutsourcingSession;
