import P from './ProcessContract.js';
import {
  Button,
  Search as ControlSearch,
  ErrorBox,
  FieldCell,
  Issues,
  Modal,
  useFormErrorReveal,
  useRevealSignal,
} from './ResourceControls.jsx';
import { Feedback as CommandFeedback } from './ResourceForms.jsx';
import { Pager as ResourceTablePager } from './ResourceTables.jsx';
import C from './resource-contract.js';
import { failure, ref48 } from './shared/contract/kit.js';
import React from './shared/runtime/react.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';

const active = (entity) => entity.operations.filter((row) => row.status === 'active');
function groupMembers(entity, groupRef) {
  return active(entity)
    .filter((row) => row.source === 'external' && row.external_group_ref === groupRef)
    .map((row) => row.ref);
}
function advancedDetail(previous, next) {
  const prevTok = previous.data.write_context ? previous.data.write_context.write_token : null;
  const nextTok = next.data.write_context ? next.data.write_context.write_token : null;
  return previous.meta.snapshot_ref !== next.meta.snapshot_ref || prevTok !== nextTok;
}
const value = (item) => (item === null || item === undefined ? '未填写' : String(item));
function confirmationTime(text) {
  if (!text) return '未填写';
  return WorkbenchFormat.instant(text, { seconds: true });
}
function Confirmation({ record }) {
  return (
    <span className="process-confirmation">
      {record.state === 'confirmed' ? (
        <>
          已齐 · 齐全时间{' '}
          <time dateTime={record.confirmed_at} title={record.confirmed_at}>
            {confirmationTime(record.confirmed_at)}
          </time>
        </>
      ) : (
        '待补'
      )}
    </span>
  );
}
// 一道工序待选原因的醒目标识；文案与色调只取 ProcessContract。sourceFirst 只由归属页传，见 P.pendingText。
function Pending({ pending, sourceFirst = false }) {
  return (
    <span className={'pill ' + P.pendingTone(pending.code)} data-process-pending={pending.code}>
      <span className="dot" />
      {P.pendingText(pending, sourceFirst)}
    </span>
  );
}
// 已停用的历史工序只留序号、名称、原值和“已停用工序”：不做当前诊断（缺项、待选、补选提示、确认章），也没有编辑控件。
// 工艺详情各只读页与归属页按工序、工种、归属、供应商、状态五列排；hours 为真时在供应商后多排换型、单件、外协周期三列原值。
const original = (item) => (item === null ? '—' : String(item));
function HistoryRow({ row, hours }) {
  return (
    <tr data-process-location={row.ref}>
      <td>
        <b>{row.sequence}</b> {row.label}
      </td>
      <td>{original(row.op_type_label)}</td>
      <td>{row.source === null ? '—' : P.sourceLabel(row.source)}</td>
      <td>{row.source === 'internal' ? '不适用' : original(row.supplier_label)}</td>
      {hours && (
        <>
          <td>{row.source === 'internal' ? original(row.setup_hours) : '不适用'}</td>
          <td>{row.source === 'internal' ? original(row.unit_hours) : '不适用'}</td>
          <td>{row.source === 'external' ? original(row.external_days) : '不适用'}</td>
        </>
      )}
      <td>已停用工序</td>
    </tr>
  );
}
function location(stage, operationRef, groupRef) {
  if (
    (stage != null && !['route', 'source', 'hours'].includes(stage)) ||
    (operationRef != null && !ref48(operationRef)) ||
    (groupRef != null && !ref48(groupRef))
  )
    throw failure('所选阶段或工序已失效，请重新选择。');
  return { stage: stage || null, operationRef: operationRef || null, groupRef: groupRef || null };
}
function locate(entity, target) {
  const operation = target.operationRef && entity.operations.find((row) => row.ref === target.operationRef);
  const group = target.groupRef && entity.external_groups.find((row) => row.ref === target.groupRef);
  if (target.operationRef && (!operation || operation.status !== 'active'))
    throw failure('目标工序已删除、停用或不属于此零件。');
  if (target.groupRef && !group) throw failure('目标外协组已删除或不属于此零件。');
  if (operation && group && operation.external_group_ref !== group.ref)
    throw failure('要定位的工序不属于指定外协组，不能混用两种定位。');
  return target;
}
function useFocus(root, ref, page) {
  React.useEffect(() => {
    if (!ref || !root.current) return undefined;
    const frame = requestAnimationFrame(() => {
      const row =
        root.current &&
        Array.from(root.current.querySelectorAll('[data-process-location]')).find(
          (node) => node.dataset.processLocation === ref,
        );
      if (row) {
        row.focus({ preventScroll: true });
        row.scrollIntoView({ block: 'center', inline: 'nearest' });
      }
    });
    return () => cancelAnimationFrame(frame);
  }, [root, ref, page]);
}
function usePage(rows, focusRef = null) {
  const [query, setQuery] = React.useState(''),
    [number, setNumber] = React.useState(1),
    [size, setSize] = React.useState(50);
  React.useEffect(() => {
    if (!focusRef) return;
    const index = rows.findIndex((row) => row.ref === focusRef);
    if (index >= 0) {
      setQuery('');
      setNumber(Math.floor(index / size) + 1);
    }
  }, [rows, focusRef, size]);
  const filtered = React.useMemo(() => {
    const needle = query.toLowerCase();
    return !needle
      ? rows
      : rows.filter((row) =>
          [row.sequence, row.label, row.op_type_label].some((item) =>
            String(item ?? '')
              .toLowerCase()
              .includes(needle),
          ),
        );
  }, [rows, query]);
  const pages = Math.max(1, Math.ceil(filtered.length / size)),
    page = Math.min(number, pages);
  return {
    query,
    setQuery: (text) => {
      setQuery(text);
      setNumber(1);
    },
    setNumber,
    setSize: (next) => {
      setSize(next);
      setNumber(1);
    },
    rows: filtered.slice((page - 1) * size, page * size),
    page: { number: page, size, total: filtered.length, pages, sort: [] },
  };
}
function Pager({ paging, disabled }) {
  return paging.page.total > 50 || paging.page.pages > 1 ? (
    <ResourceTablePager page={paging.page} disabled={disabled} onPage={paging.setNumber} onSize={paging.setSize} />
  ) : null;
}
function Search({ paging, disabled }) {
  return (
    <ControlSearch
      aria-label="搜索工序、工种"
      placeholder="搜索工序、工种…"
      value={paging.query}
      disabled={disabled}
      onChange={(event) => paging.setQuery(event.target.value)}
    />
  );
}
// error 只在工时页传入：已有合并组的统一周期报 groups.<外协组编号>.total_days，标在这一组的输入框上。
function Groups({ rows, focusRef = null, ...props }) {
  const paging = usePage(rows, focusRef);
  return <GroupTable {...props} rows={rows} focusRef={focusRef} paging={paging} />;
}
function GroupTable({
  rows,
  paging,
  affected = [],
  discarded = [],
  onDiscard,
  totals,
  onTotal,
  disabled,
  title = '外协组原记录',
  empty = '尚无外协组记录。',
  focusRef = null,
  error = null,
  active = true,
}) {
  const selected = new Set(discarded),
    changed = new Set(affected);
  const root = React.useRef(null),
    locate = useRevealSignal();
  const groupTarget = onTotal && error ? errorPage(error, rows, paging.page.size, ['total_days'], 'groups') : null;
  useFocus(root, focusRef, paging.page.number);
  useFormErrorReveal({ error: locate.signal, scopeRef: root, active });
  return (
    <section ref={root}>
      <h3>{title}</h3>
      {!rows.length ? (
        <p className="muted">{empty}</p>
      ) : (
        <>
          <div className="wb-table-frame wb-table-shell" data-sticky-head>
            <table
              className={'tbl wb-table' + (onTotal || onDiscard ? ' wb-table--editable' : '')}
              aria-label={title}
              style={{ minWidth: 850, tableLayout: 'fixed' }}
            >
              <caption className="wb-visually-hidden">{title}</caption>
              <thead>
                <tr>
                  <th scope="col">工序范围</th>
                  <th scope="col">周期算法</th>
                  <th scope="col">总周期（天）</th>
                  <th scope="col">供应商</th>
                  <th scope="col">备注 / 问题</th>
                  {onDiscard && <th scope="col">解除原组</th>}
                </tr>
              </thead>
              <tbody>
                {paging.rows.map((row) => (
                  <tr
                    key={row.ref}
                    data-selected={!!onDiscard && changed.has(row.ref) && selected.has(row.ref)}
                    data-process-location={row.ref}
                    tabIndex={row.ref === focusRef ? -1 : undefined}
                    aria-current={row.ref === focusRef ? 'true' : undefined}
                  >
                    <td>
                      {row.start_sequence} 至 {row.end_sequence}
                      {row.ref === focusRef && <WorkbenchReference value={row.ref} />}
                    </td>
                    <td>{WorkbenchTerms.merge_modes[row.merge_mode]}</td>
                    <td>
                      {onTotal && row.merge_mode === 'merged' && C.own(totals, row.ref) ? (
                        <FieldCell path={'groups.' + row.ref + '.total_days'} error={error}>
                          <input
                            className="wt-in"
                            type="number"
                            step="any"
                            min="0"
                            aria-label={'外协组 ' + row.start_sequence + ' 至 ' + row.end_sequence + ' 总周期'}
                            value={totals[row.ref]}
                            disabled={disabled}
                            onChange={(event) => onTotal(row.ref, event.target.value)}
                            style={{ width: '100%' }}
                          />
                        </FieldCell>
                      ) : (
                        P.valueText(row.total_days)
                      )}
                    </td>
                    <td>{value(row.supplier_label)}</td>
                    <td style={{ whiteSpace: 'pre-wrap' }}>
                      {value(row.remark)}
                      <Issues issues={row.issues} />
                    </td>
                    {onDiscard && (
                      <td>
                        {changed.has(row.ref) ? (
                          <label>
                            <input
                              type="checkbox"
                              aria-label={'解除外协组 ' + row.start_sequence + ' 至 ' + row.end_sequence}
                              checked={selected.has(row.ref)}
                              disabled={disabled}
                              onChange={(event) =>
                                onDiscard(
                                  event.target.checked
                                    ? discarded.concat(row.ref)
                                    : discarded.filter((ref) => ref !== row.ref),
                                )
                              }
                            />
                            明确解除
                          </label>
                        ) : (
                          '保持原组'
                        )}
                      </td>
                    )}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <Pager paging={paging} disabled={disabled} />
          {groupTarget && <LocateError paging={paging} target={groupTarget} locate={locate} disabled={disabled} />}
        </>
      )}
    </section>
  );
}
function changes(before, after) {
  const result = [],
    old = new Map(before.operations.map((row) => [row.ref, row]));
  const oldGroups = new Map(before.external_groups.map((row) => [row.ref, row])),
    newGroups = new Map(after.external_groups.map((row) => [row.ref, row]));
  const range = (group) => (group ? value(group.start_sequence) + ' 至 ' + value(group.end_sequence) : '范围未填写');
  const stage = (item) => P.stageLabel(item);
  const cycleMode = (item) => WorkbenchTerms.merge_modes[item];
  function field(label, previous, current, format = value) {
    if (previous !== current) result.push({ label, previous: format(previous), current: format(current) });
  }
  function relation(label, previousRef, currentRef, previousLabel, currentLabel) {
    if (previousRef === currentRef && previousLabel === currentLabel) return;
    const previous = previousRef ? previousLabel || '名称未填写' : '未选';
    let current = currentRef ? currentLabel || '名称未填写' : '未选';
    if (previousRef && currentRef && previousRef !== currentRef && previous === current)
      current += '（关联记录已更换）';
    result.push({ label, previous, current });
  }
  function confirmation(label, previous, current, key) {
    field(label + '状态', previous.state, current.state, (item) => P.workflowStateLabel(key, item));
    field(label + '齐全时间', previous.confirmed_at, current.confirmed_at, confirmationTime);
  }
  after.operations.forEach((row) => {
    const previous = old.get(row.ref);
    old.delete(row.ref);
    if (!previous) result.push({ label: '工序 ' + row.sequence, previous: '不存在', current: '新增记录' });
    else {
      const prefix = '工序 ' + row.sequence + ' · ';
      [
        ['sequence', '序号'],
        ['label', '工序名称'],
        ['setup_hours', '换型工时（小时）'],
        ['unit_hours', '单件工时（小时）'],
        ['external_days', '外协周期（天）'],
      ].forEach(([key, label]) => field(prefix + label, previous[key], row[key]));
      field(prefix + '归属', previous.source, row.source, P.sourceLabel);
      field(prefix + '状态', previous.status, row.status, (item) => (item === 'active' ? '有效' : '已停用'));
      relation(prefix + '工种', previous.op_type_ref, row.op_type_ref, previous.op_type_label, row.op_type_label);
      relation(prefix + '供应商', previous.supplier_ref, row.supplier_ref, previous.supplier_label, row.supplier_label);
      relation(
        prefix + '外协组',
        previous.external_group_ref,
        row.external_group_ref,
        range(oldGroups.get(previous.external_group_ref)),
        range(newGroups.get(row.external_group_ref)),
      );
      confirmation(prefix + '归属', previous.confirmation.source, row.confirmation.source, 'source');
      confirmation(prefix + '工时', previous.confirmation.hours, row.confirmation.hours, 'hours');
    }
  });
  old.forEach((row) => result.push({ label: '工序 ' + row.sequence, previous: row.label, current: '已移除' }));
  new Set([...oldGroups.keys(), ...newGroups.keys()]).forEach((ref) => {
    const previous = oldGroups.get(ref),
      current = newGroups.get(ref),
      prefix = '外协组 ' + range(current || previous) + ' · ';
    if (!previous || !current)
      result.push({
        label: prefix + '记录',
        previous: previous ? '原有外协组' : '无原记录',
        current: current ? '新增外协组' : '已移除',
      });
    [
      ['工序范围', range],
      ['周期算法', (row) => cycleMode(row.merge_mode)],
      ['总周期（天）', (row) => value(row.total_days)],
      ['备注', (row) => value(row.remark)],
    ].forEach(([label, format]) => {
      field(prefix + label, previous ? format(previous) : '无原记录', current ? format(current) : '已移除');
    });
    relation(
      prefix + '供应商',
      previous && previous.supplier_ref,
      current && current.supplier_ref,
      previous && previous.supplier_label,
      current && current.supplier_label,
    );
  });
  field('当前阶段', before.workflow.stage, after.workflow.stage, stage);
  ['route', 'source', 'hours'].forEach((key) =>
    confirmation(stage(key), before.workflow[key], after.workflow[key], key),
  );
  return result;
}
function Review({ before, after, onAccept, disabled }) {
  const rows = React.useMemo(() => changes(before, after), [before, after]),
    paging = usePage(rows);
  return (
    <section className="match-note is-block" role="status">
      <p>
        最新资料已读取，草稿没有被替换。差异 {rows.length} 项，请核对下表和当前草稿。点「{WorkbenchTerms.accept_latest}
        」后：已改过且仍适用的项保留，其余按最新值；有变化的工序请核对并补齐，已移除的工序不再提交。
      </p>
      {!!rows.length && (
        <>
          <div className="card-scroll">
            <table className="tbl wb-table" aria-label="最新资料差异" style={{ tableLayout: 'fixed', width: '100%' }}>
              <caption className="wb-visually-hidden">{'最新资料差异'}</caption>
              <thead>
                <tr>
                  <th scope="col">项目</th>
                  <th scope="col">编辑前资料</th>
                  <th scope="col">最新资料</th>
                </tr>
              </thead>
              <tbody>
                {paging.rows.map((row, index) => (
                  <tr key={index}>
                    <td>{row.label}</td>
                    <td style={{ overflowWrap: 'anywhere' }}>{row.previous}</td>
                    <td style={{ overflowWrap: 'anywhere' }}>{row.current}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <Pager paging={paging} disabled={disabled} />
        </>
      )}
      <Button icon="check" disabled={disabled} onClick={onAccept}>
        {WorkbenchTerms.accept_latest}
      </Button>
    </section>
  );
}
// 阶段草稿：base 是草稿依据的那次详情读取（开窗时取宿主现值），basis 是 ProcessDetail 持有的这道零件的权威详情读取。
// 每份新读取（宿主发布的 current，或本页主动刷新读到的）只在它到达时决定一次（arrive）：草稿未改、本页消费的票也没被判过期，
// 就自动接纳——依据换成它、按它 build 一次草稿；否则记成待核对（checked），这时才 reconcile 并挂差异表，等用户采用。
// 决定与这次读取绑定：之后用户把草稿改回原值，核对照旧保留，直到采用或下一份新读取到达。
// 归属、工时、外协段三页都在这里决定，页面隐藏时也一样。token(read) 取本页提交所消费的那张票（预检消费读快照票，工时直写消费详情写票）。
function useDraft({
  basis,
  command,
  token,
  stage,
  build,
  reconcile,
  onDirty,
  sameDraft,
  reloadingPart,
  subjectRetired,
}) {
  const current = basis.current;
  const [record, setRecord] = React.useState(() => ({ base: current, baseline: build(current.data), checked: null }));
  const { base, baseline } = record;
  const [draft, setDraft] = React.useState(baseline);
  const [error, setError] = React.useState(null);
  const retired = Boolean(subjectRetired);
  const dirty = React.useMemo(() => !sameDraft(draft, baseline), [draft, baseline, sameDraft]);
  const stale = !command.ledger.usable(base, token(base));
  const review = current !== base && current === record.checked ? current : null;
  const reviewStale = Boolean(review && !command.ledger.usable(review, token(review)));
  const action = stage + '_confirm';
  const stageCommand = command.action === action ? command : null;
  // 可改正的字段错误随草稿保留。未决和过期拒绝由命令继续负责。
  React.useLayoutEffect(() => {
    if (C.fieldErrors(stageCommand?.error).length && stageCommand.clearRejection()) setError(stageCommand.error);
  }, [stageCommand?.error]);
  function submit(context, input) {
    setError(null);
    return command.submit('process', action, base.data.ref, context, input);
  }
  const needsRefresh =
    !retired && (Boolean(reloadingPart) || basis.loadFailed || (review ? reviewStale : stale || stageCommand?.stale));
  const preview = React.useMemo(
    () => (review ? reconcile(draft, base.data, review.data, baseline) : null),
    [review, draft, base.data, baseline, reconcile],
  );
  React.useEffect(() => {
    onDirty(stage, !retired && dirty);
  }, [dirty, stage, retired, onDirty]);
  // 返回真表示直接接纳了这份读取。
  function arrive(read) {
    if (dirty || stale) {
      setRecord((prev) => ({ ...prev, checked: read }));
      return false;
    }
    const nextBaseline = build(read.data);
    setRecord({ base: read, baseline: nextBaseline, checked: null });
    setDraft(nextBaseline);
    setError(null);
    return true;
  }
  React.useLayoutEffect(() => {
    if (current !== base && current !== record.checked) arrive(current);
  }, [current]);
  function edit(next) {
    setDraft(next);
    setError(null);
    stageCommand?.clearRejection();
  }
  function commitReload(fresh) {
    setError(null);
    if (arrive(fresh) && advancedDetail(base, fresh)) stageCommand?.clearRejection({ includeStale: true });
  }
  function accept() {
    if (advancedDetail(base, review) || stale) stageCommand?.clearRejection({ includeStale: true });
    setDraft(preview.draft);
    setRecord({ base: review, baseline: preview.baseline, checked: null });
    setError(preview.notice ? failure(preview.notice) : null);
  }
  return {
    base,
    draft,
    edit,
    dirty,
    review,
    preview,
    error,
    stageCommand,
    submit,
    shownError: error || stageCommand?.error,
    setError,
    loadFailed: basis.loadFailed,
    busy: reloadingPart,
    stale,
    needsRefresh,
    retired,
    commitReload,
    accept,
  };
}
// 共用提交锁和未决意图。预检只能撤票或清除本阶段的拒绝。
function useStagePreview(command, stageCommand, guardOwner, subject) {
  return usePublishedPreview({
    intent: {
      isUnconfirmed: command.isUnconfirmed,
      frozen: command.frozen,
      abandon: command.abandon,
      runRefresh: command.runRefresh,
      rejection: stageCommand ? stageCommand.rejection : null,
      clearRejection: (options) => stageCommand?.clearRejection(options),
    },
    guardOwner,
    getSubject: () => subject,
    tokenOf: (value) => value.response.data.write_context.write_token,
  });
}
const snapshotOf = (read) => read.meta.snapshot_ref;
// 出错记录所在的页与首个字段：字段路径 <prefix>.<记录编号>.<项> 只认本作用域负责的项（keys），按记录在未筛选真实分页列表里的位置
// 和当前每页条数换算，返回 { page, field }（field 保留原始 { path, message }）。归属、工时页共用同一份命令，别页的被拒不会在这里定位。
function errorPage(error, rows, size, keys, prefix = 'operations') {
  const byPath = new Map();
  for (const field of C.fieldErrors(error)) {
    if (!byPath.has(field.path)) byPath.set(field.path, field);
  }
  if (!byPath.size) return null;
  for (let index = 0; index < rows.length; index += 1) {
    const row = rows[index];
    for (const key of keys) {
      const field = byPath.get(prefix + '.' + row.ref + '.' + key);
      if (field) return { page: Math.floor(index / size) + 1, field };
    }
  }
  return null;
}
function LocateError({ paging, target, locate, disabled }) {
  return (
    <Button
      icon="arrow-right"
      disabled={disabled}
      onClick={() => {
        paging.setQuery('');
        paging.setNumber(target.page);
        locate.trigger({ fields: [target.field] });
      }}
    >
      定位到第 {target.page} 页
    </Button>
  );
}
// 同一阶段的本地校验、提交反馈与定位共用一份当前页字段路径。筛选或翻页后未显示的字段仍在总错误框里。
function Feedback({ model, disabled, paging, target, locate, scopeRef, active, paths }) {
  const feedbackRef = React.useRef(null);
  const command = model.stageCommand;
  useFormErrorReveal({ error: [command?.error, model.error, locate.signal], scopeRef, feedbackRef, active });
  return (
    <>
      <div ref={feedbackRef}>
        <ErrorBox error={model.error} excludePaths={paths} />
        {command && command.phase !== 'done' && (
          <CommandFeedback command={command} excludePaths={model.error ? [] : paths} />
        )}
      </div>
      {target && <LocateError paging={paging} target={target} locate={locate} disabled={disabled} />}
      {(model.needsRefresh || model.busy) && !model.retired && (
        <Button icon="refresh-cw" busy={model.busy} disabled={disabled} onClick={model.reload}>
          {WorkbenchTerms.refresh_latest}
        </Button>
      )}
      {model.review && !model.retired && (
        <Review
          before={model.base.data}
          after={model.review.data}
          disabled={disabled || model.busy || model.loadFailed}
          onAccept={model.accept}
        />
      )}
    </>
  );
}
function DiscardDialog({ title, confirmLabel, onCancel, onDiscard, children }) {
  return (
    <Modal
      title={title}
      icon="square-pen"
      onClose={onCancel}
      footer={
        <>
          <Button onClick={onCancel}>继续编辑</Button>
          <Button className="btn danger" onClick={onDiscard}>
            {confirmLabel}
          </Button>
        </>
      }
    >
      <div className="modal-b">{children}</div>
    </Modal>
  );
}
function reason(model, stage) {
  if (model.retired) return '当前零件已删除或不存在，请关闭弹窗。';
  const entity = model.base.data;
  return model.busy
    ? '正在读取最新资料。'
    : model.loadFailed
      ? '最新资料尚未刷新成功，请再次刷新或取消关闭。'
      : model.review
        ? '请先核对最新资料。'
        : model.stale
          ? '当前零件资料已变化，请先点「刷新最新资料」，核对后点「已核对，继续编辑」再保存。'
          : entity.workflow[stage === 'source' ? 'route' : 'source'].state !== 'confirmed'
            ? stage === 'source'
              ? '请先保存路线。'
              : '请先补齐归属。'
            : entity.workflow.route.state !== 'confirmed'
              ? '请先保存路线。'
              : '';
}
const ProcessStageEditor = {
  active,
  groupMembers,
  advancedDetail,
  value,
  Confirmation,
  Pending,
  HistoryRow,
  usePage,
  Pager,
  Search,
  Groups,
  GroupTable,
  Review,
  useDraft,
  useStagePreview,
  snapshotOf,
  errorPage,
  Feedback,
  DiscardDialog,
  reason,
  location,
  locate,
  useFocus,
};

export {
  ProcessStageEditor,
  active,
  groupMembers,
  advancedDetail,
  value,
  Confirmation,
  Pending,
  HistoryRow,
  usePage,
  Pager,
  Search,
  Groups,
  GroupTable,
  Review,
  useDraft,
  useStagePreview,
  snapshotOf,
  errorPage,
  Feedback,
  DiscardDialog,
  reason,
  location,
  locate,
  useFocus,
};
export default ProcessStageEditor;
