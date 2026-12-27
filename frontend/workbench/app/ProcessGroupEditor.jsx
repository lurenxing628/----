import APSProcessAPI from './ProcessAPI.js';
import P from './ProcessContract.js';
import { ProcessSourcePicker, supplierChoice } from './ProcessSourceEditor.jsx';
import E from './ProcessStageEditor.jsx';
import { Button, CommandAction, FieldCell, Modal, useFormErrorReveal, useRevealSignal } from './ResourceControls.jsx';
import { Feedback } from './ResourceForms.jsx';
import C from './resource-contract.js';
import { failure, parseDecimalText, reconcileNotice, sameNumText, sameRefSet } from './shared/contract/kit.js';
import React, { createPortal } from './shared/runtime/react.js';
import { rejectSent } from './shared/session/command-session.js';
import { usePublishedPreview } from './shared/session/preview-session.js';

const build = () => ({ groups: [], discard_group_refs: [] });
function sameGroupDraft(a, b) {
  if (a.groups.length !== b.groups.length || !sameRefSet(a.discard_group_refs, b.discard_group_refs)) return false;
  return a.groups.every((row, index) => {
    const other = b.groups[index];
    return (
      row.key === other.key &&
      row.ref === other.ref &&
      row.supplier_ref === other.supplier_ref &&
      sameNumText(row.total_days, other.total_days) &&
      sameRefSet(row.operation_refs, other.operation_refs)
    );
  });
}
function reconcile(draft, before, after, original) {
  const beforeGroups = new Map(before.external_groups.map((row) => [row.ref, row]));
  const afterGroups = new Map(after.external_groups.map((row) => [row.ref, row]));
  const operationRefs = new Set(
    E.active(after)
      .filter((row) => row.source === 'external')
      .map((row) => row.ref),
  );
  const groups = [],
    conflicts = [],
    discard = [];
  const groupTitle = (row) => '外协组 ' + row.start_sequence + ' 至 ' + row.end_sequence;
  draft.groups.forEach((row) => {
    if (row.ref !== null) {
      const prev = beforeGroups.get(row.ref),
        fresh = afterGroups.get(row.ref);
      if (!fresh) {
        conflicts.push(groupTitle(prev) + '已被移除');
        return;
      }
      const prevMembers = E.groupMembers(before, row.ref);
      const freshMembers = E.groupMembers(after, row.ref);
      const localMembers = row.operation_refs.filter((ref) => operationRefs.has(ref));
      const prevSupplier = prev.supplier_ref;
      const prevDays = prev.total_days !== null ? String(prev.total_days) : '';
      const freshDays = fresh.total_days !== null ? String(fresh.total_days) : '';
      const localChanged =
        !sameRefSet(row.operation_refs, prevMembers) ||
        row.supplier_ref !== prevSupplier ||
        !sameNumText(row.total_days, prevDays);
      const remoteChanged =
        !sameRefSet(freshMembers, prevMembers) ||
        fresh.supplier_ref !== prevSupplier ||
        !sameNumText(freshDays, prevDays);
      const sameAsFresh =
        sameRefSet(localMembers, freshMembers) &&
        row.supplier_ref === fresh.supplier_ref &&
        sameNumText(row.total_days, freshDays);
      if (localChanged && !remoteChanged) {
        groups.push({ ...row, operation_refs: localMembers });
      } else {
        if (localChanged && remoteChanged && !sameAsFresh) {
          conflicts.push(groupTitle(fresh) + '成员工序、供应商与合并周期');
        }
        groups.push({
          ...row,
          operation_refs: freshMembers,
          supplier_ref: fresh.supplier_ref,
          supplier_label: fresh.supplier_label,
          total_days: freshDays,
        });
      }
      return;
    }
    const refs = row.operation_refs.filter((ref) => operationRefs.has(ref));
    if (refs.length < row.operation_refs.length) {
      if (refs.length > 0) {
        conflicts.push('新增外协组成员工序与合并周期');
        groups.push({ ...row, operation_refs: refs, total_days: '' });
      } else {
        conflicts.push('新增外协组（已选工序已改为非外协或失效）');
      }
    } else if (refs.length > 0 || row.operation_refs.length === 0) {
      groups.push({ ...row, operation_refs: refs });
    }
  });
  draft.discard_group_refs.forEach((ref) => {
    const prev = beforeGroups.get(ref),
      fresh = afterGroups.get(ref);
    if (!fresh) return;
    const remoteChanged =
      !sameRefSet(E.groupMembers(after, ref), E.groupMembers(before, ref)) ||
      fresh.supplier_ref !== prev.supplier_ref ||
      !sameNumText(fresh.total_days, prev.total_days);
    if (remoteChanged) conflicts.push(groupTitle(fresh) + '已有新改动，已取消解除');
    else discard.push(ref);
  });
  return {
    draft: { groups, discard_group_refs: discard },
    baseline: original,
    conflicts,
    notice: reconcileNotice({ conflicts }),
  };
}
// 提交的 groups 与草稿同序：第 i 段的整段周期报 groups.<i>.total_days（后端预检与提交同一口径）。
const totalPath = (index) => 'groups.' + index + '.total_days';
function input(draft) {
  const message = '每组请选择至少 2 道连续外协工序、供应商，并填写合并周期。';
  return {
    groups: draft.groups.map((row, index) => {
      if (row.operation_refs.length < 2 || !row.supplier_ref) throw failure(message);
      // 整段周期提交前只确认能解析成十进制有限数；取值范围由后端校验。
      const parsed = parseDecimalText(row.total_days);
      if (parsed === null) throw failure(message, { fields: [{ path: totalPath(index), message }] });
      return { ref: row.ref, operation_refs: row.operation_refs, supplier_ref: row.supplier_ref, total_days: parsed };
    }),
    discard_group_refs: draft.discard_group_refs,
  };
}
function ProcessGroupEditor({
  basis,
  command,
  guardOwner,
  disabled,
  subjectRetired,
  onDirty,
  onReloadPart,
  reloadingPart,
  onClose,
}) {
  const model = E.useDraft({
    basis,
    command,
    token: E.snapshotOf,
    stage: 'groups',
    build,
    reconcile,
    onDirty,
    sameDraft: sameGroupDraft,
    reloadingPart,
    subjectRetired,
  });
  const retired = model.retired;
  const entity = model.base.data,
    draft = model.draft;
  const operations = React.useMemo(() => E.active(entity), [entity]);
  const externalOperations = React.useMemo(() => operations.filter((op) => op.source === 'external'), [operations]);
  const paging = E.usePage(operations);
  const [editing, setEditing] = React.useState(null),
    [picker, setPicker] = React.useState(null),
    [discard, setDiscard] = React.useState(false);
  const serial = React.useRef(0),
    reviewRoot = React.useRef(null),
    bodyRef = React.useRef(null),
    commandFeedbackRef = React.useRef(null),
    stageErrorRef = React.useRef(null),
    locate = useRevealSignal();
  // 确认保存送出的是这份预检签出的写票；确认被拒或重检被服务端明确拒绝即撤下（规则见 preview-session.js）。
  const previewSession = usePublishedPreview({
    intent: command,
    guardOwner,
    getSubject: () => entity.ref,
    tokenOf: (value) => value.response.data.write_context.write_token,
  });
  const checking = previewSession.loading;
  const preview = previewSession.value;
  const blocked = disabled || command.busy || command.refreshing || command.phase === 'done';
  const editLocked = blocked || retired || checking || Boolean(command.unconfirmed);
  const current = draft.groups.find((row) => row.key === editing);
  // 本页预检的错误优先；否则是上次确认保存被拒的错误。
  const shownError = model.error || command.error;
  const fieldErrors = C.fieldErrors(shownError);
  const isSupplierQualificationError =
    Boolean(shownError) &&
    (shownError.code === 'supplier_unavailable' || shownError.code === 'supplier_capability_mismatch');
  const memberErrorKeys = isSupplierQualificationError
    ? ['external_group_ref']
    : ['external_group_ref', 'supplier_ref'];
  function groupErrorFields(row, index) {
    if (!fieldErrors.length) return [];
    const paths = new Set([totalPath(index)]);
    row.operation_refs.forEach((ref) => {
      paths.add('operations.' + ref + '.external_group_ref');
      paths.add('operations.' + ref + '.supplier_ref');
    });
    return fieldErrors.filter((field) => paths.has(field.path));
  }
  const currentIndex = current ? draft.groups.indexOf(current) : -1;
  const currentErrors = current ? groupErrorFields(current, currentIndex) : [];
  const currentErrorPaths = new Set(currentErrors.map((field) => field.path));
  const currentSupplierField = isSupplierQualificationError
    ? currentErrors.find((field) => field.path.endsWith('.supplier_ref')) || null
    : null;
  const errorTarget = current
    ? E.errorPage({ fields: currentErrors }, operations, paging.page.size, memberErrorKeys)
    : null;
  useFormErrorReveal({ error: model.error, scopeRef: bodyRef, feedbackRef: stageErrorRef, active: !picker });
  useFormErrorReveal({ error: command.error, scopeRef: bodyRef, feedbackRef: commandFeedbackRef, active: !picker });
  useFormErrorReveal({ error: locate.signal, scopeRef: bodyRef, feedbackRef: stageErrorRef, active: !picker });
  const validPreview =
    !retired &&
    !model.loadFailed &&
    preview &&
    preview.draft === draft &&
    preview.base === model.base &&
    !model.busy &&
    !model.review &&
    !model.stale
      ? preview
      : null;
  const reason = retired
    ? '当前零件已删除或不存在，请关闭弹窗。'
    : model.busy
      ? '正在读取最新资料。'
      : model.loadFailed
        ? '最新资料尚未刷新成功，请再次刷新或取消关闭。'
        : model.review
          ? '请先核对最新资料。'
          : model.stale
            ? '零件资料已更新，请先点「刷新最新资料」后再预检。'
            : entity.workflow.route.state !== 'confirmed'
              ? '请先保存路线。'
              : !model.dirty
                ? '请先新增、修改或解除外协组。'
                : '';
  // 确认按钮与 save() 读同一份条件：当前已发布、且与草稿和依据对得上的预检。
  const confirmable = !blocked && !retired && !checking && validPreview !== null && !reason;
  const membershipKey = draft.groups.map((row) => row.key + ':' + row.operation_refs.join(',')).join('|');
  // 工序归属索引单遍建立：先记下每道工序被草稿里哪些段选中（正在编辑的段之外的段占用的记为“已选入另一段”），
  // 再按路线顺序走一遍外协工序分进各段；空段得到空成员表，同一工序被几段同时选中时各段都列它。
  const { membersByKey, elsewhereSet } = React.useMemo(() => {
    const map = new Map(),
      keysByRef = new Map(),
      elsewhere = new Set();
    draft.groups.forEach((row) => {
      map.set(row.key, []);
      row.operation_refs.forEach((ref) => {
        if (!keysByRef.has(ref)) keysByRef.set(ref, new Set());
        keysByRef.get(ref).add(row.key);
        if (row.key !== editing) elsewhere.add(ref);
      });
    });
    externalOperations.forEach((op) => {
      if (keysByRef.has(op.ref)) keysByRef.get(op.ref).forEach((key) => map.get(key).push(op));
    });
    return { membersByKey: map, elsewhereSet: elsewhere };
  }, [externalOperations, membershipKey, editing]);
  React.useEffect(
    () => () => {
      onDirty('groups', false);
    },
    [],
  );
  React.useEffect(() => {
    if (!validPreview || !reviewRoot.current) return undefined;
    const frame = requestAnimationFrame(() => {
      if (reviewRoot.current) {
        reviewRoot.current.focus();
        reviewRoot.current.scrollIntoView({ block: 'nearest' });
      }
    });
    return () => cancelAnimationFrame(frame);
  }, [validPreview]);
  // 改了草稿：旧预检作废，被拒的提交和它的标红一起清掉（段序号随草稿变，不能留着指错段）。
  function edit(next) {
    previewSession.clear();
    model.edit(next);
    command.clearRejection();
  }
  function patch(values) {
    edit((old) => ({ ...old, groups: old.groups.map((row) => (row.key === editing ? { ...row, ...values } : row)) }));
  }
  function openDraftGroup(row, index) {
    setEditing(row.key);
    const targetField = groupErrorFields(row, index)[0];
    if (!targetField) return;
    const memberTarget = E.errorPage({ fields: [targetField] }, operations, paging.page.size, memberErrorKeys);
    if (memberTarget) {
      paging.setQuery('');
      paging.setNumber(memberTarget.page);
    }
    locate.trigger({ fields: [targetField] });
  }
  function start(group) {
    if (group) {
      const existingIndex = draft.groups.findIndex((item) => item.key === group.ref);
      if (existingIndex >= 0) {
        openDraftGroup(draft.groups[existingIndex], existingIndex);
        return;
      }
    }
    const row = group
      ? {
          key: group.ref,
          ref: group.ref,
          operation_refs: externalOperations.filter((op) => op.external_group_ref === group.ref).map((op) => op.ref),
          supplier_ref: group.supplier_ref,
          supplier_label: group.supplier_label,
          total_days: group.total_days === null ? '' : String(group.total_days),
        }
      : {
          key: 'new-' + ++serial.current,
          ref: null,
          operation_refs: [],
          supplier_ref: null,
          supplier_label: null,
          total_days: '',
        };
    edit((old) => ({
      ...old,
      groups: old.groups.concat(row),
      discard_group_refs: old.discard_group_refs.filter((ref) => ref !== row.ref),
    }));
    setEditing(row.key);
  }
  function remove(row) {
    edit((old) => ({ ...old, groups: old.groups.filter((item) => item.key !== row.key) }));
    if (editing === row.key) setEditing(null);
  }
  function detach(group) {
    edit((old) => ({
      groups: old.groups.filter((row) => row.ref !== group.ref),
      discard_group_refs: old.discard_group_refs.includes(group.ref)
        ? old.discard_group_refs.filter((ref) => ref !== group.ref)
        : old.discard_group_refs.concat(group.ref),
    }));
    if (editing === group.ref) setEditing(null);
  }
  function close() {
    if (!blocked && !checking) {
      if ((!retired && model.dirty) || command.unconfirmed) setDiscard(true);
      else {
        previewSession.cancel();
        onClose();
      }
    }
  }
  async function check() {
    if (blocked || retired || checking || reason) return;
    let body;
    try {
      body = input(draft);
    } catch (problem) {
      model.setError(problem);
      return;
    }
    const baseSnap = model.base,
      draftSnap = draft;
    await previewSession.run(
      async (signal) => {
        // 本页的错误归这次读取；上一笔确认的反馈留到新预检发布时才结束。
        model.setError(null);
        const response = await APSProcessAPI.stagePreview(
          entity.ref,
          'groups_confirm',
          body,
          baseSnap.meta.snapshot_ref,
          signal,
        );
        return { response, body, draft: draftSnap, base: baseSnap };
      },
      {
        onError: (problem) => {
          rejectSent(command.ledger, baseSnap.meta.snapshot_ref, problem);
          model.setError(problem);
        },
      },
    );
  }
  async function save() {
    if (command.unconfirmed || !confirmable) return;
    await command.submit(
      'process',
      'groups_confirm',
      entity.ref,
      validPreview.response.data.write_context,
      validPreview.body,
    );
  }
  async function reloadLatest() {
    if (blocked || retired || checking || model.busy) return;
    let staged = null;
    await previewSession.run(
      async (signal) => {
        staged = await onReloadPart(signal);
        if (!staged) return undefined;
        return null;
      },
      {
        canCommit: () => staged.commit(),
        onCommit: () => {
          if (model.commitReload(staged.fresh)) command.clearRejection({ includeStale: true });
        },
        onError: (problem) => {
          model.setError(problem);
        },
      },
    );
  }
  function acceptLatest() {
    if (retired) return;
    const advanced = model.accept();
    previewSession.clear();
    if (advanced) command.clearRejection({ includeStale: true });
  }
  const feedbackModel = { ...model, reload: reloadLatest, accept: acceptLatest };
  const editedRefs = new Set(draft.groups.map((row) => row.ref).filter(Boolean)),
    removedRefs = new Set(draft.discard_group_refs);
  const currentMembers = current ? membersByKey.get(current.key) : [];
  const losesSelections = Boolean(
    model.preview && (!sameGroupDraft(draft, model.preview.draft) || model.preview.conflicts.length > 0),
  );
  function label(fact) {
    return fact
      ? '工序 ' +
          (fact.sequences.join('、') || '无有效成员') +
          '；供应商 ' +
          (fact.supplier_label || fact.supplier_id || '未选') +
          '；' +
          (fact.merge_mode === 'merged' ? '整组 ' + E.value(fact.total_days) + ' 天' : '逐序周期')
      : '无';
  }
  return createPortal(
    <div className="plana process-detail" data-process-group-editor>
      <Modal
        title="管理合并外协组"
        icon="chart-gantt"
        onClose={close}
        locked={blocked || checking}
        suspended={!!picker}
        footer={
          <>
            <Button disabled={blocked || checking} onClick={close}>
              {retired ? '关闭' : '返回工时'}
            </Button>
            <Button
              icon="list-checks"
              busy={checking && !model.busy}
              disabled={blocked || retired || checking}
              reason={reason}
              reasonDisplay="tooltip"
              onClick={check}
            >
              预检外协组
            </Button>
            <CommandAction
              pending={command.unconfirmed}
              busy={command.busy}
              locked={blocked || checking}
              onReplay={command.replay}
            >
              <Button
                busy={command.busy}
                className="btn primary"
                icon="save"
                disabled={!confirmable}
                reason={reason}
                onClick={save}
              >
                保存外协组
              </Button>
            </CommandAction>
          </>
        }
      >
        <div className="modal-b scroll" ref={bodyRef}>
          <p>
            一组表示一次送出、一次回厂。请选择路线中至少 2
            道连续且属于同一家供应商的外协工序；两次送出请分别建组。合并周期只计算一次，保存后系统会自动更新工时资料状态。
          </p>
          <p className="muted">
            拆分时先缩小原组的工序范围，再新增另一组；解除后各工序恢复原逐序周期，原来未填写的请补齐。未编辑的组及历史记录保留。
          </p>
          <div className="toolbar">
            <h3>已有外协组</h3>
            <span className="tb-spacer" />
            <Button icon="plus" disabled={editLocked} onClick={() => start(null)}>
              新增外协组
            </Button>
          </div>
          <div className="wb-table-frame">
            <table className="tbl wb-table" aria-label="已有外协组">
              <thead>
                <tr>
                  <th scope="col">工序范围</th>
                  <th scope="col">供应商</th>
                  <th scope="col">周期</th>
                  <th scope="col">本次操作</th>
                </tr>
              </thead>
              <tbody>
                {entity.external_groups.map((row) => (
                  <tr key={row.ref} data-selected={current?.ref === row.ref}>
                    <td>
                      {row.start_sequence} 至 {row.end_sequence}
                    </td>
                    <td>{row.supplier_label || '未选'}</td>
                    <td>{row.merge_mode === 'merged' ? E.value(row.total_days) + ' 天（整组）' : '逐序设置'}</td>
                    <td>
                      <div className="rowact">
                        <Button className="mini" disabled={editLocked} onClick={() => start(row)}>
                          {editedRefs.has(row.ref) ? '继续编辑' : '修改范围 / 供应商'}
                        </Button>
                        <Button className="mini" disabled={editLocked} onClick={() => detach(row)}>
                          {removedRefs.has(row.ref) ? '撤销解除' : '解除此组'}
                        </Button>
                      </div>
                      {removedRefs.has(row.ref) && <span role="status">保存时解除</span>}
                    </td>
                  </tr>
                ))}
                {!entity.external_groups.length && (
                  <tr>
                    <td colSpan={4}>尚无外协组，可选择工序新增。</td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
          {!!draft.groups.length && (
            <section>
              <h3>本次新增 / 修改</h3>
              {draft.groups.map((row, index) => {
                const ownedField = row.key === editing ? null : groupErrorFields(row, index)[0] || null;
                // 正在编辑的组由下方对应可操作控件认领错误，其余组由本行「编辑」按钮认领，保证每条路径唯一归属。
                return (
                  <div className="toolbar" key={row.key}>
                    <span>
                      {row.ref ? '修改' : '新增'}外协组 · 工序{' '}
                      {membersByKey
                        .get(row.key)
                        .map((op) => op.sequence)
                        .join('、') || '待选择'}{' '}
                      · {row.supplier_label || '待选供应商'} · {row.total_days || '待填'} 天
                    </span>
                    <FieldCell path={ownedField ? ownedField.path : ''} error={ownedField ? shownError : null}>
                      <Button
                        disabled={editLocked}
                        aria-label={'编辑本次第 ' + (index + 1) + ' 组'}
                        onClick={() => openDraftGroup(row, index)}
                      >
                        编辑
                      </Button>
                    </FieldCell>
                    <Button disabled={editLocked} onClick={() => remove(row)}>
                      撤销本次编辑
                    </Button>
                  </div>
                );
              })}
            </section>
          )}
          {current && (
            <section>
              <h3>{current.ref ? '修改外协组' : '新增外协组'}</h3>
              <E.Search paging={paging} disabled={blocked || checking} />
              <div className="wb-table-frame">
                <table className="tbl wb-table wb-table--editable" aria-label="选择外协组工序">
                  <thead>
                    <tr>
                      <th scope="col">加入此组</th>
                      <th scope="col">工序</th>
                      <th scope="col">归属 / 供应商</th>
                    </tr>
                  </thead>
                  <tbody>
                    {paging.rows.map((row) => {
                      const elsewhere = elsewhereSet.has(row.ref);
                      const occupied =
                        row.external_group_ref &&
                        row.external_group_ref !== current.ref &&
                        !editedRefs.has(row.external_group_ref) &&
                        !removedRefs.has(row.external_group_ref);
                      const checked = current.operation_refs.includes(row.ref);
                      const unavailable = row.source !== 'external' || elsewhere || !!occupied;
                      const checkboxErrorPath = checked
                        ? currentErrorPaths.has('operations.' + row.ref + '.external_group_ref')
                          ? 'operations.' + row.ref + '.external_group_ref'
                          : !isSupplierQualificationError &&
                              currentErrorPaths.has('operations.' + row.ref + '.supplier_ref')
                            ? 'operations.' + row.ref + '.supplier_ref'
                            : null
                        : null;
                      // 成员不连续、重叠或原供应商不一致报在成员勾选框（整组选商资格错误由下方「选择整组供应商」按钮认领）。
                      // 本地已勾选但已失效的工序保持可取消勾选，避免死锁。
                      return (
                        <tr key={row.ref} data-selected={checked}>
                          <td>
                            <label>
                              <FieldCell path={checkboxErrorPath || ''} error={checkboxErrorPath ? shownError : null}>
                                <input
                                  type="checkbox"
                                  aria-label={'外协组包含工序 ' + row.sequence}
                                  checked={checked}
                                  disabled={editLocked || (!checked && unavailable)}
                                  onChange={(event) =>
                                    patch({
                                      operation_refs: event.target.checked
                                        ? current.operation_refs.concat(row.ref)
                                        : current.operation_refs.filter((ref) => ref !== row.ref),
                                    })
                                  }
                                />
                              </FieldCell>
                              {checked && unavailable
                                ? '已失效，请取消勾选'
                                : row.source === 'internal'
                                  ? '自制工序'
                                  : row.source === null
                                    ? '归属未定，请先补归属'
                                    : elsewhere
                                      ? '已选入另一组'
                                      : occupied
                                        ? '先编辑或解除原组'
                                        : '选择'}
                            </label>
                          </td>
                          <td>
                            {row.sequence} · {row.label}
                          </td>
                          <td>
                            <span>
                              {P.sourceLabel(row.source)} ·{' '}
                              {row.source === 'internal' ? '不适用供应商' : row.supplier_label || '未选供应商'}
                            </span>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
              <E.Pager paging={paging} disabled={blocked || checking} />
              <div className="toolbar">
                <span>供应商：{current.supplier_label || '未选择'}</span>
                <FieldCell
                  path={currentSupplierField ? currentSupplierField.path : ''}
                  error={currentSupplierField ? shownError : null}
                >
                  <Button
                    icon="search"
                    disabled={editLocked || currentMembers.length < 2}
                    reason={currentMembers.length < 2 ? '请至少选择 2 道连续外协工序。' : ''}
                    onClick={() => {
                      setPicker({
                        kind: 'supplier',
                        sequence: currentMembers[0].sequence,
                        choice: supplierChoice(currentMembers, entity.supplier_candidates, {
                          start_sequence: currentMembers[0].sequence,
                          end_sequence: currentMembers[currentMembers.length - 1].sequence,
                        }),
                      });
                    }}
                  >
                    选择整组供应商
                  </Button>
                </FieldCell>
                <label>
                  合并周期（天）
                  <FieldCell path={totalPath(currentIndex)} error={shownError}>
                    <input
                      className="wt-in"
                      type="number"
                      step="any"
                      min="0"
                      aria-label="合并周期（天）"
                      value={current.total_days}
                      disabled={editLocked}
                      onChange={(event) => patch({ total_days: event.target.value })}
                    />
                  </FieldCell>
                </label>
              </div>
            </section>
          )}
          {losesSelections && !retired && (
            <p role="status">
              最新资料中有外协组或工序已失效。继续编辑后会移除失效组的草稿和失效工序选择，保留仍有效的组草稿。
            </p>
          )}
          <div ref={commandFeedbackRef}>
            <Feedback command={command} />
          </div>
          <E.Feedback
            model={feedbackModel}
            disabled={blocked || checking}
            paging={paging}
            target={errorTarget}
            locate={locate}
            errorRef={stageErrorRef}
          />
          {validPreview && (
            <section role="status" ref={reviewRoot} tabIndex={-1}>
              <h3>保存前核对</h3>
              <div className="wb-table-frame">
                <table className="tbl wb-table" aria-label="外协组变更预检">
                  <thead>
                    <tr>
                      <th scope="col">操作</th>
                      <th scope="col">保存前</th>
                      <th scope="col">保存后</th>
                    </tr>
                  </thead>
                  <tbody>
                    {validPreview.response.data.changes.map((row, index) => (
                      <tr key={index}>
                        <td>{{ create: '新增组', update: '修改组', discard: '解除组' }[row.action]}</td>
                        <td>{label(row.before)}</td>
                        <td>{label(row.after)}</td>
                      </tr>
                    ))}
                    {!validPreview.response.data.changes.length && (
                      <tr>
                        <td colSpan={3}>与已保存内容一致，无需改变现有外协组。</td>
                      </tr>
                    )}
                  </tbody>
                </table>
              </div>
            </section>
          )}
          {discard && ((!retired && model.dirty) || command.unconfirmed) && (
            <section className="match-note is-block" role="alert">
              <p>{command.unconfirmed ? '上次外协组保存尚未收到结果，离开前请先核对。' : '本次外协组修改尚未保存。'}</p>
              <Button disabled={blocked} onClick={() => setDiscard(false)}>
                继续编辑
              </Button>
              <Button
                className="btn danger"
                disabled={blocked}
                onClick={() => {
                  previewSession.cancel();
                  if (command.unconfirmed) command.abandon();
                  else if (!command.reset()) return;
                  onDirty('groups', false);
                  onClose();
                }}
              >
                放弃修改并返回
              </Button>
            </section>
          )}
        </div>
      </Modal>
      {picker && (
        <ProcessSourcePicker
          target={picker}
          disabled={blocked || checking}
          onClose={() => setPicker(null)}
          onSelect={(row) => {
            patch({
              supplier_ref: row.ref,
              supplier_label: row.label,
              ...(!current.ref && !current.total_days && row.fields.default_days > 0
                ? { total_days: String(row.fields.default_days) }
                : {}),
            });
            setPicker(null);
          }}
        />
      )}
    </div>,
    document.body,
  );
}

export { ProcessGroupEditor };
export default ProcessGroupEditor;
