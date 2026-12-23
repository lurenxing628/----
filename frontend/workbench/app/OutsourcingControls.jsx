import React from './shared/runtime/react.js';
import C from './OutsourcingContract.js';
import {
  Button,
  ErrorBox,
  Issues,
  Modal,
  Field,
  focusFirstInvalid,
  EmptyState,
  Pager as BasePager,
} from './ResourceControls.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchHandlerMemory from './WorkbenchHandlerMemory.js';
import ArrangementExecutor from './ArrangementExecutor.js';
import { SavedResult } from './shared/ui/SavedResult.jsx';
import { useQuery } from './shared/session/query.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import {
  localNow,
  localSecond,
  normalizeSecondText,
  sameSecondText,
  sameTrimText,
  sameRefSet,
} from './shared/contract/kit.js';
import { fieldErrors, fieldMessages } from './resource-contract.js';

function sameOutsourcingDraft(a, b) {
  return (
    a.kind === b.kind &&
    a.confirmedState === b.confirmedState &&
    a.sync === b.sync &&
    a.correctCount === b.correctCount &&
    sameSecondText(a.sent, b.sent) &&
    sameSecondText(a.planned, b.planned) &&
    sameSecondText(a.arrival_at, b.arrival_at) &&
    sameSecondText(a.last_arrival_at, b.last_arrival_at) &&
    sameTrimText(a.arrival_quantity, b.arrival_quantity) &&
    sameTrimText(a.returned_quantity, b.returned_quantity) &&
    sameTrimText(a.declared_operator, b.declared_operator) &&
    sameTrimText(a.reason, b.reason)
  );
}

const formPaths = [
  'sent',
  'planned',
  'confirmedState',
  'arrival_quantity',
  'arrival_at',
  'sync_production_report',
  'returned_quantity',
  'last_arrival_at',
  'declared_operator',
  'reason',
];
const value = (v) => (v === null || v === '' ? '未填写' : v);
const when = (v) => WorkbenchFormat.dateTime(v, { seconds: true });
// 已回件数：应回件数读不到（来源已失效）时只写已回。
const pieces = (count, total) => '已回 ' + count + (total === null ? '' : ' / 共 ' + total) + ' 件';
function factText(k, v, total) {
  if (k === 'confirmedState') return C.states[v];
  if (k === 'returned_quantity') return pieces(v, total);
  if (v === null) return k === 'returned' ? '未回齐' : '还没有到货';
  return when(v);
}
const previewToken = (preview) => preview.data.write_context.write_token;

function Pager({ page, busy, onPage, onSize, label }) {
  return (
    <BasePager
      page={page}
      sizes={[2, 10, 20, 50, 100]
        .concat(page.size)
        .filter((v, i, all) => all.indexOf(v) === i)
        .sort((a, b) => a - b)}
      label={label}
      sizeLabel={label + '每页数量'}
      disabled={busy}
      onPage={onPage}
      onSize={onSize}
    />
  );
}

// reported 是登记详情并列给出的各成员已报合格数量（执行台账已知的完成数），只在详情里有。
function Target({ target, reported }) {
  return (
    <section className="os-target" aria-label="本次外协成员">
      <div className="os-heading">
        <b>
          {target.batch.business_code} · {value(target.batch.label)}
        </b>
        <span>
          {ArrangementExecutor.supplierText(target.supplier.label)} · {target.kind === 'merged' ? '合并发出' : '单工序'}{' '}
          · {target.operations.length} 道工序
        </span>
      </div>
      <div className="os-muted">
        图号：{target.part.business_code} · {target.part.label}
      </div>
      <div className="os-members">
        {target.operations.map((o) => (
          <span key={o.operation_ref}>
            第 {o.sequence} 序 · {o.label} · {o.business_code}
            {o.piece !== null ? ' · 分件 ' + o.piece : ' · 整批'}
            {reported && ' · 已报合格 ' + reported[o.operation_ref] + ' 件'}
          </span>
        ))}
      </div>
    </section>
  );
}

// total 是这次外协应回的件数，来源已失效的登记为 null。
function Facts({ facts, before, total }) {
  return (
    <dl className="os-facts">
      {C.fields.map((k) => (
        <div key={k}>
          <dt>{C.labels[k]}</dt>
          <dd>
            {before && before[k] !== facts[k] && <del>{factText(k, before[k], total)}</del>}
            <span>{factText(k, facts[k], total)}</span>
          </dd>
        </div>
      ))}
    </dl>
  );
}

function ReportsNote({ rows, input }) {
  if (rows.length)
    return (
      <div className="os-note">
        确认后同时为 {rows.length} 道外协工序各记一条完工报工：完成 {input.arrival_quantity}{' '}
        件，起止按上一批到货（首批按实际发出）到这次到货。外协报工不记有效工时和设备人员。
      </div>
    );
  return input.arrival_quantity ? (
    <div className="os-note">这次只登记物流，不生成完工报工；工序完工请到「现场记录」报工。</div>
  ) : null;
}

function selectedRowIssue(row, first, mode) {
  if (row.unavailable_reason) return row.unavailable_reason;
  if (row.outsourcing_ref) return '已有外协登记';
  if (!row.can_register) return row.issues[0].message;
  return mode === 'merged' ? C.memberConflict(first, row) : '';
}

// 中文输入法合成搜索输入规则：合成期间只更新草稿、不触发请求；合成结束提交一次且同值不重发，
// 外协登记列表与候选工序搜索框共用此钩子。
function useSearchDraft(value, onCommit) {
  const committed = value || '';
  const [draft, setDraft] = React.useState(committed);
  const composingRef = React.useRef(false);
  const committedRef = React.useRef(committed);
  committedRef.current = committed;
  React.useEffect(() => {
    if (!composingRef.current) setDraft(committed);
  }, [committed]);
  function commit(nextValue) {
    if (nextValue === committedRef.current) return;
    committedRef.current = nextValue;
    onCommit(nextValue);
  }
  return {
    reset() {
      composingRef.current = false;
      committedRef.current = '';
      setDraft('');
    },
    inputProps: {
      value: draft,
      onChange(event) {
        const nextValue = event.target.value;
        setDraft(nextValue);
        if (!composingRef.current) commit(nextValue);
      },
      onCompositionStart() {
        composingRef.current = true;
      },
      onCompositionEnd(event) {
        composingRef.current = false;
        const nextValue = event.target.value;
        setDraft(nextValue);
        commit(nextValue);
      },
    },
  };
}

// 翻页、查找和刷新的读取进行中，表体继续显示上一次读回的工序（read.shown，表框标 aria-busy），首读还没有展示值时才画读取空态；
// 每份读回带着发出它的查找条件（query），空表是「没有匹配」还是「没有可读取」按屏上这份的条件判断，清除筛选后新读取回来前不提前改口。
// 行勾选、「打开已有登记」与翻页只认当前读取的 result，读取进行中或没有结果时锁住（rowsLocked）；成员同步（onSyncRows）只消费 result。
function TargetPicker({
  mode,
  selectedRows,
  selected,
  initialTarget,
  onToggle,
  onClear,
  onSyncRows,
  onPickerState,
  onMode,
  disabled,
  onOpen,
}) {
  const [q, setQuery] = React.useState(() =>
    initialTarget ? { page: 1, size: 10, batch_ref: initialTarget.batch_ref } : { page: 1, size: 10 },
  );
  const selectedRowsRef = React.useRef(selectedRows);
  selectedRowsRef.current = selectedRows;
  const initialPendingRef = React.useRef(Boolean(initialTarget));
  const read = useQuery(
    (signal) => {
      const refs = Array.from(selectedRowsRef.current.keys());
      if (initialTarget && initialPendingRef.current && !refs.includes(initialTarget.operation_ref)) {
        refs.push(initialTarget.operation_ref);
      }
      return C.read('targets', q, undefined, signal, !q.snapshot_ref ? refs : null).then((response) => ({
        query: q,
        response,
      }));
    },
    [q],
    { keep: 'targets' },
  );
  const result = read.result && read.result.response,
    data = result && result.data;
  const shown = read.shown,
    shownData = shown && shown.response.data,
    shownFiltered = Boolean(shown && (shown.query.query || shown.query.batch_ref));
  const rowsLocked = disabled || read.loading || !result;
  React.useEffect(() => {
    if (!data) return;
    const isInitial = initialPendingRef.current;
    initialPendingRef.current = false;
    onSyncRows(data.items, data.checked_operations || null, isInitial ? initialTarget : null);
  }, [data, onSyncRows, initialTarget]);
  React.useEffect(() => {
    onPickerState({ loading: read.loading, error: read.error });
  }, [read.loading, read.error, onPickerState]);
  React.useEffect(() => () => onPickerState({ loading: false, error: null }), [onPickerState]);
  const firstSelected = selected[0] || null;
  function change(patch, paging = false) {
    const next = { ...q, ...patch, page: paging ? patch.page : 1 };
    delete next.snapshot_ref;
    if (next.batch_ref === undefined) delete next.batch_ref;
    if (next.query === '') delete next.query;
    if (paging) next.snapshot_ref = result.meta.snapshot_ref;
    setQuery(next);
  }
  const search = useSearchDraft(q.query, (query) => change({ query }));
  function reset() {
    const next = { ...q, page: 1 };
    delete next.snapshot_ref;
    setQuery(next);
  }
  return (
    <section aria-label="选择外协工序">
      <div className="os-heading">
        <div className="os-modes" role="radiogroup" aria-label="发出方式">
          {[
            ['single', '单工序'],
            ['merged', '合并发出'],
          ].map(([k, label]) => (
            <label key={k}>
              <input
                type="radio"
                name="os-mode"
                value={k}
                checked={mode === k}
                disabled={disabled}
                onChange={() => {
                  onClear();
                  onMode(k);
                }}
              />
              {label}
            </label>
          ))}
        </div>
        <div className="os-tools">
          {q.batch_ref && (
            <Button className="mini" disabled={disabled} onClick={() => change({ batch_ref: undefined })}>
              查看全部批次
            </Button>
          )}
          <Button
            icon="refresh-cw"
            aria-label="刷新可登记工序"
            busy={read.loading}
            disabled={disabled}
            onClick={reset}
          />
        </div>
      </div>
      <label className="os-search">
        查找工序
        <input
          type="search"
          aria-label="查找外协工序"
          maxLength={200}
          placeholder="批次号、图号、工序、分件或外协供应商"
          disabled={disabled}
          {...search.inputProps}
        />
      </label>
      <p className="os-muted">同一次发出的连续外协工序可以合并；中间需要回厂加工时，请分次登记。</p>
      <ErrorBox error={read.error} />
      {read.loading && !shownData && <EmptyState kind="loading" title="正在读取外协工序" />}
      {shownData && (
        <>
          <div
            className="os-scroll os-pick-scroll wb-table-shell wb-table-frame"
            data-sticky-head
            data-sticky-actions
            aria-busy={read.loading || undefined}
          >
            <table className="os-pick-table wb-table">
              <caption className="wb-visually-hidden">可登记的外协工序</caption>
              <thead>
                <tr>
                  <th scope="col" className="wb-col-key">
                    选择
                  </th>
                  <th scope="col" className="wb-col-key os-operation-key">
                    工序 / 名称
                  </th>
                  <th scope="col">批次 / 外协供应商</th>
                  <th scope="col" className="wb-col-actions">
                    登记情况
                  </th>
                </tr>
              </thead>
              <tbody>
                {shownData.items.map((r) => {
                  const chosen = selectedRows.has(r.operation_ref);
                  const other = mode === 'merged' ? C.memberConflict(firstSelected, r) : '';
                  return (
                    <tr
                      key={r.operation_ref}
                      data-target-ref={r.operation_ref}
                      data-selected={chosen}
                      aria-selected={chosen}
                    >
                      <td className="wb-col-key">
                        <input
                          type={mode === 'single' ? 'radio' : 'checkbox'}
                          name="os-member"
                          aria-label={'选择工序 ' + r.business_code}
                          checked={chosen}
                          disabled={rowsLocked || (!chosen && (!r.can_register || !!other || selectedRows.size >= 200))}
                          onChange={(e) => onToggle(r, e.target.checked)}
                        />
                      </td>
                      <td className="wb-col-key os-operation-key">
                        <b>
                          第 {r.sequence} 序 · {r.label}
                        </b>
                        <div>{r.business_code}</div>
                        <div className="os-muted">{r.piece === null ? '整批工序' : '分件 ' + r.piece}</div>
                      </td>
                      <td>
                        {r.batch.business_code + ' · ' + (r.batch.label || '名称未填写')}
                        <div className="os-muted">
                          {ArrangementExecutor.supplierName(r.supplier ? r.supplier.label : null)}
                        </div>
                      </td>
                      <td className="wb-col-actions">
                        {r.outsourcing_ref ? (
                          <Button
                            className="mini"
                            icon="arrow-right"
                            disabled={rowsLocked}
                            onClick={() => onOpen(r.outsourcing_ref)}
                          >
                            打开已有登记
                          </Button>
                        ) : r.can_register ? (
                          other || '可登记'
                        ) : (
                          '不可登记'
                        )}
                        <Issues issues={r.issues} />
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          {!shownData.items.length && (
            <EmptyState
              kind={shownFiltered ? 'filtered' : 'empty'}
              title={shownFiltered ? '没有匹配的外协工序' : '没有可读取的外协工序'}
              hint="可修改查找条件、刷新工序列表，或返回资源资料核对外协工艺。"
              action={
                shownFiltered ? (
                  <Button
                    disabled={disabled || read.loading}
                    onClick={() => {
                      search.reset();
                      change({ query: '', batch_ref: undefined });
                    }}
                  >
                    清除筛选
                  </Button>
                ) : undefined
              }
            />
          )}
          <Pager
            page={shownData.page}
            label="工序"
            busy={rowsLocked}
            onPage={(page) => change({ page }, true)}
            onSize={(size) => change({ size })}
          />
        </>
      )}
      {(shownData || selected.length > 0) && (
        <div className="os-selected" aria-label="已选择成员">
          <b>已选 {selected.length} 道</b>
          {selected.map((r) => {
            const problem = selectedRowIssue(r, firstSelected, mode);
            return (
              <span key={r.operation_ref}>
                第 {r.sequence} 序 · {r.label} · {r.piece === null ? '整批' : '分件 ' + r.piece} · {r.business_code}
                {problem ? '（' + problem + '）' : ''}
                <Button
                  className="mini"
                  icon="x"
                  aria-label={'移除工序 ' + r.business_code}
                  disabled={disabled}
                  onClick={() => onToggle(r, false)}
                />
              </span>
            );
          })}
        </div>
      )}
    </section>
  );
}

// 同步生成完工报工被报工核对拒绝时（拒绝指向这个勾选），给出取消勾选、只登记物流的出口。
const syncRefused = (error) => fieldMessages(fieldErrors(error), 'sync_production_report').length > 0;

function FormFields({ draft, item, selected, update, disabled, error, operatorHint }) {
  const arriving = C.arriving(draft);
  const sentValid = localSecond(normalizeSecondText(draft.sent));
  const processExtDays = !item ? C.processExtDays(draft.kind, selected) : null;
  const remainingToFill = item
    ? item.remaining_quantity
    : selected && selected.length > 0 && typeof selected[0].target_quantity === 'number'
      ? selected[0].target_quantity
      : null;
  const fillNow = (k) => (
    <Button className="mini" disabled={disabled} onClick={() => update(k, localNow())}>
      填当前时间
    </Button>
  );
  const datetime = (k, label, required, hint, tools) => (
    <div key={k} className="os-field-group">
      <Field label={label} path={k} error={error} required={required} hint={hint}>
        <input
          type="datetime-local"
          step="1"
          aria-label={label}
          value={draft[k]}
          disabled={disabled}
          onChange={(e) => update(k, e.target.value)}
        />
      </Field>
      {tools && <div className="os-field-tools">{tools}</div>}
    </div>
  );
  const plannedTools = (
    <>
      {[1, 3, 7].map((days) => (
        <Button
          key={days}
          className="mini"
          disabled={disabled || !sentValid}
          onClick={() => update('planned', C.addCalendarDays(draft.sent, days))}
        >
          +{days}天
        </Button>
      ))}
      {processExtDays !== null && (
        <Button
          className="mini"
          disabled={disabled || !sentValid}
          onClick={() => update('planned', C.addCalendarDays(draft.sent, processExtDays))}
        >
          按工艺 +{WorkbenchFormat.number(processExtDays, { digits: 4, trim: true })}天
        </Button>
      )}
    </>
  );
  return (
    <div className="os-form">
      {datetime('sent', C.labels.sent, true, '填写实际发出时刻，不能晚于当前时间。', fillNow('sent'))}
      {datetime('planned', C.labels.planned, true, '基于本单实际发出时间按自然日推算，可按约定微调。', plannedTools)}
      {C.choosesState(draft, item) && (
        <Field label="确认状态" path="confirmedState" error={error} required>
          <select
            aria-label="外协确认状态"
            value={draft.confirmedState}
            disabled={disabled}
            onChange={(e) => update('confirmedState', e.target.value)}
          >
            {C.recordableStates.map((k) => (
              <option key={k} value={k}>
                {C.states[k]}
              </option>
            ))}
          </select>
        </Field>
      )}
      {!draft.correctCount && (
        <>
          <div className="os-field-group">
            <Field
              label="本次到货数量"
              path="arrival_quantity"
              error={error}
              hint="按件填写这一批实际回厂的数量；还没到货就不填。"
            >
              <input
                type="text"
                inputMode="numeric"
                aria-label="本次到货数量"
                value={draft.arrival_quantity}
                disabled={disabled}
                onChange={(e) => update('arrival_quantity', e.target.value)}
              />
            </Field>
            <div className="os-field-tools">
              <Button
                className="mini"
                disabled={disabled || !(remainingToFill > 0)}
                onClick={() => update('arrival_quantity', String(remainingToFill))}
              >
                填待回剩余数{remainingToFill > 0 ? '（' + remainingToFill + ' 件）' : ''}
              </Button>
            </div>
          </div>
          {datetime(
            'arrival_at',
            '到货时间',
            arriving,
            '不能早于实际发出，也不能晚于当前时间。',
            fillNow('arrival_at'),
          )}
          <Field
            label="同步生成完工报工"
            path="sync_production_report"
            error={error}
            hint="勾选后，确认时按这批到货件数为每道外协工序各记一条完工报工。"
          >
            <input
              type="checkbox"
              aria-label="同步生成完工报工"
              checked={draft.sync}
              disabled={disabled || !arriving}
              onChange={(e) => update('sync', e.target.checked)}
            />
          </Field>
          {draft.sync && syncRefused(error) && (
            <div className="os-note warning wide" role="status">
              完工报工这次记不了，可以取消勾选，只登记物流。
              <Button icon="truck" disabled={disabled} onClick={() => update('sync', false)}>
                取消同步报工，只登记物流
              </Button>
            </div>
          )}
        </>
      )}
      {item && (
        <Field label="更正已登记的回厂件数" hint="到货件数登记错了才勾选；更正件数不改已有报工。">
          <input
            type="checkbox"
            aria-label="更正已登记的回厂件数"
            checked={draft.correctCount}
            disabled={disabled}
            onChange={(e) => update('correctCount', e.target.checked)}
          />
        </Field>
      )}
      {draft.correctCount && (
        <>
          <Field label="回厂件数" path="returned_quantity" error={error} required>
            <input
              type="text"
              inputMode="numeric"
              aria-label="回厂件数"
              value={draft.returned_quantity}
              disabled={disabled}
              onChange={(e) => update('returned_quantity', e.target.value)}
            />
          </Field>
          {C.whole(draft.returned_quantity) !== 0 &&
            datetime(
              'last_arrival_at',
              '最近到货时间',
              true,
              '不能早于实际发出，也不能晚于当前时间。',
              fillNow('last_arrival_at'),
            )}
        </>
      )}
      <Field label="经办人" path="declared_operator" error={error} required hint={operatorHint || undefined}>
        <input
          type="text"
          aria-label="外协经办人"
          value={draft.declared_operator}
          disabled={disabled}
          onChange={(e) => update('declared_operator', e.target.value)}
        />
      </Field>
      <Field
        label="本次核实 / 更正原因"
        path="reason"
        error={error}
        required={C.corrected(draft, item)}
        full
        hint="改了已登记的内容时必填；只登记发出或到货可以不填。"
      >
        <textarea
          aria-label="外协核实原因"
          value={draft.reason}
          disabled={disabled}
          onChange={(e) => update('reason', e.target.value)}
        />
      </Field>
    </div>
  );
}

function Confirmed({ saved }) {
  const d = saved.receipt.data;
  return (
    <>
      <Target target={d.target} />
      <Facts facts={d} total={d.target_quantity} />
      <div className="os-note success" role="status">
        {WorkbenchTerms.outcomes.done('外协登记')}
        {d.production_reports.length > 0 && '已同步记 ' + d.production_reports.length + ' 条完工报工。'}
      </div>
      <dl className="os-facts">
        <div>
          <dt>经办人</dt>
          <dd>{d.declared_operator}</dd>
        </div>
        <div>
          <dt>核实原因</dt>
          <dd>{d.reason}</dd>
        </div>
        <div>
          <dt>记录人</dt>
          <dd>{d.local_operator}</dd>
        </div>
        <div>
          <dt>确认时间</dt>
          <dd>{when(d.confirmed_at)}</dd>
        </div>
      </dl>
    </>
  );
}

// 新增登记的草稿；已有登记以最新记录为初值，回厂件数更正框以当前件数为初值。经办人是开窗时读一次的本机记忆；不自动预填发出/到货时间。
function draftFor(item, operator) {
  return {
    kind: 'single',
    sent: item ? item.sent : '',
    planned: item ? item.planned : '',
    confirmedState: item ? item.confirmedState : 'in_transit',
    arrival_quantity: '',
    arrival_at: '',
    sync: true,
    correctCount: false,
    returned_quantity: item ? String(item.returned_quantity) : '',
    last_arrival_at: (item && item.last_arrival_at) || '',
    declared_operator: operator,
    reason: '',
  };
}

// memory 是宿主的经办人记忆（开窗读一次初值，服务端确收后由宿主写一次）；settlement 是确收后宿主按这次回执重读列表的写后读结算，
// 读回成功由宿主关窗；读回进行中锁住全部关闭入口，读回失败时窗口保持，SavedResult 给「刷新保存结果」（只重读，不重新提交），
// 用户这时关窗由宿主经 settlement.dismiss 补交这次登记。
function Editor({ item, initialTarget = null, command, memory, settlement, onClose, onOpen }) {
  const [draft, setDraft] = React.useState(() => draftFor(item, memory.open()));
  const operatorHint = WorkbenchHandlerMemory.useHint(draft.declared_operator);
  const [selectedRows, setSelectedRows] = React.useState(() => new Map());
  const [initialSelectedRefs, setInitialSelectedRefs] = React.useState(() => []);
  const selectionTouchedRef = React.useRef(false);
  const [initialNote, setInitialNote] = React.useState(null);
  const [pickerState, setPickerState] = React.useState({ loading: false, error: null });
  const formRef = React.useRef(null),
    errorRef = React.useRef(null),
    initialDraft = React.useRef(draft),
    guardId = 'outsourcing-' + React.useId();
  // 预检绑定本窗的填写与所选成员：改填写、返回修改即撤下。能否确认只由预检会话回答：确认被拒按票撤下，保留草稿和勾选供重新预检。
  const previewSession = usePublishedPreview({
    intent: command,
    guardOwner: guardId,
    getSubject: () => item,
    tokenOf: previewToken,
  });
  const preview = previewSession.value,
    error = previewSession.error,
    reading = previewSession.loading,
    clearPreviewError = previewSession.clearError;
  const selected = React.useMemo(() => Array.from(selectedRows.values()), [selectedRows]);
  const onPickerState = React.useCallback((next) => {
    setPickerState((prev) => (prev.loading === next.loading && prev.error === next.error ? prev : next));
  }, []);
  const syncRows = React.useCallback((rows, checkedOperations, pendingInitial) => {
    if (pendingInitial && checkedOperations) {
      const entry = checkedOperations.find((e) => e.operation_ref === pendingInitial.operation_ref);
      if (entry) {
        if (entry.status === 'eligible' && entry.item) {
          setInitialNote(null);
          if (!selectionTouchedRef.current) {
            setSelectedRows(new Map([[entry.operation_ref, entry.item]]));
            setInitialSelectedRefs([entry.operation_ref]);
            return;
          }
        } else if (entry.status === 'registered' && entry.outsourcing_ref) {
          setInitialNote({
            message: '来源外协工序已有登记记录，可直接打开核对。',
            outsourcingRef: entry.outsourcing_ref,
          });
        } else {
          const reasonText =
            entry.status === 'ineligible' && entry.item && entry.item.issues && entry.item.issues[0]
              ? entry.item.issues[0].message
              : entry.status === 'not_external'
                ? '来源工序已改为自制，不再需要外协登记。'
                : '来源工序已不存在，请刷新后核对。';
          setInitialNote({ message: reasonText, outsourcingRef: null });
        }
      }
    }
    setSelectedRows((prev) => {
      if (!prev.size) return prev;
      let changed = false;
      const next = new Map(prev);
      rows.forEach((row) => {
        if (next.has(row.operation_ref)) {
          next.set(row.operation_ref, row);
          changed = true;
        }
      });
      if (checkedOperations) {
        checkedOperations.forEach((entry) => {
          if (!next.has(entry.operation_ref)) return;
          if (entry.status === 'eligible' || entry.status === 'registered' || entry.status === 'ineligible') {
            next.set(entry.operation_ref, entry.item);
          } else {
            next.set(entry.operation_ref, {
              ...next.get(entry.operation_ref),
              can_register: false,
              outsourcing_ref: entry.outsourcing_ref,
              unavailable_reason: entry.status === 'not_external' ? '已改为自制' : '工序已不存在',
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
    selectionTouchedRef.current = true;
    setSelectedRows((prev) => {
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
    command.clearRejection({ includeStale: true });
  }
  const clearSelected = React.useCallback(() => {
    selectionTouchedRef.current = true;
    setSelectedRows(new Map());
    clearPreviewError();
  }, [clearPreviewError]);
  const saved = command.phase === 'done' ? { receipt: command.result } : null;
  const locked = reading || command.busy,
    editLocked = locked || !!command.unconfirmed,
    closeLocked = locked || settlement.loading;
  const selectionDirty = !sameRefSet(Array.from(selectedRows.keys()), initialSelectedRefs);
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    // 只守在途、未决的提交与用户改过的成员和填写；预检读取与预检结果本身不算未保存内容。
    dirty:
      !saved &&
      (command.busy || !!command.unconfirmed || selectionDirty || !sameOutsourcingDraft(draft, initialDraft.current)),
    message: command.unconfirmed ? '上次外协登记结果尚未确认，离开前请先核对。' : '外协登记有尚未保存的填写内容。',
  });
  async function close(detail) {
    if (closeLocked) return;
    if (
      !(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) &&
      !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))
    )
      return;
    if (command.unconfirmed) command.abandon();
    onClose();
  }
  async function openExisting(ref) {
    if (locked || !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))) return;
    if (command.unconfirmed) command.abandon();
    onOpen(ref);
  }
  async function backToEdit() {
    if (locked) return;
    if (command.unconfirmed) {
      if (!(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))) return;
      command.abandon();
    }
    previewSession.clear();
  }
  React.useEffect(() => {
    if (error && !focusFirstInvalid(formRef.current) && errorRef.current) errorRef.current.focus();
  }, [error]);
  function update(k, v) {
    setDraft((d) => ({ ...d, [k]: v }));
    previewSession.clear();
    command.clearRejection({ includeStale: true });
  }
  const pickerUnavailable = !item && !preview && (pickerState.loading || Boolean(pickerState.error));
  // 未决的上次登记由预检会话先确认离开、发布成功才放弃原键；发布成功即结束上一笔拒绝的反馈。
  async function review() {
    if (locked || saved || pickerUnavailable) return;
    await previewSession.run((signal) => C.preview(C.input(draft, selected, item), signal));
  }
  function confirmSave() {
    if (command.unconfirmed) return command.replay();
    const d = preview.data;
    return command.submit(
      'outsourcing',
      d.outsourcing_ref ? 'update' : 'create',
      d.outsourcing_ref || null,
      d.write_context,
      d.input,
    );
  }
  const footer = saved ? (
    <Button disabled={closeLocked} onClick={close}>
      关闭
    </Button>
  ) : (
    <>
      <Button disabled={locked} onClick={close}>
        取消
      </Button>
      {preview ? (
        <>
          <Button icon="square-pen" disabled={locked} onClick={backToEdit}>
            返回修改
          </Button>
          <Button className="btn primary" icon="check" busy={locked} onClick={confirmSave}>
            确认保存外协登记
          </Button>
        </>
      ) : (
        <Button
          className="btn primary"
          icon="search"
          busy={locked}
          disabled={pickerUnavailable}
          reason={
            pickerUnavailable
              ? pickerState.loading
                ? '正在刷新可登记工序，请稍候再预检。'
                : '可登记工序列表读取失败，请先刷新列表后再预检。'
              : ''
          }
          onClick={review}
        >
          预检核对
        </Button>
      )}
    </>
  );
  return (
    <Modal
      title={saved ? '外协登记结果' : item ? '登记到货 / 更正' : '新增外协登记'}
      icon="truck"
      onClose={close}
      guardOwner={guardOwner}
      locked={closeLocked}
      footer={footer}
    >
      <div className="os-dialog-body" ref={formRef}>
        <div tabIndex={-1} ref={errorRef}>
          <ErrorBox error={error || command.error} excludePaths={saved || preview ? [] : formPaths} />
        </div>
        {initialNote && !saved && !preview && (
          <div className="os-note warning" role="status">
            {initialNote.message}
            {initialNote.outsourcingRef && (
              <Button
                className="mini"
                icon="arrow-right"
                disabled={locked}
                onClick={() => openExisting(initialNote.outsourcingRef)}
              >
                打开已有登记
              </Button>
            )}
          </div>
        )}
        {command.unconfirmed && !command.busy && (
          <Button icon="refresh-cw" className="btn primary" disabled={locked} onClick={command.replay}>
            重试核对上次结果
          </Button>
        )}
        {saved ? (
          <>
            <Confirmed saved={saved} />
            <SavedResult settlement={settlement} subject="外协登记列表" />
          </>
        ) : preview ? (
          <>
            <Target target={preview.data.target} />
            <Facts facts={preview.data.after} before={preview.data.before} total={preview.data.target_quantity} />
            <dl className="os-facts">
              <div>
                <dt>经办人</dt>
                <dd>{preview.data.input.declared_operator}</dd>
              </div>
              <div>
                <dt>核实原因</dt>
                <dd>{preview.data.reason}</dd>
              </div>
            </dl>
            <ReportsNote rows={preview.data.production_reports} input={preview.data.input} />
            <div className="os-muted">核对时点 {when(preview.meta.as_of)}</div>
          </>
        ) : (
          <>
            {item ? (
              <Target target={item.target} />
            ) : (
              <TargetPicker
                mode={draft.kind}
                selectedRows={selectedRows}
                selected={selected}
                initialTarget={initialTarget}
                onToggle={toggleSelected}
                onClear={clearSelected}
                onSyncRows={syncRows}
                onPickerState={onPickerState}
                onMode={(v) => update('kind', v)}
                disabled={editLocked}
                onOpen={openExisting}
              />
            )}
            {/* 预检错误与提交被拒的错误（同一套字段路径）都标在表单上。 */}
            <FormFields
              draft={draft}
              item={item}
              selected={selected}
              update={update}
              disabled={editLocked}
              error={error || command.error}
              operatorHint={operatorHint}
            />
          </>
        )}
      </div>
    </Modal>
  );
}

const OutsourcingControls = { value, when, pieces, useSearchDraft, Pager, Target, Facts, Editor };

export { OutsourcingControls, value, when, pieces, useSearchDraft, Pager, Target, Facts, Editor };
export default OutsourcingControls;
