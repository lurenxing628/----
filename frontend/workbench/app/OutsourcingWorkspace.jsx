import React from './shared/runtime/react.js';
import C from './OutsourcingContract.js';
import { useCommand } from './shared/session/command-session.js';
import P from './OutsourcingControls.jsx';
import { Button, ErrorBox, Issues, EmptyState } from './ResourceControls.jsx';
import { SavedNotice } from './ResourceForms.jsx';
import WorkbenchHandlerMemory from './WorkbenchHandlerMemory.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import { ref48, failure } from './shared/contract/kit.js';
import { useQuery } from './shared/session/query.js';
import { pageReadError, useWriteSettlement } from './shared/session/write-settlement.js';

// 登记详情与核实历史：同一条登记翻页、刷新与写后重读期间接着显示它上一次读回的历史（shown），「登记到货 / 更正」与翻页只认这次读取的结果，读回前禁用。
// 历史查看状态锚在父页的刷新次数（revision）上，渲染时就地判定：父页刷新或写后重读就回到第 1 页，每页条数照旧。
function Records({ selected, revision, onEdit, onClose, blocked }) {
  const [view, setView] = React.useState(() => ({ revision, query: { page: 1, size: 10 } }));
  const q = view.revision === revision ? view.query : { page: 1, size: view.query.size };
  const read = useQuery((signal) => C.read('history', q, selected, signal), [view, selected, revision], {
    keep: selected,
  });
  const result = read.result,
    shown = read.shown,
    data = shown && shown.data,
    item = data && data.item;
  const reading = read.loading || !result;
  function reload() {
    setView({ revision, query: { page: 1, size: q.size } });
  }
  function change(patch, paging = false) {
    const next = { ...q, ...patch, page: paging ? patch.page : 1 };
    setView({ revision, query: next });
  }
  return (
    <section className="os-detail" aria-label="外协登记与历史">
      <div className="os-heading">
        <h4>登记详情与核实历史</h4>
        <div className="os-tools">
          <Button icon="refresh-cw" aria-label="刷新登记历史" disabled={read.loading} onClick={reload} />
          <Button icon="x" aria-label="收起外协详情" onClick={onClose} />
        </div>
      </div>
      <ErrorBox error={read.error} />
      {read.loading && !shown && <EmptyState kind="loading" title="正在读取这条登记和它的历史" />}
      {item && (
        <div data-outsourcing-detail={item.outsourcing_ref} aria-busy={read.loading}>
          <P.Target target={item.target} reported={item.reported_quantities} />
          <Issues issues={item.issues} />
          <P.Facts facts={item} total={item.target_quantity} />
          <div className="os-heading">
            <span className="os-muted" role="status">
              {read.loading ? '正在刷新登记历史…' : WorkbenchTerms.data_as_of(P.when(shown.meta.as_of))}
            </span>
            <Button
              icon="square-pen"
              disabled={blocked || reading}
              reason={!item.can_preview ? '来源资料已变化，请重新核对工序。' : ''}
              onClick={() => onEdit(result.data.item)}
            >
              登记到货 / 更正
            </Button>
          </div>
          {data.history.items.map((entry, i) => (
            <details className="os-history" key={entry.fact_ref} data-fact-ref={entry.fact_ref}>
              <summary>
                第 {data.history.page.total - (data.history.page.number - 1) * data.history.page.size - i} 次 ·{' '}
                {P.when(entry.confirmed_at)} · {entry.declared_operator} · {C.states[entry.after.confirmedState]}
                {entry.arrival_quantity > 0 && ' · 到货 ' + entry.arrival_quantity + ' 件'}
              </summary>
              <P.Facts facts={entry.after} before={entry.before} total={item.target_quantity} />
              <p>{entry.reason}</p>
              <div className="os-muted">记录人 {entry.local_operator}</div>
              <WorkbenchReference entries={{ 历史编号: entry.fact_ref }} />
            </details>
          ))}
          <P.Pager
            page={data.history.page}
            label="外协历史"
            busy={reading}
            onPage={(page) => change({ page }, true)}
            onSize={(size) => change({ size })}
          />
        </div>
      )}
    </section>
  );
}

function Content({ outsourcingRef, batchRef, operationRef, returnTo, backAction }) {
  const command = useCommand(C);
  // 经办人记忆归这个工作区：开窗时编辑窗读一次初值，确收后这里按回执写一次。
  const memory = WorkbenchHandlerMemory.useFormMemory();
  const [q, setQuery] = React.useState(() => ({ page: 1, size: 10, status: 'all' }));
  const [selected, setSelected] = React.useState(outsourcingRef || null);
  const workspaceRef = React.useRef(null);
  const returnFocusRef = React.useRef(null);
  const [dialog, setDialog] = React.useState(() =>
    batchRef && operationRef
      ? { item: null, initialTarget: { batch_ref: batchRef, operation_ref: operationRef } }
      : null,
  );
  const [revision, refresh] = React.useReducer((n) => n + 1, 0);
  // 从值班台带来的预填新增意图（batch_ref + operation_ref）只用这一次：新增窗开出后立即从当前历史条目剥掉，F5、后退不再重复弹窗。
  const { consumeEntry } = WorkbenchPageContext.usePageLocate();
  React.useEffect(() => {
    if (batchRef !== undefined) consumeEntry(['batch_ref', 'operation_ref']);
  }, []);
  // notice 是确收并读回列表后关窗显示的保存提示，用户可关闭。
  const [notice, setNotice] = React.useState(null);
  // 刷新、换筛选、翻页期间继续显示上一次读到的列表，只标 aria-busy，不把整块清空：保留键固定不变。
  // 翻页、点开某条登记依赖这次读取的结果（行身份），读取进行中或还没读回时禁用（listBusy）。
  const read = useQuery((signal) => C.read('receipts', q, undefined, signal), [q, revision], { keep: 'receipts' });
  const savedReceipt = command.phase === 'done' ? command.result : null;
  const result = read.result,
    blocked = command.busy || !!savedReceipt,
    listBusy = read.loading || !result;
  const shown = read.shown,
    data = shown && shown.data;
  // 页面快照只发布唯一的 selected（收起时省略），保留进入时的 return_to；建单意图不进快照。列表首读落定前不发布。
  WorkbenchPageContext.useSnapshot(
    {
      ...(selected ? { outsourcing_ref: selected } : {}),
      ...(returnTo !== undefined ? { return_to: returnTo } : {}),
    },
    Boolean(result),
  );
  const filterNames = { awaiting: '待回厂', overdue: '超期未回', returned: '已回厂' };
  const activeQuery = (q.query || '').trim();
  const hasFilter = q.status !== 'all' || Boolean(activeQuery);
  // 下一次列表读取的查询：翻页切到目标页，其余（改筛选、刷新、写后重读）回到第 1 页。
  function nextQuery(patch, paging = false) {
    const next = { ...q, ...patch, page: paging ? patch.page : 1 };
    if (next.query === '') delete next.query;
    return next;
  }
  function change(patch, paging = false) {
    setQuery(nextQuery(patch, paging));
  }
  const search = P.useSearchDraft(q.query, (query) => change({ query }));
  function clearFilters() {
    search.reset('');
    change({ status: 'all', query: '' });
  }
  function reload() {
    change({});
    refresh();
  }
  // 确收（每张回执一次）：记一次经办人，选中这条登记。
  React.useEffect(() => {
    if (!savedReceipt) return;
    memory.confirmed(savedReceipt.data.declared_operator);
    setSelected(savedReceipt.data.outsourcing_ref);
  }, [savedReceipt]);
  // 交付这次已确认的登记：结束命令、关窗并给可关闭的保存提示。读回成功由写后读结算自动交付；读回失败时用户关窗，经 dismiss 补交一次。
  function finish() {
    if (!command.reset()) return;
    setDialog(null);
    setNotice({ message: WorkbenchTerms.outcomes.done('外协登记'), issues: [] });
  }
  // 按这次回执重读第 1 页列表（丢掉旧读快照）：读回成功才关窗给提示；读回进行中锁住关窗，读回失败窗口保持，窗内给「刷新保存结果」（只重读不重提交）。
  const settlement = useWriteSettlement(savedReceipt ? savedReceipt.receipt_ref : null, {
    read: () => {
      const next = nextQuery({});
      setQuery(next);
      refresh();
      return read.reloadAndWait((signal) => C.read('receipts', next, undefined, signal));
    },
    onSettled: finish,
  });
  function open(ref) {
    returnFocusRef.current = null;
    command.clearRejection({ includeStale: true });
    setSelected(ref);
    setDialog(null);
  }
  function closeRecords() {
    returnFocusRef.current = selected;
    setSelected(null);
  }
  React.useLayoutEffect(() => {
    if (selected !== null || !returnFocusRef.current) return;
    const targetRef = returnFocusRef.current;
    returnFocusRef.current = null;
    const root = workspaceRef.current;
    if (!root) return;
    const row = Array.from(root.querySelectorAll('tr[data-outsourcing-ref]')).find(
      (node) => node.getAttribute('data-outsourcing-ref') === targetRef,
    );
    const button = row && row.querySelector('.wb-col-actions button');
    if (!button || button.disabled || !button.getClientRects().length) return;
    button.focus({ preventScroll: true });
    const rect = button.getBoundingClientRect();
    const page = button.closest('.page-content');
    const pageBounds = page ? page.getBoundingClientRect() : { top: 0, bottom: window.innerHeight };
    const frame = button.closest('.wb-table-frame');
    const frameBounds = frame ? frame.getBoundingClientRect() : null;
    const outside = (bounds) => rect.top < bounds.top || rect.bottom > bounds.bottom;
    if (outside(pageBounds) || (frameBounds && outside(frameBounds))) {
      button.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    }
  }, [selected]);
  function edit(item) {
    command.clearRejection({ includeStale: true });
    setNotice(null);
    setDialog({ item, initialTarget: null });
  }
  return (
    <section
      ref={workspaceRef}
      className="outsourcing-live"
      aria-label="外协登记"
      data-outsourcing-workspace
      data-ready={!!data}
    >
      <div className="os-heading">
        {backAction}
        <h3>外协发出与回厂登记</h3>
        <div className="os-tools">
          <label className="os-search">
            查找登记
            <input
              type="search"
              aria-label="查找外协登记"
              maxLength={200}
              placeholder="批次号、图号、工序、外协供应商或经办人"
              {...search.inputProps}
            />
          </label>
          <label>
            登记筛选
            <select
              aria-label="外协登记筛选"
              value={q.status}
              disabled={read.loading}
              onChange={(e) => change({ status: e.target.value })}
            >
              {[
                ['all', '全部登记'],
                ['awaiting', '待回厂'],
                ['overdue', '超期未回'],
                ['returned', '已回厂'],
              ].map(([k, label]) => (
                <option key={k} value={k}>
                  {label}
                </option>
              ))}
            </select>
          </label>
          {hasFilter && (
            <Button disabled={read.loading} onClick={clearFilters}>
              清除筛选
            </Button>
          )}
          <Button
            icon="refresh-cw"
            aria-label="刷新外协登记"
            disabled={command.busy || read.loading}
            onClick={reload}
          />
          <Button className="btn primary" icon="plus" disabled={blocked} onClick={() => edit(null)}>
            新增外协登记
          </Button>
        </div>
      </div>
      {notice && <SavedNotice notice={notice} onClose={() => setNotice(null)} />}
      <ErrorBox error={pageReadError(read.error, settlement.error)} />
      {read.loading && !shown && <EmptyState kind="loading" title="正在读取外协登记" />}
      {data && (
        <>
          <div className="os-muted" role="status">
            {read.loading ? '正在刷新外协登记…' : WorkbenchTerms.data_as_of(P.when(shown.meta.as_of))}
          </div>
          <div
            className="os-scroll os-register-scroll wb-table-shell wb-table-frame"
            data-sticky-head
            data-sticky-actions
            aria-busy={read.loading}
          >
            <table className="os-table wb-table">
              <caption className="wb-visually-hidden">外协发出与回厂登记</caption>
              <thead>
                <tr>
                  <th scope="col" className="wb-col-key">
                    批次 / 成员
                  </th>
                  <th scope="col">外协供应商 / 状态</th>
                  <th scope="col">实际发出</th>
                  <th scope="col">计划 / 实际回厂</th>
                  <th scope="col" className="wb-col-actions">
                    操作
                  </th>
                </tr>
              </thead>
              <tbody>
                {data.items.map((r) => {
                  const codes = r.target.operations.map((o) => o.business_code).join('、');
                  return (
                    <tr
                      key={r.outsourcing_ref}
                      data-outsourcing-ref={r.outsourcing_ref}
                      data-selected={selected === r.outsourcing_ref}
                      aria-selected={selected === r.outsourcing_ref}
                    >
                      <td className="wb-col-key">
                        <b>
                          {r.target.batch.business_code} · {P.value(r.target.batch.label)}
                        </b>
                        <div className="os-muted">
                          {r.target.kind === 'merged' ? '合并发出' : '单工序'} · {codes}
                        </div>
                      </td>
                      <td>
                        {r.target.supplier.label}
                        <div>
                          <span
                            className={
                              'os-state ' +
                              (r.overdue
                                ? 'danger'
                                : !r.awaiting_return
                                  ? 'success'
                                  : r.confirmedState === 'awaiting_confirmation'
                                    ? 'warning'
                                    : '')
                            }
                          >
                            {r.overdue ? '超期未回 · ' : ''}
                            {C.states[r.confirmedState]}
                          </span>
                          {r.confirmedState === 'partially_returned' && (
                            <div className="os-muted">{P.pieces(r.returned_quantity, r.target_quantity)}</div>
                          )}
                        </div>
                      </td>
                      <td>{P.when(r.sent)}</td>
                      <td>
                        {P.when(r.planned)}
                        <div className="os-muted">
                          {r.returned !== null
                            ? P.when(r.returned)
                            : r.last_arrival_at === null
                              ? '未回厂'
                              : '最近到货 ' + P.when(r.last_arrival_at)}
                        </div>
                      </td>
                      <td className="wb-col-actions">
                        <Button
                          className="mini"
                          icon="chevron-right"
                          aria-label={'查看外协登记 ' + codes}
                          disabled={listBusy}
                          onClick={() => open(r.outsourcing_ref)}
                        >
                          详情
                        </Button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          {!data.items.length && (
            <EmptyState
              kind={hasFilter ? 'filtered' : 'empty'}
              title={
                data.page.total
                  ? '当前页没有登记'
                  : !hasFilter
                    ? '还没有外协登记'
                    : activeQuery
                      ? '没有匹配的外协登记'
                      : '没有' + filterNames[q.status] + '的登记'
              }
              hint={
                !hasFilter
                  ? '有可登记的外协工序时，点「新增外协登记」开始登记。'
                  : '可以修改查找条件或切换筛选查看其他登记。'
              }
              action={
                hasFilter ? (
                  <Button disabled={read.loading} onClick={clearFilters}>
                    {activeQuery ? '清除筛选' : '查看全部登记'}
                  </Button>
                ) : undefined
              }
            />
          )}
          <P.Pager
            page={data.page}
            label="外协登记"
            busy={listBusy}
            onPage={(page) => change({ page }, true)}
            onSize={(size) => change({ size })}
          />
        </>
      )}
      {selected && (
        <Records
          key={selected}
          selected={selected}
          revision={revision}
          onEdit={edit}
          onClose={closeRecords}
          blocked={blocked}
        />
      )}
      {dialog && (
        <P.Editor
          key={
            dialog.item
              ? dialog.item.latest_fact_ref
              : dialog.initialTarget
                ? 'create:' + dialog.initialTarget.operation_ref
                : 'create'
          }
          item={dialog.item}
          initialTarget={dialog.initialTarget}
          command={command}
          memory={memory}
          settlement={settlement}
          onClose={() => {
            if (savedReceipt) settlement.dismiss(finish);
            else {
              command.clearRejection({ includeStale: true });
              setDialog(null);
            }
          }}
          onOpen={open}
        />
      )}
    </section>
  );
}

function OutsourcingWorkspace({ outsourcingRef, batchRef, operationRef, returnTo, backAction }) {
  const hasCreateTarget = batchRef !== undefined || operationRef !== undefined;
  if (
    (outsourcingRef !== undefined && !ref48(outsourcingRef)) ||
    (hasCreateTarget && (!ref48(batchRef) || !ref48(operationRef) || outsourcingRef !== undefined))
  ) {
    return (
      <>
        {backAction}
        <ErrorBox error={failure('本页数据已过期，请刷新后重试。')} />
      </>
    );
  }
  return (
    <Content
      key={(outsourcingRef || '') + ':' + (operationRef || '')}
      outsourcingRef={outsourcingRef}
      batchRef={batchRef}
      operationRef={operationRef}
      returnTo={returnTo}
      backAction={backAction}
    />
  );
}

export { OutsourcingWorkspace, Content, Records };
export default OutsourcingWorkspace;
