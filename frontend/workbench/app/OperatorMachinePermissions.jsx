import React from './shared/runtime/react.js';
import C from './resource-contract.js';
import { useQuery } from './shared/session/query.js';
import { rejectSent } from './shared/session/command-session.js';
import { useGuardedRun, usePublishedPreview } from './shared/session/preview-session.js';
import { isEntityNotFound, useSubjectLifecycle } from './shared/session/subject-lifecycle.js';
import APSResourceAPI from './resource-api.js';
import { Button, Icon, ErrorBox, Modal } from './ResourceControls.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import { failure, reconcileNotice } from './shared/contract/kit.js';

const levels = Object.entries(WorkbenchTerms.skill_levels), primaries = Object.entries(WorkbenchTerms.primary_machine);
const fields = rows => rows.map(({ machine_ref, skill_level, is_primary }) => ({ machine_ref, skill_level, is_primary }));
function samePermissionRows(a, b) {
  if (a.length !== b.length) return false;
  const rightByRef = new Map(b.map(row => [row.machine_ref, row]));
  return a.every(row => {
    const other = rightByRef.get(row.machine_ref);
    return Boolean(other && row.skill_level === other.skill_level && row.is_primary === other.is_primary);
  });
}
function mergePermissionRows(localRows, prevRows, freshRows) {
  const prevByRef = new Map(prevRows.map(row => [row.machine_ref, row]));
  const freshByRef = new Map(freshRows.map(row => [row.machine_ref, row]));
  const localByRef = new Map(localRows.map(row => [row.machine_ref, row]));
  const merged = [], conflicts = [];
  const labelOf = row => row.business_code + ' ' + row.label;
  for (const fresh of freshRows) {
    const ref = fresh.machine_ref, prev = prevByRef.get(ref), local = localByRef.get(ref);
    if (prev) {
      const remoteChanged = fresh.skill_level !== prev.skill_level || fresh.is_primary !== prev.is_primary;
      if (!local) {
        if (remoteChanged) {
          conflicts.push(labelOf(fresh) + ' 在最新资料中已有改动，已取消解除');
          merged.push(fresh);
        }
        continue;
      }
      let skill_level = fresh.skill_level, is_primary = fresh.is_primary;
      if (local.skill_level !== prev.skill_level) {
        if (fresh.skill_level === prev.skill_level) skill_level = local.skill_level;
        else if (local.skill_level !== fresh.skill_level) conflicts.push(labelOf(fresh) + ' 技能等级');
      }
      if (local.is_primary !== prev.is_primary) {
        if (fresh.is_primary === prev.is_primary) is_primary = local.is_primary;
        else if (local.is_primary !== fresh.is_primary) conflicts.push(labelOf(fresh) + ' 主操设备');
      }
      merged.push(skill_level === fresh.skill_level && is_primary === fresh.is_primary ? fresh : { ...fresh, skill_level, is_primary });
    } else if (local) {
      if (local.skill_level !== fresh.skill_level) conflicts.push(labelOf(fresh) + ' 技能等级');
      if (local.is_primary !== fresh.is_primary) conflicts.push(labelOf(fresh) + ' 主操设备');
      merged.push(fresh);
    } else {
      merged.push(fresh);
    }
  }
  for (const local of localRows) {
    if (freshByRef.has(local.machine_ref)) continue;
    const prev = prevByRef.get(local.machine_ref);
    if (prev) {
      // 远端已解除该设备授权：绝不在全量替换提交时复活；仅在本地同时改了属性时提示冲突。
      if (local.skill_level !== prev.skill_level || local.is_primary !== prev.is_primary) {
        conflicts.push(labelOf(local) + ' 授权已在最新资料中解除');
      }
    } else {
      merged.push(local);
    }
  }
  return { rows: merged, notice: reconcileNotice({ conflicts }) };
}
function PermissionSelect({ value, choices, label, disabled, onChange }) {
  return <select aria-label={label} value={value} disabled={disabled} onChange={event => onChange(event.target.value)}>
    {choices.map(([item, name]) => <option key={item} value={item}>{name}</option>)}
  </select>;
}
// basis：宿主 ResourceWorkspace 按人员详情读取的写入依据持有者。人员详情票由它持有，本窗初读取它、重读发布给它；
// 预检签出的确认票由本窗的预检会话持有。base 是设备关联草稿所依据的那次人员详情读取，读到新资料后由用户采用。
function OperatorMachinePermissions({ basis, command, onClose, refreshState, onRefresh, Feedback }) {
  const api = APSResourceAPI.forNamespace('resources');
  const [base, setBase] = React.useState(() => basis.current);
  const current = base.data;
  const lifecycle = useSubjectLifecycle(current.ref);
  const original = current.relationships.machine_permissions;
  const [rows, setRows] = React.useState(original);
  const [search, setSearch] = React.useState(''), [query, setQuery] = React.useState(''), [selected, setSelected] = React.useState('');
  const [error, setError] = React.useState(null);
  const guardId = 'operator-machine-permissions-' + React.useId();
  // 预检送人员详情票，确认送预检签出的确认票；确认被拒或重检被服务端明确否决时由预检会话撤下预检（规则见 preview-session.js）。
  const previewSession = usePublishedPreview({
    intent: command,
    guardOwner: guardId,
    getSubject: () => current.ref,
    tokenOf: value => value.write_context.write_token
  });
  const reread = useGuardedRun({ intent: command, guardOwner: guardId, getSubject: () => current.ref });
  const preview = previewSession.value, busy = previewSession.loading || reread.loading;
  const done = command.phase === 'done', disabled = busy || command.busy || done, editLocked = disabled || Boolean(command.unconfirmed) || lifecycle.inactive;
  const read = useQuery(signal => api.list('machine', { query, page: 1, size: 20, sort: 'business_code', direction: 'asc' }, signal), [query]);
  const choices = read.result && read.result.data.entities || [];
  const shownError = error || previewSession.error;
  // 待采用的最新资料是派生的：持有者现值不是草稿所依据的那次读取；重读进行中或最近一次重读失败时不提供采用。
  const review = !reread.loading && !basis.loadFailed && basis.current !== base ? basis.current.data : null;
  // 人员详情票被明确判过期（预检或保存时）由登记表记着；预检报“所选设备已不存在”等 404 只在本次错误里提示。
  const stale = !basis.usable(current.write_context.write_token) || (!lifecycle.retired && C.stale(shownError));
  const reason = lifecycle.retired ? '当前人员已删除或不存在，请关闭窗口。'
    : basis.loadFailed ? '最新资料尚未刷新成功，请再次刷新或取消关闭。'
      : review ? '已读取最新设备关联，请先采用最新资料后再预检。'
        : stale ? '人员设备关联已变化，请先刷新最新资料核对后再预检。'
          : '';
  const { rowsFields, machineRefSet } = React.useMemo(() => ({
    rowsFields: fields(rows),
    machineRefSet: new Set(rows.map(row => row.machine_ref))
  }), [rows]);
  const dirty = React.useMemo(() => !samePermissionRows(rows, original), [rows, original]);
  const owner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    dirty: lifecycle.guardDirty(dirty || Boolean(preview), { done, busy: busy || command.busy, unconfirmed: command.unconfirmed }),
    message: '可操作设备有尚未保存的修改或待核对提交。'
  });
  async function close(detail) {
    if (disabled && !done) return;
    if (!(detail && detail.guardConfirmed === true && detail.guardOwner === owner) && !await WorkbenchGuards.confirmLeave({ owner })) return;
    previewSession.cancel();
    if (command.unconfirmed) command.abandon();
    onClose();
  }
  function resetCommand() { if (command.phase !== 'idle' && !command.busy) command.reset(); }
  function change(next) { if (!command.stale) resetCommand(); setRows(next); previewSession.clear(); setError(null); }
  function edit(ref, key, value) {
    change(rows.map(row => row.machine_ref === ref ? { ...row, [key]: value } : row));
  }
  function add() {
    const machine = choices.find(item => item.ref === selected);
    if (!machine || machineRefSet.has(selected)) return;
    change(rows.concat({ machine_ref: machine.ref, business_code: machine.business_code, label: machine.label, skill_level: 'normal', is_primary: 'no' }));
    setSelected('');
  }
  // 重读人员详情并发布给宿主的持有者；成功后旧预检作废。只有人员详情 404 才说明这个人已不存在。
  async function reload() {
    if (disabled || lifecycle.retired) return;
    await reread.run(
      signal => {
        setError(null);
        previewSession.clearError();
        return api.detail('operator', current.ref, signal);
      },
      {
        onCommit: latest => { basis.publish(latest); previewSession.clear(); },
        onError: problem => {
          if (isEntityNotFound(problem)) {
            lifecycle.retire();
            if (!command.isUnconfirmed()) previewSession.clear();
          } else basis.fail();
          setError(problem);
        }
      }
    );
  }
  function acceptReview() {
    if (!review || disabled || lifecycle.inactive) return;
    resetCommand();
    const merged = mergePermissionRows(rows, original, review.relationships.machine_permissions);
    setBase(basis.current);
    setRows(merged.rows);
    previewSession.clear(); setSelected('');
    setError(merged.notice ? failure(merged.notice) : null);
  }
  async function inspect() {
    if (disabled || reason || lifecycle.inactive) return;
    const token = current.write_context.write_token;
    await previewSession.run(
      signal => {
        setError(null);
        return api.machinePermissionsPreview(current.ref, { machine_permissions: rowsFields, write_token: token }, signal);
      },
      {
        // 送出的人员详情票被明确判过期就登记它；404 可能只是所选设备已不存在，不连坐人员详情票。
        onError: problem => rejectSent(command.ledger, token, problem)
      }
    );
  }
  async function replay() {
    if (disabled || !command.unconfirmed) return;
    setError(null);
    previewSession.clearError();
    await command.replay();
  }
  function confirmPermissions() {
    if (disabled || reason || lifecycle.inactive || !preview) return;
    setError(null);
    previewSession.clearError();
    command.submit('operator', 'machine_permissions', current.ref, preview.write_context, { preview_ref: preview.preview_ref });
  }
  const changed = preview ? preview.rows.filter(row => row.result !== 'unchanged') : [];
  const display = (key, value) => (key === 'skill_level' ? levels : primaries).find(([item]) => item === value)[1];
  return <div className="wb-machine-permissions-host"><Modal title={'可操作设备 · ' + current.business_code + ' · ' + current.label} icon="machine" onClose={close} guardOwner={owner} locked={command.busy || busy}
    footer={<><Button onClick={close} disabled={command.busy || busy}>{done || lifecycle.inactive ? '关闭' : '取消'}</Button>
      {!done && (command.unconfirmed ? <Button icon="refresh-cw" className="btn primary" busy={disabled} onClick={replay}>重试核对上次结果</Button>
        : preview && !lifecycle.inactive ? <Button icon="check" className="btn primary" reason={reason} busy={disabled} onClick={confirmPermissions}>确认保存设备关联</Button>
          : <Button icon="check" className="btn primary" reason={reason} busy={disabled} disabled={lifecycle.inactive} onClick={inspect}>预览变更</Button>)}</>}>
    <div className="modal-b scroll wb-machine-permissions">
      <p>可操作设备决定这个人能分配到哪些设备。工种技能在人员资料中单独维护；标成主操的设备会优先安排这个人，一个人可以有多台主操设备。</p>
      {!done && <form className="toolbar" onSubmit={event => { event.preventDefault(); setQuery(search.trim()); setSelected(''); }}>
        <label className="search"><span className="ic"><Icon name="search" /></span><input type="search" aria-label="搜索可关联设备" placeholder="设备编号、名称" value={search} disabled={editLocked} onChange={event => setSearch(event.target.value)} /></label>
        <Button icon="search" type="submit" disabled={editLocked} busy={read.loading}>搜索设备</Button>
        <select aria-label="选择关联设备" value={selected} disabled={editLocked || read.loading} onChange={event => setSelected(event.target.value)}>
          <option value="">请选择设备</option>{choices.filter(item => !machineRefSet.has(item.ref)).map(item => <option key={item.ref} value={item.ref}>{item.business_code} · {item.label}</option>)}
        </select><Button icon="plus" disabled={editLocked || !selected} onClick={add}>新增关联</Button>
        {read.result && read.result.data.page.total > 20 && <span className="muted">显示前 20 台，请输入编号或名称缩小范围。</span>}
      </form>}
      <ErrorBox error={read.error} />
      <div className="wb-table-frame"><table className="wb-table"><caption>全部可操作设备（{rows.length} 台）</caption><thead><tr><th scope="col">设备</th><th scope="col">技能等级</th><th scope="col">主操设备</th><th scope="col">操作</th></tr></thead>
        <tbody>{rows.map(row => <tr key={row.machine_ref}><td>{row.business_code} · {row.label}</td><td><PermissionSelect value={row.skill_level} choices={levels} label={'技能等级 ' + row.business_code} disabled={editLocked} onChange={value => edit(row.machine_ref, 'skill_level', value)} /></td>
          <td><PermissionSelect value={row.is_primary} choices={primaries} label={'主操设备 ' + row.business_code} disabled={editLocked} onChange={value => edit(row.machine_ref, 'is_primary', value)} /></td>
          <td><Button disabled={editLocked} onClick={() => change(rows.filter(item => item.machine_ref !== row.machine_ref))}>解除关联</Button></td></tr>)}</tbody></table>
        {!rows.length && <p className="muted">尚未设置可操作设备。</p>}
      </div>
      {preview && !done && <section className="wb-permission-preview" aria-label="设备关联变更预检"><h3>本次变更</h3>
        {changed.length ? <ul>{changed.map(row => <li key={row.entity_ref}><strong>{({ new: '新增关联', delete: '解除关联', update: '修改关联' })[row.result]}</strong>：{row.business_code} · {row.label}
          {row.result === 'update' && Object.entries(row.changes).map(([key, pair]) => <span key={key}>；{key === 'skill_level' ? '技能等级' : '主操设备'}：{display(key, pair[0])} → {display(key, pair[1])}</span>)}</li>)}</ul> : <p>设备关联没有变化。</p>}
        <p className="muted">保存后，新的资源分配按这份设备关联判断；已保存的计划和报工记录保留。</p></section>}
      <ErrorBox error={shownError} /><Feedback command={command} onReplay={replay} />
      {!done && (shownError || command.error || stale) && <Button icon="refresh-cw" disabled={disabled || lifecycle.retired} onClick={reload}>{WorkbenchTerms.refresh_latest}</Button>}
      {review && !done && !lifecycle.retired && <div role="status"><p>已读到最新设备关联（共 {review.relationships.machine_permissions.length} 台），采用后将按设备合并您的增删改动并服从最新解除记录。</p>
        <Button icon="check" disabled={disabled || lifecycle.inactive} onClick={acceptReview}>采用最新资料并保留编辑</Button></div>}
      {done && <><p role="status">{refreshState.done ? '已刷新人员资料，设备关联已保存。' : refreshState.loading ? '正在刷新人员资料…' : '请刷新保存结果，核对人员资料。'}</p>
        <ErrorBox error={refreshState.error} />{refreshState.error && <Button icon="refresh-cw" onClick={onRefresh}>刷新保存结果</Button>}</>}
    </div>
  </Modal></div>;
}

export { OperatorMachinePermissions };
export default OperatorMachinePermissions;
