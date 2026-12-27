import A from './ProcessActionContract.js';
import APSProcessAPI from './ProcessAPI.js';
import P from './ProcessContract.js';
import { Button, CommandAction, ErrorBox, Issues, Modal, useFormErrorReveal } from './ResourceControls.jsx';
import { Feedback } from './ResourceForms.jsx';
import React from './shared/runtime/react.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import { useSnapshotTicket } from './shared/session/query.js';
import { useWriteExpiry } from './shared/session/write-basis.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchGuards from './WorkbenchGuards.js';

const RESULT_LABELS = { update: '自动匹配', unchanged: '暂未登记', rejected: '不能提交' };
const RESULT_TONES = { update: 'ok', unchanged: 'warn', rejected: 'danger' };

function formatDays(value) {
  if (value === null) return '—';
  return WorkbenchFormat.number(value, { digits: 4, trim: true }) + ' 天';
}

function MatchPreview({ data }) {
  const [filter, setFilter] = React.useState('all'),
    [page, setPage] = React.useState(1);
  const rows = data.rows.filter((row) => filter === 'all' || row.result === filter);
  const pages = Math.max(1, Math.ceil(rows.length / 50)),
    current = Math.min(page, pages);
  const summary = data.summary;
  return (
    <section className="rm-preview" aria-label="批量匹配已登记工种明细">
      <div className="rm-summary" role="status">
        <span>
          可匹配 <b>{summary.update}</b>
        </span>
        <span>
          仍未登记 <b>{summary.unchanged}</b>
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
            aria-label="匹配明细筛选"
            value={filter}
            onChange={(event) => {
              setFilter(event.target.value);
              setPage(1);
            }}
          >
            <option value="all">全部 {data.rows.length} 项</option>
            <option value="update">可匹配 {summary.update} 项</option>
            <option value="unchanged">仍未登记 {summary.unchanged} 项</option>
            {summary.rejected > 0 && <option value="rejected">不能提交 {summary.rejected} 项</option>}
          </select>
        </label>
      </div>
      <div className="rm-table-wrap">
        <table className="rm-table" aria-label="批量匹配已登记工种预检">
          <caption className="wb-visually-hidden">批量匹配已登记工种预检</caption>
          <thead>
            <tr>
              <th scope="col" style={{ width: '7%' }}>
                行号
              </th>
              <th scope="col" style={{ width: '18%' }}>
                零件
              </th>
              <th scope="col" style={{ width: '10%' }}>
                工序号
              </th>
              <th scope="col" style={{ width: '14%' }}>
                工种
              </th>
              <th scope="col" style={{ width: '14%' }}>
                匹配归属
              </th>
              <th scope="col" style={{ width: '15%' }}>
                默认外协
              </th>
              <th scope="col" style={{ width: '22%' }}>
                结果 / 说明
              </th>
            </tr>
          </thead>
          <tbody>
            {rows.slice((current - 1) * 50, current * 50).map((row) => (
              <tr key={row.row} data-match-result={row.result}>
                <td>{row.row}</td>
                {row.business_code === null ? (
                  <td colSpan={5} className="muted">
                    —
                  </td>
                ) : (
                  <>
                    <td>
                      <strong>{row.business_code}</strong>
                      <div className="muted">{row.label}</div>
                    </td>
                    <td>{row.sequence}</td>
                    <td>{row.op_type_name}</td>
                    <td>{row.resolved_source === null ? '待选归属' : P.sourceLabel(row.resolved_source)}</td>
                    <td>
                      {row.supplier_label ? (
                        <>
                          {row.supplier_label}
                          <div className="muted">{formatDays(row.external_days)}</div>
                        </>
                      ) : (
                        '—'
                      )}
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
                <td colSpan={7}>{data.rows.length ? '当前筛选没有记录。' : '当前范围内没有待补工种的工序。'}</td>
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
          aria-label="匹配明细上一页"
          disabled={current <= 1}
          onClick={() => setPage(current - 1)}
        />
        <Button
          icon="chevron-right"
          aria-label="匹配明细下一页"
          disabled={current >= pages}
          onClick={() => setPage(current + 1)}
        />
      </div>
    </section>
  );
}

function ProcessOpTypeMatchDialog({ request, command, onClose, onCommitted }) {
  const [error, setError] = React.useState(null);
  const notified = React.useRef(null);
  const autoRan = React.useRef(false);
  const bodyRef = React.useRef(null),
    topErrorRef = React.useRef(null),
    commandFeedbackRef = React.useRef(null);
  const guardId = 'process-match-op-types-' + React.useId();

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
  // 预检是开窗自动做的、窗里没有用户填写：离开提醒只看在途确认与结果未决（R13）。
  const dirty = !done && (command.busy || Boolean(command.unconfirmed));
  const locked = command.busy;
  const { expired, checkExpired } = useWriteExpiry(data ? data.expires_at : null);

  const guardOwner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    dirty,
    message: command.unconfirmed
      ? '上次自动匹配工种操作尚未收到结果，可能已生效；离开将无法核对本次结果，请先点「重试并核对结果」或刷新列表核对。'
      : '自动匹配工种的确认正在提交，离开将放弃本次核对。',
  });

  React.useEffect(() => {
    if (!done || notified.current === command.result.receipt_ref) return;
    notified.current = command.result.receipt_ref;
    onCommitted(command.result);
  }, [done, command.result, onCommitted]);

  React.useEffect(() => {
    if (command.stale) ticket.markStale();
  }, [command.stale, ticket]);

  async function preflight() {
    if (locked || done || preview.loading) return;
    let body;
    try {
      body = A.matchOpTypesBody(request);
    } catch (problem) {
      setError(problem);
      return;
    }
    await preview.run((signal) => {
      setError(null);
      return ticket.withFresh((snap) => APSProcessAPI.matchOpTypesPreview({ ...body, snapshot_ref: snap }, signal), {
        isAlive: () => !signal.aborted,
        signal,
      });
    });
  }

  React.useEffect(() => {
    if (autoRan.current) return;
    autoRan.current = true;
    preflight();
  }, []);

  async function close(detail) {
    if (locked) return;
    const confirmed = Boolean(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner);
    if (!done && !confirmed && !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))) return;
    preview.cancel();
    if (command.unconfirmed) command.abandon();
    else if (!command.reset()) return;
    onClose();
  }

  function replay() {
    if (locked || done || preview.loading || !command.unconfirmed) return;
    setError(null);
    preview.clearError();
    return command.replay();
  }

  let reason = A.blocked(result);
  if (!reason && data && data.summary.update === 0) reason = '当前范围内没有可自动匹配的已登记工种。';
  if (!reason && expired) reason = '预检已过期，请重新预检。';

  function confirm() {
    if (command.unconfirmed || locked || done || preview.loading) return;
    if (!data || reason || checkExpired()) return;
    setError(null);
    preview.clearError();
    command.submit('process_bulk', 'match_op_types', data.preview_ref, data.write_context, {
      preview_ref: data.preview_ref,
    });
  }

  const scopeHint = request.refs.length
    ? '本次检查已选的 ' + request.refs.length + ' 个零件（含其他页已选）。'
    : '当前未勾选具体零件，将检查当前筛选范围内所有含待补工种的零件。';

  return (
    <div className={'plana rm-actions' + (data ? ' rm-wide' : '')}>
      <Modal
        title="自动匹配已登记工种"
        icon="check"
        guardOwner={guardOwner}
        locked={locked}
        onClose={close}
        footer={
          <>
            <Button disabled={locked} onClick={() => close()}>
              {done ? '完成' : '取消'}
            </Button>
            {!done && (
              <Button icon="refresh-cw" disabled={locked} busy={preview.loading} onClick={preflight}>
                重新预检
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
                    icon="check"
                    className="btn primary"
                    disabled={locked || preview.loading}
                    reason={reason}
                    onClick={confirm}
                  >
                    确认匹配
                  </Button>
                )}
              </CommandAction>
            )}
          </>
        }
      >
        <div className="modal-b scroll rm-body" ref={bodyRef}>
          <p>
            {scopeHint}
            只对待补工种的工序补齐已登记同名工种、归属及默认外协信息；已选工种的工序和已填工时保持不变，路线顺序也不变。
          </p>
          {preview.loading && <p role="status">正在检查可匹配的已登记工种…</p>}
          <div ref={topErrorRef}>
            <ErrorBox error={error} />
            <ErrorBox error={preview.error} />
          </div>
          <Issues issues={(result && result.warnings) || []} />
          {data && <MatchPreview key={data.preview_ref} data={data} />}
          <div ref={commandFeedbackRef}>
            <Feedback command={command} />
          </div>
          {done && (
            <p role="status">
              已匹配 {saved.updated_part_count} 个零件、{saved.updated_operation_count}{' '}
              道工序；系统已自动更新工艺资料状态。
            </p>
          )}
        </div>
      </Modal>
    </div>
  );
}

export { ProcessOpTypeMatchDialog };
export default ProcessOpTypeMatchDialog;
