import React from './shared/runtime/react.js';
import C from './resource-contract.js';
import { Button, ErrorBox, Issues, Status, Modal, Choice, Relation, Field, focusFirstInvalid } from './ResourceControls.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import ResourceDetailRelations from './ResourceDetailRelations.jsx';
import { useGuardedRun } from './shared/session/preview-session.js';
import { isEntityNotFound, useSubjectLifecycle } from './shared/session/subject-lifecycle.js';
import { failure } from './shared/contract/kit.js';

const icons = { material: 'box', op_type: 'wrench', machine: 'machine', operator: 'users', supplier: 'truck' };
// 工种归属与默认周期规则的选项取自全站词表，和列表、详情的显示同一套叫法。
const opCategories = Object.entries(WorkbenchTerms.op_type_categories);
const mergeModes = Object.entries(WorkbenchTerms.merge_modes);
function Feedback({ command, action, excludePaths = [], onReplay = command.replay }) {
  const phase = command.phase, intent = command.intent || {}, operation = action || intent.action;
  const bulkDelete = operation === 'confirm' && ['material_bulk', 'op_type_bulk', 'machine_bulk', 'operator_bulk', 'supplier_bulk', 'process_bulk'].includes(intent.kind);
  const batchAction = command.result && command.result.data && command.result.data.action;
  const verb = intent.kind === 'calendar' && operation === 'delete' ? '清除单独设置'
    : operation === 'delete' || bulkDelete ? '删除' : operation === 'unlink' ? '解除关联'
      : intent.kind === 'batch' && operation === 'bulk_confirm' ? ['delete', 'update', 'copy'].includes(batchAction) ? ({ delete: '删除', update: '保存', copy: '复制' })[batchAction] : '批次操作'
        : operation === 'machine_permissions' ? '设备关联保存' : operation === 'import' ? '导入' : '保存';
  return <>
    {phase === 'sending' && <p role="status">{'正在提交' + verb + '，请勿重复操作…'}</p>}
    {phase === 'done' && <p role="status">{command.result.result === 'unchanged' ? '内容没有变化，已确认。' : WorkbenchTerms.outcomes.done(verb)}</p>}
    <ErrorBox error={command.error} excludePaths={excludePaths} />
    {command.unconfirmed && !command.busy && <Button icon="refresh-cw" className="btn primary" disabled={Boolean(command.refreshing)} onClick={onReplay}>重试核对上次结果</Button>}
    <Issues issues={command.result && command.result.warnings || []} />
  </>;
}
// 人员详情投影（core/services/workbench/resource/projection.py::_operator）总带 machine_permissions 列表；新增人员时还没有实体。
function MachinePermissionFacts({ entity }) {
  if (!entity) return <div className="field full"><span className="fhint">请在人员详情中设置可操作设备。</span></div>;
  const permissions = entity.relationships.machine_permissions;
  return <div className="field full"><label>可操作设备</label>
    {permissions.length ? <div className="chipline">{permissions.map(item => <span className="chip" key={item.machine_ref} style={{ whiteSpace: 'normal' }}>
      {item.business_code} · {item.label}{item.is_primary === 'yes' ? '（主操）' : ''}</span>)}</div> : <span className="fhint">尚未设置可操作设备。</span>}
    <span className="fhint">在人员详情中点「编辑可操作设备」维护设备关联。</span></div>;
}
function Remark({ kind, entity }) {
  return C.own(entity.fields, 'remark') ? <dl className="wb-resource-remark"><dt>{C.fieldLabels(kind, entity.fields.category).remark}</dt>
    <dd>{C.fieldValue(kind, 'remark', entity.fields.remark)}</dd></dl> : null;
}
function CurrentFields({ kind, entity, includeRemark = true }) {
  const labels = C.fieldLabels(kind, entity.fields.category);
  const stock = kind === 'material' && C.own(entity.fields, 'stock_qty');
  const keys = Object.keys(labels).filter(key => C.own(entity.fields, key) && key !== 'remark' && !(stock && key === 'unit'));
  return <>{keys.length > 0 && <dl className="wb-resource-facts">{keys.map(key => <div className="wb-resource-fact" key={key} data-field={key}><dt>{labels[key]}</dt>
    <dd>{stock && key === 'stock_qty' ? <span className="wb-resource-stock"><strong>{entity.fields.stock_qty == null ? '未知' : String(entity.fields.stock_qty)}</strong>
      <span>{entity.fields.unit || '单位未填写'}</span></span> : C.fieldValue(kind, key, entity.fields[key])}</dd></div>)}</dl>}
    {includeRemark && <Remark kind={kind} entity={entity} />}</>;
}
function StockFacts({ entity }) {
  return <><div className="field full"><label>物料</label><span style={{ overflowWrap: 'anywhere' }}>{entity.business_code} · {entity.label}</span></div>
    <div className="field full"><label>当前库存</label><span className="wb-resource-stock"><strong>{entity.fields.stock_qty == null ? '未知' : String(entity.fields.stock_qty)}</strong>
      <span>{entity.fields.unit || '单位未填写'}</span></span></div></>;
}
// basis：宿主给的写入依据持有者——新增用列表读取的持有者，既有记录用详情读取的持有者；readLatest(signal) 读回同一来源的最新资料。
// 基础资料表单刷新成功即接纳：持有者现值换成新读取时，编辑表单按三方合并换基线，新增表单直接换用新的新增依据，不设采用按钮。
// openCatalog：宿主打开设备组、班次维护的入口；只有带维护入口的关系字段（设备组、班次）会用到。
function ResourceForms({ openCatalog, kind, category, action, basis, readLatest, command,
  onClose, refreshState, onRefresh, stockOnly = false }) {
  const creating = action === 'create';
  // opened 是开窗时的资料，base 是表单当前所依据的那次读取。
  const [opened] = React.useState(() => basis.current);
  const [base, setBase] = React.useState(opened);
  const entity = creating ? null : base.data;
  const writeContext = creating ? base.data.create_context : entity.write_context;
  const lifecycle = useSubjectLifecycle(creating ? null : entity.ref);
  const [baseline, setBaseline] = React.useState(() => C.draft(kind, entity, category));
  const [draft, setDraft] = React.useState(baseline);
  const form = React.useRef(null);
  const [error, setError] = React.useState(null), [catalogBusy, setCatalogBusy] = React.useState(false);
  const [contextError, setContextError] = React.useState(null);
  const [deleteChecked, setDeleteChecked] = React.useState(false);
  const guardId = 'resource-form-' + React.useId();
  const reread = useGuardedRun({ intent: command, guardOwner: guardId, getSubject: () => entity && entity.ref });
  const contextBusy = reread.loading;
  // 持有者现值换成新读取就接纳；新增保存后父列表重读期间现值暂空，表单继续用原依据显示回执。
  React.useLayoutEffect(() => {
    const latest = basis.current;
    if (latest === null || latest === base) return;
    if (!creating) {
      const merged = C.rebaseDraft(kind, draft, baseline, latest.data, category);
      setBaseline(merged.baseline);
      setDraft(merged.draft);
      setError(merged.notice ? failure(merged.notice) : null);
    } else setError(null);
    setDeleteChecked(false);
    setBase(latest);
  }, [basis.current]);
  const formId = React.useId();
  const opCategory = draft.fields.category;
  const adjustingStock = stockOnly && kind === 'material' && action === 'update';
  const done = command.phase === 'done', disabled = command.busy || done || catalogBusy || contextBusy, editLocked = disabled || Boolean(command.unconfirmed) || lifecycle.inactive;
  // 成功读到的列表和详情必带写入上下文和写票；能否发起新保存只看持有者：最近一次刷新失败、或这张票已被明确判过期都要先刷新。
  const reason = lifecycle.retired ? '当前资料已删除或不存在，请关闭窗口。'
    : (contextBusy || basis.loadFailed) ? '最新资料尚未刷新成功，请再次刷新或取消关闭。'
      : !basis.usable(writeContext.write_token) ? '当前资料已变化，请先点「刷新最新资料」核对后再保存。'
        : action === 'delete' ? C.blocked(writeContext, kind, 'delete') : '';
  // Deleting basic data takes the checkbox confirmation used for backup deletion; the unchecked state is the button's own reason, not a bare sentence.
  const confirmReason = action === 'delete' && !deleteChecked ? '请先勾选已核对要删除的资料及其关联关系。' : '';
  const currentError = error || command.error;
  const draftDirty = action !== 'delete' ? !C.sameDraft(kind, draft, baseline) : deleteChecked;
  const guardOwner = WorkbenchGuards.useDirtyGuard({ owner: guardId, dirty: lifecycle.guardDirty(draftDirty, { done, busy: command.busy || catalogBusy || contextBusy, unconfirmed: command.unconfirmed }),
    message: '基础资料里有尚未保存的填写内容或待核对提交。' });
  React.useEffect(() => { if (action === 'delete' && command.revoked) setDeleteChecked(false); }, [action, command.revoked]);
  React.useEffect(() => { if (currentError) focusFirstInvalid(form.current); }, [currentError]);
  const fieldPaths = action === 'delete' ? [] : adjustingStock ? ['fields.stock_qty'] : ['business_code', 'label',
    ...(kind === 'material' ? ['fields.spec', 'fields.unit', 'fields.stock_qty', 'fields.remark'] : []),
    ...(kind === 'op_type' ? ['fields.remark', 'fields.category',
      ...(['external', 'both'].includes(opCategory) ? ['fields.default_merge_mode'] : [])] : []),
    ...(kind === 'supplier' ? ['fields.default_days'] : []), ...(C.statuses[kind] ? ['fields.status'] : []),
    ...C.relations[kind].flatMap(field => [field.key, 'relationships.' + field.key])];
  async function close(detail) {
    if (command.busy || catalogBusy || contextBusy) return;
    if (!(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) && !await WorkbenchGuards.confirmLeave({ owner: guardOwner })) return;
    if (command.unconfirmed) command.abandon();
    onClose();
  }
  // 读回最新资料并发布给宿主的持有者；有待核对提交时先确认离开，读取成功才放弃它。
  function readContext() {
    return reread.run(signal => { setContextError(null); return readLatest(signal); }, {
      onCommit: read => { command.reset(); basis.publish(read); },
      onError: problem => {
        if (!creating && isEntityNotFound(problem)) lifecycle.retire(); else basis.fail();
        setContextError(problem);
      }
    });
  }
  async function reloadContext() {
    if (command.busy || catalogBusy || contextBusy || lifecycle.retired) return;
    await readContext();
  }
  function change(section, key, value) {
    setDraft(current => {
      if (!section) return { ...current, [key]: value };
      const nextSection = { ...current[section], [key]: value };
      // 工种切换为自制时清理外协默认周期规则，防止隐藏字段残留旧值。
      if (section === 'fields' && kind === 'op_type' && key === 'category' && value === 'internal') {
        nextSection.default_merge_mode = '';
      }
      const next = { ...current, [section]: nextSection };
      if (section === 'relationships' && kind === 'operator' && key === 'skill_refs') {
        next.skillsDeclared = current.skillsDeclared || value.length > 0;
      }
      return next;
    });
    setError(null);
    command.clearRejection();
  }
  async function submit(event) {
    event.preventDefault();
    if (command.unconfirmed && !disabled) {
      setError(null); await command.replay(); return;
    }
    if (disabled || reason || confirmReason) return;
    try {
      const invalidNumbers = Array.from(event.currentTarget.elements).filter(element => element.type === 'number' && element.validity.badInput);
      if (invalidNumbers.length) throw failure('请核对标红的数字。', { fields: invalidNumbers.map(element => ({ path: 'fields.' + element.name, message: '请输入有效数字。' })) });
      const inputDraft = adjustingStock ? C.draft(kind, entity, category) : draft;
      if (adjustingStock) inputDraft.fields.stock_qty = draft.fields.stock_qty;
      const input = action === 'delete' ? {} : C.input(kind, inputDraft, entity, category);
      setError(null); await command.submit(kind, action, entity ? entity.ref : null, writeContext, input, category);
    } catch (failure) { setError(failure); }
  }
  function catalog(field, applyCatalogChanges) {
    setCatalogBusy(true); setError(null);
    // 设备组、班次改过后本记录的写入依据可能随之变化，重读一次。
    const completed = (_receipt, changes) => {
      setCatalogBusy(false);
      applyCatalogChanges(changes);
      readContext();
    };
    try {
      openCatalog(field.kind, { onCommitted: completed, onClosed: () => setCatalogBusy(false) });
    } catch (problem) {
      setCatalogBusy(false);
      setError(problem);
    }
  }
  const text = (key, label, options = {}) => <Field key={key} label={label} path={options.top ? key : 'fields.' + key} error={currentError} required={options.required} full={options.full} hint={options.hint}>
    {options.multiline ? <textarea name={key} value={draft.fields[key]} disabled={editLocked || options.disabled} onChange={event => change('fields', key, event.target.value)} /> :
      <input name={key} value={options.top ? draft[key] : draft.fields[key]} disabled={editLocked || options.disabled} readOnly={options.readOnly}
        type={options.number ? 'number' : 'text'} step={options.number ? 'any' : undefined} min={options.number ? 0 : undefined}
        style={options.number ? { textAlign: 'right', fontVariantNumeric: 'tabular-nums' } : undefined}
        onChange={event => change(options.top ? null : 'fields', key, event.target.value)} />}</Field>;
  const materialRefCount = kind === 'material' && action === 'update' ? entity.relationships.batch_requirement_count : 0;
  const unitLocked = materialRefCount > 0;
  const unitHint = unitLocked
    ? '已被 ' + materialRefCount + ' 条批次物料需求引用，不能修改或清空计量单位。'
    : '已被批次物料需求引用的物料不可修改或清空计量单位。';
  // 开窗后刷新成功、表单已接纳新资料时，提示一次并列出当前已保存的资料；刷新进行中或最近一次失败时不提示。
  const refreshed = base !== opened && !contextBusy && !basis.loadFailed ? base : null;
  const stateField = () => <Field label="状态" path="fields.status" error={currentError} required><select name="status" value={draft.fields.status} disabled={editLocked} onChange={event => change('fields', 'status', event.target.value)}>
    <option value="" disabled>请选择状态</option>{C.statuses[kind].map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></Field>;
  return <Modal title={adjustingStock ? '调整库存' : (action === 'create' ? '新增' : action === 'delete' ? '删除' : '编辑') + C.resourceName(kind, opCategory)} icon={action === 'delete' ? 'trash-2' : icons[kind]} onClose={close} guardOwner={guardOwner} locked={command.busy || catalogBusy || contextBusy} suspended={catalogBusy}
    footer={<><Button onClick={close} reason={command.busy ? '正在提交，请稍候。' : contextBusy ? '正在读取最新资料。' : ''} disabled={catalogBusy}>{done || lifecycle.inactive ? '关闭' : '取消'}</Button>
      {!done && <Button form={formId} type="submit" icon={action === 'delete' ? 'trash-2' : 'check'} className={action === 'delete' ? 'btn danger' : 'btn primary'} reason={command.unconfirmed ? '' : reason || confirmReason} busy={disabled} disabled={!command.unconfirmed && lifecycle.inactive}>
        {action === 'delete' ? '确认删除' : '保存'}</Button>}</>}>
    <form id={formId} ref={form} className="modal-b form scroll" onSubmit={submit} noValidate>
      {action === 'delete' ? <><p>确认删除 <b>{entity.business_code} · {entity.label}</b>？系统会再次核对关联关系和删除条件。</p>
        <label className="rm-check"><input type="checkbox" checked={deleteChecked} disabled={editLocked} onChange={event => setDeleteChecked(event.target.checked)} />我已核对要删除的资料及其关联关系</label></> : adjustingStock ? <div className="fgrid" style={{ marginBottom: 12 }}>
        <StockFacts entity={entity} />{text('stock_qty', '调整后库存' + (entity.fields.unit ? '（' + entity.fields.unit + '）' : '（单位未填写）'), { number: true, full: true })}
      </div> : <div className="fgrid">
        {text('business_code', C.codeLabel(kind), { top: true, required: action === 'create', readOnly: action !== 'create' })}
        {text('label', C.nameLabel(kind), { top: true, required: true })}
        {kind === 'material' && <>{text('spec', '规格')}{text('unit', '单位', { disabled: unitLocked, hint: unitHint })}{text('stock_qty', '库存数量', { number: true })}</>}
        {kind === 'op_type' && <>
          {<Field label="适用归属" path="fields.category" error={currentError} required><select name="category" value={opCategory} disabled={editLocked} onChange={event => change('fields', 'category', event.target.value)}>
            <option value="" disabled>请选择归属</option>{opCategories.map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></Field>}
          {['external', 'both'].includes(opCategory) && <Field label="默认周期规则" path="fields.default_merge_mode" error={currentError} hint="用于新增外协段的默认选择；已有外协段的周期规则保持不变。"><select name="default_merge_mode" value={draft.fields.default_merge_mode} disabled={editLocked} onChange={event => change('fields', 'default_merge_mode', event.target.value)}>
            <option value="">未填写</option>{mergeModes.map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></Field>}</>}
        {C.relations[kind].map(field => <Choice key={field.key} field={field} value={draft.relationships[field.key]} original={entity}
          disabled={editLocked} error={currentError} onChange={value => change('relationships', field.key, value)} onCatalog={catalog} catalogBusy={catalogBusy} />)}
        {kind === 'supplier' && text('default_days', '默认周期（天）', { number: true, required: true })}
        {C.statuses[kind] && stateField()}
        {(kind === 'material' || kind === 'op_type') && text('remark', kind === 'op_type' && opCategory === 'internal' ? '产能备注' : '备注', { full: true, multiline: true })}
        {kind === 'operator' && <MachinePermissionFacts entity={entity} />}
      </div>}
      {entity && <Issues issues={entity.issues} />}
      <ErrorBox error={error} excludePaths={fieldPaths} /><Feedback command={command} action={action} excludePaths={error ? [] : fieldPaths} /><ErrorBox error={contextError} />
      {!done && !command.busy && <Button icon="refresh-cw" busy={contextBusy} disabled={catalogBusy || lifecycle.retired} onClick={reloadContext}>{WorkbenchTerms.refresh_latest}</Button>}
      {refreshed && !done && !lifecycle.retired && <div className="wb-resource-review" role="status">
        <p>最新资料已刷新。已修改的内容保留，未修改的项已更新；下方显示当前已保存的资料。</p>
        {creating ? <p>当前资料总数：{refreshed.data.page.total}</p> : <><div className="wb-resource-review-identity"><strong>{refreshed.data.business_code} · {refreshed.data.label}</strong>{kind !== 'op_type' && <Status kind={kind} entity={refreshed.data} />}</div>
          <CurrentFields kind={kind} entity={refreshed.data} />
          {C.relations[kind].map(field => <p key={field.key}>{field.label}：<Relation entity={refreshed.data} field={field.key} /></p>)}</>}
        </div>}
      {done && <><p role="status">{refreshState.loading ? '正在刷新列表和详情…' : refreshState.done ? '已刷新到最新数据。' : '最新数据还没确认。请点「刷新保存结果」。'}</p><ErrorBox error={refreshState.error} />
        {refreshState.detail && <Issues issues={refreshState.detail.data.issues} />}
        {refreshState.error && <Button icon="refresh-cw" onClick={onRefresh}>刷新保存结果</Button>}</>}
    </form></Modal>;
}
function Detail({ kind, result, onClose, onEdit, onDelete, onAdjustStock, onMachinePermissions, onOperatorCalendar, onDowntimes, onRelated, onBack, busy, error, onRetry }) {
  const entity = result && result.data;
  return <Modal title={C.resourceName(kind, entity && entity.fields.category) + '详情'} icon={icons[kind]} onClose={onClose} footer={<>{onBack && <Button icon="chevron-left" onClick={onBack}>返回上一条详情</Button>}<Button onClick={onClose}>关闭</Button>
    {entity && <><Button icon="trash-2" className="btn danger" reason={C.blocked(entity.write_context, kind, 'delete')} onClick={onDelete}>删除</Button>
      {kind === 'material' && <Button icon="square-pen" onClick={onAdjustStock}>调整库存</Button>}
      <Button icon="square-pen" className="btn primary" onClick={onEdit}>编辑</Button></>}</>}>
    <div className="modal-b scroll wb-resource-detail">{busy && <p role="status">正在读取详情…</p>}<ErrorBox error={error} />{error && <Button onClick={onRetry}>刷新</Button>}
      {entity && <><div className="wb-resource-identity"><div><div className="wb-resource-code">{entity.business_code}</div><h3>{entity.label}</h3></div>{kind !== 'op_type' && <Status kind={kind} entity={entity} />}</div>
        <CurrentFields kind={kind} entity={entity} includeRemark={false} />{(kind === 'op_type' || C.relations[kind].length > 0) && <div className="wb-resource-links fgrid">
          {kind === 'op_type' && <div className="field"><label>排产方式</label><span>{entity.fields.category === 'internal' ? '工时（换型＋单件）' : entity.fields.category === 'external' ? '周期（天）' : '按每道工序选择自制工时或外协周期'}</span></div>}
          {C.relations[kind].map(field => <div className="field" key={field.key}><label>{field.label}</label><Relation entity={entity} field={field.key}
            onOpen={!field.catalog && onRelated ? ref => onRelated(field.kind, ref, field.category) : undefined} /></div>)}
          {kind === 'operator' && <MachinePermissionFacts entity={entity} />}</div>}<Remark kind={kind} entity={entity} /><Issues issues={entity.issues} />
        {kind === 'operator' && <Button icon="machine" onClick={onMachinePermissions}>编辑可操作设备</Button>}
        {kind === 'operator' && <Button icon="calendar-days" onClick={onOperatorCalendar}>编辑{WorkbenchTerms.personal_calendar}</Button>}
        {kind === 'machine' && <Button icon="wrench" disabled={busy} onClick={onDowntimes}>维护停机计划</Button>}
        {kind === 'op_type' && <ResourceDetailRelations key={entity.ref + ':' + result.meta.snapshot_ref} entity={entity} onOpen={onRelated} />}
        <Issues issues={result.warnings} /><p className="wb-resource-read-time">{WorkbenchTerms.data_as_of(WorkbenchFormat.dateTime(result.meta.as_of))}</p></>}</div></Modal>;
}
ResourceForms.Detail = Detail;
ResourceForms.Feedback = Feedback;

export { ResourceForms, Detail, Feedback };
export default ResourceForms;
