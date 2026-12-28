import APSBatchAPI from './BatchAPI.js';
import B, { mergeArrivalsByKey, mergeExactScalar, sameArrivals, sameExactCell } from './BatchContract.js';
import { Button, ErrorBox, Field, FieldCell, Issues, Modal, Pager, useFormErrorReveal } from './ResourceControls.jsx';
import { Feedback } from './ResourceForms.jsx';
import { failure, parseDecimalText, sameNumText, sameTrimText } from './shared/contract/kit.js';
import React from './shared/runtime/react.js';
import { useGuardedRun } from './shared/session/preview-session.js';
import { useQuery } from './shared/session/query.js';
import { isEntityNotFound, subjectGuardDirty } from './shared/session/subject-lifecycle.js';
import { SavedResult } from './shared/ui/SavedResult.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchTerms from './WorkbenchTerms.js';

let nextLocalIdSeq = 0;
const nextLocalId = () => `local-${++nextLocalIdSeq}`;
const hasFraction = (frac) => frac !== null;

// 需求量、已有到料与分批到料按批次详情同一种写法（B.amount）放进输入框，并保留后端精确份额与到料主键。
const toRows = (entity) =>
  entity.materials.requirements.map((row) => ({
    ...row,
    required_quantity: B.amount(row.required_quantity),
    available_quantity: B.amount(row.available_quantity),
    arrivals: row.arrivals.map((item) => ({
      ...item,
      quantity: B.amount(item.quantity),
    })),
    unit_review_required: false,
    material_deleted: false,
    material_inactive: false,
  }));
// 用料工序：operation_ref 是本批的一道工序，为 null 是开工前用料；保存时每行都按当前选择提交。
const stageBinding = (row) => row.operation_ref || '';
const materialStageKey = (row) => row.material_ref + '\0' + stageBinding(row);
function findDuplicateStageRows(rows) {
  const firstIndex = new Map(),
    duplicateIndexes = new Set(),
    duplicateRows = [];
  rows.forEach((row, index) => {
    const key = materialStageKey(row);
    if (firstIndex.has(key)) {
      duplicateIndexes.add(firstIndex.get(key));
      duplicateIndexes.add(index);
      duplicateRows.push(row);
    } else {
      firstIndex.set(key, index);
    }
  });
  return { duplicateIndexes, duplicateRows };
}
function sameMaterialRow(a, b) {
  return (
    a.row_key === b.row_key &&
    a.material_ref === b.material_ref &&
    sameExactCell(
      a.required_quantity,
      a.required_quantity_fraction,
      b.required_quantity,
      b.required_quantity_fraction,
    ) &&
    sameExactCell(
      a.available_quantity,
      a.available_quantity_fraction,
      b.available_quantity,
      b.available_quantity_fraction,
    ) &&
    sameArrivals(a.arrivals, b.arrivals) &&
    stageBinding(a) === stageBinding(b)
  );
}
function ExactShareHint({ fraction, value, allowZero, disabled, onClear }) {
  if (!hasFraction(fraction)) return null;
  const parsed = parseDecimalText(value);
  const canUseActual = allowZero || (parsed !== null && parsed > 0);
  return (
    <div className="muted" style={{ fontSize: 12 }} title={B.approxTitle(fraction)}>
      拆批精确份额：{B.approxLabel(fraction)}
      {canUseActual && (
        <>
          {' '}
          <button type="button" className="linkbtn" style={{ fontSize: 12 }} disabled={disabled} onClick={onClear}>
            改按实称
          </button>
        </>
      )}
    </div>
  );
}
// detailResult/detailLoadFailed/onDetailRefreshed 供打开批次的详情读取和刷新发布；草稿建在开窗时的现值 base 上。
// 刷新先读批次、再核实草稿里新增的物料：批次读到就通知宿主更新（兄弟窗下次打开拿到新版本、新工序和新物料），物料核实也成功才可以采用；
// 核实失败只让本窗不能采用、不能保存，也不把整个批次标成读取失败；新选物料 404 只把该行标成已删除。
// 批次本身没读到时交给宿主的 onReadFailure（整批 404 由宿主退役批次，结论经 subjectRetired 传回）。
// settlement 是宿主对这次回执的写后读结算：重读进行中锁住全部关闭入口，读到后宿主关窗，读不到窗口留着给「刷新保存结果」。
function BatchMaterialEditor({
  detailResult,
  detailLoadFailed = false,
  onDetailRefreshed,
  onReadFailure,
  subjectRetired,
  command,
  onClose,
  settlement,
}) {
  const [base, setBase] = React.useState(() => detailResult);
  const entity = base.data;
  const baseRows = React.useMemo(() => toRows(entity), [entity]);
  const baseByKey = React.useMemo(() => new Map(baseRows.map((row) => [row.row_key, row])), [baseRows]);
  const [rows, setRows] = React.useState(baseRows);
  const [removed, setRemoved] = React.useState([]),
    [error, setError] = React.useState(null);
  // 最近一次核实结果：哪份批次读取上的新增物料状态（已删除 / 停用 / 计量单位）。
  const [verified, setVerified] = React.useState(null);
  const [scope, setScope] = React.useState({ query: '', page: 1 }),
    [selected, setSelected] = React.useState('');
  const form = React.useId(),
    guardId = React.useId(),
    formRef = React.useRef(null),
    errorRef = React.useRef(null),
    feedbackRef = React.useRef(null),
    done = command.phase === 'done';
  const reread = useGuardedRun({ intent: command, getSubject: () => entity.ref });
  const latest = !done && detailResult !== null && detailResult !== base ? detailResult : null;
  const review =
    latest && verified !== null && verified.read === latest && !reread.loading && !detailLoadFailed && !subjectRetired
      ? verified
      : null;
  const locked = command.busy || command.refreshing || done || reread.loading,
    editLocked = locked || !!review || subjectRetired || detailLoadFailed;
  const operationOptions = React.useMemo(
    () =>
      entity.operations.map((op) => (
        <option key={op.ref} value={op.ref}>
          {op.sequence} · {op.label}
        </option>
      )),
    [entity.operations],
  );
  const duplicateIndexes = React.useMemo(() => findDuplicateStageRows(rows).duplicateIndexes, [rows]);
  const changed = React.useMemo(
    () =>
      removed.length > 0 ||
      rows.length !== baseRows.length ||
      rows.some((row, index) => !sameMaterialRow(row, baseRows[index])),
    [rows, baseRows, removed],
  );
  // 本地检查的错误优先；否则是上次保存被拒的错误。改动任何一格都会把两者一起清掉，标红不会指错行。
  const shownError = error || command.error;
  const fieldPaths = [];
  useFormErrorReveal({ error, scopeRef: formRef, feedbackRef: errorRef });
  useFormErrorReveal({ error: command.error, scopeRef: formRef, feedbackRef });
  const owner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    dirty: subjectGuardDirty(subjectRetired, changed, { done, busy: command.busy }),
    message: '物料需求有尚未保存的修改。',
  });
  const choices = useQuery((signal) => APSBatchAPI.materialChoices(scope, signal), [scope]);
  const data = choices.result && choices.result.data;
  const selectedItem = data && selected ? data.entities.find((row) => row.ref === selected) || null : null;
  async function close(detail) {
    if (command.busy || reread.loading || settlement.loading) return;
    if (
      !(detail && detail.guardConfirmed === true && detail.guardOwner === owner) &&
      !(await WorkbenchGuards.confirmLeave({ owner }))
    )
      return;
    onClose();
  }
  function clearError() {
    setError(null);
    command.clearRejection();
  }
  function add() {
    clearError();
    setRows(
      rows.concat({
        row_key: null,
        material_ref: selectedItem.ref,
        business_code: selectedItem.business_code,
        label: selectedItem.label,
        unit: selectedItem.fields.unit,
        required_quantity: '',
        required_quantity_fraction: null,
        available_quantity: '0',
        available_quantity_fraction: null,
        operation_ref: null,
        unit_review_required: false,
        material_deleted: false,
        material_inactive: false,
        issues: [],
        arrivals: [],
      }),
    );
    setSelected('');
  }
  function patch(index, change) {
    if (editLocked) return;
    clearError();
    setRows((old) => old.map((row, i) => (i === index ? { ...row, ...change } : row)));
  }
  // 移除已有需求会连带删掉它的初始到料和分日到料：按开窗时的现值点名登记过到料的那些。
  const removedSupplies = entity.materials.requirements.filter(
    (row) =>
      removed.includes(row.row_key) &&
      (row.available_quantity > 0 || hasFraction(row.available_quantity_fraction) || row.arrivals.length > 0),
  );
  const hasDeletedMaterial = rows.some((row) => row.material_deleted);
  const hasInactiveMaterial = rows.some((row) => row.material_inactive);
  const hasDuplicateConflict = duplicateIndexes.size > 0;
  const pendingUnitReview = rows.some((row) => row.unit_review_required);
  const saveBlockReason = subjectRetired
    ? '该批次已不存在，请关闭后返回批次列表。'
    : review
      ? '请先核对最新资料。'
      : detailLoadFailed || latest
        ? '最新资料尚未刷新成功，请再次刷新或取消关闭。'
        : command.stale
          ? '物料需求资料已变化，请先刷新并采用最新资料后再保存。'
          : hasDeletedMaterial
            ? '存在已删除物料的需求行，请先点击「移除需求」后再保存。'
            : hasInactiveMaterial
              ? '存在已停用物料的新增需求行，请先点击「移除需求」后再保存。'
              : hasDuplicateConflict
                ? '存在同物料同用料工序的重复需求行，请先合并或移除重复行后再保存。'
                : pendingUnitReview
                  ? '存在计量单位已变更的物料行，请逐行核对数量并点击「已按新单位核对数量」后再保存。'
                  : '';
  const saveBlocked = editLocked || Boolean(saveBlockReason);
  const showRefresh =
    !done && !subjectRetired && (reread.loading || detailLoadFailed || Boolean(latest && !review) || command.stale);
  async function save(event) {
    event.preventDefault();
    if (saveBlocked) return;
    // 本地错误与后端 422 同一套路径：提交的第 i 行就是表里第 i 行，第 j 次到料是 rows.<i>.arrivals.<j>。
    const reject = (path, message) => {
      throw failure(message, { fields: [{ path, message }] });
    };
    try {
      const input = rows.map((row, index) => {
        const at = (key) => 'rows.' + index + '.' + key;
        const entry = {
          row_key: row.row_key,
          material_ref: row.material_ref,
          unit: row.unit,
          operation_ref: row.operation_ref,
        };
        for (const key of ['required_quantity', 'available_quantity']) {
          if (row.row_key !== null && hasFraction(row[`${key}_fraction`])) continue;
          const parsed = parseDecimalText(row[key]);
          if (parsed === null) reject(at(key), '请填写有效的需求量和到料量，未到料请填 0。');
          entry[key] = parsed;
        }
        const baseRow = row.row_key === null ? null : baseByKey.get(row.row_key);
        if (baseRow === null || !sameArrivals(row.arrivals, baseRow.arrivals)) {
          // 数量的取值范围由后端校验；这里只确认每次到料都填了日期，且未保留精确份额时填了能解析的十进制数量。
          entry.arrivals = row.arrivals.map((item, n) => {
            if (!item.arrival_date) reject(at('arrivals.' + n + '.arrival_date'), '请填写每次到料日期和数量。');
            const arrival = {
              arrival_key: item.arrival_key,
              arrival_date: item.arrival_date,
            };
            if (!(item.arrival_key !== null && hasFraction(item.quantity_fraction))) {
              const quantity = parseDecimalText(item.quantity);
              if (quantity === null) reject(at('arrivals.' + n + '.quantity'), '请填写每次到料日期和数量。');
              arrival.quantity = quantity;
            }
            return arrival;
          });
        }
        return entry;
      });
      setError(null);
      await command.submit('batch', 'materials_update', entity.ref, {
        rows: input,
        removed_keys: removed,
        expected_batch_revision: entity.revision,
      });
    } catch (e) {
      setError(e);
    }
  }
  function reload() {
    if (locked || subjectRetired) return;
    const newRefs = Array.from(new Set(rows.filter((row) => !row.row_key).map((row) => row.material_ref)));
    let batchRead = null;
    return reread.run(
      async (signal) => {
        setError(null);
        batchRead = await APSBatchAPI.detail(entity.ref, signal);
        const states = await Promise.all(
          newRefs.map((ref) =>
            APSBatchAPI.materialDetail(ref, signal).then(
              (res) => ({ status: res.data.status === 'active' ? 'active' : 'inactive', unit: res.data.fields.unit }),
              (err) => {
                if (isEntityNotFound(err)) return { status: 'deleted', unit: null };
                throw err;
              },
            ),
          ),
        );
        return { read: batchRead, materialStates: new Map(newRefs.map((ref, index) => [ref, states[index]])) };
      },
      {
        onCommit: (next) => {
          if (onDetailRefreshed) onDetailRefreshed(next.read);
          setVerified(next);
        },
        onError: (problem) => {
          if (batchRead !== null && onDetailRefreshed) onDetailRefreshed(batchRead);
          else onReadFailure(problem);
          setError(problem);
        },
      },
    );
  }
  function accept() {
    if (locked || !review) return;
    const freshEntity = review.read.data;
    const materialStates = review.materialStates;
    const freshRows = toRows(freshEntity);
    const freshByKey = new Map(freshRows.map((row) => [row.row_key, row]));
    const currentByKey = new Map(rows.filter((row) => row.row_key).map((row) => [row.row_key, row]));
    const removedSet = new Set(removed.filter((key) => freshByKey.has(key)));
    const validOpRefs = new Set(freshEntity.operations.map((op) => op.ref));
    const conflicts = [];
    for (const key of removedSet) {
      const prev = baseByKey.get(key),
        fresh = freshByKey.get(key);
      const remoteEdited =
        !sameTrimText(fresh.unit, prev.unit) ||
        !sameExactCell(
          fresh.required_quantity,
          fresh.required_quantity_fraction,
          prev.required_quantity,
          prev.required_quantity_fraction,
        ) ||
        !sameExactCell(
          fresh.available_quantity,
          fresh.available_quantity_fraction,
          prev.available_quantity,
          prev.available_quantity_fraction,
        ) ||
        !sameArrivals(fresh.arrivals, prev.arrivals) ||
        stageBinding(fresh) !== stageBinding(prev) ||
        Boolean(fresh.review_required) !== Boolean(prev.review_required) ||
        JSON.stringify(fresh.issues) !== JSON.stringify(prev.issues);
      if (remoteEdited) {
        removedSet.delete(key);
        conflicts.push((fresh.business_code || fresh.label || '未知物料') + ' 在最新资料中已有新改动，已取消移除');
      }
    }
    for (const [key, local] of currentByKey.entries()) {
      const prev = baseByKey.get(key);
      if (!freshByKey.has(key) && prev) {
        const localEdited =
          !sameExactCell(
            local.required_quantity,
            local.required_quantity_fraction,
            prev.required_quantity,
            prev.required_quantity_fraction,
          ) ||
          !sameExactCell(
            local.available_quantity,
            local.available_quantity_fraction,
            prev.available_quantity,
            prev.available_quantity_fraction,
          ) ||
          !sameArrivals(local.arrivals, prev.arrivals) ||
          stageBinding(local) !== stageBinding(prev);
        if (localEdited) conflicts.push((local.business_code || local.label || '未知物料') + ' 已被删除');
      }
    }
    const mergedExisting = freshRows
      .filter((row) => !removedSet.has(row.row_key))
      .map((fresh) => {
        const local = currentByKey.get(fresh.row_key),
          prev = baseByKey.get(fresh.row_key);
        if (!local || !prev) return fresh;
        const name = fresh.business_code || fresh.label || '未知物料';
        const unitChanged = !sameTrimText(fresh.unit, prev.unit);
        if (Boolean(fresh.review_required) && !prev.review_required) {
          conflicts.push(name + ' 批次数量变动触发待复核，请重新核对需求量');
        }
        let required_quantity = fresh.required_quantity,
          required_quantity_fraction = fresh.required_quantity_fraction,
          available_quantity = fresh.available_quantity,
          available_quantity_fraction = fresh.available_quantity_fraction,
          arrivals = fresh.arrivals;
        if (unitChanged) {
          conflicts.push(name + ' 计量单位已变更为「' + (fresh.unit || '未填写') + '」，请按新单位重新核对数量与到料');
        } else {
          const reqMerged = mergeExactScalar(
            local.required_quantity,
            local.required_quantity_fraction,
            prev.required_quantity,
            prev.required_quantity_fraction,
            fresh.required_quantity,
            fresh.required_quantity_fraction,
            conflicts,
            `${name} 需求量`,
          );
          required_quantity = reqMerged.value;
          required_quantity_fraction = reqMerged.fraction;
          const availMerged = mergeExactScalar(
            local.available_quantity,
            local.available_quantity_fraction,
            prev.available_quantity,
            prev.available_quantity_fraction,
            fresh.available_quantity,
            fresh.available_quantity_fraction,
            conflicts,
            `${name} 当前已到料`,
          );
          available_quantity = availMerged.value;
          available_quantity_fraction = availMerged.fraction;
          arrivals = mergeArrivalsByKey(local.arrivals, prev.arrivals, fresh.arrivals, name, conflicts);
        }
        const localStage = stageBinding(local),
          prevStage = stageBinding(prev),
          freshStage = stageBinding(fresh);
        const stageLocalChanged = localStage !== prevStage,
          stageFreshChanged = freshStage !== prevStage;
        let operation_ref = fresh.operation_ref;
        if (stageLocalChanged && !stageFreshChanged) {
          operation_ref = local.operation_ref;
        } else if (stageLocalChanged && stageFreshChanged && localStage !== freshStage) {
          conflicts.push(name + ' 使用工序');
        }
        if (operation_ref && !validOpRefs.has(operation_ref)) {
          operation_ref = null;
          conflicts.push(name + ' 所选使用工序在最新资料中已失效');
        }
        return {
          ...fresh,
          required_quantity,
          required_quantity_fraction,
          available_quantity,
          available_quantity_fraction,
          operation_ref,
          arrivals,
          unit_review_required: unitChanged || Boolean(local.unit_review_required),
        };
      });
    const mergedNew = rows
      .filter((row) => !row.row_key)
      .map((row) => {
        let nextRow = row;
        const name = row.business_code || row.label || '新增物料';
        const state = materialStates.get(row.material_ref);
        if (state.status === 'deleted') {
          nextRow = { ...nextRow, material_deleted: true, material_inactive: false };
          conflicts.push(name + ' 基础资料已被删除，请移除该需求行');
        } else {
          const inactive = state.status === 'inactive';
          nextRow = { ...nextRow, material_inactive: inactive };
          if (inactive) conflicts.push(name + ' 基础资料已停用，请移除该新增需求行');
          if (!sameTrimText(state.unit, row.unit)) {
            nextRow = { ...nextRow, unit: state.unit, unit_review_required: true };
            conflicts.push(name + ' 计量单位已变更为「' + (state.unit || '未填写') + '」，请按新单位重新核对数量');
          }
        }
        if (nextRow.operation_ref && !validOpRefs.has(nextRow.operation_ref)) {
          conflicts.push(name + ' 所选使用工序在最新资料中已失效');
          nextRow = { ...nextRow, operation_ref: null };
        }
        return nextRow;
      });
    const combinedRows = mergedExisting.concat(mergedNew);
    for (const row of findDuplicateStageRows(combinedRows).duplicateRows) {
      conflicts.push(
        (row.business_code || row.label || '未知物料') +
          ' 与最新资料中同用料工序的需求重复，请合并或移除重复行后再保存',
      );
    }
    const quantityChanged = !sameNumText(freshEntity.fields.quantity, entity.fields.quantity);
    const notices = [];
    if (quantityChanged) {
      notices.push(
        '批次数量已由 ' +
          entity.fields.quantity +
          ' 变更为 ' +
          freshEntity.fields.quantity +
          '，请逐行核对物料需求量后再保存。',
      );
    }
    if (conflicts.length) {
      notices.push(
        '最新资料与您刚修改的物料存在并发改动冲突（' +
          conflicts.join('；') +
          '），已按最新资料对齐冲突项，请逐行核对后再保存。',
      );
    }
    setBase(review.read);
    setRows(combinedRows);
    setRemoved(Array.from(removedSet));
    command.reset();
    if (scope.page > 1) {
      setScope((current) => ({ query: current.query, page: 1 }));
    } else {
      choices.reload();
    }
    setError(notices.length ? failure(notices.join(' ')) : null);
  }
  return (
    <Modal
      title={'物料需求 · ' + entity.business_code}
      icon="box"
      onClose={close}
      guardOwner={owner}
      locked={command.busy || reread.loading || settlement.loading}
      footer={
        <>
          <Button onClick={close} disabled={command.busy || reread.loading || settlement.loading}>
            {done || subjectRetired ? '关闭' : '取消'}
          </Button>
          {!done && (
            <Button
              busy={command.busy}
              icon="check"
              form={form}
              type="submit"
              className="btn primary"
              disabled={saveBlocked}
              reason={saveBlockReason}
            >
              核对并保存需求
            </Button>
          )}
        </>
      }
    >
      <form id={form} ref={formRef} className="modal-b form" onSubmit={save}>
        <p className="muted">
          当前批次数量：<strong>{entity.fields.quantity == null ? '未填写' : entity.fields.quantity}</strong>
          {entity.fields.quantity == null ? '' : ' 件'}
        </p>
        <p>
          当前已到料与下方分批到料分别累计，请勿重复登记。选择使用工序后，前面的工序可按本次排产选项先开工；未选工序的物料必须在开工前齐套。
        </p>
        <div className="toolbar">
          <input
            aria-label="搜索物料"
            value={scope.query}
            disabled={editLocked}
            onChange={(e) => setScope({ query: e.target.value, page: 1 })}
          />
          <select
            aria-label="选择物料"
            value={selectedItem ? selectedItem.ref : ''}
            disabled={editLocked || choices.loading}
            onChange={(e) => setSelected(e.target.value)}
          >
            <option value="">请选择物料</option>
            {data &&
              data.entities.map((row) => (
                <option key={row.ref} value={row.ref}>
                  {row.business_code} · {row.label}
                </option>
              ))}
          </select>
          <Button onClick={add} disabled={editLocked || !selectedItem}>
            新增物料
          </Button>
        </div>
        {data && (
          <Pager
            page={data.page}
            sizes={[20]}
            unit="条物料"
            label="物料选择"
            disabled={editLocked}
            onPage={(page) => setScope({ ...scope, page })}
          />
        )}
        <div className="wb-table-frame">
          <table className="tbl wb-table" aria-label="维护批次物料需求">
            <thead>
              <tr>
                <th>物料</th>
                <th>需求量</th>
                <th>当前已到料</th>
                <th>单位</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row, index) => {
                const at = (key) => {
                  const path = 'rows.' + index + '.' + key;
                  fieldPaths.push(path);
                  return path;
                };
                const baseRow = row.row_key === null ? null : baseByKey.get(row.row_key);
                const arrivalLimit = Math.max(200, baseRow ? baseRow.arrivals.length : 0);
                return (
                  <React.Fragment key={row.row_key || row.material_ref + index}>
                    <tr>
                      <td>
                        {row.business_code} · {row.label}
                        <Issues issues={row.issues} />
                        {row.material_deleted && (
                          <div role="alert">该物料基础资料已删除，请点击「移除需求」后再保存。</div>
                        )}
                        {row.material_inactive && (
                          <div role="alert">该物料基础资料已停用，无法新增需求，请点击「移除需求」后再保存。</div>
                        )}
                        {duplicateIndexes.has(index) && (
                          <div role="alert">同一物料在同一道用料工序存在重复需求，请合并或移除重复行后再保存。</div>
                        )}
                        {row.unit_review_required && (
                          <div role="status">
                            <span>计量单位已变更为「{row.unit || '未填写'}」，请按新单位核对数量。</span>{' '}
                            <Button disabled={editLocked} onClick={() => patch(index, { unit_review_required: false })}>
                              已按新单位核对数量
                            </Button>
                          </div>
                        )}
                      </td>
                      {['required_quantity', 'available_quantity'].map((key, column) => (
                        <td key={key}>
                          <FieldCell path={at(key)} error={shownError}>
                            <input
                              aria-label={row.business_code + (column ? '到料量' : '需求量')}
                              inputMode="decimal"
                              value={row[key]}
                              disabled={editLocked}
                              onChange={(e) => patch(index, { [key]: e.target.value, [`${key}_fraction`]: null })}
                            />
                          </FieldCell>
                          <ExactShareHint
                            fraction={row[`${key}_fraction`]}
                            value={row[key]}
                            allowZero={key === 'available_quantity'}
                            disabled={editLocked}
                            onClear={() => patch(index, { [`${key}_fraction`]: null })}
                          />
                        </td>
                      ))}
                      <td>{row.unit || '未填写'}</td>
                      <td>
                        <Button
                          disabled={editLocked}
                          onClick={() => {
                            clearError();
                            setRows(rows.filter((_, i) => i !== index));
                            if (row.row_key) setRemoved(removed.concat(row.row_key));
                          }}
                        >
                          移除需求
                        </Button>
                      </td>
                    </tr>
                    <tr>
                      <td colSpan="5">
                        <div className="fgrid">
                          <Field label={row.business_code + '使用工序'}>
                            <select
                              aria-label={row.business_code + '使用工序'}
                              value={stageBinding(row)}
                              disabled={editLocked}
                              onChange={(e) => patch(index, { operation_ref: e.target.value || null })}
                            >
                              <option value="">开工前用料</option>
                              {operationOptions}
                            </select>
                          </Field>
                          <div>
                            <FieldCell path={at('arrivals')} error={shownError}>
                              <strong>分批到料（按填写日期可用）</strong>
                            </FieldCell>
                            {row.arrivals.map((item, n) => (
                              <div className="toolbar" key={item.arrival_key ?? item.local_id}>
                                <FieldCell path={at('arrivals.' + n + '.arrival_date')} error={shownError}>
                                  <input
                                    type="date"
                                    aria-label={row.business_code + '第' + (n + 1) + '次到料日期'}
                                    value={item.arrival_date}
                                    disabled={editLocked}
                                    onChange={(e) =>
                                      patch(index, {
                                        arrivals: row.arrivals.map((a, j) =>
                                          j === n ? { ...a, arrival_date: e.target.value } : a,
                                        ),
                                      })
                                    }
                                  />
                                </FieldCell>
                                <div>
                                  <FieldCell path={at('arrivals.' + n + '.quantity')} error={shownError}>
                                    <input
                                      inputMode="decimal"
                                      aria-label={row.business_code + '第' + (n + 1) + '次到料数量'}
                                      value={item.quantity}
                                      disabled={editLocked}
                                      onChange={(e) =>
                                        patch(index, {
                                          arrivals: row.arrivals.map((a, j) =>
                                            j === n ? { ...a, quantity: e.target.value, quantity_fraction: null } : a,
                                          ),
                                        })
                                      }
                                    />
                                  </FieldCell>
                                  <ExactShareHint
                                    fraction={item.quantity_fraction}
                                    value={item.quantity}
                                    allowZero={false}
                                    disabled={editLocked}
                                    onClear={() =>
                                      patch(index, {
                                        arrivals: row.arrivals.map((a, j) =>
                                          j === n ? { ...a, quantity_fraction: null } : a,
                                        ),
                                      })
                                    }
                                  />
                                </div>
                                <Button
                                  disabled={editLocked}
                                  onClick={() => patch(index, { arrivals: row.arrivals.filter((_, j) => j !== n) })}
                                >
                                  移除到料
                                </Button>
                              </div>
                            ))}
                            <Button
                              disabled={editLocked || row.arrivals.length >= arrivalLimit}
                              onClick={() =>
                                patch(index, {
                                  arrivals: row.arrivals.concat({
                                    arrival_key: null,
                                    local_id: nextLocalId(),
                                    arrival_date: '',
                                    quantity: '',
                                    quantity_fraction: null,
                                  }),
                                })
                              }
                            >
                              新增一次到料
                            </Button>
                          </div>
                        </div>
                      </td>
                    </tr>
                  </React.Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
        {!rows.length && (
          <p>
            {removed.length > 0
              ? '已移除全部物料需求，保存后齐套状态将重置为未齐套；没有用料要求的批次可在基础信息中明确确认齐套。'
              : '当前没有物料需求。没有用料要求的批次可在基础信息中直接确认齐套，空列表保存不会覆盖原手工齐套标记。'}
          </p>
        )}
        {removed.length > 0 && (
          <p role="status">
            本次将移除 {removed.length} 条已有需求，请核对后保存。
            {removedSupplies.length > 0 && (
              <>
                其中{removedSupplies.map((row) => '“' + row.business_code + ' · ' + row.label + '”').join('、')}
                已登记到料，移除后{removedSupplies.length > 1 ? '这些需求' : '这条需求'}
                的当前已到料和分批到料会一并删除。
              </>
            )}
          </p>
        )}
        <ErrorBox ref={errorRef} error={error} excludePaths={fieldPaths} />
        <ErrorBox error={choices.error} />
        <div ref={feedbackRef}>
          <Feedback command={command} settlement={settlement} excludePaths={error ? [] : fieldPaths} />
        </div>
        {done && <SavedResult settlement={settlement} />}
        {showRefresh && (
          <Button onClick={reload} disabled={locked || subjectRetired}>
            {WorkbenchTerms.refresh_latest}
          </Button>
        )}
        {review && (
          <div role="status">
            <p>已读到最新资料。采用后会按项合并您已修改或新增的物料行，并刷新未改动项的最新资料。</p>
            <Button disabled={locked} onClick={accept}>
              采用最新资料并保留编辑
            </Button>
          </div>
        )}
      </form>
    </Modal>
  );
}

export { BatchMaterialEditor };
export default BatchMaterialEditor;
