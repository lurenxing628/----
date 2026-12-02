import React from './shared/runtime/react.js';
import B from './BatchContract.js';
import { Button, ErrorBox, Issues, EmptyState } from './ResourceControls.jsx';
import { rawDateEntries } from './BatchControls.jsx';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';

// Stored quotas keep the accepted numeric precision; estimates use the default formatter.
const ENTERED_HOURS = { exact: true }, ENTERED_DAYS = { exact: true };
// read 是宿主按 batchRef 的详情查询（读取中、失败与重读出口），result 是宿主写入依据的现值（弹窗刷新成功后就是弹窗发布的那份）。
function BatchDetail({ read, result, onBack, onEdit, onDelete, onOperation, onSync, onMaterials, disabled }) {
  if (result === null) return <section className="batch-band"><Button icon="arrow-left" onClick={onBack} disabled={disabled}>返回列表</Button>
    {read.loading && <p role="status">正在读取批次详情…</p>}<ErrorBox error={read.error} />{read.error && <Button icon="refresh-cw" onClick={read.reload}>刷新详情</Button>}</section>;
  const entity = result.data;
  const reason = action => B.reason(entity.write_context, action);
  const template = entity.template;
  const deleteReason = reason('delete');
  // 受保护时后端按同一条原因关闭删除、编辑与替换工序（batch_action_policy：外协登记先于排产或报工），提示直接显示这条结论。
  const operationReason = reason('operation_update');
  // 「更新条件」与「预检工序更新」的禁用原因都是后端发布的 sync_confirm 阻断结论，没有阻断才说可以预检。
  const syncReason = reason('sync_confirm');
  const dueRaw = entity.fields.due_date, readyRaw = entity.fields.ready_date;
  const rawEntries = rawDateEntries(entity.fields);
  return <div data-batch-detail={entity.ref}>
    <section className="batch-band"><div className="batch-section-head"><h2>批次详情 · {entity.business_code}</h2><div className="batch-section-actions">
      <Button icon="arrow-left" onClick={onBack} disabled={disabled}>返回列表</Button><Button icon="trash-2" className="btn danger" aria-label="删除批次" disabled={disabled} reasonDisplay="tooltip" reason={deleteReason} onClick={() => onDelete(entity)}>删除批次</Button></div></div>
      <dl className="batch-facts-grid"><div className="batch-fact-wide"><dt>图号 / 零件</dt><dd>{entity.relationships.part_no} · {entity.label}</dd></div><div><dt>数量</dt><dd>{WorkbenchFormat.number(entity.fields.quantity, { digits: 0 })}</dd></div>
        <div><dt>批次状态</dt><dd>{B.label('status', entity.status)}</dd></div><div><dt>工序进度</dt><dd>已完成 {entity.relationships.completed_count} / {entity.operations.length} 道</dd></div></dl>
      {entity.protected && <div className="batch-restriction" role="status"><p>{operationReason}</p><details><summary>查看关联情况</summary>
        <p>正式计划关联 {entity.relationships.plan_reference_count} 条 · 报工记录 {entity.relationships.execution_reference_count} 条 · 批次状态 {B.label('status', entity.status)}</p></details></div>}
      {!entity.protected && deleteReason && <p className="batch-restriction" role="status">{deleteReason}</p>}<Issues issues={entity.issues} /></section>
    <section className="batch-band"><div className="batch-section-head"><h3>批次基础信息</h3><Button icon="square-pen" onClick={onEdit} disabled={disabled}>编辑基础信息</Button></div>
      <dl className="batch-facts-grid"><div><dt>交期</dt><dd>{WorkbenchTerms.due_date(dueRaw)}</dd></div><div><dt>优先级</dt><dd>{B.label('priority', entity.fields.priority)}</dd></div>
        <div><dt>齐套状态</dt><dd>{B.readyLabel(entity.display_ready_status)}</dd></div><div><dt>齐套日期</dt><dd>{WorkbenchTerms.ready_date(readyRaw)}</dd></div><div className="batch-fact-full"><dt>备注</dt><dd>{B.label('', entity.fields.remark)}</dd></div></dl>
      {rawEntries && <WorkbenchReference label="原值" entries={rawEntries} />}
      <Button icon="box" onClick={onMaterials} disabled={disabled}>维护物料需求</Button>
      {entity.materials.count > 0 && <details><summary>物料齐套原记录 · {entity.materials.count} 项</summary><div className="wb-table-frame" data-sticky-head><table className="tbl wb-table" style={{ minWidth: 640 }} aria-label="批次物料齐套"><caption className="wb-visually-hidden">批次物料齐套</caption><thead><tr><th scope="col">物料</th><th scope="col">需求量</th><th scope="col">到料量</th><th scope="col">单位</th><th scope="col">齐套记录</th></tr></thead><tbody>
        {entity.materials.requirements.map((row, index) => <tr key={row.row_key || index}><td>{row.business_code} · {row.label}<Issues issues={row.issues} /></td><td>{WorkbenchFormat.number(row.required_quantity, { digits: 20, trim: true })}</td><td>{WorkbenchFormat.number(row.available_quantity, { digits: 20, trim: true })}</td><td>{row.unit || '未填写'}</td><td>{B.label('ready_status', row.ready_status)}</td></tr>)}
      </tbody></table></div></details>}</section>
    <section className="batch-band batch-template"><div className="batch-section-head"><h3>从工艺模板更新工序</h3></div>
      <dl className="batch-facts-grid"><div className="batch-fact-wide"><dt>来源工艺</dt><dd>{entity.relationships.part_no} · {entity.relationships.part_name}</dd></div><div><dt>有效工序</dt><dd>{template.operation_count} 道</dd></div>
        <div className="batch-fact-full"><dt>更新条件</dt><dd>{syncReason || '工艺资料齐全，可以预检本次更新。'}</dd></div></dl>
      <Issues issues={template.diagnostics} />
      <div className="batch-template-action"><Button icon="refresh-cw" aria-label="预检工序更新" disabled={disabled} reasonDisplay="tooltip" reason={syncReason} onClick={onSync}>预检工序更新</Button>
        <span className="muted">先查看工序变化和设备、人员指定的清除情况，再确认更新。</span></div></section>
    <section className="batch-band"><h3>工序概况</h3><div className="batch-readiness"><span>工序总数：{entity.operations.length}</span>
      <span>自制：{entity.operations.filter(op => op.source === 'internal').length}</span><span>外协：{entity.operations.filter(op => op.source === 'external').length}</span>
      <span>已完工：{entity.relationships.completed_count}</span><span>待补齐：{entity.relationships.gap_count}</span></div></section>
    <section className="batch-band"><h3>批次工序</h3><div className="wb-table-frame" data-sticky-head data-sticky-actions><table className="tbl wb-table" style={{ minWidth: 1060 }} aria-label="批次工序"><caption className="wb-visually-hidden">批次工序</caption><thead><tr>
      {['工序编码', '工序', '工种', '归属', '资源补充', '执行状态', '操作'].map((name, index) => <th key={name} scope="col" className={index === 0 ? 'wb-col-key' : index === 6 ? 'wb-col-actions' : undefined} style={{ width: [160, 80, 130, 80, 330, 100, 130][index] }}>{name}</th>)}</tr></thead><tbody>
      {entity.operations.map(op => <tr key={op.business_code}><td className="wb-col-key">{op.business_code}</td><td>{op.sequence}</td><td>{op.label}</td><td>{WorkbenchTerms.operation_sources[op.source]}</td>
        <td>{op.source === 'internal' ? <><div>{op.resources.machine ? op.resources.machine.label : '设备未选'} · {op.resources.operator ? op.resources.operator.label : '人员未选'}</div><div>换型 {WorkbenchFormat.hours(op.setup_hours, ENTERED_HOURS)} / 单件 {WorkbenchFormat.hours(op.unit_hours, ENTERED_HOURS)}</div></>
          : <><div>{op.resources.supplier ? op.resources.supplier.label : '供应商未选'}</div><div>{op.external_group && op.external_group.merge_mode === 'merged' ? '整组 ' + WorkbenchFormat.number(op.external_group.total_days, ENTERED_DAYS) : '本序 ' + WorkbenchFormat.number(op.external_days, ENTERED_DAYS)} 天</div></>}<Issues issues={op.issues} /></td>
        <td>{WorkbenchTerms.execution_states[op.execution_state]}</td>
        <td className="wb-col-actions"><Button icon="square-pen" aria-label="补充资料" reasonDisplay="tooltip" onClick={() => onOperation(op.ref)} disabled={disabled} reason={operationReason}>补充资料</Button></td></tr>)}
      {!entity.operations.length && <tr><td colSpan={7}><EmptyState kind="empty" title="尚未生成工序" /></td></tr>}
    </tbody></table></div></section>
  </div>;
}

export { BatchDetail };
export default BatchDetail;
