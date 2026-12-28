import { Button, ErrorBox, Icon, Modal, Status, useFormErrorReveal } from './ResourceControls.jsx';
import APSResourceAPI from './resource-api.js';
import C from './resource-contract.js';
import { failure, reconcileNotice } from './shared/contract/kit.js';
import React from './shared/runtime/react.js';
import { useGuardedRun } from './shared/session/preview-session.js';
import { useQuery } from './shared/session/query.js';
import { isEntityNotFound, useSubjectLifecycle } from './shared/session/subject-lifecycle.js';
import { SavedResult } from './shared/ui/SavedResult.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchTerms from './WorkbenchTerms.js';

const levels = Object.entries(WorkbenchTerms.skill_levels),
  primaries = Object.entries(WorkbenchTerms.primary_machine);
const display = (key, value) => (key === 'skill_level' ? levels : primaries).find(([item]) => item === value)[1];
// 设备关联草稿：rows 是本窗每台设备的属性草稿（取消勾选的设备也留着，再勾回时沿用），selected 是要提交的关系。
const permissionDraft = (rows) => ({ rows, selected: new Set(rows.map((row) => row.machine_ref)) });
function samePermissionRows(a, b) {
  if (a.length !== b.length) return false;
  const rightByRef = new Map(b.map((row) => [row.machine_ref, row]));
  return a.every((row) => {
    const other = rightByRef.get(row.machine_ref);
    return Boolean(other && row.skill_level === other.skill_level && row.is_primary === other.is_primary);
  });
}
function operatorPermissionChanges(originalRows, currentRows, filter) {
  const origByRef = new Map(originalRows.map((row) => [row.machine_ref, row]));
  const currByRef = new Map(currentRows.map((row) => [row.machine_ref, row]));
  const changes = [];
  const isHidden = (row) => Boolean(filter && !`${row.business_code} ${row.label}`.toLowerCase().includes(filter));
  for (const row of currentRows) {
    const prev = origByRef.get(row.machine_ref);
    if (!prev) {
      changes.push({
        machine_ref: row.machine_ref,
        business_code: row.business_code,
        label: row.label,
        op: 'add',
        before_state: null,
        after_state: { skill_level: row.skill_level, is_primary: row.is_primary },
        hiddenByFilter: isHidden(row),
      });
    } else if (prev.skill_level !== row.skill_level || prev.is_primary !== row.is_primary) {
      changes.push({
        machine_ref: row.machine_ref,
        business_code: row.business_code,
        label: row.label,
        op: 'update',
        before_state: { skill_level: prev.skill_level, is_primary: prev.is_primary },
        after_state: { skill_level: row.skill_level, is_primary: row.is_primary },
        hiddenByFilter: isHidden(row),
      });
    }
  }
  for (const prev of originalRows) {
    if (!currByRef.has(prev.machine_ref)) {
      changes.push({
        machine_ref: prev.machine_ref,
        business_code: prev.business_code,
        label: prev.label,
        op: 'remove',
        before_state: { skill_level: prev.skill_level, is_primary: prev.is_primary },
        after_state: null,
        hiddenByFilter: isHidden(prev),
      });
    }
  }
  return changes;
}
function mergePermissionRows(localRows, prevRows, freshRows) {
  const prevByRef = new Map(prevRows.map((row) => [row.machine_ref, row]));
  const freshByRef = new Map(freshRows.map((row) => [row.machine_ref, row]));
  const localByRef = new Map(localRows.map((row) => [row.machine_ref, row]));
  const merged = [],
    conflicts = [];
  const labelOf = (row) => row.business_code + ' ' + row.label;
  for (const fresh of freshRows) {
    const ref = fresh.machine_ref,
      prev = prevByRef.get(ref),
      local = localByRef.get(ref);
    if (prev) {
      const remoteChanged = fresh.skill_level !== prev.skill_level || fresh.is_primary !== prev.is_primary;
      if (!local) {
        if (remoteChanged) {
          conflicts.push(labelOf(fresh) + ' 在最新资料中已有改动，已取消解除');
          merged.push(fresh);
        }
        continue;
      }
      let skill_level = fresh.skill_level,
        is_primary = fresh.is_primary;
      if (local.skill_level !== prev.skill_level) {
        if (fresh.skill_level === prev.skill_level) skill_level = local.skill_level;
        else if (local.skill_level !== fresh.skill_level) conflicts.push(labelOf(fresh) + ' 技能等级');
      }
      if (local.is_primary !== prev.is_primary) {
        if (fresh.is_primary === prev.is_primary) is_primary = local.is_primary;
        else if (local.is_primary !== fresh.is_primary) conflicts.push(labelOf(fresh) + ' 主操设备');
      }
      merged.push(
        skill_level === fresh.skill_level && is_primary === fresh.is_primary
          ? fresh
          : { ...fresh, skill_level, is_primary },
      );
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
  return (
    <select aria-label={label} value={value} disabled={disabled} onChange={(event) => onChange(event.target.value)}>
      {choices.map(([item, name]) => (
        <option key={item} value={item}>
          {name}
        </option>
      ))}
    </select>
  );
}
// 候选设备按工种分组：多工种设备在各组都出现，勾选按设备身份共享；没登记工种的设备单列一组。
function machineGroups(choices) {
  const groups = choices.op_types.map((type) => ({
    key: type.ref,
    label: type.label,
    machines: choices.machines.filter((machine) => machine.op_type_refs.includes(type.ref)),
  }));
  const untyped = choices.machines.filter((machine) => !machine.op_type_refs.length);
  return untyped.length ? groups.concat({ key: 'untyped', label: '未登记工种的设备', machines: untyped }) : groups;
}
// 组内全选只作用于这一组里当前显示的设备；筛掉没显示的授权一条也不动。
function MachineGroup({ group, filter, selectedRefs, disabled, onToggle }) {
  const shown = filter
    ? group.machines.filter((machine) => (machine.business_code + ' ' + machine.label).toLowerCase().includes(filter))
    : group.machines;
  if (!shown.length) return null;
  const chosen = group.machines.filter((machine) => selectedRefs.has(machine.machine_ref)).length;
  const all = shown.every((machine) => selectedRefs.has(machine.machine_ref));
  return (
    <fieldset className="wb-permission-group">
      <legend>
        {group.label}（已选 {chosen} / 共 {group.machines.length} 台）
      </legend>
      <Button disabled={disabled} onClick={() => onToggle(shown, !all)}>
        {all ? '取消本组显示的设备' : '全选本组显示的设备'}
      </Button>
      <div className="chipline">
        {shown.map((machine) => (
          <label className="chip wb-chip-wrap" key={machine.machine_ref}>
            <input
              type="checkbox"
              aria-label={'可操作 ' + machine.business_code}
              checked={selectedRefs.has(machine.machine_ref)}
              disabled={disabled}
              onChange={(event) => onToggle([machine], event.target.checked)}
            />
            {machine.business_code} · {machine.label}
            {machine.status !== 'active' && <Status kind="machine" entity={machine} />}
            {!machine.qualified && <span className="muted">（工种资格不匹配，排产不算这条授权）</span>}
          </label>
        ))}
      </div>
    </fieldset>
  );
}
// detailResult：宿主 ResourceWorkspace 当前的人员详情读取；base 是设备关联草稿所依据的那次读取，读到新资料后由用户采用。
// 本窗本地计算差异清单并展示「本次变更确认」（跨筛选未显示项标「当前筛选未显示」），确认后单次 POST 提交稀疏 changes。
function OperatorMachinePermissions({
  detailResult,
  detailLoadFailed,
  onDetailRefreshed,
  onDetailLoadFailed,
  command,
  onClose,
  settlement,
  Feedback,
}) {
  const api = APSResourceAPI.forNamespace('resources');
  const [base, setBase] = React.useState(() => detailResult);
  const current = base.data;
  const lifecycle = useSubjectLifecycle(current.ref);
  const original = current.relationships.machine_permissions;
  const [draft, setDraft] = React.useState(() => permissionDraft(original));
  const [search, setSearch] = React.useState('');
  const [confirming, setConfirming] = React.useState(false);
  const [error, setError] = React.useState(null);
  const bodyRef = React.useRef(null),
    confirmRef = React.useRef(null),
    previewErrorRef = React.useRef(null),
    commandFeedbackRef = React.useRef(null);
  const guardId = 'operator-machine-permissions-' + React.useId();
  const reread = useGuardedRun({ intent: command, getSubject: () => current.ref });
  const busy = reread.loading;
  const done = command.phase === 'done',
    disabled = busy || command.busy || done,
    editLocked = disabled || lifecycle.inactive;
  // 全部候选设备与工种一次读全（不分页）；跟着草稿所依据的人员详情读取重读，草稿里的设备都在候选里。
  const read = useQuery((signal) => api.machinePermissionChoices(current.ref, signal), [base]);
  const groups = React.useMemo(() => (read.result ? machineGroups(read.result) : []), [read.result]);
  const filter = search.trim().toLowerCase();
  useFormErrorReveal({ error, scopeRef: bodyRef, feedbackRef: previewErrorRef });
  useFormErrorReveal({ error: command.error, scopeRef: bodyRef, feedbackRef: commandFeedbackRef });
  React.useEffect(() => {
    if (confirming && confirmRef.current) confirmRef.current.scrollIntoView({ block: 'nearest' });
  }, [confirming]);
  // 待采用的最新资料是派生的：宿主现值不是草稿所依据的那次读取；重读进行中或最近一次重读失败时不提供采用。
  const review = !reread.loading && !detailLoadFailed && detailResult !== base ? detailResult.data : null;
  const stale =
    (!lifecycle.retired && command.stale && detailResult === base) || (!lifecycle.retired && C.stale(error));
  const reason = lifecycle.retired
    ? '当前人员已删除或不存在，请关闭弹窗。'
    : detailLoadFailed
      ? '最新资料尚未刷新成功，请再次刷新或取消关闭。'
      : review
        ? '已读取最新设备关联，请先采用最新资料后再保存。'
        : stale
          ? '人员设备关联已变化，请先刷新最新资料核对后再保存。'
          : '';
  // 要提交的关系：勾选集合里各台设备的属性草稿。
  const rows = React.useMemo(() => draft.rows.filter((row) => draft.selected.has(row.machine_ref)), [draft]);
  const changes = React.useMemo(() => operatorPermissionChanges(original, rows, filter), [original, rows, filter]);
  const dirty = React.useMemo(() => !samePermissionRows(rows, original), [rows, original]);
  const owner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    dirty: lifecycle.guardDirty(dirty, { done, busy: command.busy }),
    message: '可操作设备有尚未保存的修改。',
  });
  async function close(detail) {
    if ((disabled && !done) || settlement.loading) return;
    if (
      !(detail && detail.guardConfirmed === true && detail.guardOwner === owner) &&
      !(await WorkbenchGuards.confirmLeave({ owner }))
    )
      return;
    onClose();
  }
  function resetCommand() {
    if (command.phase !== 'idle' && !command.busy) command.reset();
  }
  function change(next) {
    if (!command.stale) resetCommand();
    setDraft(next);
    setConfirming(false);
    setError(null);
  }
  function edit(ref, key, value) {
    change({ ...draft, rows: draft.rows.map((row) => (row.machine_ref === ref ? { ...row, [key]: value } : row)) });
  }
  // 单台勾选、组内全选和表格“解除关联”都只改提交集合，属性草稿按设备留着，再勾回沿用；
  // 本窗还没有属性草稿的设备才是真正的新关系，按普通、非主操加进来。
  function toggle(machines, checked) {
    if (machines.every((machine) => draft.selected.has(machine.machine_ref) === checked)) return;
    const selected = new Set(draft.selected),
      known = new Set(draft.rows.map((row) => row.machine_ref));
    for (const machine of machines) {
      if (checked) selected.add(machine.machine_ref);
      else selected.delete(machine.machine_ref);
    }
    const added = checked
      ? machines
          .filter((machine) => !known.has(machine.machine_ref))
          .map((machine) => ({
            machine_ref: machine.machine_ref,
            business_code: machine.business_code,
            label: machine.label,
            skill_level: 'normal',
            is_primary: 'no',
          }))
      : [];
    change({ rows: draft.rows.concat(added), selected });
  }
  // 重读人员详情并发布给宿主；只有人员详情 404 才说明这个人已不存在。
  async function reload() {
    if (disabled || lifecycle.retired) return;
    await reread.run(
      (signal) => {
        setError(null);
        return api.detail('operator', current.ref, signal);
      },
      {
        onCommit: (latest) => {
          onDetailRefreshed(latest);
          setConfirming(false);
        },
        onError: (problem) => {
          if (isEntityNotFound(problem)) {
            lifecycle.retire();
            setConfirming(false);
          } else onDetailLoadFailed();
          setError(problem);
        },
      },
    );
  }
  function acceptReview() {
    if (!review || disabled || lifecycle.inactive) return;
    resetCommand();
    const merged = mergePermissionRows(rows, original, review.relationships.machine_permissions);
    const mergedRefs = new Set(merged.rows.map((row) => row.machine_ref));
    setBase(detailResult);
    setDraft({
      rows: merged.rows.concat(draft.rows.filter((row) => !mergedRefs.has(row.machine_ref))),
      selected: mergedRefs,
    });
    setConfirming(false);
    setError(merged.notice ? failure(merged.notice) : null);
  }
  function openConfirm() {
    if (disabled || reason || lifecycle.inactive) return;
    setError(null);
    setConfirming(true);
  }
  function confirmPermissions() {
    if (disabled || reason || lifecycle.inactive) return;
    setError(null);
    command.submit('operator', 'machine_permissions', current.ref, {
      changes: changes.map(({ machine_ref, op, before_state, after_state }) => ({
        machine_ref,
        op,
        before_state,
        after_state,
      })),
    });
  }
  const anyShown =
    !filter ||
    groups.some((group) =>
      group.machines.some((machine) => (machine.business_code + ' ' + machine.label).toLowerCase().includes(filter)),
    );
  return (
    <div className="wb-machine-permissions-host">
      <Modal
        title={'可操作设备 · ' + current.business_code + ' · ' + current.label}
        icon="machine"
        onClose={close}
        guardOwner={owner}
        locked={command.busy || busy || settlement.loading}
        footer={
          <>
            <Button onClick={close} disabled={command.busy || busy || settlement.loading}>
              {done || lifecycle.inactive ? '关闭' : '取消'}
            </Button>
            {!done && confirming && (
              <Button disabled={disabled || lifecycle.inactive} onClick={() => setConfirming(false)}>
                返回修改
              </Button>
            )}
            {!done && (
              <Button
                icon="save"
                className="btn primary"
                reason={busy ? undefined : reason}
                busy={confirming && command.busy}
                disabled={disabled || lifecycle.inactive}
                onClick={confirming ? confirmPermissions : openConfirm}
              >
                {confirming ? '确认保存' : '保存设备关联'}
              </Button>
            )}
          </>
        }
      >
        <div className="modal-b scroll wb-machine-permissions" ref={bodyRef}>
          <p>
            可操作设备决定这个人能分配到哪些设备。下面按工种列出全部设备，勾选就是可以操作，一台设备能做几个工种就在几个组里出现。工种技能在人员资料中单独维护；标成主操的设备会优先安排这个人，一个人可以有多台主操设备。
          </p>
          {!done && (
            <div className="toolbar">
              <label className="search">
                <span className="ic">
                  <Icon name="search" />
                </span>
                <input
                  type="search"
                  aria-label="筛选设备"
                  placeholder="设备编号、名称"
                  value={search}
                  disabled={editLocked}
                  onChange={(event) => setSearch(event.target.value)}
                />
              </label>
              {filter && (
                <span className="muted">只显示编号或名称含“{search.trim()}”的设备；没显示的设备勾选不变。</span>
              )}
            </div>
          )}
          <ErrorBox error={read.error} />
          {read.error && !done && (
            <Button icon="refresh-cw" disabled={disabled} onClick={read.reload}>
              刷新设备列表
            </Button>
          )}
          {read.loading && <p role="status">正在读取全部设备…</p>}
          {!done &&
            groups.map((group) => (
              <MachineGroup
                key={group.key}
                group={group}
                filter={filter}
                selectedRefs={draft.selected}
                disabled={editLocked}
                onToggle={toggle}
              />
            ))}
          {!done && read.result && !groups.length && <p className="muted">还没有登记设备。</p>}
          {!done && groups.length > 0 && !anyShown && <p className="muted">没有符合筛选条件的设备。</p>}
          <div className="wb-table-frame">
            <table className="wb-table">
              <caption>全部可操作设备（{rows.length} 台）</caption>
              <thead>
                <tr>
                  <th scope="col">设备</th>
                  <th scope="col">技能等级</th>
                  <th scope="col">主操设备</th>
                  <th scope="col">操作</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((row) => (
                  <tr key={row.machine_ref}>
                    <td>
                      {row.business_code} · {row.label}
                    </td>
                    <td>
                      <PermissionSelect
                        value={row.skill_level}
                        choices={levels}
                        label={'技能等级 ' + row.business_code}
                        disabled={editLocked}
                        onChange={(value) => edit(row.machine_ref, 'skill_level', value)}
                      />
                    </td>
                    <td>
                      <PermissionSelect
                        value={row.is_primary}
                        choices={primaries}
                        label={'主操设备 ' + row.business_code}
                        disabled={editLocked}
                        onChange={(value) => edit(row.machine_ref, 'is_primary', value)}
                      />
                    </td>
                    <td>
                      <Button disabled={editLocked} onClick={() => toggle([row], false)}>
                        解除关联
                      </Button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            {!rows.length && <p className="muted">尚未设置可操作设备。</p>}
          </div>
          {confirming && !done && (
            <section ref={confirmRef} className="wb-permission-preview" aria-label="本次变更确认">
              <h3>本次变更确认（共 {changes.length} 项）</h3>
              {changes.length ? (
                <ul>
                  {changes.map((item) => (
                    <li key={item.machine_ref}>
                      <strong>{{ add: '新增关联', remove: '解除关联', update: '修改关联' }[item.op]}</strong>：
                      {item.business_code} · {item.label}
                      {item.op === 'update' && (
                        <>
                          {item.before_state.skill_level !== item.after_state.skill_level && (
                            <span>
                              ；技能等级：{display('skill_level', item.before_state.skill_level)} →{' '}
                              {display('skill_level', item.after_state.skill_level)}
                            </span>
                          )}
                          {item.before_state.is_primary !== item.after_state.is_primary && (
                            <span>
                              ；主操设备：{display('is_primary', item.before_state.is_primary)} →{' '}
                              {display('is_primary', item.after_state.is_primary)}
                            </span>
                          )}
                        </>
                      )}
                      {item.hiddenByFilter && <span className="wb-badge warn">当前筛选未显示</span>}
                    </li>
                  ))}
                </ul>
              ) : (
                <p>设备关联没有变化。</p>
              )}
              <p className="muted">保存后，新的资源分配按这份设备关联判断；已保存的计划和报工记录保留。</p>
            </section>
          )}
          <ErrorBox ref={previewErrorRef} error={error} />
          <div ref={commandFeedbackRef}>
            <Feedback command={command} settlement={settlement} />
          </div>
          {!done && (detailLoadFailed || error || command.error || stale) && (
            <Button icon="refresh-cw" busy={reread.loading} disabled={disabled || lifecycle.retired} onClick={reload}>
              {WorkbenchTerms.refresh_latest}
            </Button>
          )}
          {review && !done && !lifecycle.retired && (
            <div role="status">
              <p>
                已读到最新设备关联（共 {review.relationships.machine_permissions.length}{' '}
                台），采用后会合并你的修改，并保留其他页面已解除的授权。
              </p>
              <Button icon="check" disabled={disabled || lifecycle.inactive} onClick={acceptReview}>
                采用最新资料并保留编辑
              </Button>
            </div>
          )}
          {done && <SavedResult settlement={settlement} subject="人员资料" />}
        </div>
      </Modal>
    </div>
  );
}

const authorizedRefs = (operators) =>
  new Set(operators.filter((row) => row.authorization !== null).map((row) => row.operator_ref));
const sameSet = (a, b) => a.size === b.size && Array.from(a).every((item) => b.has(item));
function machineOperatorChanges(operators, selectedRefs, filter) {
  const changes = [];
  const isHidden = (row) => Boolean(filter && !`${row.business_code} ${row.label}`.toLowerCase().includes(filter));
  for (const row of operators) {
    const had = row.authorization !== null;
    const has = selectedRefs.has(row.operator_ref);
    if (!had && has) {
      changes.push({
        operator_ref: row.operator_ref,
        business_code: row.business_code,
        label: row.label,
        op: 'add',
        before_state: null,
        after_state: { skill_level: 'normal', is_primary: 'no' },
        hiddenByFilter: isHidden(row),
      });
    } else if (had && !has) {
      changes.push({
        operator_ref: row.operator_ref,
        business_code: row.business_code,
        label: row.label,
        op: 'remove',
        before_state: {
          skill_level: row.authorization.skill_level,
          is_primary: row.authorization.is_primary,
        },
        after_state: null,
        hiddenByFilter: isHidden(row),
      });
    }
  }
  return changes;
}
// 设备侧三方合并：远端已解除的授权绝不复活，远端新授权的人员保留不误删；已不在最新候选中的本地新增给出冲突提示。
function mergeOperatorSelection(localSet, prevOperators, freshOperators) {
  const prevAuth = authorizedRefs(prevOperators);
  const freshAuth = authorizedRefs(freshOperators);
  const freshByRef = new Map(freshOperators.map((row) => [row.operator_ref, row]));
  const prevByRef = new Map(prevOperators.map((row) => [row.operator_ref, row]));
  const merged = new Set(),
    conflicts = [];
  for (const row of freshOperators) {
    const ref = row.operator_ref;
    if (freshAuth.has(ref)) {
      if (!(prevAuth.has(ref) && !localSet.has(ref))) merged.add(ref);
    } else if (!prevAuth.has(ref) && localSet.has(ref)) {
      merged.add(ref);
    }
  }
  for (const ref of localSet) {
    if (freshByRef.has(ref) || prevAuth.has(ref)) continue;
    const prev = prevByRef.get(ref);
    conflicts.push(
      (prev ? prev.business_code + ' ' + prev.label : '所选人员') + ' 已不在最新可选人员中，已取消本次新增',
    );
  }
  return { selected: merged, notice: reconcileNotice({ conflicts }) };
}
// 按原状态分组展示人员；全选/取消只作用于本组当前显示的人员，筛掉的人员勾选不变。
function OperatorGroup({ title, operators, filter, selectedRefs, disabled, onToggle }) {
  const shown = filter
    ? operators.filter((row) => (row.business_code + ' ' + row.label).toLowerCase().includes(filter))
    : operators;
  if (!shown.length) return null;
  const chosen = operators.filter((row) => selectedRefs.has(row.operator_ref)).length;
  const all = shown.every((row) => selectedRefs.has(row.operator_ref));
  return (
    <fieldset className="wb-permission-group">
      <legend>
        {title}（已选 {chosen} / 共 {operators.length} 人）
      </legend>
      <Button disabled={disabled} onClick={() => onToggle(shown, !all)}>
        {all ? '取消本组显示的人员' : '全选本组显示的人员'}
      </Button>
      <div className="chipline">
        {shown.map((row) => (
          <label className="chip wb-chip-wrap" key={row.operator_ref}>
            <input
              type="checkbox"
              aria-label={'可操作人员 ' + row.business_code}
              checked={selectedRefs.has(row.operator_ref)}
              disabled={disabled}
              onChange={(event) => onToggle([row], event.target.checked)}
            />
            {row.business_code} · {row.label}
            {row.authorization && (
              <span className="muted">
                （{display('skill_level', row.authorization.skill_level)}
                {row.authorization.is_primary === 'yes' ? ' · 主操' : ''}）
              </span>
            )}
            {row.status !== 'active' && <Status kind="operator" entity={row} />}
            {!row.qualified && <span className="muted">（工种资格不匹配，排产不算这条授权）</span>}
          </label>
        ))}
      </div>
    </fieldset>
  );
}
// 设备详情反向勾选人员：开窗自读该设备的全部现有授权人员（含停用、技能不匹配）与启用且合格的可新增候选；
// 本地计算差异清单并展示「本次变更确认」（跨筛选未显示项标「当前筛选未显示」），确认后单次 POST 提交稀疏 changes。
function MachineOperatorPermissions({ entity, command, onClose, settlement, Feedback }) {
  const api = APSResourceAPI.forNamespace('resources');
  const lifecycle = useSubjectLifecycle(entity.ref);
  const [latestRead, setLatestRead] = React.useState(null);
  const [readLoadFailed, setReadLoadFailed] = React.useState(false);
  const [base, setBase] = React.useState(null);
  const [autoRead, setAutoRead] = React.useState({ loading: true, error: null });
  const [selected, setSelected] = React.useState(() => new Set());
  const [search, setSearch] = React.useState('');
  const [confirming, setConfirming] = React.useState(false);
  const [error, setError] = React.useState(null);
  const bodyRef = React.useRef(null),
    confirmRef = React.useRef(null),
    previewErrorRef = React.useRef(null),
    commandFeedbackRef = React.useRef(null);
  const guardId = 'machine-operator-permissions-' + React.useId();
  const reread = useGuardedRun({ intent: command, getSubject: () => entity.ref });
  const autoSeq = React.useRef(0),
    autoController = React.useRef(null);
  function cancelAutoRead() {
    autoSeq.current += 1;
    if (autoController.current) {
      autoController.current.abort();
      autoController.current = null;
    }
  }
  function readInitial() {
    cancelAutoRead();
    const seq = autoSeq.current,
      controller = new AbortController();
    autoController.current = controller;
    setAutoRead({ loading: true, error: null });
    api.operatorPermissions(entity.ref, controller.signal).then(
      (latest) => {
        if (autoSeq.current !== seq) return;
        autoController.current = null;
        setLatestRead(latest);
        setReadLoadFailed(false);
        setBase(latest);
        setSelected(authorizedRefs(latest.data.operators));
        setAutoRead({ loading: false, error: null });
      },
      (problem) => {
        if (autoSeq.current !== seq) return;
        autoController.current = null;
        if (isEntityNotFound(problem)) lifecycle.retire();
        else setReadLoadFailed(true);
        setAutoRead({ loading: false, error: problem });
      },
    );
  }
  React.useEffect(() => {
    readInitial();
    return cancelAutoRead;
  }, [entity.ref]);
  React.useEffect(() => {
    if (confirming && confirmRef.current) confirmRef.current.scrollIntoView({ block: 'nearest' });
  }, [confirming]);
  const data = base && base.data;
  const operators = data ? data.operators : [];
  const originalRefs = React.useMemo(() => authorizedRefs(operators), [operators]);
  const { existingOperators, candidateOperators } = React.useMemo(
    () => ({
      existingOperators: operators.filter((row) => row.authorization !== null),
      candidateOperators: operators.filter((row) => row.authorization === null),
    }),
    [operators],
  );
  const busy = autoRead.loading || reread.loading;
  const done = command.phase === 'done',
    disabled = busy || command.busy || done;
  const editLocked = disabled || lifecycle.inactive || !data;
  const filter = search.trim().toLowerCase();
  const shownError = error || autoRead.error;
  useFormErrorReveal({ error, scopeRef: bodyRef, feedbackRef: previewErrorRef });
  useFormErrorReveal({ error: command.error, scopeRef: bodyRef, feedbackRef: commandFeedbackRef });
  const review =
    !autoRead.loading && !reread.loading && !readLoadFailed && latestRead !== null && latestRead !== base
      ? latestRead
      : null;
  const stale =
    (!lifecycle.retired && Boolean(data && command.stale && latestRead === base)) ||
    (!lifecycle.retired && C.stale(shownError));
  const reason = lifecycle.retired
    ? '当前设备已删除或不存在，请关闭。'
    : !data || readLoadFailed
      ? '最新人员关联尚未读取成功，请再次刷新或取消关闭。'
      : review
        ? '已读取最新人员关联，请先采用最新资料后再保存。'
        : stale
          ? '设备人员关联已变化，请先刷新最新资料核对后再保存。'
          : '';
  const changes = React.useMemo(
    () => machineOperatorChanges(operators, selected, filter),
    [operators, selected, filter],
  );
  const dirty = React.useMemo(() => Boolean(data) && !sameSet(selected, originalRefs), [data, selected, originalRefs]);
  const owner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    dirty: lifecycle.guardDirty(dirty, { done, busy: command.busy }),
    message: '可操作人员有尚未保存的修改。',
  });
  async function close(detail) {
    if ((disabled && !done) || settlement.loading) return;
    if (
      !(detail && detail.guardConfirmed === true && detail.guardOwner === owner) &&
      !(await WorkbenchGuards.confirmLeave({ owner }))
    )
      return;
    cancelAutoRead();
    onClose();
  }
  function resetCommand() {
    if (command.phase !== 'idle' && !command.busy) command.reset();
  }
  function toggle(rows, checked) {
    const next = new Set(selected);
    let mutated = false;
    for (const row of rows) {
      if (checked && !next.has(row.operator_ref)) {
        next.add(row.operator_ref);
        mutated = true;
      } else if (!checked && next.has(row.operator_ref)) {
        next.delete(row.operator_ref);
        mutated = true;
      }
    }
    if (!mutated) return;
    if (!command.stale) resetCommand();
    setSelected(next);
    setConfirming(false);
    setError(null);
  }
  async function reload() {
    if (disabled || lifecycle.retired) return;
    await reread.run(
      (signal) => {
        cancelAutoRead();
        setAutoRead({ loading: false, error: null });
        setError(null);
        return api.operatorPermissions(entity.ref, signal);
      },
      {
        onCommit: (latest) => {
          setLatestRead(latest);
          setReadLoadFailed(false);
          if (!base) {
            setBase(latest);
            setSelected(authorizedRefs(latest.data.operators));
          }
          setConfirming(false);
        },
        onError: (problem) => {
          if (isEntityNotFound(problem)) {
            lifecycle.retire();
            setConfirming(false);
          } else setReadLoadFailed(true);
          setError(problem);
        },
      },
    );
  }
  function acceptReview() {
    if (!review || disabled || lifecycle.inactive) return;
    resetCommand();
    const merged = mergeOperatorSelection(selected, operators, review.data.operators);
    setBase(review);
    setSelected(merged.selected);
    setConfirming(false);
    setError(merged.notice ? failure(merged.notice) : null);
  }
  function openConfirm() {
    if (disabled || reason || lifecycle.inactive || !data) return;
    setError(null);
    setConfirming(true);
  }
  function confirmPermissions() {
    if (disabled || reason || lifecycle.inactive || !data) return;
    setError(null);
    command.submit('machine', 'operator_permissions', entity.ref, {
      changes: changes.map(({ operator_ref, op, before_state, after_state }) => ({
        operator_ref,
        op,
        before_state,
        after_state,
      })),
    });
  }
  const anyShown =
    !filter || operators.some((row) => (row.business_code + ' ' + row.label).toLowerCase().includes(filter));
  return (
    <div className="wb-machine-permissions-host">
      <Modal
        title={'可操作人员 · ' + entity.business_code + ' · ' + entity.label}
        icon="users"
        onClose={close}
        guardOwner={owner}
        locked={command.busy || busy || settlement.loading}
        footer={
          <>
            <Button onClick={close} disabled={command.busy || busy || settlement.loading}>
              {done || lifecycle.inactive ? '关闭' : '取消'}
            </Button>
            {!done && confirming && (
              <Button disabled={disabled || lifecycle.inactive} onClick={() => setConfirming(false)}>
                返回修改
              </Button>
            )}
            {!done && (
              <Button
                icon="save"
                className="btn primary"
                reason={busy ? undefined : reason}
                busy={confirming && command.busy}
                disabled={disabled || lifecycle.inactive}
                onClick={confirming ? confirmPermissions : openConfirm}
              >
                {confirming ? '确认保存' : '保存人员关联'}
              </Button>
            )}
          </>
        }
      >
        <div className="modal-b scroll wb-machine-permissions" ref={bodyRef}>
          <p>
            勾选可操作这台设备的人员。已有授权人员（含请假、停用或技能不匹配）保留原有技能等级与主操标记；新勾选的人员按普通、非主操新增；取消勾选即解除授权。
          </p>
          {!done && (
            <div className="toolbar">
              <label className="search">
                <span className="ic">
                  <Icon name="search" />
                </span>
                <input
                  type="search"
                  aria-label="筛选人员"
                  placeholder="工号、姓名"
                  value={search}
                  disabled={editLocked}
                  onChange={(event) => setSearch(event.target.value)}
                />
              </label>
              {filter && (
                <span className="muted">只显示工号或姓名含“{search.trim()}”的人员；没显示的人员勾选不变。</span>
              )}
            </div>
          )}
          {autoRead.loading && <p role="status">正在读取可操作人员…</p>}
          {!done && data && (
            <>
              <OperatorGroup
                title="当前已授权人员"
                operators={existingOperators}
                filter={filter}
                selectedRefs={selected}
                disabled={editLocked}
                onToggle={toggle}
              />
              <OperatorGroup
                title="可新增的在岗合格人员"
                operators={candidateOperators}
                filter={filter}
                selectedRefs={selected}
                disabled={editLocked}
                onToggle={toggle}
              />
              {!operators.length && <p className="muted">当前没有已授权人员，也没有符合本设备工种的在岗候选人员。</p>}
              {operators.length > 0 && !anyShown && <p className="muted">没有符合筛选条件的人员。</p>}
            </>
          )}
          {confirming && !done && (
            <section ref={confirmRef} className="wb-permission-preview" aria-label="本次变更确认">
              <h3>本次变更确认（共 {changes.length} 项）</h3>
              {changes.length ? (
                <ul>
                  {changes.map((item) => (
                    <li key={item.operator_ref}>
                      <strong>{{ add: '新增关联', remove: '解除关联' }[item.op]}</strong>：{item.business_code} ·{' '}
                      {item.label}
                      {item.op === 'add' && <span className="muted">（按普通、非主操新增）</span>}
                      {item.hiddenByFilter && <span className="wb-badge warn">当前筛选未显示</span>}
                    </li>
                  ))}
                </ul>
              ) : (
                <p>人员关联没有变化。</p>
              )}
              <p className="muted">保存后，新的资源分配按这份人员关联判断；已保存的计划和报工记录保留。</p>
            </section>
          )}
          <ErrorBox ref={previewErrorRef} error={shownError} />
          <div ref={commandFeedbackRef}>
            <Feedback command={command} settlement={settlement} />
          </div>
          {!done && (readLoadFailed || shownError || command.error || stale) && (
            <Button icon="refresh-cw" busy={reread.loading} disabled={disabled || lifecycle.retired} onClick={reload}>
              {WorkbenchTerms.refresh_latest}
            </Button>
          )}
          {review && !done && !lifecycle.retired && (
            <div role="status">
              <p>
                已读到最新人员关联（共 {authorizedRefs(review.data.operators).size}{' '}
                人已授权），采用后会合并你的修改，并保留其他页面已解除的授权。
              </p>
              <Button icon="check" disabled={disabled || lifecycle.inactive} onClick={acceptReview}>
                采用最新资料并保留编辑
              </Button>
            </div>
          )}
          {done && <SavedResult settlement={settlement} subject="设备资料" />}
        </div>
      </Modal>
    </div>
  );
}
OperatorMachinePermissions.Machine = MachineOperatorPermissions;

export { OperatorMachinePermissions, MachineOperatorPermissions };
export default OperatorMachinePermissions;
