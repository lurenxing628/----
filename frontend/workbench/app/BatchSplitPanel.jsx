import React, { createPortal } from './shared/runtime/react.js';
import { Button, Modal, ErrorBox, Field } from './ResourceControls.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import APSBatchAPI from './BatchAPI.js';
import APSResourceSession from './shared/session/command-session.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import ResourceForms from './ResourceForms.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';
import { failure } from './shared/contract/kit.js';

// 物料数量按批次详情的口径显示全部小数、去掉末尾 0。按件数比例分出的需求量和页面上相加的到料会带二进制尾差
// （0.3 + 0.6、7 件拆出 1/3），先收到 15 位有效数字再显示，不出现 0.8999999999999999 这类数，也不会把非零小数显示成 0。
const amount = value => WorkbenchFormat.number(Number(value.toPrecision(15)), { digits: 20, trim: true });
const arrived = (initial, arrivals) => amount(arrivals.reduce((n, a) => n + a.quantity, initial));
// 拆分预检依据批次、排产开始日和本次数量：先从批次详情取读快照，再签拆分确认票，两步都成功才发布新预检；
// 普通重新预检不先撤下旧预检，换批次、换日期或改数量都撤下旧预检。重新预检被服务端明确否决就撤下旧预检、保留输入的数量，
// 例如别处调低了可用物料（这个数量已做不了）、改了批量使物料待复核、删了唯一的物料需求；500、超时这类结果未知的失败保留上次预检。
// 确认被明确拒绝同样撤下。撤不撤由预检会话按同一条规则判断，这里不列否决码。上一笔确认的拒绝留到新预检发布成功才结束。
function BatchSplitPanel({ refs, day, onCommitted, disabled, onActivityChange, guardOwner }) {
  const command = APSResourceSession.useCommand(APSBatchAPI);
  const [quantity, setQuantity] = React.useState(''), seen = React.useRef(null);
  const subject = JSON.stringify([refs, day, quantity]);
  const previewSession = usePublishedPreview({ intent: command, guardOwner, getSubject: () => subject,
    tokenOf: value => value.write_context.write_token });
  const preview = previewSession.value, busy = previewSession.loading, error = previewSession.error;
  WorkbenchGuards.useDirtyGuard({ owner: guardOwner, dirty: command.phase !== 'done' && (!!quantity.trim() || !!preview || busy || command.busy || command.unconfirmed),
    message: '拆批草稿或预检结果尚未完成，离开会放弃本次内容。' });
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
  React.useEffect(() => { onActivityChange(busy || command.busy); }, [busy, command.busy, onActivityChange]);
  React.useEffect(() => () => { onActivityChange(false); }, [onActivityChange]);
  // 确收后把整份回执数据（母批、子批编号和子批业务编号）交给宿主：宿主据此把所选母批换成子批、记下子批名称并让批次列表重读。
  React.useEffect(() => {
    if (command.phase !== 'done' || seen.current === command.result.receipt_ref) return;
    seen.current = command.result.receipt_ref; previewSession.clear(); setQuantity(''); onCommitted(command.result.data);
  }, [command.phase, command.result]);
  async function closePreview(detail) {
    if (command.busy || command.refreshing || busy) return;
    if (command.unconfirmed) {
      if (!(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) && !await WorkbenchGuards.confirmLeave({ owner: guardOwner })) return;
      command.abandon();
    } else {
      command.clearRejection({ includeStale: true });
    }
    previewSession.clear();
  }
  function inspect() {
    if (disabled || refs.length !== 1 || command.busy || command.refreshing || busy) return;
    const ref = refs[0], count = quantity.trim() ? Number(quantity) : null;
    return previewSession.run(async signal => {
      const invalid = '请填写有效的数量，留空则按当前物料可做数量预检。';
      if (count !== null && !Number.isFinite(count)) throw failure(invalid, { fields: [{ path: 'quantity', message: invalid }] });
      const detail = await APSBatchAPI.detail(ref, signal);
      return (await APSBatchAPI.preview('split', ref, { as_of_date: day, quantity: count }, null, detail.meta.snapshot_ref, signal)).data;
    });
  }
  const modalLocked = command.busy || command.refreshing || busy;
  const editLocked = disabled || modalLocked || command.unconfirmed;
  return <section id="pf-material-split" className="pf-split-panel" aria-label="检查物料可做数量">
    <h3>检查物料可做数量</h3>
    {/* 拆分预检的数量错误报 quantity，标在数量框上；as_of_date 取自排产开始日，这里没有输入框，留在错误框里。 */}
    <div className="toolbar"><Field label="本次先做数量（可留空）" path="quantity" error={error}><input inputMode="numeric" aria-label="本次先做数量" value={quantity} disabled={editLocked}
      onChange={e => { setQuantity(e.target.value); previewSession.clear(); command.clearRejection({ includeStale: true }); }} /></Field>
      <Button busy={busy} disabled={disabled || modalLocked || refs.length !== 1} onClick={inspect}>查看可做数量</Button></div>
    <p>按排产开始日期 {day} 前的到料计算；数量留空时，查看物料最多够做多少件。查看数量不会修改批次。</p>
    {refs.length !== 1 && <p>请先选择一个要拆分的批次。</p>}
    <ErrorBox error={error} excludePaths={['quantity']} /><ResourceForms.Feedback command={command} />
    {preview && createPortal(<div className="plana"><Modal title="确认拆成两批" icon="box" guardOwner={guardOwner} locked={modalLocked} onClose={closePreview}
      footer={<><Button disabled={modalLocked} onClick={closePreview}>取消</Button>
        <Button icon="refresh-cw" disabled={disabled || modalLocked || refs.length !== 1} onClick={inspect}>重新预检可做数量</Button>
        <Button className="btn primary" disabled={command.unconfirmed ? modalLocked : (disabled || modalLocked)}
        onClick={() => command.unconfirmed ? command.replay() : command.submit('batch', 'split_confirm', preview.entity_ref, preview.write_context, { preview_ref: preview.preview_ref })}>确认拆批并选择子批</Button></>}>
      <div className="modal-b"><p>{preview.source_code} 原有 {preview.original_quantity} 件：{preview.child_code} 先做 {preview.quantity} 件，原批保留 {preview.remaining_quantity} 件。</p>
        <div className="wb-table-frame"><table className="tbl wb-table" aria-label="拆分物料分配"><thead><tr><th>物料</th><th>子批需求</th><th>剩余需求</th><th>子批到料</th><th>剩余到料</th></tr></thead><tbody>
          {preview.materials.map((row, i) => <tr key={i}><td>{row.business_code} · {row.label}</td><td>{amount(row.child_required)}</td><td>{amount(row.source_required)}</td><td>{arrived(row.child_available, row.child_arrivals)}</td><td>{arrived(row.source_available, row.source_arrivals)}</td></tr>)}</tbody></table></div>
        <p>物料需求按件数比例分配；整批固定耗料请先核对。两批分别计算设备换型和外协周期。</p>
        <p>到料分配包含后续到料，按各自日期可用。取消不会改动批次；确认后仍需检查并开始计算。</p><ErrorBox error={error} excludePaths={['quantity']} /><ResourceForms.Feedback command={command} />
      </div></Modal></div>, document.body)}
  </section>;
}
export { BatchSplitPanel };
export default BatchSplitPanel;
