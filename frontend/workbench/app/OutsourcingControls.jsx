import React from './shared/runtime/react.js';
import C from './OutsourcingContract.js';
import S from './OutsourcingSession.js';
import { Button, ErrorBox, Issues, Modal, Field, focusFirstInvalid, EmptyState, Pager as BasePager } from './ResourceControls.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import { useQuery } from './shared/session/query.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import { sameSecondText, sameTrimText } from './shared/contract/kit.js';

function sameOutsourcingDraft(a, b) {
  return a.kind === b.kind && a.confirmedState === b.confirmedState
    && sameSecondText(a.sent, b.sent) && sameSecondText(a.planned, b.planned) && sameSecondText(a.returned, b.returned)
    && sameTrimText(a.declared_operator, b.declared_operator) && sameTrimText(a.reason, b.reason);
}

const formPaths = ['sent', 'planned', 'returned', 'confirmedState', 'declared_operator', 'reason'];
const value = v => v === null || v === '' ? '未填写' : v;
const when = v => WorkbenchFormat.dateTime(v, { seconds: true });
const previewToken = preview => preview.data.write_context.write_token;

function Pager({ page, busy, onPage, onSize, label }) {
  return <BasePager page={page} sizes={[2, 10, 20, 50, 100].concat(page.size).filter((v, i, all) => all.indexOf(v) === i).sort((a, b) => a - b)}
    label={label} sizeLabel={label + '每页数量'} disabled={busy} onPage={onPage} onSize={onSize} />;
}

function Target({ target }) {
  return <section className="os-target" aria-label="本次外协成员"><div className="os-heading"><b>{target.batch.business_code} · {value(target.batch.label)}</b>
    <span>{target.supplier.label} · {target.kind === 'merged' ? '合并发出' : '单工序'} · {target.operations.length} 道工序</span></div>
    <div className="os-muted">图号：{target.part.business_code} · {target.part.label}</div>
    <div className="os-members">{target.operations.map(o => <span key={o.operation_ref}>第 {o.sequence} 序 · {o.label} · {o.business_code}{o.piece !== null ? ' · 分件 ' + o.piece : ' · 整批'}</span>)}</div></section>;
}

function Facts({ facts, before }) {
  return <dl className="os-facts">{C.fields.map(k => <div key={k}><dt>{C.labels[k]}</dt><dd>
    {before && before[k] !== facts[k] && <del>{k === 'confirmedState' ? C.states[before[k]] : k === 'returned' && before[k] === null ? '未回厂' : when(before[k])}</del>}
    <span>{k === 'confirmedState' ? C.states[facts[k]] : k === 'returned' && facts[k] === null ? '未回厂' : when(facts[k])}</span></dd></div>)}</dl>;
}

function selectedRowIssue(row, first, mode) {
  if (row.unavailable_reason) return row.unavailable_reason;
  if (row.outsourcing_ref) return '已有外协登记';
  if (!row.can_register) return row.issues[0].message;
  return mode === 'merged' ? S.memberConflict(first, row) : '';
}

function TargetPicker({ mode, selectedRows, selected, onToggle, onClear, onSyncRows, onPickerState, onMode, disabled, onOpen }) {
  const [q, setQuery] = React.useState(() => ({ page: 1, size: 10 }));
  const selectedRowsRef = React.useRef(selectedRows);
  selectedRowsRef.current = selectedRows;
  const read = useQuery(signal => C.read('targets', q, undefined, signal, !q.snapshot_ref ? Array.from(selectedRowsRef.current.keys()) : null), [q]);
  const result = read.result, data = result && result.data;
  React.useEffect(() => {
    if (data) onSyncRows(data.items, data.checked_operations || null);
  }, [data, onSyncRows]);
  React.useEffect(() => {
    onPickerState({ loading: read.loading, error: read.error });
  }, [read.loading, read.error, onPickerState]);
  React.useEffect(() => () => onPickerState({ loading: false, error: null }), [onPickerState]);
  const firstSelected = selected[0] || null;
  function change(patch, paging = false) {
    const next = { ...q, ...patch, page: paging ? patch.page : 1 }; delete next.snapshot_ref;
    if (paging) next.snapshot_ref = result.meta.snapshot_ref; setQuery(next);
  }
  function reset() { const next = { ...q, page: 1 }; delete next.snapshot_ref; setQuery(next); }
  return <section aria-label="选择外协工序"><div className="os-heading"><div className="os-modes" role="radiogroup" aria-label="发出方式">
    {[['single', '单工序'], ['merged', '合并发出']].map(([k, label]) => <label key={k}><input type="radio" name="os-mode" value={k} checked={mode === k} disabled={disabled} onChange={() => { onClear(); onMode(k); }} />{label}</label>)}</div>
    <Button icon="refresh-cw" aria-label="刷新可登记工序" busy={read.loading} disabled={disabled} onClick={reset} /></div>
    <label className="os-search">查找工序<input type="search" aria-label="查找外协工序" maxLength={200} placeholder="批次号、图号、工序、分件或供应商" value={q.query || ''}
      disabled={disabled} onChange={e => change({ query: e.target.value })} /></label>
    <p className="os-muted">同一次发出的连续外协工序可以合并；中间需要回厂加工时，请分次登记。</p>
    <ErrorBox error={read.error} />{read.loading && <EmptyState kind="loading" title="正在读取外协工序" />}
    {data && <><div className="os-scroll os-pick-scroll wb-table-shell wb-table-frame" data-sticky-head data-sticky-actions><table className="os-pick-table wb-table"><caption className="wb-visually-hidden">可登记的外协工序</caption><thead><tr><th scope="col" className="wb-col-key">选择</th><th scope="col" className="wb-col-key os-operation-key">工序 / 名称</th><th scope="col">批次 / 供应商</th><th scope="col" className="wb-col-actions">登记情况</th></tr></thead><tbody>
      {data.items.map(r => {
        const chosen = selectedRows.has(r.operation_ref);
        const other = mode === 'merged' ? S.memberConflict(firstSelected, r) : '';
        return <tr key={r.operation_ref} data-target-ref={r.operation_ref} data-selected={chosen} aria-selected={chosen}><td className="wb-col-key"><input type={mode === 'single' ? 'radio' : 'checkbox'} name="os-member"
          aria-label={'选择工序 ' + r.business_code} checked={chosen} disabled={disabled || (!chosen && (!r.can_register || !!other || selectedRows.size >= 200))}
          onChange={e => onToggle(r, e.target.checked)} /></td><td className="wb-col-key os-operation-key"><b>第 {r.sequence} 序 · {r.label}</b><div>{r.business_code}</div>
            <div className="os-muted">{r.piece === null ? '整批工序' : '分件 ' + r.piece}</div></td>
          <td>{r.batch.business_code + ' · ' + (r.batch.label || '名称未填写')}<div className="os-muted">{r.supplier ? r.supplier.label : '未指定供应商'}</div></td>
          <td className="wb-col-actions">{r.outsourcing_ref ? <Button className="mini" icon="arrow-right" disabled={disabled} onClick={() => onOpen(r.outsourcing_ref)}>打开已有登记</Button> : r.can_register ? other || '可登记' : '不可登记'}<Issues issues={r.issues} /></td></tr>;
      })}
    </tbody></table></div>{!data.items.length && <EmptyState kind={q.query ? 'filtered' : 'empty'} title={q.query ? '没有匹配的外协工序' : '没有可读取的外协工序'} hint="可修改查找条件、刷新工序列表，或返回资源资料核对外协工艺。"
        action={q.query ? <Button disabled={disabled} onClick={() => change({ query: '' })}>清除筛选</Button> : undefined} />}
      <Pager page={data.page} label="工序" busy={disabled || read.loading} onPage={page => change({ page }, true)} onSize={size => change({ size })} /></>}
    {(data || selected.length > 0) && <div className="os-selected" aria-label="已选择成员"><b>已选 {selected.length} 道</b>{selected.map(r => {
      const problem = selectedRowIssue(r, firstSelected, mode);
      return <span key={r.operation_ref}>第 {r.sequence} 序 · {r.label} · {r.piece === null ? '整批' : '分件 ' + r.piece} · {r.business_code}{problem ? '（' + problem + '）' : ''}
        <Button className="mini" icon="x" aria-label={'移除工序 ' + r.business_code} disabled={disabled} onClick={() => onToggle(r, false)} /></span>;
    })}</div>}
  </section>;
}

function FormFields({ draft, update, disabled, error }) {
  return <div className="os-form">
    {['sent', 'planned', 'returned'].map(k => <Field key={k} label={C.labels[k]} path={k} error={error} required={k !== 'returned'}><input type="datetime-local" step="1" aria-label={C.labels[k]} value={draft[k]} disabled={disabled} onChange={e => update(k, e.target.value)} /></Field>)}
    <Field label="确认状态" path="confirmedState" error={error} required><select aria-label="外协确认状态" value={draft.confirmedState} disabled={disabled} onChange={e => update('confirmedState', e.target.value)}>
      {Object.entries(C.states).map(([k, label]) => <option key={k} value={k}>{label}</option>)}</select></Field>
    <Field label="经办人" path="declared_operator" error={error} required><input type="text" aria-label="外协经办人" value={draft.declared_operator} disabled={disabled} onChange={e => update('declared_operator', e.target.value)} /></Field>
    <div className="os-clear"><Button icon="x" disabled={disabled || !draft.returned} onClick={() => update('returned', '')}>清除实际回厂</Button></div>
    <Field label="本次核实 / 更正原因" path="reason" error={error} required full><textarea aria-label="外协核实原因" value={draft.reason} disabled={disabled} onChange={e => update('reason', e.target.value)} /></Field>
  </div>;
}

function Confirmed({ saved }) {
  const d = saved.receipt.data;
  return <><Target target={d.target} /><Facts facts={d} /><div className="os-note success" role="status">
    {WorkbenchTerms.outcomes.done('外协登记')}</div>
    <dl className="os-facts"><div><dt>经办人</dt><dd>{d.declared_operator}</dd></div>
      <div><dt>核实原因</dt><dd>{d.reason}</dd></div>
      <div><dt>记录人</dt><dd>{d.local_operator}</dd></div><div><dt>确认时间</dt><dd>{when(d.confirmed_at)}</dd></div></dl></>;
}

function Editor({ item, command, onClose, onFinish, onOpen }) {
  const [draft, setDraft] = React.useState(() => ({
    kind: 'single', sent: item ? item.sent : '', planned: item ? item.planned : '', returned: item && item.returned || '',
    confirmedState: item ? item.confirmedState : 'in_transit', declared_operator: '', reason: ''
  }));
  const [selectedRows, setSelectedRows] = React.useState(() => new Map());
  const [pickerState, setPickerState] = React.useState({ loading: false, error: null });
  const formRef = React.useRef(null), errorRef = React.useRef(null), initialDraft = React.useRef(draft), guardId = 'outsourcing-' + React.useId();
  // 预检绑定本窗的填写与所选成员：改填写、返回修改即撤下。能否确认只由预检会话回答：确认被拒按票撤下，保留草稿和勾选供重新预检。
  const previewSession = usePublishedPreview({ intent: command, guardOwner: guardId, getSubject: () => item, tokenOf: previewToken });
  const preview = previewSession.value, error = previewSession.error, reading = previewSession.loading, clearPreviewError = previewSession.clearError;
  const selected = React.useMemo(() => Array.from(selectedRows.values()), [selectedRows]);
  const onPickerState = React.useCallback(next => {
    setPickerState(prev => prev.loading === next.loading && prev.error === next.error ? prev : next);
  }, []);
  const syncRows = React.useCallback((rows, checkedOperations) => {
    setSelectedRows(prev => {
      if (!prev.size) return prev;
      let changed = false;
      const next = new Map(prev);
      rows.forEach(row => {
        if (next.has(row.operation_ref)) { next.set(row.operation_ref, row); changed = true; }
      });
      if (checkedOperations) {
        checkedOperations.forEach(entry => {
          if (!next.has(entry.operation_ref)) return;
          if (entry.status === 'eligible' || entry.status === 'registered' || entry.status === 'ineligible') {
            next.set(entry.operation_ref, entry.item);
          } else {
            next.set(entry.operation_ref, {
              ...next.get(entry.operation_ref),
              can_register: false,
              outsourcing_ref: entry.outsourcing_ref,
              unavailable_reason: entry.status === 'not_external' ? '已改为自制' : '工序已不存在'
            });
          }
          changed = true;
        });
      }
      return changed ? next : prev;
    });
  }, []);
  // 用户手工改成员（取消、勾选）即放弃上一份意图：清预检错误并结束上一笔命令反馈。后台同步（syncRows）只换行数据，不清。
  function toggleSelected(row, checked) {
    setSelectedRows(prev => {
      if (draft.kind === 'single') {
        if (checked) return new Map([[row.operation_ref, row]]);
        if (!prev.has(row.operation_ref)) return prev;
        const next = new Map(prev);
        next.delete(row.operation_ref);
        return next;
      }
      const next = new Map(prev);
      if (checked) next.set(row.operation_ref, row);
      else next.delete(row.operation_ref);
      return next;
    });
    clearPreviewError();
    command.clearRejection();
  }
  const clearSelected = React.useCallback(() => { setSelectedRows(new Map()); clearPreviewError(); }, [clearPreviewError]);
  const locked = reading || command.busy, editLocked = locked || !!command.unconfirmed, saved = command.saved;
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    dirty: !saved && (reading || command.busy || !!command.unconfirmed || selectedRows.size > 0 || !!preview || !sameOutsourcingDraft(draft, initialDraft.current)),
    message: command.unconfirmed ? '上次外协登记结果尚未确认，离开前请先核对。' : '外协登记有尚未保存的填写内容。'
  });
  async function close(detail) {
    if (locked) return;
    if (!(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) && !await WorkbenchGuards.confirmLeave({ owner: guardOwner })) return;
    if (command.unconfirmed) command.abandon();
    onClose();
  }
  async function openExisting(ref) {
    if (locked || !await WorkbenchGuards.confirmLeave({ owner: guardOwner })) return;
    if (command.unconfirmed) command.abandon();
    onOpen(ref);
  }
  async function backToEdit() {
    if (locked) return;
    if (command.unconfirmed) {
      if (!await WorkbenchGuards.confirmLeave({ owner: guardOwner })) return;
      command.abandon();
    }
    previewSession.clear();
  }
  React.useEffect(() => {
    if (error && !focusFirstInvalid(formRef.current) && errorRef.current) errorRef.current.focus();
  }, [error]);
  function update(k, v) { setDraft(d => ({ ...d, [k]: v })); previewSession.clear(); command.clearRejection(); }
  const pickerUnavailable = !item && !preview && (pickerState.loading || Boolean(pickerState.error));
  // 未决的上次登记由预检会话先确认离开、发布成功才放弃原键；发布成功即结束上一笔拒绝的反馈。
  async function review() {
    if (locked || saved || pickerUnavailable) return;
    await previewSession.run(signal => C.preview(S.input(draft, selected, item), signal));
  }
  const footer = saved ? <Button className="btn primary" icon="check" disabled={locked} onClick={onFinish}>完成</Button> : <>
    <Button disabled={locked} onClick={close}>取消</Button>{preview ? <><Button icon="square-pen" disabled={locked} onClick={backToEdit}>返回修改</Button>
      <Button className="btn primary" icon="check" busy={locked} onClick={() => command.unconfirmed ? command.replay() : command.submit(preview)}>确认保存外协登记</Button></> :
      <Button className="btn primary" icon="search" busy={locked} disabled={pickerUnavailable} reason={pickerUnavailable ? (pickerState.loading ? '正在刷新可登记工序，请稍候再预检。' : '可登记工序列表读取失败，请先刷新列表后再预检。') : ''} onClick={review}>预检核对</Button>}</>;
  return <Modal title={saved ? '外协登记结果' : item ? '核实 / 更正外协登记' : '新增外协登记'} icon="truck" onClose={close} guardOwner={guardOwner} locked={locked} footer={footer}>
    <div className="os-dialog-body" ref={formRef}><div tabIndex={-1} ref={errorRef}><ErrorBox error={error || command.error} excludePaths={saved || preview ? [] : formPaths} /></div>
      {command.unconfirmed && !command.busy && <Button icon="refresh-cw" className="btn primary" disabled={locked} onClick={command.replay}>重试核对上次结果</Button>}
      {saved ? <Confirmed saved={saved} /> : preview ? <><Target target={preview.data.target} /><Facts facts={preview.data.after} before={preview.data.before} />
        <dl className="os-facts"><div><dt>经办人</dt><dd>{preview.data.input.declared_operator}</dd></div><div><dt>核实原因</dt><dd>{preview.data.input.reason}</dd></div></dl>
        <div className="os-note">工序完工后，请到「现场记录」登记完成数量与有效工时。</div><div className="os-muted">核对时点 {when(preview.meta.as_of)}</div></> : <>
        {item ? <Target target={item.target} /> : <TargetPicker mode={draft.kind} selectedRows={selectedRows} selected={selected} onToggle={toggleSelected} onClear={clearSelected} onSyncRows={syncRows} onPickerState={onPickerState} onMode={v => update('kind', v)} disabled={editLocked} onOpen={openExisting} />}
        {/* 预检错误与提交被拒的错误（同一套字段路径）都标在表单上。 */}
        <FormFields draft={draft} update={update} disabled={editLocked} error={error || command.error} /></>}
      {saved && <div className="os-note" role="status">请点「完成」查看最新登记。</div>}
    </div></Modal>;
}

const OutsourcingControls = { value, when, Pager, Target, Facts, Editor };

export { OutsourcingControls, value, when, Pager, Target, Facts, Editor };
export default OutsourcingControls;
