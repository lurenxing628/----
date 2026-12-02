import React, { createPortal } from './shared/runtime/react.js';
import C from './resource-contract.js';
import P from './ProcessContract.js';
import APSProcessAPI from './ProcessAPI.js';
import APSResourceAPI from './resource-api.js';
import { useQuery } from './shared/session/query.js';
import { rejectSent } from './shared/session/command-session.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import E from './ProcessStageEditor.jsx';
import { Button, FieldCell, Modal, ErrorBox, Issues, Icon } from './ResourceControls.jsx';
import { Pager as ResourceTablePager } from './ResourceTables.jsx';
import ProcessOpTypeCreate from './ProcessOpTypeCreate.jsx';
import { failure, reconcileNotice } from './shared/contract/kit.js';

function buildFromActive(activeRows) {
  return Object.fromEntries(activeRows.map(row => [row.ref, { ref: row.ref, source: row.source, op_type_ref: row.op_type_ref,
    op_type_label: row.op_type_label, supplier_ref: row.supplier_ref, supplier_label: row.supplier_label }]));
}
function build(entity) {
  return buildFromActive(E.active(entity));
}
const sameOperationSource = (a, b) => a.source === b.source
  && a.op_type_ref === b.op_type_ref
  && a.supplier_ref === b.supplier_ref;
function sameSourceDraft(a, b) {
  const aKeys = Object.keys(a), bKeys = Object.keys(b);
  if (aKeys.length !== bKeys.length) return false;
  return aKeys.every(ref => C.own(b, ref) && sameOperationSource(a[ref], b[ref]));
}
function reconcile(draft, _before, after, original) {
  const activeAfter = E.active(after), freshMap = buildFromActive(activeAfter), next = { ...freshMap }, conflicts = [];
  activeAfter.forEach(row => {
    const current = draft[row.ref], previous = original[row.ref], fresh = freshMap[row.ref];
    if (!current || !previous) return;
    const localChanged = !sameOperationSource(current, previous);
    const remoteChanged = !sameOperationSource(fresh, previous);
    if (localChanged && !remoteChanged) {
      next[row.ref] = {
        ...fresh,
        source: current.source,
        op_type_ref: current.op_type_ref,
        op_type_label: current.op_type_label,
        supplier_ref: current.supplier_ref,
        supplier_label: current.supplier_label
      };
    } else if (localChanged && remoteChanged && !sameOperationSource(current, fresh)) {
      conflicts.push('工序 ' + row.sequence + ' 归属、工种与供应商');
    }
  });
  after.external_groups.forEach(group => {
    if (group.merge_mode !== 'merged') return;
    const members = activeAfter.filter(row => row.external_group_ref === group.ref && next[row.ref].source === 'external');
    if (members.length < 2) return;
    const suppliers = new Set(members.map(row => next[row.ref].supplier_ref));
    if (suppliers.size > 1) {
      members.forEach(row => {
        next[row.ref] = freshMap[row.ref];
      });
      conflicts.push('外协段 ' + group.start_sequence + ' 至 ' + group.end_sequence + ' 供应商与工种');
    }
  });
  return { draft: next, baseline: freshMap, notice: reconcileNotice({ conflicts }) };
}
function mergedGroupOf(row, groups) {
  const group = groups.get(row.external_group_ref);
  return group && group.merge_mode === 'merged' ? group : null;
}
function supplierMembers(entity, draft, row, groups) {
  const group = mergedGroupOf(row, groups);
  return group && draft[row.ref].source === 'external' ? E.active(entity).filter(item => item.external_group_ref === group.ref && draft[item.ref].source === 'external') : [row];
}
function prepareSupplierTarget(target) {
  if (target.kind !== 'supplier') return null;
  const members = target.members;
  const missing = members.filter(item => !item.op_type_ref);
  return {
    members,
    missingReason: missing.length ? '请先为工序 ' + missing.map(item => item.sequence).join('、') + ' 选择外协工种。' : ''
  };
}
function supplierReason(row, targetCheck) {
  if (row.status !== 'active') return '供应商未启用，不能选择。';
  if (targetCheck.missingReason) return targetCheck.missingReason;
  // 供应商实体恒带 op_type_refs / op_types 数组（core/services/workbench/resource/projection.py _supplier）。
  const refs = new Set(row.relationships.op_type_refs);
  const unsupported = targetCheck.members.filter(item => !refs.has(item.op_type_ref));
  return unsupported.length ? '不能承接：' + unsupported.map(item => '工序 ' + item.sequence + ' ' + item.op_type_label).join('、') + '。' : '';
}
// 归属页负责的工序项；后端的供应商拒绝报 operations.<工序编号>.supplier_ref，本地缺项按第一项缺的报。
const rowKeys = ['source', 'op_type_ref', 'supplier_ref'];
const missing = row => !['internal', 'external'].includes(row.source) ? 'source' : !row.op_type_ref ? 'op_type_ref'
  : row.source === 'external' && !row.supplier_ref ? 'supplier_ref' : null;
function input(entity, draft) {
  const operations = E.active(entity).map(row => {
    const current = draft[row.ref], key = missing(current);
    if (key) throw failure('工序 ' + row.sequence + ' 请补齐归属、工种和外协供应商。',
      { fields: [{ path: 'operations.' + row.ref + '.' + key, message: '工序 ' + row.sequence + ' 资料未填完整。' }] });
    return { ref: row.ref, source: current.source, op_type_ref: current.op_type_ref, supplier_ref: current.source === 'internal' ? null : current.supplier_ref, confirmed: true };
  });
  if (!operations.length) throw failure('尚无有效工序，不能确认归属。');
  return { operations, discard_group_refs: [] };
}
function ProcessSourcePicker({ target, onSelect, onClose, disabled }) {
  const [search, setSearch] = React.useState(''), [scope, setScope] = React.useState({ query: '', page: 1, size: 50 });
  const read = useQuery(signal => APSResourceAPI.forNamespace('resources').list(target.kind, { ...scope, ...(target.kind === 'op_type' ? { category: target.source } : {}) }, signal),
    [target.kind, target.source, scope]);
  const data = read.result && read.result.data, title = target.kind === 'op_type' ? P.sourceLabel(target.source) + '工种' : '供应商';
  const targetCheck = React.useMemo(() => prepareSupplierTarget(target), [target]);
  const reasonsByRef = React.useMemo(() => {
    if (!data || !targetCheck) return null;
    return new Map(data.entities.map(row => [row.ref, supplierReason(row, targetCheck)]));
  }, [data, targetCheck]);
  const grouped = target.kind === 'supplier' && target.group;
  const subject = grouped ? '外协段 ' + target.group.start_sequence + ' 至 ' + target.group.end_sequence : '工序 ' + target.sequence;
  return <Modal title={'选择' + title + ' · ' + subject} icon="search" onClose={onClose} locked={disabled} footer={<Button onClick={onClose} disabled={disabled}>取消</Button>}>
    <div className="modal-b scroll">
      {target.kind === 'supplier' && <p>{grouped ? '本次选择会统一用于本段全部工序：' : '请选择能承接本工序的供应商：'}{target.members.map(row => row.sequence + ' ' + (row.op_type_label || '未选工种')).join('、')}。只有能承接全部所列工种的启用供应商可以采用。</p>}
      <form className="toolbar" onSubmit={event => { event.preventDefault(); setScope({ query: search, page: 1, size: 50 }); }}>
      <label className="search"><Icon name="search" /><input type="search" aria-label={'搜索' + title} value={search} onChange={event => setSearch(event.target.value)} disabled={disabled} /></label><Button type="submit" icon="search" disabled={disabled}>搜索</Button></form>
      <ErrorBox error={read.error} />{read.error && <Button icon="refresh-cw" onClick={() => setScope({ query: search, page: 1, size: 50 })}>刷新选项</Button>}
      {read.loading && <p role="status">正在读取选项…</p>}
      {data && <><Issues issues={read.result.warnings} /><div className="wb-table-frame"><table className="tbl wb-table" aria-label={title + '选项'} style={{ width: '100%', tableLayout: 'fixed' }}><caption className="wb-visually-hidden">{title + '选项'}</caption><thead><tr><th scope="col">编号</th><th scope="col">名称</th>{target.kind === 'supplier' && <th scope="col">承接工种</th>}<th scope="col">选择</th></tr></thead>
        <tbody>{data.entities.map(row => {
          const reason = reasonsByRef ? reasonsByRef.get(row.ref) : '';
          return <tr key={row.ref}><td>{row.business_code}</td><td>{row.label}</td>{target.kind === 'supplier' && <td>{row.relationships.op_types.map(item => item.label).join('、') || '未登记承接工种'}</td>}<td><Button icon="check" reason={reason} disabled={disabled || !(row.status === 'active' || target.kind === 'op_type' && row.status === null) || target.kind === 'op_type' && ![target.source, 'both'].includes(row.fields.category)}
            aria-label={'采用 ' + row.label} onClick={() => onSelect(row)}>采用</Button></td></tr>;
        })}{!data.entities.length && <tr><td colSpan={target.kind === 'supplier' ? 4 : 3}>没有匹配选项。</td></tr>}</tbody></table></div>
        <ResourceTablePager page={data.page} disabled={disabled || read.loading} onPage={page => setScope(current => ({ ...current, page, snapshot_ref: read.result.meta.snapshot_ref }))}
          onSize={size => setScope(current => ({ ...current, size, page: 1, snapshot_ref: undefined }))} /></>}
    </div></Modal>;
}
function ProcessSourceEditor({ basis, command, guardOwner, disabled, subjectRetired, onDirty, onOverlay, onResourceCommitted, onReloadPart, reloadingPart }) {
  const model = E.useDraft({ basis, command, token: E.snapshotOf, stage: 'source', build, reconcile, onDirty, sameDraft: sameSourceDraft, reloadingPart, subjectRetired });
  const retired = model.retired;
  const entity = model.base.data, draft = model.draft, rows = entity.operations, paging = E.usePage(rows);
  const groups = React.useMemo(() => P.groupIndex(entity.external_groups), [entity.external_groups]);
  const [picker, setPicker] = React.useState(null), [create, setCreate] = React.useState(null);
  const [discarded, setDiscarded] = React.useState([]);
  // 保存送出的是这份预检签出的写票；确认被拒或重检被服务端明确拒绝即撤下（规则见 preview-session.js）。
  const previewSession = usePublishedPreview({
    intent: command,
    guardOwner,
    getSubject: () => entity.ref,
    tokenOf: value => value.response.data.write_context.write_token
  });
  const checking = previewSession.loading;
  const preflightResult = previewSession.value;
  const preview = !retired && !model.loadFailed && !model.stale && preflightResult && preflightResult.base === model.base && preflightResult.draft === draft ? preflightResult : null;
  const blocked = disabled || command.busy || command.refreshing || command.phase === 'done';
  const stageReason = E.reason(model, 'source'), editBlocked = blocked || retired || Boolean(command.unconfirmed) || entity.workflow.route.state !== 'confirmed';
  function invalidate() { previewSession.clear(); setDiscarded([]); }
  React.useEffect(() => { if (!command.unconfirmed) invalidate(); }, [model.draft, model.base, model.review, disabled]);
  // The parent overlay follows the open dialogs, including a remount or unmount while one is open.
  React.useEffect(() => { onOverlay(!!picker || !!create); return () => onOverlay(false); }, [!!picker, !!create, onOverlay]);
  async function reloadLatest() {
    if (blocked || retired || checking || model.busy) return;
    let staged = null;
    await previewSession.run(
      async signal => {
        staged = await onReloadPart(signal);
        if (!staged) return undefined;
        return null;
      },
      {
        canCommit: () => staged.commit(),
        onCommit: () => {
          model.commitReload(staged.fresh);
          setDiscarded([]);
        },
        onError: problem => {
          model.setError(problem);
        }
      }
    );
  }
  function acceptLatest() {
    if (retired) return;
    if (model.accept()) command.clearRejection({ includeStale: true });
  }
  // 改了草稿：旧预检作废，被拒的提交和它的标红一起清掉。
  function edit(next) { invalidate(); model.edit(next); command.clearRejection(); }
  function change(ref, patch) { edit(current => ({ ...current, [ref]: { ...current[ref], ...patch } })); }
  function openPicker(row, kind) {
    if (editBlocked) return;
    invalidate();
    const members = supplierMembers(entity, draft, row, groups).map(item => ({ ...item, ...draft[item.ref] }));
    setPicker({ ...row, ...draft[row.ref], kind, members, group: mergedGroupOf(row, groups) });
  }
  function closePicker() { setPicker(null); }
  function choose(row) {
    edit(current => {
      const next = { ...current }, members = supplierMembers(entity, current, picker, groups);
      if (picker.kind === 'supplier') members.forEach(item => { next[item.ref] = { ...next[item.ref], supplier_ref: row.ref, supplier_label: row.label }; });
      else {
        if (current[picker.ref].op_type_ref !== row.ref) members.forEach(item => { next[item.ref] = { ...next[item.ref], supplier_ref: null, supplier_label: null }; });
        next[picker.ref] = { ...next[picker.ref], op_type_ref: row.ref, op_type_label: row.label };
      }
      return next;
    });
    closePicker();
  }
  function clearSupplier(row) {
    edit(current => {
      const next = { ...current };
      supplierMembers(entity, current, row, groups).forEach(item => { next[item.ref] = { ...next[item.ref], supplier_ref: null, supplier_label: null }; });
      return next;
    });
  }
  async function preflight() {
    if (blocked || retired || stageReason || checking) return;
    let body;
    try {
      body = input(entity, draft);
    } catch (problem) {
      model.setError(problem);
      return;
    }
    const baseSnap = model.base, draftSnap = draft;
    const outcome = await previewSession.run(
      async signal => {
        // 本页的错误归这次读取；上一笔确认的反馈留到新预检发布时才结束。
        model.setError(null);
        const response = await APSProcessAPI.stagePreview(entity.ref, 'source_confirm', body, baseSnap.meta.snapshot_ref, signal);
        return { response, body, base: baseSnap, draft: draftSnap };
      },
      {
        onCommit: () => {
          setDiscarded([]);
        },
        onError: problem => {
          rejectSent(command.ledger, baseSnap.meta.snapshot_ref, problem);
          model.setError(problem);
        }
      }
    );
    if (outcome.status === 'committed' && !outcome.value.response.data.affected_groups.length) {
      await command.submit('process', 'source_confirm', entity.ref, outcome.value.response.data.write_context, outcome.value.body);
    }
  }
  const affected = preview ? preview.response.data.affected_groups : [], acknowledgement = affected.every(row => discarded.includes(row.ref));
  const displayGroups = Array.from(new Map(entity.external_groups.concat(affected).map(row => [row.ref, row])).values());
  const saveReason = stageReason || (preview && (!acknowledgement ? '请确认解除下方受影响的外协组。' : ''));
  async function save() {
    if (command.unconfirmed && !blocked && !checking) { await command.replay(); return; }
    if (blocked || retired || checking || saveReason) return;
    if (!preview) { await preflight(); return; }
    await command.submit('process', 'source_confirm', entity.ref, preview.response.data.write_context, { ...preview.body, discard_group_refs: discarded });
  }
  const feedbackModel = { ...model, reload: reloadLatest, accept: acceptLatest };
  const active = E.active(entity);
  // 本页检查的错误优先；否则是这道工艺上次提交被拒的错误。
  const shownError = model.error || command.error;
  return <section data-process-source-editor>
    {active.some(row => draft[row.ref] && row.op_type_ref !== draft[row.ref].op_type_ref) && <p role="status">更换实际工种后，将清除原换型工时、单件工时和本序外协周期，请重新填写并确认。</p>}
    <div className="toolbar"><E.Search paging={paging} disabled={blocked} /><span>共 {active.length} 道有效工序</span><span className="tb-spacer" />
    <Button icon="plus" disabled={editBlocked}
      onClick={() => { invalidate(); setCreate({}); }}>新增工种</Button></div>
    <div className="wb-table-frame"><table className="tbl wb-table wb-table--editable" aria-label="归属明细" style={{ minWidth: 950, tableLayout: 'fixed' }}><caption className="wb-visually-hidden">{'归属明细'}</caption>
      <thead><tr><th scope="col" style={{ width: 150 }}>工序</th><th scope="col" style={{ width: 160 }}>工种</th><th scope="col" style={{ width: 160 }}>归属</th><th scope="col" style={{ width: 190 }}>供应商</th><th scope="col">保存记录</th></tr></thead><tbody>{paging.rows.map(row => {
        const current = draft[row.ref] || row, inactive = row.status !== 'active', cycle = current.source === row.source && P.groupCycle(row, groups), mergedGroup = mergedGroupOf(row, groups);
        const at = key => 'operations.' + row.ref + '.' + key;
        return <tr key={row.ref} data-process-location={row.ref}><td><b>{row.sequence}</b> {row.label}{cycle && <div className="muted" data-process-cycle-group={row.external_group_ref}>{cycle}</div>}</td><td><FieldCell path={at('op_type_ref')} error={shownError}><span>{current.op_type_label || '未选工种'}</span></FieldCell><div><Button icon="search" aria-label={'选择工序 ' + row.sequence + ' 工种'} disabled={editBlocked || inactive || !current.source} onClick={() => openPicker(row, 'op_type')} /></div></td>
          <td><FieldCell path={at('source')} error={shownError}><span className="segm" role="group" aria-label={'工序 ' + row.sequence + ' 归属'}>{['internal', 'external'].map(source => <Button key={source} className={current.source === source ? 'on ' + (source === 'internal' ? 'int' : 'ext') : ''}
            aria-pressed={current.source === source} disabled={editBlocked || inactive} onClick={() => { if (source !== current.source) change(row.ref, { source, op_type_ref: null, op_type_label: null, supplier_ref: null, supplier_label: null }); }}>{P.sourceLabel(source)}</Button>)}</span></FieldCell>{!current.source && <div>未归类</div>}</td>
          <td>{current.source === 'internal' ? '不适用' : <><FieldCell path={at('supplier_ref')} error={shownError}><span>{current.supplier_label || '未选供应商'}</span></FieldCell><div><Button icon="search" aria-label={'选择工序 ' + row.sequence + ' 供应商'} disabled={editBlocked || inactive || current.source !== 'external'} onClick={() => openPicker(row, 'supplier')} />
            {current.supplier_ref && <Button icon="x" aria-label={'清除工序 ' + row.sequence + ' 供应商'} title={mergedGroup ? '清除本外协段所有工序的供应商' : '清除供应商'} disabled={editBlocked || inactive} onClick={() => clearSupplier(row)} />}</div>{mergedGroup && <div className="muted">选择或清除供应商会应用到本外协段。</div>}</>}</td>
          <td>{inactive ? '已停用工序' : <div className="muted"><E.Confirmation record={row.confirmation.source} /></div>}<Issues issues={row.issues} /></td></tr>;
      })}{!paging.rows.length && <tr><td colSpan={5}>{rows.length ? '没有匹配的工序。' : '尚无工序记录。'}</td></tr>}</tbody></table></div><E.Pager paging={paging} disabled={blocked} />
    <E.Groups rows={displayGroups} affected={affected.map(row => row.ref)} discarded={discarded} onDiscard={preview ? setDiscarded : undefined} disabled={editBlocked || checking} />
    {entity.external_groups.some(group => group.merge_mode === 'merged') && <p className="muted">需要让段内工序改用不同供应商或改为自制时，请先到工时定额页管理、拆分外协段。</p>}
    {preview && affected.length > 0 && <><Issues issues={preview.response.warnings} /><p role="status">本次修改将解除 {affected.length} 个外协组，请确认下方列出的变化。</p></>}
    <E.Feedback model={feedbackModel} disabled={blocked || checking} paging={paging} page={E.errorPage(shownError, entity.operations, paging.page.size, rowKeys)} />
    <div className="pd-foot"><span className="muted">保存全部 {active.length} 道有效工序，包含其他页和筛选隐藏的工序。</span>
      <Button icon="check" className="btn primary" busy={checking} disabled={blocked || (!command.unconfirmed && retired)} reason={command.unconfirmed ? '' : saveReason} onClick={save}>保存归属并继续</Button></div>
    {picker && createPortal(<div className="plana process-detail"><ProcessSourcePicker target={picker} onSelect={choose} onClose={closePicker} disabled={blocked} /></div>, document.body)}
    {create && createPortal(<div className="plana process-detail"><ProcessOpTypeCreate onClose={() => setCreate(null)} onCommitted={receipt => { void reloadLatest(); onResourceCommitted(receipt); }} /></div>, document.body)}
  </section>;
}

export { ProcessSourceEditor, ProcessSourcePicker };
export default ProcessSourceEditor;
