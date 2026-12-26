import ArrangementExecutor from './ArrangementExecutor.js';
import PointContract from './PointContract.js';
import ResourceControls from './ResourceControls.jsx';
import RunCandidateModel from './RunCandidateModel.js';
import RunOperationEffort from './RunOperationEffort.jsx';
import React from './shared/runtime/react.js';
import C from './TrialContract.js';
import U from './TrialControls.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';

// 草稿写入依据失效时「保存调整」说明原因并指向本窗的「刷新草稿」；是否失效、报哪一种由编辑会话的 writeLapse 给出（TrialEditSession.useDraftWriteState）。
const writeLapseReasons = {
  revoked: '当前试调草稿或正式计划已更新，请点击「刷新草稿」后再保存调整',
  expired: '当前草稿页面已过期，请点击「刷新草稿」后再保存调整',
};
const hoursBases = { effective_processing_hours: '有效加工工时', calendar_days: '日历天', unknown: '工时依据不明' };
const exactTime = (value) => WorkbenchFormat.dateTime(value, { seconds: true, fractions: true });
function pauseNoticeText(pause) {
  return (
    [
      '当前工序已暂停让机',
      '原因：' + pause.reason,
      '登记时间：' + exactTime(pause.paused_at),
      '剩余可重排 ' + U.number(pause.slot_quantity) + ' 件',
      '最早可开工时间：' + exactTime(pause.pause_release_at),
    ].join(' · ') + '。'
  );
}
function currentTimeLabels(task, prefix = '') {
  const basis = C.hasValidExecutionAnchor(task) && task.execution_anchor.basis;
  if (basis === 'completed_actuals') return [prefix + '实际开工', prefix + '实际完工'];
  if (basis === 'merged_external_actuals') return ['合并外协实际开工', '合并外协实际完工'];
  if (basis === 'wip_continuation') return [prefix + '续排开工', prefix + '预计完工'];
  return [prefix + '预计开工', prefix + '预计完工'];
}
function References({ task, currentRange, originalRange }) {
  const [startLabel, endLabel] = currentTimeLabels(task, '当前');
  return (
    <details className="tt-refs wb-ref">
      <summary>编号与原始依据</summary>
      <dl>
        {[
          ['任务', task.task_ref],
          ['行', task.row_ref],
          ['原任务', task.source_task_ref],
          ['原行', task.source_row_ref],
          ['工序', task.operation_ref],
          ['批次', task.batch_ref],
        ].map(([label, ref]) => (
          <React.Fragment key={label}>
            <dt>{label}</dt>
            <dd>{ref || '无（候选来源没有正式任务编号）'}</dd>
          </React.Fragment>
        ))}
      </dl>
      <div>前序工序编号：{task.predecessor_operation_refs.join('、') || '无'}</div>
      <div>原工时依据：{hoursBases[task.hours.basis]}</div>
      <div>
        {startLabel}：{currentRange ? currentRange.startExact : exactTime(task.start)}
      </div>
      <div>
        {endLabel}：{currentRange ? currentRange.endExact : exactTime(task.end)}
      </div>
      <div>原安排开工：{originalRange ? originalRange.startExact : exactTime(task.original.start)}</div>
      <div>原安排完工：{originalRange ? originalRange.endExact : exactTime(task.original.end)}</div>
    </details>
  );
}
function Execution({ title, value }) {
  // 状态与说明用报工记录和候选页同一套叫法；不把内部取值原样上屏。
  const R = RunCandidateModel;
  const rows = [
    ['target_quantity', U.number(value.target_quantity)],
    ['known_completed_quantity', U.number(value.known_completed_quantity)],
    ['remaining_quantity', U.number(value.remaining_quantity)],
    ['execution_state', R.executionValue(value.execution_state)],
    ['data_quality', R.executionValue(value.data_quality, 'data_quality')],
    ['target_basis', R.executionValue(value.target_basis, 'target_basis')],
  ];
  return (
    <div>
      <h4>{title}</h4>
      <dl className="tt-facts">
        {rows.map(([key, v]) => (
          <React.Fragment key={key}>
            <dt>{R.executionLabels[key]}</dt>
            <dd>{v}</dd>
          </React.Fragment>
        ))}
      </dl>
    </div>
  );
}
function EditBlockReasons({ rows }) {
  if (!rows.length) return null;
  return (
    <div className="tt-edit-reasons" role="status">
      {rows.map((r, i) => (
        <p key={r.code + ':' + i} className="tt-notice">
          {r.message}
        </p>
      ))}
    </div>
  );
}
function formatConflictValue(entry, side, machineByRef, operatorByRef) {
  const val = entry[side];
  if (entry.key === 'resource') {
    const m = val.machine_ref ? machineByRef && machineByRef.get(val.machine_ref) : null;
    const o = val.operator_ref ? operatorByRef && operatorByRef.get(val.operator_ref) : null;
    const mText = val.machine_ref ? (m ? m.business_code + ' · ' + m.label : val.machine_ref) : '不占设备';
    const oText = val.operator_ref ? (o ? o.business_code + ' · ' + o.label : val.operator_ref) : '不占人员';
    return mText + ' / ' + oText;
  }
  return exactTime(val);
}
function Editor({ data, task, commands, editSession, onRecheck }) {
  const session = editSession.session;
  const editing = Boolean(session && session.draftRef === data.draft_ref && session.taskRef === task.task_ref);
  const form = editing ? session.form : null;
  const error = editing ? session.error : null;
  const pendingConflicts = editing ? session.pendingConflicts : [];
  const external = task.source === 'external';
  const editLocked = commands.busy || !!commands.unconfirmed;
  const editable = data.status === 'editing' && task.edit_context.can_change;
  const pauseConstraint = task.edit_context.pause_constraint;
  const fieldDisabled = !editable || editLocked;
  const formRef = React.useRef(null),
    localFeedbackRef = React.useRef(null),
    commandFeedbackRef = React.useRef(null);
  ResourceControls.useFormErrorReveal({
    error,
    scopeRef: formRef,
    feedbackRef: localFeedbackRef,
    active: editing,
  });
  ResourceControls.useFormErrorReveal({
    error: commands.error,
    scopeRef: formRef,
    feedbackRef: commandFeedbackRef,
    active: editing,
  });
  // 有未决调整时由页面的受守卫读取按同一守卫主人确认离开一次。
  async function recheck() {
    if (commands.busy || commands.refreshing) return;
    await onRecheck();
  }
  const needResources = editing && !external;
  const machineByRef = React.useMemo(
    () => (needResources ? new Map(data.resources.machines.map((r) => [r.ref, r])) : null),
    [needResources, data.resources.machines],
  );
  const operatorByRef = React.useMemo(
    () => (needResources ? new Map(data.resources.operators.map((r) => [r.ref, r])) : null),
    [needResources, data.resources.operators],
  );
  const eligibleMachineRefs =
    needResources && editable && task.op_type_ref ? data.resources.machines_by_op_type[task.op_type_ref] : [];
  const eligibleMachines = eligibleMachineRefs.map((ref) => machineByRef.get(ref));
  const opByMachine =
    needResources && editable && task.op_type_ref
      ? data.resources.operators_by_op_type_machine[task.op_type_ref]
      : null;
  const eligibleOperatorRefs =
    needResources && editable && opByMachine && form && form.machine_ref ? opByMachine[form.machine_ref] || [] : [];
  const eligibleOperators = eligibleOperatorRefs.map((ref) => operatorByRef.get(ref));
  const currentMachine = needResources && form && form.machine_ref ? machineByRef.get(form.machine_ref) : null;
  const currentOperator = needResources && form && form.operator_ref ? operatorByRef.get(form.operator_ref) : null;
  const machineIneligible = Boolean(
    needResources && editable && form && form.machine_ref && !eligibleMachineRefs.includes(form.machine_ref),
  );
  const operatorIneligible = Boolean(
    needResources && editable && form && form.operator_ref && !eligibleOperatorRefs.includes(form.operator_ref),
  );
  function onMachineChange(e) {
    const nextMachineRef = e.target.value || null;
    const nextPool = nextMachineRef && opByMachine ? opByMachine[nextMachineRef] || [] : [];
    const nextOperatorRef =
      form.operator_ref && (!nextMachineRef || !nextPool.includes(form.operator_ref)) ? null : form.operator_ref;
    editSession.updateForm({ ...form, machine_ref: nextMachineRef, operator_ref: nextOperatorRef });
  }
  async function submit(e) {
    e.preventDefault();
    if (commands.unconfirmed) return;
    await editSession.submit(task);
  }
  return (
    <>
      <EditBlockReasons rows={task.edit_context.blocked_reasons} />
      {!editing ? (
        <U.Button icon="square-pen" disabled={!editable || commands.blocked} onClick={() => editSession.open(task)}>
          调整此工序
        </U.Button>
      ) : (
        <form ref={formRef} onSubmit={submit} className="tt-editor">
          <h4>调整工序</h4>
          {external ? (
            <p className="tt-muted">
              外协工序（{ArrangementExecutor.supplierText(task.supplier_label)}）不占设备与人员，仅调整开工时间。
            </p>
          ) : (
            <>
              <label data-field-path="machine_ref">
                设备
                <select
                  aria-label="设备"
                  value={form.machine_ref || ''}
                  disabled={fieldDisabled}
                  required
                  onChange={onMachineChange}
                >
                  <option value="">请选择</option>
                  {!editable && form.machine_ref && (
                    <option value={form.machine_ref}>
                      {currentMachine ? currentMachine.business_code + ' · ' + currentMachine.label : '原设备'}
                    </option>
                  )}
                  {machineIneligible && (
                    <option value={form.machine_ref}>
                      {currentMachine
                        ? currentMachine.business_code + ' · ' + currentMachine.label + '（不符合资格）'
                        : '原设备（不符合资格）'}
                    </option>
                  )}
                  {eligibleMachines.map((r) => (
                    <option key={r.ref} value={r.ref}>
                      {r.business_code} · {r.label}
                    </option>
                  ))}
                </select>
              </label>
              {editable && eligibleMachines.length === 0 && (
                <p className="tt-notice">没有符合工种与授权的设备，请到资料总览补资格或授权。</p>
              )}
              <label data-field-path="operator_ref">
                人员
                <select
                  aria-label="人员"
                  value={form.operator_ref || ''}
                  disabled={fieldDisabled}
                  required
                  onChange={(e) => editSession.updateForm({ ...form, operator_ref: e.target.value || null })}
                >
                  <option value="">请选择</option>
                  {!editable && form.operator_ref && (
                    <option value={form.operator_ref}>
                      {currentOperator ? currentOperator.business_code + ' · ' + currentOperator.label : '原人员'}
                    </option>
                  )}
                  {operatorIneligible && (
                    <option value={form.operator_ref}>
                      {currentOperator
                        ? currentOperator.business_code + ' · ' + currentOperator.label + '（不符合资格）'
                        : '原人员（不符合资格）'}
                    </option>
                  )}
                  {eligibleOperators.map((r) => (
                    <option key={r.ref} value={r.ref}>
                      {r.business_code} · {r.label}
                    </option>
                  ))}
                </select>
              </label>
              {editable && form.machine_ref && eligibleOperators.length === 0 && (
                <p className="tt-notice">没有符合工种与授权的人员，请到资料总览补资格或授权。</p>
              )}
            </>
          )}
          <label data-field-path="start">
            开工时间
            <input
              type="text"
              data-picker-type="factory-local"
              aria-label="开工时间"
              placeholder="选择日期和时间"
              min={pauseConstraint ? pauseConstraint.pause_release_at : undefined}
              spellCheck={false}
              required
              value={form.start}
              disabled={fieldDisabled}
              onChange={(e) => editSession.updateForm({ ...form, start: e.target.value })}
            />
          </label>
          {pauseConstraint && (
            <p className="tt-notice" role="status">
              暂停工序剩余可重排 {U.number(pauseConstraint.slot_quantity)} 件，开工不能早于最早可开工时间（
              {exactTime(pauseConstraint.pause_release_at)}）。
            </p>
          )}
          <label className="tt-check">
            <input
              type="checkbox"
              checked={form.cascade_downstream}
              disabled={fieldDisabled}
              onChange={(e) => editSession.updateForm({ ...form, cascade_downstream: e.target.checked })}
            />
            顺延后道工序
          </label>
          <div className="tt-muted">
            {external
              ? '按外协周期（日历天）计算预计完工时间，逐道保存调整。'
              : '按班表计算预计完工时间，逐道保存调整。'}
          </div>
          {editable && !external && (machineIneligible || operatorIneligible) && (
            <p className="tt-notice">当前所选设备或人员不符合工种资格或人机授权，正式采用时会被拦截。</p>
          )}
          {pendingConflicts.length > 0 && (
            <div className="tt-notice tt-merge-conflicts" role="status">
              <strong>待核对的并发冲突</strong>
              <ul>
                {pendingConflicts.map((item) => (
                  <li key={item.key}>
                    {item.label}：原值 {formatConflictValue(item, 'base', machineByRef, operatorByRef)} · 本地{' '}
                    {formatConflictValue(item, 'local', machineByRef, operatorByRef)} · 最新{' '}
                    {formatConflictValue(item, 'fresh', machineByRef, operatorByRef)}
                  </li>
                ))}
              </ul>
              {editable && (
                <U.Button
                  icon="check"
                  className="btn mini"
                  disabled={editLocked}
                  onClick={editSession.acknowledgeConflicts}
                >
                  已知晓，按最新值继续
                </U.Button>
              )}
            </div>
          )}
          {data.status === 'editing' && !editable && editSession.dirty && (
            <p className="tt-notice" role="status">
              当前工序已转为只读，已保留本地草稿供核对，无法提交新调整；可点击「取消编辑」放弃草稿。
            </p>
          )}
          <U.ErrorBox ref={localFeedbackRef} error={error} />
          <U.ErrorBox ref={commandFeedbackRef} error={commands.error} />
          <div className="tt-tools">
            <ResourceControls.CommandAction
              pending={commands.unconfirmed}
              busy={commands.busy}
              locked={Boolean(commands.refreshing)}
              onReplay={editSession.replay}
            >
              <U.Button
                icon="check"
                className="btn primary"
                type="submit"
                busy={commands.busy}
                reason={editSession.writeLapse ? writeLapseReasons[editSession.writeLapse] : ''}
                disabled={!editSession.canSubmitNew}
              >
                保存调整
              </U.Button>
            </ResourceControls.CommandAction>
            <U.Button icon="x" disabled={commands.busy} onClick={editSession.cancel}>
              取消编辑
            </U.Button>
            <U.Button icon="refresh-cw" disabled={commands.busy || Boolean(commands.refreshing)} onClick={recheck}>
              刷新草稿
            </U.Button>
          </div>
        </form>
      )}
    </>
  );
}
function Detail({
  data,
  selected,
  selectedSide = 'current',
  commands,
  editSession,
  onSelect,
  onRecheck,
  inspectFocus,
  revealOnMount,
  onCollapse,
}) {
  const indexes = C.taskIndexes(data.tasks),
    tasksByRef = indexes.byRef;
  const task = tasksByRef.get(selected);
  const frozen = task ? C.frozenReason(task) : null;
  const currentRange = task && task.start && task.end ? WorkbenchFormat.rangeParts(task.start, task.end) : null;
  const originalRange =
    task && task.original.start && task.original.end
      ? WorkbenchFormat.rangeParts(task.original.start, task.original.end)
      : null;
  const panel = React.useRef(null),
    heading = React.useRef(null),
    body = React.useRef(null);
  React.useEffect(() => {
    const focus = () => {
      heading.current.focus({ preventScroll: true });
      panel.current.scrollIntoView({ block: 'nearest' });
    };
    inspectFocus.current = focus;
    if (task && revealOnMount !== false) focus();
    return () => {
      inspectFocus.current = null;
    };
  }, []);
  // 只在页内从一道已选工序（或它的一侧）换到另一道时把详情滚回顶部；从未选中到第一次选中（F5、前进后退、页内返回恢复的焦点）不动，
  // 详情的滚动位置归壳层恢复。与计划详情（PlanDetailsUI TaskDetail）同一口径。
  const selectionKey = task ? task.task_ref + ':' + selectedSide : '';
  const shownSelection = React.useRef('');
  React.useEffect(() => {
    const previous = shownSelection.current;
    if (!selectionKey) return;
    shownSelection.current = selectionKey;
    if (previous && previous !== selectionKey) body.current.scrollTop = 0;
  }, [selectionKey]);
  return (
    <aside
      ref={panel}
      className="tt-detail wb-gantt-detail-panel"
      id="trial-gantt-detail"
      aria-label="工序详情"
      data-trial-inspect-side={selectedSide}
    >
      <header className="wb-gantt-detail-header">
        <h3 ref={heading} tabIndex={-1}>
          工序详情
        </h3>
        <U.Button icon="panel-right-close" onClick={onCollapse}>
          收起详情
        </U.Button>
      </header>
      <div ref={body} className="wb-gantt-detail-body" data-wb-scroll-key="trial-gantt-detail">
        {!task ? (
          <div className="tt-empty">尚未选择工序</div>
        ) : (
          <>
            <h4>
              {task.batch_id} · {task.process_label}
            </h4>
            <p>
              {task.part_no} · {task.part_name}
            </p>
            <Editor key={task.task_ref} {...{ data, task, commands, editSession, onRecheck }} />
            {frozen && (
              <p className="tt-notice" role="status">
                {frozen.message}
              </p>
            )}
            {task.edit_context.pause_constraint && (
              <p className="tt-notice" role="status">
                {pauseNoticeText(task.edit_context.pause_constraint)}
              </p>
            )}
            {C.hasValidExecutionAnchor(task) && <p className="tt-notice">{task.execution_anchor.message}</p>}
            <dl className="tt-facts">
              {[
                ['分件', task.piece_id || WorkbenchTerms.shared_operation],
                ['工序数量', U.number(task.quantity)],
                ['批次数量', U.number(task.batch_quantity)],
                ...(PointContract.isPoint(task)
                  ? [
                      ['安排类型', '零工时工序'],
                      ['本工序占用', '0 小时 · 不占设备人员'],
                    ]
                  : []),
                ['优先级', WorkbenchTerms.batch_priorities[task.priority]],
                ['交期', WorkbenchTerms.due_date(task.due_date, task.due_state, task.due_issue)],
                ['来源', WorkbenchTerms.operation_sources[task.source]],
                ...(ArrangementExecutor.isExternal(task.source)
                  ? [
                      [ArrangementExecutor.terms.supplier, ArrangementExecutor.supplierName(task.supplier_label)],
                      ...(task.external_group
                        ? [
                            task.external_group.merge_mode === 'merged'
                              ? [
                                  '合并外协组',
                                  '整组合并外协（整组周期 ' + U.number(task.external_group.total_days) + ' 天）',
                                ]
                              : ['外协周期', '同组逐序外协（本道周期 ' + U.number(task.hours.days) + ' 天）'],
                          ]
                        : [['外协周期', '本道周期 ' + U.number(task.hours.days) + ' 天']]),
                    ]
                  : []),
                ['当前设备', ArrangementExecutor.slot(task.source, C.sideResource(task, 'machine'))],
                ['当前人员', ArrangementExecutor.slot(task.source, C.sideResource(task, 'operator'))],
                ...(() => {
                  const [startLabel, endLabel] = currentTimeLabels(task);
                  return [
                    [
                      startLabel,
                      currentRange ? (
                        <span title={currentRange.startExact}>{currentRange.startText}</span>
                      ) : (
                        U.timeLabel(task.start)
                      ),
                    ],
                    [
                      endLabel,
                      currentRange ? (
                        <span title={currentRange.endExact}>{currentRange.endText}</span>
                      ) : (
                        U.timeLabel(task.end)
                      ),
                    ],
                  ];
                })(),
              ].map(([label, value]) => (
                <React.Fragment key={label}>
                  <dt>{label}</dt>
                  <dd>{value}</dd>
                </React.Fragment>
              ))}
            </dl>
            <div className="tt-tools">
              {task.predecessor_refs.map((ref) => {
                const t = tasksByRef.get(ref);
                const piece = t.piece_id === null ? WorkbenchTerms.shared_operation : '分件 ' + t.piece_id;
                const label = '前序 ' + piece + ' · ' + t.process_label + ' ' + t.sequence;
                return (
                  <U.Button
                    key={ref}
                    data-wb-print-value
                    icon="chevron-left"
                    title={label}
                    aria-label={label}
                    onClick={() => onSelect(ref, { side: 'current' })}
                    className="btn tt-relation-button"
                  >
                    <span className="tt-relation-label">{label}</span>
                  </U.Button>
                );
              })}
            </div>
            {task.issues.length > 0 && (
              <section>
                <h4>工序约束</h4>
                <U.Issues
                  rows={task.issues}
                  subjects={indexes}
                  layout="compact"
                  currentTaskRef={task.task_ref}
                  onLocate={(ref) => onSelect(ref, { side: 'current' })}
                />
              </section>
            )}
            {task.data_gaps.length > 0 && (
              <section>
                <h4>资料缺口</h4>
                <ResourceControls.Issues issues={task.data_gaps} />
              </section>
            )}
            <details className="wb-gantt-detail-section">
              <summary>准备与加工需求</summary>
              <div className="wb-gantt-detail-section-body">
                <h4>原安排需求</h4>
                <RunOperationEffort.Effort value={task.operation_effort.before} />
                <h4>{frozen ? '当前试调需求（冻结，不计当前汇总）' : '当前试调需求'}</h4>
                {frozen && <p className="tt-muted">{frozen.message}</p>}
                <RunOperationEffort.Effort value={task.operation_effort.after} />
              </div>
            </details>
            <details
              key={task.task_ref + ':' + selectedSide}
              className="wb-gantt-detail-section"
              open={selectedSide === 'original'}
              data-trial-original-section
            >
              <summary>原安排与保存时的工时</summary>
              <div className="wb-gantt-detail-section-body">
                <dl className="tt-facts">
                  {[
                    ...(ArrangementExecutor.isExternal(task.source)
                      ? [
                          [
                            '原' + ArrangementExecutor.terms.supplier,
                            ArrangementExecutor.supplierName(task.original.supplier_label),
                          ],
                        ]
                      : []),
                    ['原设备', ArrangementExecutor.slot(task.source, C.sideResource(task.original, 'machine'))],
                    ['原人员', ArrangementExecutor.slot(task.source, C.sideResource(task.original, 'operator'))],
                    [
                      '原安排开工',
                      originalRange ? (
                        <span title={originalRange.startExact}>{originalRange.startText}</span>
                      ) : (
                        U.timeLabel(task.original.start)
                      ),
                    ],
                    [
                      '原安排完工',
                      originalRange ? (
                        <span title={originalRange.endExact}>{originalRange.endText}</span>
                      ) : (
                        U.timeLabel(task.original.end)
                      ),
                    ],
                    ['标准准备工时', U.hours(task.hours.setup_hours)],
                    ['单件标准工时', U.hours(task.hours.unit_hours)],
                    ['标准总工时', U.hours(task.hours.total_hours)],
                    ['标准工时依据', hoursBases[task.hours.basis]],
                    ...(task.source === 'external' ? [['原周期（天）', U.number(task.hours.days)]] : []),
                  ].map(([label, value]) => (
                    <React.Fragment key={label}>
                      <dt>{label}</dt>
                      <dd>{value}</dd>
                    </React.Fragment>
                  ))}
                </dl>
              </div>
            </details>
            <details className="wb-gantt-detail-section">
              <summary>执行依据</summary>
              <div className="wb-gantt-detail-section-body">
                <Execution
                  title={data.base_identity.kind === 'candidate' ? '候选生成时的报工记录' : '建草稿时的报工记录'}
                  value={task.execution_at_creation}
                />
                <Execution
                  title={
                    frozen
                      ? '当前报工记录（已冻结，沿用建草稿记录）'
                      : data.scenario_ref
                        ? '保存方案时的报工记录'
                        : '本次读取的报工记录'
                  }
                  value={task.execution}
                />
              </div>
            </details>
            <References task={task} currentRange={currentRange} originalRange={originalRange} />
          </>
        )}
      </div>
    </aside>
  );
}
const TrialDetails = Detail;
export { TrialDetails };
export default TrialDetails;
