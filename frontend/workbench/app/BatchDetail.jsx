import React from './shared/runtime/react.js';
import B from './BatchContract.js';
import { Button, ErrorBox, Issues, EmptyState } from './ResourceControls.jsx';
import { rawDateEntries } from './BatchControls.jsx';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';

// 外协天数保持原精度；浏览态自制工时统一走 WorkbenchFormat.hoursWithTitle。
const ENTERED_DAYS = { exact: true };
const OPERATION_COLUMNS = [
  { key: 'business_code', label: '工序编码', width: 158, className: 'wb-col-key' },
  { key: 'sequence', label: '工序', width: 72 },
  { key: 'op_type', label: '工种', width: 124 },
  { key: 'source', label: '归属', width: 78 },
  { key: 'resources', label: '资源补充', width: 330 },
  { key: 'execution_state', label: '执行状态', width: 98 },
  { key: 'actions', label: '操作', width: 130, className: 'wb-col-actions' },
];
const OPERATION_TABLE_WIDTH = OPERATION_COLUMNS.reduce((sum, col) => sum + col.width, 0);
function operationResourceCell(op) {
  if (op.source !== 'internal') {
    const days =
      op.external_group && op.external_group.merge_mode === 'merged'
        ? '整组 ' + WorkbenchFormat.number(op.external_group.total_days, ENTERED_DAYS)
        : '本序 ' + WorkbenchFormat.number(op.external_days, ENTERED_DAYS);
    return (
      <>
        <div>{op.resources.supplier ? op.resources.supplier.label : '供应商未选'}</div>
        <div>{days} 天</div>
      </>
    );
  }
  const setup = WorkbenchFormat.hoursWithTitle(op.setup_hours),
    unit = WorkbenchFormat.hoursWithTitle(op.unit_hours);
  return (
    <>
      <div>
        {op.resources.machine ? op.resources.machine.label : '设备未选'} ·{' '}
        {op.resources.operator ? op.resources.operator.label : '人员未选'}
      </div>
      <div title={'精确原值：换型 ' + setup.title + ' / 单件 ' + unit.title}>
        换型 {setup.text} / 单件 {unit.text}
      </div>
    </>
  );
}
// 拆批关系：本批层级、原批（可点开）与本批拆出的卡（可点开，数量是拆出时的件数）。
function lineageView(lineage, onOpenBatch, disabled) {
  const link = (row) => (
    <Button key={row.ref} className="linkbtn" disabled={disabled} onClick={() => onOpenBatch(row.ref)}>
      {row.business_code}
    </Button>
  );
  return (
    <>
      {WorkbenchTerms.split_tiers[lineage.tier]}
      {lineage.parent !== null && <> · 原批 {link(lineage.parent)}</>}
      {lineage.children.length > 0 ? (
        <>
          {' '}
          · 拆出：
          {lineage.children.map((row, index) => (
            <span key={row.ref}>
              {index > 0 && '、'}
              {link(row)}（拆出时 {WorkbenchFormat.number(row.quantity, { digits: 0 })} 件）
            </span>
          ))}
        </>
      ) : (
        lineage.parent === null && ' · 没有拆批'
      )}
    </>
  );
}
// read 是宿主按 batchRef 的详情查询（读取中、失败与重读出口），result 是宿主写入依据的现值（弹窗刷新成功后就是弹窗发布的那份）。
// 各按钮能不能点、为什么不能点都按详情发布的能力与阻断原因（B.reason），页面不按计数或计划状态自己重判。
// onSchedule：只排这一个批次去排产，返回时回到这个批次、原列表筛选和本页来处。
function BatchDetail({
  read,
  result,
  onBack,
  onEdit,
  onDelete,
  onPin,
  onWithdraw,
  onSplit,
  onUnsplit,
  onOperation,
  onSync,
  onMaterials,
  onOpenBatch,
  onSchedule,
  disabled,
}) {
  if (result === null)
    return (
      <section className="batch-band">
        <Button icon="arrow-left" onClick={onBack} disabled={disabled}>
          返回列表
        </Button>
        {read.loading && <p role="status">正在读取批次详情…</p>}
        <ErrorBox error={read.error} />
        {read.error && (
          <Button icon="refresh-cw" onClick={read.reload}>
            刷新详情
          </Button>
        )}
      </section>
    );
  const entity = result.data;
  const reason = (action) => B.reason(entity.write_context, action);
  const template = entity.template;
  const deleteReason = reason('delete');
  // 结构门（外协登记、现场报工、在当前正式计划里，先成立的那一条）按同一条原因关闭删除、逐道改工序与更新工序，提示直接显示这条结论。
  const operationReason = reason('operation_update');
  // 「更新条件」与「预检工序更新」的禁用原因都是后端发布的 sync_confirm 阻断结论，没有阻断才说可以预检。
  const syncReason = reason('sync_confirm');
  const dueRaw = entity.fields.due_date,
    readyRaw = entity.fields.ready_date;
  const rawEntries = rawDateEntries(entity.fields);
  return (
    <div data-batch-detail={entity.ref}>
      <section className="batch-band batch-summary">
        <div className="batch-section-head">
          <h2>批次详情 · {entity.business_code}</h2>
          <div className="batch-section-actions">
            <Button icon="arrow-left" onClick={onBack} disabled={disabled}>
              返回列表
            </Button>
            <Button icon="arrow-right" onClick={onSchedule} disabled={disabled}>
              去排产
            </Button>
            {onPin && (
              <Button
                icon="lock"
                data-batch-pin-action={entity.ref}
                disabled={disabled}
                reasonDisplay="tooltip"
                reason={entity.pin_action.reason}
                onClick={() => onPin(entity)}
              >
                {entity.pinned ? '解除钉死' : '钉死'}
              </Button>
            )}
            <Button
              icon="minus"
              disabled={disabled}
              reasonDisplay="tooltip"
              reason={reason('withdraw')}
              onClick={onWithdraw}
            >
              从当前计划撤出
            </Button>
            <Button
              icon="copy"
              disabled={disabled}
              reasonDisplay="tooltip"
              reason={reason('split_confirm')}
              onClick={onSplit}
            >
              拆批
            </Button>
            <Button
              icon="rotate-ccw"
              disabled={disabled}
              reasonDisplay="tooltip"
              reason={reason('unsplit_confirm')}
              onClick={onUnsplit}
            >
              撤销拆批
            </Button>
            <Button
              icon="trash-2"
              className="btn danger"
              aria-label="删除批次"
              disabled={disabled}
              reasonDisplay="tooltip"
              reason={deleteReason}
              onClick={() => onDelete(entity)}
            >
              删除批次
            </Button>
          </div>
        </div>
        <dl className="batch-facts-grid">
          <div className="batch-fact-wide" data-fact-row-start>
            <dt>图号 / 零件</dt>
            <dd>
              {entity.relationships.part_no} · {entity.label}
            </dd>
          </div>
          <div>
            <dt>计划号</dt>
            <dd>{B.label('plan_code', entity.plan_code)}</dd>
          </div>
          <div>
            <dt>数量</dt>
            <dd>{WorkbenchFormat.number(entity.fields.quantity, { digits: 0 })}</dd>
          </div>
          <div>
            <dt>批次状态</dt>
            <dd>{B.label('status', entity.status)}</dd>
          </div>
          <div data-fact-row-start>
            <dt>工序进度</dt>
            <dd>
              已完成 {entity.relationships.completed_count} / {entity.operations.length} 道
            </dd>
          </div>
          <div className="batch-fact-wide">
            <dt>当前计划</dt>
            <dd>
              {B.membership(entity.plan_membership)}
              {entity.pinned && (
                <span className="pill warn" data-batch-pinned={entity.ref}>
                  已钉死
                </span>
              )}
            </dd>
          </div>
          <div className="batch-fact-full">
            <dt>拆批关系</dt>
            <dd>{lineageView(entity.split_lineage, onOpenBatch, disabled)}</dd>
          </div>
        </dl>
        {operationReason ? (
          <div className="batch-restriction" role="status">
            <p>{operationReason}</p>
            <details>
              <summary>查看关联情况</summary>
              <p>
                {B.membership(entity.plan_membership)} · 报工记录 {entity.relationships.execution_reference_count} 条 ·
                外协登记 {entity.relationships.outsourcing_reference_count} 条 · 批次状态{' '}
                {B.label('status', entity.status)}
              </p>
            </details>
          </div>
        ) : (
          deleteReason && (
            <p className="batch-restriction" role="status">
              {deleteReason}
            </p>
          )
        )}
        <Issues issues={entity.issues} />
      </section>
      <section className="batch-band batch-basics">
        <div className="batch-section-head">
          <h3>批次基础信息</h3>
          <div className="batch-section-actions">
            <Button icon="square-pen" onClick={onEdit} disabled={disabled}>
              编辑基础信息
            </Button>
            <Button icon="box" onClick={onMaterials} disabled={disabled}>
              维护物料需求
            </Button>
          </div>
        </div>
        <dl className="batch-facts-grid">
          <div>
            <dt>交期</dt>
            <dd>{WorkbenchTerms.due_date(dueRaw)}</dd>
          </div>
          <div>
            <dt>优先级</dt>
            <dd>{B.label('priority', entity.fields.priority)}</dd>
          </div>
          <div>
            <dt>齐套状态</dt>
            <dd>{B.readyLabel(entity.display_ready_status)}</dd>
          </div>
          <div>
            <dt>齐套日期</dt>
            <dd>{WorkbenchTerms.ready_date(readyRaw)}</dd>
          </div>
          <div className="batch-fact-full">
            <dt>备注</dt>
            <dd>{B.label('', entity.fields.remark)}</dd>
          </div>
        </dl>
        {rawEntries && <WorkbenchReference label="原值" entries={rawEntries} />}
        {entity.materials.count > 0 && (
          <details>
            <summary>物料齐套原记录 · {entity.materials.count} 项</summary>
            <div className="wb-table-frame" data-sticky-head>
              <table className="tbl wb-table" style={{ minWidth: 420 }} aria-label="批次物料齐套">
                <caption className="wb-visually-hidden">批次物料齐套</caption>
                <thead>
                  <tr>
                    <th scope="col">物料</th>
                    <th scope="col">需求量</th>
                    <th scope="col">到料量</th>
                    <th scope="col">单位</th>
                    <th scope="col">齐套记录</th>
                  </tr>
                </thead>
                <tbody>
                  {entity.materials.requirements.map((row, index) => (
                    <tr key={row.row_key || index}>
                      <td>
                        {row.business_code} · {row.label}
                        <Issues issues={row.issues} />
                      </td>
                      <td>{B.amount(row.required_quantity)}</td>
                      <td>{B.amount(row.available_quantity)}</td>
                      <td>{row.unit || '未填写'}</td>
                      <td>{B.label('ready_status', row.ready_status)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </details>
        )}
      </section>
      <section className="batch-band batch-template">
        <div className="batch-section-head">
          <h3>从工艺模板更新工序</h3>
          <Button
            icon="refresh-cw"
            aria-label="预检工序更新"
            disabled={disabled}
            reasonDisplay="tooltip"
            reason={syncReason}
            onClick={onSync}
          >
            预检工序更新
          </Button>
        </div>
        <dl className="batch-facts-grid">
          <div className="batch-fact-wide">
            <dt>来源工艺</dt>
            <dd>
              {entity.relationships.part_no} · {entity.relationships.part_name}
            </dd>
          </div>
          <div>
            <dt>有效工序</dt>
            <dd>{template.operation_count} 道</dd>
          </div>
          <div className="batch-fact-full">
            <dt>更新条件</dt>
            <dd>{syncReason || '工艺资料齐全，可以预检本次更新。'}</dd>
          </div>
        </dl>
        <Issues issues={template.diagnostics} />
        <div className="batch-template-action">
          <span className="muted">先查看工序变化和设备、人员指定的清除情况，再确认更新。</span>
        </div>
      </section>
      <section className="batch-band batch-operations">
        <div className="batch-totals">
          <h3>批次工序</h3>
          <div className="batch-readiness" role="group" aria-label="工序概况">
            <span>工序总数：{entity.operations.length}</span>
            <span>自制：{entity.operations.filter((op) => op.source === 'internal').length}</span>
            <span>外协：{entity.operations.filter((op) => op.source === 'external').length}</span>
            <span>已完工：{entity.relationships.completed_count}</span>
            <span>待补齐：{entity.relationships.gap_count}</span>
          </div>
        </div>
        <div className="wb-table-frame" data-sticky-head data-sticky-actions>
          <table className="tbl wb-table" style={{ minWidth: OPERATION_TABLE_WIDTH }} aria-label="批次工序">
            <caption className="wb-visually-hidden">批次工序</caption>
            <thead>
              <tr>
                {OPERATION_COLUMNS.map((col) => (
                  <th
                    key={col.key}
                    data-column={col.key}
                    scope="col"
                    className={col.className}
                    style={{ width: col.width }}
                  >
                    {col.label}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {entity.operations.map((op) => (
                <tr key={op.business_code}>
                  <td data-column="business_code" className="wb-col-key">
                    {op.business_code}
                  </td>
                  <td data-column="sequence">{op.sequence}</td>
                  <td data-column="op_type">{op.label}</td>
                  <td data-column="source">{WorkbenchTerms.operation_sources[op.source]}</td>
                  <td data-column="resources">
                    {operationResourceCell(op)}
                    <Issues issues={op.issues} />
                  </td>
                  <td data-column="execution_state">{WorkbenchTerms.execution_states[op.execution_state]}</td>
                  <td data-column="actions" className="wb-col-actions">
                    <Button
                      icon="square-pen"
                      aria-label="补充资料"
                      reasonDisplay="tooltip"
                      onClick={() => onOperation(op.ref)}
                      disabled={disabled}
                      reason={operationReason}
                    >
                      补充资料
                    </Button>
                  </td>
                </tr>
              ))}
              {!entity.operations.length && (
                <tr>
                  <td colSpan={OPERATION_COLUMNS.length}>
                    <EmptyState kind="empty" title="尚未生成工序" />
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
}

export { BatchDetail };
export default BatchDetail;
