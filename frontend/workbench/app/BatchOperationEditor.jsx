import APSBatchAPI from './BatchAPI.js';
import B from './BatchContract.js';
import { Button, CommandAction, ErrorBox, Field, Modal, useFormErrorReveal } from './ResourceControls.jsx';
import { Feedback } from './ResourceForms.jsx';
import { failure, parseDecimalText, reconcileDraft, reconcileNotice, sameNumText } from './shared/contract/kit.js';
import React from './shared/runtime/react.js';
import { useGuardedRun } from './shared/session/preview-session.js';
import { useQuery } from './shared/session/query.js';
import { isEntityNotFound, subjectGuardDirty, useSubjectLifecycle } from './shared/session/subject-lifecycle.js';
import { SavedResult } from './shared/ui/SavedResult.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchTerms from './WorkbenchTerms.js';

const sameField = (key, a, b) => (key.endsWith('_ref') ? a === b : sameNumText(a, b));
function choiceUnavailable(key, row, allowedSet) {
  if (!row.eligible) return row.unavailable_reason;
  if (key === 'operator_ref' && allowedSet && !allowedSet.has(row.ref)) return '未获设备授权';
  return '';
}

const missingOperation = '该工序已不存在或已被替换，请关闭后重新核对批次工序。';
const missingBatch = '该批次已不存在，请关闭后返回批次列表。';
// basis 是打开批次的详情持有者；草稿建在开窗时的现值 base 上，工序按永久编号 operationRef 从 base 里取。
// 刷新读到的整份批次详情一律发布给持有者（兄弟窗下次打开就拿到新票和新工序）；读到的批次里已没有这道工序、
// 或工序候选读到 404 时，只退役这道工序，保留未决命令，原键仍可重放核对结果。
// 整批详情读取失败交给宿主的 onReadFailure（整批 404 由宿主退役批次，结论经 subjectRetired 传回）。
// settlement 是宿主对这次回执的写后读结算：重读进行中锁住全部关闭入口，读到后宿主关窗，读不到窗口留着给「刷新保存结果」。
function BatchOperationEditor({ operationRef, basis, onReadFailure, subjectRetired, command, onClose, settlement }) {
  const [base, setBase] = React.useState(() => basis.current);
  const entity = base.data,
    operation = entity.operations.find((op) => op.ref === operationRef);
  const operationLifecycle = useSubjectLifecycle(entity.ref + ':' + operationRef);
  const retired = subjectRetired || operationLifecycle.retired;
  const internal = operation.source === 'internal',
    merged = Boolean(operation.external_group && operation.external_group.merge_mode === 'merged');
  const keys = internal
    ? ['machine_ref', 'operator_ref', 'setup_hours', 'unit_hours']
    : ['supplier_ref'].concat(merged ? [] : ['external_days']);
  const original = React.useMemo(
    () => Object.fromEntries(keys.map((key) => [key, operation[key] == null ? '' : String(operation[key])])),
    [operation, internal, merged],
  );
  const [draft, setDraft] = React.useState(original),
    [error, setError] = React.useState(null);
  const form = React.useId(),
    guardId = React.useId(),
    done = command.phase === 'done';
  const reread = useGuardedRun({ intent: command, guardOwner: guardId, getSubject: () => entity.ref });
  const locked = command.busy || command.refreshing || done || reread.loading,
    editLocked = locked || command.unconfirmed || retired || basis.loadFailed;
  const formElement = React.useRef(null),
    errorRef = React.useRef(null),
    feedbackRef = React.useRef(null),
    paths = keys.map((key) => 'fields.' + key),
    currentError = error || command.error;
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    dirty: subjectGuardDirty(
      retired,
      keys.some((key) => !sameField(key, draft[key], original[key])),
      { done, busy: command.busy, unconfirmed: command.unconfirmed },
    ),
    message: '批次工序补充资料尚未保存或存在待核对提交，离开会丢失本次填写。',
  });
  useFormErrorReveal({ error, scopeRef: formElement, feedbackRef: errorRef });
  useFormErrorReveal({ error: command.error, scopeRef: formElement, feedbackRef });
  async function close(detail) {
    if (command.busy || reread.loading || settlement.loading) return;
    if (
      !(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) &&
      !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))
    )
      return;
    if (command.unconfirmed) command.abandon();
    onClose();
  }
  const choices = useQuery(
    (signal) => APSBatchAPI.operationChoices(entity.ref, operation.ref, signal),
    [entity.ref, operation.ref],
  );
  React.useEffect(() => {
    if (isEntityNotFound(choices.error)) operationLifecycle.retire();
  }, [choices.error, operationLifecycle.retire]);
  const catalogs = choices.result && choices.result.data;
  const choicesReady = Boolean(catalogs && !choices.loading && !choices.error);
  const names = {
    machine_ref: '设备',
    operator_ref: '人员',
    supplier_ref: '供应商',
    setup_hours: '换型工时（小时）',
    unit_hours: '单件工时（小时）',
    external_days: '外协周期（天）',
  };
  // 资源下拉读的是 choices 里的列表键；这里显式写出对应关系，避免用字符串拼接拼出键名。
  const catalogKeys = { machine_ref: 'machines', operator_ref: 'operators', supplier_ref: 'suppliers' };
  const catalogIndex = React.useMemo(() => {
    if (!catalogs) return null;
    const authorizedByMachine = new Map();
    for (const row of catalogs.authorizations) {
      if (!authorizedByMachine.has(row.machine_ref)) authorizedByMachine.set(row.machine_ref, new Set());
      authorizedByMachine.get(row.machine_ref).add(row.operator_ref);
    }
    return {
      byKey: {
        machines: new Map(catalogs.machines.map((item) => [item.ref, item])),
        operators: new Map(catalogs.operators.map((item) => [item.ref, item])),
        suppliers: new Map(catalogs.suppliers.map((item) => [item.ref, item])),
      },
      authorizedByMachine,
    };
  }, [catalogs]);
  const { allowedSet, allowedOperatorLabels } = React.useMemo(() => {
    if (!catalogs || !draft.machine_ref) return { allowedSet: null, allowedOperatorLabels: [] };
    const set = catalogIndex.authorizedByMachine.get(draft.machine_ref) || new Set();
    return {
      allowedSet: set,
      allowedOperatorLabels: catalogs.operators
        .filter((row) => !choiceUnavailable('operator_ref', row, set))
        .map((row) => WorkbenchFormat.resourceLabel(row.business_code, row.label)),
    };
  }, [catalogs, catalogIndex, draft.machine_ref]);
  const mismatch = allowedSet && draft.operator_ref && !allowedSet.has(draft.operator_ref);
  const unsuitable = catalogIndex
    ? keys
        .filter((key) => key.endsWith('_ref') && draft[key])
        .map((key) => {
          const row = catalogIndex.byKey[catalogKeys[key]].get(draft[key]);
          if (!row) return names[key] + '：当前候选已不存在，请重新选择或清除。';
          const reason = choiceUnavailable(key, row, allowedSet);
          return reason ? names[key] + '：' + reason : null;
        })
        .filter(Boolean)
    : [];
  const latest = !done && basis.current !== null && basis.current !== base ? basis.current : null;
  const freshOperation = latest && latest.data.operations.find((op) => op.ref === operationRef);
  const review = freshOperation && !reread.loading && !basis.loadFailed && !retired ? freshOperation : null;
  const hasOperation = (read) => read.data.operations.some((op) => op.ref === operationRef);
  function reload() {
    if (locked || retired) return;
    return reread.run(
      (signal) => {
        setError(null);
        return APSBatchAPI.detail(entity.ref, signal);
      },
      {
        keepIntent: (read) => !hasOperation(read),
        onCommit: (read) => {
          basis.publish(read);
          if (!hasOperation(read)) {
            operationLifecycle.retire();
            setError(failure(missingOperation));
          }
        },
        onError: (problem) => {
          onReadFailure(problem);
          setError(problem);
        },
      },
    );
  }
  function acceptReview() {
    const freshInternal = review.source === 'internal';
    const freshMerged = Boolean(review.external_group && review.external_group.merge_mode === 'merged');
    const freshKeys = freshInternal
      ? ['machine_ref', 'operator_ref', 'setup_hours', 'unit_hours']
      : ['supplier_ref'].concat(freshMerged ? [] : ['external_days']);
    const fresh = Object.fromEntries(freshKeys.map((key) => [key, review[key] == null ? '' : String(review[key])]));
    let nextDraft = fresh,
      notice = '';
    if (freshInternal !== internal || freshMerged !== merged) {
      notice = '该工序在最新资料中的归属或外协组状态已变化，已更新为最新资料，请核对后再保存。';
    } else {
      const specs = internal
        ? [
            {
              keys: ['machine_ref', 'operator_ref'],
              label: '设备与人员',
              same: (a, b) => a.machine_ref === b.machine_ref && a.operator_ref === b.operator_ref,
            },
            { key: 'setup_hours', label: names.setup_hours, kind: 'number' },
            { key: 'unit_hours', label: names.unit_hours, kind: 'number' },
          ]
        : keys.map((key) => ({ key, label: names[key], kind: key.endsWith('_ref') ? 'exact' : 'number' }));
      const mergedDraft = reconcileDraft(draft, original, fresh, specs);
      nextDraft = mergedDraft.draft;
      notice = reconcileNotice(mergedDraft);
    }
    setDraft(nextDraft);
    setBase(latest);
    command.reset();
    choices.reload();
    setError(notice ? failure(notice) : null);
  }
  const submitReason = subjectRetired
    ? missingBatch
    : operationLifecycle.retired
      ? missingOperation
      : review
        ? '请先核对最新资料。'
        : basis.loadFailed
          ? '最新资料尚未刷新成功，请再次刷新或取消关闭。'
          : !basis.usable(entity.write_context.write_token)
            ? '工序资料已变化，请先点「刷新最新资料」，核对后点「已核对，继续编辑」再保存。'
            : B.reason(entity.write_context, 'operation_update');
  const reviewToken = review ? latest.data.write_context.write_token : null;
  const showRefresh =
    !done &&
    !merged &&
    !retired &&
    (reread.loading ||
      basis.loadFailed ||
      Boolean(choices.error) ||
      (review ? !basis.usable(reviewToken) : !basis.usable(entity.write_context.write_token) || command.stale));
  const saveBlocked =
    locked || merged || Boolean(submitReason) || !choicesReady || Boolean(mismatch) || unsuitable.length > 0;
  async function submit(event) {
    event.preventDefault();
    if (command.unconfirmed || saveBlocked) return;
    try {
      const fields = {};
      for (const key of keys) {
        if (sameField(key, draft[key], original[key])) continue;
        let value = draft[key].trim() === '' ? null : draft[key];
        if (!key.endsWith('_ref') && value !== null) {
          // 提交前只确认能解析成十进制有限数（空白已归一化为 null，区分空值与 0）；取值范围由后端校验，422 带字段路径。
          const parsed = parseDecimalText(value);
          if (parsed === null)
            throw failure('请核对标红的项。', {
              fields: [{ path: 'fields.' + key, message: names[key] + '必须为有效数字。' }],
            });
          value = parsed;
        }
        fields[key] = value;
      }
      if (!Object.keys(fields).length) throw failure('没有需要保存的变更。');
      setError(null);
      await command.submit('batch', 'operation_update', entity.ref, entity.write_context, {
        operation_ref: operation.ref,
        fields,
      });
    } catch (error) {
      setError(error);
    }
  }
  function updateField(key, value) {
    setDraft((current) => ({ ...current, [key]: value }));
    setError(null);
    command.clearRejection();
  }
  return (
    <Modal
      title={'工序 ' + operation.sequence + ' · ' + operation.label}
      icon="wrench"
      guardOwner={guardOwner}
      locked={command.busy || reread.loading || settlement.loading}
      onClose={close}
      footer={
        <>
          <Button onClick={close} disabled={command.busy || reread.loading || settlement.loading}>
            {done || merged || retired ? '关闭' : '取消'}
          </Button>
          {!done && !merged && (
            <CommandAction
              pending={command.unconfirmed}
              busy={command.busy}
              locked={locked}
              onReplay={() => {
                setError(null);
                command.replay();
              }}
            >
              <Button
                busy={command.busy}
                form={form}
                type="submit"
                icon="save"
                className="btn primary"
                disabled={saveBlocked}
                reason={submitReason}
              >
                保存工序
              </Button>
            </CommandAction>
          )}
        </>
      }
    >
      <form id={form} ref={formElement} className="modal-b form" onSubmit={submit} noValidate>
        <div className="fgrid batch-fields">
          {keys.map((key) => (
            <Field key={key} label={names[key]} path={'fields.' + key} error={currentError}>
              {key.endsWith('_ref') ? (
                <select
                  value={draft[key]}
                  disabled={editLocked || !catalogs || merged}
                  onChange={(event) => updateField(key, event.target.value)}
                >
                  <option value="">未选</option>
                  {catalogIndex && draft[key] && !catalogIndex.byKey[catalogKeys[key]].has(draft[key]) && (
                    <option value={draft[key]} disabled>
                      当前已选（已不存在）
                    </option>
                  )}
                  {catalogs &&
                    catalogs[catalogKeys[key]].map((row) => {
                      const unavailable = choiceUnavailable(key, row, allowedSet);
                      return (
                        <option key={row.ref} value={row.ref} disabled={Boolean(unavailable)}>
                          {row.business_code} · {row.label}
                          {unavailable ? '（' + unavailable + '）' : ''}
                        </option>
                      );
                    })}
                </select>
              ) : (
                <input
                  value={draft[key]}
                  type="text"
                  inputMode="decimal"
                  disabled={editLocked}
                  onChange={(event) => updateField(key, event.target.value)}
                />
              )}
            </Field>
          ))}
        </div>
        {merged && (
          <>
            <p>
              {operation.external_group.start_sequence != null && operation.external_group.end_sequence != null
                ? '工序 ' + operation.external_group.start_sequence + ' 至 ' + operation.external_group.end_sequence
                : '合并外协组'}{' '}
              · 整组周期 {WorkbenchFormat.number(operation.external_group.total_days, { digits: 20, trim: true })}{' '}
              天（只读）
            </p>
            <p>合并外协组不能逐道更换供应商。请在工艺资料中整组改派，再到批次中预检工序更新。</p>
          </>
        )}
        {allowedSet && (
          <p style={mismatch ? { color: 'var(--ui-danger-text)' } : undefined}>
            {mismatch
              ? allowedOperatorLabels.length
                ? '所选人员未获该设备操作授权，可选人员：' + allowedOperatorLabels.join('、') + '。'
                : '所选人员未获该设备操作授权，当前没有可操作该设备的人员。'
              : allowedOperatorLabels.length
                ? '设备授权人员：' + allowedOperatorLabels.join('、')
                : '当前没有可操作该设备的人员。'}
          </p>
        )}
        {unsuitable.length > 0 && <p role="status">{unsuitable.join('；')}</p>}
        <ErrorBox ref={errorRef} error={error} excludePaths={paths} />
        <ErrorBox error={choices.error} />
        <div ref={feedbackRef}>
          <Feedback command={command} excludePaths={error ? [] : paths} settlement={settlement} />
        </div>
        {done && <SavedResult settlement={settlement} />}
        {showRefresh && (
          <Button icon="refresh-cw" disabled={locked || retired} onClick={reload}>
            {WorkbenchTerms.refresh_latest}
          </Button>
        )}
        {review && (
          <div role="status">
            <p>已读到最新工序资料，未覆盖您已填写的项。</p>
            <Button onClick={acceptReview} disabled={locked}>
              {WorkbenchTerms.accept_latest}
            </Button>
          </div>
        )}
      </form>
    </Modal>
  );
}

export { BatchOperationEditor };
export default BatchOperationEditor;
