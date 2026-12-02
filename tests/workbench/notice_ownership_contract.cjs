'use strict';
const path = require('node:path'), { spawnNodeSync } = require('../_support/spawn_node.cjs');

// Exercise the shipped components, including their real Button/ErrorBox children.
// 契约体在 gantt_current_runtime 子进程里按源码执行，命令会话替身用该运行时挂出的 h.commandStub。
async function contract(h, assert) {
  const { commandStub } = h;
  const w = h.runtime, idle = commandStub({
    phase: 'idle', locked: false, error: null, result: null, clearOutcome() {}, runRefresh: fn => fn(),
  });
  w.ReactDOM = { createPortal: element => element };
  w.localStorage = h.memoryStorage();
  w.fetch = () => { throw new Error('Unexpected network request'); };
  function visible(node) {
    if (node == null || typeof node === 'boolean') return '';
    if (Array.isArray(node)) return node.map(visible).join('');
    if (typeof node !== 'object') return String(node);
    const p = node.props;
    if (p.hidden || /\bwb-visually-hidden\b/.test(p.className || '') || p.style && (p.style.display === 'none' || p.style.visibility === 'hidden')) return '';
    if (node.type === 'details' && !p.open) return visible([node.children].flat(Infinity).find(n => n && n.type === 'summary'));
    return visible(node.children);
  }
  let checked = 0;
  function once(tree, message, blockedButtons = 0) {
    assert.strictEqual(visible(tree).split(message).length - 1, 1, visible(tree));
    if (blockedButtons) {
      const buttons = h.walk(tree).filter(n => n.type === 'button' && n.props['data-wb-disabled-reason'] === message);
      assert.strictEqual(buttons.length, blockedButtons);
      for (const { props } of buttons) {
        assert(props.disabled || props['aria-disabled'], 'Removing duplicate text must not enable the action');
        assert(props['aria-describedby'], 'The blocked action must retain its accessible reason');
        const descriptions = props['aria-describedby'].split(/\s+/).map(id => h.walk(tree).find(n => n.props.id === id));
        assert(descriptions.some(node => node && h.text(node).includes(message)), 'The accessible reason must resolve to its explanation');
      }
    }
    checked++;
  }
  const ResourceForms = h.module('ResourceForms.jsx').ResourceForms;
  const SystemMaintenanceControls = h.module('SystemMaintenanceControls.jsx').SystemMaintenanceControls;
  const TrialAdoptionControls = h.module('TrialAdoptionControls.jsx').TrialAdoptionControls;
  const FieldContract = h.module('FieldContract.js');
  const FieldEditor = h.module('FieldEditor.jsx').FieldEditor;
  const ProcessGroupEditor = h.module('ProcessGroupEditor.jsx').ProcessGroupEditor;
  const SystemMaintenanceRecords = h.module('SystemMaintenanceRecords.jsx').SystemMaintenanceRecords;
  const SystemMaintenanceAPI = h.module('SystemMaintenanceAPI.js');
  const SystemMaintenanceWorkspace = h.module('SystemMaintenanceWorkspace.jsx').SystemMaintenanceWorkspace;
  const APSWorkbenchTransport = h.module('shared/network/transport.js');
  const DashboardSession = h.module('DashboardSession.js');
  const WorkbenchDashboardWorkspace = h.module('DashboardWorkspace.jsx').WorkbenchDashboardWorkspace;
  const WorkbenchTerms = h.module('WorkbenchTerms.js');
  const CalibrationWorkspace = h.module('CalibrationWorkspace.jsx').CalibrationWorkspace;
  const CalibrationDetail = h.module('CalibrationDetail.jsx').CalibrationDetail;
  const APSResourceSession = h.module('shared/session/command-session.js');
  const ResourceCatalog = h.module('ResourceCatalog.jsx').ResourceCatalog;
  const DashboardContract = h.module('DashboardContract.js');
  const DashboardPanels = h.module('DashboardPanels.jsx').DashboardPanels;
  const DashboardAnalysisPanels = h.module('DashboardAnalysisPanels.jsx').DashboardAnalysisPanels;
  const DashboardHandling = h.module('DashboardHandling.jsx').DashboardHandling;
  const OutsourcingContract = h.module('OutsourcingContract.js');
  const OutsourcingSession = h.module('OutsourcingSession.js');
  const OutsourcingControls = h.module('OutsourcingControls.jsx').OutsourcingControls;
  const OutsourcingWorkspace = h.module('OutsourcingWorkspace.jsx').OutsourcingWorkspace;
  // 用户可见的错误都是 kit 统一错误对象（transport、领域契约、本机存储边界都用它）；其余错误只显示通用句。
  const kit = h.module('shared/contract/kit.js');
  // 新增依据的写票已被明确判过期（新增保存 409 后取消重开）：保存键只带一次“请先刷新”的原因。
  const createRead = { meta: { snapshot_ref: 'L'.repeat(32) }, data: { entities: [], page: { number: 1, size: 20, total: 0, pages: 1 },
    create_context: { write_token: 'C'.repeat(32), capabilities: { 'material.create': true }, blocked_reasons: [] } } };
  const staleCreate = commandStub({ phase: 'idle', locked: false, error: null, result: null, clearOutcome() {}, runRefresh: fn => fn() });
  staleCreate.ledger.reject(createRead.data.create_context.write_token);
  const createBasis = h.module('shared/session/write-basis.js');
  const CreateFormHost = props => w.React.createElement(ResourceForms, { ...props, basis: createBasis.useWriteBasis(props.command.ledger, createRead), readLatest: async () => createRead });
  once(h.render(CreateFormHost, { kind: 'material', action: 'create', command: staleCreate, refreshState: {}, onRefresh() {} }), '当前资料已变化，请先点「刷新最新资料」核对后再保存。', 1);
  once(h.render(SystemMaintenanceControls.Confirm, { action: 'create', reason: '当前操作不可用，请先刷新。' }), '当前操作不可用，请先刷新。', 1);

  const adoptionScope = { scenario_ref: h.reference(40), draft_ref: h.reference(41), task_count: 3,
    baseline: { plan_ref: h.reference(42), version: 1 } }, adoptionCalls = { inspect: 0, submit: 0, lookup: 0 };
  const adoptionSession = { saved: null, result: null, preview: null, consent: true, disabled: false,
    storageError: null, error: null, notice: '', busy: false, original: adoptionScope,
    draft: { reason: '核对完整安排', declared_operator: '经办人' }, close() {}, setConsent() {}, change() {}, finish() {}, sync() {},
    inspect() { adoptionCalls.inspect++; }, submit() { adoptionCalls.submit++; }, lookup() { adoptionCalls.lookup++; } };
  const adoptionDialog = patch => h.render(TrialAdoptionControls.Dialog,
    { session: { ...adoptionSession, ...patch }, name: '已保存试调', tasks: [] });
  const adoptionButton = (tree, label) => h.walk(tree).find(node => node.type === 'button' && visible(node) === label);
  const uncheckedAdoption = adoptionDialog({});
  once(uncheckedAdoption, '当前采用条件尚未完成预检。');
  assert(adoptionButton(uncheckedAdoption, '确认正式采用').props.disabled, 'Saving a scenario alone must not authorize adoption');
  const allowedAdoption = adoptionDialog({ preview: { ...adoptionScope, validation: { can_adopt: true, issues: [] } } });
  once(allowedAdoption, '本次采用预检已通过，请核对采用原因和经办人后确认。');
  const confirmAdoption = adoptionButton(allowedAdoption, '确认正式采用');
  assert(!confirmAdoption.props.disabled && !confirmAdoption.props['aria-disabled']);
  confirmAdoption.props.onClick({ currentTarget: {}, preventDefault() {} });
  assert.strictEqual(adoptionCalls.submit, 1, 'The existing confirmation callback remains the sole submit action');
  const rejectedAdoption = adoptionDialog({ preview: { scenario_ref: adoptionScope.scenario_ref,
    validation: { can_adopt: false, issues: [{ code: 'source_changed', message: '现场资料已变化。' }] } } });
  once(rejectedAdoption, '本次采用预检未通过，请按提示处理后重新预检。');
  assert(adoptionButton(rejectedAdoption, '确认正式采用').props.disabled);
  adoptionButton(rejectedAdoption, '重新预检').props.onClick({ currentTarget: {}, preventDefault() {} });
  assert.strictEqual(adoptionCalls.inspect, 1);
  // R9 MINOR 3 前端：采用预检弹窗按 task_ref / related_task_ref 展示具体工序身份，无 task_ref 的全局阻断原样展示。
  const anchorTaskRef = h.reference(43), relatedTaskRef = h.reference(44);
  const anchorBlockedDialog = h.render(TrialAdoptionControls.Dialog, {
    session: { ...adoptionSession, preview: { scenario_ref: adoptionScope.scenario_ref, validation: { can_adopt: false, issues: [
      { code: 'scenario_execution_anchor_outdated', task_ref: anchorTaskRef, related_task_ref: relatedTaskRef, message: '这道工序的实绩报工已变化，原锚已失效。' },
      { code: 'snapshot_stale', message: '当前计划已更新，请重新建稿。' },
    ] } } },
    name: '已保存试调',
    tasks: [
      { task_ref: anchorTaskRef, batch_id: 'B-101', sequence: 20, process_label: '精车', piece_id: 'A' },
      { task_ref: relatedTaskRef, batch_id: 'B-101', sequence: 10, process_label: '粗车', piece_id: null },
    ],
  });
  const anchorBlockedText = visible(anchorBlockedDialog);
  assert(anchorBlockedText.includes('B-101 · 20 精车（分件 A）') && anchorBlockedText.includes('这道工序的实绩报工已变化，原锚已失效。'), anchorBlockedText);
  assert(anchorBlockedText.includes('关联：B-101 · 10 粗车') && anchorBlockedText.includes('当前计划已更新，请重新建稿。'), anchorBlockedText);

  h.setStub('FieldEditorFields.jsx', () => null); // This regression concerns the form/footer ownership, not the field inputs.
  const task = { task_ref: h.reference(1), plan_ref: h.reference(2), operation_ref: h.reference(3),
    execution: { reports: [], write_context: { write_token: null, capabilities: {}, blocked_reasons: [] } } };
  const retained = { baseline: { task_ref: h.reference(4), plan_ref: task.plan_ref, report_ref: null, revision_ref: null },
    draft: FieldContract.draft(null), initialDraft: FieldContract.draft(null), suggestions: {} };
  // 生产里 FieldDetail 用本次详情读取建写入依据持有者，再连同读取里的任务一起交给编辑器。
  const { useWriteBasis } = h.module('shared/session/write-basis.js'), fieldRead = { data: { task } };
  const FieldEditorHost = props => w.React.createElement(FieldEditor, { ...props, basis: useWriteBasis(props.command.ledger, fieldRead) });
  once(h.render(FieldEditorHost, { task, retained, action: 'create', command: idle }), '原记录或任务已变化，暂存内容未写入；请取消后重新核对。', 2);
  h.setStub('FieldEditorFields.jsx', undefined);
  // 生产里 ProcessDetail 用零件详情读取建写入依据持有者，外协段编辑器经它读当前资料。
  const groupRead = { data: { operations: [], external_groups: [], workflow: { route: { state: 'confirmed' } } }, meta: { source: 'production', snapshot_ref: 'snap-1' } };
  const GroupBasis = h.module('shared/session/write-basis.js');
  const GroupEditorHost = props => w.React.createElement(ProcessGroupEditor, { ...props, basis: GroupBasis.useWriteBasis(props.command.ledger, groupRead) });
  const groupProps = { command: idle, guardOwner: 'group-guard', disabled: false, reloadingPart: false,
    subjectRetired: false, onReloadPart: async () => null, onDirty() {}, onClose() {} };
  once(h.render(GroupEditorHost, groupProps), '请先新增、修改或解除外协段。', 2);
  // A retained leave prompt follows the draft: closing a clean draft just returns, closing after an edit asks first.
  const groupUnsaved = '本次外协段修改尚未保存。', button = (tree, label) => h.walk(tree).find(node => node.type === 'button' && visible(node) === label);
  const click = node => node.props.onClick({ currentTarget: {}, preventDefault() {}, stopPropagation() {} });
  let groupClosed = 0;
  const groupEditor = h.mount(GroupEditorHost, { ...groupProps, command: { ...idle, clearRejection: () => false }, onClose: () => { groupClosed++; } });
  click(button(groupEditor.tree, '返回工时'));
  assert.strictEqual(groupClosed, 1, 'A clean draft closes without a leave prompt');
  assert(!visible(groupEditor.update()).includes(groupUnsaved), 'A clean draft has nothing unsaved to warn about');
  click(button(groupEditor.tree, '新增外协段'));
  click(button(groupEditor.update(), '返回工时'));
  assert.strictEqual(groupClosed, 1, 'An edited draft asks before leaving');
  once(groupEditor.update(), groupUnsaved);
  groupEditor.unmount();

  // A group-wide restriction is shown once; a restore-specific restriction still remains visible.
  const file = { key: '1'.repeat(64), record_kind: 'backup_file', backup_ref: h.reference(5), filename: 'backup.db', type: 'backup', status: 'available', size_bytes: 10,
    write_context: { write_token: 'f'.repeat(32) } };
  const sharedReason = '请先完成当前文件操作。', restoreReason = '这个备份暂时不能恢复，请核对文件。';
  const maintenance = { capabilities: { create: false, delete: false, restore: false, blocked_reason: sharedReason, restore_reason: restoreReason },
    rows: [file], sources: [], page: { number: 1, size: 10, total: 1, pages: 1 }, create_context: { write_token: 'c'.repeat(32) } };
  // The record lists answer at the network; SystemMaintenanceAPI.read and the transport check them.
  const maintenanceAsOf = { as_of: '2026-10-10T08:00:00' };
  let backupList = maintenance;
  const recordRoutes = { 'GET /api/workbench/v1/system/backups': () => h.route.envelope(backupList, maintenanceAsOf),
    'GET /api/workbench/v1/system/logs': () => h.route.envelope({ rows: [], sources: [], page: { number: 1, size: 10, total: 0, pages: 1 } }, maintenanceAsOf) };
  h.serve(recordRoutes);
  const defaultRecordContexts = SystemMaintenanceAPI.pageContext({}).records;
  const recordProps = { pageSize: 10, revision: 0, command: idle, active: true, onReadContext() {} };
  const backups = h.mount(SystemMaintenanceRecords, { ...recordProps, kind: 'backups', initialContext: defaultRecordContexts.backups });
  h.walk(await backups.settle()).find(node => node.type === 'tr' && node.props['data-record-kind'] === file.record_kind).props.onClick();
  const backupTree = backups.update();
  once(backupTree, sharedReason, 2); once(backupTree, restoreReason, 1);
  backups.unmount();
  const logs = h.mount(SystemMaintenanceRecords, { ...recordProps, kind: 'logs', initialContext: defaultRecordContexts.logs });
  assert(visible(await logs.settle()).includes('运行日志与操作记录'), 'The logs collection does not carry backup capabilities');
  logs.unmount();

  // MINOR-14：记录导出与备份下载绑定 request.identity 与 backup_ref；切换筛选或同快照刷新后，旧导出/下载的 busy、成功提示与 409 错误不得串入新视图，筛选校验错误独立保留。
  {
    const secondFile = { key: '2'.repeat(64), record_kind: 'backup_file', backup_ref: h.reference(6), filename: 'backup-2.db', type: 'backup', status: 'available', size_bytes: 16,
      write_context: { write_token: 'e'.repeat(32) } };
    const firstFile = { ...file, size_bytes: 16 };
    const sqliteBody = 'SQLite format 3\0';
    const csvBody = '\uFEFF来源,时间,\naps.log,2026-10-10 08:00:00,\n';
    const sameSnapshot = { ...maintenanceAsOf, snapshot_ref: 's'.repeat(32) };
    let exportAnswer = null, backupAnswer = null;
    h.serve({
      'GET /api/workbench/v1/system/logs': () => h.route.envelope({ rows: [], sources: [], page: { number: 1, size: 10, total: 0, pages: 1 } }, sameSnapshot),
      'GET /api/workbench/v1/system/logs/export/csv': () => exportAnswer(),
      'GET /api/workbench/v1/system/backups': () => h.route.envelope({ ...maintenance, capabilities: { create: true, delete: true, restore: true, blocked_reason: '', restore_reason: '' }, rows: [firstFile, secondFile], page: { number: 1, size: 10, total: 2, pages: 1 } }, sameSnapshot),
      'GET /api/workbench/v1/system/backups/*/download': () => backupAnswer(),
    });
    const csvResponse = () => h.route.file(csvBody, 'text/csv; charset=utf-8', { 'Content-Disposition': 'attachment; filename="logs.csv"' });
    const stale409 = () => h.route.json(h.route.failure('snapshot_stale', '这段清单已过期，请刷新后重导。'), 409);
    const sqliteResponse = row => h.route.file(sqliteBody, 'application/vnd.sqlite3', {
      'Content-Disposition': 'attachment; filename="' + row.filename + '"',
      'Content-Length': String(sqliteBody.length),
      'X-APS-Backup-Ref': row.backup_ref,
    });

    // 1) 日志导出：切换筛选后旧导出成功与 409 错误均不显示，且已中止的旧导出不得调用 saveBlob 落盘；同筛选刷新（复用相同 snapshot_ref）后旧导出也不串入；日期倒置校验错误独立显示。
    const origSaveBlob = APSWorkbenchTransport.saveBlob;
    const savedBlobs = [];
    APSWorkbenchTransport.saveBlob = (name, blob) => { savedBlobs.push(name); return origSaveBlob.call(APSWorkbenchTransport, name, blob); };
    try {
    const ownedLogs = h.mount(SystemMaintenanceRecords, { ...recordProps, kind: 'logs', initialContext: defaultRecordContexts.logs });
    let logTree = await ownedLogs.settle();
    let pendingCsv = h.route.deferred();
    exportAnswer = () => pendingCsv.promise;
    const exportCsvBtn = tree => button(tree, '导出这段日志 CSV');
    const refreshBtn = tree => h.walk(tree).find(node => node.type === 'button' && node.props['aria-label'] === '刷新清单');
    const searchInput = tree => h.walk(tree).find(node => node.type === 'input' && node.props['aria-label'] === '搜索维护记录');
    const filterForm = tree => h.walk(tree).find(node => node.type === 'form' && node.props.className === 'sm-filters');
    click(exportCsvBtn(logTree));
    logTree = ownedLogs.update();
    assert.strictEqual(exportCsvBtn(logTree).props['aria-busy'], true, '日志导出进行中按钮显示 busy');
    searchInput(logTree).props.onChange({ target: { value: '错误' } });
    logTree = ownedLogs.update();
    filterForm(logTree).props.onSubmit({ preventDefault() {} });
    logTree = await ownedLogs.settle();
    assert.strictEqual(exportCsvBtn(logTree).props['aria-busy'], undefined, '切换筛选后旧导出的 busy 立即解除');
    pendingCsv.resolve(csvResponse());
    logTree = await ownedLogs.settle();
    assert(!visible(logTree).includes('已生成并交给浏览器下载'), '切换筛选后旧导出的成功提示不得串入新筛选');
    assert.strictEqual(savedBlobs.length, 0, '切换筛选中止的旧日志导出不得落盘');

    // 失活页签（active: false）同样中止在途日志导出并阻止落盘。
    pendingCsv = h.route.deferred();
    exportAnswer = () => pendingCsv.promise;
    click(exportCsvBtn(logTree));
    logTree = ownedLogs.update();
    ownedLogs.render({ ...recordProps, kind: 'logs', active: false, initialContext: defaultRecordContexts.logs });
    await ownedLogs.settle();
    pendingCsv.resolve(csvResponse());
    await ownedLogs.settle();
    assert.strictEqual(savedBlobs.length, 0, '失活页签中止的旧日志导出不得落盘');
    ownedLogs.render({ ...recordProps, kind: 'logs', active: true, initialContext: defaultRecordContexts.logs });
    logTree = await ownedLogs.settle();

    // 同筛选直接刷新（返回相同 snapshot_ref）时，旧导出的 409 错误与成功提示同样不得串入新读取。
    pendingCsv = h.route.deferred();
    exportAnswer = () => pendingCsv.promise;
    click(exportCsvBtn(logTree));
    logTree = ownedLogs.update();
    assert.strictEqual(exportCsvBtn(logTree).props['aria-busy'], true);
    click(refreshBtn(logTree));
    logTree = await ownedLogs.settle();
    assert.strictEqual(exportCsvBtn(logTree).props['aria-busy'], undefined, '同筛选刷新（即使同 snapshot_ref）后旧导出 busy 立即解除');
    pendingCsv.resolve(stale409());
    logTree = await ownedLogs.settle();
    assert(!visible(logTree).includes('这段清单已过期'), '同快照刷新后旧导出的 409 错误不得串入当前读取');

    // MINOR-3：筛选日期校验错误与导出错误/提示独立显示，发起导出不清除草稿筛选错误，导出失败时两条错误同时可见。
    const dateInput = (tree, label) => h.walk(tree).find(node => node.type === 'input' && node.props['aria-label'] === label);
    dateInput(logTree, '开始日期').props.onChange({ target: { value: '2026-10-12' } });
    logTree = ownedLogs.update();
    dateInput(logTree, '结束日期').props.onChange({ target: { value: '2026-10-10' } });
    logTree = ownedLogs.update();
    filterForm(logTree).props.onSubmit({ preventDefault() {} });
    logTree = ownedLogs.update();
    once(logTree, '开始日期不能晚于结束日期。');
    pendingCsv = h.route.deferred();
    exportAnswer = () => pendingCsv.promise;
    click(exportCsvBtn(logTree));
    logTree = ownedLogs.update();
    once(logTree, '开始日期不能晚于结束日期。');
    pendingCsv.resolve(stale409());
    logTree = await ownedLogs.settle();
    once(logTree, '开始日期不能晚于结束日期。');
    once(logTree, '这段清单已过期，请刷新后重导。');
    ownedLogs.unmount();

    // 2) 备份下载：额外绑定 backup_ref；切换选中备份或同快照刷新后，旧下载的 busy、成功提示与 409 错误均不串入。
    const ownedBackups = h.mount(SystemMaintenanceRecords, { ...recordProps, kind: 'backups', initialContext: defaultRecordContexts.backups });
    let bkTree = await ownedBackups.settle();
    const rowsOf = tree => h.walk(tree).filter(node => node.type === 'tr' && node.props['data-record-kind'] === 'backup_file');
    rowsOf(bkTree)[0].props.onClick();
    bkTree = ownedBackups.update();
    let pendingBk = h.route.deferred();
    backupAnswer = () => pendingBk.promise;
    click(button(bkTree, '下载备份'));
    bkTree = ownedBackups.update();
    assert.strictEqual(button(bkTree, '下载备份').props['aria-busy'], true);
    rowsOf(bkTree)[1].props.onClick();
    bkTree = ownedBackups.update();
    assert.strictEqual(button(bkTree, '下载备份').props['aria-busy'], undefined, '切换另一备份文件后旧下载 busy 不串入');
    pendingBk.resolve(sqliteResponse(firstFile));
    bkTree = await ownedBackups.settle();
    assert(!visible(bkTree).includes('已生成并交给浏览器下载：backup.db'), '切换备份文件后旧备份下载提示不得串入');
    assert.strictEqual(savedBlobs.length, 0, '切换备份文件后已中止的旧备份下载不得落盘');

    // 同快照刷新后，旧备份下载的 409 错误不得串入。
    pendingBk = h.route.deferred();
    backupAnswer = () => pendingBk.promise;
    click(button(bkTree, '下载备份'));
    bkTree = ownedBackups.update();
    click(refreshBtn(bkTree));
    bkTree = await ownedBackups.settle();
    rowsOf(bkTree)[1].props.onClick();
    bkTree = ownedBackups.update();
    pendingBk.resolve(stale409());
    bkTree = await ownedBackups.settle();
    assert(!visible(bkTree).includes('这段清单已过期'), '同快照刷新并重选同一备份后，旧下载 409 错误不得串入新读取');
    ownedBackups.unmount();
    } finally {
      APSWorkbenchTransport.saveBlob = origSaveBlob;
    }
  }

  // A failed status read stays in system management; only a real stop or pending restore takes over the page.
  const readyHost = { state: 'ready', request_key: null, restart_required: false, automatic_resume: false,
    operations_available: true, result_source: 'external_maintenance_journal', references: 'reload_from_database_after_process_restart' };
  // The maintenance host, its journal and the restore command answer at the network the way the external maintenance journal does;
  // the shipped SystemMaintenanceAPI, SystemRestoreStatus and transport check every answer. Each query takes the next queued answer
  // (a thunk returning a body, a Response or a promise); with nothing queued the host is ready and the journal has no record.
  // Production mounts always pass revision, record contexts and the change/suspension callbacks.
  const M = SystemMaintenanceAPI, journal = data => ({ ok: true, schema_version: 1, data, meta: { source: 'production', result_source: 'external_maintenance_journal' } });
  const hostAnswer = value => journal({ kind: 'restore_host', host: value }), statusMessage = '维护状态接口未连接，请重新查询。';
  const statusFailure = () => h.route.json(h.route.failure('maintenance_status_unavailable', statusMessage, { retryable: true }), 503);
  let hostAnswers = [], jobAnswers = [], commandAnswers = [], overviewAnswers = [];
  const next = (queue, fallback) => (queue.length ? queue.shift() : fallback)();
  // 系统管理页（SystemLive）的本机状态：维护状态确认就绪后才解除暂停开始读取。
  const SystemLive = h.module('SystemLive.jsx').SystemLive;
  const livePayload = { database: { state: 'available' },
    backups: { state: 'available', count: 0, message: '' }, logs: { state: 'available', operation_record_count: 0, message: '' },
    config: { state: 'available', values: null, message: '' }, maintenance: { jobs: [] } };
  const liveProps = { boot: { overview_url: '/api/workbench/v1/system/overview', instance_label: '本机实例' }, theme: 'light', initialContext: {} };
  const maintenanceCalls = h.serve({ ...recordRoutes,
    'GET /api/workbench/v1/system/overview': () => next(overviewAnswers, () => h.route.envelope(livePayload, maintenanceAsOf)),
    'GET /api/workbench/v1/system/restore-host': () => next(hostAnswers, () => hostAnswer(readyHost)),
    'GET /api/workbench/v1/system/jobs/*': call => next(jobAnswers, () => journal({ kind: 'not_recorded', message: '尚未记录该维护编号：' + call.path.split('/').at(-1) })),
    'POST /api/workbench/v1/system/backups/restore': () => next(commandAnswers, () => { throw new Error('Unexpected restore command'); }),
    'POST /api/workbench/v1/system/backups/create': () => next(commandAnswers, () => { throw new Error('Unexpected create command'); }) });
  const queries = path => maintenanceCalls.calls.filter(call => call.path === '/api/workbench/v1/system/' + path).length;
  const originalCrypto = w.crypto;
  w.crypto = { getRandomValues: bytes => bytes.fill(34) };
  const workspaceProps = { theme: 'light', onSetTheme: () => {}, pageSize: 10, revision: 0, recordContexts: M.pageContext({}).records, onChanged() {}, onReadSuspendedChange() {}, onRecordContext() {}, children: '系统概况内容' };
  function MaintenanceHost(props) {
    const [changes, bump] = w.React.useReducer(value => value + 1, 0);
    return w.React.createElement(SystemMaintenanceWorkspace, {
      ...props,
      revision: props.revision + changes,
      onChanged() { bump(); props.onChanged(); },
    });
  }
  async function maintenancePage({ tab = 'overview', onChanged = workspaceProps.onChanged } = {}) {
    const page = h.mount(MaintenanceHost, { ...workspaceProps, tab, onChanged });
    await page.settle();
    return page;
  }
  const restoreScreen = tree => h.walk(tree).find(node => node.props['data-restore-maintenance'] === 'warm');
  const statusError = tree => h.walk(tree).find(node => node.props['data-system-status-error']);
  hostAnswers = [statusFailure];
  const failedPage = await maintenancePage(), failedStatus = failedPage.tree;
  assert(!restoreScreen(failedStatus), 'A normal status-query error must not open the full-screen restore panel');
  const inlineStatus = statusError(failedStatus);
  assert(inlineStatus && visible(inlineStatus).includes(statusMessage), 'The local error retains its concrete cause');
  assert(h.walk(inlineStatus).some(node => node.type === 'a' && node.props.href === '/workbench?view=dashboard'
    && visible(node) === '返回工作台'), 'Status-query failure must keep a working navigation exit');
  const retryStatus = button(inlineStatus, '重新查询');
  assert(retryStatus, 'Status-query failure retains a local recovery action');
  const hostQueriesBeforeRetry = queries('restore-host');
  await click(retryStatus);
  assert.strictEqual(queries('restore-host') - hostQueriesBeforeRetry, 1);
  const recoveredStatus = await failedPage.settle();
  assert(!restoreScreen(recoveredStatus) && visible(recoveredStatus).includes('系统概况内容'), 'A successful recheck reopens the ordinary system view');
  failedPage.unmount();
  // 浏览器连不上本机服务时，状态查询显示 transport 的中文说明，浏览器的英文原文不上屏。
  assert.strictEqual('modes' in APSWorkbenchTransport, false, 'R3-OD14a: transport does not expose test-only modes');
  hostAnswers = [() => { throw new TypeError('Failed to fetch'); }];
  const unreachablePage = await maintenancePage(), unreachable = unreachablePage.tree;
  assert(visible(statusError(unreachable)).includes('无法连接本机服务，请确认软件仍在运行后刷新页面核对最新状态。'));
  assert(!visible(unreachable).includes('Failed to fetch'), 'An internal status error never shows its English text');
  unreachablePage.unmount();

  backupList = { ...maintenance, capabilities: { create: true, delete: true, restore: true, blocked_reason: '', restore_reason: '' } };
  hostAnswers = [() => hostAnswer({ ...readyHost, operations_available: false })];
  const busyPage = await maintenancePage({ tab: 'backups' }), busyMaintenance = busyPage.tree;
  assert(!restoreScreen(busyMaintenance), 'Temporary unavailability of file operations is not a restore');
  const createBackup = button(busyMaintenance, '新增备份');
  assert(createBackup && (createBackup.props.disabled || createBackup.props['aria-disabled']), 'Unavailable file operations stay blocked');
  assert.strictEqual(createBackup.props['data-wb-disabled-reason'], '当前维护操作暂不可用，请重新查询状态。', 'Disabled operations explain the actual host restriction');
  const retryMaintenance = button(busyMaintenance, '重新查询维护状态');
  assert(retryMaintenance, 'A temporary maintenance lock must offer a host recheck');
  await click(retryMaintenance);
  const recoveredCreate = button(await busyPage.settle(), '新增备份');
  assert(recoveredCreate && !recoveredCreate.props.disabled && !recoveredCreate.props['aria-disabled'], 'Rechecking a released maintenance lock enables operations');
  busyPage.unmount(); backupList = maintenance;

  // A host that already stopped for a restore keeps the full-screen maintenance panel and auto-fetches host.job_ref.
  const stoppedJobRef = '2'.repeat(32);
  const stoppedOp = { job_ref: stoppedJobRef, action: 'restore', state: 'succeeded', terminal: true, code: 'restored',
    message: '数据库已恢复完成，请关闭并重启软件。', filename: 'backup.db', protection_filename: 'before.db',
    database_origin: 'selected_backup', audit_persisted: true, updated_at: '2026-10-10T08:05:00',
    history: [{ state: 'succeeded', time: '2026-10-10T08:05:00' }],
    source_verification: { target: 'verified', protection: 'verified', sqlite_integrity: 'passed' } };
  const stoppedHost = { ...readyHost, state: 'restart_required', restart_required: true, operations_available: false, job_ref: stoppedJobRef };
  hostAnswers = [() => hostAnswer(stoppedHost)];
  jobAnswers = [() => journal({ kind: 'file_operation', operation: stoppedOp })];
  const stoppedPage = await maintenancePage(), stopped = stoppedPage.tree, screen = restoreScreen(stopped);
  assert(screen, 'A stopped host must show the maintenance screen');
  assert(!visible(stopped).includes('系统概况内容'));
  assert(visible(screen).includes('维护已结束，请重启整个软件') && visible(screen).includes('backup.db'),
    'inspectHost auto-fetches host.job_ref and fills confirmed restore result');
  assert(h.walk(screen).some(node => node.type === 'a' && node.props.href === '/workbench?view=dashboard'
    && visible(node) === '重新检查启动状态'), 'A real restore offers a restart-state check');
  // Clicking 「重新查询状态」 refreshes host and re-fetches host.job_ref.
  hostAnswers = [() => hostAnswer(stoppedHost)];
  jobAnswers = [() => journal({ kind: 'file_operation', operation: { ...stoppedOp, message: '刷新确认已完成。' } })];
  const jobQueriesBefore = queries('jobs/' + stoppedJobRef);
  click(button(screen, '重新查询状态'));
  const refreshedScreen = restoreScreen(await stoppedPage.settle());
  assert.strictEqual(queries('jobs/' + stoppedJobRef) - jobQueriesBefore, 1, '重新查询状态 fetches current host.job_ref');
  assert(visible(refreshedScreen).includes('刷新确认已完成。'));
  stoppedPage.unmount();

  // Page refresh rechecks the host; an unchanged render does not requery.
  const refreshPage = await maintenancePage(), afterMount = queries('restore-host');
  refreshPage.render({ ...workspaceProps, tab: 'overview', revision: 0 }); await refreshPage.settle();
  assert.strictEqual(queries('restore-host'), afterMount, 'An unchanged render must not requery maintenance status');
  refreshPage.render({ ...workspaceProps, tab: 'overview', revision: 1 }); await refreshPage.settle();
  assert.strictEqual(queries('restore-host') - afterMount, 1, 'A page refresh must requery maintenance status');
  refreshPage.unmount();

  // Two rechecks race: the earlier failure answers last and must not overwrite the later success.
  hostAnswers = [statusFailure];
  const racingPage = await maintenancePage(), racingAnswers = [];
  const heldHost = () => { const answer = h.route.deferred(); racingAnswers.push(answer); return answer.promise; };
  hostAnswers = [heldHost, heldHost];
  const retryRacing = button(statusError(racingPage.tree), '重新查询');
  const olderRead = click(retryRacing), newerRead = click(retryRacing);
  await racingPage.settle(); assert.strictEqual(racingAnswers.length, 2);
  racingAnswers[1].resolve(hostAnswer(readyHost)); await newerRead; await racingPage.settle();
  racingAnswers[0].resolve(statusFailure()); await olderRead;
  const latestHost = await racingPage.settle();
  assert(!statusError(latestHost), 'An earlier failed host query must not overwrite a later successful refresh');
  assert(visible(latestHost).includes('系统概况内容') && !visible(latestHost).includes('正在查询维护状态…'));
  racingPage.unmount();
  w.crypto = originalCrypto;
  w.fetch = () => { throw new Error('Unexpected network request'); };

  // 系统管理页自己的两处失败提示同样只经 WorkbenchError：本机状态读取的错误经 transport 都是 kit 错误对象，原文上屏；
  // 页面诊断导出时浏览器抛的异常不是 kit 错误对象，只显示中文兜底句，原文进折叠区。
  // 维护状态与本机状态都在网络层作答：维护状态确认就绪后，本机状态才解除暂停开始读取。
  const liveReadFailure = '本机状态接口未连接，请重试。';
  h.serve({ 'GET /api/workbench/v1/system/restore-host': () => hostAnswer(readyHost),
    'GET /api/workbench/v1/system/overview': () => next(overviewAnswers, () => h.route.envelope(livePayload, maintenanceAsOf)) });
  const folded = (tree, raw) => h.walk(tree).some(node => node.type === 'code' && h.text(node) === raw);
  overviewAnswers = [() => h.route.json(h.route.failure('storage_failure', liveReadFailure), 503)];
  const failedLive = h.mount(SystemLive, liveProps);
  once(await failedLive.settle(), liveReadFailure);
  failedLive.unmount();
  const live = h.mount(SystemLive, liveProps), exportButton = button(await live.settle(), '导出页面诊断');
  assert(exportButton && !exportButton.props.disabled);
  // 浏览器拒绝下载：把下载链接放进页面时抛 DOMException，不是 kit 错误对象。
  const originalCreate = w.document.createElement, originalBody = w.document.body;
  w.document.createElement = () => ({ click() {}, remove() {} });
  w.document.body = { ...originalBody, appendChild() { throw new DOMException('The operation is insecure.', 'SecurityError'); } };
  try { click(exportButton); } finally { w.document.createElement = originalCreate; w.document.body = originalBody; }
  const refusedExport = live.update();
  once(refusedExport, '页面诊断导出失败，请重试。');
  assert(!visible(refusedExport).includes('The operation is insecure.') && folded(refusedExport, 'The operation is insecure.'), 'The browser export error stays in the folded details');
  live.unmount();

  const stale = WorkbenchTerms.outcomes.stale;
  // The duty board's own read fails at the network; its error box owns the backend reason.
  h.serve({ 'GET /api/workbench/v1/dashboard': () => h.route.json(h.route.failure('dashboard_unavailable', '值班台读取失败，请刷新重试。'), 503) });
  const failedBoard = h.mount(WorkbenchDashboardWorkspace, { initialContext: {} });
  once(await failedBoard.settle(), '值班台读取失败，请刷新重试。');
  failedBoard.unmount();
  h.setStub('CalibrationAdoptionAction.jsx', () => null);
  // A stale export of the selected record: only the stale notice with its keep-selection explanation shows, and the
  // detail keeps its recovery action. The list, the selected detail and the export answer at the network.
  const calibrationSnapshot = 'c'.repeat(32), selectedRecord = h.reference(1), calibrationAsOf = { snapshot_ref: calibrationSnapshot, as_of: '2026-10-10T08:00:00' };
  const suggestion = { template_operation_ref: selectedRecord, part_no: 'P-01', sequence: 10, operation_label: '车削', old_unit_hours: 1, suggested_unit_hours: null,
    sample_count: 0, candidate_count: 0, sample_refs: [], exclusion_reasons: [] };
  h.serve({ 'GET /api/workbench/v1/calibration': () => h.route.envelope({
      summary: { total: 1, over_20_percent: 0, suggested: 0, insufficient_data: 1 }, items: [], page: { number: 1, size: 20, pages: 1, total: 1 },
      source_constraints: [], exports: { formats: ['csv', 'xlsx'] } }, calibrationAsOf),
    'GET /api/workbench/v1/calibration/export': () => h.route.json(h.route.failure('snapshot_stale', stale), 409),
    'GET /api/workbench/v1/calibration/*': () => h.route.envelope({ suggestion, samples: [] }, calibrationAsOf) });
  const calibration = h.mount(CalibrationWorkspace, { initialContext: { selected: selectedRecord } });
  click(button(await calibration.settle(), '导出全部筛选'));
  const staleTree = await calibration.settle();
  once(staleTree, stale);
  assert(visible(staleTree).includes('刷新所选记录'), 'The detail must retain its recovery action');
  calibration.unmount();
  once(h.render(CalibrationDetail, { selected: h.reference(1), error: kit.failure('历史报工与归档不一致，请核对来源后刷新。'), stale: true }),
    '历史报工与归档不一致，请核对来源后刷新。');
  // 展开的完工记录里，逐次报工的「报工来源」取报工来源词表的中文叫法，不外显原码。
  const calibrationReport = { report_ref: h.reference(3), report_no: 'R-01', operation_ref: h.reference(2), recorded_against_task_ref: h.reference(4),
    recorded_against_plan_ref: h.reference(5), source: 'excel', actual_start: '2026-10-09T07:59:55', actual_end: null, completed_quantity: 2,
    effective_processing_hours: 2, actual_machine_ref: h.reference(9), actual_operator_ref: h.reference(7), remark: '', recorded_at: '2026-10-09T10:05:00',
    revision_ref: h.reference(10), local_operator: '张三', declared_operator: '', revision_count: 2, correction_history: [
      { revision_ref: h.reference(8), previous_revision_ref: null, action: 'create', before: null, reason: null, local_operator: '张三', declared_operator: '',
        recorded_at: '2026-10-09T10:05:00', receipt_ref: 'c'.repeat(32),
        after: { actual_start: '2026-10-09T08:00:00', actual_end: '2026-10-09T10:00:00', completed_quantity: 2, effective_processing_hours: 1.2345,
          actual_machine_ref: h.reference(6), actual_operator_ref: h.reference(7), remark: '' } },
      { revision_ref: h.reference(10), previous_revision_ref: h.reference(8), action: 'correct', reason: '按工单更正', local_operator: '张三', declared_operator: '',
        recorded_at: '2026-10-09T10:20:00', receipt_ref: 'd'.repeat(32),
        before: { actual_start: '2026-10-09T08:00:00', actual_end: '2026-10-09T10:00:00', completed_quantity: 2, effective_processing_hours: 1.2345,
          actual_machine_ref: h.reference(6), actual_operator_ref: h.reference(7), remark: '' },
        after: { actual_start: '2026-10-09T07:59:55', actual_end: null, completed_quantity: 2, effective_processing_hours: 2,
          actual_machine_ref: h.reference(9), actual_operator_ref: h.reference(7), remark: '' } }] };
  const calibrationSample = { sample_ref: h.reference(2), selected: false, template_operation_ref: null, template_revision: null, batch_code: 'B-01', operation_code: 'OP-10',
    execution_operation_ref: h.reference(2), lineage_evidence_ref: null, sample_revision: 's'.repeat(32), confirmed_finish: null, completed_quantity: 2,
    unknown_record_count: 0, effective_processing_hours: 2, unit_hours: 1, exclusion_reasons: [], data_gaps: [], reports: [calibrationReport] };
  const calibrationTree = h.render(CalibrationDetail, { selected: selectedRecord, sampleRef: calibrationSample.sample_ref, onSample() {}, onClose() {}, onRefresh() {},
    result: { data: { suggestion, samples: [calibrationSample] } } });
  const sourceRow = h.walk(calibrationTree).find(n => n.type === 'div' && Array.isArray(n.children) && n.children[0]?.type === 'dt' && n.children[0].children === '报工来源');
  assert.strictEqual(h.text(sourceRow.children[1]), 'Excel 导入', '报工来源取词表的中文叫法，不外显原码');
  // 更正前后值与报工导出同字：时刻空格写法保留秒、清空的时刻写“未知”、工时原精度无单位、空备注原样；新建记录写“新增，无原值”。
  const revisionRows = h.walk(calibrationTree).filter(n => n.type === 'table' && n.props['aria-label'] === '更正前后值')
    .map(table => h.walk(table).filter(n => n.type === 'tr' && h.walk(n.children).some(c => c.type === 'td'))
      .map(tr => h.walk(tr.children).filter(c => c.type === 'th' || c.type === 'td').map(h.text)));
  assert.deepEqual(revisionRows, [
    [['实际开工', '新增，无原值', '2026-10-09 08:00:00'], ['本次结束', '新增，无原值', '2026-10-09 10:00:00'], ['完成数量', '新增，无原值', '2'],
      ['有效加工工时（小时）', '新增，无原值', '1.2345'], ['备注', '新增，无原值', '']],
    [['实际开工', '2026-10-09 08:00:00', '2026-10-09 07:59:55'], ['本次结束', '2026-10-09 10:00:00', '未知'], ['完成数量', '2', '2'],
      ['有效加工工时（小时）', '1.2345', '2'], ['备注', '', '']]], '校准详情的更正前后值与报工导出同字');
  // 当前报工各项：没填的结束时间与备注写“未填写”；有值的时刻保留秒、数量与工时照原精度写。
  const currentReportRefs = h.walk(calibrationTree).filter(n => n.type === 'dl' && n.props.className === 'ca-refs')
    .map(dl => h.walk(dl.children).filter(c => c.type === 'dt' || c.type === 'dd').map(h.text)).find(cells => cells[0] === '实际开工');
  assert.deepEqual(currentReportRefs, ['实际开工', '2026-10-09 07:59:55', '本次结束', '未填写', '完成数量', '2',
    '有效加工工时（小时）', '2', '备注', '未填写'], '校准详情的当前报工：没填的项写“未填写”');
  // 同一条报工的折叠栏标题与展开后同一说法：三项都带项名，没填的结束时间写“未填写”；有值的数量写原整数、工时最多三位带单位。
  const reportSummary = h.walk(calibrationTree).filter(n => n.type === 'summary').map(h.text).find(text => text.startsWith('报工 · '));
  assert.strictEqual(reportSummary, '报工 · 结束 未填写 · 数量 2 · 工时 2 小时', '校准详情报工标题：三项都带项名，没填的结束时间写“未填写”');
  // 实际甘特的宽色块：没填完成数量写“未填写”、不拼“件”，有效工时照两位带单位写。
  const ganttReport = { report_ref: h.reference(11), report_no: 'RG-01', actual_start: '2026-10-09T08:00:00', actual_end: '2026-10-09T10:00:00',
    completed_quantity: null, effective_processing_hours: 1.5, actual_machine_ref: null, actual_operator_ref: null, remark: '' };
  const ganttItem = { task: { task_ref: h.reference(12), batch_id: 'B-01', sequence: 10, process_label: '车削', piece_id: null, quantity: 2, batch_quantity: 2,
      start: '2026-10-09T08:00:00', end: '2026-10-09T10:00:00', machine_ref: null, operator_ref: null },
    deviation: { complete: false, finish_late: false, unclosed: false },
    execution: { execution_state: 'partial', known_completed_quantity: 0, remaining_quantity: 2, confirmed_finish: null, data_gaps: [], reports: [ganttReport] } };
  const ganttStart = Date.parse('2026-10-09T08:00:00Z'), ganttEnd = Date.parse('2026-10-09T10:00:00Z');
  const ganttMark = { key: ganttReport.report_ref, kind: 'actual', report: ganttReport, start: ganttStart, end: ganttEnd, y: 0, height: 24 };
  // 经公开的实际甘特行渲染批次视图下的一条实际报工行，色块占满 400 宽的可视区。
  const ganttRow = { key: 'B-01:' + ganttItem.task.task_ref + ':0', kind: 'actual', item: ganttItem, reports: [ganttReport], baseline: false,
    track: 1, trackCount: 1, planEnd: ganttEnd, marks: [ganttMark], top: 0, height: 88 };
  const ganttTree = h.render(h.module('ActualGanttRows.jsx').ActualGanttRows, { model: { start: ganttStart, end: ganttEnd, asOf: ganttEnd, labels: new Map(), rows: [ganttRow] },
    view: { mode: 'batch', collapsed: {}, selected: null }, width: 400, viewport: 400, left: 0, top: 0, height: 400, labelWidth: 240, dense: false,
    active: { critical: new Set(), related: new Set(), target: null }, onSelect() {}, onHover() {}, onChainTarget() {}, patch() {} });
  const ganttBar = h.walk(ganttTree).find(n => n.type === 'button' && n.props['data-actual-mark'] === 'actual');
  const ganttFace = h.walk(ganttBar).filter(n => n.type === 'span').map(h.text);
  assert(ganttFace.includes('未填写 · 1.50 小时') && !ganttFace.some(text => text.includes('未知')), JSON.stringify(ganttFace));
  h.setStub('CalibrationAdoptionAction.jsx', undefined);

  // A committed:false 409 from the real ResourceCalendar host + CalendarDayDialog submit keeps a single visible stale notice and recovery action.
  const ResourceCalendar = h.module('ResourceCalendar.jsx').ResourceCalendar;
  w.crypto = { getRandomValues: values => { values.fill(1); return values; } };
  const dayPeriods = [{ start: '08:00', end: '16:00', day_offset: 0 }];
  const day = { date: '2026-10-10', day: 10, weekday: 5, is_weekend: true, is_today: false, explicit: false, calendar_ref: null, entity: null, stored: null, default_periods: dayPeriods,
    write_context: { write_token: 't'.repeat(32), capabilities: { 'calendar.upsert': true, 'calendar.delete': true }, blocked_reasons: [] },
    fields: { type: 'work', hours: 8, eff: 100, allowNormal: 'yes', allowUrgent: 'yes', note: '', periods: dayPeriods },
    effective: { is_working: true, window_start: '2026-10-10T08:00:00', window_end: '2026-10-10T16:00:00', periods: dayPeriods } };
  const calendarMonthPayload = {
    year: 2026, month: 10, as_of: '2026-10-10T08:00:00', time_basis: 'factory_local', previous_month: null, next_month: null,
    default_periods: dayPeriods, stats: { work_days: 1, configured: 0, overrides: 0, weekend_rest: 0 }, days: [day]
  };
  h.serve({
    'GET /api/workbench/v1/calendar/month': () => h.route.envelope(calendarMonthPayload),
    'POST /api/workbench/v1/calendar/upsert': () => h.route.json(h.route.failure('stale_write', stale), 409)
  });
  const calendarMount = h.mount(ResourceCalendar, {
    admittedContext: { source: 'production', kind: 'calendar', month: '2026-10' },
    summaryState: { loading: false, error: null, result: null, reload() {} },
    onCommitted() {}, onOpenFile() {}
  });
  let calTree = await calendarMount.settle();
  click(h.walk(calTree).find(node => node.props && node.props['data-calendar-date'] === '2026-10-10'));
  calTree = await calendarMount.settle();
  await h.walk(calTree).find(node => node.type === 'form').props.onSubmit({ preventDefault() {} });
  const staleCalendar = await calendarMount.settle();
  const staleDialog = h.walk(staleCalendar).find(node => node.props && node.props.role === 'dialog');
  once(staleDialog, stale, 1);
  assert(visible(staleDialog).includes(WorkbenchTerms.refresh_latest), 'A stale calendar must retain its refresh action');
  calendarMount.unmount();

  // A rejected catalog save: the stale answer sends the editor to review, the save action carries the stale reason once and the
  // refresh action stays. The list with its create context and the save answer at the network.
  const catalogList = { entities: [], page: { number: 1, size: 20, total: 0, pages: 1 },
    create_context: { write_token: 'fixture', capabilities: { 'machine_group.create': true }, blocked_reasons: [] } };
  h.serve({ 'GET /api/workbench/v1/entities/machine_group': () => h.route.envelope(catalogList),
    'POST /api/workbench/v1/entities/machine_group/create': () => h.route.json(h.route.failure('stale_write', stale), 409) });
  const catalog = h.mount(ResourceCatalog, { kind: 'machine_group', onClose() {} });
  click(button(await catalog.settle(), '新增设备组'));
  const catalogField = (tree, label) => h.walk(tree).find(node => ['input', 'select'].includes(node.type) && node.props['aria-label'] === label);
  catalogField(await catalog.settle(), '编号').props.onChange({ target: { value: 'G-01' } });
  catalogField(catalog.update(), '名称').props.onChange({ target: { value: '一号设备组' } });
  catalogField(catalog.update(), '状态').props.onChange({ target: { value: 'active' } });
  await h.walk(catalog.update()).find(node => node.type === 'form').props.onSubmit({ preventDefault() {} });
  const staleCatalog = await catalog.settle();
  once(staleCatalog, stale, 1);
  assert(visible(staleCatalog).includes(WorkbenchTerms.refresh_latest), 'A stale catalog must retain its refresh action');
  catalog.unmount();

  // Match the production DTO source relationships, then validate them through the shipped API contract.
  // An inactive batch identity makes all three plan categories unavailable; material and run/outsourcing
  // catalogs retain their independent sources (analysis_projection.py / catalogs.py / external.py).
  const planIssue = { code: 'identity_missing', message: '批次编号缺失，无法评估交付风险。请到批次管理核对。' };
  const materialIssue = { code: 'identity_missing', message: '来源关联资料缺失，暂时无法评估，请联系维护人员核对。' };
  const candidateIssue = { code: 'run_result_inconsistent', message: '排产记录、提交结果和候选方案的条数对不上，这里不返回结果。请刷新重试；仍不行请联系维护人员。' };
  const summary = (state = 'no_data', issues = []) => ({ state, risk_count: state === 'unavailable' ? null : 0,
    known_risk_count: 0, unknown_count: 0, closed_count: 0, handling_count: 0, issues, evaluation_gaps: [] });
  function dashboardFixture() {
    const categories = Object.fromEntries(Object.keys(DashboardContract.categories).filter(key => key !== 'all').map(key => [key, summary()]));
    for (const key of ['delivery', 'actual', 'downtime']) categories[key] = summary('unavailable', [planIssue]);
    categories.material = summary('unavailable', [materialIssue]); categories.candidate.risk_count = null;
    Object.assign(categories.external, { kind: 'outsourcing_receipts', tracking_basis: 'manual_receipt_facts',
      ...Object.fromEntries(['receipt_count', 'current_receipt_count', 'awaiting_return_count', 'overdue_count', 'returned_count',
        'awaiting_confirmation_count', 'unregistered_count', 'source_gap_count'].map(key => [key, 0])),
      entry: { view: 'outsourcing', target: '/api/workbench/v1/outsourcing/receipts', enabled: true } });
    const asOf = '2026-10-10T08:00:00';
    return { ok: true, schema_version: 1, warnings: [], meta: { request_ref: '1'.repeat(32), snapshot_ref: 'S'.repeat(32), source: 'production', time_basis: 'factory_local', as_of: asOf },
      data: { as_of: asOf, plan: null, items: [], categories, page: { number: 1, size: 20, total: 0, pages: 1 },
        candidate_catalog: { state: 'no_data', selection: null, run_count: 0, runs: [], issues: [], page: { has_more: false } }, analysis_error: null,
        analysis: { plan: null, state: 'unavailable', time_scope: null, resource_common: null, tasks: [], resources: [], downtimes: [], overlaps: [], deliveries: [], execution: [],
          issues: [planIssue], as_of: asOf, basis: 'current_official_plan_and_readiness_sources',
          pending: { state: 'unavailable', count: null, known_count: 0, items: [], issues: [materialIssue], basis: 'unplanned_unreported_batches' },
          pressure: { state: 'unavailable', count: null, known_count: 0, resource_count: 0, threshold: 0.9, unknown_resources: 0, zero_capacity_resources: 0,
            basis: 'same_range_daily_peak_available_occupancy' } } } };
  }
  function analysisPage(source, section, resourceRef) {
    const analysis = JSON.parse(JSON.stringify(source));
    const totals = Object.fromEntries(['tasks', 'resources', 'downtimes', 'overlaps', 'deliveries', 'execution'].map(key => [key, source[key].length]));
    totals.pending = source.pending.known_count;
    const resource = source.resources.find(row => row.resource_ref === resourceRef);
    totals.resource_days = resource ? resource.days.length : 0;
    const key = { delivery: 'deliveries', actual: 'execution', material: 'pending', pressure: 'resources', timeline: 'tasks', resource_days: 'resource_days' }[section];
    const total = key ? totals[key] : section === 'downtime' ? Math.max(totals.downtimes, totals.overlaps) : 0;
    analysis.pagination = { section, number: 1, size: 20, total, pages: Math.max(1, Math.ceil(total / 20)), totals };
    const allowed = { tasks: ['timeline', 'actual', 'downtime'], resources: ['pressure', 'resource_days'], downtimes: ['downtime'], overlaps: ['downtime'], deliveries: ['delivery', 'timeline'], execution: ['actual'] };
    for (const [key, sections] of Object.entries(allowed)) if (!sections.includes(section)) analysis[key] = [];
    if (section !== 'material') analysis.pending.items = [];
    if (section === 'pressure') analysis.resources = analysis.resources.map(row => ({ ...row, days: [], task_refs: [] }));
    if (section === 'resource_days') analysis.resources = resource ? [{ ...resource, task_refs: [] }] : [];
    // 各分区只带自己来源的读取说明（dashboard/analysis_projection.py 的 _section_issues）：这些夹具有计划时的概览说明都来自班表，
    // 只随资源压力与逐日明细返回；没有正式计划时除待排齐套外各分区都带计划说明。
    if (section !== 'overview') analysis.issues = source.plan ? (['pressure', 'resource_days'].includes(section) ? source.issues : [])
      : section === 'material' ? [] : source.issues;
    return analysis;
  }
  // The duty board answers at the network: the list with its overview analysis, each analysis section and the item detail pass
  // the shipped DashboardContract, DashboardAnalysisAPI and transport. Each list read takes the next queued answer, else `input`.
  let boardListAnswers = [];
  function dashboardEnvelope(payload, category) {
    const q = DashboardContract.scope({ category }), scope = { kind: 'dashboard', ...q }; delete scope.page;
    const input = JSON.parse(JSON.stringify(payload)), detailAnalysis = input.data.analysis;
    input.data.scope = scope; if (detailAnalysis) input.data.analysis = analysisPage(detailAnalysis, 'overview');
    return { input, detailAnalysis, q };
  }
  async function dashboardPage(payload, category, { tab = 'analysis', item = null, commands = {} } = {}) {
    const { input, detailAnalysis, q } = dashboardEnvelope(payload, category), answer = data => ({ ...input, data });
    const withChecked = (res, call) => {
      const ref = call && call.query && call.query.check_item_ref;
      if (!ref) return res;
      const inScope = (res.data.items || []).some(row => row.item_ref === ref) || (item && item.item_ref === ref);
      return { ...res, data: { ...res.data, checked_item: { item_ref: ref, in_scope: !!inScope } } };
    };
    h.serve({ 'GET /api/workbench/v1/dashboard': call => withChecked(next(boardListAnswers, () => input), call),
      'GET /api/workbench/v1/dashboard/analysis': call => answer(analysisPage(detailAnalysis, call.query.section, call.query.resource_ref)),
      'GET /api/workbench/v1/dashboard/items/*': () => answer({ scope: input.data.scope, as_of: input.data.as_of, item }), ...commands });
    if (detailAnalysis) assert.strictEqual((await DashboardContract.list(q)).data.analysis_error, null, 'The representative analysis DTO must pass the actual API contract');
    const page = h.mount(WorkbenchDashboardWorkspace, { initialContext: { scope: { category }, tab, ...(item ? { item_ref: item.item_ref } : {}) } });
    await page.settle();
    return page;
  }
  async function dashboardTree(payload, category) {
    const page = await dashboardPage(payload, category), tree = page.tree;
    page.unmount();
    return tree;
  }
  const unavailable = dashboardFixture();
  // Saved-run consistency failures remain separate even when the formal-plan source fails.
  unavailable.data.categories.candidate = summary('unavailable', [candidateIssue]);
  unavailable.data.candidate_catalog = { state: 'unavailable', runs: [], page: null, run_count: null, issues: [candidateIssue] };
  const unavailableTree = await dashboardTree(unavailable, 'all');
  for (const issue of [planIssue, materialIssue, candidateIssue]) once(unavailableTree, issue.message);
  const materialUnavailableTree = await dashboardTree(dashboardFixture(), 'material');
  once(materialUnavailableTree, materialIssue.message);
  const itemsOnly = h.render(DashboardPanels.Gaps, { categories: unavailable.data.categories, selected: 'delivery' });
  once(itemsOnly, planIssue.message);

  // 影响分析读不出来时只经 WorkbenchError 上屏：后端拒绝原因经契约定型成 kit 错误对象照常显示。
  async function analysisFailure(patch) {
    const payload = dashboardFixture(); Object.assign(payload.data, patch);
    const { input, q } = dashboardEnvelope(payload, 'all');
    h.serve({ 'GET /api/workbench/v1/dashboard': () => input });
    return { payload, result: await DashboardContract.list(q) };
  }
  const rejectedAnalysis = await analysisFailure({ analysis: null, analysis_error: '分析超过读取上限。' });
  assert(kit.isFailure(rejectedAnalysis.result.data.analysis_error) && rejectedAnalysis.result.data.analysis === null);
  once(await dashboardTree(rejectedAnalysis.payload, 'all'), '分析超过读取上限。');

  // With a loaded plan, a broken work calendar supplies both an analysis-level pressure issue and a resource issue.
  const pressureIssue = { code: 'assignment_calendar_unavailable', message: '无法计算此安排的班表产能，请到工作日历核对。', operation_count: 1 };
  const resourceIssue = { code: 'calendar_invalid', message: '工作日历或人员班表有误，这部分产能算不出来。请到工作日历核对。' };
  const independent = dashboardFixture(), d = independent.data, a = d.analysis;
  const plan = { plan_ref: h.reference(20), kind: 'official', is_current_official: true, display_name: '正式采用方案', version: 1 };
  const timeScope = { range_start: '2026-10-09T08:00:00', range_end: '2026-10-09T10:00:00', time_basis: 'factory_local', boundary: 'half_open' };
  for (const key of ['delivery', 'actual', 'downtime', 'material']) d.categories[key] = summary('loaded');
  Object.assign(d.categories.delivery, { due_eligible_count: 0, excluded_due_count: 0, invalid_due_count: 0,
    due_evaluation_count: 0, assessed_count: 0 });
  const gap = { source_ref: h.reference(21), subject: 'DB1 · Turning', code: 'downtime_unknown', message: '停机记录或设备资料填得不对，还判断不了。' };
  Object.assign(d.categories.downtime, { risk_count: null, unknown_count: 1, evaluation_gaps: [gap] });
  d.plan = plan; Object.assign(a, { plan, state: 'available', time_scope: timeScope, issues: [pressureIssue] });
  const analysisTask = { plan_ref: plan.plan_ref, task_ref: gap.source_ref, operation_ref: h.reference(22), batch_ref: h.reference(23),
    batch_id: 'DB1', sequence: 10, process_label: 'Turning', source: 'internal', machine_ref: h.reference(24), machine_label: 'Lathe',
    operator_ref: h.reference(26), operator_label: 'Zhang', start: timeScope.range_start, end: timeScope.range_end, span_hours: 2, occupied_segments: [] };
  a.tasks = [analysisTask];
  // Exact output from CalendarEngine/ResourceTaskIndex/resource_summary for this task when factory WorkCalendar
  // on 2026-10-09 is broken (calendar_invalid) while operator Zhang has a valid personal day (08:00-16:00).
  const machineWindow = {
    "occupied_hours": null, "summed_load_hours": null, "outside_calendar_hours": null, "overlap_hours": null, "span_occupied_hours": 2.0,
    "span_summed_hours": 2.0, "span_overlap_hours": 0.0, "overlap_span_hours": 0.0, "known_occupied_hours": null,
    "known_summed_load_hours": null, "known_outside_calendar_hours": null, "known_overlap_hours": null, "known_span_occupied_hours": 2.0,
    "known_span_summed_hours": 2.0, "known_span_overlap_hours": 0.0, "known_overlap_span_hours": 0.0,
    "resource_ref": "000000000000000000000000000000000000000000000018", "resource_kind": "machine", "label": "Lathe", "state": "partial",
    "available_hours": null, "known_available_hours": null, "utilization_ratio": null, "demand_ratio": null, "known_utilization_ratio": null,
    "known_demand_ratio": null, "peak_utilization": null, "known_peak_utilization": null, "demand_overload": null, "zero_capacity_task": null,
    "conflict": null, "calendar_state": "unavailable", "outside_calendar_basis": "reservation_span_outside_work_calendar",
    "conflict_basis": "work_calendar_reservation_overlap", "actual_work_state": "not_recorded", "zero_capacity_reason": null,
    "unknown_days": 1, "zero_capacity_days": 0, "task_count": 1, "operation_count": 1, "known_task_count": 1, "known_operation_count": 1,
    "work_available": true, "work_state": "complete", "numerator_hours": null, "denominator_hours": null,
    "issues": [resourceIssue], "metric_version": "decision-resource-v4", "source": "current_transaction_snapshot",
    "daily_peak_utilization": null, "high_pressure": null, "high_pressure_period_count": null, "known_high_pressure_period_count": 0,
    "high_pressure_periods": [], "demand_overload_period_count": null, "conflict_period_count": null, "pressure_threshold": 0.9
  };
  const operatorWindow = {
    "occupied_hours": 2.0, "summed_load_hours": 2.0, "outside_calendar_hours": 0.0, "overlap_hours": 0.0, "span_occupied_hours": 2.0,
    "span_summed_hours": 2.0, "span_overlap_hours": 0.0, "overlap_span_hours": 0.0, "known_occupied_hours": 2.0,
    "known_summed_load_hours": 2.0, "known_outside_calendar_hours": 0.0, "known_overlap_hours": 0.0, "known_span_occupied_hours": 2.0,
    "known_span_summed_hours": 2.0, "known_span_overlap_hours": 0.0, "known_overlap_span_hours": 0.0,
    "resource_ref": "00000000000000000000000000000000000000000000001a", "resource_kind": "operator", "label": "Zhang", "state": "complete",
    "available_hours": 2.0, "known_available_hours": 2.0, "utilization_ratio": 1.0, "demand_ratio": 1.0, "known_utilization_ratio": 1.0,
    "known_demand_ratio": 1.0, "peak_utilization": 1.0, "known_peak_utilization": 1.0, "demand_overload": false, "zero_capacity_task": false,
    "conflict": false, "calendar_state": "complete", "outside_calendar_basis": "reservation_span_outside_work_calendar",
    "conflict_basis": "work_calendar_reservation_overlap", "actual_work_state": "not_recorded", "zero_capacity_reason": null,
    "unknown_days": 0, "zero_capacity_days": 0, "task_count": 1, "operation_count": 1, "known_task_count": 1, "known_operation_count": 1,
    "work_available": true, "work_state": "complete", "numerator_hours": 2.0, "denominator_hours": 2.0,
    "issues": [], "metric_version": "decision-resource-v4", "source": "current_transaction_snapshot",
    "daily_peak_utilization": 1.0, "high_pressure": true, "high_pressure_period_count": 1, "known_high_pressure_period_count": 1,
    "high_pressure_periods": [{"date": "2026-10-09", "start": "2026-10-09T08:00:00", "end": "2026-10-09T10:00:00",
      "available_hours": 2.0, "occupied_hours": 2.0, "summed_load_hours": 2.0, "utilization_ratio": 1.0, "demand_ratio": 1.0}],
    "demand_overload_period_count": 0, "conflict_period_count": 0, "pressure_threshold": 0.9
  };
  const machineResourceSummary = {
    "resource_count": 1, "known_capacity_count": 0, "unknown_capacity_count": 1, "unknown_workload_count": 0,
    "unknown_workload_resource_count": 0, "available_hours": null, "known_available_hours": null, "occupied_hours": null,
    "known_occupied_hours": null, "summed_load_hours": null, "known_summed_load_hours": null, "outside_calendar_hours": null,
    "known_outside_calendar_hours": null, "overlap_hours": null, "known_overlap_hours": null, "span_occupied_hours": 2.0,
    "known_span_occupied_hours": 2.0, "span_summed_hours": 2.0, "known_span_summed_hours": 2.0, "span_overlap_hours": 0.0,
    "known_span_overlap_hours": 0.0, "overlap_span_hours": 0.0, "known_overlap_span_hours": 0.0, "task_count": 1, "known_task_count": 1,
    "operation_count": 1, "known_operation_count": 1, "used_resource_count": 1, "known_used_resource_count": 1, "high_pressure_count": null,
    "known_high_pressure_count": 0, "zero_capacity_task_count": null, "known_zero_capacity_task_count": 0, "conflict_resource_count": null,
    "known_conflict_resource_count": 0, "unknown_day_resource_count": 1, "known_unknown_day_resource_count": 1, "peak_utilization": null,
    "known_peak_utilization": null, "numerator_hours": null, "denominator_hours": null, "known_numerator_hours": null,
    "known_denominator_hours": null, "utilization_ratio": null, "demand_ratio": null, "known_utilization_ratio": null,
    "known_demand_ratio": null, "balance_cv": null, "known_balance_cv": null, "balance_state": "unavailable",
    "balance_reason": {"code": "resource_balance_incomplete", "message": "部分资源的完整容量或占用缺项，均衡度显示覆盖不足。"}, "state": "partial",
    "issues": [resourceIssue]
  };
  const operatorResourceSummary = {
    "resource_count": 1, "known_capacity_count": 1, "unknown_capacity_count": 0, "unknown_workload_count": 0,
    "unknown_workload_resource_count": 0, "available_hours": 2.0, "known_available_hours": 2.0, "occupied_hours": 2.0,
    "known_occupied_hours": 2.0, "summed_load_hours": 2.0, "known_summed_load_hours": 2.0, "outside_calendar_hours": 0.0,
    "known_outside_calendar_hours": 0.0, "overlap_hours": 0.0, "known_overlap_hours": 0.0, "span_occupied_hours": 2.0,
    "known_span_occupied_hours": 2.0, "span_summed_hours": 2.0, "known_span_summed_hours": 2.0, "span_overlap_hours": 0.0,
    "known_span_overlap_hours": 0.0, "overlap_span_hours": 0.0, "known_overlap_span_hours": 0.0, "task_count": 1, "known_task_count": 1,
    "operation_count": 1, "known_operation_count": 1, "used_resource_count": 1, "known_used_resource_count": 1, "high_pressure_count": 1,
    "known_high_pressure_count": 1, "zero_capacity_task_count": 0, "known_zero_capacity_task_count": 0, "conflict_resource_count": 0,
    "known_conflict_resource_count": 0, "unknown_day_resource_count": 0, "known_unknown_day_resource_count": 0, "peak_utilization": 1.0,
    "known_peak_utilization": 1.0, "numerator_hours": 2.0, "denominator_hours": 2.0, "known_numerator_hours": 2.0,
    "known_denominator_hours": 2.0, "utilization_ratio": 1.0, "demand_ratio": 1.0, "known_utilization_ratio": 1.0,
    "known_demand_ratio": 1.0, "balance_cv": 0.0, "known_balance_cv": 0.0, "balance_state": "complete",
    "balance_reason": null, "state": "complete", "issues": []
  };
  a.resource_common = {
    "metric_version": "decision-resource-v4", "source": "current_transaction_snapshot", "start": "2026-10-09T08:00:00",
    "end": "2026-10-09T10:00:00", "time_basis": "factory_local", "calendar_state": "partial", "cohort_basis": "current_official_plan",
    "cohort": [{"ref": "000000000000000000000000000000000000000000000018", "kind": "machine", "label": "Lathe"},
      {"ref": "00000000000000000000000000000000000000000000001a", "kind": "operator", "label": "Zhang"}],
    machine: machineResourceSummary, operator: operatorResourceSummary
  };
  const dayMeta = { key: 'day:2026-10-09T08:00:00/2026-10-09T10:00:00', bucket_key: 'day:2026-10-09T08:00:00/2026-10-09T10:00:00',
    group_key: 'day:2026-10-09T08:00:00/2026-10-09T10:00:00', date: '2026-10-09', grain: 'day',
    start: timeScope.range_start, end: timeScope.range_end, placeholder: null };
  a.resources = [
    { resource_ref: analysisTask.machine_ref, label: 'Lathe', kind: 'machine', state: 'partial', window_metrics: machineWindow, issues: [resourceIssue],
      peak_utilization: null, reason: 'calendar_invalid', unknown_days: 1, zero_capacity_days: 0, task_refs: [],
      days: [{ ...machineWindow, ...dayMeta }] },
    { resource_ref: analysisTask.operator_ref, label: 'Zhang', kind: 'operator', state: 'available', window_metrics: operatorWindow, issues: [],
      peak_utilization: 1.0, reason: null, unknown_days: 0, zero_capacity_days: 0, task_refs: [],
      days: [{ ...operatorWindow, ...dayMeta }] }
  ];
  a.downtimes = [{ downtime_ref: h.reference(25), machine_ref: analysisTask.machine_ref, start: '2026-10-09T09:00:00', end: '2026-10-09T09:30:00',
    reason_code: 'maintenance', recorded_at: '2026-10-09T07:00:00', recorded_at_basis: 'local_time' }];
  Object.assign(a.pressure, { state: 'partial', count: null, known_count: 1, resource_count: 2, unknown_resources: 1, zero_capacity_resources: 0 });
  a.pending = { state: 'available', count: 0, known_count: 0, items: [], issues: [], basis: 'unplanned_unreported_batches' };
  const independentTree = await dashboardTree(independent, 'all');
  once(independentTree, pressureIssue.message);
  // The resource-specific cause has one owner in its native, keyboard-expandable details.
  const resourceRow = h.walk(independentTree).find(node => node.type === 'tr' && node.props['data-resource-ref'] === analysisTask.machine_ref);
  const resourceDetails = resourceRow && h.walk(resourceRow).find(node => node.type === 'details');
  const resourceSummary = resourceDetails && [resourceDetails.children].flat(Infinity).find(node => node && node.type === 'summary');
  assert(resourceDetails && !resourceDetails.props.open && resourceSummary && visible(resourceSummary), 'The resource cause retains a visible native disclosure');
  assert(!visible(independentTree).includes(resourceIssue.message), 'The initially collapsed resource cause is not duplicated in the page summary');
  const resourceNotices = h.walk(independentTree).filter(node => /\bwb-issues\b/.test(node.props.className || '') && visible(node).includes(resourceIssue.message));
  assert.strictEqual(resourceNotices.length, 1, 'The independent resource cause must have exactly one owner');
  assert(h.walk(resourceDetails).includes(resourceNotices[0]) && resourceNotices[0].props.role === 'status', 'The resource disclosure retains its accessible concrete cause');
  once({ ...resourceDetails, props: { ...resourceDetails.props, open: true } }, resourceIssue.message);
  const evidence = h.walk(independentTree).find(node => node.props['data-gap-source'] === gap.source_ref);
  assert(evidence && h.text(evidence).includes(gap.subject), 'Analysis ownership must retain category evaluation-gap evidence');
  // The pressure cause is owned once by the analysis area above; the pressure panel itself no longer repeats it.
  {
    const pWs = h.mount(DashboardAnalysisPanels.Workspace, { data: { plan }, snapshotRef: independent.meta.snapshot_ref,
      category: 'pressure', selected: null, onSelect() {}, onCompare() {}, navigate() {}, ownedIssues: a.issues });
    const pTree = await pWs.settle();
    assert(!h.text(pTree).includes(pressureIssue.message), 'The pressure panel does not duplicate the analysis-owned pressure cause');
    pWs.unmount();
  }
  // 分区读取晚于概览时可能带出概览没有的说明：分区紧跟出错提示列出它，上层已展示的不重复，合并后交给嵌套的逐日明细扣除。
  {
    const laterIssue = { code: 'calendar_fact_limit', message: '要读的班表或设备人员记录超过上限。请缩小时间范围后重试。' };
    const dayOnlyIssue = { code: 'resource_day_local', message: '逐日明细新增的局部读取说明。' };
    const sectionRead = { ...analysisPage(a, 'pressure'), issues: [pressureIssue, laterIssue] };
    const { input } = dashboardEnvelope(independent, 'all');
    h.serve({ 'GET /api/workbench/v1/dashboard/analysis': call => ({
      ...input,
      data: call.query.section === 'pressure'
        ? sectionRead
        : call.query.section === 'resource_days'
          ? { ...analysisPage(a, 'resource_days', call.query.resource_ref), issues: [pressureIssue, laterIssue, dayOnlyIssue] }
          : analysisPage(a, call.query.section, call.query.resource_ref)
    }) });
    const ws = h.mount(DashboardAnalysisPanels.Workspace, { data: { plan }, snapshotRef: input.meta.snapshot_ref,
      category: 'delivery', selected: null, onSelect() {}, onCompare() {}, navigate() {}, ownedIssues: [pressureIssue] });
    const wsTree = await ws.settle();
    const pressureSection = h.walk(wsTree).find(node => node.props['data-analysis-section'] === 'pressure');
    once(pressureSection, laterIssue.message);
    assert(!visible(pressureSection).includes(pressureIssue.message), 'A notice the summary above already shows is not repeated in the section');
    const row = h.walk(pressureSection).find(node => node.type === 'tr' && node.props['data-resource-ref'] === analysisTask.machine_ref);
    h.walk(row).find(node => node.type === 'details').props.onToggle({ currentTarget: { open: true } });
    const expandedTree = await ws.settle();
    const daysSection = h.walk(expandedTree).find(node => node.props['data-analysis-section'] === 'resource_days');
    once(daysSection, dayOnlyIssue.message);
    assert(!visible(daysSection).includes(pressureIssue.message) && !visible(daysSection).includes(laterIssue.message),
      'Nested ResourceDays deducts every notice already shown by overview and pressure sections');
    ws.unmount();
  }
  // 已展开的资源逐日明细跟着压力分区这次读取的身份走：刷新值班台或刷新资源压力明细换了身份，逐日明细各重读一次；身份没变不重读。
  // 后端按各自读取范围签发 snapshot_ref（dashboard.py 用值班台的 query.scope()，dashboard_analysis.py 用分区自己的 query.scope(plan_ref)），
  // 值班台、资源压力明细、资源逐日明细各有一份；来源变了（generation）各自换新。逐日明细带上层的 snapshot_ref 去读会被当成过期。
  {
    const { input, detailAnalysis } = dashboardEnvelope(independent, 'all');
    let generation = 'S';
    const scoped = (scope, data) => ({ ...input, meta: { ...input.meta, snapshot_ref: (scope + '_' + generation).padEnd(32, '0') }, data });
    const board = await dashboardPage(independent, 'all', { commands: {
      'GET /api/workbench/v1/dashboard': () => scoped('dashboard', input.data),
      'GET /api/workbench/v1/dashboard/analysis': call => scoped(call.query.section, analysisPage(detailAnalysis, call.query.section, call.query.resource_ref)) } });
    const dayCalls = () => h.runtime.fetch.calls.filter(call => call.path === '/api/workbench/v1/dashboard/analysis' && call.query.section === 'resource_days');
    const refresh = async label => { click(h.walk(board.tree).find(node => node.type === 'button' && node.props['aria-label'] === label)); await board.settle(); };
    const row = h.walk(board.tree).find(node => node.type === 'tr' && node.props['data-resource-ref'] === analysisTask.machine_ref);
    h.walk(row).find(node => node.type === 'details').props.onToggle({ currentTarget: { open: true } }); await board.settle();
    assert.equal(dayCalls().length, 1, '展开资源行读一次逐日明细');
    generation = 'T'; await refresh('刷新值班台');
    assert.equal(dayCalls().length, 2, '刷新值班台换了读取身份，已展开的逐日明细随之重读');
    generation = 'U'; await refresh('刷新资源压力明细');
    assert.equal(dayCalls().length, 3, '刷新资源压力明细换了读取身份，已展开的逐日明细随之重读');
    await refresh('刷新资源压力明细');
    assert.equal(dayCalls().length, 3, '读取身份没变时不重读逐日明细');
    assert(dayCalls().every(call => call.query.snapshot_ref === undefined), '逐日明细的首次读取和随上层重读都按自己的范围新开读取身份，不带上层的 snapshot_ref');
    board.unmount();
  }
  // 整批待料（DB2）和纯外协（DB3）批次在当前正式计划的交付范围内，却没有设备工序：点它们时后端照常返回所请求的页并答复没能定位
  // （analysis_projection.py 的 located_batch），时间轴照常显示本页其他批次，只在筛选栏下说明；同一时间轴快照下再选已答复过的批次
  // （含中途切回与手动翻页后）沿用本页、不重发定位；换批次的定位读取进行中时旧说明撤下；时间轴快照推进后旧记录自动失效。
  {
    const DashboardAnalysisAPI = h.module('DashboardAnalysisAPI.js');
    const board = JSON.parse(JSON.stringify(independent)), b = board.data.analysis;
    b.downtimes = [];
    const waitingRef = h.reference(50), externalRef = h.reference(51), pageTwoRef = h.reference(54), extraWaitingRef = h.reference(57);
    const atMinute = offset => '2026-10-09T' + String(8 + Math.floor(offset / 60)).padStart(2, '0') + ':' + String(offset % 60).padStart(2, '0') + ':00';
    const sixMinuteSlot = index => ({ start: atMinute(index * 6), end: atMinute((index + 1) * 6), span_hours: 0.1 });
    const extraInternalTasks = Array.from({ length: 18 }, (_, index) => ({
      ...analysisTask, task_ref: h.reference(100 + index * 2), operation_ref: h.reference(101 + index * 2),
      sequence: (index + 2) * 10, process_label: 'Turning-' + (index + 2), ...sixMinuteSlot(index + 1)
    }));
    const pageOneInternalTasks = [{ ...analysisTask, sequence: 10, ...sixMinuteSlot(0) }, ...extraInternalTasks];
    const pageOneMachineTaskRefs = pageOneInternalTasks.map(task => task.task_ref);
    const externalTask = { ...analysisTask, task_ref: h.reference(52), operation_ref: h.reference(53), batch_ref: externalRef, batch_id: 'DB3',
      sequence: 10, process_label: '外协热处理', source: 'external', machine_ref: null, machine_label: null, operator_ref: null, operator_label: null,
      ...sixMinuteSlot(19) };
    const pageTwoTask = { ...analysisTask, task_ref: h.reference(55), operation_ref: h.reference(56), batch_ref: pageTwoRef, batch_id: 'DB4',
      sequence: 10, process_label: 'Milling', ...sixMinuteSlot(19) };
    const twentyCounts = { task_count: 20, known_task_count: 20, operation_count: 20, known_operation_count: 20 };
    for (const resource of b.resources) {
      Object.assign(resource.window_metrics, twentyCounts);
      Object.assign(resource.days[0], twentyCounts);
    }
    Object.assign(b.resource_common.machine, twentyCounts);
    Object.assign(b.resource_common.operator, twentyCounts);
    const deliveryRow = (batch_id, batch_ref, patch = {}) => ({ batch_id, batch_ref, completeness: 'complete', completion_state: 'complete',
      deferred_operation_count: 0, delay_days: 0, delay_hours: 0, delivery_deadline_exclusive: '2026-11-01T00:00:00', delivery_source: 'planned',
      due_date: '2026-10-31', due_issue: null, due_state: 'specified', is_overdue: false, issues: [], operation_count: 1,
      ordinary_unscheduled_operation_count: 0, part_label: 'Part', part_no: 'DP1', partial_planned_finish: null, planned_finish: pageTwoTask.end,
      priority: 'normal', quantity: 2, risk: 'on_time', schedule_complete: true, scheduled_operation_count: 1, task_count: 1, unscheduled_operation_count: 0, ...patch });
    b.deliveries = [deliveryRow('DB1', analysisTask.batch_ref, { operation_count: pageOneInternalTasks.length,
        scheduled_operation_count: pageOneInternalTasks.length, task_count: pageOneInternalTasks.length, planned_finish: extraInternalTasks.at(-1).end }),
      deliveryRow('DB2', waitingRef, { completeness: 'incomplete', completion_state: 'deferred', deferred_operation_count: 1, delay_days: null,
        delay_hours: null, is_overdue: null, issues: ['material_deferred'], planned_finish: null, risk: 'unknown', schedule_complete: false,
        scheduled_operation_count: 0, task_count: 0, unscheduled_operation_count: 1 }),
      deliveryRow('DB3', externalRef, { planned_finish: externalTask.end }), deliveryRow('DB4', pageTwoRef),
      deliveryRow('DB5', extraWaitingRef, { completeness: 'incomplete', completion_state: 'deferred', deferred_operation_count: 1, delay_days: null,
        delay_hours: null, is_overdue: null, issues: ['material_deferred'], planned_finish: null, risk: 'unknown', schedule_complete: false,
        scheduled_operation_count: 0, task_count: 0, unscheduled_operation_count: 1 })];
    b.tasks = [...pageOneInternalTasks, externalTask, pageTwoTask];
    const { input } = dashboardEnvelope(board, 'all'), timelineReads = [], timelineQueries = [], deletedBatches = new Set();
    let timelineGen = 'S', clockSec = 1, holdExternal = false, pendingExternal = null;
    const missingBatchCopy = '找不到所选批次，可能已被删除。';
    // 模拟后端 bind_revision_snapshot：无票据时按 (gen, clockSec) 签发新票；带票据时源修订 gen 未变则跨秒续用原票，
    // 源修订 gen 推进则拒 409 snapshot_stale。
    const issuedTokens = new Map();
    const scoped = (scope, data, gen = 'S', token) => {
      const ref = token || (scope + '_' + gen + '_' + clockSec + '_').padEnd(32, '0');
      if (!token) issuedTokens.set(ref, gen);
      return { ...input, meta: { ...input.meta, snapshot_ref: ref }, data };
    };
    const page = await dashboardPage(board, 'all', { commands: {
      'GET /api/workbench/v1/dashboard': () => scoped('dashboard', input.data),
      'GET /api/workbench/v1/dashboard/analysis': call => {
        const data = analysisPage(b, call.query.section, call.query.resource_ref), target = call.query.locate_batch_ref;
        if (call.query.section === 'timeline') {
          timelineReads.push(target);
          timelineQueries.push({ ...call.query });
          if (call.query.snapshot_ref && issuedTokens.get(call.query.snapshot_ref) !== timelineGen) {
            return h.route.json(h.route.failure('snapshot_stale', '分析资料已更新，请刷新分析后重试。'), 409);
          }
          if (target && deletedBatches.has(target)) return h.route.json(h.route.failure('entity_not_found', missingBatchCopy), 404);
          const size = Number(call.query.size || 20);
          const matched = target ? b.tasks.findIndex(task => task.batch_ref === target && DashboardAnalysisAPI.isMachineTask(task)) : -1;
          const pageNum = matched >= 0 ? Math.floor(matched / size) + 1 : Number(call.query.page || 1);
          const low = (pageNum - 1) * size, high = pageNum * size;
          data.tasks = b.tasks.slice(low, high);
          data.pagination = { ...data.pagination, number: pageNum, size, total: b.tasks.length, pages: Math.max(1, Math.ceil(b.tasks.length / size)) };
          // 与后端 analysis_projection.py 一致：时间轴只带本页 tasks 涉及批次的交付行（整批待料 DB2 没有设备工序，不在其中）。
          const onPage = new Set(data.tasks.map(task => task.batch_ref));
          data.deliveries = data.deliveries.filter(row => onPage.has(row.batch_ref));
          if (target) data.located_batch = matched >= 0;
          const response = scoped('timeline', data, timelineGen, call.query.snapshot_ref);
          if (holdExternal && target === externalRef) {
            return new Promise(() => { pendingExternal = call.signal; });
          }
          return response;
        }
        return scoped(call.query.section, data);
      } } });
    const unplaced = '所选批次在当前正式计划中没有可显示的设备安排。';
    const timeline = () => h.walk(page.tree).find(node => node.props['data-dashboard-timeline'] === 'delivery');
    const timelineTasks = () => h.walk(timeline()).filter(node => node.type === 'option' && node.props.value).map(node => node.props.value);
    const choose = ref => click(h.walk(page.tree).find(node => node.type === 'button' && node.props['data-analysis-select-batch'] === ref));
    assert.deepEqual(timelineReads, [undefined]);
    choose(waitingRef); await page.settle();
    once(page.tree, unplaced);
    assert(h.walk(timeline()).some(node => node.type === 'p' && node.props.role === 'status' && visible(node) === unplaced), 'The notice stays inside the timeline under its filter');
    assert.deepEqual(timelineTasks(), pageOneMachineTaskRefs, '时间轴照常显示本页其他批次的设备工序');
    assert.deepEqual(timelineReads, [undefined, waitingRef]);
    choose(analysisTask.batch_ref); await page.settle();
    assert(!visible(page.tree).includes(unplaced), '本页有设备工序的批次不带这句说明');
    choose(waitingRef); await page.settle();
    once(page.tree, unplaced);
    assert.deepEqual(timelineReads, [undefined, waitingRef], '同一快照下再选已答复过的批次沿用本页，不重发定位');
    // ① 中途切回：DB2 已答复 false 后点 DB3 并挂起响应，断言挂起期间旧说明撤下；在 DB3 返回前切回 DB2，
    // 断言 DB3 请求被中止、不新增第二次 DB2 请求、局部未定位说明立即恢复不闪烁，随后再点 DB3 正常结算。
    holdExternal = true;
    choose(externalRef); page.update();
    assert(!visible(page.tree).includes(unplaced), '换批次的定位读取进行中，屏上保留的旧页不代表新选择');
    assert.deepEqual(timelineTasks(), pageOneMachineTaskRefs);
    await page.settle();
    assert(pendingExternal && !pendingExternal.aborted, 'DB3 定位请求正在途等待响应');
    assert(!visible(page.tree).includes(unplaced), 'DB3 请求挂起期间旧提示保持撤下');
    assert.deepEqual(timelineReads, [undefined, waitingRef, externalRef]);
    choose(waitingRef); page.update();
    once(page.tree, unplaced);
    assert.deepEqual(timelineTasks(), pageOneMachineTaskRefs);
    await page.settle();
    assert.strictEqual(pendingExternal.aborted, true, '中途切回 DB2 立即中止在途 DB3 定位请求');
    once(page.tree, unplaced);
    assert.deepEqual(timelineReads, [undefined, waitingRef, externalRef], '中途切回 DB2 直接复用原页，不新增第二次 DB2 请求');
    holdExternal = false; pendingExternal = null;
    choose(externalRef); await page.settle();
    once(page.tree, unplaced);
    assert.deepEqual(timelineReads, [undefined, waitingRef, externalRef, externalRef], '随后再点纯外协 DB3 正常结算并说明没能定位');
    // 依次点过 DB2 → DB3 之后再点回 DB2：两者都已答复过没有设备安排，沿用本页、不再重发 DB2 的定位，局部说明照常显示。
    choose(waitingRef); await page.settle();
    once(page.tree, unplaced);
    assert.deepEqual(timelineTasks(), pageOneMachineTaskRefs);
    assert.deepEqual(timelineReads, [undefined, waitingRef, externalRef, externalRef], '回点已答复过的整批待料 DB2 沿用本页，不重发定位');
    // 本页切换到有设备工序的批次后再点 DB2：同样不重发，说明随选择出现和消失。
    choose(analysisTask.batch_ref); await page.settle();
    assert(!visible(page.tree).includes(unplaced), '本页切到有设备工序的批次后不带这句说明');
    choose(waitingRef); await page.settle();
    once(page.tree, unplaced);
    assert.deepEqual(timelineReads, [undefined, waitingRef, externalRef, externalRef], '本页切换后再点 DB2 仍不重发定位');
    // ② 手动翻页后回选已知批次：同一时间轴快照下手动翻到第 2 页，选本页 DB4 后再回选已答复过 false 的 DB2，
    // 保持在第 2 页、不重发 locate_batch_ref 请求，并照常显示未定位说明。
    click(h.walk(page.tree).find(node => node.type === 'button' && node.props['aria-label'] === '计划时间轴工序下一页'));
    await page.settle();
    assert.deepEqual(timelineTasks(), [pageTwoTask.task_ref], '手动翻到第 2 页展示第 2 页设备工序');
    assert(visible(page.tree).includes('第 2 / 2 页'));
    const readsAtPageTwo = timelineReads.length;
    choose(pageTwoRef); await page.settle();
    assert(!visible(page.tree).includes(unplaced));
    assert.strictEqual(timelineReads.length, readsAtPageTwo, '第 2 页已有 DB4 设备工序，不重发定位');
    choose(waitingRef); await page.settle();
    assert.deepEqual(timelineTasks(), [pageTwoTask.task_ref], '手动翻页后回选已知未定位批次 DB2 保持在第 2 页');
    assert(visible(page.tree).includes('第 2 / 2 页'));
    assert.strictEqual(timelineReads.length, readsAtPageTwo, '同一时间轴快照下回选 DB2 不重发 locate_batch_ref');
    once(page.tree, unplaced);
    // ②-b MINOR 8 跨秒保票与保页：手动停留在第 2 页后挂钟跨秒（clockSec 推进但源修订 gen 未变），点未缓存的待料批 DB5：
    // 请求携带 page=2 与既有 timelineSnapshotRef，服务端续用原票并停留在第 2 页；此前已缓存的 DB2/DB3 与新 DB5 的 unlocated 集合跨秒完整保留。
    clockSec = 2;
    const firstTimelineToken = ('timeline_S_1_').padEnd(32, '0');
    choose(extraWaitingRef); await page.settle();
    assert.strictEqual(timelineQueries.at(-1).locate_batch_ref, extraWaitingRef);
    assert.strictEqual(timelineQueries.at(-1).page, '2', '跨秒新定位携带当前手动翻到的第 2 页');
    assert.strictEqual(timelineQueries.at(-1).snapshot_ref, firstTimelineToken, '跨秒新定位续用原时间轴快照票据');
    assert.deepEqual(timelineTasks(), [pageTwoTask.task_ref], 'DB5 未定位时仍停留在第 2 页，不跳回第 1 页');
    assert(visible(page.tree).includes('第 2 / 2 页'));
    once(page.tree, unplaced);
    const readsAfterCrossSec = timelineReads.length;
    choose(waitingRef); await page.settle();
    assert.strictEqual(timelineReads.length, readsAfterCrossSec, '跨秒保票后旧 unlocated 集合未丢，回点 DB2 仍 0 请求命中缓存');
    once(page.tree, unplaced);
    choose(externalRef); await page.settle();
    assert.strictEqual(timelineReads.length, readsAfterCrossSec, '跨秒保票后旧 unlocated 集合未丢，回点 DB3 仍 0 请求命中缓存');
    once(page.tree, unplaced);
    // ③ 时间轴快照推进失效旧记录：模拟 DB2 已在库中删除且源修订 gen 推进；带旧票点未缓存的 DB1 被后端拒 409 清空缓存，
    // 刷新时间轴拿到新快照后，再点旧交付列表里的 DB2 必须重新发起 locate_batch_ref=DB2 并在 404 时展示错误提示而非旧未定位说明。
    timelineGen = 'T'; deletedBatches.add(waitingRef);
    choose(analysisTask.batch_ref); await page.settle();
    assert(visible(page.tree).includes('分析资料已更新'), '源修订推进后携带旧票的定位请求被 409 拒绝并清空旧缓存');
    click(h.walk(page.tree).find(node => node.type === 'button' && node.props['aria-label'] === '刷新计划时间轴工序'));
    await page.settle();
    assert.deepEqual(timelineTasks(), pageOneMachineTaskRefs, '刷新时间轴按新快照定位到 DB1 所在第 1 页');
    assert.strictEqual(timelineReads.at(-1), analysisTask.batch_ref);
    choose(waitingRef); await page.settle();
    assert.strictEqual(timelineReads.at(-1), waitingRef, '时间轴快照推进后失效旧未定位记录，点 DB2 重新向后端发起定位');
    assert(visible(page.tree).includes(missingBatchCopy), '后端返回 404 entity_not_found 时展示具体错误提示');
    assert(!visible(page.tree).includes(unplaced), '404 错误时不再误显示旧的没有可显示的设备安排提示');
    page.unmount();
  }
  // A loaded run catalog renders each run's open action (a removed navigation flag must not stay referenced in the row).
  const runRef = h.reference(24), runNavigations = [];
  const candidatesTree = h.render(DashboardPanels.Candidates, { navigate: target => runNavigations.push(target), data: { candidate_catalog: {
    state: 'loaded', run_count: 1, issues: [], page: { total: 1, has_more: false },
    runs: [{ run_ref: runRef, accepted_at: '2026-01-05T08:00:00', state: 'completed', candidate_count: 2, scope_summary: { batch_count: 3 } }] } } });
  const runRow = h.walk(candidatesTree).find(node => node.type === 'tr' && node.props['data-run-ref'] === runRef);
  const openRun = runRow && h.walk(runRow).find(node => node.type === 'button' && visible(node) === '查看候选');
  assert(openRun && !openRun.props.disabled && !openRun.props['aria-disabled'], 'Each listed run keeps an enabled open action');
  openRun.props.onClick({ currentTarget: {}, preventDefault() {} });
  assert.strictEqual(JSON.stringify(runNavigations), JSON.stringify([{ view: 'analysis', context: { run_ref: runRef }, enabled: true }]));

  // A material evaluation gap stays available as evidence under the material tab.
  const materialGap = { source_ref: h.reference(23), subject: 'DB1 · Part', code: 'readiness_unknown', message: '齐套数据读不完整，算不出缺多少，也不能当作齐套。' };
  Object.assign(d.categories.material, { risk_count: null, unknown_count: 1, evaluation_gaps: [materialGap] });
  const materialIndependentTree = await dashboardTree(independent, 'material');
  assert(h.walk(materialIndependentTree).some(node => node.props['data-gap-source'] === materialGap.source_ref), 'The material evaluation gap must remain available');

  // Drive the actual command hooks through a rejected response: error stays in memory and displays in the dialog.
  w.crypto = { getRandomValues: values => { values.fill(1); return values; } };
  async function rejection(useCommand, submit) {
    let command;
    function CommandProbe() { command = useCommand(); return null; }
    h.serve(rejectedResponse);
    const probe = h.mount(CommandProbe, {});
    await probe.settle(); await submit(command); await probe.settle(); probe.unmount();
    return command;
  }
  const failure = '来源资料已变化，请刷新后重试。';
  const rejectedResponse = () => h.route.json(h.route.failure('stale_write', failure), 409);
  const handling = { status: 'new', ...Object.fromEntries(DashboardContract.fields.map(key => [key, null])) };
  const item = { item_ref: h.reference(6), subject: '测试风险', handling, allowed_transitions: ['new', 'following'], source: {}, risk: {}, write_context: { write_token: 'fixture', capabilities: { transition: true } } };
  const dashboardRejected = await rejection(DashboardSession.useCommand,
    command => command.submit(item, 'transition', { target_status: 'following', owner: '经办人', deadline: '2026-10-11', action: '核对', remark: '说明' }));
  assert.strictEqual(dashboardRejected.saved, null);
  // 处置弹窗从宿主按条目持有的读取取依据：这里用真实持有者包一层。
  const DashboardBasis = h.module('shared/session/write-basis.js'), dashboardRead = { data: { item } };
  const DashboardHandlingHost = props => w.React.createElement(DashboardHandling, { ...props, basis: DashboardBasis.useWriteBasis(props.command.ledger, dashboardRead) });
  const dashboardOutcome = h.render(DashboardHandlingHost, { command: dashboardRejected });
  once(dashboardOutcome, failure);

  const after = { sent: '2026-10-09T08:00:00', planned: '2026-10-11T08:00:00', returned: null, confirmedState: 'in_transit' };
  const target = { kind: 'single', batch_ref: h.reference(7), supplier_ref: h.reference(8), operation_refs: [h.reference(9)], grouping_basis: 'explicit_receipt_membership',
    batch: { ref: h.reference(7), business_code: 'B1', label: '批次' }, supplier: { ref: h.reference(8), label: '供应商' }, operations: [{ operation_ref: h.reference(9), business_code: 'OP1', label: '工序' }] };
  const input = { ...after, target: OutsourcingContract.target(target), declared_operator: '经办人', reason: '登记说明' };
  const preview = { ok: true, schema_version: 1, warnings: [], meta: { request_ref: '1'.repeat(32), source: 'production', time_basis: 'factory_local', snapshot_ref: null, as_of: '2026-10-10T08:00:00' },
    data: { input, target, before: null, after, outsourcing_ref: null, can_confirm: true, write_context: { write_token: 'fixture', capabilities: { confirm: true } } } };
  const outsourcingRejected = await rejection(OutsourcingSession.useCommand, command => command.submit(preview));
  assert.strictEqual(outsourcingRejected.saved, null);
  const outsourcingOutcome = h.render(OutsourcingControls.Editor, { command: outsourcingRejected });
  once(outsourcingOutcome, failure);
  assert(visible(outsourcingOutcome).includes('预检核对'), 'A rejected registration must return to the editable form');

  const currentItem = { ...item, category: 'delivery', risk: { active: true }, allowed_transitions: ['new', 'following'], navigation: [] };
  // MINOR-6 + MINOR-7：前端彻底删除 matchesScope 镜像，列表刷新带 check_item_ref 由后端权威返回 checked_item：
  // 1) 在 status='new'（待分析）筛选下将选中项改为 following（跟进中）并点「完成」：
  //    新快照列表返回 checked_item.in_scope === false，在发详情请求前立即退选，零 404 请求且页面不闪报错。
  assert.strictEqual(DashboardContract.matchesScope, undefined, 'DashboardContract removes the frontend matchesScope mirror');
  assert.strictEqual(DashboardContract.expected, undefined, 'DashboardContract removes frontend expected mirror');
  assert.strictEqual(DashboardContract.baseHandling, undefined, 'DashboardContract removes unused baseHandling');
  assert.strictEqual(DashboardContract.handling, undefined, 'DashboardContract removes unused handling');
  assert.strictEqual(OutsourcingContract.facts, undefined, 'OutsourcingContract removes unused facts');
  const nextHandling = input => ({ ...handling, ...Object.fromEntries(DashboardContract.fields.filter(k => Object.hasOwn(input, k)).map(k => [k, input[k]])), status: input.target_status });
  {
    const fixedCrypto = w.crypto;
    w.crypto = { getRandomValues: values => values.fill(0x3b) };
    let currentStatus = 'new', listGen = 1, detail404s = 0;
    const seenCheckRefs = [];
    const newScope = DashboardContract.scope({ category: 'delivery', status: 'new' });
    const scopeWire = { kind: 'dashboard', ...newScope }; delete scopeWire.page;
    const makeListResponse = checkRef => {
      const base = dashboardFixture();
      base.meta.snapshot_ref = ('N' + listGen).padEnd(32, '0');
      base.data.scope = scopeWire;
      base.data.analysis = analysisPage(base.data.analysis, 'overview');
      base.data.items = currentStatus === 'new' ? [{ ...currentItem, handling: { ...handling, history_count: 0, deadline_overdue: false } }] : [];
      base.data.page.total = base.data.items.length;
      if (checkRef) base.data.checked_item = { item_ref: checkRef, in_scope: currentStatus === 'new' && checkRef === currentItem.item_ref };
      return base;
    };
    h.serve({
      'GET /api/workbench/v1/dashboard': call => {
        if (call.query.check_item_ref) seenCheckRefs.push(call.query.check_item_ref);
        return makeListResponse(call.query.check_item_ref || null);
      },
      'GET /api/workbench/v1/dashboard/items/*': () => {
        if (currentStatus !== 'new') {
          detail404s++;
          return h.route.json(h.route.failure('entity_not_found', '当前筛选下找不到这条记录。'), 404);
        }
        const snap = makeListResponse(null);
        return { ...snap, data: { scope: scopeWire, as_of: snap.data.as_of, item: currentItem } };
      },
      'POST /api/workbench/v1/dashboard/items/*/transition': call => {
        currentStatus = call.body.input.target_status;
        listGen++;
        return {
          ok: true, result: 'committed', receipt_ref: 'd'.repeat(32), replayed: false, warnings: [],
          data: { item_ref: currentItem.item_ref, handling: nextHandling(call.body.input),
            source: {}, risk: currentItem.risk, history_ref: h.reference(15) },
        };
      },
    });
    const filterBoard = h.mount(WorkbenchDashboardWorkspace, {
      initialContext: { scope: { category: 'delivery', status: 'new' }, tab: 'items', item_ref: currentItem.item_ref },
    });
    await filterBoard.settle();
    click(button(filterBoard.tree, '登记处置')); filterBoard.update();
    const fieldByLabel = label => h.walk(filterBoard.tree).find(n => (n.type === 'select' || n.type === 'input' || n.type === 'textarea') && n.props['aria-label'] === label);
    fieldByLabel('目标处置状态').props.onChange({ target: { value: 'following' } }); filterBoard.update();
    fieldByLabel('责任人').props.onChange({ target: { value: '王班长' } }); filterBoard.update();
    fieldByLabel('责任期限').props.onChange({ target: { value: '2026-10-12' } }); filterBoard.update();
    fieldByLabel(DashboardContract.labels.action).props.onChange({ target: { value: '安排加急加工' } }); filterBoard.update();
    fieldByLabel(DashboardContract.labels.remark).props.onChange({ target: { value: '开始跟进处理' } }); filterBoard.update();
    click(button(filterBoard.tree, '提交处置'));
    await filterBoard.settle();
    click(button(filterBoard.tree, '完成'));
    const afterCompleteTree = await filterBoard.settle();
    assert(seenCheckRefs.includes(currentItem.item_ref), 'Dashboard list refresh forwards check_item_ref for the selected item');
    assert.strictEqual(detail404s, 0, 'Backend checked_item.in_scope=false deselects before issuing any 404 detail query');
    assert(!visible(afterCompleteTree).includes('当前筛选下找不到这条记录。'), 'No stale 404 error flashes after completion');
    assert(!button(afterCompleteTree, '登记处置'), 'Detail panel is closed after automatic deselection');
    filterBoard.unmount();
    w.crypto = fixedCrypto;
  }
  // 2) 在 status='open'（未关闭）筛选下将选中项改为 following（仍属 open，且即使选中项已翻页不在第 1 页 items 中）：
  //    点「完成」刷新后，后端 checked_item.in_scope === true 权威保留选中项，且点选列表行不触发额外列表重读。
  {
    const fixedCrypto = w.crypto;
    w.crypto = { getRandomValues: values => values.fill(0x4c) };
    let currentHandling = { ...handling };
    let listGen = 1, detailReads = 0, listReads = 0;
    const otherItem = { ...currentItem, item_ref: h.reference(97), subject: '另一批次交期风险' };
    const openScope = DashboardContract.scope({ category: 'delivery', status: 'open' });
    const scopeWire = { kind: 'dashboard', ...openScope }; delete scopeWire.page;
    const makeOpenListResponse = checkRef => {
      const base = dashboardFixture();
      base.meta.snapshot_ref = ('O' + listGen).padEnd(32, '0');
      base.data.scope = scopeWire;
      base.data.analysis = analysisPage(base.data.analysis, 'overview');
      // 模拟第 1 页只列出 otherItem（选中项 currentItem 在第 2 页）：仍靠后端 checked_item.in_scope=true 跨页保留选中！
      base.data.items = [{ ...otherItem, handling: { ...handling, history_count: 0, deadline_overdue: false } }];
      base.data.page.total = 2;
      if (checkRef) base.data.checked_item = { item_ref: checkRef, in_scope: checkRef === currentItem.item_ref || checkRef === otherItem.item_ref };
      return base;
    };
    h.serve({
      'GET /api/workbench/v1/dashboard': call => {
        listReads++;
        return makeOpenListResponse(call.query.check_item_ref || null);
      },
      'GET /api/workbench/v1/dashboard/items/*': call => {
        detailReads++;
        const ref = call.path.split('/').at(-1);
        const snap = makeOpenListResponse(null);
        const target = ref === otherItem.item_ref ? otherItem : { ...currentItem, handling: { ...currentHandling } };
        return { ...snap, data: { scope: scopeWire, as_of: snap.data.as_of, item: target } };
      },
      'POST /api/workbench/v1/dashboard/items/*/transition': call => {
        currentHandling = nextHandling(call.body.input);
        listGen++;
        return {
          ok: true, result: 'committed', receipt_ref: 'e'.repeat(32), replayed: false, warnings: [],
          data: { item_ref: currentItem.item_ref, handling: currentHandling, source: {}, risk: currentItem.risk, history_ref: h.reference(16) },
        };
      },
    });
    const openBoard = h.mount(WorkbenchDashboardWorkspace, {
      initialContext: { scope: { category: 'delivery', status: 'open' }, tab: 'items', item_ref: currentItem.item_ref },
    });
    await openBoard.settle();
    const readsBefore = detailReads;
    click(button(openBoard.tree, '登记处置')); openBoard.update();
    const fieldByLabel = label => h.walk(openBoard.tree).find(n => (n.type === 'select' || n.type === 'input' || n.type === 'textarea') && n.props['aria-label'] === label);
    fieldByLabel('目标处置状态').props.onChange({ target: { value: 'following' } }); openBoard.update();
    fieldByLabel('责任人').props.onChange({ target: { value: '李主管' } }); openBoard.update();
    fieldByLabel('责任期限').props.onChange({ target: { value: '2026-10-12' } }); openBoard.update();
    fieldByLabel(DashboardContract.labels.action).props.onChange({ target: { value: '跟进齐套进度' } }); openBoard.update();
    fieldByLabel(DashboardContract.labels.remark).props.onChange({ target: { value: '仍在未关闭范围内' } }); openBoard.update();
    click(button(openBoard.tree, '提交处置'));
    await openBoard.settle();
    click(button(openBoard.tree, '完成'));
    const afterSyncTree = await openBoard.settle();
    const dialogs = tree => h.walk(tree).filter(node => node.props.role === 'dialog');
    assert.strictEqual(dialogs(afterSyncTree).length, 0, 'Dialog closes after completion');
    assert(button(afterSyncTree, '登记处置'), 'Cross-page item with backend checked_item.in_scope=true stays selected after completion');
    assert.strictEqual(detailReads - readsBefore, 1, 'Retained selection reloads its updated detail on the new snapshot');
    assert(visible(afterSyncTree).includes('跟进中'), 'Updated detail reflects the new following status');
    // 点击列表中的另一条只刷新详情，不重拉列表。
    const listReadsBeforeClick = listReads;
    click(h.walk(afterSyncTree).find(node => node.type === 'button' && node.props['aria-label'] === '查看 ' + otherItem.subject + ' ' + DashboardContract.categories.delivery));
    await openBoard.settle();
    assert.strictEqual(listReads, listReadsBeforeClick, 'Clicking a row in the list does not re-fetch the dashboard list');
    openBoard.unmount();
    // 入参准入校验：check_item_ref 显式传空串在发送请求前拒绝。
    await assert.rejects(DashboardContract.list(openScope, undefined, ''), /值班台读到的数据不完整/);
    // 3) 处置历史页签刷新在途时下拉禁用且选项取当前权威快照，飞行期间不提前发起新的详情/历史请求，
    //    新列表落地后仍有效的原选中项正常完成二次历史查询。
    {
      const staleItem = { ...currentItem, item_ref: h.reference(98), subject: '已移出范围的旧历史条目' };
      const keptItem = { ...currentItem, item_ref: h.reference(99), subject: '仍在新快照的条目' };
      let gen = 1, pendingRefresh = null, itemOrHistoryCalls = 0;
      const historyScope = DashboardContract.scope({ category: 'delivery', status: 'open' });
      const historyScopeWire = { kind: 'dashboard', ...historyScope }; delete historyScopeWire.page;
      const makeHistoryList = (items, checkRef) => {
        const base = dashboardFixture();
        base.meta.snapshot_ref = ('H' + gen).padEnd(32, '0');
        base.data.scope = historyScopeWire;
        base.data.analysis = analysisPage(base.data.analysis, 'overview');
        base.data.items = items.map(row => ({ ...row, handling: { ...handling, history_count: 0, deadline_overdue: false } }));
        base.data.page.total = items.length;
        if (checkRef) base.data.checked_item = { item_ref: checkRef, in_scope: items.some(row => row.item_ref === checkRef) };
        return base;
      };
      h.serve({
        'GET /api/workbench/v1/dashboard': call => {
          if (gen === 1) return makeHistoryList([keptItem, staleItem], call.query.check_item_ref || null);
          pendingRefresh = { checkRef: call.query.check_item_ref || null, deferred: h.route.deferred() };
          return pendingRefresh.deferred.promise;
        },
        'GET /api/workbench/v1/dashboard/items/**': call => {
          itemOrHistoryCalls++;
          const snap = makeHistoryList([keptItem, staleItem], null);
          return { ...snap, data: { scope: historyScopeWire, as_of: snap.data.as_of, item: keptItem, history: { items: [], page: { number: 1, size: 20, total: 0, pages: 1 } } } };
        },
      });
      const historyBoard = h.mount(WorkbenchDashboardWorkspace, {
        initialContext: { scope: { category: 'delivery', status: 'open' }, tab: 'records', item_ref: keptItem.item_ref },
      });
      await historyBoard.settle();
      const selectOf = tree => h.walk(tree).find(node => node.type === 'select' && node.props['aria-label'] === '选择历史条目');
      assert.strictEqual(selectOf(historyBoard.tree).props.disabled, false, '列表就绪时历史条目下拉可选');
      assert.strictEqual(itemOrHistoryCalls, 1, '初始选中项读取一次历史');
      // 发起刷新并挂起列表响应
      gen = 2;
      click(h.walk(historyBoard.tree).find(node => node.type === 'button' && node.props['aria-label'] === '刷新值班台'));
      const loadingTree = await historyBoard.settle();
      assert(pendingRefresh, '列表刷新请求在途');
      const loadingSelect = selectOf(loadingTree);
      assert.strictEqual(loadingSelect.props.disabled, true, '列表刷新飞行中禁用历史条目下拉框');
      const loadingOptionValues = h.walk(loadingSelect).filter(node => node.type === 'option' && node.props.value).map(node => node.props.value);
      assert(!loadingOptionValues.includes(staleItem.item_ref), '列表刷新飞行中不沿用旧快照选项列表');
      assert.strictEqual(itemOrHistoryCalls, 1, '列表刷新飞行中不提前发起新的详情或历史请求');
      pendingRefresh.deferred.resolve(makeHistoryList([keptItem], pendingRefresh.checkRef));
      const settledAfterRefresh = await historyBoard.settle();
      assert.strictEqual(itemOrHistoryCalls, 2, '新列表落地后仍有效的原选中项正常完成二次历史查询');
      assert.strictEqual(selectOf(settledAfterRefresh).props.disabled, false, '新列表就绪后恢复历史下拉可选');
      assert.strictEqual(selectOf(settledAfterRefresh).props.value, keptItem.item_ref, '保留仍在当前列表中的原选中项');
      historyBoard.unmount();
    }
    w.crypto = fixedCrypto;
  }

  // Registrations and selectable operations answer at the network; OutsourcingContract and the transport check them.
  const outsourcingPageOf = items => ({ items, page: { number: 1, size: 10, total: items.length, pages: 1 } });
  const targetReads = [];
  h.serve({ 'GET /api/workbench/v1/outsourcing/receipts': () => h.route.envelope(outsourcingPageOf([])),
    'GET /api/workbench/v1/outsourcing/targets': call => { targetReads.push(call.query); return h.route.envelope(outsourcingPageOf([]), { snapshot_ref: 't'.repeat(32) }); } });

  // 有查找条件却查不到工序：空态带「清除筛选」，点它清空查找条件，列表按清空后的条件重新读取。
  const picking = { ...outsourcingRejected, error: null, rejection: null };
  const picker = h.mount(OutsourcingControls.Editor, { command: picking });
  h.walk(await picker.settle()).find(node => node.type === 'input' && node.props['aria-label'] === '查找外协工序').props.onChange({ target: { value: '不存在的工序' } });
  const filteredTargets = await picker.settle();
  assert.strictEqual(targetReads.at(-1).query, '不存在的工序');
  once(filteredTargets, '没有匹配的外协工序');
  const clearFilter = button(filteredTargets, '清除筛选');
  assert(clearFilter && !clearFilter.props.disabled && !clearFilter.props['aria-disabled'], 'A filtered empty list must offer an enabled way back');
  const readsBeforeClear = targetReads.length;
  click(clearFilter);
  const unfiltered = await picker.settle();
  assert.strictEqual(targetReads.length - readsBeforeClear, 1, 'The list is read again under the cleared query');
  assert(!Object.hasOwn(targetReads.at(-1), 'query') && targetReads.at(-1).page === '1', 'The cleared query reads the first page without a search term');
  once(unfiltered, '没有可读取的外协工序');
  assert(!button(unfiltered, '清除筛选'));
  picker.unmount();

  // v52 R3 MINOR 8: DashboardWorkspace sends check_batch_ref on list refresh; when official plan drops that batch (in_plan=false),
  // clears official plan locate (no stale 404 timeline locate) while preserving tab='compare' batch choice.
  {
    const planBatch = h.reference(120), goneBatch = h.reference(121);
    const seenBatchChecks = [];
    let batchInPlan = true, boardGen = 1, timelineBatchRefs = [];
    const scope = DashboardContract.scope({ category: 'delivery', status: 'open' });
    const scopeWire = { kind: 'dashboard', ...scope }; delete scopeWire.page;
    const mkDash = checkBatch => {
      const base = dashboardFixture();
      base.meta.snapshot_ref = ('B' + boardGen).padEnd(32, '0');
      base.data.scope = scopeWire;
      base.data.items = [];
      base.data.page.total = 0;
      base.data.analysis = analysisPage(base.data.analysis, 'overview');
      if (checkBatch) base.data.checked_batch = { batch_ref: checkBatch, in_plan: checkBatch === goneBatch ? batchInPlan : true };
      return base;
    };
    h.serve({
      'GET /api/workbench/v1/dashboard': call => {
        seenBatchChecks.push(call.query.check_batch_ref || null);
        return mkDash(call.query.check_batch_ref || null);
      },
      'GET /api/workbench/v1/dashboard/analysis': call => {
        if (call.query.locate_batch_ref) timelineBatchRefs.push(call.query.locate_batch_ref);
        const base = dashboardFixture();
        return { ...base, data: analysisPage(base.data.analysis, call.query.section || 'timeline') };
      },
    });
    const board = h.mount(WorkbenchDashboardWorkspace, {
      initialContext: { scope: { category: 'delivery', status: 'open' }, tab: 'analysis', analysis_batch_ref: goneBatch },
    });
    await board.settle();
    assert.strictEqual(seenBatchChecks[0], goneBatch, 'R3 MINOR 8: initial dashboard list read passes check_batch_ref');
    batchInPlan = false;
    boardGen = 2;
    click(h.walk(board.tree).find(node => node.type === 'button' && node.props['aria-label'] === '刷新值班台'));
    await board.settle();
    assert.strictEqual(seenBatchChecks.at(-1), goneBatch, 'R3 MINOR 8: refresh carries active analysisBatch as check_batch_ref');
    // MINOR 5: in_plan=false hides the out-of-plan batch only from official plan analysis (officialAnalysisBatch=null),
    // while preserving shared analysisBatch across tab switches (compare -> analysis -> compare).
    timelineBatchRefs.length = 0;
    const compareBoard = h.mount(WorkbenchDashboardWorkspace, {
      initialContext: { scope: { category: 'delivery', status: 'open' }, tab: 'compare', analysis_batch_ref: goneBatch },
    });
    await compareBoard.settle();
    assert.strictEqual(seenBatchChecks.at(-1), goneBatch, 'MINOR 5: compare tab initial read checks batch');
    // Switch compare -> analysis (where official plan says in_plan=false) -> back to compare -> refresh: analysisBatch is preserved!
    click(h.walk(compareBoard.tree).find(node => node.type === 'button' && node.props.id === 'dy-tab-analysis'));
    await compareBoard.settle();
    assert.strictEqual(timelineBatchRefs.includes(goneBatch), false, 'MINOR 5: official plan analysis drops out-of-plan batch');
    click(h.walk(compareBoard.tree).find(node => node.type === 'button' && node.props.id === 'dy-tab-compare'));
    await compareBoard.settle();
    boardGen = 4;
    click(h.walk(compareBoard.tree).find(node => node.type === 'button' && node.props['aria-label'] === '刷新值班台'));
    await compareBoard.settle();
    assert.strictEqual(seenBatchChecks.at(-1), goneBatch, 'MINOR 5: compare tab preserves analysisBatch after visiting analysis when in_plan=false');
    compareBoard.unmount();
    board.unmount();
  }

  // B4 裁决 7：DashboardHandling 刷新遇 checked_item.in_scope=false 或 detail 404 进入可恢复 out_of_scope（锁输入与提交、撤脏守卫允许零确认关闭、重回范围恢复草稿且活跃态受真实守卫保护）。
  {
    const WorkbenchGuards = h.module('WorkbenchGuards.js');
    const seenPrompts = [];
    const unsubscribe = WorkbenchGuards.subscribe(prompt => { if (prompt) seenPrompts.push(prompt); });
    try {
      let inScope = false, detailNotFound = false, closedCount = 0;
      const scope = DashboardContract.scope({ category: 'delivery', status: 'open' });
      const scopeWire = { kind: 'dashboard', ...scope }; delete scopeWire.page;
      const base = dashboardFixture();
      base.meta.snapshot_ref = 'Z'.repeat(32);
      base.data.scope = scopeWire;
      base.data.analysis = analysisPage(base.data.analysis, 'overview');
      h.serve({
        'GET /api/workbench/v1/dashboard': call => ({
          ...base,
          data: { ...base.data, checked_item: { item_ref: call.query.check_item_ref, in_scope: inScope } },
        }),
        'GET /api/workbench/v1/dashboard/items/*': () => detailNotFound
          ? h.route.json(h.route.failure('entity_not_found', '当前筛选下找不到这条记录。'), 404)
          : ({
            ...base,
            data: { scope: scopeWire, as_of: base.data.as_of, item: currentItem },
          }),
      });
      const cmd = { saved: null, busy: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, ledger: DashboardBasis.createBasisLedger(), clearRejection() {}, abandon() {}, runRefresh: fn => fn(), submit: async () => {} };
      const currentRead = { data: { item: currentItem } };
      const OutOfScopeHost = props => w.React.createElement(DashboardHandling, { ...props, basis: DashboardBasis.useWriteBasis(cmd.ledger, currentRead) });
      const dialog = h.mount(OutOfScopeHost, { scope, command: cmd, onClose: () => { closedCount++; }, onFinish() {} });
      await dialog.settle();
      const remarkField = () => h.walk(dialog.tree).find(n => n.type === 'textarea' && n.props['aria-label'] === DashboardContract.labels.remark);
      remarkField().props.onChange({ target: { value: '暂存未提交备注' } });
      await dialog.settle();
      click(button(dialog.tree, '关闭'));
      await dialog.settle();
      assert.strictEqual(seenPrompts.length, 1, 'Active dirty draft triggers real WorkbenchGuards prompt on close');
      assert.strictEqual(closedCount, 0, 'Pending guard prompt blocks closing');
      WorkbenchGuards.resolvePrompt(seenPrompts.at(-1).id, false);
      await dialog.settle();
      seenPrompts.length = 0;
      click(button(dialog.tree, '刷新最新条目'));
      const outTree = await dialog.settle();
      once(outTree, '这条记录在最新列表中已消除或不在当前筛选范围，请关闭后刷新列表查看。');
      assert.strictEqual(remarkField().props.disabled, true, 'out_of_scope locks form inputs');
      assert.strictEqual(button(outTree, '提交处置').props.disabled, true, 'out_of_scope disables submit');
      // 重回范围时恢复 active 并保留原填写草稿
      inScope = true;
      click(button(dialog.tree, '刷新最新条目'));
      await dialog.settle();
      click(button(dialog.tree, '采用最新条目并保留草稿'));
      const recoveredTree = await dialog.settle();
      assert.strictEqual(remarkField().props.disabled, false, 'Returning in_scope unlocks form inputs');
      assert.strictEqual(remarkField().props.value, '暂存未提交备注', 'Returning in_scope preserves user draft');
      // 详情返回真实 404 时同样进入 out_of_scope，点击关闭零弹窗确认直关
      detailNotFound = true;
      click(button(recoveredTree, '刷新最新条目'));
      const detail404Tree = await dialog.settle();
      assert.strictEqual(remarkField().props.disabled, true, 'Detail 404 locks form inputs as out_of_scope');
      assert.strictEqual(button(detail404Tree, '提交处置').props.disabled, true, 'Detail 404 disables submit');
      click(button(dialog.tree, '关闭'));
      await dialog.settle();
      assert.strictEqual(seenPrompts.length, 0, 'out_of_scope drops dirty guard so closing requires zero confirmation');
      assert.strictEqual(closedCount, 1, 'Dialog closes cleanly');
      dialog.unmount();
    } finally {
      unsubscribe();
    }
  }

  return { notice_checks: checked };
}

const repoRoot = path.join(__dirname, '../..');
const result = spawnNodeSync([path.join(__dirname, '../_support/gantt_current_runtime.cjs')], {
  cwd: repoRoot, timeout: 30000,
  input: JSON.stringify({ root: repoRoot, program: `return (${contract.toString()})(h, assert);` })
}, 'Notice ownership contract');
console.log(result.stdout);
