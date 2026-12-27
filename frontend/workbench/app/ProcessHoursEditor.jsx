import P from './ProcessContract.js';
import ProcessFileButtons from './ProcessControls.jsx';
import ProcessGroupEditor from './ProcessGroupEditor.jsx';
import E from './ProcessStageEditor.jsx';
import { Button, CommandAction, FieldCell, Issues, useFormErrorReveal, useRevealSignal } from './ResourceControls.jsx';
import C from './resource-contract.js';
import { failure, parseDecimalText, reconcileNotice, sameNumText, sameRefSet } from './shared/contract/kit.js';
import React from './shared/runtime/react.js';
import { useGuardedRun } from './shared/session/preview-session.js';

const numericText = (value) => (value === null ? '' : String(value));
// 工时页负责的工序项：三列数值格。
const cellKeys = ['setup_hours', 'unit_hours', 'external_days'];
const fieldLabels = { setup_hours: '换型工时', unit_hours: '单件工时', external_days: '外协周期' };
function mergedGroups(entity, active) {
  const refs = new Set(active.map((row) => row.external_group_ref));
  return entity.external_groups.filter((row) => row.merge_mode === 'merged' && refs.has(row.ref));
}
function buildFor(active, merged) {
  return {
    operations: Object.fromEntries(
      active.map((row) => [
        row.ref,
        {
          ref: row.ref,
          setup_hours: numericText(row.setup_hours),
          unit_hours: numericText(row.unit_hours),
          external_days: numericText(row.external_days),
        },
      ]),
    ),
    groups: Object.fromEntries(merged.map((row) => [row.ref, numericText(row.total_days)])),
  };
}
function build(entity) {
  const active = E.active(entity);
  return buildFor(active, mergedGroups(entity, active));
}
function sameHoursDraft(a, b) {
  const aOps = Object.keys(a.operations),
    bOps = Object.keys(b.operations);
  if (aOps.length !== bOps.length) return false;
  for (const ref of aOps) {
    const left = a.operations[ref],
      right = b.operations[ref];
    if (
      !right ||
      !sameNumText(left.setup_hours, right.setup_hours) ||
      !sameNumText(left.unit_hours, right.unit_hours) ||
      !sameNumText(left.external_days, right.external_days)
    )
      return false;
  }
  const aGroups = Object.keys(a.groups),
    bGroups = Object.keys(b.groups);
  if (aGroups.length !== bGroups.length) return false;
  for (const ref of aGroups) {
    if (!C.own(b.groups, ref) || !sameNumText(a.groups[ref], b.groups[ref])) return false;
  }
  return true;
}
function reconcile(draft, before, after, original) {
  const active = E.active(after),
    afterMerged = mergedGroups(after, active);
  const freshBaseline = buildFor(active, afterMerged),
    old = new Map(before.operations.map((row) => [row.ref, row]));
  let nextOps = freshBaseline.operations,
    nextGroups = freshBaseline.groups;
  const beforeGroups = new Map(before.external_groups.map((row) => [row.ref, row]));
  const conflicts = [],
    locked = [];
  active.forEach((row) => {
    const current = draft.operations[row.ref],
      previous = original.operations[row.ref],
      fresh = freshBaseline.operations[row.ref];
    if (
      !current ||
      !previous ||
      old.get(row.ref).source !== row.source ||
      old.get(row.ref).op_type_ref !== row.op_type_ref
    )
      return;
    if (row.source === 'external' && row.external_days_source === 'group') {
      if (!sameNumText(current.external_days, previous.external_days)) {
        locked.push('工序 ' + row.sequence + ' 外协周期');
      }
      return;
    }
    (row.source === 'internal' ? ['setup_hours', 'unit_hours'] : ['external_days']).forEach((key) => {
      const localChanged = !sameNumText(current[key], previous[key]);
      const remoteChanged = !sameNumText(fresh[key], previous[key]);
      if (localChanged && !remoteChanged) {
        if (nextOps === freshBaseline.operations) nextOps = { ...freshBaseline.operations };
        if (nextOps[row.ref] === fresh) nextOps[row.ref] = { ...fresh };
        nextOps[row.ref][key] = current[key];
      } else if (localChanged && remoteChanged && !sameNumText(current[key], fresh[key])) {
        conflicts.push('工序 ' + row.sequence + ' ' + fieldLabels[key]);
      }
    });
  });
  const afterMergedRefs = new Set(afterMerged.map((row) => row.ref));
  afterMerged.forEach((row) => {
    if (!C.own(original.groups, row.ref) || !C.own(draft.groups, row.ref)) return;
    const prevGroup = beforeGroups.get(row.ref);
    const localChanged = !sameNumText(draft.groups[row.ref], original.groups[row.ref]);
    const remoteChanged = !sameNumText(freshBaseline.groups[row.ref], original.groups[row.ref]);
    const groupStructureChanged =
      prevGroup.supplier_ref !== row.supplier_ref ||
      !sameRefSet(
        E.groupMembers(before, row.ref),
        active.filter((op) => op.source === 'external' && op.external_group_ref === row.ref).map((op) => op.ref),
      );
    if (localChanged && !remoteChanged && !groupStructureChanged) {
      if (nextGroups === freshBaseline.groups) nextGroups = { ...freshBaseline.groups };
      nextGroups[row.ref] = draft.groups[row.ref];
    } else if (
      localChanged &&
      (groupStructureChanged || (remoteChanged && !sameNumText(draft.groups[row.ref], freshBaseline.groups[row.ref])))
    ) {
      conflicts.push('外协组 ' + row.start_sequence + ' 至 ' + row.end_sequence + ' 总周期');
    }
  });
  Object.keys(original.groups).forEach((ref) => {
    if (afterMergedRefs.has(ref) || !C.own(draft.groups, ref)) return;
    if (!sameNumText(draft.groups[ref], original.groups[ref])) {
      const prevGroup = beforeGroups.get(ref);
      conflicts.push('外协组 ' + prevGroup.start_sequence + ' 至 ' + prevGroup.end_sequence + ' 总周期（已解除合并）');
    }
  });
  const next =
    nextOps === freshBaseline.operations && nextGroups === freshBaseline.groups
      ? freshBaseline
      : { operations: nextOps, groups: nextGroups };
  return { draft: next, baseline: freshBaseline, notice: reconcileNotice({ conflicts, locked }) };
}
// 提交前只确认填了能解析成十进制有限数的值；工时与周期的取值范围由后端校验，422 带字段路径。
// 本地错误与后端用同一套路径：工序格是 operations.<工序编号>.<项>，已有合并组是 groups.<外协组编号>.total_days。
function rejectAt(path, message) {
  throw failure(message, { fields: [{ path, message }] });
}
function number(text, path, label) {
  const parsed = parseDecimalText(text);
  if (parsed === null) rejectAt(path, label + '要填写数字。');
  return parsed;
}
// 只在归属已齐时提交（E.reason 拦下未齐的），每道有效工序不是自制就是外协。
function input(entity, draft) {
  const active = E.active(entity),
    mergedRows = mergedGroups(entity, active),
    merged = new Set(mergedRows.map((row) => row.ref));
  const operations = active.map((row) => {
    const current = draft.operations[row.ref],
      at = (key) => 'operations.' + row.ref + '.' + key;
    // 合并外协段里的工序周期由整段周期决定（结构字段 external_days_source === 'group'，或同段留空），提交 null。
    if (row.source === 'external')
      return {
        ref: row.ref,
        external_days:
          row.external_days_source === 'group' ||
          (merged.has(row.external_group_ref) && current.external_days.trim() === '')
            ? null
            : number(current.external_days, at('external_days'), '工序 ' + row.sequence + ' 外协周期'),
      };
    return {
      ref: row.ref,
      setup_hours: number(current.setup_hours, at('setup_hours'), '工序 ' + row.sequence + ' 换型工时'),
      unit_hours: number(current.unit_hours, at('unit_hours'), '工序 ' + row.sequence + ' 单件工时'),
    };
  });
  if (!operations.length) throw failure('尚无有效工序，不能保存工时。');
  return {
    operations,
    groups: mergedRows.map((row) => ({
      ref: row.ref,
      total_days: number(
        draft.groups[row.ref],
        'groups.' + row.ref + '.total_days',
        '外协组 ' + row.start_sequence + ' 至 ' + row.end_sequence + ' 总周期',
      ),
    })),
  };
}
// 工时直写消费详情的写票；归属未齐时详情没有写入上下文。
const hoursToken = (read) => read.data.write_context && read.data.write_context.write_token;
function ProcessHoursEditor({
  basis,
  command,
  guardOwner,
  active: isActive = true,
  disabled,
  subjectRetired,
  onDirty,
  onOverlay,
  onFileAction,
  onReloadPart,
  reloadingPart,
}) {
  const id = React.useId();
  const sectionRef = React.useRef(null),
    stageErrorRef = React.useRef(null),
    locateRef = React.useRef(null),
    locate = useRevealSignal();
  const model = E.useDraft({
    basis,
    command,
    token: hoursToken,
    stage: 'hours',
    build,
    reconcile,
    onDirty,
    sameDraft: sameHoursDraft,
    reloadingPart,
    subjectRetired,
  });
  const retired = model.retired;
  const entity = model.base.data,
    draft = model.draft,
    paging = E.usePage(entity.operations),
    [groupsOpen, setGroupsOpen] = React.useState(false);
  // 工时直写只消费详情写票，没有预检；这里只受守卫地重读详情，读到的资料交给宿主发布，本页不另存。
  const reread = useGuardedRun({ intent: command, guardOwner, getSubject: () => entity.ref });
  const groups = React.useMemo(() => P.groupIndex(entity.external_groups), [entity.external_groups]);
  const blocked = disabled || command.busy || command.refreshing || command.phase === 'done';
  const stageReason = E.reason(model, 'hours');
  const editBlocked =
    blocked || retired || Boolean(command.unconfirmed) || entity.workflow.source.state !== 'confirmed';
  const changedTypes = React.useMemo(() => {
    if (!model.review) return [];
    const originalTypes = new Map(entity.operations.map((row) => [row.ref, row]));
    return E.active(model.review.data).filter((row) => {
      const old = originalTypes.get(row.ref);
      return old && old.source === row.source && old.op_type_ref !== row.op_type_ref;
    });
  }, [model.review, entity.operations]);
  // A verified receipt already confirms the group write. Close its overlay even
  // if the following detail read fails, so the parent's recovery control is reachable.
  React.useEffect(() => {
    if (command.phase === 'done' && command.intent && command.intent.action === 'groups_confirm') setGroupsOpen(false);
  }, [command.phase, command.intent]);
  React.useEffect(() => {
    onOverlay(groupsOpen);
    return () => onOverlay(false);
  }, [groupsOpen, onOverlay]);
  async function reloadLatest() {
    if (blocked || retired || reread.loading || model.busy) return;
    let staged = null;
    await reread.run(
      async (signal) => {
        staged = await onReloadPart(signal);
        return staged ? null : undefined;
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
    if (model.accept()) command.clearRejection({ includeStale: true });
  }
  // 改了输入就清掉被拒的提交，标红跟着消失；本页检查的错误由 model.edit 清。
  function change(ref, patch) {
    model.edit((current) => ({
      ...current,
      operations: { ...current.operations, [ref]: { ...current.operations[ref], ...patch } },
    }));
    command.clearRejection();
  }
  function changeGroup(ref, total) {
    model.edit((current) => ({ ...current, groups: { ...current.groups, [ref]: total } }));
    command.clearRejection();
  }
  async function save() {
    if (command.unconfirmed || blocked || retired || stageReason) return;
    try {
      const body = input(entity, draft);
      model.setError(null);
      await command.submit('process', 'hours_confirm', entity.ref, entity.write_context, body);
    } catch (error) {
      model.setError(error);
    }
  }
  const feedbackModel = {
    ...model,
    busy: Boolean(model.busy) || reread.loading,
    reload: reloadLatest,
    accept: acceptLatest,
  };
  // 当前页的有效工序按归属分三种：自制填工时，外协填周期，归属未定的先到归属页补选，不能填写；已停用的历史工序单列，只看原值。
  const active = E.active(entity),
    merged = mergedGroups(entity, active),
    pageActive = paging.rows.filter((row) => row.status === 'active'),
    internal = pageActive.filter((row) => row.source === 'internal'),
    external = pageActive.filter((row) => row.source === 'external'),
    undecided = pageActive.filter((row) => row.source === null),
    historyRows = paging.rows.filter((row) => row.status !== 'active');
  // 本页检查的错误优先；否则是这道工艺上次提交被拒的错误（工时保存的路径不会和归属、外协段的路径重名）。
  const shownError = model.error || command.error;
  const errorTarget = E.errorPage(shownError, entity.operations, paging.page.size, cellKeys);
  const editorActive = isActive && !groupsOpen;
  useFormErrorReveal({ error: model.error, scopeRef: sectionRef, feedbackRef: stageErrorRef, active: editorActive });
  useFormErrorReveal({
    error: command.error,
    scopeRef: sectionRef,
    feedbackRef: locateRef,
    active: editorActive && C.fieldErrors(command.error).length > 0,
  });
  useFormErrorReveal({ error: locate.signal, scopeRef: sectionRef, feedbackRef: stageErrorRef, active: editorActive });
  function operation(row) {
    return (
      <>
        <b>{row.sequence}</b> {row.label}
        <div className="muted">{row.op_type_label || '未选工种'}</div>
      </>
    );
  }
  function record(row) {
    return (
      <>
        <E.Confirmation record={row.confirmation.hours} />
        <Issues issues={row.issues} />
      </>
    );
  }
  function cell(row, key, title, positive = false) {
    const current = draft.operations[row.ref];
    return (
      <FieldCell path={'operations.' + row.ref + '.' + key} error={shownError}>
        <input
          id={id + '-' + row.ref + '-' + key}
          className="wt-in"
          type="number"
          step="any"
          min="0"
          aria-label={'工序 ' + row.sequence + ' ' + title}
          placeholder={positive ? '大于 0' : '未填写'}
          value={current[key]}
          disabled={editBlocked}
          onChange={(event) => change(row.ref, { [key]: event.target.value })}
        />
      </FieldCell>
    );
  }
  return (
    <section data-process-hours-editor ref={sectionRef}>
      <div className="toolbar">
        <E.Search paging={paging} disabled={blocked} />
        <span>共 {active.length} 道有效工序</span>
        <span className="tb-spacer" />
        <ProcessFileButtons
          disabled={blocked || retired || Boolean(command.unconfirmed)}
          hoursOnly
          onAction={onFileAction}
        />
      </div>
      <section className="process-hours-section" aria-label="自制工时">
        <h3>自制工时</h3>
        <p className="muted">加工时长 = 换型工时 + 单件工时 × 批次数量。</p>
        <div className="wb-table-frame">
          <table className="tbl wb-table wb-table--editable" aria-label="自制工时明细">
            <caption className="wb-visually-hidden">自制工时明细</caption>
            <colgroup>
              <col style={{ width: '32%' }} />
              <col style={{ width: '22%' }} />
              <col style={{ width: '22%' }} />
              <col style={{ width: '24%' }} />
            </colgroup>
            <thead>
              <tr>
                <th scope="col">工序 / 工种</th>
                <th scope="col">换型工时（小时）</th>
                <th scope="col">单件工时（小时）</th>
                <th scope="col">资料状态</th>
              </tr>
            </thead>
            <tbody>
              {internal.map((row) => (
                <tr key={row.ref}>
                  <td>{operation(row)}</td>
                  <td>{cell(row, 'setup_hours', '换型工时')}</td>
                  <td>{cell(row, 'unit_hours', '单件工时')}</td>
                  <td>{record(row)}</td>
                </tr>
              ))}
              {!internal.length && (
                <tr>
                  <td colSpan={4}>当前页没有自制工序。</td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>
      {!!undecided.length && (
        <section className="process-hours-section" aria-label="归属未定" data-process-undecided-source>
          <h3>归属未定</h3>
          <p className="muted">以下工序还没定自制或外协，请先到「归属」页补选，再填写工时或周期。</p>
          <div className="wb-table-frame">
            <table className="tbl wb-table" aria-label="归属未定工序">
              <caption className="wb-visually-hidden">归属未定工序</caption>
              <colgroup>
                <col style={{ width: '32%' }} />
                <col style={{ width: '44%' }} />
                <col style={{ width: '24%' }} />
              </colgroup>
              <thead>
                <tr>
                  <th scope="col">工序 / 工种</th>
                  <th scope="col">待选</th>
                  <th scope="col">资料状态</th>
                </tr>
              </thead>
              <tbody>
                {undecided.map((row) => (
                  <tr key={row.ref} data-process-pending-choice={row.pending === null ? undefined : row.pending.code}>
                    <td>{operation(row)}</td>
                    <td>{row.pending === null ? '—' : <E.Pending pending={row.pending} />}</td>
                    <td>{record(row)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}
      <section className="process-hours-section" aria-label="外协周期">
        <div className="toolbar">
          <h3>外协周期</h3>
          <span className="tb-spacer" />
          <Button
            icon="square-pen"
            disabled={blocked || retired || Boolean(command.unconfirmed) || entity.workflow.route.state !== 'confirmed'}
            onClick={() => setGroupsOpen(true)}
          >
            管理合并外协组
          </Button>
        </div>
        <p className="muted">
          同一次送出的连续外协工序可设为一个合并外协组，整组只计算一次合并周期。中间回厂加工后再送出的工序请另建一组。
        </p>
        <div className="wb-table-frame">
          <table className="tbl wb-table wb-table--editable" aria-label="外协周期明细">
            <caption className="wb-visually-hidden">外协周期明细</caption>
            <colgroup>
              <col style={{ width: '32%' }} />
              <col style={{ width: '22%' }} />
              <col style={{ width: '22%' }} />
              <col style={{ width: '24%' }} />
            </colgroup>
            <thead>
              <tr>
                <th scope="col">工序 / 工种</th>
                <th scope="col">供应商</th>
                <th scope="col">周期（天）</th>
                <th scope="col">资料状态</th>
              </tr>
            </thead>
            <tbody>
              {external.map((row) => {
                const cycle = P.groupCycle(row, groups);
                return (
                  <tr key={row.ref}>
                    <td>{operation(row)}</td>
                    <td>{row.supplier_label || '未选供应商'}</td>
                    <td>
                      {cycle ? (
                        <span className="process-group-cycle" data-process-cycle-group={row.external_group_ref}>
                          {cycle}
                          <small>在下方外协组填写合并周期</small>
                        </span>
                      ) : (
                        cell(row, 'external_days', '外协周期', true)
                      )}
                    </td>
                    <td>{record(row)}</td>
                  </tr>
                );
              })}
              {!external.length && (
                <tr>
                  <td colSpan={4}>当前页没有外协工序。</td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
        {!!merged.length && (
          <E.Groups
            rows={merged}
            totals={draft.groups}
            disabled={editBlocked}
            onTotal={changeGroup}
            title="外协组合并周期"
            error={shownError}
            active={editorActive}
          />
        )}
      </section>
      {!!historyRows.length && (
        <section className="process-hours-section" aria-label="已停用工序">
          <h3>已停用工序</h3>
          <div className="wb-table-frame">
            <table className="tbl wb-table" aria-label="已停用工序明细">
              <caption className="wb-visually-hidden">已停用工序明细</caption>
              <thead>
                <tr>
                  <th scope="col">工序</th>
                  <th scope="col">工种</th>
                  <th scope="col">归属</th>
                  <th scope="col">供应商</th>
                  <th scope="col">换型工时（小时）</th>
                  <th scope="col">单件工时（小时）</th>
                  <th scope="col">外协周期（天）</th>
                  <th scope="col">状态</th>
                </tr>
              </thead>
              <tbody>
                {historyRows.map((row) => (
                  <E.HistoryRow key={row.ref} row={row} hours />
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}
      <E.Pager paging={paging} disabled={blocked} />
      {!!changedTypes.length && (
        <p role="status">
          工序 {changedTypes.map((row) => row.sequence).join('、')}{' '}
          的实际工种已更换。接受最新资料后将采用新工种的工时，原工种未保存的工时不会沿用，请重新核对填写。
        </p>
      )}
      <E.Feedback
        model={feedbackModel}
        disabled={blocked}
        paging={paging}
        target={errorTarget}
        locate={locate}
        errorRef={stageErrorRef}
        locateRef={locateRef}
      />
      <div className="pd-foot sticky">
        <span className="muted">保存全部 {active.length} 道有效工序（含其他页及筛选隐藏工序）。</span>
        <CommandAction
          pending={isActive && !groupsOpen && command.unconfirmed}
          busy={command.busy}
          locked={blocked}
          onReplay={() => {
            model.setError(null);
            command.replay();
          }}
        >
          <Button
            busy={editorActive && command.busy}
            className="btn primary"
            icon="save"
            disabled={blocked || retired}
            reason={stageReason}
            onClick={save}
          >
            保存工时
          </Button>
        </CommandAction>
      </div>
      {groupsOpen && (
        <ProcessGroupEditor
          basis={basis}
          command={command}
          guardOwner={guardOwner}
          disabled={blocked}
          subjectRetired={subjectRetired}
          onDirty={onDirty}
          onReloadPart={onReloadPart}
          reloadingPart={reloadingPart}
          onClose={() => setGroupsOpen(false)}
        />
      )}
    </section>
  );
}

export { ProcessHoursEditor };
export default ProcessHoursEditor;
