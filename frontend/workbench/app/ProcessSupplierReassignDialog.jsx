import A from './ProcessActionContract.js';
import APSProcessAPI from './ProcessAPI.js';
import { Button, CommandAction, ErrorBox, Issues, Modal, useFormErrorReveal } from './ResourceControls.jsx';
import { Feedback } from './ResourceForms.jsx';
import APSResourceAPI from './resource-api.js';
import C from './resource-contract.js';
import React from './shared/runtime/react.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import { useQuery, useSnapshotTicket } from './shared/session/query.js';
import { useWriteExpiry } from './shared/session/write-basis.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchGuards from './WorkbenchGuards.js';

const RESULT_LABELS = { update: '改派', unchanged: '不改派', rejected: '不能提交' };
const RESULT_TONES = { update: 'ok', unchanged: 'warn', rejected: 'danger' };

// 逐序工序的原周期可能未填写（null）；新供应商默认周期必填。
function formatDays(value) {
  if (value === null) return '未填写';
  return WorkbenchFormat.number(value, { digits: 4, trim: true }) + ' 天';
}

function supplierOptionText(row, withDays) {
  const base = row.business_code + ' · ' + row.label;
  if (withDays) return base + '（默认 ' + formatDays(row.fields.default_days) + '）';
  return row.status === 'active' ? base : base + '（' + C.statusLabel('supplier', row.status) + '）';
}

async function loadAllSuppliers(signal) {
  const api = APSResourceAPI.forNamespace('resources');
  const first = await api.list('supplier', { query: '', page: 1, size: 200 }, signal);
  const totalPages = first.data.page.pages || 1;
  if (totalPages <= 1) return first.data.entities;
  const all = first.data.entities.slice();
  for (let page = 2; page <= totalPages; page += 1) {
    const next = await api.list(
      'supplier',
      { query: '', page, size: 200, snapshot_ref: first.meta.snapshot_ref },
      signal,
    );
    all.push(...next.data.entities);
  }
  return all;
}

function ReassignPreview({ data }) {
  const [filter, setFilter] = React.useState('all'),
    [page, setPage] = React.useState(1);
  const rows = data.rows.filter((row) => filter === 'all' || row.result === filter);
  const pages = Math.max(1, Math.ceil(rows.length / 50)),
    current = Math.min(page, pages);
  const summary = data.summary;
  return (
    <section className="rm-preview" aria-label="批量改派供应商明细">
      <div className="rm-summary" role="status">
        <span>
          可改派 <b>{summary.update}</b>
        </span>
        <span>
          不改派 <b>{summary.unchanged}</b>
        </span>
        {summary.rejected > 0 && (
          <span className="rm-danger">
            不能提交 <b>{summary.rejected}</b>
          </span>
        )}
      </div>
      <div className="rm-preview-toolbar">
        <h3>逐项核对</h3>
        <label>
          显示{' '}
          <select
            aria-label="改派明细筛选"
            value={filter}
            onChange={(event) => {
              setFilter(event.target.value);
              setPage(1);
            }}
          >
            <option value="all">全部 {data.rows.length} 项</option>
            <option value="update">可改派 {summary.update} 项</option>
            <option value="unchanged">不改派 {summary.unchanged} 项</option>
            {summary.rejected > 0 && <option value="rejected">不能提交 {summary.rejected} 项</option>}
          </select>
        </label>
      </div>
      <div className="rm-table-wrap">
        <table className="rm-table" aria-label="批量改派供应商预检">
          <caption className="wb-visually-hidden">批量改派供应商预检</caption>
          <thead>
            <tr>
              <th scope="col" style={{ width: '7%' }}>
                行号
              </th>
              <th scope="col" style={{ width: '18%' }}>
                零件
              </th>
              <th scope="col" style={{ width: '18%' }}>
                范围 / 工序
              </th>
              <th scope="col" style={{ width: '15%' }}>
                工种
              </th>
              <th scope="col" style={{ width: '20%' }}>
                保持周期 / 新供应商默认周期
              </th>
              <th scope="col" style={{ width: '22%' }}>
                结果 / 说明
              </th>
            </tr>
          </thead>
          <tbody>
            {rows.slice((current - 1) * 50, current * 50).map((row) => (
              <tr key={row.row} data-reassign-scope={row.scope_kind} data-reassign-result={row.result}>
                <td>{row.row}</td>
                {row.scope_kind === null ? (
                  <td colSpan={4} className="muted">
                    —
                  </td>
                ) : (
                  <>
                    <td>
                      <strong>{row.business_code}</strong>
                      <div className="muted">{row.label}</div>
                    </td>
                    <td>
                      {row.scope_kind === 'merged_group' ? (
                        <>
                          <span className="pill info">合并外协组</span>
                          <div>
                            工序 {row.start_sequence} 至 {row.end_sequence}
                          </div>
                        </>
                      ) : (
                        '工序 ' + row.sequence
                      )}
                    </td>
                    <td>{row.op_type_label}</td>
                    <td>
                      <div>保持 {formatDays(row.kept_days)}</div>
                      <div className="muted">新供应商默认周期 {formatDays(row.new_supplier_default_days)}</div>
                    </td>
                  </>
                )}
                <td>
                  <span className={'pill ' + RESULT_TONES[row.result]}>
                    <span className="dot" />
                    {RESULT_LABELS[row.result]}
                  </span>
                  {row.reason && <div className={row.result === 'rejected' ? 'rm-danger' : 'muted'}>{row.reason}</div>}
                </td>
              </tr>
            ))}
            {!rows.length && (
              <tr>
                <td colSpan={6}>
                  {data.rows.length ? '当前筛选没有记录。' : '所选零件中没有匹配该原供应商的外协工序。'}
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      <div className="rm-pagination">
        <span>
          共 {rows.length} 项 · 第 {current} / {pages} 页
        </span>
        <span>每页 50 项</span>
        <Button
          icon="chevron-left"
          aria-label="改派明细上一页"
          disabled={current <= 1}
          onClick={() => setPage(current - 1)}
        />
        <Button
          icon="chevron-right"
          aria-label="改派明细下一页"
          disabled={current >= pages}
          onClick={() => setPage(current + 1)}
        />
      </div>
    </section>
  );
}

function ProcessSupplierReassignDialog({ request, command, onClose, onCommitted }) {
  const [fromRef, setFromRef] = React.useState(''),
    [toRef, setToRef] = React.useState('');
  const [error, setError] = React.useState(null);
  const notified = React.useRef(null);
  const bodyRef = React.useRef(null),
    topErrorRef = React.useRef(null),
    commandFeedbackRef = React.useRef(null);
  const guardId = 'process-reassign-' + React.useId();
  const suppliersQuery = useQuery(loadAllSuppliers, []);
  const suppliers = suppliersQuery.result || [];
  const activeSuppliers = React.useMemo(() => suppliers.filter((row) => row.status === 'active'), [suppliers]);

  const preview = usePublishedPreview({
    intent: command,
    guardOwner: guardId,
    getSubject: () => request,
    tokenOf: (value) => value.data.write_context.write_token,
  });
  const ticket = useSnapshotTicket(request.snapshot_ref, (signal) =>
    APSProcessAPI.refreshPartSnapshot(request, signal),
  );

  useFormErrorReveal({ error: [error, preview.error], scopeRef: bodyRef, feedbackRef: topErrorRef });
  useFormErrorReveal({ error: command.error, scopeRef: bodyRef, feedbackRef: commandFeedbackRef });
  const done = command.phase === 'done';
  const saved = done ? command.result.data : null;
  const result = preview.value,
    data = result && result.data;
  // 改派选区就是草稿（预检只在选好两家供应商后由用户发起，换选区即作废预检）；预检读取本身是只读的，不单独算未保存（R13）。
  const dirty = !done && (Boolean(fromRef) || Boolean(toRef) || command.busy || Boolean(command.unconfirmed));
  const locked = command.busy,
    editLocked = locked || Boolean(command.unconfirmed);
  const { expired, checkExpired } = useWriteExpiry(data ? data.expires_at : null);

  const guardOwner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    dirty,
    message: command.unconfirmed
      ? '上次批量改派操作尚未收到结果，改派可能已生效；离开将无法核对本次结果，请先点「重试并核对结果」或刷新列表核对。'
      : '批量改派供应商的预检或确认尚未完成，离开会放弃当前核对。',
  });

  React.useEffect(() => {
    if (!done || notified.current === command.result.receipt_ref) return;
    notified.current = command.result.receipt_ref;
    onCommitted(command.result);
  }, [done, command.result, onCommitted]);

  React.useEffect(() => {
    if (command.stale) ticket.markStale();
  }, [command.stale, ticket]);

  function invalidateSelection() {
    preview.clear();
    setError(null);
    command.clearRejection({ includeStale: true });
  }

  async function close(detail) {
    if (locked) return;
    const confirmed = Boolean(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner);
    if (!done && !confirmed && !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))) return;
    preview.cancel();
    if (command.unconfirmed) command.abandon();
    else if (!command.reset()) return;
    onClose();
  }

  async function preflight() {
    if (locked || done || preview.loading) return;
    let draftCheck;
    try {
      draftCheck = A.reassignSupplierBody(request, fromRef, toRef);
    } catch (problem) {
      setError(problem);
      return;
    }
    await preview.run((signal) => {
      setError(null);
      return ticket.withFresh(
        (snap) => APSProcessAPI.reassignSupplierPreview({ ...draftCheck, snapshot_ref: snap }, signal),
        { isAlive: () => !signal.aborted, signal },
      );
    });
  }

  function replay() {
    if (locked || done || preview.loading || !command.unconfirmed) return;
    setError(null);
    preview.clearError();
    return command.replay();
  }

  let reason = A.blocked(result);
  if (!reason && data && data.summary.update === 0) reason = '所选零件中没有可改派的工序。';
  if (!reason && expired) reason = '预检已过期，请重新预检。';

  function confirm() {
    if (command.unconfirmed || locked || done || preview.loading) return;
    if (!data || reason || checkExpired()) return;
    setError(null);
    preview.clearError();
    command.submit('process_bulk', 'reassign_supplier', data.preview_ref, data.write_context, {
      preview_ref: data.preview_ref,
    });
  }

  const preflightReason = !fromRef
    ? '请先选择原供应商。'
    : !toRef
      ? '请先选择新供应商。'
      : fromRef === toRef
        ? '新供应商不能与原供应商相同。'
        : '';

  return (
    <div className={'plana rm-actions' + (data ? ' rm-wide' : '')}>
      <Modal
        title="批量改派供应商"
        icon="truck"
        guardOwner={guardOwner}
        locked={locked}
        onClose={close}
        footer={
          <>
            <Button disabled={locked} onClick={() => close()}>
              {done ? '完成' : '取消'}
            </Button>
            {!done && (
              <Button
                icon="check"
                disabled={locked || suppliersQuery.loading}
                busy={preview.loading}
                reason={preflightReason}
                reasonDisplay="tooltip"
                onClick={preflight}
              >
                {result || preview.error || command.phase === 'rejected' ? '重新预检' : '预检改派范围'}
              </Button>
            )}
            {!done && (
              <CommandAction
                pending={command.unconfirmed}
                busy={command.busy}
                locked={locked || preview.loading}
                onReplay={replay}
              >
                {data && (
                  <Button
                    busy={command.busy}
                    icon="truck"
                    className="btn primary"
                    disabled={locked || preview.loading}
                    reason={reason}
                    onClick={confirm}
                  >
                    确认改派
                  </Button>
                )}
              </CommandAction>
            )}
          </>
        }
      >
        <div className="modal-b scroll rm-body" ref={bodyRef}>
          <p>
            本次选中 {request.refs.length}{' '}
            个零件（含其他页已选）。只改派挂原供应商的活跃外协工序与合并外协组；新供应商不承接的工种不改派并逐项列出，逐序工序保持原周期，已有批次不受影响。
          </p>
          {!done && (
            <div className="fgrid">
              <label className="field">
                原供应商
                <select
                  aria-label="原供应商"
                  value={fromRef}
                  disabled={editLocked || suppliersQuery.loading}
                  onChange={(event) => {
                    invalidateSelection();
                    setFromRef(event.target.value);
                  }}
                >
                  <option value="">请选择原供应商</option>
                  {suppliers.map((row) => (
                    <option key={row.ref} value={row.ref}>
                      {supplierOptionText(row, false)}
                    </option>
                  ))}
                </select>
              </label>
              <label className="field">
                新供应商（仅列可用供应商）
                <select
                  aria-label="新供应商"
                  value={toRef}
                  disabled={editLocked || suppliersQuery.loading}
                  onChange={(event) => {
                    invalidateSelection();
                    setToRef(event.target.value);
                  }}
                >
                  <option value="">请选择新供应商</option>
                  {activeSuppliers.map((row) => (
                    <option key={row.ref} value={row.ref}>
                      {supplierOptionText(row, true)}
                    </option>
                  ))}
                </select>
              </label>
            </div>
          )}
          {suppliersQuery.loading && <p role="status">正在读取供应商列表…</p>}
          <ErrorBox error={suppliersQuery.error} />
          {suppliersQuery.error && (
            <Button icon="refresh-cw" disabled={locked} onClick={suppliersQuery.reload}>
              刷新供应商列表
            </Button>
          )}
          {preview.loading && <p role="status">正在预检批量改派范围…</p>}
          <div ref={topErrorRef}>
            <ErrorBox error={error} />
            <ErrorBox error={preview.error} />
          </div>
          <Issues issues={(result && result.warnings) || []} />
          {data && <ReassignPreview key={data.preview_ref} data={data} />}
          <div ref={commandFeedbackRef}>
            <Feedback command={command} />
          </div>
          {done && (
            <p role="status">
              已改派 {saved.updated_part_count} 个零件、{saved.updated_operation_count} 道工序
              {saved.summary.unchanged > 0 ? '，' + saved.summary.unchanged + ' 项不改派' : ''}
              ；系统已自动更新工艺资料状态。
            </p>
          )}
        </div>
      </Modal>
    </div>
  );
}

export { ProcessSupplierReassignDialog };
export default ProcessSupplierReassignDialog;
