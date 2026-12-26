import APSProcessAPI from './ProcessAPI.js';
import P from './ProcessContract.js';
import ProcessFileButtons from './ProcessControls.jsx';
import ProcessFileActions from './ProcessFileActions.jsx';
import F from './ProcessFileContract.js';
import ProcessHoursEditor from './ProcessHoursEditor.jsx';
import ProcessRouteEntry from './ProcessRouteEntry.jsx';
import ProcessSourceEditor from './ProcessSourceEditor.jsx';
import E from './ProcessStageEditor.jsx';
import { Button, CommandAction, ErrorBox, Issues, Modal, useFormErrorReveal } from './ResourceControls.jsx';
import { Feedback, SavedNotice } from './ResourceForms.jsx';
import React from './shared/runtime/react.js';
import S from './shared/session/command-session.js';
import { useQuery } from './shared/session/query.js';
import { isEntityNotFound, useSubjectLifecycle } from './shared/session/subject-lifecycle.js';
import { useWriteBasis } from './shared/session/write-basis.js';
import { useWriteSettlement } from './shared/session/write-settlement.js';
import { SavedResult } from './shared/ui/SavedResult.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';

function Steps({ entity, stage, onStage, disabled, panelId, sharedPanel = false }) {
  const items = [
    ['route', '工艺路线'],
    ['source', '归属'],
    ['hours', '工时定额'],
    ...(entity.workflow.ready ? [['ready', '汇总']] : []),
  ];
  const tabs = items.map(([key]) => key);
  const subtitle = (key) => P.workflowStateLabel(key, entity.workflow[key].state);
  const focusKey = tabs.includes(stage) ? stage : tabs[tabs.length - 1];
  // 真页签：方向键 / Home / End 在步骤间移动并切换，Tab 只停在当前步骤上；面板通过 aria-controls 关联。
  function keyDown(event, index) {
    if (
      event.altKey ||
      event.ctrlKey ||
      event.metaKey ||
      !['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)
    )
      return;
    event.preventDefault();
    const next =
      event.key === 'Home'
        ? 0
        : event.key === 'End'
          ? tabs.length - 1
          : (index + (event.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length;
    onStage(tabs[next]);
    const list = event.currentTarget.closest('[role="tablist"]');
    const target = list && list.querySelectorAll('[role="tab"]')[next];
    if (target) target.focus();
  }
  return (
    <div className="stepper" role="tablist" aria-label="零件工艺步骤">
      {items.map(([key, title], index) => (
        <Button
          key={key}
          id={panelId ? panelId + '-tab-' + key : undefined}
          className={
            'stp ' +
            (stage === key ? 'active' : key === 'ready' || entity.workflow[key].state === 'confirmed' ? 'done' : '')
          }
          role="tab"
          aria-selected={stage === key}
          aria-controls={panelId ? panelId + (sharedPanel ? '-navigation' : '-' + key) : undefined}
          tabIndex={focusKey === key ? 0 : -1}
          disabled={disabled}
          onKeyDown={(event) => keyDown(event, index)}
          onClick={() => onStage(key)}
        >
          <span className="stp-n">{index + 1}</span>
          <span className="stp-b">
            <span className="stp-t">{title}</span>
            <span className="stp-s">{key === 'ready' ? '已就绪' : subtitle(key)}</span>
          </span>
        </Button>
      ))}
    </div>
  );
}
// 工序明细随所在页显示：工时与汇总页带工时列、行内用工时章，路线与归属页行内用归属章；待选的工序整行高亮并在等待的那一列写明原因。
// 已停用的历史工序按 E.HistoryRow 只显示原值。
const operationTables = {
  route: '路线工序明细',
  source: '归属工序明细',
  hours: '工时工序明细',
  ready: '已就绪工序汇总',
};
function hourCell(source, value) {
  if (source !== 'internal') return <td>不适用</td>;
  if (value === null) return <td>未填写</td>;
  const shown = WorkbenchFormat.hoursWithTitle(value, { unit: false });
  return <td title={shown.title}>{shown.text}</td>;
}
function Operations({ entity, stage, focusRef = null }) {
  const paging = E.usePage(entity.operations, focusRef),
    groups = React.useMemo(() => P.groupIndex(entity.external_groups), [entity.external_groups]),
    root = React.useRef(null);
  const hours = stage === 'hours' || stage === 'ready';
  E.useFocus(root, focusRef, paging.page.number);
  return (
    <div ref={root}>
      <div className="toolbar">
        <E.Search paging={paging} />
        <span>
          全部记录 {entity.operations.length} · 有效工序 {entity.relationships.operation_count}
        </span>
      </div>
      <div className="wb-table-frame">
        <table
          className="tbl wb-table"
          aria-label={operationTables[stage]}
          style={{ minWidth: hours ? 1000 : 850, tableLayout: 'fixed' }}
        >
          <caption className="wb-visually-hidden">{operationTables[stage]}</caption>
          {hours && (
            <colgroup>
              {[11, 9, 8, 16, 13, 13, 11, 19].map((width, index) => (
                <col key={index} style={{ width: width + '%' }} />
              ))}
            </colgroup>
          )}
          <thead>
            <tr>
              <th scope="col">工序</th>
              <th scope="col">工种</th>
              <th scope="col">现有归属</th>
              <th scope="col">供应商 / 外协组</th>
              {hours && (
                <>
                  <th scope="col">换型工时（小时）</th>
                  <th scope="col">单件工时（小时）</th>
                  <th scope="col">外协周期（天）</th>
                </>
              )}
              <th scope="col">资料状态 / 问题</th>
            </tr>
          </thead>
          <tbody>
            {paging.rows.map((row) => {
              if (row.status !== 'active') return <E.HistoryRow key={row.ref} row={row} hours={hours} />;
              const group = groups.get(row.external_group_ref),
                pending = row.pending;
              return (
                <tr
                  key={row.ref}
                  data-process-location={row.ref}
                  data-process-pending-choice={pending === null ? undefined : pending.code}
                  tabIndex={row.ref === focusRef ? -1 : undefined}
                  aria-current={row.ref === focusRef ? 'true' : undefined}
                >
                  <td>
                    <b>{row.sequence}</b> {row.label}
                    {row.ref === focusRef && <WorkbenchReference value={row.ref} />}
                  </td>
                  <td>
                    {row.op_type_label || '未选工种'}
                    {P.pendingAt(pending, 'op_type') && <E.Pending pending={pending} />}
                  </td>
                  <td>
                    {P.pendingAt(pending, 'source') ? <E.Pending pending={pending} /> : P.sourceLabel(row.source)}
                  </td>
                  <td>
                    {row.source === 'internal' ? (
                      '不适用'
                    ) : P.pendingAt(pending, 'supplier') ? (
                      <E.Pending pending={pending} />
                    ) : (
                      row.supplier_label || '未选供应商'
                    )}
                    {group && (
                      <div>
                        外协组 {group.start_sequence} 至 {group.end_sequence}
                      </div>
                    )}
                  </td>
                  {hours && (
                    <>
                      {hourCell(row.source, row.setup_hours)}
                      {hourCell(row.source, row.unit_hours)}
                      <td
                        data-process-cycle-group={
                          row.external_days_source === 'group' ? row.external_group_ref : undefined
                        }
                      >
                        {row.source === 'external' ? P.groupCycle(row, groups) || E.value(row.external_days) : '不适用'}
                      </td>
                    </>
                  )}
                  <td>
                    有效
                    <div className="muted">
                      <E.Confirmation record={row.confirmation[hours ? 'hours' : 'source']} />
                    </div>
                    <Issues issues={row.issues} />
                  </td>
                </tr>
              );
            })}
            {!paging.rows.length && (
              <tr>
                <td colSpan={hours ? 8 : 5}>{entity.operations.length ? '没有匹配的工序。' : '尚无工序记录。'}</td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      <E.Pager paging={paging} />
    </div>
  );
}
function RouteView({ entity, disabled, onEntry, onFileAction }) {
  return (
    <section className="process-route-section">
      <div className="toolbar">
        <h3>工艺路线</h3>
        <span className="tb-spacer" />
        <Button icon="square-pen" className="btn primary" disabled={disabled} onClick={onEntry}>
          录入路线
        </Button>
        <ProcessFileButtons disabled={disabled} routeOnly onAction={onFileAction} />
      </div>
      <Operations entity={entity} stage="route" />
      <details className="process-original">
        <summary>原始导入资料与保存记录</summary>
        <dl className="process-fields">
          {[
            ['route_raw', '原始路线'],
            ['route_parsed', '解析状态'],
            ['remark', '零件备注'],
          ].map(([key, label]) => (
            <div key={key}>
              <dt>{label}</dt>
              <dd>
                {key === 'route_parsed'
                  ? entity.fields[key] === 'yes'
                    ? '已解析'
                    : '未解析'
                  : E.value(entity.fields[key])}
              </dd>
            </div>
          ))}
        </dl>
        <E.Confirmation record={entity.workflow.route} />
        <E.Groups rows={entity.external_groups} />
      </details>
    </section>
  );
}
// 读零件工艺详情：按原零件记录定位浏览时，核对定位到的工序或外协段还在。
async function readPart(partRef, target, locate, signal) {
  if (target.error) throw target.error;
  const value = await APSProcessAPI.detail('part', partRef, signal);
  if (locate) E.locate(value.data, target);
  return value;
}
const prerequisiteOf = (entity, selected) =>
  selected === 'source' && entity.workflow.route.state !== 'confirmed'
    ? '路线资料未齐；当前只能查看，不能维护归属。'
    : selected === 'hours' &&
        (entity.workflow.route.state !== 'confirmed' || entity.workflow.source.state !== 'confirmed')
      ? '前置路线或归属资料未齐；当前只能查看，不能维护工时。'
      : '';
// 浏览时把焦点放到当前步骤页签上；定位到具体工序或外协段时由 E.useFocus 处理。
function useBrowseFocus(root, browsing, entity, selected, target) {
  React.useEffect(() => {
    if (!browsing || !entity || target.operationRef || target.groupRef || !root.current) return undefined;
    const frame = requestAnimationFrame(() => {
      const tab = root.current && root.current.querySelector('.stepper [aria-selected="true"]');
      if (tab) {
        tab.focus();
        tab.scrollIntoView({ block: 'nearest' });
      }
    });
    return () => cancelAnimationFrame(frame);
  }, [browsing, entity, selected, target]);
}
// 零件工艺详情的弹窗外框：标题、批次引用说明与关闭按钮。
function Frame({ entity, locked, suspended, onClose, children }) {
  return (
    <Modal
      title={entity ? entity.business_code + ' · ' + entity.label : '零件工艺详情'}
      icon="chart-gantt"
      onClose={onClose}
      locked={locked}
      suspended={suspended}
      footer={
        <>
          <span className="muted" style={{ marginRight: 'auto' }}>
            {entity
              ? '此工艺已用于 ' + entity.relationships.batch_count + ' 个批次。修改后，已有批次工序不会自动更新。'
              : ''}
          </span>
          <Button disabled={locked} onClick={onClose}>
            关闭详情
          </Button>
        </>
      }
    >
      <div className="modal-b scroll pd-modal-b">{children}</div>
    </Modal>
  );
}
// 按原零件记录定位后的只读浏览：工艺页“开始维护”之前与校准页查看共用。
function Browse({ entity, selected, panelId, target, disabled, prerequisite, onStart }) {
  return (
    <section
      role="tabpanel"
      id={panelId + '-navigation'}
      aria-labelledby={panelId + '-tab-' + selected}
      data-process-navigation-stage={selected}
    >
      <div className="toolbar">
        <span role="status">已按原零件记录定位，当前只能查看 · {P.stageLabel(selected)}</span>
        <Button icon="square-pen" disabled={disabled} reason={prerequisite} onClick={onStart}>
          开始维护
        </Button>
      </div>
      <p>
        <E.Confirmation record={entity.workflow[selected === 'ready' ? 'hours' : selected]} />
      </p>
      {selected === 'route' && (
        <dl className="process-fields">
          <dt>原始路线</dt>
          <dd>{E.value(entity.fields.route_raw)}</dd>
        </dl>
      )}
      <Operations key={selected} entity={entity} stage={selected} focusRef={target.operationRef} />
      <E.Groups key={'groups-' + selected} rows={entity.external_groups} focusRef={target.groupRef} />
    </section>
  );
}
// 只读查看零件工艺（校准页）：只读详情，不订阅工艺写入会话，不读取也不接续工艺页留下的待确认操作。
function DetailView({ partRef, onClose, initialStage, templateOperationRef }) {
  const [target] = React.useState(() => {
    try {
      return E.location(initialStage, templateOperationRef);
    } catch (error) {
      return { error };
    }
  });
  const [stage, setStage] = React.useState(target.stage || null),
    root = React.useRef(null),
    panelId = React.useId();
  const detail = useQuery((signal) => readPart(partRef, target, true, signal), [partRef]);
  const result = detail.result,
    entity = result && result.data,
    selected = stage || (entity && entity.workflow.stage);
  useBrowseFocus(root, true, entity, selected, target);
  return (
    <div className="plana process-detail" ref={root}>
      <Frame entity={entity} locked={false} suspended={false} onClose={onClose}>
        {detail.loading && !entity && <p role="status">正在读取工艺详情…</p>}
        <ErrorBox error={detail.error} />
        {detail.error && (
          <Button icon="refresh-cw" onClick={detail.reload}>
            刷新详情
          </Button>
        )}
        {entity && (
          <>
            <Issues issues={result.warnings} />
            <Issues issues={entity.issues} />
            <Steps entity={entity} stage={selected} disabled onStage={setStage} panelId={panelId} sharedPanel />
            <Browse
              entity={entity}
              selected={selected}
              panelId={panelId}
              target={target}
              disabled
              prerequisite={prerequisiteOf(entity, selected)}
            />
          </>
        )}
      </Frame>
    </div>
  );
}
// 工艺页的零件详情会话。navigationReadOnly：是否按跨页精确钻取只读打开（工艺页传 !!dialog.navigation），是只读浏览的唯一事实源；
// 阶段与模板工序、外协段定位只随精确钻取传入，用户点「开始维护」后转入维护。
function DetailSession({
  partRef,
  initialDetail = null,
  onClose,
  onCommitted,
  onNavigate,
  initialStage,
  templateOperationRef,
  templateExternalGroupRef,
  navigationReadOnly,
}) {
  const [target] = React.useState(() => {
    try {
      return E.location(initialStage, templateOperationRef, templateExternalGroupRef);
    } catch (error) {
      return { error };
    }
  });
  const subject = useSubjectLifecycle(partRef);
  const command = S.useCommand(APSProcessAPI),
    [stage, setStage] = React.useState(target.stage || null);
  const [browsing, setBrowsing] = React.useState(navigationReadOnly);
  const [entry, setEntry] = React.useState(false),
    [entryStarted, setEntryStarted] = React.useState(false),
    [overlay, setOverlay] = React.useState(false);
  const [dirty, setDirty] = React.useState({}),
    [discard, setDiscard] = React.useState(false),
    [saved, setSaved] = React.useState({ source: 0, hours: 0 });
  // reread 是「刷新详情」这次手动重读的状态；receipt 是最近一次读回成功的保存回执（提交或文件导入），用于“已刷新”提示。
  const [reread, setReread] = React.useState({ loading: false, error: null }),
    [receipt, setReceipt] = React.useState(null);
  // fileReceipt：打开着的文件导入窗确收的回执，按它写后读结算，文件窗关掉就清空。
  // fileNotice：路线导入完成提示，或这条零件一次点击导出存盘成功后文件窗交来的下载提示，显示在详情里，用户可关闭。
  const [fileAction, setFileAction] = React.useState(null),
    [fileReceipt, setFileReceipt] = React.useState(null),
    [fileNotice, setFileNotice] = React.useState(null);
  const [reloadingPart, setReloadingPart] = React.useState(false);
  const partReadController = React.useRef(null),
    partReadSeq = React.useRef(0),
    root = React.useRef(null),
    fileFocus = React.useRef(null);
  const panelId = React.useId();
  const onDirty = React.useCallback(
    (key, value) => setDirty((old) => (old[key] === value ? old : { ...old, [key]: value })),
    [],
  );
  const loadPart = (signal) => readPart(partRef, target, browsing, signal);
  const detail = useQuery(loadPart, [partRef], { enabled: !initialDetail });
  // 这道零件的权威详情读取：路线、归属、外协段的预检消费它的读快照票，工时直写消费它的写票；
  // 各阶段刷新、提交后回读与文件导入后回读都向它发布，读取失败（404 以外）记在它身上，404 让主体退役。
  const basis = useWriteBasis(command.ledger, initialDetail || detail.result);
  const result = basis.current,
    entity = result && result.data;
  // 由 ProcessDetail 唯一持有该零件详情刷新的 AbortController 与递增序号 partReadSeq：
  // 任何阶段刷新、提交后回读与文件导入后回读共用这一调度原语，开始新读取即取消旧的在途读取；被取代的读取以 AbortError 结束，不交出结果。
  const readLatest = React.useCallback(
    async (locate) => {
      if (partReadController.current) partReadController.current.abort();
      const controller = new AbortController();
      partReadController.current = controller;
      ++partReadSeq.current;
      try {
        setReloadingPart(false);
        const fresh = await readPart(partRef, target, locate, controller.signal);
        if (controller.signal.aborted) throw new DOMException('读取已取消', 'AbortError');
        return fresh;
      } finally {
        if (partReadController.current === controller) partReadController.current = null;
      }
    },
    [partRef, target],
  );
  // 子编辑器刷新详情的纯读取暂存原语：在途不提前发布，待子编辑器发布门通过后调用 commit() 原子发布。
  const reloadLatestPart = React.useCallback(
    (signal) => {
      if (partReadController.current) partReadController.current.abort();
      const controller = new AbortController();
      partReadController.current = controller;
      const seq = ++partReadSeq.current;
      const cancel = () => {
        controller.abort();
        if (partReadController.current === controller) partReadController.current = null;
        if (partReadSeq.current === seq) {
          partReadSeq.current += 1;
          setReloadingPart(false);
        }
      };
      if (signal.aborted) {
        cancel();
        return Promise.resolve(null);
      }
      signal.addEventListener('abort', cancel, { once: true });
      const isCurrent = () => !controller.signal.aborted && !signal.aborted && partReadSeq.current === seq;
      setReloadingPart(true);
      return readPart(partRef, target, false, controller.signal)
        .then(
          (fresh) => {
            if (!isCurrent()) return null;
            return {
              fresh,
              commit() {
                if (!isCurrent()) return false;
                basis.publish(fresh);
                return true;
              },
            };
          },
          (error) => {
            if (!isCurrent()) return null;
            if (isEntityNotFound(error)) subject.retire();
            else basis.fail();
            throw error;
          },
        )
        .finally(() => {
          signal.removeEventListener('abort', cancel);
          if (partReadController.current === controller) partReadController.current = null;
          if (partReadSeq.current === seq) setReloadingPart(false);
        });
    },
    [partRef, target, basis.publish, basis.fail, subject.retire],
  );
  React.useLayoutEffect(() => {
    if (isEntityNotFound(detail.error)) subject.retire();
  }, [detail.error, subject.retire]);
  React.useEffect(
    () => () => {
      partReadSeq.current++;
      if (partReadController.current) partReadController.current.abort();
    },
    [],
  );
  const intent = command.intent;
  const expectedStage =
    intent &&
    intent.kind === 'process' &&
    ['route_confirm', 'source_confirm', 'hours_confirm', 'groups_confirm'].includes(intent.action)
      ? intent.action.replace('_confirm', '')
      : null;
  // 阶段提交确收后的写后读结算：按回执重读这道零件，读到就发布新详情、按阶段收起草稿、把回执交给父页并复位命令；读不到留着给「刷新保存结果」。
  // 回执交给父页（父页据此重读零件列表与产能链计数）走结算的单次交付：读到时由 onSettled 交，读不到时关掉详情或录入窗前由 dismiss 补交，
  // 同一张回执只交一次。
  const deliverSaved = () => onCommitted(command.result);
  const saveSettlement = useWriteSettlement(
    command.phase === 'done' && expectedStage ? command.result.receipt_ref : null,
    {
      read: () => {
        onDirty(expectedStage, false);
        return readSaved();
      },
      onSettled: (fresh) => {
        basis.publish(fresh);
        setStage(fresh.data.workflow.stage);
        if (expectedStage === 'route') {
          setEntry(false);
          setEntryStarted(false);
        } else if (expectedStage === 'source' || expectedStage === 'hours')
          setSaved((old) => ({ ...old, [expectedStage]: old[expectedStage] + 1 }));
        setReceipt(command.result);
        deliverSaved();
        command.reset();
      },
    },
  );
  // 路线、工时文件导入确收后的写后读结算（结算状态交给打开着的文件窗显示，重读进行中它锁住关闭）：读到就发布新详情、收起草稿并把回执交给父页，
  // 路线导入随即关窗并给导入提示，工时导入留窗看逐行回执；读不到时文件窗给「刷新保存结果」，手动关窗由 closeFile 补交回执与路线导入提示。
  const routeImportNotice = () => setFileNotice(F.routeImportNotice(fileReceipt));
  const fileSettlement = useWriteSettlement(fileReceipt ? fileReceipt.receipt_ref : null, {
    read: readSaved,
    onSettled: (fresh) => {
      basis.publish(fresh);
      setStage(fresh.data.workflow.stage);
      resetDrafts();
      setReceipt(fileReceipt);
      onCommitted(fileReceipt);
      if (fileAction.kind !== 'route') return;
      routeImportNotice();
      setFileAction(null);
      setFileReceipt(null);
    },
  });
  const reading = reread.loading || saveSettlement.loading || fileSettlement.loading;
  const draftDirty = Object.values(dirty).some(Boolean);
  const hasDraft = subject.guardDirty(draftDirty, { busy: command.busy, unconfirmed: command.unconfirmed });
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    dirty: hasDraft,
    message: command.unconfirmed
      ? '上次工艺提交结果尚未确认，离开前请先核对。'
      : '零件工艺的路线、归属或工时输入尚未保存。',
  });
  const locked = command.busy || command.refreshing || reading || overlay || !!fileAction;
  const editingBlocked = locked || subject.retired || command.phase === 'done';
  const editorDisabled = reading || !!fileAction;
  React.useEffect(() => {
    if (!fileFocus.current || fileAction || discard || locked || entry) return undefined;
    const frame = requestAnimationFrame(() => {
      const previous = fileFocus.current;
      fileFocus.current = null;
      if (!root.current) return;
      const focusable = (node) =>
        node && !node.disabled && node.getClientRects().length && getComputedStyle(node).visibility !== 'hidden';
      const selected = root.current.querySelector('.stepper [aria-selected="true"]');
      const target = focusable(previous)
        ? previous
        : focusable(selected)
          ? selected
          : root.current.querySelector('.modal-x');
      if (focusable(target)) target.focus();
    });
    return () => cancelAnimationFrame(frame);
  }, [fileAction, discard, locked, entry]);
  function fileRequest() {
    return { target_ref: partRef, refs: [partRef], scope: {}, snapshot_ref: result.meta.snapshot_ref, page_size: 20 };
  }
  function resetDrafts() {
    setSaved((old) => ({ source: old.source + 1, hours: old.hours + 1 }));
    setDirty({});
    setEntry(false);
    setEntryStarted(false);
  }
  function openFile(kind, mode, abandon = false) {
    if (editingBlocked || !result || !['route', 'hours'].includes(kind) || !['import', 'export'].includes(mode)) return;
    if (!abandon) fileFocus.current = document.activeElement;
    if (hasDraft && !abandon) {
      setDiscard({ kind, mode });
      return;
    }
    if (command.unconfirmed) command.abandon();
    else if (!command.reset()) return;
    resetDrafts();
    setDiscard(false);
    setReread({ loading: false, error: null });
    setReceipt(null);
    setFileReceipt(null);
    setFileNotice(null);
    setFileAction({ kind, mode, request: fileRequest() });
  }
  function changeStage(next) {
    if (next === selected || editingBlocked) return;
    if (command.unconfirmed) {
      setDiscard({ stage: next });
      return;
    }
    setStage(next);
  }
  function refreshDetail() {
    if (reading || subject.retired) return;
    return command.runRefresh(async () => {
      setReread({ loading: true, error: null });
      setReceipt(null);
      try {
        const fresh = await readLatest(browsing);
        basis.publish(fresh);
        setStage(fresh.data.workflow.stage);
        setReread({ loading: false, error: null });
      } catch (error) {
        if (error.name !== 'AbortError') {
          if (isEntityNotFound(error)) subject.retire();
          else basis.fail();
        }
        setReread({ loading: false, error: error.name === 'AbortError' ? null : error });
      }
    });
  }
  // 录入窗在保存已确收后关窗（读回失败或待刷新）：先补交这张回执，再收起录入并重读详情。
  function closeEntry(detail) {
    setEntry(false);
    if (detail && detail.resetDone) {
      saveSettlement.dismiss(deliverSaved);
      setEntryStarted(false);
      onDirty('route', false);
      refreshDetail();
    }
  }
  // 保存（阶段提交或文件导入）确收后重读这道零件：读取失败记在详情写入依据上（编辑器据此锁住保存、提示再刷新），404 不在这里退役主体。
  async function readSaved() {
    try {
      return await readLatest(browsing);
    } catch (error) {
      if (error.name !== 'AbortError' && !isEntityNotFound(error)) basis.fail();
      throw error;
    }
  }
  function fileCommitted(value) {
    setFileReceipt(value);
    setReceipt(null);
  }
  function closeFile(done) {
    if (
      !fileSettlement.dismiss(() => {
        onCommitted(fileReceipt);
        if (fileAction.kind === 'route') routeImportNotice();
      })
    )
      return;
    setFileAction(null);
    setFileReceipt(null);
    if (done) setFileNotice(done);
  }
  function close() {
    if (locked) return;
    if (hasDraft) {
      setDiscard(true);
      return;
    }
    if (!saveSettlement.dismiss(deliverSaved) || !command.reset()) return;
    onClose();
  }
  const selected = stage || (entity && entity.workflow.stage);
  const childOwnsReplay = Boolean(entity && (entry || (!browsing && (selected === 'source' || selected === 'hours'))));
  const commandFeedbackRef = React.useRef(null);
  const detailActive = !entry && !overlay && !discard && !fileAction;
  useFormErrorReveal({ error: command.error, scopeRef: root, feedbackRef: commandFeedbackRef, active: detailActive });
  useBrowseFocus(root, browsing, entity, selected, target);
  return (
    <div className="plana process-detail" ref={root}>
      <Frame entity={entity} locked={locked} suspended={entry || overlay || !!discard || !!fileAction} onClose={close}>
        {detail.loading && !entity && <p role="status">正在读取工艺详情…</p>}
        <ErrorBox error={detail.error} />
        {detail.error && !subject.retired && (
          <Button icon="refresh-cw" onClick={detail.reload}>
            刷新详情
          </Button>
        )}
        <div ref={commandFeedbackRef}>
          <Feedback command={command} settlement={saveSettlement} />
        </div>
        {!childOwnsReplay && command.unconfirmed && (
          <div className="toolbar">
            <CommandAction
              pending={command.unconfirmed}
              busy={command.busy}
              locked={locked}
              onReplay={command.replay}
            />
          </div>
        )}
        {fileNotice && <SavedNotice notice={fileNotice} onClose={() => setFileNotice(null)} />}
        {command.phase === 'done' && expectedStage && <SavedResult settlement={saveSettlement} subject="工艺详情" />}
        <ErrorBox error={reread.error} />
        {reread.error && !subject.retired && (
          <Button icon="refresh-cw" onClick={refreshDetail}>
            刷新详情
          </Button>
        )}
        {receipt && command.phase === 'idle' && <p role="status">提交已确认，工艺详情已刷新。</p>}
        {entity && (
          <>
            <Issues issues={result.warnings} />
            <Issues issues={entity.issues} />
            <Steps
              entity={entity}
              stage={selected}
              disabled={editingBlocked}
              onStage={changeStage}
              panelId={panelId}
              sharedPanel={browsing}
            />
            {entity.workflow.ready && (
              <div className="toolbar">
                {!browsing && (
                  <Button icon="check" onClick={() => changeStage('ready')} disabled={editingBlocked}>
                    查看汇总
                  </Button>
                )}
                <Button
                  icon="plus"
                  disabled={locked || subject.retired}
                  onClick={() => onNavigate('batches', { create_part_ref: partRef })}
                >
                  用此零件新增批次
                </Button>
              </div>
            )}
            {browsing && (
              <Browse
                entity={entity}
                selected={selected}
                panelId={panelId}
                target={target}
                disabled={editingBlocked}
                prerequisite={prerequisiteOf(entity, selected)}
                onStart={() => setBrowsing(false)}
              />
            )}
            {!browsing && (
              <>
                <div
                  hidden={selected !== 'route'}
                  role="tabpanel"
                  id={panelId + '-route'}
                  aria-labelledby={panelId + '-tab-route'}
                >
                  <RouteView
                    entity={entity}
                    disabled={editingBlocked || command.unconfirmed}
                    onFileAction={openFile}
                    onEntry={() => {
                      setEntryStarted(true);
                      setEntry(true);
                    }}
                  />
                </div>
                <div
                  hidden={selected !== 'source'}
                  role="tabpanel"
                  id={panelId + '-source'}
                  aria-labelledby={panelId + '-tab-source'}
                >
                  <ProcessSourceEditor
                    key={saved.source}
                    basis={basis}
                    command={command}
                    guardOwner={guardOwner}
                    active={!browsing && !entry && selected === 'source'}
                    disabled={editorDisabled}
                    subjectRetired={subject.retired}
                    onDirty={onDirty}
                    onOverlay={setOverlay}
                    onResourceCommitted={onCommitted}
                    onReloadPart={reloadLatestPart}
                    reloadingPart={reloadingPart}
                  />
                </div>
                <div
                  hidden={selected !== 'hours'}
                  role="tabpanel"
                  id={panelId + '-hours'}
                  aria-labelledby={panelId + '-tab-hours'}
                >
                  <ProcessHoursEditor
                    key={saved.hours}
                    basis={basis}
                    command={command}
                    guardOwner={guardOwner}
                    active={!browsing && !entry && selected === 'hours'}
                    disabled={editorDisabled}
                    subjectRetired={subject.retired}
                    onDirty={onDirty}
                    onOverlay={setOverlay}
                    onFileAction={openFile}
                    onReloadPart={reloadLatestPart}
                    reloadingPart={reloadingPart}
                  />
                </div>
                {entity.workflow.ready && (
                  <div
                    hidden={selected !== 'ready'}
                    role="tabpanel"
                    id={panelId + '-ready'}
                    aria-labelledby={panelId + '-tab-ready'}
                  >
                    <Operations entity={entity} stage="ready" />
                    <E.Groups rows={entity.external_groups} />
                    <p>
                      <E.Confirmation record={entity.workflow.hours} />
                    </p>
                  </div>
                )}
              </>
            )}
          </>
        )}
      </Frame>
      {entryStarted && result && (
        <div hidden={!entry}>
          <ProcessRouteEntry
            basis={basis}
            command={command}
            guardOwner={guardOwner}
            active={entry}
            disabled={reading}
            subjectRetired={subject.retired}
            settlement={saveSettlement}
            onDirty={onDirty}
            onReloadPart={reloadLatestPart}
            reloadingPart={reloadingPart}
            onClose={closeEntry}
          />
        </div>
      )}
      {fileAction && (
        <ProcessFileActions
          {...fileAction}
          settlement={fileSettlement}
          onClose={closeFile}
          onCommitted={fileCommitted}
        />
      )}
      {discard && (
        <Modal
          title={discard.stage ? '放弃未确认提交并切换阶段？' : '放弃未保存的工艺草稿？'}
          icon="square-pen"
          onClose={() => setDiscard(false)}
          footer={
            <>
              <Button onClick={() => setDiscard(false)}>继续编辑</Button>
              <Button
                className="btn danger"
                onClick={() => {
                  if (discard.kind) openFile(discard.kind, discard.mode, true);
                  else if (discard.stage) {
                    if (command.unconfirmed) command.abandon();
                    setDiscard(false);
                    setStage(discard.stage);
                  } else {
                    if (command.unconfirmed) command.abandon();
                    else if (!saveSettlement.dismiss(deliverSaved) || !command.reset()) return;
                    onClose();
                  }
                }}
              >
                {discard.kind ? '放弃草稿并打开文件' : discard.stage ? '放弃并切换阶段' : '放弃草稿并关闭'}
              </Button>
            </>
          }
        >
          <div className="modal-b">
            {command.unconfirmed
              ? '上次工艺提交尚未收到结果，离开将无法核对本次结果，请先点「重试并核对结果」。'
              : '未保存的路线、归属和工时修改将被丢弃；已经保存成功的内容不受影响。'}
          </div>
        </Modal>
      )}
    </div>
  );
}
function ProcessDetail(props) {
  return <DetailSession key={props.partRef} {...props} />;
}
function ProcessDetailView(props) {
  return <DetailView key={props.partRef} {...props} />;
}

export { ProcessDetail, ProcessDetailView };
export default ProcessDetail;
